"""The repository's own ``legal/`` directory loads (the test suite otherwise uses fixtures).

``LegalDocumentRegistry.load`` runs at startup: a manifest hash that does not match its
file, or versions out of order, would stop the API from booting. Nothing else loads the
real directory in CI, so a new document version is checked here.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import msgspec

from src.api.services.legal.registry import (
    MANIFEST_FILENAME,
    LegalDocumentRegistry,
    LegalManifest,
    content_sha256,
)
from src.core.enums import LegalDocumentType, Product
from src.core.product_registry import PRODUCT_REGISTRY

_LEGAL_DIR = Path(__file__).parent.parent.parent / "legal"

# The text of every privacy version. The startup check only proves that a file and the manifest
# agree, and an edit in place changes both; these pins are what says the text itself changed.
_PRIVACY_PINS = {
    (Product.VEX, date(2026, 9, 25)): (
        "edcdcdf48dd1dd9b70ab3c2d6ff3015a82589576462fe232f465930bf6713237"
    ),
    (Product.SYNTHARA, date(2026, 9, 25)): (
        "c1ab0f26cbb9a0543b516cde33456047115d583057a1a9d4daee1fe8dd6f2064"
    ),
    (Product.SYNTHARA, date(2026, 12, 1)): (
        "b623406a33a5026ed2a750617b498427324f854dd63e878cc29df8145c72ef7f"
    ),
    (Product.SYNTHARA, date(2026, 12, 2)): (
        "f41fd5bf13ba52f3c863075a7f72ac13ba1debe204a03bc89bc4f4f891252874"
    ),
    (Product.SYNTHARA, date(2026, 12, 3)): (
        "371de2311878f93a6cc47bda018a094bfcc847ffe72ed56ec5c46be71e451ef3"
    ),
    (Product.SYNTHARA, date(2026, 12, 4)): (
        "92626e5120ed660d36041328b822ec0772aa4f0611708f502b3b5e52d920225f"
    ),
    (Product.SYNTHARA, date(2026, 12, 5)): (
        "10ad2c322710811634404a3af5bf77bf76d0e34598bb9b6f6983bd81d1d7cf4d"
    ),
}


def _load(today: date) -> LegalDocumentRegistry:
    return LegalDocumentRegistry.load(
        _LEGAL_DIR, products=PRODUCT_REGISTRY.values(), environment="test", today=today
    )


def test_published_documents_load_on_every_version_date() -> None:
    for today in (
        date(2026, 9, 25),
        date(2026, 11, 30),
        date(2026, 12, 1),
        date(2026, 12, 2),
        date(2026, 12, 3),
        date(2026, 12, 4),
        date(2026, 12, 5),
    ):
        assert _load(today) is not None


def test_a_privacy_version_that_is_effective_never_changes_its_text() -> None:
    """Published versions are immutable. Every version is pinned, the dormant ones too, so that
    no pin can start to fail on the day its version takes effect; what differs is what a failure
    allows."""
    today = datetime.now(UTC).date()
    registry = _load(today)
    manifest = msgspec.toml.decode(
        (_LEGAL_DIR / MANIFEST_FILENAME).read_bytes(), type=LegalManifest
    )
    declared = {
        (product, entry.version)
        for product, documents in manifest.items()
        for entry in documents.get(LegalDocumentType.PRIVACY, [])
    }
    assert declared == set(_PRIVACY_PINS), "every privacy version is pinned, and none is removed"

    changed = []
    for (product, version), pinned in _PRIVACY_PINS.items():
        text = registry.get(product, LegalDocumentType.PRIVACY, version).content_md
        if content_sha256(text) == pinned:
            continue
        allowed = (
            "it is effective, so immutable: restore it and publish a new dated version"
            if version <= today
            else "it is not effective yet: if the amendment is meant, update its pin, and merge "
            "and deploy before that date"
        )
        changed.append(f"{product.value} privacy {version} changed; {allowed}")
    assert changed == []


def test_synthara_privacy_names_alibaba_cloud_from_2026_12_01() -> None:
    before = _load(date(2026, 11, 30)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 11, 30)
    )
    after = _load(date(2026, 12, 1)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 1)
    )

    assert before.version == date(2026, 9, 25)
    assert "Alibaba Cloud" not in before.content_md
    assert after.version == date(2026, 12, 1)
    assert "Alibaba Cloud (Singapore) Private Limited" in after.content_md
    assert "Studio content" in after.content_md


_REFERENCES_ROW = (
    "| Uploaded Inputs and Outputs used as Studio references | For as long as a Studio item "
    "(such as a cast member) uses them; the period above starts again when the last such use "
    "is removed |"
)


def test_synthara_privacy_keeps_assets_that_studio_items_use_from_2026_12_02() -> None:
    before = _load(date(2026, 12, 1)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 1)
    )
    after = _load(date(2026, 12, 2)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 2)
    )

    assert before.version == date(2026, 12, 1)
    assert _REFERENCES_ROW not in before.content_md
    assert after.version == date(2026, 12, 2)
    assert _REFERENCES_ROW in after.content_md
    assert after.requires_reacceptance is False  # synthara requires no acceptance


_INPUTS_BEFORE = "- **Inputs:** text prompts, and images or videos you upload."
_INPUTS_AFTER = "- **Inputs:** text prompts, and images, videos or audio files you upload."
_NO_AUDIO_FINGERPRINTS = (
    "We do not compute perceptual hashes or other fingerprints from audio files."
)


def test_synthara_privacy_names_audio_uploads_from_2026_12_02() -> None:
    """S2a-12: ``2026-12-02`` is amended in place (it is dormant until its date, so no one can
    have accepted it); the earlier version keeps the old text."""
    before = _load(date(2026, 12, 1)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 1)
    )
    after = _load(date(2026, 12, 2)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 2)
    )

    assert before.version == date(2026, 12, 1)
    assert _INPUTS_BEFORE in before.content_md
    assert _INPUTS_AFTER not in before.content_md
    assert _NO_AUDIO_FINGERPRINTS not in before.content_md
    assert after.version == date(2026, 12, 2)
    assert _INPUTS_AFTER in after.content_md
    assert _INPUTS_BEFORE not in after.content_md
    assert _NO_AUDIO_FINGERPRINTS in after.content_md


def test_the_audio_sentence_is_its_own_paragraph_after_the_fingerprints_paragraph() -> None:
    after = _load(date(2026, 12, 2)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 2)
    )
    paragraphs = after.content_md.split("\n\n")
    fingerprints = next(
        i for i, text in enumerate(paragraphs) if text.startswith("### 2.3. Content fingerprints")
    )
    assert "Perceptual hashes of uploaded files and Outputs." in paragraphs[fingerprints]
    assert paragraphs[fingerprints + 1] == _NO_AUDIO_FINGERPRINTS


_SUNO_TOKENS = (
    "If you connect your own Suno account (optional), we also store the access tokens Suno issues"
    " to us for that connection, in encrypted form, together with the permissions you granted and"
    " whether the connection still works. We do not request or store your Suno profile."
)
_SUNO_SONGS = (
    "- **Songs imported from Suno:** if you import a song from your connected Suno account into"
    " Studio, its audio file and its Suno identifier and, depending on what you choose to import,"
    " its title, lyrics, style description, and lyric timing."
)
_SUNO_RECIPIENT = (
    "| Suno, Inc. | Optional connected service, used only if you connect your own Suno account;"
    " an independent controller | The sign-in and permission exchange, and requests to list your"
    " Suno library and to read or download your songs. We do not send Suno your Content | USA |"
)
_SUNO_NOTE = (
    "**Note on Suno.** Connecting a Suno account is optional. You sign in and grant access on"
    " Suno's own pages, where Suno handles your data under its own terms and privacy policy."
    " While your account is connected, we ask Suno for your library list to show it to you, and"
    " we do not store that list; any cover images shown with it are loaded by your browser"
    " directly from Suno. You can disconnect Suno in the Service at any time: we then delete the"
    " stored tokens and ask Suno to revoke them. Closing your Account also disconnects it."
    " Disconnecting does not delete songs you have already imported; they are kept like your"
    " other Content (see Section 9)."
)
_SUNO_RETENTION = (
    "| Suno connection (encrypted tokens and permissions) | Until you disconnect Suno or close"
    " your Account, whatever the period above |"
)
_SUNO_LINES = (_SUNO_TOKENS, _SUNO_SONGS, _SUNO_RECIPIENT, _SUNO_NOTE, _SUNO_RETENTION)


def test_synthara_privacy_describes_the_optional_suno_connection_from_2026_12_02() -> None:
    """SL-9: amended in place while dormant, like the audio wording above."""
    before = _load(date(2026, 12, 1)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 1)
    )
    after = _load(date(2026, 12, 2)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 2)
    )

    assert "Suno" not in before.content_md
    published = after.content_md.splitlines()
    assert [line for line in _SUNO_LINES if line not in published] == []
    assert after.requires_reacceptance is False


def test_the_suno_wording_leaves_no_placeholder_or_drafting_note() -> None:
    # Production startup refuses both. The file's older ones are for the operator to fill in;
    # this change must not add to them.
    assert [line for line in _SUNO_LINES if "[" in line or "DRAFTING NOTE" in line] == []


def test_vex_documents_do_not_mention_suno() -> None:
    registry = _load(date(2026, 12, 2))
    mentions = [
        doc_type
        for doc_type in LegalDocumentType
        if "Suno" in registry.current(Product.VEX, doc_type, today=date(2026, 12, 2)).content_md
    ]

    assert mentions == []


def test_the_new_version_differs_from_the_previous_one_by_the_documented_changes_only() -> None:
    previous = _load(date(2026, 12, 1)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 1)
    )
    current = _load(date(2026, 12, 2)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 2)
    )

    previous_lines = previous.content_md.splitlines()
    current_lines = current.content_md.splitlines()

    # The retention row (S1-P3), the audio wording (S2a) and the Suno connection (SL-9):
    # nothing else changed.
    assert [line for line in current_lines if line not in previous_lines] == [
        _SUNO_TOKENS,
        _INPUTS_AFTER,
        _SUNO_SONGS,
        _NO_AUDIO_FINGERPRINTS,
        _SUNO_RECIPIENT,
        _SUNO_NOTE,
        _SUNO_RETENTION,
        _REFERENCES_ROW,
    ]
    assert [line for line in previous_lines if line not in current_lines] == [_INPUTS_BEFORE]
    outputs = next(i for i, line in enumerate(current_lines) if line.startswith("| Outputs |"))
    assert current_lines[outputs + 1] == _REFERENCES_ROW  # directly after the Outputs row


def test_the_published_synthara_versions_are_untouched_and_vex_is_not_changed() -> None:
    # Published versions are immutable: the earlier files still carry their pinned hashes (the
    # registry would refuse to load otherwise) and the vex documents were not touched.
    registry = _load(date(2026, 12, 2))
    assert registry.current(
        Product.VEX, LegalDocumentType.PRIVACY, today=date(2026, 12, 2)
    ).version == date(2026, 9, 25)
    old = registry.current(Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 11, 30))
    assert old.version == date(2026, 9, 25)


_SENT_WHEN_GENERATING = (
    "Only when you ask us to generate songs, the title, style tags, styles to avoid and lyrics you"
    " chose are sent to **your own** Suno account"
)
_KEPT_SONGS = "Songs you keep are stored in your library (see Section 9)."


def test_synthara_privacy_describes_generating_with_suno_from_2026_12_03() -> None:
    """SG-12: the text a generation sends to the user's own Suno account is named."""
    before = _load(date(2026, 12, 2)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 2)
    )
    after = _load(date(2026, 12, 3)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 3)
    )

    assert _SENT_WHEN_GENERATING not in before.content_md
    assert after.version == date(2026, 12, 3)
    assert _SENT_WHEN_GENERATING in after.content_md
    assert _KEPT_SONGS in after.content_md
    # the old promise would now be untrue
    assert "We do not send Suno your Content" not in after.content_md
    assert after.requires_reacceptance is False


