"""Admin API routes — account management, pricing, payments."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

import msgspec
import structlog
from litestar import Controller, Response, delete, get, patch, post
from litestar.di import Provide
from litestar.exceptions import NotFoundException, PermissionDeniedException, ValidationException
from litestar.params import Parameter
from litestar.status_codes import HTTP_200_OK, HTTP_201_CREATED
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.auth import get_billing_adjust_admin, get_current_admin_user
from src.api.routes.billing import _txn_to_response
from src.api.schemas.admin import (
    AdminOrgResponse,
    AdminPatchUserRequest,
    AdminUserResponse,
)
from src.api.schemas.billing import (
    AdminAdjustRequest,
    AdminAdjustResponse,
    BalanceResponse,
    CreatePricingRuleRequest,
    PatchPricingRuleRequest,
    PaymentResponse,
    PricingRuleResponse,
    TransactionResponse,
)
from src.api.schemas.events import SystemBroadcastRequest
from src.api.schemas.models import (
    GenerationModelResponse,
    ModelListResponse,
    SetModelEnabledRequest,
)
from src.api.schemas.pagination import CursorPage, decode_cursor, encode_cursor
from src.api.security import auth_guard
from src.api.services.billing import BillingService
from src.api.services.billing_errors import AccountNotFoundError
from src.api.services.event_bus import EventBus
from src.api.services.idempotency import IdempotencyReplayResult, IdempotencyService
from src.api.services.pricing import PricingService
from src.core.enums import UserRole
from src.db.models import User
from src.db.repositories.billing import UNSET_OPTIONAL_UPDATE, BillingRepository
from src.db.repositories.generation_model import GenerationModelRepository
from src.db.repositories.user import UserRepository

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = structlog.get_logger(__name__)


async def _refuse_reactivating_closed_account(repo: UserRepository, user_id: UUID) -> None:
    user = await repo.get_user(user_id)
    if user is not None and user.closed_at is not None:
        raise ValidationException(
            detail="The owner closed this account, and it will be erased. It can't be reactivated"
        )


async def validate_and_patch_user(
    *,
    admin_user_id: UUID,
    user_id: UUID,
    data: AdminPatchUserRequest,
    session: AsyncSession,
) -> User:
    """Validate admin patch constraints and perform the update.

    Extracted from AdminController.patch_user for direct testability.

    Raises:
        PermissionDeniedException: Self-modification or target is superadmin.
        ValidationException: Invalid role value (system, superadmin), or reactivating an account
            its owner closed.
        NotFoundException: User not found.
    """
    if user_id == admin_user_id:
        raise PermissionDeniedException(
            detail="Admins cannot modify their own account via this endpoint"
        )
    if data.role == UserRole.SYSTEM:
        raise ValidationException(detail="Cannot set user role to system")
    if data.role == UserRole.SUPERADMIN:
        raise ValidationException(
            detail="Cannot set superadmin role via this endpoint. Use /v1/admin/manage/roles/grant"
        )

    repo = UserRepository(session)
    target = await repo.get_active_user(user_id)
    if target is not None:
        target_role = target.role if isinstance(target.role, str) else target.role.value
        if target_role == UserRole.SUPERADMIN.value:
            raise PermissionDeniedException(
                detail="Cannot modify superadmin users via this endpoint. Use /v1/admin/manage/"
            )
    elif data.is_active:
        await _refuse_reactivating_closed_account(repo, user_id)

    user = await repo.update_user_admin(
        user_id,
        role=data.role.value if data.role is not None else None,
        subscription_tier=(
            data.subscription_tier.value if data.subscription_tier is not None else None
        ),
        is_active=data.is_active,
        locale=data.locale.value if data.locale is not None else None,
    )
    if user is None:
        raise NotFoundException(detail=f"User {user_id} not found")
    return user


class AdminController(Controller):
    """Admin endpoints for billing management."""

    path = "/v1/admin"
    tags: Sequence[str] | None = ("Admin",)
    guards = [auth_guard]  # noqa: RUF012
    dependencies = {  # noqa: RUF012
        "admin_user": Provide(get_current_admin_user),
    }

    # -------------------------------------------------------------------------
    # User management
    # -------------------------------------------------------------------------

    @get("/users")
    async def list_users(
        self,
        admin_user: User,
        session: AsyncSession,
        product_id: str,
        is_active: bool | None = None,
        role: str | None = None,
        email: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CursorPage[AdminUserResponse]:
        """List all users with optional filtering. Excludes SYSTEM role users.

        Admin data is always scoped to the current product context.
        """
        logger.info(
            "admin.listing_users",
            admin_id=str(admin_user.id),
            product_id=product_id,
            is_active=is_active,
            role=role,
            email=email,
        )
        cursor_ts = None
        cursor_id = None
        if cursor is not None:
            cursor_ts, cursor_id = decode_cursor(cursor)

        repo = UserRepository(session)
        users = await repo.list_users(
            product_id=product_id,
            is_active=is_active,
            role=role,
            email_contains=email,
            limit=limit,
            cursor_ts=cursor_ts,
            cursor_id=cursor_id,
        )

        has_more = len(users) > limit
        if has_more:
            users = list(users)[:limit]

        items = [
            AdminUserResponse(
                id=u.id,
                email=u.email,
                display_name=u.display_name,
                role=u.role.value if hasattr(u.role, "value") else u.role,
                subscription_tier=(
                    u.subscription_tier.value
                    if hasattr(u.subscription_tier, "value")
                    else u.subscription_tier
                ),
                is_active=u.is_active,
                email_verified_at=u.email_verified_at,
                created_at=u.created_at,
                updated_at=u.updated_at,
            )
            for u in users
        ]

        next_cursor: str | None = None
        if has_more and users:
            last = users[-1]
            next_cursor = encode_cursor(last.created_at, last.id)

        return CursorPage(
            items=items,
            limit=limit,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    @patch("/users/{user_id:uuid}", status_code=HTTP_200_OK)
    async def patch_user(
        self,
        admin_user: User,
        user_id: UUID,
        data: AdminPatchUserRequest,
        session: AsyncSession,
    ) -> AdminUserResponse:
        """Update a user's role, subscription tier, or active status."""
        logger.info(
            "admin.patching_user",
            admin_id=str(admin_user.id),
            target_user_id=str(user_id),
            role=data.role,
            subscription_tier=data.subscription_tier,
            is_active=data.is_active,
            locale=data.locale,
        )
        user = await validate_and_patch_user(
            admin_user_id=admin_user.id,
            user_id=user_id,
            data=data,
            session=session,
        )
        await session.commit()
        return AdminUserResponse(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            role=user.role.value if hasattr(user.role, "value") else user.role,
            subscription_tier=(
                user.subscription_tier.value
                if hasattr(user.subscription_tier, "value")
                else user.subscription_tier
            ),
            is_active=user.is_active,
            email_verified_at=user.email_verified_at,
            created_at=user.created_at,
            updated_at=user.updated_at,
        )

    @get("/organizations")
    async def list_organizations(
        self,
        admin_user: User,
        session: AsyncSession,
        is_active: bool | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CursorPage[AdminOrgResponse]:
        """List all organisations with member count and token balance."""
        logger.info("admin.listing_organizations", admin_id=str(admin_user.id))
        cursor_ts = None
        cursor_id = None
        if cursor is not None:
            cursor_ts, cursor_id = decode_cursor(cursor)

        repo = BillingRepository(session)
        rows = await repo.list_organizations(
            is_active=is_active,
            limit=limit,
            cursor_ts=cursor_ts,
            cursor_id=cursor_id,
        )

        has_more = len(rows) > limit
        if has_more:
            rows = rows[:limit]

        items = [
            AdminOrgResponse(
                id=org.id,
                name=org.name,
                slug=org.slug,
                owner_id=org.owner_id,
                is_active=org.is_active,
                member_count=member_count,
                token_balance=token_balance,
                created_at=org.created_at,
            )
            for org, member_count, token_balance in rows
        ]

        next_cursor: str | None = None
        if has_more and rows:
            last_org = rows[-1][0]
            next_cursor = encode_cursor(last_org.created_at, last_org.id)

        return CursorPage(
            items=items,
            limit=limit,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    # -------------------------------------------------------------------------
    # Account management
    # -------------------------------------------------------------------------

    @get("/accounts/{account_id:uuid}/balance")
    async def get_account_balance(
        self,
        admin_user: User,
        account_id: UUID,
        session: AsyncSession,
        billing_service: BillingService,
    ) -> BalanceResponse:
        """Get balance for any account."""
        logger.info(
            "admin.viewing_balance", admin_id=str(admin_user.id), account_id=str(account_id)
        )
        repo = BillingRepository(session)
        account = await repo.get_account_with_organization(account_id)
        if account is None:
            raise AccountNotFoundError(f"Account {account_id} not found")

        balance = await billing_service.get_balance(account_id, session=session)
        org_name: str | None = None
        if account.account_type == "enterprise" and account.organization is not None:
            org_name = account.organization.name

        return BalanceResponse(
            account_id=account.id,
            account_type=account.account_type,
            balance=balance,
            organization_name=org_name,
        )

    @get("/accounts/{account_id:uuid}/transactions")
    async def get_account_transactions(
        self,
        admin_user: User,
        account_id: UUID,
        session: AsyncSession,
        billing_service: BillingService,
        limit: int = 50,
        type: str | None = None,
        cursor: str | None = None,
    ) -> CursorPage[TransactionResponse]:
        """Get transaction history for any account."""
        logger.info(
            "admin.viewing_transactions", admin_id=str(admin_user.id), account_id=str(account_id)
        )
        cursor_ts = None
        cursor_id = None
        if cursor is not None:
            cursor_ts, cursor_id = decode_cursor(cursor)

        transactions = await billing_service.get_transaction_history(
            account_id,
            limit=limit,
            transaction_type=type,
            cursor_ts=cursor_ts,
            cursor_id=cursor_id,
            session=session,
        )

        has_more = len(transactions) > limit
        if has_more:
            transactions = list(transactions)[:limit]

        items = [_txn_to_response(t) for t in transactions]

        next_cursor: str | None = None
        if has_more and transactions:
            last = transactions[-1]
            next_cursor = encode_cursor(last.created_at, last.id)

        return CursorPage(
            items=items,
            limit=limit,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    @post(
        "/accounts/{account_id:uuid}/adjust",
        status_code=HTTP_200_OK,
        dependencies={"admin_user": Provide(get_billing_adjust_admin)},
    )
    async def adjust_account(
        self,
        admin_user: User,
        account_id: UUID,
        data: AdminAdjustRequest,
        session: AsyncSession,
        billing_service: BillingService,
        event_bus: EventBus,
        product_id: str,
        idempotency_service: IdempotencyService,
        idempotency_key_header: Annotated[
            str,
            Parameter(
                header="Idempotency-Key",
                max_length=64,
                description="Unique key for request deduplication (max 64 chars). Repeated requests with the same key return the cached response.",
            ),
        ],
    ) -> Response[AdminAdjustResponse]:
        """Admin balance adjustment (idempotent via Idempotency-Key). Positive = credit, negative = debit.

        Requires SUPERADMIN role or ADMIN role with billing_adjust permission.
        Authorization is enforced by the get_billing_adjust_admin dependency.
        """
        logger.info(
            "admin.adjusting_account",
            admin_id=str(admin_user.id),
            account_id=str(account_id),
            amount=data.amount,
        )
        request_hash = IdempotencyService.hash_request(msgspec.json.encode(data))

        check_result = await idempotency_service.check(
            user_id=admin_user.id,
            product_id=product_id,
            idempotency_key=idempotency_key_header,
            operation="admin_adjustment",
            request_hash=request_hash,
            session=session,
        )
        if isinstance(check_result, IdempotencyReplayResult):
            return Response(
                content=check_result.body,  # type: ignore[arg-type]
                status_code=check_result.status_code,
            )

        record_id = check_result
        try:
            billing_result = await billing_service.admin_adjust(
                account_id,
                data.amount,
                admin_user.id,
                description=data.description,
                session=session,
                product_id=product_id,
            )
            txn = billing_result.txn
            new_balance = txn.balance_after
            result = AdminAdjustResponse(
                transaction=_txn_to_response(txn),
                new_balance=new_balance,
            )
            response_body = msgspec.to_builtins(result)
            await idempotency_service.complete(
                record_id,
                resource_id=txn.id,
                response_status_code=HTTP_200_OK,
                response_body=response_body,
                session=session,
            )
            await session.commit()
            await event_bus.publish_balance(billing_result.event)
            return Response(content=result, status_code=HTTP_200_OK)

        except Exception:
            await idempotency_service.fail(record_id, session=session)
            raise

    # -------------------------------------------------------------------------
    # Pricing management
    # -------------------------------------------------------------------------

    @get("/pricing")
    async def list_pricing_rules(
        self,
        admin_user: User,
        session: AsyncSession,
        pricing_service: PricingService,
        active_only: bool = True,
    ) -> list[PricingRuleResponse]:
        """List pricing rules."""
        logger.info("admin.listing_pricing_rules", admin_id=str(admin_user.id))
        rules = await pricing_service.list_catalog(active_only=active_only, session=session)
        return [
            PricingRuleResponse(
                id=r.id,
                provider=r.provider,
                generation_type=r.generation_type,
                model=r.model,
                token_cost=r.token_cost,
                input_token_cost=r.input_token_cost,
                per_second_token_cost=r.per_second_token_cost,
                video_resolution=r.video_resolution,
                is_active=r.is_active,
                effective_from=r.effective_from,
                effective_until=r.effective_until,
                notes=r.notes,
            )
            for r in rules
        ]

    @post("/pricing")
    async def create_pricing_rule(
        self,
        admin_user: User,
        data: CreatePricingRuleRequest,
        session: AsyncSession,
        pricing_service: PricingService,
    ) -> Response[PricingRuleResponse]:
        """Create a new pricing rule."""
        logger.info(
            "admin.creating_pricing_rule",
            admin_id=str(admin_user.id),
            provider=data.provider,
            generation_type=str(data.generation_type),
            model=str(data.model),
            token_cost=data.token_cost,
            input_token_cost=data.input_token_cost,
            per_second_token_cost=data.per_second_token_cost,
            video_resolution=str(data.video_resolution),
        )
        rule = await pricing_service.create_rule(
            provider=data.provider,
            generation_type=data.generation_type,
            model=data.model,
            token_cost=data.token_cost,
            input_token_cost=data.input_token_cost,
            per_second_token_cost=data.per_second_token_cost,
            video_resolution=data.video_resolution,
            notes=data.notes,
            admin_id=admin_user.id,
            session=session,
        )
        await session.commit()
        return Response(
            content=PricingRuleResponse(
                id=rule.id,
                provider=rule.provider,
                generation_type=rule.generation_type,
                model=rule.model,
                token_cost=rule.token_cost,
                input_token_cost=rule.input_token_cost,
                per_second_token_cost=rule.per_second_token_cost,
                video_resolution=rule.video_resolution,
                is_active=rule.is_active,
                effective_from=rule.effective_from,
                effective_until=rule.effective_until,
                notes=rule.notes,
            ),
            status_code=HTTP_201_CREATED,
        )

    @patch("/pricing/{rule_id:uuid}")
    async def update_pricing_rule(
        self,
        admin_user: User,
        rule_id: UUID,
        data: PatchPricingRuleRequest,
        session: AsyncSession,
        pricing_service: PricingService,
    ) -> PricingRuleResponse:
        """Update a pricing rule."""
        logger.info(
            "admin.updating_pricing_rule", admin_id=str(admin_user.id), rule_id=str(rule_id)
        )
        effective_until = (
            UNSET_OPTIONAL_UPDATE if data.effective_until is msgspec.UNSET else data.effective_until
        )
        notes = UNSET_OPTIONAL_UPDATE if data.notes is msgspec.UNSET else data.notes
        rule = await pricing_service.update_rule(
            rule_id,
            token_cost=data.token_cost,
            input_token_cost=data.input_token_cost,
            per_second_token_cost=data.per_second_token_cost,
            is_active=data.is_active,
            effective_until=effective_until,
            notes=notes,
            session=session,
        )
        await session.commit()
        return PricingRuleResponse(
            id=rule.id,
            provider=rule.provider,
            generation_type=rule.generation_type,
            model=rule.model,
            token_cost=rule.token_cost,
            input_token_cost=rule.input_token_cost,
            per_second_token_cost=rule.per_second_token_cost,
            video_resolution=rule.video_resolution,
            is_active=rule.is_active,
            effective_from=rule.effective_from,
            effective_until=rule.effective_until,
            notes=rule.notes,
        )

    @delete("/pricing/{rule_id:uuid}", status_code=HTTP_200_OK)
    async def deactivate_pricing_rule(
        self,
        admin_user: User,
        rule_id: UUID,
        session: AsyncSession,
        pricing_service: PricingService,
    ) -> dict[str, Any]:
        """Soft deactivate a pricing rule."""
        logger.info(
            "admin.deactivating_pricing_rule", admin_id=str(admin_user.id), rule_id=str(rule_id)
        )
        await pricing_service.deactivate_rule(rule_id, session=session)
        await session.commit()
        return {"message": "Rule deactivated"}

    # -------------------------------------------------------------------------
    # Payment management
    # -------------------------------------------------------------------------

    @get("/payments")
    async def list_payments(
        self,
        admin_user: User,
        session: AsyncSession,
        status: str | None = None,
        payment_provider: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CursorPage[PaymentResponse]:
        """List all payments."""
        logger.info("admin.listing_payments", admin_id=str(admin_user.id))
        cursor_ts = None
        cursor_id = None
        if cursor is not None:
            cursor_ts, cursor_id = decode_cursor(cursor)

        repo = BillingRepository(session)
        payments = await repo.list_payments(
            status=status,
            payment_provider=payment_provider,
            limit=limit,
            cursor_ts=cursor_ts,
            cursor_id=cursor_id,
        )

        has_more = len(payments) > limit
        if has_more:
            payments = list(payments)[:limit]

        items = [
            PaymentResponse(
                id=p.id,
                payment_provider=p.payment_provider,
                status=p.status,
                amount_usd=str(p.amount_usd),
                tokens_granted=p.tokens_granted,
                currency=p.currency,
                created_at=p.created_at,
                completed_at=p.completed_at,
            )
            for p in payments
        ]

        next_cursor: str | None = None
        if has_more and payments:
            last = payments[-1]
            next_cursor = encode_cursor(last.created_at, last.id)

        return CursorPage(
            items=items,
            limit=limit,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    @get("/payments/{payment_id:uuid}")
    async def get_payment(
        self,
        admin_user: User,
        payment_id: UUID,
        session: AsyncSession,
    ) -> PaymentResponse:
        """Get a single payment."""
        logger.info(
            "admin.viewing_payment", admin_id=str(admin_user.id), payment_id=str(payment_id)
        )
        repo = BillingRepository(session)
        payment = await repo.get_payment(payment_id)
        if payment is None:
            raise NotFoundException(detail=f"Payment {payment_id} not found")
        return PaymentResponse(
            id=payment.id,
            payment_provider=payment.payment_provider,
            status=payment.status,
            amount_usd=str(payment.amount_usd),
            tokens_granted=payment.tokens_granted,
            currency=payment.currency,
            created_at=payment.created_at,
            completed_at=payment.completed_at,
        )

    # -------------------------------------------------------------------------
    # User account lookup
    # -------------------------------------------------------------------------

    @get("/users/{user_id:uuid}/account")
    async def get_user_account(
        self,
        admin_user: User,
        user_id: UUID,
        session: AsyncSession,
        billing_service: BillingService,
    ) -> BalanceResponse:
        """Get a user's resolved account (personal or org) + balance."""
        logger.info("admin.viewing_user_account", admin_id=str(admin_user.id), user_id=str(user_id))
        account = await billing_service.resolve_account_for_user(user_id, session=session)
        balance = await billing_service.get_balance(account.id, session=session)

        org_name: str | None = None
        if account.account_type == "enterprise" and account.organization is not None:
            org_name = account.organization.name

        return BalanceResponse(
            account_id=account.id,
            account_type=account.account_type,
            balance=balance,
            organization_name=org_name,
        )

    @get("/organizations/{org_id:uuid}/account")
    async def get_org_account(
        self,
        admin_user: User,
        org_id: UUID,
        session: AsyncSession,
        billing_service: BillingService,
    ) -> BalanceResponse:
        """Get the enterprise token account and balance for an organization."""
        logger.info("admin.viewing_org_account", admin_id=str(admin_user.id), org_id=str(org_id))
        repo = BillingRepository(session)
        account = await repo.get_account_by_organization(org_id)
        if account is None:
            raise NotFoundException(detail=f"No token account found for organization {org_id}")

        balance = await billing_service.get_balance(account.id, session=session)
        org_name = account.organization.name if account.organization is not None else None

        return BalanceResponse(
            account_id=account.id,
            account_type=account.account_type,
            balance=balance,
            organization_name=org_name,
        )

    # -------------------------------------------------------------------------
    # Model enable/disable management
    # -------------------------------------------------------------------------

    @get("/models")
    async def list_models(
        self,
        admin_user: User,
        session: AsyncSession,
        enabled_only: bool = False,
    ) -> ModelListResponse:
        """List all generation models. Pass enabled_only=true to filter."""
        logger.info("admin.listing_models", admin_id=str(admin_user.id), enabled_only=enabled_only)
        repo = GenerationModelRepository(session)
        models = await repo.list_enabled() if enabled_only else await repo.list_all()
        items = [
            GenerationModelResponse(
                model_key=m.model_key,
                provider=m.provider,
                name=m.name,
                description=m.description,
                is_enabled=m.is_enabled,
                created_at=m.created_at,
                updated_at=m.updated_at,
            )
            for m in models
        ]
        return ModelListResponse(items=items, total=len(items))

    @patch("/models/{model_key:str}")
    async def toggle_model(
        self,
        admin_user: User,
        model_key: str,
        data: SetModelEnabledRequest,
        session: AsyncSession,
    ) -> GenerationModelResponse:
        """Toggle the is_enabled flag for a model."""
        logger.info(
            "admin.toggling_model",
            admin_id=str(admin_user.id),
            model_key=model_key,
            is_enabled=data.is_enabled,
        )
        repo = GenerationModelRepository(session)
        model = await repo.set_enabled(model_key, data.is_enabled)
        if model is None:
            raise NotFoundException(detail=f"Model '{model_key}' not found")
        await session.commit()
        return GenerationModelResponse(
            model_key=model.model_key,
            provider=model.provider,
            name=model.name,
            description=model.description,
            is_enabled=model.is_enabled,
            created_at=model.created_at,
            updated_at=model.updated_at,
        )

    @post("/broadcast", status_code=HTTP_200_OK)
    async def broadcast_notification(
        self,
        admin_user: User,  # noqa: ARG002
        data: SystemBroadcastRequest,
        event_bus: EventBus,
    ) -> Response[dict[str, str]]:
        """Broadcast a system notification to all connected SSE clients."""
        from src.api.schemas.events import EventType, SystemNotificationPayload

        await event_bus.publish_system(
            event_type=EventType.SYSTEM_NOTIFICATION,
            payload=SystemNotificationPayload(
                level=data.level,
                title=data.title,
                message=data.message,
                expires_at=data.expires_at,
            ),
        )
        return Response(content={"message": "Broadcast sent"}, status_code=HTTP_200_OK)
