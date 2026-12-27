"""The sign-up bonus against PostgreSQL: once, at the current amount, within the daily limit."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator  # noqa: TC003 - pytest reads it
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas.ops_events import OpsEventType, SignupBonusHeldOpsPayload
from src.api.services.billing import BillingService
from src.api.services.email_verification import EmailVerificationService
from src.api.services.signup_bonus import DEFAULT_DAILY_LIMIT, SignupBonusService
from src.core.enums import SignupBonusStatus, TransactionType
from src.core.inbox_key import inbox_key
from src.core.uid import new_id
from src.db.models import AdminAuditLog, SignupBonus, SignupBonusSettings, TokenTransaction, User
from src.db.models.billing import TokenAccount
from src.db.repositories.auth_tokens import AuthTokenRepository
from tests.db_locks import backend_pid, wait_until_blocked
from tests.revocation_support import make_session_termination_factory_noop

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

PRODUCT = "signup-bonus-test"


class World:
    """Committed rows of a product of its own, so other tests and the seed don't count."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.ops = MagicMock()
        self.ops.publish = AsyncMock()
        self.service = SignupBonusService(billing=BillingService(), ops_event_bus=self.ops)

    def session(self) -> AsyncSession:
        return AsyncSession(bind=self.engine, expire_on_commit=False)

    async def configure(self, tokens: int, daily_limit: int = 100) -> None:
        async with self.session() as session, session.begin():
            row = await session.get(SignupBonusSettings, PRODUCT)
            if row is None:
                session.add(
                    SignupBonusSettings(product_id=PRODUCT, tokens=tokens, daily_limit=daily_limit)
                )
            else:
                row.tokens, row.daily_limit = tokens, daily_limit

    async def user(
        self, email: str | None = None, *, verified: bool = True, is_active: bool = True
    ) -> User:
        user = User(
            id=new_id(),
            email=email or f"{uuid4().hex}@example.com",
            password_hash="x",
            product_id=PRODUCT,
            is_active=is_active,
            email_verified_at=datetime.now(UTC) if verified else None,
        )
        async with self.session() as session, session.begin():
            session.add(user)
        return user

    async def grant(self, user: User) -> int | None:
        async with self.session() as session, session.begin():
            granted = await self.service.grant(user, session=session)
        return granted.tokens if granted is not None else None

    async def balance(self, user_id: UUID) -> int:
        async with self.session() as session:
            return (
                await session.execute(
                    select(func.coalesce(func.sum(TokenTransaction.amount), 0))
                    .join(TokenAccount, TokenAccount.id == TokenTransaction.account_id)
                    .where(TokenAccount.user_id == user_id)
                )
            ).scalar_one()

    async def bonus(self, user_id: UUID) -> SignupBonus | None:
        async with self.session() as session:
            return (
                await session.execute(select(SignupBonus).where(SignupBonus.user_id == user_id))
            ).scalar_one_or_none()

    def alerts(self) -> list[Any]:
        return [call.kwargs for call in self.ops.publish.await_args_list]


@pytest.fixture
async def world(db_engine: AsyncEngine) -> AsyncGenerator[World]:
    yield World(db_engine)
    # The ledger refuses deletes (append-only trigger), so its rows and accounts stay; the
    # product id keeps them away from every other test.
    async with AsyncSession(bind=db_engine) as session, session.begin():
        await session.execute(delete(SignupBonus).where(SignupBonus.product_id == PRODUCT))
        await session.execute(
            delete(SignupBonusSettings).where(SignupBonusSettings.product_id == PRODUCT)
        )


async def test_a_verified_user_gets_the_current_amount(world: World) -> None:
    await world.configure(300)
    early = await world.user()
    assert await world.grant(early) == 300

    await world.configure(200)
    later = await world.user()
    assert await world.grant(later) == 200

    assert await world.balance(early.id) == 300
    assert await world.balance(later.id) == 200


