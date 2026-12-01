"""Optional guard that applies BehaviorWeave policies to LangGraph graph nodes."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Any, cast
from uuid import uuid4

from langgraph.config import get_config
from langgraph.errors import GraphBubbleUp

from ..._sync import run_sync
from ...engine import BehaviorEngine
from ...errors import BehaviorWeaveError, EventValidationError
from ...events import BehaviorEvent, EventType, Outcome
from ...interventions import InterventionDecision, InterventionType

__all__ = ["BehaviorWeaveNodeGuard", "NodeBlockedError"]

type ConfigScopeResolver = Callable[[Mapping[str, Any]], str]
"""Returns the behavior scope for a node run from its LangGraph run configuration."""

type NodeDecisionHook = Callable[[InterventionDecision, BehaviorEvent], Awaitable[None] | None]
"""Receives every decision with the event that produced it; may be a coroutine function."""

type BlockHandler = Callable[[InterventionDecision, Any], Any]
"""Returns the node output to use instead of running a blocked node; may be a coroutine."""


class NodeBlockedError(BehaviorWeaveError):
    """Raised by a guarded node whose execution a decision blocked, when no ``on_block`` is set.

    Attributes:
        decision: The decision that blocked the node.
    """

    def __init__(self, decision: InterventionDecision) -> None:
        intervention = decision.intervention
        super().__init__(
            f"node blocked by BehaviorWeave ({intervention.kind.value}): "
            f"{intervention.message or intervention.reason}"
        )
        self.decision = decision


class BehaviorWeaveNodeGuard:
    """Evaluate BehaviorWeave policies every time a wrapped LangGraph node runs.

    LangGraph does not report node executions to BehaviorWeave on its own; wrap each node to
    observe with [`wrap`][behaviorweave.integrations.langgraph.BehaviorWeaveNodeGuard.wrap].
    For every run of a wrapped node the guard:

    1. records a `node_execution` event and evaluates the engine's policies;
    2. if the decision's kind is in ``block_on``, does not run the node: it returns
       ``on_block(decision, state)``, which may be a state update or a ``Command`` that routes
       elsewhere, or raises
       [`NodeBlockedError`][behaviorweave.integrations.langgraph.NodeBlockedError] when
       ``on_block`` is not set;
    3. otherwise runs the node unchanged and returns its result;
    4. if ``track_outcomes`` is enabled, records a `success` or `failure` outcome for the run.
       The node has already run, so outcome decisions only reach ``on_decision``.

    A ``Command`` from ``on_block`` adds its ``goto`` to the node's routing; static edges out
    of the node still run, so route blocked nodes with ``Command`` only from nodes that have
    no static outgoing edge, or return a state update that a conditional edge inspects.

    Other actionable decisions, such as `nudge` or `redirect`, never change the node's
    result; receive them with ``on_decision`` and apply them in the graph, for example by
    storing them in state for a routing function.

    The wrapped node keeps its signature, so LangGraph still injects ``config``,
    ``runtime``, and other parameters it declares. Interrupts and other control-flow
    signals raised by the node propagate unchanged and are not recorded as failures. Event
    IDs derive from LangGraph's task identity, so a step that is replayed or resumed after an
    interrupt is recognized as a redelivery: it is not counted again, and an actionable
    decision is repeated, so ``block_on`` and ``on_decision`` apply as they did the first
    time. Synchronous nodes run the engine on one reusable event loop per thread.

    Args:
        engine: The engine whose policies are applied.
        scope: A fixed scope, or a callable deriving one from the run configuration. By
            default the scope is the LangGraph ``thread_id``.
        block_on: Intervention kinds that prevent the node from running.
        on_block: Produces the node output when a decision blocks it; a function or a
            coroutine function called with the decision and the node's input state.
        on_decision: Optional hook, a function or a coroutine function, called with every
            decision and its event. Call LangGraph's ``interrupt()`` from it to pause the run.
        track_outcomes: Whether to record node results as `success`/`failure` outcomes.

    Example:
        ```python
        guard = BehaviorWeaveNodeGuard(engine, on_block=lambda decision, state: {"blocked": True})
        builder.add_node("research", guard.wrap(research))
        builder.add_conditional_edges("research", lambda state: END if state["blocked"] else "next")
        ```
    """

    def __init__(
        self,
        engine: BehaviorEngine,
        *,
        scope: str | ConfigScopeResolver | None = None,
        block_on: Collection[InterventionType] = (InterventionType.STOP, InterventionType.PAUSE),
        on_block: BlockHandler | None = None,
        on_decision: NodeDecisionHook | None = None,
        track_outcomes: bool = True,
    ) -> None:
        self.engine = engine
        self.scope = scope
        self.block_on = frozenset(InterventionType(kind) for kind in block_on)
        self.on_block = on_block
        self.on_decision = on_decision
        self.track_outcomes = track_outcomes

    def wrap[F: Callable[..., Any]](self, node: F, *, name: str | None = None) -> F:
        """Return ``node`` guarded by BehaviorWeave, as a sync or async node like ``node``.

        Args:
            node: A LangGraph node function or coroutine function.
            name: Node name recorded on events. Defaults to the function's ``__name__``.

        Raises:
            EventValidationError: If no name is given and ``node`` has none.
        """
        node_name = name or getattr(node, "__name__", None)
        if not isinstance(node_name, str) or not node_name or node_name == "<lambda>":
            raise EventValidationError("pass name=... for a node without a usable __name__")

        if inspect.iscoroutinefunction(node):

            @functools.wraps(node)
            async def guarded_async(*args: Any, **kwargs: Any) -> Any:
                event = self._event(node_name)
                decision = await self._before(event)
                if decision.intervention.kind in self.block_on:
                    return await self._blocked(decision, args, kwargs)
                try:
                    result = await node(*args, **kwargs)
                except GraphBubbleUp:
                    raise
                except Exception:
                    await self._after(event, Outcome.FAILURE)
                    raise
                await self._after(event, Outcome.SUCCESS)
                return result

            return cast("F", guarded_async)

        @functools.wraps(node)
        def guarded(*args: Any, **kwargs: Any) -> Any:
            event = self._event(node_name)
            decision = run_sync(self._before(event))
            if decision.intervention.kind in self.block_on:
                return run_sync(self._blocked(decision, args, kwargs))
            try:
                result = node(*args, **kwargs)
            except GraphBubbleUp:
                raise
            except Exception:
                run_sync(self._after(event, Outcome.FAILURE))
                raise
            run_sync(self._after(event, Outcome.SUCCESS))
            return result

        return cast("F", guarded)

    def _event(self, node_name: str) -> BehaviorEvent:
        config = _current_config()
        configurable = config.get("configurable") or {}
        metadata = config.get("metadata") or {}
        thread_id = configurable.get("thread_id")
        task = metadata.get("langgraph_checkpoint_ns") or configurable.get("checkpoint_ns")
        return BehaviorEvent(
            EventType.NODE_EXECUTION,
            scope=self._resolve_scope(config, thread_id),
            event_id=f"node:{task}" if task else str(uuid4()),
            thread_id=str(thread_id) if thread_id is not None else None,
            node_name=node_name,
        )

    def _resolve_scope(self, config: Mapping[str, Any], thread_id: object) -> str:
        if isinstance(self.scope, str):
            return self.scope
        if self.scope is not None:
            return self.scope(config)
        if thread_id is None or thread_id == "":
            raise EventValidationError(
                "BehaviorWeaveNodeGuard needs a scope: pass scope=... or invoke the graph with "
                "config={'configurable': {'thread_id': ...}}"
            )
        return str(thread_id)

    async def _before(self, event: BehaviorEvent) -> InterventionDecision:
        decision = await self.engine.process(event)
        await self._notify(decision, event)
        return decision

    async def _after(self, event: BehaviorEvent, outcome: Outcome) -> None:
        if not self.track_outcomes:
            return
        result = BehaviorEvent.outcome_event(
            outcome,
            scope=event.scope,
            event_id=f"{event.event_id}:{outcome.value}",
            node_name=event.node_name,
            thread_id=event.thread_id,
        )
        await self._notify(await self.engine.process(result), result)

    async def _blocked(
        self, decision: InterventionDecision, args: tuple[Any, ...], kwargs: Mapping[str, Any]
    ) -> Any:
        if self.on_block is None:
            raise NodeBlockedError(decision)
        state = args[0] if args else kwargs.get("state")
        result = self.on_block(decision, state)
        return await result if inspect.isawaitable(result) else result

    async def _notify(self, decision: InterventionDecision, event: BehaviorEvent) -> None:
        if self.on_decision is not None:
            result = self.on_decision(decision, event)
            if inspect.isawaitable(result):
                await result


def _current_config() -> Mapping[str, Any]:
    try:
        return get_config()
    except RuntimeError:
        # Called outside a LangGraph run, for example from a unit test of the node.
        return {}
