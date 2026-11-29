"""The contract lists every ``error_code`` a Suno generation can carry (S2b, prompt §10): a code
added to the enum without its row in studio-contract §18 fails here."""

from __future__ import annotations

from pathlib import Path

import pytest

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
