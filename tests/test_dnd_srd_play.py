"""D&D play through the engine: initiative, combat math, recovery, and content.

These tests exercise the paths a live GM uses, rather than only the rule module's
bookkeeping: an encounter with real participants, the printed monster fields, and the
advancement page after an experience award.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from cygnusloom.db.models import Event
from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services import encounters
from cygnusloom.services import level_up as level_up_service
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    ChatGM,
    EncounterTurnEnded,
    SpellCast,
    current,
    decode,
    load_state,
    record,
)
from cygnusloom.services.tools import Ask, RollAnswer, ToolRun, run_tool

from .factories import (
    Rolls,
    character_named,
    close_opening,
    create_campaign_direct,
    create_character_direct,
    handle_of,
    rules_for,
    signed_in_client,
    tools_for,
)
from .test_combat import _struck_events

FIGHTER_FIELDS = {
    "stat-str": "15",
    "stat-dex": "14",
    "stat-con": "13",
    "stat-int": "12",
    "stat-wis": "10",
    "stat-cha": "8",
    "campaign-xp_rate": "Standard",
    "template-species": "human",
    "template-background": "soldier",
    "template-class": "fighter",
    "pick-skill-class_skills-0": "history",
    "pick-skill-class_skills-1": "perception",
    "pick-feature-fighting_style-0": "feat-defense",
    "feature-choice-background-asi-soldier-scores-0": "str",
    "feature-choice-background-asi-soldier-scores-1": "dex",
    "feature-choice-background-asi-soldier-scores-2": "con",
}

WIZARD_FIELDS = {
    "campaign-xp_rate": "Standard",
    "stat-str": "8",
    "stat-dex": "14",
    "stat-con": "13",
    "stat-int": "15",
    "stat-wis": "12",
    "stat-cha": "10",
    "template-species": "elf",
    "template-background": "sage",
    "template-class": "wizard",
    "pick-skill-class_skills-0": "investigation",
    "pick-skill-class_skills-1": "insight",
    "feature-choice-background-asi-sage-scores-0": "int",
    "feature-choice-background-asi-sage-scores-1": "wis",
    "feature-choice-background-asi-sage-scores-2": "con",
}

BARBARIAN_FIELDS = {
    **{key: value for key, value in FIGHTER_FIELDS.items() if not key.startswith("pick-feature")},
    "template-class": "barbarian",
    "pick-skill-class_skills-0": "nature",
    "pick-skill-class_skills-1": "survival",
}

ROGUE_FIELDS = {
    **{key: value for key, value in FIGHTER_FIELDS.items() if not key.startswith("pick-feature")},
    "template-class": "rogue",
    "pick-skill-class_skills-0": "stealth",
    "pick-skill-class_skills-1": "sleight_of_hand",
}


def _campaign(
    client_factory: Callable[[], TestClient],
    name: str = "Rook",
    fields: dict[str, str] | None = None,
) -> tuple[TestClient, int, Any]:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    create_character_direct(
        client, campaign_id, name=name, fields=fields if fields is not None else FIGHTER_FIELDS
    )
    close_opening(client, campaign_id)
    rules = rules_for("dnd-srd-2024")
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    return client, campaign_id, ctx


def _fight(
    client: TestClient, campaign_id: int, *, monster: str = "monster-ogre"
) -> tuple[Any, Any]:
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.create_encounter_map("Cave Yard", "Cave", 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")
    tools.create_monster("Foe", "Cave", template=monster)
    tools.add_participant("Rook")
    tools.add_participant("Foe")
    return tools, None


def _state(app: FastAPI, campaign_id: int) -> Any:
    with Session(app.state.engine) as db:
        return load_state(db, campaign_id)


def _ready_fight(
    client_factory: Callable[[], TestClient],
) -> tuple[FastAPI, int, Any, Any]:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    return client.app, campaign_id, ctx, tools


def _range_fight(
    client_factory: Callable[[], TestClient],
) -> tuple[FastAPI, int, Any, Any]:
    """A D&D encounter on a wide map, with no other encounter open."""
    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Field", "A wide field.")
    tools.create_encounter_map("Range", "Field", 40, 40, "Open grass.")
    tools.start_encounter("Range")
    tools.create_monster("Foe", "Field", template="monster-ogre")
    tools.add_participant("Rook")
    tools.add_participant("Foe")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    return client.app, campaign_id, ctx, tools


def test_the_sheet_groups_spells_by_slot_level_and_marks_prepared_ones(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from .test_dnd_srd import _prepared_wizard

    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.prepare_spells("Wren", ["magic-missile"], ctx)
    page = client.get(f"/campaigns/{campaign_id}").text
    panel = page.partition('id="panel-character"')[2].partition('id="panel-inventory"')[0]

    assert "2 slots" in panel
    assert "Magic Missile" in panel and "prepared" in panel


def test_typing_end_my_turn_ends_the_turn_without_a_pending_reply(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from .conftest import csrf_token

    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    token = csrf_token(client, f"/campaigns/{campaign_id}")

    response = client.post(
        f"/campaigns/{campaign_id}/messages/stream",
        data={"csrf_token": token, "content": "end my turn"},
    )

    assert response.status_code == 200
    assert "\"type\": \"saved\"" in response.text
    state = _state(app, campaign_id)
    assert state.turn is None
    assert state.encounter is not None
    assert state.encounter.acting is None and state.encounter.up == 1


def test_the_sheet_form_saves_prepared_spells(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from .conftest import csrf_token
    from .test_dnd_srd import _prepared_wizard

    client, campaign_id, _ctx = _prepared_wizard(app, client_factory)
    page = client.get(f"/campaigns/{campaign_id}").text
    assert f'action="/campaigns/{campaign_id}/character/prepare"' in page
    assert 'name="spell" value="spell-magic-missile"' in page

    token = csrf_token(client, f"/campaigns/{campaign_id}")
    response = client.post(
        f"/campaigns/{campaign_id}/character/prepare",
        data={
            "csrf_token": token,
            "character": "Wren",
            "spell": ["spell-magic-missile", "spell-shield"],
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    pc = character_named(app, campaign_id, "Wren")
    assert pc.marks["prepared"] == ["spell-magic-missile", "spell-shield"]


def test_the_sheet_shows_tool_training(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory, fields=ROGUE_FIELDS)
    page = client.get(f"/campaigns/{campaign_id}").text
    panel = page.partition('id="panel-character"')[2].partition('id="panel-inventory"')[0]

    assert "Thieves&#39; Tools" in panel


def test_roll_initiative_sets_a_numeric_order_and_unblocks_the_first_turn(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    _fight(client, campaign_id)
    result = dnd_srd_2024.roll_initiative(ctx)
    state = _state(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.settled
    assert state.encounter.fixed_order
    assert set(result["order"]) == {"Rook", "Foe"}
    assert len(result["rolls"]) == 2
    foe_roll = next(entry for entry in result["rolls"] if entry["name"] == "Foe")
    assert foe_roll["bonus"] == -1  # the ogre's printed initiative bonus
    assert not encounters.initiative_open(state)
    order = list(state.encounter.order)
    with Session(app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, result["order"][0])
    assert _state(app, campaign_id).encounter.acting == result["order"][0]
    with Session(app.state.engine) as db:
        for name in order:
            record(db, campaign_id, EncounterTurnEnded(name=name))
        db.commit()
    later = _state(app, campaign_id)
    assert later.encounter is not None
    assert later.encounter.round == 2
    assert later.encounter.order == order


def test_the_initiative_log_shows_each_d20_and_total_not_only_the_bonus(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    _fight(client, campaign_id)
    # The fighter rolls a 1 and the ogre a 20, so the ogre acts first despite its -1 bonus.
    ctx = replace(ctx, world=replace(ctx.world, rng=Rolls(1, 20)))

    result = dnd_srd_2024.roll_initiative(ctx)

    assert result["order"] == ["Foe", "Rook"]
    with Session(app.state.engine) as db:
        row = db.exec(
            select(Event)
            .where(Event.campaign_id == campaign_id, Event.kind == "encounter.initiative_settled")
            .order_by(Event.id)
        ).all()[-1]
    text = decode(row).render()
    # The fighter's Dexterity is rolled at creation, so read back its bonus rather than
    # assuming one; the point is that the face and the total show beside it.
    rook = next(entry for entry in result["rolls"] if entry["name"] == "Rook")
    foe = next(entry for entry in result["rolls"] if entry["name"] == "Foe")
    assert rook["roll"] == 1 and foe["roll"] == 20
    assert f"Rook: 1d20 1 {rook['bonus']:+d} Initiative = {rook['total']}" in text
    assert f"Foe: 1d20 20 {foe['bonus']:+d} Initiative = {foe['total']}" in text
    assert "Initiative is set: Foe, Rook." in text


def test_surprise_gives_disadvantage_on_initiative_and_costs_no_turn(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    result = tools.surprise("Rook")
    assert result == {"character": "Rook", "initiative": "disadvantage"}

    # Rook rolls 19 and 2, keeping 2; the ogre rolls 10.
    ctx = replace(ctx, world=replace(ctx.world, rng=Rolls(19, 2, 10)))
    rolled = dnd_srd_2024.roll_initiative(ctx)

    rook = next(entry for entry in rolled["rolls"] if entry["name"] == "Rook")
    foe = next(entry for entry in rolled["rolls"] if entry["name"] == "Foe")
    assert (rook["roll_mode"], rook["roll"]) == ("disadvantage", 2)
    assert (foe["roll_mode"], foe["roll"]) == ("normal", 10)
    with Session(app.state.engine) as db:
        row = db.exec(
            select(Event)
            .where(Event.campaign_id == campaign_id, Event.kind == "encounter.initiative_settled")
            .order_by(Event.id)
        ).all()[-1]
    assert "Rook: 1d20 2 (disadvantage)" in decode(row).render()

    # D&D surprise changes only the initiative roll; it is not a lost turn, and the marker
    # does not survive the roll.
    rook_state = _state(app, campaign_id).characters["rook"]
    assert rook_state.surprised_turns == 0
    assert rook_state.surprised_initiative == ""


def test_incapacitated_and_invisible_conditions_change_the_initiative_roll(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    tools.add_condition("Rook", "incapacitated", "test")
    tools.add_condition("Foe", "invisible", "test", force=True)

    # Rook keeps 3 of 15 and 3; the ogre keeps 18 of 4 and 18.
    ctx = replace(ctx, world=replace(ctx.world, rng=Rolls(15, 3, 4, 18)))
    rolled = dnd_srd_2024.roll_initiative(ctx)

    rook = next(entry for entry in rolled["rolls"] if entry["name"] == "Rook")
    foe = next(entry for entry in rolled["rolls"] if entry["name"] == "Foe")
    assert (rook["roll_mode"], rook["roll"]) == ("disadvantage", 3)
    assert (foe["roll_mode"], foe["roll"]) == ("advantage", 18)


def test_surprise_after_initiative_is_set_is_refused(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)

    with pytest.raises(InvalidInput, match="initiative is already set"):
        tools.surprise("Rook")


def test_an_old_individual_initiative_record_still_shows_its_d20() -> None:
    from cygnusloom.services.events import InitiativeSettled

    text = InitiativeSettled(
        order=["Aelric", "Nib"],
        individual=True,
        rolls=[
            {"name": "Aelric", "roll": 7, "bonus": 2, "total": 9},
            {"name": "Nib", "roll": 19, "bonus": 1, "total": 20},
        ],
    ).render()
    assert "Aelric: 1d20 7 +2 bonus = 9" in text
    assert "Nib: 1d20 19 +1 bonus = 20" in text


def test_a_gm_played_hirelings_spell_waits_for_its_turn(
    client_factory: Callable[[], TestClient],
) -> None:
    """A hireling whose turns the GM plays acts only on its own turn. Before the player presses
    Start, the engine refuses its save, its spell, and the harm the spell would cause. Once the
    turn begins they all resolve, and force lets the story break the order."""
    from .test_hireling_turns import _set_flag

    client, campaign_id, ctx = _campaign(client_factory)
    app = client.app
    tools = tools_for(app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.move_actor("Rook", "Cave")
    tools.hire_hireling(
        "Hesta",
        "Rook",
        0,
        "A dwarf cleric, steady with a mace and a bright holy symbol.",
        character={
            "templates": {"species": "human", "background": "soldier", "class": "cleric"},
            "stats": {"str": 12, "dex": 10, "con": 13, "int": 10, "wis": 15, "cha": 11},
            "feature_choices": {"background-asi-soldier:scores": ["str", "dex", "con"]},
        },
    )
    _set_flag(app, campaign_id, True)
    dnd_srd_2024.learn_spell("Hesta", "spell-sacred-flame", ctx)
    tools.create_encounter_map("Cave Yard", "Cave", 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")
    tools.create_monster("Foe", "Cave", template="monster-ogre")
    for name in ("Hesta", "Rook", "Foe"):
        assert tools.add_participant(name)["added"] == name
    # Hesta wins initiative and is first in the order, with nobody taking a turn.
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(20, 1, 1)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == "Hesta"

    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        dnd_srd_2024.cast_spell("Hesta", "spell-sacred-flame", ctx)
    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        dnd_srd_2024.roll_save("Foe", "dex", 15, "Hesta's Sacred Flame", ctx)
    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        tools.harm_character("Foe", "hp", 1, "Hesta's Sacred Flame")
    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        tools.player_attack("Foe", "Mace", character="Hesta")

    # The GM may force an effect outside the order when the story needs it.
    forced = tools.harm_character("Foe", "hp", 1, "Hesta's Sacred Flame", force=True)
    assert forced["taken"] == 1
    saved = dnd_srd_2024.roll_save("Foe", "dex", 15, "Hesta's Sacred Flame", ctx, force=True)
    assert saved["character"] == "Foe"

    # The player presses Start, and now her turn is running.
    with Session(app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, "Hesta")
    cast = dnd_srd_2024.cast_spell("Hesta", "spell-sacred-flame", ctx)
    assert cast["spell"] == "Sacred Flame"
    assert dnd_srd_2024.roll_save("Foe", "dex", 15, "Hesta's Sacred Flame", ctx)["character"] == (
        "Foe"
    )
    assert tools.harm_character("Foe", "hp", 1, "Hesta's Sacred Flame")["taken"] == 1


def test_adjusting_the_order_starts_the_turn_it_names(
    client_factory: Callable[[], TestClient],
) -> None:
    """An order correction that makes a GM-played hireling the acting character begins her
    turn, so the adjustment cannot slip her spell in before the turn starts."""
    from .test_hireling_turns import _set_flag, _turn_events

    client, campaign_id, ctx = _campaign(client_factory)
    app = client.app
    tools = tools_for(app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.move_actor("Rook", "Cave")
    tools.hire_hireling(
        "Hesta",
        "Rook",
        0,
        "A dwarf cleric, steady with a mace and a bright holy symbol.",
        character={
            "templates": {"species": "human", "background": "soldier", "class": "cleric"},
            "stats": {"str": 12, "dex": 10, "con": 13, "int": 10, "wis": 15, "cha": 11},
            "feature_choices": {"background-asi-soldier:scores": ["str", "dex", "con"]},
        },
    )
    _set_flag(app, campaign_id, True)
    dnd_srd_2024.learn_spell("Hesta", "spell-sacred-flame", ctx)
    tools.create_encounter_map("Cave Yard", "Cave", 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")
    tools.create_monster("Foe", "Cave", template="monster-ogre")
    for name in ("Hesta", "Rook", "Foe"):
        assert tools.add_participant(name)["added"] == name
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(20, 1, 1)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == "Hesta"
    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        dnd_srd_2024.cast_spell("Hesta", "spell-sacred-flame", ctx)

    # A correction names Hesta as the one acting. That begins her turn rather than only
    # setting the current name, so the encounter records its start and the GM plays it.
    adjusted = tools.adjust_encounter_order(["Hesta", "Rook", "Foe"], current="Hesta")
    assert adjusted["current"] == "Hesta"
    with Session(app.state.engine) as db:
        state = load_state(db, campaign_id)
    assert state.encounter is not None
    assert state.encounter.acting == "Hesta"
    assert state.encounter.gm_played is True
    assert state.turn is not None and state.turn.actor == "Hesta"
    assert [event.gm_played for event in _turn_events(app, campaign_id, "Hesta")] == [True]

    # Her turn is running now, so her spell and its save resolve.
    cast = dnd_srd_2024.cast_spell("Hesta", "spell-sacred-flame", ctx)
    assert cast["spell"] == "Sacred Flame"
    assert dnd_srd_2024.roll_save("Foe", "dex", 15, "Hesta's Sacred Flame", ctx)["character"] == (
        "Foe"
    )


def test_a_player_attack_prompts_for_the_players_own_d20(
    client_factory: Callable[[], TestClient],
) -> None:
    """The player rolls a weapon attack's d20; the engine adds the bonuses and rolls damage."""
    client, campaign_id, ctx = _campaign(client_factory)
    _fight(client, campaign_id)
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(20, 1)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == "Rook"
    with Session(client.app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, "Rook")

    tools = rules_for("dnd-srd-2024")
    request = ToolRequest(
        id="call-1",
        name="player_attack",
        arguments=json.dumps(
            {
                "prompt": "Roll your greatsword attack against the goblin.",
                "target": handle_of(client.app, campaign_id, "Foe"),
                "weapon": "Greatsword",
            }
        ),
    )
    ask = asyncio.run(run_tool(tools.tool_calls, request, None, ctx))
    assert isinstance(ask, Ask)
    assert ask.dice == "1d20"
    assert "greatsword" in ask.details.casefold()

    run = asyncio.run(run_tool(tools.tool_calls, request, RollAnswer(total=18), ctx))
    assert isinstance(run, ToolRun)
    result = json.loads(run.output)
    assert result["target"] == "Foe"
    struck = _struck_events(client.app, campaign_id)[-1]
    assert struck.hit is True
    assert struck.hit_breakdown["rolls"] == [18]


