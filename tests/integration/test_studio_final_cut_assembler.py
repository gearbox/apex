"""The assembler: the video it makes, and what happens when it cannot make one (S4c).

``test_assembly_produces_a_frame_exact_video_with_only_the_song`` runs real ffmpeg end to end;
the others use a fake encoder that "makes" a tiny valid MP4, which the real ingest then stores.
"""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
import structlog
from msgspec.structs import replace
from PIL import Image
from sqlalchemy import select, text

from src.api.services.content_proxy import ContentProxyService
from src.api.services.library import LibraryService
from src.api.services.media_tools import MediaToolExitError, MediaToolTimeoutError
from src.core.enums import AssetDeleteOutcome
from src.core.product_registry import VEX_CONFIG
from src.db.models.billing import TokenTransaction
from src.db.models.library import LibraryAssetHold
from src.studio.errors import FinalCutInProgress, FinalCutNotFound
from src.studio.final_cut import frame_at
from src.studio.services.storyboard import StoryboardService
from src.studio.services.track import TrackService
from src.studio.services.track_audio import AudioSource
from tests.audio_support import require_ffmpeg
from tests.library_holds_support import make_holds
from tests.studio_final_cut_support import (
    PRODUCT,
    CutWorld,
    FakeEncoder,
    MemoryStorage,
    ffmpeg,
    make_tiny_mp4,
)
from tests.track_audio_support import attach_body, audio_service

if TYPE_CHECKING:
    from uuid import UUID

pytestmark = pytest.mark.asyncio
_HAS_PROC_CHILDREN = Path("/proc/self/task").exists()


