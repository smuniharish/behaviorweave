import json
import pickle
import re
from collections.abc import Mapping
from typing import Any

import pytest
from langchain.agents.middleware import ToolCallRequest
from langchain.messages import ToolMessage

from behaviorweave import (
    DEFAULT_SENSITIVE_KEYS,
    REDACTED,
    ArgumentPrivacy,
    ArgumentRedactor,
    BehaviorEngine,
    BehaviorEvent,
    EventValidationError,
    InMemoryAuditSink,
    InterventionDecision,
    InterventionType,
    PolicyRule,
    SensitiveKeyRedactor,
)
from behaviorweave.integrations.langchain import BehaviorWeaveMiddleware, LangChainEventAdapter
from behaviorweave.integrations.langgraph import LangGraphEventAdapter
from support import tool_request

SECRET = "hunter2-very-secret"  # noqa: S105 - fake value the tests must never leak
BEARER = "Bearer abcdefghijklmnopqrstuvwxyz0123456789"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl"


def _recorded(arguments: Mapping[str, object], **privacy: Any) -> Any:
    event = BehaviorEvent.tool_call(
        "call_api", arguments, scope="s", privacy=ArgumentPrivacy(**privacy) if privacy else None
    )
    return json.loads(event.to_json())["metadata"].get("arguments")


def test_default_redaction_covers_nested_lists_and_mixed_case_keys() -> None:
    recorded = _recorded(
        {
            "query": "status",
            "Password": SECRET,
            "headers": {"Authorization": BEARER, "X-Api-Key": SECRET, "Accept": "json"},
            "accounts": [{"user": "ann", "refresh_token": SECRET}, {"user": "bob"}],
            "githubToken": SECRET,
            "max_tokens": 128,
            "author": "ann",
        }
    )
    assert recorded == {
        "query": "status",
        "Password": REDACTED,
        "headers": {"Authorization": REDACTED, "X-Api-Key": REDACTED, "Accept": "json"},
        "accounts": [{"user": "ann", "refresh_token": REDACTED}, {"user": "bob"}],
        "githubToken": REDACTED,
        "max_tokens": 128,
        "author": "ann",
    }


def test_sensitive_key_replaces_nested_values_whole() -> None:
    recorded = _recorded({"credentials": {"user": "ann", "pin": "1234"}, "secrets": [SECRET]})
    assert recorded == {"credentials": REDACTED, "secrets": [SECRET]}, (
        "'secrets' does not end with a sensitive name, so only content patterns apply"
    )
    assert _recorded({"client_secret": [SECRET]}) == {"client_secret": REDACTED}


@pytest.mark.parametrize(
    "value",
    [
        BEARER,
        "basic dXNlcjpwYXNzd29yZA==",
        JWT,
        "sk-" + "a" * 24,
        "ghp_" + "A" * 36,
        "xoxb-1234567890-abc",
        "AKIAABCDEFGHIJKLMNOP",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE...",
    ],
)
def test_credential_shaped_values_are_redacted_under_any_key(value: str) -> None:
    recorded = _recorded({"note": f"use {value}", "items": [value, "plain"]})
    assert recorded == {"note": REDACTED, "items": [REDACTED, "plain"]}


def test_tuples_sets_and_objects_are_canonicalized_before_redaction() -> None:
    recorded = _recorded({"tags": ("a", BEARER), "ids": {3, 1}, "nested": {"token": ("x",)}})
    assert recorded == {"tags": ["a", REDACTED], "ids": [1, 3], "nested": {"token": REDACTED}}


def test_custom_keys_patterns_and_replacement() -> None:
    redactor = SensitiveKeyRedactor(extra_keys=["email", "Phone-Number"], replacement="***")
    assert {"email", "phonenumber"} <= redactor.sensitive_keys
    assert redactor.is_sensitive_key("customer_email")
    recorded = _recorded(
        {"customer_email": "a@b.c", "phone_number": "555", "password": SECRET},
        redactor=redactor,
    )
    assert recorded == {"customer_email": "***", "phone_number": "***", "password": "***"}

    only = SensitiveKeyRedactor(["ticket"], secret_patterns=[r"ACME-\d{4}"])
    assert only.sensitive_keys == frozenset({"ticket"})
    assert _recorded({"ticket": 1, "password": SECRET, "ref": "ACME-1234"}, redactor=only) == {
        "ticket": REDACTED,
        "password": SECRET,
        "ref": REDACTED,
    }

    keys_only = SensitiveKeyRedactor(secret_patterns=())
    assert _recorded({"note": BEARER}, redactor=keys_only) == {"note": BEARER}
    assert SensitiveKeyRedactor().sensitive_keys >= DEFAULT_SENSITIVE_KEYS


