"""Studio take jobs stay readable by ID but out of the user's jobs history by default."""

from __future__ import annotations

from collections.abc import AsyncIterator  # noqa: TC003 - fixture return hint
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from litestar import Litestar  # noqa: TC002 - a fixture annotation resolved by pytest
from litestar.di import Provide
from litestar.testing import AsyncTestClient
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - Litestar resolves the DI hint

from src.api.routes.jobs import UnifiedJobController
from src.api.routes.studio_takes import StudioTakeController
from src.api.services.studio_takes.request import StudioTakeService  # noqa: TC001
from src.api.services.unified_jobs import UnifiedJobService
from src.core.enums import GenerationType, JobStatus, Provider
from src.core.uid import new_id
from src.db.repositories.job import JobRepository
from tests.library_holds_support import bearer, build_app
from tests.studio_takes_support import PRODUCT, SubmitterRig, TakeWorld

if TYPE_CHECKING:
    from uuid import UUID

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def rig(take_world: TakeWorld) -> AsyncIterator[SubmitterRig]:
    rig = await SubmitterRig.create(take_world)
    try:
        yield rig
    finally:
        await rig.close()


@pytest.fixture
async def client(
    take_world: TakeWorld,
    rig: SubmitterRig,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncTestClient[Litestar]]:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True, suno_link_active=True),
    )

    def provide_take_service(session: AsyncSession) -> StudioTakeService:
        return take_world.service(session)

    def provide_job_service() -> UnifiedJobService:
        return UnifiedJobService(providers={Provider.ALIBABA: rig.provider})  # type: ignore[dict-item]

    app = build_app(
        take_world.sessions(),
        [UnifiedJobController, StudioTakeController],
        extra_dependencies={
            "studio_take_service": Provide(provide_take_service, sync_to_thread=False),
            "unified_job_service": Provide(provide_job_service, sync_to_thread=False),
        },
    )
    async with AsyncTestClient(app=app) as test_client:
        yield test_client


async def test_take_job_is_hidden_from_history_but_owner_can_read_and_toggle_it(
    client: AsyncTestClient[Litestar], take_world: TakeWorld, rig: SubmitterRig
) -> None:
    (take,) = await rig.queue(None, take_world.shot_ids[0])
    await rig.submitter.tick()
    submitted = (await rig.rows())[take.id]
    assert submitted.job_id is not None
    assert submitted.status == "submitted"

    headers = bearer(take_world.user_id)
    page = await client.get("/v1/jobs/", headers=headers)
    assert page.status_code == 200, page.text
    assert str(submitted.job_id) not in {item["id"] for item in page.json()["items"]}

    detail = await client.get(f"/v1/jobs/{submitted.job_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["id"] == str(submitted.job_id)

    shown = await client.patch(
        f"/v1/studio/takes/{take.id}", headers=headers, json={"in_library": True}
    )
    assert shown.status_code == 200, shown.text
    page = await client.get("/v1/jobs/", headers=headers)
    assert str(submitted.job_id) in {item["id"] for item in page.json()["items"]}

    hidden = await client.patch(
        f"/v1/studio/takes/{take.id}", headers=headers, json={"in_library": False}
    )
    assert hidden.status_code == 200, hidden.text
    page = await client.get("/v1/jobs/", headers=headers)
    assert str(submitted.job_id) not in {item["id"] for item in page.json()["items"]}


async def test_hidden_rows_do_not_shift_history_cursor_pages(
    client: AsyncTestClient[Litestar], take_world: TakeWorld
) -> None:
    base_time = datetime.now(UTC)
    visible_ids: list[UUID] = []
    async with take_world.sessions()() as session:
        repository = JobRepository(session)
        for index, hidden in enumerate((False, True, False, True, False, True)):
            job = await repository.create(
                id=new_id(),
                user_id=take_world.user_id,
                name=f"History {index}",
                prompt="p",
                product_id=PRODUCT,
                generation_type=GenerationType.T2V,
                status=JobStatus.COMPLETED,
                provider=Provider.ALIBABA,
            )
            job.hidden_from_library = hidden
            job.created_at = base_time - timedelta(seconds=index)
            if not hidden:
                visible_ids.append(job.id)
        await session.commit()

    headers = bearer(take_world.user_id)
    first = await client.get("/v1/jobs/?limit=2", headers=headers)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert [item["id"] for item in first_body["items"]] == [str(i) for i in visible_ids[:2]]
    assert first_body["has_more"] is True

    second = await client.get(
        "/v1/jobs/", headers=headers, params={"limit": 2, "cursor": first_body["next_cursor"]}
    )
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert [item["id"] for item in second_body["items"]] == [str(visible_ids[2])]
    assert second_body["has_more"] is False
    assert second_body["next_cursor"] is None
