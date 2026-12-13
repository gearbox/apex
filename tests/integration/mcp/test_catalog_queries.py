"""Catalog reads use a fixed number of statements as page sizes and collection sizes grow."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import event

from src.api.dependencies.mcp import get_studio_catalog_service
from src.api.mcp.principal import McpPrincipal
from src.api.schemas.studio import ArtistCreate
from tests.studio_support import make_plan

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from tests.studio_world import StudioWorld


def _principal(world: StudioWorld) -> McpPrincipal:
    return McpPrincipal(
        user_id=world.user_id,
        product_id=world.product_id,
        client_id="test-client",
        grant_id=world.user_id,
        scopes=("studio:read",),
    )


async def test_catalog_query_counts_do_not_grow_with_page_size(
    studio: StudioWorld, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    world = studio
    artist = await world.artists.create(
        world.user_id, world.product_id, ArtistCreate(name="Query count artist")
    )
    await world.enable(artist_id=artist.id)
    track_ids = [await world.new_track(f"Query count track {index}") for index in range(20)]
    await world.plan(track_ids[0], make_plan())
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    counts: list[int] = []
    current = 0

    def count_statement(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal current
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            current += 1

    def reset() -> None:
        nonlocal current
        counts.append(current)
        current = 0

    event.listen(db_engine.sync_engine, "before_cursor_execute", count_statement)
    try:
        await service.list_artists(principal, limit=1)
        reset()
        await service.list_artists(principal, limit=20)
        reset()
        await service.list_tracks(principal, limit=1)
        reset()
        await service.list_tracks(principal, limit=20)
        reset()
        await service.list_artist_memories(principal, artist.id, limit=1)
        reset()
        await service.list_artist_memories(principal, artist.id, limit=20)
        reset()
        await service.get_project(principal, world.project_id)
        reset()
        await service.get_project(principal, world.project_id)
        reset()
        await service.get_track(
            principal, track_ids[0], include=["plan", "lyrics", "audio", "suno", "analysis"]
        )
        reset()
        await service.get_track(
            principal, track_ids[0], include=["plan", "lyrics", "audio", "suno", "analysis"]
        )
        reset()
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", count_statement)

    assert counts[0] == counts[1]
    assert counts[2] == counts[3]
    assert counts[4] == counts[5]
    assert counts[6] == counts[7]
    assert counts[8] == counts[9]
    assert all(count > 0 for count in counts)
