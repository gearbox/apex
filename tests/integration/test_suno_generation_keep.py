"""Keeping and listening to generated songs (S2b, SG-5, SG-6; prompt §7.2-7.4, §11.5-11.7).

Real: the keep and stream services, the Suno import pipeline with ffmpeg ingest and the real
download fetcher, the worker, both controllers and the database. Faked: Suno's API (its stream and
downloads), the download host (behind the real fetcher), R2 and the event bus.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from litestar.di import Provide
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - Litestar resolves it
from structlog.testing import capture_logs

from src.api.routes.content import ContentProxyController
from src.api.routes.studio_suno_generations import StudioSunoGenerationController
from src.api.security.jwt import JWTConfig, JWTService
from src.api.services.media_ingest import MediaIngestService
from src.api.services.suno_generation.keep import SunoSongKeepService
from src.api.services.suno_generation.processor import IDEMPOTENCY_KEY_PREFIX
from src.api.services.suno_generation.stream import SunoSongStreamService
from src.api.services.suno_import import SunoSongImportService
from src.api.services.user_content import UserContentService
from src.core.config import get_settings
from src.core.enums import (
    StudioTimelineOrigin,
    StudioTrackAudioOrigin,
    SunoGenerationStatus,
    SunoSongStatus,
)
from src.db.models.studio import (
    StudioAudioTimeline,
    StudioDocumentVersion,
    StudioSunoSong,
    StudioTrack,
    StudioTrackAudio,
)
from src.integrations.suno.errors import (
    SunoRateLimited,
    SunoUnauthorized,
    SunoUnavailable,
)
from src.studio.documents import LyricLine, LyricsDocument, LyricsSection
from src.studio.services.importer import SunoImportService
from src.studio.services.timeline import TimelineService
from src.studio.services.track_audio import TrackAudioService
from src.studio.services.version import DocumentVersionService
from tests.audio_support import require_ffmpeg, run
from tests.library_holds_support import SECRET, make_holds
from tests.suno_generation_support import (
    PRODUCT,
    SENTINELS,
    GenerationWorld,
    TrackSetup,
    auth,
    make_app,
    make_lyrics_document,
    make_plan_document,
    switched_on,
)
from tests.suno_support import DOWNLOAD_SIGNATURE, SONG_LYRICS, FakeCdn, FakeR2

if TYPE_CHECKING:
    from pathlib import Path
    from uuid import UUID

    from httpx import Response
    from litestar.testing import AsyncTestClient

    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld

# The fixture alignment times these five lines (``tests/fixtures/suno/alignment_complete.json``).
_VERSE_LINES = (
    "The harbour lights are low tonight",
    "I count the boats from the dark.",
    "I know each hull, one by one.",
)
_CHORUS_LINES = ("Carry me over the water", "Carry me home")


@pytest.fixture(scope="module")
def mp3(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """Twenty seconds of audio: past the fixture alignment's last word (15.8 s)."""
    path: Path = tmp_path_factory.mktemp("suno-keep") / "song.mp3"
    run(
        [
            require_ffmpeg(),
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=220:duration=20",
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
    path: Path = tmp_path_factory.mktemp("suno-keep-wav") / "song.wav"
    run(
        [
            require_ffmpeg(),
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=220:duration=20",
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


class KeepWorld(GenerationWorld):
    def __init__(
        self, hold_world: HoldWorld, mp3: bytes, wav: bytes, ingestor: MediaIngestService
    ) -> None:
        super().__init__(
            hold_world,
            suno_generation_poll_interval_seconds=0.001,
            suno_generations_active_per_user=100,
        )
        self.cdn = FakeCdn(mp3, audio_by_format={"mp3": mp3, "wav": wav})
        self.r2 = FakeR2()
        self.ingestor = ingestor

    def keep_service(self, session: AsyncSession) -> SunoSongKeepService:
        return SunoSongKeepService(
            session,
            imports=SunoSongImportService(
                session,
                accounts=self.accounts,
                suno=self.suno,
                fetcher=self.cdn.fetcher(),
                uploads=UserContentService(
                    self.r2.storage(), session, product_id=PRODUCT, media_ingestor=self.ingestor
                ),
                importer=SunoImportService(session, versions=DocumentVersionService(session)),
                audio=TrackAudioService(session, make_holds(session)),
                timelines=TimelineService(session),
                settings=self.settings,
            ),
        )

    def app(self) -> Any:
        def provide_keep(session: AsyncSession) -> SunoSongKeepService:
            return self.keep_service(session)

        def provide_stream(session: AsyncSession) -> SunoSongStreamService:
            return SunoSongStreamService(session, accounts=self.accounts, suno=self.suno)

        # The other content routes' dependencies, which these tests never reach.
        def provide_content_proxy() -> None:
            return None

        def provide_r2() -> None:
            return None

        def provide_feedback() -> None:
            return None

        dependencies = {
            **self.dependencies(),
            "suno_song_keep_service": Provide(provide_keep, sync_to_thread=False),
            "suno_song_stream_service": Provide(provide_stream, sync_to_thread=False),
            "content_proxy": Provide(provide_content_proxy, sync_to_thread=False),
            "r2_storage": Provide(provide_r2, sync_to_thread=False),
            "feedback_service": Provide(provide_feedback, sync_to_thread=False),
        }
        return make_app([StudioSunoGenerationController, ContentProxyController], dependencies)

    # -- generating -----------------------------------------------------------------------

    async def sung_track(self, user: User) -> TrackSetup:
        """A track whose current pair sings what the fixture alignment times."""
        setup = await self.track(user)
        plan, verse, chorus = make_plan_document(title="Harbour Lights")
        plan_id = await self.plan(user, setup.track_id, plan)
        lyrics = LyricsDocument(
            language="en",
            sections=tuple(
                LyricsSection(section_id=section, lines=tuple(LyricLine(text=t) for t in lines))
                for section, lines in ((verse, _VERSE_LINES), (chorus, _CHORUS_LINES))
            ),
        )
        lyrics_id = await self.lyrics(user, setup.track_id, lyrics, plan_id)
        return TrackSetup(
            track_id=setup.track_id,
            project_id=setup.project_id,
            artist_id=setup.artist_id,
            plan_id=plan_id,
            lyrics_id=lyrics_id,
            verse=verse,
            chorus=chorus,
        )

    async def generated(
        self, user: User, setup: TrackSetup, *, complete: bool = True
    ) -> tuple[UUID, list[StudioSunoSong]]:
        """A generation submitted by the worker and, if ``complete``, polled to success."""
        generation_id = await self.submit_directly(user, setup.track_id)
        await self.processor().submit_due()
        clips = self.suno.creations[f"{IDEMPOTENCY_KEY_PREFIX}{generation_id}"][1]
        if complete:
            for clip in clips:
                self.suno.set_clip(clip, status="complete", duration_s=20.0, lyrics=SONG_LYRICS)
            await self.make_due(generation_id)
            await self.processor().poll_due()
        return generation_id, await self.songs(generation_id)

    # -- what a keep wrote ----------------------------------------------------------------

    async def audio(self, track_id: UUID) -> list[StudioTrackAudio]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(StudioTrackAudio)
                .where(StudioTrackAudio.track_id == track_id)
                .order_by(StudioTrackAudio.version_number)
            )
            return list(rows.scalars())

    async def timelines(self, track_id: UUID) -> list[StudioAudioTimeline]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(StudioAudioTimeline).where(StudioAudioTimeline.track_id == track_id)
            )
            return list(rows.scalars())

    async def keep(
        self, client: AsyncTestClient[Any], user: User, song_id: UUID, **body: Any
    ) -> Response:
        return await client.post(
            f"/v1/studio/suno-songs/{song_id}/keep", json=body, headers=auth(user)
        )


@pytest.fixture(autouse=True)
def _generation_on(monkeypatch: pytest.MonkeyPatch) -> None:
    require_ffmpeg()
    monkeypatch.setattr("src.api.security.studio.get_settings", switched_on)


@pytest.fixture
def world(hold_world: HoldWorld, mp3: bytes, wav: bytes, ingestor: MediaIngestService) -> KeepWorld:
    return KeepWorld(hold_world, mp3, wav, ingestor)


async def _make_current(world: KeepWorld, user: User, setup: TrackSetup) -> tuple[UUID, UUID]:
    """Move the track's current pair away from the one the generation used."""
    plan, verse, chorus = make_plan_document(title="Something else")
    plan_id = await world.plan(user, setup.track_id, plan)
    lyrics_id = await world.lyrics(
        user, setup.track_id, make_lyrics_document(verse, chorus), plan_id
    )
    return plan_id, lyrics_id


async def _delete_version(world: KeepWorld, version_id: UUID) -> None:
    async with world.sessions() as session, session.begin():
        await session.execute(
            update(StudioTrack)
            .where(StudioTrack.current_lyrics_version_id == version_id)
            .values(current_lyrics_version_id=None)
        )
        await session.execute(
            text("DELETE FROM studio_document_versions WHERE id = :id"), {"id": version_id}
        )


# ---------------------------------------------------------------------------
# keeping (SG-6)
# ---------------------------------------------------------------------------


async def test_keeping_links_the_pinned_pair_and_times_it(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup)
    current = await _make_current(world, user, setup)  # the current pair moves on

    async with world.client() as client:
        response = await world.keep(client, user, song.id)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["audio"]["origin"] == "suno"
    assert body["audio"]["external"] == {"provider": "suno", "ref": song.external_ref}
    assert (body["audio"]["plan_version_id"], body["audio"]["lyrics_version_id"]) == (
        str(setup.plan_id),
        str(setup.lyrics_id),
    )
    assert str(setup.plan_id) != str(current[0])
    assert (body["documents"], body["documents_missing"]) == (None, False)
    assert body["timing_status"] == "complete"
    assert body["timing_counts"]["lines_timed"] == 5
    (audio,) = await world.audio(setup.track_id)
    assert (audio.origin, audio.external_ref) == (
        StudioTrackAudioOrigin.SUNO.value,
        song.external_ref,
    )
    (timeline,) = await world.timelines(setup.track_id)
    assert timeline.origin == StudioTimelineOrigin.ALIGNER.value
    assert audio.current_timeline_id is None  # never current by itself
    assert (await world.ledger(user)).count("suno_import") == 1


async def test_keeping_a_long_song_asks_for_mp3_before_download(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup)
    world.suno.set_clip(song.external_ref, duration_s=600.0)

    async with world.client() as client:
        response = await world.keep(client, user, song.id)

    assert response.status_code == 201, response.text
    assert world.suno.called("request_download")[0]["fmt"] == "mp3"
    assert world.cdn.requests[0].url.path.endswith(".mp3")


async def test_a_download_credit_is_asked_first(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup)
    world.suno.needs_credit = True
    world.suno.download_credits_remaining = 16

    async with world.client() as client:
        asked = await world.keep(client, user, song.id)
        confirmed = await world.keep(client, user, song.id, confirm_download_credit=True)

    assert (asked.status_code, asked.json()["error"]) == (409, "suno_download_requires_credit")
    assert asked.json()["detail"] == {
        "confirm_field": "confirm_download_credit",
        "download_credits_remaining": 16,
    }
    assert confirmed.status_code == 201, confirmed.text
    assert [call["confirm"] for call in world.suno.called("request_download")] == [False, True]
    assert len(world.r2.uploads) == 1


async def test_keeping_twice_replays_and_the_list_shows_it_kept(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    generation_id, (first_song, second_song) = await world.generated(user, setup)

    async with world.client() as client:
        first = await world.keep(client, user, first_song.id)
        downloads = len(world.suno.called("request_download"))
        again = await world.keep(client, user, first_song.id)
        listed = await client.get(
            f"/v1/studio/tracks/{setup.track_id}/suno-generations", headers=auth(user)
        )

    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["audio"]["id"] == first.json()["audio"]["id"]
    assert len(world.suno.called("request_download")) == downloads  # nothing downloaded again
    (generation,) = listed.json()["items"]
    assert generation["id"] == str(generation_id)
    assert [(s["id"], s["kept_audio_id"]) for s in generation["songs"]] == [
        (str(first_song.id), first.json()["audio"]["id"]),
        (str(second_song.id), None),
    ]


@pytest.mark.parametrize(
    ("deleted", "links_plan"),
    [("plan", False), ("lyrics", True)],
)
async def test_a_deleted_pin_keeps_the_audio_and_says_so(
    world: KeepWorld, deleted: str, links_plan: bool
) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup)
    await _make_current(world, user, setup)
    assert setup.lyrics_id is not None
    assert setup.plan_id is not None
    await _delete_version(world, setup.lyrics_id)
    if deleted == "plan":
        await _delete_version(world, setup.plan_id)

    async with world.client() as client:
        response = await world.keep(client, user, song.id)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["audio"]["plan_version_id"] == (str(setup.plan_id) if links_plan else None)
    assert body["audio"]["lyrics_version_id"] is None
    assert (body["documents_missing"], body["timing_status"], body["timeline"]) == (
        True,
        "skipped",
        None,
    )
    assert world.suno.called("get_lyrics_alignment") == []


async def test_a_pin_deleted_while_keeping_is_the_same_case(world: KeepWorld) -> None:
    """Deleted after the gather read it and before the write: the lock decides, with no error."""
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup)
    await _make_current(world, user, setup)
    assert setup.lyrics_id is not None
    lyrics_id = setup.lyrics_id

    async def delete_the_lyrics(name: str) -> None:
        if name == "get_lyrics_alignment":
            await _delete_version(world, lyrics_id)

    world.suno.on_call = delete_the_lyrics

    async with world.client() as client:
        response = await world.keep(client, user, song.id)

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["audio"]["plan_version_id"], body["audio"]["lyrics_version_id"]) == (
        str(setup.plan_id),
        None,
    )
    assert (body["documents_missing"], body["timing_status"]) == (True, "skipped")


