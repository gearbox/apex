"""Importing a Suno song into a studio track over HTTP (SL-4, SL-5, SL-6, SL-11.4).

Real: the import service, the studio services, the library upload with ffmpeg ingest, the download
fetcher and the database. Faked: Suno's API, its download host (behind the real fetcher) and R2.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import msgspec
import pytest
from litestar import Litestar
from litestar.di import Provide
from litestar.exceptions import HTTPException
from litestar.testing import AsyncTestClient
from PIL import Image
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - Litestar resolves it
from structlog.testing import capture_logs

from src.api.app import (
    external_provider_error_handler,
    global_exception_handler,
    http_exception_handler,
    studio_error_handler,
)
from src.api.dependencies.common import get_product_config, get_product_id
from src.api.middleware.product import ProductMiddleware
from src.api.routes.integrations_suno import SunoImportController, SunoIntegrationController
from src.api.schemas.integrations import SunoCoverImportRequest, SunoSongImportRequest
from src.api.schemas.pagination import decode_suno_cursor, encode_version_number_cursor
from src.api.schemas.studio import (
    ArtistCreate,
    ArtworkPut,
    LyricsVersionCreate,
    PlanVersionCreate,
    ProjectProfilePut,
    TrackAudioCreate,
    TrackAudioPatch,
)
from src.api.security.jwt import JWTConfig, JWTService
from src.api.services import suno_import as suno_import_module
from src.api.services.media_ingest import MediaIngestService
from src.api.services.suno_cover import SunoCoverImportService
from src.api.services.suno_import import SunoSongImportService
from src.api.services.suno_library import SunoLibraryService
from src.api.services.token_revocation import TokenRevocationService
from src.api.services.user_content import UserContentService
from src.core.enums import (
    ExternalLinkStatus,
    StudioDocumentKind,
    StudioDocumentOrigin,
    StudioReleaseKind,
    StudioSectionKind,
    StudioUsageKind,
)
from src.core.external_providers import ExternalProviderError
from src.db.models.external_account import ExternalAccountLink
from src.db.models.library import LibraryAssetHold, LibraryProject
from src.db.models.storage import UserImage
from src.db.models.studio import (
    StudioAudioTimeline,
    StudioDocumentVersion,
    StudioTrack,
    StudioTrackAudio,
    StudioUsage,
)
from src.db.repositories.studio import StudioUsageRepository
from src.integrations.suno.errors import (
    SunoDownloadNotAllowed,
    SunoImportLimit,
    SunoRateLimited,
    SunoUnauthorized,
    SunoUnavailable,
)
from src.integrations.suno.port import SongPage, SunoAlignment, SunoSongOptions, SunoWord
from src.studio.constraints import MAX_AUDIO_VERSIONS_PER_TRACK
from src.studio.documents import (
    LyricLine,
    LyricsDocument,
    LyricsSection,
    PlanDocument,
    PlanSection,
)
from src.studio.errors import StudioError
from src.studio.importers.suno_alignment import AlignmentMappingError
from src.studio.services.artist import ArtistService
from src.studio.services.artwork import ArtworkService
from src.studio.services.importer import SunoImportService
from src.studio.services.project import StudioProjectService
from src.studio.services.timeline import TimelineService
from src.studio.services.track import TrackService
from src.studio.services.track_audio import AudioSource, TrackAudioService
from src.studio.services.version import DocumentVersionService
from tests.artwork_support import assert_artwork_reconciled
from tests.audio_support import require_ffmpeg, run
from tests.legal_support import make_legal_registry
from tests.library_holds_support import RETENTION_DAYS, SECRET, bearer, make_holds
from tests.suno_support import (
    DOWNLOAD_HOST,
    DOWNLOAD_SIGNATURE,
    SONG_ID,
    SONG_LYRICS,
    FakeCdn,
    FakeR2,
    FakeSunoClient,
    FakeSunoOAuth,
    fixture_alignment,
    link,
    make_accounts,
    make_song,
)
from tests.track_audio_support import assert_audio_reconciled, attach_body, audio_service
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator
    from pathlib import Path

    from httpx import Response
    from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld

_PRODUCT = "synthara"
_HOST = "https://staging.synthara.app"
_OTHER_SONG = "11111111-2222-3333-4444-555555555555"


def _jpeg(width: int, height: int) -> bytes:
    stream = BytesIO()
    Image.new("RGB", (width, height), (90, 120, 160)).save(stream, format="JPEG")
    return stream.getvalue()


class _CoverFetcher:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.error: Exception | None = None
        self.on_fetch: Any = None
        self.calls: list[tuple[str, int]] = []

    async def fetch(self, url: str, *, max_bytes: int) -> bytes:
        self.calls.append((url, max_bytes))
        if self.on_fetch is not None:
            await self.on_fetch()
        if self.error is not None:
            raise self.error
        return self.data


@pytest.fixture(scope="module")
def mp3(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """Twenty seconds of audio: past the fixture alignment's last word (15.8 s)."""
    path: Path = tmp_path_factory.mktemp("suno") / "song.mp3"
    run(
        [
            require_ffmpeg(),
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=330:duration=20",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "64k",
            str(path),
        ]
    )
    return path.read_bytes()


@pytest.fixture(scope="module")
def wav(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """Twenty seconds of stereo 48 kHz PCM, matching the configured default format."""
    path: Path = tmp_path_factory.mktemp("suno-wav") / "song.wav"
    run(
        [
            require_ffmpeg(),
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=330:duration=20",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            str(path),
        ]
    )
    return path.read_bytes()


@pytest.fixture(scope="module")
def ingestor() -> MediaIngestService:
    return MediaIngestService(
        max_image_megapixels=10,
        max_input_bytes=20 * 1024 * 1024,
        max_audio_bytes=80 * 1024 * 1024,
    )


class _Harness:
    def __init__(
        self,
        world: HoldWorld,
        mp3: bytes,
        wav: bytes,
        ingestor: MediaIngestService,
        **settings: Any,
    ) -> None:
        self.sessions: async_sessionmaker[AsyncSession] = world.factory
        self.ingestor = ingestor
        self.suno = FakeSunoClient(songs={SONG_ID: make_song()})
        self.cdn = FakeCdn(mp3, audio_by_format={"mp3": mp3, "wav": wav})
        self.cover_fetcher = _CoverFetcher(_jpeg(1200, 1200))
        self.r2 = FakeR2()
        self.oauth = FakeSunoOAuth()
        self.accounts = make_accounts(world.factory, self.oauth)
        self.settings = hermetic_settings(**settings)
        self.fail_commit_after_upload = False
        self.request_sessions: list[AsyncSession] = []

    def service(self, session: AsyncSession) -> SunoSongImportService:
        """``get_suno_song_import_service`` over the fakes."""
        return SunoSongImportService(
            session,
            accounts=self.accounts,
            suno=self.suno,
            fetcher=self.cdn.fetcher(),
            uploads=UserContentService(
                self.r2.storage(), session, product_id=_PRODUCT, media_ingestor=self.ingestor
            ),
            importer=SunoImportService(session, versions=DocumentVersionService(session)),
            audio=TrackAudioService(session, make_holds(session)),
            timelines=TimelineService(session),
            settings=self.settings,
        )

    def cover_service(self, session: AsyncSession) -> SunoCoverImportService:
        uploads = UserContentService(
            self.r2.storage(), session, product_id=_PRODUCT, media_ingestor=self.ingestor
        )
        return SunoCoverImportService(
            session,
            accounts=self.accounts,
            suno=self.suno,
            fetcher=self.cover_fetcher,
            uploads=uploads,
            settings=self.settings,
        )

    def artwork_service(self, session: AsyncSession) -> ArtworkService:
        return ArtworkService(session, make_holds(session))

    def app(self) -> Litestar:
        async def provide_session() -> AsyncGenerator[AsyncSession]:
            # Mirrors ``get_db_session``: commits on success, rolls back on an exception.
            async with self.sessions() as session:
                self.request_sessions.append(session)
                if self.fail_commit_after_upload:
                    commit = session.commit

                    async def failing_commit() -> None:
                        if self.r2.uploads:
                            raise RuntimeError("the commit failed")
                        await commit()

                    session.commit = failing_commit  # type: ignore[method-assign]
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

        def provide_import(session: AsyncSession) -> SunoSongImportService:
            return self.service(session)

        def provide_library() -> SunoLibraryService:
            return SunoLibraryService(accounts=self.accounts, suno=self.suno)

        def provide_cover(session: AsyncSession) -> SunoCoverImportService:
            return self.cover_service(session)

        def provide_artwork(session: AsyncSession) -> ArtworkService:
            return self.artwork_service(session)

        app = Litestar(
            route_handlers=[SunoImportController, SunoIntegrationController],
            middleware=[ProductMiddleware],
            dependencies={
                "session": Provide(provide_session),
                "suno_song_import_service": Provide(provide_import, sync_to_thread=False),
                "suno_library_service": Provide(provide_library, sync_to_thread=False),
                "suno_cover_import_service": Provide(provide_cover, sync_to_thread=False),
                "studio_artwork_service": Provide(provide_artwork, sync_to_thread=False),
                "product_config": Provide(get_product_config, sync_to_thread=False),
                "product_id": Provide(get_product_id, sync_to_thread=False),
            },
            exception_handlers={
                HTTPException: http_exception_handler,
                ExternalProviderError: external_provider_error_handler,
                StudioError: studio_error_handler,
                Exception: global_exception_handler,
            },
        )
        app.state["jwt_service"] = JWTService(JWTConfig(secret_key=SECRET))
        app.state["token_revocation"] = TokenRevocationService(None, max_token_ttl_seconds=0)
        app.state["legal_registry"] = make_legal_registry()
        return app

    @asynccontextmanager
    async def client(self) -> AsyncIterator[AsyncTestClient[Litestar]]:
        async with AsyncTestClient(app=self.app(), base_url=_HOST) as client:
            yield client

    # -- the world ------------------------------------------------------------------------

    async def new_track(
        self, user: User, *, language: str | None = "en", title: str = "Harbour"
    ) -> UUID:
        """A committed studio project (its artist speaking ``language``) with one track."""
        async with self.sessions() as session:
            artist_id = None
            if language is not None:
                artist_id = (
                    await ArtistService(session).create(
                        user.id,
                        _PRODUCT,
                        ArtistCreate(name=f"A {uuid4().hex[:8]}", default_language=language),
                    )
                ).id
            project = LibraryProject(
                id=uuid4(), product_id=_PRODUCT, user_id=user.id, name=f"P {uuid4().hex[:8]}"
            )
            session.add(project)
            await session.flush()
            await StudioProjectService(session, make_holds(session)).upsert_profile(
                project.id,
                user.id,
                _PRODUCT,
                ProjectProfilePut(release_kind=StudioReleaseKind.ALBUM, artist_id=artist_id),
            )
            track = await TrackService(session, make_holds(session)).create(
                project.id, user.id, _PRODUCT, title
            )
            await session.commit()
            return track.id

    async def import_song(
        self,
        client: AsyncTestClient[Litestar],
        user: User,
        track_id: UUID,
        **body: Any,
    ) -> Response:
        return await client.post(
            f"/v1/studio/tracks/{track_id}/imports/suno-song",
            json={"song_id": SONG_ID, **body},
            headers=bearer(user.id, product=_PRODUCT),
        )

    async def import_cover(
        self, client: AsyncTestClient[Litestar], user: User, audio_id: UUID
    ) -> Response:
        return await client.post(
            f"/v1/studio/audio/{audio_id}/artwork/imports/suno",
            json=msgspec.to_builtins(SunoCoverImportRequest()),
            headers=bearer(user.id, product=_PRODUCT),
        )

    async def record_imports(self, user: User, count: int) -> None:
        """Use ``count`` imports of the user's hour."""
        async with self.sessions() as session, session.begin():
            usage = StudioUsageRepository(session)
            for _ in range(count):
                await usage.record(
                    user_id=user.id, product_id=_PRODUCT, kind=StudioUsageKind.SUNO_IMPORT
                )

    async def rows(self, user: User) -> dict[str, int]:
        """What the user's imports have written, by table."""
        tables = {
            "assets": UserImage,
            "audio": StudioTrackAudio,
            "versions": StudioDocumentVersion,
            "timelines": StudioAudioTimeline,
            "ledger": StudioUsage,
            "holds": LibraryAssetHold,
        }
        async with self.sessions() as session:
            return {
                name: (
                    await session.execute(
                        select(func.count()).select_from(model).where(model.user_id == user.id)
                    )
                ).scalar_one()
                for name, model in tables.items()
            }


_NOTHING = {"assets": 0, "audio": 0, "versions": 0, "timelines": 0, "ledger": 0, "holds": 0}


@pytest.fixture(autouse=True)
def _link_switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    require_ffmpeg()
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True, suno_link_active=True),
    )


