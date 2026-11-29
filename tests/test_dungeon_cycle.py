from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cygnusloom.content.definitions import ContentError
from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules.context import ToolContext
from cygnusloom.services import dungeon
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import events_since
from cygnusloom.services.tools import ToolRun, run_tool, tool_specs
from cygnusloom.services.world import WorldTools
from tests.test_combat import CAIRN, PC, _fight_client
from tests.test_world import _db, _state

EVENT_FOR_FACE = {
    1: ("Encounter", "Roll on an encounter table. Possibly hostile. (See Reactions.)"),
    2: (
        "Sign",
        "A clue, spoor, track, abandoned lair, scent, victim, etc is discovered.",
    ),
    3: (
        "Environment",
        (
            "Surroundings shift or escalate. Water rises, ceilings collapse, a ritual nears "
            "completion, etc."
        ),
    ),
    4: (
        "Loss",
        (
            "Torches are blown out, an ongoing spell fizzles, etc. The party must resolve the "
            "effect before moving on."
        ),
    ),
    5: (
        "Exhaustion",
        (
            "The party must rest (triggering another roll on this table), add a Fatigue, or "
            "consume a ration."
        ),
    ),
    6: ("Quiet", "The party is left alone (and safe) for the time being."),
}
REACTION_BANDS = {
    2: "Hostile",
    3: "Wary",
    4: "Wary",
    5: "Wary",
    6: "Curious",
    7: "Curious",
    8: "Curious",
    9: "Kind",
    10: "Kind",
    11: "Kind",
    12: "Helpful",
}


def _live_tools(client_factory: Callable[[], TestClient], seed: int = 0):
    client, campaign_id, tools = _fight_client(client_factory)
    tools = replace(
        tools, dice_tables=CAIRN.dice_tables, rule_data=CAIRN.rule_data, rng=random.Random(seed)
    )
    return client.app, campaign_id, tools


def _logged_kinds(app: FastAPI, campaign_id: int) -> list[str]:
    with _db(app) as db:
        return [row.kind for row in events_since(db, campaign_id)]


@pytest.mark.parametrize("face", range(1, 7))
def test_each_d6_face_maps_to_its_dungeon_event(
    face: int, client_factory: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
):
    _, _, tools = _live_tools(client_factory)
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: face)
    out = tools.dungeon_cycle(["loud"], "Shouting in the hall.")
    event, text = EVENT_FOR_FACE[face]
    assert out["roll"] == face
    assert out["event"] == event
    assert out["text"] == text
    assert out["triggers"] == ["loud"]
    assert out["reason"] == "Shouting in the hall."


def test_the_dungeon_events_table_has_the_six_spec_entries():
    table = CAIRN.dice_tables["dungeon_events"]
    assert table.dice == "1d6"
    assert {
        face: (table.row_for(face).result, table.row_for(face).text) for face in range(1, 7)
    } == (EVENT_FOR_FACE)


def test_encounter_note_points_to_the_right_next_step(
    client_factory: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
):
    _, _, tools = _live_tools(client_factory)
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: 1)
    assert "roll_tables" in tools.dungeon_cycle(["new_area"], "Door.")["note"]
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: 5)
    result = tools.dungeon_cycle(["lingering"], "Camping.")
    assert result["note"] == ""
    assert "rest" in result["text"] and "Fatigue" in result["text"] and "ration" in result["text"]


def test_the_dungeon_cycle_charges_ten_minutes_a_turn(
    client_factory: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
):
    app, campaign_id, tools = _live_tools(client_factory)
    clock_before = _state(app, campaign_id).clock
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: 3)
    for _ in range(6):
        result = tools.dungeon_cycle(["hasty"], "Running through the ruin.")
    assert result["minutes"] == 10
    assert _state(app, campaign_id).clock != clock_before


