"""The sign-up bonus over HTTP: who may read or change it, and what clients see."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from litestar import Litestar
from litestar.datastructures import State
from litestar.di import Provide
from sqlalchemy import select

from src.api.dependencies.common import get_product_config, get_product_id
from src.api.middleware.product import ProductMiddleware
from src.api.routes.auth import AuthController
from src.api.routes.billing_public import BillingPublicController
from src.api.routes.signup_bonus_admin import SignupBonusAdminController
from src.api.schemas.signup_bonus import MAX_BONUS_TOKENS, MAX_DAILY_LIMIT
from src.api.security.jwt import JWTConfig, JWTService
from src.api.services.billing import BillingService
from src.api.services.email_verification import EmailVerificationService
from src.api.services.event_bus import EventBus
from src.api.services.ops_event_bus import OpsEventBus
from src.api.services.signup_bonus import SignupBonusService
from src.api.services.token_revocation import TokenRevocationService
from src.core.config import Settings
from src.core.enums import AdminPermission, UserRole
from src.core.product_registry import SYNTHARA_CONFIG
from src.core.uid import new_id
from src.db.models import AdminAuditLog, AdminPermissionGrant, SignupBonusSettings, User
from src.db.repositories.auth_tokens import AuthTokenRepository
from tests.legal_support import make_legal_registry
from tests.revocation_support import make_session_termination_factory_noop

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

ADMIN_PATH = "/v1/admin/signup-bonus"
_SECRET = "a-test-secret-that-is-long-enough-0123456789"


class Api:
    """The real controllers, guards and services over the test's session."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.jwt = JWTService(JWTConfig(secret_key=_SECRET))
        self.registry = make_legal_registry()
        self.published: list[Any] = []
        self.committed_before_publish: list[bool] = []
        self.commits = 0
        self.bonus = SignupBonusService(
            billing=BillingService(), ops_event_bus=OpsEventBus(enabled=False)
        )

        async def publish(event: Any) -> None:
            self.committed_before_publish.append(self.commits > 0)
            self.published.append(event)

        real_commit = session.commit

        async def commit() -> None:
            self.commits += 1
            await real_commit()

        session.commit = commit  # type: ignore[method-assign]
        self.bus = MagicMock(spec=EventBus)
        self.bus.publish_balance = AsyncMock(side_effect=publish)

    def client(self, user: User | None = None) -> httpx.AsyncClient:
        headers = {"X-Product-Id": "synthara"}
        if user is not None:
            digest = self.registry.required_digest(SYNTHARA_CONFIG, today=datetime.now(UTC).date())
            token, _expires = self.jwt.create_access_token(
                user.id, product_id="synthara", legal_digest=digest
            )
            headers["Authorization"] = f"Bearer {token}"
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cast("Any", self._app())),
            base_url="http://testserver.local",
            headers=headers,
        )

    def _app(self) -> Litestar:
        emails = EmailVerificationService(
            email_service=MagicMock(),
            app_url_for=lambda _slug: "https://app.test",
            brand_for=lambda _slug: "Synthara",
            session_termination_factory=make_session_termination_factory_noop(),
            signup_bonus=self.bonus,
        )
        unused: Any = MagicMock()
        return Litestar(
            route_handlers=[SignupBonusAdminController, BillingPublicController, AuthController],
            middleware=[ProductMiddleware],
            dependencies={
                "session": Provide(lambda: self.session, sync_to_thread=False),
                "product_config": Provide(get_product_config, sync_to_thread=False),
                "product_id": Provide(get_product_id, sync_to_thread=False),
                "signup_bonus_service": Provide(lambda: self.bonus, sync_to_thread=False),
                "event_bus": Provide(lambda: self.bus, sync_to_thread=False),
                "email_verification_service": Provide(lambda: emails, sync_to_thread=False),
                "settings": Provide(lambda: Settings(debug=True), sync_to_thread=False),
                "auth_service": Provide(lambda: unused, sync_to_thread=False),
                "jwt_service": Provide(lambda: unused, sync_to_thread=False),
                "oauth_registry": Provide(lambda: unused, sync_to_thread=False),
                "request_context": Provide(lambda: unused, sync_to_thread=False),
                "payment_provider_state_service": Provide(lambda: unused, sync_to_thread=False),
            },
            state=State(
                {
                    "jwt_service": self.jwt,
                    "token_revocation": TokenRevocationService(None, max_token_ttl_seconds=0),
                    "legal_registry": self.registry,
                }
            ),
        )

    async def user(self, role: UserRole = UserRole.USER, *, permission: bool = False) -> User:
        user = User(
            id=new_id(),
            email=f"{uuid4().hex}@example.com",
            password_hash="x",
            product_id="synthara",
            role=role.value,
        )
        self.session.add(user)
        await self.session.flush()
        if permission:
            self.session.add(
                AdminPermissionGrant(
                    id=new_id(),
                    user_id=user.id,
                    permission=AdminPermission.BILLING_ADJUST.value,
                    product_id="synthara",
                    granted_by=user.id,
                )
            )
            await self.session.flush()
        return user


