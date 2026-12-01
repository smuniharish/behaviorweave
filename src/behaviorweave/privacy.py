"""Control how tool arguments are recorded on events and fingerprinted."""

from __future__ import annotations

import hashlib
import hmac
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ._util import canonical, dumps
from .errors import EventValidationError

__all__ = [
    "DEFAULT_SECRET_PATTERNS",
    "DEFAULT_SENSITIVE_KEYS",
    "REDACTED",
    "ArgumentPrivacy",
    "ArgumentRedactor",
    "SensitiveKeyRedactor",
]

REDACTED = "[REDACTED]"
"""Replacement recorded in place of a redacted value."""

DEFAULT_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "accesskey",
        "accesstoken",
        "apikey",
        "auth",
        "authorization",
        "cardnumber",
        "clientsecret",
        "cookie",
        "credential",
        "credentials",
        "creditcard",
        "cvc",
        "cvv",
        "dateofbirth",
        "iban",
        "nationalid",
        "passphrase",
        "passportnumber",
        "passwd",
        "password",
        "privatekey",
        "refreshtoken",
        "secret",
        "sessionid",
        "socialsecuritynumber",
        "ssn",
        "taxid",
        "token",
    }
)
"""Normalized key names whose values are always redacted.

A key matches when, lowercased and stripped of everything except letters and digits, it equals
one of these names or ends with one. ``api_key``, ``X-Api-Key``, and ``githubToken`` match;
``max_tokens`` and ``author`` do not.
"""

DEFAULT_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:bearer|basic|digest)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
"""Patterns that mark a string value as a credential wherever it appears.

They cover HTTP ``Bearer``/``Basic``/``Digest`` credentials, JSON Web Tokens, ``sk-`` API keys,
GitHub and Slack tokens, AWS access key IDs, and PEM private keys.
"""


def _normalize(key: str) -> str:
    return "".join(char for char in key.lower() if char.isalnum())


class ArgumentRedactor(ABC):
    """Removes sensitive values from tool arguments before they are recorded.

    Implementations receive the canonical, JSON-compatible form of the arguments and must
    return a mapping that is safe to expose to callbacks, audit sinks, state stores, and
    telemetry.
    """

    @abstractmethod
    def redact(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return ``arguments`` with every sensitive value replaced.

        Args:
            arguments: Canonical arguments: nested mappings with string keys, lists, and
                JSON scalars.
        """


class SensitiveKeyRedactor(ArgumentRedactor):
    """Redact values by key name and by credential-shaped content, at any nesting depth.

    A value is replaced with ``replacement`` when its key is sensitive (see
    [`DEFAULT_SENSITIVE_KEYS`][behaviorweave.DEFAULT_SENSITIVE_KEYS]) or, for strings, when
    it matches one of ``secret_patterns``. Values under a sensitive key are replaced whole,
    including nested mappings and lists.

    Args:
        sensitive_keys: Key names to redact, matched after normalization. Defaults to
            [`DEFAULT_SENSITIVE_KEYS`][behaviorweave.DEFAULT_SENSITIVE_KEYS].
        extra_keys: Additional key names, such as ``"email"`` or ``"phone"``, added to
            ``sensitive_keys``.
        secret_patterns: Regular expressions that mark a string value as a credential.
            Defaults to [`DEFAULT_SECRET_PATTERNS`][behaviorweave.DEFAULT_SECRET_PATTERNS];
            pass ``()`` to match on keys only.
        replacement: Value recorded in place of a redacted one.

    Raises:
        ValueError: If a key name normalizes to an empty string.
    """

    __slots__ = ("_keys", "_patterns", "_replacement")

    def __init__(
        self,
        sensitive_keys: Iterable[str] = DEFAULT_SENSITIVE_KEYS,
        *,
        extra_keys: Iterable[str] = (),
        secret_patterns: Iterable[re.Pattern[str] | str] = DEFAULT_SECRET_PATTERNS,
        replacement: str = REDACTED,
    ) -> None:
        keys = frozenset(_normalize(key) for key in (*sensitive_keys, *extra_keys))
        if "" in keys:
            raise ValueError("sensitive key names must contain a letter or digit")
        self._keys = keys
        self._patterns = tuple(re.compile(pattern) for pattern in secret_patterns)
        self._replacement = replacement

    @property
    def sensitive_keys(self) -> frozenset[str]:
        """The normalized sensitive key names."""
        return self._keys

    def is_sensitive_key(self, key: str) -> bool:
        """Return whether values stored under ``key`` are redacted."""
        normalized = _normalize(key)
        return any(normalized.endswith(name) for name in self._keys)

    def redact(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return a redacted copy of ``arguments``."""
        return {key: self._value(key, value) for key, value in arguments.items()}

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SensitiveKeyRedactor):
            return NotImplemented
        return (self._keys, self._patterns, self._replacement) == (
            other._keys,
            other._patterns,
            other._replacement,
        )

    def __hash__(self) -> int:
        return hash((self._keys, self._patterns, self._replacement))

    def __repr__(self) -> str:
        return (
            f"SensitiveKeyRedactor({len(self._keys)} keys, {len(self._patterns)} patterns, "
            f"replacement={self._replacement!r})"
        )

    def _value(self, key: str | None, value: Any) -> Any:
        if key is not None and self.is_sensitive_key(key):
            return self._replacement
        if isinstance(value, Mapping):
            return self.redact(value)
        if isinstance(value, list):
            return [self._value(None, item) for item in value]
        if isinstance(value, str) and any(p.search(value) for p in self._patterns):
            return self._replacement
        return value


