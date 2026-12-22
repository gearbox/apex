"""Storyboards, the director worker and the library-owned Suno analysis cache."""

from __future__ import annotations

from dataclasses import replace as replace_dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import msgspec
import pytest
from litestar.testing import AsyncTestClient
from msgspec.structs import replace
from sqlalchemy import func, select, text, update
from structlog.testing import capture_logs

from src.api.routes.studio_storyboards import (
    StudioStoryboardController,
    SunoAnalysisImportController,
)
from src.api.schemas.studio_storyboards import StoryboardCreate
from src.api.services.suno_analysis import SunoAnalysisImportService
from src.core.audio_analysis import AudioAnalysis, AudioBeat
from src.core.enums import StudioSectionKind, StudioStoryboardOrigin
from src.db.models.library import LibraryAudioAnalysis
from src.db.models.studio import (
    StudioAudioTimeline,
    StudioProjectProfile,
    StudioRun,
    StudioStoryboard,
    StudioTrack,
)
from src.db.models.user import User
from src.db.repositories.studio_cast import StudioCastLookRepository, StudioCastMemberRepository
from src.db.repositories.studio_storyboard import StudioStoryboardRepository
from src.integrations.suno.port import SunoAnalysis, SunoBeat, SunoSection
from src.studio.director.cuts import CutMenu, prepare_cut_menu
from src.studio.director.drafts import CastDraft, SceneDraft, ShotDraft, StoryboardDraft
from src.studio.errors import (
    AudioHasNoTimeline,
    AudioInUseByRun,
    AudioTooShortForStoryboard,
    DocumentIssue,
    StoryboardHasChildren,
    StoryboardIsCurrent,
    StoryboardLimitReached,
    StudioDocumentInvalid,
    TimelineHasStoryboards,
    TimelineInUseByRun,
    TrackHasNoAudio,
)
from src.studio.planner.context import RunContextSnapshot
from src.studio.run_requests import RunInputs, StoryboardRunRequest
from src.studio.services.mappers import run_out
from src.studio.services.run_kinds.base import require_inputs
from src.studio.services.storyboard import StoryboardService
from src.studio.services.timeline import TimelineService
from src.studio.services.track_audio import AudioSource
from src.studio.storyboard import Scene, Shot, ShotCast, StoryboardDocument, is_complete
from tests.library_holds_support import bearer, build_app
from tests.llm_support import FakeLlm
from tests.studio_runs_support import PRODUCT
from tests.studio_support import to_json
from tests.suno_support import (
    FakeSunoClient,
    FakeSunoOAuth,
    fixture_analysis,
    link,
    make_accounts,
)
from tests.timeline_support import DURATION_MS, committed_song, create_timeline
from tests.track_audio_support import Racer, attach_body, audio_service, committed_track

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from litestar import Litestar
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

    from src.api.schemas.studio import TimelineOut
    from src.api.schemas.studio_storyboards import StoryboardOut
    from src.api.services.external_accounts.service import ExternalAccountService
    from src.studio.director.context import AnalysisSummary
    from tests.library_holds_support import HoldWorld
    from tests.studio_runs_support import Actor, RunWorld
    from tests.timeline_support import Song


def _board(*, style: str | None = None) -> StoryboardDocument:
    return StoryboardDocument(
        aspect_ratio="16:9",
        style=style,
        scenes=(
            Scene(
                id=uuid4(),
                title="Harbour",
                shots=(
                    Shot(id=uuid4(), start_ms=0, end_ms=30_000, description="A light over water."),
                    Shot(id=uuid4(), start_ms=30_000, end_ms=DURATION_MS, description="It fades."),
                ),
            ),
        ),
    )


@pytest.fixture
async def song(hold_world: HoldWorld) -> Song:
    return await committed_song(hold_world, await hold_world.user())


@pytest.fixture
async def client(
    hold_world: HoldWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncTestClient[Litestar]]:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True, suno_link_active=True),
    )
    app = build_app(hold_world.factory, [StudioStoryboardController, SunoAnalysisImportController])
    async with AsyncTestClient(app=app) as client:
        yield client


async def test_storyboard_routes_and_audio_cascade(
    hold_world: HoldWorld,
    song: Song,
    client: AsyncTestClient[Litestar],
) -> None:
    incomplete, _ = await create_timeline(hold_world, song, song.variant(0))
    complete, _ = await create_timeline(hold_world, song, song.complete())
    base = f"/v1/studio/audio/{song.audio_id}/storyboards"
    headers = bearer(song.user.id)
    body = {"content": to_json(_board()), "timeline_id": str(complete.id)}
    wrong = await client.post(
        base, headers=headers, json={**body, "timeline_id": str(incomplete.id)}
    )
    assert (wrong.status_code, wrong.json()["error"]) == (409, "timeline_incomplete")
    wrong = await client.post(base, headers=headers, json={**body, "origin": "director"})
    assert wrong.status_code == 400

    first = await client.post(base, headers=headers, json=body)
    assert first.status_code == 201, first.text
    assert first.json()["origin"] == "user"
    assert first.json()["is_complete"] is True
    storyboard_id = first.json()["id"]
    replay = await client.post(base, headers=headers, json={**body, "make_current": True})
    assert (replay.status_code, replay.json()["id"]) == (200, storyboard_id)
    current = await client.put(
        f"{base}/current", headers=headers, json={"storyboard_id": storyboard_id}
    )
    assert current.status_code == 200, current.text
    assert (current.json()["current_storyboard_id"], current.json()["storyboard_count"]) == (
        storyboard_id,
        1,
    )
    child = await client.post(
        base,
        headers=headers,
        json={**body, "parent_id": storyboard_id, "content": to_json(_board(style="Film grain"))},
    )
    assert child.status_code == 201, child.text
    history = await client.get(f"{base}?limit=1", headers=headers)
    assert history.status_code == 200, history.text
    page = history.json()
    assert page["items"][0]["id"] == child.json()["id"]
    assert page["items"][0]["shot_count"] == 2
    assert "content" not in page["items"][0]
    older = await client.get(base, headers=headers, params={"cursor": page["next_cursor"]})
    assert older.json()["items"][0]["id"] == storyboard_id
    detail = await client.get(f"/v1/studio/storyboards/{storyboard_id}", headers=headers)
    assert detail.json() == first.json()
    refused = await client.delete(f"/v1/studio/storyboards/{storyboard_id}", headers=headers)
    assert (refused.status_code, refused.json()["error"]) == (409, StoryboardIsCurrent.code)
    await client.put(f"{base}/current", headers=headers, json={"storyboard_id": None})
    refused = await client.delete(f"/v1/studio/storyboards/{storyboard_id}", headers=headers)
    assert (refused.status_code, refused.json()["error"]) == (409, StoryboardHasChildren.code)

    async with hold_world.factory() as session:
        with pytest.raises(TimelineHasStoryboards) as error:
            await TimelineService(session).delete(complete.id, song.user.id, PRODUCT)
        assert error.value.detail == {"count": 2}
    async with hold_world.factory() as session, session.begin():
        await audio_service(session).delete(song.audio_id, song.user.id, PRODUCT)
    async with hold_world.factory() as session:
        for table in (StudioStoryboard, StudioAudioTimeline):
            assert (
                await session.scalar(
                    select(func.count()).where(table.audio_version_id == song.audio_id)
                )
                == 0
            )


