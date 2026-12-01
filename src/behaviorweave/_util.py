"""Internal helpers shared across BehaviorWeave modules. Not part of the public API."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Iterator, Mapping
from datetime import date, datetime, time
from typing import Any, Self


class FrozenMap[V](Mapping[str, V]):
    """Deeply immutable, hashable, picklable mapping used for snapshot fields.

    Nested mappings become ``FrozenMap``s, lists and tuples become tuples, sets become
    frozensets, and bytearrays become bytes, so no mutable container stays reachable. Other
    objects are kept by reference; only JSON-compatible values are guaranteed immutable.
    """

    __slots__ = ("_data", "_hash")

    def __init__(self, data: Mapping[str, V] | Iterable[tuple[str, V]] = ()) -> None:
        self._data: dict[str, V] = {key: deep_freeze(value) for key, value in dict(data).items()}
        self._hash: int | None = None

    def __getitem__(self, key: str) -> V:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __hash__(self) -> int:
        if self._hash is None:
            self._hash = hash(frozenset(self._data.items()))
        return self._hash

    def __repr__(self) -> str:
        return repr(self._data)

    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        return self

    def __reduce__(self) -> tuple[type[Self], tuple[dict[str, V]]]:
        # The cached hash depends on per-process string hashing, so it is never pickled.
        return type(self), (self._data,)


EMPTY_MAP: FrozenMap[Any] = FrozenMap()


def freeze[V](data: Mapping[str, V]) -> FrozenMap[V]:
    """Return ``data`` as a deeply immutable `FrozenMap`, reusing it when it already is one."""
    if isinstance(data, FrozenMap):
        return data
    return FrozenMap(data) if data else EMPTY_MAP


def deep_freeze(value: object) -> Any:
    """Return an immutable equivalent of ``value`` for the supported container types.

    Mappings become `FrozenMap`, lists and tuples become tuples, sets become frozensets, and
    bytearrays become bytes, recursively. Every other value is returned unchanged.
    """
    if isinstance(value, FrozenMap | str | bytes | int | float | bool) or value is None:
        return value
    if isinstance(value, Mapping):
        return FrozenMap(value)
    if isinstance(value, list | tuple):
        return tuple(deep_freeze(item) for item in value)
    if isinstance(value, set | frozenset):
        return frozenset(deep_freeze(item) for item in value)
    if isinstance(value, bytearray):
        return bytes(value)
    return value


def canonical(value: object) -> Any:
    """Return a deterministic, JSON-serializable representation of ``value``.

    Mapping keys become strings, sets are sorted, tuples become lists, temporal values use ISO
    8601, Pydantic models and dataclass instances become mappings of their fields, and any
    other object falls back to ``str``.
    """
    if value is None or isinstance(value, str | bool | int | float):
        return value
    if isinstance(value, Mapping):
        return {_key(key): canonical(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [canonical(item) for item in value]
    if isinstance(value, set | frozenset):
        return sorted((canonical(item) for item in value), key=dumps)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return canonical(model_dump(mode="json"))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            item.name: canonical(getattr(value, item.name)) for item in dataclasses.fields(value)
        }
    return str(value)


def dumps(value: object) -> str:
    """Serialize an already-canonical value to compact, key-sorted JSON."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _key(key: object) -> str:
    return key if isinstance(key, str) else f"<{type(key).__name__}>{key!r}"
