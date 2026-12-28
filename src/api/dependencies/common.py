"""Dependency injection providers for Litestar."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator  # noqa: TC003
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx
import structlog
from litestar import Request  # noqa: TC002
from litestar.di import Provide
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002

from src.api.dependencies import mcp as mcp_wiring
from src.api.dependencies import suno as suno_wiring
from src.api.dependencies.request_context import provide_request_context
from src.api.middleware.rate_limit import init_rate_limiter
from src.api.security import JWTConfig, JWTService, PasswordService
from src.api.services.account_erasure import AccountErasureService
from src.api.services.admin_notifications import AdminNotificationService
from src.api.services.age_verification import AgeVerificationService
from src.api.services.audio_analysis.events import AudioAnalysisEvents
from src.api.services.audio_analysis.request import (
    AudioAnalysisLimits,
    AudioAnalysisRequestService,
)
from src.api.services.audio_analysis.sweep import AudioAnalysisSweeper, SweepSettings
from src.api.services.auth import AuthService
from src.api.services.billing import BillingService
from src.api.services.bundle_index import BundleIndexService
from src.api.services.content_proxy import ContentProxyService
from src.api.services.content_retention import ContentRetentionService
from src.api.services.email import EmailService, LogEmailService, ResendEmailService
from src.api.services.email_verification import EmailVerificationService
from src.api.services.event_bus import EventBus
from src.api.services.feedback import FeedbackService
from src.api.services.generation.provider_billing_policy import ProviderBillingPolicyRegistry
from src.api.services.generation.service import GenerationService
from src.api.services.github.token_provider import (
    GitHubTokenProvider,
    build_github_token_provider,
)
from src.api.services.gpu_session.billing_reconciler_worker import BillingReconcilerWorker
from src.api.services.gpu_session.cleanup_worker import OrphanedTunnelCleanupWorker
from src.api.services.gpu_session.closure import GpuSessionClosure
from src.api.services.gpu_session.command_service import GpuSessionCommandService
from src.api.services.gpu_session.command_sweep_worker import GpuSessionCommandSweepWorker
from src.api.services.gpu_session.credit_guard import SessionCreditGuard
from src.api.services.gpu_session.deployment_orchestration_worker import (
    DeploymentOrchestrationWorker,
)
from src.api.services.gpu_session.deployment_service import GpuSessionDeploymentService
from src.api.services.gpu_session.github_token_service import GpuSessionGitHubTokenService
from src.api.services.gpu_session.node_cooldown import (
    NodeCooldownStore,
    NullNodeCooldownStore,
    RedisNodeCooldownStore,
)
from src.api.services.gpu_session.operation_event_service import OperationEventService
from src.api.services.gpu_session.provisioning_worker import GpuProvisioningWorker
from src.api.services.gpu_session.service import GpuSessionService
from src.api.services.grok import GrokClient
from src.api.services.grok.factory import build_grok_job_service
from src.api.services.grok.job_service import GrokJobService
from src.api.services.grok.orphan_compensator import GrokOrphanCompensator
from src.api.services.health.checkers.workers import WorkerHeartbeatChecker
from src.api.services.health.service import HealthService
from src.api.services.health.worker import HealthSnapshotCleanupWorker, HealthSnapshotWorker
from src.api.services.idempotency import IdempotencyService
from src.api.services.jobs.sweep import JobSweepService
from src.api.services.legal.acceptance import LegalAcceptanceService
from src.api.services.legal.registry import LegalDocumentRegistry
from src.api.services.library import LibraryService
from src.api.services.library_holds import AssetHoldService
from src.api.services.library_project import LibraryProjectService
from src.api.services.library_tag import LibraryTagService
from src.api.services.media_ingest.factory import (
    build_media_ingest_service,
    build_provider_video_ingest_service,
)
from src.api.services.media_ingest.profile_log import VideoProfileOrigin
from src.api.services.model_studio.client import ModelStudioClient
from src.api.services.model_studio.orphan_compensator import ModelStudioOrphanCompensator
from src.api.services.model_studio.wan_job_service import WanJobService
from src.api.services.oauth import OAuthProviderRegistry, OAuthService, RedisOAuthFlowStore
from src.api.services.ops_event_bus import OpsEventBus
from src.api.services.organization import OrganizationService
from src.api.services.payment_currency_logos import LOGO_KEY_PREFIX, LogoCacheService
from src.api.services.payment_currency_sync import PaymentCurrencySyncService
from src.api.services.payment_provider_state import PaymentProviderStateService
from src.api.services.payments import GatewayRegistry, PaymentService
from src.api.services.payments.nowpayments_gateway import NowPaymentsGateway
from src.api.services.payments.stripe_gateway import StripeGateway
from src.api.services.pricing import PricingService
from src.api.services.provisioning_script import ProvisioningScriptService
from src.api.services.provisioning_webhook import ProvisioningWebhookService
from src.api.services.push import PushService, PywebpushSender
from src.api.services.session_termination import (
    SessionTerminationFactory,
    SessionTerminationService,
    make_session_termination_factory,
)
from src.api.services.signup_bonus import SignupBonusService
from src.api.services.sse_ticket import SSETicketService
from src.api.services.storage import R2StorageService, R2StorageSettings, StorageError
from src.api.services.studio_final_cuts.assembler import build_final_cut_assembler
from src.api.services.studio_final_cuts.events import StudioFinalCutEvents
from src.api.services.studio_final_cuts.request import StudioFinalCutService
from src.api.services.studio_takes.events import StudioTakeEvents
from src.api.services.studio_takes.request import StudioTakeService
from src.api.services.studio_takes.submitter import StudioTakeSubmitter
from src.api.services.suno_analysis import SunoAnalysisImportService
from src.api.services.suno_cover import SunoCoverImportService
from src.api.services.suno_generation.keep import SunoSongKeepService
from src.api.services.suno_generation.processor import SunoGenerationProcessor
from src.api.services.suno_generation.queries import SunoGenerationQueries
from src.api.services.suno_generation.submit import SunoGenerationService
from src.api.services.suno_import import SunoSongImportService
from src.api.services.telegram.sender import HttpxTelegramSender
from src.api.services.token_revocation import TokenRevocationService
from src.api.services.unified_jobs import UnifiedJobService
from src.api.services.user import UserService
from src.api.services.user_content import UserContentService
from src.api.services.video_jobs.download import VideoDownloadClient
from src.api.services.video_jobs.materializer import RemoteVideoMaterializer
from src.api.services.video_jobs.receipts import (
    AcceptedTaskReceipts,
    build_accepted_task_receipts,
)
from src.api.services.video_jobs.reconciler import (
    AcceptedTaskReconcilerWorker,
    build_receipt_reconciler_worker,
)
from src.api.services.video_jobs.transition import make_transition_service_factory
from src.api.services.video_jobs.worker import AsyncVideoJobWorker
from src.api.services.workflow import WorkflowService
from src.core.config import Settings, get_settings
from src.core.enums import Provider, WorkerMode
from src.core.llm_tracing import force_tracing_off
from src.core.product import ProductConfig  # noqa: TC001
from src.core.product_registry import get_product_config_by_slug
from src.core.redis import get_redis_client
from src.db import DatabaseManager, init_db
from src.db.repositories import (
    LegalAcceptanceRepository,
    UserIdentityRepository,
    UserRepository,
)
from src.llm.registry import LlmModelRegistry
from src.studio.chat.supervisor import ChatTaskSupervisor
from src.studio.constraints import SUNO_SONGS_PER_GENERATION
from src.studio.pricing import FixedStudioPrices, StudioPriceBook
from src.studio.services.artist import ArtistService
from src.studio.services.artwork import ArtworkService
from src.studio.services.cast import CastService
from src.studio.services.chat import ChatService
from src.studio.services.chat_context import ArtistChatContextAssembler
from src.studio.services.chat_events import StudioChatEvents
from src.studio.services.export import ExportService
from src.studio.services.importer import SunoImportService
from src.studio.services.memory import MemoryService
from src.studio.services.memory_draft import MemoryDraftService
from src.studio.services.project import StudioProjectService
from src.studio.services.project_deletion_guard import (
    StudioProjectArtworkRelease,
    StudioProjectDeletionGuard,
)
from src.studio.services.run import StudioRunService
from src.studio.services.run_events import StudioRunEvents
from src.studio.services.storyboard import StoryboardService
from src.studio.services.suno_generation_events import SunoGenerationEvents
from src.studio.services.timeline import TimelineService
from src.studio.services.track import TrackService
from src.studio.services.track_audio import TrackAudioService
from src.studio.services.track_release import TrackReleaseService
from src.studio.services.version import DocumentVersionService
from src.workers.account_erasure import AccountErasureWorker
from src.workers.aisha_job_poller import AishaJobPoller, AishaPollerConfig
from src.workers.audio_analysis_sweep import AudioAnalysisSweepWorker
from src.workers.content_retention import ContentRetentionWorker
from src.workers.mcp_oauth_sweep import McpOAuthSweepWorker
from src.workers.payment_currency_sync import PaymentCurrencySyncWorker
from src.workers.push_dispatcher import PushDispatcher
from src.workers.studio_chat import StudioChatSweepWorker
from src.workers.studio_final_cut import StudioFinalCutWorker
from src.workers.studio_run import StudioRunWorker
from src.workers.studio_take import StudioTakeWorker
from src.workers.suno_generation import SunoGenerationWorker
from src.workers.telegram_dispatcher import TelegramDispatcher
from src.workers.telegram_link_poller import TelegramLinkPoller
from src.workers.token_cleanup import TokenCleanupWorker

if TYPE_CHECKING:
    from src.api.services.generation.base import GenerationProvider
    from src.api.services.media_ingest import MediaIngestService
    from src.api.services.video_jobs.protocol import AsyncVideoJobService, OrphanTaskCompensator
    from src.workers.base import PeriodicWorker

logger = structlog.get_logger(__name__)

# -----------------------------------------------------------------------------
# Service container (single global, initialized at app startup)
# -----------------------------------------------------------------------------


@dataclass
class ServiceContainer:
    """Container for all singleton services.

    Centralizes service instances in a single object, avoiding
    multiple module-level globals and long `global` declarations.
    """

    aisha_job_poller: AishaJobPoller | None = None
    workflow_service: WorkflowService | None = None
    r2_storage: R2StorageService | None = None
    r2_public_assets_storage: R2StorageService | None = None
    db_manager: DatabaseManager | None = None
    jwt_service: JWTService | None = None
    token_revocation_service: TokenRevocationService | None = None
    # One construction rule for SessionTerminationService (closure over the shared
    # token-revocation service + ops bus); used by request scope and singletons.
    session_termination_factory: SessionTerminationFactory | None = None
    legal_registry: LegalDocumentRegistry | None = None
    # OAuth sign-in: provider clients (per product) + their shared HTTP client
    oauth_registry: OAuthProviderRegistry | None = None
    oauth_http_client: httpx.AsyncClient | None = None
    password_service: PasswordService | None = None
    billing_service: BillingService | None = None
    payment_provider_state_service: PaymentProviderStateService | None = None
    signup_bonus_service: SignupBonusService | None = None
    payment_service: PaymentService | None = None
    payment_currency_sync_service: PaymentCurrencySyncService | None = None
    payment_currency_sync_worker: PaymentCurrencySyncWorker | None = None
    grok_job_service: GrokJobService | None = None
    grok_video_worker: AsyncVideoJobWorker | None = None
    model_studio_client: ModelStudioClient | None = None
    wan_job_service: WanJobService | None = None
    wan_video_worker: AsyncVideoJobWorker | None = None
    receipt_db_manager: DatabaseManager | None = None
    receipt_store: AcceptedTaskReceipts | None = None
    grok_receipt_reconciler_worker: AcceptedTaskReconcilerWorker | None = None
    wan_receipt_reconciler_worker: AcceptedTaskReconcilerWorker | None = None
    email_service: EmailService | None = None
    email_verification_service: EmailVerificationService | None = None
    unified_job_service: UnifiedJobService | None = None
    token_cleanup_worker: TokenCleanupWorker | None = None
    mcp_oauth_sweep_worker: McpOAuthSweepWorker | None = None
    # Studio planner runs (only when STUDIO_ENABLED and STUDIO_RUNS_ENABLED): the model registry
    # serves the request-side service; the HTTP client, executor and worker exist only in a
    # process that runs the worker.
    llm_registry: LlmModelRegistry | None = None
    llm_http_client: httpx.AsyncClient | None = None
    studio_run_worker: StudioRunWorker | None = None
    # Studio artist chat (only when STUDIO_ENABLED and STUDIO_CHAT_ENABLED): the supervisor owns
    # the asyncio tasks that write replies and memory drafts in THIS (API) process; the sweep
    # worker fails and refunds the ones whose task died with its process.
    studio_chat_supervisor: ChatTaskSupervisor | None = None
    studio_chat_sweep_worker: StudioChatSweepWorker | None = None
    # Suno generation (only when generation is served, and workers run here)
    suno_generation_worker: SunoGenerationWorker | None = None
    studio_take_worker: StudioTakeWorker | None = None
    studio_final_cut_worker: StudioFinalCutWorker | None = None
    audio_analysis_sweep_worker: AudioAnalysisSweepWorker | None = None
    content_retention_worker: ContentRetentionWorker | None = None
    account_erasure_worker: AccountErasureWorker | None = None
    media_ingestor: MediaIngestService | None = None
    provider_video_ingestor: MediaIngestService | None = None
    generation_service: GenerationService | None = None
    event_bus: EventBus | None = None
    sse_ticket_service: SSETicketService | None = None
    health_service: HealthService | None = None
    health_snapshot_worker: HealthSnapshotWorker | None = None
    health_snapshot_cleanup_worker: HealthSnapshotCleanupWorker | None = None
    health_http_client: httpx.AsyncClient | None = None
    # GPU session stack (optional — requires Vast.ai + CF configuration)
    gpu_session_service: GpuSessionService | None = None
    gpu_provisioning_worker: GpuProvisioningWorker | None = None
    orphaned_tunnel_cleanup_worker: OrphanedTunnelCleanupWorker | None = None
    billing_reconciler_worker: BillingReconcilerWorker | None = None
    gpu_session_command_sweep_worker: GpuSessionCommandSweepWorker | None = None
    gpu_session_http_client: httpx.AsyncClient | None = None
    bundle_index: BundleIndexService | None = None
    # Operation receiver + command queue — initialized whenever the DB is available
    # (not GPU-stack-gated; the claim endpoint must 204 cleanly even without Vast.ai/CF)
    operation_event_service: OperationEventService | None = None
    gpu_session_command_service: GpuSessionCommandService | None = None
    # GitHub credential for the private repos: ONE provider per process (its token cache is
    # the point). Built whenever the DB is up — the node token endpoint answers 503, not
    # 404, in a process without Vast.ai/CF. `None` provider = auth mode `none`.
    github_http_client: httpx.AsyncClient | None = None
    github_token_provider: GitHubTokenProvider | None = None
    gpu_session_github_token_service: GpuSessionGitHubTokenService | None = None
    # Bootstrap script delivery + provisioner failure webhook (D3)
    provisioning_script_service: ProvisioningScriptService | None = None
    provisioning_webhook_service: ProvisioningWebhookService | None = None
    # P4: deployment orchestration (attach/remove additional models on a session)
    gpu_session_deployment_service: GpuSessionDeploymentService | None = None
    deployment_orchestration_worker: DeploymentOrchestrationWorker | None = None
    # Web Push (optional — requires VAPID keys + Redis)
    push_service: PushService | None = None
    push_dispatcher: PushDispatcher | None = None
    # Ops events (admin notifications) — always constructed; enabled=False no-ops without Redis
    ops_event_bus: OpsEventBus | None = None
    # Telegram ops notifications (optional — requires bot token + Redis)
    telegram_sender: HttpxTelegramSender | None = None
    telegram_dispatcher: TelegramDispatcher | None = None
    telegram_link_poller: TelegramLinkPoller | None = None
    admin_notification_service: AdminNotificationService | None = None


_services = ServiceContainer()


# -----------------------------------------------------------------------------
# ComfyUI dependencies
# -----------------------------------------------------------------------------


def get_workflow_service() -> WorkflowService:
    """Provide workflow service instance.

    Returns:
        Singleton workflow service.

    Raises:
        RuntimeError: If service not initialized.
    """
    if _services.workflow_service is None:
        raise RuntimeError("Workflow service not initialized")
    return _services.workflow_service


# -----------------------------------------------------------------------------
# Storage dependencies
# -----------------------------------------------------------------------------


def get_r2_storage() -> R2StorageService:
    """Provide R2 storage service instance.

    Returns:
        Singleton R2 storage service.

    Raises:
        RuntimeError: If storage not initialized.
    """
    if _services.r2_storage is None:
        raise RuntimeError("R2 storage not initialized")
    return _services.r2_storage


async def get_db_session() -> AsyncGenerator[AsyncSession]:
    """Provide database session for request scope.

    Yields:
        Database session that auto-commits on success.
    """
    if _services.db_manager is None:
        raise RuntimeError("Database not initialized")

    async with _services.db_manager.session() as session:
        yield session


def get_user_content(
    r2_storage: R2StorageService,
    session: AsyncSession,
    settings: Settings,
    product_id: str,
) -> UserContentService:
    """Provide user content service.

    Creates a new instance per request with the injected session.

    Args:
        r2_storage: R2 storage service.
        session: Database session.
        settings: Application settings.
        product_id: Product slug from ProductMiddleware.

    Returns:
        Configured UserContentService.
    """
    if _services.media_ingestor is None:
        raise RuntimeError("media ingest service is not initialized")
    return UserContentService(
        storage=r2_storage,
        session=session,
        product_id=product_id,
        retention_days=settings.retention_days,
        video_max_seconds=settings.media_video_max_duration_seconds,
        media_ingestor=_services.media_ingestor,
    )


# -----------------------------------------------------------------------------
# Auth & User dependencies
# -----------------------------------------------------------------------------


def get_jwt_service() -> JWTService:
    """Provide JWT service singleton.

    Returns:
        JWTService instance.

    Raises:
        RuntimeError: If not initialized.
    """
    if _services.jwt_service is None:
        raise RuntimeError("JWT service not initialized")
    return _services.jwt_service


def build_mcp_token_verifier(settings: Settings) -> mcp_wiring.McpTokenVerifier:
    """The verifier behind the MCP bearer guard; it opens a session per verification.

    Raises:
        RuntimeError: If services are not initialized.
    """
    if _services.db_manager is None:
        raise RuntimeError("Database not initialized")
    return mcp_wiring.McpTokenVerifier(
        settings=settings,
        revocation=get_token_revocation_service(),
        session_scope=_services.db_manager.session,
    )


def get_token_revocation_service() -> TokenRevocationService:
    """Provide TokenRevocationService singleton.

    Returns:
        TokenRevocationService instance (a working no-op if redis_url is
        unset — see the service docstring for the fail-open posture).

    Raises:
        RuntimeError: If not initialized.
    """
    if _services.token_revocation_service is None:
        raise RuntimeError("TokenRevocationService not initialized")
    return _services.token_revocation_service


def get_password_service() -> PasswordService:
    """Provide password service singleton.

    Returns:
        PasswordService instance.

    Raises:
        RuntimeError: If not initialized.
    """
    if _services.password_service is None:
        raise RuntimeError("Password service not initialized")
    return _services.password_service


def get_legal_registry() -> LegalDocumentRegistry:
    """Provide the process-wide legal document registry.

    Raises:
        RuntimeError: If not initialized.
    """
    if _services.legal_registry is None:
        raise RuntimeError("Legal document registry not initialized")
    return _services.legal_registry


def get_legal_acceptance_service(session: AsyncSession) -> LegalAcceptanceService:
    """Provide the legal acceptance service for request scope.

    Args:
        session: Database session.

    Returns:
        LegalAcceptanceService bound to the request session.
    """
    return LegalAcceptanceService(
        registry=get_legal_registry(),
        repository=LegalAcceptanceRepository(session),
        session=session,
    )


def get_auth_service(session: AsyncSession) -> AuthService:
    """Provide auth service for request scope.

    Args:
        session: Database session.

    Returns:
        AuthService instance with email verification.
    """
    repository = UserRepository(session)
    return AuthService(
        repository=repository,
        jwt_service=get_jwt_service(),
        password_service=get_password_service(),
        session=session,
        email_verification_service=get_email_verification_service(),
        ops_event_bus=get_ops_event_bus(),
        token_revocation_service=get_token_revocation_service(),
        legal_acceptance_service=get_legal_acceptance_service(session),
        session_termination=get_session_termination_service(session),
    )


def get_session_termination_service(session: AsyncSession) -> SessionTerminationService:
    """Provide the "terminate all sessions of user X" service for request scope.

    Args:
        session: Database session.

    Returns:
        SessionTerminationService bound to the request session (never commits).
    """
    if _services.session_termination_factory is None:
        raise RuntimeError("Session termination factory not initialized")
    return _services.session_termination_factory(session, UserRepository(session))


def get_oauth_registry() -> OAuthProviderRegistry:
    """Provide the process-wide OAuth provider registry.

    Raises:
        RuntimeError: If not initialized.
    """
    if _services.oauth_registry is None:
        raise RuntimeError("OAuth provider registry not initialized")
    return _services.oauth_registry


def get_oauth_service(session: AsyncSession) -> OAuthService:
    """Provide the OAuth service for request scope.

    The flow store uses the default short-lived Redis pool; it is only touched
    once a provider is enabled, which ``Settings.validate_oauth_config`` ties
    to ``REDIS_URL`` being set.

    Args:
        session: Database session.

    Returns:
        OAuthService bound to the request session.
    """
    return OAuthService(
        registry=get_oauth_registry(),
        store=RedisOAuthFlowStore(get_redis_client),
        identity_repo=UserIdentityRepository(session),
        user_repo=UserRepository(session),
        auth_service=get_auth_service(session),
        sessions=get_session_termination_service(session),
        signup_bonus=get_signup_bonus_service(),
        session=session,
        settings=get_settings(),
    )


def get_user_service(session: AsyncSession) -> UserService:
    """Provide user service for request scope.

    Args:
        session: Database session.

    Returns:
        UserService instance.
    """
    repository = UserRepository(session)
    return UserService(
        repository=repository,
        password_service=get_password_service(),
        age_verification_service=AgeVerificationService(),
        legal_acceptance_service=get_legal_acceptance_service(session),
        identity_repository=UserIdentityRepository(session),
        session_termination=get_session_termination_service(session),
    )


def get_email_service() -> EmailService:
    """Provide email service singleton.

    Returns:
        Configured EmailService (Log or Resend depending on settings).

    Raises:
        RuntimeError: If not initialized.
    """
    if _services.email_service is None:
        raise RuntimeError("Email service not initialized")
    return _services.email_service


def get_email_verification_service() -> EmailVerificationService:
    """Provide email verification service singleton."""
    if _services.email_verification_service is None:
        raise RuntimeError("Email verification service not initialized")
    return _services.email_verification_service


# -----------------------------------------------------------------------------
# Grok dependency providers
# -----------------------------------------------------------------------------


def get_grok_job_service() -> GrokJobService | None:
    """Provide Grok job service (None if not configured)."""
    return _services.grok_job_service


def get_model_studio_client() -> ModelStudioClient | None:
    """Provide the Model Studio client (None if not configured)."""
    return _services.model_studio_client


def get_wan_job_service() -> WanJobService | None:
    """Provide the Wan job service (None if not configured)."""
    return _services.wan_job_service


# -----------------------------------------------------------------------------
# Unified job dependency providers
# -----------------------------------------------------------------------------


def get_unified_job_service() -> UnifiedJobService:
    """Provide unified job service singleton."""
    if _services.unified_job_service is None:
        raise RuntimeError("Unified job service not initialized")
    return _services.unified_job_service


def get_generation_service() -> GenerationService:
    """Provide GenerationService singleton."""
    if _services.generation_service is None:
        raise RuntimeError("GenerationService not initialized")
    return _services.generation_service


# -----------------------------------------------------------------------------
# Billing dependencies
# -----------------------------------------------------------------------------


def get_event_bus() -> EventBus:
    """Provide EventBus singleton."""
    if _services.event_bus is None:
        raise RuntimeError("EventBus not initialized")
    return _services.event_bus


def get_ops_event_bus() -> OpsEventBus:
    """Provide OpsEventBus singleton."""
    if _services.ops_event_bus is None:
        raise RuntimeError("OpsEventBus not initialized")
    return _services.ops_event_bus


def get_sse_ticket_service() -> SSETicketService:
    """Provide SSETicketService singleton."""
    if _services.sse_ticket_service is None:
        raise RuntimeError("SSETicketService not initialized")
    return _services.sse_ticket_service


def get_billing_service() -> BillingService:
    """Provide the process-wide BillingService singleton.

    Raises:
        RuntimeError: If not initialized.
    """
    if _services.billing_service is None:
        raise RuntimeError("BillingService not initialized")
    return _services.billing_service


def get_idempotency_service() -> IdempotencyService:
    """Provide IdempotencyService instance."""
    settings = get_settings()
    return IdempotencyService(
        ttl_hours=settings.idempotency_key_ttl_hours,
        processing_stale_after_seconds=settings.idempotency_processing_stale_seconds,
    )


def get_pricing_service() -> PricingService:
    """Provide PricingService singleton."""
    return PricingService()


def get_organization_service() -> OrganizationService:
    """Provide OrganizationService singleton."""
    return OrganizationService()


def get_payment_service() -> PaymentService:
    """Provide PaymentService singleton."""
    if _services.payment_service is None:
        raise RuntimeError("PaymentService not initialized")
    return _services.payment_service


def get_payment_provider_state_service() -> PaymentProviderStateService:
    """Provide the runtime payment provider state service singleton."""
    if _services.payment_provider_state_service is None:
        raise RuntimeError("PaymentProviderStateService not initialized")
    return _services.payment_provider_state_service


def get_signup_bonus_service() -> SignupBonusService:
    """Provide the sign-up bonus service singleton."""
    if _services.signup_bonus_service is None:
        raise RuntimeError("SignupBonusService not initialized")
    return _services.signup_bonus_service


def get_payment_currency_sync_service() -> PaymentCurrencySyncService:
    """Provide the payment currency catalog sync service singleton.

    Raises:
        RuntimeError: If not initialized (requires R2 to be configured).
    """
    if _services.payment_currency_sync_service is None:
        raise RuntimeError(
            "PaymentCurrencySyncService not initialized (requires R2 to be configured)"
        )
    return _services.payment_currency_sync_service


def build_gateway_registry(settings: Settings) -> GatewayRegistry:
    """Build the default complete payment gateway registry."""
    return GatewayRegistry([StripeGateway(settings), NowPaymentsGateway(settings)])


# -----------------------------------------------------------------------------
# Settings
# -----------------------------------------------------------------------------


def get_health_service() -> HealthService:
    """Provide HealthService singleton."""
    if _services.health_service is None:
        raise RuntimeError("HealthService not initialized")
    return _services.health_service


def get_gpu_session_closure() -> GpuSessionClosure:
    """Works without a GPU stack: then there is nothing to stop."""
    return GpuSessionClosure(_services.gpu_session_service)


def get_gpu_session_service() -> GpuSessionService:
    """Provide GpuSessionService singleton (503 if GPU stack not configured)."""
    if _services.gpu_session_service is None:
        from litestar.exceptions import ServiceUnavailableException

        raise ServiceUnavailableException(
            detail="GPU session service not available (Vast.ai/CF not configured)"
        )
    return _services.gpu_session_service


def get_operation_event_service() -> OperationEventService:
    """Provide OperationEventService singleton (503 if DB not initialized)."""
    if _services.operation_event_service is None:
        from litestar.exceptions import ServiceUnavailableException

        raise ServiceUnavailableException(detail="Operation event service not available")
    return _services.operation_event_service


def get_gpu_session_command_service() -> GpuSessionCommandService:
    """Provide GpuSessionCommandService singleton (503 if DB not initialized)."""
    if _services.gpu_session_command_service is None:
        from litestar.exceptions import ServiceUnavailableException

        raise ServiceUnavailableException(detail="GPU session command service not available")
    return _services.gpu_session_command_service


def get_gpu_session_github_token_service() -> GpuSessionGitHubTokenService:
    """Provide GpuSessionGitHubTokenService singleton (503 if DB not initialized)."""
    if _services.gpu_session_github_token_service is None:
        from litestar.exceptions import ServiceUnavailableException

        raise ServiceUnavailableException(detail="GitHub token service not available")
    return _services.gpu_session_github_token_service


def get_provisioning_script_service() -> ProvisioningScriptService:
    """Provide ProvisioningScriptService singleton (503 if GPU stack not configured)."""
    if _services.provisioning_script_service is None:
        from litestar.exceptions import ServiceUnavailableException

        raise ServiceUnavailableException(detail="Provisioning script service not available")
    return _services.provisioning_script_service


def get_provisioning_webhook_service() -> ProvisioningWebhookService:
    """Provide ProvisioningWebhookService singleton (503 if GPU stack not configured).

    Deliberately depends on GpuSessionService (always constructed whenever the GPU
    stack is configured, regardless of WORKER_MODE) rather than GpuProvisioningWorker
    (only constructed when this process also runs workers) — the provisioner's
    failure webhook can land on any apex replica, including an api_only one.
    """
    if _services.provisioning_webhook_service is None:
        from litestar.exceptions import ServiceUnavailableException

        raise ServiceUnavailableException(detail="Provisioning webhook service not available")
    return _services.provisioning_webhook_service


def get_gpu_session_deployment_service() -> GpuSessionDeploymentService:
    """Provide GpuSessionDeploymentService singleton (503 if GPU stack not configured)."""
    if _services.gpu_session_deployment_service is None:
        from litestar.exceptions import ServiceUnavailableException

        raise ServiceUnavailableException(
            detail="GPU session deployment service not available (Vast.ai/CF not configured)"
        )
    return _services.gpu_session_deployment_service


def get_push_service() -> PushService:
    """Provide PushService singleton (503 if push is not configured)."""
    if _services.push_service is None:
        from litestar.exceptions import ServiceUnavailableException

        raise ServiceUnavailableException(
            detail="Push notifications not available (VAPID keys/Redis not configured)"
        )
    return _services.push_service


def get_admin_notification_service() -> AdminNotificationService:
    """Provide the process-wide AdminNotificationService singleton.

    Single instance for the whole process (like BillingService) because it
    lazily caches the resolved Telegram bot username across calls — a
    per-request instance would re-fetch getMe() on every request.
    """
    if _services.admin_notification_service is None:
        raise RuntimeError("AdminNotificationService not initialized")
    return _services.admin_notification_service


def get_content_proxy(
    r2_storage: R2StorageService,
    settings: Settings,
) -> ContentProxyService:
    """Provide ContentProxyService per-request."""
    return ContentProxyService(storage=r2_storage, settings=settings)


def get_library_service(session: AsyncSession) -> LibraryService:
    """Provide LibraryService per-request."""
    return LibraryService(session=session)


def build_library_project_service(
    session: AsyncSession, *, retention_days: int
) -> LibraryProjectService:
    """Wire Studio's library-project deletion guard and artwork-release hook once."""
    holds = AssetHoldService(session, retention_days=retention_days)
    return LibraryProjectService(
        session=session,
        deletion_guards=(StudioProjectDeletionGuard(),),
        deletion_hooks=(StudioProjectArtworkRelease(holds),),
    )


