"""Attack reach, range bands, and line of sight on the encounter grid.

The rule set's combat `ranges` object turns these on. It gives the default melee reach in feet
and the encounter object ids that block sight. A weapon feature or statblock attack may then name
its own `reach` or its `ranges` bands, each with a farthest distance in feet. Positions come from
the encounter's cells and the grid's cell size, so a ruleset without a grid or a campaign with an
unplaced participant is left alone."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from math import ceil

from cygnusloom.content.character import ItemTemplate
from cygnusloom.content.library import CombatRules, EncounterObject
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    CampaignState,
    Character,
    Encounter,
    EncounterMap,
    name_key,
)


@dataclass(frozen=True)
class AttackRange:
    """How far one attack reaches: its melee reach in feet, and the farthest distance of each
    ranged band, such as {"short": 30, "long": 60}. A band whose distance is None reaches the
    whole encounter. No bands means the attack is melee only, and a reach of None is one grid
    cell, so the attacker must be next to the target."""

    reach: int | None = None
    bands: Mapping[str, int | None] = field(default_factory=dict)
    # Whether the weapon needs two hands, which some rule sets cannot fire in melee.
    two_handed: bool = False

    @classmethod
    def melee(cls, combat: CombatRules) -> AttackRange:
        """The rule set's reach for an attack with no reach of its own."""
        rules = combat.ranges
        return cls(reach=rules.melee if rules is not None else None)

    @classmethod
    def for_feature(cls, feature: ItemTemplate | None, combat: CombatRules) -> AttackRange:
        """A player character's weapon feature: its own reach and ranged bands, with the rule
        set's default reach for its melee use."""
        default = cls.melee(combat)
        if feature is None:
            return default
        return cls(
            reach=feature.reach or default.reach,
            bands=dict(feature.ranges),
            two_handed="two-handed" in feature.weapon_properties,
        )

    @classmethod
    def for_attack(cls, character: Character, attack: str, combat: CombatRules) -> AttackRange:
        """One of an NPC's attacks, as its statblock or update_npc recorded it."""
        default = cls.melee(combat)
        return cls(
            reach=character.attack_reach.get(attack, default.reach),
            bands=dict(character.attack_ranges.get(attack, {})),
        )


@dataclass(frozen=True)
class AttackDistance:
    """Where a checked attack lands: in melee, or in a named range band with its hit penalty."""

    melee: bool
    band: str = ""
    cells: int = 0
    feet: int = 0
    penalty: int = 0
    # The AC bonus from an object on the line, and the roll mode the band or a nearby enemy
    # imposes.
    cover: int = 0
    roll_mode: str = "normal"
    ranged_in_melee: bool = False

    def as_dict(self) -> dict[str, object]:
        """The result a tool returns, so the GM and the review can see what the engine measured."""
        result: dict[str, object] = {
            "melee": self.melee,
            "band": self.band,
            "cells": self.cells,
            "feet": self.feet,
            "penalty": self.penalty,
        }
        if self.cover:
            result["cover"] = self.cover
        if self.roll_mode != "normal":
            result["roll_mode"] = self.roll_mode
        if self.ranged_in_melee:
            result["ranged_in_melee"] = True
        return result


def _cell(encounter: Encounter, character: Character) -> tuple[int, int] | None:
    return encounter.cells.get(name_key(character.name))


def _map_named(state: CampaignState, encounter: Encounter) -> EncounterMap | None:
    return state.maps.get(name_key(encounter.map))


