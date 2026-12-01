"""Guidance delivery for tools that return LangGraph ``Command`` objects or result lists."""

import logging
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallRequest
from langchain.messages import AIMessage, HumanMessage, ToolMessage
from langchain.tools import ToolRuntime, tool
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from behaviorweave import BehaviorEngine, InterventionType, PolicyRule
from behaviorweave.integrations.langchain import BehaviorWeaveMiddleware
from support import ScriptedChatModel, tool_call, tool_request

GUIDANCE = "[BehaviorWeave:nudge] Reuse the result."


def _middleware(*, threshold: int = 1, **kwargs: Any) -> BehaviorWeaveMiddleware:
    engine = BehaviorEngine(
        policies=[
            PolicyRule(
                "n",
                "repeated_tool_call",
                threshold,
                InterventionType.NUDGE,
                message="Reuse the result.",
            )
        ]
    )
    return BehaviorWeaveMiddleware(engine, track_outcomes=False, **kwargs)


def _reply(call_id: str = "call-1", content: str = "done", **kwargs: Any) -> ToolMessage:
    return ToolMessage(content=content, tool_call_id=call_id, **kwargs)


async def _run(
    result: Any, *, asynchronous: bool, middleware: BehaviorWeaveMiddleware | None = None
) -> Any:
    middleware = middleware or _middleware()
    request = tool_request()
    if asynchronous:

        async def ahandler(request: ToolCallRequest) -> Any:
            return result

        return await middleware.awrap_tool_call(request, ahandler)
    return middleware.wrap_tool_call(request, lambda request: result)


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def asynchronous(request: pytest.FixtureRequest) -> bool:
    return request.param


async def test_command_update_keeps_state_routing_and_other_messages(asynchronous: bool) -> None:
    earlier = HumanMessage(content="hi", id="h1")
    other_call = _reply("call-0", "older")
    command = Command(
        update={"messages": [earlier, other_call, _reply()], "ticket": {"id": 7}, "count": 2},
        goto="review",
    )
    result = await _run(command, asynchronous=asynchronous)
    assert isinstance(result, Command)
    assert result.goto == "review"
    assert result.graph is None
    update: Any = result.update
    assert update["ticket"] == {"id": 7}
    assert update["count"] == 2
    messages = update["messages"]
    assert messages[0] is earlier
    assert messages[1] is other_call, "only the message answering this call changes"
    assert messages[2].content == f"done\n{GUIDANCE}"
    assert messages[2].tool_call_id == "call-1"
    original: Any = command.update
    assert original["messages"][2].content == "done", "the original Command is untouched"


async def test_parent_handoff_keeps_its_graph_target(asynchronous: bool) -> None:
    handoff = Command(
        graph=Command.PARENT,
        goto="billing_agent",
        update={"messages": [AIMessage(content="", id="a1"), _reply(content="Transferred")]},
    )
    result = await _run(handoff, asynchronous=asynchronous)
    assert (result.graph, result.goto) == (Command.PARENT, "billing_agent")
    assert result.update["messages"][-1].content == f"Transferred\n{GUIDANCE}"


async def test_message_dictionaries_and_single_messages(asynchronous: bool) -> None:
    as_dict = Command(
        update={"messages": [{"role": "tool", "tool_call_id": "call-1", "content": "x"}]}
    )
    result = await _run(as_dict, asynchronous=asynchronous)
    assert result.update["messages"] == [
        {"role": "tool", "tool_call_id": "call-1", "content": f"x\n{GUIDANCE}"}
    ]
    single = Command(update={"messages": _reply()})
    assert (
        (await _run(single, asynchronous=asynchronous))
        .update["messages"]
        .content.endswith(GUIDANCE)
    )
    typed = Command(
        update={"messages": [{"type": "tool", "tool_call_id": "call-1", "content": ""}]}
    )
    assert (await _run(typed, asynchronous=asynchronous)).update["messages"][0][
        "content"
    ] == GUIDANCE


async def test_pair_and_list_updates(asynchronous: bool) -> None:
    pairs = Command(update=[("ticket", 1), ("messages", [_reply()])], goto="next")
    result = await _run(pairs, asynchronous=asynchronous)
    assert result.update[0] == ("ticket", 1)
    channel, messages = result.update[1]
    assert channel == "messages"
    assert messages[0].content == f"done\n{GUIDANCE}"
    assert result.goto == "next"

    bare_list = Command(update=[_reply()])
    assert (await _run(bare_list, asynchronous=asynchronous)).update[0].content.endswith(GUIDANCE)

    results = [Command(goto="x"), _reply()]
    rewritten = await _run(results, asynchronous=asynchronous)
    assert rewritten[0] is results[0]
    assert rewritten[1].content.endswith(GUIDANCE)


