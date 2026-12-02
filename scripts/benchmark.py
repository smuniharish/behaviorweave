"""Measure BehaviorWeave's engine throughput and memory footprint.

Prints one JSON object: the median events per second for a typical two-policy engine
processing tool calls across many scopes; the stored state count and traced peak memory
after a stream of tool calls whose arguments never repeat; and, for a ``FrequencyPattern``
kept at its ``max_identities`` limit, the per-event latency percentiles, the stored state
count, and the size of its serialized state.

Usage:
    uv run python scripts/benchmark.py [--events N] [--repeats N]
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import statistics
import time
import tracemalloc

from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    EventType,
    FrequencyPattern,
    InMemoryBehaviorStateStore,
    InterventionType,
    PolicyRule,
)


def engine() -> BehaviorEngine:
    """Return the engine under test: a nudge-then-stop ladder on repeated tool calls."""
    return BehaviorEngine(
        policies=[
            PolicyRule("nudge", "repeated_tool_call", 3, InterventionType.NUDGE),
            PolicyRule("stop", "repeated_tool_call", 6, InterventionType.STOP),
        ]
    )


async def throughput(events: int, repeats: int) -> float:
    """Return the median events per second over ``repeats`` runs of ``events`` tool calls."""
    stream = [
        BehaviorEvent.tool_call(
            "get_alarm", {"machine": f"ETCH-{i % 3}"}, scope=f"thread-{i % 100}"
        )
        for i in range(events)
    ]
    rates = []
    for _ in range(repeats):
        subject = engine()
        gc.collect()
        started = time.perf_counter()
        for event in stream:
            await subject.process(event)
        rates.append(events / (time.perf_counter() - started))
    return statistics.median(rates)


async def memory(events: int) -> tuple[int, float]:
    """Return the stored state count and peak traced megabytes for unique-argument calls."""
    subject = engine()
    stream = [
        BehaviorEvent.tool_call("search", {"query": f"q-{i}", "page": i}, scope="thread-1")
        for i in range(events)
    ]
    gc.collect()
    tracemalloc.start()
    for event in stream:
        await subject.process(event)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    # The in-memory store has no public size API, so count its private table.
    states = len(getattr(subject.store, "_states", {}))
    return states, peak / 1_000_000


async def frequency(events: int, limit: int) -> dict[str, float]:
    """Return latency and retention figures for a frequency pattern at its identity limit."""
    store = InMemoryBehaviorStateStore()
    subject = BehaviorEngine(
        policies=[PolicyRule("nudge", "freq", 3, InterventionType.NUDGE)],
        patterns=[FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=limit)],
        state_store=store,
    )
    stream = [
        BehaviorEvent.tool_call("search", {"query": f"q-{i % (limit * 4)}"}, scope="thread-1")
        for i in range(events)
    ]
    latencies = []
    for event in stream:
        started = time.perf_counter()
        await subject.process(event)
        latencies.append((time.perf_counter() - started) * 1000)
    latencies.sort()
    # The in-memory store has no public size API, so read its private table.
    states = getattr(store, "_states", {})
    size = max((len(state.to_json()) for state, _ in states.values()), default=0)
    return {
        "frequency_limit": limit,
        "frequency_p50_ms": round(latencies[len(latencies) // 2], 3),
        "frequency_p99_ms": round(latencies[int(len(latencies) * 0.99)], 3),
        "frequency_states": len(states),
        "frequency_state_kb": round(size / 1000, 1),
    }


def main(argv: list[str] | None = None) -> int:
    """Run the benchmark and print its results as JSON."""
    parser = argparse.ArgumentParser(description="Measure engine throughput and memory.")
    parser.add_argument("--events", type=int, default=20_000, help="events per run")
    parser.add_argument("--repeats", type=int, default=5, help="throughput runs (median)")
    parser.add_argument("--identities", type=int, default=256, help="frequency identity limit")
    arguments = parser.parse_args(argv)
    states, peak = asyncio.run(memory(arguments.events))
    result = {
        "events_per_second": round(asyncio.run(throughput(arguments.events, arguments.repeats))),
        "unique_argument_states": states,
        "unique_argument_peak_mb": round(peak, 2),
        **asyncio.run(frequency(arguments.events, arguments.identities)),
    }
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
