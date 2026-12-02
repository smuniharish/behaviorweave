# Patterns

A pattern answers *what is happening*. It matches events, advances its own scoped state
atomically, and reports a count. Patterns never decide what to do; [policies](policies.md)
do.

## Built-in patterns

The engine provides these patterns by default. Only patterns referenced by at least one
policy are evaluated, so unused patterns cost nothing and keep no state.

| Pattern ID | Class | Observes | Count means |
| --- | --- | --- | --- |
| `repeated_tool_call` | `ConsecutivePattern` | `tool_call` | Consecutive calls with the same tool and arguments. |
| `repeated_node_execution` | `ConsecutivePattern` | `node_execution` | Consecutive executions of the same node. |
| `failure_streak` | `StreakPattern` | events with an outcome | Consecutive failures; a success resets it. |
| `retry_streak` | `StreakPattern` | events with an outcome, `retry` events | Consecutive retries; a success resets it. |
| `success_streak` | `StreakPattern` | events with an outcome | Consecutive successes; a failure or retry resets it. |
| `delegation_streak` | `ConsecutivePattern` | `delegation` | Consecutive delegations to the same agent. |
| `oscillation` | `OscillationPattern` | `agent_handoff`, `delegation` | Consecutive back-and-forth transitions between two agents. |
| `event_frequency` | `FrequencyPattern` | all event types | Total occurrences of each identity in the scope. |

![How each pattern family counts the same kind of sequence](../../assets/diagrams/pattern-semantics.png)

## Pattern families

