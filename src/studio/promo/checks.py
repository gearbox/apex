"""Pure promo checks reuse track PATCH normalizers and require complete source links verbatim.
A link is any ``scheme://…``, ``www.…`` or scheme-less ``host.tld/path`` token; result links must
equal a link from the field's starting text or instruction after identical trimming of trailing
punctuation and unbalanced closing brackets.
"""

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

__all__ = ["URL_PATTERN", "PromoCheck", "check_promo", "url_tokens"]

_URL_STOP: Final = (
    r"\s<>\"'`"
    "\u201c\u201d\u2018\u2019\u00ab\u00bb\u2039\u203a\u300c\u300d\u300e\u300f"
    "\u3010\u3011\u3008\u3009\u300a\u300b\uff08\uff09\u3002\uff0c\u3001\uff01"
    "\uff1f\uff1b\uff1a\u2026"
)
URL_PATTERN: Final = re.compile(
    rf"[a-z][a-z0-9+\-]*://[^{_URL_STOP}]+"
    rf"|\bwww\.[^{_URL_STOP}]+"
    rf"|\b(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{{2,63}}/[^{_URL_STOP}]*",
    re.IGNORECASE | re.ASCII,
)
_TRAILING_PUNCTUATION: Final = ".,;:!?"
_CLOSERS: Final = {")": "(", "]": "[", "}": "{"}


@dataclass(frozen=True, slots=True)
class PromoCheck:
    """Accepted normalized values and any issues; issue details contain no text."""

    caption: str | None
    story: str | None
    issues: tuple[DocumentIssue, ...]


def _trim(token: str) -> str:
    """Drop trailing punctuation and closers that have no opener inside the token."""
    while token:
        last = token[-1]
        if last in _TRAILING_PUNCTUATION or (
            last in _CLOSERS and token.count(last) > token.count(_CLOSERS[last])
        ):
            token = token[:-1]
        else:
            break
    return token


def url_tokens(value: str | None) -> frozenset[str]:
    """Return complete link tokens using the same extraction and trimming rules for both sides."""
    if not value:
        return frozenset()
    return frozenset(
        token for token in (_trim(match.group()) for match in URL_PATTERN.finditer(value)) if token
    )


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
    permitted = url_tokens(starting) | url_tokens(snapshot.instruction)
    if url_tokens(normalized) - permitted:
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
