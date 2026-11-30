from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from cygnusloom.content.library import EncounterGrid
from cygnusloom.llm.base import ToolRequest
from cygnusloom.services import encounters
from cygnusloom.services.events import (
    CampaignState,
    CellMark,
    MapCellsChanged,
    MapCreated,
    load_state,
    name_key,
)
from cygnusloom.services.tools import ToolRun, run_tool
from cygnusloom.web.campaigns import _cell_tip
from tests.conftest import content_library
from tests.factories import handle_of
from tests.test_campaigns import _campaign_id, _place_pc
from tests.test_world import _ctx, _db, _state

LIBRARY = content_library()
RULES = LIBRARY.rule_sets["cairn2e"]
CAIRN_GRID = RULES.grid
assert CAIRN_GRID is not None
MAP = "Mossbell Green"
TOWN = "Mossbell Hollow"


def _call(
    app: FastAPI,
    campaign_id: int,
    name: str,
    arguments: dict[str, Any],
    grid: EncounterGrid | None = None,
) -> dict[str, Any]:
    """Run a tool with the cairn2e rule set's grid, terrain, objects and templates."""
    ctx = _ctx(app, campaign_id)
    world = replace(
        ctx.world,
        grid=grid,
        terrain=RULES.terrain,
        encounter_objects=RULES.encounter_objects,
        encounter_templates=RULES.encounter_templates,
    )
    ctx = replace(ctx, world=world)
    request = ToolRequest(id="call_1", name=name, arguments=json.dumps(arguments))
    run = asyncio.run(run_tool(RULES.tool_calls, request, None, ctx))
    assert isinstance(run, ToolRun)
    return json.loads(run.output)


def _map(app: FastAPI, campaign_id: int, name: str = MAP) -> Any:
    return _state(app, campaign_id).maps[name_key(name)]


def _started(
    client_factory: Callable[[], TestClient], map_args: dict[str, Any]
) -> tuple[TestClient, int]:
    """A campaign with a map built from `map_args`, an encounter started on it, and Pip and Ada
    joined in that order."""
    client, campaign_id = _campaign_id(client_factory)
    app = client.app
    _place_pc(client, campaign_id, TOWN)
    args = {
        "name": MAP,
        "location": handle_of(app, campaign_id, TOWN),
        "description": "Test ground.",
        **map_args,
    }
    created = _call(app, campaign_id, "create_encounter_map", args)
    assert "error" not in created, created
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


def _move(app: FastAPI, campaign_id: int, column: int, row: int) -> dict[str, Any]:
    return _call(
        app,
        campaign_id,
        "place_participant",
        {"ref": handle_of(app, campaign_id, "Pip"), "column": column, "row": row},
        CAIRN_GRID,
    )


def _begin_pip(app: FastAPI, campaign_id: int) -> None:
    with _db(app) as db:
        encounters.begin_turn(db, campaign_id, "Pip")


def _paint(app: FastAPI, campaign_id: int, cells: list[dict[str, Any]]) -> dict[str, Any]:
    return _call(app, campaign_id, "set_map_cells", {"map": handle_of(app, campaign_id, MAP), "cells": cells})


def _wall(column: int, rows: range) -> list[dict[str, Any]]:
    return [{"column": column, "row": row, "object": "wall"} for row in rows]


