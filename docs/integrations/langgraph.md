# LangGraph

LangGraph owns execution, routing, persistence, and interrupts. BehaviorWeave observes node
executions and multi-agent activity and returns decisions; your graph decides how to route
on them.

BehaviorWeave does not intercept graph nodes on its own. A node is observed only when it
reports events itself (with the adapter below) or is wrapped by
[`BehaviorWeaveNodeGuard`](#guard-nodes). Tool calls inside a LangChain agent are observed
by [`BehaviorWeaveMiddleware`](langchain.md).

## Guard a loop with conditional edges

Report node executions with
[`LangGraphEventAdapter`](../api/index.md#behaviorweave.integrations.langgraph.LangGraphEventAdapter) and
route on terminal decisions:

```python
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from behaviorweave import BehaviorEngine, InterventionType, PolicyRule
from behaviorweave.integrations.langgraph import LangGraphEventAdapter

adapter = LangGraphEventAdapter()
engine = BehaviorEngine(
    policies=[
        PolicyRule(
            "loop-guard", "repeated_node_execution", 4, InterventionType.STOP
        )
    ]
)


class LoopState(TypedDict):
    steps: int
    stopped_by: str | None


async def work(state: LoopState) -> dict[str, object]:
    decision = await engine.process(adapter.node("work", scope="thread-7"))
    stopped = (
        decision.intervention.policy
        if decision.intervention.kind.is_terminal
        else None
    )
    return {"steps": state["steps"] + 1, "stopped_by": stopped}


def route(state: LoopState) -> str:
    return END if state["stopped_by"] else "work"


builder = StateGraph(LoopState)
builder.add_node("work", work)
builder.add_edge(START, "work")
builder.add_conditional_edges("work", route)
result = await builder.compile().ainvoke({"steps": 0, "stopped_by": None})
print(result)  # {'steps': 4, 'stopped_by': 'loop-guard'}
```

Inside real nodes, take the scope from the run configuration: accept a `config`
parameter and use `config["configurable"]["thread_id"]`.

## Guard nodes

[`BehaviorWeaveNodeGuard`](../api/index.md#behaviorweave.integrations.langgraph.BehaviorWeaveNodeGuard)
wraps node functions so that every run is reported and evaluated before the node runs, without
changing node code. A decision whose kind is in `block_on` (`stop` and `pause` by default)
skips the node: the guard returns `on_block(decision, state)` instead, or raises
`NodeBlockedError` when `on_block` is not set. Other decisions never change the node's
result; receive them with `on_decision`.

```python
from behaviorweave import InterventionDecision
from behaviorweave.integrations.langgraph import BehaviorWeaveNodeGuard


class DraftState(TypedDict):
    drafts: int
    stopped_by: str | None


def stop_drafting(
    decision: InterventionDecision, state: DraftState
) -> dict[str, object]:
    return {"stopped_by": decision.intervention.policy}


engine = BehaviorEngine(
    policies=[
        PolicyRule(
            "draft-cap", "repeated_node_execution", 3, InterventionType.STOP
        )
    ]
)
guard = BehaviorWeaveNodeGuard(
    engine, on_block=stop_drafting, track_outcomes=False
)


async def draft(state: DraftState) -> dict[str, object]:
    return {"drafts": state["drafts"] + 1}


def again(state: DraftState) -> str:
    return END if state["stopped_by"] else "draft"


builder = StateGraph(DraftState)
builder.add_node("draft", guard.wrap(draft))
builder.add_edge(START, "draft")
builder.add_conditional_edges("draft", again)
result = await builder.compile().ainvoke(
    {"drafts": 0, "stopped_by": None},
    {"configurable": {"thread_id": "doc-1"}},
)
print(result)  # {'drafts': 2, 'stopped_by': 'draft-cap'}
```

The third run of `draft` is blocked, so the graph ends after two drafts. Behavior details:

- **Scope.** The LangGraph `thread_id` by default; pass `scope=` as a string or as a
  function of the run configuration.
- **Sync and async.** `wrap` returns a node of the same kind and keeps its signature, so
  LangGraph still injects `config` and `runtime`.
- **Outcomes.** With `track_outcomes=True` (the default), each run is followed by a
  `success` or `failure` outcome. The node has already run, so outcome decisions only reach
  `on_decision`.
- **Interrupts, checkpoints, and replays.** Interrupts and other LangGraph control signals
  propagate unchanged and are not recorded as failures. Event IDs come from LangGraph's
  task identity, so a step replayed from a checkpoint or resumed after an interrupt is a
  redelivery: it is not counted again, and its decision is repeated. Call `interrupt()`
  from `on_decision` for human approval.
- **Routing.** `on_block` may return a `Command(goto=...)`. LangGraph adds that destination
  to the node's routing but still follows its static edges, so route this way only from
  nodes without static outgoing edges; otherwise return a state update that a conditional
  edge inspects, as above.

See [`21_langgraph_node_guard.py`](../examples/index.md) for a writer/reviewer loop.

## Multi-agent handoffs and delegation

Report control transfers as handoffs or delegations. The built-in `oscillation` pattern
detects agents bouncing work back and forth, and `delegation_streak` detects repeated
delegation to the same agent:

```python
engine = BehaviorEngine(
    policies=[
        PolicyRule("ping-pong", "oscillation", 2, InterventionType.REDIRECT)
    ]
)
hops = [
    ("triage", "billing"),
    ("billing", "triage"),
    ("triage", "billing"),
    ("billing", "triage"),
]
last = None
for source, target in hops:
    last = await engine.process(adapter.handoff(source, target, scope="case-9"))
print(last.intervention.kind.value)  # redirect
```

For LangGraph Swarm, stream the swarm and report each change of active agent; see
[`05_langgraph_swarm.py`](../examples/index.md).

## Adapter reference

| Method | Event |
| --- | --- |
| `node(node_name, *, scope, metadata=None, event_id=None)` | `node_execution` |
| `tool(tool_name, *, scope, arguments=None, event_id=None)` | `tool_call` |
| `outcome(outcome, *, scope, node_name=None, event_id=None)` | `outcome` |
| `handoff(source_agent, target_agent, *, scope, event_id=None)` | `agent_handoff` |
| `delegation(source_agent, target_agent, *, scope, event_id=None)` | `delegation` |

`LangGraphEventAdapter(argument_privacy=...)` controls how `tool` records arguments; see
[Argument privacy](../guide/concepts/events.md#argument-privacy).

## Reuse a LangGraph store

`LangGraphBehaviorStateStore` accepts any `BaseStore`, a namespace, and an optional TTL.
The backend must support TTL if you request it. Async operations pass through to the
backend without taking over its lifecycle.

```python
from langgraph.store.memory import InMemoryStore
from behaviorweave.integrations.langgraph import LangGraphBehaviorStateStore

backend = InMemoryStore()
state_store = LangGraphBehaviorStateStore(
    backend, namespace=("support", "behavior")
)
engine = BehaviorEngine(state_store=state_store)
```

Locks serialize updates within one adapter instance only. Share that instance in a process.
For cross-process atomicity, use the PostgreSQL or Redis reference store; see
[state and concurrency](../guide/concepts/state.md). The
[Postgres BaseStore example](https://github.com/smuniharish/behaviorweave/blob/master/examples/18_langgraph_store.py)
shows backend setup, TTL, namespace isolation, and cleanup.
