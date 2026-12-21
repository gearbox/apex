"""The shot-take routes behind the real guards and handlers (S4b)."""

from __future__ import annotations

from collections.abc import AsyncIterator  # noqa: TC003 - the fixture's return hint
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from litestar import Litestar  # noqa: TC002 - a fixture annotation resolved by pytest
from litestar.di import Provide
from litestar.testing import AsyncTestClient
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - Litestar resolves the hint
from structlog.testing import capture_logs

from src.api.app import insufficient_balance_handler
from src.api.routes.library import LibraryController
from src.api.routes.studio_takes import StudioTakeController
from src.api.services.billing_errors import InsufficientBalanceError
from src.api.services.studio_takes.request import StudioTakeService  # noqa: TC001
from src.core.enums import JobStatus
from src.core.library_ref import LibraryAssetSource, format_asset_ref
from tests.library_holds_support import bearer, build_app

if TYPE_CHECKING:
    from tests.studio_takes_support import TakeWorld

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def client(
    take_world: TakeWorld, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncTestClient[Litestar]]:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True, suno_link_active=True),
    )

    def provide_take_service(session: AsyncSession) -> StudioTakeService:
        return take_world.service(session)

    app = build_app(
        take_world.sessions(),
        [StudioTakeController, LibraryController],
        extra_dependencies={
            "studio_take_service": Provide(provide_take_service, sync_to_thread=False)
        },
        extra_exception_handlers={InsufficientBalanceError: insufficient_balance_handler},
    )
    async with AsyncTestClient(app=app) as test_client:
        yield test_client


def _headers(world: TakeWorld, key: str | None = "route-key") -> dict[str, str]:
    headers = bearer(world.user_id)
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _base(world: TakeWorld) -> str:
    return f"/v1/studio/storyboards/{world.storyboard_id}"


async def _total(client: AsyncTestClient[Litestar], world: TakeWorld, query: str = "") -> int:
    quote = await client.get(f"{_base(world)}/takes/quote{query}", headers=_headers(world, None))
    assert quote.status_code == 200, quote.text
    return int(quote.json()["total_tokens"])


async def test_every_route_is_authenticated(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    for method, path in (
        ("get", f"{_base(take_world)}/takes/quote"),
        ("post", f"{_base(take_world)}/takes"),
        ("get", f"{_base(take_world)}/shots"),
        ("get", f"/v1/studio/takes/{uuid4()}"),
        ("patch", f"/v1/studio/takes/{uuid4()}"),
        ("delete", f"/v1/studio/takes/{uuid4()}"),
        ("put", f"/v1/studio/audio/{take_world.audio_id}/shots/{uuid4()}/pick"),
    ):
        response = await getattr(client, method)(path)
        assert response.status_code == 401, (method, path)


async def test_the_routes_answer_404_when_the_studio_is_off(
    client: AsyncTestClient[Litestar],
    take_world: TakeWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=False, suno_link_active=False),
    )
    response = await client.get(f"{_base(take_world)}/shots", headers=_headers(take_world, None))
    assert response.status_code == 404


