"""Studio final cut, worker side: sweep expired leases, claim one cut, assemble it.

The claimed row is the only input: its ``plan`` names the take outputs and ``audio_upload_id`` the
song, so a re-pick or a deleted storyboard changes nothing about a cut already asked for.

The file is encoded first, then stored, then **one** transaction writes the library rows, holds the
video and completes the cut. No database transaction is open across a download or an encode.

Every write of a claim is guarded by its ``lease_token``, and a failure is refunded in the
transaction that writes it, only when that write hit the row: a worker that lost its claim writes
nothing, refunds nothing and discards what it stored.

Logs carry ids, counts and codes only: never a title, a prompt or a storage key.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import structlog

from src.api.services.library_holds import AssetHolder, AssetHoldService
from src.api.services.media_ingest.factory import build_final_cut_ingest_service
from src.api.services.media_tools import (
    MediaToolError,
    MediaToolExitError,
    MediaToolTimeoutError,
)
from src.api.services.storage import StorageNotFoundError
from src.api.services.studio_final_cuts.encoder import (
    FfmpegFinalCutEncoder,
    concat_list,
    segment_name,
)
from src.api.services.studio_final_cuts.events import StudioFinalCutEvents
from src.api.services.suno_import import abandon_upload
from src.api.services.user_content import (
    StudioVideoIngest,
    UserContentService,
    UserContentValidationError,
)
from src.core.enums import MediaKind, StudioFinalCutErrorCode, UploadOrigin, VideoResolution
from src.core.library_ref import AssetRef, LibraryAssetSource
from src.db.models.studio import FINAL_CUT_HOLDER_KIND
from src.db.repositories.output import OutputRepository
from src.db.repositories.studio import StudioTrackRepository
from src.db.repositories.studio_final_cuts import StudioFinalCutRepository
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.db.repositories.user_image import UserImageRepository
from src.studio.final_cut import FINAL_CUT_MAXRATE_BPS, frame_at, plan_from_json, plan_segments

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.api.services.billing import BalanceEvent, BillingService
    from src.api.services.event_bus import EventBus
    from src.api.services.storage import R2StorageService
    from src.api.services.studio_final_cuts.encoder import FinalCutEncoder
    from src.core.config import Settings
    from src.db.models.studio import StudioFinalCut
    from src.studio.final_cut import Segment

__all__ = ["MAX_ATTEMPTS", "FinalCutAssembler", "build_final_cut_assembler"]

logger = structlog.get_logger(__name__)

MAX_ATTEMPTS: Final = 2
"""Claims after which an expired lease fails the cut instead of queueing it again."""
_STDERR_LOG_CHARS: Final = 1_000
_NAME_SUFFIX: Final = " (music video).mp4"
_NAME_MAX_CHARS: Final = 255


class _AssemblyFailed(Exception):
    """The cut cannot be made; ``code`` is why."""

    def __init__(self, code: StudioFinalCutErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True, slots=True)
class _Deadline:
    """One assembly deadline on the event loop's clock."""

    at: float
    """On the running loop's clock (``loop.time()``), as used by ``asyncio.timeout_at``."""

    @classmethod
    def after(cls, seconds: float) -> _Deadline:
        return cls(asyncio.get_running_loop().time() + seconds)

    def remaining(self) -> float:
        """Seconds left for the next ffmpeg step; never grants time after the deadline."""
        left = self.at - asyncio.get_running_loop().time()
        if left <= 0:
            raise _AssemblyFailed(StudioFinalCutErrorCode.ASSEMBLY_TIMEOUT)
        return left


@dataclass(frozen=True, slots=True)
class _Inputs:
    """The stored objects behind a cut's snapshot, and the name its video gets."""

    take_keys: Sequence[str]
    """In plan order."""
    song_key: str
    filename: str


@dataclass(frozen=True, slots=True)
class _Encoded:
    data: bytes
    padded_frames: int | None
    """Frames held because a clip was shorter than its shot; ``None`` if a clip gave no length."""
    encode_ms: int


