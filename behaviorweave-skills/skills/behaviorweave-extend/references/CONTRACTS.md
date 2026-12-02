# Extension contracts

## State store

```python
from behaviorweave import InMemoryBehaviorStateStore
from behaviorweave.testing import BehaviorStateStoreContract


class TestCustomBackend(BehaviorStateStoreContract):
    async def make_store(self):
        return InMemoryBehaviorStateStore()


TestCustomBackend().test_concurrent_updates_of_one_key_are_serialized()
```

Replace the factory with a fresh, ready backend; the contract closes it after each test.
Override `run_scenario` if the driver needs a particular event loop.

Reference PostgreSQL/Redis stores and live contract tests are in the
[repository](https://github.com/smuniharish/behaviorweave/tree/master/examples).
Validate expiry separately and inject independent backend clients to test replica races.
For `delete_scope`, keep a scope index or query on the stored `scope` field; an index must
follow a key whose state moves to another scope.

## Pattern

Implement `pattern_id`, `matches(event)`, and `async observe(event, store)`.
Use `dataclasses.replace` so engine cooldown/emission fields survive. Use an unambiguous,
scope-qualified key; never depend on private built-in key layouts. Stores are atomic per key
only, so keep everything one decision depends on in one state. The engine records fired
policies through `async commit(observation, store, fn)`; override it only when the
observation's history lives inside a larger state (as `FrequencyPattern` does).

Subclass `PatternContract`; implement `make_pattern()` and `make_event(scope, index)`.
Make events that match the custom pattern. The inherited tests check determinism, duplicate
delivery, scope isolation, observation consistency, and policy history recorded by `commit`.

## Audit

Subclass `AuditSink`. The record includes the original event, winning pattern observation,
state snapshot, and returned decision, all deeply immutable. Tool arguments in event metadata
are already redacted by the event's `ArgumentPrivacy`; other metadata is recorded as given,
so it must not carry raw arguments or secrets.
Flush/close resources you own, not injected shared clients.

## Argument redactor

Subclass `ArgumentRedactor` and implement `redact(arguments)`. The input is canonical
(string-keyed mappings, lists, JSON scalars); return a new mapping without sensitive values.
Pass it as `ArgumentPrivacy(redactor=...)`. Exceptions are reported as
`EventValidationError` naming only the exception type.

For a custom identity rule, subclass `ArgumentPrivacy` and override
`fingerprint(tool_name, arguments)`; return a string, or `None` to identify calls by tool
name. Never return or log raw argument values.