@pytest.fixture
def harness(
    hold_world: HoldWorld, mp3: bytes, wav: bytes, ingestor: MediaIngestService
) -> _Harness:
    return _Harness(hold_world, mp3, wav, ingestor)


@pytest.fixture
async def user(hold_world: HoldWorld, harness: _Harness) -> AsyncGenerator[User]:
    """A connected user; after the test, every audio version still has exactly its hold."""
    user = await hold_world.user(product_id=_PRODUCT)
    await link(harness.accounts, user.id)
    yield user
    async with hold_world.factory() as session:
        await assert_audio_reconciled(session)


def _error(response: Response) -> str:
    return str(response.json()["error"])


async def _audio_version(
    harness: _Harness,
    hold_world: HoldWorld,
    user: User,
    track_id: UUID,
    *,
    suno: bool = True,
) -> UUID:
    asset = await hold_world.audio(user)
    async with harness.sessions() as session:
        audio = await audio_service(session).create(
            track_id,
            user.id,
            _PRODUCT,
            attach_body(asset),
            source=AudioSource.suno(SONG_ID) if suno else AudioSource.upload(),
        )
        await session.commit()
        return audio.id


async def _set_previous_artwork(
    harness: _Harness, hold_world: HoldWorld, user: User, track_id: UUID
) -> UUID:
    asset = await hold_world.upload(user, width=1000, height=1000)
    async with harness.sessions() as session:
        await ArtworkService(session, make_holds(session)).set_track(
            track_id,
            user.id,
            _PRODUCT,
            ArtworkPut(asset=f"upload:{asset.id}"),
        )
        await session.commit()
    return asset.id


# ---------------------------------------------------------------------------
# Suno cover imports
# ---------------------------------------------------------------------------


async def test_cover_import_stores_the_image_sets_artwork_and_keeps_logs_private(
    harness: _Harness, hold_world: HoldWorld, user: User
) -> None:
    track_id = await harness.new_track(user)
    audio_id = await _audio_version(harness, hold_world, user, track_id)
    harness.suno.set_clip(
        SONG_ID,
        title="private-cover-title-marker",
        image_url="https://private-cover-url-marker.invalid/image.jpg",
    )
    before = await harness.rows(user)

    with capture_logs() as logs:
        async with harness.client() as client:
            response = await harness.import_cover(client, user, audio_id)

    assert response.status_code == 200, response.text
    artwork = response.json()["artwork"]
    assert artwork["source"] == "track"
    assert artwork["asset"]["original"]["width"] == 1200
    assert artwork["asset"]["original"]["height"] == 1200
    assert await harness.rows(user) == {
        **before,
        "assets": before["assets"] + 3,
        "ledger": before["ledger"] + 1,
        "holds": before["holds"] + 1,
    }
    async with harness.sessions() as session:
        usage = (
            await session.execute(
                select(StudioUsage).where(
                    StudioUsage.user_id == user.id,
                    StudioUsage.kind == StudioUsageKind.SUNO_COVER_IMPORT.value,
                )
            )
        ).scalar_one()
        await assert_artwork_reconciled(session)
    assert usage.product_id == _PRODUCT
    assert harness.r2.deleted == []
    serialized_logs = json.dumps(logs)
    assert "private-cover-title-marker" not in serialized_logs
    assert "private-cover-url-marker" not in serialized_logs
    completed = next(log for log in logs if log.get("event") == "suno_cover_import.completed")
    assert (completed["track_id"], completed["audio_id"]) == (str(track_id), str(audio_id))
    assert (completed["width"], completed["height"]) == (1200, 1200)


@pytest.mark.parametrize("mode", ["unknown", "foreign", "not_suno", "limit"])
async def test_cover_import_refusals_happen_before_suno_or_download(
    harness: _Harness, hold_world: HoldWorld, user: User, mode: str
) -> None:
    track_id = await harness.new_track(user)
    if mode == "unknown":
        audio_id = uuid4()
        expected = (404, "audio_version_not_found")
    elif mode == "foreign":
        other = await hold_world.user(product_id=_PRODUCT)
        foreign_track = await harness.new_track(other)
        audio_id = await _audio_version(harness, hold_world, other, foreign_track)
        expected = (404, "audio_version_not_found")
    elif mode == "not_suno":
        audio_id = await _audio_version(harness, hold_world, user, track_id, suno=False)
        expected = (409, "audio_not_from_suno")
    else:
        audio_id = await _audio_version(harness, hold_world, user, track_id)
        await harness.record_imports(user, harness.settings.suno_imports_per_user_per_hour)
        expected = (429, "suno_import_limit")
    before = await harness.rows(user)

    async with harness.client() as client:
        response = await harness.import_cover(client, user, audio_id)

    assert (response.status_code, _error(response)) == expected
    assert harness.suno.calls == []
    assert harness.cover_fetcher.calls == []
    assert await harness.rows(user) == before
    assert harness.r2.uploads == []


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("no_image", (422, "suno_cover_unavailable")), ("fetch_error", (503, "suno_unavailable"))],
)
async def test_cover_import_suno_refusals_write_nothing(
    harness: _Harness,
    hold_world: HoldWorld,
    user: User,
    mode: str,
    expected: tuple[int, str],
) -> None:
    track_id = await harness.new_track(user)
    audio_id = await _audio_version(harness, hold_world, user, track_id)
    if mode == "no_image":
        harness.suno.set_clip(SONG_ID, image_url=None)
    else:
        harness.cover_fetcher.error = SunoUnavailable()
    before = await harness.rows(user)

    async with harness.client() as client:
        response = await harness.import_cover(client, user, audio_id)

    assert (response.status_code, _error(response)) == expected
    assert await harness.rows(user) == before
    assert len(harness.suno.called("get_song")) == 1
    assert len(harness.cover_fetcher.calls) == (0 if mode == "no_image" else 1)
    assert harness.r2.uploads == []
    assert harness.r2.deleted == []


