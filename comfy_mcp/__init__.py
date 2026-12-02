"""ComfyUI MCP: drive a ComfyUI server over its HTTP API.

The server is a small stdio JSON-RPC process with no third-party dependencies,
so it starts instantly from OpenCode. It knows how to introspect node types,
turn a UI workflow (or a server-side template) into the API prompt format that
`POST /prompt` expects, queue work, wait for it, and pull the results down.
"""

from __future__ import annotations

__version__ = "1.0.0"

__all__ = ["client", "graph", "server"]