async def test_an_instrumental_song_never_had_lyrics_to_miss(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.track(user)
    plan, _, _ = make_plan_document(instrumental=True)
    plan_id = await world.plan(user, setup.track_id, plan)
    _, (song, _) = await world.generated(
        user,
        TrackSetup(
            track_id=setup.track_id,
            project_id=setup.project_id,
            artist_id=setup.artist_id,
            plan_id=plan_id,
        ),
    )

    async with world.client() as client:
        response = await world.keep(client, user, song.id)

    assert response.status_code == 201, response.text
    assert response.json()["audio"]["plan_version_id"] == str(plan_id)
    assert (response.json()["documents_missing"], response.json()["timing_status"]) == (
        False,
        "skipped",
    )


async def test_a_song_still_being_made_cannot_be_kept(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup, complete=False)

    async with world.client() as client:
        response = await world.keep(client, user, song.id)

    assert (response.status_code, response.json()["error"]) == (409, "suno_song_not_ready")
    assert world.suno.called("request_download") == []


@pytest.mark.parametrize(("live", "status"), [("complete", 201), ("streaming", 409)])
async def test_after_the_worker_stopped_suno_decides_live(
    world: KeepWorld, live: str, status: int
) -> None:
    """A generation that timed out leaves its songs unfinished in Apex; one Suno finished later
    can still be kept (§8.2), and one it has not is refused by the import's own check."""
    user = await world.user()
    setup = await world.sung_track(user)
    generation_id, (song, _) = await world.generated(user, setup, complete=False)
    await world.set_generation(
        generation_id,
        status=SunoGenerationStatus.FAILED.value,
        error_code="suno_generation_timeout",
        finished_at=func.now(),
    )
    world.suno.set_clip(song.external_ref, status=live, duration_s=20.0, lyrics=SONG_LYRICS)

    async with world.client() as client:
        response = await world.keep(client, user, song.id)

    assert response.status_code == status, response.text
    if status == 409:
        assert response.json()["error"] == "suno_song_not_ready"


async def test_a_song_suno_failed_cannot_be_kept(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.seed_generation(
        user, setup, songs=(SunoSongStatus.ERROR, SunoSongStatus.COMPLETE)
    )

    async with world.client() as client:
        response = await world.keep(client, user, song)

    assert (response.status_code, response.json()["error"]) == (409, "suno_song_not_ready")
    assert world.suno.called("get_song") == []


async def test_another_users_song_cannot_be_kept(world: KeepWorld) -> None:
    owner, other = await world.user(), await world.user()
    setup = await world.sung_track(owner)
    _, (song, _) = await world.generated(owner, setup)

    async with world.client() as client:
        response = await world.keep(client, other, song.id)

    assert (response.status_code, response.json()["error"]) == (404, "not_found")
    assert await world.audio(setup.track_id) == []


async def test_dismissing_a_kept_song_leaves_its_audio(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup)

    async with world.client() as client:
        kept = await world.keep(client, user, song.id)
        dismissed = await client.delete(f"/v1/studio/suno-songs/{song.id}", headers=auth(user))

    assert (kept.status_code, dismissed.status_code) == (201, 204)
    (audio,) = await world.audio(setup.track_id)
    assert str(audio.id) == kept.json()["audio"]["id"]
    async with world.sessions() as session:
        versions = await session.execute(
            select(func.count())
            .select_from(StudioDocumentVersion)
            .where(StudioDocumentVersion.track_id == setup.track_id)
        )
        assert versions.scalar_one() == 2


async def test_an_upload_refusal_is_answered_as_the_import_answers_it(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup)
    world.cdn.audio_by_format = {
        **world.cdn.audio_by_format,
        "wav": b"not audio at all",
    }

    async with world.client() as client:
        response = await world.keep(client, user, song.id)

    assert response.status_code == 422, response.text
    assert response.json()["error"] in {"audio_format_not_supported", "invalid_audio"}
    assert await world.audio(setup.track_id) == []


async def test_keeping_logs_no_title_url_or_sent_text(world: KeepWorld) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup)

    with capture_logs() as logs:
        async with world.client() as client:
            await world.keep(client, user, song.id)

    rendered = json.dumps(logs, default=str)
    for private in (*SENTINELS, "Harbour", "suno.example", DOWNLOAD_SIGNATURE, song.external_ref):
        assert private not in rendered, private


# ---------------------------------------------------------------------------
# listening (SG-5)
# ---------------------------------------------------------------------------


async def _listen(
    world: KeepWorld, user: User, song_id: UUID, **headers: str
) -> tuple[Response, int]:
    async with world.client() as client:
        response = await client.get(
            f"/v1/content/suno-songs/{song_id}", headers={**auth(user), **headers}
        )
    return response, world.suno.open_streams


async def _playable(
    world: KeepWorld, status: SunoSongStatus = SunoSongStatus.STREAMING
) -> tuple[User, UUID]:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.seed_generation(
        user, setup, status=SunoGenerationStatus.SUBMITTED, songs=(status, status)
    )
    return user, song


async def test_listening_passes_sunos_audio_through_uncached(world: KeepWorld) -> None:
    user, song = await _playable(world)

    response, still_open = await _listen(world, user, song)

    assert response.status_code == 200, response.text
    assert response.content == world.suno.stream_audio
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"] == "inline"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-length"] == str(len(world.suno.stream_audio))
    assert response.headers["accept-ranges"] == "bytes"
    assert still_open == 0  # closed with the response
    async with world.sessions() as session:
        external_ref = (
            await session.execute(
                select(StudioSunoSong.external_ref).where(StudioSunoSong.id == song)
            )
        ).scalar_one()
    (call,) = world.suno.called("open_stream")
    assert (call["song_id"], call["range_header"]) == (external_ref, None)