def test_light_burning_out_in_the_dungeon_leaves_the_party_at_risk_of_panic(
    client_factory: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
):
    _, _, tools = _live_tools(client_factory)
    tools.set_timer(PC, "Torch", hours=1, label="Light")
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: 6)
    result = None
    for _ in range(6):
        result = tools.dungeon_cycle(["lingering"], "Searching the crypt.")
    assert result is not None
    assert result["light_out"] is True
    assert result["panicking"] is True


def test_a_light_the_gm_names_herself_still_counts(
    client_factory: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
):
    """The narrator may start a torch timer with its own label; the party is still lit."""
    _, _, tools = _live_tools(client_factory)
    tools.set_timer(PC, "Torch", hours=2, label="Torch lit")
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: 3)

    result = tools.dungeon_cycle(["new_area"], "Entering the crypt.")

    assert "panicking" not in result


def test_the_dungeon_cycle_logs_a_dungeon_event(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _live_tools(client_factory)
    before = _logged_kinds(app, campaign_id)
    tools.dungeon_cycle(["new_area"], "Entering the crypt.")
    after = _logged_kinds(app, campaign_id)
    assert after[len(before) :] == ["travel.charged", "dungeon.event"]


def test_the_dungeon_cycle_rejects_an_unknown_trigger(client_factory: Callable[[], TestClient]):
    _, _, tools = _live_tools(client_factory)
    with pytest.raises(InvalidInput, match="unknown trigger 'bored'"):
        tools.dungeon_cycle(["bored"], "Waiting.")


def test_reaction_bands_cover_two_through_twelve_with_no_gaps():
    table = CAIRN.dice_tables["dungeon_reaction"]
    assert table.dice == "2d6"
    assert {roll: table.row_for(roll).result for roll in range(2, 13)} == REACTION_BANDS


def test_roll_reaction_returns_and_logs_the_band(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _live_tools(client_factory, seed=3)
    before = _logged_kinds(app, campaign_id)
    out = tools.roll_reaction("The guard eyes the party.")
    assert set(out) == {"roll", "band", "reason"}
    assert out["band"] == REACTION_BANDS[out["roll"]]
    assert out["reason"] == "The guard eyes the party."
    assert _logged_kinds(app, campaign_id)[len(before) :] == ["reaction.rolled"]


def test_dungeon_settings_change_tables_triggers_and_notes(
    client_factory: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
):
    _, _, tools = _live_tools(client_factory)
    rules = dungeon.configure_dungeon(
        {
            "event_table": "events",
            "reaction_table": "reactions",
            "triggers": ["alarm"],
            "notes": {"Quiet": "Keep watch."},
        },
        CAIRN.character,
        "custom dungeon",
    )
    tools = replace(
        tools,
        rule_data={"dungeon": rules},
        dice_tables={
            "events": CAIRN.dice_tables["dungeon_events"],
            "reactions": CAIRN.dice_tables["dungeon_reaction"],
        },
    )
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: 6)
    assert tools.dungeon_cycle(["alarm"], "A new danger.")["note"] == "Keep watch."
    assert tools.roll_reaction("A meeting.")["band"] == "Curious"
    with pytest.raises(InvalidInput, match="unknown trigger 'loud'"):
        tools.dungeon_cycle(["loud"], "Old trigger.")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event_table", ""),
        ("reaction_table", None),
        ("triggers", ["alarm", "alarm"]),
        ("triggers", ["alarm", 1]),
        ("notes", {"Quiet": ""}),
    ],
)
def test_dungeon_settings_reject_invalid_configuration(field: str, value: object):
    data: dict[str, object] = {
        "event_table": "events",
        "reaction_table": "reactions",
        "triggers": ["alarm"],
        "notes": {"Quiet": "Keep watch."},
    }
    data[field] = value
    with pytest.raises(ContentError, match=field):
        dungeon.configure_dungeon(data, CAIRN.character, "custom dungeon")


def test_dungeon_settings_reject_unknown_fields():
    with pytest.raises(ContentError, match="unknown settings.*note"):
        dungeon.configure_dungeon(
            {"event_table": "events", "note": "Misspelled"},
            CAIRN.character,
            "custom dungeon",
        )