def test_a_next_up_players_resource_is_spent_when_the_turn_opens(
    client_factory: Callable[[], TestClient],
) -> None:
    """An action a next-up player character spends in the reply that begins the encounter is
    charged to the turn that opens when the reply ends."""
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(20, 1)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == "Rook"

    spent = tools.use_turn_resource("Rook", "action", "a test action")
    assert spent["remaining"] == 0
    with Session(client.app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, "Rook")
    state = _state(client.app, campaign_id)
    assert state.encounter is not None and state.encounter.acting == "Rook"
    assert state.encounter.actions_used == 1


def test_an_action_before_the_encounter_is_not_charged_to_its_first_turn(
    client_factory: Callable[[], TestClient],
) -> None:
    """An action resolved before the fight starts is outside the encounter's turn budget."""
    client, campaign_id, ctx = _campaign(client_factory, fields=WIZARD_FIELDS)
    dnd_srd_2024.learn_spell("Rook", "spell-light", ctx)
    cast = dnd_srd_2024.cast_spell("Rook", "spell-light", ctx)
    assert cast["spell"] == "Light"

    _fight(client, campaign_id)
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(20, 1)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == "Rook"
    with Session(client.app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, "Rook")
    state = _state(client.app, campaign_id)
    assert state.encounter is not None and state.encounter.acting == "Rook"
    assert state.encounter.actions_used == 0
    assert state.encounter.attacked == 0


