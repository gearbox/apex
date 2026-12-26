"""GPU session HTTP endpoints."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

import structlog
from litestar import Controller, Response, delete, get, post
from litestar.di import Provide
from litestar.exceptions import NotFoundException, PermissionDeniedException
from litestar.params import Body, Parameter
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_202_ACCEPTED,
    HTTP_402_PAYMENT_REQUIRED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_503_SERVICE_UNAVAILABLE,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.auth import get_current_user_id
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.gpu_session import (
    AttachDeploymentRequest,
    DeploymentMutationResponse,
    DeploymentResponse,
    GpuSessionListItemResponse,
    GpuSessionResponse,
    ListSessionsResponse,
    StartSessionRequest,
    StopConfirmationResponse,
    StopSessionRequest,
)
from src.api.schemas.operation import OperationResponse
from src.api.security import auth_guard
from src.api.services.billing import BillingService
from src.api.services.billing_errors import InsufficientBalanceError
from src.api.services.bundle_index import BundleNotFoundError
from src.api.services.gpu_session.deployment_service import GpuSessionDeploymentService
from src.api.services.gpu_session.exceptions import (
    DeploymentAlreadyLiveError,
    DeploymentHasInFlightJobsError,
    DeploymentNotLiveError,
    GpuSessionError,
    InvalidSessionStateError,
    LastDeploymentRequiresForceError,
    ProvisioningUnavailableError,
    RetainBundlesUnresolvableError,
    SessionAlreadyExistsError,
    SessionHasInFlightJobsError,
)
from src.api.services.gpu_session.schemas import StopConfirmation
from src.api.services.gpu_session.service import (
    GpuSessionService,
    billable_minutes_for_active_seconds,
)
from src.api.services.vastai.exceptions import NoCapacityError, VastAIError
from src.core.config import Settings
from src.core.enums import GpuSessionStatus, ModelType, UserRole
from src.core.product import ProductConfig
from src.db.repositories.gpu_session_deployment import GpuSessionDeploymentRepository
from src.db.repositories.gpu_session_operation import GpuSessionOperationRepository
from src.db.repositories.job import JobRepository

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.db.models.gpu_session import GpuSession
    from src.db.models.gpu_session_deployment import GpuSessionDeployment
    from src.db.models.gpu_session_operation import GpuSessionOperation

logger = structlog.get_logger(__name__)


async def _bootstrap_operation(
    session: AsyncSession, gpu_session: GpuSession
) -> GpuSessionOperation | None:
    """Fetch the current bootstrap operation projection for one response."""
    if gpu_session.bootstrap_operation_id is None:
        return None
    return await GpuSessionOperationRepository(session).get(gpu_session.bootstrap_operation_id)


async def _deployments_for_sessions(
    session: AsyncSession, sessions: Sequence[GpuSession]
) -> dict[UUID, list[GpuSessionDeployment]]:
    """Fetch all deployments in one query, avoiding list N+1s."""
    return await GpuSessionDeploymentRepository(session).list_for_sessions([s.id for s in sessions])


async def _deployments_for_session(
    session: AsyncSession, gpu_session: GpuSession
) -> list[GpuSessionDeployment]:
    """Fetch this session's deployments for one response."""
    return list(await GpuSessionDeploymentRepository(session).list_for_session(gpu_session.id))


async def _current_operations_for_session(
    session: AsyncSession, gpu_session: GpuSession
) -> dict[UUID, GpuSessionOperation]:
    """Load all deployment current-operation projections with one DISTINCT ON query."""
    return await GpuSessionOperationRepository(session).latest_by_deployment(gpu_session.id)


