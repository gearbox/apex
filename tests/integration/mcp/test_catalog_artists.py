"""Artist pages and memory diary reads keep their catalog-specific counts and ordering."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from src.api.dependencies.mcp import get_studio_catalog_service
from src.api.mcp.principal import McpPrincipal
from src.api.schemas.studio import ArtistCreate, MemoryCreate
from src.core.enums import StudioMemoryStatus
from src.db.repositories.studio import StudioArtistMemoryRepository
from src.studio.errors import StudioNotFound
from src.studio.services.memory import MemoryService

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


async def test_paging_and_counts(studio: StudioWorld, db_session: AsyncSession) -> None:
    world = studio
    artists = []
    memory_counts = {}
    for index in range(3):
        artist = await world.artists.create(
            world.user_id,
            world.product_id,
            ArtistCreate(name=f"Catalog artist {index}"),
        )
        artists.append(artist)
        memory_counts[artist.id] = index + 1
        for memory_number in range(index + 1):
            await MemoryService(db_session).create(
                artist.id,
                world.user_id,
                world.product_id,
                MemoryCreate(title=f"memory-{index}-{memory_number}", body="active"),
            )
    await world.enable(artist_id=artists[0].id)
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    first = await service.list_artists(_principal(world), limit=2)
    assert first.has_more is True
    assert first.next_cursor is not None
    second = await service.list_artists(_principal(world), limit=2, cursor=first.next_cursor)
    assert second.has_more is False
    page_items = first.items + second.items
    expected = sorted(artists, key=lambda artist: (artist.created_at, artist.id), reverse=True)
    assert [item.id for item in page_items] == [artist.id for artist in expected]
    assert {item.id: item.active_memory_count for item in page_items} == memory_counts
    assert {item.id: item.project_count for item in page_items} == {
        artist.id: (1 if artist.id == artists[0].id else 0) for artist in artists
    }


async def test_artist_detail(
    studio: StudioWorld,
    db_session: AsyncSession,
) -> None:
    world = studio
    artist = await world.artists.create(
        world.user_id,
        world.product_id,
        ArtistCreate(
            name="Detailed artist",
            persona="night singer",
            voice_notes="soft consonants",
            default_language="en",
            aesthetic_references=["blue hour", "film grain"],
            style_tags=["dream pop"],
            global_avoid=["harsh clipping"],
            suno_voice_id="voice-123",
        ),
    )
    await world.enable(artist_id=artist.id)
    memories = MemoryService(db_session)
    for day in range(1, 13):
        await memories.create(
            artist.id,
            world.user_id,
            world.product_id,
            MemoryCreate(title=f"memory-{day}", body=f"body-{day}", occurred_on=date(2020, 1, day)),
        )
    archived = await memories.create(
        artist.id,
        world.user_id,
        world.product_id,
        MemoryCreate(title="archived latest", body="excluded", occurred_on=date(2021, 1, 1)),
    )
    await StudioArtistMemoryRepository(db_session).update(
        archived.id,
        artist_id=artist.id,
        user_id=world.user_id,
        product_id=world.product_id,
        changes={"status": StudioMemoryStatus.ARCHIVED.value},
    )
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    result = await service.get_artist(_principal(world), artist.id)
    memories = await service.list_artist_memories(_principal(world), artist.id)

    assert result.persona == "night singer"
    assert result.voice_notes == "soft consonants"
    assert result.default_language == "en"
    assert result.aesthetic_references == ["blue hour", "film grain"]
    assert result.style_tags == ["dream pop"]
    assert result.global_avoid == ["harsh clipping"]
    assert result.has_default_suno_voice is True
    assert result.active_memory_count == 12
    assert [(memory.title, memory.occurred_on) for memory in result.latest_memories] == [
        (f"memory-{day}", date(2020, 1, day)) for day in range(12, 2, -1)
    ]
    assert [memory.id for memory in result.latest_memories] == [
        memory.id for memory in memories.items[:10]
    ]
    assert result.project_count == 1
    assert not hasattr(result, "suno_voice_id")
    assert len(memories.items) == 12
    assert all(memory.title != "archived latest" for memory in memories.items)


async def test_memories_of_an_unknown_artist_are_not_found(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    await db_session.commit()
    service = await get_studio_catalog_service(db_session)

    with pytest.raises(StudioNotFound):
        await service.list_artist_memories(_principal(studio), uuid4(), cursor="malformed")


async def test_memories_order_and_query(studio: StudioWorld, db_session: AsyncSession) -> None:
    world = studio
    artist = await world.artists.create(
        world.user_id, world.product_id, ArtistCreate(name="Diary artist")
    )
    memory_service = MemoryService(db_session)
    dated = await memory_service.create(
        artist.id,
        world.user_id,
        world.product_id,
        MemoryCreate(title="Dated newer", body="CatalogNeedle", occurred_on=date(2024, 1, 2)),
    )
    percent = await memory_service.create(
        artist.id,
        world.user_id,
        world.product_id,
        MemoryCreate(
            title="Literal marks", body="contains %_ exactly", occurred_on=date(2024, 1, 1)
        ),
    )
    undated = await memory_service.create(
        artist.id,
        world.user_id,
        world.product_id,
        MemoryCreate(title="Undated", body="last"),
    )
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    first = await service.list_artist_memories(_principal(world), artist.id, limit=2)
    assert [memory.id for memory in first.items] == [dated.id, percent.id]
    assert first.has_more is True and first.next_cursor is not None
    second = await service.list_artist_memories(
        _principal(world), artist.id, limit=2, cursor=first.next_cursor
    )
    assert [memory.id for memory in second.items] == [undated.id]
    assert second.has_more is False

    literal_query = await service.list_artist_memories(_principal(world), artist.id, query="%_")
    assert [memory.id for memory in literal_query.items] == [percent.id]
    case_insensitive = await service.list_artist_memories(
        _principal(world), artist.id, query="catalogneedle"
    )
    assert [memory.id for memory in case_insensitive.items] == [dated.id]
