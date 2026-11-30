"""Every reaction a player character can spend is the player's choice.

The engine asks before anything is spent: a kept reaction leaves the reaction, the slot, and
the feature's uses untouched, and a used one resolves the tool that offered it. Shield is the
worked example: its +5 AC is applied by the engine until the start of the caster's next turn,
so the attack it answers is measured against the raised armor.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services.common import ReactionChoice
from cygnusloom.services.tools import Ask, ToolRun, run_tool

from .factories import (
    Rolls,
    answer,
    character_named,
    handle_of,
    rules_for,
    send_message,
)
from .test_combat import _struck_events
from .test_dnd_srd_play import FIGHTER_FIELDS, WIZARD_FIELDS, _campaign, _fight, _state
from .test_tools import _recording_provider, _script
from .turns import take_turn

ROOK = "Rook"
FOE = "Foe"


def _shield_fight(
    client_factory: Callable[[], TestClient],
) -> tuple[TestClient, int, object, object]:
    """A wizard in a fight with the Shield spell learned and prepared."""
    client, campaign_id, ctx = _campaign(client_factory, fields=WIZARD_FIELDS)
    tools, _ = _fight(client, campaign_id, monster="monster-goblin-warrior")
    tools.place_participant(ROOK, 5, 5)
    tools.place_participant(FOE, 6, 5)
    dnd_srd_2024.learn_spell(ROOK, "spell-shield", ctx)
    dnd_srd_2024.prepare_spells(ROOK, ["shield"], ctx)
    return client, campaign_id, ctx, tools


def _reaction_request(app: FastAPI, campaign_id: int, spell: str = "spell-shield") -> ToolRequest:
    """A cast of a reaction spell, named the way the GM names a caster."""
    return ToolRequest(
        id="call-1",
        name="cast_spell",
        arguments=json.dumps({"name": handle_of(app, campaign_id, ROOK), "spell": spell}),
    )


def test_casting_a_reaction_spell_asks_the_players_choice(
    client_factory: Callable[[], TestClient],
) -> None:
    """The GM's cast waits on the player: nothing is spent until they answer."""
    client, campaign_id, ctx, _tools = _shield_fight(client_factory)
    rules = rules_for("dnd-srd-2024")

    ask = asyncio.run(run_tool(rules.tool_calls, _reaction_request(client.app, campaign_id), None, ctx))

    assert isinstance(ask, Ask)
    assert ask.character == ROOK
    assert [choice["id"] for choice in ask.choices] == ["use", "decline"]
    assert "casting Shield" in ask.text
    assert ask.reaction is not None and ask.reaction["kind"] == "reaction"
    state = _state(client.app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {}
    rook = character_named(client.app, campaign_id, ROOK)
    assert rook.counters["slot_1"] == 2
    assert rook.temporary_defense == 0


def test_confirming_the_reaction_casts_shield_and_raises_armor(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, ctx, _tools = _shield_fight(client_factory)
    rules = rules_for("dnd-srd-2024")
    before = character_named(client.app, campaign_id, ROOK).armor

    run = asyncio.run(
        run_tool(rules.tool_calls, _reaction_request(client.app, campaign_id), None, ctx, reaction_confirmed=True)
    )

    assert isinstance(run, ToolRun)
    payload = json.loads(run.output)
    assert payload["armor_bonus"] == 5
    assert payload["armor"] == before + 5
    after = character_named(client.app, campaign_id, ROOK)
    assert after.temporary_defense == 5
    assert after.armor == before + 5
    assert after.counters["slot_1"] == 1
    state = _state(client.app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {"rook": 1}


def test_a_kept_reaction_spends_nothing(
    client_factory: Callable[[], TestClient],
) -> None:
    """The player picks Keep reaction: no slot, reaction, or armor change, and the GM is told."""
    client, campaign_id, _ctx, _tools = _shield_fight(client_factory)
    app = client.app
    recorder = _recording_provider()
    app.state.providers = lambda model_id: (recorder, model_id)
    script = _script(
        {
            "rounds": [
                [{
                        "name": "cast_spell",
                        "arguments": {
                            "name": handle_of(client.app, campaign_id, ROOK),
                            "spell": "spell-shield",
                        },
                    }]
            ],
            "text": "The goblin's blade whistles past.",
        }
    )
    before = character_named(app, campaign_id, ROOK)
    assert send_message(client, campaign_id, script).status_code == 303

    page = client.get(f"/campaigns/{campaign_id}").text
    assert "Use reaction" in page
    assert "Keep reaction" in page

    events = answer(client, campaign_id, "choice", "decline")

    assert events[-1]["type"] == "saved"
    after = character_named(app, campaign_id, ROOK)
    assert after.armor == before.armor
    assert after.temporary_defense == 0
    assert after.counters["slot_1"] == before.counters["slot_1"]
    state = _state(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {}
    declined = [
        str(message.get("content"))
        for call in recorder.calls
        for message in call["messages"]
        if message.get("role") == "tool" and '"declined"' in str(message.get("content"))
    ]
    assert declined and "reaction is still available" in declined[-1]


def test_using_the_reaction_resolves_the_cast(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx, _tools = _shield_fight(client_factory)
    app = client.app
    recorder = _recording_provider()
    app.state.providers = lambda model_id: (recorder, model_id)
    script = _script(
        {
            "rounds": [
                [{
                        "name": "cast_spell",
                        "arguments": {
                            "name": handle_of(client.app, campaign_id, ROOK),
                            "spell": "spell-shield",
                        },
                    }]
            ],
            "text": "A shimmer of force turns the blade aside.",
        }
    )
    before = character_named(app, campaign_id, ROOK)
    assert send_message(client, campaign_id, script).status_code == 303

    events = answer(client, campaign_id, "choice", "use")

    assert events[-1]["type"] == "saved"
    after = character_named(app, campaign_id, ROOK)
    assert after.temporary_defense == 5
    assert after.armor == before.armor + 5
    assert after.counters["slot_1"] == before.counters["slot_1"] - 1
    state = _state(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {"rook": 1}


def test_shields_armor_turns_a_hit_aside_until_the_casters_turn_begins(
    client_factory: Callable[[], TestClient],
) -> None:
    """A roll of 12 (+4) hits the wizard's normal AC 12 but misses the shielded AC 17."""
    client, campaign_id, ctx, tools = _shield_fight(client_factory)
    rules = rules_for("dnd-srd-2024")
    dnd_srd_2024.roll_initiative(replace(ctx, world=replace(ctx.world, rng=Rolls(1, 20))))
    take_turn(tools, FOE)
    before = character_named(client.app, campaign_id, ROOK).armor
    cast = asyncio.run(
        run_tool(rules.tool_calls, _reaction_request(client.app, campaign_id), None, ctx, reaction_confirmed=True)
    )
    assert isinstance(cast, ToolRun)

    # The engine rolls damage first, then the attack die.
    attack_tools = replace(tools, rng=Rolls(3, 12))
    attack_tools.attack(FOE, "Scimitar", ROOK)

    struck = _struck_events(client.app, campaign_id)[-1]
    assert struck.hit is False
    assert struck.hit_breakdown is not None
    assert struck.hit_breakdown["target"] == before + 5

    take_turn(tools, ROOK)
    after = character_named(client.app, campaign_id, ROOK)
    assert after.armor == before
    assert after.temporary_defense == 0


def test_the_armor_bonus_ends_with_the_encounter(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, ctx, tools = _shield_fight(client_factory)
    rules = rules_for("dnd-srd-2024")
    before = character_named(client.app, campaign_id, ROOK).armor
    asyncio.run(
        run_tool(rules.tool_calls, _reaction_request(client.app, campaign_id), None, ctx, reaction_confirmed=True)
    )
    assert character_named(client.app, campaign_id, ROOK).armor == before + 5

    tools.end_encounter()

    after = character_named(client.app, campaign_id, ROOK)
    assert after.armor == before
    assert after.temporary_defense == 0


def test_a_reaction_feature_also_waits_for_the_player(
    client_factory: Callable[[], TestClient],
) -> None:
    """Stone's Endurance spends a reaction and an ancestry use, so the player chooses first."""
    fields = {
        **FIGHTER_FIELDS,
        "template-species": "goliath",
        "pick-feature-goliath-lineage-0": "lineage-goliath-stone",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Foe")
    rules = rules_for("dnd-srd-2024")
    request = ToolRequest(
        id="call-1",
        name="use_feature",
        arguments=json.dumps(
            {
                "character": handle_of(client.app, campaign_id, ROOK),
                "feature": "lineage-goliath-stone",
            }
        ),
    )
    before = character_named(client.app, campaign_id, ROOK)

    ask = asyncio.run(run_tool(rules.tool_calls, request, None, ctx))

    assert isinstance(ask, Ask)
    assert [choice["id"] for choice in ask.choices] == ["use", "decline"]
    assert "Stone Giant Ancestry" in str(ask.reaction)
    spent = character_named(client.app, campaign_id, ROOK)
    assert spent.counters["giant_ancestry"] == before.counters["giant_ancestry"]
    state = _state(client.app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {}

    run = asyncio.run(run_tool(rules.tool_calls, request, None, ctx, reaction_confirmed=True))

    assert isinstance(run, ToolRun)
    after = character_named(client.app, campaign_id, ROOK)
    assert after.counters["giant_ancestry"] == before.counters["giant_ancestry"] - 1
    state = _state(client.app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {"rook": 1}


def test_an_npcs_reaction_is_never_put_to_the_player(
    client_factory: Callable[[], TestClient],
) -> None:
    _client, _campaign_id, _ctx, tools = _shield_fight(client_factory)
    with pytest.raises(ReactionChoice):
        tools.use_turn_resource(ROOK, "reaction", "a test", ask_reaction=True)
    # The foe is the GM's to play, so its reaction is spent without a prompt.
    spent = tools.use_turn_resource(FOE, "reaction", "a test", ask_reaction=True)
    assert spent["remaining"] == 0
