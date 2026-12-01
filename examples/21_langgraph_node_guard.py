"""Guard LangGraph nodes with BehaviorWeave without changing the nodes themselves.

The same writer/reviewer loop as example 03, but the nodes contain no BehaviorWeave code.
``BehaviorWeaveNodeGuard.wrap`` records a node execution each time a wrapped node runs and
evaluates the policies before the node body. When the revision budget is exhausted, the
guard skips the writer and returns the ``on_block`` update instead, and a conditional edge
routes the graph to END with the latest draft.

Run:
    uv sync --group examples
    uv run python examples/21_langgraph_node_guard.py
"""

import asyncio
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from behaviorweave import (
    BehaviorEngine,
    BehaviorEvent,
    InterventionDecision,
    InterventionType,
    PolicyRule,
)
from behaviorweave.integrations.langgraph import BehaviorWeaveNodeGuard
from common import create_model


class ReportState(TypedDict):
    """Graph state: the request, the current draft, review feedback, and the stop reason."""

    request: str
    draft: str
    feedback: str
    stopped_by: str | None


engine = BehaviorEngine(
    policies=[
        PolicyRule(
            "revision-budget",
            "event_frequency",
            4,
            InterventionType.STOP,
            message="Revision budget exhausted: publish the latest draft.",
        )
    ]
)
model = create_model()


def stop_writing(decision: InterventionDecision, _state: ReportState) -> dict[str, Any]:
    return {"stopped_by": decision.intervention.message}


def report(decision: InterventionDecision, event: BehaviorEvent) -> None:
    print(f"[guard] {event.node_name}: {decision.intervention.kind}")


guard = BehaviorWeaveNodeGuard(
    engine, on_block=stop_writing, on_decision=report, track_outcomes=False
)


async def write(state: ReportState) -> dict[str, Any]:
    prompt = (
        f"Write a three-sentence incident report for: {state['request']}\n"
        f"Previous draft: {state['draft'] or 'none'}\n"
        f"Reviewer feedback: {state['feedback'] or 'none'}"
    )
    return {"draft": (await model.ainvoke(prompt)).text}


async def review(state: ReportState) -> dict[str, Any]:
    prompt = (
        "You are an exacting reviewer. Reply with exactly one concrete improvement for this "
        f"incident report. Never reply APPROVED unless it is flawless.\n\n{state['draft']}"
    )
    return {"feedback": (await model.ainvoke(prompt)).text}


def after_write(state: ReportState) -> str:
    return END if state["stopped_by"] else "review"


def after_review(state: ReportState) -> str:
    return END if "APPROVED" in state["feedback"].upper() else "write"


async def main() -> None:
    builder = StateGraph(ReportState)
    builder.add_node("write", guard.wrap(write))
    builder.add_node("review", guard.wrap(review))
    builder.add_edge(START, "write")
    builder.add_conditional_edges("write", after_write)
    builder.add_conditional_edges("review", after_review)
    graph = builder.compile()
    result = await graph.ainvoke(
        {
            "request": "ETCH-3 chamber-pressure alarm",
            "draft": "",
            "feedback": "",
            "stopped_by": None,
        },
        config={"configurable": {"thread_id": "example-21"}},
    )
    print(f"\nStopped by: {result['stopped_by'] or 'reviewer approval'}\n")
    print(result["draft"])


if __name__ == "__main__":
    asyncio.run(main())
