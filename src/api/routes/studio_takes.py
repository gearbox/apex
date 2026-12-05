"""Studio shot takes - render a storyboard's shots as video takes and pick one per shot (S4b).

Endpoints:
  GET    /v1/studio/storyboards/{id}/takes/quote   - what rendering would cost (read-only)
  POST   /v1/studio/storyboards/{id}/takes         - queue takes: 202 (the worker sends them)
  GET    /v1/studio/storyboards/{id}/shots         - every shot with its takes and its pick
  GET    /v1/studio/takes/{id}                     - one take, with its prompt
  PATCH  /v1/studio/takes/{id}                     - show it in the library Gallery, or hide it
  DELETE /v1/studio/takes/{id}                     - delete a take that is neither picked nor in flight
  PUT    /v1/studio/audio/{id}/shots/{shot}/pick   - pick a take for a shot (or none)

Guarded by the studio feature, then by authentication. Nothing here calls the video provider: a
render request only queues, and a worker sends the takes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID

from litestar import Controller, Response, delete, get, patch, post, put
from litestar.di import Provide
from litestar.openapi.datastructures import ResponseSpec
from litestar.params import Parameter
from litestar.status_codes import HTTP_200_OK, HTTP_202_ACCEPTED, HTTP_204_NO_CONTENT
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.auth import get_current_user_id
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.studio_takes import (
    PickOut,
    PickPut,
    ShotsOut,
    TakeCreate,
    TakeDetailOut,
    TakePatch,
    TakeQuoteOut,
    TakesOut,
)
from src.api.security import auth_guard
from src.api.security.studio import studio_feature_guard
from src.api.services.studio_takes.request import StudioTakeService
from src.core.enums import VideoResolution
from src.studio.errors import DocumentIssue, StudioDocumentInvalid

if TYPE_CHECKING:
    from collections.abc import Sequence

_ERRORS = {
    400: ResponseSpec(
        data_container=ErrorEnvelope,
        description="idempotency_key_required (missing or invalid) or invalid_character.",
    ),
    402: ResponseSpec(data_container=ErrorEnvelope, description="Insufficient token balance."),
    404: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            "Not found: storyboard_not_found, shot_not_found, take_not_found or "
            "audio_version_not_found."
        ),
    ),
    409: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            "quote_changed (detail.total_tokens), takes_queue_full, shot_take_limit, "
            "idempotency_conflict, take_not_ready, take_expired, take_is_picked, "
            "take_in_progress or asset_held."
        ),
    ),
    422: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            "document_invalid (the body, or a shot naming cast that was deleted: "
            "cast_member_not_found / cast_look_not_found at the shot's path) or "
            "shot_prompt_too_long."
        ),
    ),
}


def _shot_ids(raw: Sequence[str] | None) -> tuple[UUID, ...]:
    """``shot_ids`` as repeated keys, comma-separated, or both."""
    ids: list[UUID] = []
    issues: list[DocumentIssue] = []
    for index, chunk in enumerate(raw or ()):
        for part in chunk.split(","):
            if not part.strip():
                continue
            try:
                ids.append(UUID(part.strip()))
            except ValueError:
                issues.append(DocumentIssue(f"shot_ids[{index}]", "invalid_uuid"))
    if issues:
        raise StudioDocumentInvalid(tuple(issues))
    return tuple(ids)


class StudioTakeController(Controller):
    """Shots, takes and picks."""

    path = "/v1/studio"
    tags: Sequence[str] | None = ("Studio",)
    guards = [studio_feature_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @get("/storyboards/{storyboard_id:uuid}/takes/quote", responses=_ERRORS)
    async def quote_takes(
        self,
        current_user_id: UUID,
        product_id: str,
        storyboard_id: UUID,
        studio_take_service: StudioTakeService,
        # ``scope`` is a reserved Litestar handler argument: the wire name is aliased.
        take_scope: Annotated[Literal["missing", "shots"], Parameter(query="scope")] = "missing",
        shot_ids: Annotated[
            list[str] | None,
            Parameter(description="Required for scope=shots: repeated or comma-separated ids."),
        ] = None,
        resolution: VideoResolution = VideoResolution.RES_720P,
    ) -> TakeQuoteOut:
        """What rendering would cost: one line per take and the total to confirm.

        ``scope=missing`` prices every shot without a usable take that is completed or on its way.
        A confirmation, not a reservation: the render request carries ``expected_tokens``.
        """
        ids = _shot_ids(shot_ids)
        if take_scope == "shots" and not ids:
            raise StudioDocumentInvalid((DocumentIssue("shot_ids", "too_few_items"),))
        return await studio_take_service.quote(
            storyboard_id,
            scope=take_scope,
            shot_ids=ids,
            resolution=resolution,
            user_id=current_user_id,
            product_id=product_id,
        )

    @post(
        "/storyboards/{storyboard_id:uuid}/takes",
        status_code=HTTP_202_ACCEPTED,
        responses={
            **_ERRORS,
            200: ResponseSpec(
                data_container=TakesOut, description="The key replays an earlier request."
            ),
        },
    )
    async def render_takes(
        self,
        current_user_id: UUID,
        product_id: str,
        storyboard_id: UUID,
        data: TakeCreate,
        session: AsyncSession,
        studio_take_service: StudioTakeService,
        idempotency_key_header: Annotated[
            str | None,
            Parameter(
                header="Idempotency-Key",
                description=(
                    "Required (1-128 characters). The same key with the same body returns the "
                    "same takes (200); the same key with a different body is 409."
                ),
            ),
        ] = None,
    ) -> Response[TakesOut]:
        """Queue takes of the named shots, or of every shot without a usable take.

        Nothing is sent to the video provider here: ``202`` means the takes are queued, and a
        worker sends them a few at a time. The price is checked against ``expected_tokens``
        (``409 quote_changed``), and the balance must cover it.
        """
        write = await studio_take_service.render(
            storyboard_id,
            data,
            idempotency_key=idempotency_key_header,
            user_id=current_user_id,
            product_id=product_id,
        )
        # Durable first: an event tells the client to fetch rows that must already exist.
        await session.commit()
        await studio_take_service.publish(write)
        return Response(
            content=TakesOut(takes=write.takes),
            status_code=HTTP_202_ACCEPTED if write.changed or not write.rows else HTTP_200_OK,
        )

    @get("/storyboards/{storyboard_id:uuid}/shots", responses=_ERRORS)
    async def list_shots(
        self,
        current_user_id: UUID,
        product_id: str,
        storyboard_id: UUID,
        studio_take_service: StudioTakeService,
    ) -> ShotsOut:
        """Every shot of the storyboard with its takes (stale ones too) and its pick."""
        return await studio_take_service.shots(storyboard_id, current_user_id, product_id)

    @get("/takes/{take_id:uuid}", responses=_ERRORS)
    async def get_take(
        self,
        current_user_id: UUID,
        product_id: str,
        take_id: UUID,
        studio_take_service: StudioTakeService,
    ) -> TakeDetailOut:
        """One take, with its prompt."""
        return await studio_take_service.get(take_id, current_user_id, product_id)

    @patch("/takes/{take_id:uuid}", responses=_ERRORS)
    async def patch_take(
        self,
        current_user_id: UUID,
        product_id: str,
        take_id: UUID,
        data: TakePatch,
        studio_take_service: StudioTakeService,
    ) -> TakeDetailOut:
        """Show the take's video in the library Gallery (``in_library: true``), or hide it again."""
        return await studio_take_service.set_in_library(
            take_id, data.in_library, current_user_id, product_id
        )

    @delete("/takes/{take_id:uuid}", status_code=HTTP_204_NO_CONTENT, responses=_ERRORS)
    async def delete_take(
        self,
        current_user_id: UUID,
        product_id: str,
        take_id: UUID,
        studio_take_service: StudioTakeService,
    ) -> None:
        """Delete a take that is neither picked nor queued / rendering; its video goes with it."""
        await studio_take_service.delete(take_id, current_user_id, product_id)

    @put("/audio/{audio_id:uuid}/shots/{shot_id:uuid}/pick", responses=_ERRORS)
    async def put_pick(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        shot_id: UUID,
        data: PickPut,
        studio_take_service: StudioTakeService,
    ) -> PickOut:
        """Pick a take for the shot (``take_id: null`` unpicks). The pick holds its file."""
        return await studio_take_service.pick(
            audio_id, shot_id, data.take_id, current_user_id, product_id
        )


__all__ = ["StudioTakeController"]