def test_the_generation_version_changes_only_the_documented_lines() -> None:
    previous = _load(date(2026, 12, 2)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 2)
    )
    current = _load(date(2026, 12, 3)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 3)
    )
    previous_lines = previous.content_md.splitlines()
    current_lines = current.content_md.splitlines()

    added = [line for line in current_lines if line not in previous_lines]
    removed = [line for line in previous_lines if line not in current_lines]

    assert [line.split(" ", 3)[:3] for line in added] == [
        ["1.3.", "[EU", "representative"],
        ["-", "**Studio", "content:**"],
        ["-", "**Songs", "you"],
        ["|", "Suno,", "Inc."],
        ["**Note", "on", "generating"],
    ]
    assert len(removed) == 3  # line 1.3, the Studio content bullet and the Suno row
    # no drafting note, and nothing the new lines add is a placeholder; the older bracket
    # placeholders stay for the operator (production startup refuses them, as before)
    assert "DRAFTING NOTE" not in current.content_md
    assert [line for line in added[1:] if "[" in line] == []


def test_synthara_privacy_discloses_director_cast_text_from_2026_12_04() -> None:
    effective = date(2026, 12, 4)
    policy = _load(effective).current(Product.SYNTHARA, LegalDocumentType.PRIVACY, today=effective)

    assert policy.version == effective
    assert "cast names, descriptions, appearance notes" in policy.content_md
    assert "The storyboard director receives cast text only." in policy.content_md
    assert policy.requires_reacceptance is False