@pytest.fixture
def api(db_session: AsyncSession) -> Api:
    return Api(db_session)


async def test_synthara_starts_at_300_and_anyone_can_see_it(api: Api) -> None:
    async with api.client() as client:
        response = await client.get("/v1/billing/signup-bonus")

    assert (response.status_code, response.json()) == (200, {"tokens": 300})


async def test_a_product_without_a_setting_has_no_bonus(api: Api) -> None:
    async with api.client() as client:
        response = await client.get("/v1/billing/signup-bonus", headers={"X-Product-Id": "vex"})

    assert response.json() == {"tokens": 0}


async def test_a_superadmin_lowers_the_amount(api: Api) -> None:
    admin = await api.user(UserRole.SUPERADMIN)

    async with api.client(admin) as client:
        before = await client.get(ADMIN_PATH)
        changed = await client.patch(ADMIN_PATH, json={"tokens": 200})
        public = await client.get("/v1/billing/signup-bonus")

    assert before.status_code == 200
    assert before.json()["tokens"] == 300
    assert changed.status_code == 200
    body = changed.json()
    assert body.pop("updated_at") is not None
    assert body == {
        "tokens": 200,
        "daily_limit": 100,
        "granted_last_24h": 0,
        "granted_total": 0,
        "granted_tokens_total": 0,
        "held": 0,
    }
    assert public.json() == {"tokens": 200}
    audit = (
        await api.session.execute(select(AdminAuditLog).where(AdminAuditLog.actor_id == admin.id))
    ).scalar_one()
    assert (audit.action, audit.product_id) == ("signup_bonus.configure", "synthara")


@pytest.mark.parametrize(
    ("role", "permission", "read", "write"),
    [
        (None, False, 401, 401),
        (UserRole.USER, False, 401, 401),
        (UserRole.ADMIN, False, 200, 401),
        (UserRole.ADMIN, True, 200, 200),
        (UserRole.SUPERADMIN, False, 200, 200),
    ],
    ids=["anonymous", "user", "admin", "admin_with_billing_adjust", "superadmin"],
)
async def test_who_may_read_and_write(
    api: Api, role: UserRole | None, permission: bool, read: int, write: int
) -> None:
    user = await api.user(role, permission=permission) if role is not None else None

    async with api.client(user) as client:
        assert (await client.get(ADMIN_PATH)).status_code == read
        assert (await client.patch(ADMIN_PATH, json={"tokens": 100})).status_code == write
        assert (await client.post(f"{ADMIN_PATH}/release")).status_code == write


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"tokens": -1},
        {"tokens": MAX_BONUS_TOKENS + 1},
        {"daily_limit": 0},
        {"daily_limit": MAX_DAILY_LIMIT + 1},
        {"amount": 300},
    ],
)
async def test_a_bad_change_is_refused(api: Api, body: dict[str, Any]) -> None:
    async with api.client(await api.user(UserRole.SUPERADMIN)) as client:
        response = await client.patch(ADMIN_PATH, json=body)

    assert response.status_code == 400
    settings = await api.session.get(SignupBonusSettings, "synthara")
    assert settings is not None
    assert (settings.tokens, settings.daily_limit) == (300, 100)


async def _verify(api: Api, client: httpx.AsyncClient, user_id: UUID) -> Any:
    token = await AuthTokenRepository(api.session).create_verification_token(user_id)
    return await client.post("/v1/auth/verify-email", json={"token": token})


async def test_verifying_reports_the_bonus_and_publishes_after_the_commit(api: Api) -> None:
    user = await api.user()

    async with api.client() as client:
        response = await _verify(api, client, user.id)

    assert response.status_code == 200
    assert response.json() == {"message": "Email verified successfully", "bonus_tokens": 300}
    assert [(list(event.user_ids), event.delta) for event in api.published] == [([user.id], 300)]
    assert api.committed_before_publish == [True]


async def test_a_closed_account_gets_the_ordinary_invalid_link_answer(api: Api) -> None:
    user = await api.user()
    token = await AuthTokenRepository(api.session).create_verification_token(user.id)
    user.is_active = False
    await api.session.flush()

    async with api.client() as client:
        response = await client.post("/v1/auth/verify-email", json={"token": token})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_token"
    assert user.email_verified_at is None
    assert api.published == []


async def test_a_held_bonus_is_released_from_the_panel(api: Api) -> None:
    admin = await api.user(UserRole.SUPERADMIN)
    first, second = await api.user(), await api.user()

    async with api.client(admin) as client:
        await client.patch(ADMIN_PATH, json={"daily_limit": 1})
        assert (await _verify(api, client, first.id)).json()["bonus_tokens"] == 300
        assert (await _verify(api, client, second.id)).json()["bonus_tokens"] == 0
        assert (await client.get(ADMIN_PATH)).json()["held"] == 1

        released = await client.post(f"{ADMIN_PATH}/release")
        repeated = await client.post(f"{ADMIN_PATH}/release")

    assert released.json() == {"released": 1, "held": 0}
    assert repeated.json() == {"released": 0, "held": 0}
    assert [list(event.user_ids) for event in api.published] == [[first.id], [second.id]]
