"""Connecting a user's own Suno account: the authorization-code flow with PKCE (SL-2).

A *link* for a signed-in user, not a sign-in. It has two halves, because Suno's redirect back to
Apex is a top-level navigation that carries no ``Authorization`` header:

1. ``start`` runs behind the user's bearer token. It stores the flow - **who** is connecting, the
   PKCE verifier and the hash of a browser binding - under a random single-use ``state``, and
   returns Suno's authorization URL. The route sets the binding cookie; the frontend navigates.
2. ``complete`` runs at the callback, with no authentication. The ``state`` is consumed
   (``GETDEL``), and the binding cookie must be the one ``start`` set: a flow can only be finished
   in the browser that began it, so nobody can attach someone else's Suno account to a user.

``complete`` **never raises**: every outcome is a redirect to the frontend, with ``#suno=connected``
or ``#suno_error=<code>`` in the fragment, which no server ever receives. Suno's own error text is
never echoed. Logs carry ids and our codes only: never the state, the code, the binding, the
verifier or a token.

Once Suno has issued tokens, either they become the user's link or Apex asks Suno to revoke them
(best effort): a grant Apex does not keep must not stay live in the user's Suno account.

**Spending is a separate consent** (S2b, SG-8): only a flow started with ``generate`` asks for
``credits:spend`` on top of the import scopes. If the user grants the rest but not that, the link
**is stored** - its import scopes are valid - and the redirect says ``suno_generate=denied``.
It is deliberately not refused and revoked: revoking a new grant while an older link exists is
the case the Suno revocation check has not cleared.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol
from urllib.parse import quote, urlencode

import structlog

from src.api.security.oauth_tx_cookie import binding_hash
from src.api.services.external_accounts import DetachedGrant, LinkRefused, granted_scopes
from src.api.services.oauth.models import SunoLinkFlow
from src.api.services.oauth.pkce import (
    generate_opaque_token,
    generate_verifier,
    s256_challenge,
    validate_return_to,
)
from src.core.enums import ExternalProvider, SunoLinkErrorCode
from src.core.suno_scopes import SUNO_LINK_REQUIRED_SCOPES, SUNO_SPEND_SCOPE
from src.integrations.suno.errors import SunoError

if TYPE_CHECKING:
    from collections.abc import Mapping
    from uuid import UUID

    from src.api.services.external_accounts import ExternalAccountService
    from src.api.services.oauth.flow_store import SunoLinkFlowStore
    from src.core.config import Settings
    from src.core.external_providers import TokenSet
    from src.core.product import ProductConfig

__all__ = [
    "SUNO_LINK_COOKIE_PATH",
    "SUNO_LINK_RETURN_PATH",
    "LinkRedirect",
    "SunoAuthorizationClient",
    "SunoLinkService",
]

logger = structlog.get_logger(__name__)

# RFC 6749 §4.1.2.1: authorize endpoint errors; only these values may reach logs.
_AUTHORIZE_ERRORS: Final = frozenset(
    {
        "invalid_request",
        "unauthorized_client",
        "access_denied",
        "unsupported_response_type",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
    }
)
_ERROR_CODES: Final[Mapping[str, SunoLinkErrorCode]] = {
    "access_denied": SunoLinkErrorCode.ACCESS_DENIED,
    "server_error": SunoLinkErrorCode.UNAVAILABLE,
    "temporarily_unavailable": SunoLinkErrorCode.UNAVAILABLE,
}

SUNO_LINK_RETURN_PATH: Final = "/app/studio/integrations"
"""Where the callback sends the browser when the flow named no ``return_to``."""
SUNO_LINK_COOKIE_PATH: Final = "/v1/integrations/suno"
"""The binding cookie's path: the authorize and callback routes."""


class SunoAuthorizationClient(Protocol):
    """The two steps of Suno's code flow (``SunoOAuthClient``)."""

    async def authorization_url(
        self, *, state: str, code_challenge: str, scopes: str | None = None
    ) -> str: ...

    async def exchange(self, code: str, verifier: str) -> TokenSet: ...


@dataclass(frozen=True, slots=True)
class LinkRedirect:
    """Where the callback sends the browser."""

    url: str
    connected: bool


class _Refused(Exception):
    def __init__(self, code: SunoLinkErrorCode, *, provider_error: str | None = None) -> None:
        super().__init__(code.value)
        self.code = code
        self.provider_error = provider_error


