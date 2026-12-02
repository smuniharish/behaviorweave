"""Deterministic behavioral pattern detectors.

A pattern answers *what is happening*: it matches events, advances its scoped state
atomically, and reports a [`PatternObservation`][behaviorweave.PatternObservation]. It never
decides what to do about it; that is the job of policies.
"""

from __future__ import annotations

import bisect
import heapq
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from ._util import EMPTY_MAP
from .errors import PolicyConfigurationError
from .events import BehaviorEvent, EventType, Outcome
from .state import _EVENT_RETENTION, BehaviorState, BehaviorStateStore, _require_time

__all__ = [
    "ConsecutivePattern",
    "FrequencyPattern",
    "InactivityPattern",
    "OscillationPattern",
    "Pattern",
    "PatternObservation",
    "SlidingWindowPattern",
    "StreakPattern",
    "built_in_patterns",
]


class _Step(NamedTuple):
    count: int
    """Count after the event."""
    continues: bool
    """Whether the event continues the active run, which keeps ``first_seen``."""
    metadata: Mapping[str, Any] | None = None
    """Replacement state metadata, or ``None`` to keep the current metadata."""


@dataclass(frozen=True, slots=True)
class PatternObservation:
    """Result of one pattern observing one event.

    Attributes:
        pattern_id: Pattern that made the observation.
        scope: Scope in which the event was observed.
        fingerprint: Identity the pattern compared.
        state_key: Opaque reference to the associated state. Pass it through unchanged; never
            parse or construct it.
        count: Pattern count after the event was applied.
        accepted: ``False`` when the event was a redelivery and left the state unchanged.
        state: Immutable state snapshot after the event was applied.
        reason: Deterministic, human-readable summary of the observation.
    """

    pattern_id: str
    scope: str
    fingerprint: str
    state_key: str
    count: int
    accepted: bool
    state: BehaviorState
    reason: str


class Pattern(ABC):
    """Base class for every pattern detector.

    Subclass it, give the subclass a ``pattern_id``, and implement `matches` and `observe`.
    Patterns are typically frozen dataclasses whose ``pattern_id`` is a field.
    `behaviorweave.testing.PatternContract` checks a pattern against this contract.

    Implementations must be deterministic, must advance state only through
    [`BehaviorStateStore.update`][behaviorweave.BehaviorStateStore.update], and must report a
    redelivered event (same ``event_id``) as not ``accepted`` without changing its count.

    Attributes:
        pattern_id: Unique, non-empty identifier that policies use to reference this pattern.
    """

    __slots__ = ()

    if TYPE_CHECKING:
        # Read-only to type checkers so frozen dataclass fields may implement it; at runtime
        # it stays a plain annotation that any field or attribute satisfies.
        @property
        def pattern_id(self) -> str:
            """Unique, non-empty identifier that policies use to reference this pattern."""

    else:
        pattern_id: str

    @abstractmethod
    def matches(self, event: BehaviorEvent) -> bool:
        """Return whether this pattern observes ``event``."""

    @abstractmethod
    async def observe(self, event: BehaviorEvent, store: BehaviorStateStore) -> PatternObservation:
        """Apply ``event`` to the pattern's state in ``store`` and report the observation."""

    async def commit(
        self,
        observation: PatternObservation,
        store: BehaviorStateStore,
        fn: Callable[[BehaviorState], BehaviorState],
    ) -> None:
        """Atomically apply ``fn`` to the history behind ``observation``.

        The engine calls this when a policy selected for ``observation`` is about to fire.
        ``fn`` checks the policy's cooldown and once-only status in the current history and
        records the intervention in its ``intervention_history``, ``cooldowns``, and
        ``emissions`` in one atomic step, so that concurrent events never apply one policy
        twice. The default applies ``fn`` to the state under ``observation.state_key``,
        starting from ``observation.state`` when that state has been removed meanwhile.
        Override it only when the history of one observation lives inside a larger state.
        """
        await store.update(
            observation.state_key,
            lambda current: fn(current if current is not None else observation.state),
        )