def check_attack(
    state: CampaignState,
    combat: CombatRules,
    *,
    cell_feet: int | None,
    attacker: Character,
    target: Character,
    profile: AttackRange,
    band: str = "",
    target_cell: tuple[int, int] | None = None,
    objects: Mapping[str, EncounterObject] | None = None,
    force: bool = False,
) -> AttackDistance:
    """Measure an attack from the attacker's cell to the target's. An attack within the profile's
    reach is a melee attack, and a reach of None means one cell. One beyond it must fit a ranged
    band: the named band when `band` is given, else the nearest band that covers the distance. A
    band with no limit covers any distance. The band's hit penalty is returned so the caller can
    apply it. A rule set without `ranges`, a campaign without an encounter grid, and a participant
    with no cell are all unchecked.

    `target_cell` measures to a cell other than the one the target stands on, such as where a
    target stood before the move an opportunity attack answers. Line of sight is checked for every
    measured attack. An intermediate cell whose object the rule set lists as a sight blocker
    refuses the attack."""
    rules = combat.ranges
    encounter = state.encounter
    if rules is None or cell_feet is None or encounter is None:
        return AttackDistance(melee=True)
    start = _cell(encounter, attacker)
    end = target_cell if target_cell is not None else _cell(encounter, target)
    if start is None or end is None:
        return AttackDistance(melee=True)
    cells = max(abs(end[0] - start[0]), abs(end[1] - start[1]))
    feet = cells * cell_feet
    reach_cells = 1 if profile.reach is None else max(1, ceil(profile.reach / cell_feet))
    if cells <= reach_cells:
        result = AttackDistance(melee=True, cells=cells, feet=feet)
    else:
        chosen = _band_for(profile, feet, band, attacker, target)
        result = AttackDistance(
            melee=False,
            band=chosen,
            cells=cells,
            feet=feet,
            penalty=combat.range_penalties.get(chosen, 0),
            roll_mode=combat.range_modes.get(chosen, "normal"),
        )
    if not result.melee and (
        combat.ranged_in_melee_mode
        or combat.ranged_in_melee_penalty
        or combat.two_handed_ranged_in_melee
    ):
        in_melee = _enemy_within_reach(state, encounter, attacker, target, start)
        if (
            in_melee
            and profile.two_handed
            and combat.two_handed_ranged_in_melee == "refuse"
            and not force
        ):
            raise InvalidInput(
                f"{attacker.name} cannot fire {target.name} with a two-handed ranged weapon "
                "while an enemy is within reach; the player can move away on their own turn, "
                "use a one-handed weapon, or pass force true when the story allows the shot"
            )
        if in_melee:
            result = replace(
                result,
                ranged_in_melee=True,
                penalty=result.penalty + combat.ranged_in_melee_penalty,
                roll_mode=_combine_modes(result.roll_mode, combat.ranged_in_melee_mode),
            )
    cover = _cover(state, encounter, start, end, objects)
    if cover:
        result = replace(result, cover=cover)
    _require_sight(state, encounter, start, end, rules.sight_blocked_by)
    return result


def within_reach(
    profile: AttackRange, cell_feet: int | None, start: tuple[int, int], end: tuple[int, int]
) -> bool:
    """Whether two cells are within an attack's melee reach, without measuring its bands. A
    reach of None means one cell, and a rule set without a grid has no distance to check."""
    if cell_feet is None:
        return True
    cells = max(abs(end[0] - start[0]), abs(end[1] - start[1]))
    reach_cells = 1 if profile.reach is None else max(1, ceil(profile.reach / cell_feet))
    return cells <= reach_cells


def _band_for(
    profile: AttackRange, feet: int, band: str, attacker: Character, target: Character
) -> str:
    """The range band a ranged attack falls in, refusing when the target is beyond every band or
    the caller named a band that does not fit. A band with no limit fits any distance."""
    ordered = _bands_in_order(profile.bands)
    if not ordered:
        reach = "one cell" if profile.reach is None else f"{profile.reach} feet"
        raise InvalidInput(
            f"{target.name} is {feet} feet away, beyond {attacker.name}'s melee reach of "
            f"{reach}; move within reach with place_participant first"
        )
    if band:
        wanted = band.strip().casefold()
        if wanted not in profile.bands:
            raise InvalidInput(
                f"{attacker.name}'s attack has no range band {band!r}; {_band_text(profile.bands)}"
            )
        maximum = profile.bands[wanted]
        if maximum is not None and feet > maximum:
            farther = next((name for name, limit in ordered if limit is None or limit >= feet), "")
            hint = f"; use the {farther} band" if farther else "; move closer first"
            raise InvalidInput(
                f"{target.name} is {feet} feet away, beyond the {wanted} band of {maximum} feet"
                f"{hint}"
            )
        return wanted
    for name, maximum in ordered:
        if maximum is None or feet <= maximum:
            return name
    farthest_name, farthest = ordered[-1]
    raise InvalidInput(
        f"{target.name} is {feet} feet away, beyond {attacker.name}'s {farthest_name} range of "
        f"{farthest} feet; move closer with place_participant first"
    )


def _bands_in_order(bands: Mapping[str, int | None]) -> list[tuple[str, int | None]]:
    """The bands from shortest to longest, with a band that has no limit last."""
    return sorted(bands.items(), key=lambda item: (item[1] is None, item[1] or 0))


def _band_text(bands: Mapping[str, int | None]) -> str:
    return ", ".join(
        f"{name} up to {feet} feet" if feet is not None else f"{name} with no limit"
        for name, feet in _bands_in_order(bands)
    )


def _combine_modes(first: str, second: str) -> str:
    """Combine two sources of advantage and disadvantage, which cancel each other."""
    modes = {first, second} - {"", "normal"}
    if "advantage" in modes and "disadvantage" in modes:
        return "normal"
    return "advantage" if "advantage" in modes else "disadvantage" if modes else "normal"


