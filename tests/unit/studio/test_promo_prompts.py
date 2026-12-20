"""Promo-v1 exposes only the fixed, labelled context needed by the model."""

from __future__ import annotations

from typing import TYPE_CHECKING

import msgspec
import pytest

from src.core.product import ContentRating
from src.studio.planner.policy import policy_block
from src.studio.promo.context import PromoSnapshot
from src.studio.promo.prompts.promo_v1 import PROMPT_VERSION, build_messages, revision_messages
from tests.studio_lyrics_support import ARTIST, CONTEXT, PLAN, S1, doc
from tests.studio_memory_support import make_memory

if TYPE_CHECKING:
    from src.studio.documents import LyricsDocument, PlanDocument
    from src.studio.planner.context import MemorySnapshot, RunContextSnapshot
    from src.studio.run_requests import PromoField

pytestmark = pytest.mark.unit


def _context(
    *,
    fields: tuple[PromoField, ...] = ("caption", "story"),
    caption: str | None = "Existing caption",
    story: str | None = "Existing story",
    memories: tuple[MemorySnapshot, ...] = (),
    plan: PlanDocument | None = PLAN,
    lyrics: LyricsDocument | None = None,
) -> RunContextSnapshot:
    snapshot = PromoSnapshot(
        fields=fields,
        language="en",
        plan=plan,
        lyrics=lyrics,
        current_caption=caption if "caption" in fields else None,
        current_story=story if "story" in fields else None,
        instruction="Keep it warm",
    )
    return msgspec.structs.replace(CONTEXT, artist=ARTIST, promo=snapshot, memories=memories)


def test_the_version_is_pinned() -> None:
    assert PROMPT_VERSION == "promo-v1"


def test_context_blocks_have_a_fixed_order_and_reuse_plan_and_lyrics_projections() -> None:
    plan = msgspec.structs.replace(PLAN, references=("private reference",))
    lyrics = doc((S1, ("Lanterns on the water",)))
    system, user = build_messages(_context(plan=plan, lyrics=lyrics))
    tags = (
        "<track>",
        "<plan>",
        "<lyrics>",
        "<artist>",
        "<language>",
        "<fields>",
        "<current_caption>",
        "<current_story>",
        "<instruction>",
    )
    assert [user.content.index(tag) for tag in tags] == sorted(
        user.content.index(tag) for tag in tags
    )
    assert "idea: a song about driving home" in user.content
    assert "Lanterns on the water" in user.content
    assert "private reference" not in user.content
    assert "Never name real artists" in system.content


def test_empty_lyrics_sections_do_not_render_a_lyrics_block() -> None:
    from src.studio.documents import LyricsDocument

    _, user = build_messages(_context(lyrics=LyricsDocument(language="en", sections=())))

    assert "<lyrics>" not in user.content


def test_memory_rule_and_block_only_appear_when_memories_are_present() -> None:
    system, user = build_messages(_context(memories=()))
    assert "<artist_memories>" not in system.content
    assert "<artist_memories>" not in user.content

    system, user = build_messages(_context(memories=(make_memory(2),)))
    assert "<artist_memories> are episodes from the artist's life" in system.content
    assert "m1: Memory 2" in user.content


def test_starting_text_only_appears_for_requested_fields() -> None:
    _, user = build_messages(_context(fields=("caption",), story="private story"))
    assert "<current_caption>" in user.content
    assert "<current_story>" not in user.content
    assert "private story" not in user.content


def test_revision_names_only_failing_fields_and_uses_paths_and_codes() -> None:
    from src.studio.errors import DocumentIssue
    from src.studio.promo.drafts import PromoDraft

    draft = PromoDraft(refusal=None, refusal_memories=[], caption="good", story="too long")
    assistant, user = revision_messages(draft, (DocumentIssue("story", "too_long"),), ("story",))
    assert assistant.content == msgspec.json.encode(draft).decode()
    assert "only these fields will be used: story" in user.content
    assert '"path":"story"' in user.content
    assert '"code":"too_long"' in user.content
    assert "too long" not in user.content


def test_the_shared_policy_is_in_the_system_message() -> None:
    system, _ = build_messages(_context())
    assert policy_block(ContentRating.SFW) in system.content