async def test_a_range_is_passed_through_as_a_partial_answer(world: KeepWorld) -> None:
    user, song = await _playable(world, SunoSongStatus.COMPLETE)

    response, _ = await _listen(world, user, song, Range="bytes=4-9")

    assert response.status_code == 206
    assert response.content == world.suno.stream_audio[4:10]
    assert response.headers["content-range"] == f"bytes 4-9/{len(world.suno.stream_audio)}"
    assert world.suno.called("open_stream")[0]["range_header"] == "bytes=4-9"


async def test_the_content_cookie_authenticates_an_audio_element(world: KeepWorld) -> None:
    user, song = await _playable(world)
    jwt = JWTService(JWTConfig(secret_key=SECRET))
    token, _ = jwt.create_content_token(user.id, product_id=PRODUCT, ttl=timedelta(minutes=5))

    async with world.client() as client:
        client.cookies.set(get_settings().content_cookie_name, token)
        response = await client.get(f"/v1/content/suno-songs/{song}")

    assert response.status_code == 200, response.text


async def test_only_the_owner_can_listen(world: KeepWorld) -> None:
    _, song = await _playable(world)
    other = await world.user()

    response, _ = await _listen(world, other, song)

    assert (response.status_code, response.json()["error"]) == (404, "not_found")
    assert world.suno.called("open_stream") == []


