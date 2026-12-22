"""Check that this image can start with this environment, without touching anything.

Run by ``deploy/deploy.sh`` in a throwaway container before migrations and before the running
stack is replaced. It repeats the startup checks that need no network: ``Settings``, the legal
documents and the LLM registry.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime

from src.api.services.legal.errors import LegalRegistryError
from src.api.services.legal.registry import LegalDocumentRegistry
from src.core.config import Settings
from src.core.product_registry import PRODUCT_REGISTRY
from src.llm.registry import LlmModelRegistry, LlmRegistryError


def check(settings: Settings) -> list[str]:
    """Return one message per failed check; empty means the API can start."""
    problems: list[str] = []
    try:
        LegalDocumentRegistry.load(
            settings.legal_documents_dir,
            products=PRODUCT_REGISTRY.values(),
            environment=settings.environment,
            today=datetime.now(UTC).date(),
        )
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