@dataclass(frozen=True, slots=True)
class ConsecutivePattern(Pattern):
    """Counts consecutive events that share one identity.

    The count grows while the same [identity][behaviorweave.BehaviorEvent.identity] repeats and
    restarts at 1 when a different identity arrives. Built-ins use it for repeated tool calls
    (same tool and arguments), repeated node executions, and repeated delegations.

    Attributes:
        pattern_id: Unique pattern identifier.
        event_types: Event types this pattern observes.
    """

    pattern_id: str
    event_types: frozenset[EventType]

    def __post_init__(self) -> None:
        _validate_pattern_id(self.pattern_id)
        object.__setattr__(self, "event_types", _event_types(self.event_types))

    def matches(self, event: BehaviorEvent) -> bool:
        """Return whether ``event`` has one of the configured event types."""
        return event.event_type in self.event_types

    async def observe(self, event: BehaviorEvent, store: BehaviorStateStore) -> PatternObservation:
        """Advance the consecutive-identity count for ``event``'s scope."""
        fingerprint = event.identity()
        label = _label(event)

        def step(current: BehaviorState | None) -> _Step:
            if current is not None and current.count and current.current_fingerprint == fingerprint:
                return _Step(current.count + 1, True)
            return _Step(1, False)

        return await _observe(
            self.pattern_id,
            event,
            store,
            _state_key(event.scope, self.pattern_id),
            fingerprint,
            step,
            lambda count: f"'{label}' occurred {count} consecutive {_times(count)}",
        )


@dataclass(frozen=True, slots=True)
class StreakPattern(Pattern):
    """Counts consecutive outcomes, restarting when a resetting outcome arrives.

    An event's outcome is its ``outcome`` field; a `retry` event without an outcome counts as
    [`Outcome.RETRY`][behaviorweave.Outcome.RETRY]. Outcomes in ``counts`` extend the streak,
    outcomes in ``resets`` restart it at zero, and other outcomes are ignored. Streaks are
    scope-wide: outcomes from different tools or nodes in one scope share a streak.

    Attributes:
        pattern_id: Unique pattern identifier.
        counts: Outcomes that extend the streak.
        resets: Outcomes that restart the streak at zero.
    """

    pattern_id: str
    counts: frozenset[Outcome]
    resets: frozenset[Outcome] = frozenset()

    def __post_init__(self) -> None:
        _validate_pattern_id(self.pattern_id)
        counts = _outcomes(self.counts)
        resets = _outcomes(self.resets)
        if not counts:
            raise PolicyConfigurationError("counts must contain at least one outcome")
        if counts & resets:
            raise PolicyConfigurationError("an outcome cannot both count toward and reset a streak")
        object.__setattr__(self, "counts", counts)
        object.__setattr__(self, "resets", resets)

    def matches(self, event: BehaviorEvent) -> bool:
        """Return whether ``event`` carries an outcome that counts toward or resets the streak."""
        outcome = _effective_outcome(event)
        return outcome is not None and (outcome in self.counts or outcome in self.resets)

    async def observe(self, event: BehaviorEvent, store: BehaviorStateStore) -> PatternObservation:
        """Extend, reset, or keep the streak for ``event``'s scope."""
        outcome = _effective_outcome(event)
        hit = outcome in self.counts
        reset = outcome in self.resets
        label = "/".join(sorted(item.value for item in self.counts))

        def step(current: BehaviorState | None) -> _Step:
            count = current.count if current is not None else 0
            if hit:
                return _Step(count + 1, count > 0)
            if reset:
                return _Step(0, False)
            return _Step(count, True)

        def describe(count: int) -> str:
            if count == 0:
                return f"{label} streak reset"
            return f"{count} consecutive {label} {'outcome' if count == 1 else 'outcomes'}"

        return await _observe(
            self.pattern_id,
            event,
            store,
            _state_key(event.scope, self.pattern_id),
            outcome.value if outcome is not None else event.event_type.value,
            step,
            describe,
        )


