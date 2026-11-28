"""Third-party APIs.

Every package here is an adapter to one outside service. It imports only the standard library,
its HTTP and decoding libraries and ``src.core``, **never** ``src.studio``, ``src.api``,
``src.db`` or ``src.workers`` (``tests/unit/test_integrations_architecture.py``). The application
code that joins an adapter to the rest of Apex lives in ``src/api/services``.
"""
