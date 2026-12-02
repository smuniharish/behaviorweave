# Security and privacy

BehaviorWeave evaluates observable execution metadata. It is designed so that the data it
keeps is minimal, bounded, and free of model reasoning.

## What BehaviorWeave stores

| Data | Where | Notes |
| --- | --- | --- |
| Event identity | Pattern state | Tool calls are identified by the tool name and a SHA-256 (or keyed HMAC-SHA256) digest of the arguments, or by the tool name alone with `ArgumentIdentity.TOOL_NAME`; never by raw argument values. |
| Counts and timestamps | Pattern state | Current count, run start, last event time. |
| Recent event IDs and decisions | Pattern state | The 256 most recent IDs per history and the decisions emitted for them, for idempotency. |
| Fired policies and cooldowns | Pattern state | Policy IDs and cooldown expiry times. |
| Halted scopes | Engine state store | Scopes halted by an outcome decision, until released or expired. |

Events themselves are not stored. If you configure an `audit_sink`, the records it receives
contain the full event snapshot, including its metadata (with tool arguments already
redacted), and their retention is up to you.

## Tool argument privacy

Tool arguments are redacted when the event is built, before they reach event metadata, so
every later consumer (`on_decision` hooks, audit sinks, OpenTelemetry, agxai provenance, and
serialized events) sees only the redacted copy. The middleware and both adapters apply the
same policy. By default:

- values of sensitive keys such as `password`, `api_key`, `access_token`, `refresh_token`,
  `private_key`, `client_secret`, `session_id`, `credential`, `authorization`, `cookie`,
  `secret`, `ssn`, and `card_number` are replaced with `[REDACTED]` at any depth. Keys match
  ignoring case and punctuation and with one plural `s` removed, and a key that ends with a
  sensitive name (`x_api_key`, `githubToken`, `api_keys`, `refreshTokens`) matches too;
  token counts such as `max_tokens` are exempt;
- whole strings that contain a credential (`Bearer`, `Basic`, and `Digest` headers, JSON Web
  Tokens, `sk-` keys, GitHub, Slack, and AWS keys, PEM private keys) are replaced, wherever
  they appear;
- fingerprints are unkeyed SHA-256 digests of the original arguments.

Capture and identity are configured separately:

| Configuration | Recorded arguments | Argument-derived identity |
| --- | --- | --- |
| `ArgumentPrivacy()` | Redacted copy | SHA-256 digest |
| `ArgumentPrivacy(fingerprint_key=key)` | Redacted copy | HMAC-SHA256 digest |
| `ArgumentPrivacy(capture=False, fingerprint_key=key)` | None | HMAC-SHA256 digest |
| `ArgumentPrivacy(capture=False, identity=ArgumentIdentity.TOOL_NAME)` | None | None |

An unkeyed SHA-256 digest does not hide low-entropy values: anyone who holds a fingerprint
can confirm a guessed PIN, short password, or account number. Whenever repeated-call
detection must correlate such arguments, set a `fingerprint_key` of at least 16 random bytes
loaded from a secret manager or the environment, and share it only with the processes that
share the state store. When correlation is not needed, use `ArgumentIdentity.TOOL_NAME`.
Add application-specific personal data with `extra_keys` or a custom `ArgumentRedactor`.
Redaction and fingerprinting errors never include argument values. See
[Argument privacy](guide/concepts/events.md#argument-privacy).

Event metadata, intervention metadata, and states are deep, immutable snapshots that accept
only plain data; mutable custom objects are rejected, so nothing recorded can change after
the fact. See [Metadata values](guide/concepts/events.md#metadata-values).

## Guidance

- **Keep secrets out of other metadata.** Argument privacy covers the arguments that
  BehaviorWeave records. It cannot remove values from your own code paths: the tool itself,
  your logs, custom event metadata, `provenance_refs`, and `on_decision` callbacks see
  whatever you give them. Never copy raw arguments, credentials, tokens, or private model
  reasoning into them, keep provenance references opaque (IDs, not content), and treat audit
  records with the same care as the tool calls themselves.
- **Review the redaction defaults.** Key-based redaction cannot recognize personal data
  stored under ordinary names such as `email` or `query`; add such keys with `extra_keys`,
  or disable capture.
- **Choose scopes deliberately.** A scope is an isolation boundary. Include the tenant in
  multi-tenant scopes, for example `"tenant-7:thread-42"`.
- **Treat the in-memory store as process-local.** It is not a durable or shared security
  boundary. Release finished conversations with `await engine.expire_scope(scope)` or a `ttl`.
- **Keep credentials in the environment.** The examples read provider credentials only from
  environment variables; `.env` files are git-ignored.
- **No code execution from configuration.** Policies are plain data. Serialized states are
  JSON and are never evaluated.

## Reporting a vulnerability

Please report vulnerabilities privately through
[GitHub security advisories](https://github.com/smuniharish/behaviorweave/security/advisories/new)
rather than public issues. See the repository's
[security policy](https://github.com/smuniharish/behaviorweave/blob/master/SECURITY.md) for
supported versions and response expectations.
