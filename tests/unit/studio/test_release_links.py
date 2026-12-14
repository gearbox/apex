"""Pure URL and destination validation for track releases (M3)."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from sqlalchemy import CheckConstraint

from src.core.enums import StudioReleaseDestination
from src.db.models.studio import StudioTrackRelease, _in_list
from src.studio.constraints import RELEASE_URL_MAX
from src.studio.errors import ReleaseInvalid, ReleaseUrlInvalid
from src.studio.release_links import normalize_release_url, validate_release_fields

if TYPE_CHECKING:
    from sqlalchemy import Table


@pytest.mark.parametrize(
    ("destination", "label", "url"),
    [
        (destination, "Archive", "https://example.com/song")
        for destination in StudioReleaseDestination
        if destination not in (StudioReleaseDestination.OTHER, StudioReleaseDestination.OFFLINE)
    ]
    + [(StudioReleaseDestination.OTHER, "Home page", "https://example.com/song")]
    + [(StudioReleaseDestination.OFFLINE, "Local archive", None)],
)
def test_valid_release_fields_are_trimmed(
    destination: StudioReleaseDestination, label: str, url: str | None
) -> None:
    got_label, got_url = validate_release_fields(destination, f"  {label} ", url)
    assert got_label == label
    assert got_url == url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://example.com/path?q=One%2FTwo", "https://example.com/path?q=One%2FTwo"),
        ("https://on.soundcloud.com/short", "https://on.soundcloud.com/short"),
        ("https://youtu.be/id", "https://youtu.be/id"),
    ],
)
def test_normalize_url_preserves_path_and_query(raw: str, expected: str) -> None:
    assert normalize_release_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "https://exa\x00mple.com/song",
        "https://exa\nmple.com/song",
        "https://example.com/pa\tth",
        "https://example.com/a path",
        "https://example.com/path\x7f",
        "https://example.com/path\u202e",
    ],
)
def test_control_and_bidi_characters_are_refused(raw: str) -> None:
    with pytest.raises(ReleaseUrlInvalid):
        normalize_release_url(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "http://example.com/song",
        "https:///song",
        "https://user@example.com/song",
        "https://example.com/song#fragment",
        "https://example.com/song#",
        f"https://example.com/{'x' * 2050}",
        "https://example.com:invalid/song",
        " https://example.com/song ",
    ],
)
def test_invalid_urls_raise_typed_error(raw: str) -> None:
    with pytest.raises(ReleaseUrlInvalid):
        normalize_release_url(raw)


def test_url_length_boundary_is_2048_characters() -> None:
    prefix = "https://example.com/"
    valid = prefix + "x" * (RELEASE_URL_MAX - len(prefix))
    invalid = f"{valid}x"
    assert len(valid) == RELEASE_URL_MAX
    assert normalize_release_url(valid) == valid
    with pytest.raises(ReleaseUrlInvalid):
        normalize_release_url(invalid)


@pytest.mark.parametrize(
    ("destination", "label", "url", "field"),
    [
        (StudioReleaseDestination.OFFLINE, "Local", "https://example.com/song", "url"),
        (StudioReleaseDestination.OTHER, None, "https://example.com/song", "label"),
        (StudioReleaseDestination.OFFLINE, None, None, "label"),
        (StudioReleaseDestination.SPOTIFY, "Spotify", None, "url"),
        (StudioReleaseDestination.SPOTIFY, "  ", "https://example.com/song", "label"),
    ],
)
def test_cross_field_rules_name_the_invalid_field(
    destination: StudioReleaseDestination,
    label: str | None,
    url: str | None,
    field: str,
) -> None:
    with pytest.raises(ReleaseInvalid) as error:
        validate_release_fields(destination, label, url)
    assert error.value.detail == {"field": field}


def test_destination_enum_matches_database_check() -> None:
    release_table = cast("Table", StudioTrackRelease.__table__)
    check = next(
        constraint
        for constraint in release_table.constraints
        if isinstance(constraint, CheckConstraint)
        and constraint.name == "ck_studio_track_releases_destination"
    )
    assert str(check.sqltext) == _in_list("destination", StudioReleaseDestination)