@dataclass(frozen=True, slots=True)
class OscillationPattern(Pattern):
    """Counts consecutive back-and-forth transitions between two identities.

    The count grows each time an event repeats the identity seen two events earlier while
    differing from the previous one: ``A, B, A`` is one transition back and ``A, B, A, B`` is
    two. Any other event restarts the count at zero. The built-in instance detects agents
    handing work back and forth.

    Attributes:
        pattern_id: Unique pattern identifier.
        event_types: Event types this pattern observes.
    """

    pattern_id: str
    event_types: frozenset[EventType]

    def __post_init__(self) -> None:
        _validate_pattern_id(self.pattern_id)
        object.__setattr__(self, "event_types", _event_types(self.event_types))

    def matches(self, event: BehaviorEvent) -> bool:
        """Return whether ``event`` has one of the configured event types."""
        return event.event_type in self.event_types

    async def observe(self, event: BehaviorEvent, store: BehaviorStateStore) -> PatternObservation:
        """Advance the oscillation count for ``event``'s scope."""
        fingerprint = event.identity()
        label = _label(event)

        def step(current: BehaviorState | None) -> _Step:
            if (
                current is not None
                and fingerprint == current.previous_fingerprint
                and fingerprint != current.current_fingerprint
            ):
                return _Step(current.count + 1, current.count > 0)
            return _Step(0, False)

        def describe(count: int) -> str:
            if count == 0:
                return "no oscillation"
            return f"{count} consecutive back-and-forth {_transitions(count)} (latest: '{label}')"

        return await _observe(
            self.pattern_id,
            event,
            store,
            _state_key(event.scope, self.pattern_id),
            fingerprint,
            step,
            describe,
        )


