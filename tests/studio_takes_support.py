"""A committed studio world for shot-take integration tests (S4b).

One funded owner, a track with a plan, lyrics, a 60 s audio version, a complete timeline and a
four-shot storyboard, plus builders for cast, completed takes and the services under test. Rows are
committed (the submitter opens sessions of its own) and removed again afterwards;
``token_transactions`` is trigger-immutable, hence the ``replica`` role when cleaning up.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

from sqlalchemy import delete, select, text, update

from src.api.schemas.studio_storyboards import StoryboardCreate
from src.api.services.billing import BillingService
from src.api.services.content_proxy import ContentProxyService
from src.api.services.library import LibraryService
from src.api.services.pricing import PricingService
from src.api.services.studio_takes.events import StudioTakeEvents
from src.api.services.studio_takes.request import StudioTakeService
from src.core.enums import JobStatus, StudioStoryboardOrigin, VideoResolution
from src.core.uid import new_id
from src.db.models.billing import PricingRule, TokenAccount, TokenTransaction
from src.db.models.storage import GenerationJob
from src.db.models.studio import StudioShotTake
from src.db.repositories.studio_takes import StudioTakeRepository, StudioTakeRequestRepository
from src.studio.services.storyboard import StoryboardService
from src.studio.storyboard import Scene, Shot, ShotCast, StoryboardDocument
from src.studio.takes import shot_fingerprint
from tests.cast_support import cast_service, create_body, ref_in
from tests.library_holds_support import make_holds, make_output
from tests.studio_runs_support import RecordingBus
from tests.timeline_support import committed_song, create_timeline
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

    from src.api.schemas.studio import CastMemberOut
    from src.core.config import Settings
    from src.db.models.storage import GenerationOutput
    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld
    from tests.timeline_support import Song

__all__ = [
    "PRODUCT",
    "SHOT_LENGTHS_MS",
    "FakeWanProvider",
    "SubmitterRig",
    "TakeWorld",
    "make_settings",
    "seed_request",
    "seed_wan_pricing",
]

PRODUCT = "vex"
SHOT_LENGTHS_MS = (4_000, 6_000, 25_000, 25_000)
"""The four shots of the world's storyboard, in order; they cover the 60 s audio."""
PRICE_NOTE = "S4b test rule"
RULE_TOKEN_COST = 2
RULE_INPUT_COST = 1
RULE_PER_SECOND = 3


def make_settings(**overrides: Any) -> Settings:
    return hermetic_settings(jwt_secret_key="x" * 40, studio_enabled=True, **overrides)


async def seed_request(
    session: AsyncSession,
    *,
    user_id: UUID,
    product_id: str,
    idempotency_key: str,
    request_hash: str,
    storyboard_id: UUID | None,
) -> UUID:
    """Create a real request row for test-only direct inserts of take rows."""
    request_id = await StudioTakeRequestRepository(session).claim(
        user_id,
        product_id,
        idempotency_key,
        request_hash,
        storyboard_id,
    )
    if request_id is None:
        raise AssertionError("test idempotency key was already claimed")
    return request_id


async def seed_wan_pricing(factory: async_sessionmaker[AsyncSession], *, created_by: UUID) -> None:
    """Per-second rules for Wan's t2v and r2v at every resolution (removed by ``TakeWorld``)."""
    async with factory() as session, session.begin():
        if (
            await session.scalar(select(PricingRule.id).where(PricingRule.notes == PRICE_NOTE))
            is not None
        ):
            return  # another world of this test already seeded them
        for generation_type in ("t2v", "r2v"):
            for resolution, step in (("480p", 0), ("720p", 1), ("1080p", 3)):
                session.add(
                    PricingRule(
                        id=new_id(),
                        provider="alibaba",
                        generation_type=generation_type,
                        model="wan3.0-video",
                        video_resolution=resolution,
                        token_cost=RULE_TOKEN_COST,
                        input_token_cost=RULE_INPUT_COST,
                        per_second_token_cost=RULE_PER_SECOND + step,
                        notes=PRICE_NOTE,
                        created_by=created_by,
                    )
                )


