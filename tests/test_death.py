from __future__ import annotations

import json
import random
from dataclasses import replace

import pytest
from fastapi import FastAPI
from sqlmodel import Session, select

from cygnusloom.db.models import Event
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.death import begin_dying, death_save_due
from cygnusloom.services.events import CharacterDied, current, record
from cygnusloom.services.injuries import EffectContext, run_effects
from tests.test_combat import (
    CAIRN,
    PC,
    Rolls,
    _character,
    _fight,
    _foe,
    _hit,
    _knock_out_pc,
    _set_stat,
)
from tests.test_world import _db
from tests.turns import take_turn

from .test_dnd_srd_play import _ready_fight


def _events(app: FastAPI, campaign_id: int, kind: str) -> list[Event]:
    with Session(app.state.engine) as db:
        rows = db.exec(
            select(Event).where(Event.campaign_id == campaign_id).order_by(Event.id)
        ).all()
    return [row for row in rows if row.kind == kind]


def _add_condition_by_effect(app, campaign_id: int, condition: str) -> None:
    """Give a condition the way an injury does, so the death clock starts as it does in play."""
    with _db(app) as db:
        run_effects(
            db,
            campaign_id,
            PC,
            [{"op": "condition", "id": condition}],
            EffectContext(rng=random.Random(0), combat=CAIRN.combat, picked={}),
            "a test",
            plus=CAIRN.plus,
        )


