"""Hash determinism and sensitivity (the basis of natural idempotency)."""

from __future__ import annotations

import unicodedata
from uuid import UUID

import msgspec
import pytest

from src.core.enums import StudioDocumentKind as D
from src.studio.documents import SunoControls, SunoPlanOptions
from src.studio.validation import content_hash, normalize_lyrics, normalize_plan, to_content
from tests.studio_support import make_lyrics, make_plan, make_section

pytestmark = pytest.mark.unit

PLAN_A = UUID("00000000-0000-7000-8000-00000000000a")
PLAN_B = UUID("00000000-0000-7000-8000-00000000000b")


def test_hash_is_deterministic_hex_sha256() -> None:
    plan = normalize_plan(make_plan(title="T"))
    digest = content_hash(D.PLAN, None, plan)
    assert digest == content_hash(D.PLAN, None, plan)
    assert len(digest) == 64
    int(digest, 16)


def test_whitespace_variants_hash_identically_after_normalization() -> None:
    section = make_section()
    a = normalize_plan(make_plan(section, title="a  b", tags=("x  y",)))
    b = normalize_plan(make_plan(section, title=" a b ", tags=("x y",)))
    assert a == b
    assert content_hash(D.PLAN, None, a) == content_hash(D.PLAN, None, b)
    assert to_content(a) == to_content(b)


def test_nfc_and_nfd_hash_identically_after_normalization() -> None:
    section = make_section()
    composed = normalize_plan(make_plan(section, title="Café"))
    decomposed = normalize_plan(make_plan(section, title=unicodedata.normalize("NFD", "Café")))
    assert content_hash(D.PLAN, None, composed) == content_hash(D.PLAN, None, decomposed)


def test_content_changes_the_hash() -> None:
    section = make_section()
    a = normalize_plan(make_plan(section, title="a"))
    b = normalize_plan(make_plan(section, title="b"))
    assert content_hash(D.PLAN, None, a) != content_hash(D.PLAN, None, b)


def test_same_lyrics_on_a_different_plan_base_is_a_different_version() -> None:
    section = make_section()
    plan = normalize_plan(make_plan(section))
    lyrics = normalize_lyrics(make_lyrics((section.id, ["la"])), plan)
    assert content_hash(D.LYRICS, PLAN_A, lyrics) != content_hash(D.LYRICS, PLAN_B, lyrics)


def test_kind_changes_the_hash() -> None:
    plan = normalize_plan(make_plan())
    assert content_hash(D.PLAN, None, plan) != content_hash(D.LYRICS, None, plan)


def test_stored_content_is_json_builtins() -> None:
    section = make_section()
    content = to_content(normalize_plan(make_plan(section)))
    assert content["sections"][0]["id"] == str(section.id)  # type: ignore[index]
    assert content["sections"][0]["kind"] == "verse"  # type: ignore[index]


def test_suno_controls_are_rounded_before_the_plan_is_hashed() -> None:
    base = make_plan(title="Suno")
    precise = normalize_plan(
        msgspec.structs.replace(
            base,
            suno=SunoPlanOptions(controls=SunoControls(weirdness=0.6300000001)),
        )
    )
    rounded = normalize_plan(
        msgspec.structs.replace(base, suno=SunoPlanOptions(controls=SunoControls(weirdness=0.63)))
    )
    assert precise.suno is not None
    assert precise.suno.controls.weirdness == 0.63
    assert content_hash(D.PLAN, None, precise) == content_hash(D.PLAN, None, rounded)


def test_negative_zero_and_zero_suno_controls_hash_identically() -> None:
    base = make_plan(title="Suno")
    negative_zero = normalize_plan(
        msgspec.structs.replace(
            base,
            suno=SunoPlanOptions(controls=SunoControls(weirdness=-0.0)),
        )
    )
    zero = normalize_plan(
        msgspec.structs.replace(
            base,
            suno=SunoPlanOptions(controls=SunoControls(weirdness=0.0)),
        )
    )

    assert negative_zero.suno is not None
    assert negative_zero.suno.controls.weirdness == 0.0
    assert repr(negative_zero.suno.controls.weirdness) == "0.0"
    assert content_hash(D.PLAN, None, negative_zero) == content_hash(D.PLAN, None, zero)


def test_an_all_empty_suno_block_normalizes_to_null() -> None:
    base = make_plan(title="Suno")
    normalized = normalize_plan(
        msgspec.structs.replace(base, suno=SunoPlanOptions(controls=SunoControls()))
    )
    assert normalized.suno is None
