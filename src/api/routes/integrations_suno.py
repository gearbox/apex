"""Suno link - a user's own suno.com account (``/v1/integrations/suno``).

Endpoints:
  POST   /v1/integrations/suno/authorize   — start connecting: returns Suno's authorization URL
  GET    /v1/integrations/suno/callback    — Suno's redirect back; always a 302 to the app
  GET    /v1/integrations/suno             — the caller's connection
  DELETE /v1/integrations/suno             — disconnect (204): delete the link, revoke at Suno

Everything answers 404 unless ``SUNO_LINK_ENABLED`` and ``STUDIO_ENABLED`` are on and the product
has the ``studio`` feature. Connecting starts with an authenticated ``POST`` rather than a
redirect, because a browser navigation to the API carries no bearer token; the frontend then
navigates to the returned URL. The callback is bound to that browser by the ``apex_oauth_tx``
cookie, so the ``POST`` must be sent with ``credentials: 'include'`` to the host of
``SUNO_REDIRECT_URI``. Mutations are legal-enforced like every other mutating route.

Errors are :class:`~src.core.external_providers.ExternalProviderError` subclasses rendered by one
app-level handler. Canonical contract: docs/contracts/studio-contract.md §17.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Final
from uuid import UUID

from litestar import Controller, Response, delete, get, post
from litestar.di import Provide
from litestar.openapi.datastructures import ResponseSpec
from litestar.params import Body, Parameter
from litestar.response import Redirect
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_204_NO_CONTENT,
    HTTP_302_FOUND,
    HTTP_400_BAD_REQUEST,
)

from src.api.dependencies.auth import get_current_user_id
from src.api.responses import error_response
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.integrations import (
    SunoAuthorizeOut,
    SunoAuthorizeRequest,
    SunoConnectionOut,
)
from src.api.security import auth_guard
from src.api.security.oauth_tx_cookie import (
    OAUTH_TX_COOKIE,
    clear_oauth_tx_cookie,
    mint_oauth_tx_cookie,
)
from src.api.security.studio import studio_feature_guard, suno_link_guard
from src.api.services.external_accounts import ExternalAccountService
from src.api.services.oauth.pkce import generate_opaque_token
from src.api.services.suno_link import SUNO_LINK_COOKIE_PATH, SunoLinkService
from src.core.config import Settings
from src.core.enums import ExternalProvider
from src.core.product import ProductConfig

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["SunoIntegrationController"]

_NO_STORE: Final = {"Cache-Control": "no-store"}
# The redirect carries the flow's outcome in its fragment.
_REDIRECT_HEADERS: Final = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

_ERRORS = {
    400: ResponseSpec(data_container=ErrorEnvelope, description="invalid_return_to."),
    503: ResponseSpec(data_container=ErrorEnvelope, description="suno_unavailable."),
}

TxBinding = Annotated[str | None, Parameter(cookie=OAUTH_TX_COOKIE, required=False)]


class SunoIntegrationController(Controller):
    """Connect, inspect and disconnect the caller's Suno account."""

    path = "/v1/integrations/suno"
    tags: Sequence[str] | None = ("Integrations",)
    # Both run before any handler guard: a disabled link answers 404 even when unauthenticated.
    guards = [studio_feature_guard, suno_link_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @post("/authorize", guards=[auth_guard], status_code=HTTP_200_OK, responses=_ERRORS)
    async def authorize(
        self,
        current_user_id: UUID,
        product_config: ProductConfig,
        data: Annotated[SunoAuthorizeRequest, Body()],
        suno_link_service: SunoLinkService,
        settings: Settings,
    ) -> Response[Any]:
        """Start connecting: store the flow, set the binding cookie, return Suno's URL."""
        binding = generate_opaque_token()
        try:
            url = await suno_link_service.start(
                user_id=current_user_id,
                product=product_config,
                return_to=data.return_to,
                binding=binding,
            )
        except ValueError:
            return error_response(
                "invalid_return_to", "return_to must be a same-origin path", HTTP_400_BAD_REQUEST
            )
        return Response(
            content=SunoAuthorizeOut(authorization_url=url),
            status_code=HTTP_200_OK,
            headers=_NO_STORE,
            cookies=[
                mint_oauth_tx_cookie(
                    binding,
                    max_age=settings.oauth_flow_ttl_seconds,
                    secure=settings.content_cookie_secure,
                    path=SUNO_LINK_COOKIE_PATH,
                )
            ],
        )

    @get("/callback", status_code=HTTP_302_FOUND)
    async def callback(
        self,
        product_config: ProductConfig,
        suno_link_service: SunoLinkService,
        settings: Settings,
        binding: TxBinding = None,
        code: str | None = None,
        oauth_state: Annotated[str | None, Parameter(query="state", required=False)] = None,
        error: str | None = None,
    ) -> Redirect:
        """Suno's redirect target. Always 302s to the app with ``#suno=connected`` or
        ``#suno_error=<code>``."""
        outcome = await suno_link_service.complete(
            product=product_config, state=oauth_state, code=code, error=error, binding=binding
        )
        # A failed callback leaves the cookie to lapse: it may belong to another tab's flow.
        cookies = (
            [
                clear_oauth_tx_cookie(
                    secure=settings.content_cookie_secure, path=SUNO_LINK_COOKIE_PATH
                )
            ]
            if outcome.connected
            else []
        )
        return Redirect(
            path=outcome.url,
            status_code=HTTP_302_FOUND,
            headers=_REDIRECT_HEADERS,
            cookies=cookies,
        )

    @get("/", guards=[auth_guard])
    async def get_connection(
        self,
        current_user_id: UUID,
        product_id: str,
        external_account_service: ExternalAccountService,
    ) -> Response[SunoConnectionOut]:
        """The caller's connection; ``connected: false`` and nulls when there is none."""
        link = await external_account_service.status(
            current_user_id, product_id, ExternalProvider.SUNO
        )
        out = SunoConnectionOut(
            connected=link is not None,
            status=None if link is None else link.status,
            scopes=None if link is None else link.scopes,
            connected_at=None if link is None else link.connected_at,
        )
        return Response(content=out, status_code=HTTP_200_OK, headers=_NO_STORE)

    @delete("/", guards=[auth_guard], status_code=HTTP_204_NO_CONTENT)
    async def disconnect(
        self,
        current_user_id: UUID,
        product_id: str,
        external_account_service: ExternalAccountService,
    ) -> None:
        """Delete the link and revoke its grant at Suno (best effort). Idempotent."""
        await external_account_service.unlink(current_user_id, product_id, ExternalProvider.SUNO)