@pytest.mark.parametrize(
    ("width", "height", "reason"),
    [(1000, 999, "not_square"), (700, 700, "too_small")],
    ids=["not_square", "too_small"],
)
async def test_a_refused_cover_stays_in_the_library_and_keeps_old_artwork(
    harness: _Harness,
    hold_world: HoldWorld,
    user: User,
    width: int,
    height: int,
    reason: str,
) -> None:
    track_id = await harness.new_track(user)
    audio_id = await _audio_version(harness, hold_world, user, track_id)
    old_asset_id = await _set_previous_artwork(harness, hold_world, user, track_id)
    async with harness.sessions() as session:
        old_hold_id = (await session.get_one(StudioTrack, track_id)).artwork_hold_id
        old_expiry = (await session.get_one(UserImage, old_asset_id)).expires_at
    harness.cover_fetcher.data = _jpeg(width, height)
    before = await harness.rows(user)

    with capture_logs() as logs:
        async with harness.client() as client:
            response = await harness.import_cover(client, user, audio_id)

    assert (response.status_code, _error(response)) == (422, "artwork_not_eligible")
    detail = response.json()["detail"]
    assert detail["reason"] == reason
    assert detail["asset"].startswith("upload:")
    uploaded_id = UUID(detail["asset"].removeprefix("upload:"))
    assert (detail["width"], detail["height"]) == (width, height)
    assert await harness.rows(user) == {
        **before,
        "assets": before["assets"] + 3,
        "ledger": before["ledger"] + 1,
    }
    async with harness.sessions() as session:
        track = await session.get_one(StudioTrack, track_id)
        old_asset = await session.get_one(UserImage, old_asset_id)
        uploaded = await session.get_one(UserImage, uploaded_id)
        assert track.artwork_hold_id == old_hold_id
        assert old_asset.expires_at == old_expiry
        assert uploaded.width == width and uploaded.height == height
        await assert_artwork_reconciled(session)
    assert (await harness.rows(user))["assets"] == before["assets"] + 3
    refused = next(log for log in logs if log.get("event") == "suno_cover_import.refused")
    assert (refused["track_id"], refused["audio_id"], refused["upload_id"]) == (
        str(track_id),
        str(audio_id),
        str(uploaded_id),
    )
    assert refused["reason"] == reason
    assert refused["width"] == width and refused["height"] == height
    assert harness.r2.deleted == []


async def test_first_cover_commit_failure_discards_the_object_and_rows(
    harness: _Harness, hold_world: HoldWorld, user: User
) -> None:
    track_id = await harness.new_track(user)
    audio_id = await _audio_version(harness, hold_world, user, track_id)
    before = await harness.rows(user)
    harness.fail_commit_after_upload = True

    async with harness.client() as client:
        response = await harness.import_cover(client, user, audio_id)

    assert response.status_code == 500
    assert await harness.rows(user) == before
    assert len(harness.r2.uploads) == 3
    assert harness.r2.deleted == harness.r2.uploads
    assert harness.r2.objects == {}


async def test_song_and_cover_imports_share_the_quota_and_cover_clicks_are_not_deduplicated(
    harness: _Harness, hold_world: HoldWorld, user: User
) -> None:
    harness.settings = harness.settings.model_copy(update={"suno_imports_per_user_per_hour": 2})
    track_id = await harness.new_track(user)
    audio_id = await _audio_version(harness, hold_world, user, track_id)
    await harness.record_imports(user, 1)  # an earlier Suno song import
    async with harness.client() as client:
        first = await harness.import_cover(client, user, audio_id)
        calls_before_retry = len(harness.suno.calls)
        fetched_before_retry = len(harness.cover_fetcher.calls)
        refused = await harness.import_cover(client, user, audio_id)
    assert first.status_code == 200
    assert (refused.status_code, _error(refused)) == (429, "suno_import_limit")
    assert len(harness.suno.calls) == calls_before_retry
    assert len(harness.cover_fetcher.calls) == fetched_before_retry == 1

    harness.settings = harness.settings.model_copy(update={"suno_imports_per_user_per_hour": 30})
    async with harness.client() as client:
        second = await harness.import_cover(client, user, audio_id)
    assert second.status_code == 200, second.text
    first_upload = first.json()["artwork"]["asset"]["asset_ref"]
    second_upload = second.json()["artwork"]["asset"]["asset_ref"]
    assert first_upload != second_upload
    assert len(harness.r2.uploads) == 6
    async with harness.sessions() as session:
        cover_rows = (
            (
                await session.execute(
                    select(StudioUsage).where(
                        StudioUsage.user_id == user.id,
                        StudioUsage.kind == StudioUsageKind.SUNO_COVER_IMPORT.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(cover_rows) == 2
        await assert_artwork_reconciled(session)


async def test_concurrent_cover_imports_recheck_the_shared_quota_under_the_lock(
    harness: _Harness, hold_world: HoldWorld, user: User
) -> None:
    harness.settings = harness.settings.model_copy(update={"suno_imports_per_user_per_hour": 2})
    track_id = await harness.new_track(user)
    audio_id = await _audio_version(harness, hold_world, user, track_id)
    await harness.record_imports(user, 1)
    arrived = 0
    gate = asyncio.Event()

    async def wait_for_both_fetches() -> None:
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            gate.set()
        await asyncio.wait_for(gate.wait(), 15)

    harness.cover_fetcher.on_fetch = wait_for_both_fetches

    async def import_one() -> bool:
        async with harness.sessions() as session:
            try:
                async with harness.cover_service(session).importing(audio_id, user.id, _PRODUCT):
                    await session.commit()
            except SunoImportLimit:
                return False
            else:
                return True

    outcomes = await asyncio.wait_for(
        asyncio.gather(import_one(), import_one(), return_exceptions=True), 60
    )
    assert sorted(outcomes, key=repr) == [False, True]
    assert arrived == 2
    async with harness.sessions() as session:
        count = await session.scalar(
            select(func.count()).where(
                StudioUsage.user_id == user.id,
                StudioUsage.kind == StudioUsageKind.SUNO_COVER_IMPORT.value,
            )
        )
        assert count == 1
    assert len(harness.r2.uploads) == 3
    assert len(harness.r2.objects) == 3


async def test_replacing_track_artwork_releases_the_old_hold_and_rearms_expiry(
    harness: _Harness, hold_world: HoldWorld, user: User
) -> None:
    track_id = await harness.new_track(user)
    audio_id = await _audio_version(harness, hold_world, user, track_id)
    old_asset_id = await _set_previous_artwork(harness, hold_world, user, track_id)
    async with harness.sessions() as session:
        track_before = await session.get_one(StudioTrack, track_id)
        old_hold_id = track_before.artwork_hold_id
    async with harness.client() as client:
        response = await harness.import_cover(client, user, audio_id)
    assert response.status_code == 200, response.text

    async with harness.sessions() as session:
        track_after = await session.get_one(StudioTrack, track_id)
        old_asset = await session.get_one(UserImage, old_asset_id)
        holds = (
            (
                await session.execute(
                    select(LibraryAssetHold).where(LibraryAssetHold.id == old_hold_id)
                )
            )
            .scalars()
            .all()
        )
        assert track_after.artwork_hold_id != old_hold_id
        assert holds == []
        assert old_asset.expires_at >= datetime.now(UTC) + timedelta(days=RETENTION_DAYS - 1)
        await assert_artwork_reconciled(session)


async def test_cover_route_guards_link_before_authentication(
    harness: _Harness,
    hold_world: HoldWorld,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    track_id = await harness.new_track(user)
    audio_id = await _audio_version(harness, hold_world, user, track_id)
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True, suno_link_active=False),
    )
    async with harness.client() as client:
        off = await client.post(f"/v1/studio/audio/{audio_id}/artwork/imports/suno", json={})
    assert off.status_code == 404

    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True, suno_link_active=True),
    )
    async with harness.client() as client:
        unauthenticated = await client.post(
            f"/v1/studio/audio/{audio_id}/artwork/imports/suno", json={}
        )
    assert unauthenticated.status_code == 401


# ---------------------------------------------------------------------------
# the full import
# ---------------------------------------------------------------------------


async def test_a_full_import_writes_the_audio_documents_timeline_and_one_ledger_row(
    harness: _Harness, user: User
) -> None:
    track_id = await harness.new_track(user)

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id)

    assert response.status_code == 201, response.text
    body = response.json()
    assert await harness.rows(user) == {
        "assets": 1,
        "audio": 1,
        "versions": 2,
        "timelines": 1,
        "ledger": 1,
        "holds": 1,
    }
    async with harness.sessions() as session:
        track = await session.get_one(StudioTrack, track_id)
        audio = (
            await session.execute(
                select(StudioTrackAudio).where(StudioTrackAudio.track_id == track_id)
            )
        ).scalar_one()
        versions = {
            row.kind: row
            for row in (
                await session.execute(
                    select(StudioDocumentVersion).where(StudioDocumentVersion.track_id == track_id)
                )
            ).scalars()
        }
        timeline = (
            await session.execute(
                select(StudioAudioTimeline).where(StudioAudioTimeline.track_id == track_id)
            )
        ).scalar_one()
        ledger = (
            await session.execute(select(StudioUsage).where(StudioUsage.user_id == user.id))
        ).scalar_one()
    assert (audio.origin, audio.external_provider, audio.external_ref) == ("suno", "suno", SONG_ID)
    assert {row.origin for row in versions.values()} == {StudioDocumentOrigin.IMPORT.value}
    plan = versions[StudioDocumentKind.PLAN.value]
    lyrics = versions[StudioDocumentKind.LYRICS.value]
    assert (track.current_plan_version_id, track.current_lyrics_version_id) == (plan.id, lyrics.id)
    assert (audio.plan_version_id, audio.lyrics_version_id) == (plan.id, lyrics.id)
    assert (timeline.origin, timeline.audio_version_id) == ("aligner", audio.id)
    assert audio.current_timeline_id is None  # the user reviews it first
    assert track.current_audio_version_id is None
    assert ledger.kind == StudioUsageKind.SUNO_IMPORT.value
    assert plan.content["title"] == "Harbour Lights"
    assert plan.content["tempo_bpm"] == 80

    assert body["audio"]["origin"] == "suno"
    assert body["audio"]["external"] == {"provider": "suno", "ref": SONG_ID}
    assert body["audio"]["timeline_count"] == 1
    assert body["audio"]["current_timeline_id"] is None
    assert body["audio"]["plan_version_id"] == str(plan.id)
    assert body["documents"]["dry_run"] is False
    assert body["documents"]["plan_version"]["id"] == str(plan.id)
    assert body["documents"]["lyrics_version"]["id"] == str(lyrics.id)
    assert body["timing_status"] == "complete"
    assert body["timing_counts"] == {"lines_timed": 5, "lines_untimed": 0, "words_dropped": 0}
    assert body["timeline"]["origin"] == "aligner"
    assert body["timeline"]["is_current"] is False
    assert "content" not in body["timeline"]
    assert body["reused_asset"] is False

    assert [name for name, _ in harness.suno.calls] == [
        "get_song",
        "get_lyrics_alignment",
        "request_download",
    ]
    assert harness.suno.called("request_download")[0] == {
        "token": "access-1",
        "song_id": SONG_ID,
        "fmt": "wav",
        "confirm": False,
    }
    (download,) = harness.cdn.requests
    assert "authorization" not in download.headers
    assert len(harness.r2.objects) == 1


