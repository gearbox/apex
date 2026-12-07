"""The ``shot_prompt`` run kind: the "AI" button of a take (S4b-11), on the real run machinery."""

# ruff: noqa: RUF001 - the template's range dash is an en dash on purpose

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import msgspec
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

from src.api.schemas.studio_storyboards import StoryboardCreate
from src.core.enums import StudioStoryboardOrigin
from src.db.models.studio import StudioDocumentVersion, StudioRun, StudioStoryboard, StudioTrack
from src.db.models.user import User
from src.studio.director.drafts import ShotPromptDraft
from src.studio.errors import (
    AudioInUseByRun,
    RunInProgress,
    ShotNotFound,
    StoryboardInUseByRun,
    StoryboardNotFound,
)
from src.studio.planner.context import RunContextSnapshot
from src.studio.run_requests import ShotPromptRunRequest, StoryboardRunRequest
from src.studio.services.mappers import run_out
from src.studio.services.storyboard import StoryboardService
from src.studio.storyboard import Scene, Shot, ShotCast, StoryboardDocument
from tests.cast_support import cast_service, create_body, ref_in
from tests.llm_support import FakeLlm
from tests.studio_runs_support import PRODUCT
from tests.timeline_support import DURATION_MS, committed_song, create_timeline
from tests.track_audio_support import audio_service

if TYPE_CHECKING:
    from uuid import UUID

    from tests.library_holds_support import HoldWorld
    from tests.studio_runs_support import Actor, RunWorld
    from tests.timeline_support import Song

pytestmark = pytest.mark.asyncio

SECRET_DESCRIPTION = "PRIVATE-SHOT-DESCRIPTION"
SECRET_APPEARANCE = "PRIVATE-APPEARANCE"
SECRET_INSTRUCTION = "PRIVATE-INSTRUCTION"
SECRET_CURRENT = "PRIVATE-CURRENT-PROMPT"


class Inputs:
    """An actor with a funded account, a song with a complete timeline, and a storyboard whose
    first shot casts a member with three reference images."""

    def __init__(
        self,
        actor: Actor,
        song: Song,
        storyboard_id: UUID,
        shots: tuple[UUID, UUID],
        timeline_id: UUID,
    ) -> None:
        self.actor = actor
        self.song = song
        self.storyboard_id = storyboard_id
        self.shots = shots
        self.timeline_id = timeline_id

    def request(self, shot: int = 0, **fields: object) -> ShotPromptRunRequest:
        return ShotPromptRunRequest(
            storyboard_id=self.storyboard_id,
            shot_id=self.shots[shot],
            **fields,  # type: ignore[arg-type]
        )


@pytest.fixture
async def inputs(run_world: RunWorld, hold_world: HoldWorld) -> Inputs:
    actor = await run_world.add_actor()
    async with run_world.factory() as session:
        user = await session.get(User, actor.user_id)
    assert user is not None
    song = await committed_song(hold_world, user)
    timeline, _ = await create_timeline(hold_world, song, song.complete(), make_current=True)
    assets = [await hold_world.upload(user) for _ in range(3)]
    async with run_world.factory() as session:
        member = await cast_service(session).create(
            user.id,
            PRODUCT,
            create_body(
                "Mira",
                appearance=SECRET_APPEARANCE,
                references=[ref_in(f"Mira {i}", asset) for i, asset in enumerate(assets)],
            ),
        )
        await session.commit()
    first, second = uuid4(), uuid4()
    document = StoryboardDocument(
        aspect_ratio="16:9",
        style="Soft 35mm film",
        scenes=(
            Scene(
                id=uuid4(),
                title="Harbour",
                setting="A grey harbour.",
                shots=(
                    Shot(
                        id=first,
                        start_ms=0,
                        end_ms=30_000,
                        description=SECRET_DESCRIPTION,
                        camera="Slow push-in",
                        cast=(ShotCast(cast_member_id=member.id),),
                    ),
                    Shot(id=second, start_ms=30_000, end_ms=DURATION_MS, description="It fades."),
                ),
            ),
        ),
    )
    async with run_world.factory() as session:
        saved = await StoryboardService(session).create(
            song.audio_id,
            user.id,
            PRODUCT,
            StoryboardCreate(content=document, timeline_id=timeline.id, make_current=True),
            origin=StudioStoryboardOrigin.USER,
        )
        await session.commit()
    return Inputs(actor, song, saved.out.id, (first, second), timeline.id)


