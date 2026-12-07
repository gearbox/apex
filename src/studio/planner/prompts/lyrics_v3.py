"""``lyrics-v3``: keep the complete rendered song within Suno's lyrics box."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from src.core.product import ContentRating
from src.llm.port import LlmMessage
from src.studio.planner.prompts import lyrics_v2

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.studio.documents import PlanDocument, SyllableRange
    from src.studio.planner.context import MemorySnapshot, RunContextSnapshot
    from src.studio.run_requests import LyricsRunRequest

__all__ = [
    "PROMPT_VERSION",
    "REASK_MESSAGE",
    "build_lyrics_messages",
    "build_lyrics_patch_messages",
    "build_lyrics_redraft_messages",
    "build_system_prompt",
]

PROMPT_VERSION: Final = "lyrics-v3"
REASK_MESSAGE = lyrics_v2.REASK_MESSAGE
_BOX_RULE: Final = "- The whole song, section headers included, must stay within 5000 characters."


def build_system_prompt(rating: ContentRating, memories: Sequence[MemorySnapshot] = ()) -> str:
    """The lyrics-v2 system prompt with the whole-song text-box limit."""
    prompt = lyrics_v2.build_system_prompt(rating, memories)
    return prompt.replace("Rules:\n", f"Rules:\n{_BOX_RULE}\n", 1)


def build_lyrics_messages(
    context: RunContextSnapshot,
    request: LyricsRunRequest,
    plan: PlanDocument,
    *,
    language: str,
    line_syllables: SyllableRange | None,
) -> list[LlmMessage]:
    messages = lyrics_v2.build_lyrics_messages(
        context, request, plan, language=language, line_syllables=line_syllables
    )
    return [
        LlmMessage(
            "system", build_system_prompt(ContentRating(context.content_rating), context.memories)
        ),
        *messages[1:],
    ]


build_lyrics_patch_messages = lyrics_v2.build_lyrics_patch_messages
build_lyrics_redraft_messages = lyrics_v2.build_lyrics_redraft_messages
