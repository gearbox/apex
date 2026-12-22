"""Track list filters, filter-bound cursors, and safe detail sections."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import msgspec
import pytest

from src.api.dependencies.mcp import get_studio_catalog_service
from src.api.mcp.principal import McpPrincipal
from src.api.schemas.studio import ArtistCreate, ArtworkPut, TrackPatch
from src.api.services.mcp.errors import BadToolRequest, InvalidToolCursor
from src.core.enums import AudioAnalysisSource, StudioReleaseKind, SunoSongStatus, SunoVoiceSource
from src.db.models.library import LibraryAudioAnalysis
from src.db.repositories.studio_suno import StudioSunoRepository
from src.studio.errors import StudioNotFound
from src.studio.services.export import ExportService
from src.studio.services.track_audio import AudioSource
from tests.library_holds_support import make_audio_upload, make_upload
from tests.studio_support import make_lyrics, make_plan
from tests.track_audio_support import attach_body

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


async def test_filters(studio: StudioWorld, db_session: AsyncSession) -> None:
    world = studio
    artist = await world.artists.create(
        world.user_id, world.product_id, ArtistCreate(name="Track filter artist")
    )
    await world.enable(artist_id=artist.id, kind=StudioReleaseKind.ALBUM)
    attached = await world.new_track("Needle with audio")
    matching = await world.new_track("Needle without audio")
    other_title = await world.new_track("Different title")
    asset = await make_audio_upload(db_session, world.user)
    audio = await world.audio.create(
        attached,
        world.user_id,
        world.product_id,
        attach_body(asset, label="Catalog test audio"),
        source=AudioSource.upload(),
    )
    await world.versions.set_current(
        attached,
        world.user_id,
        world.product_id,
        plan_version_id=msgspec.UNSET,
        lyrics_version_id=msgspec.UNSET,
        audio_version_id=audio.id,
    )
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    by_project = await service.list_tracks(principal, project_id=world.project_id)
    by_artist = await service.list_tracks(principal, artist_id=artist.id)
    by_title = await service.list_tracks(principal, query="needle")
    with_audio = await service.list_tracks(principal, has_audio=True)
    without_audio = await service.list_tracks(principal, has_audio=False)
    combined = await service.list_tracks(
        principal,
        project_id=world.project_id,
        artist_id=artist.id,
        query="needle",
        has_audio=False,
    )

    assert {item.id for item in by_project.items} == {attached, matching, other_title}
    assert {item.id for item in by_artist.items} == {attached, matching, other_title}
    assert {item.id for item in by_title.items} == {attached, matching}
    assert [item.id for item in with_audio.items] == [attached]
    assert {item.id for item in without_audio.items} == {matching, other_title}
    assert [item.id for item in combined.items] == [matching]


async def test_a_cursor_belongs_to_its_filters(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    await world.enable()
    await world.new_track("Cursor needle one")
    await world.new_track("Cursor needle two")
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    page = await service.list_tracks(principal, query="needle", limit=1)
    assert page.next_cursor is not None
    following = await service.list_tracks(
        principal, query="needle", limit=1, cursor=page.next_cursor
    )
    assert following.items
    with pytest.raises(InvalidToolCursor):
        await service.list_tracks(principal, query="other", limit=1, cursor=page.next_cursor)


async def test_list_queries_are_stripped(studio: StudioWorld, db_session: AsyncSession) -> None:
    world = studio
    artist = await world.artists.create(
        world.user_id, world.product_id, ArtistCreate(name="Whitespace query artist")
    )
    await world.enable(artist_id=artist.id)
    await world.new_track("one two")
    await world.new_track("one three")
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    with pytest.raises(BadToolRequest):
        await service.list_tracks(principal, query="   ")
    with pytest.raises(BadToolRequest):
        await service.list_artist_memories(principal, artist.id, query="   ")

    matching = await service.list_tracks(principal, query="  one ")
    assert {track.title for track in matching.items} == {"one two", "one three"}

    first = await service.list_tracks(principal, query="one", limit=1)
    assert first.next_cursor is not None
    second = await service.list_tracks(principal, query=" one ", limit=1, cursor=first.next_cursor)
    assert second.items


async def test_track_detail_returns_defaults_and_handles_missing_plan(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    await world.enable()
    no_plan = await world.new_track("No plan")
    with_plan = await world.new_track("Has plan")
    await world.plan(with_plan, make_plan())
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    missing = await service.get_track(principal, no_plan)
    detail = await service.get_track(principal, with_plan)
    with pytest.raises(BadToolRequest):
        await service.get_track(principal, with_plan, include=[])
    assert missing.included == ["plan", "lyrics", "audio", "releases", "release_kit"]
    assert missing.plan is None and missing.lyrics is None and missing.audio is None
    assert detail.plan is not None
    assert detail.plan.content.idea is None
    assert detail.suno is None and detail.analysis is None
    plan_only = await service.get_track(principal, with_plan, include=["plan"])
    assert plan_only.included == ["plan"]
    assert plan_only.release_kit is None


async def test_release_kit_and_project_artwork_are_facts_only(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    await world.enable()
    track_id = await world.new_track("Release kit facts")
    await world.tracks.patch(
        track_id,
        world.user_id,
        world.product_id,
        TrackPatch(caption="A small caption", story="Line one\nLine two"),
    )
    album_art = await make_upload(db_session, world.user, width=3200, height=3200)
    await world.artwork.set_project(
        world.project_id,
        world.user_id,
        world.product_id,
        ArtworkPut(asset=f"upload:{album_art.id}"),
    )
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    track = await service.get_track(principal, track_id)
    project = await service.get_project(principal, world.project_id)
    assert track.release_kit is not None
    assert (track.release_kit.caption, track.release_kit.story) == (
        "A small caption",
        "Line one\nLine two",
    )
    assert track.release_kit.artwork is not None
    assert track.release_kit.artwork.source == "project"
    assert track.release_kit.artwork.distribution_ready is True
    assert project.artwork is not None and project.artwork.source == "project"
    await db_session.commit()

    track_art = await make_upload(db_session, world.user, width=1000, height=1000)
    await world.artwork.set_track(
        track_id,
        world.user_id,
        world.product_id,
        ArtworkPut(asset=f"upload:{track_art.id}"),
    )
    await db_session.commit()
    track_with_art = await service.get_track(principal, track_id)
    assert track_with_art.release_kit is not None
    assert track_with_art.release_kit.artwork is not None
    assert track_with_art.release_kit.artwork.source == "track"

    payloads = " ".join(
        msgspec.json.encode(value).decode("utf-8") for value in (track, track_with_art, project)
    )
    for forbidden in ("http", "/v1/", "upload:", "output:", album_art.storage_key):
        assert forbidden not in payloads


async def test_lyrics_lines_appear_once(studio: StudioWorld, db_session: AsyncSession) -> None:
    world = studio
    await world.enable()
    track_id = await world.new_track("Lyrics payload")
    plan_document = make_plan()
    plan_out, _ = await world.plan(track_id, plan_document)
    await world.lyrics(
        track_id,
        make_lyrics((plan_document.sections[0].id, ["line appears once"])),
        plan_out.version.id,
    )
    await db_session.commit()

    service = await get_studio_catalog_service(db_session)
    detail = await service.get_track(_principal(world), track_id)
    assert detail.lyrics is not None
    encoded = msgspec.json.encode(detail.lyrics).decode("utf-8")
    decoded = msgspec.json.decode(encoded)
    assert "content" not in decoded
    assert encoded.count("line appears once") == 1


async def test_get_track_returns_not_found_for_an_unowned_id(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    await db_session.commit()
    service = await get_studio_catalog_service(db_session)
    with pytest.raises(StudioNotFound):
        await service.get_track(_principal(world), uuid4())


async def test_track_detail_optional_sections_use_the_exporter_and_limit_songs(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    artist = await world.artists.create(
        world.user_id,
        world.product_id,
        ArtistCreate(
            name="Suno catalog artist",
            aesthetic_references=["blue hour"],
            suno_voice_id="private-voice-id",
        ),
    )
    await world.enable(artist_id=artist.id)
    track_id = await world.new_track("Suno catalog track")
    plan_document = make_plan(
        title="Suno catalog track",
        idea="whole private idea",
        references=["reference"],
    )
    plan_out, _ = await world.plan(track_id, plan_document)
    lyrics_out, _ = await world.lyrics(
        track_id,
        make_lyrics((plan_document.sections[0].id, ["private lyric line"])),
        plan_out.version.id,
    )
    repo = StudioSunoRepository(db_session)
    generation = await repo.insert_generation(
        generation_id=uuid4(),
        user_id=world.user_id,
        product_id=world.product_id,
        track_id=track_id,
        idempotency_key=uuid4().hex,
        request_hash="0" * 64,
        plan_version_id=plan_out.version.id,
        lyrics_version_id=lyrics_out.version.id,
        payload={"instrumental": False},
        voice_source=SunoVoiceSource.NONE,
    )
    kept_ref = "kept-song-19"
    for index in range(21):
        external_ref = kept_ref if index == 19 else f"song-{index}"
        song = await repo.insert_song(
            generation=generation,
            external_ref=external_ref,
            position=index,
            status=SunoSongStatus.COMPLETE,
        )
        await repo.update_song(
            song.id,
            status=SunoSongStatus.COMPLETE,
            title=f"Suno song {index}",
            duration_ms=180_000,
            image_url="https://images.example/private-image.jpg",
            song_url="javascript:alert(1)" if index == 20 else f"https://music.example/{index}",
        )
    upload = await make_audio_upload(db_session, world.user)
    audio = await world.audio.create(
        track_id,
        world.user_id,
        world.product_id,
        attach_body(upload, label="kept song"),
        source=AudioSource.suno(kept_ref),
    )
    await world.versions.set_current(
        track_id,
        world.user_id,
        world.product_id,
        plan_version_id=plan_out.version.id,
        lyrics_version_id=lyrics_out.version.id,
        audio_version_id=audio.id,
    )
    db_session.add(
        LibraryAudioAnalysis(
            id=uuid4(),
            upload_id=upload.id,
            source=AudioAnalysisSource.APEX.value,
            analyzer="fake/v1+key/kk-v1",  # an apex row always names its analyzer (a CHECK)
            bpm=123.45,
            time_signature=4,
            key="Am",
            beats=[{"start_ms": 100}],
            sections=[{"start_ms": 0, "end_ms": 1000, "label": "Verse"}],
            dropped_beats=0,
            dropped_sections=0,
            partial=True,
        )
    )
    await db_session.commit()

    export = await ExportService(db_session).render_suno(track_id, world.user_id, world.product_id)
    await db_session.commit()
    service = await get_studio_catalog_service(db_session)
    principal = _principal(world)
    default = await service.get_track(principal, track_id)
    suno_only = await service.get_track(principal, track_id, include=["suno"])
    analysis_only = await service.get_track(principal, track_id, include=["analysis"])

    assert default.included == ["plan", "lyrics", "audio", "releases", "release_kit"]
    assert default.plan is not None and default.plan.content.idea == "whole private idea"
    assert default.plan.content.references == ("reference",)
    assert default.lyrics is not None and default.lyrics.sections[0].kind is not None
    assert default.audio is not None and default.audio.version_count == 1
    assert suno_only.suno is not None
    assert suno_only.suno.style == export.style
    assert suno_only.suno.exclude == export.exclude
    assert suno_only.suno.lyrics == export.lyrics
    assert suno_only.suno.instrumental == export.instrumental
    assert suno_only.suno.warnings == [warning.code for warning in export.warnings]
    assert suno_only.suno.suno_songs_total == 21
    assert len(suno_only.suno.songs) == 20
    assert suno_only.suno.songs[0].title == "Suno song 20"
    assert suno_only.suno.songs[0].song_url is None
    kept = next(song for song in suno_only.suno.songs if song.title == "Suno song 19")
    assert kept.kept is True
    assert all(
        song.song_url is None or song.song_url.startswith("https://")
        for song in suno_only.suno.songs
    )
    assert not hasattr(suno_only.suno.songs[0], "image_url")
    assert analysis_only.analysis is not None
    assert analysis_only.analysis.bpm == 123.45
    assert len(analysis_only.analysis.sections) == 1
    section = analysis_only.analysis.sections[0]
    assert (section.start_ms, section.end_ms, section.label) == (0, 1000, "Verse")
    assert not hasattr(analysis_only.analysis, "beats")
