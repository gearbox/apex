"""Catalog repository reads remain private to both the owner and product."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from src.api.dependencies.mcp import get_studio_catalog_service
from src.api.mcp.principal import McpPrincipal
from src.api.schemas.studio import ArtistCreate
from src.studio.errors import StudioNotFound
from tests.studio_world import StudioWorld

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.user import User


@pytest.mark.parametrize("foreign_product", ["same_product_other_user", "same_email_other_product"])
async def test_catalog_reads_are_scoped_to_the_grant_owner_and_product(
    studio: StudioWorld,
    db_session: AsyncSession,
    make_user: Any,
    make_library_project: Any,
    foreign_product: str,
) -> None:
    owner = studio
    own_artist = await owner.artists.create(
        owner.user_id, owner.product_id, ArtistCreate(name="OwnerNeedle")
    )
    await owner.enable(artist_id=own_artist.id)
    own_track_id = await owner.new_track("OwnerNeedle track")

    email = (
        owner.user.email if foreign_product == "same_email_other_product" else "other@example.com"
    )
    product_id = "synthara" if foreign_product == "same_email_other_product" else owner.product_id
    foreign_user: User = await make_user(email=email, product_id=product_id)
    foreign_project = await make_library_project(user=foreign_user, product_id=product_id)
    foreign_world = StudioWorld(
        session=db_session,
        user=foreign_user,
        library_project=foreign_project,
        product_id=product_id,
    )
    foreign_artist = await foreign_world.artists.create(
        foreign_user.id, product_id, ArtistCreate(name="ForeignNeedle")
    )
    await foreign_world.enable(artist_id=foreign_artist.id)
    foreign_track_id = await foreign_world.new_track("ForeignNeedle track")
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    principal = McpPrincipal(
        user_id=owner.user_id,
        product_id=owner.product_id,
        client_id="test-client",
        grant_id=owner.user_id,
        scopes=("studio:read",),
    )

    artist_page = await service.list_artists(principal)
    project_page = await service.list_projects(principal)
    track_page = await service.list_tracks(principal)
    search_page = await service.search_studio(principal, "ForeignNeedle")
    assert {item.id for item in artist_page.items} == {own_artist.id}
    assert {item.id for item in project_page.items} == {owner.project_id}
    assert {item.id for item in track_page.items} == {own_track_id}
    assert search_page.hits == []

    for method, foreign_id in (
        (service.get_artist, foreign_artist.id),
        (service.get_project, foreign_project.id),
        (service.get_track, foreign_track_id),
    ):
        with pytest.raises(StudioNotFound):
            await method(principal, foreign_id)

    with pytest.raises(StudioNotFound):
        await service.list_artist_memories(
            principal, foreign_artist.id, cursor="malformed-on-purpose"
        )
    with pytest.raises(StudioNotFound):
        await service.list_artist_memories(principal, uuid4())
    assert (await service.list_projects(principal, artist_id=foreign_artist.id)).items == []
    assert (await service.list_tracks(principal, project_id=foreign_project.id)).items == []
    assert (await service.list_tracks(principal, artist_id=foreign_artist.id)).items == []
