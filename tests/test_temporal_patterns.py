"""Frequency retention, sliding-window, and inactivity patterns.

Every timestamp is explicit, so these tests never depend on the wall clock.
"""

import asyncio
from dataclasses import replace
from datetime import UTC, timedelta, timezone
from typing import Any

import pytest

from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    BehaviorState,
    EventType,
    FrequencyPattern,
    InactivityPattern,
    InMemoryBehaviorStateStore,
    InterventionType,
    Outcome,
    Pattern,
    PolicyConfigurationError,
    PolicyRule,
    SlidingWindowPattern,
    StateStoreError,
    built_in_patterns,
)
from behaviorweave.patterns import _state_key, _tracked
from support import at


def _tool(
    name: str, seconds: float, *, scope: str = "s", event_id: str | None = None
) -> BehaviorEvent:
    return BehaviorEvent.tool_call(name, scope=scope, timestamp=at(seconds), event_id=event_id)


def _outcome(
    outcome: Outcome, seconds: float, *, scope: str = "s", event_id: str | None = None
) -> BehaviorEvent:
    return BehaviorEvent.outcome_event(
        outcome, scope=scope, timestamp=at(seconds), event_id=event_id
    )


def _heartbeat(seconds: float, *, scope: str = "s") -> BehaviorEvent:
    return BehaviorEvent.heartbeat(scope=scope, timestamp=at(seconds))


def _states(store: InMemoryBehaviorStateStore) -> int:
    return len(store._states)


async def _counts(
    pattern: Pattern, store: InMemoryBehaviorStateStore, *events: BehaviorEvent
) -> list[int]:
    return [(await pattern.observe(event, store)).count for event in events]


# FrequencyPattern retention


async def _tracked_counts(store: InMemoryBehaviorStateStore, scope: str = "s") -> dict[str, int]:
    """Count per tracked identity name, read from the scope's single frequency state."""
    state = await store.get(_state_key(scope, "freq"))
    return {
        identity.split("/", 1)[1].split("#", 1)[0]: entry.count
        for identity, entry in _tracked(state).items()
    }


async def test_frequency_evicts_the_least_recently_seen_identity() -> None:
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=2)
    store = InMemoryBehaviorStateStore()
    assert await _counts(pattern, store, _tool("a", 0), _tool("a", 1), _tool("b", 2)) == [1, 2, 1]
    assert await _counts(pattern, store, _tool("a", 3)) == [3], "a is now the most recent"
    assert await _counts(pattern, store, _tool("c", 4)) == [1]
    assert await _tracked_counts(store) == {"a": 3, "c": 1}, "b was evicted"
    assert await _counts(pattern, store, _tool("a", 5), _tool("b", 6)) == [4, 1]
    state = await store.get(_state_key("s", "freq"))
    assert state is not None
    assert state.count == 2
    assert _states(store) == 1, "every identity of the scope lives in one state"


async def test_frequency_eviction_ties_go_to_the_smallest_identity() -> None:
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=2)
    store = InMemoryBehaviorStateStore()
    await _counts(pattern, store, _tool("b", 0), _tool("a", 0), _tool("c", 0))
    assert await _tracked_counts(store) == {"b": 1, "c": 1}


async def test_frequency_expiry_restarts_counts_and_drops_idle_identities() -> None:
    pattern = FrequencyPattern(
        "freq",
        frozenset({EventType.TOOL_CALL}),
        expire_after=timedelta(seconds=60),
        max_identities=None,
    )
    store = InMemoryBehaviorStateStore()
    assert await _counts(pattern, store, _tool("a", 0), _tool("a", 59)) == [1, 2]
    assert await _counts(pattern, store, _tool("a", 119)) == [1], "exactly expire_after idle"
    assert await _counts(pattern, store, _tool("a", 120)) == [2]
    assert await _counts(pattern, store, _tool("b", 179)) == [1]
    assert "a" in await _tracked_counts(store), "59s idle: kept"
    assert await _counts(pattern, store, _tool("b", 180)) == [2]
    assert await _tracked_counts(store) == {"b": 2}, "60s idle: dropped"
    assert await _counts(pattern, store, _tool("a", 181)) == [1]


