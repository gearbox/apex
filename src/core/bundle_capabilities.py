"""Capabilities mechanically derived from a bundle's bound workflow."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.core.enums import GenerationType, MediaKind
    from src.core.generation_mode import GenerationModeMeta


@dataclass(frozen=True, slots=True)
class BundleCapabilities:
    """Capabilities mechanically derived from a bound workflow."""

    media: MediaKind
    generation_modes: Mapping[GenerationType, GenerationModeMeta]
    supports_negative_prompt: bool
    writable: frozenset[str]
    max_batch_size: int
