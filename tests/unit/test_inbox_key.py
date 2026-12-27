"""One inbox has one key, whatever alias the address uses."""

from __future__ import annotations

import pytest

from src.core.inbox_key import inbox_key


@pytest.mark.parametrize(
    "alias",
    [
        "ILKA.moth@gmail.com",
        "ilkamoth+tokens@gmail.com",
        "i.l.k.a.m.o.t.h+2@googlemail.com",
        "  ilkamoth@gmail.com ",
    ],
)
def test_gmail_aliases_share_a_key(alias: str) -> None:
    assert inbox_key(alias) == inbox_key("ilkamoth@gmail.com")


def test_a_tag_is_dropped_everywhere_but_dots_only_at_gmail() -> None:
    plain = inbox_key("ilka.moth@example.com")

    assert inbox_key("ilka.moth+x+y@example.com") == plain
    assert inbox_key("ilkamoth@example.com") != plain


@pytest.mark.parametrize("other", ["ilka@example.org", "moth@example.com", "+ilka@example.com"])
def test_other_inboxes_have_other_keys(other: str) -> None:
    assert inbox_key(other) != inbox_key("ilka@example.com")


def test_the_key_does_not_show_the_address() -> None:
    key = inbox_key("ilka@example.com")

    assert len(key) == 64
    assert "ilka" not in key


@pytest.mark.parametrize("broken", ["", "no-at-sign", "@example.com", "ilka@", "...@gmail.com"])
def test_something_else_than_an_address_is_refused(broken: str) -> None:
    with pytest.raises(ValueError, match="not an email address"):
        inbox_key(broken)