async def test_limit_and_fk_backstop(
    hold_world: HoldWorld,
    song: Song,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeline, _ = await create_timeline(hold_world, song, song.complete())
    data = StoryboardCreate(content=_board(), timeline_id=timeline.id)
    monkeypatch.setattr("src.studio.services.storyboard.MAX_STORYBOARDS_PER_AUDIO", 1)
    async with hold_world.factory() as session, session.begin():
        service = StoryboardService(session)
        first = await service.create(
            song.audio_id, song.user.id, PRODUCT, data, origin=StudioStoryboardOrigin.USER
        )
        replay = await service.create(
            song.audio_id, song.user.id, PRODUCT, data, origin=StudioStoryboardOrigin.USER
        )
        assert not replay.created and replay.out.id == first.out.id
        with pytest.raises(StoryboardLimitReached):
            await service.create(
                song.audio_id,
                song.user.id,
                PRODUCT,
                replace(data, content=_board()),
                origin=StudioStoryboardOrigin.USER,
            )

    count = StudioStoryboardRepository.count_for_timeline
    called = False

    async def miss_first(self: StudioStoryboardRepository, target: UUID) -> int:
        nonlocal called
        if called:
            return await count(self, target)
        called = True
        return 0

    monkeypatch.setattr(StudioStoryboardRepository, "count_for_timeline", miss_first)
    async with hold_world.factory() as session, session.begin():
        with pytest.raises(TimelineHasStoryboards) as error:
            await TimelineService(session).delete(timeline.id, song.user.id, PRODUCT)
        assert error.value.detail == {"count": 1}


async def _connected_accounts(
    sessions: async_sessionmaker[AsyncSession], user_id: UUID
) -> ExternalAccountService:
    """The real account service over a fake authorization server, with the user connected."""
    accounts = make_accounts(sessions, FakeSunoOAuth())
    await link(accounts, user_id, PRODUCT)
    return accounts


@pytest.fixture
async def suno_fake(
    hold_world: HoldWorld, song: Song, monkeypatch: pytest.MonkeyPatch
) -> FakeSunoClient:
    """The Suno adapter behind the analysis import route, for the song's connected owner."""
    fake = FakeSunoClient()
    accounts = await _connected_accounts(hold_world.factory, song.user.id)
    monkeypatch.setattr(
        "src.api.dependencies.suno.get_suno_stack",
        lambda: SimpleNamespace(accounts=accounts, client=fake),
    )
    return fake


async def test_analysis_routes_share_one_asset_cache(
    hold_world: HoldWorld,
    song: Song,
    client: AsyncTestClient[Litestar],
    suno_fake: FakeSunoClient,
) -> None:
    owner = song.user
    asset = await hold_world.audio(owner, duration_ms=DURATION_MS)
    tracks = [await committed_track(hold_world, owner) for _ in range(2)]
    async with hold_world.factory() as session, session.begin():
        audios = [
            await audio_service(session).create(
                track,
                owner.id,
                PRODUCT,
                attach_body(asset),
                source=AudioSource.suno("clip-example"),
            )
            for track in tracks
        ]
    path = f"/v1/studio/audio/{audios[0].id}/analysis"
    headers = bearer(owner.id)
    post = path + "/imports/suno"
    empty = await client.get(path, headers=headers)
    assert (empty.status_code, empty.json()["error"]) == (404, "analysis_not_found")
    wrong_origin = await client.post(
        f"/v1/studio/audio/{song.audio_id}/analysis/imports/suno", headers=headers
    )
    assert (wrong_origin.status_code, wrong_origin.json()["error"]) == (409, "audio_not_from_suno")
    assert not suno_fake.calls

    suno_fake.analysis = SunoAnalysis(status="processing")
    pending = await client.post(post, headers=headers)
    assert (pending.status_code, pending.json()["error"], pending.headers["Retry-After"]) == (
        409,
        "suno_analysis_processing",
        "30",
    )
    suno_fake.analysis = SunoAnalysis(status="unavailable")
    unavailable = await client.post(post, headers=headers)
    assert (unavailable.status_code, unavailable.json()["error"]) == (
        422,
        "suno_analysis_unavailable",
    )

    suno_fake.analysis = replace_dataclass(fixture_analysis("analysis_complete"), duration_s=62.0)
    wrong = await client.post(post, headers=headers)
    assert (wrong.status_code, wrong.json()["error"]) == (422, "suno_analysis_mismatch")
    assert (await client.get(path, headers=headers)).status_code == 404

    complete = SunoAnalysis(
        status="complete",
        bpm=68.1,
        time_signature=4,
        duration_s=60,
        beats=(SunoBeat(0.1, 1), SunoBeat(0.1, 2), SunoBeat(0.8, 5), SunoBeat(61, 1)),
        sections=(
            SunoSection(0, 2, "x" * 45),
            SunoSection(2, 2, "Empty"),
            SunoSection(3, 61, "Over"),
        ),
    )
    suno_fake.analysis = complete
    created = await client.post(post, headers=headers)
    assert created.status_code == 201, created.text
    assert created.headers["Cache-Control"] == "no-store"
    body = created.json()
    assert (body["dropped_beats"], body["dropped_sections"]) == (2, 2)
    assert body["beats"] == [{"t_ms": 100, "bar": 1}, {"t_ms": 800, "bar": 5}]
    assert body["sections"] == [{"start_ms": 0, "end_ms": 2000, "label": "x" * 40}]
    other = await client.get(f"/v1/studio/audio/{audios[1].id}/analysis", headers=headers)
    assert other.json() == body
    async with hold_world.factory() as session:
        identity = (
            await session.execute(
                text("SELECT id, xmin::text FROM library_audio_analyses WHERE upload_id = :asset"),
                {"asset": asset.id},
            )
        ).one()
    unchanged = await client.post(post, headers=headers)
    assert (unchanged.status_code, unchanged.json()) == (200, body)
    async with hold_world.factory() as session:
        assert (
            identity
            == (
                await session.execute(
                    text(
                        "SELECT id, xmin::text FROM library_audio_analyses WHERE upload_id = :asset"
                    ),
                    {"asset": asset.id},
                )
            ).one()
        )

    # The duration arrives with the sections, so a read without them has neither.
    suno_fake.analysis = replace_dataclass(
        complete, status="processing", sections=(), duration_s=None
    )
    partial = await client.post(post, headers=headers)
    assert (partial.status_code, partial.json()["partial"], partial.json()["sections"]) == (
        202,
        True,
        [],
    )
    suno_fake.analysis = complete
    replaced = await client.post(post, headers=headers)
    replaced_body = replaced.json()
    assert replaced.status_code == 200
    assert {key: value for key, value in replaced_body.items() if key != "created_at"} == {
        key: value for key, value in body.items() if key != "created_at"
    }
    assert replaced_body["created_at"] > body["created_at"]
    async with hold_world.factory() as session:
        assert (
            await session.scalar(
                select(LibraryAudioAnalysis.id).where(LibraryAudioAnalysis.upload_id == asset.id)
            )
            == identity.id
        )


async def _suno_audio(world: HoldWorld, user: User) -> UUID:
    """A new track's audio version of a Suno song, on a 60 s file of its own."""
    asset = await world.audio(user, duration_ms=DURATION_MS)
    track_id = await committed_track(world, user)
    async with world.factory() as session, session.begin():
        audio = await audio_service(session).create(
            track_id, user.id, PRODUCT, attach_body(asset), source=AudioSource.suno("clip-example")
        )
    return audio.id


_BEAT_TIMES_MS = [100, 981, 1862, 2743, 3624, 4505, 5386, 6267]


async def test_analysis_is_imported_before_suno_knows_the_duration_then_completed(
    hold_world: HoldWorld,
    song: Song,
    client: AsyncTestClient[Litestar],
    suno_fake: FakeSunoClient,
) -> None:
    path = f"/v1/studio/audio/{await _suno_audio(hold_world, song.user)}/analysis"
    headers = bearer(song.user.id)
    beats_only = replace_dataclass(fixture_analysis("analysis_beats_only"), key="A minor")
    assert (beats_only.status, beats_only.duration_s, beats_only.sections) == (
        "processing",
        None,
        (),
    )

    suno_fake.analysis = beats_only
    partial = await client.post(f"{path}/imports/suno", headers=headers)
    assert partial.status_code == 202, partial.text
    stored = partial.json()
    assert (stored["partial"], stored["sections"]) == (True, [])
    assert (stored["bpm"], stored["time_signature"], stored["key"]) == (68.1, 4, "A minor")
    assert [beat["t_ms"] for beat in stored["beats"]] == _BEAT_TIMES_MS
    assert (await client.get(path, headers=headers)).json() == stored

    suno_fake.analysis = replace_dataclass(
        beats_only,
        status="complete",
        duration_s=60.0,
        sections=(SunoSection(0.0, 3.624, "Intro"), SunoSection(3.624, 60.0, "Verse")),
    )
    completed = await client.post(f"{path}/imports/suno", headers=headers)
    assert completed.status_code == 200, completed.text
    assert (completed.json()["partial"], completed.json()["beats"]) == (False, stored["beats"])
    assert completed.json()["sections"] == [
        {"start_ms": 0, "end_ms": 3624, "label": "Intro"},
        {"start_ms": 3624, "end_ms": 60_000, "label": "Verse"},
    ]
    assert (await client.get(path, headers=headers)).json() == completed.json()


async def test_analysis_whose_sections_run_failed_is_stored_with_its_beats(
    hold_world: HoldWorld,
    song: Song,
    client: AsyncTestClient[Litestar],
    suno_fake: FakeSunoClient,
) -> None:
    path = f"/v1/studio/audio/{await _suno_audio(hold_world, song.user)}/analysis"
    headers = bearer(song.user.id)
    suno_fake.analysis = replace_dataclass(
        fixture_analysis("analysis_beats_only"), status="complete"
    )

    created = await client.post(f"{path}/imports/suno", headers=headers)
    assert created.status_code == 201, created.text
    stored = created.json()
    assert (stored["partial"], stored["sections"], stored["dropped_beats"]) == (False, [], 0)
    assert [beat["t_ms"] for beat in stored["beats"]] == _BEAT_TIMES_MS
    assert (await client.get(path, headers=headers)).json() == stored


async def test_complete_description_only_analysis_is_unavailable_and_not_stored(
    hold_world: HoldWorld,
    song: Song,
    client: AsyncTestClient[Litestar],
    suno_fake: FakeSunoClient,
) -> None:
    from src.db.repositories.studio_track_audio import StudioTrackAudioRepository

    audio_id = await _suno_audio(hold_world, song.user)
    path = f"/v1/studio/audio/{audio_id}/analysis"
    suno_fake.analysis = SunoAnalysis(status="complete")

    response = await client.post(f"{path}/imports/suno", headers=bearer(song.user.id))

    assert (response.status_code, response.json()["error"]) == (
        422,
        "suno_analysis_unavailable",
    )
    assert (await client.get(path, headers=bearer(song.user.id))).status_code == 404
    async with hold_world.factory() as session:
        audio = await StudioTrackAudioRepository(session).get(
            audio_id, user_id=song.user.id, product_id=PRODUCT
        )
        assert audio is not None
        assert (
            await session.scalar(
                select(LibraryAudioAnalysis.id).where(
                    LibraryAudioAnalysis.upload_id == audio.asset_id
                )
            )
            is None
        )


async def test_unusable_import_does_not_replace_an_existing_analysis(
    hold_world: HoldWorld,
    song: Song,
    client: AsyncTestClient[Litestar],
    suno_fake: FakeSunoClient,
) -> None:
    from src.db.repositories.studio_track_audio import StudioTrackAudioRepository

    audio_id = await _suno_audio(hold_world, song.user)
    path = f"/v1/studio/audio/{audio_id}/analysis"
    headers = bearer(song.user.id)
    suno_fake.analysis = SunoAnalysis(
        status="complete",
        beats=(SunoBeat(0.1, 1),),
    )
    stored = await client.post(f"{path}/imports/suno", headers=headers)
    assert stored.status_code == 201, stored.text
    async with hold_world.factory() as session:
        audio = await StudioTrackAudioRepository(session).get(
            audio_id, user_id=song.user.id, product_id=PRODUCT
        )
        assert audio is not None
        original = (
            await session.execute(
                select(LibraryAudioAnalysis.id, text("xmin::text")).where(
                    LibraryAudioAnalysis.upload_id == audio.asset_id
                )
            )
        ).one()

    suno_fake.analysis = SunoAnalysis(status="complete")
    unavailable = await client.post(f"{path}/imports/suno", headers=headers)

    assert (unavailable.status_code, unavailable.json()["error"]) == (
        422,
        "suno_analysis_unavailable",
    )
    assert (await client.get(path, headers=headers)).json() == stored.json()
    async with hold_world.factory() as session:
        assert (
            await session.execute(
                select(LibraryAudioAnalysis.id, text("xmin::text")).where(
                    LibraryAudioAnalysis.upload_id == audio.asset_id
                )
            )
        ).one() == original


async def test_processing_analysis_with_only_dropped_beats_stays_processing(
    hold_world: HoldWorld,
    song: Song,
    client: AsyncTestClient[Litestar],
    suno_fake: FakeSunoClient,
) -> None:
    audio_id = await _suno_audio(hold_world, song.user)
    path = f"/v1/studio/audio/{audio_id}/analysis"
    suno_fake.analysis = SunoAnalysis(
        status="processing",
        beats=(SunoBeat(61.0, 1),),
    )

    response = await client.post(f"{path}/imports/suno", headers=bearer(song.user.id))

    assert (response.status_code, response.json()["error"], response.headers["Retry-After"]) == (
        409,
        "suno_analysis_processing",
        "30",
    )
    assert (await client.get(path, headers=bearer(song.user.id))).status_code == 404


async def test_complete_analysis_with_only_dropped_beats_is_unavailable(
    hold_world: HoldWorld,
    song: Song,
    client: AsyncTestClient[Litestar],
    suno_fake: FakeSunoClient,
) -> None:
    audio_id = await _suno_audio(hold_world, song.user)
    path = f"/v1/studio/audio/{audio_id}/analysis"
    suno_fake.analysis = SunoAnalysis(
        status="complete",
        duration_s=60.0,
        beats=(SunoBeat(61.0, 1),),
    )

    response = await client.post(f"{path}/imports/suno", headers=bearer(song.user.id))

    assert (response.status_code, response.json()["error"]) == (
        422,
        "suno_analysis_unavailable",
    )
    assert (await client.get(path, headers=bearer(song.user.id))).status_code == 404


async def test_analysis_network_call_has_no_request_transaction(
    hold_world: HoldWorld,
    song: Song,
) -> None:
    asset = await hold_world.audio(song.user, duration_ms=DURATION_MS)
    async with hold_world.factory() as session, session.begin():
        audio = await audio_service(session).create(
            song.track_id,
            song.user.id,
            PRODUCT,
            attach_body(asset),
            source=AudioSource.suno("clip-other"),
        )
    accounts = await _connected_accounts(hold_world.factory, song.user.id)
    async with hold_world.factory() as session:

        async def verify(_method: str) -> None:
            assert not session.in_transaction()

        fake = FakeSunoClient(
            on_call=verify,
            analysis=replace_dataclass(fixture_analysis("analysis_complete"), duration_s=60.0),
        )
        service = SunoAnalysisImportService(session, accounts=accounts, suno=fake)
        result, created = await service.import_for_audio(audio.id, song.user.id, PRODUCT)
        assert created and result.source == "suno"
        await session.rollback()


def _draft(
    *ends: str, cast: tuple[CastDraft, ...] = (), refusal: str | None = None
) -> StoryboardDraft:
    return StoryboardDraft(
        refusal=refusal,
        style="Soft film grain",
        scenes=(
            SceneDraft(
                title="Night tide",
                setting="Pier",
                section="s1",
                shots=tuple(
                    ShotDraft(
                        until=end,
                        description="Lights reflected in the water.",
                        camera="Wide",
                        cast=cast,
                    )
                    for end in ends
                ),
            ),
        )
        if ends
        else (),
    )


def _director_menu(
    song: Song, timeline: TimelineOut, analysis: AudioAnalysis | None = None
) -> CutMenu:
    """Build the same cut menu the storyboard handler sends to its director."""
    return prepare_cut_menu(
        timeline.content,
        song.plan,
        song.lyrics,
        analysis,
        DURATION_MS,
    )


def _draft_at(
    menu: CutMenu,
    *times_ms: int,
    cast: tuple[CastDraft, ...] = (),
    refusal: str | None = None,
) -> StoryboardDraft:
    keys = {point.t_ms: point.key for point in menu.points}
    return _draft(*(keys[time_ms] for time_ms in times_ms), cast=cast, refusal=refusal)


@pytest.fixture
async def director_inputs(
    run_world: RunWorld,
    hold_world: HoldWorld,
) -> tuple[Actor, Song, TimelineOut]:
    actor = await run_world.add_actor(artist=True)
    async with run_world.factory() as session:
        user = await session.get(User, actor.user_id)
    assert user is not None
    song = await committed_song(hold_world, user)
    async with run_world.factory() as session, session.begin():
        project = select(StudioTrack.library_project_id).where(StudioTrack.id == song.track_id)
        await session.execute(
            update(StudioProjectProfile)
            .where(StudioProjectProfile.library_project_id == project.scalar_subquery())
            .values(artist_id=actor.artist_id)
        )
    timeline, _ = await create_timeline(hold_world, song, song.complete(), make_current=True)
    return actor, song, timeline


async def test_director_save_revision_cast_context_and_privacy(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    actor, song, timeline = director_inputs
    menu = _director_menu(song, timeline)
    async with run_world.factory() as session, session.begin():
        saved = await StoryboardService(session).create(
            song.audio_id,
            actor.user_id,
            PRODUCT,
            StoryboardCreate(content=_board(), timeline_id=timeline.id, make_current=True),
            origin=StudioStoryboardOrigin.USER,
        )
        parent = saved.out
        member = await StudioCastMemberRepository(session).insert(
            user_id=actor.user_id,
            product_id=PRODUCT,
            name="PRIVATE-CAST",
            description="PRIVATE-DESCRIPTION",
            appearance="PRIVATE-APPEARANCE",
        )
        look = await StudioCastLookRepository(session).insert(
            member_id=member.id,
            user_id=actor.user_id,
            product_id=PRODUCT,
            name="Rain coat",
        )
    memory = await run_world.add_memory(actor, body="PRIVATE-MEMORY")
    request = StoryboardRunRequest(
        brief="PRIVATE-BRIEF",
        audio_version_id=song.audio_id,
        aspect_ratio="9:16",
        cast_member_ids=(member.id,),
        memory_ids=(memory,),
    )
    write = await run_world.submit(actor, song.track_id, request=request, key="director")
    replay = await run_world.submit(actor, song.track_id, request=request, key="director")
    assert replay.run.id == write.run.id and not replay.changed
    assert await run_world.balance(actor) == 9
    llm = FakeLlm(
        _draft_at(menu, 20_000, 20_000, 60_000),
        _draft_at(menu, 40_000, 60_000),
        _draft_at(menu, 20_000, 40_000, 60_000, cast=(CastDraft(member="m1", look="m1.l1"),)),
    )
    with capture_logs() as logs:
        (claimed,) = await run_world.drive(llm)

    finished = await run_world.run(write.run.id)
    assert finished.status == "succeeded", (finished.error_code, finished.error_detail)
    assert finished.llm_calls == 3
    assert finished.result_storyboard_id is not None
    assert run_out(finished).cast_member_ids_used == [member.id]
    assert finished.prompt_version == "storyboard-v1"
    assert finished.context_snapshot is not None
    snapshot = msgspec.convert(finished.context_snapshot, RunContextSnapshot)
    assert snapshot.snapshot_version == 4 and snapshot.analysis is None
    assert snapshot.director is not None and snapshot.director.parent_id == parent.id
    assert snapshot.cuts == _director_menu(song, timeline).points
    assert any("fill" in cut.reasons for cut in snapshot.cuts)
    assert "<artist_memories>" in llm.calls[0][1].content
    assert "No audio analysis or downbeat grid" in llm.calls[0][1].content
    assert "shot_order" in llm.calls[1][-1].content
    assert "shot_too_long" in llm.calls[2][-1].content
    assert claimed.context.director is not None
    for secret in (
        "PRIVATE-CAST",
        "PRIVATE-DESCRIPTION",
        "PRIVATE-APPEARANCE",
        "PRIVATE-BRIEF",
        "PRIVATE-MEMORY",
    ):
        assert secret in llm.calls[0][1].content
        assert secret not in repr(logs)
    for identifier in (member.id, look.id, memory, timeline.id, song.verse):
        assert str(identifier) not in llm.calls[0][1].content
    async with run_world.factory() as session:
        out = await StoryboardService(session).get(
            finished.result_storyboard_id, actor.user_id, PRODUCT
        )
        audio = await audio_service(session).get(song.audio_id, actor.user_id, PRODUCT)
    assert (out.origin, out.timeline_id, out.parent_id, out.content.aspect_ratio) == (
        StudioStoryboardOrigin.DIRECTOR,
        timeline.id,
        parent.id,
        "9:16",
    )
    assert out.is_complete and is_complete(out.content, duration_ms=DURATION_MS)
    assert out.content.scenes[0].shots[0].cast[0].look_id == look.id
    assert audio.current_storyboard_id == parent.id
    assert run_world.bus.run_events[-1].status == "succeeded"


async def test_director_completes_a_one_section_instrumental_with_fill_cuts(
    run_world: RunWorld,
    hold_world: HoldWorld,
) -> None:
    from src.api.schemas.studio import PlanVersionCreate, TrackAudioPatch
    from src.core.enums import StudioDocumentOrigin
    from src.studio.documents import PlanDocument, PlanSection
    from src.studio.services.version import DocumentVersionService
    from src.studio.timeline import SectionSpan, TimelineDocument

    actor = await run_world.add_actor(artist=True)
    async with run_world.factory() as session:
        user = await session.get(User, actor.user_id)
    assert user is not None
    song = await committed_song(hold_world, user)
    section_id = uuid4()
    plan = PlanDocument(
        title="Instrumental",
        instrumental=True,
        sections=(PlanSection(id=section_id, kind=StudioSectionKind.INSTRUMENTAL),),
    )
    async with run_world.factory() as session, session.begin():
        created, _ = await DocumentVersionService(session).create(
            song.track_id,
            PlanVersionCreate(content=plan, make_current=False),
            actor.user_id,
            PRODUCT,
            origin=StudioDocumentOrigin.USER,
        )
        await audio_service(session).patch(
            song.audio_id,
            actor.user_id,
            PRODUCT,
            TrackAudioPatch(plan_version_id=created.version.id, lyrics_version_id=None),
        )

    document = TimelineDocument(
        sections=(SectionSpan(section_id=section_id, start_ms=0, end_ms=DURATION_MS),)
    )
    timeline, _ = await create_timeline(hold_world, song, document, make_current=True)
    menu = prepare_cut_menu(document, plan, None, None, DURATION_MS)
    job = await run_world.submit(
        actor,
        song.track_id,
        request=StoryboardRunRequest(
            brief="Cut an instrumental storyboard.",
            audio_version_id=song.audio_id,
            timeline_id=timeline.id,
            cast_member_ids=(),
        ),
    )
    await run_world.drive(FakeLlm(_draft(*(point.key for point in menu.points[1:]))))

    finished, storyboard = await _finished_storyboard(run_world, actor, job.run.id)
    assert finished.status == "succeeded", (finished.error_code, finished.error_detail)
    assert len(storyboard.content.scenes[0].shots) == 15


@pytest.mark.parametrize(
    ("refusal", "expected"),
    [(None, "storyboard_invalid"), ("content_policy", "content_policy_refused")],
)
async def test_director_failure_is_refunded(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
    refusal: str | None,
    expected: str,
) -> None:
    actor, song, timeline = director_inputs
    menu = _director_menu(song, timeline)
    job = await run_world.submit(
        actor,
        song.track_id,
        request=StoryboardRunRequest(
            brief="Make a storyboard.",
            audio_version_id=song.audio_id,
            timeline_id=timeline.id,
            cast_member_ids=(),
            auto_fill=False,
        ),
    )
    draft = _draft(refusal=refusal) if refusal else _draft_at(menu, menu.points[1].t_ms)
    llm = FakeLlm(*([draft] if refusal else [draft] * 3))
    await run_world.drive(llm)
    row = await run_world.run(job.run.id)
    assert (row.status, row.error_code, row.result_storyboard_id) == ("failed", expected, None)
    assert llm.call_count == (1 if refusal else 3)
    assert all("<artist_memories>" not in message.content for message in llm.calls[0])
    assert await run_world.balance(actor) == 10


async def test_director_deletion_guards_and_cast_removed_before_claim(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    actor, song, timeline = director_inputs
    menu = _director_menu(song, timeline)
    async with run_world.factory() as session, session.begin():
        member = await StudioCastMemberRepository(session).insert(
            user_id=actor.user_id,
            product_id=PRODUCT,
            name="Performer",
            description=None,
            appearance=None,
        )
        await session.execute(
            update(StudioTrack)
            .where(StudioTrack.id == song.track_id)
            .values(current_audio_version_id=song.audio_id)
        )
    request = StoryboardRunRequest(brief="Storyboard", cast_member_ids=(member.id,))
    job = await run_world.submit(actor, song.track_id, request=request)
    async with run_world.factory() as session, session.begin():
        with pytest.raises(TimelineInUseByRun):
            await TimelineService(session).delete(timeline.id, actor.user_id, PRODUCT)
        with pytest.raises(AudioInUseByRun):
            await audio_service(session).delete(song.audio_id, actor.user_id, PRODUCT)
        await StudioCastMemberRepository(session).delete(
            member.id, user_id=actor.user_id, product_id=PRODUCT
        )
    await run_world.drive(FakeLlm(_draft_at(menu, 20_000, 40_000, 60_000)))
    finished = await run_world.run(job.run.id)
    assert finished.status == "succeeded", finished.error_detail
    assert finished.warnings == [{"code": "cast_member_unavailable", "count": 1}]
    assert run_out(finished).cast_member_ids_used == []
    assert finished.result_storyboard_id is not None
    async with run_world.factory() as session:
        result = await StoryboardService(session).get(
            finished.result_storyboard_id, actor.user_id, PRODUCT
        )
        assert result.parent_id is None and result.is_complete


async def _cast_member(
    world: RunWorld, actor: Actor, name: str, *, looks: tuple[str, ...] = ()
) -> tuple[UUID, list[UUID]]:
    owner = {"user_id": actor.user_id, "product_id": PRODUCT}
    async with world.factory() as session, session.begin():
        member = await StudioCastMemberRepository(session).insert(
            name=name, description=None, appearance=None, **owner
        )
        look_ids = [
            (
                await StudioCastLookRepository(session).insert(
                    member_id=member.id, name=look, **owner
                )
            ).id
            for look in looks
        ]
    return member.id, look_ids


async def _delete_member(world: RunWorld, actor: Actor, member_id: UUID) -> None:
    async with world.factory() as session, session.begin():
        assert await StudioCastMemberRepository(session).delete(
            member_id, user_id=actor.user_id, product_id=PRODUCT
        )


def _director_request(
    song: Song, timeline: TimelineOut, cast: tuple[UUID, ...]
) -> StoryboardRunRequest:
    return StoryboardRunRequest(
        brief="Storyboard",
        audio_version_id=song.audio_id,
        timeline_id=timeline.id,
        cast_member_ids=cast,
    )


async def _finished_storyboard(
    world: RunWorld, actor: Actor, run_id: UUID
) -> tuple[StudioRun, StoryboardOut]:
    finished = await world.run(run_id)
    assert finished.status == "succeeded", (finished.error_code, finished.error_detail)
    assert finished.result_storyboard_id is not None
    async with world.factory() as session:
        out = await StoryboardService(session).get(
            finished.result_storyboard_id, actor.user_id, PRODUCT
        )
    assert out.is_complete and is_complete(out.content, duration_ms=DURATION_MS)
    return finished, out


def _saved_cast(out: StoryboardOut) -> list[tuple[ShotCast, ...]]:
    return [shot.cast for scene in out.content.scenes for shot in scene.shots]


async def test_director_keeps_its_result_when_a_member_is_deleted_during_the_call(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    actor, song, timeline = director_inputs
    menu = _director_menu(song, timeline)
    member, _ = await _cast_member(run_world, actor, "Performer")
    job = await run_world.submit(
        actor, song.track_id, request=_director_request(song, timeline, (member,))
    )
    llm = FakeLlm(
        _draft_at(menu, 20_000, 40_000, 60_000, cast=(CastDraft(member="m1", look=None),)),
        before_call=lambda: _delete_member(run_world, actor, member),
    )
    await run_world.drive(llm)

    finished, out = await _finished_storyboard(run_world, actor, job.run.id)
    assert finished.warnings == [{"code": "cast_member_unavailable", "count": 1}]
    assert _saved_cast(out) == [(), (), ()]
    assert (out.origin, llm.call_count) == (StudioStoryboardOrigin.DIRECTOR, 1)
    # The member was in the prompt, and the paid result is kept, not refunded.
    assert run_out(finished).cast_member_ids_used == [member]
    assert await run_world.balance(actor) == 9


async def test_director_keeps_a_member_whose_look_is_deleted_during_the_call(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    actor, song, timeline = director_inputs
    menu = _director_menu(song, timeline)
    member, (look,) = await _cast_member(run_world, actor, "Performer", looks=("Rain coat",))
    job = await run_world.submit(
        actor, song.track_id, request=_director_request(song, timeline, (member,))
    )

    async def delete_look() -> None:
        async with run_world.factory() as session, session.begin():
            assert await StudioCastLookRepository(session).delete(
                look, member, user_id=actor.user_id, product_id=PRODUCT
            )

    await run_world.drive(
        FakeLlm(
            _draft_at(menu, 20_000, 40_000, 60_000, cast=(CastDraft(member="m1", look="m1.l1"),)),
            before_call=delete_look,
        )
    )

    finished, out = await _finished_storyboard(run_world, actor, job.run.id)
    # One look, however many shots wore it.
    assert finished.warnings == [{"code": "cast_look_unavailable", "count": 1}]
    assert _saved_cast(out) == [(ShotCast(cast_member_id=member, look_id=None),)] * 3


async def test_director_counts_cast_lost_before_and_during_the_run_in_one_warning(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    actor, song, timeline = director_inputs
    menu = _director_menu(song, timeline)
    early, _ = await _cast_member(run_world, actor, "Gone early")
    late, _ = await _cast_member(run_world, actor, "Gone late")
    stays, _ = await _cast_member(run_world, actor, "Stays")
    job = await run_world.submit(
        actor, song.track_id, request=_director_request(song, timeline, (early, late, stays))
    )
    await _delete_member(run_world, actor, early)
    both = (CastDraft(member="m1", look=None), CastDraft(member="m2", look=None))

    await run_world.drive(
        FakeLlm(
            _draft_at(menu, 20_000, 40_000, 60_000, cast=both),
            before_call=lambda: _delete_member(run_world, actor, late),
        )
    )

    finished, out = await _finished_storyboard(run_world, actor, job.run.id)
    assert finished.warnings == [{"code": "cast_member_unavailable", "count": 2}]
    assert _saved_cast(out) == [(ShotCast(cast_member_id=stays),)] * 3


async def test_director_reports_a_replaced_parent_with_the_cast_lost_during_the_call(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    actor, song, timeline = director_inputs
    menu = _director_menu(song, timeline)
    member, _ = await _cast_member(run_world, actor, "Performer")
    async with run_world.factory() as session, session.begin():
        parent = await StoryboardService(session).create(
            song.audio_id,
            actor.user_id,
            PRODUCT,
            StoryboardCreate(content=_board(), timeline_id=timeline.id, make_current=True),
            origin=StudioStoryboardOrigin.USER,
        )
    job = await run_world.submit(
        actor, song.track_id, request=_director_request(song, timeline, (member,))
    )

    async def delete_parent_and_member() -> None:
        async with run_world.factory() as session, session.begin():
            service = StoryboardService(session)
            await service.set_current(song.audio_id, actor.user_id, PRODUCT, None)
            await service.delete(parent.out.id, actor.user_id, PRODUCT)
        await _delete_member(run_world, actor, member)

    (claimed,) = await run_world.drive(
        FakeLlm(
            _draft_at(menu, 20_000, 40_000, 60_000, cast=(CastDraft(member="m1", look=None),)),
            before_call=delete_parent_and_member,
        )
    )

    assert claimed.context.director is not None
    assert claimed.context.director.parent_id == parent.out.id
    finished, out = await _finished_storyboard(run_world, actor, job.run.id)
    assert finished.warnings == [
        {"code": "parent_version_replaced"},
        {"code": "cast_member_unavailable", "count": 1},
    ]
    assert (out.parent_id, _saved_cast(out)) == (None, [(), (), ()])


async def test_a_users_storyboard_still_refuses_a_deleted_member(
    hold_world: HoldWorld,
    song: Song,
    client: AsyncTestClient[Litestar],
) -> None:
    timeline, _ = await create_timeline(hold_world, song, song.complete())
    owner = {"user_id": song.user.id, "product_id": PRODUCT}
    async with hold_world.factory() as session, session.begin():
        members = StudioCastMemberRepository(session)
        member = await members.insert(name="Performer", description=None, appearance=None, **owner)
        assert await members.delete(member.id, **owner)
    plain = _board()
    first_scene = plain.scenes[0]
    with_gone = replace(
        plain,
        scenes=(
            replace(
                first_scene,
                shots=tuple(
                    replace(shot, cast=(ShotCast(cast_member_id=member.id),))
                    for shot in first_scene.shots
                ),
            ),
        ),
    )

    refused = await client.post(
        f"/v1/studio/audio/{song.audio_id}/storyboards",
        headers=bearer(song.user.id),
        json={"content": to_json(with_gone), "timeline_id": str(timeline.id)},
    )
    assert (refused.status_code, refused.json()["error"]) == (422, "document_invalid")
    assert refused.json()["detail"]["issues"] == [
        {
            "path": f"scenes[0].shots[{index}].cast[0].cast_member_id",
            "code": "cast_member_not_found",
        }
        for index in range(2)
    ]

    # What the director may do instead: the document that is left is the one hashed, so it is
    # the same version as an identical one saved without the cast.
    async with hold_world.factory() as session, session.begin():
        service = StoryboardService(session)
        kept = await service.create(
            song.audio_id,
            song.user.id,
            PRODUCT,
            StoryboardCreate(content=plain, timeline_id=timeline.id),
            origin=StudioStoryboardOrigin.USER,
        )
        replayed = await service.create(
            song.audio_id,
            song.user.id,
            PRODUCT,
            StoryboardCreate(content=with_gone, timeline_id=timeline.id),
            origin=StudioStoryboardOrigin.DIRECTOR,
            drop_missing_cast=True,
        )
    assert (kept.created, kept.cast_removed, kept.looks_cleared) == (True, 0, 0)
    assert (replayed.created, replayed.cast_removed, replayed.looks_cleared) == (False, 1, 0)
    assert replayed.out.id == kept.out.id


async def test_director_intake_refuses_bad_inputs_before_reserving(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    actor, song, _ = director_inputs
    with pytest.raises(TrackHasNoAudio):
        await run_world.submit(
            actor, song.track_id, request=StoryboardRunRequest(brief="Storyboard")
        )
    with pytest.raises(StudioDocumentInvalid) as error:
        await run_world.submit(
            actor,
            song.track_id,
            request=StoryboardRunRequest(
                brief="Storyboard",
                audio_version_id=song.audio_id,
                cast_member_ids=(uuid4(),),
            ),
        )
    assert [item.code for item in error.value.issues] == ["cast_member_not_found"]
    async with run_world.factory() as session, session.begin():
        from src.db.models.studio import StudioTrackAudio

        await session.execute(
            update(StudioTrackAudio)
            .where(StudioTrackAudio.id == song.audio_id)
            .values(current_timeline_id=None)
        )
    with pytest.raises(AudioHasNoTimeline):
        await run_world.submit(
            actor,
            song.track_id,
            request=StoryboardRunRequest(
                brief="Storyboard",
                audio_version_id=song.audio_id,
            ),
        )
    assert await run_world.count_runs(actor) == 0
    assert await run_world.balance(actor) == 10


async def test_director_intake_refuses_audio_shorter_than_one_shot_before_reserving(
    run_world: RunWorld,
    hold_world: HoldWorld,
) -> None:
    from src.studio.timeline import LineSpan, SectionSpan, TimelineDocument

    actor = await run_world.add_actor(artist=True)
    async with run_world.factory() as session:
        user = await session.get(User, actor.user_id)
    assert user is not None
    song = await committed_song(hold_world, user, duration_ms=300)
    timeline_document = TimelineDocument(
        sections=(
            SectionSpan(section_id=song.verse, start_ms=0, end_ms=100),
            SectionSpan(section_id=song.chorus, start_ms=100, end_ms=200),
            SectionSpan(section_id=song.solo, start_ms=200, end_ms=300),
        ),
        lines=(
            LineSpan(section_id=song.verse, line_index=0, start_ms=1, end_ms=20),
            LineSpan(section_id=song.verse, line_index=1, start_ms=21, end_ms=40),
            LineSpan(section_id=song.chorus, line_index=0, start_ms=101, end_ms=120),
            LineSpan(section_id=song.chorus, line_index=1, start_ms=121, end_ms=140),
        ),
    )
    timeline, _ = await create_timeline(hold_world, song, timeline_document, make_current=True)
    assert timeline.is_complete

    with pytest.raises(AudioTooShortForStoryboard) as error:
        await run_world.submit(
            actor,
            song.track_id,
            request=StoryboardRunRequest(
                brief="Storyboard",
                audio_version_id=song.audio_id,
                timeline_id=timeline.id,
            ),
        )

    assert (error.value.status_code, error.value.detail) == (409, {"min_ms": 500})
    assert await run_world.count_runs(actor) == 0
    assert await run_world.balance(actor) == 10


@pytest.mark.parametrize(
    ("second_is_a_repeat", "expected"),
    [(True, "duplicate_cast"), (False, "cast_member_not_found")],
)
async def test_director_intake_tells_a_repeated_cast_id_from_an_unknown_one(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
    second_is_a_repeat: bool,
    expected: str,
) -> None:
    actor, song, timeline = director_inputs
    member, _ = await _cast_member(run_world, actor, "Performer")
    second = member if second_is_a_repeat else uuid4()

    with pytest.raises(StudioDocumentInvalid) as error:
        await run_world.submit(
            actor, song.track_id, request=_director_request(song, timeline, (member, second))
        )

    assert (error.value.status_code, error.value.issues) == (
        422,
        (DocumentIssue("cast_member_ids[1]", expected),),
    )
    assert await run_world.count_runs(actor) == 0
    assert await run_world.balance(actor) == 10


def test_snapshot_v3_and_existing_run_inputs_still_decode() -> None:
    v3 = {
        "snapshot_version": 3,
        "track_title": "Track",
        "artist": None,
        "concept": None,
        "content_rating": "sfw",
        "plan_version_id": None,
        "plan_content_hash": None,
        "current_plan": None,
        "lyrics_version_id": None,
        "lyrics_content_hash": None,
    }
    snapshot = msgspec.convert(v3, RunContextSnapshot)
    assert snapshot.snapshot_version == 3
    assert snapshot.cast == () and snapshot.cuts == () and snapshot.analysis is None
    plan_id = uuid4()
    old = StudioRun(
        kind="lyrics",
        inputs={
            "plan_version_id": str(plan_id),
            "language": "en",
            "lyrics_version_id": None,
        },
    )
    assert require_inputs(old) == RunInputs(plan_version_id=plan_id, language="en")


async def test_concurrent_storyboard_creates_use_distinct_numbers(
    hold_world: HoldWorld,
    song: Song,
    db_engine: AsyncEngine,
) -> None:
    timeline, _ = await create_timeline(hold_world, song, song.complete())

    async def create(session: AsyncSession) -> int:
        saved = await StoryboardService(session).create(
            song.audio_id,
            song.user.id,
            PRODUCT,
            StoryboardCreate(content=_board(), timeline_id=timeline.id),
            origin=StudioStoryboardOrigin.USER,
        )
        return saved.out.version_number

    racer = Racer(hold_world, create)
    async with hold_world.factory() as session, session.begin():
        first = await create(session)
        await racer.start()
        await racer.blocked(db_engine)
    assert (first, await racer.outcome()) == (1, 2)


async def test_director_uses_asset_analysis_and_the_default_performer(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    from src.core.enums import AudioAnalysisSource
    from src.core.library_ref import AssetRef
    from src.db.models.studio import StudioArtist
    from src.db.repositories.library_audio_analysis import LibraryAudioAnalysisRepository
    from src.db.repositories.studio_track_audio import StudioTrackAudioRepository

    actor, song, timeline = director_inputs
    analysis = AudioAnalysis(
        bpm=68.1,
        time_signature=4,
        key=None,
        beats=(AudioBeat(t_ms=9000, bar=1), AudioBeat(t_ms=14000, bar=5)),
        sections=(),
        dropped_beats=0,
        dropped_sections=0,
        partial=False,
    )
    async with run_world.factory() as session, session.begin():
        row = await StudioTrackAudioRepository(session).get(
            song.audio_id, user_id=actor.user_id, product_id=PRODUCT
        )
        assert row is not None
        await LibraryAudioAnalysisRepository(session).upsert(
            AssetRef(row.source, row.asset_id),
            AudioAnalysisSource.APEX,
            analysis,
            analyzer="test/v1+key/test",
        )
        member = await StudioCastMemberRepository(session).insert(
            user_id=actor.user_id,
            product_id=PRODUCT,
            name="Night swimmer",
            description=None,
            appearance=None,
        )
        await session.execute(
            update(StudioArtist)
            .where(StudioArtist.id == actor.artist_id)
            .values(performer_cast_member_id=member.id)
        )

    job = await run_world.submit(
        actor,
        song.track_id,
        request=StoryboardRunRequest(
            brief="Storyboard", audio_version_id=song.audio_id, timeline_id=timeline.id
        ),
    )
    menu = _director_menu(song, timeline, analysis)
    llm = FakeLlm(
        _draft_at(menu, 20_000, 40_000, 60_000, cast=(CastDraft(member="m1", look=None),))
    )
    (claimed,) = await run_world.drive(llm)
    assert [
        (cut.t_ms, cut.reasons) for cut in claimed.context.cuts if "downbeat" in cut.reasons
    ] == [(9000, ("downbeat",))]
    assert claimed.context.analysis is not None and claimed.context.analysis.downbeat_count == 1
    assert "bpm: 68.1" in llm.calls[0][1].content
    finished = await run_world.run(job.run.id)
    assert finished.status == "succeeded"
    assert run_out(finished).cast_member_ids_used == [member.id]


async def test_director_cuts_on_the_downbeats_of_a_beats_only_import(
    run_world: RunWorld,
    hold_world: HoldWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    from src.api.services.suno_analysis import normalize_analysis
    from src.core.library_ref import AssetRef
    from src.db.repositories.studio_track_audio import StudioTrackAudioRepository

    actor, song, timeline = director_inputs
    async with run_world.factory() as session:
        user = await session.get(User, actor.user_id)
        row = await StudioTrackAudioRepository(session).get(
            song.audio_id, user_id=actor.user_id, product_id=PRODUCT
        )
    assert user is not None and row is not None
    # The analysis is a fact of the file: import it through a Suno version of the same asset.
    other_track = await committed_track(hold_world, user)
    async with run_world.factory() as session, session.begin():
        suno_audio = await audio_service(session).create(
            other_track,
            actor.user_id,
            PRODUCT,
            attach_body(AssetRef(row.source, row.asset_id)),
            source=AudioSource.suno("clip-example"),
        )
    fake = FakeSunoClient(analysis=fixture_analysis("analysis_beats_only"))
    accounts = await _connected_accounts(run_world.factory, actor.user_id)
    async with run_world.factory() as session:
        imported, _ = await SunoAnalysisImportService(
            session, accounts=accounts, suno=fake
        ).import_for_audio(suno_audio.id, actor.user_id, PRODUCT)
        await session.commit()
    assert (imported.partial, imported.sections) == (True, ())
    analysis = normalize_analysis(fixture_analysis("analysis_beats_only"), DURATION_MS)

    job = await run_world.submit(
        actor,
        song.track_id,
        request=StoryboardRunRequest(
            brief="Storyboard",
            audio_version_id=song.audio_id,
            timeline_id=timeline.id,
            cast_member_ids=(),
        ),
    )
    menu = _director_menu(song, timeline, analysis)
    llm = FakeLlm(_draft_at(menu, 20_000, 40_000, 60_000))
    (claimed,) = await run_world.drive(llm)

    # The downbeat at 100 ms merges into the first section's start; the next stands alone.
    downbeats = [cut.t_ms for cut in claimed.context.cuts if "downbeat" in cut.reasons]
    assert downbeats == [0, 3624]
    assert claimed.context.analysis is not None
    assert (claimed.context.analysis.bpm, claimed.context.analysis.downbeat_count) == (68.1, 2)
    assert "No audio analysis or downbeat grid" not in llm.calls[0][1].content
    finished = await run_world.run(job.run.id)
    assert finished.status == "succeeded", (finished.error_code, finished.error_detail)


async def _drive_over_two_analyses(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
    *,
    chosen: str | None,
) -> AnalysisSummary:
    """Run the director on a file that has a partial ``suno`` and a complete ``apex`` analysis.

    Automatic prefers the complete one (``apex``), so ``chosen = "suno"`` is only honoured if the
    run reads the user's choice.
    """
    from src.core.enums import AudioAnalysisSource
    from src.core.library_ref import AssetRef
    from src.db.repositories.library_audio_analysis import LibraryAudioAnalysisRepository
    from src.db.repositories.studio_track_audio import StudioTrackAudioRepository

    actor, song, timeline = director_inputs
    beats = (AudioBeat(t_ms=9000, bar=1), AudioBeat(t_ms=14000, bar=5))

    def analysis(bpm: float, *, partial: bool) -> AudioAnalysis:
        return AudioAnalysis(
            bpm=bpm,
            time_signature=4,
            key=None,
            beats=beats,
            sections=(),
            dropped_beats=0,
            dropped_sections=0,
            partial=partial,
        )

    async with run_world.factory() as session, session.begin():
        audio = StudioTrackAudioRepository(session)
        row = await audio.get(song.audio_id, user_id=actor.user_id, product_id=PRODUCT)
        assert row is not None
        analyses = LibraryAudioAnalysisRepository(session)
        asset = AssetRef(row.source, row.asset_id)
        await analyses.upsert(
            asset, AudioAnalysisSource.SUNO, analysis(90.0, partial=True), analyzer=None
        )
        await analyses.upsert(
            asset,
            AudioAnalysisSource.APEX,
            analysis(68.1, partial=False),
            analyzer="test/v1+key/test",
        )
        if chosen is not None:
            await audio.update(
                song.audio_id, user_id=actor.user_id, product_id=PRODUCT, analysis_source=chosen
            )

    await run_world.submit(
        actor,
        song.track_id,
        request=StoryboardRunRequest(
            brief="Storyboard",
            audio_version_id=song.audio_id,
            timeline_id=timeline.id,
            cast_member_ids=(),
        ),
    )
    menu = _director_menu(song, timeline, analysis(68.1, partial=False))
    llm = FakeLlm(_draft_at(menu, 20_000, 40_000, 60_000))
    (claimed,) = await run_world.drive(llm)
    assert claimed.context.analysis is not None
    return claimed.context.analysis


async def test_without_a_choice_the_director_reads_the_complete_analysis(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    from src.core.enums import AudioAnalysisSource

    summary = await _drive_over_two_analyses(run_world, director_inputs, chosen=None)

    assert (summary.source, summary.bpm) == (AudioAnalysisSource.APEX, 68.1)


async def test_the_director_reads_the_analysis_the_user_chose(
    run_world: RunWorld,
    director_inputs: tuple[Actor, Song, TimelineOut],
) -> None:
    from src.core.enums import AudioAnalysisSource

    summary = await _drive_over_two_analyses(run_world, director_inputs, chosen="suno")

    assert (summary.source, summary.bpm) == (AudioAnalysisSource.SUNO, 90.0)