async def test_frequency_late_event_does_not_rewind_recency() -> None:
    pattern = FrequencyPattern(
        "freq", frozenset({EventType.TOOL_CALL}), expire_after=timedelta(seconds=60)
    )
    store = InMemoryBehaviorStateStore()
    await _counts(pattern, store, _tool("a", 100), _tool("b", 110))
    observation = await pattern.observe(_tool("a", 10), store)
    assert observation.count == 2, "late, but within expire_after"
    assert observation.state.first_seen == at(100)
    assert observation.state.last_seen == at(100)
    state = await store.get(_state_key("s", "freq"))
    assert state is not None
    assert state.last_seen == at(110)


async def test_frequency_without_limits_keeps_one_state_per_identity() -> None:
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=None)
    store = InMemoryBehaviorStateStore()
    counts = await _counts(pattern, store, *(_tool(f"t{i % 10}", i) for i in range(20)))
    assert counts[-1] == 2
    assert _states(store) == 10
    assert await store.get(_state_key("s", "freq")) is None
    engine = BehaviorEngine(
        policies=[PolicyRule("once", "freq", 3, InterventionType.NUDGE, once_only=True)],
        patterns=[pattern],
        state_store=store,
    )
    fired = [(await engine.process(_tool("t0", 30 + i))).actionable for i in range(3)]
    assert fired == [True, False, False]
    state = await store.get(_state_key("s", "freq", f"tool_call/{_tool('t0', 0).identity()}"))
    assert state is not None
    assert (state.count, state.intervention_history) == (5, ("once",))


async def test_frequency_duplicate_delivery_is_counted_once() -> None:
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=1)
    store = InMemoryBehaviorStateStore()
    first = await pattern.observe(_tool("a", 0, event_id="e1"), store)
    again = await pattern.observe(_tool("a", 0, event_id="e1"), store)
    assert (first.accepted, again.accepted, again.count) == (True, False, 1)
    state = await store.get(_state_key("s", "freq"))
    assert state is not None
    assert state.version == 1, "a redelivery does not change the state"
    await pattern.observe(_tool("b", 1), store)
    evicted = await pattern.observe(_tool("a", 0, event_id="e1"), store)
    assert (evicted.accepted, evicted.count) == (False, 0), "a was evicted since"


async def test_frequency_tolerates_malformed_metadata() -> None:
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=3)
    store = InMemoryBehaviorStateStore()
    key = _state_key("s", "freq")
    await store.put(key, BehaviorState("freq", "s", metadata={"identities": [["x", 1]]}))
    assert await _counts(pattern, store, _tool("a", 0)) == [1]
    valid = [2, 0, 0, 2, ["n"], {"n": at(9).isoformat()}]
    await store.put(
        key,
        BehaviorState(
            "freq",
            "s",
            metadata={
                "identities": {
                    "tool_call/b": valid,
                    "short": [1, 2],
                    "bad-time": [1, 0, 0, 1, [], {"n": "never"}],
                    "naive": [1, 0, 0, 1, [], {"n": "2026-01-01T00:00:00"}],
                    "no-mapping": [1, 0, 0, 1, [], 5],
                }
            },
        ),
    )
    assert await _counts(pattern, store, _tool("c", 1)) == [1]
    state = await store.get(key)
    assert state is not None
    assert sorted(_tracked(state))[0] == "tool_call/b"
    assert sorted(_tracked(state))[1].startswith("tool_call/c#")
    assert len(_tracked(state)) == 2
    assert _tracked(state)["tool_call/b"].cooldowns == {"n": at(9)}


