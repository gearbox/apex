"""A committed studio world for final-cut integration tests (S4c).

It stands on :class:`~tests.studio_takes_support.TakeWorld` (a funded owner, a 60 s song, a
complete timeline, a four-shot storyboard) and adds what a cut needs: stored clip bytes behind
each take, picks made through the real take service, an in-memory R2 and a fake encoder. Rows are
committed, because the assembler opens sessions of its own.
"""

from __future__ import annotations

import asyncio
import dataclasses
import subprocess
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import select, text

from src.api.schemas.studio_final_cuts import FinalCutCreate
from src.api.schemas.studio_storyboards import StoryboardCreate
from src.api.services.billing import BillingService
from src.api.services.storage import StorageNotFoundError
from src.api.services.storage.schemas import UploadResult
from src.api.services.studio_final_cuts.assembler import build_final_cut_assembler
from src.api.services.studio_final_cuts.events import StudioFinalCutEvents
from src.api.services.studio_final_cuts.request import StudioFinalCutService
from src.core.enums import StudioStoryboardOrigin, VideoResolution
from src.core.uid import new_id
from src.db.models.storage import UserImage
from src.db.models.studio import StudioFinalCut
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.studio.services.storyboard import StoryboardService
from tests.library_holds_support import make_holds
from tests.studio_runs_support import RecordingBus
from tests.studio_takes_support import PRODUCT, SHOT_LENGTHS_MS, TakeWorld, _board_document
from tests.timeline_support import committed_song, create_timeline

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from pathlib import Path
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

    from src.api.services.studio_final_cuts.assembler import FinalCutAssembler
    from src.api.services.studio_final_cuts.encoder import FinalCutEncoder
    from src.api.services.studio_final_cuts.request import FinalCutWrite
    from src.db.models.storage import GenerationOutput
    from src.db.models.studio import StudioShotTake
    from tests.library_holds_support import HoldWorld

__all__ = [
    "PRODUCT",
    "CutWorld",
    "FakeEncoder",
    "MemoryStorage",
    "ffmpeg",
    "make_tiny_mp4",
]


def ffmpeg(*args: str) -> None:
    """Run ffmpeg to build a test input."""
    subprocess.run(  # noqa: S603 - test inputs built from constants
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args],
        check=True,
        capture_output=True,
    )


def make_tiny_mp4(directory: Path) -> bytes:
    """A one-second H.264 / AAC file the real ingest accepts: what the fake encoder "makes"."""
    target = directory / "tiny.mp4"
    ffmpeg(
        *("-f", "lavfi", "-i", "testsrc=size=320x180:rate=30:duration=1"),
        *("-f", "lavfi", "-i", "sine=duration=1"),
        *("-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"),
        *("-c:a", "aac", "-shortest", str(target)),
    )
    return target.read_bytes()


