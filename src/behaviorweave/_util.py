"""Internal helpers shared across BehaviorWeave modules. Not part of the public API."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Iterator, Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Self
from uuid import UUID

# Immutable scalar types accepted inside snapshot fields, besides None.
_SCALARS = (str, bytes, bool, int, float, Decimal, datetime, date, time, timedelta, UUID, Enum)
# Exact types returned as they are without further checks, for speed on large snapshots.
_PLAIN = frozenset({str, int, float, bool, bytes, type(None)})


class FrozenMap[V](Mapping[str, V]):
    """Deeply immutable, hashable, picklable mapping used for snapshot fields.

    Keys must be strings. Nested mappings become ``FrozenMap``s, lists and tuples become
    tuples, sets become frozensets, and bytearrays become bytes; every other value must be
    ``None`` or an immutable scalar (see `deep_freeze`), so nothing mutable stays reachable.

    Raises:
        TypeError: If a key is not a string or a value is not supported.
    """

    __slots__ = ("_data", "_hash")

    def __init__(
        self, data: Mapping[str, V] | Iterable[tuple[str, V]] = (), *, _path: str = ""
    ) -> None:
        frozen: dict[str, V] = {}
        for key, value in dict(data).items():
            if not isinstance(key, str):
                raise TypeError(
                    f"{_path or 'mapping'} has a {type(key).__name__} key; keys must be strings"
                )
            frozen[key] = (
                value if type(value) in _PLAIN else deep_freeze(value, f"{_path}[{key!r}]")
            )
        self._data = frozen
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
# Concrete scalar types come first: an isinstance check against the FrozenMap ABC is slower.
_IMMUTABLE = (*_SCALARS, FrozenMap)


def freeze[V](data: Mapping[str, V]) -> FrozenMap[V]:
    """Return ``data`` as a deeply immutable `FrozenMap`, reusing it when it already is one."""
    if isinstance(data, FrozenMap):
        return data
    return FrozenMap(data) if data else EMPTY_MAP


def deep_freeze(value: object, path: str = "") -> Any:
    """Return a deeply immutable equivalent of ``value``.

    Mappings with string keys become `FrozenMap`, lists and tuples become tuples, sets become
    frozensets, and bytearrays become bytes, recursively. ``None`` and immutable scalars
    (strings, bytes, numbers, ``Decimal``, dates, times, durations, ``UUID``, and enumeration
    members) are returned unchanged.

    Raises:
        TypeError: If ``value`` contains any other object. The message names its location and
            type, never its value.
    """
    if type(value) in _PLAIN:
        return value
    if isinstance(value, list | tuple):
        return tuple(
            item if type(item) in _PLAIN else deep_freeze(item, f"{path}[{index}]")
            for index, item in enumerate(value)
        )
    if isinstance(value, _IMMUTABLE):
        return value
    if isinstance(value, dict | Mapping):
        return FrozenMap(value, _path=path)
    if isinstance(value, set | frozenset):
        return frozenset(deep_freeze(item, f"{path}{{...}}") for item in value)
    if isinstance(value, bytearray):
        return bytes(value)
    raise TypeError(
        f"{path or 'value'} is a {type(value).__name__}; only JSON-compatible values, "
        "sets, bytes, and immutable scalars are supported"
    )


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
