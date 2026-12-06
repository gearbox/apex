"""Connected accounts against a real database: encryption at rest, the refresh protocol and
removal (SL-2, SL-11.1).

The account service opens its own sessions and commits them, so these tests use committed users.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from structlog.testing import capture_logs

from src.api.services.external_accounts import (
    REFRESH_SKEW_S,
    DetachedGrant,
    ExternalAccountClosure,
    LinkRefused,
    NotConnected,
    ReauthRequired,
    TokenCipherError,
)
from src.api.services.suno_link import LinkRedirect, SunoLinkService
from src.core.enums import ExternalLinkStatus, ExternalProvider
from src.core.external_providers import (
    ProviderInvalidGrantError,
    ProviderScopeInsufficientError,
    ProviderUnauthorizedError,
)
from src.core.product_registry import SYNTHARA_CONFIG
from src.core.suno_scopes import SUNO_LINK_REQUIRED_SCOPES
from src.db.models.external_account import ExternalAccountLink
from src.db.repositories.external_account import ExternalAccountLinkRepository
from src.db.repositories.user import UserRepository
from src.integrations.suno.errors import SunoUnavailable
from tests.db_locks import backend_pid, wait_until_blocked, wait_until_blocked_by
from tests.suno_support import (
    GRANTED_SCOPES,
    FakeSunoOAuth,
    InMemorySunoLinkStore,
    link,
    make_accounts,
    make_cipher,
    token_set,
)
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Coroutine
    from typing import Any
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from src.api.services.external_accounts import ExternalAccountService
    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld

SUNO = ExternalProvider.SUNO
PRODUCT = "synthara"


@pytest.fixture
async def user(hold_world: HoldWorld) -> User:
    return await hold_world.user(product_id=PRODUCT)


@pytest.fixture
def sessions(hold_world: HoldWorld) -> async_sessionmaker[AsyncSession]:
    return hold_world.factory


async def _row(
    sessions: async_sessionmaker[AsyncSession], user_id: UUID
) -> ExternalAccountLink | None:
    async with sessions() as session:
        return (
            await session.execute(
                select(ExternalAccountLink).where(ExternalAccountLink.user_id == user_id)
            )
        ).scalar_one_or_none()


async def _expire_in(
    sessions: async_sessionmaker[AsyncSession], user_id: UUID, seconds: float, now: datetime
) -> None:
    async with sessions() as session, session.begin():
        await session.execute(
            update(ExternalAccountLink)
            .where(ExternalAccountLink.user_id == user_id)
            .values(access_expires_at=now + timedelta(seconds=seconds))
        )


async def test_incomplete_grant_is_read_only_reauth_and_reconnect_restores_it(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth, required_scopes={SUNO: SUNO_LINK_REQUIRED_SCOPES})
    await link(accounts, user.id, scope="library:read download")
    before = await _row(sessions, user.id)
    assert before is not None
    calls = 0

    async def call(_token: str) -> str:
        nonlocal calls
        calls += 1
        return "unexpected"

    status = await accounts.status(user.id, PRODUCT, SUNO)
    assert status is not None and status.status is ExternalLinkStatus.REAUTH_REQUIRED
    with pytest.raises(ReauthRequired):
        await accounts.require_scope(user.id, PRODUCT, SUNO, "download")
    with pytest.raises(ReauthRequired):
        await accounts.call_with_token(user.id, PRODUCT, SUNO, call)
    after = await _row(sessions, user.id)
    assert after is not None and (after.status, after.updated_at) == ("active", before.updated_at)
    assert calls == 0 and not oauth.refreshes
    await link(accounts, user.id, scope=GRANTED_SCOPES)
    status = await accounts.status(user.id, PRODUCT, SUNO)
    assert status is not None and status.status is ExternalLinkStatus.ACTIVE
    assert await accounts.call_with_token(user.id, PRODUCT, SUNO, call) == "unexpected"


@pytest.mark.parametrize("first_unauthorized", [False, True])
async def test_scope_refusal_is_committed_and_not_retried(
    sessions: async_sessionmaker[AsyncSession], user: User, first_unauthorized: bool
) -> None:
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth, required_scopes={SUNO: SUNO_LINK_REQUIRED_SCOPES})
    await link(accounts, user.id)
    calls = 0

    async def call(_token: str) -> str:
        nonlocal calls
        calls += 1
        if first_unauthorized and calls == 1:
            raise ProviderUnauthorizedError
        raise ProviderScopeInsufficientError

    with capture_logs() as logs, pytest.raises(ReauthRequired):
        await accounts.call_with_token(user.id, PRODUCT, SUNO, call)
    row = await _row(sessions, user.id)
    assert row is not None and row.status == "reauth_required"
    assert calls == (2 if first_unauthorized else 1)
    assert len(oauth.refreshes) == (1 if first_unauthorized else 0)
    refusal_logs = [
        event for event in logs if event["event"] == "external_account.scope_insufficient"
    ]
    assert len(refusal_logs) == 1 and refusal_logs[0]["marked"] is True


async def test_late_scope_refusal_does_not_mark_the_reconnected_grant(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id)

    async def call(_token: str) -> str:
        await link(accounts, user.id, access="access-new", refresh="refresh-new")
        raise ProviderScopeInsufficientError

    with capture_logs() as logs, pytest.raises(ReauthRequired):
        await accounts.call_with_token(user.id, PRODUCT, SUNO, call)

    row = await _row(sessions, user.id)
    assert row is not None and row.status == "active"
    assert accounts.grant_of(row) == DetachedGrant(SUNO, "refresh-new")
    refusal_logs = [
        event for event in logs if event["event"] == "external_account.scope_insufficient"
    ]
    assert len(refusal_logs) == 1 and refusal_logs[0]["marked"] is False


# ---------------------------------------------------------------------------
# at rest
# ---------------------------------------------------------------------------


async def test_no_column_holds_a_token_in_the_clear(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    accounts = make_accounts(sessions, FakeSunoOAuth())
    await link(accounts, user.id, access="plain-access-9a1", refresh="plain-refresh-7c3")

    async with sessions() as session:
        raw = (
            await session.execute(
                text(
                    "SELECT access_token_enc, refresh_token_enc, "
                    "external_account_links::text AS whole "
                    "FROM external_account_links WHERE user_id = :u"
                ),
                {"u": user.id},
            )
        ).one()

    for secret in (b"plain-access-9a1", b"plain-refresh-7c3"):
        assert secret not in bytes(raw.access_token_enc)
        assert secret not in bytes(raw.refresh_token_enc)
        assert secret.decode() not in raw.whole
        assert secret.hex() not in raw.whole


async def test_a_blob_copied_to_another_users_row_does_not_decrypt(
    sessions: async_sessionmaker[AsyncSession], hold_world: HoldWorld, user: User
) -> None:
    other = await hold_world.user(product_id=PRODUCT)
    accounts = make_accounts(sessions, FakeSunoOAuth())
    await link(accounts, user.id, access="victim-access")
    await link(accounts, other.id, access="attacker-access")
    victim = await _row(sessions, user.id)
    assert victim is not None
    async with sessions() as session, session.begin():
        await session.execute(
            update(ExternalAccountLink)
            .where(ExternalAccountLink.user_id == other.id)
            .values(
                access_token_enc=victim.access_token_enc,
                refresh_token_enc=victim.refresh_token_enc,
            )
        )

    with pytest.raises(TokenCipherError):
        await accounts.valid_access_token(other.id, PRODUCT, SUNO)

    assert await accounts.valid_access_token(user.id, PRODUCT, SUNO) == "victim-access"


async def test_a_refresh_rewrites_the_row_with_the_active_key(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth()
    await link(make_accounts(sessions, oauth, cipher=make_cipher("a")), user.id, expires_in=10)
    assert (await _row(sessions, user.id)).key_id == "a"  # type: ignore[union-attr]

    rotated = make_accounts(sessions, oauth, cipher=make_cipher("b", ring=("a", "b")))
    token = await rotated.valid_access_token(user.id, PRODUCT, SUNO)

    assert token == "access-2"
    assert oauth.refreshes == ["refresh-1"]  # the old key opened the old row
    row = await _row(sessions, user.id)
    assert row is not None
    assert row.key_id == "b"
    only_new = make_accounts(sessions, oauth, cipher=make_cipher("b", ring=("b",)))
    assert await only_new.valid_access_token(user.id, PRODUCT, SUNO) == "access-2"


async def test_connecting_again_replaces_the_link_and_makes_it_active(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    accounts = make_accounts(sessions, FakeSunoOAuth(), required_scopes={})
    await link(accounts, user.id, access="first")
    first = await _row(sessions, user.id)
    assert first is not None
    async with sessions() as session, session.begin():
        await session.execute(
            update(ExternalAccountLink)
            .where(ExternalAccountLink.user_id == user.id)
            .values(status=ExternalLinkStatus.REAUTH_REQUIRED.value)
        )

    await link(accounts, user.id, access="second", scope="library:read download")

    second = await _row(sessions, user.id)
    assert second is not None
    assert (second.id, second.status) == (first.id, "active")
    assert second.scopes == "library:read download"
    assert second.created_at > first.created_at
    assert second.updated_at > first.updated_at
    assert await accounts.valid_access_token(user.id, PRODUCT, SUNO) == "second"


async def test_status_never_carries_a_token(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    accounts = make_accounts(sessions, FakeSunoOAuth())
    assert await accounts.status(user.id, PRODUCT, SUNO) is None
    await link(accounts, user.id)

    status = await accounts.status(user.id, PRODUCT, SUNO)

    assert status is not None
    assert (status.status, status.scopes) == (ExternalLinkStatus.ACTIVE, GRANTED_SCOPES)
    assert "access-1" not in repr(status)
    assert "refresh-1" not in repr(status)


async def test_marking_an_already_refused_grant_does_not_change_its_version(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    accounts = make_accounts(sessions, FakeSunoOAuth())
    await link(accounts, user.id)
    row = await _row(sessions, user.id)
    assert row is not None

    async with sessions() as session, session.begin():
        await ExternalAccountLinkRepository(session).set_status(
            user_id=user.id,
            product_id=PRODUCT,
            provider=SUNO,
            status=ExternalLinkStatus.REAUTH_REQUIRED,
        )
    refused = await _row(sessions, user.id)
    assert refused is not None

    async with sessions() as session, session.begin():
        marked = await ExternalAccountLinkRepository(session).mark_grant_reauth(
            user_id=user.id,
            product_id=PRODUCT,
            provider=SUNO,
            connected_at=row.created_at,
        )

    after = await _row(sessions, user.id)
    assert marked is False
    assert after is not None and after.updated_at == refused.updated_at


async def test_another_product_or_user_sees_no_link(
    sessions: async_sessionmaker[AsyncSession], hold_world: HoldWorld, user: User
) -> None:
    other = await hold_world.user(product_id=PRODUCT)
    accounts = make_accounts(sessions, FakeSunoOAuth())
    await link(accounts, user.id)

    for user_id, product in ((other.id, PRODUCT), (user.id, "vex")):
        assert await accounts.status(user_id, product, SUNO) is None
        with pytest.raises(NotConnected):
            await accounts.valid_access_token(user_id, product, SUNO)
        await accounts.unlink(user_id, product, SUNO)

    assert await _row(sessions, user.id) is not None


# ---------------------------------------------------------------------------
# refresh
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("remaining", "refreshes"),
    [(REFRESH_SKEW_S + 1, 0), (REFRESH_SKEW_S, 0), (REFRESH_SKEW_S - 1, 1), (-30, 1)],
    ids=["61s", "60s", "59s", "expired"],
)
async def test_a_token_is_refreshed_only_inside_the_skew(
    sessions: async_sessionmaker[AsyncSession], user: User, remaining: int, refreshes: int
) -> None:
    assert REFRESH_SKEW_S == 60
    now = datetime.now(UTC)
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth, now=lambda: now)
    await link(accounts, user.id)
    await _expire_in(sessions, user.id, remaining, now)

    token = await accounts.valid_access_token(user.id, PRODUCT, SUNO)

    assert len(oauth.refreshes) == refreshes
    assert token == ("access-2" if refreshes else "access-1")


async def test_both_new_tokens_and_the_expiry_are_stored_and_the_scope_kept(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth(refresh_scope=None)
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id, expires_in=5)

    seen: list[str] = []

    async def call(token: str) -> str:
        seen.append(token)
        return "called"

    assert await accounts.call_with_token(user.id, PRODUCT, SUNO, call) == "called"
    assert seen == ["access-2"]

    row = await _row(sessions, user.id)
    assert row is not None
    assert row.scopes == GRANTED_SCOPES  # a refresh answer without a scope keeps the stored one
    assert row.access_expires_at > datetime.now(UTC) + timedelta(seconds=800)
    await _expire_in(sessions, user.id, 5, datetime.now(UTC))
    await accounts.valid_access_token(user.id, PRODUCT, SUNO)
    assert oauth.refreshes == ["refresh-1", "refresh-2"]  # the rotated token is what is used next


async def test_a_narrowed_refresh_is_stored_but_never_reaches_the_provider(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth(refresh_scope="api:v0 library:read download offline_access")
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id)
    await _expire_in(sessions, user.id, 5, datetime.now(UTC))
    calls = 0

    async def call(_token: str) -> str:
        nonlocal calls
        calls += 1
        return "unexpected"

    with pytest.raises(ReauthRequired):
        await accounts.call_with_token(user.id, PRODUCT, SUNO, call)

    row = await _row(sessions, user.id)
    assert row is not None
    assert accounts.grant_of(row) == DetachedGrant(SUNO, "refresh-2")
    assert row.scopes == "api:v0 library:read download offline_access"
    status = await accounts.status(user.id, PRODUCT, SUNO)
    assert status is not None and status.status is ExternalLinkStatus.REAUTH_REQUIRED
    assert calls == 0


async def test_a_refresh_survives_the_callers_rollback(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    """Suno spends the old refresh token: losing the new one would disconnect the user."""
    accounts = make_accounts(sessions, FakeSunoOAuth())
    await link(accounts, user.id, expires_in=5)

    async with sessions() as caller:
        await caller.execute(
            text("UPDATE users SET display_name = 'caller-write' WHERE id = :u"), {"u": user.id}
        )
        token = await accounts.valid_access_token(user.id, PRODUCT, SUNO)
        await caller.rollback()

    assert token == "access-2"
    reread = make_accounts(sessions, FakeSunoOAuth())
    assert await reread.valid_access_token(user.id, PRODUCT, SUNO) == "access-2"


@pytest.fixture
async def watched_engine(
    test_database_url: str, db_engine: AsyncEngine
) -> AsyncGenerator[tuple[AsyncEngine, list[int]]]:
    """An engine that records the backend pid of every transaction it begins."""
    assert db_engine is not None  # the session-scoped fixture that migrates the database
    engine = create_async_engine(test_database_url, poolclass=NullPool)
    pids: list[int] = []
    event.listen(
        engine.sync_engine,
        "begin",
        lambda connection: pids.append(connection.connection.driver_connection.get_server_pid()),
    )
    try:
        yield engine, pids
    finally:
        await engine.dispose()


async def test_two_concurrent_requests_make_one_refresh_call(
    watched_engine: tuple[AsyncEngine, list[int]],
    db_engine: AsyncEngine,
    hold_world: HoldWorld,
    user: User,
) -> None:
    engine, pids = watched_engine
    gate = asyncio.Event()
    oauth = FakeSunoOAuth(gate=gate)
    await link(make_accounts(hold_world.factory, oauth), user.id, expires_in=5)
    accounts = make_accounts(async_sessionmaker(bind=engine, expire_on_commit=False), oauth)

    first = asyncio.create_task(accounts.valid_access_token(user.id, PRODUCT, SUNO))
    second: asyncio.Task[str] | None = None
    try:
        await asyncio.wait_for(oauth.entered.wait(), 10)
        holder = pids[-1]  # the first request's refresh transaction holds the row lock
        second = asyncio.create_task(accounts.valid_access_token(user.id, PRODUCT, SUNO))
        waiter = await wait_until_blocked_by(db_engine, holder)
        assert waiter != holder
        assert not second.done()
    finally:
        gate.set()
        results = await asyncio.gather(
            *(task for task in (first, second) if task is not None), return_exceptions=True
        )

    assert results == ["access-2", "access-2"]
    assert oauth.refreshes == ["refresh-1"]


async def test_force_refresh_returns_the_token_another_request_just_made(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id)
    before = await _row(sessions, user.id)
    assert before is not None

    refused_first = await accounts.force_refresh(user.id, PRODUCT, SUNO, read_at=before.updated_at)
    # A second caller that also held the old token: the row has moved since it read it.
    refused_second = await accounts.force_refresh(user.id, PRODUCT, SUNO, read_at=before.updated_at)

    assert (refused_first, refused_second) == ("access-2", "access-2")
    assert oauth.refreshes == ["refresh-1"]


async def test_a_401_forces_one_refresh_and_one_retry(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id)  # 900 s left: only the 401 can cause a refresh
    seen: list[str] = []

    async def call(token: str) -> str:
        seen.append(token)
        if len(seen) == 1:
            raise ProviderUnauthorizedError
        return "answer"

    assert await accounts.call_with_token(user.id, PRODUCT, SUNO, call) == "answer"

    assert seen == ["access-1", "access-2"]
    assert oauth.refreshes == ["refresh-1"]


async def test_a_second_401_is_reauth_required(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id)
    seen: list[str] = []

    async def call(token: str) -> str:
        seen.append(token)
        raise ProviderUnauthorizedError

    with pytest.raises(ReauthRequired) as caught:
        await accounts.call_with_token(user.id, PRODUCT, SUNO, call)

    assert (caught.value.code, caught.value.status_code) == ("suno_reauth_required", 409)
    assert seen == ["access-1", "access-2"]
    assert len(oauth.refreshes) == 1


async def test_invalid_grant_is_stored_and_reported(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth(refresh_error=ProviderInvalidGrantError())
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id, expires_in=5)

    with pytest.raises(ReauthRequired) as caught:
        await accounts.valid_access_token(user.id, PRODUCT, SUNO)

    assert caught.value.code == "suno_reauth_required"
    row = await _row(sessions, user.id)
    assert row is not None
    assert row.status == "reauth_required"
    # A stored refusal is not retried against the provider.
    with pytest.raises(ReauthRequired):
        await accounts.valid_access_token(user.id, PRODUCT, SUNO)
    assert len(oauth.refreshes) == 1


async def test_a_provider_that_cannot_answer_leaves_the_row_unchanged(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    accounts = make_accounts(sessions, FakeSunoOAuth(refresh_error=SunoUnavailable()))
    await link(accounts, user.id, expires_in=5)
    before = await _row(sessions, user.id)
    assert before is not None

    with pytest.raises(SunoUnavailable):
        await accounts.valid_access_token(user.id, PRODUCT, SUNO)

    after = await _row(sessions, user.id)
    assert after is not None
    assert (after.refresh_token_enc, after.updated_at, after.status) == (
        before.refresh_token_enc,
        before.updated_at,
        "active",
    )


async def test_without_a_link_it_is_not_connected(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    accounts = make_accounts(sessions, FakeSunoOAuth())

    with pytest.raises(NotConnected) as caught:
        await accounts.valid_access_token(user.id, PRODUCT, SUNO)

    assert (caught.value.code, caught.value.status_code) == ("suno_not_connected", 409)
    with pytest.raises(NotConnected):
        await accounts.force_refresh(user.id, PRODUCT, SUNO, read_at=datetime.now(UTC))


async def test_nothing_it_does_logs_a_token(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth)

    with capture_logs() as logs:
        await link(accounts, user.id, expires_in=5)
        await accounts.valid_access_token(user.id, PRODUCT, SUNO)
        oauth.refresh_error = ProviderInvalidGrantError()
        await _expire_in(sessions, user.id, 5, datetime.now(UTC))
        with pytest.raises(ReauthRequired):
            await accounts.valid_access_token(user.id, PRODUCT, SUNO)
        await accounts.unlink(user.id, PRODUCT, SUNO)

    text_of_logs = repr(logs)
    assert "external_account.linked" in text_of_logs
    for secret in ("access-1", "access-2", "refresh-1", "refresh-2"):
        assert secret not in text_of_logs, secret


# ---------------------------------------------------------------------------
# unlink and account closure
# ---------------------------------------------------------------------------


async def test_unlink_deletes_the_row_and_then_revokes(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    seen_at_revoke: list[ExternalAccountLink | None] = []

    async def on_revoke(_token: str) -> None:
        # A separate session sees the delete: it was committed before the provider was called.
        seen_at_revoke.append(await _row(sessions, user.id))

    oauth = FakeSunoOAuth(on_revoke=on_revoke)
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id)

    await accounts.unlink(user.id, PRODUCT, SUNO)
    await accounts.unlink(user.id, PRODUCT, SUNO)  # idempotent

    assert oauth.revoked == ["refresh-1"]
    assert seen_at_revoke == [None]
    assert await _row(sessions, user.id) is None


async def test_a_failing_revoke_still_unlinks(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    accounts = make_accounts(sessions, FakeSunoOAuth(revoke_error=RuntimeError("suno down")))
    await link(accounts, user.id)

    await accounts.unlink(user.id, PRODUCT, SUNO)

    assert await _row(sessions, user.id) is None


async def test_a_link_whose_key_left_the_ring_can_still_be_removed(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth()
    await link(make_accounts(sessions, oauth, cipher=make_cipher("a")), user.id)
    without_a = make_accounts(sessions, oauth, cipher=make_cipher("b", ring=("b",)))

    await without_a.unlink(user.id, PRODUCT, SUNO)

    assert await _row(sessions, user.id) is None
    assert oauth.revoked == []


async def test_closing_an_account_detaches_its_links_inside_the_callers_transaction(
    sessions: async_sessionmaker[AsyncSession], hold_world: HoldWorld, user: User
) -> None:
    bystander = await hold_world.user(product_id=PRODUCT)
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id)
    await link(accounts, bystander.id)

    async with sessions() as session:
        closure = ExternalAccountClosure(session, accounts)
        grants = await closure.detach(user.id)
        await session.rollback()
    assert await _row(sessions, user.id) is not None  # nothing committed on its own

    async with sessions() as session:
        closure = ExternalAccountClosure(session, accounts)
        grants = await closure.detach(user.id)
        assert oauth.revoked == []  # the provider is not called inside the transaction
        await session.commit()
        await closure.revoke(grants)

    assert oauth.revoked == ["refresh-1"]
    assert "refresh-1" not in repr(grants)
    assert await _row(sessions, user.id) is None
    assert await _row(sessions, bystander.id) is not None


async def test_closing_an_account_deletes_links_even_with_the_provider_switched_off(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    await link(make_accounts(sessions, FakeSunoOAuth()), user.id)

    async with sessions() as session:
        closure = ExternalAccountClosure(session, None)
        grants = await closure.detach(user.id)
        await session.commit()
        await closure.revoke(grants)

    assert grants == []
    assert await _row(sessions, user.id) is None


async def test_deleting_the_user_row_removes_its_links(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    await link(make_accounts(sessions, FakeSunoOAuth()), user.id)

    async with sessions() as session, session.begin():
        await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": user.id})

    assert await _row(sessions, user.id) is None


# ---------------------------------------------------------------------------
# linking against an account closure (users row -> link row)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("why", ["deactivated", "another-product", "deleted"])
async def test_an_account_that_may_hold_no_link_is_refused_and_nothing_is_written(
    sessions: async_sessionmaker[AsyncSession], user: User, why: str
) -> None:
    accounts = make_accounts(sessions, FakeSunoOAuth())
    product = "vex" if why == "another-product" else PRODUCT
    if why != "another-product":
        statement = (
            "UPDATE users SET is_active = false WHERE id = :u"
            if why == "deactivated"
            else "DELETE FROM users WHERE id = :u"
        )
        async with sessions() as session, session.begin():
            await session.execute(text(statement), {"u": user.id})

    with pytest.raises(LinkRefused) as caught:
        await link(accounts, user.id, product)

    assert (caught.value.code, caught.value.status_code) == ("suno_link_refused", 409)
    assert await _row(sessions, user.id) is None


async def test_a_refused_link_leaves_an_earlier_one_untouched(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    """Admin deactivation keeps links; a callback that lands afterwards changes nothing."""
    accounts = make_accounts(sessions, FakeSunoOAuth())
    await link(accounts, user.id)
    before = await _row(sessions, user.id)
    assert before is not None
    async with sessions() as session, session.begin():
        await UserRepository(session).soft_delete_user(user.id)

    with pytest.raises(LinkRefused):
        await link(accounts, user.id, refresh="refresh-late")

    after = await _row(sessions, user.id)
    assert after is not None
    assert (after.refresh_token_enc, after.updated_at) == (
        before.refresh_token_enc,
        before.updated_at,
    )


async def _behind_an_open_closure(
    sessions: async_sessionmaker[AsyncSession],
    db_engine: AsyncEngine,
    pids: list[int],
    accounts: ExternalAccountService,
    user_id: UUID,
    start: Callable[[], Coroutine[Any, Any, object]],
) -> object:
    """Run ``start()`` while a closure of ``user_id`` is open and has already deleted the links:
    prove that its transaction (the last one in ``pids``) waits for the closure, commit the
    closure, and give what ``start()`` returned or raised."""
    racer: asyncio.Task[object] | None = None
    try:
        async with sessions() as closing:
            holder = await backend_pid(closing)
            users = UserRepository(closing)
            await users.soft_delete_user(user_id)
            assert await ExternalAccountClosure(closing, accounts).detach(user_id) == []
            racer = asyncio.create_task(start())
            waiter = await wait_until_blocked_by(db_engine, holder)
            assert waiter == pids[-1]
            assert not racer.done()
            # Ending the sessions takes the row FOR UPDATE while the racer waits: no deadlock.
            await users.lock_user_for_session_change(user_id)
            await closing.commit()
    finally:
        racing = [] if racer is None else [racer]
        results = await asyncio.gather(*racing, return_exceptions=True)
    return results[0]


async def test_a_link_waits_for_an_open_closure_and_is_then_refused(
    watched_engine: tuple[AsyncEngine, list[int]],
    db_engine: AsyncEngine,
    hold_world: HoldWorld,
    user: User,
) -> None:
    """Closure first. The link's foreign-key lock alone would not wait for the closure: its row
    would go in after the closure had deleted the links, and survive it."""
    engine, pids = watched_engine
    oauth = FakeSunoOAuth()
    accounts = make_accounts(async_sessionmaker(bind=engine, expire_on_commit=False), oauth)

    refused = await _behind_an_open_closure(
        hold_world.factory, db_engine, pids, accounts, user.id, lambda: link(accounts, user.id)
    )

    assert isinstance(refused, LinkRefused)
    assert await _row(hold_world.factory, user.id) is None
    assert oauth.revoked == []  # the account service stored nothing; the flow revokes (below)


async def test_a_callback_that_loses_to_a_closure_revokes_its_new_grant(
    watched_engine: tuple[AsyncEngine, list[int]],
    db_engine: AsyncEngine,
    hold_world: HoldWorld,
    user: User,
) -> None:
    engine, pids = watched_engine
    oauth = FakeSunoOAuth(exchange_tokens=token_set(refresh="refresh-new"))
    accounts = make_accounts(async_sessionmaker(bind=engine, expire_on_commit=False), oauth)
    store = InMemorySunoLinkStore()
    flow = SunoLinkService(
        oauth=oauth,
        store=store,
        accounts=accounts,
        settings=hermetic_settings(app_url_synthara="https://synthara.test"),
    )
    await flow.start(user_id=user.id, product=SYNTHARA_CONFIG, return_to=None, binding="browser")
    (state,) = store.flows

    outcome = await _behind_an_open_closure(
        hold_world.factory,
        db_engine,
        pids,
        accounts,
        user.id,
        lambda: flow.complete(
            product=SYNTHARA_CONFIG, state=state, code="code", error=None, binding="browser"
        ),
    )

    assert outcome == LinkRedirect(
        url="https://synthara.test/app/studio/integrations#suno_error=account_inactive",
        connected=False,
    )
    assert oauth.revoked == ["refresh-new"]
    assert await _row(hold_world.factory, user.id) is None


async def test_a_closure_waits_for_a_link_being_written_and_then_removes_it(
    db_engine: AsyncEngine,
    hold_world: HoldWorld,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Link first: the closure's UPDATE of the user waits, so its DELETE sees the new row."""
    sessions = hold_world.factory
    about_to_write, release = asyncio.Event(), asyncio.Event()
    upsert = ExternalAccountLinkRepository.upsert

    async def held_upsert(self: ExternalAccountLinkRepository, **values: Any) -> object:
        about_to_write.set()  # the user row is locked, nothing is written yet
        await asyncio.wait_for(release.wait(), 15)
        return await upsert(self, **values)

    monkeypatch.setattr(ExternalAccountLinkRepository, "upsert", held_upsert)
    seen_at_revoke: list[ExternalAccountLink | None] = []

    async def on_revoke(_token: str) -> None:
        seen_at_revoke.append(await _row(sessions, user.id))

    oauth = FakeSunoOAuth(on_revoke=on_revoke)
    accounts = make_accounts(sessions, oauth)
    closer_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    user_updated = asyncio.Event()

    async def close_the_account() -> list[DetachedGrant]:
        async with sessions() as session:
            closer_pid.set_result(await backend_pid(session))
            users = UserRepository(session)
            await users.soft_delete_user(user.id)
            user_updated.set()
            await users.lock_user_for_session_change(user.id)
            closure = ExternalAccountClosure(session, accounts)
            grants = await closure.detach(user.id)
            assert oauth.revoked == []  # not before the commit
            await session.commit()
            await closure.revoke(grants)
            return grants

    writer = asyncio.create_task(link(accounts, user.id, refresh="refresh-late"))
    closer: asyncio.Task[list[DetachedGrant]] | None = None
    try:
        await asyncio.wait_for(about_to_write.wait(), 10)
        closer = asyncio.create_task(close_the_account())
        await wait_until_blocked(db_engine, await asyncio.wait_for(closer_pid, 10))
        # It is the UPDATE of the user that waits, not the FOR UPDATE that comes after it,
        # which would wait for the link's foreign-key lock too.
        assert not user_updated.is_set()
    finally:
        release.set()
        racing: list[asyncio.Task[Any]] = [task for task in (writer, closer) if task is not None]
        results = await asyncio.gather(*racing, return_exceptions=True)

    assert results == [None, [DetachedGrant(SUNO, "refresh-late")]]
    assert oauth.revoked == ["refresh-late"]
    assert seen_at_revoke == [None]  # the delete was committed when Suno was called
    assert await _row(sessions, user.id) is None


