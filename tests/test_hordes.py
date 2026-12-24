"""Hordes: the PbtA zombie-survival ruleset and its engine additions."""

from __future__ import annotations

import asyncio
import json

import pytest

from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules.context import ToolContext
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    CampaignClockEnded,
    CampaignClockStarted,
    MoveMade,
    decode,
    events_since,
    load_state,
    name_key,
)
from cygnusloom.services.tools import Ask, ToolRun, run_tool
from tests.factories import (
    character_named,
    close_opening,
    create_campaign_direct,
    create_character_direct,
    db,
    rules_for,
    signed_in_client,
    tools_for,
)

WORLD = "unwritten-apocalypse"
RULE_SET = "hordes"
FIELDS = {
    "template-playbook": "soldier",
    "stat-grit": "1",
    "stat-reflexes": "2",
    "stat-wits": "1",
    "stat-presence": "0",
    "stat-know_how": "-1",
    "field-drive-freeform": "Keep the shelter alive through the winter.",
    "field-burden-freeform": "A promise to a sister who never came home.",
    "field-scar-freeform": "A cut across the left hand.",
    "field-look-freeform": "Mud on the boots and a sheriff's badge in the pocket.",
    "field-background-freeform": "County sheriff before the fall.",
    "field-shelter_duty-freeform": "Watch the gate.",
    "field-personal_item-freeform": "A sheriff's badge.",
}


def _campaign(client_factory, *, name: str = "Ada", fields=FIELDS):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, rule_set=RULE_SET, world_template=WORLD
    )
    create_character_direct(client, campaign_id, name=name, fields=fields)
    close_opening(client, campaign_id)
    tools = tools_for(client.app, campaign_id, rule_set=RULE_SET)
    return client, campaign_id, tools


def test_a_clock_the_gm_names_with_an_article_is_not_doubled():
    started = CampaignClockStarted(
        id="the pack closes in",
        name="The pack closes in",
        definition="The pack closes in",
        segments=6,
        filled=1,
    )
    assert started.render() == "The pack closes in clock begins at 1 of 6."

    plain = CampaignClockStarted(id="noise", name="Noise", definition="noise", segments=6)
    assert plain.render() == "The Noise clock begins at 0 of 6."

    ended = CampaignClockEnded(id="the pack closes in", name="The pack closes in")
    assert ended.render() == "The pack closes in clock ends."


def test_a_hordes_character_gets_a_playbook_kit_and_loaded_firearm(client_factory):
    client, campaign_id, _tools = _campaign(client_factory)

    character = character_named(client.app, campaign_id, "Ada")
    assert character.stats["grit"] == 2
    assert character.skills["firearms"] == 1
    assert "radio-operation" in character.features

    pistol = next(item for item in character.items if name_key(item.name) == "pistol")
    assert pistol.capacity == 12
    assert pistol.loaded == 12
    assert pistol.caliber == "9mm"


def test_a_hordes_move_records_its_band_and_practice(client_factory):
    client, campaign_id, tools = _campaign(client_factory)

    result = tools.roll_move("assess", "Ada", roll=7)
    assert result["band"] == "7-9"

    with db(client.app) as session:
        moves = [
            decode(event)
            for event in events_since(session, campaign_id)
            if event.kind == MoveMade.kind
        ]
    assert moves
    assert moves[-1].band == "7-9"


def test_shoot_harms_a_threat_spends_ammo_and_raises_noise(client_factory):
    client, campaign_id, tools = _campaign(client_factory)
    tools.create_threat("walker", name="the walker")

    result = tools.roll_move(
        "shoot", "Ada", roll=8, target="the walker", weapon="pistol"
    )
    assert result["band"] == "10+"

    threat = tools.get_threat("the walker")
    assert threat["harm"] == 0
    assert threat["broken"] is True
    pistol = next(
        item
        for item in character_named(client.app, campaign_id, "Ada").items
        if name_key(item.name) == "pistol"
    )
    assert pistol.loaded == 11
    clocks = tools.list_clocks()["clocks"]
    assert any(clock["id"] == "noise" and clock["filled"] >= 1 for clock in clocks)


def test_harm_crosses_the_wounded_and_dying_thresholds(client_factory):
    client, campaign_id, tools = _campaign(client_factory)

    tools.apply_harm("Ada", 4, "a deep bite", armor=0)
    character = character_named(client.app, campaign_id, "Ada")
    assert character.counters["harm"] == 4
    assert "wounded" in character.conditions

    tools.apply_harm("Ada", 2, "a second bite", armor=0)
    character = character_named(client.app, campaign_id, "Ada")
    assert character.counters["harm"] == 6
    assert "dying" in character.conditions
    assert character.dying_hours == 24


def test_clocks_threats_and_vehicles(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)

    tools.start_clock("noise")
    tools.advance_clock("noise", 3, "a gunshot")
    assert any(
        clock["id"] == "noise" and clock["filled"] == 3
        for clock in tools.list_clocks()["clocks"]
    )

    tools.create_threat("horde", name="the tide", magnitude=2)
    split = tools.split_horde("the tide", zombie="walker", count=2)
    assert split["zombies"]
    assert len(tools.list_threats()["threats"]) == 3

    tools.create_vehicle("pickup", name="the blue pickup")
    damaged = tools.damage_vehicle("the blue pickup", 2)
    assert damaged["condition"] < damaged["condition_max"]
    refuelled = tools.refuel_vehicle("the blue pickup", 1)
    assert refuelled["fuel"] >= 1


