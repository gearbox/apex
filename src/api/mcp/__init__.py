"""The MCP endpoint: its plugin, its bearer guard and its tools.

``/mcp`` is served by ``litestar-mcp``. A tool is an ordinary route handler that only MCP
dispatch can reach; it is registered in :mod:`src.api.mcp.tools` and nowhere else.
"""
