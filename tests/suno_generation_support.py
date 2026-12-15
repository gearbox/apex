"""A world for the Suno generation tests (S2b): connected users, studio tracks with plans and
lyrics, the real services and controllers over a fake Suno, and a recorder of the events.

Real: the services, the studio, the account service and the database. Faked: Suno's API and OAuth
server, R2, and the event bus (which records what would be published).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from litestar import Litestar
from litestar.di import Provide
from litestar.exceptions import HTTPException
from litestar.testing import AsyncTestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - Litestar resolves it

from src.api.app import (
    external_provider_error_handler,
    global_exception_handler,
    http_exception_handler,
    studio_error_handler,
)
from src.api.dependencies.common import get_product_config, get_product_id
from src.api.middleware.product import ProductMiddleware
from src.api.routes.studio_suno_generations import StudioSunoGenerationController
from src.api.schemas.studio import (
    ArtistCreate,
    LyricsVersionCreate,
    PlanVersionCreate,
    ProjectProfilePut,
)
from src.api.schemas.studio_suno import SunoGenerationCreate
from src.api.security.jwt import JWTConfig, JWTService
from src.api.services.suno_generation.processor import SunoGenerationProcessor
from src.api.services.suno_generation.queries import SunoGenerationQueries
from src.api.services.suno_generation.submit import SunoGenerationService
from src.api.services.token_revocation import TokenRevocationService
from src.core.enums import (
    StudioDocumentOrigin,
    StudioIncompatibleLyricsPolicy,
    StudioReleaseKind,
    StudioSectionKind,
    SunoGenerationStatus,
    SunoSongStatus,
    SunoVoiceSource,
)
from src.core.external_providers import ExternalProviderError
from src.core.uid import new_id
from src.db.models.library import LibraryProject
from src.db.models.studio import StudioSunoGeneration, StudioSunoSong, StudioUsage
from src.db.repositories.studio_suno import StudioSunoRepository
from src.studio.documents import (
    LyricLine,
    LyricsDocument,
    LyricsSection,
    PlanDocument,
    PlanSection,
    StyleSpec,
)
from src.studio.errors import StudioError
from src.studio.services.artist import ArtistService
from src.studio.services.export import ExportService
from src.studio.services.project import StudioProjectService
from src.studio.services.suno_generation_events import SunoGenerationEvents
from src.studio.services.track import TrackService
from src.studio.services.version import DocumentVersionService
from tests.legal_support import make_legal_registry
from tests.library_holds_support import SECRET, bearer, make_holds
from tests.suno_support import (
    GRANTED_SCOPES,
    FakeSunoClient,
    FakeSunoOAuth,
    link,
    make_accounts,
)
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
    from datetime import datetime

    from httpx import Response
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld

PRODUCT = "synthara"
HOST = "https://staging.synthara.app"
SPEND_SCOPES = f"{GRANTED_SCOPES} credits:spend"

# Sentinels in the text a generation sends: none of it may reach a log, an event or a response.
LYRIC_SENTINEL = "Lanternfish DO-NOT-LEAK"
STYLE_SENTINEL = "glasswave-DO-NOT-LEAK"
AVOID_SENTINEL = "trombone-DO-NOT-LEAK"
TITLE_SENTINEL = "Harbour DO-NOT-LEAK"
SENTINELS = (LYRIC_SENTINEL, STYLE_SENTINEL, AVOID_SENTINEL)


def make_plan_document(
    *, title: str = TITLE_SENTINEL, instrumental: bool = False, **overrides: Any
) -> tuple[PlanDocument, UUID, UUID]:
    """A two-section plan; returns it with its verse and chorus ids."""
    verse, chorus = new_id(), new_id()
    values: dict[str, Any] = {
        "title": title,
        "tempo_bpm": 92,
        "instrumental": instrumental,
        "global_style": StyleSpec(tags=(STYLE_SENTINEL, "slow folk"), avoid=(AVOID_SENTINEL,)),
        "sections": (
            PlanSection(id=verse, kind=StudioSectionKind.VERSE),
            PlanSection(id=chorus, kind=StudioSectionKind.CHORUS),
        ),
    }
    values.update(overrides)
    return PlanDocument(**values), verse, chorus


def make_lyrics_document(
    verse: UUID, chorus: UUID, *, lines: Sequence[str] | None = None
) -> LyricsDocument:
    verse_lines = list(lines) if lines is not None else [LYRIC_SENTINEL, "I count the boats"]
    return LyricsDocument(
        language="en",
        sections=(
            LyricsSection(section_id=verse, lines=tuple(LyricLine(text=t) for t in verse_lines)),
            LyricsSection(section_id=chorus, lines=(LyricLine(text="Carry me home"),)),
        ),
    )


@dataclass
class RecordingBus:
    """What would have been published. ``on_publish`` runs at each publish, to prove that what it
    announces is already committed."""

    published: list[dict[str, Any]] = field(default_factory=list)
    on_publish: Callable[[Any], Awaitable[None]] | None = None

    async def publish(self, *, user_id: UUID, event_type: Any, payload: Any) -> None:
        self.published.append({"user_id": user_id, "type": event_type.value, "payload": payload})
        if self.on_publish is not None:
            await self.on_publish(payload)


@dataclass(frozen=True, slots=True)
class TrackSetup:
    track_id: UUID
    project_id: UUID
    artist_id: UUID | None
    plan_id: UUID | None = None
    lyrics_id: UUID | None = None
    verse: UUID | None = None
    chorus: UUID | None = None


class GenerationWorld:
    def __init__(self, hold_world: HoldWorld, **settings: Any) -> None:
        self.hold_world = hold_world
        self.sessions: async_sessionmaker[AsyncSession] = hold_world.factory
        self.suno = FakeSunoClient()
        self.oauth = FakeSunoOAuth()
        self.accounts = make_accounts(hold_world.factory, self.oauth)
        self.settings = hermetic_settings(**settings)
        self.bus = RecordingBus()
        self.events = SunoGenerationEvents(self.bus)  # type: ignore[arg-type]

    # -- users and tracks -----------------------------------------------------------------

    async def user(self, *, spend: bool = True, linked: bool = True) -> User:
        user = await self.hold_world.user(product_id=PRODUCT)
        if linked:
            await link(self.accounts, user.id, scope=SPEND_SCOPES if spend else GRANTED_SCOPES)
        return user

    async def track(
        self,
        user: User,
        *,
        artist: bool = True,
        voice: str | None = None,
        artist_tags: Sequence[str] = (),
        artist_avoid: Sequence[str] = (),
    ) -> TrackSetup:
        """A committed project with one track and, unless ``artist`` is off, an artist."""
        async with self.sessions() as session:
            artist_id = None
            if artist:
                artist_id = (
                    await ArtistService(session).create(
                        user.id,
                        PRODUCT,
                        ArtistCreate(
                            name=f"A {uuid4().hex[:8]}",
                            default_language="en",
                            style_tags=list(artist_tags),
                            global_avoid=list(artist_avoid),
                            suno_voice_id=voice,
                        ),
                    )
                ).id
            project = LibraryProject(
                id=uuid4(), product_id=PRODUCT, user_id=user.id, name=f"P {uuid4().hex[:8]}"
            )
            session.add(project)
            await session.flush()
            await StudioProjectService(session, make_holds(session)).upsert_profile(
                project.id,
                user.id,
                PRODUCT,
                ProjectProfilePut(release_kind=StudioReleaseKind.ALBUM, artist_id=artist_id),
            )
            track = await TrackService(session, make_holds(session)).create(
                project.id, user.id, PRODUCT, "Harbour"
            )
            await session.commit()
        return TrackSetup(track_id=track.id, project_id=project.id, artist_id=artist_id)

    async def plan(
        self, user: User, track_id: UUID, plan: PlanDocument, *, make_current: bool = True
    ) -> UUID:
        async with self.sessions() as session:
            saved, _ = await DocumentVersionService(session).create(
                track_id,
                PlanVersionCreate(
                    content=plan,
                    make_current=True,
                    incompatible_lyrics=StudioIncompatibleLyricsPolicy.DETACH,
                )
                if make_current
                else PlanVersionCreate(content=plan, make_current=False),
                user.id,
                PRODUCT,
                origin=StudioDocumentOrigin.USER,
            )
            await session.commit()
        return saved.version.id

    async def lyrics(
        self,
        user: User,
        track_id: UUID,
        lyrics: LyricsDocument,
        plan_id: UUID,
        *,
        make_current: bool = True,
    ) -> UUID:
        async with self.sessions() as session:
            saved, _ = await DocumentVersionService(session).create(
                track_id,
                LyricsVersionCreate(
                    content=lyrics, based_on_plan_version_id=plan_id, make_current=make_current
                ),
                user.id,
                PRODUCT,
                origin=StudioDocumentOrigin.USER,
            )
            await session.commit()
        return saved.version.id

    async def song_track(self, user: User, **track: Any) -> TrackSetup:
        """A track whose current pair is the default plan and lyrics."""
        setup = await self.track(user, **track)
        plan, verse, chorus = make_plan_document()
        plan_id = await self.plan(user, setup.track_id, plan)
        lyrics_id = await self.lyrics(
            user, setup.track_id, make_lyrics_document(verse, chorus), plan_id
        )
        return TrackSetup(
            track_id=setup.track_id,
            project_id=setup.project_id,
            artist_id=setup.artist_id,
            plan_id=plan_id,
            lyrics_id=lyrics_id,
            verse=verse,
            chorus=chorus,
        )

    # -- the worker -----------------------------------------------------------------------

    def processor(self) -> SunoGenerationProcessor:
        return SunoGenerationProcessor(
            sessions=self.sessions,
            accounts=self.accounts,
            suno=self.suno,
            creator=self.suno,
            events=self.events,
            settings=self.settings,
        )

    async def make_due(self, generation_id: UUID) -> None:
        """Due now, and not leased: as if the wait had passed."""
        await self.set_generation(
            generation_id,
            next_attempt_at=text("now() - interval '1 second'"),
            lease_expires_at=None,
        )

    async def expire_lease(self, generation_id: UUID) -> None:
        await self.set_generation(
            generation_id, lease_expires_at=text("now() - interval '1 second'")
        )

    async def database_now(self) -> datetime:
        async with self.sessions() as session:
            return (await session.execute(select(func.now()))).scalar_one()

    # -- services and HTTP ----------------------------------------------------------------

    def generation_service(self, session: AsyncSession) -> SunoGenerationService:
        return SunoGenerationService(
            session,
            accounts=self.accounts,
            export=ExportService(session),
            queries=SunoGenerationQueries(session),
            settings=self.settings,
            events=self.events,
        )

    async def submit_directly(
        self,
        user: User,
        track_id: UUID,
        request: SunoGenerationCreate | None = None,
        *,
        key: str | None = None,
    ) -> UUID:
        """Submit and commit through the service (no HTTP); the generation id."""
        async with self.sessions() as session:
            write = await self.generation_service(session).submit(
                track_id,
                request or SunoGenerationCreate(),
                idempotency_key=key or uuid4().hex,
                user_id=user.id,
                product_id=PRODUCT,
            )
            await session.commit()
        return write.out.id

    def dependencies(self) -> dict[str, Provide]:
        async def provide_session() -> AsyncGenerator[AsyncSession]:
            # Mirrors ``get_db_session``: commits on success, rolls back on an exception.
            async with self.sessions() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

        def provide_generation_service(session: AsyncSession) -> SunoGenerationService:
            return self.generation_service(session)

        def provide_queries(session: AsyncSession) -> SunoGenerationQueries:
            return SunoGenerationQueries(session)

        return {
            "session": Provide(provide_session),
            "suno_generation_service": Provide(provide_generation_service, sync_to_thread=False),
            "suno_generation_queries": Provide(provide_queries, sync_to_thread=False),
            "product_config": Provide(get_product_config, sync_to_thread=False),
            "product_id": Provide(get_product_id, sync_to_thread=False),
        }

    def app(self) -> Litestar:
        return make_app([StudioSunoGenerationController], self.dependencies())

    @asynccontextmanager
    async def client(self) -> AsyncIterator[AsyncTestClient[Litestar]]:
        async with AsyncTestClient(app=self.app(), base_url=HOST) as client:
            yield client

    async def submit(
        self,
        client: AsyncTestClient[Litestar],
        user: User,
        track_id: UUID,
        *,
        key: str | None = None,
        **body: Any,
    ) -> Response:
        return await client.post(
            f"/v1/studio/tracks/{track_id}/suno-generations",
            json=body,
            headers={**auth(user), "Idempotency-Key": key or uuid4().hex},
        )

    # -- the database ---------------------------------------------------------------------

    async def generations(self, user: User) -> list[StudioSunoGeneration]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(StudioSunoGeneration)
                .where(StudioSunoGeneration.user_id == user.id)
                .order_by(StudioSunoGeneration.created_at, StudioSunoGeneration.id)
            )
            return list(rows.scalars())

    async def generation(self, generation_id: UUID) -> StudioSunoGeneration:
        async with self.sessions() as session:
            return await session.get_one(StudioSunoGeneration, generation_id)

    async def songs(self, generation_id: UUID) -> list[StudioSunoSong]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(StudioSunoSong)
                .where(StudioSunoSong.generation_id == generation_id)
                .order_by(StudioSunoSong.position)
            )
            return list(rows.scalars())

    async def ledger(self, user: User) -> list[str]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(StudioUsage.kind).where(StudioUsage.user_id == user.id)
            )
            return list(rows.scalars())

    async def set_generation(self, generation_id: UUID, **values: Any) -> None:
        async with self.sessions() as session, session.begin():
            await session.execute(
                update(StudioSunoGeneration)
                .where(StudioSunoGeneration.id == generation_id)
                .values(**values)
            )

    async def seed_generation(
        self,
        user: User,
        setup: TrackSetup,
        *,
        status: SunoGenerationStatus = SunoGenerationStatus.SUCCEEDED,
        songs: Sequence[SunoSongStatus] = (SunoSongStatus.COMPLETE, SunoSongStatus.COMPLETE),
        payload: dict[str, Any] | None = None,
    ) -> tuple[UUID, list[UUID]]:
        """A generation in a given state, written directly: ``(generation id, song ids)``."""
        assert setup.plan_id is not None
        async with self.sessions() as session, session.begin():
            repo = StudioSunoRepository(session)
            row = await repo.insert_generation(
                generation_id=new_id(),
                user_id=user.id,
                product_id=PRODUCT,
                track_id=setup.track_id,
                idempotency_key=uuid4().hex,
                request_hash="0" * 64,
                plan_version_id=setup.plan_id,
                lyrics_version_id=setup.lyrics_id,
                payload=payload or {"instrumental": False, "lyrics": "la"},
                voice_source=SunoVoiceSource.NONE,
            )
            if status is not SunoGenerationStatus.QUEUED:
                submitted = await repo.mark_submitted(
                    row.id, revision=row.revision, next_in_seconds=0
                )
                assert submitted is not None
                if status is SunoGenerationStatus.SUCCEEDED:
                    assert await repo.succeed(row.id, revision=submitted.revision) is not None
                elif status is SunoGenerationStatus.FAILED:
                    assert (
                        await repo.fail(
                            row.id,
                            status=SunoGenerationStatus.SUBMITTED,
                            revision=submitted.revision,
                            error_code="suno_generation_timeout",
                        )
                        is not None
                    )
            song_ids = []
            for position, song_status in enumerate(songs):
                song = await repo.insert_song(
                    generation=row,
                    external_ref=str(uuid4()),
                    position=position,
                    status=song_status,
                )
                song_ids.append(song.id)
        return row.id, song_ids


def auth(user: User) -> dict[str, str]:
    return bearer(user.id, product=PRODUCT)


def make_app(controllers: list[Any], dependencies: dict[str, Provide]) -> Litestar:
    """The controllers behind the product middleware and the app's own error handlers."""
    app = Litestar(
        route_handlers=controllers,
        middleware=[ProductMiddleware],
        dependencies=dependencies,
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


def switched_on() -> SimpleNamespace:
    """The studio guards' settings with every switch on."""
    return SimpleNamespace(studio_enabled=True, suno_link_active=True, suno_generation_active=True)
