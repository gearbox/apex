"""The planner checks Suno's rendered fields through the production renderer."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from src.studio.documents import LyricLine, LyricsDocument, LyricsSection, PlanDocument, StyleSpec
from src.studio.planner.context import ArtistSnapshot
from src.studio.planner.suno_boxes import lyrics_box_issue, style_box_issues
from tests.studio_support import make_section

pytestmark = pytest.mark.unit


def _artist(
    *, style_tags: tuple[str, ...] = (), global_avoid: tuple[str, ...] = ()
) -> ArtistSnapshot:
    return ArtistSnapshot(
        id=UUID(int=1),
        name="Nova",
        persona=None,
        voice_notes=None,
        default_language=None,
        style_tags=style_tags,
        global_avoid=global_avoid,
        aesthetic_references=(),
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_style_and_exclude_box_issues_use_the_rendered_plan_and_artist() -> None:
    plan = PlanDocument(
        title="Box",
        global_style=StyleSpec(tags=("a" * 600, "b" * 401), avoid=("c" * 600, "d" * 401)),
    )

    issues = style_box_issues(plan, None)

    assert {(issue.path, issue.code) for issue in issues} == {
        ("global_style.tags", "suno_style_over_limit"),
        ("global_style.avoid", "suno_exclude_over_limit"),
    }


def test_artist_items_alone_over_the_box_do_not_make_a_plan_invalid() -> None:
    plan = PlanDocument(title="Box", global_style=StyleSpec(tags=("short",)))

    assert style_box_issues(plan, _artist(style_tags=("a" * 1001,))) == ()


def test_lyrics_box_uses_section_headers_and_all_rendered_lines() -> None:
    section = make_section()
    plan = PlanDocument(title="Box", sections=(section,))
    lyrics = LyricsDocument(
        language="en",
        sections=(
            LyricsSection(
                section_id=section.id,
                lines=tuple(LyricLine(text="x" * 300) for _ in range(17)),
            ),
        ),
    )

    issue = lyrics_box_issue(plan, lyrics)

    assert issue is not None
    assert (issue.path, issue.code) == ("sections", "suno_lyrics_over_limit")
