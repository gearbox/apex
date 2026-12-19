"""Promo graph: draft caption/story, freeze passing fields, and revise at most twice."""

from __future__ import annotations

from collections.abc import Mapping  # noqa: TC003 - LangGraph resolves TypedDict state hints
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, TypedDict, cast

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime  # noqa: TC002 - LangGraph inspects node signatures

from src.core.enums import StudioRunKind, StudioRunStage
from src.llm.port import LlmMessage, LlmOutputInvalid
from src.studio.errors import DocumentIssue
from src.studio.planner.context import RunContextSnapshot  # noqa: TC001 - graph state resolution
from src.studio.planner.errors import PlannerStateError
from src.studio.planner.graphs.ask import ask_structured
from src.studio.planner.outcome import PromoReady, RunRefused, RunRejected, refused
from src.studio.promo.checks import PromoCheck, check_promo
from src.studio.promo.drafts import PromoDraft
from src.studio.promo.prompts.promo_v1 import build_messages, revision_messages
from src.studio.run_requests import PromoField  # noqa: TC001 - LangGraph resolves state hints

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langgraph.graph.state import CompiledStateGraph

    from src.llm.port import StructuredLlmPort

__all__ = [
    "MAX_LLM_CALLS",
    "MAX_REVISIONS",
    "PromoDeps",
    "PromoOutcome",
    "PromoState",
    "compile_promo_graph",
    "run_promo_graph",
]

MAX_LLM_CALLS: Final = 3
MAX_REVISIONS: Final = 2
_SCHEMA_NAME: Final = "promo_draft"
type PromoOutcome = PromoReady | RunRefused | RunRejected


@dataclass(frozen=True, slots=True)
class PromoDeps:
    """Dependencies used by the graph, with no database access."""

    llm: StructuredLlmPort
    on_stage: Callable[[StudioRunStage], Awaitable[None]]


class PromoState(TypedDict):
    context: RunContextSnapshot
    messages: tuple[LlmMessage, ...]
    draft: PromoDraft | None
    issues: tuple[DocumentIssue, ...]
    frozen: Mapping[PromoField, str]
    fields_to_revise: tuple[PromoField, ...]
    revisions: int
    llm_calls: int
    outcome: PromoOutcome | None


def _as_is(draft: PromoDraft) -> PromoDraft:
    return draft


async def _ask(
    state: PromoState, deps: PromoDeps, messages: tuple[LlmMessage, ...]
) -> dict[str, Any]:
    try:
        asked = await ask_structured(
            deps.llm,
            messages,
            schema=PromoDraft,
            schema_name=_SCHEMA_NAME,
            max_calls=MAX_LLM_CALLS,
            llm_calls=state["llm_calls"],
            prompt_tokens=0,
            completion_tokens=0,
            accept=_as_is,
        )
    except LlmOutputInvalid:
        return {
            "llm_calls": MAX_LLM_CALLS,
            "draft": None,
            "issues": (DocumentIssue("", "invalid_draft"),),
        }
    return {"draft": asked.value, "llm_calls": asked.llm_calls}


async def _draft(state: PromoState, runtime: Runtime[PromoDeps]) -> dict[str, Any]:
    await runtime.context.on_stage(StudioRunStage.DRAFTING)
    messages = build_messages(state["context"])
    return {"messages": messages, **await _ask(state, runtime.context, messages)}


def _passing_fields(
    checked: PromoCheck, requested: tuple[PromoField, ...], frozen: Mapping[PromoField, str]
) -> dict[PromoField, str]:
    failed = {issue.path for issue in checked.issues}
    accepted = dict(frozen)
    for field in requested:
        value = getattr(checked, field)
        if field not in failed and field not in accepted and value is not None:
            accepted[field] = value
    return accepted


async def _validate(state: PromoState, runtime: Runtime[PromoDeps]) -> dict[str, Any]:
    await runtime.context.on_stage(StudioRunStage.VALIDATING)
    draft = state["draft"]
    if draft is None:
        issues = state["issues"] or (DocumentIssue("", "invalid_draft"),)
        return {"issues": issues, "outcome": RunRejected(issues, StudioRunKind.PROMO)}
    if draft.refusal is not None:
        return {
            "outcome": refused(draft.refusal, draft.refusal_memories, state["context"].memories)
        }

    snapshot = state["context"].promo
    if snapshot is None:
        raise PlannerStateError("the promo run was given no snapshot")
    checked = check_promo(draft, snapshot, state["frozen"])
    if not checked.issues:
        return {"outcome": PromoReady(checked.caption, checked.story)}

    frozen = _passing_fields(checked, snapshot.fields, state["frozen"])
    failing = tuple(dict.fromkeys(issue.path for issue in checked.issues if issue.path))
    fields = tuple(field for field in snapshot.fields if field in failing)
    can_revise = state["revisions"] < MAX_REVISIONS and state["llm_calls"] < MAX_LLM_CALLS
    return {
        "issues": checked.issues,
        "frozen": frozen,
        "fields_to_revise": fields,
        "outcome": None
        if can_revise and fields
        else RunRejected(checked.issues, StudioRunKind.PROMO),
    }


async def _revise(state: PromoState, runtime: Runtime[PromoDeps]) -> dict[str, Any]:
    await runtime.context.on_stage(StudioRunStage.REVISING)
    draft = state["draft"]
    if draft is None:
        raise PlannerStateError("the promo run revised without a draft")
    messages = (
        *state["messages"],
        *revision_messages(draft, state["issues"], state["fields_to_revise"]),
    )
    return {
        "messages": messages,
        "revisions": state["revisions"] + 1,
        **await _ask(state, runtime.context, messages),
    }


def _route(state: PromoState) -> Literal["revise", "done"]:
    return "done" if state["outcome"] is not None else "revise"


def compile_promo_graph() -> CompiledStateGraph[PromoState, PromoDeps, PromoState, PromoState]:
    """Compile the graph once for the run handler to reuse."""
    graph: StateGraph[PromoState, PromoDeps, PromoState, PromoState] = StateGraph(
        PromoState, context_schema=PromoDeps
    )
    graph.add_node("draft", _draft)
    graph.add_node("validate", _validate)
    graph.add_node("revise", _revise)
    graph.add_edge(START, "draft")
    graph.add_edge("draft", "validate")
    graph.add_conditional_edges("validate", _route, {"revise": "revise", "done": END})
    graph.add_edge("revise", "validate")
    return graph.compile()


async def run_promo_graph(
    graph: CompiledStateGraph[PromoState, PromoDeps, PromoState, PromoState],
    context: RunContextSnapshot,
    deps: PromoDeps,
) -> PromoOutcome:
    """Run a promo graph and require a terminal outcome."""
    state = PromoState(
        context=context,
        messages=(),
        draft=None,
        issues=(),
        frozen={},
        fields_to_revise=(),
        revisions=0,
        llm_calls=0,
        outcome=None,
    )
    final = cast(
        "PromoState",
        await graph.ainvoke(state, context=deps, config={"recursion_limit": 10}),
    )
    if final["outcome"] is None:
        raise PlannerStateError("the promo graph ended without an outcome")
    return final["outcome"]
