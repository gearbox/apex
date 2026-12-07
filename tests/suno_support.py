"""Shared fakes of the Suno link and builders for its tests.

``FakeSunoOAuth`` stands for ``SunoOAuthClient``, ``InMemorySunoLinkStore`` for the Redis flow
store (``take`` is atomic, like ``GETDEL``), ``FakeSunoClient`` for the REST adapter, ``FakeCdn``
for the download host (behind the real fetcher) and ``FakeR2`` for object storage.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode
from uuid import uuid4

import httpx

from src.api.services.external_accounts import ExternalAccountService, TokenCipher
from src.core.enums import ExternalProvider
from src.core.external_providers import TokenSet
from src.core.suno_scopes import SUNO_LINK_REQUIRED_SCOPES
from src.integrations.suno.download import SunoDownloadFetcher
from src.integrations.suno.errors import SunoIdempotencyConflict, SunoSongNotFound
from src.integrations.suno.port import (
    SongPage,
    SunoAccount,
    SunoAlignment,
    SunoAnalysis,
    SunoBeat,
    SunoCreation,
    SunoDownload,
    SunoSection,
    SunoSong,
    SunoSongOptions,
    SunoStream,
    SunoWord,
    VoicePage,
)
from src.integrations.suno.transport import build_suno_http_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.api.services.oauth.models import SunoLinkFlow
    from src.integrations.suno.port import (
        DownloadFormat,
        DownloadStatus,
        SunoCreateBody,
        VoiceCollection,
    )

__all__ = [
    "DOWNLOAD_HOST",
    "DOWNLOAD_SIGNATURE",
    "GRANTED_SCOPES",
    "KEY_A",
    "KEY_B",
    "SONG_ID",
    "SONG_LYRICS",
    "SONG_STYLE",
    "FakeCdn",
    "FakeR2",
    "FakeSunoClient",
    "FakeSunoOAuth",
    "InMemorySunoLinkStore",
    "download_url",
    "fixture_alignment",
    "fixture_analysis",
    "link",
    "make_account",
    "make_accounts",
    "make_cipher",
    "make_song",
    "token_set",
]

_FIXTURES = Path(__file__).parent / "fixtures" / "suno"

KEY_A = bytes(range(32))
KEY_B = bytes(range(32, 64))
# What the spike was granted: the requested scopes plus one Suno added unasked.
GRANTED_SCOPES = "api:v0 library:read download offline_access profile:read visuals"


def make_cipher(active: str = "a", *, ring: tuple[str, ...] = ("a",)) -> TokenCipher:
    keys = {"a": KEY_A, "b": KEY_B}
    return TokenCipher({key_id: keys[key_id] for key_id in ring}, active)


def token_set(
    *,
    access: str = "access-1",
    refresh: str = "refresh-1",
    expires_in: float = 900,
    scope: str | None = GRANTED_SCOPES,
    now: datetime | None = None,
) -> TokenSet:
    issued = now or datetime.now(UTC)
    return TokenSet(
        access=access,
        refresh=refresh,
        expires_at=issued + timedelta(seconds=expires_in),
        scope=scope,
    )


@dataclass
class FakeSunoOAuth:
    """A scripted authorization server.

    ``refresh`` numbers its answers (``access-2``, ``access-3``…) and rotates the refresh token.
    Set ``gate`` to hold a refresh inside the call until the test releases it.
    """

    refresh_error: Exception | None = None
    exchange_error: Exception | None = None
    revoke_error: Exception | None = None
    discovery_error: Exception | None = None
    exchange_tokens: TokenSet | None = None
    refresh_scope: str | None = None
    refresh_lifetime_s: float = 900
    gate: asyncio.Event | None = None
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    refreshes: list[str] = field(default_factory=list)
    exchanges: list[tuple[str, str]] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)
    on_revoke: Callable[[str], object] | None = None
    requested_scopes: list[str | None] = field(default_factory=list)
    """The ``scopes`` of each authorize URL; ``None`` means the configured ones."""

    async def authorization_url(
        self, *, state: str, code_challenge: str, scopes: str | None = None
    ) -> str:
        if self.discovery_error is not None:
            raise self.discovery_error
        self.requested_scopes.append(scopes)
        query = urlencode({"state": state, "code_challenge": code_challenge})
        return f"https://suno.test/oauth/authorize/?{query}"

    async def exchange(self, code: str, verifier: str) -> TokenSet:
        self.exchanges.append((code, verifier))
        if self.exchange_error is not None:
            raise self.exchange_error
        return self.exchange_tokens or token_set()

    async def refresh(self, refresh_token: str) -> TokenSet:
        self.refreshes.append(refresh_token)
        self.entered.set()
        if self.gate is not None:
            await asyncio.wait_for(self.gate.wait(), 15)
        if self.refresh_error is not None:
            raise self.refresh_error
        number = len(self.refreshes) + 1
        return token_set(
            access=f"access-{number}",
            refresh=f"refresh-{number}",
            expires_in=self.refresh_lifetime_s,
            scope=self.refresh_scope,
        )

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)
        if self.on_revoke is not None:
            await self.on_revoke(token)  # type: ignore[misc]
        if self.revoke_error is not None:
            raise self.revoke_error


class InMemorySunoLinkStore:
    """``SunoLinkFlowStore`` over a dict; TTLs are recorded but not enforced."""

    def __init__(self) -> None:
        self.flows: dict[str, SunoLinkFlow] = {}
        self.ttls: dict[str, int] = {}

    async def put_suno_link(self, state: str, flow: SunoLinkFlow, ttl: int) -> None:
        self.flows[state] = flow
        self.ttls[state] = ttl

    async def take_suno_link(self, state: str) -> SunoLinkFlow | None:
        return self.flows.pop(state, None)


def make_accounts(
    sessions: async_sessionmaker[AsyncSession],
    oauth: FakeSunoOAuth,
    *,
    cipher: TokenCipher | None = None,
    now: Callable[[], datetime] | None = None,
    required_scopes: Mapping[ExternalProvider, frozenset[str]] | None = None,
) -> ExternalAccountService:
    effective_scopes = (
        {ExternalProvider.SUNO: SUNO_LINK_REQUIRED_SCOPES}
        if required_scopes is None
        else required_scopes
    )
    return ExternalAccountService(
        sessions,
        cipher or make_cipher(),
        {ExternalProvider.SUNO: oauth},
        required_scopes=effective_scopes,
        **({} if now is None else {"now": now}),
    )


SONG_ID = "7c1d2e3f-8a9b-4c0d-9e1f-2a3b4c5d6e7f"
# The lyrics of tests/fixtures/suno/audio.json, which alignment_complete.json times.
SONG_LYRICS = (
    "[Verse]\nThe harbour lights are low tonight\nI count the boats from the dark.\n"
    "I know each hull, one by one.\n\n[Chorus]\nCarry me over the water\nCarry me home"
)
SONG_STYLE = "slow folk, 80 BPM, brushed drums"
DOWNLOAD_SIGNATURE = "fixture-signature-DO-NOT-LEAK"
DOWNLOAD_HOST = "cdn1.suno.example"


def make_song(song_id: str = SONG_ID, **fields: object) -> SunoSong:
    values: dict[str, object] = {
        "id": song_id,
        "title": "Harbour Lights",
        "status": "complete",
        "duration_s": 20.0,
        "created_at": datetime(2026, 11, 26, 9, 30, tzinfo=UTC),
        "image_url": "https://cdn.suno.example/covers/7c1d2e3f.jpeg",
        "lyrics": SONG_LYRICS,
        "style": SONG_STYLE,
        "negative_style": None,
        "options": SunoSongOptions(
            model=None,
            weirdness=None,
            style_influence=None,
            variety=None,
            max_mode=False,
        ),
    }
    values.update(fields)
    return SunoSong(**values)  # type: ignore[arg-type]


def make_account(**fields: object) -> SunoAccount:
    values: dict[str, object] = {
        "plan_name": "Pro Plan",
        "credits_remaining": 2480,
        "download_credits_remaining": 16,
        "monthly_limit": 2500,
        "allowed_models": ("v6-mini", "v6", "v6-wild"),
        "features": frozenset({"generate.custom", "controls.advanced", "voices", "audio.download"}),
    }
    values.update(fields)
    return SunoAccount(**values)  # type: ignore[arg-type]


def fixture_analysis(name: str) -> SunoAnalysis:
    """``tests/fixtures/suno/{name}.json`` as the adapter returns it."""
    body = json.loads((_FIXTURES / f"{name}.json").read_text())
    return SunoAnalysis(
        status=body["status"],
        bpm=body["bpm"],
        time_signature=body["time_signature"],
        key=body["key"],
        duration_s=body["duration_s"],
        beats=tuple(SunoBeat(beat["time_s"], beat["bar_position"]) for beat in body["beats"]),
        sections=tuple(
            SunoSection(section["start_s"], section["end_s"], section["label"])
            for section in body["sections"]
        ),
    )


def fixture_alignment() -> SunoAlignment:
    """``tests/fixtures/suno/alignment_complete.json`` as the adapter returns it."""
    body = json.loads((_FIXTURES / "alignment_complete.json").read_text())
    return SunoAlignment(
        status=body["status"],
        words=tuple(
            SunoWord(
                text=word["word"],
                start_s=word["start_s"],
                end_s=word["end_s"],
                success=word["success"],
                p_align=word["p_align"],
            )
            for word in body["words"]
        ),
    )


def download_url(song_id: str, fmt: str) -> str:
    return f"https://{DOWNLOAD_HOST}/f/{song_id}.{fmt}?Signature={DOWNLOAD_SIGNATURE}"


@dataclass
class FakeSunoClient:
    """``SunoClientPort`` over dicts. Every call is recorded with its token and arguments.

    ``on_call`` runs first on every call (to observe or change the world mid-import); ``errors``
    maps a method name to the exception it raises, and ``error_queue`` to the exceptions its next
    calls raise, one each.

    Creation keeps Suno's idempotency: the same key with the same body answers the same songs as a
    replay, and with another body is a conflict. ``after_accept`` runs once Suno has made the songs
    but before the answer (raise in it to lose the answer, as a crash would).
    """

    songs: dict[str, SunoSong] = field(default_factory=dict)
    alignment: SunoAlignment = field(default_factory=fixture_alignment)
    analysis: SunoAnalysis = field(default_factory=lambda: SunoAnalysis(status="unavailable"))
    download_status: DownloadStatus = "ok"
    needs_credit: bool = False
    """``requires_credit`` until a request comes with ``confirm``."""
    download_credits_remaining: int | None = None
    """Sent with ``requires_credit``, as Suno sends it."""
    pages: list[SongPage] = field(default_factory=list)
    errors: dict[str, Exception] = field(default_factory=dict)
    error_queue: dict[str, list[Exception]] = field(default_factory=dict)
    on_call: Callable[[str], Awaitable[None]] | None = None
    calls: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    creations: dict[str, tuple[SunoCreateBody, tuple[str, ...]]] = field(default_factory=dict)
    """Suno's side of idempotency: key -> (body, clip ids). One entry per generation made."""
    creation_status: str = "submitted"
    after_accept: Callable[[], Awaitable[None]] | None = None
    account: SunoAccount = field(default_factory=lambda: make_account())  # noqa: PLW0108 - defined below
    voice_pages: list[VoicePage] = field(default_factory=list)
    stream_audio: bytes = b"ID3-fake-audio-0123456789"
    stream_content_type: str = "audio/mpeg"
    open_streams: int = 0

    def called(self, name: str) -> list[dict[str, object]]:
        return [arguments for called, arguments in self.calls if called == name]

    async def _enter(self, name: str, **arguments: object) -> None:
        self.calls.append((name, arguments))
        if self.on_call is not None:
            await self.on_call(name)
        if self.error_queue.get(name):
            raise self.error_queue[name].pop(0)
        if name in self.errors:
            raise self.errors[name]

    def set_clip(self, clip_id: str, **fields: object) -> None:
        """Change what Suno says about a clip it made."""
        song = self.songs[clip_id]
        self.songs[clip_id] = make_song(
            clip_id,
            **{
                "title": song.title,
                "status": song.status,
                "duration_s": song.duration_s,
                "image_url": song.image_url,
                "lyrics": song.lyrics,
                "style": song.style,
                "negative_style": song.negative_style,
                "song_url": song.song_url,
                **fields,
            },
        )

    async def create_song(
        self, token: str, body: SunoCreateBody, *, idempotency_key: str
    ) -> SunoCreation:
        await self._enter("create_song", token=token, body=body, idempotency_key=idempotency_key)
        known = self.creations.get(idempotency_key)
        if known is not None:
            if known[0] != body:
                raise SunoIdempotencyConflict
            clip_ids = known[1]
        else:
            clip_ids = (str(uuid4()), str(uuid4()))
            self.creations[idempotency_key] = (body, clip_ids)
            for clip_id in clip_ids:
                self.songs[clip_id] = make_song(
                    clip_id,
                    title=body.title or "",
                    status="submitted",
                    duration_s=None,
                    image_url=None,
                    lyrics=body.lyrics,
                    style=body.style,
                    song_url=f"https://suno.example/song/{clip_id}",
                )
        if self.after_accept is not None:
            await self.after_accept()
        return SunoCreation(
            id=clip_ids[0],
            clip_ids=clip_ids,
            status=self.creation_status,
            replayed=known is not None,
        )

    async def get_account(self, token: str) -> SunoAccount:
        await self._enter("get_account", token=token)
        return self.account

    async def list_voices(
        self,
        token: str,
        *,
        collection: VoiceCollection,
        cursor: str | None,
        limit: int,
        query: str | None,
    ) -> VoicePage:
        await self._enter(
            "list_voices",
            token=token,
            collection=collection,
            cursor=cursor,
            limit=limit,
            query=query,
        )
        return self.voice_pages.pop(0)

    @asynccontextmanager
    async def open_stream(
        self, token: str, song_id: str, *, range_header: str | None
    ) -> AsyncIterator[SunoStream]:
        await self._enter("open_stream", token=token, song_id=song_id, range_header=range_header)
        data = self.stream_audio
        status, content_range = 200, None
        if range_header is not None:
            start_text, end_text = range_header.removeprefix("bytes=").split("-")
            start = int(start_text)
            end = int(end_text) if end_text else len(data) - 1
            status, content_range = 206, f"bytes {start}-{end}/{len(data)}"
            data = data[start : end + 1]

        async def body() -> AsyncIterator[bytes]:
            for offset in range(0, len(data), 8):
                yield data[offset : offset + 8]

        self.open_streams += 1
        try:
            yield SunoStream(
                status_code=status,
                content_type=self.stream_content_type,
                content_length=len(data),
                content_range=content_range,
                accept_ranges="bytes",
                body=body(),
            )
        finally:
            self.open_streams -= 1

    async def list_songs(self, token: str, *, cursor: str | None, limit: int) -> SongPage:
        await self._enter("list_songs", token=token, cursor=cursor, limit=limit)
        return self.pages.pop(0)

    async def get_song(self, token: str, song_id: str) -> SunoSong:
        await self._enter("get_song", token=token, song_id=song_id)
        if song_id not in self.songs:
            raise SunoSongNotFound
        return self.songs[song_id]

    async def get_analysis(self, token: str, song_id: str) -> SunoAnalysis:
        await self._enter("get_analysis", token=token, song_id=song_id)
        return self.analysis

    async def get_lyrics_alignment(self, token: str, song_id: str) -> SunoAlignment:
        await self._enter("get_lyrics_alignment", token=token, song_id=song_id)
        return self.alignment

    async def request_download(
        self, token: str, song_id: str, *, fmt: DownloadFormat, confirm: bool
    ) -> SunoDownload:
        await self._enter(
            "request_download", token=token, song_id=song_id, fmt=fmt, confirm=confirm
        )
        status = self.download_status
        if self.needs_credit and not confirm:
            status = "requires_credit"
        if status != "ok":
            return SunoDownload(
                status=status,
                url=None,
                expires_at=None,
                format=None,
                credits_remaining=(
                    self.download_credits_remaining if status == "requires_credit" else None
                ),
            )
        return SunoDownload(
            status="ok",
            url=download_url(song_id, fmt),
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
            format=fmt,
        )