_TAKES_DISCLOSURE = (
    "When you render a shot of a storyboard as a video take, the prompt for that shot (generated"
    " from the storyboard, or written or edited by you) and the reference images of the cast"
    " members that appear in the shot, which are images you uploaded or generated and added to a"
    " cast member, are sent to Alibaba Cloud Model Studio, which generates the video. No other"
    " Studio content is sent for a take."
)
_TAKES_RETENTION = (
    "| Studio takes (videos rendered from a storyboard shot) | Like Outputs: [X days] or until you"
    " delete them, whichever is earlier; a take you pick for a shot is kept for as long as it is"
    " picked, and the period starts again when it is no longer picked |"
)


def test_synthara_privacy_discloses_shot_takes_from_2026_12_05() -> None:
    """S4b: the 12-04 text says the director gets cast text only and never says that reference
    images go to the video provider, so takes need a version of their own; no acceptance is
    forced (synthara requires none), and the earlier version keeps its text."""
    before = _load(date(2026, 12, 4)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 4)
    )
    after = _load(date(2026, 12, 5)).current(
        Product.SYNTHARA, LegalDocumentType.PRIVACY, today=date(2026, 12, 5)
    )

    assert before.version == date(2026, 12, 4)
    assert _TAKES_DISCLOSURE not in before.content_md
    assert _TAKES_RETENTION not in before.content_md
    assert after.version == date(2026, 12, 5)
    assert _TAKES_DISCLOSURE in after.content_md
    assert _TAKES_RETENTION in after.content_md
    # the director's cast-text-only statement stays true and stays said
    assert "The storyboard director receives cast text only." in after.content_md
    assert after.requires_reacceptance is False