def _display_filename(title: str) -> str:
    """``"{title} (music video).mp4"``. Separators are replaced first: the library keeps only the
    last path part of a name, which would cut a title such as ``AC/DC`` short."""
    stem = title.replace("/", "-").replace("\\", "-")[: _NAME_MAX_CHARS - len(_NAME_SUFFIX)]
    return f"{stem}{_NAME_SUFFIX}"


class FinalCutAssembler:
    """One cut at a time. Safe to share: it keeps no state between cuts."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        storage: R2StorageService,
        billing: BillingService,
        encoder: FinalCutEncoder,
        uploads: Callable[[AsyncSession, str], UserContentService],
        events: StudioFinalCutEvents,
        settings: Settings,
    ) -> None:
        """Create the assembler.

        Args:
            sessions: Opens its own short transactions.
            storage: Where the takes and the song are read from.
            billing: Refunds a failed cut.
            encoder: Runs ffmpeg.
            uploads: ``(session, product_id)`` to an upload service able to store studio videos.
            events: Publishes after each commit.
            settings: Lease, deadline and budget.
        """
        self._sessions = sessions
        self._storage = storage
        self._billing = billing
        self._encoder = encoder
        self._uploads = uploads
        self._events = events
        self._settings = settings

    async def run_once(self) -> None:
        """Sweep, claim one cut and assemble it."""
        cut = await self.claim()
        if cut is not None:
            await self.assemble(cut)

    # ----------------------------------------------------------------------------------------
    # claiming
    # ----------------------------------------------------------------------------------------

    async def claim(self) -> StudioFinalCut | None:
        """Take back expired leases, then lease the oldest queued cut."""
        await self._sweep()
        async with self._sessions() as session:
            cut = await StudioFinalCutRepository(session).claim_next(
                lease_seconds=self._settings.studio_final_cut_lease_seconds
            )
            await session.commit()
        if cut is not None:
            await self._events.cut_updated(cut)
        return cut

    async def _sweep(self) -> None:
        """Queue again the cuts whose lease ran out, or fail and refund those out of attempts."""
        async with self._sessions() as session:
            expired = await StudioFinalCutRepository(session).requeue_or_fail_expired(
                max_attempts=MAX_ATTEMPTS
            )
            refunds = [
                await self._refund(session, row, StudioFinalCutErrorCode.ASSEMBLY_TIMEOUT)
                for row in expired.failed
            ]
            await session.commit()
        for row in expired.requeued:
            logger.warning("studio.final_cut.requeued", final_cut_id=str(row.id))
            await self._events.cut_updated(row)
        for row, refund in zip(expired.failed, refunds, strict=True):
            await self._published_failure(row, refund)

    # ----------------------------------------------------------------------------------------
    # assembling
    # ----------------------------------------------------------------------------------------

    async def assemble(self, cut: StudioFinalCut) -> None:
        """Make the claimed cut's video, or fail and refund it.

        A cancelled assembly writes nothing: the cut stays ``running`` until its lease runs out
        and is then claimed again.

        Raises:
            ValueError: ``cut`` is not a claimed row.
        """
        lease_token = cut.lease_token
        if lease_token is None:
            raise ValueError("assemble needs a claimed cut")
        try:
            await self._assemble(cut, lease_token)
        except _AssemblyFailed as exc:
            await self._fail(cut, lease_token, exc.code)
        except TimeoutError:
            await self._fail(cut, lease_token, StudioFinalCutErrorCode.ASSEMBLY_TIMEOUT)
        except MediaToolTimeoutError:
            await self._fail(cut, lease_token, StudioFinalCutErrorCode.ASSEMBLY_TIMEOUT)
        except MediaToolExitError as exc:
            logger.warning(
                "studio.final_cut.media_tool_failed",
                final_cut_id=str(cut.id),
                returncode=exc.returncode,
                stderr_tail=exc.stderr_excerpt[-_STDERR_LOG_CHARS:],
            )
            await self._fail(cut, lease_token, StudioFinalCutErrorCode.MEDIA_FAILED)
        except (MediaToolError, UserContentValidationError) as exc:
            logger.warning(
                "studio.final_cut.media_rejected",
                final_cut_id=str(cut.id),
                exc_type=type(exc).__name__,
            )
            await self._fail(cut, lease_token, StudioFinalCutErrorCode.MEDIA_FAILED)
        except Exception as exc:  # the job boundary: a message can quote user text
            logger.error(  # noqa: TRY400
                "studio.final_cut.unexpected_error",
                final_cut_id=str(cut.id),
                exc_type=type(exc).__name__,
                frames="".join(traceback.format_tb(exc.__traceback__)),
            )
            await self._fail(cut, lease_token, StudioFinalCutErrorCode.INTERNAL_ERROR)

    async def _assemble(self, cut: StudioFinalCut, lease_token: UUID) -> None:
        loop = asyncio.get_running_loop()
        deadline = _Deadline.after(self._settings.studio_final_cut_deadline_seconds)
        started = loop.time()
        stage = "inputs"

        def set_stage(value: str) -> None:
            nonlocal stage
            stage = value

        try:
            with tempfile.TemporaryDirectory(
                prefix="apex-final-cut-", ignore_cleanup_errors=True
            ) as workdir:
                async with asyncio.timeout_at(deadline.at):
                    inputs = await self._inputs(cut)
                    encoded = await self._encode(cut, inputs, Path(workdir), deadline, set_stage)
            stage = "store_start"
            deadline.remaining()
        except (TimeoutError, MediaToolTimeoutError):
            logger.warning(
                "studio.final_cut.deadline_exceeded",
                final_cut_id=str(cut.id),
                stage=stage,
                elapsed_ms=int((loop.time() - started) * 1000),
            )
            raise
        except _AssemblyFailed as exc:
            if exc.code is StudioFinalCutErrorCode.ASSEMBLY_TIMEOUT:
                logger.warning(
                    "studio.final_cut.deadline_exceeded",
                    final_cut_id=str(cut.id),
                    stage=stage,
                    elapsed_ms=int((loop.time() - started) * 1000),
                )
            raise
        # Storage ingest is not cancelled: its cleanup only knows about objects already recorded
        # after upload, so cancellation mid-upload could orphan an object. The lease covers it.
        await self._store(cut, lease_token, inputs.filename, encoded)

    async def _inputs(self, cut: StudioFinalCut) -> _Inputs:
        """Resolve the snapshot's ids to storage keys in one short read transaction."""
        plan = plan_from_json(cut.plan)
        async with self._sessions() as session:
            outputs = await OutputRepository(session).get_many(
                [*(shot.output_id for shot in plan), cut.audio_upload_id], user_id=cut.user_id
            )
            uploads = await UserImageRepository(session).get_many(
                [cut.audio_upload_id], user_id=cut.user_id
            )
            audio = await StudioTrackAudioRepository(session).get(
                cut.audio_version_id, user_id=cut.user_id, product_id=cut.product_id
            )
            track = None
            if audio is not None:
                track = await StudioTrackRepository(session).get(
                    audio.track_id, user_id=cut.user_id, product_id=cut.product_id
                )
        # The song is an upload today; an audio version may also name a generated output.
        song = uploads.get(cut.audio_upload_id) or outputs.get(cut.audio_upload_id)
        takes = [outputs.get(shot.output_id) for shot in plan]
        found = [take for take in takes if take is not None and take.product_id == cut.product_id]
        if (
            len(found) != len(plan)
            or song is None
            or song.product_id != cut.product_id
            or track is None
        ):
            raise _AssemblyFailed(StudioFinalCutErrorCode.INPUT_MISSING)
        return _Inputs(
            take_keys=[take.storage_key for take in found],
            song_key=song.storage_key,
            filename=_display_filename(track.title),
        )

    async def _download(self, storage_key: str, destination: Path) -> None:
        try:
            data = await self._storage.download(storage_key)
        except StorageNotFoundError:
            raise _AssemblyFailed(StudioFinalCutErrorCode.INPUT_MISSING) from None
        await asyncio.to_thread(destination.write_bytes, data)

    async def _encode(
        self,
        cut: StudioFinalCut,
        inputs: _Inputs,
        workdir: Path,
        deadline: _Deadline,
        set_stage: Callable[[str], None],
    ) -> _Encoded:
        """One segment per shot, then the concat with the song. Every step shares one deadline."""
        segments: tuple[Segment, ...] = plan_segments(plan_from_json(cut.plan), cut.duration_ms)
        maxrate = FINAL_CUT_MAXRATE_BPS[VideoResolution(cut.resolution)]
        song = workdir / "song"
        set_stage("download")
        await self._download(inputs.song_key, song)
        started = time.monotonic()
        names: list[str] = []
        padded: int | None = 0
        for index, (segment, key) in enumerate(zip(segments, inputs.take_keys, strict=True)):
            source = workdir / f"take{index:05d}"
            set_stage("download")
            await self._download(key, source)
            set_stage("segment")
            clip_ms = await self._encoder.probe_duration_ms(
                source, timeout_seconds=deadline.remaining()
            )
            if clip_ms is None:
                padded = None
            elif padded is not None:
                padded += max(0, segment.frames - frame_at(clip_ms))
            names.append(segment_name(index))
            await self._encoder.segment(
                source,
                workdir / names[-1],
                frames=segment.frames,
                width=cut.width,
                height=cut.height,
                maxrate=maxrate,
                timeout_seconds=deadline.remaining(),
            )
            await asyncio.to_thread(source.unlink)
        set_stage("concat")
        list_file = workdir / "segments.txt"
        await asyncio.to_thread(list_file.write_text, concat_list(names), "ascii")
        output = workdir / "cut.mp4"
        await self._encoder.concat(
            list_file,
            song,
            output,
            duration_ms=cut.duration_ms,
            timeout_seconds=deadline.remaining(),
        )
        encode_ms = int((time.monotonic() - started) * 1000)
        data = await asyncio.to_thread(output.read_bytes)
        if len(data) > self._settings.studio_final_cut_max_bytes:
            raise _AssemblyFailed(StudioFinalCutErrorCode.TOO_LARGE)
        return _Encoded(data=data, padded_frames=padded, encode_ms=encode_ms)

    async def _store(
        self, cut: StudioFinalCut, lease_token: UUID, filename: str, encoded: _Encoded
    ) -> None:
        """Store the video, then hold it and complete the cut: one transaction, or nothing."""
        async with self._sessions() as session:
            uploads = self._uploads(session, cut.product_id)
            stored = await uploads.store_studio_video(
                user_id=cut.user_id,
                data=encoded.data,
                filename=filename,
                origin=UploadOrigin.STUDIO_FINAL_CUT,
            )
            try:
                row = await self._complete(session, cut, lease_token, stored.id)
                if row is not None:
                    await session.commit()
            except BaseException:
                await abandon_upload(session, uploads, stored.storage_keys)
                raise
            if row is None:
                # Requeued, or claimed again by another process: that claim's video is the one.
                await abandon_upload(session, uploads, stored.storage_keys)
                logger.warning("studio.final_cut.lease_lost", final_cut_id=str(cut.id))
                return
        held = {"padded_frames": encoded.padded_frames} if encoded.padded_frames is not None else {}
        logger.info(
            "studio.final_cut.completed",
            final_cut_id=str(row.id),
            shots=len(row.plan),
            encode_ms=encoded.encode_ms,
            size_bytes=len(encoded.data),
            resolution=row.resolution,
            **held,
        )
        await self._events.cut_updated(row)

    async def _complete(
        self, session: AsyncSession, cut: StudioFinalCut, lease_token: UUID, upload_id: UUID
    ) -> StudioFinalCut | None:
        """Lock the claimed cut, pin its video and mark it done; ``None`` if the claim is lost."""
        cuts = StudioFinalCutRepository(session)
        if await cuts.lock_claimed(cut.id, lease_token) is None:
            return None
        holds = AssetHoldService(session, retention_days=self._settings.retention_days)
        hold_id = await holds.hold(
            AssetRef(source=LibraryAssetSource.UPLOAD, asset_id=upload_id),
            holder=AssetHolder(kind=FINAL_CUT_HOLDER_KIND, id=cut.id),
            user_id=cut.user_id,
            product_id=cut.product_id,
            accept=frozenset({MediaKind.VIDEO}),
        )
        row = await cuts.complete(cut.id, lease_token, video_upload_id=upload_id, hold_id=hold_id)
        if row is None:  # pragma: no cover - the row is locked under this claim
            raise RuntimeError("a locked cut was not completed")
        return row

    # ----------------------------------------------------------------------------------------
    # failing
    # ----------------------------------------------------------------------------------------

    async def _refund(
        self, session: AsyncSession, cut: StudioFinalCut, code: StudioFinalCutErrorCode
    ) -> BalanceEvent | None:
        """Return the reservation, in the transaction that wrote ``failed``."""
        if cut.price_tokens <= 0:
            return None
        result = await self._billing.refund(
            cut.id,
            description="Studio music video failed",
            metadata={"studio_final_cut_id": str(cut.id), "reason": code.value},
            session=session,
            product_id=cut.product_id,
            user_id=cut.user_id,
        )
        return result.event

    async def _fail(
        self, cut: StudioFinalCut, lease_token: UUID, code: StudioFinalCutErrorCode
    ) -> None:
        async with self._sessions() as session:
            row = await StudioFinalCutRepository(session).fail_running(
                cut.id, lease_token, error_code=code
            )
            if row is None:
                logger.warning("studio.final_cut.lease_lost", final_cut_id=str(cut.id))
                return
            refund = await self._refund(session, row, code)
            await session.commit()
        await self._published_failure(row, refund)

    async def _published_failure(self, row: StudioFinalCut, refund: BalanceEvent | None) -> None:
        logger.warning(
            "studio.final_cut.failed", final_cut_id=str(row.id), error_code=row.error_code
        )
        await self._events.cut_updated(row)
        await self._events.balance_changed(refund)


