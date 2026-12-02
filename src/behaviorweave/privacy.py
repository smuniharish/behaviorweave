"""Control how tool arguments are recorded on events and fingerprinted."""

from __future__ import annotations

import hashlib
import hmac
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ._util import canonical, dumps
from .errors import EventValidationError

__all__ = [
    "DEFAULT_EXEMPT_KEYS",
    "DEFAULT_SECRET_PATTERNS",
    "DEFAULT_SENSITIVE_KEYS",
    "REDACTED",
    "ArgumentIdentity",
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
        "connectionstring",
        "cookie",
        "credential",
        "creditcard",
        "cvc",
        "cvv",
        "dateofbirth",
        "dsn",
        "iban",
        "jwt",
        "nationalid",
        "otp",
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

Keys are compared after normalization: lowercased, stripped of everything except letters and
digits, and with one trailing plural ``s`` removed (but not ``ss``). A key matches when its
normalized form ends with one of these names, so ``api_key``, ``X-Api-Key``, ``githubToken``,
``refresh_tokens``, ``APIKeys``, and ``client-secrets`` match, while ``author`` and
``tokenizer`` do not. Keys in [`DEFAULT_EXEMPT_KEYS`][behaviorweave.DEFAULT_EXEMPT_KEYS] never
match.
"""

DEFAULT_EXEMPT_KEYS: frozenset[str] = frozenset(
    {
        "cachedtokens",
        "completiontokens",
        "inputtokens",
        "maxcompletiontokens",
        "maxnewtokens",
        "maxoutputtokens",
        "maxtokens",
        "numtokens",
        "outputtokens",
        "prompttokens",
        "reasoningtokens",
        "totaltokens",
    }
)
"""Normalized key names that are never redacted by name: model token counts and limits.

Their values are still redacted when they look like credentials.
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


def _singular(name: str) -> str:
    return name[:-1] if len(name) > 1 and name.endswith("s") and not name.endswith("ss") else name


class ArgumentIdentity(StrEnum):
    """How the identity of a tool call is derived."""

    DIGEST = "digest"
    """The identity is the tool name plus a digest of the canonical arguments, so repeated
    calls with the same arguments are recognized. The digest is HMAC-SHA256 when a
    ``fingerprint_key`` is set and plain SHA-256 otherwise."""
    TOOL_NAME = "tool_name"
    """Arguments never influence the identity: events carry no fingerprint and are identified
    by their tool name, so every call to one tool counts as the same call."""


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
    including ``None``, empty values, nested mappings, and lists. The input is never modified.

    Args:
        sensitive_keys: Key names to redact, matched after normalization. Defaults to
            [`DEFAULT_SENSITIVE_KEYS`][behaviorweave.DEFAULT_SENSITIVE_KEYS].
        extra_keys: Additional key names, such as ``"email"`` or ``"phone"``, added to
            ``sensitive_keys``.
        exempt_keys: Key names that are never redacted by name, matched exactly after
            normalization. Defaults to
            [`DEFAULT_EXEMPT_KEYS`][behaviorweave.DEFAULT_EXEMPT_KEYS]; pass ``()`` to exempt
            nothing.
        secret_patterns: Regular expressions that mark a string value as a credential.
            Defaults to [`DEFAULT_SECRET_PATTERNS`][behaviorweave.DEFAULT_SECRET_PATTERNS];
            pass ``()`` to match on keys only.
        replacement: Value recorded in place of a redacted one.

    Raises:
        ValueError: If a key name normalizes to an empty string.
    """

    __slots__ = ("_exempt", "_keys", "_patterns", "_replacement")

    def __init__(
        self,
        sensitive_keys: Iterable[str] = DEFAULT_SENSITIVE_KEYS,
        *,
        extra_keys: Iterable[str] = (),
        exempt_keys: Iterable[str] = DEFAULT_EXEMPT_KEYS,
        secret_patterns: Iterable[re.Pattern[str] | str] = DEFAULT_SECRET_PATTERNS,
        replacement: str = REDACTED,
    ) -> None:
        keys = frozenset(_singular(_normalize(key)) for key in (*sensitive_keys, *extra_keys))
        exempt = frozenset(_singular(_normalize(key)) for key in exempt_keys)
        if "" in keys or "" in exempt:
            raise ValueError("key names must contain a letter or digit")
        self._keys = keys
        self._exempt = exempt
        self._patterns = tuple(re.compile(pattern) for pattern in secret_patterns)
        self._replacement = replacement

    @property
    def sensitive_keys(self) -> frozenset[str]:
        """The normalized, singular sensitive key names."""
        return self._keys

    @property
    def exempt_keys(self) -> frozenset[str]:
        """The normalized, singular exempt key names."""
        return self._exempt

    def is_sensitive_key(self, key: str) -> bool:
        """Return whether values stored under ``key`` are redacted."""
        normalized = _singular(_normalize(key))
        if normalized in self._exempt:
            return False
        return any(normalized.endswith(name) for name in self._keys)

    def redact(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return a redacted copy of ``arguments``."""
        return {key: self._value(key, value) for key, value in arguments.items()}

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SensitiveKeyRedactor):
            return NotImplemented
        return (self._keys, self._exempt, self._patterns, self._replacement) == (
            other._keys,
            other._exempt,
            other._patterns,
            other._replacement,
        )

    def __hash__(self) -> int:
        return hash((self._keys, self._exempt, self._patterns, self._replacement))

    def __repr__(self) -> str:
        return (
            f"SensitiveKeyRedactor({len(self._keys)} keys, {len(self._exempt)} exempt, "
            f"{len(self._patterns)} patterns, replacement={self._replacement!r})"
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


_MIN_KEY_BYTES = 16


@dataclass(frozen=True, slots=True, kw_only=True)
class ArgumentPrivacy:
    """How tool arguments are recorded on `tool_call` events and turned into identities.

    Recording and identity are independent:

    - ``capture`` controls whether ``metadata["arguments"]`` holds the arguments after
      redaction by ``redactor``. Raw arguments are never stored.
    - ``identity`` controls whether the event's identity is derived from the arguments. With
      [`ArgumentIdentity.DIGEST`][behaviorweave.ArgumentIdentity.DIGEST], the default, the
      fingerprint is a digest of the original arguments, so calls that differ only in a
      redacted value still have different identities, and the fingerprint never contains a
      value. With [`ArgumentIdentity.TOOL_NAME`][behaviorweave.ArgumentIdentity.TOOL_NAME]
      nothing argument-derived is kept, and repeated calls are compared by tool name only.

    ``ArgumentPrivacy(capture=False, identity=ArgumentIdentity.TOOL_NAME)`` retains nothing
    derived from the arguments at all.

    Attributes:
        capture: Whether redacted arguments are recorded.
        redactor: Removes sensitive values from the recorded arguments.
        identity: How tool-call identities are derived.
        fingerprint_key: Secret key of at least 16 bytes for HMAC-SHA256 fingerprints. Without
            it, fingerprints are plain SHA-256 digests, which anyone holding a fingerprint can
            test against guessed arguments; set it whenever arguments may hold low-entropy
            values such as PINs, short passwords, or personal identifiers. Load it from a
            secret manager, never from source code, and use the same key in every process
            that shares a state store.

    Raises:
        TypeError: If ``redactor`` is not an ``ArgumentRedactor`` or ``fingerprint_key`` is not
            bytes.
        ValueError: If ``identity`` is unknown, ``fingerprint_key`` is shorter than 16 bytes,
            or a key is set while ``identity`` is ``TOOL_NAME``.
    """

    capture: bool = True
    redactor: ArgumentRedactor = field(default_factory=SensitiveKeyRedactor)
    identity: ArgumentIdentity = ArgumentIdentity.DIGEST
    fingerprint_key: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.redactor, ArgumentRedactor):
            raise TypeError("redactor must be an ArgumentRedactor")
        object.__setattr__(self, "identity", ArgumentIdentity(self.identity))
        key = self.fingerprint_key
        if key is None:
            return
        if not isinstance(key, bytes):
            raise TypeError("fingerprint_key must be bytes")
        if len(key) < _MIN_KEY_BYTES:
            raise ValueError(f"fingerprint_key must be at least {_MIN_KEY_BYTES} bytes")
        if self.identity is ArgumentIdentity.TOOL_NAME:
            raise ValueError("fingerprint_key requires identity=ArgumentIdentity.DIGEST")

    def record(self, arguments: Mapping[str, object]) -> dict[str, Any] | None:
        """Return the arguments to record on an event, or ``None`` when capture is disabled.

        Raises:
            EventValidationError: If the arguments cannot be serialized, or the redactor fails
                or does not return a mapping. The error never includes argument values.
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

    def fingerprint(self, tool_name: str, arguments: Mapping[str, object]) -> str | None:
        """Return the identity of a call to ``tool_name`` with ``arguments``.

        Equivalent arguments produce the same fingerprint regardless of key order, because
        the digest covers their canonical, key-sorted JSON form. Returns ``None`` when
        ``identity`` is ``TOOL_NAME``, so that the event is identified by its tool name.

        Raises:
            EventValidationError: If the arguments cannot be serialized. The error never
                includes argument values.
        """
        if self.identity is ArgumentIdentity.TOOL_NAME:
            return None
        try:
            payload = dumps(canonical(arguments)).encode()
        except Exception as exc:
            raise EventValidationError(
                f"argument fingerprinting failed with {type(exc).__name__}"
            ) from None
        if self.fingerprint_key is None:
            digest = hashlib.sha256(payload).hexdigest()
        else:
            digest = hmac.new(self.fingerprint_key, payload, hashlib.sha256).hexdigest()
        return f"{tool_name}#{digest[:32]}"


DEFAULT_ARGUMENT_PRIVACY = ArgumentPrivacy()
