from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cygnusloom.content.library import EncounterGrid
from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules.context import ToolContext, brief
from cygnusloom.services import campaigns as campaigns_service
from cygnusloom.services import encounters
from cygnusloom.services import turns as turns_service
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    NPC_KIND,
    PC_KIND,
    CampaignState,
    Character,
    ChatGM,
    ChatPlayer,
    Encounter,
    EncounterTurnBegun,
    ParticipantLeft,
    group_by_side,
    name_key,
    record,
    speaker_name,
    token_label,
    token_labels,
)
from cygnusloom.services.tools import ToolRun, run_tool
from cygnusloom.services.world import WorldTools
from tests.conftest import content_library, csrf_token
from tests.factories import (
    answer,
    campaign_ready,
    campaign_ready_fast,
    create_character,
    handle_of,
    place_pc,
    send_message,
)
from tests.factories import (
    db as _db,
)
from tests.factories import (
    open_campaign as _state,
)
from tests.test_character_creation import _cairn_campaign, _complete_form
from tests.test_combat import _tools
from tests.test_tools import _script

LIBRARY = content_library()
CAIRN_GRID = LIBRARY.rule_sets["cairn2e"].grid
CAIRN_TOOLS = LIBRARY.rule_sets["cairn2e"].tool_calls
MAP = "Mossbell Green"
TOWN = "Mossbell Hollow"


def _ctx(
    app: FastAPI,
    campaign_id: int,
    speak: Callable[[str, str, str, bool], Any] | None = None,
) -> ToolContext:
    """The tool context the app builds, from the fixture rule set's own tools."""
    rule_set = LIBRARY.rule_sets["rolltest"]

    async def quiet_speak(speaker: str, profile: str, intent: str, replace: bool) -> None:
        return None

    return ToolContext(
        world=WorldTools(
            engine=app.state.engine,
            campaign_id=campaign_id,
            tables=dict(LIBRARY.core.tables),
            rng=random.Random(0),
            character=rule_set.character,
            plus="sum",
        ),
        speak=speak or quiet_speak,
        ooc=lambda narrate: None,
        rules=rule_set.rules,
        lookup_tools={
            tool.name: brief(tool.description)
            for tool in rule_set.tool_calls.values()
            if tool.lookup
        },
    )


def _call(
    app: FastAPI,
    campaign_id: int,
    name: str,
    arguments: dict[str, Any],
    grid: EncounterGrid | None = None,
) -> dict[str, Any]:
    ctx = _ctx(app, campaign_id)
    if grid is not None:
        ctx = replace(ctx, world=replace(ctx.world, grid=grid))
    request = ToolRequest(id="call_1", name=name, arguments=json.dumps(arguments))
    run = asyncio.run(run_tool(CAIRN_TOOLS, request, None, ctx))
    assert isinstance(run, ToolRun)
    return json.loads(run.output)


def _encounter_with(
    client_factory: Callable[[], TestClient], columns: int = 20, rows: int = 20, cairn: bool = False
) -> tuple[TestClient, int]:
    """A campaign with Ada placed in town, a map there, an encounter started, and Pip (an NPC)
    and Ada joined in that order. The Cairn option gives a Cairn campaign, whose GM has the
    encounter tools in its own table; the test campaign has none of them."""
    if cairn:
        client, campaign_id = _cairn_campaign(client_factory)
        created = create_character(
            client, campaign_id, name="Ada", fields=_complete_form(client, campaign_id)
        )
        assert created.status_code == 303
        answer(client, campaign_id, "continue")
        _call(
            client.app, campaign_id, "create_location", {"name": TOWN, "description": "A square."}
        )
    else:
        client, campaign_id = campaign_ready_fast(client_factory)
    app = client.app
    place_pc(client, campaign_id, TOWN)
    created = _call(
        app,
        campaign_id,
        "create_encounter_map",
        {
            "name": MAP,
            "location": handle_of(app, campaign_id, TOWN),
            "columns": columns,
            "rows": rows,
            "description": "Open ground.",
        },
    )
    assert created["created"] == "encounter map"
    assert _call(app, campaign_id, "start_encounter", {"map": handle_of(app, campaign_id, MAP)})["started"] == "encounter"
    _call(
        app,
        campaign_id,
        "create_npc",
        {"name": "Pip", "location": handle_of(app, campaign_id, TOWN), "description": "A scruffy courier."},
    )
    assert (
        _call(app, campaign_id, "add_participant", {"ref": handle_of(app, campaign_id, "Pip"), "auto_place": False})["added"]
        == "Pip"
    )
    assert (
        _call(app, campaign_id, "add_participant", {"ref": handle_of(app, campaign_id, "Ada"), "auto_place": False})["added"]
        == "Ada"
    )
    return client, campaign_id


def _begin(app: FastAPI, campaign_id: int, name: str) -> None:
    with _db(app) as db:
        encounters.begin_turn(db, campaign_id, name)


def _end(app: FastAPI, campaign_id: int, name: str, by_player: bool) -> dict[str, Any]:
    with _db(app) as db:
        return encounters.end_turn(db, campaign_id, name, by_player)


def _finish_gm_reply(app: FastAPI, campaign_id: int) -> None:
    """The GM's final reply, which closes the NPC turn it was playing out."""
    with _db(app) as db:
        record(db, campaign_id, ChatGM(content="The turn plays out.", model="test"))
        db.commit()


def _place(
    app: FastAPI,
    campaign_id: int,
    name: str,
    column: int,
    row: int,
    grid: EncounterGrid | None = CAIRN_GRID,
) -> dict[str, Any]:
    return _call(
        app,
        campaign_id,
        "place_participant",
        {"ref": handle_of(app, campaign_id, name), "column": column, "row": row},
        grid,
    )


def _encounter(app: FastAPI, campaign_id: int) -> CampaignState:
    return _state(app, campaign_id)


def test_map_creation_is_validated(client_factory: Callable[[], TestClient]):
    client, campaign_id = campaign_ready(client_factory)
    app = client.app
    place_pc(client, campaign_id, TOWN)
    args = {
        "name": MAP,
        "location": handle_of(app, campaign_id, TOWN),
        "columns": 20,
        "rows": 20,
        "description": "Open.",
    }
    assert _call(app, campaign_id, "create_encounter_map", args)["columns"] == 20
    assert "already" in _call(app, campaign_id, "create_encounter_map", args)["error"]
    for columns, rows in ((0, 20), (61, 20), (20, 61)):
        bad = {**args, "name": f"Map {columns} {rows}", "columns": columns, "rows": rows}
        assert "error" in _call(app, campaign_id, "create_encounter_map", bad)
    nowhere = {**args, "name": "Lost Green", "location": "Nowhere"}
    assert "there is no place with ref" in _call(app, campaign_id, "create_encounter_map", nowhere)["error"]
    assert set(_encounter(app, campaign_id).maps) == {"mossbell-green"}


