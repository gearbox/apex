"""The library leaves out the outputs of a job flagged ``hidden_from_library`` (S4b-4).

The flag is generic: the library does not know who sets it (the studio hides its takes). A direct
read of the output by its owner is unaffected, and counts agree with the listing.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from src.core.library_ref import LibraryAssetSource
from src.db.models.storage import GenerationJob, GenerationOutput
from src.db.models.user import User
from src.db.repositories.library import LibraryRepository
from src.db.repositories.output import OutputRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

JobFactory = Callable[..., Coroutine[Any, Any, GenerationJob]]
UserFactory = Callable[..., Coroutine[Any, Any, User]]


async def _output(
    session: AsyncSession,
    user: User,
    job: GenerationJob,
    *,
    created_at: datetime | None = None,
) -> GenerationOutput:
    output_id = uuid4()
    output = GenerationOutput(
        id=output_id,
        user_id=user.id,
        job_id=job.id,
        storage_key=f"users/{user.id}/outputs/{job.id}/{output_id}.mp4",
        content_type="video/mp4",
        size_bytes=1000,
        format="mp4",
        output_index=0,
        expires_at=datetime.now(UTC) + timedelta(days=7),
        is_thumbnail=False,
        product_id=user.product_id,
    )
    if created_at is not None:
        output.created_at = created_at
    session.add(output)
    await session.flush()
    return output


async def _hide(session: AsyncSession, job: GenerationJob, *, hidden: bool = True) -> None:
    job.hidden_from_library = hidden
    await session.flush()


async def _user(make_user: UserFactory) -> User:
    return await make_user(email=f"hide-{uuid4().hex[:8]}@example.com")


async def test_a_hidden_jobs_output_is_not_listed_and_is_again_once_shown(
    db_session: AsyncSession, make_user: UserFactory, make_job: JobFactory
) -> None:
    user = await _user(make_user)
    job = await make_job(user=user, status="completed", generation_type="t2v")
    output = await _output(db_session, user, job)
    repo = LibraryRepository(db_session)

    await _hide(db_session, job)
    hidden = await repo.list_assets(user.id, user.product_id, limit=20)
    assert output.id not in {row.id for row in hidden}

    await _hide(db_session, job, hidden=False)
    shown = await repo.list_assets(user.id, user.product_id, limit=20)
    assert output.id in {row.id for row in shown}


async def test_paging_across_a_hidden_job_has_no_gaps_and_no_duplicates(
    db_session: AsyncSession, make_user: UserFactory, make_job: JobFactory
) -> None:
    user = await _user(make_user)
    now = datetime.now(UTC)
    visible: list[GenerationOutput] = []
    for index in range(6):
        job = await make_job(user=user, status="completed", generation_type="t2v")
        output = await _output(db_session, user, job, created_at=now - timedelta(minutes=index))
        if index in (1, 4):
            await _hide(db_session, job)
        else:
            visible.append(output)
    repo = LibraryRepository(db_session)

    first = await repo.list_assets(user.id, user.product_id, limit=2)
    page = list(first[:2])
    assert len(first) == 3  # the extra row says there is more: only visible rows count
    last = page[-1]
    second = await repo.list_assets(
        user.id,
        user.product_id,
        limit=2,
        cursor=(last.created_at, last.source.value, last.id),
    )
    seen = [row.id for row in page] + [row.id for row in second]
    assert seen == [output.id for output in visible]
    assert len(second) == 2  # exactly the two that remain: no hidden row padded the page


async def test_the_owners_direct_read_of_a_hidden_output_still_works(
    db_session: AsyncSession, make_user: UserFactory, make_job: JobFactory
) -> None:
    user = await _user(make_user)
    job = await make_job(user=user, status="completed", generation_type="t2v")
    output = await _output(db_session, user, job)
    await _hide(db_session, job)

    read = await OutputRepository(db_session).get(output.id, user_id=user.id)
    assert read is not None
    assert read.id == output.id
    group = await LibraryRepository(db_session).get_group_job(job.id, user.id, user.product_id)
    assert group is not None


async def test_descendant_lists_and_counts_agree_with_the_listing(
    db_session: AsyncSession, make_user: UserFactory, make_job: JobFactory
) -> None:
    """A hidden job that remixed an asset is neither counted nor listed as its descendant."""
    user = await _user(make_user)
    source_job = await make_job(user=user, status="completed", generation_type="t2v")
    source = await _output(db_session, user, source_job)
    repo = LibraryRepository(db_session)

    shown_job = await make_job(user=user, status="completed", generation_type="t2v")
    hidden_job = await make_job(user=user, status="completed", generation_type="t2v")
    for child in (shown_job, hidden_job):
        child.source_output_id = source.id
    shown_output = await _output(db_session, user, shown_job)
    await _output(db_session, user, hidden_job)
    await _hide(db_session, hidden_job)

    jobs, _ = await repo.count_descendants(LibraryAssetSource.OUTPUT, source.id)
    listed = await repo.list_output_descendants(
        LibraryAssetSource.OUTPUT, source.id, user_id=user.id, product_id=user.product_id, limit=10
    )
    assert jobs == 1
    assert [row.id for row in listed] == [shown_output.id]