# ---------------------------------------------------------------------------
# connecting again: the replaced grant is revoked
# ---------------------------------------------------------------------------


async def test_connecting_again_revokes_only_the_grant_it_replaced(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    stored_at_revoke: list[DetachedGrant | None] = []

    async def on_revoke(_token: str) -> None:
        # A separate session sees the new pair: it was committed before Suno was called.
        row = await _row(sessions, user.id)
        assert row is not None
        stored_at_revoke.append(accounts.grant_of(row))

    oauth = FakeSunoOAuth(on_revoke=on_revoke)
    accounts = make_accounts(sessions, oauth)

    await link(accounts, user.id, refresh="refresh-a")
    assert oauth.revoked == []  # a first connection replaces nothing
    await link(accounts, user.id, refresh="refresh-b")
    await link(accounts, user.id, refresh="refresh-c")

    assert oauth.revoked == ["refresh-a", "refresh-b"]
    assert stored_at_revoke == [
        DetachedGrant(SUNO, "refresh-b"),
        DetachedGrant(SUNO, "refresh-c"),
    ]


async def test_a_replaced_grant_sealed_with_another_key_is_still_revoked(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    """The old token is opened with the old row's own ``key_id``."""
    oauth = FakeSunoOAuth()
    await link(make_accounts(sessions, oauth, cipher=make_cipher("a")), user.id, refresh="by-a")

    await link(
        make_accounts(sessions, oauth, cipher=make_cipher("b", ring=("a", "b"))),
        user.id,
        refresh="by-b",
    )

    assert oauth.revoked == ["by-a"]


async def test_a_replaced_grant_whose_key_left_the_ring_is_replaced_all_the_same(
    sessions: async_sessionmaker[AsyncSession], user: User
) -> None:
    oauth = FakeSunoOAuth()
    await link(make_accounts(sessions, oauth, cipher=make_cipher("a")), user.id)
    without_a = make_accounts(sessions, oauth, cipher=make_cipher("b", ring=("b",)))

    await link(without_a, user.id, access="new-access")

    assert oauth.revoked == []
    assert await without_a.valid_access_token(user.id, PRODUCT, SUNO) == "new-access"


async def test_two_first_connections_at_once_revoke_the_grant_that_is_overwritten(
    watched_engine: tuple[AsyncEngine, list[int]],
    db_engine: AsyncEngine,
    hold_world: HoldWorld,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither finds a row to lock, and share locks on the user do not serialize them."""
    engine, pids = watched_engine
    oauth = FakeSunoOAuth()
    accounts = make_accounts(async_sessionmaker(bind=engine, expire_on_commit=False), oauth)
    inserted, release = asyncio.Event(), asyncio.Event()
    upsert = ExternalAccountLinkRepository.upsert

    async def hold_the_first(self: ExternalAccountLinkRepository, **values: Any) -> object:
        previous = await upsert(self, **values)
        if not inserted.is_set():
            inserted.set()  # written, not committed
            await asyncio.wait_for(release.wait(), 15)
        return previous

    monkeypatch.setattr(ExternalAccountLinkRepository, "upsert", hold_the_first)
    first = asyncio.create_task(link(accounts, user.id, refresh="refresh-first"))
    second: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(inserted.wait(), 10)
        holder = pids[-1]
        second = asyncio.create_task(link(accounts, user.id, refresh="refresh-second"))
        waiter = await wait_until_blocked_by(db_engine, holder)
        assert waiter == pids[-1] != holder
    finally:
        release.set()
        results = await asyncio.gather(
            *(task for task in (first, second) if task is not None), return_exceptions=True
        )

    assert results == [None, None]
    assert oauth.revoked == ["refresh-first"]
    row = await _row(hold_world.factory, user.id)
    assert row is not None
    assert accounts.grant_of(row) == DetachedGrant(SUNO, "refresh-second")


async def test_a_link_disconnected_while_it_is_being_replaced_is_inserted_again(
    sessions: async_sessionmaker[AsyncSession], user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row goes between the insert that conflicted with it and the read of it."""
    oauth = FakeSunoOAuth()
    accounts = make_accounts(sessions, oauth)
    await link(accounts, user.id, refresh="refresh-gone")
    lock = ExternalAccountLinkRepository.lock

    async def disconnected_first(self: ExternalAccountLinkRepository, **owner: Any) -> object:
        monkeypatch.setattr(ExternalAccountLinkRepository, "lock", lock)
        async with sessions() as other, other.begin():
            await ExternalAccountLinkRepository(other).delete(**owner)
        return await lock(self, **owner)

    monkeypatch.setattr(ExternalAccountLinkRepository, "lock", disconnected_first)

    await link(accounts, user.id, refresh="refresh-new")

    row = await _row(sessions, user.id)
    assert row is not None
    assert accounts.grant_of(row) == DetachedGrant(SUNO, "refresh-new")
    assert oauth.revoked == []  # whoever disconnected revokes what they removed