class MemoryStorage:
    """The part of ``R2StorageService`` a cut uses, over a dict."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.uploaded: list[str] = []

    async def download(self, storage_key: str) -> bytes:
        try:
            return self.objects[storage_key]
        except KeyError:
            raise StorageNotFoundError(f"File not found: {storage_key}") from None

    async def upload(
        self,
        *,
        user_id: UUID,
        data: bytes,
        content_type: str,
        storage_type: object,  # noqa: ARG002
        job_id: UUID | None = None,  # noqa: ARG002
        max_bytes: int | None = None,  # noqa: ARG002
    ) -> UploadResult:
        file_id = new_id()
        key = f"users/{user_id}/uploads/{file_id}.{content_type.rsplit('/', 1)[-1]}"
        self.objects[key] = data
        self.uploaded.append(key)
        return UploadResult(id=file_id, storage_key=key)

    async def delete(self, storage_key: str) -> bool:
        self.deleted.append(storage_key)
        return self.objects.pop(storage_key, None) is not None


class FakeEncoder:
    """Stands in for ffmpeg: records what each segment was made from; "makes" ``output``."""

    def __init__(self, output: bytes = b"", *, clip_ms: int | None = None) -> None:
        self.output = output
        self.clip_ms = clip_ms
        """What every probe answers."""
        self.sources: list[bytes] = []
        self.frames: list[int] = []
        self.error: Exception | None = None
        """Raised by the first segment."""
        self.before_concat: Callable[[], Awaitable[None]] | None = None

    async def probe_duration_ms(self, src: Path, *, timeout_seconds: float) -> int | None:  # noqa: ARG002
        return self.clip_ms

    async def segment(
        self,
        src: Path,
        dst: Path,
        *,
        frames: int,
        width: int,  # noqa: ARG002
        height: int,  # noqa: ARG002
        maxrate: int,  # noqa: ARG002
        timeout_seconds: float,  # noqa: ARG002
    ) -> None:
        if self.error is not None:
            raise self.error
        self.sources.append(await asyncio.to_thread(src.read_bytes))
        self.frames.append(frames)
        await asyncio.to_thread(dst.write_bytes, b"segment")

    async def concat(
        self,
        list_file: Path,  # noqa: ARG002
        audio: Path,  # noqa: ARG002
        dst: Path,
        *,
        duration_ms: int,  # noqa: ARG002
        timeout_seconds: float,  # noqa: ARG002
    ) -> None:
        if self.before_concat is not None:
            await self.before_concat()
        await asyncio.to_thread(dst.write_bytes, self.output)


@dataclass
class CutWorld:
    """A take world whose takes have stored clips, with the final-cut services over it."""

    takes: TakeWorld
    storage: MemoryStorage = field(default_factory=MemoryStorage)
    bus: RecordingBus = field(default_factory=RecordingBus)

    @classmethod
    async def create(
        cls, hold: HoldWorld, engine: AsyncEngine, *, balance: int = 10_000, **settings: Any
    ) -> CutWorld:
        world = cls(takes=await TakeWorld.create(hold, engine, balance=balance, **settings))
        await world.put_song(b"song")
        return world

    async def sibling(self) -> CutWorld:
        """Another track, song and storyboard of the same owner, sharing storage and bus."""
        takes = self.takes
        song = await committed_song(takes.hold, takes.user)
        timeline, _ = await create_timeline(takes.hold, song, song.complete(), make_current=True)
        shot_ids = [new_id() for _ in SHOT_LENGTHS_MS]
        document = _board_document(style="Soft 35mm film", shot_ids=shot_ids)
        async with takes.sessions()() as session:
            saved = await StoryboardService(session).create(
                song.audio_id,
                takes.user_id,
                PRODUCT,
                StoryboardCreate(content=document, timeline_id=timeline.id, make_current=True),
                origin=StudioStoryboardOrigin.USER,
            )
            await session.commit()
        other = dataclasses.replace(
            takes,
            song=song,
            storyboard_id=saved.out.id,
            shot_ids=shot_ids,
            timeline_id=timeline.id,
            document=document,
        )
        world = CutWorld(takes=other, storage=self.storage, bus=self.bus)
        await world.put_song(b"song")
        return world

    async def cleanup(self) -> None:
        await self.takes.cleanup()

    # -- ids -----------------------------------------------------------------------------------

    @property
    def user_id(self) -> UUID:
        return self.takes.user_id

    @property
    def audio_id(self) -> UUID:
        return self.takes.audio_id

    @property
    def storyboard_id(self) -> UUID:
        return self.takes.storyboard_id

    @property
    def shot_ids(self) -> list[UUID]:
        return self.takes.shot_ids

    def sessions(self) -> async_sessionmaker[AsyncSession]:
        return self.takes.sessions()

    async def balance(self) -> int:
        return await self.takes.balance()

    # -- the inputs ----------------------------------------------------------------------------

    async def song_key(self) -> str:
        async with self.sessions()() as session:
            audio = await StudioTrackAudioRepository(session).get(
                self.audio_id, user_id=self.user_id, product_id=PRODUCT
            )
            assert audio is not None
            return (
                await session.execute(
                    select(UserImage.storage_key).where(UserImage.id == audio.asset_id)
                )
            ).scalar_one()

    async def put_song(self, data: bytes) -> None:
        self.storage.objects[await self.song_key()] = data

    async def pick(self, shot_id: UUID, take_id: UUID | None) -> None:
        async with self.sessions()() as session:
            await self.takes.service(session).pick(
                self.audio_id, shot_id, take_id, self.user_id, PRODUCT
            )
            await session.commit()

    async def add_take(
        self, shot_id: UUID, *, clip: bytes | None = None, pick: bool = True, **kwargs: Any
    ) -> tuple[StudioShotTake, GenerationOutput]:
        """A completed take of the shot with its clip stored, picked unless told otherwise."""
        take, output = await self.takes.take(shot_id, **kwargs)
        assert output is not None
        self.storage.objects[output.storage_key] = clip or f"clip-{uuid4().hex}".encode()
        if pick:
            await self.pick(shot_id, take.id)
        return take, output

    async def ready(
        self,
        *,
        clips: Mapping[int, bytes] | None = None,
        resolutions: tuple[VideoResolution, ...] = (VideoResolution.RES_720P,) * 4,
    ) -> list[tuple[StudioShotTake, GenerationOutput]]:
        """A picked take for every shot, in shot order."""
        return [
            await self.add_take(shot_id, clip=(clips or {}).get(index), resolution=resolution)
            for index, (shot_id, resolution) in enumerate(
                zip(self.shot_ids, resolutions, strict=True)
            )
        ]

    # -- the services ----------------------------------------------------------------------------

    def service(self, session: AsyncSession) -> StudioFinalCutService:
        return StudioFinalCutService(
            session,
            billing=BillingService(),
            holds=make_holds(session),
            settings=self.takes.settings,
            events=StudioFinalCutEvents(self.bus),  # type: ignore[arg-type]
        )

    def assembler(self, encoder: FinalCutEncoder | None = None) -> FinalCutAssembler:
        return build_final_cut_assembler(
            self.takes.settings,
            sessions=self.sessions(),
            storage=self.storage,  # type: ignore[arg-type]
            billing=BillingService(),
            event_bus=self.bus,  # type: ignore[arg-type]
            encoder=encoder,
        )

    async def request(
        self,
        *,
        key: str | None = None,
        storyboard_id: UUID | None = None,
        resolution: VideoResolution | None = None,
        expected_tokens: int = 1,
    ) -> FinalCutWrite:
        """Request a cut as the route does: commit, then publish."""
        async with self.sessions()() as session:
            service = self.service(session)
            write = await service.request(
                storyboard_id or self.storyboard_id,
                FinalCutCreate(resolution=resolution, expected_tokens=expected_tokens),
                idempotency_key=key if key is not None else f"cut-{uuid4().hex}",
                user_id=self.user_id,
                product_id=PRODUCT,
            )
            await session.commit()
            await service.publish(write)
            return write

    async def quote(
        self, *, storyboard_id: UUID | None = None, resolution: VideoResolution | None = None
    ) -> Any:
        async with self.sessions()() as session:
            return await self.service(session).quote(
                storyboard_id or self.storyboard_id,
                resolution=resolution,
                user_id=self.user_id,
                product_id=PRODUCT,
            )

    async def delete_cut(self, cut_id: UUID) -> None:
        async with self.sessions()() as session:
            await self.service(session).delete(cut_id, self.user_id, PRODUCT)
            await session.commit()

    async def cuts(self) -> list[StudioFinalCut]:
        async with self.sessions()() as session:
            rows = await session.execute(
                select(StudioFinalCut)
                .where(StudioFinalCut.user_id == self.user_id)
                .order_by(StudioFinalCut.created_at, StudioFinalCut.id)
                .execution_options(populate_existing=True)
            )
            return list(rows.scalars().all())

    async def row(self, cut_id: UUID) -> StudioFinalCut:
        return next(cut for cut in await self.cuts() if cut.id == cut_id)

    async def expire_lease(self, cut_id: UUID) -> None:
        async with self.sessions()() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE studio_final_cuts SET lease_expires_at = now() - interval '1 second' "
                    "WHERE id = :id"
                ),
                {"id": cut_id},
            )

    async def studio_videos(self) -> list[UserImage]:
        """Every library row a cut stored: videos and their derivatives."""
        async with self.sessions()() as session:
            rows = await session.execute(
                select(UserImage).where(
                    UserImage.user_id == self.user_id, UserImage.origin == "studio_final_cut"
                )
            )
            return list(rows.scalars().all())