def get_library_project_service(session: AsyncSession, settings: Settings) -> LibraryProjectService:
    """Provide LibraryProjectService with Studio's project-delete ports wired in."""
    return build_library_project_service(session, retention_days=settings.retention_days)


def get_library_tag_service(session: AsyncSession) -> LibraryTagService:
    """Provide LibraryTagService per-request."""
    return LibraryTagService(session=session)


def get_studio_artist_service(session: AsyncSession) -> ArtistService:
    """Provide the studio ArtistService per-request."""
    return ArtistService(session)


def get_studio_cast_service(session: AsyncSession, settings: Settings) -> CastService:
    """Provide the studio CastService per-request, with the library's hold service.

    The hold service takes its retention clock (``Settings.retention_days``) from here: it reads
    no settings itself. Both share the request session, so a hold and the reference that owns it
    are written in one transaction.
    """
    return CastService(session, AssetHoldService(session, retention_days=settings.retention_days))


def get_studio_memory_service(session: AsyncSession) -> MemoryService:
    """Provide the studio MemoryService per-request."""
    return MemoryService(session)


def get_studio_project_service(session: AsyncSession, settings: Settings) -> StudioProjectService:
    """Provide StudioProjectService with the library hold lifecycle."""
    return StudioProjectService(
        session, AssetHoldService(session, retention_days=settings.retention_days)
    )