async def test_the_ledger_row_names_the_bonus(world: World) -> None:
    await world.configure(300)
    user = await world.user()

    async with world.session() as session, session.begin():
        granted = await world.service.grant(user, session=session)

    assert granted is not None
    assert granted.event is not None
    assert list(granted.event.user_ids) == [user.id]
    assert (granted.event.balance, granted.event.delta) == (300, 300)
    bonus = await world.bonus(user.id)
    assert bonus is not None
    async with world.session() as session:
        txn = (
            await session.execute(
                select(TokenTransaction)
                .join(TokenAccount, TokenAccount.id == TokenTransaction.account_id)
                .where(TokenAccount.user_id == user.id)
            )
        ).scalar_one()
    assert txn.transaction_type == TransactionType.SIGNUP_BONUS.value
    assert txn.product_id == PRODUCT
    assert txn.metadata_ == {"signup_bonus_id": str(bonus.id)}


@pytest.mark.parametrize("configured", [False, True], ids=["no_row", "zero"])
async def test_no_bonus_leaves_no_trace(world: World, configured: bool) -> None:
    if configured:
        await world.configure(0)
    user = await world.user()

    assert await world.grant(user) is None

    assert await world.bonus(user.id) is None
    assert await world.balance(user.id) == 0


async def test_an_unverified_user_is_refused(world: World) -> None:
    await world.configure(300)
    user = await world.user(verified=False)

    with pytest.raises(ValueError, match="verified"):
        await world.grant(user)


async def test_a_second_call_pays_nothing(world: World) -> None:
    await world.configure(300)
    user = await world.user()

    assert await world.grant(user) == 300
    assert await world.grant(user) is None

    assert await world.balance(user.id) == 300


async def test_a_closed_account_or_an_alias_does_not_earn_a_second_bonus(world: World) -> None:
    await world.configure(300)
    name = uuid4().hex
    first = await world.user(f"{name}@gmail.com")
    assert await world.grant(first) == 300
    async with world.session() as session, session.begin():
        await session.execute(update(User).where(User.id == first.id).values(is_active=False))

    same_address = await world.user(f"{name}@gmail.com")
    alias = await world.user(f"{name[:4]}.{name[4:]}+again@googlemail.com")

    assert await world.grant(same_address) is None
    assert await world.grant(alias) is None
    assert await world.balance(alias.id) == 0


async def test_the_same_inbox_on_another_product_is_independent(world: World) -> None:
    await world.configure(300)
    user = await world.user()
    async with world.session() as session, session.begin():
        elsewhere = await world.user()
        session.add(
            SignupBonus(
                id=new_id(),
                user_id=elsewhere.id,
                product_id="another-product",
                inbox_key=inbox_key(user.email),
                tokens=1,
                status=SignupBonusStatus.HELD.value,
                created_at=datetime.now(UTC),
            )
        )
    try:
        assert await world.grant(user) == 300
    finally:
        async with world.session() as session, session.begin():
            await session.execute(
                delete(SignupBonus).where(SignupBonus.product_id == "another-product")
            )


async def test_over_the_limit_bonuses_are_held_with_one_alert(world: World) -> None:
    await world.configure(300, daily_limit=1)
    users = [await world.user() for _ in range(3)]

    assert [await world.grant(user) for user in users] == [300, None, None]

    held = await world.bonus(users[1].id)
    assert held is not None
    assert (held.status, held.tokens, held.granted_at) == ("held", 300, None)
    assert await world.balance(users[1].id) == 0
    assert world.alerts() == [
        {
            "event_type": OpsEventType.SIGNUP_BONUS_HELD,
            "product_id": PRODUCT,
            "payload": SignupBonusHeldOpsPayload(daily_limit=1),
        }
    ]


async def test_the_limit_counts_a_rolling_day(world: World) -> None:
    await world.configure(300, daily_limit=1)
    assert await world.grant(await world.user()) == 300
    async with world.session() as session, session.begin():
        await session.execute(
            update(SignupBonus)
            .where(SignupBonus.product_id == PRODUCT)
            .values(created_at=datetime.now(UTC) - timedelta(hours=24, seconds=1))
        )

    assert await world.grant(await world.user()) == 300


