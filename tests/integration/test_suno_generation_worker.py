"""The Suno generation worker's two phases (S2b, prompt §8, §11.4).

Real: the processor, the account service, the studio and the database (every claim and guarded
write on committed rows). Faked: Suno (which keeps its own idempotency) and the event bus.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import msgspec
import pytest
from sqlalchemy import text, update
from structlog.testing import capture_logs

from src.api.schemas.studio import SunoControlsIn
from src.api.schemas.studio_suno import SunoGenerationCreate
from src.api.services.suno_generation.processor import (
    IDEMPOTENCY_KEY_PREFIX,
    SUBMIT_MAX_ATTEMPTS,
)
from src.core.enums import ExternalLinkStatus, ExternalProvider
from src.db.models.external_account import ExternalAccountLink
from src.db.repositories.studio_suno import StudioSunoRepository
from src.integrations.suno.errors import (
    SunoFeatureNotOnPlan,
    SunoIdempotencyConflict,
    SunoInsufficientCredits,
    SunoRateLimited,
    SunoRequestRefused,
    SunoSongNotFound,
    SunoUnauthorized,
    SunoUnavailable,
    SunoVoiceNotFound,
)
from src.integrations.suno.port import SunoCreateBody
from tests.suno_generation_support import (
    LYRIC_SENTINEL,
    PRODUCT,
    SENTINELS,
    GenerationWorld,
    TrackSetup,
)
from tests.suno_support import link

if TYPE_CHECKING:
    from uuid import UUID

    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld


@pytest.fixture
def world(hold_world: HoldWorld) -> GenerationWorld:
    return GenerationWorld(hold_world, suno_generation_poll_interval_seconds=0.001)


async def _queued(world: GenerationWorld, **track: Any) -> tuple[User, TrackSetup, UUID]:
    user = await world.user()
    setup = await world.song_track(user, **track)
    generation_id = await world.submit_directly(user, setup.track_id)
    world.bus.published.clear()
    return user, setup, generation_id


def _clips(world: GenerationWorld, generation_id: UUID) -> tuple[str, ...]:
    return world.suno.creations[f"{IDEMPOTENCY_KEY_PREFIX}{generation_id}"][1]


async def _submitted(world: GenerationWorld) -> tuple[User, UUID, tuple[str, ...]]:
    user, _, generation_id = await _queued(world)
    assert await world.processor().submit_due() == 1
    world.bus.published.clear()
    return user, generation_id, _clips(world, generation_id)


async def _poll(world: GenerationWorld, generation_id: UUID) -> None:
    await world.make_due(generation_id)
    await world.processor().poll_due()


def _create_keys(world: GenerationWorld) -> list[str]:
    return [str(call["idempotency_key"]) for call in world.suno.called("create_song")]


# ---------------------------------------------------------------------------
# the happy path
# ---------------------------------------------------------------------------


async def test_a_generation_is_submitted_polled_and_succeeds(world: GenerationWorld) -> None:
    user, _, generation_id = await _queued(world)

    await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("submitted", None)
    assert row.submitted_at is not None
    assert row.lease_expires_at is None
    (call,) = world.suno.called("create_song")
    assert call["idempotency_key"] == f"apex-sg-{generation_id}"
    sent = msgspec.to_builtins(call["body"])
    assert {k: v for k, v in sent.items() if v is not None} == row.payload
    songs = await world.songs(generation_id)
    assert [(s.position, s.status, s.external_ref) for s in songs] == [
        (position, "pending", clip) for position, clip in enumerate(_clips(world, generation_id))
    ]

    first, second = _clips(world, generation_id)
    world.suno.set_clip(first, status="streaming", title="Take one")
    await _poll(world, generation_id)

    songs = await world.songs(generation_id)
    assert [(s.status, s.title) for s in songs] == [
        ("streaming", "Take one"),
        ("pending", songs[1].title),
    ]
    assert songs[0].song_url == f"https://suno.example/song/{first}"
    assert (await world.generation(generation_id)).status == "submitted"

    world.suno.set_clip(first, status="complete", duration_s=30.76)
    world.suno.set_clip(second, status="complete", duration_s=29.64)
    await _poll(world, generation_id)

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("succeeded", None)
    assert row.finished_at is not None
    assert [(s.status, s.duration_ms) for s in await world.songs(generation_id)] == [
        ("complete", 30_760),
        ("complete", 29_640),
    ]
    statuses = [event["payload"].status for event in world.bus.published]
    assert statuses == ["submitted", "submitted", "succeeded"]
    revisions = [event["payload"].revision for event in world.bus.published]
    assert revisions == sorted(set(revisions))
    assert {event["user_id"] for event in world.bus.published} == {user.id}


async def test_one_clip_creation_stores_one_song(world: GenerationWorld) -> None:
    _, _, generation_id = await _queued(world)
    world.suno.clips_per_creation = 1

    await world.processor().submit_due()

    (song,) = await world.songs(generation_id)
    assert (song.position, song.external_ref) == (0, _clips(world, generation_id)[0])
    assert (await world.generation(generation_id)).status == "submitted"


async def test_a_poll_that_changes_nothing_announces_nothing(world: GenerationWorld) -> None:
    _, generation_id, _ = await _submitted(world)
    await _poll(world, generation_id)  # the first answer brings titles and song pages
    assert world.bus.published
    world.bus.published.clear()

    await _poll(world, generation_id)
    await _poll(world, generation_id)

    assert world.bus.published == []
    assert (await world.generation(generation_id)).status == "submitted"


async def test_a_settled_song_is_not_read_again(world: GenerationWorld) -> None:
    _, generation_id, (first, second) = await _submitted(world)
    world.suno.set_clip(first, status="complete", duration_s=1.0)
    await _poll(world, generation_id)
    world.suno.calls.clear()

    await _poll(world, generation_id)

    assert [call["song_id"] for call in world.suno.called("get_song")] == [second]


@pytest.mark.parametrize(
    ("statuses", "outcome", "error"),
    [
        (("complete", "error"), "succeeded", None),
        (("error", "complete"), "succeeded", None),
        (("error", "error"), "failed", "suno_generation_failed"),
    ],
)
async def test_the_generation_settles_when_every_song_does(
    world: GenerationWorld, statuses: tuple[str, str], outcome: str, error: str | None
) -> None:
    _, generation_id, clips = await _submitted(world)
    for clip, status in zip(clips, statuses, strict=True):
        world.suno.set_clip(clip, status=status, duration_s=2.0)

    await _poll(world, generation_id)

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == (outcome, error)
    assert [s.status for s in await world.songs(generation_id)] == list(statuses)  # kept


# ---------------------------------------------------------------------------
# submit retries (SG-10, SG-11)
# ---------------------------------------------------------------------------


async def test_a_retryable_failure_backs_off_under_the_same_key(world: GenerationWorld) -> None:
    _, _, generation_id = await _queued(world)
    world.suno.error_queue["create_song"] = [SunoUnavailable() for _ in range(4)]
    delays = []

    for _ in range(4):
        await world.processor().submit_due()
        row = await world.generation(generation_id)
        delays.append((row.next_attempt_at - await world.database_now()).total_seconds())
        assert (row.status, row.lease_expires_at) == ("queued", None)
        await world.make_due(generation_id)
    await world.processor().submit_due()

    assert [round(delay / 5) * 5 for delay in delays] == [5, 10, 20, 40]
    assert (await world.generation(generation_id)).status == "submitted"
    assert _create_keys(world) == [f"apex-sg-{generation_id}"] * 5
    bodies = {repr(msgspec.to_builtins(c["body"])) for c in world.suno.called("create_song")}
    assert len(bodies) == 1  # the same input every time
    assert world.bus.published[-1]["payload"].status == "submitted"


async def test_a_rate_limit_waits_as_long_as_suno_says(world: GenerationWorld) -> None:
    _, _, generation_id = await _queued(world)
    world.suno.error_queue["create_song"] = [SunoRateLimited(retry_after=120)]

    await world.processor().submit_due()

    row = await world.generation(generation_id)
    delay = (row.next_attempt_at - await world.database_now()).total_seconds()
    assert 110 <= delay <= 121


async def test_a_wait_that_ends_past_the_submit_window_fails_at_once(
    world: GenerationWorld,
) -> None:
    """It could never be retried (SG-11), so it must not sit queued, holding an active slot."""
    _, _, generation_id = await _queued(world)
    world.suno.error_queue["create_song"] = [SunoRateLimited(retry_after=3_600)]

    await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("failed", "suno_rate_limited")


async def test_past_the_submit_deadline_nothing_is_sent(world: GenerationWorld) -> None:
    """SG-11: after the deadline no request leaves, so a retry can never outlive Suno's
    idempotency window and pay for a second generation."""
    _, _, generation_id = await _queued(world)
    deadline = world.settings.suno_generation_submit_deadline_seconds
    await world.set_generation(
        generation_id, created_at=text(f"now() - interval '{deadline + 1} seconds'")
    )

    await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, row.error_code, row.submitted_at) == (
        "failed",
        "suno_generation_timeout",
        None,
    )
    assert world.suno.called("create_song") == []
    assert world.bus.published[-1]["payload"].error_code == "suno_generation_timeout"


async def test_the_attempts_are_capped(world: GenerationWorld) -> None:
    _, _, generation_id = await _queued(world)
    world.suno.errors["create_song"] = SunoUnavailable()

    for _ in range(SUBMIT_MAX_ATTEMPTS):
        await world.processor().submit_due()
        await world.make_due(generation_id)

    row = await world.generation(generation_id)
    assert (row.status, row.error_code, row.attempts) == (
        "failed",
        "suno_unavailable",
        SUBMIT_MAX_ATTEMPTS,
    )
    assert len(world.suno.called("create_song")) == SUBMIT_MAX_ATTEMPTS


async def test_repeated_crashes_end_at_the_cap_without_another_call(
    world: GenerationWorld,
) -> None:
    _, _, generation_id = await _queued(world)
    world.suno.errors["create_song"] = RuntimeError(f"crash quoting {LYRIC_SENTINEL}")

    with capture_logs() as logs:
        for _ in range(SUBMIT_MAX_ATTEMPTS):
            await world.processor().submit_due()
            await world.expire_lease(generation_id)
            assert (await world.generation(generation_id)).status == "queued"
        await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("failed", "internal_error")
    assert len(world.suno.called("create_song")) == SUBMIT_MAX_ATTEMPTS
    crashes = [e for e in logs if e["event"] == "suno_generation.submit_crashed"]
    assert [e["exc_type"] for e in crashes] == ["RuntimeError"] * SUBMIT_MAX_ATTEMPTS
    assert LYRIC_SENTINEL not in json.dumps(logs, default=str)


@pytest.mark.parametrize(
    ("failure", "code", "suno_code"),
    [
        (SunoInsufficientCredits(), "suno_insufficient_credits", None),
        (SunoFeatureNotOnPlan(), "suno_feature_not_on_plan", None),
        (SunoVoiceNotFound(), "suno_voice_not_found", None),
        (SunoRequestRefused("content_policy"), "suno_request_refused", "content_policy"),
        (SunoRequestRefused(None), "suno_request_refused", None),
    ],
    ids=["credits", "plan", "voice", "refused-code", "refused"],
)
async def test_a_permanent_refusal_fails_at_once(
    world: GenerationWorld, failure: Exception, code: str, suno_code: str | None
) -> None:
    _, _, generation_id = await _queued(world)
    world.suno.errors["create_song"] = failure

    await world.processor().submit_due()
    await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, row.error_code, row.suno_code) == ("failed", code, suno_code)
    assert len(world.suno.called("create_song")) == 1
    assert world.bus.published[-1]["payload"].songs == []


async def test_advanced_controls_refusal_fails_with_feature_code(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    generation_id = await world.submit_directly(
        user,
        setup.track_id,
        SunoGenerationCreate(controls=SunoControlsIn(weirdness=0.63)),
    )
    world.bus.published.clear()
    world.suno.errors["create_song"] = SunoFeatureNotOnPlan()

    await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("failed", "suno_feature_not_on_plan")
    call = world.suno.called("create_song")[0]
    body = call["body"]
    assert isinstance(body, SunoCreateBody)
    assert body.controls is not None
    assert body.controls.weirdness == 0.63


async def test_an_idempotency_conflict_is_a_bug_reported_as_one(world: GenerationWorld) -> None:
    _, _, generation_id = await _queued(world)
    world.suno.errors["create_song"] = SunoIdempotencyConflict()

    with capture_logs() as logs:
        await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("failed", "internal_error")
    (event,) = [e for e in logs if e["event"] == "suno_generation.idempotency_conflict"]
    assert event["log_level"] == "error"


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("unlinked", "suno_not_connected"),
        ("reauth", "suno_reauth_required"),
        ("no-spend", "suno_scope_required"),
    ],
)
async def test_a_connection_that_no_longer_allows_it_fails_without_a_call(
    world: GenerationWorld, state: str, code: str
) -> None:
    user, _, generation_id = await _queued(world)
    if state == "unlinked":
        await world.accounts.unlink(user.id, PRODUCT, ExternalProvider.SUNO)
    elif state == "reauth":
        async with world.sessions() as session, session.begin():
            await session.execute(
                update(ExternalAccountLink)
                .where(ExternalAccountLink.user_id == user.id)
                .values(status=ExternalLinkStatus.REAUTH_REQUIRED.value)
            )
    else:
        await link(world.accounts, user.id)  # connected again without credits:spend

    await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("failed", code)
    assert world.suno.called("create_song") == []


async def test_a_token_refused_twice_is_a_reconnect(world: GenerationWorld) -> None:
    _, _, generation_id = await _queued(world)
    world.suno.errors["create_song"] = SunoUnauthorized()

    await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("failed", "suno_reauth_required")
    assert len(world.suno.called("create_song")) == 2  # one refresh, one retry


# ---------------------------------------------------------------------------
# a lost answer, and two workers (SG-10)
# ---------------------------------------------------------------------------


async def test_a_crash_after_suno_accepted_replays_and_makes_nothing_twice(
    world: GenerationWorld,
) -> None:
    _, _, generation_id = await _queued(world)

    async def lose_the_answer() -> None:
        world.suno.after_accept = None
        raise RuntimeError("the process died")

    world.suno.after_accept = lose_the_answer

    await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert (row.status, await world.songs(generation_id)) == ("queued", [])
    assert row.lease_expires_at is not None  # left to the lease

    await world.expire_lease(generation_id)
    await world.processor().submit_due()

    assert (await world.generation(generation_id)).status == "submitted"
    assert len(world.suno.creations) == 1  # exactly one generation at Suno
    assert _create_keys(world) == [f"apex-sg-{generation_id}"] * 2
    assert [s.external_ref for s in await world.songs(generation_id)] == list(
        _clips(world, generation_id)
    )


async def test_a_crash_before_our_commit_replays_the_same_songs(
    world: GenerationWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, generation_id = await _queued(world)
    real = StudioSunoRepository.insert_song
    calls = {"n": 0}

    async def die_on_the_second_song(self: StudioSunoRepository, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("the connection dropped")
        return await real(self, **kwargs)

    monkeypatch.setattr(StudioSunoRepository, "insert_song", die_on_the_second_song)
    await world.processor().submit_due()
    # the whole acceptance rolled back, status and first song included
    assert (await world.generation(generation_id)).status == "queued"
    assert await world.songs(generation_id) == []

    await world.expire_lease(generation_id)
    await world.processor().submit_due()

    assert (await world.generation(generation_id)).status == "submitted"
    assert len(world.suno.creations) == 1
    assert len(await world.songs(generation_id)) == 2


async def test_two_workers_handle_each_row_once(world: GenerationWorld) -> None:
    user = await world.user()
    setup = await world.song_track(user)
    ids = [await world.submit_directly(user, setup.track_id) for _ in range(3)]

    claimed = await asyncio.gather(world.processor().submit_due(), world.processor().submit_due())

    assert sum(claimed) == 3
    assert sorted(_create_keys(world)) == sorted(f"apex-sg-{i}" for i in ids)
    for generation_id in ids:
        assert len(await world.songs(generation_id)) == 2
        assert (await world.generation(generation_id)).attempts == 1


async def test_a_worker_whose_claim_was_taken_over_writes_nothing(
    world: GenerationWorld,
) -> None:
    _, _, generation_id = await _queued(world)
    taken_over = asyncio.Event()

    async def another_worker_takes_over(name: str) -> None:
        if name == "create_song" and not taken_over.is_set():
            taken_over.set()
            world.suno.on_call = None
            await world.expire_lease(generation_id)
            await world.processor().submit_due()  # claims, submits and commits

    world.suno.on_call = another_worker_takes_over

    with capture_logs() as logs:
        await world.processor().submit_due()

    row = await world.generation(generation_id)
    assert row.status == "submitted"
    assert len(await world.songs(generation_id)) == 2
    assert len(world.suno.creations) == 1  # both sent the same key
    assert [e for e in logs if e["event"] == "suno_generation.claim_lost"]
    submitted = [e for e in world.bus.published if e["payload"].status == "submitted"]
    assert len(submitted) == 1  # the loser announced nothing


async def test_a_generation_deleted_while_it_is_submitted_is_dropped(
    world: GenerationWorld,
) -> None:
    user, setup, _ = await _queued(world)

    async def delete_the_track(name: str) -> None:
        if name == "create_song":
            async with world.sessions() as session, session.begin():
                await session.execute(
                    text(
                        "UPDATE studio_tracks SET current_plan_version_id = NULL, "
                        "current_lyrics_version_id = NULL WHERE id = :id"
                    ),
                    {"id": setup.track_id},
                )
                await session.execute(
                    text("DELETE FROM studio_tracks WHERE id = :id"), {"id": setup.track_id}
                )

    world.suno.on_call = delete_the_track

    await world.processor().submit_due()

    assert await world.generations(user) == []
    assert world.bus.published == []


async def test_the_lease_covers_two_mcp_sessions(world: GenerationWorld) -> None:
    _, _, generation_id = await _queued(world)
    leased: list[float] = []

    async def read_the_lease(name: str) -> None:
        if name == "create_song":
            row = await world.generation(generation_id)
            assert row.lease_expires_at is not None
            leased.append((row.lease_expires_at - await world.database_now()).total_seconds())

    world.suno.on_call = read_the_lease

    await world.processor().submit_due()

    assert 155 <= leased[0] <= 160  # 8 MCP exchanges x SUNO_HTTP_TIMEOUT_SECONDS (20)


# ---------------------------------------------------------------------------
# polling
# ---------------------------------------------------------------------------


async def test_past_the_generation_deadline_it_fails_and_keeps_its_songs(
    world: GenerationWorld,
) -> None:
    _, generation_id, (first, _) = await _submitted(world)
    world.suno.set_clip(first, status="streaming")
    deadline = world.settings.suno_generation_deadline_seconds
    await world.set_generation(
        generation_id, submitted_at=text(f"now() - interval '{deadline + 1} seconds'")
    )

    await _poll(world, generation_id)

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("failed", "suno_generation_timeout")
    # the last poll's answers are kept: a song finishing later can still be kept
    assert [s.status for s in await world.songs(generation_id)] == ["streaming", "pending"]


async def test_the_deadline_applies_even_when_a_poll_crashes(world: GenerationWorld) -> None:
    _, generation_id, _ = await _submitted(world)
    world.suno.errors["get_song"] = RuntimeError("a bug")
    deadline = world.settings.suno_generation_deadline_seconds
    await world.set_generation(
        generation_id, submitted_at=text(f"now() - interval '{deadline + 1} seconds'")
    )

    with capture_logs() as logs:
        await _poll(world, generation_id)

    assert (await world.generation(generation_id)).error_code == "suno_generation_timeout"
    assert [e for e in logs if e["event"] == "suno_generation.poll_crashed"]


async def test_an_unknown_clip_status_keeps_polling_and_is_logged(
    world: GenerationWorld,
) -> None:
    _, generation_id, (first, _) = await _submitted(world)
    world.suno.set_clip(first, status="mastering")

    with capture_logs() as logs:
        await _poll(world, generation_id)

    assert (await world.generation(generation_id)).status == "submitted"
    assert [s.status for s in await world.songs(generation_id)] == ["pending", "pending"]
    (warning,) = [e for e in logs if e["event"] == "suno_generation.unknown_status"]
    assert (warning["status"], warning["log_level"]) == ("mastering", "warning")


async def test_an_odd_status_is_not_quoted(world: GenerationWorld) -> None:
    _, generation_id, (first, _) = await _submitted(world)
    world.suno.set_clip(first, status=f"weird {LYRIC_SENTINEL}")

    with capture_logs() as logs:
        await _poll(world, generation_id)

    assert LYRIC_SENTINEL not in json.dumps(logs, default=str)


@pytest.mark.parametrize(
    ("state", "code"),
    [("unlinked", "suno_not_connected"), ("reauth", "suno_reauth_required")],
)
async def test_a_broken_connection_while_polling_fails_and_keeps_the_songs(
    world: GenerationWorld, state: str, code: str
) -> None:
    user, generation_id, _ = await _submitted(world)
    if state == "unlinked":
        await world.accounts.unlink(user.id, PRODUCT, ExternalProvider.SUNO)
    else:
        world.suno.errors["get_song"] = SunoUnauthorized()

    await _poll(world, generation_id)

    row = await world.generation(generation_id)
    assert (row.status, row.error_code) == ("failed", code)
    assert len(await world.songs(generation_id)) == 2


@pytest.mark.parametrize(
    "failure", [SunoUnavailable(), SunoSongNotFound()], ids=["unavailable", "not-yet-there"]
)
async def test_a_failing_read_is_tried_again(world: GenerationWorld, failure: Exception) -> None:
    _, generation_id, _ = await _submitted(world)
    world.suno.errors["get_song"] = failure

    await _poll(world, generation_id)

    assert (await world.generation(generation_id)).status == "submitted"
    del world.suno.errors["get_song"]
    for clip in _clips(world, generation_id):
        world.suno.set_clip(clip, status="complete", duration_s=3.0)
    await _poll(world, generation_id)
    assert (await world.generation(generation_id)).status == "succeeded"


async def test_one_songs_refusal_does_not_hold_back_the_other(world: GenerationWorld) -> None:
    _, generation_id, (_, second) = await _submitted(world)
    world.suno.error_queue["get_song"] = [SunoSongNotFound()]
    world.suno.set_clip(second, status="streaming")

    await _poll(world, generation_id)

    assert [s.status for s in await world.songs(generation_id)] == ["pending", "streaming"]


async def test_a_rate_limited_poll_waits_longer(world: GenerationWorld) -> None:
    _, generation_id, _ = await _submitted(world)
    world.suno.errors["get_song"] = SunoRateLimited(retry_after=45)

    await _poll(world, generation_id)

    row = await world.generation(generation_id)
    delay = (row.next_attempt_at - await world.database_now()).total_seconds()
    assert 40 <= delay <= 46
    assert len(world.suno.called("get_song")) == 1  # the second song was not asked


async def test_sunos_text_is_stored_as_postgres_takes_it(world: GenerationWorld) -> None:
    _, generation_id, (first, second) = await _submitted(world)
    world.suno.set_clip(
        first,
        status="complete",
        duration_s=float("nan"),
        title="bad\x00title\udc00" + "x" * 300,
        image_url="https://cdn.suno.example/" + "a" * 3_000,
    )
    world.suno.set_clip(second, status="complete", duration_s=0.0)

    await _poll(world, generation_id)

    one, two = await world.songs(generation_id)
    assert one.title is not None
    assert (one.title[:9], len(one.title)) == ("badtitle?", 256)
    assert (one.image_url, one.duration_ms, two.duration_ms) == (None, None, None)
    assert (await world.generation(generation_id)).status == "succeeded"


# ---------------------------------------------------------------------------
# events and logs
# ---------------------------------------------------------------------------


async def test_events_follow_the_commit_and_never_carry_a_title_or_url(
    world: GenerationWorld,
) -> None:
    _, _, generation_id = await _queued(world)
    seen: list[tuple[str, str]] = []

    async def read_committed(payload: Any) -> None:
        row = await world.generation(payload.generation_id)
        seen.append((payload.status, row.status))

    world.bus.on_publish = read_committed
    await world.processor().submit_due()
    for clip in _clips(world, generation_id):
        world.suno.set_clip(clip, status="complete", duration_s=2.0, title="A Secret Title")
    await _poll(world, generation_id)

    assert seen == [("submitted", "submitted"), ("succeeded", "succeeded")]
    for event in world.bus.published:
        wire = msgspec.json.encode(event["payload"]).decode()
        assert set(json.loads(wire)) == {
            "generation_id",
            "track_id",
            "status",
            "revision",
            "error_code",
            "songs",
        }
        assert all(set(song) == {"id", "status"} for song in json.loads(wire)["songs"])
        for private in ("A Secret Title", "https://", *SENTINELS):
            assert private not in wire, private


async def test_no_sent_text_title_url_or_song_id_reaches_a_log(world: GenerationWorld) -> None:
    with capture_logs() as logs:
        _, _, generation_id = await _queued(world, voice="voice-DO-NOT-LOG")
        world.suno.error_queue["create_song"] = [SunoUnavailable()]
        await world.processor().submit_due()
        await world.make_due(generation_id)
        await world.processor().submit_due()
        clips = _clips(world, generation_id)
        for clip in clips:
            world.suno.set_clip(clip, status="complete", duration_s=2.0, title="A Secret Title")
        await _poll(world, generation_id)

    rendered = json.dumps(logs, default=str)
    for private in (*SENTINELS, "A Secret Title", "suno.example", "voice-DO-NOT-LOG", *clips):
        assert private not in rendered, private


def test_no_logging_call_names_the_payload_or_the_sent_text() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "api" / "services" / "suno_generation"
    sources = sorted(root.glob("*.py"))
    assert len(sources) >= 5
    for path in sources:
        calls = re.findall(r"logger\.\w+\((?:[^()]|\([^()]*\))*\)", path.read_text())
        for call in calls:
            assert not re.search(r"payload\b(?!\.(model|instrumental))|lyrics|title|url", call), (
                path.name,
                call,
            )


async def test_a_tick_with_nothing_due_calls_nothing(world: GenerationWorld) -> None:
    await world.processor().tick()

    assert world.suno.calls == []


async def test_a_tick_submits_then_polls(world: GenerationWorld) -> None:
    _, _, generation_id = await _queued(world)

    await world.processor().tick()

    assert [name for name, _ in world.suno.calls] == ["create_song", "get_song", "get_song"]
    assert (await world.generation(generation_id)).status == "submitted"


async def test_a_submitted_generation_polls_no_earlier_than_its_interval(
    hold_world: HoldWorld,
) -> None:
    world = GenerationWorld(hold_world, suno_generation_poll_interval_seconds=30)
    _, _, generation_id = await _queued(world)
    await world.processor().submit_due()

    assert await world.processor().poll_due() == 0
    row = await world.generation(generation_id)
    assert row.next_attempt_at - await world.database_now() > timedelta(seconds=25)


def test_the_worker_never_renders_and_builds_the_key_in_one_place() -> None:
    """The submit sends the frozen payload (SG-10): it never renders, and the idempotency key is
    built from its prefix in exactly one place."""
    processor = (
        Path(__file__).resolve().parents[2] / "src/api/services/suno_generation/processor.py"
    ).read_text()

    assert "render_suno" not in processor
    assert processor.count("{IDEMPOTENCY_KEY_PREFIX}") == 1