def get_studio_artwork_service(session: AsyncSession, settings: Settings) -> ArtworkService:
    """Provide ArtworkService and its transaction-sharing library hold service."""
    return ArtworkService(
        session, AssetHoldService(session, retention_days=settings.retention_days)
    )


def get_studio_track_service(session: AsyncSession, settings: Settings) -> TrackService:
    """Provide the studio TrackService per-request, with the library's hold service.

    A track delete releases the holds its audio versions took, in the request's transaction.
    """
    return TrackService(session, AssetHoldService(session, retention_days=settings.retention_days))


def get_studio_track_audio_service(session: AsyncSession, settings: Settings) -> TrackAudioService:
    """Provide the studio TrackAudioService per-request, with the library's hold service.

    Both share the request session, so a hold and the audio version that owns it are written in
    one transaction.
    """
    return TrackAudioService(
        session, AssetHoldService(session, retention_days=settings.retention_days)
    )


def get_studio_track_release_service(session: AsyncSession) -> TrackReleaseService:
    """Provide the track release service per request."""
    return TrackReleaseService(session)


def get_studio_storyboard_service(session: AsyncSession) -> StoryboardService:
    return StoryboardService(session)


def get_studio_take_service(
    session: AsyncSession,
    settings: Settings,
    pricing_service: PricingService,
    library_service: LibraryService,
    content_proxy: ContentProxyService,
) -> StudioTakeService:
    """Provide the shot take request side per-request (it queues; it never calls the provider).

    The hold service, the library's delete and the request share the one session, so a pick and
    its hold are written in one transaction.
    """
    return StudioTakeService(
        session,
        pricing=pricing_service,
        billing=get_billing_service(),
        holds=AssetHoldService(session, retention_days=settings.retention_days),
        library=library_service,
        content_proxy=content_proxy,
        settings=settings,
        events=StudioTakeEvents(_services.event_bus),
    )


def get_studio_final_cut_service(
    session: AsyncSession, settings: Settings
) -> StudioFinalCutService:
    """Provide the final cut request side per-request (it queues; it never encodes).

    The hold service shares the session, so a delete and its hold release are one transaction.
    """
    return StudioFinalCutService(
        session,
        billing=get_billing_service(),
        holds=AssetHoldService(session, retention_days=settings.retention_days),
        settings=settings,
        events=StudioFinalCutEvents(_services.event_bus),
    )


def get_audio_analysis_request_service(
    session: AsyncSession, settings: Settings
) -> AudioAnalysisRequestService:
    """Provide the audio-analysis request side per-request (it queues; it never analyzes)."""
    return AudioAnalysisRequestService(
        session,
        limits=AudioAnalysisLimits(
            max_duration_seconds=settings.audio_analysis_max_duration_seconds,
            active_jobs_per_user=settings.audio_analysis_active_jobs_per_user,
            jobs_per_user_per_hour=settings.audio_analysis_jobs_per_user_per_hour,
        ),
        events=AudioAnalysisEvents(_services.event_bus),
    )


def get_suno_analysis_import_service(session: AsyncSession) -> SunoAnalysisImportService:
    stack = suno_wiring.get_suno_stack()
    return SunoAnalysisImportService(session, accounts=stack.accounts, suno=stack.client)


def get_studio_timeline_service(session: AsyncSession) -> TimelineService:
    """Provide the studio TimelineService (realized timelines and their exports) per-request."""
    return TimelineService(session)


def get_studio_version_service(session: AsyncSession) -> DocumentVersionService:
    """Provide the studio DocumentVersionService per-request."""
    return DocumentVersionService(session)


def get_studio_export_service(session: AsyncSession) -> ExportService:
    """Provide the studio ExportService per-request."""
    return ExportService(session)


def get_suno_import_service(session: AsyncSession) -> SunoImportService:
    """Provide the studio SunoImportService per-request (same session, so one transaction)."""
    return SunoImportService(session, versions=DocumentVersionService(session))


def get_suno_song_import_service(
    session: AsyncSession, user_content: UserContentService, settings: Settings
) -> SunoSongImportService:
    """Provide the Suno song import per-request (only reachable behind ``suno_link_guard``).

    The upload and every studio service share the request session, so an import is written in
    one transaction; the route commits.
    """
    stack = suno_wiring.get_suno_stack()
    return SunoSongImportService(
        session,
        accounts=stack.accounts,
        suno=stack.client,
        fetcher=stack.fetcher,
        uploads=user_content,
        importer=get_suno_import_service(session),
        audio=get_studio_track_audio_service(session, settings),
        timelines=get_studio_timeline_service(session),
        settings=settings,
    )


def get_suno_cover_import_service(
    session: AsyncSession, user_content: UserContentService, settings: Settings
) -> SunoCoverImportService:
    """Provide the request-scoped Suno cover importer behind the Suno link guard."""
    stack = suno_wiring.get_suno_stack()
    return SunoCoverImportService(
        session,
        accounts=stack.accounts,
        suno=stack.client,
        fetcher=stack.fetcher,
        uploads=user_content,
        settings=settings,
    )


def get_suno_generation_queries(session: AsyncSession) -> SunoGenerationQueries:
    """Provide the Suno generation reads per-request."""
    return SunoGenerationQueries(session)


def get_suno_generation_service(session: AsyncSession, settings: Settings) -> SunoGenerationService:
    """Provide the Suno generation request side per-request (commit-free; the route commits,
    then publishes). Only reachable behind ``suno_generation_guard``, so the Suno stack exists.
    """
    return SunoGenerationService(
        session,
        accounts=suno_wiring.get_suno_stack().accounts,
        export=get_studio_export_service(session),
        queries=get_suno_generation_queries(session),
        settings=settings,
        events=SunoGenerationEvents(_services.event_bus),
    )


def get_suno_song_keep_service(
    session: AsyncSession, user_content: UserContentService, settings: Settings
) -> SunoSongKeepService:
    """Provide keeping a generated song per-request: the Suno import, on the same session."""
    return SunoSongKeepService(
        session, imports=get_suno_song_import_service(session, user_content, settings)
    )


def prices_from_settings(settings: Settings) -> FixedStudioPrices:
    """Build the immutable Studio price book from its existing settings."""
    return FixedStudioPrices(
        runs=settings.studio_run_prices,
        chat_message_tokens=settings.studio_chat_message_price,
        memory_draft_tokens=settings.studio_memory_draft_price,
    )


def get_studio_price_book(settings: Settings) -> StudioPriceBook:
    """Provide a request-scoped view of the configured Studio prices."""
    return prices_from_settings(settings)


def get_studio_run_service(session: AsyncSession, settings: Settings) -> StudioRunService:
    """Provide the studio StudioRunService per-request (commit-free; the route commits, then publishes).

    Only reachable behind ``studio_runs_guard``, so the shared LLM registry exists whenever this
    runs (the service itself only routes by key, so it is not handed the registry).
    """
    if _services.llm_registry is None:
        raise RuntimeError("studio runs are not enabled")
    return StudioRunService(
        session,
        billing=get_billing_service(),
        settings=settings,
        prices=prices_from_settings(settings),
        events=StudioRunEvents(_services.event_bus),
    )


def get_studio_chat_supervisor() -> ChatTaskSupervisor:
    """Provide the chat task supervisor singleton (only reachable behind ``studio_chat_guard``)."""
    if _services.studio_chat_supervisor is None:
        raise RuntimeError("studio chat is not enabled")
    return _services.studio_chat_supervisor


def get_studio_chat_service(session: AsyncSession, settings: Settings) -> ChatService:
    """Provide the studio ChatService per-request (commit-free; the route commits, then dispatches)."""
    return ChatService(
        session,
        billing=get_billing_service(),
        settings=settings,
        prices=prices_from_settings(settings),
        events=StudioChatEvents(_services.event_bus),
        assembler=ArtistChatContextAssembler(),
        supervisor=get_studio_chat_supervisor(),
    )


def get_studio_memory_draft_service(
    session: AsyncSession, settings: Settings
) -> MemoryDraftService:
    """Provide the studio MemoryDraftService per-request (commit-free, like the chat service)."""
    return MemoryDraftService(
        session,
        billing=get_billing_service(),
        settings=settings,
        prices=prices_from_settings(settings),
        events=StudioChatEvents(_services.event_bus),
        supervisor=get_studio_chat_supervisor(),
    )