@dataclass(frozen=True, slots=True)
class FrequencyPattern(Pattern):
    """Counts every occurrence of each event identity within a scope.

    Unlike streaks, the count does not reset when other events arrive. Each identity has its
    own count and its own policy history, so policies on this pattern keep separate cooldowns
    and once-only records for every identity.

    Retention is bounded in two ways, both measured in event time:

    - ``expire_after``: an identity whose latest occurrence is at least this much older than
      the newest event the pattern has seen in the scope is forgotten;
    - ``max_identities``: the scope tracks at most this many identities; when a new one
      arrives, the least recently seen identity is evicted, ties going to the smallest
      identity.

    With either limit set, every identity of a scope is kept in one state, so each event,
    eviction, expiration, and policy decision is a single atomic
    [`BehaviorStateStore.update`][behaviorweave.BehaviorStateStore.update]. Workers sharing a
    store therefore never lose counts, revive evicted identities, or leave orphaned states,
    relying on nothing beyond the store's per-key atomicity. The state grows with the number
    of tracked identities, so keep ``max_identities`` close to what your policies need. A
    forgotten identity loses its count, cooldowns, and once-only history, and starts again at
    1 if it recurs. Redelivered events are recognized among the scope's most recent 256
    events of this pattern.

    With both limits set to ``None``, each identity has its own state, which is never
    forgotten except with its scope or by the store's own expiration.

    Attributes:
        pattern_id: Unique pattern identifier.
        event_types: Event types this pattern observes.
        expire_after: Idle time after which an identity is forgotten, or ``None`` to keep it
            until it is evicted.
        max_identities: Maximum identities tracked per scope, or ``None`` for no limit.
    """

    pattern_id: str
    event_types: frozenset[EventType]
    expire_after: timedelta | None = None
    max_identities: int | None = 256

    def __post_init__(self) -> None:
        _validate_pattern_id(self.pattern_id)
        object.__setattr__(self, "event_types", _event_types(self.event_types))
        _validate_duration("expire_after", self.expire_after, optional=True)
        _validate_limit("max_identities", self.max_identities, optional=True)

    def matches(self, event: BehaviorEvent) -> bool:
        """Return whether ``event`` has one of the configured event types."""
        return event.event_type in self.event_types

    async def observe(self, event: BehaviorEvent, store: BehaviorStateStore) -> PatternObservation:
        """Increment the occurrence count of ``event``'s identity in its scope."""
        fingerprint = f"{event.event_type.value}/{event.identity()}"
        label = _label(event)

        def describe(count: int) -> str:
            return f"'{label}' occurred {count} {_times(count)}"

        if not self._bounded:

            def step(current: BehaviorState | None) -> _Step:
                if current is None or current.count == 0:
                    return _Step(1, False)
                return _Step(current.count + 1, True)

            return await _observe(
                self.pattern_id,
                event,
                store,
                _state_key(event.scope, self.pattern_id, fingerprint),
                fingerprint,
                step,
                describe,
            )

        accepted = False

        def apply(current: BehaviorState | None) -> BehaviorState:
            nonlocal accepted
            if current is not None and event.event_id in current.seen_event_ids:
                accepted = False
                return current
            accepted = True
            return self._count(current, event, fingerprint)

        key = _state_key(event.scope, self.pattern_id)
        state = await store.update(key, apply)
        view = _identity_view(state, fingerprint, _tracked(state).get(fingerprint))
        return PatternObservation(
            pattern_id=self.pattern_id,
            scope=event.scope,
            fingerprint=fingerprint,
            state_key=key,
            count=view.count,
            accepted=accepted,
            state=view,
            reason=describe(view.count),
        )

    async def commit(
        self,
        observation: PatternObservation,
        store: BehaviorStateStore,
        fn: Callable[[BehaviorState], BehaviorState],
    ) -> None:
        """Apply ``fn`` to the history of the observed identity inside the scope's state."""
        if not self._bounded:
            await Pattern.commit(self, observation, store, fn)
            return
        fingerprint = observation.fingerprint

        def apply(current: BehaviorState | None) -> BehaviorState:
            tracked = _tracked(current)
            entry = tracked.get(fingerprint)
            if current is not None and entry is not None:
                base = _identity_view(current, fingerprint, entry)
            else:
                # The identity was forgotten meanwhile: decide on the observed history and keep
                # only the emission, so that a redelivery of the event replays the decision.
                base = observation.state
            updated = fn(base)
            known = set(base.emissions)
            added = tuple(item for item in updated.emissions if item not in known)
            if current is None:
                return BehaviorState(
                    pattern_id=self.pattern_id,
                    scope=observation.scope,
                    emissions=added,
                    version=1,
                )
            if entry is not None:
                tracked[fingerprint] = entry._replace(
                    history=updated.intervention_history, cooldowns=dict(updated.cooldowns)
                )
            return replace(
                current,
                emissions=(*current.emissions, *added)[-_EVENT_RETENTION:],
                metadata=_dump_tracked(tracked),
                version=current.version + 1,
            )

        await store.update(observation.state_key, apply)

    @property
    def _bounded(self) -> bool:
        return self.expire_after is not None or self.max_identities is not None

    def _count(
        self, current: BehaviorState | None, event: BehaviorEvent, fingerprint: str
    ) -> BehaviorState:
        """Count ``event`` for ``fingerprint``, then forget expired and excess identities."""
        tracked = _tracked(current)
        timestamp = _micros(event.timestamp)
        latest = current.last_seen if current is not None else None
        if latest is None or event.timestamp > latest:
            latest = event.timestamp
        if self.expire_after is not None:
            cutoff = _micros(latest) - _micros_of(self.expire_after)
            tracked = {key: entry for key, entry in tracked.items() if entry.last_seen > cutoff}
        entry = tracked.get(fingerprint)
        if entry is None:
            entry = _Tracked(1, timestamp, timestamp, 1)
        else:
            entry = entry._replace(
                count=entry.count + 1,
                last_seen=max(entry.last_seen, timestamp),
                events=entry.events + 1,
            )
        tracked[fingerprint] = entry
        if self.max_identities is not None and len(tracked) > self.max_identities:
            others = (key for key in tracked if key != fingerprint)
            excess = len(tracked) - self.max_identities
            for key in heapq.nsmallest(
                excess, others, key=lambda key: (tracked[key].last_seen, key)
            ):
                del tracked[key]
        seen = current.seen_event_ids if current is not None else ()
        return BehaviorState(
            pattern_id=self.pattern_id,
            scope=event.scope,
            count=len(tracked),
            last_seen=latest,
            previous_fingerprint=current.current_fingerprint if current is not None else None,
            current_fingerprint=fingerprint,
            event_count=current.event_count + 1 if current is not None else 1,
            seen_event_ids=(*seen[1 - _EVENT_RETENTION :], event.event_id),
            emissions=current.emissions if current is not None else (),
            metadata=_dump_tracked(tracked),
            version=current.version + 1 if current is not None else 1,
        )