async def test_a_long_song_asks_for_mp3_before_credit_confirmation(
    harness: _Harness, user: User
) -> None:
    harness.suno.songs[SONG_ID] = make_song(duration_s=600.0)
    harness.suno.needs_credit = True
    harness.suno.download_credits_remaining = 16
    track_id = await harness.new_track(user)

    with capture_logs() as logs:
        async with harness.client() as client:
            asked = await harness.import_song(
                client, user, track_id, documents="none", timing=False
            )
            confirmed = await harness.import_song(
                client,
                user,
                track_id,
                documents="none",
                timing=False,
                confirm_download_credit=True,
            )

    assert (asked.status_code, _error(asked)) == (409, "suno_download_requires_credit")
    assert confirmed.status_code == 201, confirmed.text
    calls = harness.suno.called("request_download")
    assert [call["fmt"] for call in calls] == ["mp3", "mp3"]
    assert [call["confirm"] for call in calls] == [False, True]
    fallback = next(log for log in logs if log.get("event") == "suno.download.format_fallback")
    assert (fallback["song_id"], fallback["duration_seconds"], fallback["max_mb"]) == (
        SONG_ID,
        600,
        80,
    )


async def test_import_documents_store_options_but_current_and_none_do_not(
    harness: _Harness, user: User
) -> None:
    harness.suno.songs[SONG_ID] = make_song(
        options=SunoSongOptions(
            model="v6-wild",
            weirdness=0.63,
            style_influence=0.86,
            variety=1,
            max_mode=True,
        )
    )
    imported_track = await harness.new_track(user)
    async with harness.client() as client:
        imported = await harness.import_song(client, user, imported_track, timing=False)

    assert imported.status_code == 201, imported.text
    plan = imported.json()["documents"]["plan"]
    assert plan["suno"] == {
        "model": "v6-wild",
        "vocal_gender": None,
        "controls": {"weirdness": 0.63, "style_influence": 0.86, "variety": 1},
    }
    assert "max_mode" not in plan["suno"]

    for mode in ("current", "none"):
        track_id = await harness.new_track(user)
        async with harness.client() as client:
            response = await harness.import_song(
                client, user, track_id, documents=mode, timing=False
            )
        assert response.status_code == 201, response.text
        assert response.json()["documents"] is None
        async with harness.sessions() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(StudioDocumentVersion)
                .where(StudioDocumentVersion.track_id == track_id)
            )
        assert count == 0


async def test_the_audio_reads_name_the_song_it_came_from(harness: _Harness, user: User) -> None:
    track_id = await harness.new_track(user)
    async with harness.client() as client:
        audio_id = UUID((await harness.import_song(client, user, track_id)).json()["audio"]["id"])

    async with harness.sessions() as session:
        await DocumentVersionService(session).set_current(
            track_id,
            user.id,
            _PRODUCT,
            plan_version_id=msgspec.UNSET,
            lyrics_version_id=msgspec.UNSET,
            audio_version_id=audio_id,
        )
        detail = await TrackService(session, make_holds(session)).get_detail(
            track_id, user.id, _PRODUCT
        )
        listed = await TrackAudioService(session, make_holds(session)).list_page(
            track_id, user.id, _PRODUCT, limit=10, cursor=None
        )

    assert detail.current_audio is not None
    for item in (detail.current_audio, listed.items[0]):
        assert item.external is not None
        assert (item.origin.value, item.external.ref) == ("suno", SONG_ID)


async def test_no_transaction_is_open_while_suno_is_called(harness: _Harness, user: User) -> None:
    """The pooled connection is not held behind a slow Suno or a large download."""
    track_id = await harness.new_track(user)
    open_during: list[tuple[str, bool]] = []

    async def observe(name: str) -> None:
        open_during.append((name, harness.request_sessions[-1].in_transaction()))

    harness.suno.on_call = observe
    harness.cdn.on_request = lambda: observe("fetch")

    async with harness.client() as client:
        assert (await harness.import_song(client, user, track_id)).status_code == 201

    assert open_during == [
        ("get_song", False),
        ("get_lyrics_alignment", False),
        ("request_download", False),
        ("fetch", False),
    ]


# ---------------------------------------------------------------------------
# replay and reuse
# ---------------------------------------------------------------------------


async def test_a_replay_answers_200_with_no_suno_call_and_no_write(
    harness: _Harness, user: User
) -> None:
    track_id = await harness.new_track(user)
    async with harness.client() as client:
        first = await harness.import_song(client, user, track_id)
        written = await harness.rows(user)
        harness.suno.calls.clear()
        again = await harness.import_song(client, user, track_id)

    assert again.status_code == 200
    body = again.json()
    assert body["audio"]["id"] == first.json()["audio"]["id"]
    assert (body["timing_status"], body["documents"], body["timeline"], body["reused_asset"]) == (
        "skipped",
        None,
        None,
        False,
    )
    assert harness.suno.calls == []
    assert await harness.rows(user) == written
    assert len(harness.r2.uploads) == 1


async def test_the_same_song_on_another_track_reuses_the_file_without_a_download(
    harness: _Harness, user: User
) -> None:
    first_track = await harness.new_track(user)
    second_track = await harness.new_track(user, title="Second")
    async with harness.client() as client:
        assert (await harness.import_song(client, user, first_track)).status_code == 201
        harness.suno.calls.clear()
        response = await harness.import_song(client, user, second_track)

    assert response.status_code == 201, response.text
    assert response.json()["reused_asset"] is True
    assert harness.suno.called("request_download") == []
    assert len(harness.cdn.requests) == 1
    assert len(harness.r2.uploads) == 1
    rows = await harness.rows(user)
    assert (rows["assets"], rows["audio"], rows["holds"], rows["ledger"]) == (1, 2, 2, 2)


