"""A committed audio version with a real file behind it, and a fake beat tracker (S4-BTa).

Rows are committed, because the runner and the sweeps open sessions of their own. The tracker is a
fake: nothing here imports PyTorch.
"""

from __future__ import annotations

import asyncio
import io
import threading
import wave
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np
from sqlalchemy import text

from src.api.services.audio_analysis.events import AudioAnalysisEvents
from src.api.services.audio_analysis.request import AudioAnalysisLimits, AudioAnalysisRequestService
from src.api.services.audio_analysis.runner import AudioAnalysisRunner, RunnerSettings
from src.api.services.audio_analysis.sweep import AudioAnalysisSweeper, SweepSettings
from src.audio_analysis import KrumhanslKeyEstimator, MusicalAnalyzer, TrackedBeats
from src.core.library_ref import AssetRef, LibraryAssetSource
from src.db.models.library import AudioAnalysisJob
from src.studio.services.track_audio import AudioSource
from tests.library_holds_support import RETENTION_DAYS  # noqa: F401 - re-exported for tests
from tests.studio_final_cut_support import MemoryStorage
from tests.studio_runs_support import RecordingBus
from tests.track_audio_support import attach_body, audio_service, committed_track

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

    from src.audio_analysis import DecodedAudio
    from src.db.models.storage import UserImage
    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld

__all__ = [
    "AnalysisWorld",
    "FakeTracker",
    "ProbingStorage",
    "Song",
    "idle_transactions",
    "make_wav",
    "until",
]

PRODUCT = "vex"  # the product of ``build_app``'s default scope
SAMPLE_RATE = 22_050