def _draft(prompt: str, *, refusal: str | None = None) -> ShotPromptDraft:
    return ShotPromptDraft(refusal=refusal, prompt=prompt)


async def _count(world: RunWorld, model: type) -> int:
    async with world.factory() as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar_one()


# -- the happy path --------------------------------------------------------------------------------------


async def test_a_rewrite_leaves_text_on_the_run_and_writes_no_version(
    run_world: RunWorld, inputs: Inputs
) -> None:
    versions_before = await _count(run_world, StudioDocumentVersion)
    storyboards_before = await _count(run_world, StudioStoryboard)
    write = await run_world.submit(
        inputs.actor,
        inputs.song.track_id,
        request=inputs.request(instruction=SECRET_INSTRUCTION),
        key="rewrite",
    )
    replay = await run_world.submit(
        inputs.actor,
        inputs.song.track_id,
        request=inputs.request(instruction=SECRET_INSTRUCTION),
        key="rewrite",
    )
    assert replay.run.id == write.run.id
    assert await run_world.balance(inputs.actor) == 9  # the price is reserved at submit

    llm = FakeLlm(_draft("Image 1–3 are Mira: walking the quay as rain begins."))
    with capture_logs() as logs:
        (claimed,) = await run_world.drive(llm)

    finished = await run_world.run(write.run.id)
    assert finished.status == "succeeded", (finished.error_code, finished.error_detail)
    assert finished.result_text == "Image 1–3 are Mira: walking the quay as rain begins."
    assert (
        finished.result_plan_version_id,
        finished.result_lyrics_version_id,
        finished.result_storyboard_id,
    ) == (None, None, None)
    assert finished.prompt_version == "shot-prompt-v1"
    assert finished.llm_calls == 1
    assert run_out(finished).result_text == finished.result_text
    assert await _count(run_world, StudioDocumentVersion) == versions_before
    assert await _count(run_world, StudioStoryboard) == storyboards_before
    assert await run_world.balance(inputs.actor) == 9  # kept: it succeeded

    snapshot = msgspec.convert(finished.context_snapshot, RunContextSnapshot)
    shot = snapshot.shot_prompt
    assert shot is not None
    assert shot.template.splitlines()[-1] == f"Image 1–3 are Mira: {SECRET_APPEARANCE}"
    assert [line.text for line in shot.lyrics] == [
        f"ZXQ-SECRET-lyric {t}" for t in ("verse one", "verse two", "hook one", "hook two")
    ]
    assert (shot.cast[0].name, shot.cast[0].images) == ("Mira", "Image 1–3")
    assert claimed.context.shot_prompt is not None
    for secret in (SECRET_DESCRIPTION, SECRET_APPEARANCE, SECRET_INSTRUCTION):
        assert secret in llm.calls[0][1].content  # the model is shown the user's own text ...
        assert secret not in repr(logs)  # ... and no log carries it
    assert "Image 1–3 are Mira" not in repr(logs)
    assert run_world.bus.run_events[-1].status == "succeeded"


async def test_only_the_lines_sung_during_the_shot_are_shown(
    run_world: RunWorld, inputs: Inputs
) -> None:
    write = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request(1))
    llm = FakeLlm(_draft("The picture fades."))
    await run_world.drive(llm)
    assert (await run_world.run(write.run.id)).status == "succeeded"
    assert "No lyric lines in this shot." in llm.calls[0][1].content
    assert "verse one" not in llm.calls[0][1].content


async def test_a_prompt_the_user_edited_is_the_base_the_model_is_shown(
    run_world: RunWorld, inputs: Inputs
) -> None:
    write = await run_world.submit(
        inputs.actor,
        inputs.song.track_id,
        request=inputs.request(current_prompt=f"{SECRET_CURRENT} Image 1–3 are Mira"),
    )
    llm = FakeLlm(_draft("Mira, Image 1–3, at the quay."))
    await run_world.drive(llm)
    assert (await run_world.run(write.run.id)).status == "succeeded"
    base = llm.calls[0][1].content.split("<base_prompt>")[1]
    assert SECRET_CURRENT in base
    assert "Style: Soft 35mm film" not in base


# -- the image-name rule, refusals and refunds --------------------------------------------------------------


async def test_a_dropped_image_name_is_revised_once(run_world: RunWorld, inputs: Inputs) -> None:
    write = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request())
    llm = FakeLlm(_draft("Mira walks the quay."), _draft("Image 1–3 are Mira, at the quay."))
    await run_world.drive(llm)
    finished = await run_world.run(write.run.id)
    assert (finished.status, finished.llm_calls) == ("succeeded", 2)
    assert finished.result_text == "Image 1–3 are Mira, at the quay."
    assert "image_marker_missing" in llm.calls[1][-1].content