async def test_another_users_import_of_the_same_song_is_never_reused(
    harness: _Harness, hold_world: HoldWorld, user: User
) -> None:
    other = await hold_world.user(product_id=_PRODUCT)
    await link(harness.accounts, other.id)
    async with harness.client() as client:
        await harness.import_song(client, user, await harness.new_track(user))
        response = await harness.import_song(client, other, await harness.new_track(other))

    assert response.json()["reused_asset"] is False
    assert len(harness.r2.uploads) == 2


async def test_a_replay_at_the_hourly_limit_is_still_answered(
    harness: _Harness, user: User
) -> None:
    """A retry after a lost response, when that import used the last one of the hour."""
    assert harness.settings.suno_imports_per_user_per_hour == 30
    await harness.record_imports(user, 29)
    track_id = await harness.new_track(user)

    async with harness.client() as client:
        thirtieth = await harness.import_song(client, user, track_id)
        written = await harness.rows(user)
        harness.suno.calls.clear()
        again = await harness.import_song(client, user, track_id)

    assert thirtieth.status_code == 201, thirtieth.text
    assert again.status_code == 200, again.text
    assert again.json()["audio"]["id"] == thirtieth.json()["audio"]["id"]
    assert harness.suno.calls == []
    assert await harness.rows(user) == written
    assert written["ledger"] == 30


async def test_a_track_at_the_audio_cap_still_replays_its_song(
    harness: _Harness, hold_world: HoldWorld, user: User
) -> None:
    track_id = await harness.new_track(user)
    harness.suno.songs[_OTHER_SONG] = make_song(_OTHER_SONG)

    async with harness.client() as client:
        first = await harness.import_song(client, user, track_id)
        for _ in range(MAX_AUDIO_VERSIONS_PER_TRACK - 1):
            asset = await hold_world.audio(user)
            async with harness.sessions() as session:
                await audio_service(session).create(
                    track_id, user.id, _PRODUCT, attach_body(asset), source=AudioSource.upload()
                )
                await session.commit()
        written = await harness.rows(user)
        harness.suno.calls.clear()
        again = await harness.import_song(client, user, track_id)
        refused = await harness.import_song(client, user, track_id, song_id=_OTHER_SONG)

    assert written["audio"] == MAX_AUDIO_VERSIONS_PER_TRACK
    assert again.status_code == 200, again.text
    assert again.json()["audio"]["id"] == first.json()["audio"]["id"]
    # The control: the track is full for a new song.
    assert (refused.status_code, _error(refused)) == (409, "audio_version_limit_reached")
    assert harness.suno.calls == []
    assert await harness.rows(user) == written


@pytest.mark.parametrize("earlier_imports", [0, 29], ids=["first-of-the-hour", "at-the-limit"])
async def test_two_concurrent_imports_of_one_song_make_one_audio_version(
    harness: _Harness, user: User, earlier_imports: int
) -> None:
    """A double submit: both pass the early check and download; only one writes. The other is
    answered with a replay, even when the winner used the last import of the hour."""
    await harness.record_imports(user, earlier_imports)
    track_id = await harness.new_track(user)
    arrived: list[str] = []
    gate = asyncio.Event()

    async def hold_until_both_download() -> None:
        arrived.append("fetch")
        if len(arrived) == 2:
            gate.set()
        await asyncio.wait_for(gate.wait(), 15)

    harness.cdn.on_request = hold_until_both_download

    async def one_request() -> bool:
        async with harness.sessions() as session:
            async with harness.service(session).importing(
                track_id, user.id, _PRODUCT, SunoSongImportRequest(song_id=SONG_ID)
            ) as result:
                await session.commit()
            return result.created

    outcomes = await asyncio.wait_for(
        asyncio.gather(one_request(), one_request(), return_exceptions=True), 60
    )

    assert sorted(outcomes, key=repr) == [False, True]
    rows = await harness.rows(user)
    assert (rows["audio"], rows["assets"], rows["timelines"]) == (1, 1, 1)
    assert rows["ledger"] == earlier_imports + 1
    assert len(harness.r2.uploads) == 2
    assert len(harness.r2.objects) == 1  # the loser's upload was discarded


# ---------------------------------------------------------------------------
# one transaction: a failure after the upload leaves nothing
# ---------------------------------------------------------------------------


async def test_a_failure_after_the_upload_leaves_no_rows_and_no_object(
    harness: _Harness, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    track_id = await harness.new_track(user)

    async def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the last write failed")

    monkeypatch.setattr(TimelineService, "create", explode)

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id)

    assert response.status_code == 500
    assert await harness.rows(user) == _NOTHING
    assert harness.r2.objects == {}
    assert harness.r2.deleted == harness.r2.uploads
    async with harness.sessions() as session:
        track = await session.get_one(StudioTrack, track_id)
    assert (track.current_plan_version_id, track.next_audio_version_number) == (None, 1)


async def test_a_failed_commit_deletes_the_uploaded_object(harness: _Harness, user: User) -> None:
    track_id = await harness.new_track(user)
    harness.fail_commit_after_upload = True

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id)

    assert response.status_code == 500
    assert await harness.rows(user) == _NOTHING
    assert harness.r2.objects == {}
    assert len(harness.r2.deleted) == 1


async def test_a_limit_reached_while_downloading_discards_the_upload(
    harness: _Harness, user: User
) -> None:
    """The early check passes; the authoritative one, under the lock, does not."""
    track_id = await harness.new_track(user)

    async def fill_the_ledger() -> None:
        async with harness.sessions() as session, session.begin():
            usage = StudioUsageRepository(session)
            for _ in range(30):
                await usage.record(
                    user_id=user.id, product_id=_PRODUCT, kind=StudioUsageKind.SUNO_IMPORT
                )

    harness.cdn.on_request = fill_the_ledger

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id)

    assert (response.status_code, _error(response)) == (429, "suno_import_limit")
    assert response.headers["retry-after"] == "3600"
    assert await harness.rows(user) == {**_NOTHING, "ledger": 30}
    assert harness.r2.objects == {}


async def test_thirty_imports_an_hour_and_deleting_audio_does_not_reset_the_count(
    harness: _Harness, user: User
) -> None:
    assert harness.settings.suno_imports_per_user_per_hour == 30
    async with harness.sessions() as session, session.begin():
        usage = StudioUsageRepository(session)
        for _ in range(29):
            await usage.record(
                user_id=user.id, product_id=_PRODUCT, kind=StudioUsageKind.SUNO_IMPORT
            )
    harness.suno.songs[_OTHER_SONG] = make_song(_OTHER_SONG)
    track_id = await harness.new_track(user)

    async with harness.client() as client:
        thirtieth = await harness.import_song(client, user, track_id)
        async with harness.sessions() as session:
            await TrackAudioService(session, make_holds(session)).delete(
                UUID(thirtieth.json()["audio"]["id"]), user.id, _PRODUCT
            )
            await session.commit()
        harness.suno.calls.clear()
        refused = await harness.import_song(client, user, track_id, song_id=_OTHER_SONG)

    assert thirtieth.status_code == 201
    assert (refused.status_code, _error(refused)) == (429, "suno_import_limit")
    assert harness.suno.calls == []  # refused before any call to Suno
    assert (await harness.rows(user))["ledger"] == 30


async def test_rows_older_than_an_hour_no_longer_count(harness: _Harness, user: User) -> None:
    async with harness.sessions() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO studio_usage (id, user_id, product_id, kind, created_at) "
                "SELECT gen_random_uuid(), :u, 'synthara', 'suno_import', "
                "now() - interval '61 minutes' FROM generate_series(1, 30)"
            ),
            {"u": user.id},
        )

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert response.status_code == 201
    assert (await harness.rows(user))["ledger"] == 1  # the stale rows were purged


# ---------------------------------------------------------------------------
# the download's answers
# ---------------------------------------------------------------------------


async def test_a_credit_is_spent_only_after_the_user_confirms(
    harness: _Harness, user: User
) -> None:
    harness.suno.needs_credit = True
    track_id = await harness.new_track(user)

    async with harness.client() as client:
        asked = await harness.import_song(client, user, track_id)
        assert await harness.rows(user) == _NOTHING
        assert harness.cdn.requests == []
        confirmed = await harness.import_song(client, user, track_id, confirm_download_credit=True)

    assert (asked.status_code, _error(asked)) == (409, "suno_download_requires_credit")
    assert asked.json()["detail"] == {"confirm_field": "confirm_download_credit"}
    assert confirmed.status_code == 201
    assert [call["confirm"] for call in harness.suno.called("request_download")] == [False, True]


async def test_a_file_still_being_prepared_is_a_409_to_send_again(
    harness: _Harness, user: User
) -> None:
    harness.suno.download_status = "processing"
    track_id = await harness.new_track(user)

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id)

    assert (response.status_code, _error(response)) == (409, "suno_processing")
    assert response.headers["retry-after"] == "10"
    assert await harness.rows(user) == _NOTHING
    assert harness.cdn.requests == []


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (SunoDownloadNotAllowed(), 403, "suno_download_not_allowed"),
        (SunoRateLimited(retry_after=42), 429, "suno_rate_limited"),
        (SunoUnavailable(), 503, "suno_unavailable"),
    ],
)
async def test_a_refused_download_writes_nothing(
    harness: _Harness, user: User, failure: Exception, status: int, code: str
) -> None:
    harness.suno.errors["request_download"] = failure

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert (response.status_code, _error(response)) == (status, code)
    assert await harness.rows(user) == _NOTHING


