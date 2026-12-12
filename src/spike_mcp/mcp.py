"""The one authenticated MCP tool used by the staging experiment."""

from typing import Any, cast
from uuid import UUID

import msgspec
from litestar import Request, get
from litestar.connection import ASGIConnection
from litestar.exceptions import NotAuthorizedException
from litestar.handlers import BaseRouteHandler
from litestar_mcp.mcp.executor import require_internal_dispatch
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.redis import get_operational_redis_client
from src.db.models.studio import StudioArtist, StudioProjectProfile, StudioTrack
from src.db.models.user import User
from src.spike_mcp.oauth import key, load, reject


class Account(msgspec.Struct):
    display_name: str | None
    product_id: str
    artists: int
    projects: int
    tracks: int


async def spike_bearer_guard(
    connection: ASGIConnection[Any, Any, Any, Any], _: BaseRouteHandler
) -> None:
    authorization = connection.headers.get("authorization", "")
    scheme, separator, value = authorization.partition(" ")
    logged_scheme = scheme if separator and scheme.lower() in {"bearer", "basic"} else ""
    if scheme.lower() != "bearer" or not value:
        reject("no_bearer", path=connection.scope["path"], scheme=logged_scheme)
        raise NotAuthorizedException()
    data = await load("access", value)
    if not data:
        reject("token_unknown", path=connection.scope["path"], scheme=logged_scheme)
        raise NotAuthorizedException()
    if await get_operational_redis_client().get(key("revoked", data["family"])):
        reject("family_revoked", path=connection.scope["path"], scheme=logged_scheme)
        raise NotAuthorizedException()
    connection.scope.setdefault("state", {}).update(
        {
            "user_id": data["user_id"],
            "product_id": "synthara",
            "scopes": [data["scope"]],
        }
    )
    cast("dict[str, Any]", connection.scope)["litestar_mcp.owner_id"] = data["user_id"]


@get(
    "/_mcp/spike/account",
    mcp_tool="get_account",
    mcp_read_only=True,
    guards=[require_internal_dispatch],
    include_in_schema=False,
)
async def get_account(request: Request[Any, Any, Any], session: AsyncSession) -> Account:
    """Get the signed-in Synthara account and its studio item counts."""
    user_id = UUID(request.scope["state"]["user_id"])
    product_id = request.scope["state"]["product_id"]
    user = (
        await session.execute(
            select(User).where(
                User.id == user_id, User.product_id == product_id, User.is_active.is_(True)
            )
        )
    ).scalar_one()
    counts = []
    for model in (StudioArtist, StudioProjectProfile, StudioTrack):
        count = await session.scalar(
            select(func.count())
            .select_from(model)
            .where(model.product_id == product_id, model.user_id == user_id)
        )
        counts.append(count or 0)
    return Account(user.display_name, product_id, *counts)
