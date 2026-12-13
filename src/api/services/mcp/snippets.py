"""Pure text snippet extraction for Studio search results."""

from __future__ import annotations


def _casefold_find(text: str, query: str) -> tuple[int, int] | None:
    folded: list[str] = []
    source_positions: list[int] = []
    for index, character in enumerate(text):
        normalized = character.casefold()
        folded.extend(normalized)
        source_positions.extend([index] * len(normalized))
    needle = query.casefold()
    haystack = "".join(folded)
    found = haystack.find(needle)
    if found < 0:
        return None
    return source_positions[found], source_positions[found + len(needle) - 1] + 1


def snippet(text: str, query: str, width: int = 160) -> str:
    """Collapse whitespace and return a width-limited window around the first match."""
    normalized = " ".join(text.split())
    needle = " ".join(query.split())
    if width <= 0 or not normalized:
        return ""
    match = _casefold_find(normalized, needle) if needle else None
    if match is None:
        return normalized[:width]
    match_start, match_end = match
    if len(normalized) <= width:
        return normalized

    match_width = min(match_end - match_start, width - 2)
    start = max(0, match_start - max(0, (width - match_width) // 2))
    end = min(len(normalized), start + width)
    prefix = start > 0
    suffix = end < len(normalized)
    if prefix:
        start += 1
    if suffix:
        end -= 1
    excerpt = ("…" if prefix else "") + normalized[start:end] + ("…" if suffix else "")
    if len(excerpt) > width:
        excerpt = excerpt[: width - 1] + "…"
    return excerpt
