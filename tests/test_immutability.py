import copy
import pickle
from dataclasses import dataclass
from typing import Any

import pytest

from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    BehaviorState,
    EventType,
    InMemoryAuditSink,
    Intervention,
    InterventionDecision,
    InterventionType,
    PolicyRule,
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
    custom = _Point(1, [2])
    assert deep_freeze(custom) is custom, "custom objects are kept by reference"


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


def test_unhashable_custom_values_make_the_map_unhashable() -> None:
    with pytest.raises(TypeError):
        hash(FrozenMap({"point": _Point(1, [2])}))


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
