"""Shared examples for the Suno section-header grammar tests."""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

from src.core.enums import StudioSectionKind as K


class HeaderCase(NamedTuple):
    header: str
    name: str
    resolved_kind: K | None
    split_descriptors: tuple[str, ...]
    kind: K
    label: str | None
    descriptors: tuple[str, ...]
    instrumental: bool
    warning: str | None


HEADER_CASES = (
    HeaderCase(
        "[Chorus: soft, airy]",
        "Chorus",
        K.CHORUS,
        ("soft", "airy"),
        K.CHORUS,
        None,
        ("soft", "airy"),
        False,
        None,
    ),
    HeaderCase(
        "[Chorus - soft, airy]",
        "Chorus",
        K.CHORUS,
        ("soft", "airy"),
        K.CHORUS,
        None,
        ("soft", "airy"),
        False,
        None,
    ),
    HeaderCase(
        "[Chorus \N{EN DASH} soft]",
        "Chorus",
        K.CHORUS,
        ("soft",),
        K.CHORUS,
        None,
        ("soft",),
        False,
        None,
    ),
    HeaderCase(
        "[Chorus \N{EM DASH} soft]",
        "Chorus",
        K.CHORUS,
        ("soft",),
        K.CHORUS,
        None,
        ("soft",),
        False,
        None,
    ),
    HeaderCase(
        "[Chorus | soft]",
        "Chorus",
        K.CHORUS,
        ("soft",),
        K.CHORUS,
        None,
        ("soft",),
        False,
        None,
    ),
    HeaderCase(
        "[Chorus|soft]",
        "Chorus",
        K.CHORUS,
        ("soft",),
        K.CHORUS,
        None,
        ("soft",),
        False,
        None,
    ),
    HeaderCase(
        "[Pre-Chorus - lift]",
        "Pre-Chorus",
        K.PRE_CHORUS,
        ("lift",),
        K.PRE_CHORUS,
        None,
        ("lift",),
        False,
        None,
    ),
    HeaderCase(
        "[Verse 1 - x: y]",
        "Verse 1",
        K.VERSE,
        ("x: y",),
        K.VERSE,
        None,
        ("x: y",),
        False,
        None,
    ),
    HeaderCase(
        "[Final Chorus - restrained]",
        "Final Chorus",
        K.CHORUS,
        ("restrained",),
        K.CHORUS,
        "Final Chorus",
        ("restrained",),
        False,
        None,
    ),
    HeaderCase(
        "[Last Verse 2]",
        "Last Verse 2",
        K.VERSE,
        (),
        K.VERSE,
        "Last Verse 2",
        (),
        False,
        None,
    ),
    HeaderCase(
        "[Chorus-soft]",
        "Chorus-soft",
        None,
        (),
        K.INTERLUDE,
        "Chorus-soft",
        (),
        False,
        "unknown_section_name",
    ),
    HeaderCase(
        "[Spoken word intro with heavy reverb, distant crowd noise, rain]",
        "Spoken word intro with heavy reverb, distant crowd noise, rain",
        None,
        (),
        K.INTERLUDE,
        None,
        (
            "Spoken word intro with heavy reverb",
            "distant crowd noise",
            "rain",
        ),
        False,
        "section_header_as_descriptors",
    ),
    HeaderCase(
        "[Drop - instrumental, riser]",
        "Drop",
        K.DROP,
        ("instrumental", "riser"),
        K.DROP,
        None,
        ("riser",),
        True,
        None,
    ),
)


SUNO_HEADER_SEPARATORS_LYRICS = (
    (Path(__file__).resolve().parent / "fixtures/suno/header_separators.lyrics.txt")
    .read_text(encoding="utf-8")
    .rstrip("\n")
)
