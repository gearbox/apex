"""The API's CORS policy: one builder, shared by ``create_app`` and the tests."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from litestar.config.cors import CORSConfig

if TYPE_CHECKING:
    from collections.abc import Iterable

    from src.core.product import ProductConfig

CORS_ALLOWED_HEADERS: Final = (
    "Authorization",
    "Content-Type",
    "X-Product-Id",
    "Idempotency-Key",
    "X-Request-Id",
)

# Response headers browser JavaScript may read on a cross-origin response. Outside the
# CORS-safelisted set (Cache-Control, Content-Language, Content-Length, Content-Type, Expires,
# Last-Modified, Pragma) a header is invisible to ``fetch`` unless it is listed here.
CORS_EXPOSED_HEADERS: Final = (
    "Retry-After",
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset",
)


def build_cors_config(products: Iterable[ProductConfig], *, debug: bool) -> CORSConfig:
    """Origins come from the served products, never hard-coded brand strings. A wildcard
    origin is invalid with credentials, so matching is done by regex."""
    domains = sorted({d for pc in products for d in pc.domains})
    escaped = "|".join(re.escape(d) for d in domains)
    if debug:
        origin_regex = rf"^(https://([a-z0-9-]+\.)?({escaped})|http://localhost(:\d+)?)$"
    else:
        origin_regex = rf"^https://([a-z0-9-]+\.)?({escaped})$"
    return CORSConfig(
        allow_origins=[],  # must be empty: origin matching is done by allow_origin_regex
        allow_origin_regex=origin_regex,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=list(CORS_ALLOWED_HEADERS),
        expose_headers=list(CORS_EXPOSED_HEADERS),
    )
