# Failure semantics

BehaviorWeave fails loudly and early. It never silently fails open, never fabricates
evidence, and never executes an intervention on its own.

## Error hierarchy

Every exception derives from [`BehaviorWeaveError`](../api/index.md#behaviorweave.BehaviorWeaveError). The
validation errors below are also `ValueError`s, because they report invalid input or
configuration.

| Exception | Raised when |
| --- | --- |
| [`EventValidationError`](../api/index.md#behaviorweave.EventValidationError) | An event has an empty scope or event ID, a naive timestamp, or an unknown event type or outcome; an adapter receives an unusable payload; the middleware cannot determine a scope. |
| [`PolicyConfigurationError`](../api/index.md#behaviorweave.PolicyConfigurationError) | A rule or pattern is invalid, IDs repeat, or a policy references a pattern the engine does not provide. Raised at construction time. |
| [`StateStoreError`](../api/index.md#behaviorweave.StateStoreError) | A state is invalid (for example, a negative count), cannot be deserialized, or a store receives a value that is not a `BehaviorState`. |
| [`NodeBlockedError`](../api/index.md#behaviorweave.integrations.langgraph.NodeBlockedError) | A node wrapped by `BehaviorWeaveNodeGuard` was blocked and no `on_block` handler is set. It carries the blocking `decision`. |

```python
from behaviorweave import (
    BehaviorEngine,
    BehaviorWeaveError,
    InterventionType,
    PolicyRule,
)

try:
    BehaviorEngine(
        policies=[
            PolicyRule("p", "repeated_tool_calls", 2, InterventionType.NUDGE)
        ]
    )
except BehaviorWeaveError as error:
    print(type(error).__name__)  # PolicyConfigurationError
```

## Runtime failures

- **Configuration errors** surface when the engine is created, never mid-run.
- **Store and pattern errors** propagate from `BehaviorEngine.process` with their original
  cause. The engine does not swallow them, so a broken durable store cannot silently disable
  your policies.
- **Audit sink errors** propagate to the caller after the decision is recorded. Processing
  the same event again returns that decision, so no intervention is lost.
- **Tool and node errors** under `BehaviorWeaveMiddleware` and `BehaviorWeaveNodeGuard` are
  recorded as failure outcomes before the exception propagates unchanged. LangGraph
  interrupts are not errors: they propagate without being recorded.
- **Redaction errors** from a custom `ArgumentRedactor` raise `EventValidationError` naming
  only the original exception type. The original exception is not chained, because its
  message or traceback could contain argument values.
- **Undeliverable guidance**, when a tool returns a `Command` without a `ToolMessage` for the
  call, is logged as a warning on the `behaviorweave` logger; the result is returned
  unchanged.

## Choosing a host policy

Because errors propagate, the host decides how to degrade. A service that prefers
availability can catch `BehaviorWeaveError` around `process` and continue without a
decision; a safety-critical workflow can treat any error as a `stop`.