@pytest.mark.parametrize("status", [SunoSongStatus.PENDING, SunoSongStatus.ERROR])
async def test_a_song_that_cannot_play_yet_is_refused(
    world: KeepWorld, status: SunoSongStatus
) -> None:
    user, song = await _playable(world, status)

    response, _ = await _listen(world, user, song)

    assert (response.status_code, response.json()["error"]) == (409, "suno_song_not_ready")
    assert world.suno.called("open_stream") == []


async def test_a_refused_token_is_refreshed_before_the_first_byte(world: KeepWorld) -> None:
    user, song = await _playable(world)
    world.suno.error_queue["open_stream"] = [SunoUnauthorized()]

    response, still_open = await _listen(world, user, song)

    assert response.status_code == 200
    assert response.content == world.suno.stream_audio
    first, second = world.suno.called("open_stream")
    assert first["token"] != second["token"]
    assert len(world.oauth.refreshes) == 1
    assert still_open == 0


@pytest.mark.parametrize(
    ("failure", "status", "code", "retry_after"),
    [
        (SunoUnavailable(), 503, "suno_unavailable", None),
        (SunoRateLimited(retry_after=30), 429, "suno_rate_limited", "30"),
        (SunoUnauthorized(), 409, "suno_reauth_required", None),
    ],
)
async def test_a_failure_before_the_first_byte_uses_the_envelope(
    world: KeepWorld, failure: Exception, status: int, code: str, retry_after: str | None
) -> None:
    user, song = await _playable(world)
    world.suno.errors["open_stream"] = failure

    response, _ = await _listen(world, user, song)

    assert (response.status_code, response.json()["error"]) == (status, code)
    assert response.headers.get("retry-after") == retry_after


