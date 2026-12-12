"""The authorization server over the real repository and PostgreSQL."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api.services.token_revocation import TokenRevocationService
from src.core.enums import McpGrantRevokedReason
from src.core.uid import new_id
from src.db.models.mcp_oauth import McpOAuthClient, McpOAuthGrant, McpOAuthToken
from src.db.models.user import User
from src.db.repositories.mcp_oauth import McpOAuthRepository
from src.db.repositories.user import UserRepository
from src.oauth_server import OAuthError, RefreshReused
from src.workers.mcp_oauth_sweep import McpOAuthSweepWorker
from tests.db_locks import backend_pid, wait_until_blocked
from tests.mcp_support import McpFlow
from tests.oauth_server_fakes import FakeClock, MemoryCodes, MemoryPending
from tests.revocation_support import FakeRedis, make_session_termination

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession


@pytest_asyncio.fixture
async def flow(db_session: AsyncSession, make_user: Any) -> McpFlow:
    user = await make_user(email=f"mcp-{uuid4().hex[:12]}@example.com", product_id="synthara")
    return McpFlow(db_session, user.id)


async def _count(session: AsyncSession, model: type[Any], *where: Any) -> int:
    query = select(func.count()).select_from(model).where(*where)
    return (await session.execute(query)).scalar_one()


async def test_connecting_stores_digests_only(flow: McpFlow) -> None:
    client_id = await flow.register()

    tokens = await flow.connect(client_id)

    stored = set((await flow.session.execute(select(McpOAuthToken.token_hash))).scalars())
    assert len(stored) == 2
    assert not stored & {tokens.access_token, tokens.refresh_token}
    context = await flow.authenticate(tokens.access_token)
    assert context is not None
    assert (context.subject, context.client_id, context.scope) == (
        str(flow.user_id),
        client_id,
        "studio:read",
    )


async def test_refresh_reuse_revokes_grant(flow: McpFlow) -> None:
    client_id = await flow.register()
    first = await flow.connect(client_id)
    issued_until = (await flow.grant(first.grant_id)).refresh_expires_at
    flow.clock.advance(timedelta(minutes=30))

    second = await flow.refresh(client_id, first.refresh_token)

    rotated = await flow.grant(first.grant_id)
    assert rotated.refresh_expires_at == issued_until + timedelta(minutes=30)
    assert rotated.last_refreshed_at == flow.clock.now()
    assert await flow.authenticate(second.access_token) is not None

    with pytest.raises(RefreshReused) as reused:
        await flow.refresh(client_id, first.refresh_token)

    assert reused.value.grant_id == first.grant_id
    revoked = await flow.grant(first.grant_id)
    assert revoked.revoked_reason == McpGrantRevokedReason.REFRESH_REUSE
    assert await flow.authenticate(first.access_token) is None
    assert await flow.authenticate(second.access_token) is None
    with pytest.raises(OAuthError) as dead:
        await flow.refresh(client_id, second.refresh_token)
    assert dead.value.body()["error"] == "invalid_grant"


async def test_an_expired_refresh_token_is_refused_without_revoking(flow: McpFlow) -> None:
    client_id = await flow.register()
    tokens = await flow.connect(client_id)
    flow.clock.advance(timedelta(days=31))

    with pytest.raises(OAuthError) as refused:
        await flow.refresh(client_id, tokens.refresh_token)

    assert not isinstance(refused.value, RefreshReused)
    assert (await flow.grant(tokens.grant_id)).revoked_at is None


async def test_connecting_again_supersedes_the_earlier_grant(flow: McpFlow) -> None:
    client_id = await flow.register()
    first = await flow.connect(client_id)

    second = await flow.connect(client_id)

    old = await flow.grant(first.grant_id)
    assert old.revoked_reason == McpGrantRevokedReason.SUPERSEDED
    assert (await flow.grant(second.grant_id)).revoked_at is None
    assert await flow.authenticate(first.access_token) is None
    assert await flow.authenticate(second.access_token) is not None
    live = McpOAuthGrant.user_id == flow.user_id, McpOAuthGrant.revoked_at.is_(None)
    assert await _count(flow.session, McpOAuthGrant, *live) == 1


async def test_tokens_work_for_one_product_and_one_purpose(flow: McpFlow) -> None:
    client_id = await flow.register()
    tokens = await flow.connect(client_id)

    assert await flow.authenticate(tokens.access_token, tenant="vex") is None
    assert await flow.authenticate(tokens.refresh_token) is None
    with pytest.raises(OAuthError) as as_refresh:
        await flow.refresh(client_id, tokens.access_token)
    assert as_refresh.value.body()["error"] == "invalid_grant"

    other = McpFlow(flow.session, flow.user_id, product_id="vex", clock=flow.clock)
    with pytest.raises(OAuthError) as foreign:
        await other.refresh(client_id, tokens.refresh_token)
    assert foreign.value.body()["error"] == "invalid_client"
    await other.server.revoke({"token": tokens.access_token}, tenant="vex")

    # None of the refusals spent or revoked anything.
    assert await flow.authenticate(tokens.access_token) is not None
    assert (await flow.refresh(client_id, tokens.refresh_token)).grant_id == tokens.grant_id


async def test_a_deactivated_user_has_no_access(flow: McpFlow) -> None:
    client_id = await flow.register()
    tokens = await flow.connect(client_id)

    await flow.session.execute(update(User).where(User.id == flow.user_id).values(is_active=False))

    assert await flow.authenticate(tokens.access_token) is None
    with pytest.raises(OAuthError):
        await flow.refresh(client_id, tokens.refresh_token)


async def test_session_termination_revokes_mcp_grants(flow: McpFlow) -> None:
    client_id = await flow.register()
    tokens = await flow.connect(client_id)
    termination = make_session_termination(
        user_repo=UserRepository(flow.session),
        token_revocation=TokenRevocationService(None, max_token_ttl_seconds=0),
        session=flow.session,
    )

    result = await termination.terminate_all(flow.user_id, op="logout_all", source="auth")

    assert result.revoked_mcp_grants == 1
    grant = await flow.grant(tokens.grant_id)
    assert grant.revoked_reason == McpGrantRevokedReason.SESSIONS_TERMINATED
    assert await flow.authenticate(tokens.access_token) is None
    with pytest.raises(OAuthError):
        await flow.refresh(client_id, tokens.refresh_token)


async def test_code_from_a_terminated_session_is_not_exchanged(
    db_session: AsyncSession, make_user: Any
) -> None:
    user = await make_user(email=f"mcp-{uuid4().hex[:12]}@example.com", product_id="synthara")
    revocation = TokenRevocationService(FakeRedis(), max_token_ttl_seconds=3600)  # type: ignore[arg-type]
    clock = FakeClock()
    clock.current = datetime.now(UTC)
    flow = McpFlow(db_session, user.id, clock=clock, revocation=revocation)
    client_id = await flow.register()
    session_issued_at = datetime.fromtimestamp(int(clock.now().timestamp()), UTC)
    code = await flow.approve(client_id, session_issued_at=session_issued_at)
    termination = make_session_termination(
        user_repo=UserRepository(db_session), token_revocation=revocation, session=db_session
    )
    await termination.terminate_all(user.id, op="logout_all", source="auth")
    epoch = await revocation.get_current_epoch(user.id)
    assert epoch is not None
    # The exchange happens in a later second than Redis's epoch. The code must still be
    # refused based on its session iat, not the decision handler's wall clock.
    clock.current = datetime.fromtimestamp(epoch + 1, UTC)

    with pytest.raises(OAuthError) as refused:
        await flow.exchange(client_id, code)

    assert refused.value.body()["error"] == "invalid_grant"
    assert await _count(db_session, McpOAuthGrant, McpOAuthGrant.user_id == user.id) == 0


async def test_logout_all_between_approval_and_exchange_kills_the_code(
    db_session: AsyncSession, make_user: Any
) -> None:
    user = await make_user(email=f"mcp-{uuid4().hex[:12]}@example.com", product_id="synthara")
    revocation = TokenRevocationService(FakeRedis(), max_token_ttl_seconds=3600)  # type: ignore[arg-type]
    clock = FakeClock()
    clock.current = datetime.now(UTC)
    flow = McpFlow(db_session, user.id, clock=clock, revocation=revocation)
    client_id = await flow.register()
    code = await flow.approve(
        client_id, session_issued_at=datetime.fromtimestamp(int(clock.now().timestamp()), UTC)
    )
    termination = make_session_termination(
        user_repo=UserRepository(db_session), token_revocation=revocation, session=db_session
    )

    await termination.terminate_all(user.id, op="logout_all", source="auth")

    with pytest.raises(OAuthError) as refused:
        await flow.exchange(client_id, code)
    assert refused.value.body()["error"] == "invalid_grant"
    assert await _count(db_session, McpOAuthGrant, McpOAuthGrant.user_id == user.id) == 0


async def test_a_fresh_session_after_logout_all_can_approve(
    db_session: AsyncSession, make_user: Any
) -> None:
    user = await make_user(email=f"mcp-{uuid4().hex[:12]}@example.com", product_id="synthara")
    redis = FakeRedis()
    revocation = TokenRevocationService(redis, max_token_ttl_seconds=3600)  # type: ignore[arg-type]
    clock = FakeClock()
    clock.current = datetime.now(UTC)
    flow = McpFlow(db_session, user.id, clock=clock, revocation=revocation)
    client_id = await flow.register()
    termination = make_session_termination(
        user_repo=UserRepository(db_session), token_revocation=revocation, session=db_session
    )
    await termination.terminate_all(user.id, op="logout_all", source="auth")
    epoch = await revocation.get_current_epoch(user.id)
    assert epoch is not None
    session_issued_at = datetime.fromtimestamp(epoch + 1, UTC)
    clock.current = session_issued_at

    code = await flow.approve(client_id, session_issued_at=session_issued_at)
    tokens = await flow.exchange(client_id, code)

    assert tokens.access_token
    assert await _count(db_session, McpOAuthGrant, McpOAuthGrant.user_id == user.id) == 1


async def test_unused_client_count_uses_the_index(
    db_engine: AsyncEngine,
    committed: tuple[async_sessionmaker[AsyncSession], Any, list[str]],
) -> None:
    maker, _user_id, client_ids = committed
    client_ids.extend(f"mcp_unused_{uuid4().hex}" for _ in range(5000))
    async with maker() as session:
        session.add_all(
            [
                McpOAuthClient(
                    id=new_id(),
                    product_id="synthara",
                    client_id=client_id,
                    redirect_uris=["https://example.com/callback"],
                )
                for client_id in client_ids
            ]
        )
        await session.commit()

    async with db_engine.connect() as connection:
        autocommit = await connection.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit.execute(text("VACUUM (ANALYZE) mcp_oauth_clients"))

    async with maker() as session:
        repository = McpOAuthRepository(session)
        count = await repository.count_unused_clients()
        plan = (
            (
                await session.execute(
                    text(
                        "EXPLAIN (COSTS OFF) SELECT count(*) FROM mcp_oauth_clients "
                        "WHERE last_authorized_at IS NULL"
                    )
                )
            )
            .scalars()
            .all()
        )

    assert count >= 5000
    assert "ix_mcp_oauth_clients_unused" in "\n".join(plan)


# -- concurrency: real commits on separate connections ----------------------


@pytest_asyncio.fixture
async def committed(
    db_engine: AsyncEngine,
) -> AsyncGenerator[tuple[async_sessionmaker[AsyncSession], Any, list[str]]]:
    """A committed user, and clean-up of whatever the test commits."""
    maker = async_sessionmaker(db_engine, expire_on_commit=False)
    user_id = uuid4()
    client_ids: list[str] = []
    async with maker() as session:
        session.add(
            User(
                id=user_id,
                email=f"mcp-{user_id.hex}@example.com",
                password_hash="x",
                is_active=True,
                product_id="synthara",
            )
        )
        await session.commit()
    try:
        yield maker, user_id, client_ids
    finally:
        async with maker() as session:
            await session.execute(delete(User).where(User.id == user_id))
            await session.execute(
                delete(McpOAuthClient).where(McpOAuthClient.client_id.in_(client_ids))
            )
            await session.commit()


async def test_concurrent_refresh_single_winner(
    db_engine: AsyncEngine,
    committed: tuple[async_sessionmaker[AsyncSession], Any, list[str]],
) -> None:
    maker, user_id, client_ids = committed
    clock, pending, codes = FakeClock(), MemoryPending(), MemoryCodes()

    def flow_on(session: AsyncSession) -> McpFlow:
        return McpFlow(session, user_id, clock=clock, pending=pending, codes=codes)

    async with maker() as session:
        setup = flow_on(session)
        client_id = await setup.register()
        client_ids.append(client_id)
        tokens = await setup.connect(client_id)
        await session.commit()

    async with maker() as second:
        second_pid = await backend_pid(second)
        racing: asyncio.Task[Any] | None = None
        try:
            async with maker() as first:
                winner = await flow_on(first).refresh(client_id, tokens.refresh_token)
                racing = asyncio.create_task(
                    flow_on(second).refresh(client_id, tokens.refresh_token)
                )
                await wait_until_blocked(db_engine, second_pid)
                await first.commit()
            loser: object = (await asyncio.gather(racing, return_exceptions=True))[0]
            await second.commit()
        finally:
            if racing is not None:
                await asyncio.gather(racing, return_exceptions=True)

    assert isinstance(loser, RefreshReused)
    async with maker() as session:
        check = flow_on(session)
        # The loser presented a spent token: the grant is gone, the winner's tokens with it.
        assert (await check.grant(winner.grant_id)).revoked_reason == "refresh_reuse"
        assert await check.authenticate(winner.access_token) is None
        issued = McpOAuthToken.grant_id == (await check.grant(winner.grant_id)).id
        assert await _count(session, McpOAuthToken, issued) == 4  # two pairs, not three


# -- sweep -------------------------------------------------------------------


class _SessionManager:
    """``DatabaseManager.session`` over the test's session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        yield self._session
        await self._session.commit()