@pytest.fixture(scope="module")
def tiny_mp4(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return make_tiny_mp4(tmp_path_factory.mktemp("tiny"))


@pytest.fixture(autouse=True)
def _poster(monkeypatch: pytest.MonkeyPatch) -> None:
    """The poster extractor runs a fixed ``/usr/bin/ffmpeg``: give it a picture instead."""
    buffer = io.BytesIO()
    Image.new("RGB", (640, 360), (20, 40, 80)).save(buffer, format="PNG")

    async def poster(data: bytes) -> bytes:  # noqa: ARG001
        return buffer.getvalue()

    monkeypatch.setattr("src.api.services.user_content.extract_video_thumbnail", poster)


async def _ledger(world: CutWorld, cut_id: UUID) -> list[tuple[str, int]]:
    async with world.sessions()() as session:
        rows = await session.execute(
            select(TokenTransaction.transaction_type, TokenTransaction.amount)
            .where(TokenTransaction.job_id == cut_id)
            .order_by(TokenTransaction.created_at)
        )
        return [(kind, amount) for kind, amount in rows.all()]


async def _cut_holds(world: CutWorld) -> list[LibraryAssetHold]:
    async with world.sessions()() as session:
        rows = await session.execute(
            select(LibraryAssetHold).where(
                LibraryAssetHold.user_id == world.user_id,
                LibraryAssetHold.holder_kind == "studio.final_cut",
            )
        )
        return list(rows.scalars().all())


def _statuses(world: CutWorld) -> list[str]:
    return [
        payload.status  # type: ignore[attr-defined]
        for _, kind, payload in world.bus.events
        if kind.value == "studio.final_cut.updated"
    ]


def _configure(world: CutWorld, **settings: object) -> None:
    """Change settings for the worker under test; ``model_copy`` deliberately skips bounds."""
    world.takes.settings = world.takes.settings.model_copy(update=settings)


async def _queued(world: CutWorld) -> UUID:
    await world.ready()
    return (await world.request()).row.id


async def _completed(world: CutWorld, tiny: bytes, cut_id: UUID) -> Any:
    await world.assembler(FakeEncoder(tiny)).run_once()
    row = await world.row(cut_id)
    assert row.status == "completed", row.error_code
    return row


# -- the video ---------------------------------------------------------------------------------


def _probe(path: Path, *args: str) -> dict[str, Any]:
    result = subprocess.run(  # noqa: S603 - a probe of a file the test wrote
        ["ffprobe", "-v", "error", *args, "-of", "json", str(path)],
        check=True,
        capture_output=True,
    )
    return json.loads(result.stdout)


def _clip(directory: Path, name: str, *, size: str, rate: int, seconds: int) -> bytes:
    """A take as a provider returns it: a picture with its own (8 kHz) sound."""
    target = directory / name
    ffmpeg(
        *("-f", "lavfi", "-i", f"testsrc=size={size}:rate={rate}:duration={seconds}"),
        *("-f", "lavfi", "-i", f"sine=frequency=8000:duration={seconds}"),
        *("-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"),
        *("-c:a", "aac", "-shortest", "-f", "mp4", str(target)),
    )
    return target.read_bytes()


def _loudest_db_above_4khz(path: Path) -> float:
    result = subprocess.run(  # noqa: S603 - measures a file the test wrote
        [
            *("ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-vn"),
            *("-af", "highpass=f=4000,highpass=f=4000,volumedetect", "-f", "null", "-"),
        ],
        check=True,
        capture_output=True,
    )
    report = result.stderr.decode()
    return float(report.split("max_volume:")[1].split("dB")[0])


async def test_assembly_produces_a_frame_exact_video_with_only_the_song(
    cut_world: CutWorld, tmp_path: Path
) -> None:
    clips = {
        0: _clip(tmp_path, "a.mp4", size="1920x1080", rate=30, seconds=4),
        1: _clip(tmp_path, "b.mp4", size="1280x720", rate=30, seconds=6),
        2: _clip(tmp_path, "c.mp4", size="640x360", rate=24, seconds=20),  # 5 s short
        3: _clip(tmp_path, "d.mp4", size="360x640", rate=30, seconds=25),  # 9:16
    }
    song = tmp_path / "song.wav"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=60", str(song))
    await cut_world.put_song(song.read_bytes())
    await cut_world.ready(clips=clips)
    cut_id = (await cut_world.request()).row.id
    async with cut_world.sessions()() as session, session.begin():  # a small frame, for speed
        await session.execute(
            text("UPDATE studio_final_cuts SET width = 320, height = 180 WHERE id = :id"),
            {"id": cut_id},
        )

    with structlog.testing.capture_logs() as logs:
        await cut_world.assembler().run_once()

    row = await cut_world.row(cut_id)
    assert row.status == "completed", (row.error_code, logs)
    videos = [image for image in await cut_world.studio_videos() if not image.is_thumbnail]
    assert [video.id for video in videos] == [row.video_upload_id]
    result = tmp_path / "cut.mp4"
    result.write_bytes(cut_world.storage.objects[videos[0].storage_key])

    streams = _probe(
        result,
        "-count_frames",
        "-show_entries",
        "stream=codec_type,codec_name,width,height,r_frame_rate,nb_read_frames,duration",
    )["streams"]
    video_streams = [stream for stream in streams if stream["codec_type"] == "video"]
    audio_streams = [stream for stream in streams if stream["codec_type"] == "audio"]
    assert len(video_streams) == len(audio_streams) == 1
    picture, sound = video_streams[0], audio_streams[0]
    assert (picture["codec_name"], picture["width"], picture["height"]) == ("h264", 320, 180)
    assert picture["r_frame_rate"] == "30/1"
    assert int(picture["nb_read_frames"]) == frame_at(60_000) == 1800
    assert sound["codec_name"] == "aac"
    assert float(sound["duration"]) == pytest.approx(60.0, abs=0.025)
    assert _loudest_db_above_4khz(result) < -40.0  # no take's 8 kHz tone survived
    decoded = await asyncio.to_thread(
        subprocess.run,  # decodes a file the test wrote
        ["ffmpeg", "-v", "error", "-i", str(result), "-f", "null", "-"],
        check=True,
        capture_output=True,
    )
    assert decoded.stderr == b""
    completed = [log for log in logs if log["event"] == "studio.final_cut.completed"]
    assert [log["padded_frames"] for log in completed] == [150]


# -- the finished cut ----------------------------------------------------------------------------


async def test_completed_cut_is_a_held_studio_upload(cut_world: CutWorld, tiny_mp4: bytes) -> None:
    takes = await cut_world.ready()
    cut_id = (await cut_world.request()).row.id

    row = await _completed(cut_world, tiny_mp4, cut_id)

    stored = await cut_world.studio_videos()
    video = next(image for image in stored if not image.is_thumbnail)
    thumbnails = [image for image in stored if image.is_thumbnail]
    assert (row.video_upload_id, row.attempts, row.lease_token) == (video.id, 1, None)
    assert row.completed_at is not None
    assert video.content_type == "video/mp4"
    assert video.display_filename is not None
    assert video.display_filename.endswith(" (music video).mp4")
    assert thumbnails
    assert {image.origin for image in stored} == {"studio_final_cut"}
    holds = await _cut_holds(cut_world)
    assert [(hold.id, hold.holder_id, hold.upload_id) for hold in holds] == [
        (row.hold_id, cut_id, video.id)
    ]
    assert _statuses(cut_world) == ["queued", "running", "completed"]
    assert cut_world.bus.events[-1][2].video_id == video.id  # type: ignore[attr-defined]
    async with cut_world.sessions()() as session:
        out = await cut_world.service(session).get(cut_id, cut_world.user_id, PRODUCT)
        library = LibraryService(session=session)
        detail = await library.get_asset_detail(
            f"upload:{video.id}", cut_world.user_id, PRODUCT, VEX_CONFIG, session=session
        )
        listed = await library.list_assets(
            cut_world.user_id, PRODUCT, VEX_CONFIG, session=session, limit=100
        )
    assert out.video is not None
    assert out.video.content_url == f"/v1/content/uploads/{video.id}"
    assert detail is not None
    assert (detail.origin, detail.held) == ("studio_final_cut", True)
    origins = {item.asset_ref: item.origin for item in listed.items}
    assert origins[f"upload:{video.id}"] == "studio_final_cut"
    song_ref = next(ref for ref, origin in origins.items() if origin == "upload")
    assert song_ref.startswith("upload:")
    # Generated outputs have no origin; the takes are hidden, so make one visible to see it.
    async with cut_world.sessions()() as session, session.begin():
        await session.execute(
            text("UPDATE generation_jobs SET hidden_from_library = false WHERE id = :id"),
            {"id": takes[0][0].job_id},
        )
    async with cut_world.sessions()() as session:
        listed = await LibraryService(session=session).list_assets(
            cut_world.user_id, PRODUCT, VEX_CONFIG, session=session, limit=100
        )
    assert {item.origin for item in listed.items if item.asset_ref.startswith("output:")} == {None}


# -- failures ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (MediaToolExitError("ffmpeg", 1, "Invalid data"), "media_failed"),
        (MediaToolTimeoutError("ffmpeg timed out"), "assembly_timeout"),
        (RuntimeError("a title nobody may log"), "internal_error"),
    ],
)
async def test_failed_cut_refunds_exactly_once(
    cut_world: CutWorld, error: Exception, code: str
) -> None:
    before = await cut_world.balance()
    cut_id = await _queued(cut_world)
    encoder = FakeEncoder()
    encoder.error = error
    assembler = cut_world.assembler(encoder)

    with structlog.testing.capture_logs() as logs:
        await assembler.run_once()
        await assembler.run_once()  # nothing left to claim or sweep

    row = await cut_world.row(cut_id)
    assert (row.status, row.error_code, row.video_upload_id) == ("failed", code, None)
    assert await cut_world.balance() == before
    assert await _ledger(cut_world, cut_id) == [("debit", -1), ("refund", 1)]
    assert _statuses(cut_world) == ["queued", "running", "failed"]
    assert [event.delta for event in cut_world.bus.balance_events] == [-1, 1]
    assert await cut_world.studio_videos() == []
    assert "nobody may log" not in repr(logs)


