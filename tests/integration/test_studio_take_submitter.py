"""The submitter: queued takes become jobs through the ordinary generation path (S4b-5, S4b-6)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator  # noqa: TC003 - the fixture's return hint
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update

from src.api.services.studio_takes.submitter import MAX_ATTEMPTS, throttle_delay_seconds
from src.core.enums import GenerationType, JobStatus, VideoResolution
from src.core.library_ref import LibraryAssetSource
from src.db.models.billing import TokenTransaction
from src.db.models.storage import GenerationJob
from src.db.models.studio import StudioShotTake
from src.db.repositories.studio_takes import StudioTakeRepository
from src.studio.storyboard import ShotCast
from tests.cast_support import cast_service, create_body, ref_in
from tests.studio_takes_support import PRODUCT, SubmitterRig, TakeWorld, seed_request

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from tests.library_holds_support import HoldWorld

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def rig(take_world: TakeWorld) -> AsyncIterator[SubmitterRig]:
    rig = await SubmitterRig.create(take_world)
    try:
        yield rig
    finally:
        await rig.close()


async def _jobs(world: TakeWorld) -> list[GenerationJob]:
    async with world.sessions()() as session:
        rows = await session.execute(
            select(GenerationJob)
            .where(GenerationJob.user_id == world.user_id)
            .execution_options(populate_existing=True)
        )
        return list(rows.scalars().all())


async def _debits(world: TakeWorld) -> list[int]:
    async with world.sessions()() as session:
        rows = await session.execute(
            select(TokenTransaction.amount)
            .where(
                TokenTransaction.account_id == world.account_id,
                TokenTransaction.transaction_type == "debit",
            )
            .order_by(TokenTransaction.created_at)
        )
        return [abs(amount) for amount in rows.scalars().all()]


async def _due_now(world: TakeWorld) -> None:
    """Skip any backoff: every queued take is due, and no lease is held."""
    async with world.sessions()() as session:
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.user_id == world.user_id, StudioShotTake.status == "queued")
            .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1), lease_expires_at=None)
        )
        await session.commit()


# -- the happy path ------------------------------------------------------------------------------


async def test_a_queued_take_becomes_a_hidden_job_through_the_ordinary_path(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    member = await take_world.cast_member("Mira", references=3, appearance="Tall.")
    document = take_world.with_cast(take_world.shot_ids[0], ShotCast(cast_member_id=member.id))
    take_world.storyboard_id = await take_world.new_storyboard(document)
    take_world.document = document
    queued = await rig.queue(None, take_world.shot_ids[0], take_world.shot_ids[1])
    before = await take_world.balance()

    claimed = await rig.submitter.tick()

    assert claimed == 2
    rows = await rig.rows()
    assert {row.status for row in rows.values()} == {"submitted"}
    assert all(row.job_id is not None and row.lease_expires_at is None for row in rows.values())
    jobs = {job.id: job for job in await _jobs(take_world)}
    assert set(jobs) == {row.job_id for row in rows.values()}
    assert all(job.hidden_from_library for job in jobs.values())
    assert all(job.status == "queued" and job.provider == "alibaba" for job in jobs.values())
    # The ordinary path reserved the quote: one debit per take, equal to what each take quoted.
    assert sorted(await _debits(take_world)) == sorted(row.quoted_tokens for row in queued)
    assert await take_world.balance() == before - sum(row.quoted_tokens for row in queued)
    assert all(job.token_cost == rows_by_job(rows, job).quoted_tokens for job in jobs.values())

    # What the provider was asked for is what the take says (the two were sent concurrently).
    sent = dict(
        zip((r.generation_type for r in rig.provider.requests), rig.provider.sources, strict=True)
    )
    by_type = {r.generation_type: r for r in rig.provider.requests}
    first_request = by_type[GenerationType.R2V]
    assert first_request.model.value == "wan3.0-video"
    assert first_request.duration == 4
    assert first_request.resolution is VideoResolution.RES_720P
    assert first_request.aspect_ratio.value == "16:9"
    assert "Mira" in first_request.prompt
    stored_references = rows[queued[0].id].reference_ids
    assert len(sent[GenerationType.R2V]) == len(stored_references) == 3
    assert sent[GenerationType.T2V] == []

    published = [p for _, t, p in take_world.bus.events if t.value == "studio.take.updated"]
    assert {p.status for p in published if p.job_id is not None} == {"submitted"}


def rows_by_job(rows: dict[UUID, StudioShotTake], job: GenerationJob) -> StudioShotTake:
    return next(row for row in rows.values() if row.job_id == job.id)


async def test_references_are_sent_in_their_stored_order(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    member = await take_world.cast_member("Mira", references=4)
    document = take_world.with_cast(take_world.shot_ids[0], ShotCast(cast_member_id=member.id))
    take_world.storyboard_id = await take_world.new_storyboard(document)
    take_world.document = document
    (take,) = await rig.queue(None, take_world.shot_ids[0])

    await rig.submitter.tick()

    async with take_world.sessions()() as session:
        from src.db.repositories.studio_cast import StudioCastReferenceRepository

        by_id = await StudioCastReferenceRepository(session).list_by_ids(
            take.reference_ids, user_id=take_world.user_id, product_id=PRODUCT
        )
    expected = [by_id[ref].asset_id for ref in take.reference_ids]
    assert [asset for _, asset in rig.provider.sources[0]] == expected


@pytest.mark.parametrize("member_count", [1, 2])
async def test_shared_cast_assets_are_quoted_and_sent_once(
    take_world: TakeWorld, rig: SubmitterRig, member_count: int
) -> None:
    shared = await take_world.hold.upload(take_world.user)
    members = []
    async with take_world.sessions()() as session:
        for index in range(member_count):
            references = (
                [ref_in("Mira 1", shared), ref_in("Mira 2", shared)]
                if member_count == 1
                else [ref_in(f"Member {index}", shared)]
            )
            members.append(
                await cast_service(session).create(
                    take_world.user_id,
                    PRODUCT,
                    create_body(
                        "Mira" if member_count == 1 else f"Member {index}", references=references
                    ),
                )
            )
        await session.commit()
    document = take_world.with_cast(
        take_world.shot_ids[0],
        *(ShotCast(cast_member_id=member.id) for member in members),
    )
    take_world.storyboard_id = await take_world.new_storyboard(document)
    take_world.document = document

    async with take_world.sessions()() as session:
        quote = await take_world.service(session).quote(
            take_world.storyboard_id,
            scope="shots",
            shot_ids=(take_world.shot_ids[0],),
            resolution=VideoResolution.RES_720P,
            user_id=take_world.user_id,
            product_id=PRODUCT,
        )
    assert quote.takes[0].reference_count == 1

    (take,) = await rig.queue(None, take_world.shot_ids[0])
    assert len(take.reference_ids) == 1
    await rig.submitter.tick()

    row = (await rig.rows())[take.id]
    assert row.status == "submitted"
    assert rig.provider.sources == [[(LibraryAssetSource.UPLOAD.value, shared.id)]]


async def test_nothing_due_means_nothing_is_sent(rig: SubmitterRig) -> None:
    assert await rig.submitter.tick() == 0
    assert rig.provider.requests == []


# -- the per-user cap and FIFO -------------------------------------------------------------------


async def test_a_user_with_the_cap_in_flight_gets_nothing_claimed_while_another_does(
    take_world: TakeWorld, rig: SubmitterRig, hold_world: HoldWorld, db_engine: AsyncEngine
) -> None:
    other = await TakeWorld.create(hold_world, db_engine)
    try:
        for shot in take_world.shot_ids[:3]:
            await take_world.take(shot, job_status=JobStatus.RUNNING, with_output=False)
        await rig.queue(None, take_world.shot_ids[3])
        await rig.queue(other, other.shot_ids[0])

        await rig.submitter.tick()

        mine = await rig.rows()
        theirs = await rig.rows(other)
        assert [t.status for t in mine.values() if t.status == "queued"] == ["queued"]
        assert {t.status for t in theirs.values()} == {"submitted"}
        assert len(rig.provider.requests) == 1  # only the other user's take was sent

        # One of mine finishes: the queued one is next.
        async with take_world.sessions()() as session:
            await session.execute(
                update(GenerationJob)
                .where(GenerationJob.user_id == take_world.user_id)
                .values(status="completed")
            )
            await session.commit()
        await rig.submitter.tick()
        assert {t.status for t in (await rig.rows()).values()} == {"submitted"}
    finally:
        await other.cleanup()


async def test_the_cap_counts_takes_another_claim_holds_a_live_lease_on(
    take_world: TakeWorld,
) -> None:
    await _enqueue_rows(take_world, 3)
    async with take_world.sessions()() as session:
        repo = StudioTakeRepository(session)
        first = await repo.claim_due(limit=10, per_user_cap=2, lease_seconds=60)
        await session.commit()
    async with take_world.sessions()() as session:
        second = await StudioTakeRepository(session).claim_due(
            limit=10, per_user_cap=2, lease_seconds=60
        )
        await session.commit()
    assert len(first) == 2
    assert second == []  # two leased takes already fill the cap


async def _enqueue_rows(world: TakeWorld, count: int) -> list[StudioShotTake]:
    out = []
    async with world.sessions()() as session:
        repo = StudioTakeRepository(session)
        for _ in range(count):
            key = f"k-{uuid4().hex}"
            request_hash = "h" * 64
            request_id = await seed_request(
                session,
                user_id=world.user_id,
                product_id=PRODUCT,
                idempotency_key=key,
                request_hash=request_hash,
                storyboard_id=world.storyboard_id,
            )
            out.append(
                await repo.insert(
                    user_id=world.user_id,
                    product_id=PRODUCT,
                    audio_version_id=world.audio_id,
                    request_id=request_id,
                    shot_id=world.shot_ids[0],
                    storyboard_id=world.storyboard_id,
                    fingerprint=world.fingerprint(world.shot_ids[0]),
                    mode="t2v",
                    prompt="p",
                    prompt_source="template",
                    reference_ids=(),
                    duration_s=4,
                    resolution="720p",
                    aspect_ratio="16:9",
                    quoted_tokens=1,
                )
            )
        await session.commit()
    return out


async def test_takes_are_claimed_oldest_first(take_world: TakeWorld) -> None:
    rows = await _enqueue_rows(take_world, 5)
    async with take_world.sessions()() as session:
        claimed = await StudioTakeRepository(session).claim_due(
            limit=3, per_user_cap=10, lease_seconds=60
        )
        await session.commit()
    assert [c.id for c in claimed] == [row.id for row in rows[:3]]
    assert [c.attempts for c in claimed] == [1, 1, 1]


async def test_the_batch_size_bounds_a_tick(rig: SubmitterRig) -> None:
    rig.with_settings(studio_take_submit_batch=1)
    await rig.queue()
    assert await rig.submitter.tick() == 1
    assert len([t for t in (await rig.rows()).values() if t.status == "submitted"]) == 1


# -- throttling, the queue deadline and permanent refusals -----------------------------------------


async def test_a_throttled_send_stays_queued_with_a_backoff_and_charges_nothing(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    rig.provider.behaviour = "throttle"
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    before = await take_world.balance()

    await rig.submitter.tick()

    row = (await rig.rows())[take.id]
    assert (row.status, row.job_id, row.error_code, row.attempts) == ("queued", None, None, 1)
    assert row.lease_expires_at is None
    delay = (row.next_attempt_at - datetime.now(UTC)).total_seconds()
    assert 10 < delay <= throttle_delay_seconds(1)
    assert await _jobs(take_world) == []
    assert await take_world.balance() == before

    # Not due yet: another tick leaves it alone. Due again: a second throttle backs off further.
    assert await rig.submitter.tick() == 0
    await _due_now(take_world)
    await rig.submitter.tick()
    row = (await rig.rows())[take.id]
    assert row.attempts == 2
    assert (row.next_attempt_at - datetime.now(UTC)).total_seconds() > 20


@pytest.mark.parametrize(
    ("attempts", "seconds"), [(1, 15), (2, 30), (3, 60), (4, 120), (5, 240), (6, 300), (30, 300)]
)
async def test_the_throttle_backoff_doubles_up_to_five_minutes(attempts: int, seconds: int) -> None:
    assert throttle_delay_seconds(attempts) == seconds


async def test_a_throttled_take_is_retried_and_then_sent(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    rig.provider.behaviour = "throttle"
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    await rig.submitter.tick()
    rig.provider.behaviour = "ok"
    await _due_now(take_world)
    await rig.submitter.tick()
    assert (await rig.rows())[take.id].status == "submitted"
    assert len(await _debits(take_world)) == 1


async def test_a_take_queued_past_the_deadline_fails_without_being_sent(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    async with take_world.sessions()() as session:
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.id == take.id)
            .values(created_at=datetime.now(UTC) - timedelta(hours=2))
        )
        await session.commit()

    await rig.submitter.tick()

    row = (await rig.rows())[take.id]
    assert (row.status, row.error_code, row.job_id) == ("failed", "submit_timeout", None)
    assert rig.provider.requests == []
    assert await _debits(take_world) == []
    failed = [p for _, t, p in take_world.bus.events if t.value == "studio.take.updated"]
    assert any(p.status == "failed" and p.error_code == "submit_timeout" for p in failed)


async def test_a_provider_refusal_of_the_request_fails_that_take_and_charges_nothing(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    rig.provider.behaviour = "invalid"
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    before = await take_world.balance()
    await rig.submitter.tick()
    row = (await rig.rows())[take.id]
    assert (row.status, row.error_code, row.job_id) == ("failed", "invalid_request", None)
    assert await take_world.balance() == before
    assert await _jobs(take_world) == []


async def test_not_enough_tokens_at_submit_fails_that_take_only(
    take_world: TakeWorld, rig: SubmitterRig, hold_world: HoldWorld, db_engine: AsyncEngine
) -> None:
    poor = await TakeWorld.create(hold_world, db_engine, balance=1)
    try:
        poor_take = (await _enqueue_rows(poor, 1))[0]
        fine_take = (await rig.queue(None, take_world.shot_ids[0]))[0]

        await rig.submitter.tick()

        assert (await rig.rows(poor))[poor_take.id].error_code == "insufficient_tokens"
        assert (await rig.rows(poor))[poor_take.id].status == "failed"
        assert (await rig.rows())[fine_take.id].status == "submitted"
        assert await poor.balance() == 1
    finally:
        await poor.cleanup()


async def test_a_reference_deleted_since_the_take_was_queued_fails_it(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    member = await take_world.cast_member("Mira", references=3)
    document = take_world.with_cast(take_world.shot_ids[0], ShotCast(cast_member_id=member.id))
    take_world.storyboard_id = await take_world.new_storyboard(document)
    take_world.document = document
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    async with take_world.sessions()() as session:
        await cast_service(session).delete_reference(
            member.id, take.reference_ids[1], take_world.user_id, PRODUCT
        )
        await session.commit()

    await rig.submitter.tick()

    row = (await rig.rows())[take.id]
    assert (row.status, row.error_code, row.job_id) == ("failed", "reference_missing", None)
    assert rig.provider.requests == []  # never sent with fewer or different images
    assert await _debits(take_world) == []


async def test_a_model_the_deployment_does_not_serve_fails_every_take_at_once(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    async with take_world.sessions()() as session:
        await session.execute(
            text("UPDATE generation_models SET is_enabled = false WHERE model_key = 'wan3.0-video'")
        )
        await session.commit()
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    await rig.submitter.tick()
    row = (await rig.rows())[take.id]
    assert (row.status, row.error_code) == ("failed", "model_not_allowed")


# -- crashes ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("behaviour", ["crash_after_accept", "boom"])
async def test_a_failure_after_the_provider_accepted_charges_nothing_and_the_retry_succeeds(
    take_world: TakeWorld, rig: SubmitterRig, behaviour: str
) -> None:
    rig.provider.behaviour = behaviour
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    before = await take_world.balance()

    await rig.submitter.tick()

    row = (await rig.rows())[take.id]
    assert (row.status, row.job_id, row.attempts) == ("queued", None, 1)
    assert await _jobs(take_world) == []  # the job the provider wrote is not kept
    assert await _debits(take_world) == []
    assert await take_world.balance() == before

    rig.provider.behaviour = "ok"
    await _due_now(take_world)
    await rig.submitter.tick()
    assert (await rig.rows())[take.id].status == "submitted"
    assert len(await _debits(take_world)) == 1  # charged once, for the retry only
    assert await take_world.balance() == before - take.quoted_tokens


async def test_a_failure_after_generate_returned_unwinds_the_job_too(
    take_world: TakeWorld, rig: SubmitterRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session raises between the job and the link: the whole unit goes."""
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    original = StudioTakeRepository.mark_submitted
    calls = {"n": 0}

    async def failing(self: StudioTakeRepository, *args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("the link could not be written")
        return await original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(StudioTakeRepository, "mark_submitted", failing)
    before = await take_world.balance()

    await rig.submitter.tick()

    assert (await rig.rows())[take.id].status == "queued"
    assert await _jobs(take_world) == []
    assert await take_world.balance() == before
    assert len(rig.provider.requests) == 1  # it was sent upstream once ...

    await _due_now(take_world)
    await rig.submitter.tick()
    assert (await rig.rows())[take.id].status == "submitted"
    assert len(rig.provider.requests) == 2  # ... and its retry is the only one that is kept
    assert len(await _debits(take_world)) == 1


async def test_an_unexpected_failure_ends_the_take_after_the_fifth_claim(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    rig.provider.behaviour = "boom"
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    for expected in range(1, MAX_ATTEMPTS + 1):
        await _due_now(take_world)
        await rig.submitter.tick()
        assert (await rig.rows())[take.id].attempts == expected
    row = (await rig.rows())[take.id]
    assert (row.status, row.error_code) == ("failed", "internal_error")
    assert len(rig.provider.requests) == MAX_ATTEMPTS


async def test_a_take_whose_claimer_kept_dying_is_failed_at_the_next_claim(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    async with take_world.sessions()() as session:
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.id == take.id)
            .values(
                attempts=MAX_ATTEMPTS, lease_expires_at=datetime.now(UTC) - timedelta(seconds=5)
            )
        )
        await session.commit()

    await rig.submitter.tick()

    row = (await rig.rows())[take.id]
    assert (row.status, row.error_code, row.attempts) == ("failed", "internal_error", 6)
    assert rig.provider.requests == []


async def test_a_lease_that_ran_out_lets_the_take_be_claimed_again(take_world: TakeWorld) -> None:
    (take,) = await _enqueue_rows(take_world, 1)
    async with take_world.sessions()() as session:
        first = await StudioTakeRepository(session).claim_due(
            limit=1, per_user_cap=3, lease_seconds=60
        )
        await session.commit()
    assert first[0].was_leased is False
    async with take_world.sessions()() as session:
        assert (
            await StudioTakeRepository(session).claim_due(limit=1, per_user_cap=3, lease_seconds=60)
            == []
        )
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.id == take.id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()
    async with take_world.sessions()() as session:
        again = await StudioTakeRepository(session).claim_due(
            limit=1, per_user_cap=3, lease_seconds=60
        )
        await session.commit()
    assert [c.attempts for c in again] == [2]
    assert again[0].was_leased is True


# -- two submitters ---------------------------------------------------------------------------------


async def test_two_submitters_on_the_same_rows_send_each_take_once(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    from src.api.services.studio_takes.events import StudioTakeEvents
    from src.api.services.studio_takes.submitter import StudioTakeSubmitter

    rig.with_settings(studio_takes_in_flight_per_user=10)
    second = StudioTakeSubmitter(
        sessions=take_world.sessions(),
        generation=rig.generation,
        events=StudioTakeEvents(take_world.bus),  # type: ignore[arg-type]
        settings=take_world.settings,
    )
    await rig.queue()

    await asyncio.gather(rig.submitter.tick(), second.tick())
    await asyncio.gather(rig.submitter.tick(), second.tick())

    rows = await rig.rows()
    assert {row.status for row in rows.values()} == {"submitted"}
    assert len({row.job_id for row in rows.values()}) == 4
    assert len(rig.provider.requests) == 4
    assert len(await _debits(take_world)) == 4


async def test_a_worker_that_lost_its_claim_writes_nothing(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    async with take_world.sessions()() as session:
        old = (
            await StudioTakeRepository(session).claim_due(limit=1, per_user_cap=3, lease_seconds=60)
        )[0]
        await session.commit()
    # Its lease runs out and another worker claims the take: a newer generation.
    async with take_world.sessions()() as session:
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.id == take.id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()
    async with take_world.sessions()() as session:
        new = (
            await StudioTakeRepository(session).claim_due(limit=1, per_user_cap=3, lease_seconds=60)
        )[0]
        await session.commit()
    assert (old.attempts, new.attempts) == (1, 2)

    await rig.submitter._send(old)

    assert rig.provider.requests == []  # the loser sent nothing
    row = (await rig.rows())[take.id]
    assert (row.status, row.job_id, row.attempts) == ("queued", None, 2)
    assert row.lease_expires_at is not None  # the new claim is untouched
    assert await _debits(take_world) == []

    await rig.submitter._send(new)
    assert len(rig.provider.requests) == 1
    assert (await rig.rows())[take.id].status == "submitted"
    # The stale one cannot fail it, delay it or send it again either.
    await rig.submitter._send(old)
    assert len(rig.provider.requests) == 1
    assert (await rig.rows())[take.id].status == "submitted"


async def test_a_deleted_or_failed_take_is_not_sent_by_a_stale_claim(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    async with take_world.sessions()() as session:
        claim = (
            await StudioTakeRepository(session).claim_due(limit=1, per_user_cap=3, lease_seconds=60)
        )[0]
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.id == take.id)
            .values(status="failed", error_code="submit_timeout", lease_expires_at=None)
        )
        await session.commit()
    await rig.submitter._send(claim)
    assert rig.provider.requests == []
    assert (await rig.rows())[take.id].error_code == "submit_timeout"


async def test_the_submit_count_equals_the_jobs_however_often_it_ticks(
    take_world: TakeWorld, rig: SubmitterRig
) -> None:
    rig.with_settings(studio_takes_in_flight_per_user=10)
    await rig.queue()
    for _ in range(3):
        await rig.submitter.tick()
    async with take_world.sessions()() as session:
        jobs = await session.scalar(
            select(func.count())
            .select_from(GenerationJob)
            .where(GenerationJob.user_id == take_world.user_id)
        )
    assert jobs == 4
