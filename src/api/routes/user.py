"""User profile API routes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

import structlog
from litestar import Controller, Request, Response, delete, get, patch, post
from litestar.di import Provide
from litestar.exceptions import NotAuthorizedException, NotFoundException
from litestar.params import Body
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_400_BAD_REQUEST,
    HTTP_409_CONFLICT,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas.auth import MessageResponse
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.user import (
    ChangePasswordRequest,
    DeleteAccountResponse,
    UpdateProfileRequest,
    UserProfileResponse,
    UserStatsResponse,
)
from src.api.security import CLEAR_SITE_DATA_HEADER, auth_guard
from src.api.services.age_verification import AgeVerificationError
from src.api.services.auth import AuthService
from src.api.services.external_accounts import ExternalAccountClosure
from src.api.services.legal.acceptance import RequestContext
from src.api.services.user import (
    EmailAlreadyExistsError,
    InvalidPasswordError,
    PasswordNotSetError,
    UserNotFoundError,
    UserService,
)
from src.core.product import ProductConfig

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = structlog.get_logger(__name__)


async def get_current_user_id(request: Request[Any, Any, Any]) -> UUID:
    """Extract current user ID from request state.

    Args:
        request: Litestar request.

    Returns:
        User ID.

    Raises:
        NotAuthorizedException: If not authenticated.
    """
    user_id = request.state.get("user_id")
    if user_id is None:
        raise NotAuthorizedException(detail="Not authenticated")
    return UUID(str(user_id))


class UserController(Controller):
    """User profile management endpoints."""

    path = "/v1/users"
    tags: Sequence[str] | None = ("Users",)
    guards = [auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @get("/me")
    async def get_profile(
        self,
        current_user_id: UUID,
        user_service: UserService,
    ) -> Response[UserProfileResponse | ErrorEnvelope]:
        """Get current user's profile."""
        try:
            profile = await user_service.get_profile(current_user_id)
            return Response(content=profile, status_code=HTTP_200_OK)

        except UserNotFoundError as e:
            raise NotFoundException(detail="User not found") from e

    @patch("/me")
    async def update_profile(
        self,
        current_user_id: UUID,
        data: Annotated[UpdateProfileRequest, Body()],
        user_service: UserService,
        product_config: ProductConfig,
    ) -> Response[UserProfileResponse | ErrorEnvelope]:
        """Update current user's profile."""
        try:
            profile = await user_service.update_profile(
                current_user_id,
                product_config=product_config,
                display_name=data.display_name,
                email=data.email,
                locale=data.locale.value if data.locale is not None else None,
                age_confirmed=data.age_confirmed,
                date_of_birth=data.date_of_birth,
            )
            return Response(content=profile, status_code=HTTP_200_OK)

        except UserNotFoundError as e:
            raise NotFoundException(detail="User not found") from e

        except EmailAlreadyExistsError as e:
            return Response(
                content=ErrorEnvelope(
                    error="email_exists",
                    message=str(e),
                    status_code=HTTP_400_BAD_REQUEST,
                ),
                status_code=HTTP_400_BAD_REQUEST,
            )

        except AgeVerificationError as e:
            return Response(
                content=ErrorEnvelope(
                    error="validation_error",
                    message=str(e),
                    status_code=HTTP_400_BAD_REQUEST,
                ),
                status_code=HTTP_400_BAD_REQUEST,
            )

    # Account recovery must remain available when a token's legal digest is stale.
    @post("/me/password", status_code=HTTP_200_OK, opt={"legal_exempt": True})
    async def change_password(
        self,
        current_user_id: UUID,
        data: Annotated[ChangePasswordRequest, Body()],
        user_service: UserService,
    ) -> Response[MessageResponse | ErrorEnvelope]:
        """Change current user's password.

        All existing sessions will be invalidated, including the caller's
        own — so on success the response also sends
        `Clear-Site-Data: "cache", "storage"` to purge this origin's HTTP
        cache on the device that made the call.
        """
        try:
            await user_service.change_password(
                current_user_id,
                current_password=data.current_password,
                new_password=data.new_password,
            )
            return Response(
                content=MessageResponse(
                    message="Password changed successfully. Please log in again."
                ),
                status_code=HTTP_200_OK,
                headers=CLEAR_SITE_DATA_HEADER,
            )

        except UserNotFoundError as e:
            raise NotFoundException(detail="User not found") from e

        except PasswordNotSetError:
            return Response(
                content=ErrorEnvelope(
                    error="password_not_set",
                    message=("This account has no password yet. Use 'Forgot password' to set one."),
                    status_code=HTTP_409_CONFLICT,
                ),
                status_code=HTTP_409_CONFLICT,
            )

        except InvalidPasswordError:
            return Response(
                content=ErrorEnvelope(
                    error="invalid_password",
                    message="Current password is incorrect",
                    status_code=HTTP_400_BAD_REQUEST,
                ),
                status_code=HTTP_400_BAD_REQUEST,
            )

    @delete("/me", status_code=HTTP_200_OK, opt={"legal_exempt": True})
    async def delete_account(
        self,
        current_user_id: UUID,
        user_service: UserService,
        product_config: ProductConfig,
        request_context: RequestContext,
        session: AsyncSession,
        external_account_closure: ExternalAccountClosure,
    ) -> Response[DeleteAccountResponse]:
        """Deactivate current user's account.

        This is a soft delete - the account can be recovered. Closing the
        account is also how sensitive-data consent is withdrawn: a
        ``withdraw`` event is recorded in the same transaction (products
        that require that consent only). Legal-exempt, so a user who hasn't
        accepted updated terms can still leave.
        Connected external accounts (Suno) are disconnected: their stored
        tokens are deleted with the account, then revoked at the provider
        (best effort).
        All sessions will be invalidated, including the caller's own — so
        on success the response also sends
        `Clear-Site-Data: "cache", "storage"` to purge this origin's HTTP
        cache on the device that made the call.
        """
        try:
            deactivated_at = await user_service.deactivate_account(
                current_user_id, product=product_config, context=request_context
            )
            # In the closure's transaction; the provider is only called once it is committed.
            grants = await external_account_closure.detach(current_user_id)
            await session.commit()
            await external_account_closure.revoke(grants)
            return Response(
                content=DeleteAccountResponse(
                    message="Account has been deactivated",
                    deactivated_at=deactivated_at,
                ),
                status_code=HTTP_200_OK,
                headers=CLEAR_SITE_DATA_HEADER,
            )

        except UserNotFoundError as e:
            raise NotFoundException(detail="User not found") from e

    @get("/me/stats")
    async def get_stats(
        self,
        current_user_id: UUID,
        user_service: UserService,
    ) -> Response[UserStatsResponse]:
        """Get current user's statistics."""
        try:
            stats = await user_service.get_stats(current_user_id)
            return Response(content=stats, status_code=HTTP_200_OK)

        except UserNotFoundError as e:
            raise NotFoundException(detail="User not found") from e

    @post("/me/logout-all", status_code=HTTP_200_OK, opt={"legal_exempt": True})
    async def logout_all(
        self,
        current_user_id: UUID,
        auth_service: AuthService,
    ) -> Response[MessageResponse]:
        """Logout from all devices.

        Invalidates all refresh tokens for the current user, including the
        calling device's own — so the response also sends
        `Clear-Site-Data: "cache", "storage"` to purge this origin's HTTP
        cache on the device that made the call. Other devices whose
        sessions are ended by this call never receive this response at
        all — they discover the revocation via a 401 on their next request.
        """
        count = await auth_service.logout_all(current_user_id)
        return Response(
            content=MessageResponse(message=f"Logged out from {count} session(s)"),
            status_code=HTTP_200_OK,
            headers=CLEAR_SITE_DATA_HEADER,
        )
