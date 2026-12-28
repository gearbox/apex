"""Erasing closed accounts against PostgreSQL: everything of theirs goes, nothing else does."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from litestar.exceptions import ValidationException
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from src.api.routes.admin import validate_and_patch_user
from src.api.schemas.admin import AdminPatchUserRequest
from src.api.services.account_erasure import AccountErasureService, ErasureResult
from src.api.services.gpu_session.cleanup_worker import OrphanedTunnelCleanupWorker
from src.api.services.storage.exceptions import StorageDeleteError
from src.cli.account_erasure import pending, set_hold
from src.core.config import Settings
from src.core.constants import SYSTEM_USER_ID
from src.core.enums import (
    TERMINAL_GPU_SESSION_STATUSES,
    LegalAcceptanceSource,
    LegalAction,
    LegalDocumentType,
)
from src.core.uid import new_id
from src.db.models.admin import AdminAuditLog
from src.db.models.base import Base
from src.db.models.billing import (
    Organization,
    Payment,
    PricingRule,
    TokenAccount,
    TokenTransaction,
)
from src.db.models.feedback import FeedbackReport
from src.db.models.gpu_session import GpuSession
from src.db.models.legal import LegalAcceptance
from src.db.models.signup_bonus import SignupBonusSettings
from src.db.models.storage import GenerationJob
from src.db.models.user import User
from src.db.repositories.gpu_session import GpuSessionRepository
from src.db.repositories.user import UserRepository
from tests.integration.test_signup_bonus import PRODUCT as BONUS_PRODUCT
from tests.integration.test_signup_bonus import World as BonusWorld
from tests.integration.test_signup_bonus import world as bonus_world  # noqa: F401 - pytest fixture

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tests.library_holds_support import HoldWorld
    from tests.studio_final_cut_support import CutWorld

_DELAY_DAYS = 14


class _Files:
    """Records whose files were deleted; can fail for one user or act in between."""

    def __init__(
        self,
        *,
        fail_for: UUID | None = None,
        error: Exception | None = None,
        then: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.deleted: list[UUID] = []
        self._fail_for, self._then = fail_for, then
        self._error = error or StorageDeleteError("R2 is down")

    async def delete_user_files(self, user_id: UUID) -> int:
        if user_id == self._fail_for:
            raise self._error
        self.deleted.append(user_id)
        if self._then is not None:
            await self._then()
        return 1


async def _close(
    factory: async_sessionmaker[AsyncSession], user_id: UUID, *, days_ago: float = _DELAY_DAYS + 1
) -> None:
    async with factory.begin() as session:
        await UserRepository(session).soft_delete_user(user_id)
        await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(closed_at=datetime.now(UTC) - timedelta(days=days_ago))
        )


async def _run(factory: async_sessionmaker[AsyncSession], files: _Files) -> ErasureResult:
    return await AccountErasureService(
        session_factory=factory, files=files, delay_days=_DELAY_DAYS
    ).run()


async def _rows_of(factory: async_sessionmaker[AsyncSession], user_id: UUID) -> dict[str, int]:
    """Rows that still name the user, in every table that has a ``user_id`` (and ``users``)."""
    found: dict[str, int] = {}
    async with factory() as session:
        for table in Base.metadata.tables.values():
            column = table.c.id if table.name == "users" else table.c.get("user_id")
            if column is None:
                continue
            query = select(func.count()).select_from(table).where(column == user_id)
            if count := (await session.execute(query)).scalar_one():
                found[table.name] = count
    return found


async def _exists(factory: async_sessionmaker[AsyncSession], user_id: UUID) -> bool:
    return "users" in await _rows_of(factory, user_id)


async def test_an_account_with_a_whole_studio_and_a_ledger_leaves_nothing(
    cut_world: CutWorld, hold_world: HoldWorld
) -> None:
    """A song with audio, storyboard, picked takes that hold their files, a paid-for final cut."""
    factory, user_id = cut_world.sessions(), cut_world.user_id
    await cut_world.ready()
    await cut_world.request()
    report_id = new_id()
    async with factory.begin() as session:
        account = (
            await session.execute(select(TokenAccount.id).where(TokenAccount.user_id == user_id))
        ).scalar_one()
        debit = (
            await session.execute(
                select(TokenTransaction.id).where(TokenTransaction.account_id == account).limit(1)
            )
        ).scalar_one()
        # The world's user also wrote its price list, which only staff do.
        await session.execute(
            update(PricingRule)
            .where(PricingRule.created_by == user_id)
            .values(created_by=SYSTEM_USER_ID)
        )
        # What a paid generation and an ended GPU session look like: both pin the ledger.
        await session.execute(
            update(GenerationJob)
            .where(GenerationJob.user_id == user_id)
            .values(debit_transaction_id=debit)
        )
        session.add_all(
            [
                GpuSession(
                    id=uuid4(),
                    user_id=user_id,
                    product_id="vex",
                    bundle_name="b",
                    model_type="aisha-image",
                    status="stopped",
                    account_id=account,
                ),
                LegalAcceptance(
                    id=new_id(),
                    user_id=user_id,
                    product_id="vex",
                    doc_type=LegalDocumentType.TERMS,
                    version=datetime.now(UTC).date(),
                    action=LegalAction.ACCEPT,
                    source=LegalAcceptanceSource.SIGNUP,
                    content_sha256="0" * 64,
                    ip_address="203.0.113.7",
                ),
                FeedbackReport(
                    id=report_id,
                    product_id="vex",
                    user_id=user_id,
                    category="bug",
                    message="It broke.",
                ),
            ]
        )
    neighbour = await hold_world.user()
    await hold_world.upload(neighbour)
    before = await _rows_of(factory, user_id)
    neighbours_rows = await _rows_of(factory, neighbour.id)
    await _close(factory, user_id)

    result = await _run(factory, files := _Files())

    assert len(before) > 12, "the subject has rows in many tables"
    assert result == ErasureResult(erased=1, failed=0)
    assert files.deleted == [user_id]
    assert await _rows_of(factory, user_id) == {}
    assert await _rows_of(factory, neighbour.id) == neighbours_rows
    async with factory.begin() as session:
        ledger = select(func.count()).where(TokenTransaction.account_id == account)
        assert (await session.execute(ledger)).scalar_one() == 0
        report = await session.get_one(FeedbackReport, report_id)
        assert (report.message, report.user_id) == ("It broke.", None)
        await session.delete(report)


async def test_only_accounts_their_owner_closed_long_enough_ago_are_erased(
    hold_world: HoldWorld,
) -> None:
    active, recent, by_admin, held, due = [await hold_world.user() for _ in range(5)]
    await _close(hold_world.factory, recent.id, days_ago=_DELAY_DAYS - 0.1)
    await _close(hold_world.factory, held.id)
    await _close(hold_world.factory, due.id)
    async with hold_world.factory.begin() as session:
        await session.execute(update(User).where(User.id == by_admin.id).values(is_active=False))
        assert await set_hold(session, held.id, "court order")

    result = await _run(hold_world.factory, files := _Files())

    assert result == ErasureResult(erased=1, failed=0)
    assert files.deleted == [due.id]
    for kept in (active, recent, by_admin, held):
        assert await _exists(hold_world.factory, kept.id)
    async with hold_world.factory.begin() as session:
        await session.execute(delete(AdminAuditLog).where(AdminAuditLog.target_user_id == held.id))


@pytest.mark.parametrize("error", [StorageDeleteError("R2 is down"), OSError("no route to host")])
async def test_a_failure_keeps_the_account_for_the_next_run_and_spares_the_others(
    hold_world: HoldWorld, error: Exception
) -> None:
    unlucky, other = await hold_world.user(), await hold_world.user()
    await _close(hold_world.factory, unlucky.id, days_ago=_DELAY_DAYS + 2)
    await _close(hold_world.factory, other.id)

    first = await _run(hold_world.factory, _Files(fail_for=unlucky.id, error=error))

    assert first == ErasureResult(erased=1, failed=1)
    assert await _exists(hold_world.factory, unlucky.id)
    assert await _run(hold_world.factory, _Files()) == ErasureResult(erased=1, failed=0)
    assert not await _exists(hold_world.factory, unlucky.id)


async def test_a_hold_placed_while_the_files_go_still_saves_the_rows(
    hold_world: HoldWorld,
) -> None:
    user = await hold_world.user()
    await _close(hold_world.factory, user.id)

    async def hold() -> None:
        async with hold_world.factory.begin() as session:
            await session.execute(
                update(User).where(User.id == user.id).values(erasure_hold_reason="x")
            )

    assert await _run(hold_world.factory, _Files(then=hold)) == ErasureResult(erased=0, failed=0)
    assert await _exists(hold_world.factory, user.id)


async def test_a_running_gpu_session_blocks_before_anything_is_deleted(
    hold_world: HoldWorld,
) -> None:
    user = await hold_world.user()
    async with hold_world.factory.begin() as session:
        session.add(
            GpuSession(
                id=uuid4(),
                user_id=user.id,
                product_id="vex",
                bundle_name="b",
                model_type="aisha-image",
                status="active",
            )
        )
    await _close(hold_world.factory, user.id)

    result = await _run(hold_world.factory, files := _Files())

    assert (result, files.deleted) == (ErasureResult(erased=0, failed=1), [])
    assert (await _rows_of(hold_world.factory, user.id))["gpu_sessions"] == 1


def _ended_gpu_session(
    user_id: UUID, *, created_days_ago: float, stopped_days_ago: float
) -> GpuSession:
    """A stopped session whose teardown failed: nothing confirms that its instance is gone."""
    now = datetime.now(UTC)
    return GpuSession(
        id=uuid4(),
        user_id=user_id,
        product_id="vex",
        bundle_name="b",
        model_type="aisha-image",
        status="stopped",
        vastai_instance_id=4711,
        created_at=now - timedelta(days=created_days_ago),
        stopped_at=now - timedelta(days=stopped_days_ago),
    )


async def test_an_instance_nobody_confirmed_destroyed_blocks_until_the_sweep_destroys_it(
    hold_world: HoldWorld,
) -> None:
    """The row holds the only copy of the instance id, and the sweep must still look at it."""
    user = await hold_world.user()
    async with hold_world.factory.begin() as session:
        session.add(_ended_gpu_session(user.id, created_days_ago=40, stopped_days_ago=40))
    await _close(hold_world.factory, user.id)

    blocked = await _run(hold_world.factory, files := _Files())

    assert (blocked, files.deleted) == (ErasureResult(erased=0, failed=1), [])

    vastai = AsyncMock()
    await OrphanedTunnelCleanupWorker(
        session_factory=hold_world.factory,
        cf_client=AsyncMock(),
        vastai_client=vastai,
        settings=Settings(),
        redis_client_factory=MagicMock(),
    )._sweep_instances()

    vastai.destroy_instance.assert_any_await(4711)
    assert await _run(hold_world.factory, _Files()) == ErasureResult(erased=1, failed=0)


async def test_the_instance_sweep_looks_at_recently_ended_sessions_and_all_of_closed_accounts(
    hold_world: HoldWorld,
) -> None:
    open_account, closed = await hold_world.user(), await hold_world.user()
    long_run = _ended_gpu_session(open_account.id, created_days_ago=5, stopped_days_ago=0.5)
    forgotten = _ended_gpu_session(open_account.id, created_days_ago=5, stopped_days_ago=4)
    of_closed = _ended_gpu_session(closed.id, created_days_ago=5, stopped_days_ago=4)
    async with hold_world.factory.begin() as session:
        session.add_all([long_run, forgotten, of_closed])
    await _close(hold_world.factory, closed.id, days_ago=0)
    now = datetime.now(UTC)

    async with hold_world.factory() as session:
        found = await GpuSessionRepository(session).list_orphaned_instance_candidates(
            terminal_statuses=tuple(TERMINAL_GPU_SESSION_STATUSES),
            stopped_before=now - timedelta(minutes=5),
            ended_after=now - timedelta(days=1),
        )

    mine = {long_run.id, forgotten.id, of_closed.id}
    assert {row.id for row in found} & mine == {long_run.id, of_closed.id}


async def test_payments_refuse_the_erasure_and_the_log_says_which_constraint(
    hold_world: HoldWorld,
) -> None:
    user, account_id = await hold_world.user(), new_id()
    async with hold_world.factory.begin() as session:
        session.add(
            TokenAccount(id=account_id, user_id=user.id, account_type="personal", product_id="vex")
        )
        await session.flush()
        session.add(
            Payment(
                id=(payment_id := new_id()),
                account_id=account_id,
                payment_provider="nowpayments",
                external_id=uuid4().hex,
                amount_usd=10,
                tokens_granted=1000,
                currency="usd",
                status="completed",
                product_id="vex",
                created_by=user.id,
            )
        )
    await _close(hold_world.factory, user.id)

    with capture_logs() as logs:
        result = await _run(hold_world.factory, _Files())

    assert result == ErasureResult(erased=0, failed=1)
    assert await _exists(hold_world.factory, user.id)
    (blocked,) = [entry for entry in logs if entry["event"] == "account_erasure.blocked"]
    assert blocked["constraint"] in {"payments_account_id_fkey", "payments_created_by_fkey"}
    assert user.email not in str(logs)
    async with hold_world.factory.begin() as session:
        await session.execute(delete(Payment).where(Payment.id == payment_id))


async def test_an_organizations_ledger_survives_a_member_without_naming_them(
    hold_world: HoldWorld,
) -> None:
    owner, member = await hold_world.user(), await hold_world.user()
    org_id, account_id, transaction_id = new_id(), new_id(), new_id()
    async with hold_world.factory.begin() as session:
        session.add(
            Organization(
                id=org_id, name="Org", slug=uuid4().hex, owner_id=owner.id, product_id="vex"
            )
        )
        await session.flush()
        session.add(
            TokenAccount(
                id=account_id, organization_id=org_id, account_type="enterprise", product_id="vex"
            )
        )
        await session.flush()
        session.add(
            TokenTransaction(
                id=transaction_id,
                account_id=account_id,
                transaction_type="debit",
                amount=-5,
                balance_after=0,
                product_id="vex",
                created_by=member.id,
            )
        )
    await _close(hold_world.factory, member.id)
    await _close(hold_world.factory, owner.id)

    result = await _run(hold_world.factory, _Files())

    # The owner's organization refuses: it is a workspace other people may use.
    assert result == ErasureResult(erased=1, failed=1)
    assert not await _exists(hold_world.factory, member.id)
    assert await _exists(hold_world.factory, owner.id)
    async with hold_world.factory.begin() as session:
        transaction = await session.get_one(TokenTransaction, transaction_id)
        assert (transaction.amount, transaction.created_by) == (-5, None)
        await session.execute(text("SET LOCAL session_replication_role = 'replica'"))
        await session.delete(transaction)
        await session.flush()
        await session.execute(text("SET LOCAL session_replication_role = 'origin'"))
        await session.execute(delete(Organization).where(Organization.id == org_id))


@pytest.mark.parametrize("case", ["no_setting", "not_closed", "someone_else", "amount_too"])
async def test_the_ledger_stays_immutable_outside_an_erasure(
    hold_world: HoldWorld, case: str
) -> None:
    """The trigger's exception covers a closed user's own rows and nothing more."""
    user, other = await hold_world.user(), await hold_world.user()
    account_id, transaction_id = new_id(), new_id()
    async with hold_world.factory.begin() as session:
        session.add(
            TokenAccount(id=account_id, user_id=user.id, account_type="personal", product_id="vex")
        )
        await session.flush()
        session.add(
            TokenTransaction(
                id=transaction_id,
                account_id=account_id,
                transaction_type="credit",
                amount=5,
                balance_after=5,
                product_id="vex",
                created_by=user.id,
            )
        )
    if case != "not_closed":
        await _close(hold_world.factory, user.id)
        await _close(hold_world.factory, other.id)
    named = {"no_setting": "", "someone_else": str(other.id)}.get(case, str(user.id))
    row = TokenTransaction.id == transaction_id
    statement = (
        update(TokenTransaction).where(row).values(created_by=None, amount=500)
        if case == "amount_too"
        else delete(TokenTransaction).where(row)
    )

    async with hold_world.factory() as session:
        await session.execute(select(func.set_config("apex.erasing_user", named, True)))
        with pytest.raises(DBAPIError, match="token_transactions rows are immutable"):
            await session.execute(statement)

    # Clean up the way production does.
    if case == "not_closed":
        await _close(hold_world.factory, user.id)
    assert (await _run(hold_world.factory, _Files())).failed == 0
    assert not await _exists(hold_world.factory, user.id)


async def test_closing_records_the_first_date_and_a_closed_account_cannot_just_be_reactivated(
    hold_world: HoldWorld,
) -> None:
    user = await hold_world.user()
    async with hold_world.factory.begin() as session:
        closed = await UserRepository(session).soft_delete_user(user.id)
        assert closed is not None
        first = closed.closed_at
    async with hold_world.factory.begin() as session:
        again = await UserRepository(session).soft_delete_user(user.id)
        assert again is not None
        assert first is not None
        assert again.closed_at == first

    reactivate = update(User).where(User.id == user.id).values(is_active=True)
    async with hold_world.factory() as session:
        with pytest.raises(IntegrityError, match="ck_users_closed_is_inactive"):
            await session.execute(reactivate)


async def test_an_admin_can_reactivate_what_an_admin_deactivated_but_not_a_closed_account(
    hold_world: HoldWorld,
) -> None:
    closed, deactivated = await hold_world.user(), await hold_world.user()
    await _close(hold_world.factory, closed.id)

    async def patch(user_id: UUID, *, is_active: bool) -> User:
        async with hold_world.factory.begin() as session:
            return await validate_and_patch_user(
                admin_user_id=SYSTEM_USER_ID,
                user_id=user_id,
                data=AdminPatchUserRequest(is_active=is_active),
                session=session,
            )

    with pytest.raises(ValidationException, match="owner closed this account"):
        await patch(closed.id, is_active=True)
    await patch(deactivated.id, is_active=False)
    assert (await patch(deactivated.id, is_active=True)).is_active


async def test_a_user_an_admin_deactivated_cannot_have_the_account_erased_by_closing_it(
    hold_world: HoldWorld,
) -> None:
    """The admin's deactivation doesn't revoke the access token, so the request can still come."""
    user = await hold_world.user()
    async with hold_world.factory.begin() as session:
        await session.execute(update(User).where(User.id == user.id).values(is_active=False))

    async with hold_world.factory.begin() as session:
        still = await UserRepository(session).soft_delete_user(user.id)

    assert still is not None
    assert (still.is_active, still.closed_at) == (False, None)


async def test_the_sign_up_bonus_goes_with_the_account_and_the_inbox_can_earn_again(
    bonus_world: BonusWorld,  # noqa: F811
) -> None:
    factory = async_sessionmaker(bonus_world.engine, expire_on_commit=False)
    await bonus_world.configure(300, daily_limit=1)
    paid, waiting = await bonus_world.user("me@example.com"), await bonus_world.user()
    assert [await bonus_world.grant(user) for user in (paid, waiting)] == [300, None]
    async with factory.begin() as session:
        settings = await session.get_one(SignupBonusSettings, BONUS_PRODUCT)
        settings.updated_by = paid.id
    for user in (paid, waiting):
        await _close(factory, user.id)
    returned = await bonus_world.user("me+again@example.com")
    assert await bonus_world.grant(returned) is None, "closed, not erased: the inbox is still used"

    assert await _run(factory, _Files()) == ErasureResult(erased=2, failed=0)

    assert [await _rows_of(factory, user.id) for user in (paid, waiting)] == [{}, {}]
    async with factory() as session:
        settings = await session.get_one(SignupBonusSettings, BONUS_PRODUCT)
        assert (settings.tokens, settings.updated_by) == (300, None)
    assert await bonus_world.grant(returned) == 300


async def test_the_cli_holds_releases_lists_and_leaves_an_audit_trail(
    hold_world: HoldWorld,
) -> None:
    user = await hold_world.user()
    await _close(hold_world.factory, user.id)

    async with hold_world.factory.begin() as session:
        assert await set_hold(session, user.id, "police request")
        listed = {row[0]: row[2] for row in await pending(session)}
        assert listed[user.id] == "police request"
        assert await set_hold(session, user.id, None)
        assert not await set_hold(session, uuid4(), "nobody")
        query = select(AdminAuditLog).where(AdminAuditLog.target_user_id == user.id)
        actions = [entry.action for entry in (await session.execute(query)).scalars()]
        assert sorted(actions) == ["erasure.hold", "erasure.release"]
        await session.execute(delete(AdminAuditLog).where(AdminAuditLog.target_user_id == user.id))

    assert await _run(hold_world.factory, _Files()) == ErasureResult(erased=1, failed=0)
