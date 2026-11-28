"""Suno: a user's own suno.com account, over its REST API ``/v0`` and its OAuth server.

No MCP anywhere. Suno publishes no REST documentation, so every response is decoded into our own
Structs and any unexpected shape fails loud as ``suno_unavailable``; nothing is guessed.
"""