# ---------------------------------------------------------------------------
# refusals before anything is downloaded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lyrics", [None, "", "  \n "], ids=["none", "empty", "blank"])
async def test_a_song_without_lyrics_is_refused_before_any_download(
    harness: _Harness, user: User, lyrics: str | None
) -> None:
    harness.suno.songs[SONG_ID] = make_song(lyrics=lyrics, style=None)

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert (response.status_code, _error(response)) == (422, "suno_song_has_no_lyrics")
    assert harness.suno.called("request_download") == []
    assert await harness.rows(user) == _NOTHING


async def test_a_song_without_lyrics_imports_as_audio_only(harness: _Harness, user: User) -> None:
    harness.suno.songs[SONG_ID] = make_song(lyrics=None, style=None)
    harness.suno.alignment = SunoAlignment(status="unavailable", words=())

    async with harness.client() as client:
        response = await harness.import_song(
            client, user, await harness.new_track(user), documents="none"
        )

    body = response.json()
    assert response.status_code == 201, response.text
    assert (body["timing_status"], body["documents"], body["timeline"]) == ("skipped", None, None)
    assert (body["audio"]["plan_version_id"], body["audio"]["lyrics_version_id"]) == (None, None)
    assert harness.suno.called("get_lyrics_alignment") == []
    assert await harness.rows(user) == {
        **_NOTHING,
        "assets": 1,
        "audio": 1,
        "holds": 1,
        "ledger": 1,
    }


@pytest.mark.parametrize(
    ("song", "path", "code"),
    [
        (make_song(lyrics="[Verse]\n" + "la " * 8000), "lyrics", "too_long_after_normalization"),
        (make_song(style="x" * 1001), "style", "too_long_after_normalization"),
        (make_song(negative_style="y" * 1001), "exclude", "too_long_after_normalization"),
        (make_song(lyrics="[Verse]\nhull\x00"), "lyrics", "invalid_character"),
    ],
    ids=["long-lyrics", "long-style", "long-exclude", "nul"],
)
async def test_text_the_importer_cannot_take_is_refused_before_any_download(
    harness: _Harness, user: User, song: Any, path: str, code: str
) -> None:
    harness.suno.songs[SONG_ID] = song

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert (response.status_code, _error(response)) == (422, "import_invalid")
    assert {"path": path, "code": code} in response.json()["detail"]["issues"]
    assert harness.suno.called("request_download") == []
    assert await harness.rows(user) == _NOTHING


async def test_a_track_with_no_lyrics_language_cannot_take_the_documents(
    harness: _Harness, user: User
) -> None:
    """Suno's REST API carries no language: it comes from the current lyrics or the artist."""
    async with harness.client() as client:
        response = await harness.import_song(
            client, user, await harness.new_track(user, language=None)
        )

    assert (response.status_code, _error(response)) == (422, "import_invalid")
    assert response.json()["detail"]["issues"] == [
        {"path": "language", "code": "language_required"}
    ]
    assert harness.suno.called("request_download") == []


async def test_a_title_over_the_track_limit_is_left_out(harness: _Harness, user: User) -> None:
    harness.suno.songs[SONG_ID] = make_song(title="T" * 201)

    async with harness.client() as client:
        response = await harness.import_song(
            client, user, await harness.new_track(user, title="Kept")
        )

    assert response.status_code == 201, response.text
    assert response.json()["documents"]["plan"]["title"] == "Kept"


async def test_the_avoided_styles_become_the_plans_avoid_list(
    harness: _Harness, user: User
) -> None:
    harness.suno.songs[SONG_ID] = make_song(negative_style="autotune, trap hats")

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert response.json()["documents"]["plan"]["global_style"]["avoid"] == [
        "autotune",
        "trap hats",
    ]


@pytest.mark.parametrize("status", ["streaming", "queued", "error"])
async def test_a_song_that_is_not_complete_is_not_ready(
    harness: _Harness, user: User, status: str
) -> None:
    harness.suno.songs[SONG_ID] = make_song(status=status, duration_s=None)

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert (response.status_code, _error(response)) == (409, "suno_song_not_ready")
    assert [name for name, _ in harness.suno.calls] == ["get_song"]


async def test_a_song_the_user_cannot_see_is_not_found(harness: _Harness, user: User) -> None:
    async with harness.client() as client:
        response = await harness.import_song(
            client, user, await harness.new_track(user), song_id=_OTHER_SONG
        )

    assert (response.status_code, _error(response)) == (404, "suno_song_not_found")


@pytest.mark.parametrize("whose", ["nobody", "someone-else"])
async def test_a_track_that_is_not_the_callers_is_404_before_any_suno_call(
    harness: _Harness, hold_world: HoldWorld, user: User, whose: str
) -> None:
    track_id = uuid4()
    if whose == "someone-else":
        track_id = await harness.new_track(await hold_world.user(product_id=_PRODUCT))

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id)

    assert (response.status_code, _error(response)) == (404, "not_found")
    assert harness.suno.calls == []


async def test_a_full_track_is_refused_before_any_suno_call(
    harness: _Harness, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    track_id = await harness.new_track(user)
    monkeypatch.setattr(suno_import_module, "MAX_AUDIO_VERSIONS_PER_TRACK", 0)

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id)

    assert (response.status_code, _error(response)) == (409, "audio_version_limit_reached")
    assert harness.suno.calls == []


async def test_without_a_connection_the_import_is_refused(
    harness: _Harness, hold_world: HoldWorld
) -> None:
    unconnected = await hold_world.user(product_id=_PRODUCT)

    async with harness.client() as client:
        response = await harness.import_song(
            client, unconnected, await harness.new_track(unconnected)
        )

    assert (response.status_code, _error(response)) == (409, "suno_not_connected")
    assert harness.suno.calls == []


async def test_a_token_suno_refuses_twice_asks_to_reconnect(harness: _Harness, user: User) -> None:
    harness.suno.errors["get_song"] = SunoUnauthorized()

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert (response.status_code, _error(response)) == (409, "suno_reauth_required")
    assert [call["token"] for call in harness.suno.called("get_song")] == [
        "access-1",
        "access-2",
    ]


async def test_a_link_that_needs_reconnecting_is_refused(harness: _Harness, user: User) -> None:
    async with harness.sessions() as session, session.begin():
        await session.execute(
            ExternalAccountLink.__table__.update()  # type: ignore[attr-defined]
            .where(ExternalAccountLink.user_id == user.id)
            .values(status=ExternalLinkStatus.REAUTH_REQUIRED.value)
        )

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert (response.status_code, _error(response)) == (409, "suno_reauth_required")


@pytest.mark.parametrize(
    "body",
    [
        {"song_id": ""},
        {"song_id": "a" * 65},
        {"song_id": "../account"},
        {"song_id": "abc\n"},
        {"song_id": SONG_ID, "documents": "replace"},
        {"song_id": SONG_ID, "language": "en"},
    ],
    ids=["empty", "long", "path", "newline", "documents", "unknown-field"],
)
async def test_a_malformed_request_is_refused_before_anything(
    harness: _Harness, user: User, body: dict[str, str]
) -> None:
    track_id = await harness.new_track(user)

    async with harness.client() as client:
        response = await client.post(
            f"/v1/studio/tracks/{track_id}/imports/suno-song",
            json=body,
            headers=bearer(user.id, product=_PRODUCT),
        )

    assert response.status_code == 400
    assert harness.suno.calls == []


# ---------------------------------------------------------------------------
# the other documents modes, and timing
# ---------------------------------------------------------------------------


def _lyrics_sung(verse: UUID, chorus: UUID, text: str) -> LyricsDocument:
    """``text`` (a verse block and a chorus block, each under its header) as lyrics of those two
    sections."""
    verse_lines, chorus_lines = (part.splitlines()[1:] for part in text.split("\n\n"))
    return LyricsDocument(
        language="en",
        sections=tuple(
            LyricsSection(section_id=section, lines=tuple(LyricLine(text=line) for line in lines))
            for section, lines in ((verse, verse_lines), (chorus, chorus_lines))
        ),
    )


async def _current_documents(
    harness: _Harness, user: User, track_id: UUID, *, with_lyrics: bool, sung: str = SONG_LYRICS
) -> tuple[UUID, UUID | None]:
    """Give the track its own current plan (and lyrics), by default saying what the song sings."""
    verse, chorus = uuid4(), uuid4()
    plan = PlanDocument(
        title="Mine",
        sections=(
            PlanSection(id=verse, kind=StudioSectionKind.VERSE),
            PlanSection(id=chorus, kind=StudioSectionKind.CHORUS),
        ),
    )
    async with harness.sessions() as session:
        versions = DocumentVersionService(session)
        saved, _ = await versions.create(
            track_id,
            PlanVersionCreate(content=plan),
            user.id,
            _PRODUCT,
            origin=StudioDocumentOrigin.USER,
        )
        lyrics_id = None
        if with_lyrics:
            lyrics, _ = await versions.create(
                track_id,
                LyricsVersionCreate(
                    content=_lyrics_sung(verse, chorus, sung),
                    based_on_plan_version_id=saved.version.id,
                ),
                user.id,
                _PRODUCT,
                origin=StudioDocumentOrigin.USER,
            )
            lyrics_id = lyrics.version.id
        await session.commit()
        return saved.version.id, lyrics_id