def test_crafting_and_shelter_improvements(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    for item in ("toolkit", "9mm-components", "parts"):
        tools.give_item("Ada", item)

    crafted = tools.craft("Ada", "reload-9mm", 8)
    assert crafted["success"] is True
    assert crafted["output"] == "9mm-rounds"

    built = tools.improve_site("The Shelter", "barricade", "Ada", 8)
    assert built["completed"] is True
    assert any(
        improvement["improvement"] == "barricade"
        for improvement in tools.list_improvements("The Shelter")["improvements"]
    )


def test_an_improvement_with_missing_parts_is_invalid_input(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)

    with pytest.raises(InvalidInput, match="lacks 'parts'"):
        tools.improve_site("The Shelter", "barricade", "Ada", 8)


def test_a_safe_night_rest_clears_one_harm(client_factory):
    client, campaign_id, tools = _campaign(client_factory)
    tools.apply_harm("Ada", 4, "a deep bite", armor=0)

    tools.rest("night", reason="a safe night behind the barricade")

    assert character_named(client.app, campaign_id, "Ada").counters["harm"] == 3


def test_a_move_takes_a_threat_by_reference(client_factory):
    """A single monster is a threat, so aiming a move at one used to be refused as
    'a threat, not a character'. The tool layer resolves an actor ref now, and the move
    itself is handed the name it looks the target up by."""
    client, campaign_id, tools = _campaign(client_factory)
    tools.create_threat("walker", name="the walker")
    with db(client.app) as session:
        state = load_state(session, campaign_id)
    monster = next(iter(state.threats.values()))
    pc = state.pcs()[0]
    ctx = ToolContext(
        world=tools,
        speak=_never_awaited,
        ooc=lambda no_narration: None,
        rules={},
        lookup_tools={},
    )
    request = ToolRequest(
        id="call_1",
        name="roll_move",
        arguments=json.dumps(
            {
                "prompt": "Shoot the walker.",
                "move": "shoot",
                "character": pc.ref,
                "target": monster.ref,
                "weapon": "pistol",
            }
        ),
    )

    run = asyncio.run(run_tool(rules_for(RULE_SET).tool_calls, request, None, ctx))

    assert isinstance(run, Ask), run
    assert run.dice == "2d6"
    # The threat's ref reached the move as its display name, which is what the move looks the
    # target up by.
    assert run.target == "the walker"


async def _never_awaited(*_args: object) -> None:
    return None


def test_a_retried_move_reuses_the_roll_the_player_reported(client_factory):
    """A live shot asked the player to roll; the GM's retry forgot the target, failed, and
    then asked for the same roll again. A reported roll is kept on the turn, so a retried
    call resolves with those dice instead of prompting twice for one action."""
    client, campaign_id, tools = _campaign(client_factory)
    tools.create_threat("walker", name="the walker")
    with db(client.app) as session:
        state = load_state(session, campaign_id)
    monster = next(iter(state.threats.values()))
    pc = state.pcs()[0]

    class _WithReportedRoll:
        """The tool layer only needs the lookup; everything else comes from the real tools."""

        def reported_roll(
            self, tool: str, move: str, character: str, **matching: str
        ) -> dict:
            del matching
            return {
                "tool": tool,
                "move": move,
                "character": character,
                "total": 9,
                "dice": [4, 5],
            }

        def __getattr__(self, name: str):
            return getattr(tools, name)

    ctx = ToolContext(
        world=_WithReportedRoll(),
        speak=_never_awaited,
        ooc=lambda no_narration: None,
        rules={},
        lookup_tools={},
    )
    request = ToolRequest(
        id="call_1",
        name="roll_move",
        arguments=json.dumps(
            {
                "prompt": "Shoot the walker.",
                "move": "shoot",
                "character": pc.ref,
                "target": monster.ref,
                "weapon": "pistol",
            }
        ),
    )

    run = asyncio.run(run_tool(rules_for(RULE_SET).tool_calls, request, None, ctx))

    assert isinstance(run, ToolRun), run
    data = json.loads(run.output)
    assert "error" not in data, run.output
    # The reported dice are the roll; the engine adds the move's stat and skill to it.
    assert data["roll"] == 9
    assert data["band"] == "10+"


def test_a_hordes_fight_creates_no_encounter_or_turn_events(client_factory):
    client, campaign_id, tools = _campaign(client_factory)
    tools.create_threat("walker", name="the walker")
    tools.roll_move("shoot", "Ada", roll=8, target="the walker", weapon="pistol")

    with db(client.app) as session:
        kinds = {row.kind for row in events_since(session, campaign_id)}
    assert "move.made" in kinds
    assert "threat.harmed" in kinds
    assert "campaign_clock.advanced" in kinds
    assert not any(
        kind.startswith(("encounter.", "initiative."))
        or kind in {"combat.struck", "combat.save_rolled", "combat.group_break_resolved"}
        for kind in kinds
    )