def get_feedback_service(session: AsyncSession) -> FeedbackService:
    """Provide FeedbackService per-request (commit-free; the route commits, then publishes)."""
    return FeedbackService(session=session, ops_event_bus=get_ops_event_bus())


def provide_settings() -> Settings:
    """Provide settings instance.

    Returns:
        Application settings.
    """
    return get_settings()


# -----------------------------------------------------------------------------
# Product dependencies
# -----------------------------------------------------------------------------


def get_product_config(request: Request) -> ProductConfig:  # type: ignore[type-arg]
    """Extract product config set by ProductMiddleware.

    Args:
        request: Litestar Request object.

    Returns:
        ProductConfig resolved by the middleware.

    Raises:
        ValueError: If ProductMiddleware did not run.
    """
    config: ProductConfig | None = getattr(request.state, "product_config", None)
    if config is None:
        raise ValueError(
            "ProductMiddleware did not run — product_config missing from request state"
        )
    return config


def get_product_id(request: Request) -> str:  # type: ignore[type-arg]
    """Extract product slug set by ProductMiddleware.

    Args:
        request: Litestar Request object.

    Returns:
        Product slug string.
    """
    return request.state.product_id  # type: ignore[no-any-return]


# -----------------------------------------------------------------------------
# Lifecycle management
# -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VideoLifecycleWorkers:
    """The in-process lifecycle workers started for one async-video provider."""

    poller: AsyncVideoJobWorker | None
    """The proactive poller; ``None`` when opted out or workers are disabled."""
    reconciler: AcceptedTaskReconcilerWorker | None
    """The accepted-task receipt reconciler; independent of the poller flag."""


async def _start_video_lifecycle_workers(
    *,
    provider_label: str,
    workers_enabled: bool,
    job_service: AsyncVideoJobService | None,
    compensator: OrphanTaskCompensator | None,
    poller_in_process: bool,
    poll_interval_seconds: int,
    max_concurrent_polls: int,
    reconciler_name: str,
    standalone_module: str,
    settings: Settings,
    db_manager: DatabaseManager | None,
    receipt_db: DatabaseManager | None,
    event_bus: EventBus | None,
    ops_event_bus: OpsEventBus | None,
    redis_enabled: bool,
) -> VideoLifecycleWorkers:
    """Start one provider's receipt reconciler and, unless opted out, its poller.

    The reconciler is the only thing that compensates a task accepted upstream whose
    request rolled back, so it runs wherever workers run, **independently** of
    ``*_VIDEO_WORKER_IN_PROCESS``. That flag only decides whether this process also
    polls proactively; with it off, jobs settle on read unless a standalone worker runs.

    Args:
        provider_label: Log prefix (``grok`` / ``alibaba``).
        workers_enabled: Whether this process runs background workers at all.
        job_service: The provider's job service; ``None`` when the provider is unconfigured.
        compensator: The provider's cancel/observe adapter; ``None`` when unconfigured.
        poller_in_process: Whether to also start the proactive poller here.
        poll_interval_seconds: Poller interval.
        max_concurrent_polls: Poller semaphore bound.
        reconciler_name: Reconciler worker (and leader-lease) name.
        standalone_module: Module of the standalone worker, for the opt-out warning.
        settings: Application settings.
        db_manager: Main database manager (poller).
        receipt_db: Dedicated receipt pool (reconciler).
        event_bus: Event bus.
        ops_event_bus: Ops event bus.
        redis_enabled: Whether Redis is configured (enables leader leases).

    Returns:
        The started workers; either field is ``None`` when it was not started.

    Raises:
        RuntimeError: If a collaborator the started workers need is missing.
    """
    if not workers_enabled or job_service is None or compensator is None:
        return VideoLifecycleWorkers(poller=None, reconciler=None)
    if db_manager is None or receipt_db is None or ops_event_bus is None:
        raise RuntimeError(f"{provider_label} lifecycle workers need the database and ops bus")

    from src.core.redis import get_operational_redis_client

    poller: AsyncVideoJobWorker | None = None
    if poller_in_process:
        poller = AsyncVideoJobWorker(
            job_service=job_service,
            interval_seconds=poll_interval_seconds,
            max_concurrent_polls=max_concurrent_polls,
            db_manager=db_manager,
            event_bus=event_bus,
            redis_enabled=redis_enabled,
            redis_client_factory=get_operational_redis_client,
        )
        await poller.start()
        started_event = f"{provider_label}.video_poller_in_process_started"
        logger.info(started_event)
    else:
        disabled_event = f"{provider_label}.video_poller_disabled"
        logger.warning(
            disabled_event,
            hint=(
                "jobs settle only on read unless a standalone worker runs "
                "('python -m " + standalone_module + "')"
            ),
        )

    reconciler = build_receipt_reconciler_worker(
        name=reconciler_name,
        receipt_db=receipt_db,
        compensator=compensator,
        ops_event_bus=ops_event_bus,
        settings=settings,
        redis_enabled=redis_enabled,
        redis_client_factory=get_operational_redis_client,
    )
    await reconciler.start()
    return VideoLifecycleWorkers(poller=poller, reconciler=reconciler)


async def _start_studio_run_worker(
    settings: Settings,
    registry: LlmModelRegistry,
    http_client: httpx.AsyncClient,
    *,
    redis_enabled: bool,
) -> StudioRunWorker:
    """Build and start the studio run worker on the shared LLM registry and HTTP client.

    ``langgraph`` is imported here, not at module import, so a process that never runs the planner
    never loads it.
    """
    from src.core.redis import get_operational_redis_client
    from src.llm.factory import LlmClientFactory
    from src.studio.services.run_context import MemoryArtistContextProvider
    from src.studio.services.run_executor import StudioRunExecutor
    from src.studio.services.run_kinds.registry import default_handlers

    if _services.db_manager is None:
        raise RuntimeError("studio run worker needs the database")
    executor = StudioRunExecutor(
        db_manager=_services.db_manager,
        billing=get_billing_service(),
        registry=registry,
        llm_factory=LlmClientFactory(registry, http_client),
        context_provider=MemoryArtistContextProvider(),
        events=StudioRunEvents(_services.event_bus),
        settings=settings,
        handlers=default_handlers(),
    )
    worker = StudioRunWorker(
        executor=executor,
        interval_seconds=settings.studio_run_worker_interval_seconds,
        max_concurrent=settings.studio_run_max_concurrent,
        redis_enabled=redis_enabled,
        redis_client_factory=get_operational_redis_client,
    )
    await worker.start()
    logger.info("studio_run_worker.started")
    return worker


def _build_studio_chat_supervisor(
    settings: Settings, registry: LlmModelRegistry, http_client: httpx.AsyncClient
) -> ChatTaskSupervisor:
    """Build the chat task supervisor on the shared LLM registry and HTTP client.

    The supervisor is handed port *builders*, not the registry: it names no model and no vendor.
    """
    from src.llm.factory import LlmClientFactory

    if _services.db_manager is None:
        raise RuntimeError("studio chat needs the database")
    factory = LlmClientFactory(registry, http_client)
    return ChatTaskSupervisor(
        db_manager=_services.db_manager,
        billing=get_billing_service(),
        chat_port_for=factory.chat,
        structured_port_for=factory,
        events=StudioChatEvents(_services.event_bus),
        shutdown_grace_seconds=settings.studio_chat_shutdown_grace_seconds,
    )


async def _start_studio_chat_sweep_worker(
    settings: Settings, *, redis_enabled: bool
) -> StudioChatSweepWorker:
    """Build and start the worker that fails and refunds orphaned chat replies and drafts."""
    from src.core.redis import get_operational_redis_client
    from src.studio.chat.sweep import ChatSweeper

    if _services.db_manager is None:
        raise RuntimeError("studio chat sweep needs the database")
    worker = StudioChatSweepWorker(
        sweeper=ChatSweeper(
            db_manager=_services.db_manager,
            billing=get_billing_service(),
            events=StudioChatEvents(_services.event_bus),
            deadline_seconds=settings.studio_chat_reply_deadline_seconds,
        ),
        interval_seconds=settings.studio_chat_sweep_interval_seconds,
        redis_enabled=redis_enabled,
        redis_client_factory=get_operational_redis_client,
    )
    await worker.start()
    logger.info("studio_chat_sweep_worker.started")
    return worker


async def _start_suno_generation_worker(
    settings: Settings, *, redis_enabled: bool
) -> SunoGenerationWorker:
    """Build and start the worker that submits and polls Suno generations, on the Suno stack."""
    from src.core.redis import get_operational_redis_client

    if _services.db_manager is None:
        raise RuntimeError("the Suno generation worker needs the database")
    stack = suno_wiring.get_suno_stack()
    worker = SunoGenerationWorker(
        processor=SunoGenerationProcessor(
            sessions=_services.db_manager.session_factory,
            accounts=stack.accounts,
            suno=stack.client,
            creator=stack.creator,
            events=SunoGenerationEvents(_services.event_bus),
            settings=settings,
        ),
        interval_seconds=settings.suno_generation_poll_interval_seconds,
        redis_enabled=redis_enabled,
        redis_client_factory=get_operational_redis_client,
    )
    await worker.start()
    logger.info("suno_generation_worker.started")
    return worker


async def _start_studio_take_worker(
    settings: Settings, generation: GenerationService, *, redis_enabled: bool
) -> StudioTakeWorker:
    """Build and start the worker that sends queued studio shot takes through the generation path."""
    from src.core.redis import get_operational_redis_client

    if _services.db_manager is None:
        raise RuntimeError("the studio take worker needs the database")
    worker = StudioTakeWorker(
        submitter=StudioTakeSubmitter(
            sessions=_services.db_manager.session_factory,
            generation=generation,
            events=StudioTakeEvents(_services.event_bus),
            settings=settings,
        ),
        interval_seconds=settings.studio_take_submit_interval_seconds,
        redis_enabled=redis_enabled,
        redis_client_factory=get_operational_redis_client,
    )
    await worker.start()
    logger.info("studio_take_worker.started")
    return worker


async def _start_studio_final_cut_worker(
    settings: Settings, storage: R2StorageService, *, redis_enabled: bool
) -> StudioFinalCutWorker:
    """Build and start the worker that assembles queued studio final cuts."""
    from src.core.redis import get_operational_redis_client

    if _services.db_manager is None:
        raise RuntimeError("the studio final cut worker needs the database")
    worker = StudioFinalCutWorker(
        assembler=build_final_cut_assembler(
            settings,
            sessions=_services.db_manager.session_factory,
            storage=storage,
            billing=get_billing_service(),
            event_bus=_services.event_bus,
        ),
        interval_seconds=settings.studio_final_cut_interval_seconds,
        redis_enabled=redis_enabled,
        redis_client_factory=get_operational_redis_client,
    )
    await worker.start()
    logger.info("studio_final_cut_worker.started")
    return worker


async def _start_audio_analysis_sweep_worker(
    settings: Settings, *, redis_enabled: bool
) -> AudioAnalysisSweepWorker:
    """Build and start the sweep of the audio-analysis queue (the analyzer is another process)."""
    from src.core.redis import get_operational_redis_client

    if _services.db_manager is None:
        raise RuntimeError("the audio analysis sweep needs the database")
    worker = AudioAnalysisSweepWorker(
        sweeper=AudioAnalysisSweeper(
            sessions=_services.db_manager.session_factory,
            events=AudioAnalysisEvents(_services.event_bus),
            settings=SweepSettings.from_settings(settings),
        ),
        interval_seconds=settings.audio_analysis_sweep_interval_seconds,
        redis_enabled=redis_enabled,
        redis_client_factory=get_operational_redis_client,
    )
    await worker.start()
    logger.info("audio_analysis_sweep_worker.started")
    return worker


def _init_llm_access(settings: Settings) -> None:
    """Build the shared LLM registry and the one HTTP client every model call uses - or nothing.

    Only when ``settings.llm_required``: API keys are read from the environment here and nowhere
    else, so a disabled feature never needs one. The registry fails startup (naming the setting,
    never a key) when a model or its API-key environment variable is unusable. Called once, from
    ``init_services``; ``shutdown_services`` closes the client.
    """
    if not settings.llm_required:
        return
    registry = LlmModelRegistry.from_settings(settings)
    _services.llm_registry = registry
    # Per-call timeouts come from each registry entry; redirects are never followed (the
    # Authorization header must not travel to another host).
    _services.llm_http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(10.0), follow_redirects=False
    )
    logger.info(
        "llm_registry.initialized",
        models=list(registry.keys),
        default_model=registry.default_key,
    )


