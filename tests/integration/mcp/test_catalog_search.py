"""Substring search returns current, owner-scoped text with short snippets."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.api.dependencies.mcp import get_studio_catalog_service
from src.api.mcp.principal import McpPrincipal
from src.api.schemas.studio import ArtistCreate, MemoryCreate, ProjectProfilePut, TrackPatch
from src.api.services.mcp.errors import BadToolRequest
from src.core.enums import StudioReleaseKind
from src.studio.services.memory import MemoryService
from tests.studio_support import make_lyrics, make_plan

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from tests.studio_world import StudioWorld


def _principal(world: StudioWorld) -> McpPrincipal:
    return McpPrincipal(
        user_id=world.user_id,
        product_id=world.product_id,
        client_id="test-client",
        grant_id=world.user_id,
        scopes=("studio:read",),
    )


async def test_search_kinds_snippets_current_lyrics_and_truncation(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    artist = await world.artists.create(
        world.user_id,
        world.product_id,
        ArtistCreate(name="CatalogNeedle artist", persona="night singer"),
    )
    other_artist = await world.artists.create(
        world.user_id, world.product_id, ArtistCreate(name="CatalogNeedle second artist")
    )
    await world.projects.upsert_profile(
        world.project_id,
        world.user_id,
        world.product_id,
        ProjectProfilePut(
            release_kind=StudioReleaseKind.ALBUM,
            artist_id=artist.id,
            concept="CatalogNeedle project concept",
        ),
    )
    track_id = await world.new_track("CatalogNeedle track")
    second_track_id = await world.new_track("CatalogNeedle second track")
    plan_document = make_plan(title="CatalogNeedle plan")
    plan, _ = await world.plan(track_id, plan_document)
    _, _ = await world.lyrics(
        track_id,
        make_lyrics((plan_document.sections[0].id, ["OldLyricsOnly"])),
        plan.version.id,
    )
    await world.lyrics(
        track_id,
        make_lyrics((plan_document.sections[0].id, ["CatalogNeedle current lyric"])),
        plan.version.id,
    )
    second_plan_document = make_plan(title="Another plan")
    second_plan, _ = await world.plan(second_track_id, second_plan_document)
    await world.lyrics(
        second_track_id,
        make_lyrics((second_plan_document.sections[0].id, ["CatalogNeedle lyric two"])),
        second_plan.version.id,
    )
    await MemoryService(db_session).create(
        artist.id,
        world.user_id,
        world.product_id,
        MemoryCreate(title="A memory", body="Contains CatalogNeedle in the middle."),
    )
    await MemoryService(db_session).create(
        other_artist.id,
        world.user_id,
        world.product_id,
        MemoryCreate(title="CatalogNeedle second memory", body="different"),
    )
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    result = await service.search_studio(principal, "CatalogNeedle", limit=5)
    limited = await service.search_studio(principal, "CatalogNeedle", limit=1)
    assert set(limited.truncated_kinds) == {"artist", "track", "memory", "lyrics"}
    assert result.truncated_kinds == []
    assert {hit.kind for hit in result.hits} == {"artist", "project", "track", "memory", "lyrics"}
    assert all(len(hit.snippet) <= 160 and "CatalogNeedle" in hit.snippet for hit in result.hits)
    lyrics_hits = [hit for hit in result.hits if hit.kind == "lyrics"]
    assert [hit.track_id for hit in lyrics_hits] == [second_track_id, track_id]

    artist_only = await service.search_studio(principal, "CatalogNeedle", kinds=["artist"])
    assert {hit.kind for hit in artist_only.hits} == {"artist"}
    with pytest.raises(BadToolRequest):
        await service.search_studio(principal, "CatalogNeedle", kinds=[])
    old_lyrics = await service.search_studio(principal, "OldLyricsOnly", kinds=["lyrics"])
    assert old_lyrics.hits == []
    with pytest.raises(BadToolRequest):
        await service.search_studio(principal, "x")
    with pytest.raises(BadToolRequest):
        await service.search_studio(principal, "x" * 101)


async def test_track_search_matches_caption_and_story_with_title_precedence(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    await world.enable()
    caption_track = await world.new_track("Caption only")
    story_track = await world.new_track("Story only")
    priority_track = await world.new_track("PriorityNeedle title")
    await world.tracks.patch(
        caption_track,
        world.user_id,
        world.product_id,
        TrackPatch(caption="A caption with CaptionNeedle only"),
    )
    await world.tracks.patch(
        story_track,
        world.user_id,
        world.product_id,
        TrackPatch(story="A story with StoryNeedle only"),
    )
    await world.tracks.patch(
        priority_track,
        world.user_id,
        world.product_id,
        TrackPatch(
            caption="PriorityNeedle caption",
            story="PriorityNeedle story",
        ),
    )
    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)

    caption = await service.search_studio(principal, "CaptionNeedle", kinds=["track"])
    story = await service.search_studio(principal, "StoryNeedle", kinds=["track"])
    priority = await service.search_studio(principal, "PriorityNeedle", kinds=["track"])

    assert [(hit.track_id, hit.snippet) for hit in caption.hits] == [
        (caption_track, "A caption with CaptionNeedle only")
    ]
    assert [(hit.track_id, hit.snippet) for hit in story.hits] == [
        (story_track, "A story with StoryNeedle only")
    ]
    assert [(hit.track_id, hit.snippet) for hit in priority.hits] == [
        (priority_track, "PriorityNeedle title")
    ]