@dataclass
class FakeCdn:
    """What the download URL serves, behind the **real** fetcher (``httpx.MockTransport``)."""

    audio: bytes
    audio_by_format: Mapping[str, bytes] = field(default_factory=dict)
    redirect_to: str | None = None
    on_request: Callable[[], Awaitable[None]] | None = None
    requests: list[httpx.Request] = field(default_factory=list)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.on_request is not None:
            await self.on_request()
        if self.redirect_to is not None:
            return httpx.Response(302, headers={"Location": self.redirect_to})
        fmt = request.url.path.rsplit(".", maxsplit=1)[-1]
        return httpx.Response(200, content=self.audio_by_format.get(fmt, self.audio))

    def fetcher(self) -> SunoDownloadFetcher:
        return SunoDownloadFetcher(
            build_suno_http_client(timeout_s=5, transport=httpx.MockTransport(self.handle)),
            host_suffixes=("suno.example",),
        )


@dataclass
class FakeR2:
    """An in-memory R2, as the upload tests use: what was stored and what was deleted."""

    objects: dict[str, bytes] = field(default_factory=dict)
    uploads: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    def storage(self) -> MagicMock:
        storage = MagicMock()

        async def upload(**kwargs: object) -> MagicMock:
            object_id = uuid4()
            key = f"users/{kwargs['user_id']}/uploads/{object_id}.mp3"
            self.objects[key] = kwargs["data"]  # type: ignore[assignment]
            self.uploads.append(key)
            return MagicMock(id=object_id, storage_key=key)

        async def delete(key: str) -> bool:
            self.deleted.append(key)
            self.objects.pop(key, None)
            return True

        storage.upload = AsyncMock(side_effect=upload)
        storage.delete = AsyncMock(side_effect=delete)
        return storage


async def link(
    accounts: ExternalAccountService, user_id: UUID, product_id: str = "synthara", **fields: object
) -> None:
    """Connect ``user_id``'s account with :func:`token_set` defaults overridden by ``fields``."""
    await accounts.link(user_id, product_id, ExternalProvider.SUNO, token_set(**fields))  # type: ignore[arg-type]