class _Tracked(NamedTuple):
    """One identity tracked by a bounded `FrequencyPattern` scope; times in epoch microseconds."""

    count: int
    first_seen: int
    last_seen: int
    events: int
    history: tuple[str, ...] = ()
    cooldowns: Mapping[str, datetime] = EMPTY_MAP


def _tracked(state: BehaviorState | None) -> dict[str, _Tracked]:
    """The identities tracked by a bounded `FrequencyPattern` scope state."""
    raw = state.metadata.get("identities") if state is not None else None
    if not isinstance(raw, Mapping):
        return {}
    tracked: dict[str, _Tracked] = {}
    for identity, value in raw.items():
        try:
            count, first, last, events, history, cooldowns = value
            tracked[identity] = _Tracked(
                _int(count, 0),
                _int(first, 0),
                _int(last, 0),
                _int(events, 0),
                tuple(str(policy) for policy in history),
                {str(policy): _require_time(until) for policy, until in cooldowns.items()},
            )
        except (AttributeError, TypeError, ValueError):
            continue
    return tracked


def _dump_tracked(tracked: Mapping[str, _Tracked]) -> dict[str, object]:
    return {
        "identities": {
            identity: [
                entry.count,
                entry.first_seen,
                entry.last_seen,
                entry.events,
                list(entry.history),
                {policy: until.isoformat() for policy, until in entry.cooldowns.items()},
            ]
            for identity, entry in tracked.items()
        }
    }


def _identity_view(state: BehaviorState, fingerprint: str, entry: _Tracked | None) -> BehaviorState:
    """The history of one identity, as policies and the engine see it."""
    if entry is None:
        entry = _Tracked(0, 0, 0, 0)
        first_seen = last_seen = None
    else:
        first_seen, last_seen = _from_micros(entry.first_seen), _from_micros(entry.last_seen)
    return BehaviorState(
        pattern_id=state.pattern_id,
        scope=state.scope,
        count=entry.count,
        first_seen=first_seen,
        last_seen=last_seen,
        previous_fingerprint=state.previous_fingerprint,
        current_fingerprint=fingerprint,
        event_count=entry.events,
        intervention_history=entry.history,
        cooldowns=entry.cooldowns,
        seen_event_ids=state.seen_event_ids,
        emissions=state.emissions,
        version=state.version,
    )


@dataclass(frozen=True, slots=True)
class SlidingWindowPattern(Pattern):
    """Counts matching events inside a sliding window of time, of events, or both.

    Every event of one of ``event_types`` enters the window; it is a *hit* when ``outcomes``
    is empty or its outcome is one of ``outcomes`` (a `retry` event without an outcome counts
    as [`Outcome.RETRY`][behaviorweave.Outcome.RETRY]). The count is the number of hits in the
    window, so ``event_types={OUTCOME}``, ``outcomes={FAILURE}``, and ``duration=5 minutes``
    counts failures in the last five minutes, while adding ``size=10`` counts failures among
    the last ten outcomes within that time.

    The window is anchored at the scope's latest event time, never the wall clock, and is
    half-open: an entry exactly ``duration`` older than the latest event has left the window.
    A late event is placed by its timestamp: it is counted if it falls inside the window and
    ignored otherwise. Windows are scope-wide, like streaks.

    The window keeps at most ``max_entries`` events, so a time window whose traffic exceeds
    it counts only the newest ``max_entries`` events; size it above the largest threshold you
    use.

    Attributes:
        pattern_id: Unique pattern identifier.
        event_types: Event types that enter the window.
        outcomes: Outcomes that count as hits; empty counts every event.
        duration: Length of the time window, or ``None`` for a window of ``size`` events only.
        size: Number of most recent events in the window, or ``None`` for a time window only.
        max_entries: Hard limit on the events retained per scope.
    """

    pattern_id: str
    event_types: frozenset[EventType]
    outcomes: frozenset[Outcome] = frozenset()
    duration: timedelta | None = None
    size: int | None = None
    max_entries: int = 256

    def __post_init__(self) -> None:
        _validate_pattern_id(self.pattern_id)
        object.__setattr__(self, "event_types", _event_types(self.event_types))
        object.__setattr__(self, "outcomes", _outcomes(self.outcomes))
        _validate_duration("duration", self.duration, optional=True)
        _validate_limit("size", self.size, optional=True)
        _validate_limit("max_entries", self.max_entries, optional=False)
        if self.duration is None and self.size is None:
            raise PolicyConfigurationError("set duration, size, or both")
        if self.size is not None and self.size > self.max_entries:
            raise PolicyConfigurationError("size cannot exceed max_entries")

    def matches(self, event: BehaviorEvent) -> bool:
        """Return whether ``event`` has one of the configured event types."""
        return event.event_type in self.event_types

    async def observe(self, event: BehaviorEvent, store: BehaviorStateStore) -> PatternObservation:
        """Add ``event`` to its scope's window and count the hits inside it."""
        hit = not self.outcomes or _effective_outcome(event) in self.outcomes
        timestamp = _micros(event.timestamp)
        label = _window_label(self.event_types, self.outcomes)
        span = _window_span(self.duration, self.size)

        def step(current: BehaviorState | None) -> _Step:
            entries = _window(current)
            bisect.insort(entries, (timestamp, int(hit)), key=_entry_key)
            entries = entries[-self.max_entries :]
            if self.duration is not None:
                cutoff = entries[-1][0] - _micros_of(self.duration)
                entries = entries[bisect.bisect_right(entries, cutoff, key=_entry_key) :]
            if self.size is not None:
                entries = entries[-self.size :]
            count = sum(flag for _, flag in entries)
            previous = current.count if current is not None else 0
            return _Step(
                count,
                previous > 0 and count > 0,
                {"window": [list(entry) for entry in entries]},
            )

        return await _observe(
            self.pattern_id,
            event,
            store,
            _state_key(event.scope, self.pattern_id),
            event.identity(),
            step,
            lambda count: f"{count} {label} in the last {span}",
        )


