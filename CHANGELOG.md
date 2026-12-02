# Changelog

## [1.3.0]

- Sensitive keys match in singular and plural form and in any casing (`api_keys`,
  `refreshTokens`, `client-secrets`), and the defaults cover private keys, client secrets,
  session IDs, credentials, connection strings, DSNs, JWTs, and one-time passwords. Model
  token counts such as `max_tokens` stay readable through `DEFAULT_EXEMPT_KEYS`, configurable
  with `SensitiveKeyRedactor(exempt_keys=...)`.
- `ArgumentPrivacy(identity=ArgumentIdentity.TOOL_NAME)` keeps nothing derived from tool
  arguments, alongside `capture=False` for recorded arguments. Fingerprint keys must be at
  least 16 bytes, and fingerprinting errors never include argument values.
- Event, intervention, and state metadata accept only plain data, so every snapshot is
  deeply immutable; other objects raise a typed validation error naming their location.
- `FrequencyPattern` keeps all identities of a bounded scope in one state, so counting,
  eviction, and expiry stay consistent across processes sharing any store. `Pattern.commit`
  lets a pattern record fired policies in its own state layout, and `PatternContract`
  verifies it.
- Faster immutable snapshots, and frequency figures in `scripts/benchmark.py`.
- The tool-argument privacy example reads its fingerprint key from the environment and
  prints no tool arguments.

## [1.2.0]

- Tool-call arguments are redacted before they reach events, callbacks, audit sinks, state
  stores, and telemetry. `ArgumentPrivacy` controls capture, redaction, and HMAC
  fingerprints; `SensitiveKeyRedactor` matches credential and personal-data keys at any depth
  plus credential-shaped strings, and accepts custom keys and patterns; `ArgumentRedactor`
  is the ABC for custom redaction. The LangChain middleware and both event adapters take
  `argument_privacy`.
- `FrequencyPattern` keeps a bounded number of identities per scope (`max_identities`,
  least recently seen evicted first) and can expire idle identities (`expire_after`).
- `SlidingWindowPattern` counts matching events in a time window, an event window, or both;
  `InactivityPattern` counts periods without progress; `BehaviorEvent.heartbeat()` marks the
  passage of time for silent scopes. Both follow event time and handle late and duplicate
  events deterministically.
- `BehaviorWeaveNodeGuard` applies policies to LangGraph nodes without changing them, with
  blocking, `on_block` outputs, decision hooks, outcome tracking, and interrupt-safe replay.
- The LangChain middleware delivers guidance in tool results that are LangGraph `Command`
  objects or result lists, preserving routing, handoffs, and every other state update.
- Events, interventions, states, and audit records are deeply immutable snapshots.
- `InMemoryAuditSink(max_records=...)` keeps only the latest records.
- Three new examples: LangGraph node guard, tool-argument privacy, and temporal patterns.
- OpenTelemetry dependencies raised to 1.45.3.
- Live PyPI download statistics in the README and documentation home.

## [1.1.1]

- Upgrade the agxai integration to agxai 2's typed request models and immutable records.
- Simplify internal-flow diagrams while preserving documented integration and policy contracts.
- Document optional upstream Agent Skills and correct the security and examples guides.
- Refresh the dependency lock and documentation build requirements.
- Remove automated release publishing; releases remain maintainer-controlled.

## [1.1.0]

- Async engine processing, storage, patterns, audit sinks, and lifecycle.
- ABC extension contracts for custom state stores, patterns, and audit sinks.
- agxai integration with every runtime setting and capability injectable.
- `AgxaiAuditSink` records intervention evidence and decisions in the active run.
- `BehaviorWeaveObservability` evaluates captured events while preserving the exporter.
- `LangGraphBehaviorStateStore` reuses a host application's BaseStore and namespace.
- Middleware halts persist in the engine's state store; decision hooks may be async.
- `process_many` processes batches in input order, serial per scope and concurrent across
  scopes; `expire_scope` releases a finished conversation's state through the store's
  `delete_scope`.
- `CompositeAuditSink` fans audit records out to several sinks.
- `OpenTelemetryMetricsSink` (`otel` extra) counts decisions in the `behaviorweave.decisions`
  metric.
- Serializable intervention decisions and reusable store/pattern conformance tests.
- Twenty async examples, including PostgreSQL, Redis, OpenTelemetry, and batch replay.
- Zensical documentation, integration and extension Agent Skills, pyrefly, uv packaging,
  Python 3.12-3.15 validation, and 100% source branch coverage.

## [1.0.0]

- Deterministic behavioral policies, LangChain middleware, scope isolation, idempotent
  event delivery, concurrency tests, and executable documentation.

## [0.1.0]

- Initial behavioral pattern and intervention engine.