async def test_releasing_pays_the_promised_amount_once(world: World) -> None:
    await world.configure(300, daily_limit=1)
    users = [await world.user() for _ in range(3)]
    for user in users:
        await world.grant(user)
    await world.configure(100, daily_limit=1)
    async with world.session() as session, session.begin():
        await session.execute(update(User).where(User.id == users[2].id).values(is_active=False))

    async def release() -> tuple[int, int, int]:
        async with world.session() as session, session.begin():
            result = await world.service.release_held(
                PRODUCT, actor_id=users[0].id, session=session
            )
        return result.released, result.held, len(result.events)

    assert await release() == (1, 0, 1)
    assert await release() == (0, 0, 0)

    assert await world.balance(users[1].id) == 300
    assert await world.balance(users[2].id) == 0, "a closed account gets nothing"
    released = await world.bonus(users[1].id)
    assert released is not None
    assert released.granted_at is not None


async def test_releasing_a_backlog_does_not_hold_todays_users(world: World) -> None:
    """The limit counts the day a bonus was earned, not the day it was released."""
    await world.configure(300, daily_limit=1)
    old = [await world.user() for _ in range(2)]
    assert [await world.grant(user) for user in old] == [300, None]
    async with world.session() as session, session.begin():
        await session.execute(
            update(SignupBonus)
            .where(SignupBonus.product_id == PRODUCT)
            .values(created_at=datetime.now(UTC) - timedelta(days=2))
        )
        await world.service.release_held(PRODUCT, actor_id=old[0].id, session=session)

    assert await world.balance(old[1].id) == 300
    assert await world.grant(await world.user()) == 300


async def test_configure_audits_real_changes_only(world: World) -> None:
    admin = await world.user()

    async def configure(tokens: int | None, daily_limit: int | None) -> tuple[int, int]:
        async with world.session() as session, session.begin():
            overview = await world.service.configure(
                PRODUCT,
                tokens=tokens,
                daily_limit=daily_limit,
                actor_id=admin.id,
                session=session,
            )
        return overview.tokens, overview.daily_limit

    assert await configure(300, None) == (300, DEFAULT_DAILY_LIMIT)
    assert await configure(300, None) == (300, DEFAULT_DAILY_LIMIT)
    assert await configure(None, 50) == (300, 50)

    async with world.session() as session:
        details = (
            await session.scalars(
                select(AdminAuditLog.detail)
                .where(AdminAuditLog.actor_id == admin.id)
                .order_by(AdminAuditLog.id)
            )
        ).all()
    assert [json.loads(detail) for detail in details] == [
        {"tokens": {"from": 0, "to": 300}, "daily_limit": {"from": 100, "to": 100}},
        {"tokens": {"from": 300, "to": 300}, "daily_limit": {"from": 100, "to": 50}},
    ]


async def test_the_overview_adds_up(world: World) -> None:
    await world.configure(300, daily_limit=2)
    for _ in range(2):
        await world.grant(await world.user())
    await world.grant(await world.user())

    async with world.session() as session:
        overview = await world.service.overview(PRODUCT, session=session)

    totals = overview.totals
    assert (totals.granted, totals.granted_tokens) == (2, 600)
    assert (totals.granted_recently, totals.held) == (2, 1)


async def _race(world: World, second: User, first: User) -> tuple[int | None, int | None]:
    """Grant ``first`` and hold its transaction open until ``second`` really waits for it."""
    pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def grant_second() -> int | None:
        async with world.session() as session, session.begin():
            pid.set_result(await backend_pid(session))
            granted = await world.service.grant(second, session=session)
        return granted.tokens if granted is not None else None

    async with world.session() as session, session.begin():
        granted = await world.service.grant(first, session=session)
        task = asyncio.create_task(grant_second())
        try:
            await wait_until_blocked(world.engine, await pid)
        except BaseException:
            task.cancel()
            raise
    return granted.tokens if granted is not None else None, await task


async def test_two_users_racing_for_the_last_bonus(world: World) -> None:
    await world.configure(300, daily_limit=1)

    assert await _race(world, await world.user(), await world.user()) == (300, None)


async def test_two_requests_verifying_one_user(world: World) -> None:
    await world.configure(300)
    user = await world.user()

    assert await _race(world, user, user) == (300, None)
    assert await world.balance(user.id) == 300


