"""Suno generation: songs made from a track's plan and lyrics on the user's own Suno credits.

Endpoints:
  POST   /v1/studio/tracks/{id}/suno-generations — queue a generation: 202, 200 replay of the key
  GET    /v1/studio/tracks/{id}/suno-generations — a track's generations, newest first
  GET    /v1/studio/suno-generations/{id}        — one generation (the polling fallback of
                                                   ``studio.suno_generation.updated``)
  POST   /v1/studio/suno-songs/{id}/keep         — keep a song: download it as an audio version
  DELETE /v1/studio/suno-songs/{id}              — dismiss a song version (204)

Songs open on Suno at ``song_url`` until they are kept as Apex track audio. Everything answers 404
unless ``SUNO_GENERATION_ENABLED``, the Suno link and the studio are on and the product has the
``studio`` feature. The request only queues: the generation worker talks to Suno. Free in Apex
(Suno's credits pay). Contract: docs/contracts/studio-contract.md §18.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from litestar import Controller, Response, delete, get, post
from litestar.di import Provide
from litestar.openapi.datastructures import ResponseSpec
from litestar.params import Parameter
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_202_ACCEPTED,
    HTTP_204_NO_CONTENT,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.auth import get_current_user_id
from src.api.routes.suno_import_response import IMPORT_RESPONSES, answer_song_import
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.integrations import SunoSongImportOut
from src.api.schemas.pagination import CursorPage
from src.api.schemas.studio_suno import (
    SunoGenerationCreate,
    SunoGenerationOut,
    SunoSongKeepRequest,
)
from src.api.security import auth_guard
from src.api.security.studio import studio_feature_guard, suno_generation_guard
from src.api.services.suno_generation.keep import SunoSongKeepService
from src.api.services.suno_generation.queries import SunoGenerationQueries
from src.api.services.suno_generation.submit import SunoGenerationService

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["StudioSunoGenerationController"]

_SUBMIT_ERRORS = {
    400: ResponseSpec(
        data_container=ErrorEnvelope, description="idempotency_key_required (missing or invalid)."
    ),
    404: ResponseSpec(
        data_container=ErrorEnvelope,
        description="Not found (or generation is off): the track or a named version.",
    ),
    409: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            "suno_not_connected, suno_reauth_required, suno_scope_required, "
            "idempotency_conflict, suno_generation_busy, suno_song_limit_reached, "
            "plan_required or lyrics_incompatible_with_plan."
        ),
    ),
    422: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            "suno_fields_over_limit, suno_lyrics_required, suno_voice_and_vocal_gender or "
            "suno_vocals_on_instrumental."
        ),
    ),
    429: ResponseSpec(
        data_container=ErrorEnvelope, description="suno_generation_limit (Retry-After)."
    ),
}
_READ_ERRORS = {
    400: ResponseSpec(data_container=ErrorEnvelope, description="invalid_cursor."),
    404: ResponseSpec(data_container=ErrorEnvelope, description="not_found."),
}
_DISMISS_ERRORS = {
    404: ResponseSpec(data_container=ErrorEnvelope, description="not_found."),
    409: ResponseSpec(data_container=ErrorEnvelope, description="suno_song_pending."),
}


class StudioSunoGenerationController(Controller):
    """Suno generations and their song versions."""

    path = "/v1/studio"
    tags: Sequence[str] | None = ("Studio",)
    guards = [studio_feature_guard, suno_generation_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @post(
        "/tracks/{track_id:uuid}/suno-generations",
        status_code=HTTP_202_ACCEPTED,
        responses={
            **_SUBMIT_ERRORS,
            200: ResponseSpec(
                data_container=SunoGenerationOut, description="The key replays an earlier submit."
            ),
        },
    )
    async def submit_generation(
        self,
        current_user_id: UUID,
        product_id: str,
        track_id: UUID,
        data: SunoGenerationCreate,
        session: AsyncSession,
        suno_generation_service: SunoGenerationService,
        idempotency_key_header: Annotated[
            str | None,
            Parameter(
                header="Idempotency-Key",
                description=(
                    "Required (1-128 characters). The same key with the same body returns the "
                    "same generation (200); the same key with a different body is 409."
                ),
            ),
        ] = None,
    ) -> Response[SunoGenerationOut]:
        """Queue a generation of two songs from the track's plan and lyrics.

        The title, style, styles to avoid and lyrics are sent to the caller's **own** Suno
        account, on their credits. The body is rendered and fixed now; the worker submits it and
        polls until both songs settle, with the page open or not.
        """
        write = await suno_generation_service.submit(
            track_id,
            data,
            idempotency_key=idempotency_key_header,
            user_id=current_user_id,
            product_id=product_id,
        )
        # Durable first: the event tells the client to fetch rows that must already exist.
        await session.commit()
        await suno_generation_service.publish(write)
        return Response(
            content=write.out,
            status_code=HTTP_202_ACCEPTED if write.created else HTTP_200_OK,
        )

    @get("/tracks/{track_id:uuid}/suno-generations", responses=_READ_ERRORS)
    async def list_generations(
        self,
        current_user_id: UUID,
        product_id: str,
        track_id: UUID,
        suno_generation_queries: SunoGenerationQueries,
        limit: Annotated[int, Parameter(ge=1, le=50)] = 20,
        cursor: Annotated[str | None, Parameter(max_length=4096)] = None,
    ) -> CursorPage[SunoGenerationOut]:
        """A track's generations, newest first, each with its song versions."""
        return await suno_generation_queries.list_for_track(
            track_id, current_user_id, product_id, limit=limit, cursor=cursor
        )

    @get("/suno-generations/{generation_id:uuid}", responses=_READ_ERRORS)
    async def get_generation(
        self,
        current_user_id: UUID,
        product_id: str,
        generation_id: UUID,
        suno_generation_queries: SunoGenerationQueries,
    ) -> SunoGenerationOut:
        """One generation with its song versions."""
        return await suno_generation_queries.get(generation_id, current_user_id, product_id)

    @post(
        "/suno-songs/{song_id:uuid}/keep",
        status_code=HTTP_201_CREATED,
        responses={
            **IMPORT_RESPONSES,
            404: ResponseSpec(
                data_container=ErrorEnvelope,
                description="not_found (the song) or suno_song_not_found.",
            ),
        },
    )
    async def keep_song(
        self,
        current_user_id: UUID,
        product_id: str,
        song_id: UUID,
        data: SunoSongKeepRequest,
        session: AsyncSession,
        suno_song_keep_service: SunoSongKeepService,
    ) -> Response[SunoSongImportOut]:
        """Keep a song: download it into its track as an audio version linked to the plan and
        lyrics it was made from, with Suno's timing as a timeline (never current).

        Answers exactly as the Suno song import (§17): ``201`` new, ``200`` when the track
        already has the song, and on ``suno_processing`` or ``suno_download_requires_credit``
        send the same body again (the latter with ``confirm_download_credit: true``, once the
        user agrees to spend the download credit).
        """
        return await answer_song_import(
            suno_song_keep_service.keeping(song_id, current_user_id, product_id, data),
            session,
        )

    @delete(
        "/suno-songs/{song_id:uuid}",
        status_code=HTTP_204_NO_CONTENT,
        responses=_DISMISS_ERRORS,
    )
    async def dismiss_song(
        self,
        current_user_id: UUID,
        product_id: str,
        song_id: UUID,
        session: AsyncSession,
        suno_generation_service: SunoGenerationService,
    ) -> None:
        """Dismiss a song version. The song stays in the user's Suno library; an audio version
        kept from it stays too."""
        await suno_generation_service.dismiss(
            song_id, user_id=current_user_id, product_id=product_id
        )
        await session.commit()