async def test_without_a_connection_there_is_nothing_to_play(world: KeepWorld) -> None:
    user, song = await _playable(world)
    async with world.sessions() as session, session.begin():
        await session.execute(
            text("DELETE FROM external_account_links WHERE user_id = :u"), {"u": user.id}
        )

    response, _ = await _listen(world, user, song)

    assert (response.status_code, response.json()["error"]) == (409, "suno_not_connected")


async def test_listening_logs_no_title_url_or_song_id(world: KeepWorld) -> None:
    user, song = await _playable(world)
    async with world.sessions() as session, session.begin():
        await session.execute(
            update(StudioSunoSong)
            .where(StudioSunoSong.id == song)
            .values(title="A Secret Title", song_url="https://suno.example/song/secret")
        )

    with capture_logs() as logs:
        await _listen(world, user, song)

    async with world.sessions() as session:
        external_ref = (
            await session.execute(
                select(StudioSunoSong.external_ref).where(StudioSunoSong.id == song)
            )
        ).scalar_one()
    rendered = json.dumps(logs, default=str)
    for private in ("A Secret Title", "suno.example", external_ref):
        assert private not in rendered, private


async def test_the_stream_holds_no_database_transaction(world: KeepWorld) -> None:
    user, song = await _playable(world)
    states: list[str] = []

    async def inspect_connections(name: str) -> None:
        if name == "open_stream":
            async with world.sessions() as session:
                found = await session.execute(
                    text(
                        "SELECT state FROM pg_stat_activity WHERE datname = current_database() "
                        "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'"
                    )
                )
                states.extend(row[0] for row in found)

    world.suno.on_call = inspect_connections

    response, _ = await _listen(world, user, song)

    assert response.status_code == 200
    assert states == []


async def test_the_library_asset_of_a_kept_song_is_pinned(world: KeepWorld) -> None:
    """The kept audio is an ordinary audio version: its asset is held like any other."""
    from tests.track_audio_support import assert_audio_reconciled

    user = await world.user()
    setup = await world.sung_track(user)
    _, (song, _) = await world.generated(user, setup)

    async with world.client() as client:
        await world.keep(client, user, song.id)

    async with world.sessions() as session:
        await assert_audio_reconciled(session)


async def test_keeping_another_clip_of_the_same_generation_makes_a_second_version(
    world: KeepWorld,
) -> None:
    user = await world.user()
    setup = await world.sung_track(user)
    _, (first, second) = await world.generated(user, setup)

    async with world.client() as client:
        one = await world.keep(client, user, first.id)
        two = await world.keep(client, user, second.id)

    assert (one.status_code, two.status_code) == (201, 201)
    assert [a.version_number for a in await world.audio(setup.track_id)] == [1, 2]