async def test_two_rewrites_without_the_name_fail_the_run_and_refund_it(
    run_world: RunWorld, inputs: Inputs
) -> None:
    write = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request())
    llm = FakeLlm(_draft("Mira walks."), _draft("Mira walks on."))
    await run_world.drive(llm)
    finished = await run_world.run(write.run.id)
    assert (finished.status, finished.error_code) == ("failed", "shot_prompt_invalid")
    assert finished.error_detail == {"issues": [{"path": "prompt", "code": "image_marker_missing"}]}
    assert finished.result_text is None
    assert llm.call_count == 2
    assert await run_world.balance(inputs.actor) == 10  # refunded


async def test_a_refusal_is_content_policy_refused_and_refunded(
    run_world: RunWorld, inputs: Inputs
) -> None:
    write = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request())
    llm = FakeLlm(_draft("", refusal="content_policy"))
    await run_world.drive(llm)
    finished = await run_world.run(write.run.id)
    assert (finished.status, finished.error_code, finished.result_text) == (
        "failed",
        "content_policy_refused",
        None,
    )
    assert llm.call_count == 1
    assert await run_world.balance(inputs.actor) == 10


# -- who may run when ---------------------------------------------------------------------------------------


async def test_shots_of_one_track_run_at_once_but_one_shot_runs_once(
    run_world: RunWorld, inputs: Inputs
) -> None:
    first = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request(0))
    second = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request(1))
    assert first.run.id != second.run.id
    with pytest.raises(RunInProgress):
        await run_world.submit(
            inputs.actor, inputs.song.track_id, request=inputs.request(0, instruction="again")
        )
    # The same shot may be asked for again once the first has finished.
    await run_world.drive(FakeLlm(_draft("Image 1–3 are Mira."), _draft("The picture fades.")))
    assert {(await run_world.run(w.run.id)).status for w in (first, second)} == {"succeeded"}
    third = await run_world.submit(
        inputs.actor, inputs.song.track_id, request=inputs.request(0, instruction="again")
    )
    assert third.changed


async def test_a_shot_prompt_run_and_a_director_run_can_both_be_active(
    run_world: RunWorld, inputs: Inputs
) -> None:
    rewrite = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request())
    director = await run_world.submit(
        inputs.actor,
        inputs.song.track_id,
        request=StoryboardRunRequest(
            brief="a storyboard",
            audio_version_id=inputs.song.audio_id,
            timeline_id=inputs.timeline_id,
            cast_member_ids=(),
            auto_fill=False,
        ),
    )
    async with run_world.factory() as session:
        rows = await session.execute(
            select(StudioRun.status).where(StudioRun.id.in_([rewrite.run.id, director.run.id]))
        )
        assert list(rows.scalars().all()) == ["queued", "queued"]
    # And the other way round: a second director run still finds the track held.
    with pytest.raises(RunInProgress):
        await run_world.submit(
            inputs.actor,
            inputs.song.track_id,
            request=StoryboardRunRequest(
                brief="another",
                audio_version_id=inputs.song.audio_id,
                timeline_id=inputs.timeline_id,
                cast_member_ids=(),
                auto_fill=False,
            ),
        )


async def test_the_database_holds_both_active_rules(run_world: RunWorld, inputs: Inputs) -> None:
    """The service maps the unique indexes to ``run_in_progress``; the indexes are the authority."""
    write = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request())
    async with run_world.factory() as session:
        row = await session.get(StudioRun, write.run.id)
        assert row is not None
        clone = {
            "id": uuid4(),
            "user_id": row.user_id,
            "product_id": row.product_id,
            "track_id": row.track_id,
            "kind": "shot_prompt",
            "status": "queued",
            "idempotency_key": f"k-{uuid4().hex}",
            "request_hash": "h" * 64,
            "request": "{}",
            "inputs": msgspec.json.encode(row.inputs).decode(),
            "model_key": "grok",
            "price_tokens": 0,
        }
        with pytest.raises(IntegrityError, match="uq_studio_runs_one_active_shot_prompt"):
            await session.execute(
                text(
                    "INSERT INTO studio_runs (id, user_id, product_id, track_id, kind, status, "
                    "idempotency_key, request_hash, request, inputs, model_key, price_tokens) "
                    "VALUES (:id, :user_id, :product_id, :track_id, :kind, :status, "
                    ":idempotency_key, :request_hash, CAST(:request AS jsonb), "
                    "CAST(:inputs AS jsonb), :model_key, :price_tokens)"
                ),
                clone,
            )