**Consecutive.** The count grows while the same [identity](events.md#identity-and-fingerprints)
repeats and restarts at 1 when a different identity arrives.

**Streak.** The count grows with each outcome in `counts`, restarts at 0 on an outcome in
`resets`, and ignores everything else. Streaks are scope-wide: failures of different tools in
one conversation form one failure streak. A `retry` event without an explicit outcome counts
as a retry, so retry signals from adapters and outcome events combine into one streak.

**Oscillation.** The count grows each time an event returns to the identity seen two events
earlier while differing from the previous one. `A, B, A` is one transition back; `A, B, A, B`
is two. Any other event resets the count to 0.

**Frequency.** The count is the number of times an identity has occurred in the scope,
tracked separately per identity and event type. It never resets on its own, but its memory is
bounded: see [Frequency retention](#frequency-retention).

**Sliding window.** The count is the number of matching events inside a moving window of
time, of events, or both. Events leave the window as it moves, so the count goes down as
well as up. See [Time-based patterns](#time-based-patterns).

**Inactivity.** The count is the number of full timeout periods since the scope last made
progress. See [Time-based patterns](#time-based-patterns).

These are different questions. "Three failures in a row" is a streak, "three failures in
total" is a frequency, "three failures in the last five minutes" is a time window, "three
failures among the last ten outcomes" is an event window, and "nothing has succeeded for ten
minutes" is inactivity.

```python
from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    EventType,
    InterventionType,
    PolicyRule,
)

engine = BehaviorEngine(
    policies=[
        PolicyRule("ping-pong", "oscillation", 2, InterventionType.WARNING)
    ]
)
hops = [
    ("triage", "billing"),
    ("billing", "triage"),
    ("triage", "billing"),
    ("billing", "triage"),
]
kinds = [
    (
        await engine.process(
            BehaviorEvent(
                EventType.AGENT_HANDOFF, scope="s", agent_name=a, target_agent=b
            )
        )
    ).intervention.kind.value
    for a, b in hops
]
print(kinds)  # ['noop', 'noop', 'noop', 'warning']
```

## Frequency retention

A frequency pattern keeps one counter per identity, and tool-call identities include the
argument fingerprint, so a long-lived scope with high-cardinality arguments would otherwise
grow without limit. [`FrequencyPattern`](../../api/index.md#behaviorweave.FrequencyPattern)
therefore keeps at most `max_identities` identities per scope (256 by default). When a new
identity would exceed the limit, the least recently seen identity is evicted (ties are broken
by identity, so eviction is deterministic). Set `expire_after` to also forget an identity
after a period without occurrences, measured in event time relative to the newest event in
the scope. A forgotten identity loses its count, cooldowns, and once-only history; if it
occurs again, it starts counting from 1.

With a limit or an expiry, all identities of a scope live in **one** state, and every event
updates it with a single atomic store update. Counting, eviction, and expiry therefore stay
consistent when several processes share a store: no count is lost, no evicted identity is
resurrected, and no state is orphaned, on any store that meets the `update` contract. Event
IDs are deduplicated across the whole scope. The state's size grows with the limit, and so
does the cost of each update (see [benchmarks](../../benchmarks.md)), so keep the limit near
the number of identities a policy must remember. With `max_identities=None` and no
`expire_after`, each identity has its own state and the number of states is unbounded.

```python
from datetime import UTC, datetime, timedelta

from behaviorweave import FrequencyPattern

calls = FrequencyPattern(
    "calls",
    frozenset({EventType.TOOL_CALL}),
    max_identities=1000,
    expire_after=timedelta(hours=1),
)
```

Choose the limit above the number of distinct identities a policy must remember at once:
eviction and expiry reset an identity's count, which can delay a policy on that identity.
The built-in `event_frequency` pattern uses the defaults. Releasing a scope with
`expire_scope` removes everything at once.

## Time-based patterns

[`SlidingWindowPattern`](../../api/index.md#behaviorweave.SlidingWindowPattern) counts
*hits* in a window: events of the configured types whose outcome is in `outcomes` (every
event when `outcomes` is empty). Set `duration` for a time window, `size` for the last *n*
events, or both. This one escalates on three failures within five minutes:

```python
from behaviorweave import Outcome, SlidingWindowPattern

T0 = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
burst = SlidingWindowPattern(
    "failure_burst",
    frozenset({EventType.OUTCOME}),
    outcomes=frozenset({Outcome.FAILURE}),
    duration=timedelta(minutes=5),
)
engine = BehaviorEngine(
    patterns=[burst],
    policies=[
        PolicyRule("page", "failure_burst", 3, InterventionType.ESCALATE)
    ],
)


def failure(minute: int) -> BehaviorEvent:
    return BehaviorEvent.outcome_event(
        Outcome.FAILURE,
        scope="worker",
        timestamp=T0 + timedelta(minutes=minute),
    )


kinds = [
    (await engine.process(failure(minute))).intervention.kind.value
    for minute in (0, 4, 9, 10, 11)
]
print(kinds)  # ['noop', 'noop', 'noop', 'noop', 'escalate']
```

The failure at minute 9 has left the first one behind: the window ending at 9 starts after
minute 4, so only two failures are inside it. By minute 11, minutes 9, 10, and 11 are.

[`InactivityPattern`](../../api/index.md#behaviorweave.InactivityPattern) observes every
event in the scope and counts how many `timeout` periods have passed since the last
*progress* event (one of `progress_types`, optionally limited to `progress_outcomes`).
Patterns evaluate only when an event arrives, so a silent scope is detected only if the host
reports [`heartbeat`](../../api/index.md#behaviorweave.BehaviorEvent.heartbeat) events, for
example from a periodic task:

```python
from behaviorweave import InactivityPattern

stalled = InactivityPattern(
    "stalled",
    timeout=timedelta(minutes=10),
    progress_types=frozenset({EventType.OUTCOME}),
    progress_outcomes=frozenset({Outcome.SUCCESS}),
)
engine = BehaviorEngine(
    patterns=[stalled],
    policies=[
        PolicyRule(
            "stall",
            "stalled",
            1,
            InterventionType.WARNING,
            cooldown=timedelta(minutes=30),
        )
    ],
)
done = BehaviorEvent.outcome_event(Outcome.SUCCESS, scope="job", timestamp=T0)
await engine.process(done)
beat = BehaviorEvent.heartbeat(
    scope="job", timestamp=T0 + timedelta(minutes=12)
)
print((await engine.process(beat)).intervention.kind.value)  # warning
```

A policy on an inactivity pattern matches on every event while the scope stays inactive;
give it a `cooldown` or `once_only` so it does not repeat on every heartbeat.

Time semantics shared by both patterns:

- **Event time, not wall-clock time.** Windows and timeouts are measured from event
  timestamps, which are always timezone-aware, so replays and tests are deterministic.
- **Half-open windows.** An entry exactly `duration` older than the newest event has left the
  window.
- **Late events.** An event older than the newest one is placed by its timestamp: counted if
  it falls inside the current window, ignored otherwise. It never moves the window or the
  inactivity reference backwards.
- **Duplicates.** A redelivered `event_id` is not counted again.
- **Bounded state.** A window keeps at most `max_entries` events per scope (256 by default);
  inactivity keeps two timestamps.

## Configuring your own instances

The pattern classes are public. Instantiate them with your own IDs and event types, and pass
them to the engine together with any built-ins you still need:

```python
from behaviorweave import (
    ConsecutivePattern,
    OscillationPattern,
    built_in_patterns,
)

node_ping_pong = OscillationPattern(
    "node_ping_pong", frozenset({EventType.NODE_EXECUTION})
)
engine = BehaviorEngine(
    patterns=[*built_in_patterns(), node_ping_pong],
    policies=[
        PolicyRule("node-loop", "node_ping_pong", 3, InterventionType.REDIRECT)
    ],
)
```

Passing `patterns=[...]` replaces the built-in set; passing an empty list provides no
patterns at all. To write a detector from scratch, implement the
[`Pattern`](../../api/index.md#behaviorweave.Pattern) ABC; see [Custom patterns](../how-to/custom-patterns.md).

## Deterministic by design

Fingerprints are structural, not semantic: `search("pressure drift")` and
`search("drift in pressure")` are different calls. This keeps every decision reproducible
and explainable. If your application needs looser matching, normalize arguments before
reporting the event or set an explicit `fingerprint`.
