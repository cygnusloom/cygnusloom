"""The dungeon cycle and reaction rolls. They log their results and never move the clock."""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from sqlmodel import Session

from cygnusloom.content.definitions import ContentError, required_text
from cygnusloom.content.library import ClockRules, DiceTable, Hooks, InventoryRules, RuleSet
from cygnusloom.rules.dice import roll_total
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    CampaignState,
    DungeonEventRolled,
    ReactionRolled,
    load_state,
    record,
)
from cygnusloom.services.world_support import _charge_travel

if TYPE_CHECKING:
    from cygnusloom.content.character import CharacterSpec


@dataclass(frozen=True)
class DungeonRules:
    event_table: str | None
    reaction_table: str | None
    triggers: tuple[str, ...]
    notes: Mapping[str, str]
    # Minutes one dungeon cycle takes, or 0 when the rule set's cycles do not move the clock.
    turn_minutes: int = 0
    # Timer labels that count as light, such as a torch or lantern.
    light_items: tuple[str, ...] = ()
    # Whether running out of light in the dungeon panics the party.
    panics_without_light: bool = False


def configure_dungeon(
    data: Mapping[str, Any], _character: CharacterSpec, label: str
) -> DungeonRules:
    """Validate a ruleset's dungeon event and reaction settings."""
    unknown = set(data) - {
        "type",
        "id",
        "python_module",
        "configure",
        "event_table",
        "reaction_table",
        "triggers",
        "notes",
        "turn_minutes",
        "light_items",
        "panics_without_light",
    }
    if unknown:
        raise ContentError(f"{label}: unknown settings {sorted(unknown)!r}")
    event_table = required_text(data, "event_table", label) if "event_table" in data else None
    reaction_table = (
        required_text(data, "reaction_table", label) if "reaction_table" in data else None
    )
    if event_table is None and reaction_table is None:
        raise ContentError(f"{label}: an event_table or reaction_table is required")
    triggers = data.get("triggers", [])
    if (
        not isinstance(triggers, list)
        or any(not isinstance(item, str) or not item.strip() for item in triggers)
        or len(set(triggers)) != len(triggers)
    ):
        raise ContentError(f"{label}: 'triggers' must be a list of distinct names")
    notes = data.get("notes", {})
    if not isinstance(notes, dict) or any(
        not isinstance(key, str)
        or not key.strip()
        or not isinstance(value, str)
        or not value.strip()
        for key, value in notes.items()
    ):
        raise ContentError(f"{label}: 'notes' must map result names to non-empty text")
    if event_table is None and (triggers or notes):
        raise ContentError(f"{label}: triggers and notes require an event_table")
    turn_minutes = data.get("turn_minutes", 0)
    if not isinstance(turn_minutes, int) or isinstance(turn_minutes, bool) or turn_minutes < 0:
        raise ContentError(f"{label}: 'turn_minutes' must be a whole number, 0 or more")
    light_items = data.get("light_items", [])
    if not isinstance(light_items, list) or any(
        not isinstance(item, str) or not item.strip() for item in light_items
    ):
        raise ContentError(f"{label}: 'light_items' must be a list of timer labels")
    panics = data.get("panics_without_light", False)
    if not isinstance(panics, bool):
        raise ContentError(f"{label}: 'panics_without_light' must be true or false")
    return DungeonRules(
        event_table,
        reaction_table,
        tuple(triggers),
        MappingProxyType(dict(notes)),
        turn_minutes=turn_minutes,
        light_items=tuple(light_items),
        panics_without_light=panics,
    )


def dungeon_rules(data: Mapping[str, object]) -> DungeonRules:
    rules = data.get("dungeon")
    if not isinstance(rules, DungeonRules):
        raise InvalidInput("this rule set has no valid dungeon roll configuration")
    return rules


def _table(tables: Mapping[str, DiceTable], table_id: str) -> DiceTable:
    if table_id not in tables:
        raise InvalidInput(f"this rule set has no dice table named {table_id!r}")
    return tables[table_id]


def dungeon_cycle(
    db: Session,
    campaign_id: int,
    triggers: Sequence[str],
    reason: str,
    tables: Mapping[str, DiceTable],
    rng: random.Random,
    *,
    plus: str,
    rules: DungeonRules,
    clock_rules: ClockRules | None = None,
    hooks: Hooks | None = None,
    inventory: InventoryRules | None = None,
    rule_set: RuleSet | None = None,
) -> dict[str, Any]:
    """Roll once on the rule set's dungeon events table, advancing the rule set's turn
    minutes and reporting whether the party's light went out."""
    unknown = [t for t in triggers if t not in rules.triggers]
    if unknown:
        choices = ", ".join(rules.triggers) or "none"
        raise InvalidInput(f"unknown trigger {unknown[0]!r}; use one of {choices}")
    if rules.event_table is None:
        raise InvalidInput("this rule set has no dungeon event table")
    table = _table(tables, rules.event_table)
    roll = roll_total(table.dice, rng, plus=plus)
    row = table.row_for(roll)
    note = rules.notes.get(row.result, "")
    state = load_state(db, campaign_id)
    lit_before = _has_light(state, rules.light_items)
    passed: dict[str, Any] = {}
    if rules.turn_minutes and clock_rules is not None:
        passed = _charge_travel(
            db,
            campaign_id,
            state,
            rules.turn_minutes,
            clock_rules,
            hooks,
            inventory,
            "dungeon",
            rule_set=rule_set,
            rng=rng,
            plus=plus,
        )
    lit_after = _has_light(load_state(db, campaign_id), rules.light_items)
    light_out = lit_before and not lit_after
    panicking = bool(rules.panics_without_light and not lit_after)
    result = {
        "roll": roll,
        "event": row.result,
        "text": row.text,
        "triggers": list(triggers),
        "reason": reason,
        "note": note,
    }
    if rules.turn_minutes:
        result["minutes"] = rules.turn_minutes
    if light_out:
        result["light_out"] = True
    if panicking:
        result["panicking"] = True
    if passed.get("clock"):
        result["clock"] = passed["clock"]
    record(
        db,
        campaign_id,
        DungeonEventRolled(
            roll=roll,
            event=row.result,
            text=row.text,
            triggers=list(triggers),
            reason=reason,
            minutes=rules.turn_minutes,
            light_out=light_out,
            panicking=panicking,
        ),
    )
    db.commit()
    return result


def _has_light(state: CampaignState, labels: tuple[str, ...]) -> bool:
    """Whether any active timer is a light source: either its label names one, or it times a
    light item such as a Torch or Lantern the GM lit with a label of their own."""
    if not labels:
        return False
    wanted = {label.casefold() for label in labels}
    return any(
        timer.label.casefold() in wanted or timer.item.casefold() in wanted
        for character in state.characters.values()
        for timer in character.timers.values()
    )


def roll_reaction(
    db: Session,
    campaign_id: int,
    reason: str,
    tables: Mapping[str, DiceTable],
    rng: random.Random,
    *,
    plus: str,
    rules: DungeonRules,
) -> dict[str, Any]:
    """Roll on the configured reaction table and log the band."""
    if rules.reaction_table is None:
        raise InvalidInput("this rule set has no reaction table")
    table = _table(tables, rules.reaction_table)
    roll = roll_total(table.dice, rng, plus=plus)
    band = table.row_for(roll).result
    record(db, campaign_id, ReactionRolled(roll=roll, band=band, reason=reason))
    db.commit()
    return {"roll": roll, "band": band, "reason": reason}