def test_sensitive_key_names_must_not_normalize_to_empty() -> None:
    with pytest.raises(ValueError, match="letter or digit"):
        SensitiveKeyRedactor(extra_keys=["--"])


def test_capture_disabled_records_no_arguments_but_keeps_the_identity() -> None:
    off = ArgumentPrivacy(capture=False)
    event = BehaviorEvent.tool_call(
        "t", {"password": SECRET}, scope="s", metadata={"arguments": SECRET, "k": 1}, privacy=off
    )
    assert dict(event.metadata) == {"k": 1}
    assert (
        event.fingerprint
        == BehaviorEvent.tool_call("t", {"password": SECRET}, scope="s").fingerprint
    )
    assert SECRET not in event.to_json()


def test_caller_supplied_arguments_metadata_is_replaced_by_the_redacted_form() -> None:
    event = BehaviorEvent.tool_call(
        "t", {"password": SECRET}, scope="s", metadata={"arguments": {"password": SECRET}}
    )
    assert event.metadata["arguments"] == {"password": REDACTED}
    no_args = BehaviorEvent.tool_call("t", scope="s", metadata={"arguments": SECRET})
    assert no_args.metadata["arguments"] == {}


class _Upper(ArgumentRedactor):
    def redact(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        return {key.upper(): "x" for key in arguments}


class _Failing(ArgumentRedactor):
    def redact(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        raise RuntimeError(f"cannot handle {arguments}")


class _NotAMapping(ArgumentRedactor):
    def redact(self, arguments: Mapping[str, Any]) -> Any:
        return [SECRET]


def test_custom_redactor() -> None:
    assert _recorded({"a": SECRET}, redactor=_Upper()) == {"A": "x"}


@pytest.mark.parametrize(
    ("redactor", "message"),
    [
        (_Failing(), "argument redaction failed with RuntimeError"),
        (_NotAMapping(), "argument redactor must return a mapping"),
    ],
)
def test_redaction_errors_never_include_argument_values(
    redactor: ArgumentRedactor, message: str
) -> None:
    with pytest.raises(EventValidationError) as excinfo:
        _recorded({"password": SECRET}, redactor=redactor)
    assert str(excinfo.value) == message
    assert excinfo.value.__cause__ is None
    assert SECRET not in repr(excinfo.value)


def test_privacy_validation() -> None:
    with pytest.raises(TypeError, match="ArgumentRedactor"):
        # pyrefly: ignore[bad-argument-type]
        ArgumentPrivacy(redactor=object())
    with pytest.raises(TypeError, match="non-empty bytes"):
        ArgumentPrivacy(fingerprint_key=b"")
    with pytest.raises(TypeError, match="non-empty bytes"):
        # pyrefly: ignore[bad-argument-type]
        ArgumentPrivacy(fingerprint_key="key")
    assert "k3y-material" not in repr(ArgumentPrivacy(fingerprint_key=b"k3y-material"))
    assert repr(SensitiveKeyRedactor(["a"], secret_patterns=())) == (
        "SensitiveKeyRedactor(1 keys, 0 patterns, replacement='[REDACTED]')"
    )
    assert SensitiveKeyRedactor() == SensitiveKeyRedactor()
    assert hash(SensitiveKeyRedactor()) == hash(SensitiveKeyRedactor())
    assert SensitiveKeyRedactor() != SensitiveKeyRedactor(replacement="*")
    assert SensitiveKeyRedactor() != object()


def test_fingerprints_are_deterministic_and_never_contain_values() -> None:
    plain = ArgumentPrivacy()
    first = plain.fingerprint("t", {"a": 1, "password": SECRET})
    assert first == plain.fingerprint("t", {"password": SECRET, "a": 1})
    assert re.fullmatch(r"t#[0-9a-f]{32}", first)
    assert first != plain.fingerprint("t", {"a": 1, "password": "other"}), (
        "calls differing only in a redacted value keep distinct identities"
    )
    assert first != plain.fingerprint("u", {"a": 1, "password": SECRET})

    keyed = ArgumentPrivacy(fingerprint_key=b"k1")
    assert keyed.fingerprint("t", {"a": 1}) == ArgumentPrivacy(fingerprint_key=b"k1").fingerprint(
        "t", {"a": 1}
    )
    assert keyed.fingerprint("t", {"a": 1}) != plain.fingerprint("t", {"a": 1})
    assert keyed.fingerprint("t", {"a": 1}) != ArgumentPrivacy(fingerprint_key=b"k2").fingerprint(
        "t", {"a": 1}
    )
    assert pickle.loads(pickle.dumps(keyed))  # noqa: S301 - own payload == keyed


def test_adapters_apply_the_configured_privacy() -> None:
    off = ArgumentPrivacy(capture=False)
    events = [
        LangChainEventAdapter(argument_privacy=off).tool_start(
            "t", scope="s", arguments={"password": SECRET}
        ),
        LangGraphEventAdapter(argument_privacy=off).tool(
            "t", scope="s", arguments={"password": SECRET}
        ),
    ]
    assert all("arguments" not in event.metadata for event in events)
    redacting = LangGraphEventAdapter().tool("t", scope="s", arguments={"token": SECRET})
    assert redacting.metadata["arguments"] == {"token": REDACTED}


async def test_audit_records_callbacks_and_serialization_never_see_raw_secrets() -> None:
    sink = InMemoryAuditSink()
    engine = BehaviorEngine(
        policies=[PolicyRule("n", "repeated_tool_call", 1, InterventionType.NUDGE)],
        audit_sink=sink,
    )
    seen: list[BehaviorEvent] = []

    def on_decision(decision: InterventionDecision, event: BehaviorEvent) -> None:
        seen.append(event)

    middleware = BehaviorWeaveMiddleware(engine, on_decision=on_decision)
    arguments = {"query": "q", "headers": {"Authorization": BEARER}, "api_key": SECRET}

    async def handler(request: ToolCallRequest) -> ToolMessage:
        return ToolMessage(content="ok", tool_call_id=request.tool_call["id"] or "")

    await middleware.awrap_tool_call(tool_request(args=arguments), handler)
    payloads = [event.to_json() for event in seen]
    payloads += [record.event.to_json() for record in sink.records]
    payloads += [json.dumps(record.decision.to_dict()) for record in sink.records]
    payloads += [repr(record) for record in sink.records]
    payloads += [record.state.to_json() for record in sink.records if record.state is not None]
    assert payloads
    for payload in payloads:
        assert SECRET not in payload
        assert "abcdefghijklmnopqrstuvwxyz" not in payload
    assert seen[0].metadata["arguments"] == {
        "query": "q",
        "headers": {"Authorization": REDACTED},
        "api_key": REDACTED,
    }
    round_trip = json.loads(seen[0].to_json())
    assert round_trip["metadata"]["arguments"]["api_key"] == REDACTED


async def test_middleware_without_argument_capture() -> None:
    sink = InMemoryAuditSink()
    engine = BehaviorEngine(
        policies=[PolicyRule("n", "repeated_tool_call", 9, InterventionType.NUDGE)],
        audit_sink=sink,
    )
    middleware = BehaviorWeaveMiddleware(engine, argument_privacy=ArgumentPrivacy(capture=False))

    async def handler(request: ToolCallRequest) -> ToolMessage:
        return ToolMessage(content="ok", tool_call_id=request.tool_call["id"] or "")

    await middleware.awrap_tool_call(tool_request(args={"password": SECRET}), handler)
    tool_events = [r.event for r in sink.records if r.event.tool_name and r.event.fingerprint]
    assert tool_events
    assert all("arguments" not in event.metadata for event in tool_events)