@dataclass(frozen=True, slots=True, kw_only=True)
class ArgumentPrivacy:
    """How tool arguments are recorded on `tool_call` events and fingerprinted.

    By default arguments are recorded in ``metadata["arguments"]`` after redaction with
    [`SensitiveKeyRedactor`][behaviorweave.SensitiveKeyRedactor]. Fingerprints always
    hash the original arguments, so calls that differ only in a redacted value still have
    different identities, and the fingerprint never contains a value.

    Attributes:
        capture: Whether arguments are recorded at all. When ``False``, events carry only the
            fingerprint.
        redactor: Removes sensitive values from the recorded arguments.
        fingerprint_key: Secret key for HMAC-SHA256 fingerprints. Without it, fingerprints are
            plain SHA-256 digests, which an observer could match against guessed arguments; set
            it when arguments may hold low-entropy secrets such as PINs or short passwords.
            Use the same key in every process that shares a state store.
    """

    capture: bool = True
    redactor: ArgumentRedactor = field(default_factory=SensitiveKeyRedactor)
    fingerprint_key: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.redactor, ArgumentRedactor):
            raise TypeError("redactor must be an ArgumentRedactor")
        if self.fingerprint_key is not None and (
            not isinstance(self.fingerprint_key, bytes) or not self.fingerprint_key
        ):
            raise TypeError("fingerprint_key must be non-empty bytes")

    def record(self, arguments: Mapping[str, object]) -> dict[str, Any] | None:
        """Return the arguments to record on an event, or ``None`` when capture is disabled.

        Raises:
            EventValidationError: If the redactor fails or does not return a mapping. The
                error never includes argument values.
        """
        if not self.capture:
            return None
        try:
            redacted = self.redactor.redact(canonical(arguments))
        except Exception as exc:
            raise EventValidationError(
                f"argument redaction failed with {type(exc).__name__}"
            ) from None
        if not isinstance(redacted, Mapping):
            raise EventValidationError("argument redactor must return a mapping")
        return dict(redacted)

    def fingerprint(self, tool_name: str, arguments: Mapping[str, object]) -> str:
        """Return the deterministic identity of a call to ``tool_name`` with ``arguments``.

        Equivalent arguments produce the same fingerprint regardless of key order.
        """
        payload = dumps(canonical(arguments)).encode()
        if self.fingerprint_key is None:
            digest = hashlib.sha256(payload).hexdigest()
        else:
            digest = hmac.new(self.fingerprint_key, payload, hashlib.sha256).hexdigest()
        return f"{tool_name}#{digest[:32]}"


DEFAULT_ARGUMENT_PRIVACY = ArgumentPrivacy()
