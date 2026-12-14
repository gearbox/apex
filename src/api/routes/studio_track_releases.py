"""Studio track releases.

Endpoints:
  POST   /v1/studio/tracks/{id}/releases — record a release (201)
  GET    /v1/studio/tracks/{id}/releases — list up to 50 releases
  GET    /v1/studio/releases/{id}        — read one release
  PATCH  /v1/studio/releases/{id}        — edit release fields
  DELETE /v1/studio/releases/{id}        — delete a release (204)

Mutations are legal-enforced like every other mutating route. Errors are StudioError subclasses
rendered by the app's shared error handler.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from litestar import Controller, delete, get, patch, post
from litestar.di import Provide
from litestar.openapi.datastructures import ResponseSpec
from litestar.status_codes import HTTP_201_CREATED, HTTP_204_NO_CONTENT

from src.api.dependencies.auth import get_current_user_id
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.studio import (
    TrackReleaseCreate,
    TrackReleaseList,
    TrackReleaseOut,
    TrackReleasePatch,
)
from src.api.security import auth_guard
from src.api.security.studio import studio_feature_guard
from src.studio.services.track_release import TrackReleaseService

if TYPE_CHECKING:
    from collections.abc import Sequence

_ERRORS = {
    400: ResponseSpec(data_container=ErrorEnvelope, description="invalid request."),
    404: ResponseSpec(
        data_container=ErrorEnvelope,
        description="not_found (the track) or release_not_found (or studio disabled).",
    ),
    409: ResponseSpec(
        data_container=ErrorEnvelope,
        description="release_limit_reached or release_already_exists.",
    ),
    422: ResponseSpec(
        data_container=ErrorEnvelope,
        description=("release_invalid, release_url_invalid or audio_version_not_on_track."),
    ),
}


class StudioTrackReleaseController(Controller):
    """Read and manage a track's release destinations."""

    path = "/v1/studio"
    tags: Sequence[str] | None = ("Studio",)
    guards = [studio_feature_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @post(
        "/tracks/{track_id:uuid}/releases",
        status_code=HTTP_201_CREATED,
        responses=_ERRORS,
    )
    async def create_release(
        self,
        current_user_id: UUID,
        product_id: str,
        track_id: UUID,
        data: TrackReleaseCreate,
        studio_track_release_service: TrackReleaseService,
    ) -> TrackReleaseOut:
        return await studio_track_release_service.create(
            track_id, current_user_id, product_id, data
        )

    @get("/tracks/{track_id:uuid}/releases", responses=_ERRORS)
    async def list_releases_for_track(
        self,
        current_user_id: UUID,
        product_id: str,
        track_id: UUID,
        studio_track_release_service: TrackReleaseService,
    ) -> TrackReleaseList:
        return await studio_track_release_service.list_for_track(
            track_id, current_user_id, product_id
        )

    @get("/releases/{release_id:uuid}", responses=_ERRORS)
    async def get_release(
        self,
        current_user_id: UUID,
        product_id: str,
        release_id: UUID,
        studio_track_release_service: TrackReleaseService,
    ) -> TrackReleaseOut:
        return await studio_track_release_service.get(release_id, current_user_id, product_id)

    @patch("/releases/{release_id:uuid}", responses=_ERRORS)
    async def patch_release(
        self,
        current_user_id: UUID,
        product_id: str,
        release_id: UUID,
        data: TrackReleasePatch,
        studio_track_release_service: TrackReleaseService,
    ) -> TrackReleaseOut:
        return await studio_track_release_service.patch(
            release_id, current_user_id, product_id, data
        )

    @delete(
        "/releases/{release_id:uuid}",
        status_code=HTTP_204_NO_CONTENT,
        responses=_ERRORS,
    )
    async def delete_release(
        self,
        current_user_id: UUID,
        product_id: str,
        release_id: UUID,
        studio_track_release_service: TrackReleaseService,
    ) -> None:
        await studio_track_release_service.delete(release_id, current_user_id, product_id)