def _board_document(*, style: str | None, shot_ids: list[UUID]) -> StoryboardDocument:
    shots: list[Shot] = []
    start = 0
    for index, (shot_id, length) in enumerate(zip(shot_ids, SHOT_LENGTHS_MS, strict=True)):
        shots.append(
            Shot(
                id=shot_id,
                start_ms=start,
                end_ms=start + length,
                description=f"Shot {index} by the water.",
                camera="Slow push-in",
            )
        )
        start += length
    return StoryboardDocument(
        aspect_ratio="16:9",
        style=style,
        scenes=(
            Scene(id=new_id(), title="Harbour", setting="A grey harbour.", shots=tuple(shots[:2])),
            Scene(id=new_id(), title="Quay", shots=tuple(shots[2:])),
        ),
    )


@dataclass
class TakeWorld:
    """The committed owner, song, storyboard and services every take test builds on."""

    hold: HoldWorld
    engine: AsyncEngine
    song: Song
    account_id: UUID
    storyboard_id: UUID
    shot_ids: list[UUID]
    timeline_id: UUID
    document: StoryboardDocument
    settings: Settings = field(default_factory=make_settings)
    bus: RecordingBus = field(default_factory=RecordingBus)
    storage: MagicMock = field(default_factory=MagicMock)

    # -- setup -----------------------------------------------------------------------------

    @classmethod
    async def create(
        cls, hold: HoldWorld, engine: AsyncEngine, *, balance: int = 10_000, **settings: Any
    ) -> TakeWorld:
        factory = hold.factory
        user = await hold.user()
        song = await committed_song(hold, user)
        account = TokenAccount(
            id=new_id(), user_id=user.id, account_type="personal", product_id=PRODUCT
        )
        async with factory() as session, session.begin():
            session.add(account)
            await session.flush()
            if balance:
                session.add(
                    TokenTransaction(
                        id=new_id(),
                        account_id=account.id,
                        transaction_type="credit",
                        amount=balance,
                        balance_after=balance,
                        product_id=PRODUCT,
                    )
                )
        await seed_wan_pricing(factory, created_by=user.id)
        timeline, _ = await create_timeline(hold, song, song.complete(), make_current=True)
        shot_ids = [new_id() for _ in SHOT_LENGTHS_MS]
        document = _board_document(style="Soft 35mm film", shot_ids=shot_ids)
        async with factory() as session:
            saved = await StoryboardService(session).create(
                song.audio_id,
                user.id,
                PRODUCT,
                StoryboardCreate(content=document, timeline_id=timeline.id, make_current=True),
                origin=StudioStoryboardOrigin.USER,
            )
            await session.commit()
        world = cls(
            hold=hold,
            engine=engine,
            song=song,
            account_id=account.id,
            storyboard_id=saved.out.id,
            shot_ids=shot_ids,
            timeline_id=timeline.id,
            document=document,
            settings=make_settings(**settings),
        )
        world.storage.delete = AsyncMock()
        return world

    async def cleanup(self) -> None:
        """Pricing rules and the funded account (immutable ledger), then the hold world's users."""
        async with self.hold.factory() as session, session.begin():
            await session.execute(delete(PricingRule).where(PricingRule.notes == PRICE_NOTE))
            await session.execute(text("SET LOCAL session_replication_role = 'replica'"))
            await session.execute(
                delete(TokenTransaction).where(TokenTransaction.account_id == self.account_id)
            )
            await session.execute(
                delete(GenerationJob).where(GenerationJob.user_id == self.user.id)
            )
            await session.execute(delete(TokenAccount).where(TokenAccount.id == self.account_id))

    # -- ids and services --------------------------------------------------------------------

    @property
    def user(self) -> User:
        return self.song.user

    @property
    def user_id(self) -> UUID:
        return self.song.user.id

    @property
    def audio_id(self) -> UUID:
        return self.song.audio_id

    @property
    def track_id(self) -> UUID:
        return self.song.track_id

    def sessions(self) -> async_sessionmaker[AsyncSession]:
        return self.hold.factory

    def service(self, session: AsyncSession) -> StudioTakeService:
        return StudioTakeService(
            session,
            pricing=PricingService(),
            billing=BillingService(),
            holds=make_holds(session),
            library=LibraryService(session=session),
            content_proxy=ContentProxyService(
                storage=self.storage,
                settings=SimpleNamespace(content_url_ttl=60),  # type: ignore[arg-type]
            ),
            settings=self.settings,
            events=StudioTakeEvents(self.bus),  # type: ignore[arg-type]
        )

    async def balance(self) -> int:
        async with self.sessions()() as session:
            return await BillingService().get_balance(self.account_id, session=session)

    # -- storyboards -------------------------------------------------------------------------

    def fingerprint(self, shot_id: UUID, document: StoryboardDocument | None = None) -> str:
        document = document or self.document
        for scene in document.scenes:
            for shot in scene.shots:
                if shot.id == shot_id:
                    return shot_fingerprint(document, scene, shot)
        raise KeyError(shot_id)

    def shot(self, shot_id: UUID, document: StoryboardDocument | None = None) -> Shot:
        document = document or self.document
        return next(s for scene in document.scenes for s in scene.shots if s.id == shot_id)

    async def new_storyboard(self, document: StoryboardDocument) -> UUID:
        """Save ``document`` as another version of the audio's storyboard; returns its id."""
        async with self.sessions()() as session:
            saved = await StoryboardService(session).create(
                self.audio_id,
                self.user_id,
                PRODUCT,
                StoryboardCreate(content=document, timeline_id=self.timeline_id),
                origin=StudioStoryboardOrigin.USER,
            )
            await session.commit()
            return saved.out.id

    # -- cast --------------------------------------------------------------------------------

    async def cast_member(
        self, name: str = "Mira", *, references: int = 3, appearance: str | None = "Tall."
    ) -> CastMemberOut:
        """A member with ``references`` image references (each pinning an upload)."""
        assets = [await self.hold.upload(self.user) for _ in range(references)]
        async with self.sessions()() as session:
            member = await cast_service(session).create(
                self.user_id,
                PRODUCT,
                create_body(
                    name,
                    appearance=appearance,
                    references=[ref_in(f"{name} {i}", asset) for i, asset in enumerate(assets)],
                ),
            )
            await session.commit()
            return member

    def with_cast(
        self, shot_id: UUID, *cast: ShotCast, document: StoryboardDocument | None = None
    ) -> StoryboardDocument:
        """``document`` with ``cast`` on one shot."""
        from msgspec.structs import replace

        document = document or self.document
        return replace(
            document,
            scenes=tuple(
                replace(
                    scene,
                    shots=tuple(
                        replace(shot, cast=tuple(cast)) if shot.id == shot_id else shot
                        for shot in scene.shots
                    ),
                )
                for scene in document.scenes
            ),
        )

    def edited(self, shot_id: UUID, **changes: Any) -> StoryboardDocument:
        """The world's document with one shot changed (a new wording, a new time ...)."""
        from msgspec.structs import replace

        return replace(
            self.document,
            scenes=tuple(
                replace(
                    scene,
                    shots=tuple(
                        replace(shot, **changes) if shot.id == shot_id else shot
                        for shot in scene.shots
                    ),
                )
                for scene in self.document.scenes
            ),
        )

    # -- takes -------------------------------------------------------------------------------

    async def take(
        self,
        shot_id: UUID,
        *,
        status: str = "submitted",
        job_status: JobStatus | None = JobStatus.COMPLETED,
        with_output: bool = True,
        fingerprint: str | None = None,
        duration_s: int | None = None,
        document: StoryboardDocument | None = None,
        hidden: bool = True,
        error_code: str | None = None,
        output_expired: bool = False,
        resolution: VideoResolution = VideoResolution.RES_720P,
    ) -> tuple[StudioShotTake, GenerationOutput | None]:
        """Insert a take directly, with the job and output a finished render leaves behind."""
        from datetime import UTC, datetime, timedelta

        shot = self.shot(shot_id, document)
        async with self.sessions()() as session:
            key = f"seed-{uuid4().hex}"
            request_hash = "h" * 64
            request_id = await seed_request(
                session,
                user_id=self.user_id,
                product_id=PRODUCT,
                idempotency_key=key,
                request_hash=request_hash,
                storyboard_id=self.storyboard_id,
            )
            row = await StudioTakeRepository(session).insert(
                user_id=self.user_id,
                product_id=PRODUCT,
                audio_version_id=self.audio_id,
                request_id=request_id,
                shot_id=shot_id,
                storyboard_id=self.storyboard_id,
                fingerprint=fingerprint or self.fingerprint(shot_id, document),
                mode="t2v",
                prompt="A prompt.",
                prompt_source="template",
                reference_ids=(),
                duration_s=duration_s or -(-(shot.end_ms - shot.start_ms) // 1000),
                resolution=resolution.value,
                aspect_ratio="16:9",
                quoted_tokens=10,
            )
            output = None
            if status == "failed":
                await session.execute(
                    text(
                        "UPDATE studio_shot_takes SET status = 'failed', error_code = :code "
                        "WHERE id = :id"
                    ),
                    {"code": error_code or "internal_error", "id": row.id},
                )
            elif status == "submitted":
                job = GenerationJob(
                    id=new_id(),
                    user_id=self.user_id,
                    product_id=PRODUCT,
                    name="Take",
                    prompt="p",
                    status=(job_status or JobStatus.QUEUED).value,
                    generation_type="t2v",
                    provider="alibaba",
                    model="wan3.0-video",
                    hidden_from_library=hidden,
                )
                session.add(job)
                await session.flush()
                if with_output:
                    output = await make_output(
                        session,
                        self.user,
                        job,
                        content_type="video/mp4",
                        expires_at=datetime.now(UTC) - timedelta(hours=1)
                        if output_expired
                        else None,
                    )
                await session.execute(
                    update(StudioShotTake)
                    .where(StudioShotTake.id == row.id)
                    .values(status="submitted", job_id=job.id)
                )
            await session.commit()
            refreshed = await session.execute(
                select(StudioShotTake)
                .where(StudioShotTake.id == row.id)
                .execution_options(populate_existing=True)
            )
            return refreshed.scalar_one(), output


# -- the submitter: a fake Wan provider behind the real GenerationService ---------------------------


class FakeWanProvider:
    """Stands in for ``WanGenerationProvider``: writes the job and the reservation like it does.

    ``behaviour`` decides what a send does: ``"ok"`` (accept), ``"throttle"`` (the provider's own
    ``RATE_LIMITED``), ``"invalid"`` (an ``INVALID_REQUEST``), ``"crash_after_accept"`` (the job and
    the debit are written, then the provider raises - what a failure after Wan accepted the task
    looks like to the orchestrator), ``"boom"`` (an unexpected error before anything is written).
    """

    supports_image_sizing = False

    def __init__(self) -> None:
        self.behaviour = "ok"
        self.requests: list[Any] = []
        self.sources: list[list[tuple[str, UUID]]] = []

    def validate(self, request: Any) -> None:  # noqa: ARG002
        return None

    async def refresh_job(self, session: Any, job: Any) -> None:  # noqa: ARG002
        return None

    async def submit(
        self,
        request: Any,
        *,
        user_id: UUID,
        session: AsyncSession,
        billing_service: BillingService,
        account_id: UUID,
        token_cost: int,
        product_id: str,
        source_media: Any = (),
        **_: object,
    ) -> Any:
        from src.api.services.generation.base import ProviderSubmitResult
        from src.api.services.generation.provider_failures import (
            ProviderFailure,
            ProviderFailureKind,
            ProviderSubmissionFailedError,
        )
        from src.core.enums import Provider
        from src.db.repositories.job import JobRepository

        self.requests.append(request)
        self.sources.append([(s.ref.source.value, s.ref.asset_id) for s in source_media])
        if self.behaviour == "boom":
            raise RuntimeError("the provider exploded")
        job_id = new_id()
        job = await JobRepository(session).create(
            id=job_id,
            user_id=user_id,
            name="Take",
            prompt=request.prompt,
            generation_type=request.generation_type,
            status=JobStatus.QUEUED,
            provider=Provider.ALIBABA,
            model=request.model.value,
            aspect_ratio=request.aspect_ratio.value if request.aspect_ratio else None,
            product_id=product_id,
        )
        reserve = await billing_service.check_and_reserve(
            account_id,
            token_cost,
            job_id,
            metadata={"type": "generation", "provider": "alibaba"},
            description="Generation charge",
            session=session,
            product_id=product_id,
        )
        job.token_cost = token_cost
        job.debit_transaction_id = reserve.txn.id
        await session.flush()
        if self.behaviour == "crash_after_accept":
            raise RuntimeError("the connection dropped after the task was accepted")
        if self.behaviour in ("throttle", "invalid"):
            kind = (
                ProviderFailureKind.RATE_LIMITED
                if self.behaviour == "throttle"
                else ProviderFailureKind.INVALID_REQUEST
            )
            raise ProviderSubmissionFailedError(
                failure=ProviderFailure(
                    kind=kind, provider=Provider.ALIBABA, sanitized_message="refused"
                ),
                job_id=job_id,
                balance_event=reserve.event,
            )
        return ProviderSubmitResult(
            job=job,
            balance_after=reserve.txn.balance_after,
            receipt_held=False,
            balance_event=reserve.event,
        )


@dataclass
class SubmitterRig:
    """The real ``GenerationService`` over a fake Wan provider, and a submitter on top of it."""

    world: TakeWorld
    provider: FakeWanProvider
    generation: Any
    submitter: Any

    @classmethod
    async def create(cls, world: TakeWorld) -> SubmitterRig:
        from src.api.services.generation.rate_limiter import ModelRateLimiter
        from src.api.services.generation.service import GenerationService
        from src.api.services.studio_takes.submitter import StudioTakeSubmitter
        from src.core.enums import Provider

        provider = FakeWanProvider()
        async with world.sessions()() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE generation_models SET is_enabled = true WHERE model_key = 'wan3.0-video'"
                )
            )
        generation = GenerationService(
            providers={Provider.ALIBABA: provider},  # type: ignore[dict-item]
            billing_service=BillingService(),
            pricing_service=PricingService(),
            rate_limiter=ModelRateLimiter(),
            event_bus=world.bus,  # type: ignore[arg-type]
            retention_days=7,
        )
        submitter = StudioTakeSubmitter(
            sessions=world.sessions(),
            generation=generation,
            events=StudioTakeEvents(world.bus),  # type: ignore[arg-type]
            settings=world.settings,
        )
        return cls(world, provider, generation, submitter)

    def with_settings(self, **overrides: Any) -> None:
        """Rebuild the submitter on settings with ``overrides`` (the world's too)."""
        from src.api.services.studio_takes.submitter import StudioTakeSubmitter

        self.world.settings = make_settings(**overrides)
        self.submitter = StudioTakeSubmitter(
            sessions=self.world.sessions(),
            generation=self.generation,
            events=StudioTakeEvents(self.world.bus),  # type: ignore[arg-type]
            settings=self.world.settings,
        )

    async def close(self) -> None:
        async with self.world.sessions()() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE generation_models SET is_enabled = false WHERE model_key = 'wan3.0-video'"
                )
            )

    async def queue(self, world: TakeWorld | None = None, *shots: UUID) -> list[StudioShotTake]:
        """Queue takes through the real request path (``shots`` empty: every missing shot)."""
        from src.api.schemas.studio_takes import TakeCreate

        world = world or self.world
        scope = "shots" if shots else "missing"
        async with world.sessions()() as session:
            service = world.service(session)
            quote = await service.quote(
                world.storyboard_id,
                scope=scope,
                shot_ids=shots,
                resolution=VideoResolution.RES_720P,
                user_id=world.user_id,
                product_id=PRODUCT,
            )
            write = await service.render(
                world.storyboard_id,
                TakeCreate(scope=scope, shot_ids=shots, expected_tokens=quote.total_tokens),  # type: ignore[arg-type]
                idempotency_key=f"rig-{uuid4().hex}",
                user_id=world.user_id,
                product_id=PRODUCT,
            )
            await session.commit()
        return list(write.rows)

    async def rows(self, world: TakeWorld | None = None) -> dict[UUID, StudioShotTake]:
        world = world or self.world
        async with world.sessions()() as session:
            rows = await session.execute(
                select(StudioShotTake)
                .where(StudioShotTake.user_id == world.user_id)
                .execution_options(populate_existing=True)
            )
            return {row.id: row for row in rows.scalars().all()}
