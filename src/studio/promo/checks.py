"""Pure checks for promo text, using the same normalizers as the track PATCH."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from src.studio.constraints import TRACK_CAPTION_MAX, TRACK_STORY_MAX
from src.studio.errors import DocumentIssue
from src.studio.validation import normalize_block, normalize_text

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.studio.promo.context import PromoSnapshot
    from src.studio.promo.drafts import PromoDraft
    from src.studio.run_requests import PromoField

__all__ = ["URL_PATTERN", "PromoCheck", "check_promo"]

URL_PATTERN: Final = re.compile(r"(?i)\bhttps?://\S+|\bwww\.\S+")
_URL_TRAILING: Final = ".,;:!?)"


@dataclass(frozen=True, slots=True)
class PromoCheck:
    """Accepted normalized values and any issues; issue details contain no text."""

    caption: str | None
    story: str | None
    issues: tuple[DocumentIssue, ...]


def _urls(value: str) -> tuple[str, ...]:
    return tuple(match.group().rstrip(_URL_TRAILING) for match in URL_PATTERN.finditer(value))


def _check_value(
    field: PromoField, value: str, snapshot: PromoSnapshot
) -> tuple[str, tuple[DocumentIssue, ...]]:
    normalized = normalize_text(value) if field == "caption" else normalize_block(value) or ""
    issues: list[DocumentIssue] = []
    if not normalized:
        issues.append(DocumentIssue(field, "empty_after_normalization"))
    maximum = TRACK_CAPTION_MAX if field == "caption" else TRACK_STORY_MAX
    if len(normalized) > maximum:
        issues.append(DocumentIssue(field, "too_long"))
    if "\x00" in normalized:
        issues.append(DocumentIssue(field, "invalid_character"))

    starting = snapshot.current_caption if field == "caption" else snapshot.current_story
    sources = (starting or "", snapshot.instruction or "")
    if any(not any(url in source for source in sources) for url in _urls(normalized)):
        issues.append(DocumentIssue(field, "url_not_in_source"))
    return normalized, tuple(issues)


def check_promo(
    draft: PromoDraft,
    snapshot: PromoSnapshot,
    frozen: Mapping[PromoField, str] | None = None,
) -> PromoCheck:
    """Normalize and validate each requested field not already accepted in an earlier round.

    A frozen value is returned byte-for-byte and is never re-checked. Unrequested fields are
    dropped, regardless of what the model returned for them.
    """
    accepted = frozen or {}
    values: dict[PromoField, str | None] = {"caption": None, "story": None}
    issues: list[DocumentIssue] = []
    raw = {"caption": draft.caption, "story": draft.story}
    for field in snapshot.fields:
        if field in accepted:
            values[field] = accepted[field]
            continue
        normalized, found = _check_value(field, raw[field], snapshot)
        values[field] = normalized if not found else None
        issues.extend(found)
    return PromoCheck(values["caption"], values["story"], tuple(issues))
