"""Feature gate for ``/v1/studio``.

The studio is invisible, not forbidden, when it is off: the guard answers 404 (never 403)
and runs **before** ``auth_guard`` so even an unauthenticated caller sees 404.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from litestar.exceptions import NotFoundException

from src.core.config import get_settings

if TYPE_CHECKING:
    from litestar.connection import ASGIConnection
    from litestar.handlers import BaseRouteHandler

    from src.core.product import ProductConfig

__all__ = [
    "STUDIO_FEATURE",
    "audio_analysis_guard",
    "studio_chat_guard",
    "studio_feature_guard",
    "studio_runs_guard",
    "suno_generation_guard",
    "suno_link_guard",
]

STUDIO_FEATURE: Final = "studio"


async def studio_feature_guard(
    connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Raise 404 unless ``STUDIO_ENABLED`` is on and the product has the ``studio`` feature.

    Args:
        connection: ASGI connection (``product_config`` is set by ``ProductMiddleware``).
        _handler: Route handler (unused).

    Raises:
        NotFoundException: The studio is disabled globally or for this product.
        RuntimeError: ``ProductMiddleware`` did not run (a wiring bug, not a client error).
    """
    if not get_settings().studio_enabled:
        raise NotFoundException()
    product_config: ProductConfig | None = connection.state.get("product_config")
    if product_config is None:
        raise RuntimeError("Product scope missing — ProductMiddleware not applied")
    if not product_config.has_feature(STUDIO_FEATURE):
        raise NotFoundException()


async def audio_analysis_guard(
    _connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Raise 404 unless ``AUDIO_ANALYSIS_ENABLED`` is on (the switch of the "Analyze beats" jobs).

    Runs after :func:`studio_feature_guard` and before ``auth_guard``, so a disabled analysis is
    as invisible as a disabled studio. Reading the analyses of an audio version and choosing
    between them need only the studio, so they do not carry this guard.

    Args:
        _connection: ASGI connection (unused).
        _handler: Route handler (unused).

    Raises:
        NotFoundException: Audio analysis is disabled.
    """
    if not get_settings().audio_analysis_active:
        raise NotFoundException()


async def studio_runs_guard(
    _connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Raise 404 unless ``STUDIO_RUNS_ENABLED`` is on (the separate kill switch for LLM spend).

    Runs after :func:`studio_feature_guard` and before ``auth_guard``, so a disabled run feature
    is as invisible as a disabled studio.

    Args:
        _connection: ASGI connection (unused).
        _handler: Route handler (unused).

    Raises:
        NotFoundException: Planner runs are disabled.
    """
    if not get_settings().studio_runs_enabled:
        raise NotFoundException()


async def suno_link_guard(
    _connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Raise 404 unless the Suno link is served (``SUNO_LINK_ENABLED`` and ``STUDIO_ENABLED``).

    Runs after :func:`studio_feature_guard` (which also checks the product) and before
    ``auth_guard``, so a disabled link is as invisible as a disabled studio.

    Args:
        _connection: ASGI connection (unused).
        _handler: Route handler (unused).

    Raises:
        NotFoundException: The Suno link is disabled.
    """
    if not get_settings().suno_link_active:
        raise NotFoundException()


async def suno_generation_guard(
    _connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Raise 404 unless Suno generation is served (``SUNO_GENERATION_ENABLED`` on top of the Suno
    link and the studio).

    Runs after :func:`studio_feature_guard` and before ``auth_guard`` (or
    ``content_auth_guard``), so a disabled generation is as invisible as a disabled studio.

    Args:
        _connection: ASGI connection (unused).
        _handler: Route handler (unused).

    Raises:
        NotFoundException: Suno generation is disabled.
    """
    if not get_settings().suno_generation_active:
        raise NotFoundException()


async def studio_chat_guard(
    _connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Raise 404 unless ``STUDIO_CHAT_ENABLED`` is on (the separate switch of the artist chat).

    Runs after :func:`studio_feature_guard` and before ``auth_guard``, so a disabled chat is as
    invisible as a disabled studio.

    Args:
        _connection: ASGI connection (unused).
        _handler: Route handler (unused).

    Raises:
        NotFoundException: The artist chat is disabled.
    """
    if not get_settings().studio_chat_enabled:
        raise NotFoundException()