def test_template_creates_a_map_with_its_size_background_and_marks(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _campaign_id(client_factory)
    app = client.app
    _place_pc(client, campaign_id, TOWN)
    created = _call(
        app,
        campaign_id,
        "create_encounter_map",
        {"name": MAP, "location": handle_of(app, campaign_id, TOWN), "description": "A hall.", "template": "room"},
    )
    assert created["created"] == "encounter map"
    entry = _map(app, campaign_id)
    assert (entry.columns, entry.rows, entry.background) == (10, 8, "floor")
    assert len(entry.marks) == 80
    assert entry.marks[(0, 0)] == CellMark("floor", "wall")
    assert entry.marks[(4, 0)] == CellMark("floor", "door")
    assert entry.marks[(1, 1)] == CellMark("floor", "")


def test_template_size_can_be_overridden_and_small_sizes_grow_to_fit(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _campaign_id(client_factory)
    app = client.app
    _place_pc(client, campaign_id, TOWN)
    base = {
        "name": MAP,
        "location": handle_of(app, campaign_id, TOWN),
        "description": "A hall.",
        "template": "room",
    }
    wider = _call(app, campaign_id, "create_encounter_map", {**base, "columns": 12})
    assert wider["columns"] == 12
    entry = _map(app, campaign_id)
    assert (entry.columns, entry.rows) == (12, 8)
    assert len(entry.marks) == 80

    # A size too small to hold the template grows to fit instead of failing the call.
    short = _call(app, campaign_id, "create_encounter_map", {**base, "name": "Short", "rows": 5})
    assert (short["columns"], short["rows"]) == (10, 8)
    grown = _state(app, campaign_id).maps[name_key("Short")]
    assert (grown.columns, grown.rows) == (10, 8)
    assert len(grown.marks) == 80


def test_unknown_template_lists_the_known_ids(client_factory: Callable[[], TestClient]):
    client, campaign_id = _campaign_id(client_factory)
    app = client.app
    _place_pc(client, campaign_id, TOWN)
    refused = _call(
        app,
        campaign_id,
        "create_encounter_map",
        {"name": MAP, "location": handle_of(app, campaign_id, TOWN), "description": "A hall.", "template": "castle"},
    )
    assert "there is no encounter template 'castle'" in refused["error"]
    assert "clearing" in refused["error"] and "great_hall" in refused["error"]
    assert MAP not in _state(app, campaign_id).maps


def test_empty_map_still_needs_columns_and_rows(client_factory: Callable[[], TestClient]):
    client, campaign_id = _campaign_id(client_factory)
    app = client.app
    _place_pc(client, campaign_id, TOWN)
    refused = _call(
        app,
        campaign_id,
        "create_encounter_map",
        {"name": MAP, "location": handle_of(app, campaign_id, TOWN), "description": "x"},
    )
    assert "error" in refused
    assert MAP not in _state(app, campaign_id).maps


def test_set_map_cells_validates_ids_bounds_and_shape(client_factory: Callable[[], TestClient]):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app

    bad_terrain = _paint(app, campaign_id, [{"column": 1, "row": 1, "terrain": "plasma"}])
    assert "there is no terrain 'plasma'" in bad_terrain["error"]
    assert "mud" in bad_terrain["error"]
    bad_object = _paint(app, campaign_id, [{"column": 1, "row": 1, "object": "dragon"}])
    assert "there is no encounter object 'dragon'" in bad_object["error"]
    off_map = _paint(app, campaign_id, [{"column": 10, "row": 0, "terrain": "mud"}])
    assert "from 0 to 9" in off_map["error"]
    empty = _paint(app, campaign_id, [{"column": 1, "row": 1}])
    assert "needs a terrain, object, color, pattern, icon, or label" in empty["error"]
    too_many = _paint(app, campaign_id, [{"column": 0, "row": 0, "terrain": "mud"}] * 201)
    assert "at most 200 cells" in too_many["error"]
    unknown = _call(
        app,
        campaign_id,
        "set_map_cells",
        {"map": "nowhere", "cells": [{"column": 0, "row": 0, "terrain": "mud"}]},
    )
    assert "error" in unknown
    assert _map(app, campaign_id).marks == {}


def test_set_map_cells_sets_and_clears_keys(client_factory: Callable[[], TestClient]):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    result = _paint(
        app,
        campaign_id,
        [
            {"column": 1, "row": 1, "terrain": "mud"},
            {"column": 2, "row": 2, "terrain": "grass", "object": "tree"},
        ],
    )
    assert result == {"map": MAP, "changed": 2}
    marks = _map(app, campaign_id).marks
    assert marks[(1, 1)] == CellMark("mud", "")
    assert marks[(2, 2)] == CellMark("grass", "tree")

    _paint(app, campaign_id, [{"column": 2, "row": 2, "object": ""}])
    assert _map(app, campaign_id).marks[(2, 2)] == CellMark("grass", "")
    _paint(app, campaign_id, [{"column": 1, "row": 1, "terrain": ""}])
    assert (1, 1) not in _map(app, campaign_id).marks


def test_fill_map_cells_paints_one_rectangle_from_two_corners(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    filled = _call(
        app,
        campaign_id,
        "fill_map_cells",
        {
            "map": handle_of(app, campaign_id, MAP),
            "from_column": 6,
            "from_row": 4,
            "to_column": 1,
            "to_row": 2,
            "terrain": "mud",
            "pattern": "reeds",
        },
    )
    assert filled == {"map": MAP, "changed": 18}
    marks = _map(app, campaign_id).marks
    for column in range(1, 7):
        for row in range(2, 5):
            assert marks[(column, row)] == CellMark("mud", "", "", "reeds", "", "")
    assert (0, 2) not in marks and (1, 1) not in marks and (7, 4) not in marks

    cleared = _call(
        app,
        campaign_id,
        "fill_map_cells",
        {
            "map": handle_of(app, campaign_id, MAP),
            "from_column": 1,
            "from_row": 2,
            "to_column": 6,
            "to_row": 4,
            "terrain": "",
            "pattern": "",
        },
    )
    assert cleared == {"map": MAP, "changed": 18}
    assert not any(
        (column, row) in _map(app, campaign_id).marks
        for column in range(1, 7)
        for row in range(2, 5)
    )


def test_fill_map_cells_validates_bounds_fields_and_size(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    off_map = _call(
        app,
        campaign_id,
        "fill_map_cells",
        {
            "map": handle_of(app, campaign_id, MAP),
            "from_column": 0,
            "from_row": 0,
            "to_column": 10,
            "to_row": 0,
            "terrain": "mud",
        },
    )
    assert "from 0 to 9" in off_map["error"]
    empty = _call(
        app,
        campaign_id,
        "fill_map_cells",
        {"map": handle_of(app, campaign_id, MAP), "from_column": 0, "from_row": 0, "to_column": 1, "to_row": 1},
    )
    assert "at least one of terrain" in empty["error"]
    assert _map(app, campaign_id).marks == {}

    wide_client, wide_campaign = _campaign_id(client_factory)
    wide_app = wide_client.app
    _place_pc(wide_client, wide_campaign, TOWN)
    assert "error" not in _call(
        wide_app,
        wide_campaign,
        "create_encounter_map",
        {"name": "Wide", "location": handle_of(wide_app, wide_campaign, TOWN), "description": "Open.", "columns": 20, "rows": 20},
    )
    too_many = _call(
        wide_app,
        wide_campaign,
        "fill_map_cells",
        {
            "map": handle_of(wide_app, wide_campaign, "Wide"),
            "from_column": 0,
            "from_row": 0,
            "to_column": 19,
            "to_row": 10,
            "terrain": "mud",
        },
    )
    assert "at most 200 cells" in too_many["error"]


def test_blocked_destination_is_refused_even_for_the_first_placement(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    _paint(app, campaign_id, _wall(5, range(10)))
    refused = _move(app, campaign_id, 5, 5)
    assert "is blocked by wall" in refused["error"]
    assert _move(app, campaign_id, 4, 5)["placed"] == "Pip"


def test_path_around_a_wall_costs_more_than_the_straight_line(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    # Open only at row 9, so (4,5) to (6,5) goes down to row 9 and back: 8 moves, not 2.
    _paint(app, campaign_id, _wall(5, range(9)))
    assert _move(app, campaign_id, 4, 5)["placed"] == "Pip"
    _begin_pip(app, campaign_id)
    moved = _move(app, campaign_id, 6, 5)
    assert moved["placed"] == "Pip"
    assert moved["moves_left"] == 0

    too_far = _move(app, campaign_id, 4, 5)
    assert "the way is too far, it costs 8 and 0 moves are left" in too_far["error"]


def test_no_route_at_all_is_refused(client_factory: Callable[[], TestClient]):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    _paint(app, campaign_id, _wall(5, range(10)))
    assert _move(app, campaign_id, 4, 5)["placed"] == "Pip"
    _begin_pip(app, campaign_id)
    refused = _move(app, campaign_id, 6, 5)
    assert "has no way to column 6, row 5: it is blocked" in refused["error"]


def test_off_turn_placement_still_needs_a_route_around_walls(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    _paint(app, campaign_id, _wall(5, range(10)))
    assert _move(app, campaign_id, 4, 5)["placed"] == "Pip"
    refused = _move(app, campaign_id, 6, 5)
    assert "has no way to column 6, row 5: it is blocked" in refused["error"]
    assert _state(app, campaign_id).encounter.cells[name_key("Pip")] == (4, 5)


def test_off_turn_placement_around_a_partial_wall_costs_nothing(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    _paint(app, campaign_id, _wall(5, range(9)))
    assert _move(app, campaign_id, 4, 5)["placed"] == "Pip"
    moved = _move(app, campaign_id, 6, 5)
    assert moved["placed"] == "Pip"
    assert _state(app, campaign_id).encounter.cells[name_key("Pip")] == (6, 5)


def test_difficult_terrain_costs_two_per_cell_entered(client_factory: Callable[[], TestClient]):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    mud = [
        {"column": column, "row": row, "terrain": "mud"} for column in (5, 6) for row in range(10)
    ]
    _paint(app, campaign_id, mud)
    assert _move(app, campaign_id, 4, 5)["placed"] == "Pip"
    _begin_pip(app, campaign_id)
    moved = _move(app, campaign_id, 6, 5)
    assert moved["placed"] == "Pip"
    assert moved["moves_left"] == 4


def test_movement_without_marks_is_the_plain_distance(client_factory: Callable[[], TestClient]):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    assert _move(app, campaign_id, 0, 0)["placed"] == "Pip"
    _begin_pip(app, campaign_id)
    moved = _move(app, campaign_id, 5, 3)
    assert moved["moves_left"] == 3


def test_moving_a_participant_reports_the_cell_it_left(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    assert "moved_from" not in _move(app, campaign_id, 2, 2)
    _begin_pip(app, campaign_id)
    moved = _move(app, campaign_id, 4, 2)
    assert moved["placed"] == "Pip"
    assert moved["moved_from"] == {"column": 2, "row": 2}


def test_template_marks_survive_a_replay_of_the_event_log(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"template": "room"})
    app = client.app
    _paint(app, campaign_id, [{"column": 1, "row": 1, "terrain": "mud"}])
    with _db(app) as db:
        replayed = load_state(db, campaign_id).maps[name_key(MAP)]
    assert replayed.background == "floor"
    assert replayed.marks[(0, 0)] == CellMark("floor", "wall")
    assert replayed.marks[(1, 1)] == CellMark("mud", "")
    assert len(replayed.marks) == 80


def test_shrinking_a_map_drops_marks_outside_it_and_rename_keeps_them(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _campaign_id(client_factory)
    app = client.app
    _place_pc(client, campaign_id, TOWN)
    _call(
        app,
        campaign_id,
        "create_encounter_map",
        {"name": MAP, "location": handle_of(app, campaign_id, TOWN), "description": "A hall.", "template": "room"},
    )
    updated = _call(
        app,
        campaign_id,
        "update_encounter_map",
        {
            "name": handle_of(app, campaign_id, MAP),
            "columns": 8,
            "rows": 8,
            "description": "A smaller hall.",
            "new_name": "Village Green",
        },
    )
    assert "error" not in updated
    entry = _map(app, campaign_id, "Village Green")
    assert (entry.columns, entry.rows) == (8, 8)
    assert len(entry.marks) == 64
    assert all(column < 8 for column, _ in entry.marks)
    assert entry.marks[(0, 0)] == CellMark("floor", "wall")


def test_gm_view_lists_the_background_and_marked_cells(client_factory: Callable[[], TestClient]):
    client, campaign_id = _started(client_factory, {"template": "room"})
    app = client.app
    _paint(app, campaign_id, [{"column": 1, "row": 1, "terrain": "mud"}])
    view = encounters.encounter_view(
        _state(app, campaign_id), CAIRN_GRID, None, RULES.terrain, RULES.encounter_objects
    )
    assert view is not None
    assert view["background"] == {
        "id": "floor",
        "name": RULES.terrain["floor"].name,
        "color": RULES.terrain["floor"].color,
        "rule": RULES.terrain["floor"].rule,
        "difficult": False,
        "pattern": "",
    }
    cells = {(cell["column"], cell["row"]): cell for cell in view["marked_cells"]}
    assert len(cells) == 80
    assert cells[(0, 0)] == {
        "column": 0,
        "row": 0,
        "terrain": RULES.terrain["floor"].name,
        "terrain_color": RULES.terrain["floor"].color,
        "terrain_rule": RULES.terrain["floor"].rule,
        "terrain_pattern": "",
        "object": RULES.encounter_objects["wall"].name,
        "object_icon": RULES.encounter_objects["wall"].icon,
        "object_color": RULES.encounter_objects["wall"].color,
        "object_solid": True,
        "blocks": True,
        "difficult": False,
        "cell_color": "",
        "pattern": "",
        "cell_icon": "",
        "label": "",
    }
    assert cells[(4, 0)]["blocks"] is False
    assert cells[(1, 1)] == {
        "column": 1,
        "row": 1,
        "terrain": RULES.terrain["mud"].name,
        "terrain_color": RULES.terrain["mud"].color,
        "terrain_rule": RULES.terrain["mud"].rule,
        "terrain_pattern": "",
        "object": "",
        "object_icon": "",
        "object_color": "",
        "object_solid": False,
        "blocks": False,
        "difficult": True,
        "cell_color": "",
        "pattern": "",
        "cell_icon": "",
        "label": "",
    }


def test_campaign_board_draws_marked_terrain_and_objects(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"template": "room"})
    app = client.app
    _paint(
        app,
        campaign_id,
        [{"column": 1, "row": 1, "terrain": "mud"}, {"column": 2, "row": 1, "object": "wall"}],
    )
    page = client.get(f"/campaigns/{campaign_id}").text
    wall = RULES.encounter_objects["wall"]
    mud = RULES.terrain["mud"]
    assert f'class="cell-solid" style="background-color: {wall.color}"' in page
    assert f'style="background-color: {mud.color}"' in page
    assert 'class="encounter-cell blocked"' in page
    assert 'class="encounter-cell difficult"' in page
    assert f'data-terrain="{RULES.terrain["mud"].name}"' in page


def test_board_cells_hover_with_their_terrain_rule_object_and_any_token(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"template": "room"})
    app = client.app
    _paint(
        app,
        campaign_id,
        [{"column": 1, "row": 1, "terrain": "mud"}, {"column": 3, "row": 3, "terrain": "mud"}],
    )
    _call(app, campaign_id, "place_participant", {"ref": handle_of(app, campaign_id, "Ada"), "column": 1, "row": 1}, CAIRN_GRID)
    page = client.get(f"/campaigns/{campaign_id}").text
    mud_rule = RULES.terrain["mud"].rule
    assert f'data-tip="Ada on Mud. {mud_rule}"' in page
    floor = RULES.terrain["floor"]
    assert f'data-tip="{floor.name}. {floor.rule}"' in page
    assert f'data-tip="Mud. {mud_rule}"' in page
    _paint(app, campaign_id, [{"column": 2, "row": 2, "object": "wall"}])
    wall = RULES.encounter_objects["wall"]
    assert (
        f'data-tip="{wall.name} on {floor.name}. Blocks movement'
        in client.get(f"/campaigns/{campaign_id}").text
    )


def test_cell_tip_names_the_token_object_and_ground_or_neither():
    blocked = "Blocks movement: no one can enter this cell."
    assert _cell_tip(None, "", "") == ""
    assert _cell_tip(None, "Mud", "Difficult.") == "Mud. Difficult."
    assert _cell_tip({"name": "Ada"}, "Mud", "Difficult.") == "Ada on Mud. Difficult."
    assert _cell_tip({"name": "Ada"}, "", "") == "Ada"
    assert _cell_tip(None, "", "", "Table") == "Table."
    assert _cell_tip({"name": "Ada"}, "Grass", "Normal.", "Campfire") == (
        "Ada on Campfire on Grass. Normal."
    )
    assert _cell_tip(None, "Stone floor", "Normal.", "Wall", True) == (
        f"Wall on Stone floor. {blocked}"
    )
    assert _cell_tip(None, "", "", "Wall", True) == f"Wall. {blocked}"


def test_a_wall_cannot_be_set_on_a_cell_a_participant_occupies(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    assert _move(app, campaign_id, 4, 5)["placed"] == "Pip"
    refused = _paint(app, campaign_id, [{"column": 4, "row": 5, "object": "wall"}])
    assert refused["error"] == (
        "column 4, row 5 is occupied by Pip, so it cannot be walled off; set force true to override"
    )
    assert _map(app, campaign_id).marks.get((4, 5)) is None
    forced = _call(
        app,
        campaign_id,
        "set_map_cells",
        {"map": handle_of(app, campaign_id, MAP), "cells": [{"column": 4, "row": 5, "object": "wall"}], "force": True},
    )
    assert forced["changed"] == 1
    assert _paint(app, campaign_id, [{"column": 4, "row": 6, "object": "wall"}])["changed"] == 1


def test_set_map_cells_paints_a_cell_colour_pattern_icon_and_label(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    result = _paint(
        app,
        campaign_id,
        [
            {
                "column": 1,
                "row": 1,
                "terrain": "marble",
                "color": "#123456",
                "pattern": "tiles",
                "icon": "window",
                "label": "Dais",
            }
        ],
    )
    assert result["changed"] == 1
    assert _map(app, campaign_id).marks[(1, 1)] == CellMark(
        "marble", "", "#123456", "tiles", "window", "Dais"
    )
    view = encounters.encounter_view(
        _state(app, campaign_id), CAIRN_GRID, None, RULES.terrain, RULES.encounter_objects
    )
    assert view is not None
    cell = next(cell for cell in view["marked_cells"] if (cell["column"], cell["row"]) == (1, 1))
    assert cell["cell_color"] == "#123456"
    assert cell["pattern"] == "tiles"
    assert cell["cell_icon"] == "window"
    assert cell["label"] == "Dais"
    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'class="cell-pattern pattern-tiles"' in page
    assert 'style="background-color: #123456"' in page
    assert 'data-label="Dais"' in page
    assert "Dais: Marble floor." in page


def test_set_map_cells_clears_every_field_and_pops_the_mark(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    _paint(
        app,
        campaign_id,
        [
            {
                "column": 1,
                "row": 1,
                "terrain": "wood",
                "color": "#654321",
                "pattern": "wood",
                "icon": "candle",
                "label": "Nook",
            }
        ],
    )
    _paint(
        app,
        campaign_id,
        [
            {
                "column": 1,
                "row": 1,
                "terrain": "",
                "color": "",
                "pattern": "",
                "icon": "",
                "label": "",
            }
        ],
    )
    assert (1, 1) not in _map(app, campaign_id).marks


def test_set_map_cells_validates_custom_fields(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _started(client_factory, {"columns": 10, "rows": 10})
    app = client.app
    assert (
        "hex colour" in _paint(app, campaign_id, [{"column": 1, "row": 1, "color": "red"}])["error"]
    )
    assert (
        "no pattern"
        in _paint(app, campaign_id, [{"column": 1, "row": 1, "pattern": "nope"}])["error"]
    )
    assert (
        "names no icon"
        in _paint(app, campaign_id, [{"column": 1, "row": 1, "icon": "nope"}])["error"]
    )
    assert (
        "at most 60"
        in _paint(app, campaign_id, [{"column": 1, "row": 1, "label": "x" * 61}])["error"]
    )
    too_short = _paint(app, campaign_id, [{"column": 1, "row": 1, "label": "   "}])
    assert too_short["changed"] == 1


def test_cell_tip_includes_the_label():
    assert _cell_tip(None, "Marble floor", "Normal.", "", False, "Dais") == (
        "Dais: Marble floor. Normal."
    )
    assert _cell_tip({"name": "Ada"}, "Marble floor", "Normal.", "", False, "Dais") == (
        "Dais: Ada on Marble floor. Normal."
    )
    assert _cell_tip(None, "", "", "", False, "Dais") == "Dais"


def test_two_folds_of_the_same_map_events_do_not_share_cell_changes():
    """A decoded map event is shared between folds, but each fold's map stays its own."""
    created = MapCreated(
        name=MAP,
        location=TOWN,
        columns=4,
        rows=4,
        description="Test ground.",
        marks=[{"column": 0, "row": 0, "terrain": "grass"}],
    )
    changed = MapCellsChanged(
        name=MAP,
        marks=[{"column": 1, "row": 1, "terrain": "mud"}],
    )
    first = CampaignState()
    created.apply(first, 1)
    changed.apply(first, 2)
    second = CampaignState()
    created.apply(second, 1)

    assert (1, 1) in first.maps[name_key(MAP)].marks
    assert (1, 1) not in second.maps[name_key(MAP)].marks
