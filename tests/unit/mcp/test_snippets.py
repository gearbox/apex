"""Search snippets keep the match in a compact, readable window."""

from __future__ import annotations

import pytest

from src.api.services.mcp.snippets import snippet


@pytest.mark.parametrize(
    ("text", "query"),
    [
        ("needle followed by more words", "needle"),
        ("prefix " * 20 + "needle" + " suffix" * 20, "needle"),
        ("words " * 20 + "needle", "needle"),
        ("雨の中で歌う", "雨の中"),
        ("first line\nsecond needle\nthird line", "second needle"),
    ],
)
def test_snippet_is_limited_and_contains_the_match(text: str, query: str) -> None:
    result = snippet(text, query)

    assert len(result) <= 160
    assert query.casefold() in result.casefold()
    assert "\n" not in result


def test_snippet_collapses_whitespace_and_handles_no_match() -> None:
    assert snippet("a\n\t b", "missing") == "a b"