def test_only_one_encounter_runs_and_participants_join_in_order(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    state = _encounter(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.order == ["Pip", "Ada"]
    assert (
        "already in the encounter"
        in _call(app, campaign_id, "add_participant", {"ref": handle_of(app, campaign_id, "Pip")})["error"]
    )
    _call(
        app,
        campaign_id,
        "create_encounter_map",
        {
            "name": "Other Green",
            "location": handle_of(app, campaign_id, TOWN),
            "columns": 5,
            "rows": 5,
            "description": "Elsewhere.",
        },
    )
    refused = _call(app, campaign_id, "start_encounter", {"map": handle_of(app, campaign_id, "Other Green")})
    assert "already in progress" in refused["error"]


def test_a_joining_participant_is_placed_at_their_side_edge(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _call(
        app,
        campaign_id,
        "create_npc",
        {"name": "Moss", "location": handle_of(app, campaign_id, TOWN), "description": "A bramble."},
    )

    added = _call(app, campaign_id, "add_participant", {"ref": handle_of(app, campaign_id, "Moss"), "auto_place": True})

    assert added["side"] == "foes"
    assert (added["column"], added["row"]) == (9, 0)
    state = _encounter(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.cells[name_key("Moss")] == (9, 0)

    manual = _call(app, campaign_id, "add_participant", {"ref": handle_of(app, campaign_id, "Pip")})
    assert "column" not in manual


def test_stage_encounter_starts_and_places_a_whole_roster(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = campaign_ready_fast(client_factory)
    app = client.app
    place_pc(client, campaign_id, TOWN)
    assert "error" not in _call(
        app,
        campaign_id,
        "create_encounter_map",
        {"name": MAP, "location": handle_of(app, campaign_id, TOWN), "columns": 12, "rows": 12, "description": "Yard."},
    )
    assert "error" not in _call(
        app,
        campaign_id,
        "create_npc",
        {
            "name": "Mott",
            "location": handle_of(app, campaign_id, TOWN),
            "description": "A foreman.",
            "armor": 12,
            "attacks": [{"name": "hook", "dice": "1d6+1"}],
            "summary": "Rill's foreman, a heavy man in a tarred coat.",
        },
    )
    assert "error" not in _call(
        app,
        campaign_id,
        "create_npc",
        {
            "name": "Oss",
            "location": handle_of(app, campaign_id, TOWN),
            "description": "A hired man.",
            "attacks": [{"name": "hatchet", "dice": "1d6"}],
        },
    )

    staged = _call(
        app,
        campaign_id,
        "stage_encounter",
        {
            "map": handle_of(app, campaign_id, MAP),
            "roster": [
                {
                    "name": handle_of(app, campaign_id, "Mott"),
                    "side": "foes",
                    "column": 10,
                    "row": 2,
                },
                {"name": handle_of(app, campaign_id, "Oss"), "side": "foes"},
            ],
        },
    )

    assert staged["started"] == "encounter"
    assert [entry["name"] for entry in staged["staged"]] == ["Mott", "Oss"]
    assert staged["staged"][0]["column"] == 10
    state = _encounter(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.map == MAP
    assert state.encounter.cells[name_key("Mott")] == (10, 2)
    assert state.encounter.cells[name_key("Oss")] == (11, 0)
    mott = state.characters[name_key("Mott")]
    assert mott.armor == 12
    assert mott.attacks == {"hook": "1d6+1"}
    assert state.known[name_key("Mott")].summary == "Rill's foreman, a heavy man in a tarred coat."


def test_stage_encounter_can_add_reinforcements_and_refuses_a_wrong_map(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _call(
        app,
        campaign_id,
        "create_npc",
        {"name": "Moss", "location": handle_of(app, campaign_id, TOWN), "description": "A bramble."},
    )

    moss = handle_of(app, campaign_id, "Moss")
    added = _call(app, campaign_id, "stage_encounter", {"roster": [{"name": moss}]})
    assert added["started"] == "reinforcements"
    assert added["staged"][0]["column"] == 9
    wrong = _call(
        app,
        campaign_id,
        "stage_encounter",
        {"map": "other", "roster": [{"name": moss}]},
    )
    assert "there is no map with ref" in wrong["error"]


def test_stage_encounter_validates_the_roster(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _call(
        app,
        campaign_id,
        "create_npc",
        {"name": "Moss", "location": handle_of(app, campaign_id, TOWN), "description": "A bramble."},
    )
    moss = handle_of(app, campaign_id, "Moss")
    duplicate = _call(
        app,
        campaign_id,
        "stage_encounter",
        {"roster": [{"name": moss}, {"name": moss}]},
    )
    assert "more than once" in duplicate["error"]
    half_cell = _call(
        app,
        campaign_id,
        "stage_encounter",
        {"roster": [{"name": moss, "column": 1}]},
    )
    assert "both column and row" in half_cell["error"]
    unknown = _call(
        app,
        campaign_id,
        "stage_encounter",
        {"roster": [{"name": "Nobody"}]},
    )
    assert "Nobody" in unknown["error"]


def test_the_gm_can_reorder_the_encounter_and_keep_the_next_turn(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    result = _call(
        app,
        campaign_id,
        "adjust_encounter_order",
        {"order": [handle_of(app, campaign_id, "Ada"), handle_of(app, campaign_id, "Pip")]},
    )
    assert result["order"] == ["Ada", "Pip"]
    assert result["next"] == "Pip"
    state = _encounter(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.order == ["Ada", "Pip"]
    assert state.encounter.order[state.encounter.up] == "Pip"


def test_the_gm_can_set_whose_turn_is_running(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    _begin(app, campaign_id, "Pip")
    result = _call(
        app, campaign_id, "adjust_encounter_order", {"current": handle_of(app, campaign_id, "Ada")}
    )
    assert result["current"] == "Ada"
    state = _encounter(app, campaign_id)
    assert state.encounter is not None
    assert state.encounter.acting == "Ada"
    assert state.encounter.order[state.encounter.up] == "Ada"
    assert state.turn is not None and state.turn.actor is None


def test_an_order_change_names_every_participant_once(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    ada = handle_of(app, campaign_id, "Ada")
    assert "every participant" in _call(app, campaign_id, "adjust_encounter_order", {})["error"]
    assert (
        "exactly once"
        in _call(app, campaign_id, "adjust_encounter_order", {"order": [ada]})["error"]
    )
    assert (
        "exactly once"
        in _call(app, campaign_id, "adjust_encounter_order", {"order": [ada, ada]})["error"]
    )
    assert (
        "there is no character with ref"
        in _call(app, campaign_id, "adjust_encounter_order", {"current": "Nobody"})["error"]
    )


def test_participant_off_the_encounter_location_gets_a_warning(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    _call(app, campaign_id, "create_location", {"name": "Far Shore", "description": "Across."})
    _call(
        app,
        campaign_id,
        "create_npc",
        {"name": "Wren", "location": handle_of(app, campaign_id, "Far Shore"), "description": "A ferry hand."},
    )
    added = _call(app, campaign_id, "add_participant", {"ref": handle_of(app, campaign_id, "Wren")})
    assert added["added"] == "Wren"
    assert "not at Mossbell Hollow" in added["warning"]
    assert _call(app, campaign_id, "remove_participant", {"ref": handle_of(app, campaign_id, "Wren")}) == {"removed": "Wren"}


def test_participant_with_no_attacks_gets_a_warning(
    client_factory: Callable[[], TestClient],
):
    """An NPC with a sheet but no attacks can take a turn in the order, but the GM should hear
    before the fight that they cannot strike. The result warns without refusing the join."""
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    _call(
        app,
        campaign_id,
        "create_npc",
        {"name": "Wren", "location": handle_of(app, campaign_id, TOWN), "description": "A ferry hand."},
    )

    added = _call(app, campaign_id, "add_participant", {"ref": handle_of(app, campaign_id, "Wren")})

    assert added["added"] == "Wren"
    assert "has no attacks" in added["warning"]
    assert "update_npc" in added["warning"]


def test_placement_is_bounded_occupied_and_movement_limited(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    assert "error" not in _place(app, campaign_id, "Ada", 19, 19)
    assert "can only go to columns 0 to 19" in _place(app, campaign_id, "Pip", 20, 0)["error"]
    assert "taken by Ada" in _place(app, campaign_id, "Pip", 19, 19)["error"]
    # Off-turn moves and the first placement cost nothing.
    assert _place(app, campaign_id, "Pip", 0, 0)["placed"] == "Pip"

    _begin(app, campaign_id, "Pip")
    refused = _place(app, campaign_id, "Pip", 9, 0)
    assert "can move 8 more cells this turn, and that is 9" in refused["error"]
    moved = _place(app, campaign_id, "Pip", 8, 0)
    assert moved["moves_left"] == 0
    assert "can move 0 more cells" in _place(app, campaign_id, "Pip", 9, 0)["error"]
    forced = _call(
        app,
        campaign_id,
        "place_participant",
        {"ref": handle_of(app, campaign_id, "Pip"), "column": 9, "row": 0, "force": True},
        CAIRN_GRID,
    )
    assert forced["placed"] == "Pip"
    assert forced["moves_left"] == 0
    occupied = _call(
        app,
        campaign_id,
        "place_participant",
        {"ref": handle_of(app, campaign_id, "Pip"), "column": 19, "row": 19, "force": True},
        CAIRN_GRID,
    )
    assert occupied["placed"] == "Pip"
    assert occupied["column"] == 19 and occupied["row"] == 19


def test_only_the_acting_participant_may_move_during_a_turn(
    client_factory: Callable[[], TestClient],
):
    """Each character moves on their own turn. Another character cannot be shifted during
    someone else's turn, or an NPC could close in for free before its turn; a first placement
    for a new participant is still allowed, and the story can force an exception."""
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    _place(app, campaign_id, "Ada", 1, 1)
    _place(app, campaign_id, "Pip", 5, 5)
    _begin(app, campaign_id, "Pip")

    refused = _place(app, campaign_id, "Ada", 2, 1)
    assert "it is Pip's turn, not Ada's" in refused["error"]
    assert "moves on their own turn" in refused["error"]

    # A new participant, such as a reinforcement, still takes their first placement.
    _call(
        app,
        campaign_id,
        "create_npc",
        {"name": "Wren", "location": handle_of(app, campaign_id, TOWN), "description": "A ferry hand."},
    )
    assert _call(app, campaign_id, "add_participant", {"ref": handle_of(app, campaign_id, "Wren")})["added"] == "Wren"
    assert _place(app, campaign_id, "Wren", 0, 0)["placed"] == "Wren"

    # The acting character still moves normally.
    assert _place(app, campaign_id, "Pip", 6, 5)["placed"] == "Pip"

    forced = _call(
        app,
        campaign_id,
        "place_participant",
        {"ref": handle_of(app, campaign_id, "Ada"), "column": 2, "row": 1, "force": True},
        CAIRN_GRID,
    )
    assert forced["placed"] == "Ada"
    assert forced["moved_from"] == {"column": 1, "row": 1}


def test_the_orientation_ties_an_unnamed_player_action_to_the_acting_character(
    client_factory: Callable[[], TestClient],
):
    """When a player character's turn is running, the GM is told that an action naming no other
    character belongs to that character, so "sacred flame the goblin" is not read as another
    party member's spell."""
    from cygnusloom.services.views import _encounter_lines

    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    rule_set = LIBRARY.rule_sets["cairn2e"]
    _begin(app, campaign_id, "Pip")
    lines = _encounter_lines(_encounter(app, campaign_id), CAIRN_GRID, rule_set.combat)
    assert not any("The player controls this character" in line for line in lines)

    _end(app, campaign_id, "Pip", by_player=False)
    _finish_gm_reply(app, campaign_id)
    _begin(app, campaign_id, "Ada")
    lines = _encounter_lines(_encounter(app, campaign_id), CAIRN_GRID, rule_set.combat)
    assert any(
        line.startswith("Taking their turn now: Ada")
        and "The player controls this character" in line
        and "names no other character" in line
        for line in lines
    )


def test_turns_follow_join_order_and_wrap_into_a_new_round(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    first_round = _encounter(app, campaign_id).encounter.round

    with pytest.raises(InvalidInput, match="it is Pip's turn next"):
        _begin(app, campaign_id, "Ada")
    _begin(app, campaign_id, "Pip")
    with pytest.raises(InvalidInput, match="the GM ends Pip's turn"):
        _end(app, campaign_id, "Pip", by_player=True)
    assert _end(app, campaign_id, "Pip", by_player=False) == {"ended_turn": "Pip"}
    _finish_gm_reply(app, campaign_id)

    assert _encounter(app, campaign_id).encounter.acting is None
    _begin(app, campaign_id, "Ada")
    with pytest.raises(InvalidInput, match="the player ends Ada's turn"):
        _end(app, campaign_id, "Ada", by_player=False)
    assert _end(app, campaign_id, "Ada", by_player=True) == {"ended_turn": "Ada"}
    assert _encounter(app, campaign_id).encounter.round == first_round + 1


def test_encounter_ends_mid_turn(client_factory: Callable[[], TestClient]):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _begin(app, campaign_id, "Pip")
    assert _call(app, campaign_id, "end_encounter", {})["ended"] == "encounter"
    assert _encounter(app, campaign_id).encounter is None
    _finish_gm_reply(app, campaign_id)
    assert _encounter(app, campaign_id).turn is None


def test_combat_movement_moves_the_map_token_too(
    client_factory: Callable[[], TestClient],
):
    """The board during a fight uses encounter cells, but the local map token should follow, so
    the map the player falls back to after the fight is not stale."""
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    _place(app, campaign_id, "Ada", 3, 4)
    _place(app, campaign_id, "Pip", 7, 8)

    entry = _encounter(app, campaign_id).maps[name_key(MAP)]

    assert entry.tokens[name_key("Ada")] == (3, 4)
    assert entry.tokens[name_key("Pip")] == (7, 8)


def test_an_ended_encounter_leaves_everyone_on_the_map(
    client_factory: Callable[[], TestClient],
):
    """The fight's final cells become the local map's tokens, so the map does not go blank and
    the GM need not place every survivor again. A participant from another place is left off."""
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    _place(app, campaign_id, "Ada", 3, 4)
    _place(app, campaign_id, "Pip", 7, 8)
    _call(app, campaign_id, "create_location", {"name": "Far Shore", "description": "Across."})
    _call(
        app,
        campaign_id,
        "create_npc",
        {"name": "Wren", "location": handle_of(app, campaign_id, "Far Shore"), "description": "A ferry hand."},
    )
    _call(app, campaign_id, "add_participant", {"ref": handle_of(app, campaign_id, "Wren")})
    _place(app, campaign_id, "Wren", 1, 2)

    assert _call(app, campaign_id, "end_encounter", {})["ended"] == "encounter"

    entry = _encounter(app, campaign_id).maps[name_key(MAP)]
    assert entry.tokens[name_key("Ada")] == (3, 4)
    assert entry.tokens[name_key("Pip")] == (7, 8)
    assert name_key("Wren") not in entry.tokens


def test_removing_the_acting_participant_passes_the_turn_on(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _begin(app, campaign_id, "Pip")
    assert _call(app, campaign_id, "remove_participant", {"ref": handle_of(app, campaign_id, "Pip")}) == {"removed": "Pip"}
    state = _encounter(app, campaign_id).encounter
    assert state.acting is None
    assert state.order == ["Ada"]
    _finish_gm_reply(app, campaign_id)
    _begin(app, campaign_id, "Ada")
    _end(app, campaign_id, "Ada", by_player=True)
    assert _call(app, campaign_id, "end_encounter", {})["ended"] == "encounter"


def test_a_next_up_player_character_may_attack_while_none_is_acting(
    client_factory: Callable[[], TestClient],
):
    """A settled order leaves nobody acting between turns. The player character whose turn is
    next may strike; an NPC, or a player character who is not next, still needs their turn."""
    client, campaign_id = _encounter_with(client_factory, cairn=True)
    app = client.app
    tools = _tools(app, campaign_id)
    tools.create_monster(
        "Bo",
        TOWN,
        description="A test foe.",
        stats={"hp": 6, "str": 10, "dex": 10, "wil": 10},
        attacks=[{"name": "Claw", "dice": "1d6"}],
    )
    assert tools.add_participant("Bo")["added"] == "Bo"

    # Pip joined first, so Ada is a player character who is not next, and Pip is next but an NPC.
    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        tools.player_attack("Bo", "unarmed", damage_roll=1)
    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        tools.attack("Pip", "Claw", "Ada")

    # Pip's turn passes; Ada is next with nobody acting.
    _begin(app, campaign_id, "Pip")
    _end(app, campaign_id, "Pip", by_player=False)
    _finish_gm_reply(app, campaign_id)
    state = _encounter(app, campaign_id).encounter
    assert state is not None and state.acting is None
    assert state.order[state.up] == "Ada"

    result = tools.player_attack("Bo", "unarmed", damage_roll=1)
    assert result["target"] == "Bo"


def _next_up_ada(
    client_factory: Callable[[], TestClient],
) -> tuple[TestClient, int, Any]:
    """A Cairn encounter where Pip has passed and Ada is next with nobody acting."""
    client, campaign_id = _encounter_with(client_factory, cairn=True)
    app = client.app
    tools = _tools(app, campaign_id)
    tools.create_monster(
        "Bo",
        TOWN,
        description="A test foe.",
        stats={"hp": 6, "str": 10, "dex": 10, "wil": 10},
        attacks=[{"name": "Claw", "dice": "1d6"}],
    )
    assert tools.add_participant("Bo")["added"] == "Bo"
    _begin(app, campaign_id, "Pip")
    _end(app, campaign_id, "Pip", by_player=False)
    _finish_gm_reply(app, campaign_id)
    state = _encounter(app, campaign_id).encounter
    assert state is not None and state.acting is None
    assert state.order[state.up] == "Ada"
    return client, campaign_id, tools


def test_a_next_up_players_attack_is_spent_when_the_turn_opens(
    client_factory: Callable[[], TestClient],
):
    """The attack the reply lets a next-up player character make belongs to the turn that opens
    when the reply ends, so the turn does not grant a second one."""
    client, campaign_id, tools = _next_up_ada(client_factory)
    app = client.app
    tools.player_attack("Bo", "unarmed", damage_roll=1)
    _begin(app, campaign_id, "Ada")
    state = _encounter(app, campaign_id).encounter
    assert state is not None
    assert state.acting == "Ada"
    assert state.attacked == 1
    assert state.actions_used == 1
    with pytest.raises(InvalidInput, match="already attacked this turn"):
        tools.player_attack("Bo", "unarmed", damage_roll=1)


def test_a_forced_attack_by_another_character_does_not_spend_the_next_turn(
    client_factory: Callable[[], TestClient],
):
    """An attack the GM forces while Ada is next but not yet acting is not hers to spend."""
    client, campaign_id, tools = _next_up_ada(client_factory)
    app = client.app
    tools.attack("Bo", "Claw", "Ada", force=True)
    _begin(app, campaign_id, "Ada")
    state = _encounter(app, campaign_id).encounter
    assert state is not None and state.acting == "Ada"
    assert state.attacked == 0
    assert state.actions_used == 0


def test_an_order_change_during_the_next_up_window_drops_the_spent_budget(
    client_factory: Callable[[], TestClient],
):
    """If a correction makes someone else next, the action spent for the old next participant
    does not become the new participant's spent action."""
    client, campaign_id, tools = _next_up_ada(client_factory)
    app = client.app
    tools.player_attack("Bo", "unarmed", damage_roll=1)
    tools.adjust_encounter_order(["Pip", "Ada", "Bo"], current="Pip")
    state = _encounter(app, campaign_id).encounter
    assert state is not None and state.acting == "Pip"
    assert state.attacked == 0
    assert state.actions_used == 0


def test_removing_the_next_up_character_drops_their_spent_budget(
    client_factory: Callable[[], TestClient],
):
    """A participant who leaves does not leave a spent action behind for the next participant."""
    client, campaign_id, tools = _next_up_ada(client_factory)
    app = client.app
    tools.player_attack("Bo", "unarmed", damage_roll=1)
    assert tools.remove_participant("Ada") == {"removed": "Ada"}
    state = _encounter(app, campaign_id).encounter
    assert state is not None and state.acting is None
    assert state.order == ["Pip", "Bo"]
    assert state.attacked == 0
    assert state.actions_used == 0


def test_a_next_up_players_move_is_spent_when_the_turn_opens(
    client_factory: Callable[[], TestClient],
):
    """Moving during the reply that begins the encounter spends the turn's movement."""
    client, campaign_id, tools = _next_up_ada(client_factory)
    app = client.app
    tools.place_participant("Ada", 1, 1)
    moved = tools.place_participant("Ada", 2, 1)
    assert moved["cost"] == 1
    _begin(app, campaign_id, "Ada")
    state = _encounter(app, campaign_id).encounter
    assert state is not None and state.acting == "Ada"
    assert state.moved == 1


def test_handing_a_running_turn_to_the_gm_keeps_its_budget(
    client_factory: Callable[[], TestClient],
):
    """A hand-over is not a new turn, so the action already spent stays spent."""
    client, campaign_id, tools = _next_up_ada(client_factory)
    app = client.app
    tools.player_attack("Bo", "unarmed", damage_roll=1)
    _begin(app, campaign_id, "Ada")
    with _db(app) as db:
        record(
            db,
            campaign_id,
            EncounterTurnBegun(name="Ada", gm_played=True, announce=False, resume=True),
        )
        db.commit()
    state = _encounter(app, campaign_id).encounter
    assert state is not None
    assert state.acting == "Ada"
    assert state.gm_played is True
    assert state.attacked == 1
    assert state.actions_used == 1


def test_an_effect_on_an_npc_waits_for_a_turn_and_force_allows_it(
    client_factory: Callable[[], TestClient],
):
    """Nothing changes an NPC's encounter state between turns. A save, harm, or condition
    belongs to someone's turn; the GM can still force one the story needs outside the order."""
    client, campaign_id = _encounter_with(client_factory, cairn=True)
    app = client.app
    tools = _tools(app, campaign_id)
    tools.create_monster(
        "Hound",
        TOWN,
        description="A lean hound.",
        stats={"hp": 6, "str": 10, "dex": 10, "wil": 10},
        armor=0,
        attacks=[{"name": "Bite", "dice": "1d6"}],
    )
    assert tools.add_participant("Hound")["added"] == "Hound"

    # Play Pip's and Ada's turns so the hound is next with nobody acting.
    _begin(app, campaign_id, "Pip")
    _end(app, campaign_id, "Pip", by_player=False)
    _finish_gm_reply(app, campaign_id)
    if _encounter(app, campaign_id).encounter.acting is None:
        _begin(app, campaign_id, "Ada")
    _end(app, campaign_id, "Ada", by_player=True)
    _finish_gm_reply(app, campaign_id)
    state = _encounter(app, campaign_id).encounter
    assert state is not None and state.acting is None
    assert state.order[state.up] == "Hound"

    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        tools.roll_save("Hound", "dex", "a spell")
    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        tools.harm_character("Hound", "str", 1, "a spell")
    with pytest.raises(InvalidInput, match="no one is taking a turn"):
        tools.add_condition("Hound", "prone", "a spell")

    # The GM's story override lets the effect land outside the order.
    harmed = tools.harm_character("Hound", "str", 1, "a spell", force=True)
    assert harmed["taken"] == 1


def test_guards_protect_participants_maps_and_locations(client_factory: Callable[[], TestClient]):
    client, campaign_id = _encounter_with(client_factory, columns=20, rows=20)
    app = client.app
    _place(app, campaign_id, "Ada", 19, 19, grid=None)

    assert "in the encounter" in _call(app, campaign_id, "delete_npc", {"ref": handle_of(app, campaign_id, "Pip")})["error"]
    assert (
        "in use by the encounter"
        in _call(app, campaign_id, "delete_encounter_map", {"ref": handle_of(app, campaign_id, MAP)})["error"]
    )
    shrink = {"name": MAP, "columns": 10, "rows": 10, "description": "Smaller."}
    assert "error" in _call(app, campaign_id, "update_encounter_map", shrink)

    _call(app, campaign_id, "create_location", {"name": "Far Shore", "description": "Across."})
    _call(
        app,
        campaign_id,
        "create_encounter_map",
        {
            "name": "Shore Green",
            "location": handle_of(app, campaign_id, "Far Shore"),
            "columns": 5,
            "rows": 5,
            "description": "Pebbles.",
        },
    )
    assert (
        "encounter map"
        in _call(app, campaign_id, "delete_location", {"ref": handle_of(app, campaign_id, "Far Shore")})["error"]
    )


def _npc_turn_stream(client: TestClient, campaign_id: int, name: str) -> list[dict[str, Any]]:
    token = csrf_token(client, "/campaigns")
    response = client.post(
        f"/campaigns/{campaign_id}/encounter/turn/stream",
        data={"csrf_token": token, "name": name},
    )
    assert response.status_code == 200
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def _encounter_post(client: TestClient, campaign_id: int, action: str, name: str):
    token = csrf_token(client, "/campaigns")
    return client.post(
        f"/campaigns/{campaign_id}/encounter/turn/{action}",
        data={"csrf_token": token, "name": name},
        follow_redirects=False,
    )


def test_npc_turn_is_played_out_and_ends_automatically(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10, cairn=True)
    app = client.app
    # The directive's turn is the GM's reply to the player's message; the NPC's turn is the next.
    script = _script(
        {"text": "Pip waits by the gate."},
        {"text": "Pip ducks behind the crate."},
    )
    assert send_message(client, campaign_id, script).status_code == 303

    lines = _npc_turn_stream(client, campaign_id, "Pip")

    assert lines[-1]["type"] == "saved"
    state = _state(app, campaign_id)
    # The engine ends the NPC's turn when the reply finishes, and Ada's turn starts on its own.
    assert state.turn is None
    assert state.encounter.acting == "Ada"
    assert state.encounter.up == 1
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "End Pip&#39;s turn" not in page
    assert "Start Ada's turn" not in page
    assert "End your turn" in page
    # The turn panel shows the leftover resources as compact icon chips, not long sentences.
    assert 'id="dialog-turn-resource"' in page
    assert 'data-turn-resource-title="Attacks"' in page
    assert 'aria-label="Attacks: 1 of 1 left"' in page
    assert 'data-turn-resource-title="Movement"' in page
    assert "then end the turn. Attacks left:" not in page


def test_the_encounter_view_reports_the_turns_remaining_resources(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    _begin(app, campaign_id, "Pip")
    state = _encounter(app, campaign_id)
    combat = LIBRARY.rule_sets["cairn2e"].combat
    view = encounters.encounter_view(state, CAIRN_GRID, combat)
    assert view is not None
    assert view["acting"] == "Pip"
    assert (view["attacks_left"], view["attacks_per_turn"]) == (1, 1)
    assert view["moves_left"] == CAIRN_GRID.move_cells
    assert view["has_acted"] is False


def test_an_out_of_character_npc_turn_still_ends_when_the_reply_finishes(
    client_factory: Callable[[], TestClient],
):
    """The GM can answer an NPC's turn out of character, such as when the statblock has nothing
    to roll. That reply is still the end of the turn, so the table is not left waiting on it."""
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10, cairn=True)
    app = client.app
    script = _script(
        {"text": "Pip waits by the gate."},
        {
            "rounds": [[{"name": "ooc", "arguments": {"no_narration": True}}]],
            "ooc": "Pip has no attacks to roll.",
        },
    )
    assert send_message(client, campaign_id, script).status_code == 303

    lines = _npc_turn_stream(client, campaign_id, "Pip")

    assert lines[-1]["type"] == "saved"
    state = _state(app, campaign_id)
    assert state.turn is None
    assert state.encounter.acting == "Ada"
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "End Pip&#39;s turn" not in page
    assert "End your turn" in page


def test_the_owner_can_end_an_npc_turn_the_gm_left_open(
    client_factory: Callable[[], TestClient],
):
    """A reply that finished without closing its NPC turn used to leave the table with no input.
    The owner now gets the End control for that turn so play can continue."""
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10, cairn=True)
    app = client.app
    with _db(app) as db:
        encounters.begin_turn(db, campaign_id, "Pip")
    # The old failed path: the reply is saved, the turn is closed, but the encounter still says
    # it is Pip's turn.
    _finish_gm_reply(app, campaign_id)
    state = _state(app, campaign_id)
    assert state.turn is None
    assert state.encounter is not None and state.encounter.acting == "Pip"

    page = client.get(f"/campaigns/{campaign_id}").text
    assert "End Pip&#39;s turn" in page
    assert "Pip&#39;s turn is still open." in page

    ended = _encounter_post(client, campaign_id, "end", "Pip")

    assert ended.status_code == 303
    state = _state(app, campaign_id)
    assert state.encounter is not None and state.encounter.acting == "Ada"
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "End Pip&#39;s turn" not in page
    assert "End your turn" in page


def test_a_player_turn_starts_after_the_initiative_prompt_finishes(
    client_factory: Callable[[], TestClient], monkeypatch
):
    """The player rolls initiative inside the GM's reply; when the reply ends, their turn begins."""
    client, campaign_id = _cairn_campaign(client_factory)
    created = create_character(
        client, campaign_id, name="Ada", fields=_complete_form(client, campaign_id)
    )
    assert created.status_code == 303
    answer(client, campaign_id, "continue")
    app = client.app
    rounds = [
        [
            {
                "name": "create_location",
                "arguments": {
                    "name": "Test Yard",
                    "description": "A dusty yard.",
                    "discovered": True,
                    "summary": "A dusty yard.",
                },
            }
        ],
        [
            {
                "name": "move_actor",
                "arguments": {
                    "name": handle_of(app, campaign_id, "Ada"),
                    # The place is created by the round before this one, so the script names the
                    # handle that creation hands back.
                    "location": "test-yard",
                    "mode": "in_settlement",
                },
            }
        ],
        [
            {
                "name": "create_encounter_map",
                "arguments": {
                    "name": "Test Yard Map",
                    "location": "test-yard",
                    "description": "A dusty yard.",
                    "columns": 6,
                    "rows": 6,
                },
            }
        ],
        [
            {
                "name": "start_encounter",
                "arguments": {"map": "test-yard-map"},
            }
        ],
        [
            {
                "name": "add_participant",
                "arguments": {"ref": handle_of(app, campaign_id, "Ada")},
            }
        ],
        [{"name": "player_initiative", "arguments": {"prompt": "Roll initiative."}}],
    ]
    script = _script({"rounds": rounds, "text": "The fight begins."})
    assert send_message(client, campaign_id, script).status_code == 303
    assert _state(app, campaign_id).encounter.acting is None
    pending = _state(app, campaign_id).turn
    assert pending is not None and pending.prompt is not None, pending

    # The reply ends after the roll, so Ada's turn should start without another button.
    monkeypatch.setattr(turns_service, "roll_values", lambda *args, **kwargs: ([1], 1))
    events = answer(client, campaign_id, "roll")

    assert events[-1]["type"] == "saved"
    state = _state(app, campaign_id)
    assert state.turn is None
    assert state.encounter.order == ["Ada"]
    assert state.encounter.acting == "Ada"
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "End your turn" in page
    assert "Start Ada's turn" not in page


def test_npc_turn_ends_only_when_the_gm_reply_finishes(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10, cairn=True)
    app = client.app
    script = _script({"text": "Pip waits."}, {"text": "Pip shrugs and does nothing."})
    assert send_message(client, campaign_id, script).status_code == 303

    lines = _npc_turn_stream(client, campaign_id, "Pip")

    assert lines[-1]["type"] == "saved"
    state = _state(app, campaign_id)
    assert state.turn is None
    assert state.encounter.acting == "Ada"
    assert _encounter_post(client, campaign_id, "end", "Pip").status_code == 400


def test_player_turn_starts_automatically_and_ends_by_button(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _begin(app, campaign_id, "Pip")
    _finish_gm_reply(app, campaign_id)
    _end(app, campaign_id, "Pip", by_player=False)
    _finish_gm_reply(app, campaign_id)
    assert _state(app, campaign_id).encounter.acting == "Ada"
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "Start Ada's turn" not in page
    assert "End your turn" in page

    assert _encounter_post(client, campaign_id, "end", "Ada").status_code == 303
    state = _state(app, campaign_id)
    # The new round groups the party first, so Ada's next turn starts at once.
    assert state.encounter.acting == "Ada"
    assert state.encounter.round == 2

    # With only the party left, ending a player turn still starts the next round's turn.
    _call(app, campaign_id, "remove_participant", {"ref": handle_of(app, campaign_id, "Pip")})
    assert _end(app, campaign_id, "Ada", by_player=True) == {"ended_turn": "Ada"}
    assert _encounter(app, campaign_id).encounter.acting == "Ada"


def test_top_level_turn_controls_wait_while_the_gm_is_working():
    """End and Start disappear until the GM's reply is written; the next state restores
    whichever control applies."""
    from cygnusloom.web.campaigns import _interaction_state

    actor = SimpleNamespace(kind=PC_KIND, name="Ada")
    npc = SimpleNamespace(kind=NPC_KIND, name="Pip")
    state = SimpleNamespace(
        turn=SimpleNamespace(player_id=None),
        encounter=SimpleNamespace(acting="Ada", order=["Ada", "Pip"], up=0),
        characters={"ada": actor, "pip": npc},
        owned_by=lambda character, user_id: True,
    )

    assert _interaction_state(state, 1, None, is_owner=False)["encounter_control"] == "end"
    assert _interaction_state(state, 1, None, is_owner=False, busy=True)["encounter_control"] == ""

    state.turn = None
    state.encounter = SimpleNamespace(acting="", order=["Pip"], up=0)
    assert _interaction_state(state, 1, None, is_owner=False)["encounter_control"] == "start"
    assert _interaction_state(state, 1, None, is_owner=False, busy=True)["encounter_control"] == ""


def test_a_busy_gm_hides_the_end_turn_control(client_factory: Callable[[], TestClient]):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _begin(app, campaign_id, "Pip")
    _finish_gm_reply(app, campaign_id)
    _end(app, campaign_id, "Pip", by_player=False)
    _finish_gm_reply(app, campaign_id)
    assert _state(app, campaign_id).encounter.acting == "Ada"
    with _db(app) as db:
        record(db, campaign_id, ChatPlayer(content="Ada waits."))
        db.commit()

    with campaigns_service._exclusive(campaign_id):
        page = client.get(f"/campaigns/{campaign_id}").text

    assert "End your turn" not in page
    assert "The GM is finishing the turn…" in page


def test_a_busy_gm_hides_the_start_turn_control(client_factory: Callable[[], TestClient]):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _begin(app, campaign_id, "Pip")
    _finish_gm_reply(app, campaign_id)
    _end(app, campaign_id, "Pip", by_player=False)
    _finish_gm_reply(app, campaign_id)
    assert _state(app, campaign_id).encounter.acting == "Ada"
    _end(app, campaign_id, "Ada", by_player=True)
    with _db(app) as db:
        record(db, campaign_id, ChatPlayer(content="Ada waits."))
        db.commit()

    with campaigns_service._exclusive(campaign_id):
        page = client.get(f"/campaigns/{campaign_id}").text

    assert "Start Pip's turn" not in page
    assert "The GM is finishing the turn…" in page


def test_turn_buttons_refuse_the_wrong_participant(client_factory: Callable[[], TestClient]):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app

    early = _encounter_post(client, campaign_id, "stream", "Ada")
    assert "it is Pip" in early.text

    _begin(app, campaign_id, "Pip")
    _finish_gm_reply(app, campaign_id)
    wrong = _encounter_post(client, campaign_id, "end", "Ada")
    assert wrong.status_code == 400
    assert "Ada is not taking a turn" in wrong.text
    assert _state(app, campaign_id).encounter.acting == "Pip"


def test_campaign_page_shows_the_encounter_board_and_turn_controls(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _place(app, campaign_id, "Ada", 2, 3, grid=None)

    page = client.get(f"/campaigns/{campaign_id}").text
    assert "encounter-board" in page
    assert MAP in page
    assert "Ada moves to column 3, row 4." in page
    assert "Start Pip" in page
    assert "column 3, row 4" in page
    assert "Start your turn" not in page

    _begin(app, campaign_id, "Pip")
    _finish_gm_reply(app, campaign_id)
    _end(app, campaign_id, "Pip", by_player=False)
    _finish_gm_reply(app, campaign_id)
    acting = client.get(f"/campaigns/{campaign_id}").text
    assert "Start Ada's turn" not in acting
    assert "End your turn" in acting
    assert "Start your turn" not in acting


def test_an_idle_player_turn_has_no_explicit_begin_form(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _call(app, campaign_id, "remove_participant", {"ref": handle_of(app, campaign_id, "Pip")})

    assert _encounter(app, campaign_id).encounter.acting is None
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "Start Ada's turn" not in page


def test_campaign_page_has_no_board_or_roster_without_an_encounter(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = campaign_ready_fast(client_factory)
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "encounter-board" not in page
    assert "encounter-roster" not in page


def test_token_labels_are_short_initials_or_a_prefix():
    assert token_label("Mossbell Hollow") == "MH"
    assert token_label("Ashen Ford Inn") == "AFI"
    assert token_label("Ada Lovelace the Third") == "ALT"
    assert token_label("Pip") == "Pip"
    assert token_label("  Bartholomew ") == "Bar"
    # A qualifier is a word, not a bracket to pick up as an initial.
    assert token_label("Kennel wolf (east)") == "KWE"
    assert token_label("Kennel wolf (west)") == "KWW"


def test_token_labels_never_share_a_label_within_a_set():
    labels = token_labels(["Mara Thistledown", "Mossbell Terrace", "Mossbell Hollow"])
    assert labels["Mossbell Hollow"] == "MH"
    assert len(set(labels.values())) == 3

    labels = token_labels(["Mara Tower", "Mara Thistledown"])
    assert len(set(labels.values())) == 2
    # A clash that does not settle quickly takes a number instead of a long prefix, so the
    # label stays inside the round token base.
    assert all(len(label) <= 4 for label in labels.values())

    wolves = token_labels(["Kennel wolf (east)", "Kennel wolf (west)"])
    assert wolves == {"Kennel wolf (east)": "KWE", "Kennel wolf (west)": "KWW"}


def test_encounter_map_can_be_renamed_and_moved_while_in_use(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=20, rows=20)
    app = client.app
    _call(app, campaign_id, "create_location", {"name": "Far Shore", "description": "Across."})
    _place(app, campaign_id, "Ada", 2, 2, grid=None)

    renamed = _call(
        app,
        campaign_id,
        "update_encounter_map",
        {
            "name": handle_of(app, campaign_id, MAP),
            "columns": 12,
            "rows": 12,
            "description": "Smaller now.",
            "new_name": "Green Two",
            "location": handle_of(app, campaign_id, "Far Shore"),
        },
    )
    assert renamed == {
        "updated": "encounter map",
        "name": "Green Two",
        "location": "Far Shore",
        "columns": 12,
        "rows": 12,
    }
    state = _encounter(app, campaign_id)
    # Renaming a map keeps its handle: the GM names the map by the same ref before and after,
    # exactly as it does for a renamed character or place.
    assert set(state.maps) == {"mossbell-green"}
    assert state.maps["green two"].location == "Far Shore"
    assert state.maps["mossbell-green"].name == "Green Two"
    assert state.encounter.map == "Green Two"
    assert state.encounter.location == "Far Shore"
    assert state.encounter.cells["ada"] == (2, 2)

    assert _place(app, campaign_id, "Ada", 11, 11)["placed"] == "Ada"
    assert "error" in _place(app, campaign_id, "Ada", 12, 0)


def test_encounter_map_rename_keeps_its_own_name_and_refuses_clashes(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=20, rows=20)
    app = client.app
    _call(
        app,
        campaign_id,
        "create_encounter_map",
        {
            "name": "Shore Green",
            "location": handle_of(app, campaign_id, TOWN),
            "columns": 5,
            "rows": 5,
            "description": "Pebbles.",
        },
    )
    base = {
        "name": handle_of(app, campaign_id, MAP),
        "columns": 20,
        "rows": 20,
        "description": "Open ground.",
    }

    clash = _call(app, campaign_id, "update_encounter_map", {**base, "new_name": "shore GREEN"})
    assert "already" in clash["error"]
    nowhere = _call(app, campaign_id, "update_encounter_map", {**base, "location": "nowhere"})
    assert "there is no place with ref" in nowhere["error"]
    blank = _call(app, campaign_id, "update_encounter_map", {**base, "new_name": "   "})
    assert "error" in blank

    same = _call(app, campaign_id, "update_encounter_map", {**base, "new_name": MAP.upper()})
    assert same["name"] == MAP.upper()
    # A rename keeps the handle, so the map is still mossbell-green under its new name.
    assert set(_encounter(app, campaign_id).maps) == {"mossbell-green", "shore-green"}


def test_campaign_page_says_when_no_one_is_on_the_encounter_map(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _place(app, campaign_id, "Ada", 1, 1, grid=None)
    _place(app, campaign_id, "Pip", 2, 1, grid=None)
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "Not on the map" not in page
    assert 'data-side="foes"' in page
    assert ">Pip</span>" in page


def test_campaign_page_lists_the_encounter_turn_order_in_the_location_panel(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    app = client.app
    _place(app, campaign_id, "Ada", 2, 3, grid=None)
    _place(app, campaign_id, "Pip", 4, 4, grid=None)

    page = client.get(f"/campaigns/{campaign_id}").text
    roster = page[page.index('class="encounter-roster"') :]
    assert roster.index("Pip") < roster.index("Ada")

    _begin(app, campaign_id, "Pip")
    _finish_gm_reply(app, campaign_id)
    acting = client.get(f"/campaigns/{campaign_id}").text
    assert 'class="acting"' in acting
    assert '<span class="roster-state">acting</span>' in acting


def _npc(name: str) -> Character:
    return Character(
        kind=NPC_KIND,
        name=name,
        location=None,
        description="",
        personality="",
        accent="",
        quirks=[],
    )


def test_removing_a_participant_does_not_open_a_failed_first_round_turn():
    state = CampaignState()
    for name in ("Ada", "Pip", "Bo"):
        state.characters[name.casefold()] = Character(
            kind=PC_KIND if name != "Pip" else NPC_KIND,
            name=name,
            location=None,
            description="",
            personality="",
            accent="",
            quirks=[],
        )
    state.encounter = Encounter(
        map="Green",
        location="Hollow",
        order=["Ada", "Pip", "Bo"],
        sides={"ada": "party", "pip": "foes", "bo": "party"},
        up=1,
        initiative={"ada": True, "bo": False},
    )

    ParticipantLeft(name="Pip").apply(state, 1)

    assert state.encounter is not None
    assert state.encounter.round == 2
    assert state.encounter.order == ["Ada", "Bo"]
    assert state.encounter.order[state.encounter.up] == "Ada"


def test_composer_speaks_for_the_acting_pc_or_hireling_and_otherwise_the_pc():
    pc = Character(
        kind=PC_KIND,
        name="Ada",
        location=None,
        description="",
        personality="",
        accent="",
        quirks=[],
    )
    hireling = replace(pc, name="Bram", hireling=True)
    pip = _npc("Pip")
    characters = {c.name.casefold(): c for c in (pc, hireling, pip)}

    def acting(name: str | None) -> str | None:
        encounter = Encounter(map=MAP, location=TOWN, order=["Ada", "Bram", "Pip"], acting=name)
        return speaker_name(CampaignState(characters=characters, encounter=encounter))

    assert acting(None) == "Ada"
    assert acting("Bram") == "Bram"
    assert acting("Ada") == "Ada"
    assert acting("Pip") == "Ada"
    assert speaker_name(CampaignState(characters=characters)) == "Ada"
    assert speaker_name(CampaignState()) is None


def test_group_by_side_keeps_the_side_order_and_the_next_turn():
    state = CampaignState()
    for name in ("Pip", "Ada", "Bo", "Cy"):
        state.characters[name.casefold()] = _npc(name)
    encounter = Encounter(
        map="Green",
        location="Hollow",
        order=["Pip", "Ada", "Bo", "Cy"],
        sides={"pip": "foes", "ada": "party", "bo": "foes", "cy": "party"},
        up=2,
        round=2,
    )

    group_by_side(encounter)

    assert encounter.order == ["Ada", "Cy", "Pip", "Bo"]
    assert encounter.order[encounter.up] == "Bo"


def test_group_by_side_can_keep_the_side_order_the_initiative_set():
    encounter = Encounter(
        map="Green",
        location="Hollow",
        order=["Wolf", "Ada", "Hound"],
        sides={"wolf": "beasts", "ada": "party", "hound": "wardens"},
    )

    group_by_side(encounter, keep_turn=False, party_first=False)

    assert encounter.order == ["Wolf", "Ada", "Hound"]


def test_group_by_side_finds_the_party_under_its_own_side_name():
    encounter = Encounter(
        map="Yard",
        location="Dyeworks",
        order=["Marn", "Quail", "Gull", "Hesta"],
        sides={
            "marn": "The Factor's Men",
            "quail": "The Vanes",
            "gull": "The Factor's Men",
            "hesta": "The Vanes",
        },
    )

    group_by_side(encounter, keep_turn=False, party={"the vanes"})

    assert encounter.order == ["Quail", "Hesta", "Marn", "Gull"]


def test_renaming_a_participant_carries_their_place_in_the_fight(
    client_factory: Callable[[], TestClient],
):
    """The fight keys its order, cells, sides, and running turn on the participant's name, so a
    rename has to move all four and leave the handle alone."""
    client, campaign_id = _encounter_with(client_factory)
    app = client.app
    pip = handle_of(app, campaign_id, "Pip")
    _place(app, campaign_id, "Ada", 4, 4)
    _place(app, campaign_id, "Pip", 0, 1)
    _begin(app, campaign_id, "Pip")
    before = _encounter(app, campaign_id).encounter
    assert before is not None
    assert before.order == ["Pip", "Ada"]
    assert before.acting == "Pip"

    _ctx(app, campaign_id).world.rename(pip, "Pipkin")
    after = _encounter(app, campaign_id).encounter
    assert after is not None
    assert after.order == ["Pipkin", "Ada"]
    assert after.acting == "Pipkin"
    assert after.cells == {"ada": (4, 4), "pipkin": (0, 1)}
    assert after.sides == {"pipkin": before.sides["pip"], "ada": before.sides["ada"]}
    assert _encounter(app, campaign_id).characters["pipkin"].ref == pip
