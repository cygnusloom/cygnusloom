"""Regression tests for the generic combat core: conditions, temporary hit points, death
saves, revival, extra actions, and the named combat actions."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services import conditions as conditions_service
from cygnusloom.services import death
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import CharacterDied, current, load_state, record

from .factories import character_named, tools_for
from .test_dnd_srd_play import _campaign, _fight
from .turns import next_turn


def _ready_fight(
    client_factory: Callable[[], TestClient],
) -> tuple[TestClient, int, object, object]:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    return client.app, campaign_id, ctx, tools


def _range_fight(
    client_factory: Callable[[], TestClient],
) -> tuple[TestClient, int, object, object]:
    """A D&D encounter on a wide map, with no other encounter open."""
    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Field", "A wide field.")
    tools.create_encounter_map("Range", "Field", 40, 40, "Open grass.")
    tools.start_encounter("Range")
    tools.create_monster("Foe", "Field", template="monster-ogre")
    tools.add_participant("Rook")
    tools.add_participant("Foe")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    return client.app, campaign_id, ctx, tools


def test_temporary_hit_points_absorb_damage_before_hit_points(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    before = current(character_named(app, campaign_id, "Rook"), "hp")
    tools.grant_temporary_hit_points("Rook", 5, "False Life")

    result = tools.harm_character("Rook", "hp", 3, "a test blow")

    character = character_named(app, campaign_id, "Rook")
    assert result["temporary"] == 3
    assert character.temporary_hp == 2
    assert current(character, "hp") == before


def test_temporary_hit_points_do_not_stack_and_overflow_hurts(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    before = current(character_named(app, campaign_id, "Rook"), "hp")
    tools.grant_temporary_hit_points("Rook", 5)
    tools.grant_temporary_hit_points("Rook", 3)
    character = character_named(app, campaign_id, "Rook")
    assert character.temporary_hp == 5

    tools.harm_character("Rook", "hp", 8, "a test blow")

    character = character_named(app, campaign_id, "Rook")
    assert character.temporary_hp == 0
    assert current(character, "hp") == before - 3


def test_a_long_rest_clears_temporary_hit_points(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.grant_temporary_hit_points("Rook", 5)

    tools.rest("long", advance_clock=True)

    assert character_named(app, campaign_id, "Rook").temporary_hp == 0


def test_an_incapacitating_condition_stops_a_feature(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Rook", "stunned", "a test")

    with pytest.raises(InvalidInput, match="incapacitated and cannot act"):
        dnd_srd_2024.use_feature("Rook", "second-wind", ctx)


def test_a_grappled_character_has_no_speed(client_factory: Callable[[], TestClient]) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Rook", "grappled", "a test")

    character = character_named(app, campaign_id, "Rook")
    assert conditions_service.speed_zero(character, tools.conditions) is True


def test_exhaustion_levels_stack_and_a_long_rest_removes_one(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Rook", "exhaustion", "a forced march")
    tools.add_condition("Rook", "exhaustion", "a second forced march")

    character = character_named(app, campaign_id, "Rook")
    assert character.counters["exhaustion"] == 2
    assert conditions_service.condition_modifier(character, tools.conditions, "attack") == -4

    tools.rest("long", advance_clock=True)

    character = character_named(app, campaign_id, "Rook")
    assert character.counters["exhaustion"] == 1
    assert "exhaustion" in character.conditions

    tools.rest("long", advance_clock=True)

    character = character_named(app, campaign_id, "Rook")
    assert character.counters["exhaustion"] == 0
    assert "exhaustion" not in character.conditions


def test_a_dying_character_rolls_a_death_save_at_the_start_of_a_turn(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.harm_character("Rook", "hp", 99, "a test fall")
    character = character_named(app, campaign_id, "Rook")
    assert character.defeated
    assert death.death_save_due(character)

    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")

    character = character_named(app, campaign_id, "Rook")
    assert character.dead or character.stable or sum(character.counters.values()) > 0


def test_revival_returns_a_dead_character_to_play(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    with Session(app.state.engine) as db:
        record(db, campaign_id, CharacterDied(name="Rook", cause="a test"))
        db.commit()
    assert character_named(app, campaign_id, "Rook").dead

    result = tools.revive_character("Rook", 4, "Revivify", "Wren")

    character = character_named(app, campaign_id, "Rook")
    assert result["revived"] is True
    assert not character.dead and not character.defeated
    assert current(character, "hp") == 4


def test_a_dodge_action_spends_the_action_and_adds_the_dodging_condition(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)

    result = tools.combat_action("Rook", "dodge")

    character = character_named(app, campaign_id, "Rook")
    assert result["condition"] == "dodging"
    assert "dodging" in character.conditions
    assert _state(app, campaign_id).encounter.actions_used == 1


def test_help_names_a_creature_and_does_not_spend_an_action_when_it_is_missing(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)

    with pytest.raises(InvalidInput, match="there is no character named"):
        tools.combat_action("Rook", "help", target="Nobody")
    assert _state(app, campaign_id).encounter.actions_used == 0

    result = tools.combat_action("Rook", "help", target="Foe")

    assert result["target"] == "Foe"
    assert "helped" in character_named(app, campaign_id, "Foe").conditions


def test_ready_records_the_trigger_that_releases_it(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)

    with pytest.raises(InvalidInput, match="Readied action needs the trigger"):
        tools.combat_action("Rook", "ready")
    tools.combat_action("Rook", "ready", trigger="the ogre comes through the door")

    character = character_named(app, campaign_id, "Rook")
    assert character.marks["readied"]["trigger"] == "the ogre comes through the door"


def test_an_extra_action_allows_a_second_action_in_the_same_turn(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.grant_extra_action("Rook", 1)

    tools.use_turn_resource("Rook", "action", "Dodge")
    tools.use_turn_resource("Rook", "action", "Dash")

    assert _state(app, campaign_id).encounter.actions_used == 2


def test_a_combat_action_beyond_the_budget_needs_the_story_override(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.use_turn_resource("Rook", "action", "Dodge")

    with pytest.raises(InvalidInput, match="no action left"):
        tools.combat_action("Rook", "dash")

    result = tools.combat_action("Rook", "dash", force=True)

    assert result["action"] == "dash"
    assert _state(app, campaign_id).encounter.actions_used == 2


def test_spending_another_characters_turn_resource_needs_the_override(
    client_factory: Callable[[], TestClient],
) -> None:
    _client, _campaign_id, _ctx, tools = _ready_fight(client_factory)

    with pytest.raises(InvalidInput):
        tools.use_turn_resource("Foe", "action", "a surprise thrust")

    result = tools.use_turn_resource("Foe", "action", "a surprise thrust", force=True)

    assert result["forced"] is True
    assert result["resource"] == "action"


def test_cover_adds_to_the_targets_armor_and_a_long_range_shot_has_disadvantage(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, _ctx, tools = _range_fight(client_factory)
    tools.give_item("Rook", "Longbow")
    tools.ready_item("Rook", "Longbow")
    tools.place_participant("Rook", 0, 0)
    tools.place_participant("Foe", 0, 5)
    tools.set_map_cells("Range", [{"column": 0, "row": 2, "object": "crate"}])
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")

    shot = tools.player_attack("Foe", "Longbow", attack_roll=20, damage_roll=3)

    assert shot["range"]["cover"] == 2

    tools.place_participant("Foe", 0, 35, force=True)
    next_turn(tools, "Rook")
    far = tools.player_attack("Foe", "Longbow", attack_roll=20, damage_roll=3)
    assert far["range"]["band"] == "long"
    assert far["range"]["roll_mode"] == "disadvantage"


def test_a_ranged_shot_with_an_enemy_adjacent_has_disadvantage(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, _ctx, tools = _range_fight(client_factory)
    tools.create_monster("Near", "Field", template="monster-goblin-warrior")
    tools.add_participant("Near")
    tools.give_item("Rook", "Longbow")
    tools.ready_item("Rook", "Longbow")
    tools.place_participant("Rook", 5, 5)
    tools.place_participant("Near", 5, 6)
    tools.place_participant("Foe", 5, 15)
    tools.adjust_encounter_order(["Rook", "Foe", "Near"], current="Rook")

    shot = tools.player_attack("Foe", "Longbow", attack_roll=20, damage_roll=3)

    assert shot["range"]["ranged_in_melee"] is True
    assert shot["range"]["roll_mode"] == "disadvantage"


def test_dnd_grapple_conditions_only_the_target_and_shove_knocks_prone(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)

    tools.grapple("Rook", "Foe")

    assert "grappled" in character_named(app, campaign_id, "Foe").conditions
    assert "grappled" not in character_named(app, campaign_id, "Rook").conditions
    assert character_named(app, campaign_id, "Foe").grappled_by == "Rook"

    tools.break_grapple("Foe")
    assert "grappled" not in character_named(app, campaign_id, "Foe").conditions

    tools.shove("Rook", "Foe", prone=True, distance=0)
    assert "prone" in character_named(app, campaign_id, "Foe").conditions


def test_a_potion_of_healing_restores_hit_points_and_is_used_up(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.give_item("Rook", "Potion of Healing")
    before = current(character_named(app, campaign_id, "Rook"), "hp")
    tools.harm_character("Rook", "hp", 10, "a test wound")

    result = tools.use_item("Rook", "Potion of Healing")

    character = character_named(app, campaign_id, "Rook")
    assert result["used_up"] is True
    assert result["healing"]["restored"] >= 3
    assert current(character, "hp") == before - 10 + result["healing"]["restored"]
    assert all(item.name != "Potion of Healing" for item in character.items)


def test_a_longbow_spends_one_arrow_per_shot_and_refuses_an_empty_quiver(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, campaign_id, _ctx, tools = _range_fight(client_factory)
    tools.give_item("Rook", "Longbow")
    tools.give_item("Rook", "Arrows (20)")
    tools.ready_item("Rook", "Longbow")
    tools.place_participant("Rook", 0, 0)
    tools.place_participant("Foe", 0, 3)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")

    tools.player_attack("Foe", "Longbow", attack_roll=20, damage_roll=3)

    arrows = next(
        item for item in character_named(_app, campaign_id, "Rook").items
        if item.name == "Arrows (20)"
    )
    assert arrows.uses == 19

    with Session(_app.state.engine) as db:
        from cygnusloom.services.events import ItemRemoved, record

        carried = sum(
            1
            for item in character_named(_app, campaign_id, "Rook").items
            if item.name == "Arrows (20)"
        )
        for _ in range(carried):
            record(db, campaign_id, ItemRemoved(name="Rook", item="Arrows (20)"))
        db.commit()
    assert all(
        item.name != "Arrows (20)" for item in character_named(_app, campaign_id, "Rook").items
    )
    next_turn(tools, "Rook")
    with pytest.raises(InvalidInput, match="has no Arrows \\(20\\) left"):
        tools.player_attack("Foe", "Longbow", attack_roll=20, damage_roll=3)


def _state(app: FastAPI, campaign_id: int) -> object:
    with Session(app.state.engine) as db:
        return load_state(db, campaign_id)
