"""Promo run acceptance, worker results, and the existing track PATCH boundary."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
import pytest_asyncio
from litestar.testing import AsyncTestClient
from sqlalchemy import text

from src.core.enums import StudioRunKind
from src.studio.errors import RunInProgress, VersionInUseByRun
from src.studio.promo.drafts import PromoDraft
from src.studio.run_requests import PlanRunRequest, PromoRunInputs, PromoRunRequest
from src.studio.services.track import TrackService
from tests.integration.test_studio_runs_routes import KEY, S, _build_app
from tests.library_holds_support import make_holds
from tests.llm_support import FakeLlm
from tests.studio_llm import make_draft
from tests.studio_lyrics_support import PLAN, S1, doc
from tests.studio_support import make_plan

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from uuid import UUID

    from litestar import Litestar

    from tests.studio_runs_support import Actor, RunWorld


@pytest.fixture(autouse=True)
def runs_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True, studio_runs_enabled=True),
    )


@pytest_asyncio.fixture
async def client(run_world: RunWorld) -> AsyncGenerator[AsyncTestClient[Litestar]]:
    async with AsyncTestClient(app=_build_app(run_world)) as test_client:
        yield test_client


async def _post(
    client: AsyncTestClient[Litestar],
    actor: Actor,
    track_id: UUID,
    body: dict[str, Any],
    *,
    key: str | None = None,
) -> Any:
    headers = dict(actor.headers)
    headers[KEY] = key or f"promo-{uuid4()}"
    return await client.post(f"{S}/tracks/{track_id}/runs", headers=headers, json=body)


def _promo(**extra: Any) -> dict[str, Any]:
    return {"kind": "promo", "language": "en", **extra}


def _draft(caption: str = "A new caption", story: str = "A new story") -> PromoDraft:
    return PromoDraft(refusal=None, refusal_memories=[], caption=caption, story=story)


class TestPromoSubmit:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            (
                _promo(fields=["caption", "caption"]),
                [{"path": "fields[1]", "code": "duplicate_field"}],
            ),
            (
                _promo(fields=["story"], current_caption="starting point"),
                [{"path": "current_caption", "code": "field_not_requested"}],
            ),
            (
                _promo(fields=["caption"], current_caption="  \n "),
                [{"path": "current_caption", "code": "empty_after_normalization"}],
            ),
            (
                _promo(fields=["caption"], current_caption="\u0344" * 71),
                [{"path": "current_caption", "code": "too_long_after_normalization"}],
            ),
        ],
        ids=["duplicate-field", "unrequested-current", "blank-current", "nfc-limit"],
    )
    async def test_invalid_bodies_charge_nothing(
        self,
        client: AsyncTestClient[Litestar],
        run_world: RunWorld,
        body: dict[str, Any],
        expected: list[dict[str, str]],
    ) -> None:
        actor = await run_world.add_actor()
        track_id = await run_world.new_track(actor)

        response = await _post(client, actor, track_id, body, key=f"invalid-{uuid4()}")

        assert response.status_code == 422, response.text
        assert response.json()["detail"]["issues"] == expected
        assert await run_world.count_runs(actor) == 0
        assert await run_world.balance(actor) == 10
        assert await run_world.refunds_and_debits(actor) == (0, 0)

    async def test_language_resolution(
        self, client: AsyncTestClient[Litestar], run_world: RunWorld
    ) -> None:
        request_actor = await run_world.add_actor()
        request_track = await run_world.new_track(request_actor)
        requested = await _post(client, request_actor, request_track, _promo(language="fr"))
        assert requested.status_code == 202, requested.text
        requested_run = await run_world.run(requested.json()["id"])
        assert requested_run.inputs is not None
        assert requested_run.inputs["language"] == "fr"

        lyrics_actor = await run_world.add_actor(artist=True)
        lyrics_track = await run_world.new_track(lyrics_actor, plan=PLAN)
        plan_id = (await run_world.track_row(lyrics_track)).current_plan_version_id
        assert plan_id is not None
        await run_world.create_lyrics(
            lyrics_actor,
            lyrics_track,
            doc((S1, ["Worte im Morgenlicht"]), language="de"),
            plan_version_id=plan_id,
        )
        lyrics_response = await _post(client, lyrics_actor, lyrics_track, _promo(language=None))
        assert lyrics_response.status_code == 202, lyrics_response.text
        lyrics_run = await run_world.run(lyrics_response.json()["id"])
        assert lyrics_run.inputs is not None
        assert lyrics_run.inputs["language"] == "de"

        artist_track = await run_world.new_track(lyrics_actor)
        artist_response = await _post(client, lyrics_actor, artist_track, _promo(language=None))
        assert artist_response.status_code == 202, artist_response.text
        artist_run = await run_world.run(artist_response.json()["id"])
        assert artist_run.inputs is not None
        assert artist_run.inputs["language"] == "en"

        missing = await _post(
            client, request_actor, await run_world.new_track(request_actor), _promo(language=None)
        )
        assert missing.status_code == 422, missing.text
        assert missing.json()["detail"]["issues"] == [
            {"path": "language", "code": "language_required"}
        ]
        assert await run_world.balance(request_actor) == 9
        assert await run_world.count_runs(request_actor) == 1

    async def test_inputs_are_fixed_at_submit_and_replays_survive_a_switch(
        self, client: AsyncTestClient[Litestar], run_world: RunWorld
    ) -> None:
        actor = await run_world.add_actor()
        first = make_plan(title="First plan")
        track_id = await run_world.new_track(actor, plan=first)
        first_id = (await run_world.track_row(track_id)).current_plan_version_id
        assert first_id is not None
        body = _promo(fields=["caption"])
        accepted = await _post(client, actor, track_id, body, key="pinned-input")
        assert accepted.status_code == 202, accepted.text

        await run_world.create_plan(actor, track_id, make_plan(title="Second plan"))
        replay = await _post(client, actor, track_id, body, key="pinned-input")
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == accepted.json()["id"]

        with pytest.raises(VersionInUseByRun):
            await run_world.delete_version(actor, first_id)

        lyrics_track = await run_world.new_track(actor, plan=PLAN)
        lyrics_plan_id = (await run_world.track_row(lyrics_track)).current_plan_version_id
        assert lyrics_plan_id is not None
        first_lyrics = await run_world.create_lyrics(
            actor,
            lyrics_track,
            doc((S1, ["First lyrics"])),
            plan_version_id=lyrics_plan_id,
        )
        lyrics_write = await run_world.submit(
            actor, lyrics_track, request=PromoRunRequest(fields=("story",))
        )
        await run_world.create_lyrics(
            actor,
            lyrics_track,
            doc((S1, ["Second lyrics"])),
            plan_version_id=lyrics_plan_id,
        )
        with pytest.raises(VersionInUseByRun):
            await run_world.delete_version(actor, first_lyrics)

        claimed = await run_world.drive(
            FakeLlm(_draft("Pinned", ""), _draft("", "Pinned lyrics story"))
        )
        promo_claim = next(item for item in claimed if item.kind is StudioRunKind.PROMO)
        assert isinstance(promo_claim.inputs, PromoRunInputs)
        assert promo_claim.inputs.plan_version_id == first_id
        assert promo_claim.documents.plan is not None
        assert promo_claim.documents.plan.title == "First plan"
        lyrics_claim = next(item for item in claimed if item.run_id == lyrics_write.run.id)
        assert isinstance(lyrics_claim.inputs, PromoRunInputs)
        assert lyrics_claim.inputs.lyrics_version_id == first_lyrics

    async def test_one_promo_per_track_but_other_runs_and_tracks_can_overlap(
        self, client: AsyncTestClient[Litestar], run_world: RunWorld
    ) -> None:
        actor = await run_world.add_actor()
        first_track = await run_world.new_track(actor)
        second_track = await run_world.new_track(actor)
        plan = await _post(
            client,
            actor,
            first_track,
            {"kind": "plan", "brief": "rain"},
            key="plan-alongside-promo",
        )
        promo = await _post(client, actor, first_track, _promo(), key="promo-first")
        assert (plan.status_code, promo.status_code) == (202, 202)
        assert plan.json()["result_promo"] is None
        assert promo.json()["result_promo"] is None

        duplicate = await _post(client, actor, first_track, _promo(), key="promo-second")
        parallel = await _post(client, actor, second_track, _promo(), key="promo-other-track")
        assert (duplicate.status_code, duplicate.json()["error"]) == (409, "run_in_progress")
        assert parallel.status_code == 202, parallel.text

        with pytest.raises(RunInProgress):
            async with run_world.factory() as session, session.begin():
                await TrackService(session, make_holds(session)).delete(
                    first_track, actor.user_id, "vex"
                )


class TestPromoWorker:
    async def test_success_writes_only_the_run_and_suggestion_is_patchable_verbatim(
        self, client: AsyncTestClient[Litestar], run_world: RunWorld
    ) -> None:
        actor = await run_world.add_actor()
        track_id = await run_world.new_track(actor)
        initial = await client.patch(
            f"{S}/tracks/{track_id}",
            headers=actor.headers,
            json={"caption": "Old caption", "story": "Old story"},
        )
        assert initial.status_code == 200, initial.text
        before = await run_world.track_row(track_id)

        response = await _post(
            client, actor, track_id, _promo(fields=["caption"]), key="success-one-field"
        )
        assert response.status_code == 202, response.text
        await run_world.drive(FakeLlm(_draft("Café, after dark", "")))
        done = (await client.get(f"{S}/runs/{response.json()['id']}", headers=actor.headers)).json()

        assert done["status"] == "succeeded"
        assert done["result_promo"] == {"caption": "Café, after dark", "story": None}
        assert done["result_text"] is None
        assert done["result_plan_version_id"] is None
        assert done["result_lyrics_version_id"] is None
        assert done["result_storyboard_id"] is None
        after = await run_world.track_row(track_id)
        assert (after.caption, after.story, after.updated_at) == (
            before.caption,
            before.story,
            before.updated_at,
        )

        both = await _post(client, actor, track_id, _promo(), key="patch-round-trip")
        assert both.status_code == 202, both.text
        await run_world.drive(FakeLlm(_draft("Café, after dark", "A story with\nline breaks.")))
        both_done = (
            await client.get(f"{S}/runs/{both.json()['id']}", headers=actor.headers)
        ).json()
        suggestion = both_done["result_promo"]
        patched = await client.patch(
            f"{S}/tracks/{track_id}",
            headers=actor.headers,
            json={"caption": suggestion["caption"], "story": suggestion["story"]},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["caption"] == suggestion["caption"]
        assert patched.json()["story"] == suggestion["story"]

    async def test_invalid_replies_fail_and_refund_once(self, run_world: RunWorld) -> None:
        actor = await run_world.add_actor()
        track_id = await run_world.new_track(actor)
        write = await run_world.submit(
            actor, track_id, request=PromoRunRequest(language="en", fields=("caption",))
        )
        await run_world.drive(FakeLlm(_draft("", ""), _draft("", ""), _draft("", "")))
        run = await run_world.run(write.run.id)
        assert (run.status, run.error_code, run.llm_calls) == ("failed", "promo_invalid", 3)
        assert run.error_detail == {
            "issues": [{"path": "caption", "code": "empty_after_normalization"}]
        }
        assert await run_world.refunds_and_debits(actor) == (1, 1)

    async def test_a_plan_run_keeps_result_promo_sql_null(self, run_world: RunWorld) -> None:
        actor = await run_world.add_actor()
        track_id = await run_world.new_track(actor)
        write = await run_world.submit(actor, track_id, request=PlanRunRequest(brief="rain"))
        await run_world.drive(FakeLlm(make_draft()))
        assert (await run_world.run(write.run.id)).status == "succeeded"
        async with run_world.factory() as session:
            result = await session.execute(
                text("SELECT result_promo IS NULL FROM studio_runs WHERE id = :id"),
                {"id": write.run.id},
            )
            assert result.scalar_one() is True