def build_final_cut_assembler(
    settings: Settings,
    *,
    sessions: async_sessionmaker[AsyncSession],
    storage: R2StorageService,
    billing: BillingService,
    event_bus: EventBus | None,
    encoder: FinalCutEncoder | None = None,
) -> FinalCutAssembler:
    """The assembler as a process runs it.

    Its ingest service has a video slot of its own, so storing a long cut never takes a slot a
    user's upload is waiting for. ``encoder`` is ffmpeg unless one is given.
    """
    studio_videos = StudioVideoIngest(
        ingestor=build_final_cut_ingest_service(settings, video_slots=asyncio.Semaphore(1)),
        max_bytes=settings.studio_final_cut_max_bytes,
    )

    def uploads(session: AsyncSession, product_id: str) -> UserContentService:
        return UserContentService(
            storage,
            session,
            product_id=product_id,
            retention_days=settings.retention_days,
            media_ingestor=studio_videos.ingestor,
            studio_videos=studio_videos,
        )

    return FinalCutAssembler(
        sessions=sessions,
        storage=storage,
        billing=billing,
        encoder=encoder or FfmpegFinalCutEncoder(threads=settings.studio_final_cut_ffmpeg_threads),
        uploads=uploads,
        events=StudioFinalCutEvents(event_bus),
        settings=settings,
    )
