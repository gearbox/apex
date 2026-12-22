"""C5, C6: asking for an analysis over HTTP, with real guards, DI, handlers and PostgreSQL."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from litestar.di import Provide
from litestar.testing import AsyncTestClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - Litestar reads the hint at runtime

from src.api.routes.studio_audio_analysis import (
    StudioAudioAnalysesController,
    StudioAudioAnalysisJobController,
)
from src.api.services.audio_analysis.request import (
    AudioAnalysisRequestService,  # noqa: TC001 - Litestar reads the hint at runtime
)
from src.core.audio_analysis import AudioAnalysis, AudioBeat
from src.core.enums import AudioAnalysisSource
from src.core.uid import new_id
from src.db.models.billing import TokenAccount, TokenTransaction
from src.db.models.library import AudioAnalysisJob
from src.db.repositories.library_audio_analysis import LibraryAudioAnalysisRepository
from src.studio.services.track_audio import AudioSource
from tests.audio_analysis_support import PRODUCT, AnalysisWorld
from tests.library_holds_support import bearer, build_app
from tests.track_audio_support import Racer, attach_body, audio_service, committed_track

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from litestar import Litestar

    from src.db.models.user import User

_JOB_KEYS = {
    "id",
    "audio_version_id",
    "kind",
    "status",
    "error_code",
    "analyzer",
    "analysis_id",
    "created_at",
    "started_at",
    "finished_at",
}


@pytest.fixture
def flags(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The feature switches the guards read; a test flips them."""
    settings = SimpleNamespace(studio_enabled=True, audio_analysis_active=True)
    monkeypatch.setattr("src.api.security.studio.get_settings", lambda: settings)
    return settings


@pytest.fixture
def limits() -> dict[str, int]:
    """The limits the request service is built with; a test changes them."""
    return {"max_seconds": 900, "active": 3, "hourly": 20}


@pytest_asyncio.fixture
async def client(
    analysis_world: AnalysisWorld, flags: SimpleNamespace, limits: dict[str, int]
) -> AsyncGenerator[AsyncTestClient[Litestar]]:
    assert flags.audio_analysis_active

    def provide_service(session: AsyncSession) -> AudioAnalysisRequestService:
        return analysis_world.requests(session, **limits)

    app = build_app(
        analysis_world.factory,
        [StudioAudioAnalysisJobController, StudioAudioAnalysesController],
        extra_dependencies={
            "audio_analysis_request_service": Provide(provide_service, sync_to_thread=False)
        },
    )
    async with AsyncTestClient(app=app) as test_client:
        yield test_client


async def _post(client: AsyncTestClient[Litestar], user: User, audio_id: UUID | str) -> Any:
    return await client.post(
        f"/v1/studio/audio/{audio_id}/analysis/jobs", headers=bearer(user.id, product=PRODUCT)
    )


async def _jobs(world: AnalysisWorld, user: User) -> list[AudioAnalysisJob]:
    async with world.factory() as session:
        result = await session.execute(
            select(AudioAnalysisJob).where(AudioAnalysisJob.user_id == user.id)
        )
        return list(result.scalars().all())


