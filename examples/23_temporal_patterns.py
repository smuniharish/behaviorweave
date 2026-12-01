"""Detect failure bursts and stalled work with time-based patterns.

A payment worker reports each attempt's outcome. A ``SlidingWindowPattern`` counts failures in
the last five minutes, so three failures close together escalate while the same failures
spread over an hour do not. An ``InactivityPattern`` counts ten-minute periods without a
successful payment; patterns evaluate only when events arrive, so the host sends heartbeats
while the worker is quiet. Each event carries its own timestamp: windows follow event time,
a late event that falls outside the window is ignored, and a redelivered event is not counted
again.

The job needs no model or service.

Run:
    uv sync --group examples
    uv run python examples/23_temporal_patterns.py
"""

import asyncio
from datetime import UTC, datetime, timedelta

from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    EventType,
    InactivityPattern,
    InterventionType,
    Outcome,
    PolicyRule,
    SlidingWindowPattern,
)

SCOPE = "payment-worker"
START = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)

failure_burst = SlidingWindowPattern(
    "failure_burst",
    frozenset({EventType.OUTCOME}),
    outcomes=frozenset({Outcome.FAILURE}),
    duration=timedelta(minutes=5),
)
stalled = InactivityPattern(
    "stalled",
    timeout=timedelta(minutes=10),
    progress_types=frozenset({EventType.OUTCOME}),
    progress_outcomes=frozenset({Outcome.SUCCESS}),
)
engine = BehaviorEngine(
    patterns=[failure_burst, stalled],
    policies=[
        PolicyRule(
            "burst",
            "failure_burst",
            3,
            InterventionType.ESCALATE,
            message="Three payment failures within five minutes: page the on-call engineer.",
        ),
        PolicyRule(
            "stall",
            "stalled",
            1,
            InterventionType.WARNING,
            cooldown=timedelta(minutes=10),
            message="No successful payment for ten minutes.",
        ),
    ],
)


def outcome(outcome: Outcome, minute: int) -> BehaviorEvent:
    return BehaviorEvent.outcome_event(
        outcome,
        scope=SCOPE,
        timestamp=START + timedelta(minutes=minute),
        event_id=f"{SCOPE}:{outcome.value}:{minute}",
    )


def heartbeat(minute: int) -> BehaviorEvent:
    return BehaviorEvent.heartbeat(
        scope=SCOPE, timestamp=START + timedelta(minutes=minute), event_id=f"{SCOPE}:hb:{minute}"
    )


TIMELINE = [
    ("payment succeeded", outcome(Outcome.SUCCESS, 0)),
    ("payment failed", outcome(Outcome.FAILURE, 1)),
    ("payment failed", outcome(Outcome.FAILURE, 3)),
    ("payment failed", outcome(Outcome.FAILURE, 5)),
    ("redelivered", outcome(Outcome.FAILURE, 5)),
    ("heartbeat", heartbeat(7)),
    ("heartbeat", heartbeat(12)),
    ("heartbeat", heartbeat(14)),
    ("payment succeeded", outcome(Outcome.SUCCESS, 15)),
    ("payment failed", outcome(Outcome.FAILURE, 16)),
    ("late failure", outcome(Outcome.FAILURE, 4)),
]


async def main() -> None:
    async with engine:
        for label, event in TIMELINE:
            decision = await engine.process(event)
            intervention = decision.intervention
            line = f"{event.timestamp:%H:%M} {label:<18} -> {intervention.kind}"
            if decision.duplicate:
                line += " (duplicate, not counted)"
            elif decision.actionable:
                line += f": {intervention.message}"
            print(line)


if __name__ == "__main__":
    asyncio.run(main())
