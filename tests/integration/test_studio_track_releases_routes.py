"""Track releases over HTTP: validation, ownership, ordering, and audio protection (M3)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest
import pytest_asyncio
from litestar.di import Provide
from litestar.testing import AsyncTestClient
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api.app import library_project_in_use_handler
from src.api.dependencies.common import get_library_project_service
from src.api.routes.library_project import LibraryProjectController
from src.api.routes.studio_track_audio import StudioTrackAudioController
from src.api.routes.studio_track_releases import StudioTrackReleaseController
from src.api.routes.studio_tracks import StudioTrackController
from src.api.schemas.studio import TrackReleaseCreate
from src.api.services.library_project import LibraryProjectInUseError
from src.core.enums import StudioReleaseDestination
from src.db.models.studio import StudioTrack, StudioTrackAudio, StudioTrackRelease
from src.db.models.user import User as UserModel
from src.studio.services.track_release import TrackReleaseService
from tests.library_holds_support import HoldWorld, bearer, build_app
from tests.track_audio_support import assert_audio_reconciled, committed_track

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from litestar import Litestar
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from src.db.models.user import User


@pytest.fixture(autouse=True)
def studio_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        "src.api.security.studio.get_settings", lambda: SimpleNamespace(studio_enabled=True)
    )


@pytest.fixture
def factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=db_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def client(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncTestClient[Litestar]]:
    app = build_app(
        factory,
        [
            StudioTrackReleaseController,
            StudioTrackAudioController,
            StudioTrackController,
            LibraryProjectController,
        ],
        extra_dependencies={
            "library_project_service": Provide(get_library_project_service, sync_to_thread=False)
        },
        extra_exception_handlers={
            LibraryProjectInUseError: library_project_in_use_handler,
        },
    )
    async with AsyncTestClient(app=app) as test_client:
        yield test_client


@pytest_asyncio.fixture
async def checked(hold_world: HoldWorld) -> AsyncGenerator[HoldWorld]:
    yield hold_world
    async with hold_world.factory() as session:
        await assert_audio_reconciled(session)


async def _create(
    client: AsyncTestClient[Litestar], user: User, track_id: UUID, **body: Any
) -> Any:
    return await client.post(
        f"/v1/studio/tracks/{track_id}/releases", headers=bearer(user.id), json=body
    )


class TestReleaseRoutes:
    async def test_create_every_destination_and_read_only_external_id(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        created: list[dict[str, Any]] = []
        for destination in StudioReleaseDestination:
            body: dict[str, Any] = {"destination": destination.value}
            if destination is StudioReleaseDestination.OFFLINE:
                body["label"] = "Local archive"
            else:
                body["url"] = f"https://example.com/{destination.value}"
                if destination is StudioReleaseDestination.OTHER:
                    body["label"] = "Artist site"
            response = await _create(client, user, track_id, **body)
            assert response.status_code == 201, response.text
            created.append(response.json())

        assert {item["destination"] for item in created} == {
            destination.value for destination in StudioReleaseDestination
        }
        offline = next(item for item in created if item["destination"] == "offline")
        assert offline["url"] is None and offline["audio"] is None
        assert "external_id" in offline and offline["external_id"] is None
        listed = await client.get(f"/v1/studio/tracks/{track_id}/releases", headers=bearer(user.id))
        assert listed.status_code == 200
        assert len(listed.json()["items"]) == 9

        unknown = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/new",
            external_id="integration-owned",
        )
        assert unknown.status_code == 400

    @pytest.mark.parametrize(
        ("body", "expected_status", "expected"),
        [
            (
                {"destination": "offline", "url": "https://example.com/song", "label": "x"},
                422,
                "release_invalid",
            ),
            ({"destination": "offline"}, 422, "release_invalid"),
            ({"destination": "other", "url": "https://example.com/song"}, 422, "release_invalid"),
            ({"destination": "spotify"}, 422, "release_invalid"),
            (
                {"destination": "spotify", "url": "http://example.com/song"},
                422,
                "release_url_invalid",
            ),
            (
                {"destination": "spotify", "url": "https://user@example.com/song"},
                422,
                "release_url_invalid",
            ),
            (
                {"destination": "spotify", "url": "https://example.com/song#fragment"},
                422,
                "release_url_invalid",
            ),
            (
                {
                    "destination": "spotify",
                    "url": "https://example.com/" + "x" * (2049 - len("https://example.com/")),
                },
                400,
                "bad_request",
            ),
            (
                {"destination": "spotify", "url": "https://example.com/song", "label": "x" * 81},
                400,
                "bad_request",
            ),
            (
                {"destination": "spotify", "url": "https://example.com/song", "note": "x" * 1001},
                400,
                "bad_request",
            ),
            (
                {
                    "destination": "spotify",
                    "url": "https://example.com/song",
                    "released_on": "1949-12-31",
                },
                422,
                "release_invalid",
            ),
        ],
    )
    async def test_create_rules(
        self,
        client: AsyncTestClient[Litestar],
        checked: HoldWorld,
        body: dict[str, Any],
        expected_status: int,
        expected: str,
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        response = await _create(client, user, track_id, **body)
        assert response.status_code == expected_status
        assert response.json()["error"] == expected

    async def test_text_and_date_limits_accept_the_inclusive_maxima(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        prefix = "https://example.com/"
        url = prefix + "x" * (2048 - len(prefix))
        today = datetime.now(UTC).date()
        response = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url=url,
            label="L" * 80,
            note="N" * 1000,
            released_on=(today + timedelta(days=366)).isoformat(),
        )
        assert response.status_code == 201, response.text
        assert len(response.json()["url"]) == 2048
        assert len(response.json()["label"]) == 80
        assert len(response.json()["note"]) == 1000

    @pytest.mark.parametrize("field", ["label", "note", "url"])
    async def test_nul_in_text_fields_is_document_invalid(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld, field: str
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        value = "https://example.com/a\x00b" if field == "url" else "a\x00b"

        create_body: dict[str, Any] = {
            "destination": "spotify",
            "url": "https://example.com/create",
            field: value,
        }
        created = await _create(client, user, track_id, **create_body)
        assert created.status_code == 422, created.text
        assert created.json()["error"] == "document_invalid"
        assert {issue["path"] for issue in created.json()["detail"]["issues"]} == {field}

        release = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/patch-base",
        )
        assert release.status_code == 201, release.text
        patched = await client.patch(
            f"/v1/studio/releases/{release.json()['id']}",
            headers=bearer(user.id),
            json={field: value},
        )
        assert patched.status_code == 422, patched.text
        assert patched.json()["error"] == "document_invalid"
        assert {issue["path"] for issue in patched.json()["detail"]["issues"]} == {field}

    async def test_text_limits_are_rechecked_after_nfc_expansion(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        expanded_label = "x" * 79 + "\u0958"
        expanded_note = "x" * 999 + "\u0958"

        for field, value in (("label", expanded_label), ("note", expanded_note)):
            response = await _create(
                client,
                user,
                track_id,
                destination="spotify",
                url=f"https://example.com/nfc-{field}",
                **{field: value},
            )
            assert response.status_code == 422, response.text
            assert response.json()["error"] == "document_invalid"
            assert response.json()["detail"]["issues"] == [
                {"path": field, "code": "too_long_after_normalization"}
            ]

        release = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/nfc-patch",
        )
        assert release.status_code == 201, release.text
        patched = await client.patch(
            f"/v1/studio/releases/{release.json()['id']}",
            headers=bearer(user.id),
            json={"label": expanded_label},
        )
        assert patched.status_code == 422, patched.text
        assert patched.json()["error"] == "document_invalid"
        assert patched.json()["detail"]["issues"] == [
            {"path": "label", "code": "too_long_after_normalization"}
        ]

    async def test_invalid_payload_does_not_lock_the_track(
        self,
        client: AsyncTestClient[Litestar],
        checked: HoldWorld,
        db_engine: AsyncEngine,
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        release = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/lock-check",
        )
        assert release.status_code == 201, release.text
        statements: list[str] = []

        def record_statement(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            statements.append(statement)

        event.listen(db_engine.sync_engine, "before_cursor_execute", record_statement)
        try:
            invalid_create = await _create(client, user, track_id, destination="spotify")
            invalid_patch = await client.patch(
                f"/v1/studio/releases/{release.json()['id']}",
                headers=bearer(user.id),
                json={"note": "a\x00b"},
            )
        finally:
            event.remove(db_engine.sync_engine, "before_cursor_execute", record_statement)

        assert invalid_create.status_code == invalid_patch.status_code == 422
        assert all("FOR UPDATE" not in statement.upper() for statement in statements)

    async def test_blank_note_is_stored_as_null(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        response = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/blank-note",
            note="   ",
        )
        assert response.status_code == 201, response.text
        assert response.json()["note"] is None

    async def test_release_date_more_than_366_days_ahead_is_rejected(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        response = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/future",
            released_on=(datetime.now(UTC).date() + timedelta(days=367)).isoformat(),
        )
        assert response.status_code == 422
        assert response.json()["error"] == "release_invalid"

    async def test_duplicate_urls_and_patch_collisions(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        first = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/song",
        )
        assert first.status_code == 201, first.text
        duplicate = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/song",
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["error"] == "release_already_exists"
        other_destination = await _create(
            client,
            user,
            track_id,
            destination="bandcamp",
            url="https://example.com/song",
        )
        other_track = await committed_track(checked, user, title="Another track")
        other_track_same = await _create(
            client,
            user,
            other_track,
            destination="spotify",
            url="https://example.com/song",
        )
        assert other_destination.status_code == other_track_same.status_code == 201

        collide = await client.patch(
            f"/v1/studio/releases/{other_destination.json()['id']}",
            headers=bearer(user.id),
            json={"destination": "spotify"},
        )
        assert collide.status_code == 409
        assert collide.json()["error"] == "release_already_exists"

    async def test_patch_is_tri_state_and_validates_the_merged_release(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        created = await _create(
            client,
            user,
            track_id,
            destination="bandcamp",
            label="  Album page ",
            url="https://artist.bandcamp.com/album/name",
            note="Keep this",
        )
        assert created.status_code == 201, created.text
        release_id = created.json()["id"]
        invalid_switch = await client.patch(
            f"/v1/studio/releases/{release_id}",
            headers=bearer(user.id),
            json={"destination": "offline"},
        )
        assert invalid_switch.status_code == 422
        assert invalid_switch.json()["error"] == "release_invalid"
        assert invalid_switch.json()["detail"] == {"field": "url"}

        patched = await client.patch(
            f"/v1/studio/releases/{release_id}",
            headers=bearer(user.id),
            json={"destination": "offline", "url": None, "note": None},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["label"] == "Album page"
        assert patched.json()["url"] is None and patched.json()["note"] is None

        refused_external = await client.patch(
            f"/v1/studio/releases/{release_id}",
            headers=bearer(user.id),
            json={"external_id": "nope"},
        )
        assert refused_external.status_code == 400

    async def test_an_audio_version_cannot_be_deleted_until_unlinked(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        asset = await checked.audio(user)
        audio = await client.post(
            f"/v1/studio/tracks/{track_id}/audio",
            headers=bearer(user.id),
            json={"asset": f"upload:{asset.id}"},
        )
        assert audio.status_code == 201, audio.text
        created = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/song",
            audio_version_id=audio.json()["id"],
        )
        assert created.status_code == 201, created.text
        assert created.json()["audio"] == {
            "id": audio.json()["id"],
            "version_number": 1,
            "label": None,
        }

        blocked = await client.delete(
            f"/v1/studio/audio/{audio.json()['id']}", headers=bearer(user.id)
        )
        assert blocked.status_code == 409
        assert blocked.json()["error"] == "audio_version_is_released"
        cleared = await client.patch(
            f"/v1/studio/releases/{created.json()['id']}",
            headers=bearer(user.id),
            json={"audio_version_id": None},
        )
        assert cleared.status_code == 200, cleared.text
        deleted = await client.delete(
            f"/v1/studio/audio/{audio.json()['id']}", headers=bearer(user.id)
        )
        assert deleted.status_code == 204

    async def test_wrong_track_audio_is_rejected_without_existence_leak(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        other = await checked.user()
        track_id = await committed_track(checked, user)
        other_track = await committed_track(checked, user, title="Other track")
        foreign_track = await committed_track(checked, other, title="Foreign user's track")
        asset = await checked.audio(user)
        audio = await client.post(
            f"/v1/studio/tracks/{other_track}/audio",
            headers=bearer(user.id),
            json={"asset": f"upload:{asset.id}"},
        )
        assert audio.status_code == 201
        wrong = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/wrong",
            audio_version_id=audio.json()["id"],
        )
        assert wrong.status_code == 422
        assert wrong.json()["error"] == "audio_version_not_on_track"

        foreign_asset = await checked.audio(other)
        foreign_audio = await client.post(
            f"/v1/studio/tracks/{foreign_track}/audio",
            headers=bearer(other.id),
            json={"asset": f"upload:{foreign_asset.id}"},
        )
        assert foreign_audio.status_code == 201
        foreign = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/foreign-audio",
            audio_version_id=foreign_audio.json()["id"],
        )
        assert foreign.status_code == 422
        assert foreign.json()["error"] == "audio_version_not_on_track"

    async def test_foreign_track_and_release_are_not_found_and_track_delete_cascades(
        self,
        client: AsyncTestClient[Litestar],
        checked: HoldWorld,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        owner = await checked.user()
        other = await checked.user()
        other_product_user = await checked.user(product_id="synthara")
        owner_track = await committed_track(checked, owner)
        other_track = await committed_track(checked, other)
        other_product_track = await committed_track(
            checked, other_product_user, title="Different product track"
        )
        foreign_release = await _create(
            client,
            other,
            other_track,
            destination="spotify",
            url="https://example.com/foreign",
        )
        release_id = foreign_release.json()["id"]
        async with checked.factory() as session:
            other_product_release = await TrackReleaseService(session).create(
                other_product_track,
                other_product_user.id,
                other_product_user.product_id,
                TrackReleaseCreate(
                    destination=StudioReleaseDestination.SPOTIFY,
                    url="https://example.com/other-product",
                ),
            )
            await session.commit()
        assert (
            await client.get(f"/v1/studio/tracks/{other_track}/releases", headers=bearer(owner.id))
        ).json()["error"] == "not_found"
        foreign_track_create = await _create(
            client,
            owner,
            other_track,
            destination="spotify",
            url="https://example.com/foreign-track-create",
        )
        assert foreign_track_create.status_code == 404
        assert (
            await client.get(f"/v1/studio/releases/{release_id}", headers=bearer(owner.id))
        ).json()["error"] == "release_not_found"
        assert (
            await client.patch(
                f"/v1/studio/releases/{release_id}",
                headers=bearer(owner.id),
                json={"note": "stolen"},
            )
        ).json()["error"] == "release_not_found"
        assert (
            await client.delete(f"/v1/studio/releases/{release_id}", headers=bearer(owner.id))
        ).json()["error"] == "release_not_found"
        assert (
            await client.get(
                f"/v1/studio/tracks/{other_product_track}/releases",
                headers=bearer(owner.id),
            )
        ).json()["error"] == "not_found"
        assert (
            await client.get(
                f"/v1/studio/releases/{other_product_release.id}", headers=bearer(owner.id)
            )
        ).json()["error"] == "release_not_found"
        assert (
            await client.patch(
                f"/v1/studio/releases/{other_product_release.id}",
                headers=bearer(owner.id),
                json={"note": "stolen"},
            )
        ).json()["error"] == "release_not_found"
        assert (
            await client.delete(
                f"/v1/studio/releases/{other_product_release.id}", headers=bearer(owner.id)
            )
        ).json()["error"] == "release_not_found"

        asset = await checked.audio(owner)
        audio = await client.post(
            f"/v1/studio/tracks/{owner_track}/audio",
            headers=bearer(owner.id),
            json={"asset": f"upload:{asset.id}"},
        )
        released = await _create(
            client,
            owner,
            owner_track,
            destination="spotify",
            url="https://example.com/owned",
            audio_version_id=audio.json()["id"],
        )
        assert released.status_code == 201
        gone = await client.delete(f"/v1/studio/tracks/{owner_track}", headers=bearer(owner.id))
        assert gone.status_code == 204, gone.text
        async with factory() as session:
            assert (
                await session.execute(
                    select(StudioTrackRelease.id).where(StudioTrackRelease.track_id == owner_track)
                )
            ).scalar_one_or_none() is None

    async def test_owner_delete_cascades_releases_attached_to_audio(
        self,
        client: AsyncTestClient[Litestar],
        checked: HoldWorld,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        asset = await checked.audio(user)
        audio = await client.post(
            f"/v1/studio/tracks/{track_id}/audio",
            headers=bearer(user.id),
            json={"asset": f"upload:{asset.id}"},
        )
        assert audio.status_code == 201
        release = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/account-cascade",
            audio_version_id=audio.json()["id"],
        )
        assert release.status_code == 201

        async with factory() as session:
            await session.execute(delete(UserModel).where(UserModel.id == user.id))
            await session.commit()
            assert (
                await session.execute(
                    select(StudioTrackRelease.id).where(
                        StudioTrackRelease.id == UUID(release.json()["id"])
                    )
                )
            ).scalar_one_or_none() is None

    async def test_project_with_released_track_is_still_in_use(
        self,
        client: AsyncTestClient[Litestar],
        checked: HoldWorld,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        async with factory() as session:
            project_id = (
                await session.execute(
                    select(StudioTrack.library_project_id).where(StudioTrack.id == track_id)
                )
            ).scalar_one()
        asset = await checked.audio(user)
        audio = await client.post(
            f"/v1/studio/tracks/{track_id}/audio",
            headers=bearer(user.id),
            json={"asset": f"upload:{asset.id}"},
        )
        assert audio.status_code == 201, audio.text
        release = await _create(
            client,
            user,
            track_id,
            destination="spotify",
            url="https://example.com/project-in-use",
            audio_version_id=audio.json()["id"],
        )
        assert release.status_code == 201, release.text

        blocked = await client.delete(f"/v1/library/projects/{project_id}", headers=bearer(user.id))
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["error"] == "project_in_use"
        assert blocked.json()["detail"] == {"blockers": [{"code": "studio_tracks", "count": 1}]}
        async with factory() as session:
            assert (
                await session.execute(select(StudioTrack.id).where(StudioTrack.id == track_id))
            ).scalar_one_or_none() == track_id
            assert (
                await session.execute(
                    select(StudioTrackAudio.id).where(
                        StudioTrackAudio.id == UUID(audio.json()["id"])
                    )
                )
            ).scalar_one_or_none() == UUID(audio.json()["id"])
            assert (
                await session.execute(
                    select(StudioTrackRelease.audio_version_id).where(
                        StudioTrackRelease.id == UUID(release.json()["id"])
                    )
                )
            ).scalar_one_or_none() == UUID(audio.json()["id"])

        deleted_track = await client.delete(
            f"/v1/studio/tracks/{track_id}", headers=bearer(user.id)
        )
        assert deleted_track.status_code == 204, deleted_track.text
        deleted_project = await client.delete(
            f"/v1/library/projects/{project_id}", headers=bearer(user.id)
        )
        assert deleted_project.status_code == 204, deleted_project.text
        async with factory() as session:
            assert (
                await session.execute(
                    select(StudioTrackRelease.id).where(
                        StudioTrackRelease.id == UUID(release.json()["id"])
                    )
                )
            ).scalar_one_or_none() is None

    async def test_rest_order_is_date_then_created_at_then_id(
        self, client: AsyncTestClient[Litestar], checked: HoldWorld
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        created: list[str] = []
        for i, released_on in enumerate(
            [date(2025, 1, 1), date(2026, 1, 1), None, date(2025, 1, 1)]
        ):
            response = await _create(
                client,
                user,
                track_id,
                destination="spotify",
                url=f"https://example.com/{i}",
                released_on=None if released_on is None else released_on.isoformat(),
            )
            assert response.status_code == 201, response.text
            created.append(response.json()["id"])
        listed = await client.get(f"/v1/studio/tracks/{track_id}/releases", headers=bearer(user.id))
        items = listed.json()["items"]
        assert [item["released_on"] for item in items] == [
            "2026-01-01",
            "2025-01-01",
            "2025-01-01",
            None,
        ]
        assert {item["id"] for item in items} == set(created)

    async def test_rest_date_ties_use_created_at_then_id(
        self,
        client: AsyncTestClient[Litestar],
        checked: HoldWorld,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        user = await checked.user()
        track_id = await committed_track(checked, user)
        ids: list[UUID] = []
        for index, released_on in enumerate([date(2025, 1, 1)] * 4 + [None]):
            response = await _create(
                client,
                user,
                track_id,
                destination="spotify",
                url=f"https://example.com/tie-{index}",
                released_on=None if released_on is None else released_on.isoformat(),
            )
            assert response.status_code == 201, response.text
            ids.append(UUID(response.json()["id"]))

        base = datetime(2026, 1, 1, tzinfo=UTC)
        timestamps = [
            base + timedelta(days=3),
            base + timedelta(days=3),
            base,
            base + timedelta(days=1),
            base + timedelta(days=10),
        ]
        async with factory() as session:
            for release_id, created_at in zip(ids, timestamps, strict=True):
                await session.execute(
                    update(StudioTrackRelease)
                    .where(StudioTrackRelease.id == release_id)
                    .values(created_at=created_at)
                )
            await session.commit()

        listed = await client.get(f"/v1/studio/tracks/{track_id}/releases", headers=bearer(user.id))
        ordered = [UUID(item["id"]) for item in listed.json()["items"]]
        assert ordered == [*sorted(ids[:2], reverse=True), ids[3], ids[2], ids[4]]
