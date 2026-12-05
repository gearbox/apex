"""Wiring of the Suno link: the process-wide Suno stack and its request-scoped providers.

Kept apart from ``common.py`` so that only this module (and the import orchestrator) ever names the
Suno adapter. The stack exists only when ``Settings.suno_link_active``; every route that needs it
sits behind ``suno_link_guard``. :func:`get_external_account_closure` is the exception: closing an
account deletes its links whether or not any provider is switched on.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - Litestar resolves it at runtime

from src.api.services.external_accounts import (
    ExternalAccountClosure,
    ExternalAccountService,
    TokenCipher,
)
from src.api.services.oauth.flow_store import RedisOAuthFlowStore
from src.api.services.suno_account import SunoAccountService
from src.api.services.suno_library import SunoLibraryService
from src.api.services.suno_link import SunoLinkService
from src.core.config import Settings  # noqa: TC001 - Litestar resolves it at runtime
from src.core.enums import ExternalProvider
from src.core.host_suffixes import parse_host_suffixes
from src.core.redis import get_redis_client
from src.core.suno_scopes import SUNO_LINK_REQUIRED_SCOPES
from src.integrations.suno.download import SunoDownloadFetcher
from src.integrations.suno.http_client import HttpSunoClient
from src.integrations.suno.oauth import SunoOAuthClient
from src.integrations.suno.stream import SunoStreamFetcher
from src.integrations.suno.transport import build_suno_http_client

if TYPE_CHECKING:
    import httpx
    from sqlalchemy.ext.asyncio import async_sessionmaker

__all__ = [
    "SunoStack",
    "build_suno_stack",
    "close_suno_stack",
    "get_external_account_closure",
    "get_external_account_service",
    "get_suno_account_service",
    "get_suno_library_service",
    "get_suno_link_service",
    "get_suno_stack",
    "init_suno_stack",
]

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class SunoStack:
    """Everything the Suno link shares across requests."""

    api_http: httpx.AsyncClient
    """One client for the REST API and the OAuth server; the bearer is set per request."""
    stream_http: httpx.AsyncClient
    """A pool of its own for the audio streams: listeners hold a connection for as long as they
    play, and must never exhaust the one the API calls use."""
    download_http: httpx.AsyncClient
    """A separate client with no credentials, for download URLs (and a stream's redirect)."""
    client: HttpSunoClient
    oauth: SunoOAuthClient
    fetcher: SunoDownloadFetcher
    accounts: ExternalAccountService

    async def aclose(self) -> None:
        await self.api_http.aclose()
        await self.stream_http.aclose()
        await self.download_http.aclose()


def build_suno_stack(settings: Settings, sessions: async_sessionmaker[AsyncSession]) -> SunoStack:
    """Build the stack from validated settings. Makes no network call."""
    api_http = build_suno_http_client(timeout_s=settings.suno_http_timeout_seconds)
    stream_http = build_suno_http_client(timeout_s=settings.suno_http_timeout_seconds)
    download_http = build_suno_http_client(timeout_s=settings.suno_http_timeout_seconds)
    stream_suffixes = parse_host_suffixes(settings.suno_stream_host_suffixes)
    oauth = SunoOAuthClient(
        api_http,
        client_id=settings.suno_client_id,
        client_secret=settings.suno_client_secret.get_secret_value(),
        redirect_uri=settings.suno_redirect_uri,
        metadata_url=settings.suno_auth_server_metadata_url,
        resource=settings.suno_resource,
        scopes=settings.suno_scopes,
    )
    cipher = TokenCipher(settings.external_token_key_ring(), settings.external_token_active_key)
    return SunoStack(
        api_http=api_http,
        stream_http=stream_http,
        download_http=download_http,
        client=HttpSunoClient(
            api_http,
            base_url=settings.suno_api_base_url,
            stream_http=stream_http,
            stream_redirects=(
                SunoStreamFetcher(download_http, host_suffixes=stream_suffixes)
                if stream_suffixes
                else None
            ),
        ),
        oauth=oauth,
        fetcher=SunoDownloadFetcher(
            download_http,
            host_suffixes=parse_host_suffixes(settings.suno_download_host_suffixes),
        ),
        accounts=ExternalAccountService(
            sessions,
            cipher,
            {ExternalProvider.SUNO: oauth},
            required_scopes={ExternalProvider.SUNO: SUNO_LINK_REQUIRED_SCOPES},
        ),
    )


@dataclass
class _Container:
    stack: SunoStack | None = None
    """``None`` unless the Suno link is served."""


_container = _Container()


def init_suno_stack(settings: Settings, sessions: async_sessionmaker[AsyncSession]) -> None:
    """Called once from ``init_services`` when ``settings.suno_link_active``."""
    _container.stack = build_suno_stack(settings, sessions)
    logger.info("suno_link.initialized")


async def close_suno_stack() -> None:
    """Called from ``shutdown_services``; safe when nothing was built."""
    stack, _container.stack = _container.stack, None
    if stack is not None:
        await stack.aclose()
        logger.info("suno_link.closed")


def get_suno_stack() -> SunoStack:
    """The stack (only reachable behind ``suno_link_guard``, so it exists then)."""
    if _container.stack is None:
        raise RuntimeError("the Suno link is not enabled")
    return _container.stack


def get_external_account_service() -> ExternalAccountService:
    return get_suno_stack().accounts


def get_external_account_closure(session: AsyncSession) -> ExternalAccountClosure:
    """Request-scoped. Works with the link switched off: the rows are deleted all the same."""
    stack = _container.stack
    return ExternalAccountClosure(session, None if stack is None else stack.accounts)


def get_suno_library_service() -> SunoLibraryService:
    stack = get_suno_stack()
    return SunoLibraryService(accounts=stack.accounts, suno=stack.client)


def get_suno_account_service() -> SunoAccountService:
    stack = get_suno_stack()
    return SunoAccountService(accounts=stack.accounts, suno=stack.client)


def get_suno_link_service(settings: Settings) -> SunoLinkService:
    stack = get_suno_stack()
    return SunoLinkService(
        oauth=stack.oauth,
        store=RedisOAuthFlowStore(get_redis_client),
        accounts=stack.accounts,
        settings=settings,
    )
