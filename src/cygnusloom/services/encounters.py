"""Encounters: a tactical scene on an encounter map. Participants take turns in the order they
joined, and the rule set's grid says how far a participant may move in one turn.

Like the rest of the world service, each function loads the campaign's state, validates the
change, records its events, and commits."""

from __future__ import annotations

import heapq
import random
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sqlmodel import Session

from cygnusloom.content.character import CharacterSpec
from cygnusloom.content.definitions import ContentError
from cygnusloom.content.icons import check_icon
from cygnusloom.content.library import (
    MAP_AMBIENTS,
    MAP_PALETTES,
    MAP_STYLES,
    TERRAIN_PATTERNS,
    CombatRules,
    ConditionRules,
    EncounterGrid,
    EncounterObject,
    EncounterTemplate,
    EncounterTerrain,
    InitiativeRules,
)
from cygnusloom.services import death, resolution
from cygnusloom.services import experience as experience_service
from cygnusloom.services.campaign_switches import gm_plays_hirelings as campaign_gm_plays_hirelings
from cygnusloom.services.common import InvalidInput, bounded_text
from cygnusloom.services.conditions import speed_penalty, speed_zero
from cygnusloom.services.events import (
    FOES_SIDE,
    NPC_KIND,
    PARTY_SIDE,
    PC_KIND,
    CampaignState,
    CellMark,
    Character,
    ConditionEnded,
    Encounter,
    EncounterEnded,
    EncounterMap,
    EncounterOrderAdjusted,
    EncounterStarted,
    EncounterTurnBegun,
    EncounterTurnEnded,
    EncounterTurnSkipped,
    InitiativeSettled,
    MapCellsChanged,
    MapCreated,
    MapDeleted,
    MapExtended,
    MapStyleChanged,
    MapTokenPlaced,
    MapTokenRemoved,
    MapUpdated,
    ParticipantJoined,
    ParticipantLeft,
    ParticipantPlaced,
    Place,
    defeat_status,
    hit_points,
    load_state,
    name_key,
    record,
    token_labels,
)
from cygnusloom.services.state import TOKEN_ICON_NEUTRAL, out_for_turn, token_icon

# Given the entries (name, passed the initiative save, or None for an NPC), the order of round one.
InitiativeOrder = Callable[[Sequence[tuple[str, bool | None]]], list[str]]

MAX_MAP_NAME = 120
MAX_MAP_TEXT = 2000
# The largest number of cells along either side of a map.
MAX_MAP_SIDE = 60
# The most cells one set_map_cells call may change, and how many ids an error message lists.
MAX_CELLS_PER_CALL = 200
MAX_LISTED_IDS = 20
# A cell label is a short caption for the tooltip.
MAX_CELL_LABEL = 60
# Side colours: the party and the foes keep a fixed colour, and any other side takes the next
# colour of this palette in the order it joined, so every side reads apart at a glance.
PARTY_SIDE_COLOR = "#3f7fbf"
FOES_SIDE_COLOR = "#c04646"
OTHER_SIDE_COLORS = ("#b07b2c", "#8558c7", "#3d8a63", "#2f8494", "#b0527f", "#7d8a35")

_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def _hex_color(value: object, label: str) -> str:
    """A hex colour, or "" when none is given."""
    if value == "":
        return ""
    if not isinstance(value, str) or not _HEX_COLOR.fullmatch(value):
        raise InvalidInput(f"{label} must be a hex colour like #3a3f47, not {value!r}")
    return value


def _style_id(value: object, allowed: Sequence[str], label: str) -> str:
    """A palette or ambient id, or "" when none is given."""
    if value == "":
        return ""
    if not isinstance(value, str) or value not in allowed:
        raise InvalidInput(f"{label} must be one of {', '.join(allowed)}, not {value!r}")
    return value


