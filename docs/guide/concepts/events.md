# Events

A [`BehaviorEvent`](../../api/index.md#behaviorweave.BehaviorEvent) is an immutable, normalized observation of
something your agent did. Events are deep snapshots: nested metadata is frozen into read-only
mappings and tuples when the event is created, so later changes to the source objects, or
attempts to mutate the event through callbacks and audit sinks, never alter it. Every pattern, policy, and decision in BehaviorWeave works on
events, so a single model covers tool calls, graph nodes, outcomes, retries, handoffs, and
delegations from any framework.

## Event types

| `EventType` | Reported when | Typical fields |
| --- | --- | --- |
| `tool_call` | A tool is about to run. | `tool_name`, `fingerprint` |
| `node_execution` | A graph node runs. | `node_name` |
| `agent_handoff` | Control passes to another agent. | `agent_name`, `target_agent` |
| `delegation` | An agent delegates work to another agent. | `agent_name`, `target_agent` |
| `outcome` | A unit of work finishes. | `outcome`, optionally `tool_name` or `node_name` |
| `retry` | A unit of work is retried. | optionally `tool_name` |
| `heartbeat` | Time passes in a scope; sent by the host. | none |
| `custom` | Anything else your application wants to track. | your choice |

Build events with the constructor or with the factories:

```python
from datetime import UTC, datetime

from behaviorweave import BehaviorEvent, EventType, Outcome

call = BehaviorEvent.tool_call(
    "search", {"query": "pressure drift"}, scope="thread-1"
)
failed = BehaviorEvent.outcome_event(
    Outcome.FAILURE, scope="thread-1", tool_name="search"
)
handoff = BehaviorEvent(
    EventType.AGENT_HANDOFF,
    scope="thread-1",
    agent_name="triage",
    target_agent="billing",
    timestamp=datetime(2026, 1, 1, tzinfo=UTC),
)
```

Construction validates every event: an empty `scope` or `event_id`, a naive timestamp, or an
unknown event type raises [`EventValidationError`](../../api/index.md#behaviorweave.EventValidationError).

## Scope

`scope` is the isolation boundary for behavioral history. Events in different scopes never
influence each other, so choose the unit your policies should reason about: a conversation,
a LangGraph thread, a run, or a tenant-qualified session such as `"tenant-7:thread-42"`.

## Identity and fingerprints

Patterns compare events by [`identity()`](../../api/index.md#behaviorweave.BehaviorEvent.identity):

1. an explicit `fingerprint`, when you set one;
2. `agent_name->target_agent` for handoffs and delegations;
3. otherwise the node, tool, or agent name; outcome events append their outcome.

```python
print(handoff.identity())  # triage->billing
print(failed.identity())  # search:failure
```

`BehaviorEvent.tool_call` derives the fingerprint from the tool name and a SHA-256 digest of
the canonical arguments (an HMAC-SHA256 digest when
[argument privacy](#argument-privacy) sets a `fingerprint_key`). Equivalent arguments always
match, regardless of key order, and the fingerprint never contains raw argument values:

```python
first = BehaviorEvent.tool_call("search", {"q": "x", "page": 1}, scope="s")
second = BehaviorEvent.tool_call("search", {"page": 1, "q": "x"}, scope="s")
assert first.fingerprint == second.fingerprint
assert "page" not in first.fingerprint
```

Arguments of any type can be fingerprinted: sets, tuples, dates, Pydantic models, and
arbitrary objects are canonicalized deterministically.

## Metadata values

Event metadata is a deep, immutable snapshot: mappings become read-only `FrozenMap`s, lists
and tuples become tuples, and sets become frozensets, so changing the original object after
the event is built never changes the event. Metadata may contain only these values, at any
depth:

- mappings with string keys, lists, tuples, sets, and frozensets;
- `None`, `str`, `bytes` (a `bytearray` is copied to `bytes`), `bool`, `int`, `float`, and
  `Decimal`;
- `datetime`, `date`, `time`, `timedelta`, `UUID`, and enum members.

Anything else, such as a mutable custom object, could still change after
the snapshot is taken, so it is rejected with `EventValidationError`. The message names the
location and the type, never the value. Convert such objects to plain data first, for example
with `dataclasses.asdict()` or Pydantic's `model_dump()`. The same rule applies to
`Intervention.metadata` (`PolicyConfigurationError`) and `BehaviorState` (`StateStoreError`).

```python
from behaviorweave import EventValidationError


class Cart:
    def __init__(self) -> None:
        self.items: list[str] = []


try:
    BehaviorEvent(EventType.CUSTOM, scope="s", metadata={"cart": Cart()})
except EventValidationError as error:
    print(str(error).split(";")[0])  # invalid metadata: ['cart'] is a Cart
```

## Argument privacy

Tool arguments often carry credentials and personal data, and a `tool_call` event reaches
callbacks, audit sinks, state stores, and telemetry.
[`ArgumentPrivacy`](../../api/index.md#behaviorweave.ArgumentPrivacy) controls two
independent things:

| Setting | Controls | Options |
| --- | --- | --- |
| `capture` | Whether `metadata["arguments"]` is recorded | `True` (redacted copy, the default) or `False` (nothing) |
| `identity` | Whether the event identity depends on the arguments | [`ArgumentIdentity.DIGEST`](../../api/index.md#behaviorweave.ArgumentIdentity) (default) or `TOOL_NAME` |
| `fingerprint_key` | How a `DIGEST` identity is computed | `None` (SHA-256) or a secret of at least 16 bytes (HMAC-SHA256) |
| `redactor` | What is removed from captured arguments | [`SensitiveKeyRedactor`](../../api/index.md#behaviorweave.SensitiveKeyRedactor) or any [`ArgumentRedactor`](../../api/index.md#behaviorweave.ArgumentRedactor) |

Raw arguments are never stored. By default, `SensitiveKeyRedactor` replaces with
`[REDACTED]`:

- the value of every key whose normalized name is, or ends with, a sensitive name such as
  `password`, `api_key`, `token`, `authorization`, `cookie`, `secret`, `session_id`,
  `private_key`, `credential`, `ssn`, or `card_number` (see
  [`DEFAULT_SENSITIVE_KEYS`](../../api/index.md#behaviorweave.DEFAULT_SENSITIVE_KEYS)), at
  any depth, including whole nested values. Names are compared ignoring case and
  punctuation, with one plural `s` removed, so `X-Api-Key`, `refreshTokens`, `api_keys`,
  and `client-secrets` all match, while `author` and `tokenizer` do not. Token counts such as
  `max_tokens` and `total_tokens` are exempt (see
  [`DEFAULT_EXEMPT_KEYS`](../../api/index.md#behaviorweave.DEFAULT_EXEMPT_KEYS));
- any string that contains a credential: `Bearer`/`Basic`/`Digest` headers, JSON Web Tokens,
  `sk-` keys, GitHub and Slack tokens, AWS access key IDs, and PEM private keys.

```python
login = BehaviorEvent.tool_call(
    "login",
    {
        "user": "ana",
        "passwords": ["hunter2", "hunter3"],
        "headers": {"X-Trace": "Bearer abcdefgh12345678"},
    },
    scope="s",
)
recorded = login.metadata["arguments"]
print(recorded["user"], recorded["passwords"])  # ana [REDACTED]
print(recorded["headers"]["X-Trace"])  # [REDACTED]
```

Add your own sensitive fields with `extra_keys`, and load the fingerprint key from a secret
manager or the environment, never from source code:

```python
import os
import secrets

from behaviorweave import (
    ArgumentIdentity,
    ArgumentPrivacy,
    SensitiveKeyRedactor,
)

# In production, provision the key once and share it with every process; the random
# fallback only suits a single local process.
key = os.environ.get("FINGERPRINT_KEY")
privacy = ArgumentPrivacy(
    redactor=SensitiveKeyRedactor(extra_keys={"email", "phone"}),
    fingerprint_key=bytes.fromhex(key) if key else secrets.token_bytes(32),
)
signup = BehaviorEvent.tool_call(
    "signup", {"email": "ana@example.com"}, scope="s", privacy=privacy
)
print(signup.metadata["arguments"])  # {'email': '[REDACTED]'}

hidden = BehaviorEvent.tool_call(
    "signup",
    {"email": "ana@example.com"},
    scope="s",
    privacy=ArgumentPrivacy(capture=False),
)
print("arguments" in hidden.metadata)  # False

anonymous = BehaviorEvent.tool_call(
    "signup",
    {"email": "ana@example.com"},
    scope="s",
    privacy=ArgumentPrivacy(capture=False, identity=ArgumentIdentity.TOOL_NAME),
)
print(anonymous.fingerprint, anonymous.identity())  # None signup
```

Choose the combination by what you need to correlate:

- **Capture with redaction** (the default) keeps a redacted copy for audit and debugging.
- **`capture=False`** keeps no arguments, but the `DIGEST` identity still lets patterns
  recognize a repeated call with the same arguments. The digest covers the original
  arguments, so calls that differ only in a redacted value keep distinct identities.
- **A `fingerprint_key`** makes that identity a keyed HMAC. A plain SHA-256 digest can be
  confirmed by anyone who guesses the arguments, which is easy for low-entropy values such
  as PINs, short passwords, or account numbers; an HMAC cannot be checked without the key.
  Use the same key in every process that shares a state store; changing it starts all
  argument-based identities afresh.
- **`identity=ArgumentIdentity.TOOL_NAME`** keeps nothing derived from the arguments: every
  call to a tool has the same identity, so repetition is counted per tool rather than per
  argument set.

For other identity rules, subclass `ArgumentPrivacy` and override
[`fingerprint()`](../../api/index.md#behaviorweave.ArgumentPrivacy.fingerprint), or set
`fingerprint=` on events you build yourself. Redaction and fingerprinting failures raise
`EventValidationError` without any argument value in the message.

Argument privacy covers what BehaviorWeave records. It cannot remove values from your own
code paths: the tool itself, your logs, custom metadata, `provenance_refs`, and `on_decision`
callbacks see whatever you pass them, so never copy raw arguments into them.

Pass the same object to the integrations that build events for you:
`BehaviorWeaveMiddleware(engine, argument_privacy=privacy)`,
`LangChainEventAdapter(argument_privacy=privacy)`, and
`LangGraphEventAdapter(argument_privacy=privacy)`.

## Idempotent delivery

Every event has an `event_id` (a random UUID by default). Redelivering an event that was
already processed, for example after a retry, a crash, or a resumed graph step, changes no
state. If the original decision was actionable, it is returned again, marked `duplicate`;
otherwise the result is a `noop` marked `duplicate`. A host that lost a decision can
therefore safely process the same event again and apply the answer; check
`decision.duplicate` before repeating side effects such as paging an operator. Events that
no policy's pattern observes leave no state behind, so their redelivery returns an unmarked
`noop`.

```python
from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    InterventionType,
    PolicyRule,
)

engine = BehaviorEngine(
    policies=[
        PolicyRule("stop", "repeated_tool_call", 1, InterventionType.STOP)
    ]
)
event = BehaviorEvent.tool_call("wipe", {"db": "prod"}, scope="ops")
first, again = (await engine.process(event)), (await engine.process(event))
print(first.intervention.kind.value, again.intervention.kind.value)  # stop stop
print(first.duplicate, again.duplicate)  # False True
```

Reuse an ID only when redelivering the same observation.

## Batch processing

`process_many` processes a batch, such as recorded events replayed through new policies, and
returns the decisions in input order. Events of one scope are processed one at a time in
their batch order; different scopes run concurrently, at most `concurrency` at once
(16 by default). Every item is validated before any is processed.

```python
batch = [
    BehaviorEvent.tool_call(
        "wipe", {"db": "prod"}, scope="ops", event_id="ops-1"
    ),
    BehaviorEvent.tool_call(
        "wipe", {"db": "dev"}, scope="dev", event_id="dev-1"
    ),
]
decisions = await engine.process_many(batch, concurrency=4)
print([d.intervention.kind.value for d in decisions])  # ['stop', 'stop']
```

If an event fails, `process_many` raises that error after cancelling the other in-flight scopes.
Events processed before the failure keep their effect, so retry the whole batch with the
same event IDs: the processed events are recognized as duplicates.

## Serialization

`to_dict()` and `to_json()` produce stable, JSON-safe representations. Metadata that is not
JSON-native is canonicalized rather than raising:

```python
print(call.to_dict()["event_type"])  # tool_call
```

!!! warning "Keep secrets out of event metadata"
    Argument privacy covers tool arguments only. Other `metadata` you attach is recorded as
    given, so never put credentials, tokens, or private model reasoning there.