@dataclass(frozen=True, slots=True)
class InactivityPattern(Pattern):
    """Counts how many ``timeout`` periods have passed in a scope without progress.

    A *progress* event has one of ``progress_types`` and, when ``progress_outcomes`` is set,
    one of those outcomes. Every event in the scope is observed, so the count is
    ``floor((latest event time - latest progress time) / timeout)``: 0 while the scope is
    making progress, 1 once a full timeout has passed without progress, and so on. Before the
    first progress event, the first event observed in the scope is the baseline. A late event
    never moves either time backwards.

    Patterns evaluate only when events arrive, so a silent scope is not detected on its own:
    have the host send [`BehaviorEvent.heartbeat`][behaviorweave.BehaviorEvent.heartbeat]
    events, for example from a periodic task. A policy on this pattern fires on every event
    while the count is at or above its threshold; give it a ``cooldown`` or ``once_only``.

    Attributes:
        pattern_id: Unique pattern identifier.
        timeout: Time without progress that counts as one inactive period.
        progress_types: Event types that count as progress.
        progress_outcomes: Outcomes that progress events must carry; empty accepts any.
    """

    pattern_id: str
    timeout: timedelta
    progress_types: frozenset[EventType]
    progress_outcomes: frozenset[Outcome] = frozenset()

    def __post_init__(self) -> None:
        _validate_pattern_id(self.pattern_id)
        _validate_duration("timeout", self.timeout, optional=False)
        object.__setattr__(self, "progress_types", _event_types(self.progress_types))
        object.__setattr__(self, "progress_outcomes", _outcomes(self.progress_outcomes))

    def matches(self, event: BehaviorEvent) -> bool:  # noqa: ARG002 - every event counts
        """Return ``True``: every event shows whether the scope is still making progress."""
        return True

    def is_progress(self, event: BehaviorEvent) -> bool:
        """Return whether ``event`` counts as progress."""
        return event.event_type in self.progress_types and (
            not self.progress_outcomes or _effective_outcome(event) in self.progress_outcomes
        )

    async def observe(self, event: BehaviorEvent, store: BehaviorStateStore) -> PatternObservation:
        """Update the scope's latest progress and event times and count inactive periods."""
        timestamp = _micros(event.timestamp)
        progress = self.is_progress(event)
        timeout = _micros_of(self.timeout)

        def step(current: BehaviorState | None) -> _Step:
            metadata = current.metadata if current is not None else {}
            last_progress = _int(metadata.get("last_progress"), timestamp)
            reference = max(_int(metadata.get("reference"), timestamp), timestamp)
            if progress:
                last_progress = max(last_progress, timestamp)
            count = (reference - last_progress) // timeout
            previous = current.count if current is not None else 0
            return _Step(
                count,
                previous > 0 and count > 0,
                {"last_progress": last_progress, "reference": reference},
            )

        def describe(count: int) -> str:
            if count == 0:
                return "progressing"
            return f"no progress for {count} x {_duration_text(self.timeout)}"

        return await _observe(
            self.pattern_id,
            event,
            store,
            _state_key(event.scope, self.pattern_id),
            "progress" if progress else "inactive",
            step,
            describe,
        )