async def test_two_first_changes_keep_both_values(world: World) -> None:
    """No row exists yet, so there is nothing for ``FOR UPDATE`` alone to lock."""
    admin = await world.user()
    pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def change(session: AsyncSession, tokens: int | None, daily_limit: int | None) -> None:
        await world.service.configure(
            PRODUCT, tokens=tokens, daily_limit=daily_limit, actor_id=admin.id, session=session
        )

    async def change_the_limit() -> None:
        async with world.session() as session, session.begin():
            pid.set_result(await backend_pid(session))
            await change(session, None, 50)

    async with world.session() as session, session.begin():
        await change(session, 300, None)
        task = asyncio.create_task(change_the_limit())
        try:
            await wait_until_blocked(world.engine, await pid)
        except BaseException:
            task.cancel()
            raise
    await task

    async with world.session() as session:
        overview = await world.service.overview(PRODUCT, session=session)
    assert (overview.tokens, overview.daily_limit) == (300, 50)


async def test_a_change_of_the_amount_applies_to_a_waiting_request(world: World) -> None:
    """The amount is read after the lock, never from before the admin's commit."""
    await world.configure(300)
    user = await world.user()
    admin = await world.user()
    pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def grant() -> int | None:
        async with world.session() as session, session.begin():
            # Keep the row referenced: the session would otherwise forget the old amount.
            loaded = await session.get(SignupBonusSettings, PRODUCT)
            assert loaded is not None
            assert loaded.tokens == 300
            pid.set_result(await backend_pid(session))
            granted = await world.service.grant(user, session=session)
            assert loaded.tokens == 100
        return granted.tokens if granted is not None else None

    async with world.session() as session, session.begin():
        await world.service.configure(
            PRODUCT, tokens=100, daily_limit=None, actor_id=admin.id, session=session
        )
        task = asyncio.create_task(grant())
        try:
            await wait_until_blocked(world.engine, await pid)
        except BaseException:
            task.cancel()
            raise

    assert await task == 100


# The paths that verify an email


def _emails(world: World) -> EmailVerificationService:
    return EmailVerificationService(
        email_service=MagicMock(),
        app_url_for=lambda _slug: "https://app.test",
        brand_for=lambda _slug: "Synthara",
        session_termination_factory=make_session_termination_factory_noop(),
        signup_bonus=world.service,
    )


async def test_the_verification_link_pays_the_bonus(world: World) -> None:
    await world.configure(300)
    user = await world.user(verified=False)
    async with world.session() as session, session.begin():
        token = await AuthTokenRepository(session).create_verification_token(user.id)

    async with world.session() as session, session.begin():
        verified = await _emails(world).verify_email(token, session=session)

    assert verified.bonus is not None
    assert verified.bonus.tokens == 300
    assert await world.balance(user.id) == 300


async def test_an_old_verification_link_does_not_pay_an_already_verified_user(
    world: World,
) -> None:
    await world.configure(300)
    user = await world.user(verified=True)
    async with world.session() as session, session.begin():
        token = await AuthTokenRepository(session).create_verification_token(user.id)

    async with world.session() as session, session.begin():
        verified = await _emails(world).verify_email(token, session=session)

    assert verified.bonus is None
    assert await world.bonus(user.id) is None
    assert await world.balance(user.id) == 0


async def test_a_password_reset_pays_only_when_it_is_the_first_proof(world: World) -> None:
    await world.configure(300)
    fresh = await world.user(verified=False)
    known = await world.user(verified=True)

    for user in (fresh, known):
        async with world.session() as session, session.begin():
            token = await AuthTokenRepository(session).create_reset_token(user.id)
        async with world.session() as session, session.begin():
            await _emails(world).reset_password(token, "a-new-password", session=session)

    assert await world.balance(fresh.id) == 300
    assert await world.balance(known.id) == 0


async def test_a_rolled_back_verification_pays_nothing(world: World) -> None:
    await world.configure(300)
    user = await world.user(verified=False)
    async with world.session() as session, session.begin():
        token = await AuthTokenRepository(session).create_verification_token(user.id)

    async with world.session() as session:
        await _emails(world).verify_email(token, session=session)
        await session.rollback()

    assert await world.bonus(user.id) is None
    assert await world.balance(user.id) == 0
