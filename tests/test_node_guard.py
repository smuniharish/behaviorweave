import inspect
import operator
from collections.abc import Mapping
from typing import Annotated, Any, TypedDict

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    EventType,
    EventValidationError,
    Intervention,
    InterventionDecision,
    InterventionType,
    Outcome,
    PolicyRule,
)
from behaviorweave.integrations.langgraph import BehaviorWeaveNodeGuard, NodeBlockedError


class State(TypedDict, total=False):
    n: Annotated[int, operator.add]
    stopped: bool


def _engine(threshold: int = 3, **rule: Any) -> BehaviorEngine:
    return BehaviorEngine(
        policies=[
            PolicyRule("stop", "repeated_node_execution", threshold, InterventionType.STOP, **rule)
        ]
    )


def _loop_graph(guard: BehaviorWeaveNodeGuard, node: Any) -> Any:
    builder = StateGraph(State)
    builder.add_node("loop", guard.wrap(node))
    builder.add_edge(START, "loop")
    builder.add_conditional_edges("loop", lambda s: END if s.get("stopped") else "loop")
    return builder.compile(checkpointer=InMemorySaver())


def _config(thread: str = "t") -> RunnableConfig:
    return {"configurable": {"thread_id": thread}}


def _loop(state: State) -> State:
    return {"n": 1}


async def _aloop(state: State) -> State:
    return {"n": 1}


@pytest.mark.parametrize("node", [_loop, _aloop])
async def test_blocked_node_returns_on_block_output(node: Any) -> None:
    seen: list[tuple[str, str, bool]] = []

    async def record(decision: InterventionDecision, event: BehaviorEvent) -> None:
        seen.append((event.event_type.value, decision.intervention.kind.value, decision.duplicate))

    guard = BehaviorWeaveNodeGuard(
        _engine(), on_block=lambda decision, state: {"stopped": True}, on_decision=record
    )
    result = await _loop_graph(guard, node).ainvoke({"n": 0}, _config())
    assert result == {"n": 2, "stopped": True}
    assert seen == [
        ("node_execution", "noop", False),
        ("outcome", "noop", False),
        ("node_execution", "noop", False),
        ("outcome", "noop", False),
        ("node_execution", "stop", False),
    ]


def test_sync_graph_without_on_block_raises_node_blocked_error() -> None:
    guard = BehaviorWeaveNodeGuard(_engine(message="Too many loops."))
    with pytest.raises(NodeBlockedError, match=r"\(stop\): Too many loops\.") as excinfo:
        _loop_graph(guard, _loop).invoke({"n": 0}, _config())
    assert excinfo.value.decision.intervention.kind is InterventionType.STOP


async def test_async_on_block_can_route_with_a_command() -> None:
    async def on_block(decision: InterventionDecision, state: Any) -> Command[Any]:
        return Command(update={"stopped": True}, goto=END)

    async def again(state: State) -> Command[Any]:
        return Command(update={"n": 1}, goto="loop")

    guard = BehaviorWeaveNodeGuard(_engine(threshold=2), on_block=on_block)
    builder = StateGraph(State)
    builder.add_node("loop", guard.wrap(again), destinations=("loop", END))
    builder.add_edge(START, "loop")
    app = builder.compile()
    assert await app.ainvoke({"n": 0}, _config()) == {"n": 1, "stopped": True}


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_interrupted_step_is_replayed_as_a_duplicate(asynchronous: bool) -> None:
    events: list[tuple[str, bool]] = []
    guard = BehaviorWeaveNodeGuard(
        _engine(threshold=99),
        on_decision=lambda d, e: events.append((e.event_id, d.duplicate)),
    )

    def ask(state: State) -> State:
        return {"n": interrupt("how many?")}

    async def ask_async(state: State) -> State:
        return {"n": interrupt("how many?")}

    builder = StateGraph(State)
    builder.add_node("ask", guard.wrap(ask_async if asynchronous else ask, name="ask"))
    builder.add_edge(START, "ask")
    builder.add_edge("ask", END)
    app = builder.compile(checkpointer=InMemorySaver())
    first = await app.ainvoke({"n": 0}, _config())
    assert "__interrupt__" in first
    assert len(events) == 1, "an interrupt is not recorded as a failure"
    assert await app.ainvoke(Command(resume=5), _config()) == {"n": 5}
    (node_id, first_dup), (replay_id, replay_dup), (outcome_id, _) = events
    assert node_id == replay_id
    assert node_id.startswith("node:")
    assert (first_dup, replay_dup) == (False, True)
    assert outcome_id == f"{node_id}:success"


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_failures_are_recorded_and_reraised(asynchronous: bool) -> None:
    engine = BehaviorEngine(
        policies=[PolicyRule("esc", "failure_streak", 1, InterventionType.ESCALATE)]
    )
    decisions: list[tuple[EventType, Outcome | None, InterventionType]] = []
    guard = BehaviorWeaveNodeGuard(
        engine,
        on_decision=lambda d, e: decisions.append((e.event_type, e.outcome, d.intervention.kind)),
    )

    def broken(state: State) -> State:
        raise ValueError("bad input")

    async def abroken(state: State) -> State:
        raise ValueError("bad input")

    builder = StateGraph(State)
    builder.add_node("work", guard.wrap(abroken if asynchronous else broken))
    builder.add_edge(START, "work")
    app = builder.compile()
    if asynchronous:
        with pytest.raises(ValueError, match="bad input"):
            await app.ainvoke({"n": 0}, _config())
    else:
        with pytest.raises(ValueError, match="bad input"):
            app.invoke({"n": 0}, _config())
    assert decisions[-1] == (EventType.OUTCOME, Outcome.FAILURE, InterventionType.ESCALATE)


