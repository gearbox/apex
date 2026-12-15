"""Studio release-kit artwork and text invariants (S5a)."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import msgspec
import pytest
import pytest_asyncio
from litestar.testing import AsyncTestClient
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api.routes.library import LibraryController
from src.api.routes.studio_projects import StudioProjectController
from src.api.routes.studio_tracks import StudioTrackController
from src.api.schemas.studio import ArtworkPut, ProjectProfilePut, TrackPatch
from src.api.services.content_proxy import ContentProxyService
from src.api.services.library import LibraryService
from src.api.services.library_holds import AssetHoldService
from src.api.services.library_project import LibraryProjectService
from src.core.enums import ArtworkIneligibleReason, AssetDeleteOutcome, JobStatus, StudioReleaseKind
from src.core.uid import new_id
from src.db.models.library import LibraryAssetHold, LibraryProject
from src.db.models.storage import UserImage
from src.db.models.studio import PROJECT_ARTWORK_HOLDER_KIND, StudioProjectProfile, StudioTrack
from src.db.repositories.studio import StudioProjectRepository
from src.db.repositories.studio_artwork import StudioArtworkRepository
from src.studio.errors import (
    ArtworkNotEligible,
    AssetNotEligible,
    AssetNotFound,
    StudioDocumentInvalid,
    StudioNotFound,
)
from src.studio.services.artwork import ArtworkService
from src.studio.services.project import StudioProjectService
from src.studio.services.project_deletion_guard import StudioProjectArtworkRelease
from src.studio.services.read_models import build_project_outs
from src.studio.services.track import TrackService
from tests.artwork_support import assert_artwork_reconciled
from tests.library_holds_support import (
    RETENTION_DAYS,
    HoldWorld,
    bearer,
    build_app,
    make_audio_upload,
    make_job,
    make_output,
    make_upload,
)
from tests.track_audio_support import committed_track

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from tests.studio_world import StudioWorld


@pytest_asyncio.fixture(autouse=True)
async def artwork_reconciled(db_session: AsyncSession) -> AsyncGenerator[None]:
    """Every service-level artwork test ends with both pointer/hold directions reconciled."""
    yield
    await assert_artwork_reconciled(db_session)


async def _holds(session: AsyncSession, holder_id: UUID) -> list[LibraryAssetHold]:
    return list(
        (
            await session.execute(
                select(LibraryAssetHold).where(
                    LibraryAssetHold.holder_id == holder_id,
                    LibraryAssetHold.holder_kind == "studio.track_artwork",
                )
            )
        )
        .scalars()
        .all()
    )


class TestArtworkRules:
    async def test_reason_order_refusal_rolls_back_hold_and_preserves_existing_artwork(
        self, enabled_studio: StudioWorld
    ) -> None:
        world = enabled_studio
        track_id = await world.new_track()
        good = await make_upload(world.session, world.user, width=1000, height=1000)
        original = await world.artwork.set_track(
            track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{good.id}")
        )
        original_hold = (await world.track_row(track_id)).artwork_hold_id
        assert original_hold is not None

        invalid = (
            # Format is checked before dimensions, even when the WEBP is also too small.
            ("image/webp", 799, 700, ArtworkIneligibleReason.FORMAT_NOT_ACCEPTED),
            ("image/png", None, None, ArtworkIneligibleReason.DIMENSIONS_UNKNOWN),
            ("image/png", 1000, 999, ArtworkIneligibleReason.NOT_SQUARE),
            ("image/png", 799, 799, ArtworkIneligibleReason.TOO_SMALL),
        )
        for content_type, width, height, reason in invalid:
            image = await make_upload(
                world.session,
                world.user,
                content_type=content_type,
                width=width,
                height=height,
            )
            with pytest.raises(ArtworkNotEligible) as caught:
                await world.artwork.set_track(
                    track_id,
                    world.user_id,
                    world.product_id,
                    ArtworkPut(asset=f"upload:{image.id}"),
                )
            assert caught.value.code == "artwork_not_eligible"
            assert caught.value.detail == {
                "reason": reason.value,
                "asset": f"upload:{image.id}",
                "width": width,
                "height": height,
                "content_type": content_type,
            }
            assert (await world.track_row(track_id)).artwork_hold_id == original_hold
            assert len(await _holds(world.session, track_id)) == 1

        assert original.artwork is not None

    async def test_800_square_is_accepted_and_not_distribution_ready(
        self, enabled_studio: StudioWorld
    ) -> None:
        world = enabled_studio
        track_id = await world.new_track()
        image = await make_upload(world.session, world.user, width=800, height=800)
        out = await world.artwork.set_track(
            track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{image.id}")
        )
        assert out.artwork is not None
        assert out.artwork.distribution_ready is False

    async def test_3000_square_is_distribution_ready(self, enabled_studio: StudioWorld) -> None:
        world = enabled_studio
        track_id = await world.new_track()
        image = await make_upload(world.session, world.user, width=3000, height=3000)
        out = await world.artwork.set_track(
            track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{image.id}")
        )
        assert out.artwork is not None
        assert out.artwork.distribution_ready is True

    async def test_artwork_hold_reads_are_scoped_to_user_and_product(
        self, enabled_studio: StudioWorld, hold_world: HoldWorld
    ) -> None:
        world = enabled_studio
        image = await make_upload(world.session, world.user, width=1000, height=1000)
        await world.artwork.set_project(
            world.project_id,
            world.user_id,
            world.product_id,
            ArtworkPut(asset=f"upload:{image.id}"),
        )
        profile = await world.session.get(StudioProjectProfile, world.project_id)
        assert profile is not None and profile.artwork_hold_id is not None
        hold_id = profile.artwork_hold_id
        repository = StudioArtworkRepository(world.session)

        stranger = await hold_world.user(product_id=world.product_id)
        assert (
            await repository.images_of_holds(
                [hold_id], user_id=stranger.id, product_id=world.product_id
            )
            == {}
        )
        assert (
            await repository.images_of_holds(
                [hold_id], user_id=world.user_id, product_id="other-product"
            )
            == {}
        )

        row = await StudioProjectRepository(world.session).get_row(
            world.project_id, user_id=world.user_id, product_id=world.product_id
        )
        assert row is not None
        outputs = await build_project_outs(
            world.session, [row], user_id=stranger.id, product_id=world.product_id
        )
        assert outputs[0].artwork is None

    async def test_library_ownership_derivative_media_kind_and_job_errors_come_first(
        self, enabled_studio: StudioWorld, make_user
    ) -> None:
        world = enabled_studio
        track_id = await world.new_track()
        with pytest.raises(AssetNotFound):
            await world.artwork.set_track(
                track_id,
                world.user_id,
                world.product_id,
                ArtworkPut(asset=f"upload:{uuid4()}"),
            )

        foreign = await make_user(email=f"foreign-{uuid4().hex[:8]}@example.com")
        foreign_image = await make_upload(world.session, foreign, width=1000, height=1000)
        with pytest.raises(AssetNotFound):
            await world.artwork.set_track(
                track_id,
                world.user_id,
                world.product_id,
                ArtworkPut(asset=f"upload:{foreign_image.id}"),
            )

        parent = await make_upload(world.session, world.user, width=1000, height=1000)
        thumb = await make_upload(
            world.session,
            world.user,
            is_thumbnail=True,
            parent=parent,
            width=150,
            height=150,
        )
        with pytest.raises(AssetNotEligible) as derivative:
            await world.artwork.set_track(
                track_id,
                world.user_id,
                world.product_id,
                ArtworkPut(asset=f"upload:{thumb.id}"),
            )
        assert derivative.value.detail == {"reason": "derivative"}

        audio = await make_audio_upload(world.session, world.user)
        with pytest.raises(AssetNotEligible) as wrong_kind:
            await world.artwork.set_track(
                track_id,
                world.user_id,
                world.product_id,
                ArtworkPut(asset=f"upload:{audio.id}"),
            )
        assert wrong_kind.value.detail == {"reason": "media_kind_not_accepted"}

        job = await make_job(world.session, world.user, status=JobStatus.COMPLETED, is_deleted=True)
        output = await make_output(world.session, world.user, job, width=1000, height=1000)
        with pytest.raises(AssetNotEligible) as unavailable:
            await world.artwork.set_track(
                track_id,
                world.user_id,
                world.product_id,
                ArtworkPut(asset=f"output:{output.id}"),
            )
        assert unavailable.value.detail == {"reason": "job_not_available"}


class TestArtworkLifecycle:
    async def test_replacement_noop_and_repeated_clear_rearm_retention(
        self, enabled_studio: StudioWorld
    ) -> None:
        world = enabled_studio
        track_id = await world.new_track()
        first = await make_upload(world.session, world.user, width=1000, height=1000)
        second = await make_upload(world.session, world.user, width=1000, height=1000)
        first_out = await world.artwork.set_track(
            track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{first.id}")
        )
        first_hold = (await world.track_row(track_id)).artwork_hold_id
        assert first_hold is not None
        first_expiry = (
            await world.session.execute(
                select(UserImage.expires_at).where(UserImage.id == first.id)
            )
        ).scalar_one()
        unchanged = await world.artwork.set_track(
            track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{first.id}")
        )
        assert unchanged.updated_at == first_out.updated_at
        assert (await world.track_row(track_id)).artwork_hold_id == first_hold
        assert len(await _holds(world.session, track_id)) == 1

        await world.artwork.set_track(
            track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{second.id}")
        )
        second_hold = (await world.track_row(track_id)).artwork_hold_id
        assert second_hold is not None and second_hold != first_hold
        assert await world.session.get(LibraryAssetHold, first_hold) is None
        rearmed = (
            await world.session.execute(
                select(UserImage.expires_at).where(UserImage.id == first.id)
            )
        ).scalar_one()
        assert rearmed >= first_expiry

        cleared = await world.artwork.clear_track(track_id, world.user_id, world.product_id)
        cleared_again = await world.artwork.clear_track(track_id, world.user_id, world.product_id)
        assert cleared.artwork is None and cleared_again.artwork is None
        assert (await world.track_row(track_id)).artwork_hold_id is None
        assert not await _holds(world.session, track_id)
        assert RETENTION_DAYS > 0

    async def test_project_fallback_track_override_and_profile_put_preserves_artwork(
        self, enabled_studio: StudioWorld
    ) -> None:
        world = enabled_studio
        project_image = await make_upload(world.session, world.user, width=1200, height=1200)
        profile_out = await world.artwork.set_project(
            world.project_id,
            world.user_id,
            world.product_id,
            ArtworkPut(asset=f"upload:{project_image.id}"),
        )
        profile = await world.session.get(StudioProjectProfile, world.project_id)
        assert profile is not None and profile.artwork_hold_id is not None
        pinned = profile.artwork_hold_id

        # PUT is a replacement of profile fields and must leave the artwork pointer untouched.
        updated_profile, created = await world.projects.upsert_profile(
            world.project_id,
            world.user_id,
            world.product_id,
            ProjectProfilePut(release_kind=StudioReleaseKind.SINGLE),
        )
        assert not created
        assert updated_profile.artwork is not None
        assert (
            await world.session.get(StudioProjectProfile, world.project_id)
        ).artwork_hold_id == pinned  # type: ignore[union-attr]

        track_id = await world.new_track()
        track = await world.tracks.get_detail(track_id, world.user_id, world.product_id)
        assert track.artwork is not None and track.artwork.source.value == "project"
        assert track.artwork.asset.asset_ref == f"upload:{project_image.id}"

        own_image = await make_upload(world.session, world.user, width=1500, height=1500)
        own = await world.artwork.set_track(
            track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{own_image.id}")
        )
        assert own.artwork is not None and own.artwork.source.value == "track"
        restored = await world.artwork.clear_track(track_id, world.user_id, world.product_id)
        assert restored.artwork is not None and restored.artwork.source.value == "project"
        assert profile_out.artwork is not None and profile_out.artwork.source.value == "project"

    async def test_track_list_uses_a_fixed_number_of_queries_for_1_and_64_tracks(
        self, enabled_studio: StudioWorld, db_engine: AsyncEngine
    ) -> None:
        world = enabled_studio
        image = await make_upload(world.session, world.user, width=1000, height=1000)
        await world.artwork.set_project(
            world.project_id,
            world.user_id,
            world.product_id,
            ArtworkPut(asset=f"upload:{image.id}"),
        )
        await world.new_track()
        statements: list[str] = []

        def count_statement(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
            statements.append(statement)

        event.listen(db_engine.sync_engine, "before_cursor_execute", count_statement)
        try:
            await world.tracks.list_for_project(world.project_id, world.user_id, world.product_id)
            one_track_count = len(statements)
            for index in range(63):
                await world.new_track(f"Track {index + 2}")
            statements.clear()
            await world.tracks.list_for_project(world.project_id, world.user_id, world.product_id)
            sixty_four_track_count = len(statements)
        finally:
            event.remove(db_engine.sync_engine, "before_cursor_execute", count_statement)
        assert one_track_count == sixty_four_track_count

    async def test_track_disable_and_library_delete_release_artwork_holds(
        self, enabled_studio: StudioWorld
    ) -> None:
        world = enabled_studio
        track_id = await world.new_track()
        track_art = await make_upload(world.session, world.user, width=1000, height=1000)
        track_art_expires = (
            await world.session.execute(
                select(UserImage.expires_at).where(UserImage.id == track_art.id)
            )
        ).scalar_one()
        await world.artwork.set_track(
            track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{track_art.id}")
        )
        track_hold = (await world.track_row(track_id)).artwork_hold_id
        assert track_hold is not None
        await world.tracks.delete(track_id, world.user_id, world.product_id)
        assert await world.session.get(LibraryAssetHold, track_hold) is None
        track_art_rearmed = (
            await world.session.execute(
                select(UserImage.expires_at).where(UserImage.id == track_art.id)
            )
        ).scalar_one()
        assert track_art_rearmed >= track_art_expires

        project_art = await make_upload(world.session, world.user, width=1000, height=1000)
        project_art_expires = (
            await world.session.execute(
                select(UserImage.expires_at).where(UserImage.id == project_art.id)
            )
        ).scalar_one()
        await world.artwork.set_project(
            world.project_id,
            world.user_id,
            world.product_id,
            ArtworkPut(asset=f"upload:{project_art.id}"),
        )
        profile = await world.session.get(StudioProjectProfile, world.project_id)
        assert profile is not None and profile.artwork_hold_id is not None
        project_hold = profile.artwork_hold_id
        await world.projects.disable(world.project_id, world.user_id, world.product_id)
        assert await world.session.get(LibraryAssetHold, project_hold) is None
        project_art_rearmed = (
            await world.session.execute(
                select(UserImage.expires_at).where(UserImage.id == project_art.id)
            )
        ).scalar_one()
        assert project_art_rearmed >= project_art_expires

        # Re-enable without tracks, pin artwork, then delete the underlying library project via
        # the library-owned hook. The hook clears the pointer before releasing the hold.
        await world.enable()
        await world.artwork.set_project(
            world.project_id,
            world.user_id,
            world.product_id,
            ArtworkPut(asset=f"upload:{project_art.id}"),
        )
        profile = await world.session.get(StudioProjectProfile, world.project_id)
        assert profile is not None and profile.artwork_hold_id is not None
        project_hold = profile.artwork_hold_id
        project_art_before_library_delete = (
            await world.session.execute(
                select(UserImage.expires_at).where(UserImage.id == project_art.id)
            )
        ).scalar_one()
        deletion = LibraryProjectService(
            world.session,
            deletion_guards=(),
            deletion_hooks=(
                StudioProjectArtworkRelease(
                    AssetHoldService(world.session, retention_days=RETENTION_DAYS)
                ),
            ),
        )
        assert await deletion.delete(
            world.project_id, world.user_id, world.product_id, session=world.session
        )
        assert await world.session.get(LibraryAssetHold, project_hold) is None
        project_art_rearmed = (
            await world.session.execute(
                select(UserImage.expires_at).where(UserImage.id == project_art.id)
            )
        ).scalar_one()
        assert project_art_rearmed >= project_art_before_library_delete

        async def delete_image(image_id: UUID, *, session: AsyncSession, **_kwargs: object) -> bool:
            image = await session.get(UserImage, image_id)
            if image is None:
                return False
            await session.delete(image)
            await session.flush()
            return True

        proxy = cast(
            "ContentProxyService",
            SimpleNamespace(delete_content=AsyncMock(side_effect=delete_image)),
        )
        outcome = await LibraryService(world.session).delete_asset(
            f"upload:{project_art.id}",
            world.user_id,
            world.product_id,
            session=world.session,
            content_proxy=proxy,
        )
        assert outcome is AssetDeleteOutcome.DELETED
        assert await world.session.get(UserImage, project_art.id) is None

    async def test_library_asset_delete_reports_held_artwork(
        self, enabled_studio: StudioWorld
    ) -> None:
        world = enabled_studio
        track_id = await world.new_track()
        image = await make_upload(world.session, world.user, width=1000, height=1000)
        await world.artwork.set_track(
            track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{image.id}")
        )
        outcome = await LibraryService(world.session).delete_asset(
            f"upload:{image.id}",
            world.user_id,
            world.product_id,
            session=world.session,
            content_proxy=cast("ContentProxyService", object()),  # held short-circuits before use
        )
        assert outcome is AssetDeleteOutcome.HELD


class TestTrackTexts:
    async def test_normalization_tri_state_and_post_nfc_limits(
        self, enabled_studio: StudioWorld
    ) -> None:
        world = enabled_studio
        track_id = await world.new_track("Original title")
        normalized = await world.tracks.patch(
            track_id,
            world.user_id,
            world.product_id,
            TrackPatch(caption="  first  line\n second ", story="  first\r\nsecond  "),
        )
        assert normalized.title == "Original title"
        assert normalized.caption == "first line second"
        assert normalized.story == "first\nsecond"

        cleared = await world.tracks.patch(
            track_id,
            world.user_id,
            world.product_id,
            TrackPatch(caption=" \n ", story=" \r\n "),
        )
        assert cleared.caption is None and cleared.story is None

        limits = await world.tracks.patch(
            track_id,
            world.user_id,
            world.product_id,
            TrackPatch(caption="c" * 140, story="s" * 4000),
        )
        assert len(limits.caption or "") == 140 and len(limits.story or "") == 4000

        with pytest.raises(StudioDocumentInvalid) as expanded_caption:
            await world.tracks.patch(
                track_id,
                world.user_id,
                world.product_id,
                TrackPatch(caption="x" * 139 + "\u0958"),
            )
        assert [(issue.path, issue.code) for issue in expanded_caption.value.issues] == [
            ("caption", "too_long_after_normalization")
        ]
        with pytest.raises(StudioDocumentInvalid) as expanded_story:
            await world.tracks.patch(
                track_id,
                world.user_id,
                world.product_id,
                TrackPatch(story="x" * 3999 + "\u0958"),
            )
        assert [(issue.path, issue.code) for issue in expanded_story.value.issues] == [
            ("story", "too_long_after_normalization")
        ]
        with pytest.raises(StudioDocumentInvalid) as nul:
            await world.tracks.patch(
                track_id,
                world.user_id,
                world.product_id,
                TrackPatch(story="marker\u0000text"),
            )
        assert [(issue.path, issue.code) for issue in nul.value.issues] == [
            ("story", "invalid_character")
        ]
        with pytest.raises(msgspec.ValidationError):
            msgspec.json.decode(b'{"caption":"' + b"x" * 141 + b'"}', type=TrackPatch)

        unchanged = await world.tracks.patch(
            track_id, world.user_id, world.product_id, TrackPatch()
        )
        assert unchanged.caption == "c" * 140 and unchanged.story == "s" * 4000
        nulls = await world.tracks.patch(
            track_id,
            world.user_id,
            world.product_id,
            TrackPatch(caption=None, story=None),
        )
        assert nulls.caption is None and nulls.story is None

    async def test_patch_and_artwork_logs_never_include_user_text(
        self, enabled_studio: StudioWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        world = enabled_studio
        track_id = await world.new_track()
        marker_caption = "CAPTION_SECRET_5A"
        marker_story = "STORY_SECRET_5A"
        image = await make_upload(world.session, world.user, width=1000, height=1000)
        with caplog.at_level(logging.INFO):
            await world.artwork.set_track(
                track_id, world.user_id, world.product_id, ArtworkPut(asset=f"upload:{image.id}")
            )
            await world.tracks.patch(
                track_id,
                world.user_id,
                world.product_id,
                TrackPatch(caption=marker_caption, story=marker_story),
            )
            await world.artwork.clear_track(track_id, world.user_id, world.product_id)
        assert marker_caption not in caplog.text
        assert marker_story not in caplog.text


async def test_concurrent_patches_of_different_fields_both_survive(
    hold_world: HoldWorld,
) -> None:
    """Core UPDATEs touch only sent columns, so separate concurrent edits do not clobber."""
    user = await hold_world.user()
    track_id = await committed_track(hold_world, user)
    factory = hold_world.factory

    async def patch_text(caption: str | None = None, story: str | None = None) -> None:
        async with factory() as session:
            from src.studio.services.track import TrackService

            service = TrackService(
                session, AssetHoldService(session, retention_days=RETENTION_DAYS)
            )
            await service.patch(
                track_id,
                user.id,
                user.product_id,
                TrackPatch(caption=caption) if story is None else TrackPatch(story=story),
            )
            await session.commit()

    await asyncio.gather(patch_text(caption="captured caption"), patch_text(story="captured story"))
    async with factory() as session:
        row = await session.get(StudioTrack, track_id)
        assert row is not None
        assert row.caption == "captured caption"
        assert row.story == "captured story"
        await assert_artwork_reconciled(session)


@pytest.fixture(autouse=True)
def studio_feature_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings", lambda: SimpleNamespace(studio_enabled=True)
    )


@pytest_asyncio.fixture
async def release_kit_client(
    db_engine: AsyncEngine,
) -> AsyncGenerator[AsyncTestClient]:
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    app = build_app(factory, [StudioTrackController, StudioProjectController, LibraryController])
    async with AsyncTestClient(app=app) as client:
        yield client


@pytest_asyncio.fixture
async def committed_artwork_checked(hold_world: HoldWorld) -> AsyncGenerator[HoldWorld]:
    yield hold_world
    async with hold_world.factory() as session:
        await assert_artwork_reconciled(session)


async def test_release_kit_http_artwork_fallback_patch_and_error_contract(
    release_kit_client: AsyncTestClient,
    committed_artwork_checked: HoldWorld,
) -> None:
    """Exercise the real routes, Studio error handler, DI and serialized read models."""

    world = committed_artwork_checked
    user = await world.user()
    track_id = await committed_track(world, user)
    async with world.factory() as session:
        track_row = await session.get(StudioTrack, track_id)
        assert track_row is not None
        project_id = track_row.library_project_id
    project_image = await world.upload(user, width=1200, height=1200)
    track_image = await world.upload(user, width=3000, height=3000)
    headers = bearer(user.id)

    project_url = f"/v1/studio/projects/{project_id}/artwork"
    project_set = await release_kit_client.put(
        project_url, headers=headers, json={"asset": f"upload:{project_image.id}"}
    )
    assert project_set.status_code == 200
    assert project_set.json()["artwork"]["source"] == "project"
    profile_put = await release_kit_client.put(
        f"/v1/studio/projects/{project_id}",
        headers=headers,
        json={"release_kind": "single"},
    )
    assert profile_put.status_code == 200
    assert profile_put.json()["artwork"]["asset"]["asset_ref"] == f"upload:{project_image.id}"

    track_url = f"/v1/studio/tracks/{track_id}/artwork"
    fallback = await release_kit_client.get(f"/v1/studio/tracks/{track_id}", headers=headers)
    assert fallback.status_code == 200
    assert fallback.json()["artwork"]["source"] == "project"
    track_set = await release_kit_client.put(
        track_url, headers=headers, json={"asset": f"upload:{track_image.id}"}
    )
    assert track_set.status_code == 200
    assert track_set.json()["artwork"]["source"] == "track"
    assert track_set.json()["artwork"]["distribution_ready"] is True
    delete_held = await release_kit_client.delete(
        f"/v1/library/assets/upload:{track_image.id}", headers=headers
    )
    assert delete_held.status_code == 409
    assert delete_held.json()["error"] == "asset_held"
    assert delete_held.json()["detail"]["holders"] == [{"kind": "studio.track_artwork", "count": 1}]
    bulk_held = await release_kit_client.post(
        "/v1/library/assets/bulk",
        headers=headers,
        json={"type": "delete", "asset_refs": [f"upload:{track_image.id}"]},
    )
    assert bulk_held.status_code == 201
    assert bulk_held.json()["failed"] == 1
    assert bulk_held.json()["results"][0]["error"] == "asset_held"
    track_clear = await release_kit_client.delete(track_url, headers=headers)
    assert track_clear.status_code == 200
    assert track_clear.json()["artwork"]["source"] == "project"
    track_clear_again = await release_kit_client.delete(track_url, headers=headers)
    assert track_clear_again.status_code == 200
    assert track_clear_again.json()["artwork"]["source"] == "project"
    deleted_track_image = await release_kit_client.delete(
        f"/v1/library/assets/upload:{track_image.id}", headers=headers
    )
    assert deleted_track_image.status_code == 204

    patched = await release_kit_client.patch(
        f"/v1/studio/tracks/{track_id}",
        headers=headers,
        json={"caption": "  one  line\ncaption ", "story": "first\r\nsecond"},
    )
    assert patched.status_code == 200
    assert patched.json()["caption"] == "one line caption"
    assert patched.json()["story"] == "first\nsecond"

    small = await world.upload(user, width=799, height=799)
    refused = await release_kit_client.put(
        track_url, headers=headers, json={"asset": f"upload:{small.id}"}
    )
    assert refused.status_code == 422
    assert refused.json()["error"] == "artwork_not_eligible"
    assert refused.json()["detail"]["reason"] == "too_small"
    missing = await release_kit_client.put(
        track_url, headers=headers, json={"asset": f"upload:{uuid4()}"}
    )
    assert missing.status_code == 404
    assert missing.json()["error"] == "asset_not_found"

    project_clear = await release_kit_client.delete(project_url, headers=headers)
    assert project_clear.status_code == 200
    assert project_clear.json()["artwork"] is None
    project_clear_again = await release_kit_client.delete(project_url, headers=headers)
    assert project_clear_again.status_code == 200
    assert project_clear_again.json()["artwork"] is None
    deleted_project_image = await release_kit_client.delete(
        f"/v1/library/assets/upload:{project_image.id}", headers=headers
    )
    assert deleted_project_image.status_code == 204


async def test_concurrent_artwork_puts_leave_one_pointer_and_one_hold(
    hold_world: HoldWorld,
) -> None:
    """Track row locking serializes the swaps; the losing hold is released before commit."""
    user = await hold_world.user()
    track_id = await committed_track(hold_world, user)
    first = await hold_world.upload(user, width=1000, height=1000)
    second = await hold_world.upload(user, width=1200, height=1200)
    barrier = asyncio.Barrier(2)

    async def set_art(asset_id: UUID) -> None:
        async with hold_world.factory() as session:
            await barrier.wait()
            service = ArtworkService(
                session, AssetHoldService(session, retention_days=RETENTION_DAYS)
            )
            await service.set_track(
                track_id, user.id, user.product_id, ArtworkPut(asset=f"upload:{asset_id}")
            )
            await session.commit()

    await asyncio.gather(set_art(first.id), set_art(second.id))
    async with hold_world.factory() as session:
        track = await session.get(StudioTrack, track_id)
        assert track is not None and track.artwork_hold_id is not None
        rows = await _holds(session, track_id)
        assert len(rows) == 1 and rows[0].id == track.artwork_hold_id
        await assert_artwork_reconciled(session)


async def test_artwork_put_racing_track_delete_has_no_orphan_or_server_error(
    hold_world: HoldWorld,
) -> None:
    user = await hold_world.user()
    track_id = await committed_track(hold_world, user)
    image = await hold_world.upload(user, width=1000, height=1000)
    barrier = asyncio.Barrier(2)

    async def put_art() -> bool:
        async with hold_world.factory() as session:
            await barrier.wait()
            service = ArtworkService(
                session, AssetHoldService(session, retention_days=RETENTION_DAYS)
            )
            try:
                await service.set_track(
                    track_id, user.id, user.product_id, ArtworkPut(asset=f"upload:{image.id}")
                )
            except StudioNotFound:
                await session.rollback()
                return False
            await session.commit()
            return True

    async def delete_track() -> None:
        async with hold_world.factory() as session:
            await barrier.wait()
            service = TrackService(
                session, AssetHoldService(session, retention_days=RETENTION_DAYS)
            )
            await service.delete(track_id, user.id, user.product_id)
            await session.commit()

    put_succeeded, _ = await asyncio.gather(put_art(), delete_track())
    async with hold_world.factory() as session:
        assert await session.get(StudioTrack, track_id) is None
        assert not await _holds(session, track_id)
        if not put_succeeded:
            stray = await session.execute(
                select(LibraryAssetHold.id).where(
                    LibraryAssetHold.upload_id == image.id,
                    LibraryAssetHold.holder_kind == "studio.track_artwork",
                )
            )
            assert stray.scalar_one_or_none() is None
        await assert_artwork_reconciled(session)


async def test_artwork_put_racing_library_asset_delete_is_typed(hold_world: HoldWorld) -> None:
    user = await hold_world.user()
    track_id = await committed_track(hold_world, user)
    image = await hold_world.upload(user, width=1000, height=1000)
    barrier = asyncio.Barrier(2)
    content_proxy = ContentProxyService(
        storage=SimpleNamespace(delete=AsyncMock()),  # type: ignore[arg-type]
        settings=SimpleNamespace(content_url_ttl=60),  # type: ignore[arg-type]
    )

    async def put_art() -> str:
        async with hold_world.factory() as session:
            await barrier.wait()
            service = ArtworkService(
                session, AssetHoldService(session, retention_days=RETENTION_DAYS)
            )
            try:
                await service.set_track(
                    track_id, user.id, user.product_id, ArtworkPut(asset=f"upload:{image.id}")
                )
            except AssetNotFound:
                await session.rollback()
                return "not_found"
            await session.commit()
            return "held"

    async def delete_asset() -> AssetDeleteOutcome:
        async with hold_world.factory() as session:
            await barrier.wait()
            outcome = await LibraryService(session).delete_asset(
                f"upload:{image.id}",
                user.id,
                user.product_id,
                session=session,
                content_proxy=content_proxy,
            )
            if outcome is not AssetDeleteOutcome.DELETED:
                await session.commit()
            return outcome

    put_outcome, delete_outcome = await asyncio.gather(put_art(), delete_asset())
    assert (put_outcome, delete_outcome) in {
        ("held", AssetDeleteOutcome.HELD),
        ("not_found", AssetDeleteOutcome.DELETED),
        ("not_found", AssetDeleteOutcome.NOT_FOUND),
    }
    async with hold_world.factory() as session:
        await assert_artwork_reconciled(session)


@pytest.mark.parametrize("profileless", [False, True], ids=["profile-enabled", "profileless"])
async def test_project_artwork_put_racing_library_project_delete_is_typed(
    hold_world: HoldWorld, profileless: bool
) -> None:
    user = await hold_world.user()
    project_id = new_id()
    async with hold_world.factory() as session:
        session.add(
            LibraryProject(
                id=project_id,
                product_id=user.product_id,
                user_id=user.id,
                name=f"Artwork race {uuid4().hex[:8]}",
            )
        )
        await session.flush()
        if not profileless:
            await StudioProjectService(
                session, AssetHoldService(session, retention_days=RETENTION_DAYS)
            ).upsert_profile(
                project_id,
                user.id,
                user.product_id,
                ProjectProfilePut(release_kind=StudioReleaseKind.ALBUM),
            )
        await session.commit()
    image = await hold_world.upload(user, width=1000, height=1000)
    barrier = asyncio.Barrier(2)

    async def put_art() -> bool:
        async with hold_world.factory() as session:
            await barrier.wait()
            service = ArtworkService(
                session, AssetHoldService(session, retention_days=RETENTION_DAYS)
            )
            try:
                if profileless:
                    await StudioProjectService(
                        session, AssetHoldService(session, retention_days=RETENTION_DAYS)
                    ).upsert_profile(
                        project_id,
                        user.id,
                        user.product_id,
                        ProjectProfilePut(release_kind=StudioReleaseKind.ALBUM),
                    )
                await service.set_project(
                    project_id,
                    user.id,
                    user.product_id,
                    ArtworkPut(asset=f"upload:{image.id}"),
                )
            except StudioNotFound:
                await session.rollback()
                return False
            await session.commit()
            return True

    async def delete_project() -> None:
        async with hold_world.factory() as session:
            await barrier.wait()
            hooks = (
                StudioProjectArtworkRelease(
                    AssetHoldService(session, retention_days=RETENTION_DAYS)
                ),
            )
            service = LibraryProjectService(session, deletion_guards=(), deletion_hooks=hooks)
            assert await service.delete(project_id, user.id, user.product_id, session=session)
            await session.commit()

    await asyncio.gather(put_art(), delete_project())
    async with hold_world.factory() as session:
        assert await session.get(LibraryProject, project_id) is None
        assert await session.get(StudioProjectProfile, project_id) is None
        await assert_artwork_reconciled(session)


async def test_profileless_library_delete_serializes_profile_and_artwork_creation(
    hold_world: HoldWorld,
) -> None:
    user = await hold_world.user()
    project_id = new_id()
    async with hold_world.factory() as session:
        session.add(
            LibraryProject(
                id=project_id,
                product_id=user.product_id,
                user_id=user.id,
                name=f"Profileless delete race {uuid4().hex[:8]}",
            )
        )
        await session.commit()
    image = await hold_world.upload(user, width=1000, height=1000)
    hook_reached = asyncio.Event()
    release_delete = asyncio.Event()
    creator_started = asyncio.Event()

    async def delete_project() -> bool:
        async with hold_world.factory() as session:
            release = StudioProjectArtworkRelease(
                AssetHoldService(session, retention_days=RETENTION_DAYS)
            )

            class PausingHook:
                async def before_delete(
                    self,
                    target_project_id: UUID,
                    *,
                    user_id: UUID,
                    product_id: str,
                    session: AsyncSession,
                ) -> None:
                    await release.before_delete(
                        target_project_id,
                        user_id=user_id,
                        product_id=product_id,
                        session=session,
                    )
                    hook_reached.set()
                    await release_delete.wait()

            service = LibraryProjectService(
                session, deletion_guards=(), deletion_hooks=(PausingHook(),)
            )
            deleted = await service.delete(project_id, user.id, user.product_id, session=session)
            await session.commit()
            return deleted

    async def create_profile_and_artwork() -> None:
        async with hold_world.factory() as session:
            creator_started.set()
            await StudioProjectService(
                session, AssetHoldService(session, retention_days=RETENTION_DAYS)
            ).upsert_profile(
                project_id,
                user.id,
                user.product_id,
                ProjectProfilePut(release_kind=StudioReleaseKind.ALBUM),
            )
            await ArtworkService(
                session, AssetHoldService(session, retention_days=RETENTION_DAYS)
            ).set_project(
                project_id,
                user.id,
                user.product_id,
                ArtworkPut(asset=f"upload:{image.id}"),
            )
            await session.commit()

    delete_task = asyncio.create_task(delete_project())
    creator_task: asyncio.Task[None] | None = None
    done: set[asyncio.Task[None]] = set()
    try:
        await asyncio.wait_for(hook_reached.wait(), timeout=5)
        creator_task = asyncio.create_task(create_profile_and_artwork())
        await asyncio.wait_for(creator_started.wait(), timeout=5)
        done, _ = await asyncio.wait({creator_task}, timeout=1)
    finally:
        release_delete.set()
        await asyncio.gather(delete_task, return_exceptions=True)
        if creator_task is not None:
            await asyncio.gather(creator_task, return_exceptions=True)

    assert await delete_task is True
    assert creator_task is not None
    with pytest.raises(StudioNotFound):
        await creator_task
    assert not done

    async with hold_world.factory() as session:
        assert await session.get(LibraryProject, project_id) is None
        assert await session.get(StudioProjectProfile, project_id) is None
        orphan = await session.execute(
            select(LibraryAssetHold.id).where(
                LibraryAssetHold.holder_kind == PROJECT_ARTWORK_HOLDER_KIND,
                LibraryAssetHold.holder_id == project_id,
            )
        )
        assert orphan.scalar_one_or_none() is None
        await assert_artwork_reconciled(session)


async def test_migration_071_downgrade_removes_artwork_columns_and_holds(
    hold_world: HoldWorld,
    db_engine: AsyncEngine,
    test_database_url: str,
) -> None:
    """A downgrade drops both pointers and deletes artwork holds without retention re-arming."""
    user = await hold_world.user()
    track_id = await committed_track(hold_world, user)
    async with hold_world.factory() as session:
        track = await session.get(StudioTrack, track_id)
        assert track is not None
        project_id = track.library_project_id
        track_art = await make_upload(session, user, width=1000, height=1000)
        project_art = await make_upload(session, user, width=1000, height=1000)
        artwork = ArtworkService(session, AssetHoldService(session, retention_days=RETENTION_DAYS))
        await artwork.set_track(
            track_id, user.id, user.product_id, ArtworkPut(asset=f"upload:{track_art.id}")
        )
        await artwork.set_project(
            project_id, user.id, user.product_id, ArtworkPut(asset=f"upload:{project_art.id}")
        )
        await session.commit()

    env = {**os.environ, "DATABASE_URL": test_database_url}

    def alembic(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [sys.executable, "-m", "alembic", *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    downgraded = alembic("downgrade", "070")
    assert downgraded.returncode == 0, (
        f"downgrade failed:\n{downgraded.stdout}\n{downgraded.stderr}"
    )
    try:
        async with db_engine.connect() as connection:
            track_columns = (
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = 'studio_tracks'"
                        )
                    )
                )
                .scalars()
                .all()
            )
            profile_columns = (
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = 'studio_project_profiles'"
                        )
                    )
                )
                .scalars()
                .all()
            )
            remaining = (
                await connection.execute(
                    text(
                        "SELECT count(*) FROM library_asset_holds "
                        "WHERE holder_kind IN ('studio.track_artwork', 'studio.project_artwork')"
                    )
                )
            ).scalar_one()
        assert not {"caption", "story", "artwork_hold_id"} & set(track_columns)
        assert "artwork_hold_id" not in set(profile_columns)
        assert remaining == 0
    finally:
        upgraded = alembic("upgrade", "head")
        assert upgraded.returncode == 0, f"re-upgrade failed:\n{upgraded.stdout}\n{upgraded.stderr}"
