"""Director graph. The worker saves the accepted document in its finish transaction."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, TypedDict, cast

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime  # noqa: TC002 - LangGraph inspects node signatures

from src.core.enums import StudioRunKind, StudioRunStage
from src.llm.port import LlmMessage, LlmOutputInvalid
from src.studio.director.drafts import StoryboardDraft
from src.studio.director.mapping import map_draft
from src.studio.director.prompts.storyboard_v1 import build_messages, revision_messages
from src.studio.documents import PlanDocument  # noqa: TC001 - graph state resolution
from src.studio.errors import DocumentIssue
from src.studio.planner.context import RunContextSnapshot  # noqa: TC001 - graph state resolution
from src.studio.planner.drafts import DraftRefusal
from src.studio.planner.errors import PlannerStateError
from src.studio.planner.graphs.ask import ask_structured
from src.studio.planner.outcome import RunRefused, RunRejected, StoryboardReady

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from typing import Any

    from langgraph.graph.state import CompiledStateGraph

    from src.llm.port import StructuredLlmPort

MAX_LLM_CALLS: Final = 3
MAX_REVISIONS: Final = 2
_SCHEMA_NAME: Final = "storyboard_draft"
type StoryboardOutcome = StoryboardReady | RunRefused | RunRejected


@dataclass(frozen=True, slots=True)
class DirectorDeps:
    llm: StructuredLlmPort
    on_stage: Callable[[StudioRunStage], Awaitable[None]]


class DirectorState(TypedDict):
    context: RunContextSnapshot
    plan: PlanDocument
    messages: tuple[LlmMessage, ...]
    draft: StoryboardDraft | None
    issues: tuple[DocumentIssue, ...]
    revisions: int
    llm_calls: int
    outcome: StoryboardOutcome | None


def _as_is(draft: StoryboardDraft) -> StoryboardDraft:
    return draft


async def _ask(
    state: DirectorState, deps: DirectorDeps, messages: tuple[LlmMessage, ...]
) -> dict[str, Any]:
    try:
        asked = await ask_structured(
            deps.llm,
            messages,
            schema=StoryboardDraft,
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


async def _draft(state: DirectorState, runtime: Runtime[DirectorDeps]) -> dict[str, Any]:
    await runtime.context.on_stage(StudioRunStage.DRAFTING)
    messages = build_messages(state["context"])
    return {"messages": messages, **await _ask(state, runtime.context, messages)}


async def _validate(state: DirectorState, runtime: Runtime[DirectorDeps]) -> dict[str, Any]:
    await runtime.context.on_stage(StudioRunStage.VALIDATING)
    draft = state["draft"]
    issues = state["issues"]
    if draft is not None:
        if draft.refusal is not None:
            return {"outcome": RunRefused(DraftRefusal.CONTENT_POLICY)}
        context = state["context"]
        if context.director is None:
            raise PlannerStateError("the director was given no snapshot")
        document, issues = map_draft(
            draft,
            cuts=context.cuts,
            plan=state["plan"],
            cast=context.cast,
            aspect_ratio=context.director.aspect_ratio,
        )
        if document is not None:
            return {"outcome": StoryboardReady(document)}
    can_revise = state["revisions"] < MAX_REVISIONS and state["llm_calls"] < MAX_LLM_CALLS
    return {
        "issues": issues,
        "outcome": None if can_revise else RunRejected(issues, StudioRunKind.STORYBOARD),
    }


async def _revise(state: DirectorState, runtime: Runtime[DirectorDeps]) -> dict[str, Any]:
    await runtime.context.on_stage(StudioRunStage.REVISING)
    draft = state["draft"]
    if draft is None:
        raise PlannerStateError("the director revised without a draft")
    messages = (*state["messages"], *revision_messages(draft, state["issues"]))
    return {"revisions": state["revisions"] + 1, **await _ask(state, runtime.context, messages)}


def _route(state: DirectorState) -> Literal["revise", "done"]:
    return "done" if state["outcome"] is not None else "revise"


def compile_director_graph() -> CompiledStateGraph[
    DirectorState, DirectorDeps, DirectorState, DirectorState
]:
    graph: StateGraph[DirectorState, DirectorDeps, DirectorState, DirectorState] = StateGraph(
        DirectorState, context_schema=DirectorDeps
    )
    graph.add_node("draft", _draft)
    graph.add_node("validate", _validate)
    graph.add_node("revise", _revise)
    graph.add_edge(START, "draft")
    graph.add_edge("draft", "validate")
    graph.add_conditional_edges("validate", _route, {"revise": "revise", "done": END})
    graph.add_edge("revise", "validate")
    return graph.compile()


async def run_director_graph(
    graph: CompiledStateGraph[DirectorState, DirectorDeps, DirectorState, DirectorState],
    context: RunContextSnapshot,
    plan: PlanDocument,
    deps: DirectorDeps,
) -> StoryboardOutcome:
    state = DirectorState(
        context=context,
        plan=plan,
        messages=(),
        draft=None,
        issues=(),
        revisions=0,
        llm_calls=0,
        outcome=None,
    )
    final = cast(
        "DirectorState", await graph.ainvoke(state, context=deps, config={"recursion_limit": 12})
    )
    if final["outcome"] is None:
        raise PlannerStateError("the director graph ended without an outcome")
    return final["outcome"]