def _enemy_within_reach(
    state: CampaignState,
    encounter: Encounter,
    attacker: Character,
    target: Character,
    start: tuple[int, int],
) -> bool:
    """Whether an enemy other than the target stands in a cell next to the attacker."""
    own_side = encounter.sides.get(name_key(attacker.name), "")
    for name, cell in encounter.cells.items():
        if name == name_key(target.name):
            continue
        other = state.characters.get(name)
        if other is None or other.defeated or other.dead:
            continue
        if encounter.sides.get(name, own_side) == own_side:
            continue
        if max(abs(cell[0] - start[0]), abs(cell[1] - start[1])) <= 1:
            return True
    return False


def _cover(
    state: CampaignState,
    encounter: Encounter,
    start: tuple[int, int],
    end: tuple[int, int],
    objects: Mapping[str, EncounterObject] | None,
) -> int:
    """The best cover between two cells: half cover is 2 and three-quarters is 5. The target's
    own cell counts, and an object in the attacker's cell never protects the target."""
    entry = _map_named(state, encounter)
    if entry is None or objects is None:
        return 0
    best = 0
    for cell in [end, *_line_cells(start, end)]:
        mark = entry.marks.get(cell)
        if mark is None or not mark.object:
            continue
        found = objects.get(mark.object)
        if found is not None:
            best = max(best, found.cover)
    return best



# How far from the attacker a cleared line is searched for the hint in a sight refusal.
SIGHT_HINT_CELLS = 3


def _require_sight(
    state: CampaignState,
    encounter: Encounter,
    start: tuple[int, int],
    end: tuple[int, int],
    blockers: frozenset[str],
) -> None:
    """Refuse an attack when an intermediate cell holds a sight-blocking object. The refusal
    names where the line runs and a nearby cell with a clear line, so the GM can move the
    attacker instead of trying the same shot again."""
    if not blockers:
        return
    entry = _map_named(state, encounter)
    if entry is None:
        return
    for column, row in _line_cells(start, end):
        mark = entry.marks.get((column, row))
        if mark is not None and mark.object in blockers:
            name = mark.object.replace("-", " ")
            hint = _clear_line_hint(entry, encounter, start, end, blockers)
            raise InvalidInput(
                f"the {name} at column {column}, row {row} blocks the line of sight from "
                f"column {start[0]}, row {start[1]} to column {end[0]}, row {end[1]}; move "
                f"around it with place_participant first{hint}"
            )


def _clear_line_hint(
    entry: EncounterMap,
    encounter: Encounter,
    start: tuple[int, int],
    end: tuple[int, int],
    blockers: frozenset[str],
) -> str:
    """A short hint naming up to two cells near the attacker with a clear line to the target.
    The nearest candidates come first; occupied cells, cells holding a sight blocker, and the
    cells themselves are skipped, so the suggestion is a place the attacker can stand."""
    occupied = set(encounter.cells.values())
    candidates: list[tuple[int, int, int]] = []
    for column in range(
        max(0, start[0] - SIGHT_HINT_CELLS), min(entry.columns, start[0] + SIGHT_HINT_CELLS + 1)
    ):
        for row in range(
            max(0, start[1] - SIGHT_HINT_CELLS), min(entry.rows, start[1] + SIGHT_HINT_CELLS + 1)
        ):
            cell = (column, row)
            if cell == start or cell == end or cell in occupied:
                continue
            mark = entry.marks.get(cell)
            if mark is not None and mark.object in blockers:
                continue
            if any(
                (other := entry.marks.get((block_column, block_row))) is not None
                and other.object in blockers
                for block_column, block_row in _line_cells(cell, end)
            ):
                continue
            distance = max(abs(column - start[0]), abs(row - start[1]))
            candidates.append((distance, column, row))
    if not candidates:
        return ""
    candidates.sort()
    places = " or ".join(f"column {column}, row {row}" for _, column, row in candidates[:2])
    return f"; the line is clear from {places}"


def _line_cells(start: tuple[int, int], end: tuple[int, int]) -> list[tuple[int, int]]:
    """The cells a straight line crosses between two cells, excluding both ends. A diagonal step
    also passes between its two side cells, so either of those can block the line."""
    x, y = start
    x1, y1 = end
    dx, dy = abs(x1 - x), abs(y1 - y)
    step_x = 1 if x < x1 else -1
    step_y = 1 if y < y1 else -1
    error = dx - dy
    cells: list[tuple[int, int]] = []
    while (x, y) != (x1, y1):
        double = error * 2
        diagonal = double > -dy and double < dx
        if diagonal:
            # The line squeezes between the two side cells; a blocker on either side of the
            # corner blocks it.
            cells.append((x + step_x, y))
            cells.append((x, y + step_y))
            x += step_x
            y += step_y
            error += dx - dy
        elif double > -dy:
            x += step_x
            error -= dy
        else:
            y += step_y
            error += dx
        if (x, y) != (x1, y1):
            cells.append((x, y))
    return list(dict.fromkeys(cell for cell in cells if cell not in (start, end)))