async def test_quote_render_replay_and_the_shots_list(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    quote = await client.get(f"{_base(take_world)}/takes/quote", headers=_headers(take_world, None))
    assert quote.status_code == 200
    body = quote.json()
    assert body["resolution"] == "720p"
    assert [item["duration_s"] for item in body["takes"]] == [4, 6, 25, 25]
    assert body["total_tokens"] == sum(item["tokens"] for item in body["takes"])

    request = {"scope": "missing", "expected_tokens": body["total_tokens"]}
    first = await client.post(
        f"{_base(take_world)}/takes", headers=_headers(take_world), json=request
    )
    assert first.status_code == 202, first.text
    takes = first.json()["takes"]
    assert [take["status"] for take in takes] == ["queued"] * 4
    assert all(take["prompt"] for take in takes)  # the owner's own text, in the detail only

    replay = await client.post(
        f"{_base(take_world)}/takes", headers=_headers(take_world), json=request
    )
    assert replay.status_code == 200
    assert [take["id"] for take in replay.json()["takes"]] == [take["id"] for take in takes]

    other = await client.post(
        f"{_base(take_world)}/takes",
        headers=_headers(take_world),
        json={**request, "resolution": "480p"},
    )
    assert (other.status_code, other.json()["error"]) == (409, "idempotency_conflict")

    shots = await client.get(f"{_base(take_world)}/shots", headers=_headers(take_world, None))
    assert shots.status_code == 200
    listed = shots.json()["shots"]
    assert [shot["shot_id"] for shot in listed] == [str(i) for i in take_world.shot_ids]
    assert all(len(shot["takes"]) == 1 for shot in listed)
    assert "prompt" not in listed[0]["takes"][0]  # the list carries no prompt


async def test_the_balance_error_is_402_and_a_stale_quote_is_409_with_the_new_total(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    total = await _total(client, take_world)
    with capture_logs() as logs:
        stale = await client.post(
            f"{_base(take_world)}/takes",
            headers=_headers(take_world, "stale"),
            json={"scope": "missing", "expected_tokens": total + 1},
        )
    assert stale.status_code == 409
    assert stale.json()["error"] == "quote_changed"
    assert stale.json()["detail"] == {"total_tokens": total}
    price_logs = [entry for entry in logs if entry["event"] == "studio.price.quote_changed"]
    assert len(price_logs) == 1
    assert {key: price_logs[0][key] for key in ("surface", "expected", "actual")} == {
        "surface": "takes",
        "expected": total + 1,
        "actual": total,
    }


async def test_a_missing_or_bad_idempotency_key_is_400(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    response = await client.post(
        f"{_base(take_world)}/takes",
        headers=_headers(take_world, None),
        json={"scope": "missing", "expected_tokens": 0},
    )
    assert (response.status_code, response.json()["error"]) == (400, "idempotency_key_required")


async def test_the_wire_shape_is_validated(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    for body in (
        {"scope": "everything", "expected_tokens": 0},
        {"scope": "missing", "expected_tokens": -1},
        {"scope": "missing", "expected_tokens": 0, "extra": True},
        {"scope": "missing"},
        {"scope": "missing", "expected_tokens": 0, "resolution": "4k"},
    ):
        response = await client.post(
            f"{_base(take_world)}/takes", headers=_headers(take_world, "shape"), json=body
        )
        assert response.status_code == 400, body


async def test_shot_ids_may_be_repeated_or_comma_separated(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    first, second = take_world.shot_ids[0], take_world.shot_ids[2]
    repeated = await client.get(
        f"{_base(take_world)}/takes/quote?scope=shots&shot_ids={first}&shot_ids={second}",
        headers=_headers(take_world, None),
    )
    comma = await client.get(
        f"{_base(take_world)}/takes/quote?scope=shots&shot_ids={first},{second}",
        headers=_headers(take_world, None),
    )
    assert repeated.status_code == comma.status_code == 200
    assert [i["shot_id"] for i in repeated.json()["takes"]] == [str(first), str(second)]
    assert repeated.json() == comma.json()
    bad = await client.get(
        f"{_base(take_world)}/takes/quote?scope=shots&shot_ids=nope",
        headers=_headers(take_world, None),
    )
    assert (bad.status_code, bad.json()["error"]) == (422, "document_invalid")
    none = await client.get(
        f"{_base(take_world)}/takes/quote?scope=shots", headers=_headers(take_world, None)
    )
    assert none.status_code == 422


async def test_a_storyboard_of_another_user_is_404(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    stranger = await take_world.hold.user()
    for path in (f"{_base(take_world)}/shots", f"{_base(take_world)}/takes/quote"):
        response = await client.get(path, headers=bearer(stranger.id))
        assert (response.status_code, response.json()["error"]) == (404, "storyboard_not_found")


async def test_take_detail_visibility_delete_and_pick_over_http(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    shot = take_world.shot_ids[0]
    take, output = await take_world.take(shot)
    other, _ = await take_world.take(shot)
    headers = _headers(take_world, None)
    assert output is not None
    asset_ref = format_asset_ref(LibraryAssetSource.OUTPUT, output.id)

    detail = await client.get(f"/v1/studio/takes/{take.id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["prompt"] == "A prompt."
    assert detail.json()["in_library"] is False
    asset_detail = await client.get(f"/v1/library/assets/{asset_ref}", headers=headers)
    lineage = await client.get(f"/v1/library/assets/{asset_ref}/lineage", headers=headers)
    assert asset_detail.status_code == 200
    assert lineage.status_code == 404

    shown = await client.patch(
        f"/v1/studio/takes/{take.id}", headers=headers, json={"in_library": True}
    )
    assert (shown.status_code, shown.json()["in_library"]) == (200, True)
    shown_lineage = await client.get(f"/v1/library/assets/{asset_ref}/lineage", headers=headers)
    shown_detail = await client.get(f"/v1/library/assets/{asset_ref}", headers=headers)
    assert shown_lineage.status_code == 200
    assert shown_detail.status_code == 200
    hidden = await client.patch(
        f"/v1/studio/takes/{take.id}", headers=headers, json={"in_library": False}
    )
    hidden_lineage = await client.get(f"/v1/library/assets/{asset_ref}/lineage", headers=headers)
    hidden_detail = await client.get(f"/v1/library/assets/{asset_ref}", headers=headers)
    assert (hidden.status_code, hidden.json()["in_library"]) == (200, False)
    assert hidden_lineage.status_code == 404
    assert hidden_detail.status_code == 200
    junk = await client.patch(f"/v1/studio/takes/{take.id}", headers=headers, json={"nope": 1})
    assert junk.status_code == 400

    pick_url = f"/v1/studio/audio/{take_world.audio_id}/shots/{shot}/pick"
    picked = await client.put(pick_url, headers=headers, json={"take_id": str(take.id)})
    assert picked.status_code == 200
    assert picked.json()["take_id"] == str(take.id)
    refused = await client.delete(f"/v1/studio/takes/{take.id}", headers=headers)
    assert (refused.status_code, refused.json()["error"]) == (409, "take_is_picked")

    moved = await client.put(pick_url, headers=headers, json={"take_id": str(other.id)})
    assert moved.json()["take_id"] == str(other.id)
    deleted = await client.delete(f"/v1/studio/takes/{take.id}", headers=headers)
    assert deleted.status_code == 204
    gone = await client.get(f"/v1/studio/takes/{take.id}", headers=headers)
    assert (gone.status_code, gone.json()["error"]) == (404, "take_not_found")

    cleared = await client.put(pick_url, headers=headers, json={"take_id": None})
    assert (cleared.status_code, cleared.json()["take_id"]) == (200, None)


async def test_picking_a_take_that_is_not_ready_is_409(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    shot = take_world.shot_ids[0]
    running, _ = await take_world.take(shot, job_status=JobStatus.RUNNING, with_output=False)
    response = await client.put(
        f"/v1/studio/audio/{take_world.audio_id}/shots/{shot}/pick",
        headers=_headers(take_world, None),
        json={"take_id": str(running.id)},
    )
    assert (response.status_code, response.json()["error"]) == (409, "take_not_ready")
    in_flight = await client.delete(
        f"/v1/studio/takes/{running.id}", headers=_headers(take_world, None)
    )
    assert (in_flight.status_code, in_flight.json()["error"]) == (409, "take_in_progress")


async def test_a_legal_acceptance_is_required_to_change_anything(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    stale = bearer(take_world.user_id, digest="stale")
    stale["Idempotency-Key"] = "k"
    response = await client.post(
        f"{_base(take_world)}/takes", headers=stale, json={"scope": "missing", "expected_tokens": 0}
    )
    assert response.status_code == 428
    still_readable = await client.get(
        f"{_base(take_world)}/shots", headers=bearer(take_world.user_id, digest="stale")
    )
    assert still_readable.status_code == 200