class SunoLinkService:
    """The connect flow. It holds no database session: the account service writes the link in its
    own transaction, and checks there that the user may have one."""

    def __init__(
        self,
        *,
        oauth: SunoAuthorizationClient,
        store: SunoLinkFlowStore,
        accounts: ExternalAccountService,
        settings: Settings,
    ) -> None:
        self._oauth = oauth
        self._store = store
        self._accounts = accounts
        self._settings = settings

    async def start(
        self,
        *,
        user_id: UUID,
        product: ProductConfig,
        return_to: str | None,
        binding: str,
        generate: bool = False,
    ) -> str:
        """Store a new flow and return Suno's authorization URL. ``generate`` also asks for the
        permission to spend credits (``SUNO_GENERATE_SCOPES``).

        Raises:
            ValueError: ``return_to`` is not a same-origin path.
            SunoUnavailable: Suno's discovery failed.
        """
        return_to = validate_return_to(return_to)
        state = generate_opaque_token()
        verifier = generate_verifier()
        url = await self._oauth.authorization_url(
            state=state,
            code_challenge=s256_challenge(verifier),
            scopes=self._generation_scopes() if generate else None,
        )
        await self._store.put_suno_link(
            state,
            SunoLinkFlow(
                user_id=user_id,
                product_id=product.slug,
                code_verifier=verifier,
                binding_hash=binding_hash(binding),
                return_to=return_to,
                generate=generate,
            ),
            self._settings.oauth_flow_ttl_seconds,
        )
        logger.info(
            "suno_link.started", user_id=str(user_id), product_id=product.slug, generate=generate
        )
        return url

    async def complete(
        self,
        *,
        product: ProductConfig,
        state: str | None,
        code: str | None,
        error: str | None,
        binding: str | None,
    ) -> LinkRedirect:
        """Finish a flow at the callback. Never raises."""
        return_to: str | None = None
        try:
            flow = await self._flow(product, state, binding)
            return_to = flow.return_to
            tokens = await self._connect(flow, product, code, error)
        except _Refused as refused:
            return self._failed(
                product, return_to, refused.code, provider_error=refused.provider_error
            )
        except SunoError:
            return self._failed(product, return_to, SunoLinkErrorCode.UNAVAILABLE)
        except Exception as exc:
            # By type only: a message could quote anything the flow handled.
            logger.error("suno_link.callback_failed", exc_type=type(exc).__name__)  # noqa: TRY400
            return self._failed(product, return_to, SunoLinkErrorCode.INTERNAL_ERROR)
        fragment = {"suno": "connected"}
        if flow.generate and SUNO_SPEND_SCOPE not in granted_scopes(tokens.scope):
            fragment["suno_generate"] = "denied"
            logger.info("suno_link.generate_denied", product_id=product.slug)
        return LinkRedirect(url=self._url(product, return_to, fragment), connected=True)

    # -- internals --------------------------------------------------------------------------

    async def _flow(
        self, product: ProductConfig, state: str | None, binding: str | None
    ) -> SunoLinkFlow:
        flow = await self._store.take_suno_link(state) if state else None
        if flow is None:
            raise _Refused(SunoLinkErrorCode.INVALID_STATE)
        if binding is None or not hmac.compare_digest(
            binding_hash(binding).encode(), flow.binding_hash.encode()
        ):
            raise _Refused(SunoLinkErrorCode.BINDING_MISMATCH)
        if flow.product_id != product.slug:
            raise _Refused(SunoLinkErrorCode.INVALID_STATE)
        return flow

    def _generation_scopes(self) -> str:
        """The import scopes plus the generation ones, each once, in that order."""
        wanted = f"{self._settings.suno_scopes} {self._settings.suno_generate_scopes}"
        return " ".join(dict.fromkeys(wanted.split()))

    async def _connect(
        self, flow: SunoLinkFlow, product: ProductConfig, code: str | None, error: str | None
    ) -> TokenSet:
        """Exchange the code and store the grant; the tokens that became the link."""
        if error is not None:
            provider_error = error if error in _AUTHORIZE_ERRORS else "other"
            raise _Refused(
                _ERROR_CODES.get(error, SunoLinkErrorCode.INTERNAL_ERROR),
                provider_error=provider_error,
            )
        if not code:
            raise _Refused(SunoLinkErrorCode.INVALID_STATE)
        tokens = await self._oauth.exchange(code, flow.code_verifier)
        try:
            await self._keep(flow, product, tokens)
        except Exception:
            # Every refusal and failure from here on, and any transaction has ended by now. Not
            # ``BaseException``: a cancellation can arrive after the link is committed, while
            # the grant it replaced is being revoked.
            await self._accounts.revoke(DetachedGrant(ExternalProvider.SUNO, tokens.refresh))
            raise
        return tokens

    async def _keep(self, flow: SunoLinkFlow, product: ProductConfig, tokens: TokenSet) -> None:
        """Store the grant as the user's link, or raise why it will not be stored."""
        if not granted_scopes(tokens.scope) >= SUNO_LINK_REQUIRED_SCOPES:
            raise _Refused(SunoLinkErrorCode.SCOPE_DENIED)
        try:
            await self._accounts.link(flow.user_id, product.slug, ExternalProvider.SUNO, tokens)
        except LinkRefused:
            raise _Refused(SunoLinkErrorCode.ACCOUNT_INACTIVE) from None

    def _failed(
        self,
        product: ProductConfig,
        return_to: str | None,
        code: SunoLinkErrorCode,
        *,
        provider_error: str | None = None,
    ) -> LinkRedirect:
        fields: dict[str, str] = {"product_id": product.slug, "code": code.value}
        if provider_error is not None:
            fields["provider_error"] = provider_error
        log = logger.warning if code is SunoLinkErrorCode.INTERNAL_ERROR else logger.info
        log("suno_link.callback_refused", **fields)
        return LinkRedirect(
            url=self._url(product, return_to, {"suno_error": code.value}), connected=False
        )

    def _url(self, product: ProductConfig, return_to: str | None, fragment: dict[str, str]) -> str:
        base = self._settings.app_url_for(product.slug).rstrip("/")
        path = return_to or SUNO_LINK_RETURN_PATH
        return f"{base}{path}#{urlencode(fragment, quote_via=quote, safe='')}"