async def test_current_documents_are_linked_and_timed(harness: _Harness, user: User) -> None:
    track_id = await harness.new_track(user)
    plan_id, lyrics_id = await _current_documents(harness, user, track_id, with_lyrics=True)

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id, documents="current")

    body = response.json()
    assert response.status_code == 201, response.text
    assert body["documents"] is None
    assert (body["audio"]["plan_version_id"], body["audio"]["lyrics_version_id"]) == (
        str(plan_id),
        str(lyrics_id),
    )
    assert body["timing_status"] == "complete"
    assert body["timing_counts"]["lines_timed"] == 5
    assert (await harness.rows(user))["versions"] == 2  # nothing new


@pytest.mark.parametrize("with_plan", [True, False], ids=["plan-only", "nothing"])
async def test_current_without_lyrics_is_skipped(
    harness: _Harness, user: User, with_plan: bool
) -> None:
    track_id = await harness.new_track(user)
    plan_id = None
    if with_plan:
        plan_id, _ = await _current_documents(harness, user, track_id, with_lyrics=False)

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id, documents="current")

    body = response.json()
    assert response.status_code == 201, response.text
    assert body["timing_status"] == "skipped"
    assert body["audio"]["plan_version_id"] == (None if plan_id is None else str(plan_id))
    assert body["audio"]["lyrics_version_id"] is None
    assert harness.suno.called("get_lyrics_alignment") == []


async def test_timing_false_asks_suno_for_none(harness: _Harness, user: User) -> None:
    async with harness.client() as client:
        response = await harness.import_song(
            client, user, await harness.new_track(user), timing=False
        )

    assert response.json()["timing_status"] == "skipped"
    assert harness.suno.called("get_lyrics_alignment") == []
    assert (await harness.rows(user))["timelines"] == 0


async def test_lyrics_of_headers_only_link_no_lyrics_and_skip_timing(
    harness: _Harness, user: User
) -> None:
    harness.suno.songs[SONG_ID] = make_song(lyrics="[Intro]\n[Outro]")

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    body = response.json()
    assert response.status_code == 201, response.text
    assert body["audio"]["lyrics_version_id"] is None
    assert body["timing_status"] == "skipped"
    assert harness.suno.called("get_lyrics_alignment") == []


async def test_unavailable_timing_keeps_the_import(harness: _Harness, user: User) -> None:
    harness.suno.alignment = SunoAlignment(status="unavailable", words=())

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert response.status_code == 201
    assert (response.json()["timing_status"], response.json()["timeline"]) == ("unavailable", None)