async def until(condition: Callable[[], bool], *, seconds: float = 15.0) -> None:
    """Wait (without busy-looping the event loop) until ``condition()`` holds."""
    for _ in range(int(seconds / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the condition did not hold in time")


def make_wav(seconds: float = 6.0, *, sample_rate: int = SAMPLE_RATE) -> bytes:
    """A mono 16-bit WAV: a C major chord with a click every half second (what ffmpeg decodes)."""
    count = int(seconds * sample_rate)
    time = np.arange(count) / sample_rate
    chord = np.stack([np.sin(2 * np.pi * freq * time) for freq in (261.63, 329.63, 392.0)])
    signal = chord.sum(axis=0) / 6
    signal[:: sample_rate // 2] += 0.5
    pcm = (np.clip(signal, -1, 1) * 32767).astype("<i2")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(pcm.tobytes())
    return buffer.getvalue()


class FakeTracker:
    """A ``BeatTracker`` that finds a 120 bpm 4/4 pulse, or whatever the test sets up."""

    def __init__(
        self,
        name: str = "fake/v1",
        *,
        beats: tuple[float, ...] | None = None,
        downbeats: tuple[float, ...] | None = None,
    ) -> None:
        self._name = name
        self.beats = beats if beats is not None else tuple(0.5 * n for n in range(1, 11))
        self.downbeats = downbeats if downbeats is not None else self.beats[::4]
        self.error: Exception | None = None
        """Raised by ``track``."""
        self.gate: threading.Event | None = None
        """When set, ``track`` waits for it (a slow analysis)."""
        self.started = threading.Event()
        self.finished = threading.Event()
        self.calls = 0
        self.before_track: Callable[[], None] | None = None

    @property
    def name(self) -> str:
        return self._name

    def track(self, audio: DecodedAudio) -> TrackedBeats:  # noqa: ARG002
        self.calls += 1
        self.started.set()
        try:
            if self.before_track is not None:
                self.before_track()
            if self.gate is not None:
                self.gate.wait(timeout=30)
            if self.error is not None:
                raise self.error
            return TrackedBeats(beats_s=self.beats, downbeats_s=self.downbeats)
        finally:
            self.finished.set()


class ProbingStorage(MemoryStorage):
    """Memory storage that runs a probe on every download."""

    def __init__(self) -> None:
        super().__init__()
        self.on_download: Callable[[], Any] | None = None

    async def download(self, storage_key: str) -> bytes:
        if self.on_download is not None:
            await self.on_download()
        return await super().download(storage_key)


async def idle_transactions(engine: AsyncEngine) -> int:
    """Sessions of this database that sit inside an open transaction right now."""
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as connection:
        count = (
            await connection.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'"
                )
            )
        ).scalar_one()
        return int(count)


@dataclass
class Song:
    """A committed audio version and the upload behind it."""

    user: User
    track_id: UUID
    audio_id: UUID
    upload: UserImage

    @property
    def asset(self) -> AssetRef:
        return AssetRef(LibraryAssetSource.UPLOAD, self.upload.id)


@dataclass
class AnalysisWorld:
    """Committed songs, an in-memory storage and a recording bus."""

    world: HoldWorld
    engine: AsyncEngine
    storage: ProbingStorage = field(default_factory=ProbingStorage)
    bus: RecordingBus = field(default_factory=RecordingBus)

    @property
    def factory(self) -> async_sessionmaker[AsyncSession]:
        return self.world.factory

    async def song(
        self, user: User | None = None, *, duration_ms: int = 6000, wav: bytes | None = None
    ) -> Song:
        """A track with one audio version of ``duration_ms``; its file is a WAV in storage."""
        user = user or await self.world.user(product_id=PRODUCT)
        track_id = await committed_track(self.world, user)
        upload = await self.world.audio(user, duration_ms=duration_ms)
        async with self.factory() as session:
            audio = await audio_service(session).create(
                track_id, user.id, user.product_id, attach_body(upload), source=AudioSource.upload()
            )
            await session.commit()
        self.storage.objects[upload.storage_key] = (
            wav if wav is not None else make_wav(duration_ms / 1000)
        )
        return Song(user=user, track_id=track_id, audio_id=audio.id, upload=upload)

    async def another_audio_of(self, song: Song) -> UUID:
        """A second audio version (another track) of the **same** file."""
        track_id = await committed_track(self.world, song.user)
        async with self.factory() as session:
            audio = await audio_service(session).create(
                track_id,
                song.user.id,
                song.user.product_id,
                attach_body(song.upload),
                source=AudioSource.upload(),
            )
            await session.commit()
        return audio.id

    def requests(
        self,
        session: AsyncSession,
        *,
        max_seconds: int = 900,
        active: int = 3,
        hourly: int = 20,
    ) -> AudioAnalysisRequestService:
        return AudioAnalysisRequestService(
            session,
            limits=AudioAnalysisLimits(
                max_duration_seconds=max_seconds,
                active_jobs_per_user=active,
                jobs_per_user_per_hour=hourly,
            ),
            events=AudioAnalysisEvents(self.bus),  # type: ignore[arg-type]
        )

    async def request(self, song: Song | UUID, user: User | None = None, **limits: int) -> Any:
        """Request an analysis through the real service, then commit and publish like the route."""
        audio_id = song.audio_id if isinstance(song, Song) else song
        owner = user or (song.user if isinstance(song, Song) else None)
        assert owner is not None
        async with self.factory() as session:
            service = self.requests(session, **limits)
            request = await service.request(audio_id, owner.id, owner.product_id)
            await session.commit()
            await service.publish(request)
        return request

    def tracker_analyzer(self, tracker: FakeTracker | None = None) -> MusicalAnalyzer:
        return MusicalAnalyzer(tracker or FakeTracker(), KrumhanslKeyEstimator())

    def runner(
        self,
        tracker: FakeTracker | None = None,
        *,
        lease_seconds: int = 600,
        deadline_seconds: int = 300,
        max_duration_seconds: int = 900,
    ) -> AudioAnalysisRunner:
        return AudioAnalysisRunner(
            sessions=self.factory,
            storage=self.storage,
            events=AudioAnalysisEvents(self.bus),  # type: ignore[arg-type]
            analyzer=self.tracker_analyzer(tracker),
            settings=RunnerSettings(
                lease_seconds=lease_seconds,
                deadline_seconds=deadline_seconds,
                max_duration_seconds=max_duration_seconds,
            ),
        )

    def sweeper(
        self, *, max_attempts: int = 2, queue_timeout_seconds: int = 1800
    ) -> AudioAnalysisSweeper:
        return AudioAnalysisSweeper(
            sessions=self.factory,
            events=AudioAnalysisEvents(self.bus),  # type: ignore[arg-type]
            settings=SweepSettings(
                max_attempts=max_attempts, queue_timeout_seconds=queue_timeout_seconds
            ),
        )

    async def job(self, job_id: UUID) -> AudioAnalysisJob | None:
        async with self.factory() as session:
            return await session.get(AudioAnalysisJob, job_id, populate_existing=True)

    async def sql(self, statement: str, **params: object) -> None:
        """Run a committed statement (to age a job, expire a lease, delete an asset)."""
        async with self.factory() as session:
            await session.execute(text(statement), params)
            await session.commit()

    def events_of(self, job_id: UUID) -> list[Any]:
        """The ``studio.audio_analysis.updated`` payloads of one job, in publish order."""
        return [
            payload
            for _, kind, payload in self.bus.events
            if kind.value == "studio.audio_analysis.updated" and payload.job_id == job_id
        ]
