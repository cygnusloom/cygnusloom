"""Opportunity attacks: a reaction strike when a creature leaves another's reach.

The engine resolves both sides of the table through the same reaction check. A player
character's strike asks that player for their own d20 through ``player_attack``; an NPC's or a
GM-played hireling's rolls in the engine through ``attack`` or ``hireling_attack``. Either way the
strike spends the reactor's reaction, never the turn's attack action.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from cygnusloom.db.models import Event
from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import decode
from cygnusloom.services.tools import Ask, RollAnswer, ToolRun, run_tool

from .factories import Rolls, handle_of, rules_for, tools_for
from .test_dnd_srd_play import _campaign, _fight, _state
from .turns import next_turn, take_turn

ROOK = "Rook"
FOE = "Foe"


def _placed_fight(
    client_factory: Callable[[], TestClient],
    *,
    monster: str = "monster-ogre",
    foe_first: bool = False,
) -> tuple[TestClient, int, object, object]:
    """A fight with both combatants on the map and nobody acting yet. Rook wins initiative
    unless `foe_first` asks for the foe's turn to come first."""
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id, monster=monster)
    tools.place_participant(ROOK, 5, 5)
    tools.place_participant(FOE, 6, 5)
    rolls = Rolls(1, 20) if foe_first else Rolls(20, 1)
    initiative = replace(ctx, world=replace(ctx.world, rng=rolls))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == (FOE if foe_first else ROOK)
    return client, campaign_id, ctx, tools


def _struck_events(app: FastAPI, campaign_id: int) -> list[object]:
    with Session(app.state.engine) as db:
        rows = db.exec(
            select(Event).where(Event.campaign_id == campaign_id, Event.kind == "combat.struck")
        ).all()
    return [decode(row) for row in rows]