@pytest.mark.parametrize(
    "failure",
    [AlignmentMappingError(("line_overlap",)), IndexError("harbour lights")],
    ids=["invalid", "crash"],
)
async def test_a_mapping_failure_keeps_the_paid_import(
    harness: _Harness, user: User, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    def explode(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(suno_import_module, "map_alignment", explode)
    track_id = await harness.new_track(user)

    with capture_logs() as logs:
        async with harness.client() as client:
            response = await harness.import_song(client, user, track_id)

    body = response.json()
    assert response.status_code == 201, response.text
    assert (body["timing_status"], body["timeline"], body["timing_counts"]) == (
        "failed",
        None,
        None,
    )
    rows = await harness.rows(user)
    assert (rows["audio"], rows["versions"], rows["timelines"]) == (1, 2, 0)
    if isinstance(failure, AlignmentMappingError):
        (event,) = [e for e in logs if e["event"] == "suno_import.alignment_invalid"]
        assert (event["log_level"], event["codes"]) == ("error", ["line_overlap"])
    else:
        (event,) = [e for e in logs if e["event"] == "suno_import.alignment_failed"]
        assert event["exc_type"] == "IndexError"
    assert "harbour" not in json.dumps(logs, default=str).lower()


# ---------------------------------------------------------------------------
# timing fetched later
# ---------------------------------------------------------------------------


async def _later(client: AsyncTestClient[Litestar], user: User, audio_id: str) -> Response:
    return await client.post(
        f"/v1/studio/audio/{audio_id}/timelines/imports/suno",
        json={},
        headers=bearer(user.id, product=_PRODUCT),
    )


async def test_timing_that_was_processing_is_fetched_later(harness: _Harness, user: User) -> None:
    harness.suno.alignment = SunoAlignment(status="processing", words=())
    track_id = await harness.new_track(user)

    async with harness.client() as client:
        imported = await harness.import_song(client, user, track_id)
        audio_id = imported.json()["audio"]["id"]
        waiting = await _later(client, user, audio_id)
        harness.suno.alignment = fixture_alignment()
        created = await _later(client, user, audio_id)
        replayed = await _later(client, user, audio_id)

    assert (imported.status_code, imported.json()["timing_status"]) == (201, "processing")
    assert (waiting.status_code, _error(waiting)) == (409, "suno_timing_processing")
    assert waiting.headers["retry-after"] == "30"
    assert created.status_code == 201, created.text
    assert created.json()["timing_counts"] == {
        "lines_timed": 5,
        "lines_untimed": 0,
        "words_dropped": 0,
    }
    timeline = created.json()["timeline"]
    assert (timeline["origin"], timeline["is_current"]) == ("aligner", False)
    assert replayed.status_code == 200
    assert replayed.json()["timeline"]["id"] == timeline["id"]
    assert (await harness.rows(user))["timelines"] == 1


async def test_timing_suno_does_not_have_is_unavailable(harness: _Harness, user: User) -> None:
    async with harness.client() as client:
        imported = await harness.import_song(
            client, user, await harness.new_track(user), timing=False
        )
        harness.suno.alignment = SunoAlignment(status="unavailable", words=())
        response = await _later(client, user, imported.json()["audio"]["id"])

    assert (response.status_code, _error(response)) == (422, "suno_timing_unavailable")


async def test_later_timing_refuses_audio_without_lyrics_or_not_from_suno(
    harness: _Harness, hold_world: HoldWorld, user: User
) -> None:
    track_id = await harness.new_track(user)
    upload = await hold_world.audio(user)
    async with harness.sessions() as session:
        uploaded = await TrackAudioService(session, make_holds(session)).create(
            track_id,
            user.id,
            _PRODUCT,
            TrackAudioCreate(asset=f"upload:{upload.id}"),
            source=AudioSource.upload(),
        )
        await session.commit()

    async with harness.client() as client:
        bare = await harness.import_song(client, user, track_id, documents="none")
        harness.suno.calls.clear()
        not_suno = await _later(client, user, str(uploaded.id))
        no_lyrics = await _later(client, user, bare.json()["audio"]["id"])
        unknown = await _later(client, user, str(uuid4()))
        other = await hold_world.user(product_id=_PRODUCT)
        foreign = await _later(client, other, bare.json()["audio"]["id"])

    assert (not_suno.status_code, _error(not_suno)) == (409, "audio_not_from_suno")
    assert (no_lyrics.status_code, _error(no_lyrics)) == (409, "audio_has_no_lyrics")
    for response in (unknown, foreign):
        assert (response.status_code, _error(response)) == (404, "audio_version_not_found")
    assert harness.suno.calls == []


# ---------------------------------------------------------------------------
# a timing that times no line is not saved
# ---------------------------------------------------------------------------


def _aligned(*pieces: str) -> SunoAlignment:
    """A complete alignment of ``pieces``, half a second each."""
    return SunoAlignment(
        status="complete",
        words=tuple(
            SunoWord(
                text=piece,
                start_s=1 + index / 2,
                end_s=1.4 + index / 2,
                success=True,
                p_align=0.9,
            )
            for index, piece in enumerate(pieces)
        ),
    )


_NO_LINE_TIMED = {"lines_timed": 0, "lines_untimed": 5, "words_dropped": 0}


async def test_an_import_whose_timing_matches_no_line_saves_no_timeline(
    harness: _Harness, user: User
) -> None:
    harness.suno.alignment = _aligned(" totally", " different")
    track_id = await harness.new_track(user)

    async with harness.client() as client:
        response = await harness.import_song(client, user, track_id)

    body = response.json()
    assert response.status_code == 201, response.text
    assert (body["timing_status"], body["timeline"]) == ("unmatched", None)
    assert body["timing_counts"] == _NO_LINE_TIMED
    assert body["audio"]["timeline_count"] == 0
    assert body["audio"]["lyrics_version_id"] == body["documents"]["lyrics_version"]["id"]
    assert await harness.rows(user) == {
        "assets": 1,
        "audio": 1,
        "versions": 2,
        "timelines": 0,
        "ledger": 1,
        "holds": 1,
    }
    assert len(harness.r2.objects) == 1


async def test_later_timing_that_matches_no_line_is_refused_and_writes_nothing(
    harness: _Harness, user: User
) -> None:
    track_id = await harness.new_track(user)

    async with harness.client() as client:
        imported = await harness.import_song(client, user, track_id, timing=False)
        before = await harness.rows(user)
        harness.suno.alignment = _aligned(" totally", " different")
        response = await _later(client, user, imported.json()["audio"]["id"])

    assert (response.status_code, _error(response)) == (422, "suno_timing_unmatched")
    assert await harness.rows(user) == before
    assert before["timelines"] == 0


async def test_one_matched_line_is_enough_for_a_timeline(harness: _Harness, user: User) -> None:
    harness.suno.alignment = _aligned("Carry", " me", " home")

    async with harness.client() as client:
        imported = await harness.import_song(client, user, await harness.new_track(user))
        replayed = await _later(client, user, imported.json()["audio"]["id"])

    body = imported.json()
    assert imported.status_code == 201, imported.text
    assert body["timing_status"] == "complete"
    assert body["timing_counts"] == {"lines_timed": 1, "lines_untimed": 4, "words_dropped": 0}
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["timeline"]["id"] == body["timeline"]["id"]
    assert (await harness.rows(user))["timelines"] == 1


async def test_after_an_unmatched_timing_the_audio_can_take_other_lyrics_and_be_timed(
    harness: _Harness, user: User
) -> None:
    """Nothing was saved, so the audio's links are not frozen (contract §17)."""
    track_id = await harness.new_track(user)
    plan_id, other_lyrics_id = await _current_documents(
        harness,
        user,
        track_id,
        with_lyrics=True,
        sung="[Verse]\nwholly other words\n\n[Chorus]\nnothing alike at all",
    )

    async with harness.client() as client:
        imported = await harness.import_song(client, user, track_id, documents="current")
        audio_id = imported.json()["audio"]["id"]
        refused = await _later(client, user, audio_id)
        async with harness.sessions() as session:
            # The words Suno sang, as new lyrics of the same plan.
            plan = await session.get_one(StudioDocumentVersion, plan_id)
            verse, chorus = (UUID(section["id"]) for section in plan.content["sections"])
            sung, _ = await DocumentVersionService(session).create(
                track_id,
                LyricsVersionCreate(
                    content=_lyrics_sung(verse, chorus, SONG_LYRICS),
                    based_on_plan_version_id=plan_id,
                    parent_version_id=other_lyrics_id,
                ),
                user.id,
                _PRODUCT,
                origin=StudioDocumentOrigin.USER,
            )
            await TrackAudioService(session, make_holds(session)).patch(
                UUID(audio_id),
                user.id,
                _PRODUCT,
                TrackAudioPatch(lyrics_version_id=sung.version.id),
            )
            await session.commit()
        timed = await _later(client, user, audio_id)

    assert imported.json()["timing_status"] == "unmatched", imported.text
    assert (refused.status_code, _error(refused)) == (422, "suno_timing_unmatched")
    assert timed.status_code == 201, timed.text
    assert timed.json()["timing_counts"]["lines_timed"] == 5


# ---------------------------------------------------------------------------
# the download URL and the fetch
# ---------------------------------------------------------------------------


async def test_the_download_url_is_in_no_log_response_or_row(
    harness: _Harness, user: User, db_engine: AsyncEngine
) -> None:
    track_id = await harness.new_track(user)

    with capture_logs() as logs:
        async with harness.client() as client:
            first = await harness.import_song(client, user, track_id)
            replay = await harness.import_song(client, user, track_id)

    assert first.status_code == 201
    assert harness.cdn.requests  # the URL really was fetched
    seen = json.dumps(logs, default=str) + first.text + replay.text
    for private in (DOWNLOAD_SIGNATURE, DOWNLOAD_HOST):
        assert private not in seen, private

    async with db_engine.connect() as connection:
        tables = (
            await connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        ).scalars()
        leaked = [
            table
            for table in tables.all()
            if (
                await connection.execute(
                    text(
                        f'SELECT count(*) FROM "{table}" AS r '  # noqa: S608 - from pg_tables
                        "WHERE r::text LIKE :signature OR r::text LIKE :host"
                    ),
                    {"signature": f"%{DOWNLOAD_SIGNATURE}%", "host": f"%{DOWNLOAD_HOST}%"},
                )
            ).scalar_one()
        ]
    assert leaked == []


async def test_a_redirect_off_the_allowed_hosts_writes_nothing(
    harness: _Harness, user: User
) -> None:
    harness.cdn.redirect_to = "https://attacker.test/song.mp3"

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert (response.status_code, _error(response)) == (503, "suno_unavailable")
    assert [r.url.host for r in harness.cdn.requests] == [DOWNLOAD_HOST]
    assert await harness.rows(user) == _NOTHING
    assert harness.r2.uploads == []


async def test_a_file_over_the_audio_cap_is_abandoned(
    hold_world: HoldWorld, ingestor: MediaIngestService
) -> None:
    oversized_audio = b"x" * (1024 * 1024 + 1)
    harness = _Harness(
        hold_world, oversized_audio, oversized_audio, ingestor, audio_upload_max_mb=1
    )
    user = await hold_world.user(product_id=_PRODUCT)
    await link(harness.accounts, user.id)

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert (response.status_code, _error(response)) == (503, "suno_unavailable")
    assert await harness.rows(user) == _NOTHING
    assert harness.r2.uploads == []


async def test_a_file_that_is_not_audio_gets_the_uploads_typed_422(
    harness: _Harness, user: User
) -> None:
    harness.cdn.audio_by_format = {
        **harness.cdn.audio_by_format,
        "wav": b"<html>not audio at all</html>" * 100,
    }

    async with harness.client() as client:
        response = await harness.import_song(client, user, await harness.new_track(user))

    assert response.status_code == 422
    assert _error(response) in {"audio_format_not_supported", "invalid_audio"}
    assert await harness.rows(user) == _NOTHING
    assert harness.r2.objects == {}


# ---------------------------------------------------------------------------
# browsing the library (SL-3)
# ---------------------------------------------------------------------------


async def test_a_library_page_says_which_songs_have_lyrics_and_never_returns_them(
    harness: _Harness, user: User
) -> None:
    harness.suno.pages = [
        SongPage(
            items=(
                make_song(duration_s=259.7605),
                make_song(_OTHER_SONG, lyrics="  ", title="Instrumental", image_url=None),
            ),
            next_cursor="suno-opaque-2",
        ),
        SongPage(items=(), next_cursor=None),
    ]
    headers = bearer(user.id, product=_PRODUCT)

    with capture_logs() as logs:
        async with harness.client() as client:
            first = await client.get("/v1/integrations/suno/songs?limit=2", headers=headers)
            cursor = first.json()["next_cursor"]
            second = await client.get(
                "/v1/integrations/suno/songs", params={"cursor": cursor}, headers=headers
            )

    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    assert first.json()["items"] == [
        {
            "id": SONG_ID,
            "title": "Harbour Lights",
            "duration_ms": 259_760,
            "created_at": "2026-11-26T09:30:00Z",
            "has_lyrics": True,
            "image_url": "https://cdn.suno.example/covers/7c1d2e3f.jpeg",
        },
        {
            "id": _OTHER_SONG,
            "title": "Instrumental",
            "duration_ms": 20_000,
            "created_at": "2026-11-26T09:30:00Z",
            "has_lyrics": False,
            "image_url": None,
        },
    ]
    assert "harbour lights are low" not in first.text.lower()
    assert decode_suno_cursor(cursor) == "suno-opaque-2"
    assert second.json() == {"items": [], "next_cursor": None}
    assert [(c["cursor"], c["limit"]) for c in harness.suno.called("list_songs")] == [
        (None, 2),
        ("suno-opaque-2", 20),
    ]
    assert "Instrumental" not in json.dumps(logs, default=str)


@pytest.mark.parametrize(
    "cursor",
    [encode_version_number_cursor(3), "suno-opaque-2", "e30=", "eyJwIjoic3VubyIsImMiOiIifQ=="],
    ids=["another-endpoint", "raw-suno", "empty-object", "empty-cursor"],
)
async def test_a_cursor_this_api_did_not_issue_is_refused(
    harness: _Harness, user: User, cursor: str
) -> None:
    async with harness.client() as client:
        response = await client.get(
            "/v1/integrations/suno/songs",
            params={"cursor": cursor},
            headers=bearer(user.id, product=_PRODUCT),
        )

    assert (response.status_code, _error(response)) == (400, "invalid_cursor")
    assert harness.suno.calls == []


@pytest.mark.parametrize("limit", ["0", "51"])
async def test_the_page_size_is_bounded(harness: _Harness, user: User, limit: str) -> None:
    async with harness.client() as client:
        response = await client.get(
            f"/v1/integrations/suno/songs?limit={limit}",
            headers=bearer(user.id, product=_PRODUCT),
        )

    assert response.status_code == 400
    assert harness.suno.calls == []