def test_reaction_table_does_not_require_a_dungeon_event_table(
    client_factory: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
):
    _, _, tools = _live_tools(client_factory)
    rules = dungeon.configure_dungeon(
        {"reaction_table": "reactions"}, CAIRN.character, "reaction only"
    )
    tools = replace(
        tools,
        rule_data={"dungeon": rules},
        dice_tables={"reactions": CAIRN.dice_tables["dungeon_reaction"]},
    )
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: 6)
    assert tools.roll_reaction("A meeting.")["band"] == "Curious"
    with pytest.raises(InvalidInput, match="no dungeon event table"):
        tools.dungeon_cycle([], "Not available.")


def test_dungeon_event_table_does_not_require_a_reaction_table(
    client_factory: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
):
    _, _, tools = _live_tools(client_factory)
    rules = dungeon.configure_dungeon({"event_table": "events"}, CAIRN.character, "event only")
    tools = replace(
        tools,
        rule_data={"dungeon": rules},
        dice_tables={"events": CAIRN.dice_tables["dungeon_events"]},
    )
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: 6)
    assert tools.dungeon_cycle([], "A quiet moment.")["event"] == "Quiet"
    with pytest.raises(InvalidInput, match="no reaction table"):
        tools.roll_reaction("Not available.")


def test_the_tools_are_in_the_tool_list_and_wired_to_python():
    names = {"dungeon_cycle", "roll_reaction"}
    assert names <= set(CAIRN.tool_calls)
    specs = {spec["function"]["name"]: spec for spec in tool_specs(CAIRN.tool_calls) or []}
    assert names <= set(specs)
    cycle = specs["dungeon_cycle"]["function"]["parameters"]
    assert set(cycle["properties"]) == {"triggers", "reason"}
    assert cycle["properties"]["triggers"]["items"]["enum"] == [
        "new_area",
        "loud",
        "hasty",
        "lingering",
    ]
    assert set(specs["roll_reaction"]["function"]["parameters"]["properties"]) == {"reason"}
    assert CAIRN.tool_calls["dungeon_cycle"].world_method == "dungeon_cycle"
    assert CAIRN.tool_calls["dungeon_cycle"].function is None
    assert CAIRN.tool_calls["roll_reaction"].world_method == "roll_reaction"
    assert CAIRN.tool_calls["roll_reaction"].function is None


def _context(tools: WorldTools) -> ToolContext:
    async def quiet_speak(speaker: str, profile: str, intent: str, replace: bool) -> None:
        return None

    return ToolContext(
        world=tools,
        speak=quiet_speak,
        ooc=lambda narrate: None,
        rules=CAIRN.rules,
        lookup_tools={},
    )


def _run_tool(name: str, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Run one named tool through the engine, as the GM would."""
    request = ToolRequest(id="call_1", name=name, arguments=json.dumps(arguments))
    run = asyncio.run(run_tool(CAIRN.tool_calls, request, ctx=ctx))
    assert isinstance(run, ToolRun)
    return json.loads(run.output)


def test_the_tool_functions_reach_the_world_through_the_context(
    client_factory: Callable[[], TestClient], monkeypatch: pytest.MonkeyPatch
):
    app, campaign_id, tools = _live_tools(client_factory)
    monkeypatch.setattr(dungeon, "roll_total", lambda formula, rng=None, plus=None: 6)
    ctx = _context(tools)
    out = _run_tool("dungeon_cycle", {"triggers": ["loud"], "reason": "Hammering."}, ctx)
    assert out["event"] == "Quiet"
    reaction = _run_tool("roll_reaction", {"reason": "Who goes there?"}, ctx)
    assert reaction["band"] == REACTION_BANDS[reaction["roll"]]
    assert _logged_kinds(app, campaign_id)[-2:] == ["dungeon.event", "reaction.rolled"]
