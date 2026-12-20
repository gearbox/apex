"""The promo graph freezes passing fields, caps calls and carries safe failures."""

from __future__ import annotations

from typing import TYPE_CHECKING

import msgspec
import pytest

from src.core.enums import StudioRunKind
from src.core.enums import StudioRunStage as Stage
from src.llm.port import LlmOutputInvalid
from src.studio.planner.drafts import DraftRefusal
from src.studio.planner.graphs.promo import (
    MAX_LLM_CALLS,
    PromoDeps,
    compile_promo_graph,
    run_promo_graph,
)
from src.studio.planner.outcome import PromoReady, RunRefused, RunRejected
from src.studio.promo.context import PromoSnapshot
from src.studio.promo.drafts import PromoDraft
from tests.llm_support import FakeLlm
from tests.studio_lyrics_support import ARTIST, CONTEXT
from tests.studio_memory_support import make_memory

if TYPE_CHECKING:
    from src.studio.planner.context import MemorySnapshot, RunContextSnapshot

pytestmark = pytest.mark.unit

GRAPH = compile_promo_graph()


def _context(*, memories: tuple[MemorySnapshot, ...] = ()) -> RunContextSnapshot:
    promo = PromoSnapshot(
        fields=("caption", "story"),
        language="en",
        plan=None,
        lyrics=None,
        current_caption="Original caption",
        current_story=None,
        instruction=None,
    )
    return msgspec.structs.replace(CONTEXT, artist=ARTIST, promo=promo, memories=memories)


def _draft(caption: str, story: str, *, refusal: DraftRefusal | None = None) -> PromoDraft:
    return PromoDraft(refusal=refusal, refusal_memories=[], caption=caption, story=story)


async def _run(llm: FakeLlm, context: RunContextSnapshot | None = None):  # type: ignore[no-untyped-def]
    stages: list[Stage] = []

    async def on_stage(stage: Stage) -> None:
        stages.append(stage)

    outcome = await run_promo_graph(GRAPH, context or _context(), PromoDeps(llm, on_stage))
    return outcome, stages


async def test_a_valid_draft_succeeds_in_one_call() -> None:
    llm = FakeLlm(_draft("New caption", "New story"))
    outcome, stages = await _run(llm)
    assert outcome == PromoReady("New caption", "New story")
    assert llm.call_count == 1
    assert stages == [Stage.DRAFTING, Stage.VALIDATING]


async def test_a_passing_caption_is_frozen_and_only_story_is_reasked() -> None:
    llm = FakeLlm(
        _draft("Round one", ""),
        _draft("Round two must be ignored", "A repaired story"),
    )
    outcome, _ = await _run(llm)
    assert outcome == PromoReady("Round one", "A repaired story")
    assert llm.call_count == 2
    assert "only these fields will be used: story" in llm.calls[1][-1].content


async def test_a_truncated_source_link_reasks_caption_and_accepts_the_complete_link() -> None:
    context = _context()
    assert context.promo is not None
    promo = msgspec.structs.replace(
        context.promo,
        current_caption="Listen at https://music.example.com/track/42",
    )
    context = msgspec.structs.replace(context, promo=promo)
    llm = FakeLlm(
        _draft("Out now https://music.example.com/track/4", "A good story"),
        _draft("Out now https://music.example.com/track/42", "Ignored revised story"),
    )

    outcome, _ = await _run(llm, context)

    assert outcome == PromoReady("Out now https://music.example.com/track/42", "A good story")
    assert llm.call_count == 2
    assert "only these fields will be used: caption" in llm.calls[1][-1].content


async def test_three_bad_replies_are_rejected_with_promo_kind() -> None:
    llm = FakeLlm(_draft("", "story"), _draft("", "story"), _draft("", "story"))
    outcome, _ = await _run(llm)
    assert isinstance(outcome, RunRejected)
    assert outcome.kind is StudioRunKind.PROMO
    assert [(issue.path, issue.code) for issue in outcome.issues] == [
        ("caption", "empty_after_normalization")
    ]
    assert llm.call_count == MAX_LLM_CALLS


async def test_invalid_schema_replies_fail_with_invalid_draft_after_the_budget() -> None:
    llm = FakeLlm(LlmOutputInvalid("bad"), LlmOutputInvalid("bad"), LlmOutputInvalid("bad"))
    outcome, _ = await _run(llm)
    assert isinstance(outcome, RunRejected)
    assert [(issue.path, issue.code) for issue in outcome.issues] == [("", "invalid_draft")]
    assert llm.call_count == MAX_LLM_CALLS


async def test_a_refusal_keeps_only_known_prompt_memory_ids() -> None:
    first = make_memory(2)
    second = make_memory(3)
    memories = (first, second)
    draft = PromoDraft(
        refusal=DraftRefusal.CONTENT_POLICY,
        refusal_memories=["unknown", "m2", "m2"],
        caption="",
        story="",
    )
    outcome, _ = await _run(FakeLlm(draft), _context(memories=memories))
    assert outcome == RunRefused(DraftRefusal.CONTENT_POLICY, (second.id,))