def _cell_label(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidInput("label must be text")
    text = value.strip()
    if len(text) > MAX_CELL_LABEL:
        raise InvalidInput(f"label must be at most {MAX_CELL_LABEL} characters")
    return text


def _size(columns: object, rows: object) -> tuple[int, int]:
    for label, value in (("columns", columns), ("rows", rows)):
        if not _is_int(value) or not 1 <= value <= MAX_MAP_SIDE:
            raise InvalidInput(f"{label} must be a whole number from 1 to {MAX_MAP_SIDE}")
    assert isinstance(columns, int) and isinstance(rows, int)
    return columns, rows


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _map_named(state: CampaignState, name: str) -> EncounterMap:
    entry = state.maps.get(name_key(name))
    if entry is None and not name_key(name).endswith(" local map"):
        # Local maps are commonly authored with a suffix, while the GM often names the place.
        entry = state.maps.get(name_key(f"{name} local map"))
    if entry is None:
        refs = sorted(encounter_map.ref for encounter_map in state.maps.values())
        shown = ", ".join(refs) if refs else "no map has been created yet"
        raise InvalidInput(f"there is no map with ref {name!r}; the map refs are {shown}")
    return entry


def _map_space(
    entry: EncounterMap,
    cells: Mapping[str, tuple[int, int]],
    objects: Mapping[str, EncounterObject],
) -> dict[str, Any]:
    """How big a map is and how much of it is still free, so a placement result tells the GM
    where the next token can go."""
    occupied = set(cells.values())
    free = 0
    for column in range(entry.columns):
        for row in range(entry.rows):
            if (column, row) in occupied:
                continue
            if _blocks(entry, (column, row), objects):
                continue
            free += 1
    return {
        "columns": entry.columns,
        "rows": entry.rows,
        "free_cells": free,
        "occupied": len(occupied),
    }


def _encounter(state: CampaignState) -> Encounter:
    if state.encounter is None:
        raise InvalidInput("there is no encounter in progress")
    return state.encounter


def _participant(state: CampaignState, name: str) -> Character:
    """A character who is taking part in the encounter in progress."""
    encounter = _encounter(state)
    character = _character(state, name)
    if character.name not in encounter.order:
        raise InvalidInput(f"{character.name} is not in the encounter")
    return character


def _character(state: CampaignState, name: str) -> Character:
    character = state.characters.get(name_key(name))
    if character is None:
        raise InvalidInput(f"there is no character named {name!r}")
    return character


def _moves_left(
    encounter: Encounter,
    grid: EncounterGrid | None,
    *,
    charging: bool = False,
    penalty: int = 0,
) -> int | None:
    if grid is None or (encounter.acting is None and not charging):
        return None
    return max(0, grid.move_cells - penalty - encounter.moved)


def _attacks_left(
    encounter: Encounter, combat: CombatRules | None, acting: Character | None = None
) -> int | None:
    """How many attack actions the acting participant has left this turn. None between turns
    or when the rule set has no combat."""
    if combat is None or encounter.acting is None:
        return None
    limit = combat.attacks_per_turn_for(acting) if acting is not None else combat.attacks_per_turn
    limit += encounter.extra_actions
    return max(0, limit - encounter.attacked)


def _resource_left(
    encounter: Encounter,
    combat: CombatRules | None,
    resource: str,
    acting: Character | None = None,
) -> int | None:
    """How many of one turn resource the acting participant has left, or None when the rule
    set does not track it or no turn is running. A reaction belongs to the creature that spends
    it, so it is read from `acting` rather than shared with the encounter, and it can be read
    for any participant even while nobody is taking a turn."""
    if combat is None:
        return None
    if resource == "reaction":
        if not combat.reactions_per_round:
            return None
        name = acting.name if acting is not None else encounter.acting
        if name is None:
            return None
        used = encounter.reactions_used.get(name_key(name), 0)
        return max(0, combat.reactions_per_round - used)
    if encounter.acting is None:
        return None
    if resource == "action":
        return (
            max(0, combat.actions_per_turn + encounter.extra_actions - encounter.actions_used)
            if combat.actions_per_turn
            else None
        )
    if resource == "bonus_action":
        return (
            max(0, combat.bonus_actions_per_turn - encounter.bonus_actions_used)
            if combat.bonus_actions_per_turn
            else None
        )
    return None


def _id_list(known: Mapping[str, object]) -> str:
    ids = sorted(known)
    shown = ", ".join(ids[:MAX_LISTED_IDS])
    return shown + (" and more" if len(ids) > MAX_LISTED_IDS else "")


def _id_value(value: object, known: Mapping[str, object], label: str) -> str:
    """A terrain or object id from the rule set. An empty string means none."""
    if not isinstance(value, str):
        raise InvalidInput(f"{label} must be an id given as text")
    if value and value not in known:
        raise InvalidInput(f"there is no {label} {value!r}; the valid ids are {_id_list(known)}")
    return value


def _mark_dicts(marks: Mapping[tuple[int, int], CellMark]) -> list[dict[str, Any]]:
    return [
        {
            "column": column,
            "row": row,
            "terrain": mark.terrain,
            "object": mark.object,
            "color": mark.color,
            "pattern": mark.pattern,
            "icon": mark.icon,
            "label": mark.label,
        }
        for (column, row), mark in sorted(marks.items())
    ]


def _template_named(templates: Mapping[str, EncounterTemplate], template: str) -> EncounterTemplate:
    layout = templates.get(template)
    if layout is None:
        raise InvalidInput(
            f"there is no encounter template {template!r}; the valid ids are {_id_list(templates)}"
        )
    return layout


def _template_marks(
    layout: EncounterTemplate, columns: int, rows: int
) -> dict[tuple[int, int], CellMark]:
    marks: dict[tuple[int, int], CellMark] = {}
    for cell in layout.cells:
        if not (cell.terrain or cell.object):
            continue
        if not (0 <= cell.column < columns and 0 <= cell.row < rows):
            raise InvalidInput(
                f"the {layout.name} template has a cell at column {cell.column}, row {cell.row}, "
                f"which is outside the {columns} by {rows} map"
            )
        marks[(cell.column, cell.row)] = CellMark(cell.terrain, cell.object)
    return marks


def _cell_terrain(entry: EncounterMap, cell: tuple[int, int]) -> str:
    mark = entry.marks.get(cell)
    return mark.terrain if mark and mark.terrain else entry.background


def _blocks(
    entry: EncounterMap, cell: tuple[int, int], objects: Mapping[str, EncounterObject]
) -> str:
    """The object id that blocks a cell, or '' when the cell can be entered."""
    mark = entry.marks.get(cell)
    if mark is None or not mark.object:
        return ""
    found = objects.get(mark.object)
    return mark.object if found is not None and found.blocks else ""


def _step_cost(
    entry: EncounterMap, cell: tuple[int, int], terrain: Mapping[str, EncounterTerrain]
) -> int:
    found = terrain.get(_cell_terrain(entry, cell))
    return found.move_cost if found is not None else 1


def _path_cost(
    entry: EncounterMap,
    start: tuple[int, int],
    goal: tuple[int, int],
    terrain: Mapping[str, EncounterTerrain],
    objects: Mapping[str, EncounterObject],
) -> int | None:
    """The fewest movement points to walk from start to goal in 8 directions, or None when no
    route exists. Blocking cells cannot be entered; each cell entered costs its terrain's move_cost."""
    best = {start: 0}
    queue: list[tuple[int, tuple[int, int]]] = [(0, start)]
    while queue:
        spent, cell = heapq.heappop(queue)
        if cell == goal:
            return spent
        if spent > best.get(cell, spent):
            continue
        for d_column in (-1, 0, 1):
            for d_row in (-1, 0, 1):
                nxt = (cell[0] + d_column, cell[1] + d_row)
                if nxt == cell or not (0 <= nxt[0] < entry.columns and 0 <= nxt[1] < entry.rows):
                    continue
                if _blocks(entry, nxt, objects):
                    continue
                total = spent + _step_cost(entry, nxt, terrain)
                if total < best.get(nxt, float("inf")):
                    best[nxt] = total
                    heapq.heappush(queue, (total, nxt))
    return None


def create_map(
    db: Session,
    campaign_id: int,
    name: str,
    location: str,
    columns: int | None = None,
    rows: int | None = None,
    description: str = "",
    template: str = "",
    templates: Mapping[str, EncounterTemplate] | None = None,
    palette: str = "",
    ambient: str = "",
    background_color: str = "",
    grid_color: str = "",
    style: str = "",
    *,
    state: CampaignState | None = None,
) -> dict[str, Any]:
    """Create a map at a location. A map is not necessarily an encounter: outside one it is a
    local map that shows the player character, NPCs, and props where they stand. With a
    `template`, its size, background, and look come from the template and its cells become
    marks; `columns` and `rows`, if given, override the template size, though a size too small
    to hold the template's cells is raised to fit them, and a palette, ambient, or colour the
    caller gives overrides the template's. Without a template, columns and rows are required
    and the map starts empty. A location may have several maps; the newest is its local map,
    and an encounter can start on any of them.

    A caller that is already holding the campaign state, and keeping it current, can pass it
    as `state`; otherwise the state is loaded from the log."""
    if state is None:
        state = load_state(db, campaign_id)
    name = bounded_text(name, "name", MAX_MAP_NAME)
    existing = state.maps.get(name_key(name))
    if existing is not None:
        raise InvalidInput(
            f"there is already a map named {existing.name!r} at {existing.location!r}; "
            "use update_local_map to change it, or choose another name"
        )
    place = state.named(bounded_text(location, "location", MAX_MAP_NAME))
    if not isinstance(place, Place):
        raise InvalidInput(f"there is no location named {location!r}")
    chosen_palette = _style_id(palette, MAP_PALETTES, "palette")
    chosen_ambient = _style_id(ambient, MAP_AMBIENTS, "ambient")
    chosen_style = _style_id(style, MAP_STYLES, "style")
    chosen_background = _hex_color(background_color, "background_color")
    chosen_grid = _hex_color(grid_color, "grid_color")
    background = ""
    marks: dict[tuple[int, int], CellMark] = {}
    if template:
        layout = _template_named(templates or {}, template)
        background = layout.background
        chosen_palette = chosen_palette or layout.palette
        chosen_ambient = chosen_ambient or layout.ambient
        chosen_background = chosen_background or layout.background_color
        chosen_grid = chosen_grid or layout.grid_color
        columns = layout.columns if columns is None else columns
        rows = layout.rows if rows is None else rows
        columns, rows = _size(columns, rows)
        # A caller that gives a size smaller than the template would otherwise get a failed
        # call for a cell just outside the map, then have to retry with the template's size.
        # Grow to fit instead: the template's layout is the part that cannot be cropped.
        needed_columns = max((cell.column for cell in layout.cells), default=-1) + 1
        needed_rows = max((cell.row for cell in layout.cells), default=-1) + 1
        columns, rows = _size(
            max(columns, layout.columns, needed_columns),
            max(rows, layout.rows, needed_rows),
        )
        marks = _template_marks(layout, columns, rows)
    elif columns is None or rows is None:
        raise InvalidInput("columns and rows are required unless a template is given")
    else:
        columns, rows = _size(columns, rows)
    description = bounded_text(description, "description", MAX_MAP_TEXT)
    event = MapCreated(
        name=name,
        ref=state.refs.claim("map", name),
        location=place.name,
        columns=columns,
        rows=rows,
        description=description,
        background=background,
        palette=chosen_palette,
        ambient=chosen_ambient,
        background_color=chosen_background,
        grid_color=chosen_grid,
        style=chosen_style,
        marks=_mark_dicts(marks),
    )
    event.apply(state, record(db, campaign_id, event))
    db.commit()
    result: dict[str, Any] = {
        "created": "encounter map",
        # The GM addresses this map by its handle from here on, so the create answers with it.
        "ref": str(getattr(load_state(db, campaign_id).maps.get(name), "ref", "")),
        "name": name,
        "location": place.name,
        "columns": columns,
        "rows": rows,
        "palette": chosen_palette,
        "ambient": chosen_ambient,
        "background_color": chosen_background,
        "grid_color": chosen_grid,
        "style": chosen_style,
    }
    if template:
        result["template"] = template
    return result


def _added(value: object, label: str) -> int:
    """How many cells an extension adds; missing or 0 means none."""
    if value is None:
        return 0
    if not _is_int(value) or value < 0:
        raise InvalidInput(f"{label} must be a whole number of cells, at least 0")
    return value


def update_map(
    db: Session,
    campaign_id: int,
    name: str,
    columns: int | None = None,
    rows: int | None = None,
    description: str | None = None,
    new_name: str | None = None,
    location: str | None = None,
    *,
    palette: str | None = None,
    ambient: str | None = None,
    background: str | None = None,
    background_color: str | None = None,
    grid_color: str | None = None,
    style: str | None = None,
    extend_left: int = 0,
    extend_right: int = 0,
    extend_up: int = 0,
    extend_down: int = 0,
    terrain: Mapping[str, EncounterTerrain] | None = None,
) -> dict[str, Any]:
    """Change a map's size, name, location, description, or look, and extend it on any side.

    An extension shifts every mark, token, and encounter cell by the cells added to the left or
    top, so nothing is lost. A shrink crops what falls outside and reports how many marks and
    tokens were dropped. Style changes record their own event so replay keeps the look."""
    state = load_state(db, campaign_id)
    entry = _map_named(state, name)
    base_columns = entry.columns if columns is None else columns
    base_rows = entry.rows if rows is None else rows
    base_columns, base_rows = _size(base_columns, base_rows)
    left = _added(extend_left, "extend_left")
    right = _added(extend_right, "extend_right")
    up = _added(extend_up, "extend_up")
    down = _added(extend_down, "extend_down")
    new_columns, new_rows = _size(base_columns + left + right, base_rows + up + down)
    text = (
        entry.description
        if description is None
        else bounded_text(description, "description", MAX_MAP_TEXT)
    )
    renamed = ""
    if new_name is not None:
        renamed = bounded_text(new_name, "name", MAX_MAP_NAME)
        if name_key(renamed) != name_key(entry.name) and name_key(renamed) in state.maps:
            raise InvalidInput(f"there is already an encounter map named {renamed!r}")
    moved = ""
    if location is not None:
        place = state.named(bounded_text(location, "location", MAX_MAP_NAME))
        if not isinstance(place, Place):
            raise InvalidInput(f"there is no location named {location!r}")
        moved = place.name
    new_background = (
        entry.background if background is None else _id_value(background, terrain or {}, "terrain")
    )
    new_palette = entry.palette if palette is None else _style_id(palette, MAP_PALETTES, "palette")
    new_ambient = entry.ambient if ambient is None else _style_id(ambient, MAP_AMBIENTS, "ambient")
    new_style = entry.style if style is None else _style_id(style, MAP_STYLES, "style")
    new_background_color = (
        entry.background_color
        if background_color is None
        else _hex_color(background_color, "background_color")
    )
    new_grid_color = (
        entry.grid_color if grid_color is None else _hex_color(grid_color, "grid_color")
    )
    in_use = state.encounter is not None and name_key(state.encounter.map) == name_key(entry.name)
    if in_use:
        for who, (column, row) in state.encounter.cells.items():
            new_column, new_row = column + left, row + up
            if new_column >= new_columns or new_row >= new_rows:
                raise InvalidInput(
                    f"{state.characters[who].name} stands at column {column}, row {row}, "
                    f"outside the new size of {new_columns} by {new_rows}"
                )
    dropped_marks = sum(
        1
        for (column, row) in entry.marks
        if not (0 <= column + left < new_columns and 0 <= row + up < new_rows)
    )
    dropped_tokens = sum(
        1
        for (column, row) in entry.tokens.values()
        if not (0 <= column + left < new_columns and 0 <= row + up < new_rows)
    )
    extended = bool(left or right or up or down)
    if extended:
        record(
            db,
            campaign_id,
            MapExtended(
                name=entry.name,
                columns=new_columns,
                rows=new_rows,
                offset_column=left,
                offset_row=up,
            ),
        )
    styled = (
        new_background,
        new_palette,
        new_ambient,
        new_background_color,
        new_grid_color,
        new_style,
    ) != (
        entry.background,
        entry.palette,
        entry.ambient,
        entry.background_color,
        entry.grid_color,
        entry.style,
    )
    if styled:
        record(
            db,
            campaign_id,
            MapStyleChanged(
                name=entry.name,
                background=new_background,
                background_color=new_background_color,
                grid_color=new_grid_color,
                palette=new_palette,
                ambient=new_ambient,
                style=new_style,
            ),
        )
    resized = (new_columns, new_rows) != (entry.columns, entry.rows)
    if resized and not extended or renamed or moved or description is not None:
        record(
            db,
            campaign_id,
            MapUpdated(
                name=entry.name,
                columns=new_columns,
                rows=new_rows,
                description=text,
                new_name=renamed,
                location=moved,
            ),
        )
    db.commit()
    result: dict[str, Any] = {
        "updated": "encounter map",
        "name": renamed or entry.name,
        "location": moved or entry.location,
        "columns": new_columns,
        "rows": new_rows,
    }
    if dropped_marks:
        result["dropped_marks"] = dropped_marks
    if dropped_tokens:
        result["dropped_tokens"] = dropped_tokens
    return result


def set_map_cells(
    db: Session,
    campaign_id: int,
    name: str,
    cells: Sequence[Mapping[str, Any]],
    terrain: Mapping[str, EncounterTerrain] | None = None,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Set a cell's terrain, object, colour, pattern, icon, or label. A key left out of a cell
    keeps its value; an empty string clears it. A cell with every field empty is removed.
    `force` lets a blocking object close over a cell someone occupies when the story insists."""
    state = load_state(db, campaign_id)
    entry = _map_named(state, name)
    if not isinstance(cells, Sequence) or isinstance(cells, str) or not cells:
        raise InvalidInput("cells must be a non-empty list of cells")
    if len(cells) > MAX_CELLS_PER_CALL:
        raise InvalidInput(f"set at most {MAX_CELLS_PER_CALL} cells in one call")
    terrain = terrain or {}
    encounter_objects = encounter_objects or {}
    marks = dict(entry.marks)
    touched: set[tuple[int, int]] = set()
    fields = ("terrain", "object", "color", "pattern", "icon", "label")
    for item in cells:
        if not isinstance(item, Mapping):
            raise InvalidInput(
                "each cell must be an object with column, row and a terrain, object, color, "
                "pattern, icon, or label"
            )
        column, row = item.get("column"), item.get("row")
        for label, value, size in (("column", column, entry.columns), ("row", row, entry.rows)):
            if not _is_int(value) or not 0 <= value < size:
                raise InvalidInput(
                    f"{label} must be a whole number from 0 to {size - 1} on {entry.name}"
                )
        if not any(field in item for field in fields):
            raise InvalidInput(
                f"the cell at column {column}, row {row} needs a terrain, object, color, "
                "pattern, icon, or label"
            )
        cell = (column, row)
        current = marks.get(cell, CellMark())
        new_terrain = current.terrain
        new_object = current.object
        new_color = current.color
        new_pattern = current.pattern
        new_icon = current.icon
        new_label = current.label
        if "terrain" in item:
            new_terrain = _id_value(item["terrain"], terrain, "terrain")
        if "object" in item:
            new_object = _id_value(item["object"], encounter_objects, "encounter object")
        if "color" in item:
            new_color = _hex_color(item["color"], "cell color")
        if "pattern" in item:
            pattern = item["pattern"]
            if not isinstance(pattern, str):
                raise InvalidInput("cell pattern must be an id given as text")
            if pattern and pattern not in TERRAIN_PATTERNS:
                raise InvalidInput(
                    f"there is no pattern {pattern!r}; the valid ids are "
                    f"{_id_list({name: name for name in TERRAIN_PATTERNS})}"
                )
            new_pattern = pattern
        if "icon" in item:
            icon = item["icon"]
            if not isinstance(icon, str):
                raise InvalidInput("cell icon must be an id given as text")
            if icon:
                try:
                    check_icon(icon, f"the cell at column {column}, row {row}")
                except ContentError as exc:
                    raise InvalidInput(str(exc)) from exc
            new_icon = icon
        if "label" in item:
            new_label = _cell_label(item["label"])
        found = encounter_objects.get(new_object) if new_object else None
        on_this_map = state.encounter is not None and (
            name_key(state.encounter.map) == name_key(entry.name)
        )
        if found is not None and found.blocks and not force:
            for key, where in entry.tokens.items():
                if where == cell:
                    holder = state.characters.get(key)
                    label = holder.name if holder is not None else _token_name(key)
                    raise InvalidInput(
                        f"column {column}, row {row} is occupied by {label}, "
                        "so it cannot be walled off; set force true to override"
                    )
            if on_this_map:
                for key, where in state.encounter.cells.items():
                    if where == cell:
                        raise InvalidInput(
                            f"column {column}, row {row} is occupied by "
                            f"{state.characters[key].name}, so it cannot be walled off; "
                            "set force true to override"
                        )
        marks[cell] = CellMark(new_terrain, new_object, new_color, new_pattern, new_icon, new_label)
        touched.add(cell)
    record(
        db,
        campaign_id,
        MapCellsChanged(
            name=entry.name,
            marks=_mark_dicts({cell: marks[cell] for cell in touched}),
        ),
    )
    db.commit()
    return {"map": entry.name, "changed": len(touched)}


def fill_map_cells(
    db: Session,
    campaign_id: int,
    name: str,
    from_column: int,
    from_row: int,
    to_column: int,
    to_row: int,
    terrain: Mapping[str, EncounterTerrain] | None = None,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
    force: bool = False,
    *,
    terrain_id: str | None = None,
    object_id: str | None = None,
    color: str | None = None,
    pattern: str | None = None,
    icon: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Fill a rectangle of cells with one terrain, object, colour, pattern, icon, or label.

    The corners may be given in either order, and both are included. This is the compact form
    of set_map_cells for a whole floor, reed bed, or other broad area: the GM sends one small
    call instead of one cell object per square."""
    state = load_state(db, campaign_id)
    entry = _map_named(state, name)
    for corner, value, size in (
        ("from_column", from_column, entry.columns),
        ("to_column", to_column, entry.columns),
        ("from_row", from_row, entry.rows),
        ("to_row", to_row, entry.rows),
    ):
        if not _is_int(value) or not 0 <= value < size:
            raise InvalidInput(
                f"{corner} must be a whole number from 0 to {size - 1} on {entry.name}"
            )
    left, right = sorted((from_column, to_column))
    top, bottom = sorted((from_row, to_row))
    count = (right - left + 1) * (bottom - top + 1)
    if count > MAX_CELLS_PER_CALL:
        raise InvalidInput(f"fill at most {MAX_CELLS_PER_CALL} cells in one call, not {count}")
    fields = {
        key: value
        for key, value in (
            ("terrain", terrain_id),
            ("object", object_id),
            ("color", color),
            ("pattern", pattern),
            ("icon", icon),
            ("label", label),
        )
        if value is not None
    }
    if not fields:
        raise InvalidInput(
            "give at least one of terrain, object, color, pattern, icon, or label to fill"
        )
    cells = [
        {"column": column, "row": row, **fields}
        for row in range(top, bottom + 1)
        for column in range(left, right + 1)
    ]
    return set_map_cells(
        db,
        campaign_id,
        entry.name,
        cells,
        terrain,
        encounter_objects,
        force=force,
    )


def delete_map(db: Session, campaign_id: int, name: str) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    entry = _map_named(state, name)
    if state.encounter is not None and name_key(state.encounter.map) == name_key(entry.name):
        raise InvalidInput(f"{entry.name} is in use by the encounter; end the encounter first")
    record(db, campaign_id, MapDeleted(name=entry.name))
    db.commit()
    return {"deleted": "encounter map", "name": entry.name}


def _token_name(key: str) -> str:
    """A readable name for a token that is not a character, from its name key."""
    return " ".join(word.capitalize() for word in key.replace("_", " ").split())


def _in_encounter_on(state: CampaignState, entry: EncounterMap) -> bool:
    """Whether the encounter in progress is using this map, so its cells are the only positions."""
    return state.encounter is not None and name_key(state.encounter.map) == name_key(entry.name)


def _arrival_cell(
    entry: EncounterMap,
    objects: Mapping[str, EncounterObject],
    occupied: set[tuple[int, int]],
) -> tuple[int, int] | None:
    """A free, enterable cell near the middle of the map, so an arrival starts in the room."""
    candidates = [
        (column, row)
        for row in range(entry.rows)
        for column in range(entry.columns)
        if (column, row) not in occupied and not _blocks(entry, (column, row), objects)
    ]
    if not candidates:
        return None
    center_column = (entry.columns - 1) / 2
    center_row = (entry.rows - 1) / 2
    return min(
        candidates,
        key=lambda cell: (
            (cell[0] - center_column) ** 2 + (cell[1] - center_row) ** 2,
            cell[1],
            cell[0],
        ),
    )


def place_arrivals(
    db: Session,
    campaign_id: int,
    names: Sequence[str],
    encounter_objects: Mapping[str, EncounterObject],
) -> list[dict[str, Any]]:
    """Give characters who just moved somewhere a cell on their new place's local map.

    The move tools already know where a character went. Requiring a second tool call to place
    the token let an arrival stay "not yet placed" even though the engine knew the destination.
    An existing token is left alone, and an encounter keeps its own participant cells.
    """
    state = load_state(db, campaign_id)
    placed: list[dict[str, Any]] = []
    for name in names:
        character = state.characters.get(name_key(name))
        if character is None or character.location is None:
            continue
        entry = _local_map_for(state, character.location)
        if entry is None or _in_encounter_on(state, entry):
            continue
        key = name_key(character.name)
        if key in entry.tokens:
            continue
        cell = _arrival_cell(entry, encounter_objects, set(entry.tokens.values()))
        if cell is None:
            continue
        event = MapTokenPlaced(
            map=entry.name,
            name=character.name,
            column=cell[0],
            row=cell[1],
            quiet=character.kind != PC_KIND,
        )
        event.apply(state, record(db, campaign_id, event))
        placed.append(
            {
                "name": character.name,
                "map": entry.name,
                "column": cell[0],
                "row": cell[1],
            }
        )
    return placed


def place_map_token(
    db: Session,
    campaign_id: int,
    map_name: str,
    name: str,
    column: int,
    row: int,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
    *,
    state: CampaignState | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    """Place a token on a local map outside an encounter. A token may be a character, an NPC, or
    a prop; a character must be at the map's location. During an encounter, positions belong to
    `Encounter.cells`, so it refuses and `place_participant` is used instead.

    The cell must be on the map and free: a blocking object or another token cannot share it.
    Placing a token again moves it. The player's Log says where the player character went; an
    NPC's or prop's move is left to the narration. A caller that is already holding the campaign
    state, and keeping it current, can pass it as `state`; otherwise the state is loaded from the
    log. Seeding a world's starting tokens passes `quiet` so setup does not fill the transcript."""
    if state is None:
        state = load_state(db, campaign_id)
    entry = _map_named(state, map_name)
    if _in_encounter_on(state, entry):
        raise InvalidInput(
            f"an encounter is in progress on {entry.name}; "
            "use place_participant to place a character in the fight"
        )
    name = bounded_text(name, "name", MAX_MAP_NAME)
    key = name_key(name)
    character = state.characters.get(key)
    if character is not None:
        if character.location is None:
            raise InvalidInput(
                f"{character.name} is not at any location; move them to {entry.location} first"
            )
        if not _inside_place(state, character.location, entry.location):
            raise InvalidInput(
                f"{character.name} is at {character.location}, not at {entry.location} or "
                f"inside it, where {entry.name} is"
            )
    if not (_is_int(column) and _is_int(row)) or not (
        0 <= column < entry.columns and 0 <= row < entry.rows
    ):
        raise InvalidInput(
            f"a token can only go to columns 0 to {entry.columns - 1} and rows 0 to "
            f"{entry.rows - 1} on {entry.name}"
        )
    target = (column, row)
    blocker = _blocks(entry, target, encounter_objects or {})
    if blocker:
        raise InvalidInput(f"column {column}, row {row} is blocked by {blocker} on {entry.name}")
    for other, cell in entry.tokens.items():
        if other != key and cell == target:
            raise InvalidInput(
                f"column {column}, row {row} is taken by {_token_name(other)} on {entry.name}"
            )
    display = character.name if character is not None else name
    previous = entry.tokens.get(key)
    moved = previous is not None and previous != target
    quiet = quiet or character is None or character.kind != PC_KIND
    event = MapTokenPlaced(
        map=entry.name,
        name=display,
        column=column,
        row=row,
        from_column=previous[0] if moved else None,
        from_row=previous[1] if moved else None,
        quiet=quiet,
    )
    event.apply(state, record(db, campaign_id, event))
    db.commit()
    result: dict[str, Any] = {
        "placed": display,
        "map": entry.name,
        "column": column,
        "row": row,
    }
    if previous is not None and previous != target:
        result["moved_from"] = {"column": previous[0], "row": previous[1]}
    result.update(_map_space(entry, entry.tokens, encounter_objects or {}))
    return result


def remove_map_token(db: Session, campaign_id: int, map_name: str, name: str) -> dict[str, Any]:
    """Take a token off a local map outside an encounter."""
    state = load_state(db, campaign_id)
    entry = _map_named(state, map_name)
    if _in_encounter_on(state, entry):
        raise InvalidInput(
            f"an encounter is in progress on {entry.name}; "
            "use remove_participant to take a character out of the fight"
        )
    name = bounded_text(name, "name", MAX_MAP_NAME)
    key = name_key(name)
    if key not in entry.tokens:
        raise InvalidInput(f"there is no token named {name!r} on {entry.name}")
    character = state.characters.get(key)
    display = character.name if character is not None else name
    record(
        db,
        campaign_id,
        MapTokenRemoved(
            map=entry.name,
            name=display,
            quiet=character is None or character.kind != PC_KIND,
        ),
    )
    db.commit()
    return {"removed": display, "map": entry.name}


def start_encounter(
    db: Session,
    campaign_id: int,
    name: str,
    rolls_initiative: bool = False,
    *,
    combat: CombatRules | None = None,
    character: CharacterSpec | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Start an encounter on a map. With `rolls_initiative`, round one waits for each player
    character to roll for initiative before anyone acts.

    A rule set whose combat names side initiative never waits for individual rolls: `combat`
    tells this function so, and the side roll is made with `roll_side_initiative` once the
    participants have joined. Until then the order is the order they joined, and nobody is
    blocked from acting."""
    state = load_state(db, campaign_id)
    if state.encounter is not None:
        raise InvalidInput(
            f"an encounter is already in progress at {state.encounter.map}; end it first"
        )
    entry = _map_named(state, name)
    sides = side_initiative(combat)
    record(
        db,
        campaign_id,
        EncounterStarted(
            map=entry.name,
            location=entry.location,
            rolls_initiative=rolls_initiative and sides is None,
            side_initiative=sides is not None,
        ),
    )
    db.commit()
    result: dict[str, Any] = {
        "started": "encounter",
        "map": entry.name,
        "location": entry.location,
    }
    if sides is not None:
        result["initiative"] = "sides"
    return result


def side_initiative(combat: CombatRules | None) -> InitiativeRules | None:
    """The rule set's side-based initiative, or None when each character rolls for themselves."""
    if combat is None or combat.initiative is None or not combat.initiative.side:
        return None
    return combat.initiative


def _initiative_bonus(member: Character, rules: InitiativeRules, spec: CharacterSpec | None) -> int:
    """A character's modifier in the initiative stat, using the rule set's bands. Zero when the
    rule set was not given or the character has no score in the stat."""
    if spec is None or not rules.bonus_stat:
        return 0
    stat = spec.stats.get(rules.bonus_stat)
    score = member.stats.get(rules.bonus_stat)
    if stat is None or score is None:
        return 0
    return stat.modifier(score)


def _side_of(encounter: Encounter, member: Character) -> str:
    """The side a participant fights on, or the default for their kind when they joined without one."""
    side = encounter.sides.get(name_key(member.name))
    if side:
        return side
    return PARTY_SIDE if member.kind == PC_KIND else FOES_SIDE


def _side_rolls(
    state: CampaignState,
    encounter: Encounter,
    rules: InitiativeRules,
    spec: CharacterSpec | None,
    rng: random.Random | None,
) -> list[dict[str, Any]]:
    """One roll for each side, in the order its first member joined. A side's bonus is the best
    `bonus_stat` modifier among its members."""
    sides: dict[str, list[Character]] = {}
    for name in encounter.order:
        member = state.characters[name_key(name)]
        sides.setdefault(_side_of(encounter, member), []).append(member)
    rolls = []
    for side, members in sides.items():
        bonus = max((_initiative_bonus(member, rules, spec) for member in members), default=0)
        bonus_label = "bonus"
        if spec is not None and rules.bonus_stat in spec.stats:
            bonus_label = spec.stats[rules.bonus_stat].name
        roll = resolution.roll_die(rng or random.Random(), rules.die)
        rolls.append(
            {
                "side": side,
                "dice": rules.die,
                "roll": roll,
                "bonus": bonus,
                "bonus_label": bonus_label,
                "total": roll + bonus,
                "party": any(member.kind == PC_KIND for member in members),
                "members": [member.name for member in members],
            }
        )
    return rolls


def _roll_order(rolls: list[dict[str, Any]], tie: str) -> list[dict[str, Any]]:
    """The sides from highest total to lowest. A tie goes to the side with a player character when
    `tie` is "party", and to the other side when it is "foes"; otherwise the order they joined
    breaks it."""
    party_first = tie == "party"

    def key(entry: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
        index, roll = entry
        party = bool(roll["party"])
        return (-roll["total"], 0 if party == party_first else 1, index)

    return [roll for _, roll in sorted(enumerate(rolls), key=key)]


def roll_side_initiative(
    db: Session,
    campaign_id: int,
    combat: CombatRules | None,
    character: CharacterSpec | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Roll once for each side and set round one's order. The side with the highest total acts
    first, ties go the way the rule set says, and each side adds the best `bonus_stat` modifier
    among its members. No player character rolls a save of their own. Call it once every
    participant has joined and before the first turn; until then no turn may begin."""
    rules = side_initiative(combat)
    if rules is None:
        raise InvalidInput("this rule set rolls initiative for each character, not for sides")
    state = load_state(db, campaign_id)
    encounter = _encounter(state)
    if not encounter.order:
        raise InvalidInput("there is no one in the encounter to roll initiative")
    if encounter.settled:
        raise InvalidInput("initiative is already set for this encounter")
    if encounter.round > 1:
        raise InvalidInput("initiative is rolled only at the start of an encounter")
    rolls = _side_rolls(state, encounter, rules, character, rng)
    order = [name for entry in _roll_order(rolls, rules.tie) for name in entry["members"]]
    record(db, campaign_id, InitiativeSettled(order=order, sides=True, rolls=rolls))
    db.commit()
    return {"initiative": "sides", "rolls": rolls, "order": order}


def end_encounter(db: Session, campaign_id: int) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    encounter = _encounter(state)
    record(db, campaign_id, EncounterEnded(**experience_service.ending_roster(state)))
    db.commit()
    return {"ended": "encounter", "map": encounter.map}


def _free_side_cell(
    entry: EncounterMap,
    objects: Mapping[str, EncounterObject],
    occupied: set[tuple[int, int]],
    side: str,
) -> tuple[int, int] | None:
    """A free cell at a side's edge of the map, so a joining band starts together."""
    if side == PARTY_SIDE:
        target = (0.0, entry.rows - 1)
    elif side == FOES_SIDE:
        target = (entry.columns - 1, 0.0)
    else:
        target = ((entry.columns - 1) / 2, (entry.rows - 1) / 2)
    candidates = [
        (column, row)
        for row in range(entry.rows)
        for column in range(entry.columns)
        if (column, row) not in occupied and not _blocks(entry, (column, row), objects)
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda cell: (
            (cell[0] - target[0]) ** 2 + (cell[1] - target[1]) ** 2,
            cell[1],
            cell[0],
        ),
    )


def add_participant(
    db: Session,
    campaign_id: int,
    name: str,
    side: str | None = None,
    *,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
    auto_place: bool = False,
) -> dict[str, Any]:
    """Add a character to the encounter on a side. Player characters default to the party and
    other characters to the foes. A side is any name the GM gives it.

    A local map's token cell becomes the participant's cell. With `auto_place`, a character
    without a token is placed on a free cell at their side's edge; the GM can move them
    afterward. A character not at the encounter's location is not placed."""
    state = load_state(db, campaign_id)
    encounter = _encounter(state)
    character = _character(state, name)
    if character.name in encounter.order:
        raise InvalidInput(f"{character.name} is already in the encounter")
    if character.story_only:
        raise InvalidInput(
            f"{character.name} has no stats yet; give them stats with update_npc first"
        )
    if (
        character.kind == NPC_KIND
        and not character.hireling
        and not character.creature
        and not character.hp_tier
        and character.stats.get("hp") is not None
        and int(character.stats["hp"]) <= 1
    ):
        raise InvalidInput(
            f"{character.name} has no statblock and no HP tier, so they would enter the "
            "fight with 1 hit point. Give them a bestiary statblock, or an HP tier with "
            "update_npc where the rule set has tiers, before they join."
        )
    if side is None:
        side = PARTY_SIDE if character.kind == PC_KIND else FOES_SIDE
    elif not isinstance(side, str) or not side.strip():
        raise InvalidInput("a side needs a name, such as party or foes")
    side = side.strip()
    entry = state.maps.get(name_key(encounter.map))
    token = entry.tokens.get(name_key(character.name)) if entry is not None else None
    record(db, campaign_id, ParticipantJoined(name=character.name, side=side))
    # A local map's token cell becomes the participant's cell, so a fight that starts on the
    # map does not need everyone placed again. The token stays on the map for when it is over.
    placed: tuple[int, int] | None = None
    if token is not None and token not in encounter.cells.values():
        placed = token
    elif auto_place and entry is not None and character.location == encounter.location:
        occupied = set(encounter.cells.values()) | set(entry.tokens.values())
        placed = _free_side_cell(entry, encounter_objects or {}, occupied, side)
    if placed is not None:
        record(
            db,
            campaign_id,
            ParticipantPlaced(name=character.name, column=placed[0], row=placed[1], cost=0),
        )
    db.commit()
    result: dict[str, Any] = {"added": character.name, "side": side}
    if placed is not None:
        result["column"], result["row"] = placed
    warnings = []
    if character.location != encounter.location:
        where = character.location or "nowhere in particular"
        warnings.append(
            f"{character.name} is at {where}, not at {encounter.location}, where the "
            "encounter is. Move them there first if they should be here."
        )
    elif entry is not None and auto_place and placed is None:
        warnings.append(
            f"there is no free cell for {character.name} on {entry.name}; place them with "
            "place_participant."
        )
    if character.kind == NPC_KIND and not character.attacks:
        warnings.append(
            f"{character.name} has no attacks; give them attacks with update_npc before "
            "their turn if they are meant to fight."
        )
    if warnings:
        result["warning"] = " ".join(warnings)
    return result


def stage_encounter(
    db: Session,
    campaign_id: int,
    roster: Sequence[Mapping[str, Any]],
    map_name: str | None = None,
    *,
    rolls_initiative: bool = False,
    combat: CombatRules | None = None,
    character: CharacterSpec | None = None,
    rng: random.Random | None = None,
    grid: EncounterGrid | None = None,
    terrain: Mapping[str, EncounterTerrain] | None = None,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
) -> dict[str, Any]:
    """Start an encounter if none is running, then add and place a whole roster at once.

    A roster entry is a mapping with `name`, optional `side`, and optional `column`/`row`.
    Without a cell, the engine places the character at their side's edge. A character who is not
    at the encounter's location still joins, with the usual warning. The caller creates any new
    NPCs first; the calls run in order."""
    if not isinstance(roster, Sequence) or isinstance(roster, str):
        raise InvalidInput("roster must be a list of participants")
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in roster:
        if not isinstance(item, Mapping):
            raise InvalidInput("each roster entry needs a name, side, and optional cell")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise InvalidInput("each roster entry needs a name")
        key = name_key(name)
        if key in seen:
            raise InvalidInput(f"{name} appears more than once in the roster")
        seen.add(key)
        column, row = item.get("column"), item.get("row")
        if (column is None) != (row is None):
            raise InvalidInput(f"{name} needs both column and row, or neither")
        if column is not None and (not _is_int(column) or not _is_int(row)):
            raise InvalidInput(f"{name}'s column and row must be whole numbers")
        entries.append(
            {
                "name": name.strip(),
                "side": item.get("side"),
                "column": column,
                "row": row,
                "force": bool(item.get("force", False)),
            }
        )
    state = load_state(db, campaign_id)
    started = state.encounter is None
    if started:
        if map_name is None:
            raise InvalidInput("give the map to start an encounter on")
        start_encounter(
            db,
            campaign_id,
            map_name,
            rolls_initiative=rolls_initiative,
            combat=combat,
            character=character,
            rng=rng,
        )
        state = load_state(db, campaign_id)
    encounter = _encounter(state)
    if map_name is not None and name_key(map_name) != name_key(encounter.map):
        raise InvalidInput(
            f"the encounter is on {encounter.map}; use that map, or end it before starting another"
        )
    staged: list[dict[str, Any]] = []
    warnings: list[str] = []
    for entry in entries:
        added = add_participant(
            db,
            campaign_id,
            entry["name"],
            entry["side"],
            encounter_objects=encounter_objects,
            auto_place=entry["column"] is None,
        )
        column, row = added.get("column"), added.get("row")
        if entry["column"] is not None:
            placed = place_participant(
                db,
                campaign_id,
                entry["name"],
                entry["column"],
                entry["row"],
                grid,
                terrain,
                encounter_objects,
                force=entry["force"],
            )
            column, row = placed["column"], placed["row"]
        staged.append(
            {
                "name": added["added"],
                "side": added["side"],
                "column": column,
                "row": row,
            }
        )
        warning = added.get("warning")
        if warning:
            warnings.append(warning)
    result: dict[str, Any] = {
        "started": "encounter" if started else "reinforcements",
        "map": encounter.map,
        "staged": staged,
    }
    if warnings:
        result["warning"] = " ".join(warnings)
    return result


def remove_participant(
    db: Session,
    campaign_id: int,
    name: str,
    initiative_order: InitiativeOrder | None = None,
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    character = _participant(state, name)
    record(db, campaign_id, ParticipantLeft(name=character.name))
    db.commit()
    if initiative_order is not None:
        settle_initiative(db, campaign_id, initiative_order)
    return {"removed": character.name}


def adjust_turn_order(
    db: Session,
    campaign_id: int,
    order: Sequence[str] | None = None,
    current: str | None = None,
) -> dict[str, Any]:
    """Change the encounter's turn order, or whose turn is running now. `order` must list every
    participant exactly once in the new sequence; `current` makes that participant the one taking
    their turn. The GM uses this only for a rules-driven exception or a correction."""
    state = load_state(db, campaign_id)
    encounter = _encounter(state)
    if order is None and not current:
        raise InvalidInput(
            "give every participant's name in the new order, the participant whose turn "
            "should be current, or both"
        )
    names = list(encounter.order)
    if order is not None:
        if isinstance(order, str) or not all(isinstance(entry, str) for entry in order):
            raise InvalidInput("order must be a list of participant names")
        keys = [name_key(_participant(state, entry).name) for entry in order]
        if len(set(keys)) != len(keys) or set(keys) != {name_key(name) for name in encounter.order}:
            raise InvalidInput("order must list every participant in the encounter exactly once")
        names = [state.characters[key].name for key in keys]
    target = ""
    hand_over = False
    if current:
        character = _participant(state, current)
        if out_for_turn(character):
            raise InvalidInput(f"{character.name} is out of the fight")
        target = character.name
        # A change of actor begins that turn properly, so a reply can never play out a turn
        # that never began.
        hand_over = encounter.acting is None or name_key(encounter.acting) != name_key(target)
    if encounter.order and encounter.up >= len(encounter.order):
        next_name = target
    else:
        next_name = target or encounter.order[encounter.up]
    if hand_over and encounter.acting is not None:
        # The correction brings a different participant to the fore, so the turn it
        # replaces ends first rather than disappearing from the log.
        record(db, campaign_id, EncounterTurnEnded(name=encounter.acting))
    record(
        db,
        campaign_id,
        EncounterOrderAdjusted(order=names, next=next_name, current="" if hand_over else target),
    )
    if hand_over:
        character = state.characters[name_key(target)]
        gm_played = character.kind == NPC_KIND or (
            character.hireling and campaign_gm_plays_hirelings(db, campaign_id)
        )
        _start_turn(db, campaign_id, state, character, gm_played=gm_played, announce=True)
    db.commit()
    return {"order": names, "next": next_name, "current": target or encounter.acting}


def place_participant(
    db: Session,
    campaign_id: int,
    name: str,
    column: int,
    row: int,
    grid: EncounterGrid | None,
    terrain: Mapping[str, EncounterTerrain] | None = None,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
    force: bool = False,
    player_control: bool = False,
    conditions: Mapping[str, ConditionRules] | None = None,
) -> dict[str, Any]:
    """Move a participant to a cell. Obstacles block; difficult terrain costs two moves per cell
    entered. Without marks or a background, the cost is the plain distance in cells. Only the
    participant taking their turn moves; moving anyone else is refused unless `force` is set.
    `force` also lets a move go past the movement left this turn, onto a cell someone else
    holds, or through a blocker when the story needs it; the cost is still recorded, so the
    participant has no movement left afterward."""
    state = load_state(db, campaign_id)
    encounter = _encounter(state)
    character = _participant(state, name)
    if not force and conditions and speed_zero(character, conditions):
        raise InvalidInput(
            f"{character.name}'s speed is 0; set force true when the story moves them"
        )
    movement_penalty = speed_penalty(character, conditions) if conditions else 0
    entry = state.maps[name_key(encounter.map)]
    if not (_is_int(column) and _is_int(row)) or not (
        0 <= column < entry.columns and 0 <= row < entry.rows
    ):
        raise InvalidInput(
            f"{character.name} can only go to columns 0 to {entry.columns - 1} and rows 0 to "
            f"{entry.rows - 1} on {entry.name}"
        )
    key = name_key(character.name)
    if not force:
        for other, cell in encounter.cells.items():
            if other != key and cell == (column, row):
                raise InvalidInput(
                    f"column {column}, row {row} is taken by {state.characters[other].name}; "
                    "set force true to override"
                )
        for other, cell in entry.tokens.items():
            if other != key and cell == (column, row):
                holder = state.characters.get(other)
                label = holder.name if holder is not None else _token_name(other)
                raise InvalidInput(
                    f"column {column}, row {row} is taken by {label} on {entry.name}; "
                    "set force true to override"
                )
    target = (column, row)
    blocker = _blocks(entry, target, encounter_objects or {})
    if blocker and not force:
        raise InvalidInput(
            f"column {column}, row {row} is blocked by {blocker} on {entry.name}; "
            "set force true to override"
        )
    cost = 0
    previous = encounter.cells.get(key)
    if (
        not force
        and previous is not None
        and encounter.acting is not None
        and name_key(encounter.acting) != key
    ):
        # Only the character taking their turn moves. Moving anyone else would give them a
        # free move or rearrange the scene around another character's action.
        raise InvalidInput(
            f"it is {encounter.acting}'s turn, not {character.name}'s: a participant moves on "
            "their own turn; pass force true when the story needs a move outside the turn order"
        )
    # A player-controlled character whose turn is next may move during the reply that begins
    # the encounter; the move belongs to the turn that opens when the reply ends.
    charging = encounter.acting == character.name or (
        encounter.acting is None
        and player_control
        and encounter.up < len(encounter.order)
        and name_key(encounter.order[encounter.up]) == key
    )
    if previous == (column, row):
        # A repeated placement, such as a retried tool call, is the same position; do not add a
        # second Log line or spend movement on it.
        cells = dict(encounter.cells)
        cells[key] = (column, row)
        result: dict[str, Any] = {
            "placed": character.name,
            "map": entry.name,
            "column": column,
            "row": row,
            "cost": 0,
            "moves_left": _moves_left(encounter, grid, charging=charging, penalty=movement_penalty),
            "note": f"{character.name} is already at column {column}, row {row}.",
        }
        result.update(_map_space(entry, cells, encounter_objects or {}))
        return result
    if previous is not None:
        # A route around obstacles is required at any time, but moves are charged only on the
        # participant's own turn.
        left = (
            _moves_left(encounter, grid, charging=charging, penalty=movement_penalty)
            if charging
            else None
        )
        if entry.marks or entry.background:
            route = _path_cost(entry, previous, target, terrain or {}, encounter_objects or {})
            if route is None:
                if not force:
                    raise InvalidInput(
                        f"{character.name} has no way to column {column}, row {row}: it is "
                        "blocked; set force true to override"
                    )
                route = max(abs(column - previous[0]), abs(row - previous[1]))
            too_far = (
                f"{character.name} cannot reach column {column}, row {row} this turn: the way is "
                f"too far, it costs {route} and {left} moves are left"
            )
        else:
            route = max(abs(column - previous[0]), abs(row - previous[1]))
            too_far = f"{character.name} can move {left} more cells this turn, and that is {route}"
        if charging:
            cost = route
            if left is not None and cost > left and not force:
                raise InvalidInput(too_far)
    record(
        db,
        campaign_id,
        ParticipantPlaced(name=character.name, column=column, row=row, cost=cost),
    )
    db.commit()
    after = _moves_left(encounter, grid, charging=charging, penalty=movement_penalty)
    if after is not None:
        after = max(0, after - cost)
    cells = dict(encounter.cells)
    cells[name_key(character.name)] = (column, row)
    result: dict[str, Any] = {
        "placed": character.name,
        "map": entry.name,
        "column": column,
        "row": row,
        "cost": cost,
        "moves_left": after,
    }
    if previous is not None and previous != target:
        result["moved_from"] = {"column": previous[0], "row": previous[1]}
    result.update(_map_space(entry, cells, encounter_objects or {}))
    return result


def _initiative_window(encounter: Encounter) -> bool:
    """Whether round one is still waiting for its initiative rolls. Once a turn has begun, the
    order is fixed, so a participant who joins later does not roll. A settled order reopens when a
    player character joins before the first turn, so they roll and the order is set again."""
    return (
        encounter.rolls_initiative
        and encounter.round == 1
        and encounter.up == 0
        and encounter.acting is None
    )


def gm_plays(state: CampaignState, name: str, hireling_turns: bool) -> bool:
    """Whether the GM plays this character for its rolls: any NPC, or a hireling whose turns
    the campaign gives to the GM. A hireling the GM is playing right now also counts, even when
    the setting is turned off in the middle of its turn. A tool that would ask the player to
    roll for such a character has the engine roll instead."""
    character = state.characters.get(name_key(name))
    if character is None:
        return False
    if character.kind == NPC_KIND:
        return True
    if not character.hireling:
        return False
    if hireling_turns:
        return True
    encounter = state.encounter
    return bool(
        encounter is not None
        and encounter.gm_played
        and name_key(encounter.acting or "") == name_key(character.name)
    )


def player_plays(state: CampaignState, name: str, hireling_turns: bool) -> bool:
    """Whether the player takes this character's turns: a player character, or a hireling whose
    turns the campaign still gives to the player."""
    return not gm_plays(state, name, hireling_turns)


def acting_error(
    state: CampaignState,
    name: str,
    *,
    player_control: bool,
    action: str = "act",
) -> str | None:
    """Why this character cannot act in the encounter now, or None when they may. An encounter
    runs on turns, so only the character whose turn is running acts. A player-controlled
    character whose turn is next may act while the reply that begins the encounter is still
    running, because the player's own turn opens when that reply finishes; a GM-played
    character waits for the player to press Start."""
    encounter = state.encounter
    if encounter is None:
        return None
    if encounter.acting is None:
        upcoming = encounter.order[encounter.up] if encounter.up < len(encounter.order) else ""
        if player_control and upcoming and name_key(upcoming) == name_key(name):
            return None
        return (
            f"no one is taking a turn, so {name} cannot {action}: begin the next turn first "
            "(the player presses Start), or pass force true when the story needs an action "
            "outside the turn order"
        )
    if name_key(encounter.acting) != name_key(name):
        return (
            f"it is {encounter.acting}'s turn, not {name}'s: {name} holds until their own "
            "turn; the player presses End your turn to pass it, or pass force true when the "
            "story needs an action outside the turn order"
        )
    return None


def effect_error(
    state: CampaignState,
    name: str,
    *,
    hireling_turns: bool,
    action: str = "affect",
) -> str | None:
    """Why an effect cannot land on this encounter participant now, or None when it may. Harm,
    a condition, or another effect that changes an NPC belongs to someone's turn: with nobody
    acting, the action that would cause it has not had its turn begun, so it waits. A hazard on
    NPCs is resolved with resolve_hazard, which does not go through this check. A
    player-controlled character whose turn is next may be resolving their own action in the
    reply that begins the encounter."""
    encounter = state.encounter
    if encounter is None:
        return None
    character = state.characters.get(name_key(name))
    if character is None or character.kind == PC_KIND:
        return None
    if name_key(name) not in {name_key(entry) for entry in encounter.order}:
        return None
    if encounter.acting is not None:
        return None
    upcoming = encounter.order[encounter.up] if encounter.up < len(encounter.order) else ""
    if upcoming and player_plays(state, upcoming, hireling_turns):
        return None
    return (
        f"no one is taking a turn, so nothing can {action} {character.name} yet: begin the "
        "next turn first (the player presses Start) or pass force true when the story needs it; "
        "a hazard on an NPC is resolved with resolve_hazard"
    )


def awaiting_initiative(state: CampaignState) -> list[str]:
    """The display names of the player characters who must still roll for initiative."""
    encounter = state.encounter
    if encounter is None or not _initiative_window(encounter):
        return []
    return [
        name
        for name in encounter.order
        if state.characters[name_key(name)].kind == PC_KIND
        and name_key(name) not in encounter.initiative
    ]


def initiative_open(state: CampaignState) -> bool:
    """Whether no one may act until the player characters or the sides have rolled initiative."""
    encounter = state.encounter
    if encounter is not None and encounter.side_initiative and not encounter.settled:
        return True
    return bool(awaiting_initiative(state))


def settle_initiative(db: Session, campaign_id: int, initiative_order: InitiativeOrder) -> None:
    """Set round one's order once every player character has rolled. Nothing happens while a roll
    is still owed, or when no player character is taking part."""
    state = load_state(db, campaign_id)
    encounter = state.encounter
    if encounter is None or not _initiative_window(encounter) or awaiting_initiative(state):
        return
    entries: list[tuple[str, bool | None]] = []
    for name in encounter.order:
        key = name_key(name)
        if state.characters[key].kind == PC_KIND:
            entries.append((name, encounter.initiative[key]))
        else:
            entries.append((name, None))
    if not any(passed is not None for _, passed in entries):
        return
    order = initiative_order(entries)
    if encounter.settled and order == encounter.order:
        return
    record(db, campaign_id, InitiativeSettled(order=order))
    db.commit()


def begin_turn(db: Session, campaign_id: int, name: str, *, gm_only: bool = False) -> Character:
    """Start the turn of the character who is next in order. An NPC's turn, or a hireling's turn
    the campaign gives to the GM, opens a GM reply that plays it out; a player character's turn
    opens nothing and waits for the player. `gm_only` refuses a turn the player still holds, and
    hands an already-begun player turn for a GM-played hireling to the GM."""
    state = load_state(db, campaign_id)
    encounter = _encounter(state)
    if initiative_open(state):
        waiting = ", ".join(awaiting_initiative(state))
        if waiting:
            raise InvalidInput(f"initiative is not set yet; {waiting} must roll for it first")
        raise InvalidInput("initiative is not set yet; roll it before the first turn")
    if state.turn is not None:
        raise InvalidInput("the GM is still answering; wait for the reply to finish")
    if not encounter.order:
        raise InvalidInput("there is no one in the encounter to take a turn")
    if all(
        out_for_turn(state.characters[name_key(name)])
        for name in encounter.order
        if name_key(name) in state.characters
    ):
        raise InvalidInput("there is no one in the encounter who can take a turn")
    # A defeated participant can still sit at the next place in the order until the GM
    # removes them. Pass it over instead of opening a turn for someone who cannot act.
    while encounter.up < len(encounter.order):
        upcoming = state.characters.get(name_key(encounter.order[encounter.up]))
        if upcoming is not None and not out_for_turn(upcoming):
            break
        name_to_skip = upcoming.name if upcoming is not None else encounter.order[encounter.up]
        record(db, campaign_id, EncounterTurnSkipped(name=name_to_skip))
        db.commit()
        state = load_state(db, campaign_id)
        encounter = _encounter(state)
    if encounter.up >= len(encounter.order):
        raise InvalidInput("there is no one in the encounter who can take a turn")
    character = state.characters[name_key(encounter.order[encounter.up])]
    if name_key(name) != name_key(character.name):
        raise InvalidInput(f"it is {character.name}'s turn next, not {name}'s")
    gm_played = character.kind == NPC_KIND or (
        character.hireling and campaign_gm_plays_hirelings(db, campaign_id)
    )
    if gm_only and not gm_played:
        if character.kind == PC_KIND and not character.hireling:
            raise InvalidInput(
                f"{character.name} is a player character; their turn begins on its own"
            )
        raise InvalidInput(
            f"{character.name}'s turn is the player's; they act in chat and press End turn"
        )
    already_acting = encounter.acting is not None
    if already_acting and name_key(encounter.acting or "") != name_key(character.name):
        raise InvalidInput(f"{encounter.acting} is still taking their turn")
    if already_acting and not gm_played:
        raise InvalidInput(f"{character.name} is taking their turn")
    _start_turn(
        db,
        campaign_id,
        state,
        character,
        gm_played=gm_played,
        announce=not already_acting,
        resume=already_acting,
    )
    if not already_acting and death.death_save_due(character):
        death.auto_death_save(
            db,
            campaign_id,
            character.name,
            seed=f"{campaign_id}:{encounter.round}:{character.name}",
        )
    db.commit()
    return character


def _turn_instruction(character: Character, gm_played: bool) -> str:
    """What the GM should do on the turn it plays, or nothing for a player's own turn."""
    if character.kind == NPC_KIND:
        return (
            f"It is {character.name}'s turn in the encounter. This is not an out-of-character "
            "message. Resolve what they do now with the combat tools, then finish the state step; "
            "an attack happens only when you call attack."
        )
    if gm_played:
        return (
            f"It is {character.name}'s turn in the encounter, and you play this hireling's turn. "
            "This is not an out-of-character message. Decide and resolve what they do now with "
            "the combat tools, then finish the state step; their attack happens only when you "
            "call hireling_attack. Call the usual check, save, and spell tools for them as you "
            "would for an NPC: the engine rolls their dice, so never ask the player to roll."
        )
    return ""


def _start_turn(
    db: Session,
    campaign_id: int,
    state: CampaignState,
    character: Character,
    *,
    gm_played: bool,
    announce: bool,
    resume: bool = False,
) -> None:
    """Record a turn's start, ending every condition that expires when it begins. `resume`
    marks a control change on a turn that is already running, which starts nothing anew."""
    encounter = _encounter(state)
    already_acting = encounter.acting is not None and name_key(encounter.acting) == name_key(
        character.name
    )
    if not already_acting:
        for other in state.characters.values():
            for condition in list(other.conditions):
                source = other.condition_until.get(condition, "")
                if source and name_key(source) == name_key(character.name):
                    record(
                        db,
                        campaign_id,
                        ConditionEnded(name=other.name, condition=condition, how="turn start"),
                    )
    record(
        db,
        campaign_id,
        EncounterTurnBegun(
            name=character.name,
            instruction=_turn_instruction(character, gm_played),
            gm_played=gm_played,
            announce=announce,
            resume=resume,
        ),
    )


def begin_player_turn_if_next(db: Session, campaign_id: int) -> Character | None:
    """Start the next turn when it belongs to a player character.

    A player character's turn opens no GM reply, so there is nothing for the player to start: they
    act, then press End your turn. NPC turns still wait for the player to press Start, because the
    GM cannot begin replying until the player asks it to. Does nothing while a reply is open, when
    someone is already acting, or when initiative is still owed."""
    state = load_state(db, campaign_id)
    encounter = state.encounter
    if encounter is None or state.turn is not None or encounter.acting is not None:
        return None
    if initiative_open(state) or not encounter.order:
        return None
    upcoming = state.characters[name_key(encounter.order[encounter.up])]
    if upcoming.kind != PC_KIND:
        return None
    if upcoming.hireling and campaign_gm_plays_hirelings(db, campaign_id):
        # A hireling the GM plays waits for Start, exactly as an NPC does.
        return None
    return begin_turn(db, campaign_id, upcoming.name)


def end_turn(db: Session, campaign_id: int, name: str, by_player: bool) -> dict[str, Any]:
    """End the running turn. The GM ends NPC turns and a GM-played hireling's turn; the player
    ends their own character's turn and a hireling's turn they play."""
    state = load_state(db, campaign_id)
    encounter = _encounter(state)
    if encounter.acting is None or name_key(encounter.acting) != name_key(name):
        raise InvalidInput(f"{name} is not taking a turn")
    character = state.characters[name_key(encounter.acting)]
    player_ends = character.kind == PC_KIND and not encounter.gm_played
    if player_ends != by_player:
        owner = "the player" if player_ends else "the GM"
        raise InvalidInput(f"{owner} ends {character.name}'s turn")
    round_before = encounter.round
    record(db, campaign_id, EncounterTurnEnded(name=character.name))
    db.commit()
    state = load_state(db, campaign_id)
    if state.encounter is not None and state.encounter.round > round_before:
        death.tick_dying_rounds(db, campaign_id)
    # The next player character's turn needs no button press; an NPC's still does.
    begin_player_turn_if_next(db, campaign_id)
    return {"ended_turn": character.name}


def _status(character: Character, combat: CombatRules | None) -> str:
    if character.defeated:
        if character.stable:
            return "stable"
        return defeat_status(character, combat.defeat if combat else {})
    if character.fled:
        return "fled"
    if character.surrendered:
        return "surrendered"
    if character.save_due is not None:
        return f"{character.save_due} save due"
    return ""


def _creature_label(character: Character) -> str:
    """The statblock to show beside a combatant, or nothing when it would repeat the name."""
    if name_key(character.creature) == name_key(character.name):
        return ""
    return character.creature


def _terrain_view(
    identifier: str, terrain: Mapping[str, EncounterTerrain]
) -> dict[str, Any] | None:
    if not identifier:
        return None
    found = terrain.get(identifier)
    return {
        "id": identifier,
        "name": found.name if found is not None else identifier,
        "color": found.color if found is not None else "",
        "rule": found.rule if found is not None else "",
        "difficult": found.difficult if found is not None else False,
        "pattern": (found.pattern or "") if found is not None else "",
    }


def _marked_cells(
    entry: EncounterMap,
    terrain: Mapping[str, EncounterTerrain],
    objects: Mapping[str, EncounterObject],
) -> list[dict[str, Any]]:
    cells = []
    for (column, row), mark in sorted(entry.marks.items()):
        found_object = objects.get(mark.object)
        found_terrain = terrain.get(mark.terrain)
        cells.append(
            {
                "column": column,
                "row": row,
                "terrain": found_terrain.name if found_terrain is not None else mark.terrain,
                "terrain_color": found_terrain.color if found_terrain is not None else "",
                "terrain_rule": found_terrain.rule if found_terrain is not None else "",
                "terrain_pattern": (found_terrain.pattern or "")
                if found_terrain is not None
                else "",
                "object": found_object.name if found_object is not None else mark.object,
                "object_icon": found_object.icon if found_object is not None else "",
                "object_color": found_object.color if found_object is not None else "",
                "object_solid": bool(found_object is not None and found_object.solid),
                "blocks": bool(found_object is not None and found_object.blocks),
                "difficult": bool(found_terrain is not None and found_terrain.difficult),
                "cell_color": mark.color,
                "pattern": mark.pattern,
                "cell_icon": mark.icon,
                "label": mark.label,
            }
        )
    return cells


def side_colors(encounter: Encounter) -> dict[str, str]:
    """A colour for each side, keyed by name without case. The party and the foes keep fixed
    colours, and any other side takes the next colour of the palette in the order it joined."""
    colors: dict[str, str] = {}
    other = 0
    for side in encounter.sides.values():
        key = name_key(side)
        if not key or key in colors:
            continue
        if key == PARTY_SIDE:
            colors[key] = PARTY_SIDE_COLOR
        elif key == FOES_SIDE:
            colors[key] = FOES_SIDE_COLOR
        else:
            colors[key] = OTHER_SIDE_COLORS[other % len(OTHER_SIDE_COLORS)]
            other += 1
    return colors


def encounter_view(
    state: CampaignState,
    grid: EncounterGrid | None,
    combat: CombatRules | None,
    terrain: Mapping[str, EncounterTerrain] | None = None,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
) -> dict[str, Any] | None:
    """The encounter in progress as the UI and the GM's orientation text show it."""
    encounter = state.encounter
    if encounter is None:
        return None
    entry = state.maps[name_key(encounter.map)]
    terrain = terrain or {}
    encounter_objects = encounter_objects or {}
    colors = side_colors(encounter)
    hp_stat = combat.hit_pool if combat is not None else None
    acting_character = (
        state.characters.get(name_key(encounter.acting)) if encounter.acting is not None else None
    )
    participants = []
    characters = [state.characters[name_key(display)] for display in encounter.order]
    labels = token_labels(character.name for character in characters)
    next_name = ""
    if encounter.acting is None:
        up = encounter.up
        while up < len(encounter.order):
            candidate = state.characters.get(name_key(encounter.order[up]))
            if candidate is not None and not out_for_turn(candidate):
                next_name = candidate.name
                break
            up += 1
    for number, character in enumerate(characters, start=1):
        acting = encounter.acting == character.name
        side = encounter.sides.get(name_key(character.name), "")
        points = hit_points(character, hp_stat)
        participants.append(
            {
                "number": number,
                "label": labels[character.name],
                "icon": token_icon(character),
                "name": character.name,
                "is_pc": character.kind == PC_KIND,
                "is_hireling": character.hireling,
                "creature": _creature_label(character),
                "cell": encounter.cells.get(name_key(character.name)),
                "acting": acting,
                "next": encounter.acting is None and next_name == character.name,
                "location": character.location,
                "side": side,
                "side_color": colors.get(name_key(side), ""),
                "initiative": encounter.initiative.get(name_key(character.name)),
                "hp": points[0] if points is not None else None,
                "hp_max": points[1] if points is not None else None,
                "defeated": character.defeated,
                "fled": character.fled,
                "status": _status(character, combat),
                "reactions_left": _resource_left(encounter, combat, "reaction", character),
            }
        )
    return {
        "map": entry.name,
        "location": encounter.location,
        "description": entry.description,
        "columns": entry.columns,
        "rows": entry.rows,
        "background": _terrain_view(entry.background, terrain),
        "marked_cells": _marked_cells(entry, terrain, encounter_objects),
        "palette": entry.palette,
        "ambient": entry.ambient,
        "background_color": entry.background_color,
        "grid_color": entry.grid_color,
        "style": entry.style,
        "round": encounter.round,
        "acting": encounter.acting,
        "gm_played": encounter.gm_played,
        "has_acted": encounter.attacked > 0 or encounter.moved > 0,
        "settled": encounter.settled,
        "side_initiative": encounter.side_initiative,
        "awaiting_initiative": awaiting_initiative(state),
        "attacks_left": _attacks_left(encounter, combat, acting_character),
        "attacks_per_turn": (
            combat.attacks_per_turn_for(acting_character)
            if combat is not None and acting_character is not None
            else combat.attacks_per_turn
            if combat is not None
            else None
        ),
        "actions_left": _resource_left(encounter, combat, "action", acting_character),
        "actions_per_turn": (
            combat.actions_per_turn + encounter.extra_actions if combat is not None else None
        ),
        "bonus_actions_left": _resource_left(encounter, combat, "bonus_action", acting_character),
        "bonus_actions_per_turn": combat.bonus_actions_per_turn if combat is not None else None,
        "reactions_left": _resource_left(encounter, combat, "reaction", acting_character),
        "reactions_per_round": combat.reactions_per_round if combat is not None else None,
        "moves_left": _moves_left(encounter, grid),
        "move_cells": grid.move_cells if grid is not None else None,
        "cell_feet": grid.cell_feet if grid is not None else None,
        "participants": participants,
    }


def _newest_map_at(state: CampaignState, place_name: str) -> EncounterMap | None:
    """The newest map set in a place, or None when it has none."""
    return state.newest_map_at(place_name)


def _local_map_for(state: CampaignState, current_location: str | None) -> EncounterMap | None:
    """The local map for a place: its newest map, or the newest map of its nearest parent."""
    return state.local_map_for(current_location)


def _inside_place(state: CampaignState, location: str | None, ancestor: str) -> bool:
    """Whether a place is `ancestor` or lies inside it, following parent places."""
    seen: set[str] = set()
    name = location
    while name is not None:
        key = name_key(name)
        if key == name_key(ancestor):
            return True
        if key in seen:
            return False
        seen.add(key)
        place = state.places.get(key)
        name = place.parent if place is not None else None
    return False


def _uses_local_map(state: CampaignState, entry: EncounterMap, location: str | None) -> bool:
    """Whether this is the map a character's own place resolves to.

    A character in a room with its own map belongs there, not on the settlement map that contains
    the room. A room without a map falls back to its parent's map, so its characters still use it.
    """
    return _local_map_for(state, location) is entry


def local_map_view(
    state: CampaignState,
    grid: EncounterGrid | None,
    terrain: Mapping[str, EncounterTerrain] | None,
    encounter_objects: Mapping[str, EncounterObject] | None,
    characters: Mapping[str, Character],
    current_location: str | None,
) -> dict[str, Any] | None:
    """The local map where the player is, as the UI and the GM's orientation text show it.

    The map is the newest one at the place, or at its nearest parent when the place has none.
    It shows the characters there and every token placed on it; a character with a token stands
    on that cell. None when the player has no place or no map covers it. This is not an
    encounter: there is no round, turn, or movement allowance."""
    entry = _local_map_for(state, current_location)
    if entry is None:
        return None
    terrain = terrain or {}
    encounter_objects = encounter_objects or {}
    found: dict[str, dict[str, Any]] = {}
    for key, cell in entry.tokens.items():
        character = characters.get(key)
        if character is None:
            # A prop has no location of its own; its token is its whole position.
            found[key] = {
                "name": _token_name(key),
                "cell": cell,
                "is_pc": False,
                "is_hireling": False,
                "kind": "prop",
                "icon": TOKEN_ICON_NEUTRAL,
                "placed": True,
                "creature": "",
                "status": "",
                "defeated": False,
                "dead": False,
            }
        elif _uses_local_map(state, entry, character.location):
            found[key] = {
                "name": character.name,
                "cell": cell,
                "is_pc": character.kind == PC_KIND,
                "is_hireling": character.hireling,
                "kind": "player character" if character.kind == PC_KIND else "npc",
                "icon": token_icon(character),
                "placed": True,
                "creature": _creature_label(character),
                "status": _status(character, None),
                "defeated": character.defeated,
                "dead": character.dead,
            }
        # A token left at another place is stale. The character is not here, so the map does
        # not show them until they return or are placed again.
    for key, character in characters.items():
        if key in found:
            continue
        if not _uses_local_map(state, entry, character.location):
            continue
        # Only a token gives a character a position. An unplaced character is listed, but no
        # cell is invented for them.
        found[key] = {
            "name": character.name,
            "cell": None,
            "is_pc": character.kind == PC_KIND,
            "icon": token_icon(character),
            "is_hireling": character.hireling,
            "kind": "player character" if character.kind == PC_KIND else "npc",
            "placed": False,
            "creature": _creature_label(character),
            "status": _status(character, None),
            "defeated": character.defeated,
            "dead": character.dead,
        }
    labels = token_labels(participant["name"] for participant in found.values())
    participants = [
        {"number": number, "label": labels[participant["name"]], **participant}
        for number, participant in enumerate(found.values(), start=1)
    ]
    return {
        "map": entry.name,
        "location": entry.location,
        "description": entry.description,
        "columns": entry.columns,
        "rows": entry.rows,
        "background": _terrain_view(entry.background, terrain),
        "marked_cells": _marked_cells(entry, terrain, encounter_objects),
        "palette": entry.palette,
        "ambient": entry.ambient,
        "background_color": entry.background_color,
        "grid_color": entry.grid_color,
        "style": entry.style,
        "participants": participants,
    }


def local_map_position(state: CampaignState, character: Character) -> dict[str, Any] | None:
    """Where a character stands on the local map at their location, when a token places them."""
    entry = _local_map_for(state, character.location)
    if entry is None:
        return None
    cell = entry.tokens.get(name_key(character.name))
    if cell is None:
        return None
    return {"map": entry.name, "column": cell[0], "row": cell[1]}
