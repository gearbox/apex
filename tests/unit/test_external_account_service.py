"""The connected-account service requires product scope policy at construction."""

from __future__ import annotations

from typing import Any

import pytest

from src.api.services.external_accounts import ExternalAccountService


def test_required_scopes_cannot_be_omitted() -> None:
    constructor: Any = ExternalAccountService

    with pytest.raises(TypeError, match="required_scopes"):
        constructor(None, None, {})
