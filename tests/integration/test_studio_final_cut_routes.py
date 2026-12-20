"""The final-cut routes behind the real guards and handlers (S4c)."""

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
from src.api.routes.studio_final_cuts import StudioFinalCutController
from src.api.services.billing_errors import InsufficientBalanceError
from src.api.services.studio_final_cuts.request import StudioFinalCutService  # noqa: TC001
from tests.library_holds_support import bearer, build_app

if TYPE_CHECKING:
    from tests.studio_final_cut_support import CutWorld

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def client(
    cut_world: CutWorld, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncTestClient[Litestar]]:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True, suno_link_active=True),
    )

    def provide_service(session: AsyncSession) -> StudioFinalCutService:
        return cut_world.service(session)

    app = build_app(
        cut_world.sessions(),
        [StudioFinalCutController],
        extra_dependencies={
            "studio_final_cut_service": Provide(provide_service, sync_to_thread=False)
        },
        extra_exception_handlers={InsufficientBalanceError: insufficient_balance_handler},
    )
    async with AsyncTestClient(app=app) as test_client:
        yield test_client


def _headers(user_id: object, key: str | None = None) -> dict[str, str]:
    headers = bearer(user_id)  # type: ignore[arg-type]
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _board(world: CutWorld) -> str:
    return f"/v1/studio/storyboards/{world.storyboard_id}"


async def test_every_route_is_authenticated(
    client: AsyncTestClient[Litestar], cut_world: CutWorld
) -> None:
    for method, path in (
        ("get", f"{_board(cut_world)}/final-cut/quote"),
        ("post", f"{_board(cut_world)}/final-cuts"),
        ("get", f"/v1/studio/audio/{cut_world.audio_id}/final-cuts"),
        ("get", f"/v1/studio/final-cuts/{uuid4()}"),
        ("delete", f"/v1/studio/final-cuts/{uuid4()}"),
    ):
        response = await getattr(client, method)(path)
        assert response.status_code == 401, (method, path)


async def test_the_routes_answer_404_when_the_studio_is_off(
    client: AsyncTestClient[Litestar], cut_world: CutWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=False, suno_link_active=False),
    )
    response = await client.get(
        f"{_board(cut_world)}/final-cut/quote", headers=_headers(cut_world.user_id)
    )
    assert response.status_code == 404


async def test_quote_request_replay_list_read_and_delete(
    client: AsyncTestClient[Litestar], cut_world: CutWorld
) -> None:
    owner = cut_world.user_id
    refused = await client.post(
        f"{_board(cut_world)}/final-cuts",
        headers=_headers(owner, "early"),
        json={"expected_tokens": 1},
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"] == "final_cut_not_ready"
    assert [shot["reason"] for shot in refused.json()["detail"]["shots"]] == ["no_pick"] * 4

    await cut_world.ready()
    quote = await client.get(f"{_board(cut_world)}/final-cut/quote", headers=_headers(owner))
    assert quote.status_code == 200, quote.text
    body = quote.json()
    assert (body["ready"], body["problems"], body["price_tokens"]) == (True, [], 1)
    assert (body["resolution"], body["width"], body["height"]) == ("720p", 1280, 720)
    sized = await client.get(
        f"{_board(cut_world)}/final-cut/quote?resolution=480p", headers=_headers(owner)
    )
    assert sized.json()["width"] == 854

    url = f"{_board(cut_world)}/final-cuts"
    no_key = await client.post(url, headers=_headers(owner), json={"expected_tokens": 1})
    assert (no_key.status_code, no_key.json()["error"]) == (400, "idempotency_key_required")
    for body_ in ({"expected_tokens": -1}, {"expected_tokens": 1, "extra": True}, {}):
        bad = await client.post(url, headers=_headers(owner, "bad"), json=body_)
        assert bad.status_code == 400, (body_, bad.text)
    with capture_logs() as logs:
        changed = await client.post(
            url, headers=_headers(owner, "price"), json={"expected_tokens": 9}
        )
    assert (changed.status_code, changed.json()["error"]) == (409, "quote_changed")
    price_logs = [entry for entry in logs if entry["event"] == "studio.price.quote_changed"]
    assert len(price_logs) == 1
    assert {key: price_logs[0][key] for key in ("surface", "expected", "actual")} == {
        "surface": "final_cut",
        "expected": 9,
        "actual": 1,
    }

    first = await client.post(url, headers=_headers(owner, "one"), json={"expected_tokens": 1})
    assert first.status_code == 202, first.text
    cut = first.json()
    assert (cut["status"], cut["video"], cut["error_code"], cut["shot_count"]) == (
        "queued",
        None,
        None,
        4,
    )
    replay = await client.post(url, headers=_headers(owner, "one"), json={"expected_tokens": 1})
    assert (replay.status_code, replay.json()["id"]) == (200, cut["id"])
    deduplicated = await client.post(
        url, headers=_headers(owner, "two"), json={"expected_tokens": 1}
    )
    assert (deduplicated.status_code, deduplicated.json()["id"]) == (200, cut["id"])
    conflict = await client.post(
        url,
        headers=_headers(owner, "one"),
        json={"expected_tokens": 1, "resolution": "480p"},
    )
    assert (conflict.status_code, conflict.json()["error"]) == (409, "idempotency_conflict")

    listed = await client.get(
        f"/v1/studio/audio/{cut_world.audio_id}/final-cuts", headers=_headers(owner)
    )
    assert [item["id"] for item in listed.json()["final_cuts"]] == [cut["id"]]
    read = await client.get(f"/v1/studio/final-cuts/{cut['id']}", headers=_headers(owner))
    assert read.json() == cut
    busy = await client.delete(f"/v1/studio/final-cuts/{cut['id']}", headers=_headers(owner))
    assert (busy.status_code, busy.json()["error"]) == (409, "final_cut_in_progress")

    failed = cut_world.assembler()
    claimed = await failed.claim()
    assert claimed is not None
    cut_world.storage.objects.clear()  # every input is gone: the assembly fails at once
    await failed.assemble(claimed)
    gone = await client.delete(f"/v1/studio/final-cuts/{cut['id']}", headers=_headers(owner))
    assert gone.status_code == 204, gone.text
    missing = await client.get(f"/v1/studio/final-cuts/{cut['id']}", headers=_headers(owner))
    assert (missing.status_code, missing.json()["error"]) == (404, "final_cut_not_found")


async def test_final_cut_routes_are_owner_scoped(
    client: AsyncTestClient[Litestar], cut_world: CutWorld
) -> None:
    await cut_world.ready()
    cut_id = (await cut_world.request()).row.id
    stranger = (await cut_world.takes.hold.user()).id
    for method, path, code in (
        ("get", f"{_board(cut_world)}/final-cut/quote", "storyboard_not_found"),
        ("get", f"/v1/studio/audio/{cut_world.audio_id}/final-cuts", "audio_version_not_found"),
        ("get", f"/v1/studio/final-cuts/{cut_id}", "final_cut_not_found"),
        ("delete", f"/v1/studio/final-cuts/{cut_id}", "final_cut_not_found"),
    ):
        response = await getattr(client, method)(path, headers=_headers(stranger))
        assert (response.status_code, response.json()["error"]) == (404, code), path

    posted = await client.post(
        f"{_board(cut_world)}/final-cuts",
        headers=_headers(stranger, "theirs"),
        json={"expected_tokens": 1},
    )

    assert (posted.status_code, posted.json()["error"]) == (404, "storyboard_not_found")
    assert [cut.id for cut in await cut_world.cuts()] == [cut_id]
