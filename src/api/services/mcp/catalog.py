"""The read side of the studio for MCP tools (D8). Every query is scoped in SQL."""

from __future__ import annotations

from typing import TYPE_CHECKING

from litestar.exceptions import NotAuthorizedException
from sqlalchemy import func, select

from src.api.schemas.mcp import AccountSummary
from src.db.models.studio import StudioArtist, StudioProjectProfile, StudioTrack
from src.db.models.user import User

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.selectable import ScalarSelect

    from src.api.mcp.principal import McpPrincipal


class StudioCatalogService:
    """What MCP tools may read about the signed-in user's studio."""

    def __init__(self, session: AsyncSession) -> None:
        """Bind to a session that lives for one tool call.

        Args:
            session: Database session.
        """
        self._session = session

    async def account_summary(self, principal: McpPrincipal) -> AccountSummary:
        """The account's name and how much the studio holds.

        Raises:
            NotAuthorizedException: The user is gone or deactivated.
        """

        def owned(
            model: type[StudioArtist | StudioProjectProfile | StudioTrack],
        ) -> ScalarSelect[int]:
            return (
                select(func.count())
                .select_from(model)
                .where(
                    model.user_id == principal.user_id,
                    model.product_id == principal.product_id,
                )
                .scalar_subquery()
            )

        row = (
            await self._session.execute(
                select(
                    User.display_name,
                    owned(StudioArtist),
                    owned(StudioProjectProfile),
                    owned(StudioTrack),
                ).where(
                    User.id == principal.user_id,
                    User.product_id == principal.product_id,
                    User.is_active,
                )
            )
        ).one_or_none()
        if row is None:
            raise NotAuthorizedException(detail="The account is not available")
        display_name, artists, projects, tracks = row
        return AccountSummary(
            display_name=display_name,
            product_id=principal.product_id,
            artists=artists,
            projects=projects,
            tracks=tracks,
        )
