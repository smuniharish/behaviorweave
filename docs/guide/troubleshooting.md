# Troubleshooting

| Symptom | Check |
| --- | --- |
| Engine rejects a custom component | Subclass the appropriate ABC and implement all abstract methods. |
| Counts leak between conversations | Use a separate scope/thread ID for each conversation. |
| No tool intervention | Check pattern ID, threshold, scope, and `block_on`; only configured kinds block. |
| Stream ended without a failure streak | Cancellation and interruption are not failure outcomes. |
| Resumed tool still blocked | Inspect `await middleware.halted(scope)` and explicitly `await middleware.release(scope)`. |
| Guidance missing after a `Command` tool | The `Command` must include a `ToolMessage` for the call; look for the warning on the `behaviorweave` logger. |
| Guarded node never observed | Only nodes wrapped with `guard.wrap` or that report events are observed. |
| Graph keeps going after `on_block` routes | Static edges still run; use a conditional edge on a state update instead of `Command(goto=...)`. |
| Frequency count restarted | Raise `max_identities` or `expire_after`; eviction and expiry forget an identity, including its cooldowns, and restart it at 1. |
| Inactivity never fires | Patterns run only on events; send `BehaviorEvent.heartbeat` events periodically. |
| Secret visible in audit records | Add the key with `ArgumentPrivacy(redactor=SensitiveKeyRedactor(extra_keys=...))`, or set `capture=False`; check that custom metadata and `provenance_refs` carry no raw arguments. |
| `EventValidationError: invalid metadata` | Metadata accepts only plain data; convert custom objects with `dataclasses.asdict()` or `model_dump()`. |
| Unexpected duplicate | Event IDs identify delivery, not argument identity; use a new ID for a new event. |
| State lost on restart | Use durable storage rather than the in-memory default. |
| Replicas lose increments | Use cross-process atomic updates, not the LangGraph adapter's instance-local locks. |
| psycopg fails on Windows | Run on `asyncio.SelectorEventLoop`; the examples' `common.run` configures it. |
| Podman connection hangs on localhost | Try `127.0.0.1` and check published ports and container health. |
| No exported spans | Check OTLP/HTTP port/path, exporter dependencies, and `await runtime.close()`. |

Backend, audit, and hook failures propagate; do not replace them with success-shaped defaults.
See [failure strategy](../architecture/failure-strategy.md) and [security](../security.md).