async def init_services(settings: Settings) -> JWTService:
    """Initialize all service singletons.

    Called during application startup.

    Returns:
        JWT service for storing in app state.
    """
    # Whether this process starts periodic background worker loops.
    # api_only Granian processes construct every request-time service as
    # usual but skip every worker's construction and start() call.
    workers_enabled = settings.worker_mode is WorkerMode.all
    redis_enabled = settings.redis_url is not None
    if not workers_enabled:
        logger.info("workers.disabled_by_mode", worker_mode=settings.worker_mode.value)

    # Legal documents first: a manifest/file mismatch, an unsatisfiable
    # required document, or (production) an unfilled placeholder must fail
    # startup before any pool or worker is created. `today` here only
    # validates startup; every request re-resolves "current" with its own date.
    _services.legal_registry = LegalDocumentRegistry.load(
        settings.legal_documents_dir,
        products=settings.served_product_configs,
        environment=settings.environment,
        today=datetime.now(UTC).date(),
    )
    logger.info("legal_registry.initialized", root=str(settings.legal_documents_dir))

    # OAuth providers: one shared async client (JWKS + token endpoint) and a
    # registry of the (product, provider) pairs that are allowed + configured.
    _services.oauth_http_client = httpx.AsyncClient(timeout=settings.oauth_http_timeout_seconds)
    _services.oauth_registry = OAuthProviderRegistry.build(
        settings, _services.oauth_http_client, settings.served_product_configs
    )

    # Initialize database
    _services.db_manager = init_db(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        echo=settings.db_echo,
    )
    logger.info("db.pool_initialized")

    # Suno link (a user's own suno.com account): its HTTP clients, token cipher and account
    # service, only when served. No network call here: discovery is lazy.
    if settings.suno_link_active:
        suno_wiring.init_suno_stack(
            settings,
            _services.db_manager.session_factory,
            max_clips=SUNO_SONGS_PER_GENERATION,
        )

    # The callback route supplies the request transaction to this pure writer.
    _services.operation_event_service = OperationEventService(settings=settings)
    logger.info("operation_event_service.initialized")

    # Initialize the command queue service (DB + settings only, not GPU-stack-gated —
    # the claim endpoint must 204 cleanly for an agent even without Vast.ai/CF).
    _services.gpu_session_command_service = GpuSessionCommandService(
        session_factory=_services.db_manager.session_factory,
        settings=settings,
    )
    logger.info("gpu_session_command_service.initialized")

    # One GitHub credential provider per process (App installation token, static PAT, or
    # none). Shared by the bundle index, the bootstrap-script fetch, the session start /
    # retry env and the node token endpoint — a per-consumer provider would defeat the cache.
    _services.github_http_client = httpx.AsyncClient(timeout=10.0)
    _services.github_token_provider = build_github_token_provider(
        settings, http_client=_services.github_http_client
    )
    _services.gpu_session_github_token_service = GpuSessionGitHubTokenService(
        provider=_services.github_token_provider
    )
    logger.info("github_token_provider.initialized", mode=settings.github_auth_mode.value)

    # Initialize Redis (required for pub/sub and rate limiting). Three pools —
    # see src/core/redis.py module docstring: the shared pool serves
    # short-lived auth-path operations (token revocation, SSE tickets), the
    # operational pool serves health checks and leases, and the SSE pool
    # serves EventBus.subscribe's per-client long-lived connections.
    from src.core.redis import (
        get_operational_redis_client,
        get_redis_client,
        init_operational_redis_pool,
        init_redis_pool,
        init_sse_redis_pool,
    )

    if settings.redis_url:
        init_redis_pool(
            settings.redis_url,
            socket_connect_timeout=settings.redis_socket_connect_timeout_seconds,
            socket_timeout=settings.redis_socket_timeout_seconds,
            health_check_interval=settings.redis_health_check_interval_seconds,
            max_connections=settings.redis_max_connections,
        )
        init_sse_redis_pool(
            settings.redis_url,
            socket_connect_timeout=settings.redis_socket_connect_timeout_seconds,
            socket_timeout=settings.redis_socket_timeout_seconds,
            health_check_interval=settings.redis_health_check_interval_seconds,
            max_connections=settings.redis_sse_max_connections,
        )
        init_operational_redis_pool(
            settings.redis_url,
            socket_connect_timeout=settings.redis_operational_socket_connect_timeout_seconds,
            socket_timeout=settings.redis_operational_socket_timeout_seconds,
            health_check_interval=settings.redis_health_check_interval_seconds,
            max_connections=settings.redis_operational_max_connections,
        )
        _services.sse_ticket_service = SSETicketService(ttl_seconds=settings.sse_ticket_ttl_seconds)
        logger.info("sse_ticket_service.initialized")
    else:
        logger.warning(
            "redis.not_configured — event bus publishes disabled, sse_ticket_service unavailable"
        )
    _services.event_bus = EventBus(enabled=settings.redis_url is not None)
    logger.info("event_bus.initialized", enabled=settings.redis_url is not None)

    _services.ops_event_bus = OpsEventBus(enabled=settings.redis_url is not None)
    logger.info("ops_event_bus.initialized", enabled=settings.redis_url is not None)

    # Token revocation (issue #142) — a working no-op when Redis isn't
    # configured, so call sites never branch on availability. TTL for the
    # bulk-revocation epoch key derives from the *upper bound* of the config
    # fields it protects (F3), not their current values — see
    # Settings.max_revocation_epoch_ttl_seconds.
    _services.token_revocation_service = TokenRevocationService(
        get_redis_client() if settings.redis_url else None,
        max_token_ttl_seconds=settings.max_revocation_epoch_ttl_seconds,
        access_token_lifetime_seconds=settings.jwt_access_token_expire_minutes * 60,
    )
    logger.info("token_revocation_service.initialized", enabled=settings.redis_url is not None)

    # Single BillingService singleton for the whole process — it is stateless
    # (a pure event-builder; publishing is the caller's job via
    # EventBus.publish_balance), so one instance safely serves every caller.
    _services.billing_service = BillingService()
    logger.info("billing_service.initialized")
    _services.signup_bonus_service = SignupBonusService(
        billing=_services.billing_service, ops_event_bus=_services.ops_event_bus
    )

    # Built once and shared with PaymentCurrencySyncService below — gateways
    # are stateless wrappers over settings, but a single registry instance
    # avoids constructing two separate NowPaymentsGateway/StripeGateway sets.
    gateway_registry = build_gateway_registry(settings)
    _services.payment_provider_state_service = PaymentProviderStateService(settings)
    _services.payment_service = PaymentService(
        billing_service=_services.billing_service,
        settings=settings,
        registry=gateway_registry,
        provider_state_service=_services.payment_provider_state_service,
    )
    logger.info("payment_service.initialized")

    # Initialize rate limiter
    init_rate_limiter(settings)

    # Initialize R2 storage (if configured)
    if settings.r2_configured:
        r2_settings = R2StorageSettings(
            account_id=settings.r2_account_id,
            access_key_id=settings.r2_access_key_id,
            secret_access_key=settings.r2_secret_access_key,
            bucket_name=settings.r2_bucket_name,
            retention_days=settings.retention_days,
            max_upload_size_mb=settings.max_upload_size_mb,
            audio_upload_max_mb=settings.audio_upload_max_mb,
        )
        _services.r2_storage = R2StorageService(r2_settings)
        logger.info(
            "r2.initialized",
            bucket=settings.r2_bucket_name,
            retention_days=settings.retention_days,
        )

        # Logo caching requires a dedicated *public* assets bucket — the
        # user-content bucket (r2_storage above) is private and served only
        # through the cookie-authenticated content proxy, so it can never
        # back publicly-linked logo_url values. When the assets bucket isn't
        # configured, logo caching is disabled but availability/metadata
        # sync still runs (logo_cache=None).
        logo_cache_service: LogoCacheService | None = None
        if settings.r2_public_assets_configured:
            assets_r2_settings = R2StorageSettings(
                account_id=settings.r2_account_id,
                access_key_id=settings.r2_access_key_id,
                secret_access_key=settings.r2_secret_access_key,
                bucket_name=settings.r2_public_assets_bucket or "",
            )
            _services.r2_public_assets_storage = R2StorageService(assets_r2_settings)
            logo_cache_service = LogoCacheService(r2_client=_services.r2_public_assets_storage)

            # Best-effort probe (P2-1): a misconfigured/scope-limited token
            # otherwise produces zero signal until the first sync tries (and
            # fails) to cache a logo. Fail-open — a broken assets bucket must
            # not block API startup; logo caching self-degrades per D10/P1-2.
            try:
                await _services.r2_public_assets_storage.exists(f"{LOGO_KEY_PREFIX}/.probe")
            except StorageError as exc:
                logger.exception(
                    "payment_currency.logo_storage_probe_failed",
                    bucket=settings.r2_public_assets_bucket,
                    error=str(exc),
                )
            else:
                logger.info(
                    "payment_currency.logo_cache_enabled",
                    bucket=settings.r2_public_assets_bucket,
                )
        else:
            logger.warning("payment_currency.logo_cache_disabled")

        _services.payment_currency_sync_service = PaymentCurrencySyncService(
            registry=gateway_registry,
            logo_cache=logo_cache_service,
        )
        logger.info("payment_currency_sync_service.initialized")

        if workers_enabled:
            _services.payment_currency_sync_worker = PaymentCurrencySyncWorker(
                db_manager=_services.db_manager,
                sync_service=_services.payment_currency_sync_service,
                interval=settings.payment_currency_sync_interval_seconds,
                redis_enabled=redis_enabled,
                redis_client_factory=get_operational_redis_client,
            )
            await _services.payment_currency_sync_worker.start()
            logger.info("payment_currency_sync_worker.started")
    else:
        logger.warning("r2.not_configured")

    # Initialize and start the content retention sweeper (requires the DB +
    # R2 initialized just above).
    if workers_enabled and settings.content_cleanup_enabled and _services.r2_storage is not None:
        retention_service = ContentRetentionService(
            session_factory=_services.db_manager.session_factory,
            storage=_services.r2_storage,
            batch_size=settings.content_cleanup_batch_size,
            max_batches_per_run=settings.content_cleanup_max_batches_per_run,
        )
        _services.content_retention_worker = ContentRetentionWorker(
            service=retention_service,
            interval=settings.content_cleanup_interval_seconds,
            redis_client_factory=get_operational_redis_client,
        )
        await _services.content_retention_worker.start()
        logger.info(
            "content_retention_worker.started",
            retention_days=settings.retention_days,
            interval=settings.content_cleanup_interval_seconds,
            batch_size=settings.content_cleanup_batch_size,
        )

    if workers_enabled and settings.account_erasure_enabled and _services.r2_storage is not None:
        _services.account_erasure_worker = AccountErasureWorker(
            service=AccountErasureService(
                session_factory=_services.db_manager.session_factory,
                files=_services.r2_storage,
                delay_days=settings.account_erasure_delay_days,
            ),
            interval=settings.account_erasure_interval_seconds,
            redis_enabled=redis_enabled,
            redis_client_factory=get_operational_redis_client,
        )
        await _services.account_erasure_worker.start()
        logger.info(
            "account_erasure_worker.started", delay_days=settings.account_erasure_delay_days
        )

    # User uploads and provider-generated videos have different byte budgets
    # (MAX_UPLOAD_SIZE_MB vs MEDIA_INGEST_PROVIDER_VIDEO_MAX_MB), so they are two
    # services — but they share one pair of semaphores, keeping a single
    # process-wide admission/concurrency budget for all original writers.
    video_slots = asyncio.Semaphore(settings.media_ingest_video_concurrency)
    image_slots = asyncio.Semaphore(settings.media_ingest_image_concurrency)
    _services.media_ingestor = build_media_ingest_service(
        settings, video_slots=video_slots, image_slots=image_slots
    )
    _services.provider_video_ingestor = build_provider_video_ingest_service(
        settings, video_slots=video_slots, image_slots=image_slots
    )

    # Accepted-task receipts (Grok + Wan video submissions): own small pool, so the
    # autonomous receipt write never competes with request connections.
    if _services.ops_event_bus is None:
        raise RuntimeError("OpsEventBus must be initialized before accepted-task receipts")
    _services.receipt_db_manager, _services.receipt_store = build_accepted_task_receipts(
        settings, _services.ops_event_bus
    )

    # Initialize Grok provider (if configured)
    grok_orphans: GrokOrphanCompensator | None = None
    if settings.grok_configured and _services.r2_storage is not None:
        grok_client = GrokClient(settings)
        await grok_client.connect()

        _services.grok_job_service = build_grok_job_service(
            grok_client=grok_client,
            storage=_services.r2_storage,
            media_ingestor=_services.media_ingestor,
            provider_video_ingestor=_services.provider_video_ingestor,
            max_output_bytes=settings.media_ingest_provider_video_max_bytes,
            billing_service=get_billing_service(),
            event_bus=_services.event_bus,
            ops_event_bus=_services.ops_event_bus,
            billing_policy=ProviderBillingPolicyRegistry.from_settings(settings),
            retention_days=settings.retention_days,
            max_poll_time=settings.grok_video_max_poll_time,
            finalization_lease_seconds=settings.grok_video_finalization_lease_seconds,
            receipts=_services.receipt_store,
        )
        grok_orphans = GrokOrphanCompensator(grok_client)
        await _services.grok_job_service.connect()
        logger.info("grok.initialized")
    else:
        logger.warning("grok.not_configured")

    # Grok lifecycle workers: the receipt reconciler runs whenever workers do; the
    # proactive poller is opt-out via GROK_VIDEO_WORKER_IN_PROCESS.
    if settings.grok_configured:
        grok_lifecycle = await _start_video_lifecycle_workers(
            provider_label="grok",
            workers_enabled=workers_enabled,
            job_service=_services.grok_job_service,
            compensator=grok_orphans,
            poller_in_process=settings.grok_video_worker_in_process,
            poll_interval_seconds=settings.grok_video_poll_interval,
            max_concurrent_polls=settings.grok_video_max_concurrent_polls,
            reconciler_name=GrokJobService.RECEIPT_RECONCILER_NAME,
            standalone_module="src.workers.grok_video",
            settings=settings,
            db_manager=_services.db_manager,
            receipt_db=_services.receipt_db_manager,
            event_bus=_services.event_bus,
            ops_event_bus=_services.ops_event_bus,
            redis_enabled=redis_enabled,
        )
        _services.grok_video_worker = grok_lifecycle.poller
        _services.grok_receipt_reconciler_worker = grok_lifecycle.reconciler

    # Initialize Alibaba Model Studio (Wan) provider (if configured)
    wan_orphans: ModelStudioOrphanCompensator | None = None
    if (
        settings.model_studio_configured
        and settings.model_studio_api_key is not None
        and _services.r2_storage is not None
    ):
        model_studio_client = ModelStudioClient(
            base_url=settings.model_studio_base_url,
            api_key=settings.model_studio_api_key,
            timeout_seconds=settings.model_studio_timeout_seconds,
        )
        await model_studio_client.connect()
        _services.model_studio_client = model_studio_client

        wan_billing_policy = ProviderBillingPolicyRegistry.from_settings(settings)
        wan_download = VideoDownloadClient()
        wan_materializer = RemoteVideoMaterializer(
            provider=Provider.ALIBABA,
            profile_origin=VideoProfileOrigin.ALIBABA_OUTPUT,
            storage=_services.r2_storage,
            media_ingestor=_services.provider_video_ingestor,
            http_client_provider=lambda: wan_download.client,
            retention_days=settings.retention_days,
            finalization_lease_seconds=settings.wan_video_finalization_lease_seconds,
            max_output_bytes=settings.media_ingest_provider_video_max_bytes,
            billing_policy=wan_billing_policy,
            transition_service_factory=make_transition_service_factory(
                billing_service=get_billing_service(),
                event_bus=_services.event_bus,
                ops_event_bus=_services.ops_event_bus,
            ),
        )
        wan_orphans = ModelStudioOrphanCompensator(model_studio_client)
        _services.wan_job_service = WanJobService(
            model_studio_client,
            wan_materializer,
            wan_download,
            billing_service=get_billing_service(),
            event_bus=_services.event_bus,
            ops_event_bus=_services.ops_event_bus,
            max_poll_time=settings.wan_video_max_poll_time,
            billing_policy=wan_billing_policy,
            receipts=_services.receipt_store,
            compensator=wan_orphans,
        )
        await _services.wan_job_service.connect()
        logger.info("alibaba.initialized")
    else:
        logger.warning("alibaba.not_configured")

    # Wan lifecycle workers — its own instances, leases and semaphore
    wan_lifecycle = await _start_video_lifecycle_workers(
        provider_label="alibaba",
        workers_enabled=workers_enabled,
        job_service=_services.wan_job_service,
        compensator=wan_orphans,
        poller_in_process=settings.wan_video_worker_in_process,
        poll_interval_seconds=settings.wan_video_poll_interval,
        max_concurrent_polls=settings.wan_video_max_concurrent_polls,
        reconciler_name=WanJobService.RECEIPT_RECONCILER_NAME,
        standalone_module="src.workers.wan_video",
        settings=settings,
        db_manager=_services.db_manager,
        receipt_db=_services.receipt_db_manager,
        event_bus=_services.event_bus,
        ops_event_bus=_services.ops_event_bus,
        redis_enabled=redis_enabled,
    )
    _services.wan_video_worker = wan_lifecycle.poller
    _services.wan_receipt_reconciler_worker = wan_lifecycle.reconciler

    # Initialize authentication services
    jwt_config = JWTConfig(
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        access_token_expire_minutes=settings.jwt_access_token_expire_minutes,
        refresh_token_expire_days=settings.jwt_refresh_token_expire_days,
        issuer=settings.jwt_issuer,
    )
    _services.jwt_service = JWTService(jwt_config)
    _services.password_service = PasswordService()
    logger.info("auth.initialized")

    # Initialize email service
    if settings.resend_api_key:
        _services.email_service = ResendEmailService(
            api_key=settings.resend_api_key,
            from_address=settings.email_from_address,
            send_timeout_seconds=settings.email_send_timeout_seconds,
        )
        logger.info("email.initialized", provider="resend")
    else:
        _services.email_service = LogEmailService()
        logger.info("email.initialized", provider="log")

    # Initialize email verification service. Depends on token_revocation_service
    # (issue #142 R1/A4) — must be constructed after it, which it already is
    # (see the token_revocation_service.initialized log above); the assertion
    # below guards against a future reordering silently reintroducing that bug.
    if _services.token_revocation_service is None:
        raise RuntimeError(
            "token_revocation_service must be initialized before email_verification_service"
        )
    if _services.ops_event_bus is None:
        raise RuntimeError("ops_event_bus must be initialized before session_termination_factory")
    _services.session_termination_factory = make_session_termination_factory(
        token_revocation=_services.token_revocation_service,
        ops_event_bus=_services.ops_event_bus,
    )
    _services.email_verification_service = EmailVerificationService(
        email_service=_services.email_service,
        app_url_for=settings.app_url_for,
        brand_for=lambda slug: get_product_config_by_slug(slug).display_name,
        session_termination_factory=_services.session_termination_factory,
        signup_bonus=_services.signup_bonus_service,
    )

    # Initialize and start Aisha job poller
    if workers_enabled and settings.aisha_poller_enabled:
        poller_config = AishaPollerConfig(
            enabled=True,
            tick_interval_seconds=settings.aisha_poller_tick_interval_seconds,
            max_concurrent_polls=settings.aisha_poller_max_concurrent_polls,
            job_age_warning_seconds=settings.aisha_poller_job_age_warning_seconds,
            job_age_timeout_seconds=settings.aisha_poller_job_age_timeout_seconds,
            comfyui_request_timeout_seconds=settings.aisha_poller_comfyui_request_timeout_seconds,
            tunnel_allowed_suffix=settings.aisha_cf_tunnel_domain or "",
            tunnel_allowed_prefix=settings.aisha_cf_tunnel_prefix or None,
            retention_days=settings.retention_days,
        )
        _services.aisha_job_poller = AishaJobPoller(
            session_factory=_services.db_manager.session_factory,
            event_bus=_services.event_bus,
            billing_service=get_billing_service(),
            r2_storage=_services.r2_storage,
            config=poller_config,
            media_ingestor=_services.media_ingestor,
            ops_event_bus=_services.ops_event_bus,
            redis_enabled=redis_enabled,
            redis_client_factory=get_operational_redis_client,
        )
        await _services.aisha_job_poller.start()
        logger.info("aisha_job_poller.started")
    else:
        logger.info("aisha_job_poller.disabled")

    # Initialize GPU session stack (requires both Vast.ai + CF to be configured)
    if settings.vastai_configured and settings.aisha_cf_configured:
        from src.api.services.cloudflare.client import CloudflareTunnelClient
        from src.api.services.vastai.client import VastAIClient

        _services.gpu_session_http_client = httpx.AsyncClient(timeout=30.0)

        vastai_client = VastAIClient(
            http_client=_services.gpu_session_http_client,
            api_key=settings.vastai_api_key,
            settings=settings,
        )
        cf_client = CloudflareTunnelClient(
            http_client=_services.gpu_session_http_client,
            api_token=settings.aisha_cf_api_token,
            account_id=settings.aisha_cf_account_id,
            zone_id=settings.aisha_cf_zone_id,
            tunnel_domain=settings.aisha_cf_tunnel_domain,
            environment=settings.environment,
        )
        _services.bundle_index = BundleIndexService(
            repo_url=settings.ai_bundles_repo_url,
            token_provider=_services.github_token_provider,
            branch=settings.ai_bundles_branch,
            sync_interval_minutes=settings.ai_bundles_sync_interval_minutes,
            default_comfyui_port=settings.comfyui_port,
            max_download_bytes=settings.ai_bundles_max_download_bytes,
            max_member_count=settings.ai_bundles_max_member_count,
            max_member_size_bytes=settings.ai_bundles_max_member_size_bytes,
            max_uncompressed_bytes=settings.ai_bundles_max_uncompressed_bytes,
            settings=settings,
        )
        _services.workflow_service = WorkflowService(bundle_index=_services.bundle_index)
        _services.bundle_index.register_on_resync(_services.workflow_service.invalidate_cache)
        await _services.bundle_index.start()

        billing_service_for_worker = get_billing_service()

        job_sweep_service = JobSweepService(
            session_factory=_services.db_manager.session_factory,
            event_bus=_services.event_bus,
            billing_service=get_billing_service(),
            ops_event_bus=_services.ops_event_bus,
        )

        if settings.redis_url:
            from src.core.redis import get_redis_client

            cooldown_store: NodeCooldownStore = RedisNodeCooldownStore(get_redis_client(), settings)
            script_cache_redis = get_redis_client()
        else:
            cooldown_store = NullNodeCooldownStore()
            script_cache_redis = None

        _services.provisioning_script_service = ProvisioningScriptService(
            http=_services.gpu_session_http_client,
            redis=script_cache_redis,
            settings=settings,
            session_factory=_services.db_manager.session_factory,
            token_provider=_services.github_token_provider,
        )

        _services.gpu_session_service = GpuSessionService(
            vastai_client=vastai_client,
            cf_client=cf_client,
            bundle_index=_services.bundle_index,
            session_factory=_services.db_manager.session_factory,
            settings=settings,
            billing_service=billing_service_for_worker,
            cooldown_store=cooldown_store,
            provisioning_script_service=_services.provisioning_script_service,
            github_token_provider=_services.github_token_provider,
            event_bus=_services.event_bus,
            job_sweep_service=job_sweep_service,
            ops_event_bus=_services.ops_event_bus,
        )
        _services.provisioning_webhook_service = ProvisioningWebhookService(
            gpu_session_service=_services.gpu_session_service,
            session_factory=_services.db_manager.session_factory,
            settings=settings,
        )

        if _services.gpu_session_command_service is None:
            raise RuntimeError(
                "gpu_session_command_service must be initialized before "
                "gpu_session_deployment_service"
            )
        _services.gpu_session_deployment_service = GpuSessionDeploymentService(
            session_factory=_services.db_manager.session_factory,
            bundle_index=_services.bundle_index,
            command_service=_services.gpu_session_command_service,
            event_bus=_services.event_bus,
        )

        if workers_enabled:
            _services.gpu_provisioning_worker = GpuProvisioningWorker(
                session_factory=_services.db_manager.session_factory,
                vastai_client=vastai_client,
                cf_client=cf_client,
                bundle_index=_services.bundle_index,
                http_client=_services.gpu_session_http_client,
                settings=settings,
                cooldown_store=cooldown_store,
                provisioning_script_service=_services.provisioning_script_service,
                github_token_provider=_services.github_token_provider,
                billing_service=billing_service_for_worker,
                event_bus=_services.event_bus,
                job_sweep_service=job_sweep_service,
                ops_event_bus=_services.ops_event_bus,
                redis_enabled=redis_enabled,
                redis_client_factory=get_operational_redis_client,
            )
            await _services.gpu_provisioning_worker.start()

            _services.orphaned_tunnel_cleanup_worker = OrphanedTunnelCleanupWorker(
                session_factory=_services.db_manager.session_factory,
                cf_client=cf_client,
                vastai_client=vastai_client,
                settings=settings,
                redis_enabled=redis_enabled,
                redis_client_factory=get_operational_redis_client,
            )
            await _services.orphaned_tunnel_cleanup_worker.start()

            if _services.gpu_session_service is None:
                raise RuntimeError(
                    "gpu_session_service must be initialized before billing_reconciler_worker"
                )
            _services.billing_reconciler_worker = BillingReconcilerWorker(
                session_factory=_services.db_manager.session_factory,
                gpu_session_service=_services.gpu_session_service,
                settings=settings,
                redis_enabled=redis_enabled,
                redis_client_factory=get_operational_redis_client,
            )
            await _services.billing_reconciler_worker.start()

            _services.gpu_session_command_sweep_worker = GpuSessionCommandSweepWorker(
                session_factory=_services.db_manager.session_factory,
                settings=settings,
                event_bus=_services.event_bus,
                redis_enabled=redis_enabled,
                redis_client_factory=get_operational_redis_client,
            )
            await _services.gpu_session_command_sweep_worker.start()

            if _services.gpu_session_command_service is None:
                raise RuntimeError(
                    "gpu_session_command_service must be initialized before "
                    "deployment_orchestration_worker"
                )
            _services.deployment_orchestration_worker = DeploymentOrchestrationWorker(
                session_factory=_services.db_manager.session_factory,
                command_service=_services.gpu_session_command_service,
                settings=settings,
                event_bus=_services.event_bus,
                redis_enabled=redis_enabled,
                redis_client_factory=get_operational_redis_client,
            )
            await _services.deployment_orchestration_worker.start()

        logger.info("gpu_session_stack.initialized")
    else:
        logger.warning(
            "gpu_session_stack.not_configured",
            hint="Set VASTAI_API_KEY and AISHA_CF_API_TOKEN/AISHA_CF_ACCOUNT_ID/AISHA_CF_ZONE_ID to enable GPU sessions",
        )

    # Initialize unified generation service
    from src.api.services.generation.aisha_provider import AishaGenerationProvider
    from src.api.services.generation.grok_provider import GrokGenerationProvider

    generation_providers: dict[Provider, GenerationProvider] = {}
    if _services.bundle_index is None:
        logger.warning(
            "aisha_provider.disabled",
            reason="bundle index is not configured",
            hint="Ensure bundle indexing is set up if AISHA should be available",
        )
    elif _services.workflow_service is None:
        raise RuntimeError("workflow_service must be initialized before the Aisha provider")
    else:
        generation_providers[Provider.AISHA] = AishaGenerationProvider(
            workflow_service=_services.workflow_service,
            gpu_session_service=_services.gpu_session_service,
            bundle_index=_services.bundle_index,
            r2_storage=_services.r2_storage,
            tunnel_domain=settings.aisha_cf_tunnel_domain,
            max_input_megapixels=settings.image_max_input_megapixels,
        )

    if _services.grok_job_service is not None and _services.r2_storage is not None:
        generation_providers[Provider.GROK] = GrokGenerationProvider(
            grok_job_service=_services.grok_job_service,
            r2_storage=_services.r2_storage,
        )

    if _services.wan_job_service is not None and _services.r2_storage is not None:
        from src.api.services.generation.wan_provider import WanGenerationProvider

        generation_providers[Provider.ALIBABA] = WanGenerationProvider(
            wan_job_service=_services.wan_job_service,
            r2_storage=_services.r2_storage,
            input_url_ttl_seconds=settings.wan_input_url_ttl_seconds,
        )

    # Unified job service shares the same provider registry as GenerationService
    # so poll-on-read (refresh_job) dispatches through the same per-provider hooks.
    _services.unified_job_service = UnifiedJobService(providers=generation_providers)
    logger.info("unified_job_service.initialized")

    from src.api.services.generation.rate_limiter import ModelRateLimiter

    model_rate_limiter = ModelRateLimiter()

    _services.generation_service = GenerationService(
        providers=generation_providers,
        billing_service=get_billing_service(),
        pricing_service=get_pricing_service(),
        rate_limiter=model_rate_limiter,
        event_bus=_services.event_bus,
        ops_event_bus=_services.ops_event_bus,
        retention_days=settings.retention_days,
        bundle_index=_services.bundle_index,
    )
    logger.info(
        "generation_service.initialized",
        providers=[p.value for p in generation_providers],
    )

    # Initialize and start token cleanup worker
    if workers_enabled:
        _services.token_cleanup_worker = TokenCleanupWorker(
            db_manager=_services.db_manager,
            interval=settings.token_cleanup_interval_seconds,
            redis_enabled=redis_enabled,
            redis_client_factory=get_operational_redis_client,
        )
        await _services.token_cleanup_worker.start()
        logger.info("token_cleanup_worker.started")

    if workers_enabled and settings.mcp_enabled:
        _services.mcp_oauth_sweep_worker = McpOAuthSweepWorker(
            db_manager=_services.db_manager,
            interval=settings.mcp_sweep_interval_seconds,
            revoked_grant_retention=timedelta(days=settings.mcp_revoked_grant_retention_days),
            unused_client_ttl=timedelta(hours=settings.mcp_unused_client_ttl_hours),
            redis_enabled=redis_enabled,
            redis_client_factory=get_operational_redis_client,
        )
        await _services.mcp_oauth_sweep_worker.start()
        logger.info("mcp_oauth_sweep_worker.started")

    # Shared LLM access (src/llm): built only when a feature that calls a model is switched on.
    _init_llm_access(settings)

    # Studio planner runs (LLM spend). A separate kill switch from STUDIO_ENABLED: the worker exists
    # only when both are on. The tracing guard is the planner's (it uses langgraph): prompts must
    # reach the model provider only.
    if settings.studio_runs_active:
        force_tracing_off()
        if _services.llm_registry is None or _services.llm_http_client is None:
            raise RuntimeError("studio runs need the shared LLM registry")
        if workers_enabled and settings.studio_run_worker_in_process:
            _services.studio_run_worker = await _start_studio_run_worker(
                settings,
                _services.llm_registry,
                _services.llm_http_client,
                redis_enabled=redis_enabled,
            )

    # Studio artist chat. Its own kill switch; the supervisor (the asyncio tasks that write replies)
    # lives in every API process that serves the chat, whatever WORKER_MODE says, because a reply
    # is written where the request was accepted. Only the sweep is a worker. No langgraph here, so
    # no tracing guard: chat prompts reach the model provider and nowhere else by construction.
    if settings.studio_chat_active:
        if _services.llm_registry is None or _services.llm_http_client is None:
            raise RuntimeError("studio chat needs the shared LLM registry")
        _services.studio_chat_supervisor = _build_studio_chat_supervisor(
            settings, _services.llm_registry, _services.llm_http_client
        )
        if workers_enabled:
            _services.studio_chat_sweep_worker = await _start_studio_chat_sweep_worker(
                settings, redis_enabled=redis_enabled
            )

    # Suno generation: the request side only queues, so this worker is what submits to Suno.
    if (
        settings.suno_generation_active
        and workers_enabled
        and settings.suno_generation_worker_in_process
    ):
        _services.suno_generation_worker = await _start_suno_generation_worker(
            settings, redis_enabled=redis_enabled
        )

    # Studio shot takes: a render request only queues, so this worker is what sends them to Wan
    # through the ordinary generation path (S4b-5). Without the Wan provider the generation path
    # refuses every take at once (model_not_allowed): a clear, fast failure, not a silent wait.
    if settings.studio_enabled and workers_enabled and settings.studio_take_worker_in_process:
        _services.studio_take_worker = await _start_studio_take_worker(
            settings, _services.generation_service, redis_enabled=redis_enabled
        )

    # Studio final cuts: a request only queues, so this worker is what assembles them. It reads
    # the takes and the song from R2 and writes the video back.
    if (
        settings.studio_enabled
        and workers_enabled
        and settings.studio_final_cut_worker_in_process
        and _services.r2_storage is not None
    ):
        _services.studio_final_cut_worker = await _start_studio_final_cut_worker(
            settings, _services.r2_storage, redis_enabled=redis_enabled
        )

    # Audio analysis: the sweeps run here so that queued jobs still fail, and expired leases are
    # still taken back, while no analyzer is up. The analyzer itself is another process.
    if settings.audio_analysis_active and workers_enabled:
        _services.audio_analysis_sweep_worker = await _start_audio_analysis_sweep_worker(
            settings, redis_enabled=redis_enabled
        )

    # Initialize Web Push (requires VAPID keys + Redis — see Settings.push_enabled)
    if settings.push_enabled:
        if settings.vapid_private_key is None or settings.vapid_subject is None:
            raise RuntimeError(
                "settings.push_enabled is True but vapid_private_key/vapid_subject is None"
            )
        _services.push_service = PushService(
            sender=PywebpushSender(
                private_key=settings.vapid_private_key,
                subject=settings.vapid_subject,
            ),
            broadcast_concurrency=settings.push_broadcast_concurrency,
        )
        logger.info("push_service.initialized")

        if workers_enabled:
            _services.push_dispatcher = PushDispatcher(
                push_service=_services.push_service,
                session_factory=_services.db_manager.session_factory,
                redis_enabled=redis_enabled,
            )
            await _services.push_dispatcher.start()
            logger.info("push_dispatcher.started")
    else:
        logger.warning(
            "push.not_configured",
            hint="Set VAPID_PUBLIC_KEY/VAPID_PRIVATE_KEY/VAPID_SUBJECT and REDIS_URL to enable Web Push",
        )

    # Initialize Telegram ops notifications (requires bot token + Redis — see
    # Settings.telegram_enabled)
    if settings.telegram_enabled:
        if settings.telegram_bot_token is None:
            raise RuntimeError("settings.telegram_enabled is True but telegram_bot_token is None")
        _services.telegram_sender = HttpxTelegramSender(
            bot_token=settings.telegram_bot_token.get_secret_value(),
            send_timeout_seconds=settings.telegram_send_timeout_seconds,
        )
        logger.info("telegram_sender.initialized")

        if workers_enabled:
            _services.telegram_dispatcher = TelegramDispatcher(
                sender=_services.telegram_sender,
                session_factory=_services.db_manager.session_factory,
                redis_enabled=redis_enabled,
            )
            await _services.telegram_dispatcher.start()
            logger.info("telegram.dispatcher.started")

            _services.telegram_link_poller = TelegramLinkPoller(
                sender=_services.telegram_sender,
                session_factory=_services.db_manager.session_factory,
                poll_timeout_seconds=settings.telegram_poll_timeout_seconds,
                redis_enabled=redis_enabled,
                redis_client_factory=get_operational_redis_client,
            )
            await _services.telegram_link_poller.start()
            logger.info("telegram.link_poller.started")
    else:
        logger.warning(
            "telegram.not_configured",
            hint="Set TELEGRAM_BOT_TOKEN and REDIS_URL to enable Telegram ops notifications",
        )

    _services.admin_notification_service = AdminNotificationService(
        sender=_services.telegram_sender,
        link_token_ttl_seconds=settings.telegram_link_token_ttl_seconds,
    )
    logger.info("admin_notification_service.initialized")

    # Initialize health check registry and service
    from src.api.services.health.checkers.cloud_provider import GrokChecker, ModelStudioChecker
    from src.api.services.health.checkers.gpu_session import GpuSessionReconciler
    from src.api.services.health.checkers.infrastructure import (
        PostgresChecker,
        R2Checker,
        RedisChecker,
    )
    from src.api.services.health.checkers.platform_api import VastAIChecker
    from src.api.services.health.checkers.token_revocation import TokenRevocationChecker
    from src.api.services.health.registry import HealthCheckRegistry

    # Shared HTTP client for health check probes (cloud providers, platform APIs)
    health_http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(10.0, connect=5.0),
        follow_redirects=True,
    )
    _services.health_http_client = health_http_client

    health_registry = HealthCheckRegistry()
    health_registry.register(PostgresChecker(session_factory=_services.db_manager.session_factory))
    if settings.redis_url:
        health_registry.register(RedisChecker(redis=get_operational_redis_client()))
    if _services.r2_storage is not None:
        health_registry.register(R2Checker(r2_storage=_services.r2_storage))
    if _services.token_revocation_service is None:
        raise RuntimeError("token_revocation_service must be initialized before health checks")
    # Registered unconditionally (not gated on settings.redis_url) — the
    # checker itself reports `inactive` with an explanatory message when
    # Redis isn't configured (A2), so that state is visible on the health
    # endpoint rather than simply absent from it.
    health_registry.register(TokenRevocationChecker(service=_services.token_revocation_service))

    # Cloud provider checkers (per-product)
    if settings.grok_configured:
        for product_slug in ["vex", "synthara"]:
            health_registry.register(
                GrokChecker(
                    http_client=health_http_client,
                    api_base_url=settings.xai_api_base_url,
                    api_key=settings.xai_api_key,
                    product_id=product_slug,
                )
            )

    if settings.model_studio_configured and settings.model_studio_api_key is not None:
        for product_slug in ["vex", "synthara"]:
            health_registry.register(
                ModelStudioChecker(
                    http_client=health_http_client,
                    base_url=settings.model_studio_base_url,
                    api_key=settings.model_studio_api_key.get_secret_value(),
                    product_id=product_slug,
                )
            )

    # Platform API checkers (global)
    health_registry.register(
        VastAIChecker(
            http_client=health_http_client,
            api_key=settings.vastai_api_key if settings.vastai_configured else None,
        )
    )

    # GPU session reconciler (global — reconciles across all products)
    health_registry.register(
        GpuSessionReconciler(
            session_factory=_services.db_manager.session_factory,
            http_client=health_http_client,
            tunnel_domain=settings.aisha_cf_tunnel_domain,
            tunnel_prefix=settings.aisha_cf_tunnel_prefix,
            grace_seconds=settings.gpu_session_stale_grace_seconds,
        )
    )

    _services.health_service = HealthService(
        registry=health_registry,
        timeout_seconds=settings.health_check_timeout_seconds,
    )
    logger.info("health_service.initialized")

    # Build credit guard only when the GPU session stack is available.
    session_credit_guard: SessionCreditGuard | None = None
    if _services.gpu_session_service is not None:
        session_credit_guard = SessionCreditGuard(
            session_factory=_services.db_manager.session_factory,
            billing_service=get_billing_service(),
            gpu_session_service=_services.gpu_session_service,
            settings=settings,
            event_bus=_services.event_bus,
        )
        logger.info("session_credit_guard.initialized")

    # Initialize and start health snapshot + snapshot-cleanup workers
    if workers_enabled:
        _services.health_snapshot_worker = HealthSnapshotWorker(
            health_service=_services.health_service,
            db_manager=_services.db_manager,
            interval_seconds=settings.health_snapshot_interval_seconds,
            redis_url=settings.redis_url,
            session_credit_guard=session_credit_guard,
            ops_event_bus=_services.ops_event_bus,
            redis_client_factory=get_operational_redis_client,
        )
        await _services.health_snapshot_worker.start()

        _services.health_snapshot_cleanup_worker = HealthSnapshotCleanupWorker(
            db_manager=_services.db_manager,
            retention_days=settings.health_snapshot_retention_days,
            redis_enabled=redis_enabled,
            redis_client_factory=get_operational_redis_client,
        )
        await _services.health_snapshot_cleanup_worker.start()

    # Register the worker heartbeat checker last, now that every worker that
    # will ever exist this process has been constructed. health_registry is
    # held by reference inside health_service, so registering after the
    # fact still takes effect for future checks.
    all_workers: list[PeriodicWorker] = [
        w
        for w in (
            _services.token_cleanup_worker,
            _services.mcp_oauth_sweep_worker,
            _services.studio_run_worker,
            _services.suno_generation_worker,
            _services.studio_take_worker,
            _services.studio_final_cut_worker,
            _services.audio_analysis_sweep_worker,
            _services.content_retention_worker,
            _services.account_erasure_worker,
            _services.aisha_job_poller,
            _services.gpu_provisioning_worker,
            _services.orphaned_tunnel_cleanup_worker,
            _services.billing_reconciler_worker,
            _services.gpu_session_command_sweep_worker,
            _services.deployment_orchestration_worker,
            _services.health_snapshot_worker,
            _services.health_snapshot_cleanup_worker,
            _services.grok_video_worker,
            _services.wan_video_worker,
            _services.grok_receipt_reconciler_worker,
            _services.wan_receipt_reconciler_worker,
            _services.payment_currency_sync_worker,
            _services.telegram_link_poller,
        )
        if w is not None
    ]
    health_registry.register(WorkerHeartbeatChecker(workers=all_workers))

    return _services.jwt_service  # Return for storing in app.state