class TestRequest:
    async def test_reanalysis_is_listed_first_by_its_current_content_time(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        world = analysis_world
        song = await world.song()

        def analysis(bpm: float) -> AudioAnalysis:
            return AudioAnalysis(
                bpm=bpm,
                time_signature=4,
                key=None,
                beats=(AudioBeat(t_ms=500, bar=1), AudioBeat(t_ms=1000, bar=2)),
                sections=(),
                dropped_beats=0,
                dropped_sections=0,
                partial=False,
            )

        async def store(source: AudioAnalysisSource, bpm: float) -> UUID:
            async with world.factory() as session:
                row, _ = await LibraryAudioAnalysisRepository(session).upsert(
                    song.asset,
                    source,
                    analysis(bpm),
                    analyzer="test/v1+key/test" if source is AudioAnalysisSource.APEX else None,
                )
                await session.commit()
                return row.id

        apex_id = await store(AudioAnalysisSource.APEX, 120.0)
        await world.sql(
            "UPDATE library_audio_analyses SET created_at = now() - interval '30 days' "
            "WHERE id = :id",
            id=apex_id,
        )
        await store(AudioAnalysisSource.SUNO, 90.0)
        await store(AudioAnalysisSource.APEX, 121.0)

        response = await client.get(
            f"/v1/studio/audio/{song.audio_id}/analyses",
            headers=bearer(song.user.id, product=PRODUCT),
        )

        assert response.status_code == 200, response.text
        rows = response.json()["analyses"]
        assert [row["source"] for row in rows] == ["apex", "suno"]
        assert rows[0]["created_at"] > rows[1]["created_at"]

    async def test_a_request_queues_a_job_and_publishes_it_after_the_commit(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        world = analysis_world
        song = await world.song()
        seen: list[str] = []

        async def on_publish(_user: UUID, _kind: Any, payload: Any) -> None:
            row = await world.job(payload.job_id)
            seen.append("committed" if row is not None else "not yet visible")

        world.bus.on_publish = on_publish

        response = await _post(client, song.user, song.audio_id)

        assert response.status_code == 202, response.text
        body = response.json()
        assert set(body) == _JOB_KEYS
        assert body["status"] == "queued"
        assert body["kind"] == "musical"
        assert body["audio_version_id"] == str(song.audio_id)
        assert body["error_code"] is None
        assert body["analysis_id"] is None
        assert body["analyzer"] is None
        assert body["started_at"] is None
        assert body["finished_at"] is None
        assert response.headers["cache-control"] == "no-store"
        (job,) = await _jobs(world, song.user)
        assert str(job.id) == body["id"]
        assert job.duration_ms == 6000
        assert job.upload_id == song.upload.id
        assert job.output_id is None
        assert [p.status for p in world.events_of(job.id)] == ["queued"]
        assert seen == ["committed"]

    async def test_a_repeat_while_active_answers_with_the_same_job(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        song = await analysis_world.song()

        first = await _post(client, song.user, song.audio_id)
        again = await _post(client, song.user, song.audio_id)

        assert (first.status_code, again.status_code) == (202, 200)
        assert again.json()["id"] == first.json()["id"]
        assert len(await _jobs(analysis_world, song.user)) == 1
        assert len(analysis_world.bus.events) == 1

    async def test_a_new_job_is_allowed_once_the_last_one_finished(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        song = await analysis_world.song()
        first = await _post(client, song.user, song.audio_id)
        await analysis_world.runner().run_once()

        again = await _post(client, song.user, song.audio_id)

        assert again.status_code == 202
        assert again.json()["id"] != first.json()["id"]

    async def test_a_suno_song_is_accepted(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        world = analysis_world
        user = await world.world.user(product_id=PRODUCT)
        asset = await world.world.audio(user, duration_ms=6000)
        track_id = await committed_track(world.world, user)
        async with world.factory() as session, session.begin():
            audio = await audio_service(session).create(
                track_id,
                user.id,
                PRODUCT,
                attach_body(asset),
                source=AudioSource.suno("clip-example"),
            )

        response = await _post(client, user, audio.id)

        assert response.status_code == 202, response.text
        assert response.json()["audio_version_id"] == str(audio.id)

    async def test_another_users_version_is_not_found(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        song = await analysis_world.song()
        stranger = await analysis_world.world.user(product_id=PRODUCT)

        response = await _post(client, stranger, song.audio_id)
        unknown = await _post(client, stranger, uuid4())

        assert (response.status_code, response.json()["error"]) == (
            404,
            "audio_version_not_found",
        )
        assert unknown.status_code == 404
        assert await _jobs(analysis_world, stranger) == []

    async def test_a_disabled_feature_is_a_404_before_authentication(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        flags: SimpleNamespace,
    ) -> None:
        song = await analysis_world.song()
        flags.audio_analysis_active = False

        anonymous = await client.post(f"/v1/studio/audio/{song.audio_id}/analysis/jobs")
        signed_in = await _post(client, song.user, song.audio_id)
        read = await client.get(
            f"/v1/studio/audio-analysis-jobs/{uuid4()}",
            headers=bearer(song.user.id, product=PRODUCT),
        )
        # Choosing and reading analyses needs only the studio.
        analyses = await client.get(
            f"/v1/studio/audio/{song.audio_id}/analyses",
            headers=bearer(song.user.id, product=PRODUCT),
        )

        assert (anonymous.status_code, signed_in.status_code, read.status_code) == (404, 404, 404)
        assert analyses.status_code == 200
        assert await _jobs(analysis_world, song.user) == []

    async def test_a_disabled_studio_is_a_404_too(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        flags: SimpleNamespace,
    ) -> None:
        song = await analysis_world.song()
        flags.studio_enabled = False

        response = await client.post(f"/v1/studio/audio/{song.audio_id}/analysis/jobs")

        assert response.status_code == 404

    async def test_an_unauthenticated_request_is_a_401(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        song = await analysis_world.song()

        response = await client.post(f"/v1/studio/audio/{song.audio_id}/analysis/jobs")

        assert response.status_code == 401

    async def test_audio_longer_than_the_limit_is_refused(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        limits: dict[str, int],
    ) -> None:
        song = await analysis_world.song(duration_ms=6000)
        limits["max_seconds"] = 5

        response = await _post(client, song.user, song.audio_id)

        assert response.status_code == 422
        assert response.json()["error"] == "audio_too_long_for_analysis"
        assert response.json()["detail"] == {"max_seconds": 5}
        assert await _jobs(analysis_world, song.user) == []

    async def test_audio_of_exactly_the_limit_is_accepted(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        limits: dict[str, int],
    ) -> None:
        song = await analysis_world.song(duration_ms=6000)
        limits["max_seconds"] = 6

        assert (await _post(client, song.user, song.audio_id)).status_code == 202

    async def test_too_many_active_jobs_are_refused(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        limits: dict[str, int],
    ) -> None:
        world = analysis_world
        limits["active"] = 2
        first = await world.song()
        second = await world.song(first.user)
        third = await world.song(first.user)

        assert (await _post(client, first.user, first.audio_id)).status_code == 202
        assert (await _post(client, second.user, second.audio_id)).status_code == 202
        refused = await _post(client, third.user, third.audio_id)

        assert refused.status_code == 429
        assert refused.json()["error"] == "audio_analysis_rate_limited"
        assert refused.json()["detail"] == {"reason": "active", "limit": 2}
        assert len(await _jobs(world, first.user)) == 2

    async def test_a_finished_job_no_longer_counts_as_active(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        limits: dict[str, int],
    ) -> None:
        world = analysis_world
        limits["active"] = 1
        first = await world.song()
        second = await world.song(first.user)

        assert (await _post(client, first.user, first.audio_id)).status_code == 202
        await world.runner().run_once()

        assert (await _post(client, second.user, second.audio_id)).status_code == 202

    async def test_too_many_jobs_in_an_hour_are_refused(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        limits: dict[str, int],
    ) -> None:
        world = analysis_world
        limits["hourly"] = 2
        first = await world.song()
        second = await world.song(first.user)
        third = await world.song(first.user)
        for song in (first, second):
            assert (await _post(client, song.user, song.audio_id)).status_code == 202
            await world.runner().run_once()

        refused = await _post(client, third.user, third.audio_id)

        assert refused.status_code == 429
        assert refused.json()["detail"] == {"reason": "hourly", "limit": 2}
        # An hour later the allowance is back.
        await world.sql(
            "UPDATE audio_analysis_jobs SET created_at = now() - interval '61 minutes' "
            "WHERE user_id = :user",
            user=first.user.id,
        )
        assert (await _post(client, third.user, third.audio_id)).status_code == 202

    async def test_the_limits_are_per_user(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        limits: dict[str, int],
    ) -> None:
        limits["active"] = 1
        mine = await analysis_world.song()
        theirs = await analysis_world.song()

        assert (await _post(client, mine.user, mine.audio_id)).status_code == 202
        assert (await _post(client, theirs.user, theirs.audio_id)).status_code == 202

    async def test_nothing_is_charged(
        self, analysis_world: AnalysisWorld, client: AsyncTestClient[Litestar]
    ) -> None:
        world = analysis_world
        song = await world.song()
        account_id = new_id()
        async with world.factory() as session, session.begin():
            session.add(
                TokenAccount(
                    id=account_id, user_id=song.user.id, account_type="personal", product_id=PRODUCT
                )
            )
            await session.flush()
            session.add(
                TokenTransaction(
                    id=new_id(),
                    account_id=account_id,
                    transaction_type="credit",
                    amount=10,
                    balance_after=10,
                    product_id=PRODUCT,
                )
            )

        async def ledger() -> tuple[int, int]:
            async with world.factory() as session:
                rows, total = (
                    await session.execute(
                        select(
                            func.count(), func.coalesce(func.sum(TokenTransaction.amount), 0)
                        ).where(TokenTransaction.account_id == account_id)
                    )
                ).one()
                return rows, total

        try:
            before = await ledger()
            assert (await _post(client, song.user, song.audio_id)).status_code == 202
            await world.runner().run_once()
            after = await ledger()
            async with world.factory() as session:
                balance = (
                    await session.execute(
                        select(TokenTransaction.balance_after)
                        .where(TokenTransaction.account_id == account_id)
                        .order_by(TokenTransaction.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one()

            assert before == after == (1, 10)
            assert balance == 10
        finally:
            # The ledger is trigger-immutable: clear it under ``replica``, which also switches off
            # the foreign-key triggers, so the user's cascade runs in a later transaction.
            async with world.factory() as session, session.begin():
                await session.execute(text("SET LOCAL session_replication_role = 'replica'"))
                await session.execute(
                    delete(TokenTransaction).where(TokenTransaction.account_id == account_id)
                )
                await session.execute(delete(TokenAccount).where(TokenAccount.id == account_id))


class TestRaces:
    async def test_two_requests_for_one_audio_version_make_one_job(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()

        first, second = await asyncio.gather(world.request(song), world.request(song))

        assert sorted([first.created, second.created]) == [False, True]
        assert first.row.id == second.row.id
        assert len(await _jobs(world, song.user)) == 1

    @pytest.mark.parametrize(
        "request_limits",
        [
            {"active": 3, "hourly": 20},
            {"active": 1, "hourly": 20},
            {"active": 3, "hourly": 1},
        ],
    )
    async def test_two_audio_versions_share_the_active_job_before_quota_limits(
        self, analysis_world: AnalysisWorld, request_limits: dict[str, int]
    ) -> None:
        world = analysis_world
        song = await world.song()
        other_audio = await world.another_audio_of(song)
        holding = asyncio.Event()
        release = asyncio.Event()

        async def first_work(session: AsyncSession) -> Any:
            result = await world.requests(session, **request_limits).request(
                song.audio_id, song.user.id, song.user.product_id
            )
            holding.set()  # the job is inserted and the owner's quota lock is held
            await release.wait()
            return result

        async def second_work(session: AsyncSession) -> Any:
            return await world.requests(session, **request_limits).request(
                other_audio, song.user.id, song.user.product_id
            )

        first = Racer(world.world, first_work)
        second = Racer(world.world, second_work)
        try:
            await first.start()
            await asyncio.wait_for(holding.wait(), 10)
            await second.start()
            # The second request waits for the owner's quota lock, behind the first.
            await second.blocked(world.engine)
            release.set()
        finally:
            release.set()
            won = await first.outcome()
            shared = await second.outcome()

        assert not isinstance(won, BaseException), won
        assert not isinstance(shared, BaseException), shared
        assert won.created is True
        assert shared.created is False
        assert shared.row.id == won.row.id
        assert len(await _jobs(world, song.user)) == 1
        assert shared.row.audio_version_id == song.audio_id

    async def test_another_version_of_the_same_file_returns_its_job_over_http(
        self,
        analysis_world: AnalysisWorld,
        client: AsyncTestClient[Litestar],
        limits: dict[str, int],
    ) -> None:
        world = analysis_world
        song = await world.song()
        other_audio = await world.another_audio_of(song)
        limits["active"] = 1

        first = await _post(client, song.user, song.audio_id)
        repeat = await _post(client, song.user, other_audio)

        assert (first.status_code, repeat.status_code) == (202, 200)
        assert repeat.json()["id"] == first.json()["id"]

    async def test_a_second_active_job_for_one_file_is_refused_by_the_database(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        first = await world.request(song)
        assert first.created

        async with world.factory() as session:
            from sqlalchemy.exc import IntegrityError

            from src.core.enums import AudioAnalysisJobKind
            from src.db.integrity import violated_constraint
            from src.db.repositories.audio_analysis_jobs import (
                ACTIVE_JOB_INDEXES,
                AudioAnalysisJobRepository,
            )

            with pytest.raises(IntegrityError) as caught:
                async with session.begin_nested():
                    await AudioAnalysisJobRepository(session).insert(
                        user_id=song.user.id,
                        product_id=PRODUCT,
                        audio_version_id=song.audio_id,
                        asset=song.asset,
                        kind=AudioAnalysisJobKind.MUSICAL,
                        duration_ms=6000,
                    )
            assert violated_constraint(caught.value, ACTIVE_JOB_INDEXES) == (
                "uq_audio_analysis_jobs_active_upload"
            )