async def test_the_sweep_deletes_only_what_is_dead(
    db_session: AsyncSession, make_user: Any
) -> None:
    user = await make_user(email=f"mcp-{uuid4().hex[:12]}@example.com", product_id="synthara")
    now = datetime.now(UTC)
    clock = FakeClock()
    clock.current = now
    flow = McpFlow(db_session, user.id, clock=clock)
    used = await flow.register("used")
    live = await flow.connect(used)
    fresh_unused = await flow.register("fresh")
    old_unused = await flow.register("old")
    await db_session.execute(
        update(McpOAuthClient)
        .where(McpOAuthClient.client_id.in_([old_unused, used]))
        .values(created_at=now - timedelta(days=2))
    )

    async def old_grant(revoked_at: datetime | None) -> Any:
        grant_id = new_id()
        client_pk = await db_session.scalar(
            select(McpOAuthClient.id).where(McpOAuthClient.client_id == used)
        )
        db_session.add(
            McpOAuthGrant(
                id=grant_id,
                product_id="synthara",
                user_id=user.id,
                client_pk=client_pk,
                scope="studio:read",
                resource="https://api.synthara.app/mcp",
                created_at=now - timedelta(days=90),
                refresh_expires_at=now - timedelta(days=60),
                revoked_at=revoked_at,
                revoked_reason=None if revoked_at is None else "user_disconnected",
            )
        )
        await db_session.flush()
        return grant_id

    long_revoked = await old_grant(now - timedelta(days=31))
    just_revoked = await old_grant(now - timedelta(days=29))

    def token(grant_id: Any, expires_at: datetime) -> McpOAuthToken:
        return McpOAuthToken(
            id=new_id(),
            product_id="synthara",
            grant_id=grant_id,
            kind="access",
            token_hash=uuid4().hex + uuid4().hex,
            created_at=now - timedelta(days=3),
            expires_at=expires_at,
        )

    live_grant = (await flow.grant(live.grant_id)).id
    long_expired = token(live_grant, now - timedelta(days=2))
    just_expired = token(live_grant, now - timedelta(hours=23))
    db_session.add_all([long_expired, just_expired])
    await db_session.commit()

    worker = McpOAuthSweepWorker(
        _SessionManager(db_session),  # type: ignore[arg-type]
        interval=3600,
        revoked_grant_retention=timedelta(days=30),
        unused_client_ttl=timedelta(hours=24),
        batch_size=1,  # every category is drained over several batches
        redis_client_factory=FakeRedis,  # type: ignore[arg-type]
    )
    await worker.run_once()

    grants = set((await db_session.execute(select(McpOAuthGrant.id))).scalars())
    assert long_revoked not in grants
    assert {just_revoked, live_grant} <= grants
    tokens = set((await db_session.execute(select(McpOAuthToken.id))).scalars())
    assert long_expired.id not in tokens
    assert just_expired.id in tokens
    clients = set((await db_session.execute(select(McpOAuthClient.client_id))).scalars())
    assert old_unused not in clients
    assert {used, fresh_unused} <= clients
    assert await flow.authenticate(live.access_token) is not None