def test_critical_damage_starts_the_one_hour_clock(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _knock_out_pc(app, campaign_id, tools)
    character = _character(app, campaign_id, PC)
    assert character.defeated is True
    assert character.dying_hours == CAIRN.combat.dying_hours == 1
    assert character.dead is False


def test_a_dying_character_dies_when_its_hour_runs_out(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _knock_out_pc(app, campaign_id, tools)
    tools.advance_time(hours=1)
    character = _character(app, campaign_id, PC)
    assert character.dead is True
    assert character.dying_hours is None


def test_a_stabilized_character_survives_the_hour(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _knock_out_pc(app, campaign_id, tools)
    result = tools.stabilize(PC, "A healer's bandages hold.")
    assert result["stabilized"] is True
    tools.advance_time(hours=5)
    character = _character(app, campaign_id, PC)
    assert character.dead is False
    assert character.dying_hours is None


def test_stabilize_refuses_a_character_who_is_not_dying(client_factory):
    _app, _campaign_id, tools = _fight(client_factory)
    with pytest.raises(InvalidInput, match="is not dying"):
        tools.stabilize(PC, "Lucky.")


def test_a_singular_bandage_name_gets_the_listed_uses_and_stabilizes(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools.give_item(PC, "Bandage")
    held = [i for i in _character(app, campaign_id, PC).items if i.name == "Bandages"]
    assert len(held) == 1 and held[0].max_uses == 3
    _knock_out_pc(app, campaign_id, tools)
    result = tools.use_item(PC, "Bandage", PC)
    assert result["stabilized"]["stabilized"] is True
    assert _character(app, campaign_id, PC).dying_hours is None


def test_a_bandage_on_someone_who_is_not_dying_is_refused_before_it_is_spent(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _foe(tools, "Bo")
    tools.give_item(PC, "Bandages")
    with pytest.raises(InvalidInput, match="is not dying"):
        tools.use_item(PC, "Bandages", "Bo")
    bandages = [i for i in _character(app, campaign_id, PC).items if i.name == "Bandages"]
    assert len(bandages) == 1 and bandages[0].uses == bandages[0].max_uses


def test_only_an_aid_item_may_be_used_on_someone_else(client_factory):
    _app, _campaign_id, tools = _fight(client_factory)
    tools.give_item(PC, "Rope")
    _foe(tools, "Bo")
    with pytest.raises(InvalidInput, match="can only be used on the character carrying it"):
        tools.use_item(PC, "Rope", "Bo")


def test_a_mortal_wound_starts_the_clock_and_aid_ends_it(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _add_condition_by_effect(app, campaign_id, "mortal_wound")
    character = _character(app, campaign_id, PC)
    assert "mortal_wound" in character.conditions
    assert character.dying_hours == 1
    tools.stabilize(PC, "A surgeon closes the wound.")
    character = _character(app, campaign_id, PC)
    assert "mortal_wound" not in character.conditions
    assert character.dying_hours is None


def test_a_mortal_wound_left_alone_kills_at_the_hour(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _add_condition_by_effect(app, campaign_id, "mortal_wound")
    tools.advance_time(hours=1)
    assert _character(app, campaign_id, PC).dead is True


def test_a_started_clock_is_kept_after_the_session_that_started_it_closes(client_factory):
    app, campaign_id, _tools = _fight(client_factory)
    with _db(app) as db:
        begin_dying(db, campaign_id, CAIRN.combat, PC)
    assert _character(app, campaign_id, PC).dying_hours == CAIRN.combat.dying_hours


def test_a_doomed_character_dies_at_once_on_a_failed_save_against_critical_damage(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _add_condition_by_effect(app, campaign_id, "doomed")
    _knock_out_pc(app, campaign_id, tools)
    character = _character(app, campaign_id, PC)
    assert character.dead is True
    assert character.dying_hours is None


def test_a_doomed_character_who_passes_the_save_is_cured_and_gains_max_hp(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _add_condition_by_effect(app, campaign_id, "doomed")
    _foe(tools, "Bo", claw="4d6")
    _set_stat(app, campaign_id, PC, "hp", 0)
    take_turn(tools, "Bo")
    _hit(tools, "Bo", PC, 6, 6, 6, 6)
    before = _character(app, campaign_id, PC).stats["hp"]
    assert before < 18

    result = replace(tools, rng=Rolls(6, 6, 6)).player_save(1)

    assert result["passed"] is True
    character = _character(app, campaign_id, PC)
    assert "doomed" not in character.conditions
    # Doomed sets max HP to the 3d6 roll if that is higher: 6+6+6 = 18.
    assert character.stats["hp"] == 18


def test_a_harmed_pc_whose_str_reaches_zero_outside_combat_dies(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _set_stat(app, campaign_id, PC, "str", 2)
    tools.harm_character(PC, "str", 2, "A fall down a well.")
    assert _character(app, campaign_id, PC).dead is True
    harmed = _events(app, campaign_id, "combat.harmed")[-1]
    assert json.loads(harmed.payload)["status"] == "dead"


def test_recovery_refuses_the_dead_and_the_dying(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _knock_out_pc(app, campaign_id, tools)
    with pytest.raises(InvalidInput, match="stabilize them first"):
        tools.recover_character(PC, "Lucky.", "Nothing.")
    tools.advance_time(hours=1)
    with pytest.raises(InvalidInput, match="dead and cannot be recovered"):
        tools.recover_character(PC, "Lucky.", "Nothing.")


def test_a_dying_character_rolls_a_death_save_at_the_start_of_a_turn(
    app: FastAPI, client_factory
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.harm_character("Rook", "hp", 99, "a test fall")
    character = _character(app, campaign_id, "Rook")
    assert character.defeated
    assert death_save_due(character)

    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")

    character = _character(app, campaign_id, "Rook")
    assert character.dead or character.stable or sum(character.counters.values()) > 0


def test_revival_returns_a_dead_character_to_play(
    app: FastAPI, client_factory
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    with Session(app.state.engine) as db:
        record(db, campaign_id, CharacterDied(name="Rook", cause="a test"))
        db.commit()
    assert _character(app, campaign_id, "Rook").dead

    result = tools.revive_character("Rook", 4, "Revivify", "Wren")

    character = _character(app, campaign_id, "Rook")
    assert result["revived"] is True
    assert not character.dead and not character.defeated
    assert current(character, "hp") == 4
