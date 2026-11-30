"""Spells that impose a condition are engine-tracked: the condition reaches every target, its
dice are rolled into the attack or save, and ending concentration takes it away.

The live failure behind these tests was Bless: the cast spent the slot and set the caster's
concentration mark, but nothing reached the targets, so the GM rolled the 1d4 by hand and the
sheet never listed a condition.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from cygnusloom.db.models import Event
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.conditions import speed_penalty
from cygnusloom.services.events import _decode_event, load_state
from tests.factories import Rolls, tools_for
from tests.test_dnd_srd import _cleric_fields
from tests.test_dnd_srd_play import _campaign

PLACE = "Cave"


def _cleric(client_factory: Callable[[], TestClient]) -> tuple[TestClient, int, Any]:
    client, campaign_id, ctx = _campaign(client_factory, name="Cleric", fields=_cleric_fields())
    dnd_srd_2024.prepare_spells("Cleric", ["bless"], ctx)
    return client, campaign_id, ctx


def _state(app: FastAPI, campaign_id: int) -> Any:
    with Session(app.state.engine) as db:
        return load_state(db, campaign_id)


def _fight(client: TestClient, campaign_id: int, ctx: Any) -> Any:
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location(PLACE, "A low cave.")
    tools.create_encounter_map("Cave Yard", PLACE, 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")
    tools.give_item("Cleric", "Mace", force=True)
    tools.create_monster("Foe", PLACE, template="monster-ogre")
    tools.create_npc(
        "Ally",
        PLACE,
        "A hired guard.",
        hp_tier="serious",
        attacks=[{"name": "Mace", "dice": "1d6+2"}],
    )
    tools.add_participant("Cleric")
    tools.add_participant("Ally")
    tools.add_participant("Foe")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Cleric", "Ally", "Foe"], current="Cleric")
    return tools


def _with_rng(ctx: Any, rng: Any) -> Any:
    return replace(ctx, world=replace(ctx.world, rng=rng))


def _with_tools_rng(tools: Any, rng: Any) -> Any:
    return replace(tools, rng=rng)


def _last_struck(app: FastAPI, campaign_id: int) -> Any:
    with Session(app.state.engine) as db:
        row = db.exec(
            select(Event)
            .where(Event.campaign_id == campaign_id, Event.kind == "combat.struck")
            .order_by(Event.id.desc())
        ).first()
    assert row is not None
    return _decode_event(row.kind, row.payload)


def test_casting_bless_puts_the_blessed_condition_on_every_target(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _cleric(client_factory)
    _fight(_client, campaign_id, ctx)
    cast = dnd_srd_2024.cast_spell("Cleric", "bless", ctx, targets=["Cleric", "Foe"])
    assert cast["imposed"] == {"Cleric": ["blessed"], "Foe": ["blessed"]}
    state = _state(app, campaign_id)
    assert "blessed" in state.characters["cleric"].conditions
    assert "blessed" in state.characters["foe"].conditions
    held = state.characters["cleric"].marks["concentration"]
    assert held["conditions"] == ["blessed"]
    assert held["targets"] == ["Cleric", "Foe"]


def test_ending_concentration_ends_the_condition_everywhere(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _cleric(client_factory)
    _fight(_client, campaign_id, ctx)
    dnd_srd_2024.cast_spell("Cleric", "bless", ctx, targets=["Cleric", "Foe"])
    dnd_srd_2024.end_concentration("Cleric", ctx)
    state = _state(app, campaign_id)
    assert "blessed" not in state.characters["cleric"].conditions
    assert "blessed" not in state.characters["foe"].conditions


def test_a_failed_concentration_save_ends_the_condition(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _cleric(client_factory)
    _fight(_client, campaign_id, ctx)
    dnd_srd_2024.cast_spell("Cleric", "bless", ctx, targets=["Cleric", "Foe"])
    dnd_srd_2024.roll_save(
        "Cleric", "con", 20, "concentration (Bless) after a club hit", _with_rng(ctx, Rolls(1, 1))
    )
    state = _state(app, campaign_id)
    assert "blessed" not in state.characters["cleric"].conditions
    assert "blessed" not in state.characters["foe"].conditions


def test_bless_needs_the_creatures_it_affects(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, _campaign_id, ctx = _cleric(client_factory)
    with pytest.raises(InvalidInput, match="name them in targets"):
        dnd_srd_2024.cast_spell("Cleric", "bless", ctx)


def test_a_blessed_save_includes_the_engines_die(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, _campaign_id, ctx = _cleric(client_factory)
    dnd_srd_2024.cast_spell("Cleric", "bless", ctx, targets=["Cleric"])
    result = dnd_srd_2024.roll_save("Cleric", "dex", 10, "a trap", _with_rng(ctx, Rolls(12, 4)))
    assert result["condition_dice"] == [{"condition": "Blessed", "amount": 4}]
    assert result["total"] == 12 + result["bonus"]
    assert result["bonus"] >= 4


def test_a_baned_save_subtracts_the_engines_die(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, _campaign_id, ctx = _cleric(client_factory)
    ctx.world.add_condition("Cleric", "baned", "a test", hazard=True)
    result = dnd_srd_2024.roll_save("Cleric", "dex", 10, "a trap", _with_rng(ctx, Rolls(12, 4)))
    assert result["condition_dice"] == [{"condition": "Baned", "amount": -4}]


def test_a_blessed_attack_roll_includes_the_engines_die(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _cleric(client_factory)
    tools = _fight(client, campaign_id, ctx)
    dnd_srd_2024.cast_spell("Cleric", "bless", ctx, targets=["Ally"])
    # Damage is rolled first, then the d20, then the condition's d4.
    _with_tools_rng(tools, Rolls(3, 10, 4)).attack("Ally", "Mace", "Foe", force=True)
    struck = _last_struck(app, campaign_id)
    assert {"label": "Blessed", "value": 4} in struck.hit_breakdown["modifiers"]


def test_exhaustion_reduces_an_attack_roll_by_its_level(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _cleric(client_factory)
    tools = _fight(client, campaign_id, ctx)
    ctx.world.add_condition("Ally", "exhaustion", "a test", hazard=True)
    ctx.world.add_condition("Ally", "exhaustion", "a test", hazard=True)
    _with_tools_rng(tools, Rolls(3, 10)).attack("Ally", "Mace", "Foe", force=True)
    struck = _last_struck(app, campaign_id)
    assert {"label": "conditions", "value": -4} in struck.hit_breakdown["modifiers"]


def test_slowed_costs_two_movement_cells(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _cleric(client_factory)
    ctx.world.add_condition("Cleric", "slowed", "a test", hazard=True)
    state = _state(app, campaign_id)
    assert speed_penalty(state.characters["cleric"], ctx.world.conditions) == 2


def test_lookup_feature_reports_the_conditions_a_spell_imposes(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, _ctx = _cleric(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    looked = tools.lookup_feature("bless")
    assert looked["imposes"] == ["blessed"]
