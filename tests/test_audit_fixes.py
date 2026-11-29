"""Regression tests for the ruleset audit's cross-cutting fixes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from cygnusloom.db.models import Event
from cygnusloom.rules import dnd_srd_2024, wwn, wwn_magic
from cygnusloom.services import level_up as level_up_service
from cygnusloom.services.combat import _player_bonuses
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    PC_KIND,
    Character,
    CurrencyChanged,
    SpellCast,
    decode,
    load_state,
    record,
)
from tests.conftest import bundled_library
from tests.factories import character_named, rules_for, tools_for
from tests.test_combat import PC, _fight
from tests.test_dnd_srd import _prepared_wizard
from tests.test_wwn_combat import _fight as _wwn_fight
from tests.test_wwn_combat import _foe as _wwn_foe
from tests.test_wwn_magic import HIGH_SPELLS, NAME, _mage


def test_only_killer_bees_are_a_cairn_large_group() -> None:
    cairn = bundled_library().rule_sets["cairn2e"]
    groups = {monster.name for monster in cairn.monsters.values() if monster.large_group}
    assert groups == {"Killer Bees"}


def test_negative_shock_is_clamped_to_zero() -> None:
    rules = rules_for("worldswithoutnumber")
    character = Character(
        kind=PC_KIND,
        name="Weakling",
        location=None,
        description="",
        personality="",
        accent="",
        quirks=[],
        stats={"str": 1, "dex": 1},
        skills={},
    )
    feature = replace(rules.character.items["axe_hand"], shock=-1)
    bonuses = _player_bonuses(rules.combat, character, "Hand Axe", rules.character, feature)
    assert bonuses.shock == 0
    assert any(value < 0 for _, value in bonuses.shock_parts)


def test_item_casting_in_cairn_spends_the_turn_action(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, tools = _fight(client_factory)
    tools.give_spell_item(PC, "Magic Missile", "A bolt of force.", role="reusable")
    tools.cast_spell(PC, "Magic Missile")
    with Session(app.state.engine) as db:
        encounter = load_state(db, campaign_id).encounter
    assert encounter is not None and encounter.actions_used == 1
    with pytest.raises(InvalidInput, match="no action left"):
        tools.cast_spell(PC, "Magic Missile")


def test_wwn_spellcasting_spends_the_turn_action(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, tools, ctx = _mage(client_factory)
    tools.create_location("Yard", "Cobbles around a dry well.")
    tools.move_actor(NAME, "Yard")
    tools.create_encounter_map("Yard Grid", "Yard", 10, 10, "Open cobbles.")
    tools.start_encounter("Yard Grid")
    tools.add_participant(NAME)
    tools.adjust_encounter_order([NAME], current=NAME)
    tools.set_stat_max(NAME, "castings", 3, cause="a test")
    wwn.learn_spell(NAME, HIGH_SPELLS[0], ctx)
    wwn_magic.prepare_spells(NAME, HIGH_SPELLS[:1], ctx)

    wwn_magic.cast_spell(NAME, HIGH_SPELLS[0], ctx)
    with pytest.raises(InvalidInput, match="no action left"):
        wwn_magic.cast_spell(NAME, HIGH_SPELLS[0], ctx)


def test_wwn_can_retreat_without_a_morale_block(
    client_factory: Callable[[], TestClient],
) -> None:
    _app, _campaign_id, tools = _wwn_fight(client_factory)
    _wwn_foe(tools)
    result = tools.player_retreat(safe=True, roll=20)
    assert result["stat"] == "dex"


def test_shield_prevents_magic_missile_damage(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.prepare_spells("Wren", ["shield"], ctx)
    cast = dnd_srd_2024.cast_spell("Wren", "shield", ctx)
    assert cast["immunities"] == ["Magic Missile", "spell-magic-missile"]
    before = character_named(app, campaign_id, "Wren")
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")

    result = tools.harm_character("Wren", "hp", 12, "Magic Missile")

    assert result["immune"] is True and result["taken"] == 0
    after = character_named(app, campaign_id, "Wren")
    assert after.stats["hp"] == before.stats["hp"]
    assert after.harm.get("hp", 0) == before.harm.get("hp", 0)


def test_a_dnd_spellcast_reaches_the_log(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.prepare_spells("Wren", ["shield"], ctx)
    dnd_srd_2024.cast_spell("Wren", "shield", ctx)
    with Session(client.app.state.engine) as db:
        rows = db.exec(select(Event).where(Event.campaign_id == campaign_id)).all()
    casts = [decode(row) for row in rows]
    assert any(
        isinstance(event, SpellCast) and event.spell == "Shield" for event in casts
    )


def test_a_leveled_spell_attack_spends_a_slot(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024._learn(ctx, "Wren", "spell-chromatic-orb", cause="a test")
    dnd_srd_2024.prepare_spells("Wren", ["chromatic-orb"], ctx)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.create_encounter_map("Cave Yard", "Cave", 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")
    tools.create_monster("Foe", "Cave", template="monster-ogre")
    tools.add_participant("Wren")
    tools.add_participant("Foe")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Wren", "Foe"], current="Wren")

    result = dnd_srd_2024.spell_attack("Wren", "chromatic-orb", "Foe", ctx, roll=15)

    assert result["slot_level"] == 1
    assert character_named(app, campaign_id, "Wren").counters["slot_1"] == 1


def test_armor_training_blocks_automatic_equipment_on_purchase(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, _ctx = _prepared_wizard(app, client_factory)
    rules = rules_for("dnd-srd-2024")
    with Session(client.app.state.engine) as db:
        record(
            db,
            campaign_id,
            CurrencyChanged(
                name="Wren",
                item=rules.marketplace.currency,
                amount=200,
                cause="a test",
            ),
        )
        db.commit()
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    before = character_named(app, campaign_id, "Wren").armor

    result = tools.buy_item("Wren", "Leather Armor")

    after = character_named(app, campaign_id, "Wren")
    assert "not trained" in result["armor_warning"]
    assert after.equipped_armor != "Leather Armor"
    assert after.armor == before


def test_level_up_keeps_spent_spell_slots_spent(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)
    before = character_named(app, campaign_id, "Wren")
    assert before.counters["slot_1"] == 1
    rules = rules_for("dnd-srd-2024")
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    level_up_service.debug_grant(
        client.app.state.engine, campaign_id, rules, world, "xp", "Wren", 300
    )

    dnd_srd_2024.apply_level_up("Wren", ctx)

    after = character_named(app, campaign_id, "Wren")
    assert after.counters["slot_1"] == 2
