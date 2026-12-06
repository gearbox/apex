"""The Suno request body of one generation, exactly as frozen when it was accepted (SG-10).

One definition of its shape: the request side builds it, the worker sends it unchanged (so a retry
under the same idempotency key is the same request), and the reads take ``model`` /
``vocal_gender`` / ``voice_id`` back from it. It holds the user's text, so its ``repr`` shows none
of it, and the stored row is never logged or returned.
"""

from __future__ import annotations

from collections.abc import Mapping  # noqa: TC003 - msgspec resolves annotations at runtime
from typing import Literal

import msgspec

__all__ = ["SunoPayload", "SunoPayloadControls"]


class SunoPayloadControls(msgspec.Struct, kw_only=True, frozen=True, omit_defaults=True):
    """The controls explicitly sent for this generation, if any."""

    weirdness: float | None = None
    style_influence: float | None = None
    variety: int | None = None


class SunoPayload(msgspec.Struct, kw_only=True, frozen=True, omit_defaults=True):
    """A field with no value is left out (``omit_defaults``): Suno treats a present field as set."""

    instrumental: bool
    title: str | None = None
    style: str | None = None
    negative_style: str | None = None
    lyrics: str | None = None
    """Absent for an instrumental song."""
    model: str | None = None
    vocal_gender: Literal["male", "female"] | None = None
    voice_id: str | None = None
    controls: SunoPayloadControls | None = None

    def __repr__(self) -> str:
        return f"SunoPayload(instrumental={self.instrumental})"

    def to_json(self) -> dict[str, object]:
        """The JSON stored in ``studio_suno_generations.payload``."""
        fields: dict[str, object] = msgspec.to_builtins(self)
        return fields

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> SunoPayload:
        """The stored payload, decoded strictly.

        Raises:
            msgspec.ValidationError: The row holds something this code never writes.
        """
        return msgspec.convert(value, cls)
