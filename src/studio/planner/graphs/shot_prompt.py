"""The shot-prompt graph: draft, validate, revise at most once (two model calls in all, S4b-11).

The model rewrites one shot's video prompt; the server decides whether it is usable: not empty, at
most the limit after normalization, free of U+0000, and **every ``Image N`` name of the base prompt
survives** (the numbers are how the video model knows which reference picture is whom). A reply that
fails is asked for once more with the issues; a second failure ends the run ``shot_prompt_invalid``.
Nothing is saved here: the worker keeps the result as the run's ``result_text``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, TypedDict, cast

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime  # noqa: TC002 - LangGraph inspects node signatures

from src.core.enums import StudioRunKind, StudioRunStage
from src.llm.port import LlmMessage, LlmOutputInvalid
from src.studio.director.drafts import ShotPromptDraft
from src.studio.director.prompts.shot_prompt_v1 import (
    MAX_PROMPT_CHARS,
    build_messages,
    revision_messages,
)
from src.studio.errors import DocumentIssue
from src.studio.planner.context import RunContextSnapshot  # noqa: TC001 - graph state resolution
from src.studio.planner.drafts import DraftRefusal
from src.studio.planner.errors import PlannerStateError
from src.studio.planner.graphs.ask import ask_structured
from src.studio.planner.outcome import RunRefused, RunRejected, ShotPromptReady
from src.studio.takes import missing_image_markers
from src.studio.validation import normalize_block

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from typing import Any

    from langgraph.graph.state import CompiledStateGraph

    from src.llm.port import StructuredLlmPort

MAX_LLM_CALLS: Final = 2
MAX_REVISIONS: Final = 1
_SCHEMA_NAME: Final = "shot_prompt_draft"
type ShotPromptOutcome = ShotPromptReady | RunRefused | RunRejected


@dataclass(frozen=True, slots=True)
class ShotPromptDeps:
    llm: StructuredLlmPort
    on_stage: Callable[[StudioRunStage], Awaitable[None]]


class ShotPromptState(TypedDict):
    context: RunContextSnapshot
    messages: tuple[LlmMessage, ...]
    draft: ShotPromptDraft | None
    issues: tuple[DocumentIssue, ...]
    missing: frozenset[str]
    revisions: int
    llm_calls: int
    outcome: ShotPromptOutcome | None


def _as_is(draft: ShotPromptDraft) -> ShotPromptDraft:
    return draft


async def _ask(
    state: ShotPromptState, deps: ShotPromptDeps, messages: tuple[LlmMessage, ...]
) -> dict[str, Any]:
    try:
        asked = await ask_structured(
            deps.llm,
            messages,
            schema=ShotPromptDraft,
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


async def _draft(state: ShotPromptState, runtime: Runtime[ShotPromptDeps]) -> dict[str, Any]:
    await runtime.context.on_stage(StudioRunStage.DRAFTING)
    messages = build_messages(state["context"])
    return {"messages": messages, **await _ask(state, runtime.context, messages)}


def _check(draft: ShotPromptDraft, base: str) -> tuple[str, list[DocumentIssue], frozenset[str]]:
    """The normalized prompt, what is wrong with it, and the image names it dropped."""
    prompt = normalize_block(draft.prompt) or ""
    issues: list[DocumentIssue] = []
    if not prompt:
        issues.append(DocumentIssue("prompt", "empty_after_normalization"))
    if len(prompt) > MAX_PROMPT_CHARS:
        issues.append(DocumentIssue("prompt", "too_long"))
    if "\x00" in prompt:
        issues.append(DocumentIssue("prompt", "invalid_character"))
    missing = missing_image_markers(base, prompt)
    if missing:
        issues.append(DocumentIssue("prompt", "image_marker_missing"))
    return prompt, issues, missing


async def _validate(state: ShotPromptState, runtime: Runtime[ShotPromptDeps]) -> dict[str, Any]:
    await runtime.context.on_stage(StudioRunStage.VALIDATING)
    draft = state["draft"]
    issues = state["issues"]
    missing: frozenset[str] = frozenset()
    if draft is not None:
        if draft.refusal is not None:
            return {"outcome": RunRefused(DraftRefusal.CONTENT_POLICY)}
        shot = state["context"].shot_prompt
        if shot is None:
            raise PlannerStateError("the shot-prompt run was given no snapshot")
        prompt, found, missing = _check(
            draft, shot.current if shot.current is not None else shot.template
        )
        if not found:
            return {"outcome": ShotPromptReady(prompt)}
        issues = tuple(found)
    can_revise = state["revisions"] < MAX_REVISIONS and state["llm_calls"] < MAX_LLM_CALLS
    return {
        "issues": issues,
        "missing": missing,
        "outcome": None if can_revise else RunRejected(issues, StudioRunKind.SHOT_PROMPT),
    }


async def _revise(state: ShotPromptState, runtime: Runtime[ShotPromptDeps]) -> dict[str, Any]:
    await runtime.context.on_stage(StudioRunStage.REVISING)
    draft = state["draft"]
    if draft is None:
        raise PlannerStateError("the shot-prompt run revised without a draft")
    messages = (*state["messages"], *revision_messages(draft, state["issues"], state["missing"]))
    return {"revisions": state["revisions"] + 1, **await _ask(state, runtime.context, messages)}


def _route(state: ShotPromptState) -> Literal["revise", "done"]:
    return "done" if state["outcome"] is not None else "revise"


def compile_shot_prompt_graph() -> CompiledStateGraph[
    ShotPromptState, ShotPromptDeps, ShotPromptState, ShotPromptState
]:
    graph: StateGraph[ShotPromptState, ShotPromptDeps, ShotPromptState, ShotPromptState] = (
        StateGraph(ShotPromptState, context_schema=ShotPromptDeps)
    )
    graph.add_node("draft", _draft)
    graph.add_node("validate", _validate)
    graph.add_node("revise", _revise)
    graph.add_edge(START, "draft")
    graph.add_edge("draft", "validate")
    graph.add_conditional_edges("validate", _route, {"revise": "revise", "done": END})
    graph.add_edge("revise", "validate")
    return graph.compile()


async def run_shot_prompt_graph(
    graph: CompiledStateGraph[ShotPromptState, ShotPromptDeps, ShotPromptState, ShotPromptState],
    context: RunContextSnapshot,
    deps: ShotPromptDeps,
) -> ShotPromptOutcome:
    state = ShotPromptState(
        context=context,
        messages=(),
        draft=None,
        issues=(),
        missing=frozenset(),
        revisions=0,
        llm_calls=0,
        outcome=None,
    )
    final = cast(
        "ShotPromptState",
        await graph.ainvoke(state, context=deps, config={"recursion_limit": 8}),
    )
    if final["outcome"] is None:
        raise PlannerStateError("the shot-prompt graph ended without an outcome")
    return final["outcome"]
