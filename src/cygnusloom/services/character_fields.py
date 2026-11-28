"""The rule set's character fields a player may change at any time.

A character field is flavor or mechanical. Flavor is identity and colour: a look, an accent, a
biography. A player owns their player character's flavor and may rewrite it whenever they like,
while a hireling's flavor belongs to the GM who invented them. A hireling's mechanical fields,
such as a student's College, are the player's to set. Everything else on a sheet changes through
creation, a respec, or an advancement.
"""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import Engine

from cygnusloom.content.character import CharacterSpec, Field
from cygnusloom.services.common import InvalidInput, session_scope
from cygnusloom.services.events import (
    PC_KIND,
    Character,
    CharacterFieldSet,
    load_state,
    name_key,
    record,
)
from cygnusloom.services.state import CampaignState

# A field's text, matching the length a GM's set_character_field allows.
MAX_FIELD_TEXT = 2000
# Pronouns are a short label, not prose; the same cap the creation form and NPC tools use.
MAX_PRONOUNS = 120

# Character details the engine stores and draws itself. A forced story-only field may not
# shadow one: the sheet would then show the new value in its identity chips while the engine
# kept drawing the old value where that detail belongs. Pronouns are the exception, because
# they are a detail a character may change during play; they route through their own event.
RESERVED_DETAILS: dict[str, str] = {
    "name": "a character cannot be renamed",
    "description": (
        "a character's description is set when they are made; update_npc changes an NPC's or "
        "hireling's"
    ),
    "summary": "set the player-facing summary with describe_character",
    "personality": "update_npc changes an NPC's or hireling's personality",
    "accent": "update_npc changes an NPC's or hireling's accent",
    "quirks": "update_npc changes an NPC's or hireling's quirks",
    "species": (
        "a character's people is set when they are made; update_npc changes an NPC's or "
        "hireling's"
    ),
    "location": "move a character with move_actor",
    "employer": "a hireling's employer is set when they are hired",
    "wage": "a hireling's wage is set when they are hired",
    "hireling": "the engine tracks whether a character is a hireling",
    "dead": "the engine tracks whether a character is dead",
    "defeated": "the engine tracks whether a character is defeated",
    "retired": "the engine tracks whether a character has left the story",
    "out_of_play": "the engine tracks whether a character is in play",
    "armor": "the engine tracks armor; use the rule set's armor and equipment tools",
    "defense": "the engine tracks defense; use the rule set's armor and equipment tools",
    "ac": "the engine tracks armor class; use the rule set's armor and equipment tools",
    "stats": "the sheet draws its own Stats section; choose another label",
    "skills": "the sheet draws its own Skills section; choose another label",
    "conditions": "the sheet draws its own Conditions line; use add_condition and end_condition",
    "current": "the sheet draws its own Current line; choose another label",
    "features": "the sheet draws its own Features section; choose another label",
}


def is_pronouns_detail(field_id: str, label: str) -> bool:
    """Whether a submitted field names the character's pronouns, whose one stored value the
    name line, the Characters page, and the GM's orientation all draw."""
    return any(value.strip().casefold() == "pronouns" for value in (field_id, label))


def _detail_key(value: str) -> str:
    """A field name reduced to the key the engine's own details are compared under."""
    return value.strip().casefold().replace(" ", "_")


def reserved_detail(spec: CharacterSpec, field_id: str, label: str) -> str:
    """Why a forced field would shadow a detail the engine tracks, or "" for a story-only
    label. Matching ignores case and treats spaces as underscores, so "Out of play" and
    "Hit Points" are caught. The built-in character details come first, then the rule set's
    counters, stats, and skills, whose values the sheet draws from the character record."""
    keys = {_detail_key(value) for value in (field_id, label)}
    for key in keys:
        if key in RESERVED_DETAILS:
            return RESERVED_DETAILS[key]
    for counter_id, counter in spec.counters.items():
        if keys & {_detail_key(counter_id), _detail_key(counter.label)}:
            return (
                f"{counter.label} is a counter the engine tracks; change it with the rule "
                "set's own tool"
            )
    for stat_id, stat in spec.stats.items():
        if keys & {_detail_key(stat_id), _detail_key(stat.name)}:
            return (
                f"{stat.name} is a stat the sheet tracks; change it through creation, "
                "advancement, or the rule set's tools"
            )
    for skill_id, skill in spec.skills.items():
        if keys & {_detail_key(skill_id), _detail_key(skill.name)}:
            return (
                f"{skill.name} is a skill the sheet tracks; change it through creation or "
                "advancement"
            )
    return ""