async def _observe(
    pattern_id: str,
    event: BehaviorEvent,
    store: BehaviorStateStore,
    key: str,
    fingerprint: str,
    step: Callable[[BehaviorState | None], _Step],
    describe: Callable[[int], str],
) -> PatternObservation:
    accepted = False

    def apply(current: BehaviorState | None) -> BehaviorState:
        nonlocal accepted
        if current is not None and event.event_id in current.seen_event_ids:
            accepted = False
            return current
        accepted = True
        return _advance(current, pattern_id, event, fingerprint, step(current))

    state = await store.update(key, apply)
    return PatternObservation(
        pattern_id=pattern_id,
        scope=event.scope,
        fingerprint=fingerprint,
        state_key=key,
        count=state.count,
        accepted=accepted,
        state=state,
        reason=describe(state.count),
    )


def _advance(
    current: BehaviorState | None,
    pattern_id: str,
    event: BehaviorEvent,
    fingerprint: str,
    step: _Step,
) -> BehaviorState:
    timestamp = event.timestamp
    count = step.count
    if current is None:
        return BehaviorState(
            pattern_id=pattern_id,
            scope=event.scope,
            count=count,
            first_seen=timestamp if count else None,
            last_seen=timestamp,
            current_fingerprint=fingerprint,
            event_count=1,
            seen_event_ids=(event.event_id,),
            metadata=step.metadata if step.metadata is not None else {},
            version=1,
        )
    if count == 0:
        first_seen = None
    elif step.continues:
        first_seen = current.first_seen
    else:
        first_seen = timestamp
    last_seen = current.last_seen
    return BehaviorState(
        pattern_id=pattern_id,
        scope=current.scope,
        count=count,
        first_seen=first_seen,
        last_seen=timestamp if last_seen is None or timestamp > last_seen else last_seen,
        previous_fingerprint=current.current_fingerprint,
        current_fingerprint=fingerprint,
        event_count=current.event_count + 1,
        intervention_history=current.intervention_history,
        cooldowns=current.cooldowns,
        seen_event_ids=(*current.seen_event_ids[1 - _EVENT_RETENTION :], event.event_id),
        emissions=current.emissions,
        metadata=step.metadata if step.metadata is not None else current.metadata,
        version=current.version + 1,
    )


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def _micros(moment: datetime) -> int:
    """Exact microseconds since the Unix epoch, independent of the datetime's time zone."""
    return (moment - _EPOCH) // _MICROSECOND


def _micros_of(duration: timedelta) -> int:
    return duration // _MICROSECOND


def _from_micros(value: int) -> datetime:
    return _EPOCH + timedelta(microseconds=value)


def _int(value: object, default: int) -> int:
    if type(value) is int:
        return value
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _entry_key(entry: tuple[int, int]) -> int:
    return entry[0]


def _window(state: BehaviorState | None) -> list[tuple[int, int]]:
    """Retained `SlidingWindowPattern` entries of a scope, oldest first."""
    raw = state.metadata.get("window") if state is not None else None
    if not isinstance(raw, Sequence):
        return []
    return [
        (_int(entry[0], 0), 1 if entry[1] else 0)
        for entry in raw
        if isinstance(entry, Sequence) and len(entry) == 2
    ]


def _validate_duration(name: str, value: object, *, optional: bool) -> None:
    if value is None and optional:
        return
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise PolicyConfigurationError(f"{name} must be a positive timedelta")


