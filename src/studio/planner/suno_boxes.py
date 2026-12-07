"""Check planner drafts against Suno's rendered text box limits."""

from __future__ import annotations

from typing import TYPE_CHECKING

import msgspec

from src.core.enums import StudioExportTarget
from src.studio.documents import StyleSpec
from src.studio.errors import DocumentIssue
from src.studio.renderers import RENDERERS
from src.studio.renderers.base import ArtistRenderInput, RenderContext
from src.studio.renderers.projection import to_renderable_plan
from src.studio.renderers.suno import EXCLUDE_LIMIT, LYRICS_LIMIT, STYLE_LIMIT

if TYPE_CHECKING:
    from src.studio.documents import LyricsDocument, PlanDocument
    from src.studio.planner.context import ArtistSnapshot

__all__ = ["lyrics_box_issue", "style_box_issues"]


def style_box_issues(
    plan: PlanDocument, artist: ArtistSnapshot | None
) -> tuple[DocumentIssue, ...]:
    """Rendered style fields that exceed their box, unless the artist alone exceeds it."""
    artist_input = (
        None
        if artist is None
        else ArtistRenderInput(style_tags=artist.style_tags, global_avoid=artist.global_avoid)
    )
    renderer = RENDERERS[StudioExportTarget.SUNO]
    rendered = renderer.render(
        RenderContext(plan=to_renderable_plan(plan), lyrics=None, artist=artist_input)
    )
    artist_only_plan = msgspec.structs.replace(plan, tempo_bpm=None, global_style=StyleSpec())
    artist_only = renderer.render(
        RenderContext(plan=to_renderable_plan(artist_only_plan), lyrics=None, artist=artist_input)
    )
    issues: list[DocumentIssue] = []
    for field, path, code, limit in (
        ("style", "global_style.tags", "suno_style_over_limit", STYLE_LIMIT),
        ("exclude", "global_style.avoid", "suno_exclude_over_limit", EXCLUDE_LIMIT),
    ):
        if (
            not rendered.fields[field].report.within_limit
            and artist_only.fields[field].report.within_limit
            and rendered.fields[field].report.limit == limit
        ):
            issues.append(DocumentIssue(path=path, code=code))
    return tuple(issues)


def lyrics_box_issue(plan: PlanDocument, lyrics: LyricsDocument) -> DocumentIssue | None:
    """The rendered lyrics text when it exceeds Suno's whole-song box."""
    rendered = RENDERERS[StudioExportTarget.SUNO].render(
        RenderContext(plan=to_renderable_plan(plan), lyrics=lyrics, artist=None)
    )
    field = rendered.fields["lyrics"]
    if field.report.within_limit or field.report.limit != LYRICS_LIMIT:
        return None
    return DocumentIssue(path="sections", code="suno_lyrics_over_limit")
