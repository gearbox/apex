"""``plan-v3``: account for Suno's rendered style and exclude box limits."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import msgspec

from src.core.product import ContentRating
from src.llm.port import LlmMessage
from src.studio.planner.prompts import plan_v1, plan_v2

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.studio.errors import DocumentIssue
    from src.studio.planner.context import MemorySnapshot, RunContextSnapshot
    from src.studio.planner.drafts import PlanDraft
    from src.studio.run_requests import PlanRunRequest

__all__ = [
    "ISSUE_EXPLANATIONS",
    "PROMPT_VERSION",
    "REASK_MESSAGE",
    "build_plan_messages",
    "build_plan_revision_messages",
    "build_system_prompt",
    "draft_path",
]

PROMPT_VERSION: Final = "plan-v3"
REASK_MESSAGE = plan_v2.REASK_MESSAGE
_OLD_STYLE_RULE: Final = (
    "- Tags and avoid items are short phrases without commas, brackets or line breaks. "
    'Do not repeat a tag, and do not put the same item in both "tags" and "avoid".'
)
_NEW_STYLE_RULE: Final = (
    "- Tags and avoid items may be descriptive phrases; no commas, brackets or line breaks. "
    'Do not repeat a tag, and do not put the same item in both "tags" and "avoid". '
    "All tags together, with the artist's, must stay within 1000 characters, and so must the "
    "avoid items."
)
_REJECTED: Final = (
    "The plan was rejected. Fix exactly these problems and return the full corrected JSON object:"
)

ISSUE_EXPLANATIONS: Final[dict[str, str]] = {
    **plan_v1.ISSUE_EXPLANATIONS,
    "suno_style_over_limit": "the style is longer than Suno accepts; shorten or merge tags",
    "suno_exclude_over_limit": "the avoid field is longer than Suno accepts; shorten or merge items",
}

draft_path = plan_v1.draft_path


def build_system_prompt(rating: ContentRating, memories: Sequence[MemorySnapshot] = ()) -> str:
    """The plan-v2 system prompt with explicit Suno box budgets."""
    prompt = plan_v2.build_system_prompt(rating, memories)
    return prompt.replace(_OLD_STYLE_RULE, _NEW_STYLE_RULE, 1)


def build_plan_messages(context: RunContextSnapshot, request: PlanRunRequest) -> list[LlmMessage]:
    """Opening messages with the versioned box-budget rule."""
    messages = plan_v2.build_plan_messages(context, request)
    return [
        LlmMessage(
            "system", build_system_prompt(ContentRating(context.content_rating), context.memories)
        ),
        *messages[1:],
    ]


def build_plan_revision_messages(
    previous_draft: PlanDraft, issues: Sequence[DocumentIssue]
) -> list[LlmMessage]:
    """Ask for a full plan revision using fixed explanations for Suno box issues."""
    previous = msgspec.json.encode(previous_draft).decode()
    lines = [
        f"- {draft_path(issue.path)}: {issue.code} — "
        f"{ISSUE_EXPLANATIONS.get(issue.code, 'fix this value')}"
        for issue in issues
    ]
    return [
        LlmMessage("assistant", previous),
        LlmMessage("user", _REJECTED + "\n" + "\n".join(lines)),
    ]
