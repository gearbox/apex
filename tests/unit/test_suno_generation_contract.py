"""The contract lists every ``error_code`` a Suno generation can carry (S2b, prompt §10): a code
added to the enum without its row in studio-contract §18 fails here."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import msgspec
import pytest

from src.api.schemas.studio_suno import SunoGenerationCreate
from src.api.services.suno_generation.payload import SunoPayload
from src.api.services.suno_generation.submit import _request_hash
from src.core.enums import SunoGenerationErrorCode

pytestmark = pytest.mark.unit

_CONTRACT = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "studio-contract.md"
_HEADING = "**`error_code` values** (`SunoGenerationErrorCode`):"


def _listed_codes() -> list[str]:
    """The first column of the ``error_code`` table of §18."""
    _, _, after = _CONTRACT.read_text(encoding="utf-8").partition(_HEADING)
    rows: list[str] = []
    for line in after.lstrip("\n").splitlines():
        if not line.startswith("|"):
            break
        rows.append(line.split("|")[1].strip())
    # The first two rows are the table's header and its separator.
    return [cell.strip("`") for cell in rows[2:]]


def test_the_contract_lists_exactly_the_generation_error_codes() -> None:
    listed = _listed_codes()

    assert sorted(listed) == sorted(code.value for code in SunoGenerationErrorCode)


def test_an_existing_generation_request_hash_is_unchanged_without_controls() -> None:
    track_id = UUID("00000000-0000-4000-8000-000000000001")

    assert _request_hash(track_id, SunoGenerationCreate()) == (
        "cdc6bc2df7794efb890b25f78af4693e05ed324d0a6bed79a167b908bca0fa43"
    )


def test_an_old_generation_payload_decodes_and_reencodes_without_new_fields() -> None:
    old_json = (
        b'{"instrumental":true,"title":"Instrumental","style":"ambient",'
        b'"negative_style":"vocals","model":"v6"}'
    )

    payload = SunoPayload.from_json(msgspec.json.decode(old_json))

    assert msgspec.json.encode(payload) == old_json
