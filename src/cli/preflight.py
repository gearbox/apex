"""Check that this image can start with this environment, without touching anything.

Run by ``deploy/deploy.sh`` in a throwaway container before migrations and before the running
stack is replaced. It repeats the startup checks that need no network: ``Settings``, the legal
documents and the LLM registry.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import msgspec

from src.api.services.legal.errors import LegalDocumentNotFoundError, LegalRegistryError
from src.api.services.legal.registry import (
    MANIFEST_FILENAME,
    LegalDocumentRegistry,
    LegalManifest,
)
from src.core.config import Settings
from src.llm.registry import LlmModelRegistry, LlmRegistryError

RELEASE_LEGAL_DIR: Final = Path("legal")
"""The templates in this image. Production serves filled copies of them from elsewhere."""


def _unpublished(published: LegalDocumentRegistry, settings: Settings) -> list[str]:
    """Name every document version of this release that has no published copy."""
    templates = msgspec.toml.decode(
        (RELEASE_LEGAL_DIR / MANIFEST_FILENAME).read_bytes(), type=LegalManifest
    )
    problems: list[str] = []
    for product in sorted(settings.served_products):
        for doc_type, entries in templates.get(product, {}).items():
            for entry in entries:
                try:
                    published.get(product, doc_type, entry.version)
                except LegalDocumentNotFoundError:
                    problems.append(
                        f"{product}/{doc_type}/{entry.version} is in this release but not in "
                        f"{settings.legal_documents_dir}: publish it first"
                    )
    return problems


def check(settings: Settings) -> list[str]:
    """Return one message per failed check; empty means the API can start."""
    problems: list[str] = []
    try:
        published = LegalDocumentRegistry.load(
            settings.legal_documents_dir,
            products=settings.served_product_configs,
            environment=settings.environment,
            today=datetime.now(UTC).date(),
        )
        problems.extend(_unpublished(published, settings))
    except LegalRegistryError as exc:
        problems.append(str(exc))
    if settings.llm_required:
        try:
            LlmModelRegistry.from_settings(settings)
        except LlmRegistryError as exc:
            problems.append(str(exc))
    return problems


def main() -> int:
    """Print the problems and return the process exit code."""
    problems = check(Settings())
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
