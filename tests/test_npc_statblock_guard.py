"""A statblock-less NPC keeps the rule set's 1-hit-point placeholder until the GM gives it a
statblock or an HP tier. The live failure behind these tests was a trapper created as an
ordinary NPC: he joined a fight at 1/1, and the only repair the GM found was deleting him and
rebuilding him from the Scout statblock, which lost the personality, the knowledge record, and
his pronouns.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import load_state
from tests.factories import close_opening, tools_for
from tests.test_dnd_srd import _wizard

RULE_SET = "dnd-srd-2024"
PLACE = "Mossbell Hollow"


def _npc_campaign(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> tuple[TestClient, int, object, object]:
    """A D&D campaign whose opening is closed, with the rule set's tools ready."""
    client, campaign_id, ctx = _wizard(app, client_factory)
    close_opening(client, campaign_id)
    return client, campaign_id, tools_for(client.app, campaign_id, rule_set=RULE_SET), ctx


def _named(engine: object, campaign_id: int, name: str) -> object:
    with Session(engine) as db:
        return load_state(db, campaign_id).named(name)


def _state(engine: object, campaign_id: int) -> object:
    with Session(engine) as db:
        return load_state(db, campaign_id)


def _cave_encounter(tools: object) -> None:
    tools.create_location("Cave", "A low cave.")
    tools.create_encounter_map("Cave Yard", "Cave", 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")


def test_a_statblock_less_npc_reports_the_placeholder_hp(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, tools, _ = _npc_campaign(app, client_factory)
    result = tools.create_npc("Dannik Fray", PLACE, "A lean trapper with a shortbow.")
    assert result["statblock"] is None
    assert result["hp"] == 1
    assert "1 hit point" in result["notice"]
    assert "update_npc" in result["notice"]
    npc = _named(client.app.state.engine, campaign_id, "Dannik Fray")
    assert npc.stats["hp"] == 1
    assert npc.hp_tier == ""


def test_a_tier_given_at_creation_is_recorded_and_reported(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, tools, _ = _npc_campaign(app, client_factory)
    result = tools.create_npc(
        "Dannik Fray", PLACE, "A lean trapper with a shortbow.", hp_tier="serious"
    )
    assert result["hp"] == 22
    assert "notice" not in result
    npc = _named(client.app.state.engine, campaign_id, "Dannik Fray")
    assert npc.stats["hp"] == 22
    assert npc.hp_tier == "serious"


def test_update_npc_gives_a_statblock_less_npc_an_hp_tier(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, tools, _ = _npc_campaign(app, client_factory)
    tools.create_npc("Dannik Fray", PLACE, "A lean trapper with a shortbow.")
    result = tools.update_npc("Dannik Fray", hp_tier="elite")
    assert result["hp_tier"] == "elite"
    assert result["hp"] == 45
    npc = _named(client.app.state.engine, campaign_id, "Dannik Fray")
    assert npc.stats["hp"] == 45
    assert npc.hp_tier == "elite"


def test_update_npc_keeps_the_npc_and_its_knowledge(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, tools, _ = _npc_campaign(app, client_factory)
    tools.create_npc(
        "Dannik Fray",
        PLACE,
        "A lean trapper with a shortbow.",
        personality="curious and full of questions",
        pronouns="he/him",
        summary="A trapper hunting the Cragmaw.",
    )
    tools.update_npc("Dannik Fray", hp_tier="serious", armor=13)
    npc = _named(client.app.state.engine, campaign_id, "Dannik Fray")
    assert npc.personality == "curious and full of questions"
    assert npc.pronouns == "he/him"
    assert npc.armor == 13
    assert npc.stats["hp"] == 22
    known = _state(client.app.state.engine, campaign_id)
    assert known.known["dannik fray"].summary == "A trapper hunting the Cragmaw."


def test_update_npc_refuses_a_tier_on_a_statblock_creature(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, _campaign_id, tools, _ = _npc_campaign(app, client_factory)
    tools.create_monster("Grub", PLACE, template="monster-goblin-warrior")
    with pytest.raises(InvalidInput, match="statblock"):
        tools.update_npc("Grub", hp_tier="serious")


def test_an_encounter_refuses_an_npc_at_the_placeholder_hp(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, _campaign_id, tools, _ = _npc_campaign(app, client_factory)
    _cave_encounter(tools)
    tools.create_npc("Dannik Fray", PLACE, "A lean trapper with a shortbow.")
    with pytest.raises(InvalidInput, match="1 hit point"):
        tools.add_participant("Dannik Fray")
    tools.update_npc("Dannik Fray", hp_tier="serious")
    assert tools.add_participant("Dannik Fray")["added"] == "Dannik Fray"


def test_a_bestiary_statblock_needs_no_tier(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, _campaign_id, tools, _ = _npc_campaign(app, client_factory)
    _cave_encounter(tools)
    tools.create_monster("Grub", "Cave", template="monster-goblin-warrior")
    assert tools.add_participant("Grub")["added"] == "Grub"