async def test_slow_downloads_fail_the_cut_at_its_deadline(
    cut_world: CutWorld, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await cut_world.ready()
    before = await cut_world.balance()
    cut_id = (await cut_world.request()).row.id
    _configure(cut_world, studio_final_cut_deadline_seconds=1)

    class SlowStorage(MemoryStorage):
        async def download(self, storage_key: str) -> bytes:
            await asyncio.sleep(0.6)
            return await super().download(storage_key)

    slow_storage = SlowStorage()
    slow_storage.objects.update(cut_world.storage.objects)
    cut_world.storage = slow_storage
    monkeypatch.setattr(
        "src.api.services.studio_final_cuts.assembler.tempfile.tempdir", str(tmp_path)
    )
    started = time.monotonic()

    await cut_world.assembler(FakeEncoder()).run_once()

    elapsed = time.monotonic() - started
    row = await cut_world.row(cut_id)
    assert elapsed < 1.5
    assert (row.status, row.error_code) == ("failed", "assembly_timeout")
    assert await cut_world.balance() == before
    assert await _ledger(cut_world, cut_id) == [("debit", -1), ("refund", 1)]
    assert slow_storage.uploaded == []
    assert await cut_world.studio_videos() == []
    leftovers = await asyncio.to_thread(lambda: list(tmp_path.glob("apex-final-cut-*")))
    assert leftovers == []


async def test_an_exhausted_deadline_starts_no_further_step(cut_world: CutWorld) -> None:
    await cut_world.ready()
    cut_id = (await cut_world.request()).row.id
    _configure(cut_world, studio_final_cut_deadline_seconds=1)

    class SlowSegmentEncoder(FakeEncoder):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, float, float]] = []

        async def probe_duration_ms(self, src: Path, *, timeout_seconds: float) -> int | None:  # noqa: ARG002
            self.calls.append(("probe", asyncio.get_running_loop().time(), timeout_seconds))
            return 1_000

        async def segment(
            self,
            src: Path,  # noqa: ARG002
            dst: Path,  # noqa: ARG002
            *,
            frames: int,  # noqa: ARG002
            width: int,  # noqa: ARG002
            height: int,  # noqa: ARG002
            maxrate: int,  # noqa: ARG002
            timeout_seconds: float,
        ) -> None:
            self.calls.append(("segment", asyncio.get_running_loop().time(), timeout_seconds))
            await asyncio.sleep(2)

        async def concat(
            self,
            list_file: Path,  # noqa: ARG002
            audio: Path,  # noqa: ARG002
            dst: Path,  # noqa: ARG002
            *,
            duration_ms: int,  # noqa: ARG002
            timeout_seconds: float,
        ) -> None:
            self.calls.append(("concat", asyncio.get_running_loop().time(), timeout_seconds))

    encoder = SlowSegmentEncoder()
    assembler = cut_world.assembler(encoder)
    claimed = await assembler.claim()
    assert claimed is not None
    started = asyncio.get_running_loop().time()

    with structlog.testing.capture_logs() as logs:
        await assembler.assemble(claimed)

    row = await cut_world.row(cut_id)
    assert (row.status, row.error_code) == ("failed", "assembly_timeout")
    assert [call[0] for call in encoder.calls] == ["probe", "segment"]
    for _, called_at, timeout_seconds in encoder.calls:
        budget_at_call = 1 - (called_at - started)
        assert timeout_seconds <= budget_at_call + 0.05
        assert timeout_seconds <= 1
    (deadline_log,) = [log for log in logs if log["event"] == "studio.final_cut.deadline_exceeded"]
    assert deadline_log["stage"] == "segment"


