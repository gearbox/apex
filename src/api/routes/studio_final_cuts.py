"""Studio final cut - the picked takes and the song assembled into one music video (S4c).

Endpoints:
  GET    /v1/studio/storyboards/{id}/final-cut/quote  - can it be cut, and what it costs
  POST   /v1/studio/storyboards/{id}/final-cuts       - queue a cut: 202 (the worker assembles it)
  GET    /v1/studio/audio/{id}/final-cuts             - the audio version's cuts, newest first
  GET    /v1/studio/final-cuts/{id}                   - one cut
  DELETE /v1/studio/final-cuts/{id}                   - delete a cut; its video stays in the library

Guarded by the studio feature, then by authentication. Nothing here encodes: a request only queues.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from litestar import Controller, Response, delete, get, post
from litestar.di import Provide
from litestar.openapi.datastructures import ResponseSpec
from litestar.params import Parameter
from litestar.status_codes import HTTP_200_OK, HTTP_202_ACCEPTED, HTTP_204_NO_CONTENT
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.auth import get_current_user_id
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.studio_final_cuts import (
    FinalCutCreate,
    FinalCutOut,
    FinalCutQuoteOut,
    FinalCutsOut,
)
from src.api.security import auth_guard
from src.api.security.studio import studio_feature_guard
from src.api.services.studio_final_cuts.request import StudioFinalCutService
from src.core.enums import VideoResolution

if TYPE_CHECKING:
    from collections.abc import Sequence


def _error(description: str) -> ResponseSpec:
    return ResponseSpec(data_container=ErrorEnvelope, description=description)


_STORYBOARD_MISSING = _error("storyboard_not_found.")
_CUT_MISSING = _error("final_cut_not_found.")


class StudioFinalCutController(Controller):
    """Final cuts of a storyboard's picked takes."""

    path = "/v1/studio"
    tags: Sequence[str] | None = ("Studio",)
    guards = [studio_feature_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @get(
        "/storyboards/{storyboard_id:uuid}/final-cut/quote",
        responses={404: _STORYBOARD_MISSING},
    )
    async def quote_final_cut(
        self,
        current_user_id: UUID,
        product_id: str,
        storyboard_id: UUID,
        studio_final_cut_service: StudioFinalCutService,
        resolution: Annotated[
            VideoResolution | None,
            Parameter(description="Default: the lowest resolution among the picked takes."),
        ] = None,
    ) -> FinalCutQuoteOut:
        """Whether the storyboard can be cut, how large the file may get and what it costs.

        Every problem is listed: ``storyboard_incomplete``, ``shots_not_ready`` (with the shots
        and why) and ``too_large``. A confirmation, not a reservation.
        """
        return await studio_final_cut_service.quote(
            storyboard_id,
            resolution=resolution,
            user_id=current_user_id,
            product_id=product_id,
        )

    @post(
        "/storyboards/{storyboard_id:uuid}/final-cuts",
        status_code=HTTP_202_ACCEPTED,
        responses={
            200: ResponseSpec(
                data_container=FinalCutOut,
                description=(
                    "Nothing new: the key replays an earlier request, or a cut of the same plan "
                    "is already queued, running or finished. Nothing is charged."
                ),
            ),
            400: _error("idempotency_key_required (missing or invalid) or invalid_character."),
            402: _error("Insufficient token balance."),
            404: _error("storyboard_not_found or audio_version_not_found."),
            409: _error(
                "storyboard_incomplete, final_cut_not_ready (detail.shots), quote_changed "
                "(detail.total_tokens), final_cut_limit (detail.limit) or idempotency_conflict."
            ),
            422: _error("final_cut_too_large (detail.estimated_max_bytes, detail.max_bytes)."),
            429: _error("final_cut_queue_full: wait for a video being assembled to finish."),
        },
    )
    async def create_final_cut(
        self,
        current_user_id: UUID,
        product_id: str,
        storyboard_id: UUID,
        data: FinalCutCreate,
        session: AsyncSession,
        studio_final_cut_service: StudioFinalCutService,
        idempotency_key_header: Annotated[
            str | None,
            Parameter(
                header="Idempotency-Key",
                description=(
                    "Required (1-128 characters). The same key with the same body returns the "
                    "same cut (200); the same key with a different body is 409."
                ),
            ),
        ] = None,
    ) -> Response[FinalCutOut]:
        """Queue a music video of the storyboard's picked takes and its song.

        The price is reserved now and returned if the assembly fails. ``202`` means queued: follow
        it through ``studio.final_cut.updated`` events or ``GET /final-cuts/{id}``.
        """
        write = await studio_final_cut_service.request(
            storyboard_id,
            data,
            idempotency_key=idempotency_key_header,
            user_id=current_user_id,
            product_id=product_id,
        )
        # Durable first: an event tells the client to fetch a row that must already exist.
        await session.commit()
        await studio_final_cut_service.publish(write)
        return Response(
            content=write.out,
            status_code=HTTP_202_ACCEPTED if write.created else HTTP_200_OK,
        )

    @get(
        "/audio/{audio_id:uuid}/final-cuts",
        responses={404: _error("audio_version_not_found.")},
    )
    async def list_final_cuts(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        studio_final_cut_service: StudioFinalCutService,
    ) -> FinalCutsOut:
        """The audio version's cuts, newest first."""
        return await studio_final_cut_service.list_for_audio(audio_id, current_user_id, product_id)

    @get("/final-cuts/{cut_id:uuid}", responses={404: _CUT_MISSING})
    async def get_final_cut(
        self,
        current_user_id: UUID,
        product_id: str,
        cut_id: UUID,
        studio_final_cut_service: StudioFinalCutService,
    ) -> FinalCutOut:
        """One cut, with its video once it is ``completed``."""
        return await studio_final_cut_service.get(cut_id, current_user_id, product_id)

    @delete(
        "/final-cuts/{cut_id:uuid}",
        status_code=HTTP_204_NO_CONTENT,
        responses={
            404: _CUT_MISSING,
            409: _error("final_cut_in_progress: a queued or running cut cannot be deleted."),
        },
    )
    async def delete_final_cut(
        self,
        current_user_id: UUID,
        product_id: str,
        cut_id: UUID,
        studio_final_cut_service: StudioFinalCutService,
    ) -> None:
        """Delete a finished or failed cut. Its video stays in the library, no longer pinned."""
        await studio_final_cut_service.delete(cut_id, current_user_id, product_id)


__all__ = ["StudioFinalCutController"]