def test_a_spell_attack_needs_an_encounter(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """A spell attack at a creature is a combat action, so it waits for an encounter."""
    from .test_dnd_srd import _prepared_wizard

    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.create_monster("Foe", "Cave", template="monster-goblin-warrior")
    with pytest.raises(InvalidInput, match="start an encounter before making a spell attack"):
        dnd_srd_2024.spell_attack("Wren", "fire-bolt", "Foe", ctx, roll=15)
    with pytest.raises(InvalidInput, match="start an encounter before making a spell attack"):
        tools.spell_attack_check("Wren", spell="fire-bolt", target="Foe")


def test_a_spell_attack_spends_the_first_turn_action(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """The Fire Bolt that opens a fight spends the caster's first turn action."""
    from .test_dnd_srd import _prepared_wizard

    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    close_opening(client, campaign_id)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.move_actor("Wren", "Cave")
    tools.create_encounter_map("Cave Yard", "Cave", 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")
    tools.create_monster("Foe", "Cave", template="monster-ogre")
    for name in ("Wren", "Foe"):
        assert tools.add_participant(name)["added"] == name
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(20, 1)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == "Wren"

    dnd_srd_2024.spell_attack("Wren", "fire-bolt", "Foe", ctx, roll=15)
    with Session(client.app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, "Wren")
    state = _state(client.app, campaign_id)
    assert state.encounter is not None and state.encounter.acting == "Wren"
    assert state.encounter.actions_used == 1
    assert state.encounter.attacked == 1
    with pytest.raises(InvalidInput, match="already attacked this turn"):
        tools.spell_attack_check("Wren", spell="fire-bolt", target="Foe")
    with pytest.raises(InvalidInput, match="already attacked this turn"):
        dnd_srd_2024.spell_attack("Wren", "fire-bolt", "Foe", ctx, roll=15)


def test_adjusting_the_order_mid_turn_ends_the_turn_it_replaces(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """A correction that gives another participant the turn closes the old one first."""
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(1, 20)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == "Foe"
    with Session(client.app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, "Foe")

    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")

    state = _state(client.app, campaign_id)
    assert state.encounter is not None and state.encounter.acting == "Rook"
    with Session(client.app.state.engine) as db:
        kinds = [
            decode(row).kind
            for row in db.exec(
                select(Event).where(Event.campaign_id == campaign_id).order_by(Event.seq)
            )
        ]
    ended = kinds.index("encounter.turn_ended")
    adjusted = kinds.index("encounter.order_adjusted")
    begun = len(kinds) - 1 - kinds[::-1].index("encounter.turn_begun")
    assert ended < adjusted < begun


def test_a_defeated_participant_is_skipped_when_their_turn_is_next(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """A dead NPC left in the order does not get a Start button or an empty turn."""
    from cygnusloom.services.events import CharacterDied

    client, campaign_id, ctx = _campaign(client_factory)
    _tools, _ = _fight(client, campaign_id)
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(1, 20)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == "Foe"
    with Session(client.app.state.engine) as db:
        record(db, campaign_id, CharacterDied(name="Foe", cause="the test"))
        db.commit()

    with Session(client.app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, "Rook")

    state = _state(client.app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.acting == "Rook"
    with Session(client.app.state.engine) as db:
        rows = db.exec(select(Event).where(Event.campaign_id == campaign_id).order_by(Event.seq))
        kinds = [decode(row).kind for row in rows]
    assert "encounter.turn_skipped" in kinds
    assert "encounter.turn_begun" in kinds


def test_a_forced_out_of_turn_attack_is_charged_on_the_strikers_turn(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """A story-override strike before the striker's turn spends that turn's attack."""
    from tests.turns import take_turn

    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    initiative = replace(ctx, world=replace(ctx.world, rng=Rolls(1, 20)))
    assert dnd_srd_2024.roll_initiative(initiative)["order"][0] == "Foe"

    tools.player_attack("Foe", "Greatsword", attack_roll=20, damage_roll=7, force=True)
    take_turn(tools, "Rook")

    state = _state(client.app, campaign_id)
    assert state.encounter is not None and state.encounter.acting == "Rook"
    assert state.encounter.actions_used == 1
    assert state.encounter.attacked == 1


def test_a_hireling_earns_no_experience_and_levels_with_its_employer(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """A hireling follows the employer's level. It has no experience of its own: an award is
    refused, and the experience counter stays off its sheet and statblock."""
    from cygnusloom.services.views import get_statblock

    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.move_actor("Rook", "Cave")
    tools.hire_hireling(
        "Hesta",
        "Rook",
        0,
        "A dwarf cleric, steady with a mace and a bright holy symbol.",
        character={
            "templates": {"species": "human", "background": "soldier", "class": "cleric"},
            "stats": {"str": 12, "dex": 10, "con": 13, "int": 10, "wis": 15, "cha": 11},
            "feature_choices": {"background-asi-soldier:scores": ["str", "dex", "con"]},
        },
    )

    with pytest.raises(InvalidInput, match="levels with Rook"):
        dnd_srd_2024.award_xp("Hesta", 100, ctx, "a goblin")

    rules = rules_for("dnd-srd-2024")
    state = _state(client.app, campaign_id)
    hireling = get_statblock(
        state,
        "Hesta",
        rules.character,
        combat=rules.combat,
        counters=rules.counters,
    )
    assert not any(line.startswith("Experience:") for line in hireling["statblock"])
    employer = get_statblock(
        state,
        "Rook",
        rules.character,
        combat=rules.combat,
        counters=rules.counters,
    )
    assert any(line.startswith("Experience:") for line in employer["statblock"])


def test_unarmored_defense_and_fighting_style_change_armor_class(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, fighter_id, _ctx = _campaign(client_factory)
    fighter = character_named(app, fighter_id, "Rook")
    assert fighter.armor == 17  # chain mail 16 + Defense 1

    _client, barbarian_id, _ctx = _campaign(client_factory, name="Bran", fields=BARBARIAN_FIELDS)
    barbarian = character_named(app, barbarian_id, "Bran")
    # The standard array gives Dex 14 and Soldier gives Con 14: 10 + 2 + 2.
    assert barbarian.armor == 14


def test_a_level_five_fighter_can_use_extra_attack(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    for amount in (300, 600, 1800, 3800):
        tools.adjust_counter("Rook", "xp", amount)
        dnd_srd_2024.apply_level_up("Rook", ctx)
    fighter = character_named(app, campaign_id, "Rook")
    assert fighter.counters["level"] == 5
    assert rules_for("dnd-srd-2024").combat.attacks_per_turn_for(fighter) == 2


def test_create_monster_accepts_a_document_statblock_and_multiattack(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """A statblock read from an uploaded book can be imported with its printed numbers."""
    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Hollow", "A mossy hollow.")
    rules = rules_for("dnd-srd-2024")
    schema = rules.tool_calls["create_monster"].parameters
    assert {"stats", "attacks", "attacks_per_action"} <= set(schema["properties"])
    request = ToolRequest(
        id="call-doc-monster",
        name="create_monster",
        arguments=json.dumps(
            {
                "name": "Nothic",
                "location": handle_of(client.app, campaign_id, "Hollow"),
                "description": (
                    "A gaunt one-eyed aberration. Rotting Gaze: DC 13 Constitution save."
                ),
                "stats": {
                    "str": 14,
                    "dex": 16,
                    "con": 16,
                    "int": 13,
                    "wis": 10,
                    "cha": 8,
                    "hp": 45,
                    "attack_bonus": 5,
                    "save_str": 13,
                    "save_dex": 14,
                    "save_con": 14,
                    "save_int": 12,
                    "save_wis": 11,
                    "save_cha": 10,
                },
                "armor": 15,
                "attacks": [{"name": "Claw", "dice": "1d10+3", "reach": 5}],
                "attacks_per_action": 2,
            }
        ),
    )
    run = asyncio.run(run_tool(rules.tool_calls, request, None, ctx))
    assert isinstance(run, ToolRun), run
    result = json.loads(run.output)
    assert result["stats"]["hp"] == 45
    assert result["armor"] == 15
    assert result["attacks"] == {"Claw": "1d10+3"}
    assert result["attack_reach"] == {"Claw": 5}
    assert result["attacks_per_action"] == 2
    nothic = character_named(app, campaign_id, "Nothic")
    assert nothic.stats["hp"] == 45
    assert nothic.armor == 15
    assert nothic.attacks_per_action == 2
    assert tools.attacks_per_action("Nothic") == 2
    assert "Attacks per action: 2" in tools.get_statblock("Nothic")["statblock"]


def test_a_natural_twenty_is_a_critical_hit_and_doubles_dice(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    result = tools.player_attack("Foe", "Greatsword", attack_roll=20, damage_roll=7)
    assert result["critical"] is True
    assert result["raw"] > 7  # the second set of 2d6 dice is added


def test_a_versatile_weapon_uses_its_larger_die_in_two_hands(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    tools.give_item("Rook", "Longsword")
    tools.ready_item("Rook", "Longsword")
    assert tools.attack_dice("Longsword", two_handed=True) == "1d10"
    result = tools.player_attack("Foe", "Longsword", attack_roll=10, damage_roll=5, two_handed=True)
    assert result["target"] == "Foe"


def test_a_weapon_the_character_is_not_trained_with_loses_the_proficiency_bonus(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory, fields=WIZARD_FIELDS)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    tools.give_item("Rook", "Longsword")
    tools.ready_item("Rook", "Longsword")

    tools.player_attack("Foe", "Longsword", attack_roll=10, damage_roll=5)
    event = _struck_events(app, campaign_id)[-1]
    assert event.hit_breakdown is not None
    modifiers = {item["label"]: item["value"] for item in event.hit_breakdown["modifiers"]}
    assert modifiers["not proficient"] == -2


def test_a_trained_weapon_keeps_the_proficiency_bonus(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    tools.give_item("Rook", "Longsword")
    tools.ready_item("Rook", "Longsword")

    tools.player_attack("Foe", "Longsword", attack_roll=10, damage_roll=5)
    event = _struck_events(app, campaign_id)[-1]
    assert event.hit_breakdown is not None
    modifiers = {item["label"]: item["value"] for item in event.hit_breakdown["modifiers"]}
    assert "not proficient" not in modifiers


def test_spell_attacks_use_the_spell_attack_bonus(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from .test_dnd_srd import _prepared_wizard

    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.create_monster("Foe", "Cave", template="monster-goblin-warrior")
    result = dnd_srd_2024.spell_attack("Wren", "fire-bolt", "Foe", ctx, roll=15, force=True)
    assert result["bonus"] == 5  # Int 16 (+3) and PB +2
    assert result["total"] == 20
    assert result["hit"] is True
    with Session(app.state.engine) as db:
        kinds = db.exec(
            select(Event.kind).where(Event.campaign_id == campaign_id).order_by(Event.id)
        ).all()
    assert "combat.spell_attack" in kinds


def test_healing_and_stabilizing_recover_a_dying_character(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.harm_character("Rook", "hp", 99, "a test fall")
    stabilized = tools.stabilize("Rook", "a companion binds the wound")
    assert stabilized["stabilized"] is True
    assert character_named(app, campaign_id, "Rook").stable
    healed = tools.heal_character("Rook", 5)
    assert healed["recovered"] is True
    assert not character_named(app, campaign_id, "Rook").defeated
    with Session(app.state.engine) as db:
        state = load_state(db, campaign_id)
    assert state.characters["rook"].stable is False


def test_dnd_turn_resources_include_actions_bonus_actions_and_reactions(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.create_encounter_map("Cave Yard", "Cave", 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")
    tools.create_monster("Foe", "Cave", template="monster-ogre")
    tools.add_participant("Rook")
    tools.add_participant("Foe")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    state = _state(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.actions_used == 0
    spent = tools.use_turn_resource("Rook", "action", "Dodge")
    assert spent["remaining"] == 0
    assert _state(app, campaign_id).encounter.actions_used == 1
    with pytest.raises(InvalidInput, match="no action left"):
        tools.player_attack("Foe", "Greatsword")
    with pytest.raises(InvalidInput, match="no action left"):
        tools.use_turn_resource("Rook", "action", "again")
    tools.use_turn_resource("Rook", "bonus_action", "Second Wind")
    assert _state(app, campaign_id).encounter.bonus_actions_used == 1
    tools.use_turn_resource("Rook", "reaction", "an opportunity attack")
    assert _state(app, campaign_id).encounter.reactions_used == {"rook": 1}
    # The turn panel shows every resource as a compact icon chip, with the spent ones at 0.
    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'data-turn-resource-title="Actions"' in page
    assert 'aria-label="Actions: 0 of 1 left"' in page
    assert 'data-turn-resource-title="Bonus actions"' in page
    assert 'data-turn-resource-title="Reactions"' in page
    assert 'data-turn-resource-title="Attacks"' in page
    assert 'data-turn-resource-title="Movement"' in page
    assert "then end the turn. Actions left:" not in page


def test_a_reaction_is_spent_on_another_creatures_turn(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "template-species": "goliath",
        "pick-feature-goliath-lineage-0": "lineage-goliath-stone",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Foe")
    before = character_named(app, campaign_id, "Rook")
    used = dnd_srd_2024.use_feature("Rook", "lineage-goliath-stone", ctx)
    assert used["turn_resource"] == "reaction"
    assert used["remaining"] == before.counters["giant_ancestry"] - 1
    encounter = _state(app, campaign_id).encounter
    assert encounter is not None and encounter.reactions_used == {"rook": 1}
    # A second reaction in the same round is refused without spending an ancestry use.
    with pytest.raises(InvalidInput, match="no reaction left"):
        dnd_srd_2024.use_feature("Rook", "lineage-goliath-stone", ctx)
    after = character_named(app, campaign_id, "Rook")
    assert after.counters["giant_ancestry"] == used["remaining"]


def test_each_creature_has_its_own_reaction_each_round(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Foe")
    tools.use_turn_resource("Rook", "reaction", "Stone's Endurance")
    tools.use_turn_resource("Foe", "reaction", "an opportunity attack")
    state = _state(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.reactions_used == {"rook": 1, "foe": 1}
    with pytest.raises(InvalidInput, match="no reaction left"):
        tools.use_turn_resource("Rook", "reaction", "a second reaction")
    with Session(app.state.engine) as db:
        for name in ("Rook", "Foe"):
            record(db, campaign_id, EncounterTurnEnded(name=name))
        db.commit()
    new_round = _state(app, campaign_id).encounter
    assert new_round is not None and new_round.round == 2
    assert new_round.reactions_used == {}
    tools.use_turn_resource("Rook", "reaction", "a new round's reaction")
    assert _state(app, campaign_id).encounter.reactions_used == {"rook": 1}


def test_a_monster_attack_log_names_its_printed_attack_bonus(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from cygnusloom.services.events import _decode_event

    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    tools.attack("Foe", "Greatclub", "Rook", count=1, force=True)
    with Session(app.state.engine) as db:
        row = db.exec(
            select(Event)
            .where(Event.campaign_id == campaign_id, Event.kind == "combat.struck")
            .order_by(Event.id.desc())
        ).first()
    assert row is not None
    text = _decode_event(row.kind, row.payload).render()
    assert "+6 Greatclub" in text
    assert "Proficiency Bonus" not in text


def test_an_unconscious_character_cannot_use_features_or_resources(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.harm_character("Rook", "hp", 99, "a test fall")
    assert character_named(app, campaign_id, "Rook").defeated
    with pytest.raises(InvalidInput, match="unconscious"):
        dnd_srd_2024.use_feature("Rook", "class-fighter-second-wind", ctx)
    with pytest.raises(InvalidInput, match="unconscious"):
        dnd_srd_2024.use_class_resource("Rook", "second_wind", ctx)


def test_an_unconscious_caster_cannot_cast_a_spell(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from .test_dnd_srd import _prepared_wizard

    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.harm_character("Wren", "hp", 99, "a test fall")
    with pytest.raises(InvalidInput, match="unconscious"):
        dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)


def test_rage_spends_a_use_and_sets_the_raging_mark(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory, fields=BARBARIAN_FIELDS)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    result = dnd_srd_2024.use_feature("Rook", "class-barbarian-rage", ctx)
    assert result["remaining"] == 1
    pc = character_named(app, campaign_id, "Rook")
    assert pc.marks["raging"] is True
    assert _state(app, campaign_id).encounter.bonus_actions_used == 1


def test_using_a_class_feature_spends_its_resource_and_turn_action(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    before = character_named(app, campaign_id, "Rook")
    result = dnd_srd_2024.use_feature("Rook", "class-fighter-second-wind", ctx)
    assert result["resource"] == "second_wind"
    assert result["remaining"] == before.counters["second_wind"] - 1
    encounter = _state(app, campaign_id).encounter
    assert encounter is not None and encounter.bonus_actions_used == 1


def test_weapon_mastery_unlocks_graze_on_a_miss(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-greatsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-longsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-dagger",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    result = tools.player_attack("Foe", "Greatsword", attack_roll=1)
    assert result["hit"] is False
    assert result["graze"] == 3  # Strength 16
    assert result["harm"]["hp"] == 3


@pytest.mark.parametrize(
    ("weapon", "condition"),
    [("Flail", "sapped"), ("Javelin", "slowed")],
)
def test_sap_and_slow_end_at_the_start_of_the_attackers_next_turn(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    weapon: str,
    condition: str,
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-flail",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-javelin",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-longsword",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    tools.player_attack("Foe", weapon, attack_roll=20, damage_roll=3)
    foe = character_named(app, campaign_id, "Foe")
    assert condition in foe.conditions
    assert foe.condition_until[condition] == "Rook"

    # The target's own turn does not end it; the attacker's next turn does.
    with Session(app.state.engine) as db:
        record(db, campaign_id, EncounterTurnEnded(name="Rook"))
        db.commit()
    with Session(app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, "Foe")
    assert condition in character_named(app, campaign_id, "Foe").conditions
    with Session(app.state.engine) as db:
        record(db, campaign_id, ChatGM(content="The foe's turn plays out.", model="test"))
        record(db, campaign_id, EncounterTurnEnded(name="Foe"))
        db.commit()
    with Session(app.state.engine) as db:
        encounters.begin_turn(db, campaign_id, "Rook")

    foe = character_named(app, campaign_id, "Foe")
    assert condition not in foe.conditions
    assert condition not in foe.condition_until


def test_tactical_master_can_replace_a_weapons_mastery(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-longsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-greatsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-dagger",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    rules = rules_for("dnd-srd-2024")
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    level_up_service.debug_grant(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        "feature",
        "Rook",
        feature="class-fighter-tactical-master",
    )
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    tools.give_item("Rook", "Longsword")
    tools.ready_item("Rook", "Longsword")

    tools.player_attack("Foe", "Longsword", attack_roll=20, damage_roll=5, mastery="slow")

    foe = character_named(app, campaign_id, "Foe")
    assert "slowed" in foe.conditions
    assert "sapped" not in foe.conditions


def test_a_fighter_without_tactical_master_cannot_replace_a_mastery(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-longsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-greatsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-dagger",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")
    tools.give_item("Rook", "Longsword")
    tools.ready_item("Rook", "Longsword")

    with pytest.raises(InvalidInput, match="cannot replace Longsword's mastery"):
        tools.player_attack("Foe", "Longsword", mastery="slow")
    with pytest.raises(InvalidInput, match="no weapon mastery property named"):
        tools.player_attack("Foe", "Longsword", mastery="banana")


def test_cleave_hits_a_second_creature_without_the_ability_modifier(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-greataxe",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-longsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-dagger",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    tools.create_monster("Second", "Cave", template="monster-goblin-warrior")
    tools.add_participant("Second")
    tools.give_item("Rook", "Greataxe")
    tools.ready_item("Rook", "Greataxe")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe", "Second"], current="Rook")
    tools.place_participant("Rook", 1, 1)
    tools.place_participant("Foe", 2, 1)
    tools.place_participant("Second", 2, 2)

    tools.player_attack("Foe", "Greataxe", attack_roll=15, damage_roll=5)
    result = tools.player_attack(
        "Second",
        "Greataxe",
        attack_roll=15,
        damage_roll=5,
        extra="cleave",
        extra_from="Foe",
    )

    assert result["target"] == "Second"
    assert result["raw"] == 5  # Strength 16 is left out of the second target's damage
    with pytest.raises(InvalidInput, match="already made a cleave extra attack"):
        tools.player_attack(
            "Second",
            "Greataxe",
            attack_roll=15,
            damage_roll=5,
            extra="cleave",
            extra_from="Foe",
        )


def test_cleave_needs_the_first_attack_to_hit(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-greataxe",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-longsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-dagger",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    tools.create_monster("Second", "Cave", template="monster-goblin-warrior")
    tools.add_participant("Second")
    tools.give_item("Rook", "Greataxe")
    tools.ready_item("Rook", "Greataxe")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe", "Second"], current="Rook")

    tools.player_attack("Foe", "Greataxe", attack_roll=1, damage_roll=5)
    with pytest.raises(InvalidInput, match="has not hit with Greataxe"):
        tools.player_attack(
            "Second",
            "Greataxe",
            attack_roll=15,
            damage_roll=5,
            extra="cleave",
            extra_from="Foe",
        )


def test_cleave_refuses_a_second_creature_more_than_five_feet_from_the_first(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-greataxe",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-longsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-dagger",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    tools.create_monster("Second", "Cave", template="monster-goblin-warrior")
    tools.add_participant("Second")
    tools.give_item("Rook", "Greataxe")
    tools.ready_item("Rook", "Greataxe")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe", "Second"], current="Rook")
    tools.place_participant("Rook", 1, 1)
    tools.place_participant("Foe", 2, 1)
    tools.place_participant("Second", 5, 5)

    tools.player_attack("Foe", "Greataxe", attack_roll=15, damage_roll=5)
    with pytest.raises(InvalidInput, match="within 5 feet of the first"):
        tools.player_attack(
            "Second",
            "Greataxe",
            attack_roll=15,
            damage_roll=5,
            extra="cleave",
            extra_from="Foe",
        )


def test_a_light_weapon_extra_attack_with_nick_needs_no_bonus_action(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-dagger",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-shortsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-greataxe",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    tools.give_item("Rook", "Dagger")
    tools.give_item("Rook", "Shortsword")
    tools.ready_item("Rook", "Dagger")
    tools.ready_item("Rook", "Shortsword")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")

    tools.player_attack("Foe", "Shortsword", attack_roll=15, damage_roll=4)
    result = tools.player_attack("Foe", "Dagger", attack_roll=15, damage_roll=4, extra="light")

    assert result["raw"] == 4  # Nick leaves out the positive ability modifier
    encounter = _state(app, campaign_id).encounter
    assert encounter is not None
    assert encounter.bonus_actions_used == 0
    assert encounter.extra_attacks == ["light"]


def test_a_light_weapon_extra_attack_without_nick_spends_a_bonus_action(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-dagger",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-shortsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-greataxe",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    tools.give_item("Rook", "Dagger")
    tools.give_item("Rook", "Shortsword")
    tools.ready_item("Rook", "Dagger")
    tools.ready_item("Rook", "Shortsword")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")

    tools.player_attack("Foe", "Dagger", attack_roll=15, damage_roll=4)
    tools.player_attack("Foe", "Shortsword", attack_roll=15, damage_roll=4, extra="light")

    encounter = _state(app, campaign_id).encounter
    assert encounter is not None
    assert encounter.bonus_actions_used == 1


def test_a_light_weapon_extra_attack_needs_a_different_light_weapon(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **FIGHTER_FIELDS,
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-dagger",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-shortsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-greataxe",
    }
    client, campaign_id, ctx = _campaign(client_factory, fields=fields)
    tools, _ = _fight(client, campaign_id)
    tools.give_item("Rook", "Dagger")
    tools.ready_item("Rook", "Dagger")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")

    tools.player_attack("Foe", "Dagger", attack_roll=15, damage_roll=4)
    with pytest.raises(InvalidInput, match="different Light weapon"):
        tools.player_attack("Foe", "Dagger", attack_roll=15, damage_roll=4, extra="light")


def test_casting_a_spell_spends_the_casters_action(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory, name="Wren", fields=WIZARD_FIELDS)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.create_encounter_map("Cave Yard", "Cave", 12, 12, "Open stone.")
    tools.start_encounter("Cave Yard")
    tools.create_monster("Foe", "Cave", template="monster-ogre")
    tools.add_participant("Wren")
    tools.add_participant("Foe")
    dnd_srd_2024.roll_initiative(ctx)
    tools.adjust_encounter_order(["Wren", "Foe"], current="Wren")
    dnd_srd_2024.learn_spell("Wren", "magic-missile", ctx)
    dnd_srd_2024.prepare_spells("Wren", ["magic-missile"], ctx)
    result = dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)
    assert result["slot_level"] == 1
    encounter = _state(app, campaign_id).encounter
    assert encounter is not None and encounter.actions_used == 1
    with pytest.raises(InvalidInput, match="no action left"):
        dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)


def test_class_save_proficiencies_and_hazard_dc(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _campaign(client_factory)
    save = dnd_srd_2024.roll_save("Rook", "con", 12, "a test", ctx, roll=10)
    assert save["bonus"] == 4  # Constitution +2 and Fighter proficiency +2
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.create_monster("Goblin", "Cave", template="monster-goblin-warrior")
    hazard = dnd_srd_2024.resolve_hazard(
        "a falling rock",
        ["Goblin"],
        ctx,
        save="dex",
        dc=10,
        damage="1d6",
        half_on_save=True,
    )
    assert hazard["results"][0]["save"]["bonus"] == 2
    assert hazard["results"][0]["save"]["dc"] == 10
    # A successful save halves 1d6, and 1 halved rounds down to 0.
    assert 0 <= hazard["results"][0]["damage"] <= 6


def test_the_gm_rolls_feature_dice_with_the_engine(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from cygnusloom.services.events import _decode_event

    client, campaign_id, _ctx = _campaign(client_factory)
    tools = replace(tools_for(client.app, campaign_id, rule_set="dnd-srd-2024"), rng=Rolls(7))
    rolled = tools.roll_dice("1d12", "Stone's Endurance")
    assert rolled == {
        "dice": "1d12",
        "values": [7],
        "total": 7,
        "reason": "Stone's Endurance",
    }
    with Session(app.state.engine) as db:
        row = db.exec(
            select(Event)
            .where(Event.campaign_id == campaign_id, Event.kind == "dice.rolled")
            .order_by(Event.id.desc())
        ).first()
    assert row is not None
    assert _decode_event(row.kind, row.payload).render() == (
        "Rolled 1d12: 7 = 7. (Stone's Endurance)"
    )
    with pytest.raises(InvalidInput, match="not a dice formula"):
        tools.roll_dice("banana")


def test_temporary_hit_points_absorb_damage_before_hit_points(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    before = current(character_named(app, campaign_id, "Rook"), "hp")
    tools.grant_temporary_hit_points("Rook", 5, "False Life")

    result = tools.harm_character("Rook", "hp", 3, "a test blow")

    character = character_named(app, campaign_id, "Rook")
    assert result["temporary"] == 3
    assert character.temporary_hp == 2
    assert current(character, "hp") == before


def test_temporary_hit_points_do_not_stack_and_overflow_hurts(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    before = current(character_named(app, campaign_id, "Rook"), "hp")
    tools.grant_temporary_hit_points("Rook", 5)
    tools.grant_temporary_hit_points("Rook", 3)
    character = character_named(app, campaign_id, "Rook")
    assert character.temporary_hp == 5

    tools.harm_character("Rook", "hp", 8, "a test blow")

    character = character_named(app, campaign_id, "Rook")
    assert character.temporary_hp == 0
    assert current(character, "hp") == before - 3


def test_a_long_rest_clears_temporary_hit_points(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.grant_temporary_hit_points("Rook", 5)

    tools.rest("long", advance_clock=True)

    assert character_named(app, campaign_id, "Rook").temporary_hp == 0


def test_a_dodge_action_spends_the_action_and_adds_the_dodging_condition(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)

    result = tools.combat_action("Rook", "dodge")

    character = character_named(app, campaign_id, "Rook")
    assert result["condition"] == "dodging"
    assert "dodging" in character.conditions
    assert _state(app, campaign_id).encounter.actions_used == 1


def test_help_names_a_creature_and_does_not_spend_an_action_when_it_is_missing(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)

    with pytest.raises(InvalidInput, match="there is no character named"):
        tools.combat_action("Rook", "help", target="Nobody")
    assert _state(app, campaign_id).encounter.actions_used == 0

    result = tools.combat_action("Rook", "help", target="Foe")

    assert result["target"] == "Foe"
    assert "helped" in character_named(app, campaign_id, "Foe").conditions


def test_ready_records_the_trigger_that_releases_it(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)

    with pytest.raises(InvalidInput, match="Readied action needs the trigger"):
        tools.combat_action("Rook", "ready")
    tools.combat_action("Rook", "ready", trigger="the ogre comes through the door")

    character = character_named(app, campaign_id, "Rook")
    assert character.marks["readied"]["trigger"] == "the ogre comes through the door"


def test_an_extra_action_allows_a_second_action_in_the_same_turn(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.grant_extra_action("Rook", 1)

    tools.use_turn_resource("Rook", "action", "Dodge")
    tools.use_turn_resource("Rook", "action", "Dash")

    assert _state(app, campaign_id).encounter.actions_used == 2


def test_a_combat_action_beyond_the_budget_needs_the_story_override(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.use_turn_resource("Rook", "action", "Dodge")

    with pytest.raises(InvalidInput, match="no action left"):
        tools.combat_action("Rook", "dash")

    result = tools.combat_action("Rook", "dash", force=True)

    assert result["action"] == "dash"
    assert _state(app, campaign_id).encounter.actions_used == 2


def test_spending_another_characters_turn_resource_needs_the_override(
    client_factory: Callable[[], TestClient],
) -> None:
    _client, _campaign_id, _ctx, tools = _ready_fight(client_factory)

    with pytest.raises(InvalidInput):
        tools.use_turn_resource("Foe", "action", "a surprise thrust")

    result = tools.use_turn_resource("Foe", "action", "a surprise thrust", force=True)

    assert result["forced"] is True
    assert result["resource"] == "action"


def test_dnd_grapple_conditions_only_the_target_and_shove_knocks_prone(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx, tools = _ready_fight(client_factory)

    tools.grapple("Rook", "Foe")

    assert "grappled" in character_named(app, campaign_id, "Foe").conditions
    assert "grappled" not in character_named(app, campaign_id, "Rook").conditions
    assert character_named(app, campaign_id, "Foe").grappled_by == "Rook"

    tools.break_grapple("Foe")
    assert "grappled" not in character_named(app, campaign_id, "Foe").conditions

    tools.shove("Rook", "Foe", prone=True, distance=0)
    assert "prone" in character_named(app, campaign_id, "Foe").conditions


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
    assert "another Attack action" in result["action_note"]
    with Session(tools.engine) as db:
        assert load_state(db, campaign_id).encounter.actions_used == 2


def test_false_life_grants_temporary_hit_points_when_cast(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from .test_dnd_srd import _prepared_wizard

    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.learn_spell("Wren", "spell-false-life", ctx)
    dnd_srd_2024.prepare_spells("Wren", ["spell-false-life"], ctx)

    result = dnd_srd_2024.cast_spell("Wren", "spell-false-life", ctx)

    assert result["temporary_hp"] >= 6
    assert character_named(client.app, campaign_id, "Wren").temporary_hp >= 6


def test_a_dnd_spellcast_reaches_the_log(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from .test_dnd_srd import _prepared_wizard

    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.prepare_spells("Wren", ["shield"], ctx)
    dnd_srd_2024.cast_spell("Wren", "shield", ctx)
    with Session(client.app.state.engine) as db:
        rows = db.exec(select(Event).where(Event.campaign_id == campaign_id)).all()
    casts = [decode(row) for row in rows]
    assert any(isinstance(event, SpellCast) and event.spell == "Shield" for event in casts)


def test_a_leveled_spell_attack_spends_a_slot(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    from .test_dnd_srd import _prepared_wizard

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