@pytest.mark.parametrize(
    "result",
    [
        Command(goto="elsewhere"),
        Command(update={"ticket": 1}),
        Command(update={"messages": [_reply("other-call")]}),
        Command(update=[("ticket", 1)]),
        Command(update=[("messages", [_reply("other-call")]), ("ticket", 1)]),
        Command(update={"messages": [{"role": "user", "content": "hi"}]}),
        [_reply("other-call")],
    ],
    ids=[
        "no-update",
        "no-messages",
        "other-call",
        "pairs-without-messages",
        "pairs-other-call",
        "not-tool",
        "list",
    ],
)
async def test_undeliverable_guidance_is_logged_and_the_result_kept(
    result: Any, asynchronous: bool, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="behaviorweave.integrations.langchain.middleware"):
        assert await _run(result, asynchronous=asynchronous) is result
    assert "was not delivered" in caplog.text
    assert "call-1" in caplog.text


async def test_no_intervention_leaves_commands_untouched(
    asynchronous: bool, caplog: pytest.LogCaptureFixture
) -> None:
    command = Command(update={"messages": [_reply()]}, goto="x")
    with caplog.at_level(logging.WARNING):
        result = await _run(command, asynchronous=asynchronous, middleware=_middleware(threshold=5))
    assert result is command
    assert not caplog.records


async def test_call_and_outcome_guidance_are_joined(asynchronous: bool) -> None:
    engine = BehaviorEngine(
        policies=[
            PolicyRule("n", "repeated_tool_call", 1, InterventionType.NUDGE, message="One."),
            PolicyRule("w", "success_streak", 1, InterventionType.WARNING, message="Two."),
        ]
    )
    command = Command(update={"messages": [_reply()]})
    result = await _run(
        command, asynchronous=asynchronous, middleware=BehaviorWeaveMiddleware(engine)
    )
    assert result.update["messages"][0].content == (
        "done\n[BehaviorWeave:nudge] One.\n[BehaviorWeave:warning] Two."
    )


async def test_command_error_status_counts_as_failure() -> None:
    engine = BehaviorEngine(
        policies=[PolicyRule("esc", "failure_streak", 2, InterventionType.ESCALATE)]
    )
    middleware = BehaviorWeaveMiddleware(engine)
    failed = Command(update={"messages": [_reply(status="error")]})
    as_dict = Command(
        update={"messages": [{"role": "tool", "tool_call_id": "call-1", "status": "error"}]}
    )
    middleware.wrap_tool_call(tool_request(call_id="call-1", messages=[1]), lambda r: failed)
    result: Any = middleware.wrap_tool_call(
        tool_request(call_id="call-1", messages=[1, 2, 3]), lambda r: as_dict
    )
    assert "[BehaviorWeave:escalate]" in result.update["messages"][0]["content"]


@tool
def lookup(order: str, runtime: ToolRuntime) -> Command[Any]:
    """Look up an order and record the answer in the conversation."""
    return Command(
        update={
            "messages": [
                ToolMessage(content=f"order {order}: shipped", tool_call_id=runtime.tool_call_id)
            ]
        }
    )


def _agent(middleware: BehaviorWeaveMiddleware) -> Any:
    model = ScriptedChatModel(
        messages=iter(
            [
                tool_call("lookup", {"order": "A1"}, "c1"),
                tool_call("lookup", {"order": "A1"}, "c2"),
                AIMessage(content="done"),
            ]
        )
    )
    return create_agent(model, [lookup], middleware=[middleware], checkpointer=InMemorySaver())


def _tool_contents(result: dict[str, Any]) -> list[object]:
    return [m.content for m in result["messages"] if isinstance(m, ToolMessage)]


def test_agent_delivers_guidance_for_command_tools_sync() -> None:
    config: RunnableConfig = {"configurable": {"thread_id": "sync"}}
    result = _agent(_middleware(threshold=2)).invoke(
        {"messages": [{"role": "user", "content": "Where is A1?"}]}, config
    )
    assert _tool_contents(result) == ["order A1: shipped", f"order A1: shipped\n{GUIDANCE}"]


async def test_agent_delivers_guidance_for_command_tools_async() -> None:
    config: RunnableConfig = {"configurable": {"thread_id": "async"}}
    result = await _agent(_middleware(threshold=2)).ainvoke(
        {"messages": [{"role": "user", "content": "Where is A1?"}]}, config
    )
    assert _tool_contents(result) == ["order A1: shipped", f"order A1: shipped\n{GUIDANCE}"]
