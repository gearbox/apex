"""The user's own Suno account: its credits, plan and voices (S2b, SG-7). Pass-through reads,
never stored. Voice names are the user's content: nothing here logs them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from src.api.schemas.integrations import (
    SunoAccountCapabilitiesOut,
    SunoAccountOut,
    SunoVoiceOut,
    SunoVoicePageOut,
)
from src.api.schemas.pagination import decode_suno_cursor, encode_suno_cursor
from src.core.enums import ExternalProvider
from src.core.suno_scopes import SUNO_SPEND_SCOPE
from src.integrations.suno.errors import InvalidSunoCursor

if TYPE_CHECKING:
    from uuid import UUID

    from src.api.schemas.integrations import SunoVoiceCollection
    from src.api.services.external_accounts import ExternalAccountService
    from src.integrations.suno.port import SunoClientPort

__all__ = ["SunoAccountService"]

# Suno's feature names, as its account usage lists them (recorded 2026-11-29).
_GENERATE_CUSTOM: Final = "generate.custom"
_ADVANCED_CONTROLS: Final = "controls.advanced"
_VOICES: Final = "voices"
_DOWNLOAD: Final = "audio.download"


class SunoAccountService:
    def __init__(self, *, accounts: ExternalAccountService, suno: SunoClientPort) -> None:
        self._accounts = accounts
        self._suno = suno

    async def account(self, user_id: UUID, product_id: str) -> SunoAccountOut:
        """The plan, the credits and what the account may do here.

        Raises:
            ExternalProviderError: Not connected, or a Suno failure.
        """
        account = await self._accounts.call_with_token(
            user_id, product_id, ExternalProvider.SUNO, self._suno.get_account
        )
        # After the call: a refresh may just have changed the stored scopes.
        link = await self._accounts.status(user_id, product_id, ExternalProvider.SUNO)
        may_spend = link is not None and link.has_scope(SUNO_SPEND_SCOPE)
        features = account.features
        return SunoAccountOut(
            plan_name=account.plan_name,
            credits_remaining=account.credits_remaining,
            download_credits_remaining=account.download_credits_remaining,
            monthly_limit=account.monthly_limit,
            allowed_models=list(account.allowed_models),
            can=SunoAccountCapabilitiesOut(
                generate_custom=_GENERATE_CUSTOM in features and may_spend,
                advanced_controls=_ADVANCED_CONTROLS in features,
                voices=_VOICES in features,
                download=_DOWNLOAD in features,
            ),
        )

    async def voices(
        self,
        user_id: UUID,
        product_id: str,
        *,
        collection: SunoVoiceCollection,
        cursor: str | None,
        limit: int,
        query: str | None,
    ) -> SunoVoicePageOut:
        """One page of the user's voices, as Suno orders them.

        Raises:
            InvalidSunoCursor: ``cursor`` is not one this API issued.
            ExternalProviderError: Not connected, or a Suno failure.
        """
        suno_cursor: str | None = None
        if cursor is not None:
            try:
                suno_cursor = decode_suno_cursor(cursor)
            except ValueError as exc:
                raise InvalidSunoCursor from exc
        page = await self._accounts.call_with_token(
            user_id,
            product_id,
            ExternalProvider.SUNO,
            lambda token: self._suno.list_voices(
                token, collection=collection, cursor=suno_cursor, limit=limit, query=query
            ),
        )
        return SunoVoicePageOut(
            items=[
                SunoVoiceOut(
                    id=voice.id,
                    name=voice.name,
                    image_url=voice.image_url,
                    is_owned=voice.is_owned,
                )
                for voice in page.items
            ],
            next_cursor=(
                None if page.next_cursor is None else encode_suno_cursor(page.next_cursor)
            ),
        )
