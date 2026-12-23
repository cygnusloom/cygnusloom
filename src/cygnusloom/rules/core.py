"""Python side of the core rule set. Its JSON names these functions."""

from __future__ import annotations

from typing import Any

from cygnusloom.rules.context import ToolContext, brief
from cygnusloom.services.common import InvalidInput


async def create_location(
    name: str,
    description: str,
    ctx: ToolContext,
    discovered: bool = False,
    x: float | None = None,
    y: float | None = None,
    force: bool = False,
    parent: str | None = None,
    icon: str | None = None,
    summary: str | None = None,
    majority_species: str | None = None,
    site_type: str | None = None,
) -> dict[str, Any]:
    if ctx.check_new_location is not None:
        await ctx.check_new_location(name)
    return ctx.world.create_location(
        name,
        description,
        discovered=discovered,
        x=x,
        y=y,
        force=force,
        parent=parent,
        icon=icon,
        summary=summary,
        majority_species=majority_species,
        site_type=site_type,
    )


def navigate_route(
    character: str,
    destination: str,
    route: str,
    ctx: ToolContext,
    reason: str = "",
) -> dict[str, Any]:
    """Move by a route defined in the rule set's travel JSON. The route may advance a clock,
    add noise, and roll an event table after the move. Returns the move and the triggered
    effects, using the route's configured result keys when it names them."""
    travel = getattr(ctx.world, "travel_modes", None)
    routes = getattr(travel, "routes", {}) if travel is not None else {}
    chosen = route.strip().lower().replace("_", "-").replace(" ", "-")
    if not chosen:
        raise InvalidInput("name a route to travel by")
    if chosen not in routes:
        listing = ", ".join(sorted(routes)) or "none"
        raise InvalidInput(f"there is no route named {route!r}; choose one of {listing}")
    selected = routes[chosen]
    moved = ctx.world.move_actor(character, location=destination)
    if str(moved.get("note", "")).startswith(f"{character}"):
        result: dict[str, Any] = {"moved": moved, "route": chosen}
        if selected.clock:
            result[selected.clock_key or "clock"] = None
        if selected.event_table:
            result[selected.event_key or "event"] = None
        return result
    when = reason.strip() or f"crossing by the {chosen.replace('-', ' ')}"
    result = {"moved": moved, "route": chosen, "route_note": selected.note}
    if selected.clock and selected.clock_delta:
        result[selected.clock_key or "clock"] = ctx.world.advance_clock(
            selected.clock, selected.clock_delta, when
        )
    if selected.noise:
        result["noise"] = ctx.world.advance_noise(selected.noise, when)
    if selected.event_table:
        try:
            rolled = ctx.world.roll_tables([selected.event_table])
        except InvalidInput:
            rolled = None
        if rolled is not None and rolled.get("rolls"):
            result[selected.event_key or "event"] = rolled["rolls"][0]
    return result


def lookup_rule(rule: str, ctx: ToolContext) -> dict[str, str]:
    text = ctx.rules.get(rule)
    if text is None:
        return {"error": f"no rule {rule!r}; the rules are {', '.join(ctx.rules)}"}
    return {"rule": rule, "text": text}


def list_lookups(ctx: ToolContext) -> dict[str, Any]:
    index = ctx.world.lookup_index()
    return {
        "tools": [{"tool": name, "brief": text} for name, text in ctx.lookup_tools.items()],
        "rules": [{"rule": name, "brief": brief(text)} for name, text in ctx.rules.items()],
        "locations": index["locations"],
        "npcs": index["npcs"],
    }


async def speak(
    npc: str, intent: str, ctx: ToolContext, replace: bool = False, force: bool = False
) -> dict[str, str]:
    profile = ctx.world.speaker_profile(npc)
    if not force and not ctx.world.speaker_at_player(npc):
        return {
            "speaker": npc,
            "status": "dialogue not queued",
            "warning": (
                f"{npc} is not at the player character's location, so nothing was written. "
                "If they are speaking from elsewhere, such as over a wall or by message, call "
                "speak again with force true; the narration will show where they are speaking from."
            ),
        }
    await ctx.speak(npc, profile, intent, replace)
    return {"speaker": npc, "status": "dialogue queued for the narration"}


def ooc(ctx: ToolContext, no_narration: bool = False) -> dict[str, str]:
    ctx.ooc(not no_narration)
    if no_narration:
        status = (
            "your next reply goes to the player directly, and the story is not narrated after it"
        )
    else:
        status = "your next reply goes to the player directly, and the story is narrated after it"
    return {"status": status}


def refuse_action(action: str, reason: str, ctx: ToolContext) -> dict[str, Any]:
    """Refuse an action that cannot happen as stated, leaving it entirely undone."""
    return ctx.world.refuse_action(action, reason, read_only=tuple(ctx.lookup_tools))
