from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services import conditions as conditions_service
from cygnusloom.services import world
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import current, decode, events_since
from tests.factories import (
    DEFAULT_PC,
    Rolls,
    open_campaign,
    scene,
)
from tests.factories import (
    character_named as _character,
)
from tests.test_combat import _fight
from tests.turns import take_turn

from .test_dnd_srd_play import _range_fight, _ready_fight

ADA = DEFAULT_PC
# The Cairn campaign that `_fight` sets up names its player character this.
PC = "Mara"


def test_a_night_rest_ends_walloped_and_adds_a_die_to_max_hp(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools.add_condition(PC, "walloped", "a test")
    before = _character(app, campaign_id, PC).stats["hp"]
    rest_tools = replace(tools, rng=Rolls(4))

    result = rest_tools.rest("night", reason="sleep")

    assert PC not in result["held_back"]
    character = _character(app, campaign_id, PC)
    assert character.conditions == []
    assert character.stats["hp"] == before + 4


def test_a_week_of_rest_ends_hamstrung_by_extended_rest(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools.add_condition(PC, "hamstrung", "a test")

    result = tools.rest("week", reason="recover")

    assert PC not in result["held_back"]
    assert _character(app, campaign_id, PC).conditions == []


def test_a_condition_names_only_its_own_triggers(client_factory):
    app, campaign_id, tools = scene(client_factory)
    tools.add_condition(ADA, "shaken", "a test")

    with pytest.raises(InvalidInput, match="not a condition-ending trigger"):
        tools.end_condition(ADA, "shaken", "magic")
    assert _character(app, campaign_id, ADA).conditions == ["shaken"]


def test_a_gm_trigger_ends_a_condition_the_rule_set_does_not_name(client_factory):
    app, campaign_id, tools = scene(client_factory)
    tools.add_condition(ADA, "shaken", "a test")

    tools.end_condition(ADA, "shaken", "gm")

    assert _character(app, campaign_id, ADA).conditions == []


def test_ending_a_condition_the_character_does_not_have_is_refused(client_factory):
    _, _, tools = scene(client_factory)

    with pytest.raises(InvalidInput, match="does not have the condition"):
        tools.end_condition(ADA, "shaken", "rest")


def test_ending_an_unknown_condition_is_refused(client_factory):
    _, _, tools = scene(client_factory)

    with pytest.raises(InvalidInput, match="there is no condition named"):
        tools.end_condition(ADA, "not_a_condition", "rest")


def test_ending_a_condition_for_an_unknown_character_is_refused(client_factory):
    _, _, tools = scene(client_factory)

    with pytest.raises(InvalidInput, match="there is no character named"):
        tools.end_condition("Nobody", "shaken", "rest")


def test_a_derived_condition_cannot_be_ended(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    dex = current(_character(app, campaign_id, PC), "dex")
    tools.harm_character(PC, "dex", dex, "a fall")

    with pytest.raises(InvalidInput, match="cannot be ended"):
        tools.end_condition(PC, "paralyzed", "rest")


def test_dex_harmed_to_zero_leaves_the_character_paralyzed(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    dex = current(_character(app, campaign_id, PC), "dex")
    tools.harm_character(PC, "dex", dex, "a fall")

    assert _character(app, campaign_id, PC).conditions == []
    assert "Conditions: Paralyzed" in tools.get_statblock(PC)["statblock"]


def test_wil_harmed_to_zero_leaves_the_character_delirious(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    wil = current(_character(app, campaign_id, PC), "wil")
    tools.harm_character(PC, "wil", wil, "a fright")

    assert "Conditions: Delirious" in tools.get_statblock(PC)["statblock"]


def test_outside_harm_is_capped_at_the_stat_that_remains(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    dex = current(_character(app, campaign_id, PC), "dex")
    result = tools.harm_character(PC, "dex", dex + 5, "a fall")

    assert result["taken"] == dex
    assert result["current"] == 0
    assert result["defeated"] is False


def test_harm_taking_strength_to_zero_defeats_the_character(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    strength = current(_character(app, campaign_id, PC), "str")
    result = tools.harm_character(PC, "str", strength, "a fall")

    assert result["defeated"] is True
    assert _character(app, campaign_id, PC).defeated


def test_harm_taking_dexterity_to_zero_does_not_defeat_the_character(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    dex = current(_character(app, campaign_id, PC), "dex")
    result = tools.harm_character(PC, "dex", dex, "a fall")

    assert result["defeated"] is False
    assert not _character(app, campaign_id, PC).defeated


def test_hit_points_cannot_take_outside_harm(client_factory):
    _, _, tools = _fight(client_factory)

    with pytest.raises(InvalidInput, match="can only take"):
        tools.harm_character(PC, "hp", 1, "a fall")


def test_outside_harm_must_be_at_least_one(client_factory):
    _, _, tools = _fight(client_factory)

    with pytest.raises(InvalidInput, match="amount must be a whole number"):
        tools.harm_character(PC, "dex", 0, "a fall")


def test_a_stat_already_at_zero_cannot_lose_more(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    dex = current(_character(app, campaign_id, PC), "dex")
    tools.harm_character(PC, "dex", dex, "a fall")

    with pytest.raises(InvalidInput, match="has no DEX left to lose"):
        tools.harm_character(PC, "dex", 1, "a fall")


def test_outside_harm_to_a_defeated_character_is_refused(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    strength = current(_character(app, campaign_id, PC), "str")
    tools.harm_character(PC, "str", strength, "a fall")

    with pytest.raises(InvalidInput, match=f"{PC} is in critical damage"):
        tools.harm_character(PC, "dex", 1, "a fall")


def test_add_condition_leaves_a_held_condition_as_it_is(client_factory):
    app, campaign_id, tools = scene(client_factory)
    tools.add_condition(ADA, "shaken", "a thunderclap")

    tools.add_condition(ADA, "shaken", "another thunderclap")

    assert _character(app, campaign_id, ADA).conditions == ["shaken"]


def test_the_player_sheet_shows_active_conditions(client_factory):
    app, campaign_id, tools = scene(client_factory)
    tools.add_condition(ADA, "shaken", "a thunderclap")

    view = world.scene_view(
        open_campaign(app, campaign_id), tools.character, conditions=tools.conditions
    )

    assert "Conditions: Shaken" in view.sheet


def test_the_player_sheet_has_no_conditions_line_without_conditions_rules(client_factory):
    app, campaign_id, tools = scene(client_factory)
    tools.add_condition(ADA, "shaken", "a thunderclap")

    view = world.scene_view(open_campaign(app, campaign_id), tools.character)

    assert not any(line.startswith("Conditions:") for line in view.sheet)


def test_add_condition_refuses_a_derived_condition(client_factory):
    app, campaign_id, tools = _fight(client_factory)

    with pytest.raises(InvalidInput, match="cannot be added"):
        tools.add_condition(PC, "paralyzed", "a spell")
    assert _character(app, campaign_id, PC).conditions == []


def test_add_condition_refuses_an_unknown_condition_or_character(client_factory):
    _, _, tools = scene(client_factory)

    with pytest.raises(InvalidInput, match="no condition named"):
        tools.add_condition(ADA, "not_a_condition", "a test")
    with pytest.raises(InvalidInput, match="no character named"):
        tools.add_condition("Nobody", "shaken", "a test")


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

    character = _character(app, campaign_id, "Rook")
    assert conditions_service.speed_zero(character, tools.conditions) is True


def test_exhaustion_levels_stack_and_a_long_rest_removes_one(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Rook", "exhaustion", "a forced march")
    tools.add_condition("Rook", "exhaustion", "a second forced march")

    character = _character(app, campaign_id, "Rook")
    assert character.counters["exhaustion"] == 2
    assert conditions_service.condition_modifier(character, tools.conditions, "attack") == -4

    tools.rest("long", advance_clock=True)

    character = _character(app, campaign_id, "Rook")
    assert character.counters["exhaustion"] == 1
    assert "exhaustion" in character.conditions

    tools.rest("long", advance_clock=True)

    character = _character(app, campaign_id, "Rook")
    assert character.counters["exhaustion"] == 0
    assert "exhaustion" not in character.conditions


def test_paralysis_fails_strength_and_dexterity_saves_automatically(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Foe", "paralyzed", "a hold monster", force=True)
    tools.add_condition("Rook", "paralyzed", "a hold monster", force=True)

    npc = tools.roll_save("Foe", "str", "a test", force=True)
    player = tools.player_save(roll=20, stat="dex", cause="a test")

    assert npc["passed"] is False and npc["automatic"] is True
    assert player["passed"] is False
    assert current(_character(app, campaign_id, "Rook"), "hp") > 0


def test_a_paralyzed_npcs_own_save_reports_an_automatic_failure(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, campaign_id, ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Foe", "paralyzed", "a hold monster", force=True)

    result = dnd_srd_2024.roll_save("Foe", "str", 10, "a hold monster", ctx, force=True)

    assert result["passed"] is False
    assert result["automatic"] is True
    with Session(tools.engine) as db:
        saved = [
            decode(row)
            for row in events_since(db, campaign_id)
            if row.kind == "character.saved"
        ][-1]
    assert saved.automatic is True
    assert "automatically fails" in saved.render()


def test_a_restrained_target_saves_with_disadvantage(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Foe", "restrained", "a net", force=True)

    result = replace(tools, rng=Rolls(18, 5)).roll_save("Foe", "dex", "a net", force=True)

    assert result["roll_mode"] == "disadvantage"
    assert result["roll"] == 5


def test_a_prone_target_is_easier_to_hit_up_close(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Rook", "prone", "a shove", force=True)
    tools.place_participant("Rook", 5, 5, force=True)
    tools.place_participant("Foe", 5, 6)
    take_turn(tools, "Foe")

    # An attack rolls its damage before its to-hit dice, so the damage dice come first. Prone
    # grants advantage, so the to-hit rolls twice.
    missed = replace(tools, rng=Rolls(3, 3, 5, 2)).attack("Foe", "Greatclub", "Rook")
    hit = replace(tools, rng=Rolls(3, 3, 5, 18)).attack(
        "Foe", "Greatclub", "Rook", force=True
    )

    assert missed["hit"] is False
    assert "hit" not in hit


def test_a_prone_target_is_harder_to_hit_at_range(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, _ctx, tools = _range_fight(client_factory)
    tools.add_condition("Rook", "prone", "a shove", force=True)
    tools.create_monster(
        "Archer",
        "Field",
        template="monster-ogre",
        attacks=[{"name": "Bow", "dice": "1d6", "ranges": {"short": 100, "long": 600}}],
    )
    tools.add_participant("Archer")
    tools.place_participant("Rook", 5, 5)
    tools.place_participant("Archer", 5, 15)
    take_turn(tools, "Archer")

    result = replace(tools, rng=Rolls(3, 1, 2)).attack("Archer", "Bow", "Rook")

    assert result["hit"] is False


def test_a_paralyzed_target_within_five_feet_is_hit_critically(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Foe", "paralyzed", "a hold monster", force=True)
    tools.place_participant("Rook", 5, 5)
    tools.place_participant("Foe", 5, 6, force=True)

    result = tools.player_attack("Foe", "Greatsword", attack_roll=15, damage_roll=6)

    assert "hit" not in result
    assert result["critical"] is True


def test_petrified_resists_weapon_damage(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.create_monster("Foe2", "Cave", template="monster-ogre")
    tools.add_participant("Foe2")
    tools.add_condition("Foe2", "petrified", "a basilisk", force=True)
    tools.place_participant("Rook", 5, 6)
    tools.place_participant("Foe", 5, 5)
    tools.place_participant("Foe2", 5, 7, force=True)

    normal = tools.player_attack("Foe", "Greatsword", attack_roll=15, damage_roll=8)
    resisted = tools.player_attack(
        "Foe2", "Greatsword", attack_roll=15, damage_roll=8, force=True
    )

    assert resisted["raw"] == normal["raw"] // 2


def test_a_petrified_character_cannot_gain_a_condition_it_is_immune_to(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Foe", "petrified", "a basilisk", force=True)

    with pytest.raises(InvalidInput, match="immune to Poisoned"):
        tools.add_condition("Foe", "poisoned", "a sting", force=True)


def test_exhaustion_levels_modify_rolls_and_speed(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    rested = tools.roll_check("ability", "Rook", stat="wis", roll=10)
    tools.add_condition("Rook", "exhaustion", "a forced march")
    tools.add_condition("Rook", "exhaustion", "a second forced march")
    tired = tools.roll_check("ability", "Rook", stat="wis", roll=10)
    character = _character(app, campaign_id, "Rook")

    assert tired["bonus"] - rested["bonus"] == -4
    assert conditions_service.condition_modifier(character, tools.conditions, "check") == -4
    assert conditions_service.speed_penalty(character, tools.conditions) == 2


def test_a_grappled_character_attacks_a_third_party_with_disadvantage(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.create_monster("Bystander", "Cave", template="monster-ogre")
    tools.add_participant("Bystander")
    tools.grapple("Rook", "Foe")
    tools.place_participant("Foe", 5, 5, force=True)
    tools.place_participant("Bystander", 5, 6)
    take_turn(tools, "Foe")

    missed = replace(tools, rng=Rolls(3, 3, 18, 1)).attack(
        "Foe", "Greatclub", "Bystander"
    )

    assert missed["hit"] is False
