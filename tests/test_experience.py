"""Experience is paid once, and a fight pays what its fallen foes are worth.

A live Phandelver campaign found the GM re-awarding experience for the same sentries, the same
rescue, and the same standoff on consecutive turns. These tests cover the engine's answer: an
award carries a cause and may carry a unique key, an identical amount paid the same day needs
`force`, and an ended encounter leaves one pool that pays the bestiary experience (or the
adventure's stated total) to the party once.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from cygnusloom.db.models import Event
from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services import level_up as level_up_service
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import EncounterEnded, ExperienceAwarded, decode, load_state
from cygnusloom.services.experience import party_shares
from cygnusloom.services.state import CampaignState
from cygnusloom.services.tools import run_tool
from cygnusloom.services.views import world_state_text
from cygnusloom.services.world_support import set_campaign_options

from .factories import (
    close_opening,
    create_campaign_direct,
    create_character_direct,
    rules_for,
    signed_in_client,
    tools_for,
)
from .test_dnd_srd_play import FIGHTER_FIELDS

DND = "dnd-srd-2024"


def _campaign(
    client_factory: Callable[[], TestClient],
) -> tuple[TestClient, int, Any]:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template="testhollow", rule_set=DND)
    create_character_direct(client, campaign_id, name="Rook", fields=FIGHTER_FIELDS)
    close_opening(client, campaign_id)
    rules = rules_for(DND)
    world = client.app.state.content.world_content("testhollow", DND)
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    return client, campaign_id, ctx


def _campaign_state(app: FastAPI, campaign_id: int) -> Any:
    with Session(app.state.engine) as db:
        return load_state(db, campaign_id)


def _fight_and_end(
    tools: Any,
    templates: list[str],
    *,
    invented: list[str] = (),
    party: tuple[str, ...] = ("Rook",),
) -> None:
    tools.create_location("Cave", "A low cave.")
    tools.create_encounter_map("Cave Yard", "Cave", 10, 10, "Open stone.")
    for name in party:
        tools.move_actor(name, "Cave")
    tools.start_encounter("Cave Yard")
    for index, template in enumerate(templates, start=1):
        name = f"Foe {index}"
        tools.create_monster(name, "Cave", template=template)
        tools.add_participant(name)
        tools.harm_character(name, "hp", 999, "a test", force=True)
    for index, name in enumerate(invented, start=1):
        tools.create_npc(name, "Cave", "A bandit with a chipped blade.", hp_tier="average")
        tools.add_participant(name)
        tools.harm_character(name, "hp", 999, "a test", force=True)
    for name in party:
        tools.add_participant(name)
    tools.end_encounter()


def _orientation(app: FastAPI, campaign_id: int) -> str:
    rules = rules_for(DND)
    state = _campaign_state(app, campaign_id)
    return world_state_text(
        state,
        rules.campaign,
        counters=rules.counters,
        levels=rules.level_ups,
        monsters=rules.monsters,
    )


def test_an_ended_encounter_waits_with_the_bestiary_experience_of_its_fallen(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=DND)
    _fight_and_end(tools, ["monster-goblin-warrior", "monster-wolf"])

    state = _campaign_state(app, campaign_id)
    [pool] = list(state.encounter_experience.values())
    assert len(pool.defeated) == 2
    assert "worth 100 XP" in _orientation(app, campaign_id)

    result = dnd_srd_2024.award_encounter_xp(ctx)

    assert result["total"] == 100
    assert result["awards"] == [{"character": "Rook", "amount": 100}]
    assert _campaign_state(app, campaign_id).characters["rook"].counters["xp"] == 100
    assert "Experience already paid" in _orientation(app, campaign_id)
    paid = _orientation(app, campaign_id)
    assert "paid in full" in paid and pool.defeated[0] in paid
    assert "worth 100 XP" not in _orientation(app, campaign_id)
    with pytest.raises(InvalidInput, match="no encounter experience is waiting"):
        dnd_srd_2024.award_encounter_xp(ctx)


def test_the_adventure_total_is_divided_and_paid_once(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=DND)
    _fight_and_end(tools, ["monster-ogre"])

    result = dnd_srd_2024.award_encounter_xp(ctx, amount=1250, cause="clearing the warren")

    assert result["total"] == 1250
    assert result["awards"] == [{"character": "Rook", "amount": 1250}]
    state = _campaign_state(app, campaign_id)
    assert state.characters["rook"].counters["xp"] == 1250
    with pytest.raises(InvalidInput, match="no encounter experience is waiting"):
        dnd_srd_2024.award_encounter_xp(ctx, amount=1250)


def test_a_foe_without_a_statblock_leaves_the_adventure_to_state_the_award(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=DND)
    _fight_and_end(tools, [], invented=["Hooded Stranger"])

    orientation = _orientation(app, campaign_id)
    assert "none has a bestiary value" in orientation

    with pytest.raises(InvalidInput, match="call award_xp"):
        dnd_srd_2024.award_encounter_xp(ctx)

    result = dnd_srd_2024.award_encounter_xp(ctx, amount=200, cause="breaking the bandits")
    assert result["awards"] == [{"character": "Rook", "amount": 200}]


def test_a_milestone_campaign_refuses_encounter_experience(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    with Session(client.app.state.engine) as db:
        set_campaign_options(
            db,
            campaign_id,
            rules_for(DND).campaign,
            {"xp_rate": "Standard", "leveling": "Milestone"},
            replace=True,
        )
        db.commit()
    tools = tools_for(client.app, campaign_id, rule_set=DND)
    _fight_and_end(tools, ["monster-goblin-warrior"])

    with pytest.raises(InvalidInput, match="milestone_level"):
        dnd_srd_2024.award_encounter_xp(ctx)


def test_experience_made_by_an_older_log_has_no_encounter_pool() -> None:
    # BACKWARDS-COMPATIBILITY: 5 - an encounter ended before the roster was recorded leaves
    # no pool rather than inventing one from the current state.
    event = EncounterEnded(reason="an older log")
    state = CampaignState()
    event.apply(state, 1)
    assert state.encounter_experience == {}


def test_party_shares_pay_the_remainder_without_losing_a_point() -> None:
    assert party_shares(100, ["A", "B"]) == [("A", 50), ("B", 50)]
    assert party_shares(101, ["A", "B"]) == [("A", 51), ("B", 50)]
    assert party_shares(2, ["A", "B", "C"]) == [("A", 1), ("B", 1), ("C", 0)]
    assert party_shares(0, ["A"]) == []


def test_an_encounter_award_is_divided_among_every_player_character(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from .test_multiplayer_srd_stress import _party

    clients, campaign_id = _party(client_factory, size=2)
    owner = clients[0]
    tools = tools_for(owner.app, campaign_id, rule_set=DND)
    _fight_and_end(tools, ["monster-goblin-warrior", "monster-wolf"], party=("Ada", "Brenna"))
    rules = rules_for(DND)
    ctx = level_up_service.tool_context(
        owner.app.state.engine,
        campaign_id,
        rules,
        owner.app.state.content.world_content("testhollow", DND),
    )

    result = dnd_srd_2024.award_encounter_xp(ctx)

    assert result["total"] == 100
    assert result["awards"] == [
        {"character": "Ada", "amount": 50},
        {"character": "Brenna", "amount": 50},
    ]
    state = _campaign_state(owner.app, campaign_id)
    assert state.characters["ada"].counters["xp"] == 50
    assert state.characters["brenna"].counters["xp"] == 50


def test_the_award_log_names_what_was_paid_and_the_gm_sees_it(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    dnd_srd_2024.award_xp("Rook", 100, ctx, "three goblin raiders", award="ambush")

    orientation = _orientation(app, campaign_id)
    assert "Rook has 100 of 300 experience" in orientation
    assert "Rook +100 for three goblin raiders (day 1)" in orientation
    assert "Never pay the same challenge again" in orientation
    with Session(client.app.state.engine) as db:
        events = [
            event
            for row in db.exec(select(Event).where(Event.campaign_id == campaign_id)).all()
            if (event := decode(row)).kind == "experience.awarded"
        ]
    assert isinstance(events[0], ExperienceAwarded)
    assert events[0].award == "ambush"


def test_the_gm_can_read_the_award_history_newest_first(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    dnd_srd_2024.award_xp("Rook", 50, ctx, "the briar blind", award="briar-blind")
    dnd_srd_2024.award_xp("Rook", 100, ctx, "delivering the wagon", award="wagon")
    tools = tools_for(client.app, campaign_id, rule_set=DND)

    result = tools.experience_history()

    assert result["matched"] == 2
    assert result["total"] == 2
    assert [entry["amount"] for entry in result["awards"]] == [100, 50]
    assert result["awards"][0] == {
        "character": "Rook",
        "amount": 100,
        "xp_after": 150,
        "cause": "delivering the wagon",
        "day": 1,
        "award": "wagon",
        "encounter": "",
    }
    assert tools.experience_history(query="briar")["awards"][0]["award"] == "briar-blind"
    limited = tools.experience_history(limit=1)
    assert len(limited["awards"]) == 1
    assert limited["more"] == 1
    assert tools.experience_history(character="Someone")["matched"] == 0


def test_the_history_tool_is_offered_and_binds_to_the_world(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, _campaign_id, ctx = _campaign(client_factory)
    dnd_srd_2024.award_xp("Rook", 50, ctx, "the briar blind", award="briar-blind")
    tool_calls = rules_for(DND).tool_calls
    assert "experience_history" in tool_calls

    run = asyncio.run(
        run_tool(
            tool_calls,
            ToolRequest(id="1", name="experience_history", arguments='{"query": "briar"}'),
            ctx=ctx,
        )
    )

    payload = json.loads(run.output)
    assert payload["matched"] == 1
    assert payload["awards"][0]["award"] == "briar-blind"


def test_milestone_levels_are_levels_not_experience_awards(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    with Session(client.app.state.engine) as db:
        set_campaign_options(
            db,
            campaign_id,
            rules_for(DND).campaign,
            {"xp_rate": "Standard", "leveling": "Milestone"},
            replace=True,
        )
        db.commit()
    dnd_srd_2024.milestone_level("Rook", ctx, "closing the chapter")
    tools = tools_for(client.app, campaign_id, rule_set=DND)

    result = tools.experience_history()

    assert result["awards"] == []
    assert result["total"] == 0
    assert _campaign_state(app, campaign_id).characters["rook"].counters["xp"] == 300


def test_wwn_experience_records_its_cause_and_award_key(
    client_factory: Callable[[], TestClient],
) -> None:
    from cygnusloom.rules import wwn

    from .test_wwn_advancement import _campaign as _wwn_campaign

    app, campaign_id = _wwn_campaign(client_factory)
    rules = rules_for("worldswithoutnumber")
    world = app.state.content.world_content("unwritten-world", "worldswithoutnumber")
    ctx = level_up_service.tool_context(app.state.engine, campaign_id, rules, world)

    result = wwn.gain_xp("Wren", 3, "surviving the reed margin", ctx, award="session 4")

    assert result["xp"] == 3
    state = _campaign_state(app, campaign_id)
    assert state.experience_awards[-1].cause == "surviving the reed margin"
    assert state.experience_awards[-1].award == "session 4"
    with pytest.raises(InvalidInput, match="already been paid"):
        wwn.gain_xp("Wren", 3, "surviving the reed margin", ctx, award="session 4")