async def test_wrapped_node_keeps_its_signature_and_receives_config() -> None:
    received: list[str] = []

    def node(state: State, config: RunnableConfig) -> State:
        received.append(config["configurable"]["thread_id"])
        return {"n": 1}

    guard = BehaviorWeaveNodeGuard(_engine(threshold=99), track_outcomes=False)
    wrapped = guard.wrap(node)
    assert wrapped.__name__ == "node"
    assert inspect.unwrap(wrapped) is node
    builder = StateGraph(State)
    builder.add_node("node", wrapped)
    builder.add_edge(START, "node")
    assert await builder.compile().ainvoke({"n": 0}, _config("cfg")) == {"n": 1}
    assert received == ["cfg"]


async def test_scope_resolution() -> None:
    scopes: list[str] = []
    record = lambda d, e: scopes.append(e.scope)  # noqa: E731
    fixed = BehaviorWeaveNodeGuard(_engine(99), scope="fixed", on_decision=record)
    derived = BehaviorWeaveNodeGuard(
        _engine(99),
        scope=lambda config: f"user:{config['configurable']['user']}",
        on_decision=record,
        track_outcomes=False,
    )
    for guard in (fixed, derived):
        builder = StateGraph(State)
        builder.add_node("loop", guard.wrap(_loop))
        builder.add_edge(START, "loop")
        await builder.compile().ainvoke({"n": 0}, {"configurable": {"user": "ann"}})
    assert scopes == ["fixed", "fixed", "user:ann"]

    unscoped = BehaviorWeaveNodeGuard(_engine(99))
    builder = StateGraph(State)
    builder.add_node("loop", unscoped.wrap(_loop))
    builder.add_edge(START, "loop")
    with pytest.raises(EventValidationError, match="needs a scope"):
        await builder.compile().ainvoke({"n": 0})


async def test_nodes_called_outside_a_graph_use_fresh_event_ids() -> None:
    events: list[BehaviorEvent] = []
    guard = BehaviorWeaveNodeGuard(
        _engine(2), scope="direct", on_decision=lambda d, e: events.append(e)
    )
    blocked = guard.wrap(_aloop, name="direct_node")
    assert await blocked(state={"n": 0}) == {"n": 1}
    with pytest.raises(NodeBlockedError):
        await blocked({"n": 0})
    assert events[0].event_id != events[2].event_id
    assert events[0].node_name == "direct_node"
    assert events[0].thread_id is None

    states: list[Mapping[str, Any] | None] = []
    capture = BehaviorWeaveNodeGuard(
        _engine(1), scope="kw", on_block=lambda d, state: states.append(state) or {}
    )
    assert capture.wrap(_loop)(state={"n": 7}) == {}
    assert states == [{"n": 7}]


def test_wrap_needs_a_usable_name() -> None:
    names: list[str | None] = []
    guard = BehaviorWeaveNodeGuard(
        _engine(), scope="s", on_decision=lambda d, e: names.append(e.node_name)
    )
    with pytest.raises(EventValidationError, match="name="):
        guard.wrap(lambda state: state)
    assert guard.wrap(lambda state: state, name="identity")({"n": 1}) == {"n": 1}
    assert names == ["identity", "identity"]


def test_block_on_is_normalized() -> None:
    # pyrefly: ignore[bad-argument-type]
    guard = BehaviorWeaveNodeGuard(_engine(), block_on=["stop"])
    assert guard.block_on == frozenset({InterventionType.STOP})


def test_node_blocked_error_falls_back_to_the_reason() -> None:
    decision = InterventionDecision(
        Intervention(InterventionType.PAUSE, reason="paused by policy", scope="s")
    )
    assert (
        str(NodeBlockedError(decision)) == "node blocked by BehaviorWeave (pause): paused by policy"
    )
