"""Suno link - a user's own suno.com account, and importing its songs into the studio.

Endpoints:
  POST   /v1/integrations/suno/authorize   — start connecting: returns Suno's authorization URL
  GET    /v1/integrations/suno/callback    — Suno's redirect back; always a 302 to the app
  GET    /v1/integrations/suno             — the caller's connection
  DELETE /v1/integrations/suno             — disconnect (204): delete the link, revoke at Suno
  GET    /v1/integrations/suno/songs       — a page of the caller's Suno library (never stored)
  GET    /v1/integrations/suno/account     — plan, credits and download credits (generation)
  GET    /v1/integrations/suno/voices      — a page of the caller's Suno voices (generation)
  POST   /v1/studio/tracks/{id}/imports/suno-song        — import a song into a track
  POST   /v1/studio/audio/{id}/timelines/imports/suno    — fetch an imported song's timing later
  POST   /v1/studio/audio/{id}/artwork/imports/suno      — import an imported song's cover

Everything answers 404 unless ``SUNO_LINK_ENABLED`` and ``STUDIO_ENABLED`` are on and the product
has the ``studio`` feature; ``/account``, ``/voices`` and ``authorize {generate: true}`` also need
``SUNO_GENERATION_ENABLED``. Connecting starts with an authenticated ``POST`` rather than a
redirect, because a browser navigation to the API carries no bearer token; the frontend then
navigates to the returned URL. The callback is bound to that browser by the ``apex_oauth_tx``
cookie, so the ``POST`` must be sent with ``credentials: 'include'`` to the host of
``SUNO_REDIRECT_URI``. Mutations are legal-enforced like every other mutating route. The two
import routes live under ``/v1/studio`` and are free in Apex (a download credit, if any, is spent
at Suno, only once the user confirms).

Errors are :class:`~src.core.external_providers.ExternalProviderError` subclasses rendered by one
app-level handler. Canonical contract: docs/contracts/studio-contract.md §17.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Final
from uuid import UUID

import structlog
from litestar import Controller, Response, delete, get, post
from litestar.di import Provide
from litestar.exceptions import NotFoundException
from litestar.openapi.datastructures import ResponseSpec
from litestar.params import Body, Parameter
from litestar.response import Redirect
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_204_NO_CONTENT,
    HTTP_302_FOUND,
    HTTP_400_BAD_REQUEST,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.auth import get_current_user_id
from src.api.responses import error_response
from src.api.routes.suno_import_response import (
    IMPORT_RESPONSES,
    answer_song_import,
    user_content_failure,
)
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.integrations import (
    SunoAccountOut,
    SunoAuthorizeOut,
    SunoAuthorizeRequest,
    SunoConnectionOut,
    SunoCoverImportRequest,
    SunoSongDetailOut,
    SunoSongImportOut,
    SunoSongImportRequest,
    SunoSongPageOut,
    SunoTimelineImportOut,
    SunoTimelineImportRequest,
    SunoVoiceCollection,
    SunoVoicePageOut,
)
from src.api.schemas.studio import TrackOut
from src.api.security import auth_guard
from src.api.security.oauth_tx_cookie import (
    OAUTH_TX_COOKIE,
    clear_oauth_tx_cookie,
    mint_oauth_tx_cookie,
)
from src.api.security.studio import studio_feature_guard, suno_generation_guard, suno_link_guard
from src.api.services.external_accounts import ExternalAccountService
from src.api.services.oauth.pkce import generate_opaque_token
from src.api.services.suno_account import SunoAccountService
from src.api.services.suno_cover import SunoCoverImportService
from src.api.services.suno_import import SunoSongImportService
from src.api.services.suno_library import SunoLibraryService
from src.api.services.suno_link import SUNO_LINK_COOKIE_PATH, SunoLinkService
from src.api.services.user_content import UserContentError
from src.core.config import Settings
from src.core.enums import ExternalProvider
from src.core.product import ProductConfig
from src.core.suno_scopes import SUNO_SPEND_SCOPE
from src.studio.errors import ArtworkNotEligible
from src.studio.services.artwork import ArtworkService

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["SunoAccountController", "SunoImportController", "SunoIntegrationController"]

logger = structlog.get_logger(__name__)

_NO_STORE: Final = {"Cache-Control": "no-store"}
# The redirect carries the flow's outcome in its fragment.
_REDIRECT_HEADERS: Final = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

_ERRORS = {
    400: ResponseSpec(data_container=ErrorEnvelope, description="invalid_return_to."),
    503: ResponseSpec(data_container=ErrorEnvelope, description="suno_unavailable."),
}

_ACCOUNT_ERRORS = {
    400: ResponseSpec(data_container=ErrorEnvelope, description="invalid_cursor."),
    403: ResponseSpec(data_container=ErrorEnvelope, description="suno_access_not_enabled."),
    409: ResponseSpec(
        data_container=ErrorEnvelope, description="suno_not_connected or suno_reauth_required."
    ),
    429: ResponseSpec(data_container=ErrorEnvelope, description="suno_rate_limited."),
    503: ResponseSpec(data_container=ErrorEnvelope, description="suno_unavailable."),
}

TxBinding = Annotated[str | None, Parameter(cookie=OAUTH_TX_COOKIE, required=False)]

_SUNO_FAILURES = (
    "suno_not_connected, suno_reauth_required, suno_access_not_enabled, suno_song_not_found, "
    "suno_rate_limited or suno_unavailable"
)
_SONG_ERRORS = {
    400: ResponseSpec(data_container=ErrorEnvelope, description="invalid_cursor."),
    409: ResponseSpec(data_container=ErrorEnvelope, description=_SUNO_FAILURES),
}
_SONG_DETAIL_ERRORS = {
    400: ResponseSpec(data_container=ErrorEnvelope, description="invalid_suno_song_id."),
    403: ResponseSpec(data_container=ErrorEnvelope, description="suno_access_not_enabled."),
    404: ResponseSpec(data_container=ErrorEnvelope, description="suno_song_not_found."),
    409: ResponseSpec(
        data_container=ErrorEnvelope,
        description="suno_song_not_ready, suno_not_connected or suno_reauth_required.",
    ),
    429: ResponseSpec(data_container=ErrorEnvelope, description="suno_rate_limited."),
    503: ResponseSpec(data_container=ErrorEnvelope, description="suno_unavailable."),
}
_TIMING_RESPONSES = {
    200: ResponseSpec(
        data_container=SunoTimelineImportOut, description="The same timeline already exists."
    ),
    404: ResponseSpec(data_container=ErrorEnvelope, description="audio_version_not_found."),
    409: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            "suno_timing_processing (Retry-After), audio_not_from_suno, audio_has_no_lyrics, "
            "timeline_limit_reached, suno_not_connected or suno_reauth_required."
        ),
    ),
    422: ResponseSpec(
        data_container=ErrorEnvelope,
        description="suno_timing_unavailable or suno_timing_unmatched.",
    ),
}

COVER_IMPORT_RESPONSES: Final = {
    200: ResponseSpec(data_container=TrackOut, description="The cover is set as track artwork."),
    403: IMPORT_RESPONSES[403],
    404: ResponseSpec(
        data_container=ErrorEnvelope,
        description="not_found, audio_version_not_found, asset_not_found or suno_song_not_found.",
    ),
    409: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            f"audio_not_from_suno; Suno connection errors: {IMPORT_RESPONSES[409].description}"
        ),
    ),
    422: ResponseSpec(
        data_container=ErrorEnvelope,
        description=(
            "suno_cover_unavailable, artwork_not_eligible, asset_not_eligible or validation_error."
        ),
    ),
    429: IMPORT_RESPONSES[429],
    502: ResponseSpec(data_container=ErrorEnvelope, description="upstream_error."),
    503: IMPORT_RESPONSES[503],
    413: ResponseSpec(data_container=ErrorEnvelope, description="file_too_large."),
    400: ResponseSpec(data_container=ErrorEnvelope, description="validation_error."),
}


class SunoIntegrationController(Controller):
    """Connect, inspect and disconnect the caller's Suno account."""

    path = "/v1/integrations/suno"
    tags: Sequence[str] | None = ("Integrations",)
    # Both run before any handler guard: a disabled link answers 404 even when unauthenticated.
    guards = [studio_feature_guard, suno_link_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @post("/authorize", guards=[auth_guard], status_code=HTTP_200_OK, responses=_ERRORS)
    async def authorize(
        self,
        current_user_id: UUID,
        product_config: ProductConfig,
        data: Annotated[SunoAuthorizeRequest, Body()],
        suno_link_service: SunoLinkService,
        settings: Settings,
    ) -> Response[SunoAuthorizeOut]:
        """Start connecting: store the flow, set the binding cookie, return Suno's URL.

        ``generate: true`` also asks for permission to spend Suno credits (``404`` while
        generation is off). If the user declines only that, the callback still connects and
        adds ``suno_generate=denied`` to its fragment.
        """
        if data.generate and not settings.suno_generation_active:
            raise NotFoundException()
        binding = generate_opaque_token()
        try:
            url = await suno_link_service.start(
                user_id=current_user_id,
                product=product_config,
                return_to=data.return_to,
                binding=binding,
                generate=data.generate,
            )
        except ValueError:
            return error_response(
                "invalid_return_to", "return_to must be a same-origin path", HTTP_400_BAD_REQUEST
            )
        return Response(
            content=SunoAuthorizeOut(authorization_url=url),
            status_code=HTTP_200_OK,
            headers=_NO_STORE,
            cookies=[
                mint_oauth_tx_cookie(
                    binding,
                    max_age=settings.oauth_flow_ttl_seconds,
                    secure=settings.content_cookie_secure,
                    path=SUNO_LINK_COOKIE_PATH,
                )
            ],
        )

    @get("/callback", status_code=HTTP_302_FOUND)
    async def callback(
        self,
        product_config: ProductConfig,
        suno_link_service: SunoLinkService,
        settings: Settings,
        binding: TxBinding = None,
        code: str | None = None,
        oauth_state: Annotated[str | None, Parameter(query="state", required=False)] = None,
        error: str | None = None,
    ) -> Redirect:
        """Suno's redirect target. Always 302s to the app with ``#suno=connected`` or
        ``#suno_error=<code>``."""
        outcome = await suno_link_service.complete(
            product=product_config, state=oauth_state, code=code, error=error, binding=binding
        )
        # A failed callback leaves the cookie to lapse: it may belong to another tab's flow.
        cookies = (
            [
                clear_oauth_tx_cookie(
                    secure=settings.content_cookie_secure, path=SUNO_LINK_COOKIE_PATH
                )
            ]
            if outcome.connected
            else []
        )
        return Redirect(
            path=outcome.url,
            status_code=HTTP_302_FOUND,
            headers=_REDIRECT_HEADERS,
            cookies=cookies,
        )

    @get("/", guards=[auth_guard])
    async def get_connection(
        self,
        current_user_id: UUID,
        product_id: str,
        external_account_service: ExternalAccountService,
    ) -> Response[SunoConnectionOut]:
        """The caller's connection; ``connected: false`` and nulls when there is none."""
        link = await external_account_service.status(
            current_user_id, product_id, ExternalProvider.SUNO
        )
        out = SunoConnectionOut(
            connected=link is not None,
            status=None if link is None else link.status,
            scopes=None if link is None else link.scopes,
            connected_at=None if link is None else link.connected_at,
            can_generate=link is not None and link.has_scope(SUNO_SPEND_SCOPE),
        )
        return Response(content=out, status_code=HTTP_200_OK, headers=_NO_STORE)

    @delete("/", guards=[auth_guard], status_code=HTTP_204_NO_CONTENT)
    async def disconnect(
        self,
        current_user_id: UUID,
        product_id: str,
        external_account_service: ExternalAccountService,
    ) -> None:
        """Delete the link and revoke its grant at Suno (best effort). Idempotent."""
        await external_account_service.unlink(current_user_id, product_id, ExternalProvider.SUNO)

    @get("/songs", guards=[auth_guard], responses=_SONG_ERRORS)
    async def list_songs(
        self,
        current_user_id: UUID,
        product_id: str,
        suno_library_service: SunoLibraryService,
        limit: Annotated[int, Parameter(ge=1, le=50)] = 20,
        cursor: Annotated[str | None, Parameter(max_length=4096)] = None,
    ) -> Response[SunoSongPageOut]:
        """A page of the caller's Suno library, newest first. Passed through, never stored."""
        page = await suno_library_service.list_songs(
            current_user_id, product_id, cursor=cursor, limit=limit
        )
        return Response(content=page, status_code=HTTP_200_OK, headers=_NO_STORE)

    @get(
        "/songs/{song_id:str}",
        guards=[auth_guard],
        responses=_SONG_DETAIL_ERRORS,
    )
    async def get_song(
        self,
        current_user_id: UUID,
        product_id: str,
        song_id: Annotated[str, Parameter(pattern=r"\A[A-Za-z0-9-]{1,64}\Z")],
        suno_library_service: SunoLibraryService,
    ) -> Response[SunoSongDetailOut]:
        """Read one song's title, text and options. Passed through, never stored or counted as an import."""
        song = await suno_library_service.get_song(current_user_id, product_id, song_id)
        return Response(content=song, status_code=HTTP_200_OK, headers=_NO_STORE)


class SunoAccountController(Controller):
    """The caller's Suno plan, credits and voices - what generating needs to show."""

    path = "/v1/integrations/suno"
    tags: Sequence[str] | None = ("Integrations",)
    # The switches run first: off is 404, even when unauthenticated.
    guards = [  # noqa: RUF012
        studio_feature_guard,
        suno_link_guard,
        suno_generation_guard,
        auth_guard,
    ]
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @get("/account", responses=_ACCOUNT_ERRORS)
    async def get_account(
        self,
        current_user_id: UUID,
        product_id: str,
        suno_account_service: SunoAccountService,
    ) -> Response[SunoAccountOut]:
        """The plan, song and download credits, allowed models and capabilities."""
        account = await suno_account_service.account(current_user_id, product_id)
        return Response(content=account, status_code=HTTP_200_OK, headers=_NO_STORE)

    @get("/voices", responses=_ACCOUNT_ERRORS)
    async def list_voices(
        self,
        current_user_id: UUID,
        product_id: str,
        suno_account_service: SunoAccountService,
        collection: SunoVoiceCollection = "own",
        limit: Annotated[int, Parameter(ge=1, le=50)] = 20,
        cursor: Annotated[str | None, Parameter(max_length=4096)] = None,
        # ``query`` is a reserved Litestar argument name; the wire name stays ``query``.
        voice_query: Annotated[
            str | None, Parameter(query="query", min_length=1, max_length=200, required=False)
        ] = None,
    ) -> Response[SunoVoicePageOut]:
        """A page of the caller's own (or loved) Suno voices; ``query`` also finds one by id."""
        page = await suno_account_service.voices(
            current_user_id,
            product_id,
            collection=collection,
            cursor=cursor,
            limit=limit,
            query=voice_query,
        )
        return Response(content=page, status_code=HTTP_200_OK, headers=_NO_STORE)


class SunoImportController(Controller):
    """Importing a Suno song into the studio."""

    path = "/v1/studio"
    tags: Sequence[str] | None = ("Studio",)
    # The feature and link guards run first: off is 404, even when unauthenticated.
    guards = [studio_feature_guard, suno_link_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @post(
        "/tracks/{track_id:uuid}/imports/suno-song",
        status_code=HTTP_201_CREATED,
        responses=IMPORT_RESPONSES,
    )
    async def import_song(
        self,
        current_user_id: UUID,
        product_id: str,
        track_id: UUID,
        data: SunoSongImportRequest,
        session: AsyncSession,
        suno_song_import_service: SunoSongImportService,
    ) -> Response[SunoSongImportOut]:
        """Import a song: its audio, and by default its lyrics, style and word timing.

        ``201`` with the new audio version; ``200`` when this track already has the song (nothing
        is written and Suno is not called). On ``suno_processing`` or
        ``suno_download_requires_credit``, send the same body again (the latter with
        ``confirm_download_credit: true``, once the user agrees to spend the credit).
        """
        return await answer_song_import(
            suno_song_import_service.importing(track_id, current_user_id, product_id, data),
            session,
        )

    @post(
        "/audio/{audio_id:uuid}/timelines/imports/suno",
        status_code=HTTP_201_CREATED,
        responses=_TIMING_RESPONSES,
    )
    async def import_timeline(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        data: SunoTimelineImportRequest,
        session: AsyncSession,
        suno_song_import_service: SunoSongImportService,
    ) -> Response[SunoTimelineImportOut]:
        """Fetch an imported song's timing and save it as a timeline, never current.

        ``201`` for a new timeline, ``200`` when the same one already exists,
        ``422 suno_timing_unmatched`` (nothing saved) when the timing places none of the audio's
        lyric lines.
        """
        del data  # an empty body: the audio version names the song
        result = await suno_song_import_service.import_timeline(
            audio_id, current_user_id, product_id
        )
        await session.commit()
        return Response(
            content=result.out,
            status_code=HTTP_201_CREATED if result.created else HTTP_200_OK,
        )

    @post(
        "/audio/{audio_id:uuid}/artwork/imports/suno",
        status_code=HTTP_200_OK,
        responses=COVER_IMPORT_RESPONSES,
    )
    async def import_cover(
        self,
        current_user_id: UUID,
        product_id: str,
        audio_id: UUID,
        data: SunoCoverImportRequest,
        session: AsyncSession,
        suno_cover_import_service: SunoCoverImportService,
        studio_artwork_service: ArtworkService,
    ) -> TrackOut | Response[Any]:
        """Use the source Suno song's cover as track artwork.

        ``422 artwork_not_eligible`` keeps the imported image in the library (``detail.asset``)
        so the client can offer to crop it; ``422 suno_cover_unavailable`` means the song has no
        cover image.
        """
        del data  # the audio version names both its source song and its track
        try:
            async with suno_cover_import_service.importing(
                audio_id, current_user_id, product_id
            ) as cover:
                await session.commit()  # transaction 1: quota row and upload
        except UserContentError as exc:
            await session.rollback()
            logger.warning("suno_cover_import.upload_refused", error=type(exc).__name__)
            return user_content_failure(exc)

        try:
            out = await studio_artwork_service.set_track_ref(
                cover.track_id,
                user_id=current_user_id,
                product_id=product_id,
                ref=cover.ref,
            )
        except ArtworkNotEligible as exc:
            detail = exc.detail or {}
            logger.info(
                "suno_cover_import.refused",
                track_id=str(cover.track_id),
                audio_id=str(audio_id),
                upload_id=str(cover.ref.asset_id),
                width=detail.get("width"),
                height=detail.get("height"),
                reason=detail.get("reason"),
            )
            raise
        await session.commit()  # transaction 2: artwork pointer and asset hold

        if out.artwork is None:
            raise RuntimeError("setting artwork returned a track without resolved artwork")
        width = out.artwork.asset.original.width
        height = out.artwork.asset.original.height
        if width is None or height is None:
            raise RuntimeError("accepted track artwork has unknown dimensions")
        logger.info(
            "suno_cover_import.completed",
            track_id=str(cover.track_id),
            audio_id=str(audio_id),
            upload_id=str(cover.ref.asset_id),
            width=width,
            height=height,
        )
        return out
