"""Response format values shared by the Grok API adapter."""

from enum import StrEnum


class ResponseImageFormat(StrEnum):
    """Image formats for API responses."""

    URL = "url"
    BASE64 = "base64"