async def shutdown_services() -> None:
    """Cleanup service resources.

    Called during application shutdown.
    """
    global _services

    # Stop GPU session workers before closing their dependencies
    if _services.gpu_provisioning_worker is not None:
        await _services.gpu_provisioning_worker.stop()

    if _services.billing_reconciler_worker is not None:
        await _services.billing_reconciler_worker.stop()

    if _services.gpu_session_command_sweep_worker is not None:
        await _services.gpu_session_command_sweep_worker.stop()

    if _services.deployment_orchestration_worker is not None:
        await _services.deployment_orchestration_worker.stop()

    if _services.orphaned_tunnel_cleanup_worker is not None:
        await _services.orphaned_tunnel_cleanup_worker.stop()

    # Stop the bundle-index sync loop. Owned by the GPU session stack — its
    # background asyncio task must be cancelled before the event loop closes
    # to avoid pending-task warnings on shutdown.
    if _services.bundle_index is not None:
        await _services.bundle_index.stop()
        logger.info("bundle_index.stopped")

    if _services.gpu_session_http_client is not None:
        await _services.gpu_session_http_client.aclose()
        logger.info("gpu_session_http_client.closed")

    if _services.github_http_client is not None:
        await _services.github_http_client.aclose()
        logger.info("github_http_client.closed")

    if _services.aisha_job_poller is not None:
        await _services.aisha_job_poller.stop()
        logger.info("aisha_job_poller.stopped")

    # Stop DB-dependent workers before closing the pool so their cancellation
    # cleanup (rollback + session.close) can still return connections cleanly.
    if _services.token_cleanup_worker is not None:
        await _services.token_cleanup_worker.stop()

    if _services.mcp_oauth_sweep_worker is not None:
        await _services.mcp_oauth_sweep_worker.stop()

    # The run worker drains its in-flight runs, so it stops before the pool and its client close.
    if _services.studio_run_worker is not None:
        await _services.studio_run_worker.stop()

    # Finishes its tick (or leaves its rows to their leases) before the Suno stack and pool close.
    if _services.suno_generation_worker is not None:
        await _services.suno_generation_worker.stop()

    # Finishes its tick (or leaves its takes to their leases) before the pool closes.
    if _services.studio_take_worker is not None:
        await _services.studio_take_worker.stop()

    # Gives a running assembly the drain budget; a cancelled one is claimed again after its lease.
    if _services.studio_final_cut_worker is not None:
        await _services.studio_final_cut_worker.stop()

    if _services.audio_analysis_sweep_worker is not None:
        await _services.audio_analysis_sweep_worker.stop()

    # In-flight chat replies are failed and refunded (server_shutdown) while the pool and the HTTP
    # client are still open; then the sweep worker stops.
    if _services.studio_chat_supervisor is not None:
        await _services.studio_chat_supervisor.shutdown()
        logger.info("studio_chat_supervisor.stopped")
    if _services.studio_chat_sweep_worker is not None:
        await _services.studio_chat_sweep_worker.stop()

    if _services.llm_http_client is not None:
        await _services.llm_http_client.aclose()
        logger.info("llm_http_client.closed")

    if _services.content_retention_worker is not None:
        await _services.content_retention_worker.stop()

    if _services.account_erasure_worker is not None:
        await _services.account_erasure_worker.stop()

    if _services.payment_currency_sync_worker is not None:
        await _services.payment_currency_sync_worker.stop()

    if _services.push_dispatcher is not None:
        await _services.push_dispatcher.stop()

    if _services.telegram_dispatcher is not None:
        await _services.telegram_dispatcher.stop()

    if _services.telegram_link_poller is not None:
        await _services.telegram_link_poller.stop()

    if _services.telegram_sender is not None:
        await _services.telegram_sender.aclose()

    if _services.health_snapshot_worker is not None:
        await _services.health_snapshot_worker.stop()

    if _services.health_snapshot_cleanup_worker is not None:
        await _services.health_snapshot_cleanup_worker.stop()

    if _services.grok_video_worker is not None:
        await _services.grok_video_worker.stop()

    if _services.wan_video_worker is not None:
        await _services.wan_video_worker.stop()

    if _services.grok_receipt_reconciler_worker is not None:
        await _services.grok_receipt_reconciler_worker.stop()

    if _services.wan_receipt_reconciler_worker is not None:
        await _services.wan_receipt_reconciler_worker.stop()

    if _services.r2_storage is not None:
        await _services.r2_storage.close()
        logger.info("r2.closed")

    if _services.r2_public_assets_storage is not None:
        await _services.r2_public_assets_storage.close()
        logger.info("r2_public_assets.closed")

    if _services.receipt_db_manager is not None:
        await _services.receipt_db_manager.close()
        logger.info("receipt_db.closed")

    # Before the database: the Suno account service opens its own sessions.
    await suno_wiring.close_suno_stack()

    if _services.db_manager is not None:
        await _services.db_manager.close()
        logger.info("db.closed")

    if _services.grok_job_service is not None:
        await _services.grok_job_service.close()
        logger.info("grok.closed")

    if _services.wan_job_service is not None:
        await _services.wan_job_service.close()
    if _services.model_studio_client is not None:
        await _services.model_studio_client.close()
        logger.info("alibaba.closed")

    if _services.health_http_client is not None:
        await _services.health_http_client.aclose()
        logger.info("health_http_client.closed")

    if _services.oauth_http_client is not None:
        await _services.oauth_http_client.aclose()
        logger.info("oauth_http_client.closed")

    from src.core.redis import close_redis_pool

    await close_redis_pool()

    # Reset container to clean state
    _services = ServiceContainer()