def editable_fields(spec: CharacterSpec, character: Character) -> tuple[Field, ...]:
    """The character fields this player may change on this character. A player character's
    flavor is the player's own; a hireling's flavor is the GM's, so only its mechanical fields
    are offered. A character with no player-faced sheet, such as one whose rule set defines no
    fields, has nothing to edit."""
    if character.kind != PC_KIND or character.out_of_play:
        return ()
    flavor = not character.hireling
    return tuple(field for field in spec.fields.values() if field.flavor == flavor)


def controls_character(state: CampaignState, player_id: int, character: Character) -> bool:
    """Whether this account plays the character: its own player character, or a hireling of a
    character it plays for. A hireling's employer chain is followed, so a hireling of a hireling
    belongs to the same player."""
    current = character
    seen: set[str] = set()
    while current.hireling:
        key = name_key(current.employer)
        if not current.employer or key in seen:
            return False
        seen.add(key)
        employer = state.characters.get(key)
        if employer is None:
            return False
        current = employer
    return state.owned_by(current, player_id)


def character_fields(
    engine: Engine,
    player_id: int,
    campaign_id: int,
    character_name: str,
    spec: CharacterSpec,
) -> tuple[Character, tuple[Field, ...]]:
    """The character and the fields this account may change on it. Anything else looks like a
    missing character, so another player's sheet cannot be probed."""
    with session_scope(engine) as db:
        state = load_state(db, campaign_id)
        character = state.characters.get(name_key(character_name))
        if character is None or not controls_character(state, player_id, character):
            raise InvalidInput("only a character you play can be changed")
        fields = editable_fields(spec, character)
        if not fields:
            raise InvalidInput(f"{character.name} has no details you can change")
        return character, fields


def set_character_fields(
    engine: Engine,
    player_id: int,
    campaign_id: int,
    character_name: str,
    submitted: Mapping[str, str],
    spec: CharacterSpec,
) -> tuple[str, ...]:
    """Change the character fields this account may edit, recording one event per changed field.
    A value outside a field's options is refused unless the field is flavor, which also takes the
    player's own words. Returns the names of the fields that changed."""
    with session_scope(engine) as db:
        state = load_state(db, campaign_id)
        character = state.characters.get(name_key(character_name))
        if character is None or not controls_character(state, player_id, character):
            raise InvalidInput("only a character you play can be changed")
        editable = {field.id: field for field in editable_fields(spec, character)}
        if not editable:
            raise InvalidInput(f"{character.name} has no details you can change")
        changes: list[tuple[Field, str]] = []
        for field_id, raw in submitted.items():
            field = editable.get(field_id)
            if field is None:
                raise InvalidInput(f"{field_id!r} is not a detail you can change")
            changes.append((field, _clean_value(spec, field, raw)))
        changed = [
            (field, value)
            for field, value in changes
            if character.fields.get(field.id, "") != value
        ]
        for field, value in changed:
            record(
                db,
                campaign_id,
                CharacterFieldSet(
                    name=character.name,
                    field=field.id,
                    label=field.name,
                    value=value,
                ),
            )
        db.commit()
    return tuple(field.name for field, _ in changed)


def _clean_value(spec: CharacterSpec, field: Field, raw: str) -> str:
    """A submitted field value: trimmed, bounded, and, for a mechanical table field, one of the
    table's options. A flavor field may use the player's own words."""
    value = (raw or "").strip()
    if len(value) > MAX_FIELD_TEXT:
        raise InvalidInput(f"{field.name} must be at most {MAX_FIELD_TEXT} characters")
    if field.table is not None and value and not field.flavor:
        allowed = [option.value for option in spec.tables[field.table]]
        if value not in allowed:
            raise InvalidInput(f"{value!r} is not a choice of {field.name}")
    return value
