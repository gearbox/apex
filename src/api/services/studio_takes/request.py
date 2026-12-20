"""Shot takes, request side: quote, queue, read, pick, show in the library, delete (S4b).

**This module only queues.** A render request writes ``queued`` take rows and returns; it never
talks to the video provider (Wan accepts a task *inside* the generation call, so forty shots would
be forty upstream calls in one HTTP request, with a partial failure halfway). The submitter worker
(``submitter.py``) sends them, a few per user at a time.

Locks are the storyboard's: **track, then audio version**. Every write that depends on the audio's
takes (render, pick, delete, and the audio / track deletes) takes them in that order, so a render
cannot slip a take in under a delete that already checked there were none in flight.

Logs carry ids, counts and codes only: never a prompt.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import msgspec
import structlog
from sqlalchemy.exc import IntegrityError

from src.api.schemas.studio_takes import (
    PickOut,
    ShotOut,
    ShotPickOut,
    ShotsOut,
    TakeCreate,
    TakeDetailOut,
    TakeQuoteItemOut,
    TakeQuoteOut,
)
from src.api.services.library_holds import (
    AssetHeldError,
    AssetHolder,
    AssetNotEligibleError,
    AssetNotFoundError,
    holder_counts_for_ref,
)
from src.api.services.studio_takes.views import (
    take_detail,
    take_expired,
    take_in_flight,
    take_out,
    take_ready,
    take_view,
)
from src.core.enums import (
    AssetDeleteOutcome,
    MediaKind,
    ModelType,
    StudioTakeMode,
    StudioTakePromptSource,
    VideoResolution,
)
from src.core.library_ref import AssetRef, LibraryAssetSource, format_asset_ref
from src.core.model_registry import get_model_meta
from src.core.uid import new_id
from src.db.integrity import violated_constraint
from src.db.models.studio import SHOT_PICK_HOLDER_KIND
from src.db.repositories.studio_storyboard import StudioStoryboardRepository
from src.db.repositories.studio_takes import (
    StudioShotPickRepository,
    StudioTakeRepository,
    StudioTakeRequestRepository,
    TakeRow,
)
from src.studio.constraints import TAKE_PROMPT_MAX_CHARS
from src.studio.errors import (
    DocumentIssue,
    IdempotencyConflict,
    IdempotencyKeyRequired,
    ShotNotFound,
    ShotPromptTooLong,
    ShotTakeLimit,
    StoryboardNotFound,
    StudioDocumentInvalid,
    TakeExpired,
    TakeInProgress,
    TakeIsPicked,
    TakeNotFound,
    TakeNotReady,
    TakesQueueFull,
)
from src.studio.pricing import PriceSurface, check_expected_price
from src.studio.services.take_cast import load_cast_render_info
from src.studio.services.track_audio import lock_owned_audio
from src.studio.storyboard import decode_stored_storyboard
from src.studio.takes import (
    CastRenderInfo,
    ShotRenderPlan,
    iter_shots,
    plan_shot,
    resolution_covers,
    shot_fingerprint,
    take_usable,
)
from src.studio.validation import normalize_block

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.services.billing import BillingService
    from src.api.services.content_proxy import ContentProxyService
    from src.api.services.library import LibraryService
    from src.api.services.library_holds import AssetHoldService
    from src.api.services.pricing import PricingService
    from src.api.services.studio_takes.events import StudioTakeEvents
    from src.core.config import Settings
    from src.db.models.studio import StudioShotTake
    from src.studio.storyboard import Scene, Shot, StoryboardDocument

__all__ = ["RenderWrite", "StudioTakeService"]

logger = structlog.get_logger(__name__)

_MAX_KEY_LENGTH: Final = 128
_MODEL: Final = ModelType.WAN_3_VIDEO
_ACCEPTED_KINDS: Final = frozenset({MediaKind.VIDEO})


@dataclass(frozen=True, slots=True)
class RenderWrite:
    """The takes a render request queued, or replayed; publish them after the commit."""

    views: tuple[TakeRow, ...]
    changed: bool
    """``False`` for an idempotent replay: nothing was written, nothing is published."""

    @property
    def rows(self) -> tuple[StudioShotTake, ...]:
        return tuple(view.take for view in self.views)

    @property
    def takes(self) -> list[TakeDetailOut]:
        return [take_detail(view) for view in self.views]


@dataclass(frozen=True, slots=True)
class _Board:
    """A storyboard version read for takes: its document and its audio."""

    storyboard_id: UUID
    audio_id: UUID
    document: StoryboardDocument
    duration_ms: int


@dataclass(frozen=True, slots=True)
class _Pick:
    scene: Scene
    shot: Shot
    path: str
    plan: ShotRenderPlan | None = None


def _request_hash(storyboard_id: UUID, data: TakeCreate) -> str:
    """Identity of a render request: the storyboard plus the body **as sent** (normalized), with
    its collections in a fixed order. The same key and the same hash replay; another body is 409."""
    body = {
        "scope": data.scope,
        "shot_ids": sorted(str(shot_id) for shot_id in data.shot_ids),
        "resolution": data.resolution.value,
        "prompts": {str(k): v for k, v in sorted((data.prompts or {}).items())},
        "prompt_sources": {str(k): v for k, v in sorted((data.prompt_sources or {}).items())},
        "expected_tokens": data.expected_tokens,
    }
    return hashlib.sha256(
        f"{storyboard_id}\n".encode() + msgspec.json.encode(body, order="sorted")
    ).hexdigest()


class StudioTakeService:
    """Quote, queue, read, pick, show in the library and delete takes (one request transaction)."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        pricing: PricingService,
        billing: BillingService,
        holds: AssetHoldService,
        library: LibraryService,
        content_proxy: ContentProxyService,
        settings: Settings,
        events: StudioTakeEvents,
    ) -> None:
        self._session = session
        self._pricing = pricing
        self._billing = billing
        self._holds = holds
        self._library = library
        self._content_proxy = content_proxy
        self._settings = settings
        self._events = events
        self._requests = StudioTakeRequestRepository(session)
        self._takes = StudioTakeRepository(session)
        self._picks = StudioShotPickRepository(session)
        self._boards = StudioStoryboardRepository(session)
        self._price_cache: dict[tuple[str, int, int, VideoResolution], int] = {}

    # ----------------------------------------------------------------------------------------
    # reading a storyboard
    # ----------------------------------------------------------------------------------------

    async def _board(self, storyboard_id: UUID, user_id: UUID, product_id: str) -> _Board:
        found = await self._boards.get(storyboard_id, user_id=user_id, product_id=product_id)
        if found is None:
            raise StoryboardNotFound
        row, duration_ms = found
        return _Board(
            storyboard_id=row.id,
            audio_id=row.audio_version_id,
            document=decode_stored_storyboard(row.schema_version, row.content),
            duration_ms=duration_ms,
        )

    # ----------------------------------------------------------------------------------------
    # the shots list
    # ----------------------------------------------------------------------------------------

    async def shots(self, storyboard_id: UUID, user_id: UUID, product_id: str) -> ShotsOut:
        """Every shot of a storyboard with its takes and its pick.

        Two reads of takes and picks, however many shots there are: one statement for the takes
        with their jobs and outputs, one for the picks. A take rendered from an earlier wording of
        a shot is listed too, marked ``stale``, so nothing paid for disappears from view.

        Raises:
            StoryboardNotFound: No such storyboard for the caller.
        """
        board = await self._board(storyboard_id, user_id, product_id)
        rows = await self._takes.list_for_audio(
            board.audio_id, user_id=user_id, product_id=product_id
        )
        picks = {
            pick.shot_id: pick.take_id
            for pick in await self._picks.list_for_audio(
                board.audio_id, user_id=user_id, product_id=product_id
            )
        }
        by_shot: dict[UUID, list[TakeRow]] = {}
        for row in rows:
            by_shot.setdefault(row.take.shot_id, []).append(row)
        shots: list[ShotOut] = []
        for scene, shot in iter_shots(board.document):
            fingerprint = shot_fingerprint(board.document, scene, shot)
            mine = by_shot.get(shot.id, [])
            pick: ShotPickOut | None = None
            picked_id = picks.get(shot.id)
            if picked_id is not None:
                picked = next((row for row in mine if row.take.id == picked_id), None)
                pick = ShotPickOut(
                    take_id=picked_id,
                    usable=picked is not None and take_usable(take_view(picked), shot, fingerprint),
                )
            shots.append(
                ShotOut(
                    shot_id=shot.id,
                    fingerprint=fingerprint,
                    duration_ms=shot.end_ms - shot.start_ms,
                    takes=[take_out(row, shot=shot, fingerprint=fingerprint) for row in mine],
                    pick=pick,
                )
            )
        return ShotsOut(storyboard_id=storyboard_id, shots=shots)

    async def get(self, take_id: UUID, user_id: UUID, product_id: str) -> TakeDetailOut:
        """One take, with its prompt (the owner's own text).

        Raises:
            TakeNotFound: No such take for the caller.
        """
        row = await self._takes.get(take_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise TakeNotFound
        return take_detail(row)

    # ----------------------------------------------------------------------------------------
    # selecting shots and pricing them
    # ----------------------------------------------------------------------------------------

    @staticmethod
    def _covered(
        rows: Sequence[TakeRow],
        shot: Shot,
        fingerprint: str,
        resolution: VideoResolution,
    ) -> bool:
        """A usable take, or one on its way (queued, or its job working), already stands for the
        shot: same id and fingerprint, long enough once it is done, and rendered at the requested
        resolution or higher (a 720p take does not cover ``missing`` at 1080p)."""
        for row in rows:
            take = row.take
            if (
                take.shot_id != shot.id
                or take.fingerprint != fingerprint
                or take.duration_s * 1000 < shot.end_ms - shot.start_ms
                or not resolution_covers(take.resolution, resolution)
            ):
                continue
            if take_in_flight(row) or take_usable(take_view(row), shot, fingerprint):
                return True
        return False

    def _select(
        self,
        document: StoryboardDocument,
        takes: Mapping[UUID, Sequence[TakeRow]],
        *,
        scope: str,
        shot_ids: Sequence[UUID],
        resolution: VideoResolution,
    ) -> list[_Pick]:
        """The shots a request means, in document order, each with the path that names it.

        Raises:
            ShotNotFound: A named shot is not in the storyboard.
        """
        chosen: list[_Pick] = []
        wanted = set(shot_ids)
        for scene_index, scene in enumerate(document.scenes):
            for shot_index, shot in enumerate(scene.shots):
                path = f"scenes[{scene_index}].shots[{shot_index}]"
                if scope == "shots":
                    if shot.id in wanted:
                        chosen.append(_Pick(scene, shot, path))
                elif not self._covered(
                    takes.get(shot.id, ()),
                    shot,
                    shot_fingerprint(document, scene, shot),
                    resolution,
                ):
                    chosen.append(_Pick(scene, shot, path))
        if scope == "shots" and len(chosen) != len(wanted):
            raise ShotNotFound
        return chosen

    async def _cast(
        self, picks: Sequence[_Pick], user_id: UUID, product_id: str
    ) -> dict[UUID, CastRenderInfo]:
        """The cast the chosen shots name, as the take needs it (names, appearance, references).

        Raises:
            StudioDocumentInvalid: A member or look of a shot was deleted since the storyboard was
                written: ``scenes[i].shots[j].cast[k]`` / ``cast_member_not_found`` or
                ``cast_look_not_found``. Cast is never frozen into a storyboard (S4-8).
        """
        member_ids = {item.cast_member_id for pick in picks for item in pick.shot.cast}
        if not member_ids:
            return {}
        info = await load_cast_render_info(
            self._session, member_ids, user_id=user_id, product_id=product_id
        )
        issues: list[DocumentIssue] = []
        for pick in picks:
            for index, item in enumerate(pick.shot.cast):
                path = f"{pick.path}.cast[{index}]"
                member = info.get(item.cast_member_id)
                if member is None:
                    issues.append(DocumentIssue(f"{path}.cast_member_id", "cast_member_not_found"))
                elif item.look_id is not None and item.look_id not in member.look_reference_ids:
                    issues.append(DocumentIssue(f"{path}.look_id", "cast_look_not_found"))
        if issues:
            raise StudioDocumentInvalid(tuple(issues))
        return info

    async def _price(self, plan: ShotRenderPlan, resolution: VideoResolution) -> int:
        """One take's tokens: what the ordinary generation path will quote for it (S4b-14)."""
        key = (plan.mode, len(plan.reference_ids), plan.duration_s, resolution)
        cached = self._price_cache.get(key)
        if cached is not None:
            return cached
        tokens = await self._pricing.quote(
            _MODEL.provider.value,
            plan.mode,
            _MODEL.value,
            n=1,
            source_media_count=len(plan.reference_ids),
            billed_seconds=plan.duration_s,
            video_resolution=resolution,
            session=self._session,
        )
        self._price_cache[key] = tokens
        return tokens

    async def _plans(
        self,
        board: _Board,
        picks: Sequence[_Pick],
        user_id: UUID,
        product_id: str,
    ) -> list[_Pick]:
        cast = await self._cast(picks, user_id, product_id)
        video = get_model_meta(_MODEL).video
        if video is None:  # pragma: no cover - a registry bug
            raise RuntimeError("the video model has no video constraints")
        planned = [
            _Pick(
                pick.scene,
                pick.shot,
                pick.path,
                plan_shot(
                    board.document,
                    pick.scene,
                    pick.shot,
                    cast,
                    model_min=video.min_duration,
                    model_max=video.max_duration,
                ),
            )
            for pick in picks
        ]
        # Stored storyboards are validated before they reach this service. Keep that invariant at
        # the take boundary too, so an empty template is a document error instead of a DB CHECK 500.
        empty = [
            DocumentIssue(f"{pick.path}.description", "empty_after_normalization")
            for pick in planned
            if not _planned(pick).prompt
        ]
        if empty:
            raise StudioDocumentInvalid(tuple(empty))
        return planned

    # ----------------------------------------------------------------------------------------
    # quote
    # ----------------------------------------------------------------------------------------

    async def quote(
        self,
        storyboard_id: UUID,
        *,
        scope: str,
        shot_ids: Sequence[UUID],
        resolution: VideoResolution,
        user_id: UUID,
        product_id: str,
    ) -> TakeQuoteOut:
        """What rendering would cost. Read-only, no lock; a confirmation, not a reservation.

        ``scope="missing"`` prices every shot without a usable take that is completed or on its
        way (a queued take, or one whose job is working, with the shot's fingerprint, enough
        duration, and the requested resolution or higher covers it).

        Raises:
            StoryboardNotFound: No such storyboard for the caller.
            ShotNotFound: A named shot is not in the storyboard.
            StudioDocumentInvalid: A shot names cast that was deleted, or its template prompt is
                empty.
        """
        board = await self._board(storyboard_id, user_id, product_id)
        rows = await self._takes.list_for_audio(
            board.audio_id, user_id=user_id, product_id=product_id
        )
        picks = self._select(
            board.document,
            _by_shot(rows),
            scope=scope,
            shot_ids=shot_ids,
            resolution=resolution,
        )
        plans = await self._plans(board, picks, user_id, product_id)
        items: list[TakeQuoteItemOut] = []
        for pick in plans:
            plan = _planned(pick)
            items.append(
                TakeQuoteItemOut(
                    shot_id=plan.shot_id,
                    mode=StudioTakeMode(plan.mode),
                    reference_count=len(plan.reference_ids),
                    duration_s=plan.duration_s,
                    tokens=await self._price(plan, resolution),
                )
            )
        return TakeQuoteOut(
            resolution=resolution, takes=items, total_tokens=sum(item.tokens for item in items)
        )

    # ----------------------------------------------------------------------------------------
    # render
    # ----------------------------------------------------------------------------------------

    @staticmethod
    def _valid_key(raw: str | None) -> str:
        key = (raw or "").strip()
        if not key or len(key) > _MAX_KEY_LENGTH:
            raise IdempotencyKeyRequired
        return key

    @staticmethod
    def _normalized(data: TakeCreate) -> tuple[TakeCreate, dict[UUID, str]]:
        """The request as it is hashed and stored, and every problem with it reported at once.

        Raises:
            StudioDocumentInvalid: The shots, the prompts and their sources do not fit together,
                or a prompt is empty after normalization.
        """
        issues: list[DocumentIssue] = []
        if data.scope == "shots":
            if not data.shot_ids:
                issues.append(DocumentIssue("shot_ids", "too_few_items"))
            seen: set[UUID] = set()
            for index, shot_id in enumerate(data.shot_ids):
                if shot_id in seen:
                    issues.append(DocumentIssue(f"shot_ids[{index}]", "duplicate_shot"))
                seen.add(shot_id)
        else:
            if data.shot_ids:
                issues.append(DocumentIssue("shot_ids", "not_allowed_for_missing"))
            if data.prompts:
                issues.append(DocumentIssue("prompts", "not_allowed_for_missing"))
        prompts: dict[UUID, str] = {}
        sources = data.prompt_sources or {}
        for shot_id, raw in (data.prompts or {}).items():
            if data.scope == "shots" and shot_id not in set(data.shot_ids):
                issues.append(DocumentIssue(f"prompts[{shot_id}]", "unknown_shot"))
            text = normalize_block(raw)
            if text is None:
                issues.append(DocumentIssue(f"prompts[{shot_id}]", "empty_after_normalization"))
            else:
                prompts[shot_id] = text
            if shot_id not in sources:
                issues.append(DocumentIssue(f"prompt_sources[{shot_id}]", "required"))
        issues.extend(
            DocumentIssue(f"prompt_sources[{shot_id}]", "unknown_shot")
            for shot_id in sources
            if shot_id not in (data.prompts or {})
        )
        if issues:
            raise StudioDocumentInvalid(tuple(issues))
        return msgspec.structs.replace(data, prompts=prompts or None), prompts

    async def render(
        self,
        storyboard_id: UUID,
        data: TakeCreate,
        *,
        idempotency_key: str | None,
        user_id: UUID,
        product_id: str,
    ) -> RenderWrite:
        """Queue takes for the named shots, or for every shot without a usable take.

        One transaction, **no upstream call**: it writes ``queued`` rows and the worker sends
        them. The price is recomputed under the locks and must equal ``expected_tokens``; the
        balance must cover it (the reservation itself is made per take, when it is sent).

        Raises:
            IdempotencyKeyRequired: No usable ``Idempotency-Key``.
            IdempotencyConflict: The key belongs to a different request.
            StudioDocumentInvalid: The body does not fit together, a shot names cast that was
                deleted (``cast_member_not_found`` at the shot's path), or its template prompt is
                empty.
            StoryboardNotFound: No such storyboard for the caller.
            ShotNotFound: A named shot is not in the storyboard.
            ShotPromptTooLong: A prompt is longer than the video model takes (never truncated).
            QuoteChanged: The recomputed price differs from ``expected_tokens``.
            InsufficientBalanceError: The balance does not cover the quote (``402``).
            TakesQueueFull: The user would have too many takes queued or rendering.
            ShotTakeLimit: A shot would have too many takes.
        """
        key = self._valid_key(idempotency_key)
        normalized, prompts = self._normalized(data)
        request_hash = _request_hash(storyboard_id, normalized)
        request_id = await self._requests.claim(
            user_id, product_id, key, request_hash, storyboard_id
        )
        if request_id is None:
            existing = await self._requests.get_by_key(user_id, key)
            if existing is None:  # pragma: no cover - the unique insert just observed this row
                raise RuntimeError("a conflicted take request disappeared")
            if existing.product_id != product_id or existing.request_hash != request_hash:
                raise IdempotencyConflict
            # The request-key insert waits out concurrent submissions, so its committed row is
            # now the only authority for replay, even if every take has since been deleted.
            rows = await self._takes.rows_by_request(
                existing.id, user_id=user_id, product_id=product_id
            )
            return RenderWrite(views=tuple(rows), changed=False)

        # Lock order is request key → track → audio → user quota. Same-key requests serialize
        # before either track/audio lock, so they cannot form a cross-track lock cycle; nothing
        # takes the quota lock before a track or audio lock.
        board = await self._board(storyboard_id, user_id, product_id)
        # Track, then audio version. The storyboard is read again once they are held: it may have
        # been deleted while this request waited.
        await lock_owned_audio(self._session, board.audio_id, user_id, product_id)
        board = await self._board(storyboard_id, user_id, product_id)

        rows = await self._takes.list_for_audio(
            board.audio_id, user_id=user_id, product_id=product_id
        )
        picks = self._select(
            board.document,
            _by_shot(rows),
            scope=normalized.scope,
            shot_ids=normalized.shot_ids,
            resolution=normalized.resolution,
        )
        if not picks:
            return RenderWrite(views=(), changed=False)
        plans = [_planned(pick) for pick in await self._plans(board, picks, user_id, product_id)]

        sent: dict[UUID, tuple[str, StudioTakePromptSource]] = {}
        sources = normalized.prompt_sources or {}
        for plan in plans:
            given = prompts.get(plan.shot_id)
            text, source = (
                (given, StudioTakePromptSource(sources[plan.shot_id]))
                if given is not None
                else (plan.prompt, StudioTakePromptSource.TEMPLATE)
            )
            if len(text) > TAKE_PROMPT_MAX_CHARS:
                raise ShotPromptTooLong(str(plan.shot_id))
            sent[plan.shot_id] = (text, source)

        prices = [await self._price(plan, normalized.resolution) for plan in plans]
        total = sum(prices)
        check_expected_price(normalized.expected_tokens, total, surface=PriceSurface.TAKES)
        account = await self._billing.resolve_account_for_user(user_id, session=self._session)
        # This is deliberately a non-locking pre-check: each take reserves tokens when the worker
        # submits it, and a later reservation failure follows the ordinary insufficient-token path.
        await self._billing.assert_sufficient_balance(account.id, total, session=self._session)

        queued_limit = self._settings.studio_takes_queued_per_user
        await self._takes.lock_owner_quota(user_id)
        if (
            await self._takes.count_in_flight_for_owner(user_id=user_id, product_id=product_id)
            + len(plans)
            > queued_limit
        ):
            raise TakesQueueFull(queued_limit)
        per_shot = self._settings.studio_takes_per_shot
        # The audio lock above already serializes this per-shot count for this audio version.
        counts = await self._takes.counts_per_shot(
            board.audio_id, [plan.shot_id for plan in plans], user_id=user_id, product_id=product_id
        )
        if any(counts.get(plan.shot_id, 0) + 1 > per_shot for plan in plans):
            raise ShotTakeLimit(per_shot)

        aspect_ratio = board.document.aspect_ratio
        inserted = [
            await self._takes.insert(
                user_id=user_id,
                product_id=product_id,
                audio_version_id=board.audio_id,
                request_id=request_id,
                shot_id=plan.shot_id,
                storyboard_id=board.storyboard_id,
                fingerprint=plan.fingerprint,
                mode=plan.mode,
                prompt=sent[plan.shot_id][0],
                prompt_source=sent[plan.shot_id][1].value,
                reference_ids=plan.reference_ids,
                duration_s=plan.duration_s,
                resolution=normalized.resolution.value,
                aspect_ratio=aspect_ratio,
                quoted_tokens=price,
            )
            for plan, price in zip(plans, prices, strict=True)
        ]
        logger.info(
            "studio.takes.queued",
            audio_id=str(board.audio_id),
            storyboard_id=str(board.storyboard_id),
            count=len(inserted),
            resolution=normalized.resolution.value,
            total_tokens=total,
        )
        return RenderWrite(
            views=tuple(TakeRow(row, None, False, True, None, False) for row in inserted),
            changed=True,
        )

    async def publish(self, write: RenderWrite) -> None:
        """Publish what ``write`` changed. Call strictly after the transaction committed."""
        if not write.changed:
            return
        for row in write.rows:
            await self._events.take_updated(row)

    # ----------------------------------------------------------------------------------------
    # picks
    # ----------------------------------------------------------------------------------------

    async def pick(
        self, audio_id: UUID, shot_id: UUID, take_id: UUID | None, user_id: UUID, product_id: str
    ) -> PickOut:
        """Pick a take for a shot (or none), holding its file against retention (S4b-12).

        The hold of the new pick is taken and the old one released in one transaction: the shot's
        file is never unpinned in between, and never both are kept. A take need not be usable for
        any particular storyboard to be picked: picks are per shot, and the assembly checks the
        storyboard it assembles.

        Raises:
            AudioVersionNotFound: No such audio version for the caller.
            TakeNotFound: The take is not this audio's and this shot's.
            TakeNotReady: The take has no finished video yet.
            TakeExpired: The video is gone.
        """
        await lock_owned_audio(self._session, audio_id, user_id, product_id)
        current = await self._picks.get(audio_id, shot_id, user_id=user_id, product_id=product_id)
        if take_id is None:
            if current is not None:
                await self._picks.delete(current.id)
                await self._holds.release([current.hold_id])
                logger.info("studio.take.unpicked", audio_id=str(audio_id), shot_id=str(shot_id))
            return PickOut(audio_version_id=audio_id, shot_id=shot_id, take_id=None)

        row = await self._takes.get(take_id, user_id=user_id, product_id=product_id)
        if row is None or row.take.audio_version_id != audio_id or row.take.shot_id != shot_id:
            raise TakeNotFound
        if take_expired(row):
            raise TakeExpired
        if not take_ready(row) or row.output_id is None:
            raise TakeNotReady
        if current is not None and current.take_id == take_id:
            return PickOut(audio_version_id=audio_id, shot_id=shot_id, take_id=take_id)

        pick_id = current.id if current is not None else new_id()
        try:
            hold_id = await self._holds.hold(
                AssetRef(source=LibraryAssetSource.OUTPUT, asset_id=row.output_id),
                holder=AssetHolder(kind=SHOT_PICK_HOLDER_KIND, id=pick_id),
                user_id=user_id,
                product_id=product_id,
                accept=_ACCEPTED_KINDS,
            )
        except AssetNotFoundError:
            raise TakeExpired from None
        except AssetNotEligibleError:
            raise TakeNotReady from None
        if current is None:
            await self._picks.insert(
                pick_id=pick_id,
                user_id=user_id,
                product_id=product_id,
                audio_version_id=audio_id,
                shot_id=shot_id,
                take_id=take_id,
                hold_id=hold_id,
            )
        else:
            # Read before the update: the row comes back through the identity map, so ``current``
            # names the new hold afterwards.
            previous_hold_id = current.hold_id
            await self._picks.repoint(pick_id, take_id=take_id, hold_id=hold_id)
            await self._holds.release([previous_hold_id])
        logger.info("studio.take.picked", audio_id=str(audio_id), shot_id=str(shot_id))
        return PickOut(audio_version_id=audio_id, shot_id=shot_id, take_id=take_id)

    # ----------------------------------------------------------------------------------------
    # library visibility
    # ----------------------------------------------------------------------------------------

    async def set_in_library(
        self, take_id: UUID, in_library: bool, user_id: UUID, product_id: str
    ) -> TakeDetailOut:
        """Show a take in the library Gallery, or hide it again (S4b-4).

        Raises:
            TakeNotFound: No such take for the caller.
            TakeNotReady: The take has no job yet, so there is nothing to show.
        """
        row = await self._takes.get(take_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise TakeNotFound
        if row.take.job_id is None:
            raise TakeNotReady
        await self._takes.set_hidden(
            row.take.job_id, hidden=not in_library, user_id=user_id, product_id=product_id
        )
        updated = await self._takes.get(take_id, user_id=user_id, product_id=product_id)
        if updated is None:  # pragma: no cover - the row was read a moment ago
            raise TakeNotFound
        return take_detail(updated)

    # ----------------------------------------------------------------------------------------
    # delete
    # ----------------------------------------------------------------------------------------

    async def delete(self, take_id: UUID, user_id: UUID, product_id: str) -> None:
        """Delete a take that is neither picked nor in flight; its video goes with it (S4b-16).

        The row is deleted first and the output through the library's own delete (database
        first, then R2): that delete **commits** (the row's removal rides in the same commit), so
        nothing else may follow it in this transaction. A take without a video is just a row.

        Raises:
            TakeNotFound: No such take for the caller.
            TakeIsPicked: The take is picked for its shot.
            TakeInProgress: The take is queued or its job is working.
            AssetHeldError: Something else (a cast reference) holds the video.
        """
        row = await self._takes.get(take_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise TakeNotFound
        await lock_owned_audio(self._session, row.take.audio_version_id, user_id, product_id)
        row = await self._takes.get(take_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise TakeNotFound
        if await self._picks.get_for_take(take_id) is not None:
            raise TakeIsPicked
        if take_in_flight(row):
            raise TakeInProgress

        output_id = row.output_id
        try:
            async with self._session.begin_nested():
                await self._takes.delete(take_id, user_id=user_id, product_id=product_id)
        except IntegrityError as exc:
            # A pick appeared between the check and the delete: say so, never a 500.
            if violated_constraint(exc, frozenset({"fk_studio_shot_picks_take"})) is None:
                raise
            raise TakeIsPicked from exc
        if output_id is None:
            logger.info("studio.take.deleted", take_id=str(take_id), had_output=False)
            return
        await self._session.flush()
        output_ref = AssetRef(source=LibraryAssetSource.OUTPUT, asset_id=output_id)
        outcome = await self._library.delete_asset(
            format_asset_ref(output_ref.source, output_ref.asset_id),
            user_id,
            product_id,
            session=self._session,
            content_proxy=self._content_proxy,
        )
        if outcome is AssetDeleteOutcome.DELETED:
            logger.info("studio.take.deleted", take_id=str(take_id), had_output=True)
            return
        # The library delete rolled back with it the row delete flushed above (or, for HELD,
        # changed nothing): undo whatever is pending, then finish the job the user asked for.
        await self._session.rollback()
        if outcome is AssetDeleteOutcome.HELD:
            raise AssetHeldError(await holder_counts_for_ref(self._session, output_ref))
        # NOT_FOUND: the video was already gone (retention); only the row is left.
        await self._takes.delete(take_id, user_id=user_id, product_id=product_id)
        await self._session.commit()
        logger.info("studio.take.deleted", take_id=str(take_id), had_output=False)


def _by_shot(rows: Sequence[TakeRow]) -> dict[UUID, list[TakeRow]]:
    grouped: dict[UUID, list[TakeRow]] = {}
    for row in rows:
        grouped.setdefault(row.take.shot_id, []).append(row)
    return grouped


def _planned(pick: _Pick) -> ShotRenderPlan:
    if pick.plan is None:  # pragma: no cover - ``_plans`` builds one for every pick
        raise RuntimeError("a shot was priced before it was planned")
    return pick.plan