def test_an_npc_spends_its_reaction_to_strike_a_character_leaving_its_reach(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx, tools = _placed_fight(
        client_factory, monster="monster-goblin-warrior"
    )
    take_turn(tools, ROOK)
    moved = tools.place_participant(ROOK, 9, 5)
    assert moved["moved_from"] == {"column": 5, "row": 5}

    result = tools.attack(FOE, "Scimitar", ROOK, reaction=True)

    assert result["target"] == ROOK
    state = _state(client.app, campaign_id)
    assert state.encounter is not None
    # The goblin's reaction is spent, but its attack action and the turn's budget are not.
    assert state.encounter.reactions_used == {"foe": 1}
    assert state.encounter.attacked == 0
    assert state.encounter.actions_used == 0
    struck = _struck_events(client.app, campaign_id)[-1]
    assert struck.reaction is True
    assert "opportunity attack" in struck.render()
    with pytest.raises(InvalidInput, match="no reaction left"):
        tools.attack(FOE, "Scimitar", ROOK, reaction=True)


def test_a_player_rolls_their_opportunity_attack_on_an_npcs_turn(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, ctx, tools = _placed_fight(client_factory)
    take_turn(tools, FOE)
    tools.place_participant(FOE, 2, 2)  # the ogre turns and leaves Rook's reach
    rules = rules_for("dnd-srd-2024")
    request = ToolRequest(
        id="call-1",
        name="player_attack",
        arguments=json.dumps(
            {
                "prompt": "The ogre lumbers away; you can strike as it turns.",
                "character": handle_of(client.app, campaign_id, ROOK),
                "target": handle_of(client.app, campaign_id, FOE),
                "weapon": "Greatsword",
                "reaction": True,
            }
        ),
    )

    # Without the reaction flag, an attack outside Rook's turn is refused to the GM.
    plain = ToolRequest(
        id="call-2",
        name="player_attack",
        arguments=json.dumps({"target": handle_of(client.app, campaign_id, FOE), "weapon": "Greatsword", "prompt": "Strike."}),
    )
    refused = asyncio.run(run_tool(rules.tool_calls, plain, None, ctx))
    assert isinstance(refused, ToolRun)
    assert "it is Foe's turn" in refused.output

    ask = asyncio.run(run_tool(rules.tool_calls, request, None, ctx))
    assert isinstance(ask, Ask)
    assert ask.character == ROOK
    assert ask.dice == "1d20"
    assert ask.decline == "Hold your reaction"
    assert "keep your reaction" in ask.decline_text

    run = asyncio.run(run_tool(rules.tool_calls, request, RollAnswer(total=18), ctx))
    assert isinstance(run, ToolRun)
    assert json.loads(run.output)["target"] == FOE
    state = _state(client.app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {"rook": 1}
    # The prompt answered during the ogre's turn did not spend the ogre's attack action.
    assert state.encounter.attacked == 0
    struck = _struck_events(client.app, campaign_id)[-1]
    assert struck.reaction is True
    # Rook's reaction is gone, so a second opportunity attack is refused before a prompt.
    again = asyncio.run(run_tool(rules.tool_calls, request, None, ctx))
    assert isinstance(again, ToolRun)
    assert "no reaction left" in again.output


def test_a_normal_attack_prompt_does_not_offer_to_decline(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, ctx, tools = _placed_fight(client_factory)
    take_turn(tools, ROOK)
    rules = rules_for("dnd-srd-2024")
    request = ToolRequest(
        id="call-1",
        name="player_attack",
        arguments=json.dumps(
            {
                "prompt": "Strike the ogre.",
                "character": handle_of(client.app, campaign_id, ROOK),
                "target": handle_of(client.app, campaign_id, FOE),
                "weapon": "Greatsword",
            }
        ),
    )
    ask = asyncio.run(run_tool(rules.tool_calls, request, None, ctx))
    assert isinstance(ask, Ask)
    assert ask.decline == ""
    assert ask.decline_text == ""


def test_a_player_can_hold_their_reaction_instead(
    client_factory: Callable[[], TestClient],
) -> None:
    """The player answers an opportunity-attack prompt with Hold your reaction: nothing is
    rolled or spent, and the GM is told the strike did not happen."""
    from .factories import answer, send_message
    from .test_encounters import _npc_turn_stream
    from .test_tools import _recording_provider, _script

    client, campaign_id, _ctx, _tools = _placed_fight(
        client_factory, monster="monster-goblin-warrior", foe_first=True
    )
    app = client.app
    recorder = _recording_provider()
    app.state.providers = lambda model_id: (recorder, model_id)
    script = _script(
        {"text": "Rook watches Grik over her blade."},
        {
            "rounds": [
                [
                    {
                        "name": "place_participant",
                        "arguments": {
                            "ref": handle_of(client.app, campaign_id, FOE),
                            "column": 9,
                            "row": 5,
                        },
                    },
                    {
                        "name": "player_attack",
                        "arguments": {
                            "prompt": "Grik turns to run. Strike as he leaves?",
                            "character": handle_of(client.app, campaign_id, ROOK),
                            "target": handle_of(client.app, campaign_id, FOE),
                            "weapon": "Greatsword",
                            "reaction": True,
                        },
                    },
                ]
            ],
            "text": "Grik turns to run.",
        },
    )
    assert send_message(client, campaign_id, script).status_code == 303
    lines = _npc_turn_stream(client, campaign_id, FOE)
    assert lines[-1]["type"] == "prompt"

    page = client.get(f"/campaigns/{campaign_id}").text
    assert "Hold your reaction" in page
    assert 'name="kind" value="decline"' in page

    events = answer(client, campaign_id, "decline")

    assert events[-1]["type"] == "saved"
    state = _state(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {}
    assert not _struck_events(app, campaign_id)
    declined = [
        str(message.get("content"))
        for call in recorder.calls
        for message in call["messages"]
        if message.get("role") == "tool" and '"declined"' in str(message.get("content"))
    ]
    assert declined and "reaction is kept" in declined[-1]


def test_a_gm_played_hireling_makes_its_opportunity_attack(
    client_factory: Callable[[], TestClient],
) -> None:
    from .test_hireling_turns import _set_flag

    client, campaign_id, ctx = _campaign(client_factory)
    app = client.app
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    # A hireling joins at the employer's place, so Rook must be there before the fight.
    tools.create_location("Cave", "A low cave.")
    tools.move_actor(ROOK, "Cave")
    tools.hire_hireling(
        "Hesta",
        ROOK,
        0,
        "A dwarf cleric, steady with a mace and a bright holy symbol.",
        character={
            "templates": {"species": "human", "background": "soldier", "class": "cleric"},
            "stats": {"str": 12, "dex": 10, "con": 13, "int": 10, "wis": 15, "cha": 11},
            "feature_choices": {"background-asi-soldier:scores": ["str", "dex", "con"]},
        },
    )
    tools.give_item("Hesta", "Mace")
    tools.create_encounter_map("Cave Yard", "Cave", 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")
    tools.create_monster(FOE, "Cave", template="monster-ogre")
    for name in (ROOK, "Hesta", FOE):
        tools.add_participant(name)
    for name, column, row in ((ROOK, 5, 5), ("Hesta", 7, 5), (FOE, 6, 5)):
        tools.place_participant(name, column, row)
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(20, 1, 1)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == ROOK
    take_turn(tools, FOE)
    # The campaign gives the hireling's turns to the GM only after the test has cycled turns
    # with her still under the player's control.
    _set_flag(app, campaign_id, True)
    tools.place_participant(FOE, 2, 2)  # the ogre leaves Hesta's reach

    result = tools.hireling_attack("Hesta", FOE, "Mace", reaction=True)

    assert result["target"] == FOE
    state = _state(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {"hesta": 1}
    assert state.encounter.attacked == 0


def test_an_opportunity_attack_needs_a_leaving_move_and_an_unspent_reaction(
    client_factory: Callable[[], TestClient],
) -> None:
    _client, _campaign_id, _ctx, tools = _placed_fight(client_factory)
    take_turn(tools, ROOK)
    with pytest.raises(InvalidInput, match="has not moved out of reach"):
        tools.attack(FOE, "Greatclub", ROOK, reaction=True)
    # Stepping around within reach does not leave it.
    tools.place_participant(ROOK, 6, 6)
    with pytest.raises(InvalidInput, match="still within"):
        tools.attack(FOE, "Greatclub", ROOK, reaction=True)


def test_the_disengage_action_prevents_opportunity_attacks_until_the_next_turn(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx, tools = _placed_fight(client_factory)
    take_turn(tools, ROOK)
    spent = tools.use_turn_resource(ROOK, "action", "Disengage", disengage=True)
    assert spent["disengage"] is True
    tools.place_participant(ROOK, 9, 5)

    with pytest.raises(InvalidInput, match="Disengage"):
        tools.attack(FOE, "Greatclub", ROOK, reaction=True)

    # Rook's next turn ends the Disengage, and the reaction they never spent comes back anyway.
    next_turn(tools, ROOK)
    state = _state(client.app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.disengaged == {}
    assert state.encounter.reactions_used == {}


def test_a_ranged_weapon_cannot_make_an_opportunity_attack(
    client_factory: Callable[[], TestClient],
) -> None:
    _client, _campaign_id, _ctx, tools = _placed_fight(client_factory)
    tools.give_item(ROOK, "Longbow")
    take_turn(tools, FOE)
    tools.place_participant(FOE, 2, 2)
    with pytest.raises(InvalidInput, match="must be a melee attack"):
        tools.player_attack(character=ROOK, target=FOE, weapon="Longbow", reaction=True)


def test_a_rule_set_without_opportunity_attacks_refuses_a_reaction_attack(
    client_factory: Callable[[], TestClient],
) -> None:
    _client, _campaign_id, _ctx, tools = _placed_fight(client_factory)
    take_turn(tools, ROOK)
    tools.place_participant(ROOK, 9, 5)
    assert tools.combat is not None
    world = replace(tools, combat=replace(tools.combat, opportunity_attacks=False))
    with pytest.raises(InvalidInput, match="has no opportunity attacks"):
        world.attack(FOE, "Greatclub", ROOK, reaction=True)


def test_a_reaction_attack_is_refused_after_the_move_is_stale(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx, tools = _placed_fight(client_factory)
    take_turn(tools, ROOK)
    tools.place_participant(ROOK, 9, 5)
    with Session(client.app.state.engine) as db:
        from cygnusloom.services.events import EncounterTurnEnded, record

        for name in (ROOK, FOE, ROOK, FOE, ROOK, FOE):
            record(db, campaign_id, EncounterTurnEnded(name=name))
        db.commit()
    state = _state(client.app, campaign_id)
    assert state.encounter is not None and state.encounter.round == 4
    with pytest.raises(InvalidInput, match="must answer the move at once"):
        tools.attack(FOE, "Greatclub", ROOK, reaction=True)
