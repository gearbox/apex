"""The repository's own ``legal/`` directory: immutability, and that the text states the facts.

``LegalDocumentRegistry.load`` runs at startup, so a manifest hash that does not match its file,
or versions out of order, would stop the API from booting. The synthara files are templates:
production serves copies with the operator's identity filled in.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path

import msgspec
import pytest

from src.api.services.gpu_session.service import _MIN_BILLABLE_MINUTES
from src.api.services.legal.registry import (
    MANIFEST_FILENAME,
    LegalDocumentRegistry,
    LegalManifest,
    _hygiene_findings,
    content_sha256,
)
from src.core.config import Settings
from src.core.enums import LegalDocumentType, Product
from src.core.product_registry import PRODUCT_REGISTRY

pytestmark = pytest.mark.unit

_LEGAL_DIR = Path(__file__).parent.parent.parent / "legal"

# The startup check only proves that a file and the manifest agree, and an edit in place changes
# both; these pins are what says the text itself changed.
_PINS = {
    (Product.VEX, LegalDocumentType.TERMS, date(2026, 9, 25)): (
        "75e1ae4a9f99bbec42164d9186a999c5e217ef176f0080ebee1be0048febf4fd"
    ),
    (Product.VEX, LegalDocumentType.PRIVACY, date(2026, 9, 25)): (
        "edcdcdf48dd1dd9b70ab3c2d6ff3015a82589576462fe232f465930bf6713237"
    ),
    (Product.VEX, LegalDocumentType.SENSITIVE_DATA_CONSENT, date(2026, 9, 25)): (
        "7524f644ef3dab7dac2e7e39389d0c3f875e335ea1f38ff65809824d97861011"
    ),
    (Product.SYNTHARA, LegalDocumentType.TERMS, date(2026, 12, 25)): (
        "4a47aba03212b2bd51a6e97fad18fdd32602262c48463863f49eaec6a80f27d0"
    ),
    (Product.SYNTHARA, LegalDocumentType.PRIVACY, date(2026, 12, 25)): (
        "24998035bf0085a0e5060ec408c369d7c48a78fe03964bada74753b4898ae678"
    ),
}

# What tools/publish_legal.py in apex-secrets fills in. Anything else in brackets is a mistake.
_TEMPLATE_FIELDS = {"[OPERATOR NAME]", "[MB]", "[PIB]", "[ADDRESS]", "[HOSTING COUNTRY]"}

_SYNTHARA_TYPES = (LegalDocumentType.TERMS, LegalDocumentType.PRIVACY)


def _load(today: date) -> LegalDocumentRegistry:
    return LegalDocumentRegistry.load(
        _LEGAL_DIR, products=PRODUCT_REGISTRY.values(), environment="test", today=today
    )


def _synthara(doc_type: LegalDocumentType) -> str:
    today = datetime.now(UTC).date()
    return _load(today).current(Product.SYNTHARA, doc_type, today=today).content_md


def test_a_published_version_never_changes_its_text() -> None:
    today = datetime.now(UTC).date()
    registry = _load(today)
    manifest = msgspec.toml.decode(
        (_LEGAL_DIR / MANIFEST_FILENAME).read_bytes(), type=LegalManifest
    )
    declared = {
        (product, doc_type, entry.version)
        for product, documents in manifest.items()
        for doc_type, entries in documents.items()
        for entry in entries
    }
    assert declared == set(_PINS), "every version is pinned, and none is removed"

    changed = [
        f"{product.value} {doc_type.value} {version}: publish a new dated version instead"
        for (product, doc_type, version), pinned in _PINS.items()
        if content_sha256(registry.get(product, doc_type, version).content_md) != pinned
    ]
    assert changed == []


@pytest.mark.parametrize("doc_type", _SYNTHARA_TYPES)
def test_synthara_templates_leave_only_the_operator_fields_open(
    doc_type: LegalDocumentType,
) -> None:
    today = datetime.now(UTC).date()
    document = _load(today).current(Product.SYNTHARA, doc_type, today=today)

    open_fields = {text for _line, text in _hygiene_findings(document)}

    assert "[OPERATOR NAME]" in open_fields
    assert open_fields <= _TEMPLATE_FIELDS


@pytest.mark.parametrize("doc_type", _SYNTHARA_TYPES)
def test_synthara_documents_carry_nothing_over_from_vex(doc_type: LegalDocumentType) -> None:
    text = _synthara(doc_type).casefold()

    leftovers = ("vex", "sexual orientation", "sex life or", "cryptocurrency")
    assert [word for word in leftovers if word in text] == []


def test_synthara_privacy_states_the_configured_periods() -> None:
    text = _synthara(LegalDocumentType.PRIVACY)
    defaults = {name: field.default for name, field in Settings.model_fields.items()}

    rows = {
        cells[1].strip(): cells[2].strip()
        for line in text.splitlines()
        if line.startswith("|") and len(cells := line.split("|")) == 4
    }

    assert rows["Outputs"].startswith(f"{defaults['retention_days']} days after")
    assert rows["Uploaded Inputs"].startswith(f"{defaults['retention_days']} days after")
    assert (
        f"normally {defaults['jwt_refresh_token_expire_days']} days"
        in rows["Sign-in and session records"]
    )
    assert (
        f"{defaults['mcp_revoked_grant_retention_days']} days longer"
        in rows["Access of external applications"]
    )


def test_synthara_privacy_names_every_recipient() -> None:
    recipients = re.findall(r"^\| ([^|]+?) \|", _synthara(LegalDocumentType.PRIVACY), re.MULTILINE)

    for name in (
        "OVHcloud",
        "Cloudflare, Inc.",
        "SpaceX Super Intelligence LLC (Grok models; formerly xAI)",
        "Alibaba Cloud (Singapore) Private Limited (Alibaba Cloud Model Studio)",
        "Vast.ai and independent GPU hosts on its marketplace",
        "Plus Five Five, Inc. (Resend)",
        "Google",
        "Suno, Inc.",
        "External applications you connect",
        "Telegram",
    ):
        assert name in recipients


def test_synthara_privacy_discloses_what_studio_sends_out() -> None:
    text = _synthara(LegalDocumentType.PRIVACY)

    assert "The storyboard director receives cast text only." in text
    assert "are sent to Alibaba Cloud Model Studio, which generates the video." in text
    assert "are sent to **your own** Suno account" in text
    assert "We do not compute perceptual hashes or other fingerprints from audio files." in text


def test_synthara_documents_state_the_gpu_billing_floor() -> None:
    assert _MIN_BILLABLE_MINUTES == 5
    assert "a minimum of five (5) minutes per session" in _synthara(LegalDocumentType.TERMS)


def test_vex_documents_do_not_mention_suno() -> None:
    today = datetime.now(UTC).date()
    registry = _load(today)
    assert [
        doc_type
        for doc_type in LegalDocumentType
        if "Suno" in registry.current(Product.VEX, doc_type, today=today).content_md
    ] == []
