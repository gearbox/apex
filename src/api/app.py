"""Litestar application factory and configuration."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from litestar import Litestar, Request, Response, Router
from litestar.datastructures import UploadFile
from litestar.exceptions import HTTPException
from litestar.middleware import DefineMiddleware
from litestar.openapi import OpenAPIConfig
from litestar.openapi.spec import Contact, Server
from litestar.status_codes import (
    HTTP_400_BAD_REQUEST,
    HTTP_401_UNAUTHORIZED,
    HTTP_402_PAYMENT_REQUIRED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_422_UNPROCESSABLE_ENTITY,
    HTTP_428_PRECONDITION_REQUIRED,
    HTTP_500_INTERNAL_SERVER_ERROR,
)

from src.api.cors import build_cors_config
from src.api.dependencies.common import (
    dependencies,
    get_legal_registry,
    get_token_revocation_service,
    init_services,
    shutdown_services,
)
from src.api.middleware.logging import RequestLoggingMiddleware
from src.api.middleware.product import ProductMiddleware
from src.api.middleware.rate_limit import RateLimitMiddleware, build_rate_limit_config
from src.api.responses import error_response as _error
from src.api.routes.admin import AdminController
from src.api.routes.admin_feedback import AdminFeedbackController
from src.api.routes.admin_management import AdminManagementController
from src.api.routes.admin_notifications import AdminNotificationController
from src.api.routes.auth import AuthController
from src.api.routes.billing import BillingController, BillingWebhookController
from src.api.routes.billing_public import BillingPublicController
from src.api.routes.content import ContentProxyController
from src.api.routes.feedback import FeedbackController
from src.api.routes.gpu_session import GpuSessionController
from src.api.routes.health import AdminHealthController, HealthController
from src.api.routes.integrations_suno import (
    SunoAccountController,
    SunoImportController,
    SunoIntegrationController,
)
from src.api.routes.internal_gpu_session import InternalGpuSessionController
from src.api.routes.jobs import UnifiedJobController
from src.api.routes.legal import LegalController
from src.api.routes.library import LibraryController
from src.api.routes.library_project import LibraryProjectController
from src.api.routes.library_tag import LibraryTagController
from src.api.routes.oauth import OAuthController
from src.api.routes.organization import OrganizationController
from src.api.routes.payment_provider_admin import PaymentProviderAdminController
from src.api.routes.providers import ProvidersController
from src.api.routes.provisioning import ProvisioningController
from src.api.routes.push import PushController
from src.api.routes.sse import SSEController
from src.api.routes.storage import StorageController
from src.api.routes.studio_artists import StudioArtistController
from src.api.routes.studio_cast import StudioCastController
from src.api.routes.studio_chat import StudioChatController
from src.api.routes.studio_memories import StudioMemoryController
from src.api.routes.studio_projects import StudioProjectController
from src.api.routes.studio_runs import StudioRunController
from src.api.routes.studio_storyboards import (
    StudioStoryboardController,
    SunoAnalysisImportController,
)
from src.api.routes.studio_suno_generations import StudioSunoGenerationController
from src.api.routes.studio_takes import StudioTakeController
from src.api.routes.studio_timelines import StudioTimelineController
from src.api.routes.studio_track_audio import StudioTrackAudioController
from src.api.routes.studio_tracks import StudioTrackController
from src.api.routes.unified_generation import UnifiedGenerationController
from src.api.routes.user import UserController
from src.api.schemas.errors import ErrorEnvelope
from src.api.security.nul_characters import NulCharacterError, refuse_nul_characters
from src.api.services.billing_errors import (
    AccountInactiveError,
    AccountNotFoundError,
    InsufficientBalanceError,
    InvalidPricingRuleError,
    ModerationError,
    OrganizationBalanceError,
    OrganizationPermissionError,
    PayCurrencySuppressedError,
    PaymentProviderDisabledError,
    PaymentVerificationError,
    PriceNotFoundError,
    RefundNotEligibleError,
)
from src.api.services.idempotency import IdempotencyConflictError
from src.api.services.legal.errors import (
    LegalAcceptanceRequiredError,
    LegalAccountInactiveError,
    LegalDocumentNotFoundError,
    LegalSubmissionIncompleteError,
    LegalVersionStaleError,
)
from src.api.services.library import LibraryBulkTagCapError
from src.api.services.library_holds import AssetHeldError
from src.api.services.library_project import (
    LibraryProjectInUseError,
    LibraryProjectNameConflictError,
)
from src.api.services.library_tag import LibraryTagNameConflictError
from src.api.services.unified_jobs import JobInProgressError
from src.core.config import Settings, get_settings
from src.core.external_providers import ExternalProviderError
from src.core.logging import configure_logging
from src.studio.errors import StudioError

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Exception handlers — all produce a unified ErrorEnvelope
# ---------------------------------------------------------------------------

_STATUS_TO_ERROR_CODE: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "validation_error",
    429: "too_many_requests",
    500: "internal_error",
    503: "service_unavailable",
}


def _log_handler_event(
    event: str,
    request: Request[Any, Any, Any],
    status_code: int,
    level: str = "warning",
    exc_info: BaseException | None = None,
    **extra: object,  # These are structlog kwargs
) -> None:
    """Emit a structured log event with the consistent field set for all exception handlers.

    Every handler call includes path, method, and status_code. Extra domain-specific
    fields (e.g. balance, provider) are forwarded via **extra.
    """
    getattr(logger, level)(
        event,
        path=request.url.path,
        method=request.method,
        status_code=status_code,
        exc_info=exc_info,
        **extra,
    )


def http_exception_handler(request: Request[Any, Any, Any], exc: HTTPException) -> Response[Any]:
    error_code = _STATUS_TO_ERROR_CODE.get(exc.status_code, "error")
    message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    if exc.status_code >= 500:
        _log_handler_event(
            "http.error", request, exc.status_code, level="error", exc_info=exc, error=error_code
        )
    else:
        _log_handler_event("http.error", request, exc.status_code, error=error_code)
    return _error(error_code, message, exc.status_code)


def insufficient_balance_handler(
    request: Request[Any, Any, Any],
    exc: InsufficientBalanceError,
) -> Response[Any]:
    _log_handler_event(
        "billing.insufficient_balance",
        request,
        HTTP_402_PAYMENT_REQUIRED,
        balance=exc.balance,
        required=exc.required,
    )
    return _error(
        "insufficient_balance",
        str(exc),
        HTTP_402_PAYMENT_REQUIRED,
        {"balance": exc.balance, "required": exc.required},
    )


def account_not_found_handler(
    request: Request[Any, Any, Any],
    exc: AccountNotFoundError,
) -> Response[Any]:
    _log_handler_event("billing.account_not_found", request, HTTP_404_NOT_FOUND)
    return _error("account_not_found", str(exc), HTTP_404_NOT_FOUND)


def account_inactive_handler(
    request: Request[Any, Any, Any],
    exc: AccountInactiveError,
) -> Response[Any]:
    _log_handler_event("billing.account_inactive", request, HTTP_403_FORBIDDEN)
    return _error("account_inactive", str(exc), HTTP_403_FORBIDDEN)


def refund_not_eligible_handler(
    request: Request[Any, Any, Any],
    exc: RefundNotEligibleError,
) -> Response[Any]:
    _log_handler_event("billing.refund_not_eligible", request, HTTP_409_CONFLICT)
    return _error("refund_not_eligible", str(exc), HTTP_409_CONFLICT)


def price_not_found_handler(
    request: Request[Any, Any, Any],
    exc: PriceNotFoundError,
) -> Response[Any]:
    _log_handler_event("billing.price_not_found", request, HTTP_404_NOT_FOUND)
    return _error("price_not_found", str(exc), HTTP_404_NOT_FOUND)


def invalid_pricing_rule_handler(
    request: Request[Any, Any, Any],
    exc: InvalidPricingRuleError,
) -> Response[Any]:
    _log_handler_event("billing.invalid_pricing_rule", request, HTTP_422_UNPROCESSABLE_ENTITY)
    return _error("invalid_pricing_rule", str(exc), HTTP_422_UNPROCESSABLE_ENTITY)


def moderation_error_handler(
    request: Request[Any, Any, Any],
    exc: ModerationError,
) -> Response[Any]:
    _log_handler_event(
        "moderation.rejected",
        request,
        HTTP_422_UNPROCESSABLE_ENTITY,
        provider=exc.provider,
        policy=exc.policy,
    )
    return _error(
        "moderation",
        str(exc),
        HTTP_422_UNPROCESSABLE_ENTITY,
        {"provider": exc.provider, "policy": exc.policy},
    )


def payment_verification_handler(
    request: Request[Any, Any, Any],
    exc: PaymentVerificationError,
) -> Response[Any]:
    # exc.context keys are our own fixed diagnostic field names (body_len,
    # payload_keys, ...) and never collide with _log_handler_event's typed
    # kwargs (level, exc_info) — mypy can't prove that for an arbitrary
    # dict[str, str] splat, hence the ignore.
    _log_handler_event(
        "payment.verification_failed",
        request,
        HTTP_400_BAD_REQUEST,
        reason=exc.reason.value,
        **exc.context,  # type: ignore[arg-type]
    )
    return _error("payment_verification_failed", str(exc), HTTP_400_BAD_REQUEST)


def payment_provider_disabled_handler(
    request: Request[Any, Any, Any],
    exc: PaymentProviderDisabledError,
) -> Response[Any]:
    _log_handler_event(
        "payment.provider_disabled",
        request,
        HTTP_409_CONFLICT,
        provider=exc.provider.value,
    )
    return Response(
        content={"code": "payment_provider_disabled", "provider": exc.provider.value},
        status_code=HTTP_409_CONFLICT,
    )


def pay_currency_suppressed_handler(
    request: Request[Any, Any, Any],
    exc: PayCurrencySuppressedError,
) -> Response[Any]:
    _log_handler_event(
        "payment.pay_currency_suppressed",
        request,
        HTTP_400_BAD_REQUEST,
        ticker=exc.ticker,
    )
    return Response(
        content={"code": "pay_currency_suppressed", "pay_currency": exc.ticker},
        status_code=HTTP_400_BAD_REQUEST,
    )


def organization_permission_handler(
    request: Request[Any, Any, Any],
    exc: OrganizationPermissionError,
) -> Response[Any]:
    _log_handler_event("organization.permission_denied", request, HTTP_403_FORBIDDEN)
    return _error("permission_denied", str(exc), HTTP_403_FORBIDDEN)


def organization_balance_handler(
    request: Request[Any, Any, Any],
    exc: OrganizationBalanceError,
) -> Response[Any]:
    _log_handler_event(
        "organization.balance_nonzero",
        request,
        HTTP_409_CONFLICT,
        balance=exc.balance,
    )
    return _error(
        "organization_balance_nonzero",
        str(exc),
        HTTP_409_CONFLICT,
        {"balance": exc.balance},
    )


def library_project_name_conflict_handler(
    request: Request[Any, Any, Any],
    exc: LibraryProjectNameConflictError,
) -> Response[Any]:
    _log_handler_event("library.project_name_conflict", request, HTTP_409_CONFLICT, name=exc.name)
    return _error("project_name_conflict", str(exc), HTTP_409_CONFLICT)


def library_project_in_use_handler(
    request: Request[Any, Any, Any],
    exc: LibraryProjectInUseError,
) -> Response[Any]:
    blockers = [{"code": b.code, "count": b.count} for b in exc.blockers]
    _log_handler_event(
        "library.project_in_use", request, HTTP_409_CONFLICT, blockers=[b["code"] for b in blockers]
    )
    return _error("project_in_use", str(exc), HTTP_409_CONFLICT, {"blockers": blockers})


def asset_held_handler(request: Request[Any, Any, Any], exc: AssetHeldError) -> Response[Any]:
    # Kinds and counts only: never ids or names of the holding context's objects.
    holders = [{"kind": h.kind, "count": h.count} for h in exc.holders]
    _log_handler_event("library.asset_held", request, HTTP_409_CONFLICT, holders=holders)
    return _error("asset_held", str(exc), HTTP_409_CONFLICT, {"holders": holders})


def studio_error_handler(request: Request[Any, Any, Any], exc: StudioError) -> Response[Any]:
    # Only the stable code is logged — never document text, names or ids from the payload.
    _log_handler_event("studio.error", request, exc.status_code, code=exc.code)
    headers = None if exc.retry_after is None else {"Retry-After": str(exc.retry_after)}
    return _error(exc.code, exc.message, exc.status_code, exc.detail, headers=headers)


def external_provider_error_handler(
    request: Request[Any, Any, Any], exc: ExternalProviderError
) -> Response[Any]:
    # A connected account's failure (Suno, and the link itself). Only the stable code is logged:
    # the error carries nothing the provider sent.
    _log_handler_event("external_provider.error", request, exc.status_code, code=exc.code)
    headers = None if exc.retry_after is None else {"Retry-After": str(exc.retry_after)}
    return _error(exc.code, exc.message, exc.status_code, exc.detail, headers=headers)


def library_tag_name_conflict_handler(
    request: Request[Any, Any, Any],
    exc: LibraryTagNameConflictError,
) -> Response[Any]:
    _log_handler_event("library.tag_name_conflict", request, HTTP_409_CONFLICT, name=exc.name)
    return _error("tag_name_conflict", str(exc), HTTP_409_CONFLICT)


def job_in_progress_handler(
    request: Request[Any, Any, Any],
    exc: JobInProgressError,
) -> Response[Any]:
    _log_handler_event(
        "job.delete_refused_in_flight",
        request,
        HTTP_409_CONFLICT,
        job_id=str(exc.job_id),
        user_id=str(exc.user_id),
        job_status=exc.status,
    )
    return _error("job_in_progress", str(exc), HTTP_409_CONFLICT)


def library_bulk_tag_cap_handler(
    request: Request[Any, Any, Any],
    exc: LibraryBulkTagCapError,
) -> Response[Any]:
    _log_handler_event(
        "library.bulk_tag_cap_exceeded",
        request,
        HTTP_422_UNPROCESSABLE_ENTITY,
        cap=exc.cap,
        offenders=exc.over_cap_refs,
    )
    return _error(
        "tag_cap_exceeded",
        str(exc),
        HTTP_422_UNPROCESSABLE_ENTITY,
        {"asset_refs": exc.over_cap_refs, "cap": exc.cap},
    )


def legal_document_not_found_handler(
    request: Request[Any, Any, Any],
    exc: LegalDocumentNotFoundError,
) -> Response[Any]:
    _log_handler_event(
        "legal.document_not_found", request, HTTP_404_NOT_FOUND, doc_type=exc.doc_type
    )
    return _error("legal_document_not_found", str(exc), HTTP_404_NOT_FOUND)


def legal_submission_incomplete_handler(
    request: Request[Any, Any, Any],
    exc: LegalSubmissionIncompleteError,
) -> Response[Any]:
    _log_handler_event(
        "legal.acceptance_incomplete", request, HTTP_422_UNPROCESSABLE_ENTITY, **exc.detail
    )
    return _error(
        "legal_acceptance_incomplete", str(exc), HTTP_422_UNPROCESSABLE_ENTITY, exc.detail
    )


def legal_version_stale_handler(
    request: Request[Any, Any, Any],
    exc: LegalVersionStaleError,
) -> Response[Any]:
    _log_handler_event("legal.version_stale", request, HTTP_409_CONFLICT)
    return _error("legal_version_stale", str(exc), HTTP_409_CONFLICT, exc.detail)


def legal_acceptance_required_handler(
    request: Request[Any, Any, Any],
    exc: LegalAcceptanceRequiredError,
) -> Response[Any]:
    _log_handler_event("legal.acceptance_required", request, HTTP_428_PRECONDITION_REQUIRED)
    return _error("legal_acceptance_required", str(exc), HTTP_428_PRECONDITION_REQUIRED)


def legal_account_inactive_handler(
    request: Request[Any, Any, Any],
    exc: LegalAccountInactiveError,
) -> Response[Any]:
    # Same wire code as login/refresh for a deactivated user, so the client's
    # existing 401 -> refresh -> logout path handles it. Never log IP/UA.
    _log_handler_event(
        "legal.acceptance_rejected_inactive",
        request,
        HTTP_401_UNAUTHORIZED,
        user_id=str(exc.user_id),
        product_id=exc.product_id,
    )
    return _error("account_inactive", str(exc), HTTP_401_UNAUTHORIZED)


def nul_character_handler(
    request: Request[Any, Any, Any],
    exc: NulCharacterError,
) -> Response[Any]:
    # Not _log_handler_event: path, method and location are the whole of this event. Neither it
    # nor the response may carry the refused value or any other part of the request.
    logger.warning(
        "http.invalid_character",
        path=request.url.path,
        method=request.method,
        location=exc.location,
    )
    return _error("invalid_character", str(exc), HTTP_400_BAD_REQUEST, {"location": exc.location})


def idempotency_conflict_handler(
    request: Request[Any, Any, Any],
    exc: IdempotencyConflictError,
) -> Response[Any]:
    _log_handler_event("idempotency.conflict", request, HTTP_409_CONFLICT, level="info")
    return Response(
        content=ErrorEnvelope(
            error="idempotency_conflict",
            message=str(exc),
            status_code=HTTP_409_CONFLICT,
        ),
        status_code=HTTP_409_CONFLICT,
        headers={"Retry-After": "1"},
    )


def global_exception_handler(request: Request[Any, Any, Any], exc: Exception) -> Response[Any]:
    """Catch-all for any unhandled exception.

    Returns a generic ErrorEnvelope and logs the full traceback at error level.
    Never leaks internal details (exception class name, message, stack) to the client.

    Note: asyncio.CancelledError, KeyboardInterrupt, and SystemExit inherit from
    BaseException (not Exception) since Python 3.9 and cannot reach this handler.
    """
    _log_handler_event(
        "unhandled_exception",
        request,
        HTTP_500_INTERNAL_SERVER_ERROR,
        level="error",
        exc_info=exc,
        exc_type=type(exc).__qualname__,
    )
    return _error(
        "internal_error",
        "An unexpected error occurred.",
        HTTP_500_INTERNAL_SERVER_ERROR,
    )


def _build_openapi_config(settings: Settings) -> OpenAPIConfig:
    """Build the OpenAPI schema/docs configuration.

    Only called when ``settings.enable_docs`` is true — see ``create_app()``.
    """
    return OpenAPIConfig(
        title="Apex Generation API",
        version="0.4.4",
        description=(
            "Apex REST API for AI content generation.\n\n"
            "## Providers\n\n"
            "- **Aisha**: Custom workflow-based generation\n"
            "- **Grok**: xAI's image and video generation\n\n"
            "## Authentication\n\n"
            "Authentication is handled via OAuth2/JWT (implementation pending).\n"
        ),
        contact=Contact(name="API Support"),
        servers=[
            Server(
                url=f"http://{settings.api_host}:{settings.api_port}",
                description="Local development server",
            ),
        ],
        path="/docs",
    )


@asynccontextmanager
async def lifespan(app: Litestar) -> AsyncGenerator[None]:
    """Application lifespan manager.

    Initializes services on startup and cleans up on shutdown.
    """
    settings = get_settings()
    configure_logging(settings)

    logger.info("app.startup")
    # Never log settings.telegram_bot_token or any other SecretStr alongside this.
    logger.info(
        "app.build_info",
        build_sha=settings.build_sha,
        environment=settings.environment,
        grok_video_finalization_lease_seconds=settings.grok_video_finalization_lease_seconds,
        grok_moderation_billing_policy=settings.grok_moderation_billing_policy,
    )

    jwt_service = await init_services(settings)

    # Store JWT service in app state for auth guards
    app.state["jwt_service"] = jwt_service
    # Store token revocation service in app state for auth guards (issue #142)
    app.state["token_revocation"] = get_token_revocation_service()
    # Store legal registry in app state for auth_guard's legal enforcement
    app.state["legal_registry"] = get_legal_registry()

    try:
        yield
    finally:
        logger.info("app.shutdown")
        await shutdown_services()


def create_app() -> Litestar:
    # sourcery skip: inline-immediately-returned-variable
    """Create and configure Litestar application.

    Returns:
        Configured Litestar application instance.
    """
    settings = get_settings()
    configure_logging(settings)

    cors_config = build_cors_config(debug=settings.debug)

    # OpenAPI documentation — off by default; see Settings.enable_docs.
    openapi_config = _build_openapi_config(settings) if settings.enable_docs else None

    spike_routes: list[Any] = []
    spike_plugins: list[Any] = []
    spike_stores: dict[str, Any] = {}
    spike_middleware: list[Any] = []
    if settings.mcp_spike_enabled:
        from urllib.parse import urlsplit

        from litestar.stores.redis import RedisStore
        from litestar_mcp import LitestarMCP, MCPConfig

        from src.core.redis import get_operational_redis_client, init_operational_redis_pool
        from src.spike_mcp.mcp import get_account, spike_bearer_guard
        from src.spike_mcp.oauth import routes
        from src.spike_mcp.recorder import SpikeRecorder

        public = urlsplit(settings.mcp_spike_public_url)
        if (
            not settings.redis_url
            or not settings.mcp_spike_approve_secret
            or not settings.mcp_spike_user_email
            or public.scheme != "https"
            or not public.netloc
            or public.path != "/mcp"
            or public.query
            or public.fragment
            or settings.mcp_spike_issuer != f"{public.scheme}://{public.netloc}"
        ):
            raise ValueError(
                "MCP spike requires Redis, credentials, and exact HTTPS public URL and issuer"
            )
        init_operational_redis_pool(
            settings.redis_url,
            socket_connect_timeout=settings.redis_operational_socket_connect_timeout_seconds,
            socket_timeout=settings.redis_operational_socket_timeout_seconds,
            health_check_interval=settings.redis_health_check_interval_seconds,
            max_connections=settings.redis_operational_max_connections,
        )
        spike_stores["litestar_mcp_sessions"] = RedisStore(
            get_operational_redis_client(), namespace="mcp_spike:sessions"
        )
        spike_routes = [*routes, get_account]
        spike_plugins = [
            LitestarMCP(
                MCPConfig(
                    base_path="/mcp",
                    guards=[spike_bearer_guard],
                    allowed_origins=[
                        origin.strip()
                        for origin in settings.mcp_spike_allowed_origins.split(",")
                        if origin.strip() and origin.strip() != "*"
                    ],
                    allowed_hosts=[public.netloc],
                    enable_get_sse=False,
                    include_in_schema=False,
                    auto_output_schema=True,
                    name="Synthara",
                )
            )
        ]
        spike_middleware = [SpikeRecorder]

    return Litestar(
        route_handlers=[
            *spike_routes,
            HealthController,
            AdminHealthController,
            # Authentication (public)
            AuthController,
            OAuthController,  # /v1/auth/oauth/*
            # User management (authenticated)
            UserController,
            # Billing & payments
            BillingController,
            BillingPublicController,
            BillingWebhookController,
            # Organizations
            OrganizationController,
            # Admin
            AdminController,
            AdminManagementController,
            AdminNotificationController,
            AdminFeedbackController,
            PaymentProviderAdminController,
            # Generation (unified)
            UnifiedGenerationController,  # POST /v1/generate
            ProvidersController,  # GET /v1/providers
            # GPU Sessions
            GpuSessionController,  # /v1/sessions/*
            InternalGpuSessionController,  # /v1/internal/gpu-sessions/*
            ProvisioningController,  # /v1/provisioning/scripts/*, /v1/provisioning/webhook/*
            # Storage
            # Multipart uploads need the file limit plus framing slack. Keep this larger budget
            # scoped to storage; every other route keeps the historical image/video app limit.
            Router(
                path="/",
                route_handlers=[StorageController],
                request_max_body_size=settings.upload_request_max_body_bytes,
            ),
            # Jobs (unified, cross-provider)
            UnifiedJobController,
            # Real-time events (SSE)
            SSEController,
            # Library
            LibraryController,
            LibraryProjectController,
            LibraryTagController,
            # Media Project Studio (404 unless STUDIO_ENABLED and the product has "studio")
            StudioArtistController,
            StudioCastController,
            StudioChatController,
            StudioMemoryController,
            StudioProjectController,
            StudioRunController,
            StudioSunoGenerationController,
            StudioTakeController,
            StudioTimelineController,
            StudioStoryboardController,
            SunoAnalysisImportController,
            StudioTrackAudioController,
            StudioTrackController,
            # Suno link (404 unless SUNO_LINK_ENABLED, STUDIO_ENABLED and the product has "studio")
            SunoIntegrationController,
            SunoAccountController,
            SunoImportController,
            # Content proxy
            ContentProxyController,
            # Web Push
            PushController,
            # Legal documents & acceptance
            LegalController,
            # In-product problem reports
            FeedbackController,
        ],
        exception_handlers={
            HTTPException: http_exception_handler,
            NulCharacterError: nul_character_handler,
            InsufficientBalanceError: insufficient_balance_handler,
            AccountNotFoundError: account_not_found_handler,
            AccountInactiveError: account_inactive_handler,
            RefundNotEligibleError: refund_not_eligible_handler,
            PriceNotFoundError: price_not_found_handler,
            InvalidPricingRuleError: invalid_pricing_rule_handler,
            ModerationError: moderation_error_handler,
            PaymentVerificationError: payment_verification_handler,
            PaymentProviderDisabledError: payment_provider_disabled_handler,
            PayCurrencySuppressedError: pay_currency_suppressed_handler,
            OrganizationPermissionError: organization_permission_handler,
            OrganizationBalanceError: organization_balance_handler,
            LibraryProjectNameConflictError: library_project_name_conflict_handler,
            LibraryProjectInUseError: library_project_in_use_handler,
            AssetHeldError: asset_held_handler,
            LibraryTagNameConflictError: library_tag_name_conflict_handler,
            LibraryBulkTagCapError: library_bulk_tag_cap_handler,
            JobInProgressError: job_in_progress_handler,
            StudioError: studio_error_handler,
            ExternalProviderError: external_provider_error_handler,
            IdempotencyConflictError: idempotency_conflict_handler,
            LegalDocumentNotFoundError: legal_document_not_found_handler,
            LegalSubmissionIncompleteError: legal_submission_incomplete_handler,
            LegalVersionStaleError: legal_version_stale_handler,
            LegalAcceptanceRequiredError: legal_acceptance_required_handler,
            LegalAccountInactiveError: legal_account_inactive_handler,
            Exception: global_exception_handler,
        },
        dependencies=dependencies,
        # Every route: no U+0000 in a path, a query or a JSON body (400 invalid_character). A
        # before_request on a router, controller or handler would replace this one, so none may
        # be declared.
        before_request=refuse_nul_characters,
        # None, not Litestar's default LoggingConfig: that one replaces the root handler and gives
        # the "litestar" logger a plain stdlib handler of its own, which in debug mode prints each
        # traceback with its database values. configure_logging is the only logging setup.
        logging_config=None,
        lifespan=[lifespan],
        plugins=spike_plugins,
        stores=spike_stores,
        middleware=[
            *spike_middleware,
            ProductMiddleware,
            RequestLoggingMiddleware,
            DefineMiddleware(
                RateLimitMiddleware,
                config=build_rate_limit_config(settings),
            ),
        ],
        cors_config=cors_config,
        openapi_config=openapi_config,
        debug=settings.debug,
        signature_types=[UploadFile],
        request_max_body_size=settings.max_upload_size_bytes,
    )


# Application instance
app = create_app()
