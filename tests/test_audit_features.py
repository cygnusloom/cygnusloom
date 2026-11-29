"""End-to-end coverage for each behavior the exhaustive ruleset audit added.

The audit changed the shared condition engine, the D&D combat data and tools, the WWN morale
and ranged rules, and the Cairn injury, inventory, and dungeon rules. These tests drive each
one through the same tool layer the GM uses, so a change that stops enforcing or reporting a
rule fails here even when the helper that implements it still exists.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.rules import dnd_srd_2024, wwn, wwn_magic
from cygnusloom.services import conditions as conditions_service
from cygnusloom.services import level_up as level_up_service
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import current, load_state

from .factories import character_named
from .test_audit_core import _range_fight, _ready_fight
from .test_combat import Rolls
from .test_dnd_srd import _prepared_wizard
from .test_wwn_advancement import NAME, _ctx, _world_tools
from .test_wwn_advancement import _campaign as _mage_campaign
from .test_wwn_combat import (
    BOW,
    FOE,
    PC,
    WWN,
    YARD,
    _foe,
    _make_room,
)
from .test_wwn_combat import (
    _fight as _wwn_fight,
)
from .turns import take_turn

# ---------------------------------------------------------------------------
# Shared condition flags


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
    assert current(character_named(app, campaign_id, "Rook"), "hp") > 0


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
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.add_condition("Rook", "exhaustion", "a forced march")
    tools.add_condition("Rook", "exhaustion", "a second forced march")
    character = character_named(app, campaign_id, "Rook")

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


def test_action_surge_grants_an_extra_action(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, campaign_id, ctx, tools = _ready_fight(client_factory)
    tools.adjust_counter("Rook", "xp", 300)
    dnd_srd_2024.apply_level_up("Rook", ctx)

    result = dnd_srd_2024.use_feature("Rook", "class-fighter-action-surge", ctx)
    tools.use_turn_resource("Rook", "action", "first action")
    tools.use_turn_resource("Rook", "action", "Action Surge action")

    assert result["extra_action"] == 1
    with Session(tools.engine) as db:
        assert load_state(db, campaign_id).encounter.actions_used == 2


def test_false_life_grants_temporary_hit_points_when_cast(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.learn_spell("Wren", "spell-false-life", ctx)
    dnd_srd_2024.prepare_spells("Wren", ["spell-false-life"], ctx)

    result = dnd_srd_2024.cast_spell("Wren", "spell-false-life", ctx)

    assert result["temporary_hp"] >= 6
    assert character_named(client.app, campaign_id, "Wren").temporary_hp >= 6


def test_a_healers_kit_stabilizes_and_healing_clears_defeat(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.give_item("Rook", "Healer's Kit")
    tools.harm_character("Rook", "hp", 99, "a test wound", force=True)

    tools.use_item("Rook", "Healer's Kit", target="Rook")
    healed = tools.heal_character("Rook", 6, cause="a potion", force=True)

    character = character_named(app, campaign_id, "Rook")
    assert not character.dead
    assert "unconscious" not in character.conditions
    assert healed["recovered"] is True


# ---------------------------------------------------------------------------
# WWN


def _wwn_context(app: FastAPI, campaign_id: int) -> object:
    world = app.state.content.world_content("unwritten-world", "worldswithoutnumber")
    return level_up_service.tool_context(app.state.engine, campaign_id, WWN, world)


def test_check_morale_rolls_two_dice_under_the_score(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, tools = _wwn_fight(client_factory)
    _foe(tools, hp=6)
    ctx = replace(_wwn_context(app, campaign_id), world=replace(tools, rng=Rolls(3, 4)))

    held = wwn.check_morale(FOE, "a companion falls", ctx)
    broken = replace(ctx, world=replace(tools, rng=Rolls(6, 6)))
    routed = wwn.check_morale(FOE, "half the band is down", broken)

    assert held["holds"] is True and held["roll"] == 7
    assert routed["holds"] is False and routed["roll"] == 12


def _ranged_fight(
    client_factory: Callable[[], TestClient],
) -> tuple[FastAPI, int, object]:
    """A WWN fight with the player's gear dropped, an enemy beside them, and a second enemy
    far enough that a shot at it is a ranged attack."""
    _app, _campaign_id, tools = _wwn_fight(client_factory)
    _make_room(tools)
    _foe(tools, hp=20)
    _foe(tools, "Far", hp=20)
    tools.place_participant(PC, 5, 5)
    tools.place_participant(FOE, 5, 6)
    tools.place_participant("Far", 5, 9)
    take_turn(tools, PC)
    return _app, _campaign_id, tools


def test_a_two_handed_bow_cannot_be_fired_in_melee(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, tools = _ranged_fight(client_factory)
    tools.give_item(PC, BOW)

    with pytest.raises(InvalidInput, match="cannot fire"):
        tools.player_attack("Far", BOW, range_band="short", attack_roll=10)


def test_a_one_handed_ranged_attack_in_melee_takes_the_penalty(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, tools = _ranged_fight(client_factory)
    tools.give_item(PC, "Dagger")

    result = tools.player_attack("Far", "Dagger", range_band="short", attack_roll=10)

    assert result["range"]["ranged_in_melee"] is True
    assert result["range"]["penalty"] <= -4


def test_frail_kills_at_zero_and_a_heal_ends_it(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, tools = _wwn_fight(client_factory)
    tools.create_npc("Elder", YARD, "A frail elder of the village.", important=True)
    tools.add_condition("Elder", "frail", "a mortal wound", force=True)
    tools.harm_character("Elder", "hp", 99, "a test wound", force=True)
    assert character_named(app, campaign_id, "Elder").dead is True

    tools.create_npc("Patient", YARD, "Another frail villager.", important=True)
    tools.add_condition("Patient", "frail", "a mortal wound", force=True)
    tools.harm_character("Patient", "hp", 4, "a test wound", force=True)
    tools.heal_character("Patient", 3, cause="a healing draught", force=True)

    assert "frail" not in character_named(app, campaign_id, "Patient").conditions


def test_a_checks_situational_modifier_is_capped(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, tools = _wwn_fight(client_factory)

    base = tools.roll_check("skill", PC, skill="sneak", stat="dex", modifier=0, roll=10)
    high = tools.roll_check("skill", PC, skill="sneak", stat="dex", modifier=10, roll=10)
    low = tools.roll_check("skill", PC, skill="sneak", stat="dex", modifier=-10, roll=10)

    assert high["bonus"] - base["bonus"] == 2
    assert low["bonus"] - base["bonus"] == -2


def test_a_custom_spell_can_be_prepared(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id = _mage_campaign(
        client_factory, class_id="mage", tradition="high_mage"
    )
    tools = _world_tools(app, campaign_id)
    created = tools.create_custom_feature(
        NAME,
        "Ember Sigil",
        "spell",
        "A sigil of waking fire.",
        tag="High Magic",
        rank=1,
    )

    result = wwn_magic.prepare_spells(NAME, [created["id"]], _ctx(tools))

    assert created["id"] in result["prepared"]
