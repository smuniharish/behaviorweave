"""The reference PostgreSQL and Redis state stores in ``examples/`` honor the store contract.

They run against live services. Set ``BEHAVIORWEAVE_POSTGRES_URL`` and
``BEHAVIORWEAVE_REDIS_URL`` to enable them; CI provides both.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Coroutine
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    BehaviorState,
    BehaviorStateStore,
    EventType,
    FrequencyPattern,
    InterventionType,
    PolicyRule,
    StateStoreError,
)
from behaviorweave.patterns import _state_key, _tracked
from behaviorweave.testing import BehaviorStateStoreContract

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))

POSTGRES_URL = os.environ.get("BEHAVIORWEAVE_POSTGRES_URL")
REDIS_URL = os.environ.get("BEHAVIORWEAVE_REDIS_URL")

needs_postgres = pytest.mark.skipif(not POSTGRES_URL, reason="set BEHAVIORWEAVE_POSTGRES_URL")
needs_redis = pytest.mark.skipif(not REDIS_URL, reason="set BEHAVIORWEAVE_REDIS_URL")


def _run(scenario: Coroutine[Any, Any, None]) -> None:
    # psycopg's async driver needs a selector event loop on Windows.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(scenario, loop_factory=loop_factory)


async def _postgres(**options: Any) -> BehaviorStateStore:
    from postgres_state_store import PostgresBehaviorStateStore

    assert POSTGRES_URL is not None
    store = await PostgresBehaviorStateStore.connect(POSTGRES_URL, **options)
    await store.truncate()
    return store


async def _redis(**options: Any) -> BehaviorStateStore:
    from redis_state_store import RedisBehaviorStateStore

    assert REDIS_URL is not None
    store = await RedisBehaviorStateStore.connect(REDIS_URL, **options)
    await store.truncate()
    return store


@needs_postgres
class TestPostgresStoreContract(BehaviorStateStoreContract):
    async def make_store(self) -> BehaviorStateStore:
        return await _postgres()

    def run_scenario(self, scenario: Coroutine[Any, Any, None]) -> None:
        _run(scenario)


@needs_redis
class TestRedisStoreContract(BehaviorStateStoreContract):
    async def make_store(self) -> BehaviorStateStore:
        return await _redis()

    def run_scenario(self, scenario: Coroutine[Any, Any, None]) -> None:
        _run(scenario)


def _expiry_scenario(factory: Any) -> Coroutine[Any, Any, None]:
    async def scenario() -> None:
        store = await factory(ttl=timedelta(milliseconds=500))
        try:
            await store.put("expiring", BehaviorState(pattern_id="p", scope="s"))
            assert await store.get("expiring") is not None
            await asyncio.sleep(1.2)
            assert await store.get("expiring") is None
            updated = await store.update(
                "expiring",
                lambda current: BehaviorState(
                    pattern_id="p", scope="s", count=0 if current is None else current.count + 1
                ),
            )
            assert updated.count == 0
        finally:
            await store.close()

    return scenario()


@needs_postgres
def test_postgres_states_expire() -> None:
    _run(_expiry_scenario(_postgres))


@needs_redis
def test_redis_states_expire() -> None:
    _run(_expiry_scenario(_redis))


@pytest.mark.parametrize(
    "factory",
    [pytest.param(_postgres, marks=needs_postgres), pytest.param(_redis, marks=needs_redis)],
)
def test_ttl_must_be_positive(factory: Any) -> None:
    with pytest.raises(StateStoreError, match="ttl must be a positive timedelta"):
        _run(factory(ttl=timedelta(0)))


@pytest.mark.parametrize(
    "factory",
    [pytest.param(_postgres, marks=needs_postgres), pytest.param(_redis, marks=needs_redis)],
)
def test_independent_clients_serialize_updates(factory: Any) -> None:
    async def scenario() -> None:
        first, second = await factory(), await factory()
        try:

            def advance(current: BehaviorState | None) -> BehaviorState:
                state = current or BehaviorState(pattern_id="p", scope="replicas")
                return replace(state, count=state.count + 1)

            await asyncio.gather(
                *(
                    client.update("replica-race", advance)
                    for _ in range(16)
                    for client in (first, second)
                )
            )
            stored = await first.get("replica-race")
            assert stored is not None
            assert stored.count == 32
        finally:
            await first.close()
            await second.close()

    _run(scenario())


@pytest.mark.parametrize(
    "factory",
    [pytest.param(_postgres, marks=needs_postgres), pytest.param(_redis, marks=needs_redis)],
)
def test_frequency_is_consistent_across_application_instances(factory: Any) -> None:
    """Two engines with their own clients share one backend, as separate processes would."""
    from support import at

    limit = 8

    def engine(store: BehaviorStateStore) -> BehaviorEngine:
        return BehaviorEngine(
            policies=[PolicyRule("once", "freq", 3, InterventionType.NUDGE, once_only=True)],
            patterns=[
                FrequencyPattern("freq", frozenset({EventType.TOOL_CALL}), max_identities=limit)
            ],
            state_store=store,
        )

    def call(name: str, seconds: float, event_id: str) -> BehaviorEvent:
        return BehaviorEvent.tool_call(
            name, scope="shared", timestamp=at(seconds), event_id=event_id
        )

    async def scenario() -> None:
        first, second = await factory(), await factory()
        try:
            engines = (engine(first), engine(second))
            hot = [call("hot", 100, f"hot-{i}") for i in range(40)]  # identical timestamps
            distinct = [call(f"t{i}", 50 - i % 7, f"t-{i}") for i in range(60)]  # out of order
            work = [engines[i % 2].process(event) for i, event in enumerate(hot + distinct)]
            work += [engines[1].process(event) for event in hot[:10]]  # duplicate delivery
            decisions = await asyncio.gather(*work)
            state = await first.get(_state_key("shared", "freq"))
            assert state is not None
            tracked = _tracked(state)
            assert state.count == len(tracked) == limit
            assert state.event_count == 100, "every distinct event is counted exactly once"
            hot_entry = next(e for key, e in tracked.items() if key.startswith("tool_call/hot#"))
            assert hot_entry.count == 40, "no concurrent increment is lost"
            assert hot_entry.history == ("once",)
            assert len([d for d in decisions[:40] if d.actionable]) == 1, "once-only holds"

            # Expiring the scope while both instances keep processing leaves no orphan.
            late = [call(f"late{i}", 200 + i, f"late-{i}") for i in range(20)]
            await asyncio.gather(
                *(engines[i % 2].process(event) for i, event in enumerate(late)),
                engines[0].expire_scope("shared"),
            )
            survivor = await second.get(_state_key("shared", "freq"))
            if survivor is not None:
                assert survivor.count == len(_tracked(survivor)) <= limit
            assert await engines[1].expire_scope("shared") <= 1, "one state per scope at most"
            assert await first.get(_state_key("shared", "freq")) is None
        finally:
            await first.close()
            await second.close()

    _run(scenario())