class GpuSessionController(Controller):
    """GPU session lifecycle endpoints."""

    path = "/v1/sessions"
    tags: Sequence[str] | None = ("GPU Sessions",)
    guards = [auth_guard]  # noqa: RUF012
    dependencies = {  # noqa: RUF012
        "current_user_id": Provide(get_current_user_id),
    }

    @post("/", status_code=HTTP_201_CREATED)
    async def start(
        self,
        current_user_id: UUID,
        data: Annotated[StartSessionRequest, Body()],
        session: AsyncSession,
        gpu_session_service: GpuSessionService,
        billing_service: BillingService,
        product_id: str,
        product_config: ProductConfig,
    ) -> Response[GpuSessionResponse | ErrorEnvelope]:
        """Start a new GPU session for a model."""
        if refused := _refuse_model(data.model, product_config):
            return refused

        bundle_override = data.bundle_override
        if bundle_override is not None:
            from src.db.repositories import UserRepository

            repo = UserRepository(session)
            user = await repo.get_active_user(current_user_id)
            role = user.role if user is not None else None
            role_value = role.value if isinstance(role, UserRole) else str(role)
            is_admin = role_value in (UserRole.ADMIN.value, UserRole.SUPERADMIN.value)
            if not is_admin:
                raise PermissionDeniedException("bundle_override is admin-only")

        account = await billing_service.resolve_account_for_user(current_user_id, session=session)

        try:
            gpu_session = await gpu_session_service.start_session(
                user_id=current_user_id,
                product_id=product_id,
                model_type=data.model,
                bundle_override=bundle_override,
                account_id=account.id,
            )
        except SessionAlreadyExistsError as exc:
            return _error(HTTP_409_CONFLICT, "session_already_exists", str(exc))
        except InsufficientBalanceError as exc:
            return _error(HTTP_402_PAYMENT_REQUIRED, "insufficient_balance", str(exc))
        except ProvisioningUnavailableError as exc:
            return _error(HTTP_503_SERVICE_UNAVAILABLE, "provisioning_unavailable", str(exc))
        except NoCapacityError as exc:
            return _error(HTTP_503_SERVICE_UNAVAILABLE, "no_gpu_capacity", str(exc))
        except VastAIError:
            logger.exception("gpu_session.start.vastai_error", user_id=str(current_user_id))
            return _error(
                HTTP_503_SERVICE_UNAVAILABLE, "provisioning_failed", "GPU provisioning failed"
            )

        operation = await _bootstrap_operation(session, gpu_session)
        deployments = await _deployments_for_session(session, gpu_session)
        current_operations = await _current_operations_for_session(session, gpu_session)
        return Response(
            content=GpuSessionResponse.from_model(
                gpu_session,
                bootstrap_operation=operation,
                deployments=deployments,
                current_operations=current_operations,
            ),
            status_code=HTTP_201_CREATED,
        )

    @get("/")
    async def list_sessions(
        self,
        current_user_id: UUID,
        gpu_session_service: GpuSessionService,
        product_id: str,
        session: AsyncSession,
        include_terminal: Annotated[bool, Parameter(query="include_terminal")] = False,
    ) -> ListSessionsResponse:
        """List GPU sessions for the current user."""
        sessions = await gpu_session_service.list_user_sessions(
            user_id=current_user_id,
            product_id=product_id,
            include_terminal=include_terminal,
        )
        deployments_by_session = await _deployments_for_sessions(session, sessions)
        return ListSessionsResponse(
            sessions=[
                GpuSessionListItemResponse.from_model(
                    gpu_session,
                    deployments=deployments_by_session.get(gpu_session.id, []),
                )
                for gpu_session in sessions
            ]
        )

    @get("/{session_id:uuid}")
    async def get_session(
        self,
        current_user_id: UUID,
        session_id: UUID,
        gpu_session_service: GpuSessionService,
        product_id: str,
        session: AsyncSession,
    ) -> GpuSessionResponse:
        """Get a specific GPU session."""
        session_row = await gpu_session_service.get_session(
            session_id=session_id,
            user_id=current_user_id,
            product_id=product_id,
        )
        if session_row is None:
            raise NotFoundException(detail=f"Session {session_id} not found")

        in_flight_count = 0
        if session_row.status == GpuSessionStatus.active:
            # Only meaningful for active sessions; non-active sessions can't
            # have in-flight jobs by construction (sweeps already ran).
            job_repo = JobRepository(session)
            in_flight_count = await job_repo.count_in_flight_for_session(session_id)

        operation = await _bootstrap_operation(session, session_row)
        deployments = await _deployments_for_session(session, session_row)
        current_operations = await _current_operations_for_session(session, session_row)
        return GpuSessionResponse.from_model(
            session_row,
            bootstrap_operation=operation,
            in_flight_job_count=in_flight_count,
            deployments=deployments,
            current_operations=current_operations,
        )

    @get("/{session_id:uuid}/operations/{operation_id:uuid}")
    async def get_operation(
        self,
        current_user_id: UUID,
        session_id: UUID,
        operation_id: UUID,
        product_id: str,
        session: AsyncSession,
    ) -> OperationResponse:
        """Read one operation without disclosing cross-user/session existence."""
        operation = await GpuSessionOperationRepository(session).get_for_user(
            operation_id, session_id, current_user_id, product_id
        )
        if operation is None:
            raise NotFoundException(detail=f"Operation {operation_id} not found")
        return OperationResponse.from_model(operation)

    @post("/{session_id:uuid}/pause", status_code=HTTP_200_OK)
    async def pause(
        self,
        current_user_id: UUID,
        session_id: UUID,
        gpu_session_service: GpuSessionService,
        product_id: str,
        session: AsyncSession,
    ) -> Response[GpuSessionResponse | ErrorEnvelope]:
        """Pause an active GPU session."""
        try:
            session_row = await gpu_session_service.pause_session(
                session_id=session_id,
                user_id=current_user_id,
                product_id=product_id,
            )
        except SessionHasInFlightJobsError as exc:
            return Response(
                content=ErrorEnvelope(
                    error="jobs_in_flight",
                    message=str(exc),
                    status_code=HTTP_409_CONFLICT,
                    detail={"in_flight_count": exc.in_flight_count},
                ),
                status_code=HTTP_409_CONFLICT,
            )
        except InvalidSessionStateError as exc:
            return _error(HTTP_409_CONFLICT, "invalid_state", str(exc))
        except GpuSessionError as exc:
            return _error(HTTP_404_NOT_FOUND, "session_not_found", str(exc))

        operation = await _bootstrap_operation(session, session_row)
        deployments = await _deployments_for_session(session, session_row)
        current_operations = await _current_operations_for_session(session, session_row)
        return Response(
            content=GpuSessionResponse.from_model(
                session_row,
                bootstrap_operation=operation,
                deployments=deployments,
                current_operations=current_operations,
            ),
            status_code=HTTP_200_OK,
        )

    @post("/{session_id:uuid}/resume", status_code=HTTP_200_OK)
    async def resume(
        self,
        current_user_id: UUID,
        session_id: UUID,
        gpu_session_service: GpuSessionService,
        product_id: str,
        session: AsyncSession,
    ) -> Response[GpuSessionResponse | ErrorEnvelope]:
        """Resume a paused GPU session."""
        try:
            session_row = await gpu_session_service.resume_session(
                session_id=session_id,
                user_id=current_user_id,
                product_id=product_id,
            )
        except InvalidSessionStateError as exc:
            return _error(HTTP_409_CONFLICT, "invalid_state", str(exc))
        except GpuSessionError as exc:
            return _error(HTTP_404_NOT_FOUND, "session_not_found", str(exc))

        operation = await _bootstrap_operation(session, session_row)
        deployments = await _deployments_for_session(session, session_row)
        current_operations = await _current_operations_for_session(session, session_row)
        return Response(
            content=GpuSessionResponse.from_model(
                session_row,
                bootstrap_operation=operation,
                deployments=deployments,
                current_operations=current_operations,
            ),
            status_code=HTTP_200_OK,
        )

    @post("/{session_id:uuid}/stop", status_code=HTTP_200_OK)
    async def stop(
        self,
        current_user_id: UUID,
        session_id: UUID,
        data: Annotated[StopSessionRequest, Body()],
        gpu_session_service: GpuSessionService,
        product_id: str,
        settings: Settings,
        session: AsyncSession,
    ) -> Response[GpuSessionResponse | StopConfirmationResponse | ErrorEnvelope]:
        """Two-call stop: first call returns cost confirmation, second call executes."""
        try:
            result = await gpu_session_service.stop_session(
                session_id=session_id,
                user_id=current_user_id,
                product_id=product_id,
                confirmed=data.confirmed,
            )
        except InvalidSessionStateError as exc:
            return _error(HTTP_409_CONFLICT, "invalid_state", str(exc))
        except GpuSessionError as exc:
            return _error(HTTP_404_NOT_FOUND, "session_not_found", str(exc))

        if isinstance(result, StopConfirmation):
            minutes = billable_minutes_for_active_seconds(result.active_duration_seconds)
            estimated_tokens = minutes * settings.gpu_session_tokens_per_minute
            return Response(
                content=StopConfirmationResponse(
                    session_id=result.session_id,
                    model_type=result.model_type,
                    vastai_gpu_name=result.vastai_gpu_name,
                    vastai_cost_per_hour_micros=result.vastai_cost_per_hour_micros,
                    active_duration_seconds=result.active_duration_seconds,
                    paused_duration_seconds=result.paused_duration_seconds,
                    estimated_final_tokens=estimated_tokens,
                    message=result.message,
                ),
                status_code=HTTP_200_OK,
            )
        operation = await _bootstrap_operation(session, result)
        deployments = await _deployments_for_session(session, result)
        current_operations = await _current_operations_for_session(session, result)
        return Response(
            content=GpuSessionResponse.from_model(
                result,
                bootstrap_operation=operation,
                deployments=deployments,
                current_operations=current_operations,
            ),
            status_code=HTTP_200_OK,
        )

    @post("/{session_id:uuid}/deployments", status_code=HTTP_202_ACCEPTED)
    async def attach_deployment(
        self,
        current_user_id: UUID,
        session_id: UUID,
        data: Annotated[AttachDeploymentRequest, Body()],
        gpu_session_deployment_service: GpuSessionDeploymentService,
        product_id: str,
        product_config: ProductConfig,
    ) -> Response[DeploymentMutationResponse | ErrorEnvelope]:
        """Attach a new model to a running session, provisioned additively (P4)."""
        if refused := _refuse_model(data.model, product_config):
            return refused

        try:
            deployment, operation = await gpu_session_deployment_service.attach(
                session_id=session_id,
                user_id=current_user_id,
                product_id=product_id,
                model_type=data.model,
            )
        except DeploymentAlreadyLiveError as exc:
            return _error(HTTP_409_CONFLICT, "deployment_already_live", str(exc))
        except InvalidSessionStateError as exc:
            return _error(HTTP_409_CONFLICT, "invalid_state", str(exc))
        except BundleNotFoundError as exc:
            return _error(HTTP_404_NOT_FOUND, "model_not_available", str(exc))
        except GpuSessionError as exc:
            return _error(HTTP_404_NOT_FOUND, "session_not_found", str(exc))

        return Response(
            content=DeploymentMutationResponse(
                deployment=DeploymentResponse.from_model(deployment, current_operation=operation),
                operation=OperationResponse.from_model(operation),
            ),
            status_code=HTTP_202_ACCEPTED,
        )

    @delete("/{session_id:uuid}/deployments/{deployment_id:uuid}", status_code=HTTP_202_ACCEPTED)
    async def remove_deployment(
        self,
        current_user_id: UUID,
        session_id: UUID,
        deployment_id: UUID,
        gpu_session_deployment_service: GpuSessionDeploymentService,
        product_id: str,
        force: Annotated[bool, Parameter(query="force")] = False,
    ) -> Response[DeploymentMutationResponse | ErrorEnvelope]:
        """Remove a model from a running session. Does not restart ComfyUI (P4)."""
        try:
            deployment, operation = await gpu_session_deployment_service.remove(
                session_id=session_id,
                user_id=current_user_id,
                product_id=product_id,
                deployment_id=deployment_id,
                force=force,
            )
        except DeploymentNotLiveError as exc:
            return _error(HTTP_409_CONFLICT, "deployment_not_live", str(exc))
        except LastDeploymentRequiresForceError as exc:
            return _error(HTTP_409_CONFLICT, "last_deployment_requires_force", str(exc))
        except DeploymentHasInFlightJobsError as exc:
            return Response(
                content=ErrorEnvelope(
                    error="jobs_in_flight",
                    message=str(exc),
                    status_code=HTTP_409_CONFLICT,
                    detail={"in_flight_count": exc.in_flight_count},
                ),
                status_code=HTTP_409_CONFLICT,
            )
        except RetainBundlesUnresolvableError as exc:
            return _error(HTTP_409_CONFLICT, "retain_bundles_unresolvable", str(exc))
        except InvalidSessionStateError as exc:
            return _error(HTTP_409_CONFLICT, "invalid_state", str(exc))
        except GpuSessionError as exc:
            return _error(HTTP_404_NOT_FOUND, "session_not_found", str(exc))

        return Response(
            content=DeploymentMutationResponse(
                deployment=DeploymentResponse.from_model(deployment, current_operation=operation),
                operation=OperationResponse.from_model(operation),
            ),
            status_code=HTTP_202_ACCEPTED,
        )


def _refuse_model(model: ModelType, product: ProductConfig) -> Response[Any] | None:
    """403 before anything is rented, for a model the product could never generate with."""
    if product.is_model_allowed(model):
        return None
    return _error(
        HTTP_403_FORBIDDEN,
        "model_not_allowed",
        f"Model '{model.value}' is not available on {product.display_name}",
    )


def _error(status_code: int, error: str, message: str) -> Response[Any]:
    return Response(
        content=ErrorEnvelope(error=error, message=message, status_code=status_code),
        status_code=status_code,
    )
