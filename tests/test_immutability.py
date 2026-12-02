import copy
import pickle
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    BehaviorState,
    EventType,
    EventValidationError,
    InMemoryAuditSink,
    Intervention,
    InterventionDecision,
    InterventionType,
    PolicyConfigurationError,
    PolicyRule,
    StateStoreError,
)
from behaviorweave._util import EMPTY_MAP, FrozenMap, canonical, deep_freeze, freeze


@dataclass
class _Point:
    x: int
    y: list[int]


def _source() -> dict[str, Any]:
    return {
        "list": [1, {"inner": [2, 3]}],
        "tuple": (4, [5]),
        "set": {6},
        "bytes": bytearray(b"ab"),
        "map": {"deep": {"deeper": ["x"]}},
    }


def test_deep_freeze_converts_every_supported_container() -> None:
    frozen = deep_freeze(_source())
    assert isinstance(frozen, FrozenMap)
    assert frozen["list"] == (1, FrozenMap({"inner": (2, 3)}))
    assert frozen["tuple"] == (4, (5,))
    assert frozen["set"] == frozenset({6})
    assert frozen["bytes"] == b"ab"
    assert isinstance(frozen["map"]["deep"], FrozenMap)
    assert frozen["map"]["deep"]["deeper"] == ("x",)
    assert deep_freeze(frozen) is frozen


def test_immutable_scalars_are_kept() -> None:
    values = [
        None,
        "s",
        b"b",
        True,
        1,
        1.5,
        Decimal("1.5"),
        datetime(2026, 1, 1, tzinfo=UTC),
        date(2026, 1, 1),
        time(1, 2),
        timedelta(seconds=1),
        UUID(int=1),
        EventType.CUSTOM,
    ]
    for value in values:
        assert deep_freeze(value) is value


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (_Point(1, [2]), "value is a _Point"),
        ({"points": [_Point(1, [2])]}, "['points'][0] is a _Point"),
        ({"a": {"b": object()}}, "['a']['b'] is a object"),
        ({"a": {1: "x"}}, "['a'] has a int key"),
        ({"s": {_Point.__name__: [bytearray(), {"deep": [lambda: 1]}]}}, "is a function"),
    ],
)
def test_unsupported_values_are_rejected_with_their_location(value: object, message: str) -> None:
    with pytest.raises(TypeError, match=re.escape(message)):
        deep_freeze(value)


def test_every_snapshot_boundary_rejects_mutable_objects() -> None:
    point = {"p": _Point(1, [2])}
    with pytest.raises(EventValidationError, match="invalid metadata"):
        BehaviorEvent(EventType.CUSTOM, scope="s", metadata=point)
    with pytest.raises(PolicyConfigurationError, match="invalid intervention metadata"):
        Intervention(InterventionType.NUDGE, scope="s", metadata=point)
    with pytest.raises(StateStoreError, match="invalid state"):
        BehaviorState(pattern_id="p", scope="s", metadata=point)
    cooldowns: dict[str, object] = {"n": _Point(1, [2])}
    with pytest.raises(StateStoreError, match="invalid state"):
        BehaviorState(pattern_id="p", scope="s", cooldowns=cooldowns)  # pyrefly: ignore[bad-argument-type]


def test_frozen_map_is_hashable_copy_safe_and_picklable() -> None:
    frozen = FrozenMap(_source())
    assert hash(frozen) == hash(FrozenMap(_source()))
    assert hash(frozen) == hash(frozen), "the hash is cached"
    assert frozen == FrozenMap(_source())
    assert copy.copy(frozen) is frozen
    assert copy.deepcopy(frozen) is frozen
    restored = pickle.loads(pickle.dumps(frozen))  # noqa: S301 - own payload
    assert restored == frozen
    assert hash(restored) == hash(frozen)
    assert repr(FrozenMap({"a": [1]})) == "{'a': (1,)}"
    assert FrozenMap([("a", 1)]) == {"a": 1}
    assert {frozen: 1}[FrozenMap(_source())] == 1


def test_freeze_reuses_frozen_and_empty_maps() -> None:
    frozen = FrozenMap({"a": 1})
    assert freeze(frozen) is frozen
    assert freeze({}) is EMPTY_MAP
    assert freeze({"a": [1]}) == {"a": (1,)}


def test_canonical_serializes_dataclasses() -> None:
    assert canonical({"p": _Point(1, [2])}) == {"p": {"x": 1, "y": [2]}}
    assert canonical(_Point) == str(_Point), "dataclass types are not instances"


def test_event_snapshots_ignore_later_mutation_of_their_source() -> None:
    source = _source()
    event = BehaviorEvent(EventType.CUSTOM, scope="s", metadata=source)
    before = event.to_json()
    source["list"][1]["inner"].append(99)
    source["map"]["deep"]["deeper"].clear()
    source["new"] = 1
    assert event.to_json() == before
    with pytest.raises(TypeError):
        # pyrefly: ignore[unsupported-operation]
        event.metadata["new"] = 1
    metadata: Any = event.metadata
    with pytest.raises(AttributeError):
        metadata["list"].append(1)
    with pytest.raises(TypeError):
        metadata["map"]["deep"]["x"] = 1


def test_events_with_equal_metadata_are_equal_and_hashable() -> None:
    first = BehaviorEvent(EventType.CUSTOM, scope="s", event_id="e", metadata=_source())
    second = BehaviorEvent(
        EventType.CUSTOM, scope="s", event_id="e", timestamp=first.timestamp, metadata=_source()
    )
    assert first == second
    assert hash(first) == hash(second)
    assert pickle.loads(pickle.dumps(first))  # noqa: S301 - own payload == first


def test_intervention_metadata_and_decision_round_trip() -> None:
    source = {"steps": ["a", {"b": [1]}]}
    intervention = Intervention(InterventionType.NUDGE, scope="s", metadata=source)
    source["steps"].append("c")
    assert intervention.metadata == {"steps": ("a", FrozenMap({"b": (1,)}))}
    metadata: Any = intervention.metadata
    with pytest.raises(AttributeError):
        metadata["steps"].append("d")
    decision = InterventionDecision(intervention)
    restored = InterventionDecision.from_dict(decision.to_dict())
    assert restored == decision
    assert hash(restored.intervention) == hash(intervention)


def test_state_metadata_round_trip() -> None:
    state = BehaviorState(pattern_id="p", scope="s", metadata={"window": [[1, 1], [2, 0]]})
    assert state.metadata["window"] == ((1, 1), (2, 0))
    restored = BehaviorState.from_dict(state.to_dict())
    assert restored == state
    assert canonical(restored.metadata) == {"window": [[1, 1], [2, 0]]}


async def test_audit_snapshots_are_deeply_immutable() -> None:
    sink = InMemoryAuditSink()
    engine = BehaviorEngine(
        policies=[PolicyRule("n", "repeated_tool_call", 1, InterventionType.NUDGE)],
        audit_sink=sink,
    )
    arguments: dict[str, Any] = {"filters": {"ids": [1, 2]}}
    await engine.process(BehaviorEvent.tool_call("t", arguments, scope="s"))
    arguments["filters"]["ids"].append(3)
    (record,) = sink.records
    recorded: Any = record.event.metadata["arguments"]
    assert recorded["filters"]["ids"] == (1, 2)
    with pytest.raises(AttributeError):
        recorded["filters"]["ids"].append(3)
    assert record.state is not None
    with pytest.raises(TypeError):
        # pyrefly: ignore[unsupported-operation]
        record.state.metadata["x"] = 1
