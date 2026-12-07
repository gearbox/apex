"""``revise-lyrics-v3``: keep the complete rendered song within Suno's lyrics box."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from src.core.product import ContentRating
from src.llm.port import LlmMessage
from src.studio.planner.prompts import revise_lyrics_v2

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.studio.documents import LyricsDocument, PlanDocument, SyllableRange
    from src.studio.planner.context import MemorySnapshot, RunContextSnapshot
    from src.studio.run_requests import ReviseLyricsRunRequest

__all__ = [
    "PROMPT_VERSION",
    "REASK_MESSAGE",
    "build_revise_fix_messages",
    "build_revise_messages",
    "build_revise_redraft_messages",
    "build_system_prompt",
]

PROMPT_VERSION: Final = "revise-lyrics-v3"
REASK_MESSAGE = revise_lyrics_v2.REASK_MESSAGE
_BOX_RULE: Final = "- The whole song, section headers included, must stay within 5000 characters."


def build_system_prompt(rating: ContentRating, memories: Sequence[MemorySnapshot] = ()) -> str:
    """The revise-lyrics-v2 system prompt with the whole-song text-box limit."""
    prompt = revise_lyrics_v2.build_system_prompt(rating, memories)
    return prompt.replace("Rules:\n", f"Rules:\n{_BOX_RULE}\n", 1)


def build_revise_messages(
    context: RunContextSnapshot,
    request: ReviseLyricsRunRequest,
    plan: PlanDocument,
    lyrics: LyricsDocument,
    *,
    line_syllables: SyllableRange | None,
) -> list[LlmMessage]:
    messages = revise_lyrics_v2.build_revise_messages(
        context, request, plan, lyrics, line_syllables=line_syllables
    )
    return [
        LlmMessage(
            "system", build_system_prompt(ContentRating(context.content_rating), context.memories)
        ),
        *messages[1:],
    ]


build_revise_fix_messages = revise_lyrics_v2.build_revise_fix_messages
build_revise_redraft_messages = revise_lyrics_v2.build_revise_redraft_messages
