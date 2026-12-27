"""Sign-up bonus doubles for tests about something else."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, create_autospec

from src.api.services.signup_bonus import SignupBonusService


def no_signup_bonus() -> SignupBonusService:
    """A service of a product that gives no bonus."""
    double = create_autospec(SignupBonusService, instance=True, spec_set=True)
    double.grant = AsyncMock(return_value=None)
    return cast("SignupBonusService", double)
