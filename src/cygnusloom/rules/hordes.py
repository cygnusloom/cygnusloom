"""Hordes rules compatibility shims.

The rest recovery triggers, site creation, and city routes live in the Hordes JSON definitions.
`create_site` binds the core `create_location` function and `navigate_city` binds the core
`navigate_route` function; the thin wrapper below keeps the old import path working.
"""

from __future__ import annotations

from typing import Any

from cygnusloom.rules import core
from cygnusloom.rules.context import ToolContext


def navigate_city(
    character: str,
    destination: str,
    route: str,
    ctx: ToolContext,
    reason: str = "",
) -> dict[str, Any]:
    """Move by a route from the Hordes travel JSON (compatibility wrapper)."""
    return core.navigate_route(character, destination, route, ctx, reason)
