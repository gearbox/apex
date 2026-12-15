"""Shared OpenAPI response descriptions for Studio artwork writes."""

from litestar.openapi.datastructures import ResponseSpec

from src.api.schemas.errors import ErrorEnvelope

ARTWORK_ERRORS = {
    404: ResponseSpec(
        data_container=ErrorEnvelope,
        description="not_found or asset_not_found.",
    ),
    422: ResponseSpec(
        data_container=ErrorEnvelope,
        description="document_invalid, asset_not_eligible or artwork_not_eligible.",
    ),
}