# Dependency providers for Litestar
dependencies = {
    # Authentication services
    "auth_service": Provide(get_auth_service, sync_to_thread=False),
    "user_service": Provide(get_user_service, sync_to_thread=False),
    # Core services
    "workflow_service": Provide(get_workflow_service, sync_to_thread=False),
    "settings": Provide(provide_settings, sync_to_thread=False),
    # Storage services
    "r2_storage": Provide(get_r2_storage, sync_to_thread=False),
    "session": Provide(get_db_session),
    "user_content": Provide(get_user_content, sync_to_thread=False),
    # Grok services
    "grok_job_service": Provide(get_grok_job_service, sync_to_thread=False),
    # Alibaba Model Studio (Wan) services
    "wan_job_service": Provide(get_wan_job_service, sync_to_thread=False),
    # Billing services
    "billing_service": Provide(get_billing_service, sync_to_thread=False),
    "pricing_service": Provide(get_pricing_service, sync_to_thread=False),
    "organization_service": Provide(get_organization_service, sync_to_thread=False),
    "payment_service": Provide(get_payment_service, sync_to_thread=False),
    "signup_bonus_service": Provide(get_signup_bonus_service, sync_to_thread=False),
    "payment_provider_state_service": Provide(
        get_payment_provider_state_service, sync_to_thread=False
    ),
    "payment_currency_sync_service": Provide(
        get_payment_currency_sync_service, sync_to_thread=False
    ),
    # Email services
    "email_verification_service": Provide(get_email_verification_service, sync_to_thread=False),
    # Unified job service
    "unified_job_service": Provide(get_unified_job_service, sync_to_thread=False),
    # Unified generation service
    "generation_service": Provide(get_generation_service, sync_to_thread=False),
    # Real-time events
    "event_bus": Provide(get_event_bus, sync_to_thread=False),
    "sse_ticket_service": Provide(get_sse_ticket_service, sync_to_thread=False),
    # Product context (resolved by ProductMiddleware)
    "product_config": Provide(get_product_config, sync_to_thread=False),
    "product_id": Provide(get_product_id, sync_to_thread=False),
    # JWT service (needed by auth routes to mint content tokens)
    "jwt_service": Provide(get_jwt_service, sync_to_thread=False),
    # Legal documents (registry singleton + request-scoped acceptance service)
    "legal_registry": Provide(get_legal_registry, sync_to_thread=False),
    "legal_acceptance_service": Provide(get_legal_acceptance_service, sync_to_thread=False),
    # Client IP (trusted-header aware) + user agent, for acceptance evidence
    "request_context": Provide(provide_request_context, sync_to_thread=False),
    # Terminate-all-sessions sequence (request-scoped, never commits)
    "session_termination_service": Provide(get_session_termination_service, sync_to_thread=False),
    # OAuth sign-in (registry singleton + request-scoped service)
    "oauth_registry": Provide(get_oauth_registry, sync_to_thread=False),
    "oauth_service": Provide(get_oauth_service, sync_to_thread=False),
    # Token revocation (needed by the logout route to denylist its own jti)
    "token_revocation_service": Provide(get_token_revocation_service, sync_to_thread=False),
    # Content proxy
    "content_proxy": Provide(get_content_proxy, sync_to_thread=False),
    # Library
    "library_service": Provide(get_library_service, sync_to_thread=False),
    "library_project_service": Provide(get_library_project_service, sync_to_thread=False),
    "library_tag_service": Provide(get_library_tag_service, sync_to_thread=False),
    # Media Project Studio (request-scoped; gated by studio_feature_guard on the controllers)
    "studio_artist_service": Provide(get_studio_artist_service, sync_to_thread=False),
    "studio_cast_service": Provide(get_studio_cast_service, sync_to_thread=False),
    "studio_track_audio_service": Provide(get_studio_track_audio_service, sync_to_thread=False),
    "studio_track_release_service": Provide(get_studio_track_release_service, sync_to_thread=False),
    "studio_storyboard_service": Provide(get_studio_storyboard_service, sync_to_thread=False),
    "studio_take_service": Provide(get_studio_take_service, sync_to_thread=False),
    "studio_final_cut_service": Provide(get_studio_final_cut_service, sync_to_thread=False),
    "audio_analysis_request_service": Provide(
        get_audio_analysis_request_service, sync_to_thread=False
    ),
    "suno_analysis_import_service": Provide(get_suno_analysis_import_service, sync_to_thread=False),
    "studio_timeline_service": Provide(get_studio_timeline_service, sync_to_thread=False),
    "studio_memory_service": Provide(get_studio_memory_service, sync_to_thread=False),
    "studio_project_service": Provide(get_studio_project_service, sync_to_thread=False),
    "studio_artwork_service": Provide(get_studio_artwork_service, sync_to_thread=False),
    "studio_track_service": Provide(get_studio_track_service, sync_to_thread=False),
    "studio_version_service": Provide(get_studio_version_service, sync_to_thread=False),
    "studio_export_service": Provide(get_studio_export_service, sync_to_thread=False),
    "studio_suno_import_service": Provide(get_suno_import_service, sync_to_thread=False),
    "studio_price_book": Provide(get_studio_price_book, sync_to_thread=False),
    "studio_run_service": Provide(get_studio_run_service, sync_to_thread=False),
    # Suno link: only reachable behind SUNO_LINK_ENABLED (the Suno stack exists then). The
    # closure is also used by account closure, which works with the link switched off.
    "external_account_service": Provide(
        suno_wiring.get_external_account_service, sync_to_thread=False
    ),
    "external_account_closure": Provide(
        suno_wiring.get_external_account_closure, sync_to_thread=False
    ),
    "suno_link_service": Provide(suno_wiring.get_suno_link_service, sync_to_thread=False),
    "suno_account_service": Provide(suno_wiring.get_suno_account_service, sync_to_thread=False),
    # Suno generation: only reachable behind SUNO_GENERATION_ENABLED
    "suno_generation_service": Provide(get_suno_generation_service, sync_to_thread=False),
    "suno_generation_queries": Provide(get_suno_generation_queries, sync_to_thread=False),
    "suno_song_keep_service": Provide(get_suno_song_keep_service, sync_to_thread=False),
    "suno_library_service": Provide(suno_wiring.get_suno_library_service, sync_to_thread=False),
    "suno_song_import_service": Provide(get_suno_song_import_service, sync_to_thread=False),
    "suno_cover_import_service": Provide(get_suno_cover_import_service, sync_to_thread=False),
    # Studio artist chat: reachable only behind STUDIO_CHAT_ENABLED (the supervisor exists then)
    "studio_chat_service": Provide(get_studio_chat_service, sync_to_thread=False),
    "studio_memory_draft_service": Provide(get_studio_memory_draft_service, sync_to_thread=False),
    # In-product problem reports
    "feedback_service": Provide(get_feedback_service, sync_to_thread=False),
    # Idempotency
    "idempotency_service": Provide(get_idempotency_service, sync_to_thread=False),
    # MCP and its OAuth server (their routes and tools exist or answer only when MCP is served)
    "mcp_authorization_server": Provide(
        mcp_wiring.get_mcp_authorization_server, sync_to_thread=False
    ),
    "mcp_consent_service": Provide(mcp_wiring.get_mcp_consent_service, sync_to_thread=False),
    "mcp_principal": Provide(mcp_wiring.get_mcp_principal, sync_to_thread=False),
    "studio_catalog_service": Provide(mcp_wiring.get_studio_catalog_service),
    # Health
    "health_service": Provide(get_health_service, sync_to_thread=False),
    # GPU sessions
    "gpu_session_service": Provide(get_gpu_session_service, sync_to_thread=False),
    "gpu_session_closure": Provide(get_gpu_session_closure, sync_to_thread=False),
    # Internal operation events (node bearer auth validated in handler)
    "operation_event_service": Provide(get_operation_event_service, sync_to_thread=False),
    # Internal command queue claim (node bearer auth validated in handler)
    "gpu_session_command_service": Provide(get_gpu_session_command_service, sync_to_thread=False),
    # Internal GitHub token pull (node bearer auth validated in the service)
    "gpu_session_github_token_service": Provide(
        get_gpu_session_github_token_service, sync_to_thread=False
    ),
    # Bootstrap script delivery + provisioner failure webhook (D3 — no guard,
    # per-session token validated in the service)
    "provisioning_script_service": Provide(get_provisioning_script_service, sync_to_thread=False),
    "provisioning_webhook_service": Provide(get_provisioning_webhook_service, sync_to_thread=False),
    # P4: attach/remove additional model deployments on a session
    "gpu_session_deployment_service": Provide(
        get_gpu_session_deployment_service, sync_to_thread=False
    ),
    # Web Push
    "push_service": Provide(get_push_service, sync_to_thread=False),
    # Admin ops notifications (Telegram)
    "admin_notification_service": Provide(get_admin_notification_service, sync_to_thread=False),
}