def _validate_limit(name: str, value: object, *, optional: bool) -> None:
    if value is None and optional:
        return
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise PolicyConfigurationError(f"{name} must be a positive integer")


def _window_label(event_types: frozenset[EventType], outcomes: frozenset[Outcome]) -> str:
    names = outcomes or event_types
    return "/".join(sorted(item.value for item in names)) + " events"


def _window_span(duration: timedelta | None, size: int | None) -> str:
    parts = []
    if size is not None:
        parts.append(f"{size} events")
    if duration is not None:
        parts.append(_duration_text(duration))
    return " and ".join(parts)


def _duration_text(duration: timedelta) -> str:
    return f"{duration.total_seconds():g}s"


def _state_key(*parts: str) -> str:
    # Length prefixes keep keys unambiguous whatever characters scopes or identities contain.
    return "/".join(f"{len(part)}:{part}" for part in parts)


def _validate_pattern_id(pattern_id: object) -> None:
    if not isinstance(pattern_id, str) or not pattern_id.strip():
        raise PolicyConfigurationError("pattern_id must be a non-empty string")


def _event_types(values: Iterable[EventType | str]) -> frozenset[EventType]:
    try:
        types = frozenset(EventType(value) for value in values)
    except ValueError as exc:
        raise PolicyConfigurationError(f"unknown event type: {exc}") from None
    if not types:
        raise PolicyConfigurationError("event_types must contain at least one event type")
    return types


def _outcomes(values: Iterable[Outcome | str]) -> frozenset[Outcome]:
    try:
        return frozenset(Outcome(value) for value in values)
    except ValueError as exc:
        raise PolicyConfigurationError(f"unknown outcome: {exc}") from None


def _effective_outcome(event: BehaviorEvent) -> Outcome | None:
    if event.outcome is not None:
        return event.outcome
    return Outcome.RETRY if event.event_type is EventType.RETRY else None


def _label(event: BehaviorEvent) -> str:
    if event.event_type is EventType.TOOL_CALL and event.tool_name:
        return event.tool_name
    return event.identity()


def _times(count: int) -> str:
    return "time" if count == 1 else "times"


def _transitions(count: int) -> str:
    return "transition" if count == 1 else "transitions"


_BUILT_IN_PATTERNS: tuple[Pattern, ...] = (
    ConsecutivePattern("repeated_tool_call", frozenset({EventType.TOOL_CALL})),
    ConsecutivePattern("repeated_node_execution", frozenset({EventType.NODE_EXECUTION})),
    StreakPattern(
        "failure_streak", counts=frozenset({Outcome.FAILURE}), resets=frozenset({Outcome.SUCCESS})
    ),
    StreakPattern(
        "retry_streak", counts=frozenset({Outcome.RETRY}), resets=frozenset({Outcome.SUCCESS})
    ),
    StreakPattern(
        "success_streak",
        counts=frozenset({Outcome.SUCCESS}),
        resets=frozenset({Outcome.FAILURE, Outcome.RETRY}),
    ),
    ConsecutivePattern("delegation_streak", frozenset({EventType.DELEGATION})),
    OscillationPattern("oscillation", frozenset({EventType.AGENT_HANDOFF, EventType.DELEGATION})),
    FrequencyPattern("event_frequency", frozenset(EventType) - {EventType.HEARTBEAT}),
)


def built_in_patterns() -> tuple[Pattern, ...]:
    """Return the standard patterns used when an engine is created without ``patterns``.

    | Pattern ID | Detects |
    | --- | --- |
    | `repeated_tool_call` | Consecutive calls to the same tool with the same arguments. |
    | `repeated_node_execution` | Consecutive executions of the same graph node. |
    | `failure_streak` | Consecutive failures; reset by a success. |
    | `retry_streak` | Consecutive retries; reset by a success. |
    | `success_streak` | Consecutive successes; reset by a failure or retry. |
    | `delegation_streak` | Consecutive delegations to the same agent. |
    | `oscillation` | Handoffs or delegations bouncing back and forth between two agents. |
    | `event_frequency` | Total occurrences of each event identity. |
    """
    return _BUILT_IN_PATTERNS
