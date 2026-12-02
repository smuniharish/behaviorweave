# Public API

## Core

- `BehaviorEngine(*, policies=(), patterns=None, state_store=None, audit_sink=None)`
- `await engine.process(event) -> InterventionDecision`
- `await engine.process_many(events, *, concurrency=16) -> list[InterventionDecision]`:
  input order; serial per scope, concurrent across scopes; validates every item first.
- `await engine.expire_scope(scope) -> int` releases a finished scope's state.
- `await engine.flush()`, `await engine.close()`, async context manager.
- `PolicyRule(policy_id, pattern_id, threshold, intervention, ...)`: use keyword arguments
  for optional priority, cooldown, once-only, severity, and message settings.
- `BehaviorEvent.tool_call(name, arguments=None, *, scope=..., privacy=None, ...)` and
  node/outcome, retry, handoff, delegation, and `heartbeat(*, scope, timestamp=None)`
  factories. Events are deeply immutable.
- `ArgumentPrivacy(*, capture=True, redactor=SensitiveKeyRedactor(),
  identity=ArgumentIdentity.DIGEST, fingerprint_key=None)`: `capture` controls recording of
  redacted arguments; `identity` (`DIGEST` or `TOOL_NAME`) controls whether arguments shape
  the identity; `fingerprint_key` (bytes, at least 16) makes the digest an HMAC.
  `SensitiveKeyRedactor(sensitive_keys=DEFAULT_SENSITIVE_KEYS, *, extra_keys=(),
  exempt_keys=DEFAULT_EXEMPT_KEYS, secret_patterns=DEFAULT_SECRET_PATTERNS,
  replacement="[REDACTED]")`; keys match case- and punctuation-insensitively, with one plural
  `s` removed.
- Event, intervention, and state metadata accept only plain data (string-keyed mappings,
  sequences, sets, and immutable scalars); other objects raise a typed validation error.
- Pattern classes: `ConsecutivePattern`, `StreakPattern`, `OscillationPattern`,
  `FrequencyPattern(..., max_identities=256, expire_after=None)`,
  `SlidingWindowPattern(pattern_id, event_types, *, outcomes=frozenset(), duration=None,
  size=None, max_entries=256)`, `InactivityPattern(pattern_id, *, timeout,
  progress_types, progress_outcomes=frozenset())`, and `built_in_patterns()`.
- `decision.actionable`, `.duplicate`, `.suppressed`, `.intervention`, `.explanation`.
- `decision.to_dict()` / `InterventionDecision.from_dict(data)` round-trip decisions.

## ABC extension points

- `Pattern`: `pattern_id`, pure `matches(event)`, async `observe(event, store)`.
- `BehaviorStateStore`: async `get`, `update(key, fn)`, `put`, `delete`, `delete_scope(scope)`;
  optional `close`.
- `AuditSink`: async `write(record)`; optional `flush`, `close`.
- `ArgumentRedactor`: `redact(arguments) -> Mapping`.
- `InMemoryAuditSink(*, max_records=None).records` inspects audit; async `clear` resets it.
- `CompositeAuditSink(*sinks)` delivers to every sink and raises the first failure.
- `InMemoryBehaviorStateStore(ttl=None, *, clock=None)`: async `clear()` and
  `purge_expired`, in addition to the store contract.

The transform passed to `update` is synchronous and pure. An optimistic backend may invoke
it more than once. Keep state keys opaque.

## Integrations

`behaviorweave.integrations.langchain` exports:

- `BehaviorWeaveMiddleware(engine, *, scope=None, block_on=..., track_outcomes=True,
  on_decision=None, formatter=None, argument_privacy=None, name=None)`.
- `await middleware.halted(scope)` and `await middleware.release(scope)`.
- `LangChainEventAdapter` and `default_guidance`.

`behaviorweave.integrations.langgraph` exports:

- `BehaviorWeaveNodeGuard(engine, *, scope=None, block_on=(STOP, PAUSE), on_block=None,
  on_decision=None, track_outcomes=True)`; `guard.wrap(node, *, name=None)` returns a sync
  or async node. Without `on_block`, a blocked node raises `NodeBlockedError`.
- `LangGraphEventAdapter(*, argument_privacy=None)`.
- `LangGraphBehaviorStateStore(store, *, namespace=("behaviorweave", "state"), ttl=None)`.

The latter serializes updates only within one adapter instance; host owns backend lifecycle.

`behaviorweave.integrations.agxai` exports:

- `create_agxai_runtime(*, config=None, registry=None, application_id="behaviorweave",
  tenant_id="default", graph_id="graph", plugins=(), custom_state_capture=None,
  store=None, observability=None, attribution=None, explanation=None, policy=None,
  capture_policy=None)`.
- `instrument_graph(graph, *, runtime=None)`.
- `AgxaiEventAdapter`, `AgxaiAuditSink(runtime)`.
- `BehaviorWeaveObservability(engine, *, delegate=None, scope=thread_scope,
  on_decision=None, adapter=None)`.

`behaviorweave.integrations.opentelemetry` (`otel` extra) exports
`OpenTelemetryMetricsSink(*, meter_provider=None)`, counting decisions in the
`behaviorweave.decisions` metric (`DECISIONS_METRIC`); scopes are never attributes.

The observability hook receives `(canonical_event, decision)`; middleware's hook receives
`(decision, behavior_event)`. Both may be async. Formatters remain synchronous.

See the [generated API](https://behaviorweave.readthedocs.io/en/latest/api/) for full
signatures and the `behaviorweave.testing` contract ABCs.