async def test_frequency_state_stays_bounded_under_sustained_high_cardinality() -> None:
    limit = 32
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=limit)
    store = InMemoryBehaviorStateStore()
    engine = BehaviorEngine(
        policies=[PolicyRule("n", "freq", 3, InterventionType.NUDGE)],
        patterns=[pattern],
        state_store=store,
    )
    sizes = []
    for batch in range(20):
        events = [
            BehaviorEvent.tool_call(
                "search", {"q": f"{batch}-{i}"}, scope="s", timestamp=at(batch * 100 + i)
            )
            for i in range(100)
        ]
        await engine.process_many(events)
        state = await store.get(_state_key("s", "freq"))
        assert state is not None
        assert _states(store) == 1
        assert state.count == len(_tracked(state)) == limit
        assert len(state.seen_event_ids) <= 256
        sizes.append(len(state.to_json()))
    steady = sizes[3:]  # once 256 event IDs are retained for deduplication
    assert max(steady) - min(steady) < 64, "the stored state does not grow with traffic"


async def test_frequency_concurrent_events_are_all_counted() -> None:
    limit = 10
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=limit)
    store = InMemoryBehaviorStateStore()
    engine = BehaviorEngine(
        policies=[PolicyRule("n", "freq", 2, InterventionType.NUDGE, once_only=True)],
        patterns=[pattern],
        state_store=store,
    )
    same = [engine.process(_tool("hot", 0)) for _ in range(50)]
    distinct = [engine.process(_tool(f"t{i}", i)) for i in range(300)]
    decisions = await asyncio.gather(*same, *distinct)
    state = await store.get(_state_key("s", "freq"))
    assert state is not None
    assert _states(store) == 1
    assert state.count == len(_tracked(state)) == limit
    assert state.event_count == 350, "no concurrent event is lost"
    hot = [d for d in decisions[:50] if d.intervention.kind is InterventionType.NUDGE]
    assert len(hot) == 1, "once-only fires exactly once for the shared identity"


async def test_frequency_policy_history_is_per_identity() -> None:
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=4)
    store = InMemoryBehaviorStateStore()
    engine = BehaviorEngine(
        policies=[
            PolicyRule("once", "freq", 2, InterventionType.NUDGE, once_only=True),
            PolicyRule("cool", "freq", 3, InterventionType.WARNING, cooldown=timedelta(minutes=5)),
        ],
        patterns=[pattern],
        state_store=store,
    )
    decisions = [
        await engine.process(event)
        for event in (
            _tool("a", 0),
            _tool("a", 1),
            _tool("b", 2),
            _tool("b", 3),
            _tool("a", 4),
            _tool("a", 5),
            _tool("a", 400),
        )
    ]
    fired = [d.intervention.policy if d.actionable else None for d in decisions]
    assert fired == [None, "once", None, "once", "cool", None, "cool"]
    state = await store.get(_state_key("s", "freq"))
    assert state is not None
    restored = BehaviorState.from_dict(state.to_dict())
    entry = _tracked(restored)[f"tool_call/{_tool('a', 0).identity()}"]
    assert entry.history == ("once", "cool")
    assert entry.cooldowns == {"cool": at(400) + timedelta(minutes=5)}


async def test_frequency_commit_after_the_identity_was_forgotten() -> None:
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=1)
    store = InMemoryBehaviorStateStore()
    observation = await pattern.observe(_tool("a", 0, event_id="e1"), store)
    await pattern.observe(_tool("b", 1), store)

    def record(state: BehaviorState) -> BehaviorState:
        assert state is observation.state
        return replace(
            state,
            intervention_history=("n",),
            emissions=(*state.emissions, ("e1", "n", 1, "reason")),
        )

    await pattern.commit(observation, store, record)
    state = await store.get(_state_key("s", "freq"))
    assert state is not None
    assert state.emissions == (("e1", "n", 1, "reason"),), "redeliveries replay the decision"
    assert set(_tracked(state)) == {f"tool_call/{_tool('b', 0).identity()}"}
    assert all(not entry.history for entry in _tracked(state).values())

    await store.delete(_state_key("s", "freq"))
    await pattern.commit(observation, store, record)
    recreated = await store.get(_state_key("s", "freq"))
    assert recreated is not None
    assert (recreated.count, recreated.emissions) == (0, (("e1", "n", 1, "reason"),))


