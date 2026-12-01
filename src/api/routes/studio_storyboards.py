"""Storyboard versions and the audio analysis that can inform them."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from litestar import Controller, Response, delete, get, post, put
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
from src.api.schemas.pagination import CursorPage
from src.api.schemas.studio import TrackAudioOut
from src.api.schemas.studio_storyboards import (
    AudioAnalysisOut,
    CurrentStoryboardPut,
    StoryboardCreate,
    StoryboardOut,
    StoryboardSummaryOut,
)
from src.api.security import auth_guard
from src.api.security.studio import studio_feature_guard, suno_link_guard
from src.api.services.suno_analysis import SunoAnalysisImportService, get_audio_analysis
from src.core.enums import StudioStoryboardOrigin
from src.studio.services.storyboard import StoryboardService

_NO_STORE = {"Cache-Control": "no-store"}


class StudioStoryboardController(Controller):
    path = "/v1/studio"
    tags = ("Studio",)
    guards = [studio_feature_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @post(
        "/audio/{audio_id:uuid}/storyboards",
        status_code=HTTP_201_CREATED,
        responses={
            200: ResponseSpec(
                data_container=StoryboardOut, description="The same storyboard already exists."
            ),
        },
    )
    async def create_storyboard(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        data: StoryboardCreate,
        studio_storyboard_service: StoryboardService,
    ) -> Response[StoryboardOut]:
        saved = await studio_storyboard_service.create(
            audio_id, current_user_id, product_id, data, origin=StudioStoryboardOrigin.USER
        )
        return Response(
            content=saved.out, status_code=HTTP_201_CREATED if saved.created else HTTP_200_OK
        )

    @get("/audio/{audio_id:uuid}/storyboards")
    async def list_storyboards(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        studio_storyboard_service: StoryboardService,
        limit: Annotated[int, Parameter(ge=1, le=50)] = 30,
        cursor: str | None = None,
    ) -> CursorPage[StoryboardSummaryOut]:
        return await studio_storyboard_service.list_page(
            audio_id, current_user_id, product_id, limit=limit, cursor=cursor
        )

    @get("/storyboards/{storyboard_id:uuid}")
    async def get_storyboard(
        self,
        current_user_id: UUID,
        product_id: str,
        storyboard_id: UUID,
        studio_storyboard_service: StoryboardService,
    ) -> StoryboardOut:
        return await studio_storyboard_service.get(storyboard_id, current_user_id, product_id)

    @put("/audio/{audio_id:uuid}/storyboards/current")
    async def put_current_storyboard(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        data: CurrentStoryboardPut,
        studio_storyboard_service: StoryboardService,
    ) -> TrackAudioOut:
        return await studio_storyboard_service.set_current(
            audio_id, current_user_id, product_id, data.storyboard_id
        )

    @delete("/storyboards/{storyboard_id:uuid}", status_code=HTTP_204_NO_CONTENT)
    async def delete_storyboard(
        self,
        current_user_id: UUID,
        product_id: str,
        storyboard_id: UUID,
        studio_storyboard_service: StoryboardService,
    ) -> None:
        await studio_storyboard_service.delete(storyboard_id, current_user_id, product_id)

    @get("/audio/{audio_id:uuid}/analysis")
    async def read_analysis(
        self, current_user_id: UUID, product_id: str, audio_id: UUID, session: AsyncSession
    ) -> Response[AudioAnalysisOut]:
        out = await get_audio_analysis(session, audio_id, current_user_id, product_id)
        return Response(content=out, headers=_NO_STORE)


class SunoAnalysisImportController(Controller):
    path = "/v1/studio"
    tags = ("Studio",)
    guards = [studio_feature_guard, suno_link_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @post(
        "/audio/{audio_id:uuid}/analysis/imports/suno",
        status_code=HTTP_201_CREATED,
        responses={
            200: ResponseSpec(
                data_container=AudioAnalysisOut, description="A replacement or a replay."
            ),
            202: ResponseSpec(
                data_container=AudioAnalysisOut,
                description="Partial: Suno is still working on some parts.",
            ),
        },
    )
    async def import_analysis(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        suno_analysis_import_service: SunoAnalysisImportService,
    ) -> Response[AudioAnalysisOut]:
        out, created = await suno_analysis_import_service.import_for_audio(
            audio_id, current_user_id, product_id
        )
        status = HTTP_201_CREATED if created else HTTP_200_OK
        return Response(
            content=out,
            headers=_NO_STORE,
            status_code=HTTP_202_ACCEPTED if out.partial else status,
        )