def _ffmpeg_children() -> set[int]:
    children: set[int] = set()
    for path in Path("/proc/self/task").glob("*/children"):
        for pid_text in path.read_text().split():
            pid = int(pid_text)
            try:
                command = Path(f"/proc/{pid}/comm").read_text().strip()
            except FileNotFoundError:
                continue
            if command == "ffmpeg":
                children.add(pid)
    return children


async def test_a_timed_out_assembly_kills_its_ffmpeg(
    cut_world: CutWorld,
    tiny_mp4: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _HAS_PROC_CHILDREN:
        pytest.skip("/proc process children are available on Linux CI")
    require_ffmpeg()
    await cut_world.ready(clips=dict.fromkeys(range(4), tiny_mp4))
    cut_id = (await cut_world.request()).row.id
    _configure(cut_world, studio_final_cut_deadline_seconds=1)

    def slow_lavfi_segment(
        src: Path,  # noqa: ARG001
        dst: Path,  # noqa: ARG001
        *,
        frames: int,
        width: int,
        height: int,
        maxrate: int,  # noqa: ARG001
        threads: int,  # noqa: ARG001
    ) -> list[str]:
        return [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-re",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size={width}x{height}:rate=30:duration=30",
            "-frames:v",
            str(frames),
            "-f",
            "null",
            "-",
        ]

    monkeypatch.setattr(
        "src.api.services.studio_final_cuts.encoder.segment_args", slow_lavfi_segment
    )
    assembler = cut_world.assembler()
    claimed = await assembler.claim()
    assert claimed is not None
    children_before = _ffmpeg_children()
    started = time.monotonic()

    await assembler.assemble(claimed)

    elapsed = time.monotonic() - started
    row = await cut_world.row(cut_id)
    assert elapsed < 2
    assert (row.status, row.error_code) == ("failed", "assembly_timeout")
    assert _ffmpeg_children() <= children_before
    assert cut_world.storage.uploaded == []
    assert await cut_world.studio_videos() == []


async def test_a_missing_input_fails_and_refunds(cut_world: CutWorld) -> None:
    before = await cut_world.balance()
    takes = await cut_world.ready()
    cut_id = (await cut_world.request()).row.id
    del cut_world.storage.objects[takes[2][1].storage_key]

    await cut_world.assembler(FakeEncoder()).run_once()

    row = await cut_world.row(cut_id)
    assert (row.status, row.error_code) == ("failed", "input_missing")
    assert await cut_world.balance() == before


async def test_a_deleted_input_row_fails_as_missing(cut_world: CutWorld) -> None:
    takes = await cut_world.ready()
    cut_id = (await cut_world.request()).row.id
    async with cut_world.sessions()() as session, session.begin():
        await session.execute(text("SET LOCAL session_replication_role = 'replica'"))
        await session.execute(
            text("DELETE FROM generation_outputs WHERE id = :id"), {"id": takes[1][1].id}
        )

    await cut_world.assembler(FakeEncoder()).run_once()

    assert (await cut_world.row(cut_id)).error_code == "input_missing"


async def test_a_file_over_the_budget_fails(cut_world: CutWorld) -> None:
    before = await cut_world.balance()
    cut_id = await _queued(cut_world)
    cut_world.takes.settings = cut_world.takes.settings.model_copy(
        update={"studio_final_cut_max_mb": 1}  # after the request: its estimate would not fit
    )

    await cut_world.assembler(FakeEncoder(b"x" * (2 * 1024 * 1024))).run_once()

    assert (await cut_world.row(cut_id)).error_code == "too_large"
    assert await cut_world.balance() == before
    assert cut_world.storage.uploaded == []


async def test_a_file_the_ingest_refuses_fails(cut_world: CutWorld) -> None:
    cut_id = await _queued(cut_world)

    await cut_world.assembler(FakeEncoder(b"not a video")).run_once()

    assert (await cut_world.row(cut_id)).error_code == "media_failed"
    assert cut_world.storage.uploaded == []


async def test_expired_lease_requeues_then_fails(cut_world: CutWorld) -> None:
    before = await cut_world.balance()
    cut_id = await _queued(cut_world)
    assembler = cut_world.assembler(FakeEncoder())
    first = await assembler.claim()
    assert first is not None
    assert await assembler.claim() is None  # leased: not claimable, not expired

    await cut_world.expire_lease(cut_id)
    second = await assembler.claim()

    assert second is not None
    assert (second.id, second.attempts) == (cut_id, 2)
    assert second.lease_token != first.lease_token
    assert await _ledger(cut_world, cut_id) == [("debit", -1)]

    await cut_world.expire_lease(cut_id)
    assert await assembler.claim() is None
    assert await assembler.claim() is None  # a second sweep writes and refunds nothing

    row = await cut_world.row(cut_id)
    assert (row.status, row.error_code, row.attempts) == ("failed", "assembly_timeout", 2)
    assert await cut_world.balance() == before
    assert await _ledger(cut_world, cut_id) == [("debit", -1), ("refund", 1)]
    assert _statuses(cut_world) == ["queued", "running", "queued", "running", "failed"]


async def test_a_worker_that_lost_its_claim_writes_nothing(
    cut_world: CutWorld, tiny_mp4: bytes
) -> None:
    cut_id = await _queued(cut_world)
    assembler = cut_world.assembler(FakeEncoder(tiny_mp4))
    stale = await assembler.claim()
    assert stale is not None
    await cut_world.expire_lease(cut_id)
    fresh = await assembler.claim()
    assert fresh is not None
    failing = FakeEncoder()
    failing.error = RuntimeError("boom")

    await cut_world.assembler(failing).assemble(stale)

    row = await cut_world.row(cut_id)
    assert (row.status, row.lease_token) == ("running", fresh.lease_token)
    assert await _ledger(cut_world, cut_id) == [("debit", -1)]


async def test_lost_lease_discards_the_stored_video(cut_world: CutWorld, tiny_mp4: bytes) -> None:
    cut_id = await _queued(cut_world)
    encoder = FakeEncoder(tiny_mp4)

    async def steal() -> None:
        async with cut_world.sessions()() as session, session.begin():
            await session.execute(
                text("UPDATE studio_final_cuts SET lease_token = :token WHERE id = :id"),
                {"token": uuid4(), "id": cut_id},
            )

    encoder.before_concat = steal

    await cut_world.assembler(encoder).run_once()

    assert cut_world.storage.uploaded  # the video and its thumbnails were stored ...
    assert sorted(cut_world.storage.deleted) == sorted(cut_world.storage.uploaded)  # ... then gone
    assert await cut_world.studio_videos() == []
    assert await _cut_holds(cut_world) == []
    assert (await cut_world.row(cut_id)).status == "running"


# -- the snapshot --------------------------------------------------------------------------------


async def test_cut_assembles_its_snapshot(cut_world: CutWorld, tiny_mp4: bytes) -> None:
    clips = {index: f"original-{index}".encode() for index in range(4)}
    await cut_world.ready(clips=clips)
    first, *rest = cut_world.takes.document.scenes
    retitled = replace(cut_world.takes.document, scenes=(replace(first, title="Pier"), *rest))
    board = await cut_world.takes.new_storyboard(retitled)
    cut_id = (await cut_world.request(storyboard_id=board)).row.id
    await cut_world.add_take(cut_world.shot_ids[0], clip=b"a later pick")
    async with cut_world.sessions()() as session:
        await StoryboardService(session).delete(board, cut_world.user_id, PRODUCT)
        await session.commit()
    encoder = FakeEncoder(tiny_mp4)

    await cut_world.assembler(encoder).run_once()

    row = await cut_world.row(cut_id)
    assert (row.status, row.storyboard_id) == ("completed", None)
    assert encoder.sources == [clips[index] for index in range(4)]
    assert encoder.frames == [120, 180, 750, 750]


# -- deletion and pins ---------------------------------------------------------------------------


async def _delete_audio(world: CutWorld) -> None:
    async with world.sessions()() as session:
        await audio_service(session).delete(world.audio_id, world.user_id, PRODUCT)
        await session.commit()


async def _delete_track(world: CutWorld) -> None:
    async with world.sessions()() as session:
        await TrackService(session, make_holds(session)).delete(
            world.takes.track_id, world.user_id, PRODUCT
        )
        await session.commit()


async def _delete_from_library(world: CutWorld, video_id: UUID) -> AssetDeleteOutcome:
    async with world.sessions()() as session:
        outcome = await LibraryService(session=session).delete_asset(
            f"upload:{video_id}",
            world.user_id,
            PRODUCT,
            session=session,
            content_proxy=ContentProxyService(
                storage=world.storage,  # type: ignore[arg-type]
                settings=SimpleNamespace(content_url_ttl=60),  # type: ignore[arg-type]
            ),
        )
        await session.commit()
        return outcome


async def test_final_cut_deletion_and_pins(cut_world: CutWorld, tiny_mp4: bytes) -> None:
    cut_id = await _queued(cut_world)
    assembler = cut_world.assembler(FakeEncoder(tiny_mp4))

    # Queued, then running: paid work. Neither it nor what it reads can go.
    async def nothing_can_go() -> None:
        with pytest.raises(FinalCutInProgress):
            await cut_world.delete_cut(cut_id)
        with pytest.raises(FinalCutInProgress):
            await _delete_audio(cut_world)
        with pytest.raises(FinalCutInProgress):
            await _delete_track(cut_world)

    await nothing_can_go()
    claimed = await assembler.claim()
    assert claimed is not None
    await nothing_can_go()
    await assembler.assemble(claimed)
    row = await cut_world.row(cut_id)
    assert row.status == "completed", row.error_code
    assert row.video_upload_id is not None

    # Done: the video is pinned until the cut is deleted, and survives it.
    assert await _delete_from_library(cut_world, row.video_upload_id) is AssetDeleteOutcome.HELD
    await cut_world.delete_cut(cut_id)
    assert await _cut_holds(cut_world) == []
    with pytest.raises(FinalCutNotFound):
        await cut_world.delete_cut(cut_id)
    assert await cut_world.takes.hold.upload_exists(
        next(image for image in await cut_world.studio_videos() if image.id == row.video_upload_id)
    )
    assert await _delete_from_library(cut_world, row.video_upload_id) is AssetDeleteOutcome.DELETED


@pytest.mark.parametrize("delete", ["audio", "track"])
async def test_deleting_the_song_takes_finished_cuts_and_frees_their_videos(
    cut_world: CutWorld, tiny_mp4: bytes, delete: str
) -> None:
    cut_id = await _queued(cut_world)
    row = await _completed(cut_world, tiny_mp4, cut_id)
    if delete == "audio":
        asset = await cut_world.takes.hold.audio(cut_world.takes.user, duration_ms=60_000)
        async with cut_world.sessions()() as session:
            await audio_service(session).create(
                cut_world.takes.track_id,
                cut_world.user_id,
                PRODUCT,
                attach_body(asset),
                source=AudioSource.upload(),
            )
            await session.execute(
                text("UPDATE studio_tracks SET current_audio_version_id = NULL WHERE id = :id"),
                {"id": cut_world.takes.track_id},
            )
            await session.commit()
        await _delete_audio(cut_world)
    else:
        await _delete_track(cut_world)

    assert await cut_world.cuts() == []
    assert await _cut_holds(cut_world) == []
    assert await _delete_from_library(cut_world, row.video_upload_id) is AssetDeleteOutcome.DELETED