class _FailingClaims(InMemoryBehaviorStateStore):
    """Fails every second update: each event's policy claim, after its observation."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def update(self, key: str, fn: Any) -> BehaviorState:
        self.calls += 1
        if self.calls % 2 == 0:
            raise StateStoreError("backend unavailable")
        return await super().update(key, fn)


async def test_frequency_recovers_from_failed_policy_claims() -> None:
    store = _FailingClaims()
    engine = BehaviorEngine(
        policies=[PolicyRule("n", "freq", 1, InterventionType.NUDGE)],
        patterns=[FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=2)],
        state_store=store,
    )
    for i, name in enumerate("abcab"):
        with pytest.raises(StateStoreError):
            await engine.process(_tool(name, i))
    state = await store.get(_state_key("s", "freq"))
    assert state is not None
    assert state.count == len(_tracked(state)) == 2
    assert await _tracked_counts(store) == {"a": 1, "b": 1}, "evictions still applied"
    assert all(not entry.history for entry in _tracked(state).values())
    assert state.emissions == ()
    assert _states(store) == 1, "a failed claim leaves no orphaned state"


async def test_frequency_retention_is_per_scope_and_released_with_it() -> None:
    pattern = FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=1)
    store = InMemoryBehaviorStateStore()
    engine = BehaviorEngine(
        policies=[PolicyRule("n", "freq", 2, InterventionType.NUDGE)],
        patterns=[pattern],
        state_store=store,
    )
    await engine.process(_tool("a", 0, scope="x"))
    await engine.process(_tool("a", 1, scope="y"))
    decision = await engine.process(_tool("a", 2, scope="x"))
    assert decision.intervention.kind is InterventionType.NUDGE
    assert await engine.expire_scope("x") == 1
    assert _states(store) == 1


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"expire_after": timedelta(0)}, "expire_after must be a positive timedelta"),
        ({"expire_after": 5}, "expire_after must be a positive timedelta"),
        ({"max_identities": 0}, "max_identities must be a positive integer"),
        ({"max_identities": True}, "max_identities must be a positive integer"),
    ],
)
def test_frequency_validation(kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(PolicyConfigurationError, match=message):
        # pyrefly: ignore[bad-argument-type]
        FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), **kwargs)


# SlidingWindowPattern

FAILURES_5M = SlidingWindowPattern(
    "failures_5m",
    frozenset({EventType.OUTCOME}),
    outcomes=frozenset({Outcome.FAILURE}),
    duration=timedelta(minutes=5),
)


async def test_time_window_counts_hits_and_ignores_misses() -> None:
    store = InMemoryBehaviorStateStore()
    counts = await _counts(
        FAILURES_5M,
        store,
        _outcome(Outcome.FAILURE, 0),
        _outcome(Outcome.FAILURE, 60),
        _outcome(Outcome.SUCCESS, 90),
        _outcome(Outcome.FAILURE, 120),
    )
    assert counts == [1, 2, 2, 3]
    observation = await FAILURES_5M.observe(_outcome(Outcome.FAILURE, 130), store)
    assert observation.reason == "4 failure events in the last 300s"


async def test_time_window_boundaries_are_half_open() -> None:
    store = InMemoryBehaviorStateStore()
    await _counts(FAILURES_5M, store, _outcome(Outcome.FAILURE, 0), _outcome(Outcome.FAILURE, 10))
    assert await _counts(FAILURES_5M, store, _outcome(Outcome.SUCCESS, 299.999999)) == [2]
    assert await _counts(FAILURES_5M, store, _outcome(Outcome.SUCCESS, 300)) == [1], (
        "the entry exactly one duration old has left the window"
    )
    assert await _counts(FAILURES_5M, store, _outcome(Outcome.SUCCESS, 310)) == [0]


async def test_time_window_places_late_events_by_timestamp() -> None:
    store = InMemoryBehaviorStateStore()
    await _counts(FAILURES_5M, store, _outcome(Outcome.FAILURE, 400))
    assert await _counts(FAILURES_5M, store, _outcome(Outcome.FAILURE, 200)) == [2], "inside"
    assert await _counts(FAILURES_5M, store, _outcome(Outcome.FAILURE, 100)) == [2], (
        "exactly at the boundary, so ignored"
    )
    assert await _counts(FAILURES_5M, store, _outcome(Outcome.FAILURE, 50)) == [2]


async def test_time_window_ignores_duplicates_and_isolates_scopes() -> None:
    store = InMemoryBehaviorStateStore()
    first = await FAILURES_5M.observe(_outcome(Outcome.FAILURE, 0, event_id="e"), store)
    again = await FAILURES_5M.observe(_outcome(Outcome.FAILURE, 0, event_id="e"), store)
    other = await FAILURES_5M.observe(_outcome(Outcome.FAILURE, 0, scope="t"), store)
    assert (first.count, again.accepted, again.count, other.count) == (1, False, 1, 1)


async def test_count_window_and_combined_window() -> None:
    last_three = SlidingWindowPattern(
        "retries",
        frozenset({EventType.RETRY, EventType.OUTCOME}),
        outcomes=frozenset({Outcome.RETRY}),
        size=3,
    )
    store = InMemoryBehaviorStateStore()
    retry = BehaviorEvent(EventType.RETRY, scope="s", timestamp=at(0))
    counts = await _counts(
        last_three,
        store,
        retry,
        _outcome(Outcome.RETRY, 1),
        _outcome(Outcome.SUCCESS, 2),
        _outcome(Outcome.SUCCESS, 3),
        _outcome(Outcome.SUCCESS, 4),
    )
    assert counts == [1, 2, 2, 1, 0]
    both = SlidingWindowPattern(
        "calls", frozenset({EventType.TOOL_CALL}), duration=timedelta(seconds=10), size=2
    )
    observation = await both.observe(_tool("a", 0), store)
    assert observation.reason == "1 tool_call events in the last 2 events and 10s"
    assert await _counts(both, store, _tool("b", 1), _tool("c", 2), _tool("d", 30)) == [2, 2, 1]


async def test_window_retains_at_most_max_entries() -> None:
    pattern = SlidingWindowPattern(
        "calls", frozenset({EventType.TOOL_CALL}), duration=timedelta(hours=1), max_entries=8
    )
    store = InMemoryBehaviorStateStore()
    counts = await _counts(pattern, store, *(_tool("a", i) for i in range(50)))
    assert counts[-1] == 8
    state = await store.get(_state_key("s", "calls"))
    assert state is not None
    window: Any = state.metadata["window"]
    assert len(window) == 8


async def test_window_tolerates_malformed_metadata() -> None:
    pattern = SlidingWindowPattern("calls", frozenset({EventType.TOOL_CALL}), size=5)
    store = InMemoryBehaviorStateStore()
    key = _state_key("s", "calls")
    await store.put(key, BehaviorState("calls", "s", metadata={"window": 7}))
    assert await _counts(pattern, store, _tool("a", 0)) == [1]
    await store.put(key, BehaviorState("calls", "s", metadata={"window": [[1], ["x", 1]]}))
    assert await _counts(pattern, store, _tool("a", 0)) == [2]


async def test_window_policy_fires_through_the_engine() -> None:
    engine = BehaviorEngine(
        policies=[PolicyRule("esc", "failures_5m", 3, InterventionType.ESCALATE, once_only=True)],
        patterns=[FAILURES_5M],
    )
    kinds = [
        (await engine.process(_outcome(Outcome.FAILURE, seconds))).intervention.kind
        for seconds in (0, 100, 200, 250)
    ]
    assert kinds == [
        InterventionType.NOOP,
        InterventionType.NOOP,
        InterventionType.ESCALATE,
        InterventionType.NOOP,
    ]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "set duration, size, or both"),
        ({"size": 10, "max_entries": 5}, "size cannot exceed max_entries"),
        ({"duration": timedelta(seconds=-1)}, "duration must be a positive timedelta"),
        ({"size": 0}, "size must be a positive integer"),
        ({"size": 1, "max_entries": 0}, "max_entries must be a positive integer"),
        ({"size": 1, "outcomes": frozenset({"nope"})}, "unknown outcome"),
    ],
)
def test_window_validation(kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(PolicyConfigurationError, match=message):
        # pyrefly: ignore[bad-argument-type]
        SlidingWindowPattern("w", frozenset({EventType.OUTCOME}), **kwargs)


# InactivityPattern

IDLE = InactivityPattern("idle", timedelta(seconds=60), frozenset({EventType.TOOL_CALL}))


async def test_inactivity_counts_full_timeouts_since_progress() -> None:
    store = InMemoryBehaviorStateStore()
    counts = await _counts(
        IDLE,
        store,
        _heartbeat(0),
        _heartbeat(59.999999),
        _heartbeat(60),
        _heartbeat(119),
        _heartbeat(179),
        _heartbeat(180),
        _tool("a", 181),
        _heartbeat(240),
        _heartbeat(241),
    )
    assert counts == [0, 0, 1, 1, 2, 3, 0, 0, 1]


async def test_inactivity_reasons() -> None:
    store = InMemoryBehaviorStateStore()
    assert (await IDLE.observe(_heartbeat(0), store)).reason == "progressing"
    assert (await IDLE.observe(_heartbeat(130), store)).reason == "no progress for 2 x 60s"


async def test_inactivity_late_events_never_move_time_backwards() -> None:
    store = InMemoryBehaviorStateStore()
    await _counts(IDLE, store, _tool("a", 100), _heartbeat(200))
    assert await _counts(IDLE, store, _tool("b", 50)) == [1], "late progress is older"
    assert await _counts(IDLE, store, _heartbeat(10)) == [1], "late heartbeat keeps the reference"
    assert await _counts(IDLE, store, _tool("c", 190)) == [0]


async def test_inactivity_progress_outcomes_and_time_zones() -> None:
    pattern = InactivityPattern(
        "stalled",
        timedelta(minutes=1),
        frozenset({EventType.OUTCOME}),
        progress_outcomes=frozenset({Outcome.SUCCESS}),
    )
    assert pattern.matches(_heartbeat(0))
    assert not pattern.is_progress(_outcome(Outcome.FAILURE, 0))
    store = InMemoryBehaviorStateStore()
    ist = timezone(timedelta(hours=5, minutes=30))
    shifted = BehaviorEvent.heartbeat(scope="s", timestamp=at(120).astimezone(ist))
    assert shifted.timestamp.tzinfo is not UTC
    assert await _counts(
        pattern, store, _outcome(Outcome.SUCCESS, 0), _outcome(Outcome.FAILURE, 90), shifted
    ) == [0, 1, 2]


async def test_inactivity_tolerates_malformed_metadata() -> None:
    store = InMemoryBehaviorStateStore()
    key = _state_key("s", "idle")
    await store.put(
        key, BehaviorState("idle", "s", metadata={"last_progress": "x", "reference": True})
    )
    assert await _counts(IDLE, store, _heartbeat(10)) == [0]


async def test_inactivity_policy_with_heartbeats_fires_once() -> None:
    engine = BehaviorEngine(
        policies=[PolicyRule("wake", "idle", 1, InterventionType.ESCALATE, once_only=True)],
        patterns=[IDLE],
    )
    kinds = [
        (await engine.process(event)).intervention.kind
        for event in (
            _tool("a", 0),
            _heartbeat(30),
            _heartbeat(60),
            _heartbeat(90),
            _heartbeat(200),
        )
    ]
    assert kinds.count(InterventionType.ESCALATE) == 1
    assert kinds[2] is InterventionType.ESCALATE


def test_inactivity_validation() -> None:
    with pytest.raises(PolicyConfigurationError, match="timeout must be a positive timedelta"):
        InactivityPattern("idle", timedelta(0), frozenset({EventType.TOOL_CALL}))
    with pytest.raises(PolicyConfigurationError, match="at least one event type"):
        InactivityPattern("idle", timedelta(seconds=1), frozenset())


def test_heartbeats_are_not_counted_by_the_built_in_frequency_pattern() -> None:
    frequency = next(p for p in built_in_patterns() if p.pattern_id == "event_frequency")
    assert not frequency.matches(_heartbeat(0))
    assert frequency.matches(_tool("a", 0))
