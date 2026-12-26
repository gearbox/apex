"""A GPU can only be rented for a model the product can generate with."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.api.routes.gpu_session import GpuSessionController
from src.api.schemas.gpu_session import AttachDeploymentRequest, StartSessionRequest
from src.core.enums import ModelType
from src.core.product_registry import SYNTHARA_CONFIG

pytestmark = pytest.mark.unit

_ON_DEMAND = [model for model in ModelType if model.value.startswith("aisha-")]


@pytest.mark.parametrize("model", _ON_DEMAND)
async def test_starting_a_session_for_another_products_model_rents_nothing(
    model: ModelType,
) -> None:
    sessions, billing = AsyncMock(), AsyncMock()

    response: Any = await GpuSessionController.start.fn(  # type: ignore[attr-defined]
        MagicMock(),
        current_user_id=uuid4(),
        data=StartSessionRequest(model=model),
        session=AsyncMock(),
        gpu_session_service=sessions,
        billing_service=billing,
        product_id="synthara",
        product_config=SYNTHARA_CONFIG,
    )

    assert response.status_code == 403
    assert response.content.error == "model_not_allowed"
    assert sessions.mock_calls == []
    assert billing.mock_calls == []


@pytest.mark.parametrize("model", _ON_DEMAND)
async def test_attaching_another_products_model_provisions_nothing(model: ModelType) -> None:
    deployments = AsyncMock()

    response: Any = await GpuSessionController.attach_deployment.fn(  # type: ignore[attr-defined]
        MagicMock(),
        current_user_id=uuid4(),
        session_id=uuid4(),
        data=AttachDeploymentRequest(model=model),
        gpu_session_deployment_service=deployments,
        product_id="synthara",
        product_config=SYNTHARA_CONFIG,
    )

    assert response.status_code == 403
    assert response.content.error == "model_not_allowed"
    assert deployments.mock_calls == []
