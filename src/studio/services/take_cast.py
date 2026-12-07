"""What a take needs to know of the cast a shot names (S4b): names, appearance, references, looks.

Read by the request side (to quote and to queue a take) and by the shot-prompt run (to show the
model the same images the take will name). Every row is the owner's own, scoped by user and
product; a member that no longer exists is simply absent from the result and the caller decides what
that means (a render refuses, the rewrite leaves the member out).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.db.repositories.studio_cast import (
    StudioCastLookRepository,
    StudioCastMemberRepository,
    StudioCastReferenceRepository,
)
from src.studio.takes import CastRenderInfo

if TYPE_CHECKING:
    from collections.abc import Collection
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["load_cast_render_info"]


async def load_cast_render_info(
    session: AsyncSession, member_ids: Collection[UUID], *, user_id: UUID, product_id: str
) -> dict[UUID, CastRenderInfo]:
    """The render facts of the members that exist: their text, their references in stored order,
    and for every look - an emptied one included - the references it names in stored order."""
    if not member_ids:
        return {}
    members = {
        member.id: member
        for member in await StudioCastMemberRepository(session).get_many(
            member_ids, user_id=user_id, product_id=product_id
        )
    }
    references = await StudioCastReferenceRepository(session).list_for_members(
        members.keys(), user_id=user_id, product_id=product_id
    )
    looks_repo = StudioCastLookRepository(session)
    looks = await looks_repo.list_for_members(
        members.keys(), user_id=user_id, product_id=product_id
    )
    links = await looks_repo.links_for_looks([look.id for look in looks])
    references_of: dict[UUID, list[UUID]] = {}
    for reference in references:
        references_of.setdefault(reference.cast_member_id, []).append(reference.id)
    looks_of: dict[UUID, dict[UUID, tuple[UUID, ...]]] = {}
    for look in looks:
        looks_of.setdefault(look.cast_member_id, {})[look.id] = tuple(links.get(look.id, ()))
    return {
        member_id: CastRenderInfo(
            name=member.name,
            appearance=member.appearance,
            reference_ids=tuple(references_of.get(member_id, ())),
            look_reference_ids=looks_of.get(member_id, {}),
            reference_assets={
                reference.id: (reference.source, reference.asset_id)
                for reference in references
                if reference.cast_member_id == member_id
            },
        )
        for member_id, member in members.items()
    }
