"""The MCP client of the current request: the name that it sent in ``initialize``.

``get_project_status`` reads the name to tell the operator which AI tool
asks (``config.tools.tool_of_client``).

WHY a reader that the server registers, and not an import of the server:
the session of the request belongs to the FastMCP instance of
``mcp.server``, and a handler must not import that module (the server
imports the handlers).  WHY not an argument of each handler: the
maintenance tools get no MCP context, and only one of them needs the name.

Without a reader (a handler that a test or a script calls directly), the
client is not known.
"""

from __future__ import annotations

from collections.abc import Callable

_reader: Callable[[], str | None] | None = None


def set_client_name_reader(reader: Callable[[], str | None]) -> None:
    """Register the function that returns ``clientInfo.name`` of the current request, or None."""
    global _reader  # noqa: PLW0603 — one registration at the import of the server
    _reader = reader


def client_name() -> str | None:
    """Return ``clientInfo.name`` of the MCP client of the current request, or None when it is not known."""
    return _reader() if _reader is not None else None