async def test_another_tracks_storyboard_and_an_unknown_shot_are_404(
    run_world: RunWorld, inputs: Inputs
) -> None:
    other_track = await run_world.new_track(inputs.actor)
    with pytest.raises(StoryboardNotFound):
        await run_world.submit(inputs.actor, other_track, request=inputs.request())
    with pytest.raises(StoryboardNotFound):
        await run_world.submit(
            inputs.actor,
            inputs.song.track_id,
            request=ShotPromptRunRequest(storyboard_id=uuid4(), shot_id=inputs.shots[0]),
        )
    with pytest.raises(ShotNotFound):
        await run_world.submit(
            inputs.actor,
            inputs.song.track_id,
            request=ShotPromptRunRequest(storyboard_id=inputs.storyboard_id, shot_id=uuid4()),
        )
    assert await run_world.balance(inputs.actor) == 10  # a 404 charges nothing


async def test_an_active_rewrite_pins_its_storyboard_and_audio(
    run_world: RunWorld, inputs: Inputs
) -> None:
    write = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request())
    async with run_world.factory() as session:
        with pytest.raises(StoryboardInUseByRun):
            await StoryboardService(session).delete(
                inputs.storyboard_id, inputs.actor.user_id, PRODUCT
            )
        # the storyboard is the audio's current one; an audio delete is refused for its own reason
        await session.rollback()
    async with run_world.factory() as session, session.begin():
        await session.execute(
            update(StudioTrack)
            .where(StudioTrack.id == inputs.song.track_id)
            .values(current_audio_version_id=None)
        )
        with pytest.raises(AudioInUseByRun):
            await audio_service(session).delete(inputs.song.audio_id, inputs.actor.user_id, PRODUCT)

    await run_world.drive(FakeLlm(_draft("Image 1–3 are Mira.")))
    assert (await run_world.run(write.run.id)).status == "succeeded"
    async with run_world.factory() as session:
        # Finished: only the storyboard's own rules (here: it is current) apply again.
        from src.studio.errors import StoryboardIsCurrent

        with pytest.raises(StoryboardIsCurrent):
            await StoryboardService(session).delete(
                inputs.storyboard_id, inputs.actor.user_id, PRODUCT
            )


async def test_a_rewrite_that_started_does_not_survive_losing_its_track(
    run_world: RunWorld, inputs: Inputs
) -> None:
    """A track with an active run of any kind cannot be deleted (the cascade would eat paid work)."""
    from src.studio.errors import RunInProgress as Busy
    from src.studio.services.track import TrackService
    from tests.library_holds_support import make_holds

    await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request())
    async with run_world.factory() as session:
        with pytest.raises(Busy):
            await TrackService(session, make_holds(session)).delete(
                inputs.song.track_id, inputs.actor.user_id, PRODUCT
            )


async def test_result_text_is_for_this_kind_only(run_world: RunWorld, inputs: Inputs) -> None:
    write = await run_world.submit(inputs.actor, inputs.song.track_id, request=inputs.request())
    async with run_world.factory() as session:
        with pytest.raises(IntegrityError, match="ck_studio_runs_result_by_kind"):
            await session.execute(
                text(
                    "UPDATE studio_runs SET kind = 'plan', inputs = NULL, result_text = 'x' "
                    "WHERE id = :id"
                ),
                {"id": write.run.id},
            )
    async with run_world.factory() as session:
        with pytest.raises(IntegrityError, match="ck_studio_runs_shot_prompt_text"):
            await session.execute(
                text(
                    "UPDATE studio_runs SET status = 'succeeded', finished_at = now() "
                    "WHERE id = :id"
                ),
                {"id": write.run.id},
            )
    async with run_world.factory() as session:
        with pytest.raises(IntegrityError, match="ck_studio_runs_result_text_length"):
            await session.execute(
                text("UPDATE studio_runs SET result_text = repeat('x', 4097) WHERE id = :id"),
                {"id": write.run.id},
            )


async def test_other_kinds_report_no_result_text(run_world: RunWorld) -> None:
    actor = await run_world.add_actor()
    track = await run_world.new_track(actor)
    write = await run_world.submit(actor, track)
    assert run_out(write.run).result_text is None
