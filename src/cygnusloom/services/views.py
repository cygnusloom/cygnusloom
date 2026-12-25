"""Read-only views of a campaign: the player's scene and map, statblocks, and turn orientation.

Every function here folds the state it is given into text or view records. Nothing writes events,
opens a session, or changes the state. The world tools import these functions to answer reads.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from cygnusloom.content.character import (
    CampaignSpec,
    CharacterSpec,
    Feature,
    ItemTemplate,
    Sheet,
    always_prepared_spells,
    choice_value_name,
    describe,
    reaction_effect_text,
    starting_party_size,
)
from cygnusloom.content.library import (
    ClockRules,
    CombatRules,
    ConditionRules,
    CounterRules,
    EncounterGrid,
    EncounterObject,
    EncounterTerrain,
    Hooks,
    HousekeepingRules,
    InventoryRules,
    LevelProgress,
    LevelUpRules,
    MonsterTemplate,
    QuickActionRules,
    RelationRules,
    RoadKind,
    Species,
    TallyRules,
    ThreatDefinition,
    WorldTerrain,
)
from cygnusloom.services import custom_features, encounters
from cygnusloom.services import experience as experience_service
from cygnusloom.services import housekeeping as housekeeping_service
from cygnusloom.services import inventory as inventory_service
from cygnusloom.services import quick_actions as quick_actions_service
from cygnusloom.services import vehicles as vehicles_service
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.conditions import active_conditions
from cygnusloom.services.events import (
    NPC_KIND,
    PC_KIND,
    CampaignState,
    Character,
    Place,
    Region,
    Road,
    WorldMapStyle,
    WorldObject,
    current,
    defeat_status,
    hit_points,
    name_key,
    same_item_name,
)
from cygnusloom.services.geometry import contains, representative_point, signed_area
from cygnusloom.services.hooks import HookContext, call_hook
from cygnusloom.services.improvements import improvement_view
from cygnusloom.services.objects import visible_objects
from cygnusloom.services.peoples import MIXED_PEOPLES
from cygnusloom.services.quick_icons import feature_icon, keyword_icon
from cygnusloom.services.state import (
    CampaignClock,
    Item,
    SiteImprovement,
    Threat,
    Vehicle,
    alias_key,
    token_icon,
)
from cygnusloom.web.icons import item_icon_id

# The map always shows at least this many kilometers from its center, and leaves a margin.
MIN_MAP_RADIUS_KM = 1.0
MAP_MARGIN = 1.1
# A road is on the player's map once a discovered place stands this close to it, so a road the
# party has heard about appears with the places along it.
ROAD_KNOWN_KM = 0.5


@dataclass(frozen=True)
class KnownNpcView:
    """An NPC the player has met, as the player knows them: the details seen at the meeting, the
    relationship the story has revealed, and where the player last knew them to be."""

    name: str
    description: str
    personality: str
    accent: str
    quirks: tuple[str, ...]
    pronouns: str | None
    relationship: str
    # The rule set's named link, such as "Friend", when the player character holds one.
    relation: str
    # The place the player last knew the NPC to be, or None when the player does not know.
    location: str | None
    # The NPC is at the player character's location now.
    here: bool
    dead: bool
    # Dead, or an ordinary NPC the rule set's defeat leaves dead in the fiction. An important
    # NPC is only mortally wounded by a defeat, so it stays among the living until it dies.
    fallen: bool = False
    # The short player-facing summary of what the player knows of the NPC.
    summary: str = ""
    # The bestiary statblock the NPC was built from, and its compendium entry when one exists.
    creature: str = ""
    creature_entry: str = ""


@dataclass(frozen=True)
class JournalEntryView:
    """One passage of the journal, oldest entries first. `day` is None for unheaded text before
    the first 'Day N:' heading."""

    day: int | None
    text: str


_DAY_HEADING = re.compile(r"^[ \t]*Day\s+(\d+)\s*:\s*", re.IGNORECASE | re.MULTILINE)


def journal_entries(text: str) -> tuple[JournalEntryView, ...]:
    """Split the journal into its day passages, oldest first. Each 'Day N:' heading begins a
    passage; unheaded text before the first heading is kept as an opening entry."""
    source = (text or "").strip()
    if not source:
        return ()
    headings = list(_DAY_HEADING.finditer(source))
    if not headings:
        return (JournalEntryView(day=None, text=source),)
    entries: list[JournalEntryView] = []
    opening = source[: headings[0].start()].strip()
    if opening:
        entries.append(JournalEntryView(day=None, text=opening))
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(source)
        entries.append(
            JournalEntryView(day=int(heading.group(1)), text=source[heading.end() : end].strip())
        )
    return tuple(entries)


@dataclass(frozen=True)
class StorylineView:
    """One storyline on the player-facing Story page. Only the name, summary, and resolution are
    shown; the GM's private plot, cast, places, objects, and notes stay hidden."""

    name: str
    summary: str
    active: bool
    focused: bool
    resolved: bool = False
    resolution: str = ""


@dataclass(frozen=True)
class StoryView:
    """The player-facing Story page: every storyline, focused first, then the other active
    threads, then deactivated ones, and concluded threads in their own resolved section."""

    storylines: tuple[StorylineView, ...] = ()
    resolved: tuple[StorylineView, ...] = ()


@dataclass(frozen=True)
class FeatureLink:
    """A feature the player character has, and its compendium entry when one exists."""

    id: str
    name: str
    entry: str = ""
    # The values the feature's choices took, such as the weapons a Weapon Mastery covers.
    detail: str = ""


@dataclass(frozen=True)
class ReactionLink:
    """A limited reaction the player character has, with what recharges it and how much of its
    use is left."""

    feature: str
    name: str
    text: str
    uses: int
    used: int
    reset: str

    @property
    def ready(self) -> bool:
        return self.used < self.uses


@dataclass(frozen=True)
class SheetStat:
    """One score on the compact character sheet, with its modifier when the rule set has bands."""

    name: str
    value: int
    modifier: int | None = None


@dataclass(frozen=True)
class SheetSkill:
    """One trained skill, with its level and compendium entry."""

    name: str
    level: int
    expertise: bool = False
    entry: str = ""
    icon: str = ""


@dataclass(frozen=True)
class SheetResource:
    """One resource counter worth showing on the sheet."""

    label: str
    value: int
    entry: str = ""
    icon: str = ""


@dataclass(frozen=True)
class ResourcePool:
    """A spendable pool shown in the resource bar above the message box: spell slots and
    class resources such as Lay On Hands. `left` is how much remains and `maximum` is what a
    full pool holds."""

    id: str
    label: str
    left: int
    maximum: int
    # "slot" draws pips; "pool" shows a numeric left/maximum count.
    kind: str = "pool"
    # The short tag beside a spell slot's pips, such as "1st" or "Pact".
    short: str = ""
    icon: str = ""
    # The sentence the resource dialog shows under its title.
    description: str = ""
    # True when an action in the palette already carries this pool's count, so the resource
    # bar does not need to repeat it.
    in_actions: bool = False

    @property
    def spent(self) -> bool:
        return self.left <= 0


@dataclass(frozen=True)
class SheetFeature:
    """A feature on the sheet, with the action or resource that uses it."""

    name: str
    entry: str = ""
    cost: str = ""
    # The values the feature's choices took, such as the weapons a Weapon Mastery covers.
    detail: str = ""
    icon: str = ""


@dataclass(frozen=True)
class SheetSpell:
    """A spell known or prepared, with the slot level it uses."""

    name: str
    level: int
    entry: str = ""
    prepared: bool = False
    icon: str = ""
    id: str = ""


@dataclass(frozen=True)
class SheetSpellGroup:
    """Spells of one slot level, and the slots the character has at that level."""

    label: str
    slots: int | None = None
    spells: tuple[SheetSpell, ...] = ()


@dataclass(frozen=True)
class QuickAction:
    """One action in the palette and on the pinned bar. Tapping it inserts `text` at the
    cursor; `caret` is where the caret lands afterwards, counted from the end of the inserted
    text."""

    id: str
    label: str
    text: str
    icon: str
    caret: int = 0
    # The action's place in the rule set's default order, before recent use reorders the list.
    order: int = 0
    # The one-to-three-letter tag used in the compact hotbar pill.
    short: str = ""
    # "weapons", "spells", "abilities", "items", or "say", for the palette groups.
    group: str = ""
    # A short line under the action's name in the palette, such as "Level 1 spell".
    meta: str = ""
    # The resource pool this action spends, when it has one, so the palette and pinned bar can
    # show pips or left/maximum beside it.
    resource_id: str = ""
    resource_left: int | None = None
    resource_max: int | None = None
    resource_kind: str = ""
    resource_label: str = ""
    pinned: bool = False


@dataclass(frozen=True)
class QuickActionContext:
    """How a rule set's quick-action strip is built: its wording, whether the game has
    unarmed attacks, whether leveled spells must be prepared, and the icons item kinds show."""

    rules: QuickActionRules = field(default_factory=QuickActionRules)
    unarmed: bool = False
    prepared_magic: bool = False
    item_kind_icons: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CharacterSheetView:
    """A character sheet the player can read: their own, or a hireling they play for."""

    name: str
    pronouns: str
    description: str
    sheet: list[str]
    # The character's current and maximum hit points, when the rule set has an HP stat.
    hp: int | None = None
    hp_max: int | None = None
    # The character's harm counter, when the rule set has one: its current value, its
    # maximum, and the values at which its thresholds fire.
    harm: int | None = None
    harm_max: int | None = None
    harm_thresholds: tuple[int, ...] = ()
    # The character's armor class, when the rule set tracks defense as a target number.
    defense: int | None = None
    abilities: tuple[FeatureLink, ...] = ()
    # The spells the character prepared for the day, when the rule set marks them.
    prepared: tuple[FeatureLink, ...] = ()
    reactions: tuple[ReactionLink, ...] = ()
    dead: bool = False
    location: str = ""
    employer: str = ""
    # How the hireling is paid, such as "3 silver a day". Empty for a player character.
    wage: str = ""
    sheet_links: Mapping[str, str] = field(default_factory=dict)
    # The sheet's compact sections, parsed from the same lines the sheet text uses.
    identity: tuple[tuple[str, str], ...] = ()
    # The short role above the name, such as "Dwarf Cleric 3", and the traits beside it.
    role: str = ""
    traits: tuple[tuple[str, str], ...] = ()
    # Long identity and color, such as appearance and biography, folded into About.
    flavor: tuple[tuple[str, str], ...] = ()
    stats: tuple[SheetStat, ...] = ()
    skills: tuple[SheetSkill, ...] = ()
    resources: tuple[SheetResource, ...] = ()
    active_features: tuple[SheetFeature, ...] = ()
    passive_features: tuple[SheetFeature, ...] = ()
    spell_groups: tuple[SheetSpellGroup, ...] = ()
    tools: tuple[str, ...] = ()
    conditions: str = ""
    notes: tuple[str, ...] = ()
    # Every action this character can take, ordered recently used first. Kept for callers that
    # want one flat list; the palette renders action_groups and the pinned bar pinned_actions.
    quick_actions: tuple[QuickAction, ...] = ()
    # The action palette grouped for reading, in a fixed order with empty groups left out.
    action_groups: tuple[tuple[str, tuple[QuickAction, ...]], ...] = ()
    # The actions pinned to the action bar, in the order pinned.
    pinned_actions: tuple[QuickAction, ...] = ()
    # Every spendable resource pool, slots first. Pools whose count is already shown by a
    # palette action are marked in_actions and left out of the inline resource bar.
    resource_pools: tuple[ResourcePool, ...] = ()

    @property
    def hp_percent(self) -> int:
        """How full the hit-point bar is, clamped to the bar's range."""
        if self.hp is None or not self.hp_max:
            return 0
        return max(0, min(100, round(self.hp * 100 / self.hp_max)))


@dataclass(frozen=True)
class SceneActorView:
    """One actor chip in the scene bar: their health, order in an encounter, and whether
    they are acting now. `statblock` names the actor for the statblock dialog."""

    name: str
    label: str
    icon: str
    kind: str
    hp: int | None = None
    hp_max: int | None = None
    harm: int | None = None
    harm_max: int | None = None
    dead: bool = False
    defeated: bool = False
    # The actor's place in the encounter order, or None outside an encounter.
    order: int | None = None
    acting: bool = False

    @property
    def hp_percent(self) -> int:
        if self.hp is None or not self.hp_max:
            return 0
        return max(0, min(100, round(self.hp * 100 / self.hp_max)))

    @property
    def low(self) -> bool:
        return (
            self.hp is not None
            and self.hp_max is not None
            and self.hp_max > 0
            and (self.hp * 2 <= self.hp_max)
        )


@dataclass(frozen=True)
class SceneBarView:
    """The top bar over the map and transcript: the campaign, the location, and the party and
    others in the scene. In an encounter the actors follow initiative order and the actor
    whose turn it is is marked."""

    campaign_name: str
    location_name: str = ""
    location_icon: str = ""
    in_encounter: bool = False
    round: int = 0
    party: tuple[SceneActorView, ...] = ()
    others: tuple[SceneActorView, ...] = ()
    actors: tuple[SceneActorView, ...] = ()


@dataclass(frozen=True)
class SceneView:
    """What the player may see: the player character, the place they are in, the NPCs there, the
    player character's statblock, the journal, and everyone the player has met."""

    pc: Character | None
    location: Place | None
    npcs: list[Character]
    sheet: list[str]
    journal: str = ""
    journal_entries: tuple[JournalEntryView, ...] = ()
    # The player character's inventory, and the inventory of every hireling the player plays
    # for. Both are None or empty when the rule set has no inventory.
    inventory: CharacterInventoryView | None = None
    hireling_inventories: tuple[CharacterInventoryView, ...] = ()
    hirelings: tuple[Character, ...] = ()
    objects: tuple[WorldObject, ...] = ()
    known: tuple[KnownNpcView, ...] = ()
    abilities: tuple[FeatureLink, ...] = ()
    reactions: tuple[ReactionLink, ...] = ()
    location_entry: str = ""
    # Names printed on the sheet -> compendium entry id, so a sheet line can link its references.
    sheet_links: Mapping[str, str] = field(default_factory=dict)
    # The player character's own sheet, and the sheets of every hireling the player plays for.
    pc_sheet: CharacterSheetView | None = None
    hireling_sheets: tuple[CharacterSheetView, ...] = ()
    # The controlled hireling whose encounter turn is running, if any. The Character and
    # Inventory panels open on that hireling's tab instead of the player character's.
    acting_hireling: str = ""
    # Whether an encounter is running and who is acting in it, so the quick-action strip
    # follows the turn and stays away when an NPC or another player acts.
    in_encounter: bool = False
    encounter_acting: str = ""
    # Campaign progress clocks, vehicles, and shelter improvements, when the rule set or the
    # campaign has them. Hidden entries stay out of the player's view.
    clocks: tuple[CampaignClock, ...] = ()
    # Visible single monsters at the player's place, shown and opened like any other monster.
    # A threat big enough to be a scale of its own is a token on the world map instead.
    threats_here: tuple[Threat, ...] = ()
    vehicles: tuple[Vehicle, ...] = ()
    improvements: tuple[SiteImprovement, ...] = ()
    # The vehicles laid out as slot tiles, the one the player is with first.
    vehicle_panels: tuple[VehiclePanel, ...] = ()

    @property
    def pack(self) -> PackView | None:
        """The player character's carried items, when the rule set has an inventory."""
        return self.inventory.pack if self.inventory is not None else None

    @property
    def currency(self) -> tuple[CurrencyView, ...]:
        """The coins the player character carries."""
        return self.inventory.currency if self.inventory is not None else ()

    @property
    def action_sheet(self) -> CharacterSheetView | None:
        """The sheet whose turn it is, or the player character's in normal play. Between
        turns, or while someone this player does not control acts, there is no sheet."""
        if self.acting_hireling:
            acting = name_key(self.acting_hireling)
            for sheet in self.hireling_sheets:
                if name_key(sheet.name) == acting:
                    return sheet
        if self.in_encounter:
            pc = self.pc_sheet
            if (
                pc is not None
                and self.encounter_acting
                and name_key(self.encounter_acting) == name_key(pc.name)
            ):
                return pc
            return None
        return self.pc_sheet

    @property
    def action_inventory(self) -> CharacterInventoryView | None:
        """The pack of the character whose turn it is, or the player's outside encounters."""
        if self.acting_hireling:
            acting = name_key(self.acting_hireling)
            for inventory in self.hireling_inventories:
                if name_key(inventory.name) == acting:
                    return inventory
            return None
        if self.action_sheet is None:
            return None
        return self.inventory


@dataclass(frozen=True)
class VehicleSlotTile:
    """One cell of a vehicle's space: either a fitting or an empty slot. A fitting that takes
    several slots shows its name on the first cell and a continuation on the rest."""

    kind: str
    filled: bool = False
    name: str = ""
    icon: str = ""
    detail: str = ""
    continued: bool = False
    custom: bool = False


@dataclass(frozen=True)
class VehicleSlotGroup:
    """One kind of space off the vehicle's outline, drawn as a row of tiles: the roof, or
    space a fitting added beyond the outline."""

    id: str
    name: str
    icon: str
    description: str
    capacity: int
    used: int
    tiles: tuple[VehicleSlotTile, ...]

    @property
    def free(self) -> int:
        return max(0, self.capacity - self.used)


@dataclass(frozen=True)
class VehicleCell:
    """One grid cell of a vehicle: a fixed part such as a wheel, a fitting, or an empty slot."""

    kind: str
    fixed: bool = False
    label: str = ""
    icon: str = ""
    detail: str = ""
    filled: bool = False
    continued: bool = False
    custom: bool = False


@dataclass(frozen=True)
class VehiclePanel:
    """A vehicle as the player sees it: its outline drawn as a grid of parts and slots, with
    the fittings that fill them, plus the space that sits off the outline such as the roof."""

    ref: str
    name: str
    definition: str
    icon: str
    description: str
    speed: str
    handling: int
    armor: int
    condition: int
    condition_max: int
    fuel: int
    fuel_capacity: int
    seats: int
    cargo: int
    noise: int
    location: str
    here: bool
    notes: tuple[str, ...]
    # The outline, front row first. A None cell is open space outside the vehicle.
    rows: tuple[tuple[VehicleCell | None, ...], ...]
    columns: int
    strips: tuple[VehicleSlotGroup, ...]
    fittings: tuple[dict[str, Any], ...]
    # What is wrong with the vehicle, each fault with the cost it carries.
    faults: tuple[dict[str, Any], ...] = ()
    defense: int = 0
    security: int = 0
    comfort: int = 0
    storage: int = 0


# How a fixed part of the outline is drawn. A part is always there and takes no slot.
VEHICLE_PART_ICONS = {
    "wheel": "wheel",
    "frame": "barricade",
    "seat": "chair",
    "engine": "generator",
    "windshield": "window",
}
VEHICLE_PART_LABELS = {
    "wheel": "Wheel",
    "frame": "Frame",
    "seat": "Seat",
    "engine": "Engine",
    "windshield": "Windscreen",
}


def _default_outline(
    capacity: Mapping[str, Mapping[str, int]],
) -> tuple[tuple[str | None, ...], ...]:
    """A plain outline for a vehicle whose definition gives none: one row per slot kind, as wide
    as the roomiest kind. It keeps a third-party vehicle drawable without a hand-made shape."""
    kinds = [(kind, int(entry.get("capacity", 0))) for kind, entry in capacity.items()]
    kinds = [(kind, count) for kind, count in kinds if count > 0]
    if not kinds:
        return ()
    width = max(count for _, count in kinds)
    return tuple(
        tuple(kind if index < count else None for index in range(width)) for kind, count in kinds
    )


def _vehicle_fittings(state: CampaignState, vehicle: Any) -> list[Any]:
    """This vehicle's fittings, in the order they fill its space."""
    key = alias_key(vehicle.name)
    return sorted(
        (
            improvement
            for improvement in state.improvements.values()
            if improvement.owner_kind == "vehicle" and alias_key(improvement.site) == key
        ),
        key=lambda improvement: improvement.name.casefold(),
    )


def _fitting_look(improvement: Any, definitions: Mapping[str, Any]) -> tuple[str, str]:
    """A fitting's icon and the line under its name on a tile."""
    found = definitions.get(improvement.improvement)
    icon = found.icon if found is not None and found.icon else ""
    if not icon and improvement.custom:
        icon = "workshop"
    detail = "complete" if improvement.completed else f"{improvement.progress}/{improvement.target}"
    return icon, detail


def _fit_tiles(
    state: CampaignState,
    vehicle: Any,
    layout: tuple[tuple[str | None, ...], ...],
    capacity: Mapping[str, Mapping[str, int]],
    definitions: Mapping[str, Any],
    slot_kinds: Mapping[str, Any],
) -> tuple[tuple[tuple[VehicleCell | None, ...], ...], int, tuple[VehicleSlotGroup, ...]]:
    """Lay the vehicle's fittings into its outline, front row first, and collect the space that
    has no place on the outline into strips. A fitting that needs more room than the outline
    shows carries on into its strip. `capacity` is the total and used space per slot kind, and
    `slot_kinds` names each kind for a strip."""
    fittings = _vehicle_fittings(state, vehicle)
    columns = max((len(row) for row in layout), default=0)
    # Where each kind can be fitted on the outline, in reading order.
    places: dict[str, list[tuple[int, int]]] = {}
    for row_index, row in enumerate(layout):
        for column_index, cell in enumerate(row):
            if cell is not None and cell in capacity:
                places.setdefault(cell, []).append((row_index, column_index))
    # The outline has this many cells of each kind; capacity beyond that is drawn as a strip.
    outline = {kind: len(spots) for kind, spots in places.items()}
    filled: dict[tuple[int, int], VehicleCell] = {}
    poured: dict[str, list[VehicleSlotTile]] = {}
    for improvement in fittings:
        if not improvement.slot:
            continue
        icon, detail = _fitting_look(improvement, definitions)
        spots = places.get(improvement.slot, [])
        for index in range(max(1, improvement.slots)):
            if spots:
                position = spots.pop(0)
                filled[position] = VehicleCell(
                    kind=improvement.slot,
                    label=improvement.name,
                    icon=icon,
                    detail=detail,
                    filled=True,
                    continued=index > 0,
                    custom=improvement.custom,
                )
            else:
                poured.setdefault(improvement.slot, []).append(
                    VehicleSlotTile(
                        kind=improvement.slot,
                        filled=True,
                        name=improvement.name,
                        icon=icon,
                        detail=detail,
                        continued=index > 0,
                        custom=improvement.custom,
                    )
                )
    rows: list[tuple[VehicleCell | None, ...]] = []
    for row_index, row in enumerate(layout):
        cells: list[VehicleCell | None] = []
        for column_index, cell in enumerate(row):
            if cell is None:
                cells.append(None)
            elif cell not in capacity:
                cells.append(
                    VehicleCell(
                        kind=cell,
                        fixed=True,
                        label=VEHICLE_PART_LABELS.get(cell, cell.replace("-", " ").title()),
                        icon=VEHICLE_PART_ICONS.get(cell, ""),
                    )
                )
            else:
                kind_definition = slot_kinds.get(cell)
                cells.append(
                    filled.get(
                        (row_index, column_index),
                        VehicleCell(
                            kind=cell,
                            label=(
                                kind_definition.name
                                if kind_definition is not None
                                else cell.replace("-", " ").title()
                            ),
                            icon=(kind_definition.icon if kind_definition is not None else ""),
                        ),
                    )
                )
        rows.append(tuple(cells))
    strips: list[VehicleSlotGroup] = []
    for kind, entry in capacity.items():
        spare = max(0, int(entry.get("capacity", 0)) - outline.get(kind, 0))
        tiles = poured.get(kind, [])
        if spare == 0 and not tiles:
            continue
        kind_definition = slot_kinds.get(kind)
        while len(tiles) < spare:
            tiles.append(VehicleSlotTile(kind=kind))
        strips.append(
            VehicleSlotGroup(
                id=kind,
                name=(
                    kind_definition.name
                    if kind_definition is not None
                    else kind.replace("-", " ").title()
                ),
                icon=kind_definition.icon
                if kind_definition is not None and kind_definition.icon
                else "",
                description=kind_definition.description if kind_definition is not None else "",
                capacity=int(entry.get("capacity", 0)),
                used=int(entry.get("used", 0)),
                tiles=tuple(tiles),
            )
        )
    return tuple(rows), columns, tuple(strips)


def _fitted_total(
    state: CampaignState,
    vehicle: Any,
    definitions: Mapping[str, Any],
    field: str,
) -> int:
    """The total of one stat, such as defense, that a vehicle's finished fittings grant."""
    return sum(
        int(getattr(definitions.get(improvement.improvement), field, 0) or 0)
        for improvement in _vehicle_fittings(state, vehicle)
        if improvement.completed and improvement.improvement in definitions
    )


def vehicle_panels(
    state: CampaignState,
    slots: Mapping[str, Any] | None = None,
    improvements: Mapping[str, Any] | None = None,
    pc_location: str | None = None,
    vehicles: Mapping[str, Any] | None = None,
    faults: Mapping[str, Any] | None = None,
) -> tuple[VehiclePanel, ...]:
    """Every party vehicle, the one the player is with first, with its outline drawn as a grid
    of parts and slots. `slots` are the rule set's vehicle slot kinds; `improvements` its
    definitions, used for a fitting's icon; `vehicles` its vehicle definitions for the outline."""
    if not state.vehicles:
        return []
    definitions = improvements or {}
    vehicle_definitions = vehicles or {}
    fault_definitions = faults or {}
    slot_kinds = slots or {}
    here = name_key(pc_location) if pc_location else ""
    ordered = sorted(
        state.vehicles.values(),
        key=lambda v: (name_key(v.location) != here if here else False, v.name.casefold()),
    )
    panels: list[VehiclePanel] = []
    for vehicle in ordered:
        definition = vehicle_definitions.get(vehicle.definition)
        layout = definition.layout if definition is not None and definition.layout else ()
        capacity = vehicles_service.slot_layout(state, vehicle)
        if not layout:
            layout = _default_outline(capacity)
        rows, columns, strips = _fit_tiles(
            state, vehicle, layout, capacity, definitions, slot_kinds
        )
        panels.append(
            VehiclePanel(
                ref=vehicle.ref,
                name=vehicle.name,
                definition=vehicle.definition,
                icon=(definition.icon if definition is not None and definition.icon else ""),
                description=vehicle.description,
                speed=vehicle.speed,
                handling=vehicle.handling,
                armor=vehicle.armor,
                condition=vehicle.condition,
                condition_max=vehicle.condition_max,
                fuel=vehicle.fuel,
                fuel_capacity=vehicles_service.fuel_capacity(state, vehicle),
                seats=vehicle.seats,
                cargo=vehicle.cargo,
                noise=vehicle.noise,
                location=vehicle.location,
                here=bool(here and name_key(vehicle.location) == here),
                notes=tuple(vehicle.notes),
                rows=rows,
                columns=columns,
                strips=strips,
                fittings=tuple(
                    improvement_view(improvement)
                    for improvement in _vehicle_fittings(state, vehicle)
                ),
                faults=tuple(
                    {
                        "id": fault.id,
                        "name": fault.name,
                        "detail": fault.detail,
                        "blocks_travel": fault.blocks_travel,
                        "effect": _fault_effect(fault),
                        "part": (
                            fault_definitions[fault.id].part
                            if fault.id in fault_definitions
                            else ""
                        ),
                    }
                    for fault in vehicle.faults
                ),
                defense=_fitted_total(state, vehicle, definitions, "defense"),
                security=_fitted_total(state, vehicle, definitions, "security"),
                comfort=_fitted_total(state, vehicle, definitions, "comfort"),
                storage=_fitted_total(state, vehicle, definitions, "storage"),
            )
        )
    return tuple(panels)


@dataclass(frozen=True)
class PackItem:
    """One item a character carries, as the player sees it."""

    name: str
    size: str
    slots: int
    uses: int
    max_uses: int
    kind: str
    text: str
    damage: str = ""
    ready: bool = True
    equipped: str = ""
    entry: str = ""
    # A firearm's loaded rounds, magazine capacity, and caliber.
    loaded: int = 0
    capacity: int = 0
    caliber: str = ""
    # The item's condition, such as serviceable, worn, or broken.
    condition: str = "serviceable"
    # The carried item's own icon, when its feature definition names one. Templates fall back to
    # the icon of the item's kind or damage.
    icon: str = ""
    # The item's stable reference handle, so a card can open the exact carried item's details.
    ref: str = ""


@dataclass(frozen=True)
class PackStack:
    """Identical carried items shown as one card. `slots` is the stack's total slot cost."""

    item: PackItem
    count: int
    slots: int


@dataclass(frozen=True)
class PackGroup:
    """One card section of a pack, such as Weapons or Consumables."""

    id: str
    label: str
    singular: str
    stacks: tuple[PackStack, ...]
    item_count: int
    slots: int


@dataclass(frozen=True)
class PackView:
    """One character's items in carried order, with the slots used and the capacity. `tracked`
    is False when the campaign does not enforce inventory space, so the page says the space is
    not tracked instead of showing a limit. `groups` is the same items arranged into the
    readable card sections, with identical items stacked together."""

    items: list[PackItem]
    used: int
    capacity: int
    has_readied: bool = False
    tracked: bool = True
    groups: tuple[PackGroup, ...] = ()
    percent: int = 0
    over_capacity: bool = False


@dataclass(frozen=True)
class CurrencyView:
    """One kind of coin a character carries, such as the rule set's silver or gold."""

    name: str
    amount: int
    icon: str = ""


@dataclass(frozen=True)
class CharacterInventoryView:
    """One character's inventory as the player sees it: the player character's own pack or a
    hireling's, with the coins they carry and the armor they have equipped."""

    name: str
    pack: PackView
    currency: tuple[CurrencyView, ...] = ()
    employer: str = ""
    location: str = ""
    dead: bool = False
    armor: int = 0
    equipped_armor: str = ""
    equipped_shield: str = ""
    defense_tracked: bool = False


@dataclass(frozen=True)
class MapMarker:
    """A token for one place. Left and top are percentages of the map's width and height."""

    name: str
    left: float
    top: float
    here: bool
    icon: str | None = None
    lost: bool = False


@dataclass(frozen=True)
class MapParty:
    """Where the viewing player's character is, as a token the map always draws. The map is
    centered on the party, so the token sits at the board's middle even when the party's place
    has no position of its own. `tip` says who is there and where."""

    name: str
    place: str
    tip: str
    left: float = 50.0
    top: float = 50.0
    icon: str = "pc"


@dataclass(frozen=True)
class MapRegion:
    """An area of ground on the map. Its points are percentages of the map's width and height.
    `name` and `text` are None until the region is known, and `text` is what hovering it shows.
    `pattern` is the id of the texture drawn over its colour, when its kind has one.
    `label_left` and `label_top` place the region's name, once it is known."""

    name: str | None
    text: str | None
    color: str
    points: tuple[tuple[float, float], ...]
    pattern: str | None = None
    label_left: float | None = None
    label_top: float | None = None


@dataclass(frozen=True)
class MapPattern:
    """A texture drawn over a kind of ground. `id` names it in the map's SVG, `shape` is one of
    TERRAIN_PATTERNS, and `ink` colours its marks."""

    id: str
    shape: str
    ink: str


@dataclass(frozen=True)
class MapRoad:
    """A road on the world map, as the player sees it. Its points are percentages of the map's
    width and height. `width` is the line's width in the map's own units, and `label_left` and
    `label_top` place its name at the middle of its length."""

    name: str
    text: str
    color: str
    points: tuple[tuple[float, float], ...]
    width: float = 0.6
    dashed: bool = False
    label_left: float | None = None
    label_top: float | None = None


@dataclass(frozen=True)
class MapThreat:
    """A threat drawn on the world map at the place it occupies. `left` and `top` are percentages
    of the map's width and height, like a marker's, and `tip` is what hovering it says: its kind,
    its magnitude when it is a scale, and where it is from the player."""

    name: str
    left: float
    top: float
    icon: str | None = None
    magnitude: int = 0
    tip: str = ""


@dataclass(frozen=True)
class TimeView:
    """The campaign day, the part of that day, and the hour within the part, shown beside the
    map."""

    day: int
    part: str
    night: bool
    hour: int = 0
    hours_per_part: int = 1


@dataclass(frozen=True)
class MapView:
    """The player's map. Only discovered places appear on it. The map is centered on the player
    character's place, and places with a position are placed on a square sized to fit the farthest
    one. Every discovered place is listed. `where` holds each place's line of location text, and
    `origin` is the percentage position of the true origin, or None when it is off the board.
    """

    radius_km: float
    markers: list[MapMarker]
    places: list[Place]
    where: dict[str, str] = field(default_factory=dict)
    origin: tuple[float, float] | None = None
    regions: list[MapRegion] = field(default_factory=list)
    roads: list[MapRoad] = field(default_factory=list)
    patterns: list[MapPattern] = field(default_factory=list)
    style: WorldMapStyle = field(default_factory=WorldMapStyle)
    # Threats big enough to be a scale of their own, such as a horde, drawn at the place they
    # hold, farthest first so the nearest draws on top.
    threats: list[MapThreat] = field(default_factory=list)
    # The viewing player's own token, always drawn so the map answers "where am I?" even when
    # the party's place has no position on the chart.
    party: MapParty | None = None


def get_statblock(
    state: CampaignState,
    name: str,
    spec: CharacterSpec,
    combat: CombatRules | None = None,
    conditions: Mapping[str, ConditionRules] | None = None,
    inventory: InventoryRules | None = None,
    hooks: Hooks | None = None,
    counters: Mapping[str, CounterRules] | None = None,
    track_inventory: bool = True,
    currency: str = "",
    monsters: Mapping[str, MonsterTemplate] | None = None,
    *,
    include_description: bool = True,
    include_fields: bool = True,
) -> dict[str, Any]:
    """A character's stats, template, features, and fields, one line each. Works for the player
    character and for NPCs. With a rule set's `combat`, the armor, attacks, harm, and status follow;
    `monsters` adds how many attacks a matching statblock makes in one attack action. With its
    `conditions`, `inventory`, `hooks`, and `counters`, the conditions, injuries, hooks-driven
    holds, items, and counter values follow. An NPC's description and fields are GM records that
    may hold secrets, so a player-facing statblock passes `include_description=False` and
    `include_fields=False`."""
    character = _character_named(state, name)
    kind = "player character" if character.kind == PC_KIND else "npc"
    lines = _sheet_text(spec, character, include_fields=include_fields).splitlines()
    if include_description and character.description:
        lines.insert(0, f"Description: {character.description}")
    if character.species:
        lines.insert(0, f"People: {character.species}")
    if combat is not None:
        lines += _combat_lines(character, spec, combat, monsters)
    lines += _status_lines(
        character,
        conditions,
        inventory,
        hooks,
        counters,
        track_inventory,
        currency,
        show_all_counters=character.kind == PC_KIND or character.hireling,
    )
    for key, choices in character.feature_choices.items():
        label = _feature_choice_label(spec, key)
        if not label:
            continue
        names = ", ".join(choice_value_name(spec, value) for value in choices)
        lines.append(f"Feature choice {label}: {names}")
    result = {
        "name": character.name,
        "kind": kind,
        "location": character.location,
        "statblock": lines,
    }
    position = encounters.local_map_position(state, character)
    if position is not None:
        result["position"] = position
    return result


def _feature_choice_label(spec: CharacterSpec, key: str) -> str:
    """A readable label for a `feature:pick` choice key, or "" for a pattern-mode entry that
    only records which ability-score pattern was used."""
    feature_id, _, rest = key.partition(":")
    pick_id, _, suffix = rest.partition(":")
    if suffix == "pattern":
        return ""
    feature = spec.features.get(feature_id)
    if feature is None:
        return key
    pick = next((item for item in feature.picks if item.id == pick_id), None)
    return f"{feature.name} ({pick.label})" if pick is not None else feature.name


def _combat_lines(
    character: Character,
    spec: CharacterSpec,
    combat: CombatRules,
    monsters: Mapping[str, MonsterTemplate] | None = None,
) -> list[str]:
    lines = [f"Armor: {character.armor}"]
    if character.defense_tracked:
        lines.append(
            f"Worn armor: {character.equipped_armor or 'none'}; "
            f"wielded shield: {character.equipped_shield or 'none'}"
        )
    if character.skills:
        lines.append(
            "Skills: "
            + ", ".join(
                f"{spec.skills[skill].name} {value:+d}"
                if skill in spec.skills
                else f"{skill} {value:+d}"
                for skill, value in sorted(character.skills.items())
            )
        )
    template = _monster_template(character, monsters)
    if character.large_group:
        if combat.groups is None:
            lines.append("Large group: a group that attacks with Blast")
        else:
            lines.append(
                "Large group: a group that attacks with Blast and is hit only by "
                f"{combat.groups.incoming_modifier} attacks"
            )
    if character.attacks:
        attacks = ", ".join(
            f"{name} {formula}{_flag_text(character.attack_flags.get(name, ()))}{_shock_text(character, name)}{_reach_text(character, name)}"
            for name, formula in character.attacks.items()
        )
        lines.append(f"Attacks: {attacks}")
        action_count = character.attacks_per_action or (
            template.attacks_per_action if template is not None else 1
        )
        if action_count > 1:
            lines.append(f"Attacks per action: {action_count}")
    if template is not None and template.abilities:
        lines.append(
            "Abilities: "
            + "; ".join(f"{ability.name} — {ability.description}" for ability in template.abilities)
        )
    if any(character.harm.values()):
        harm = ", ".join(
            f"{spec.stats[stat].name if stat in spec.stats else stat.upper()} {amount}"
            for stat, amount in character.harm.items()
            if amount
        )
        lines.append(f"Harm: {harm}")
    if character.defeated:
        lines.append(f"Status: {defeat_status(character, combat.defeat)}")
    elif character.fled:
        lines.append("Status: fled")
    elif character.surrendered:
        lines.append("Status: surrendered")
    elif character.critical_due:
        lines.append("Status: broken, awaiting the GM's decision (resolve_group_break)")
    elif character.save_due is not None:
        lines.append(f"Status: {spec.stats[character.save_due].name} save due")
    return lines


def _monster_template(
    character: Character, monsters: Mapping[str, MonsterTemplate] | None
) -> MonsterTemplate | None:
    """The statblock an NPC was built from, matched by the name it borrows."""
    if not monsters or not character.creature:
        return None
    wanted = name_key(character.creature)
    return next(
        (monster for monster in monsters.values() if name_key(monster.name) == wanted), None
    )


def _shock_text(character: Character, attack: str) -> str:
    """An attack's Shock as a suffix for the record, such as " (Shock 2 / AC 13)", or ""."""
    pair = character.attack_shock.get(attack) or ()
    if len(pair) < 2 or not pair[0]:
        return ""
    return f" (Shock {pair[0]} / AC {pair[1]})"


def _reach_text(character: Character, attack: str) -> str:
    """An attack's reach or ranged bands as a suffix, such as " (reach 10 ft)" or
    " (range 30/60 ft)", or "" when it has neither. A band with no limit reads "unlimited"."""
    parts = []
    reach = character.attack_reach.get(attack)
    if reach:
        parts.append(f"reach {reach} ft")
    bands = character.attack_ranges.get(attack) or {}
    if bands:
        ordered = sorted(bands.items(), key=lambda item: (item[1] is None, item[1] or 0))
        text = "/".join("unlimited" if feet is None else str(feet) for _, feet in ordered)
        limited = all(feet is not None for _, feet in ordered)
        parts.append(f"range {text} ft" if limited else f"range {text}")
    return f" ({'; '.join(parts)})" if parts else ""


def _status_lines(
    character: Character,
    conditions: Mapping[str, ConditionRules] | None,
    inventory: InventoryRules | None,
    hooks: Hooks | None,
    counters: Mapping[str, CounterRules] | None = None,
    track_inventory: bool = True,
    currency: str = "",
    show_all_counters: bool = True,
) -> list[str]:
    """The character's conditions, counters, injuries, the rule set's status lines, and what they carry. Each part
    shows only when the rule set has it, or when the character has something to report."""
    lines: list[str] = []
    if character.timers:
        lines.append(
            "Timers: "
            + ", ".join(
                f"{timer.label or 'Timer'} {timer.item} until {timer.until_text}"
                for timer in character.timers.values()
            )
        )
    if conditions is not None:
        held = [rules.label for rules in active_conditions(character, conditions)]
        lines.append(f"Conditions: {', '.join(held) if held else 'none'}")
    if counters:
        shown = [
            f"{rules.label} {character.counters.get(rules.id, rules.initial)}"
            + (f" of {rules.maximum}" if rules.maximum is not None else "")
            for rules in counters.values()
            if (show_all_counters or rules.id in character.counters)
            and not _own_sheet_counter_hidden(character, rules)
        ]
        if shown:
            lines.append(f"Counters: {', '.join(shown)}")
    if character.injuries:
        lines.append(f"Injuries: {'; '.join(character.injuries)}")
    lines.extend(
        call_hook(
            hooks, "status", HookContext.for_rendering(hooks, inventory), character, default=[]
        )
    )
    if inventory is not None:
        used = inventory_service.used_slots(character)
        if not track_inventory:
            lines.append(f"Inventory: not tracked ({used} slots carried)")
        else:
            capacity = inventory_service.capacity_of(character, inventory)
            flag = " (over capacity)" if used > capacity else ""
            lines.append(f"Inventory: {used} of {capacity} slots{flag}")
        carried = ", ".join(
            f"{item.name} [{item.ref}]" if item.ref else item.name for item in character.items
        )
        lines.append(f"Carrying: {carried or 'nothing'}")
        if currency and currency in character.currency:
            lines.append(f"Currency: {character.currency[currency]} {currency}")
    return lines


def _experience_lines(
    state: CampaignState,
    pcs: Sequence[Character],
    levels: Mapping[str, LevelUpRules] | None,
    counters: Mapping[str, CounterRules] | None,
    monsters: Mapping[str, MonsterTemplate] | None,
) -> list[str]:
    """The GM's picture of experience: how far each player character is from the next level,
    what was already paid, and any encounter experience waiting. A fresh campaign and a rule set
    without levels show nothing, so the common case costs no prompt space."""
    rules = next(iter(levels.values()), None) if levels else None
    if rules is None or counters is None or rules.xp_counter not in counters:
        return []
    progressed: list[tuple[Character, Any]] = []
    for character in pcs:
        if character.retired:
            continue
        progress = rules.progress(state.options, character.counters, counters)
        if progress.milestone:
            return []
        progressed.append((character, progress))
    lines: list[str] = []
    for character, progress in progressed:
        if progress.xp <= 0 and progress.to_next != 0:
            continue
        if progress.next_xp is None:
            lines.append(f"{character.name} has {progress.xp} experience, at the highest level.")
        elif progress.to_next == 0:
            lines.append(
                f"{character.name} has {progress.xp} of {progress.next_xp} experience, enough "
                f"for level {progress.level + 1}; the player takes it on the advancement page."
            )
        else:
            lines.append(
                f"{character.name} has {progress.xp} of {progress.next_xp} experience "
                f"(level {progress.level}, {progress.to_next} to go)."
            )
    recent = state.experience_awards[-3:]
    if recent:
        paid = "; ".join(
            f"{award.name} +{award.amount} for {_short_cause(award.cause)} (day {award.day})"
            for award in recent
        )
        lines.append(f"Experience already paid: {paid}. Never pay the same challenge again.")
    paid_encounters: dict[str, Any] = {}
    for award in state.experience_awards:
        if award.encounter:
            paid_encounters[award.encounter] = award
    if paid_encounters:
        covered = "; ".join(
            f"{_short_cause(award.cause)} (day {award.day})"
            for award in list(paid_encounters.values())[-2:]
        )
        lines.append(
            f"Encounter awards already paid in full: {covered}. Those foes are paid, so do "
            "not add experience for them again."
        )
    pool = experience_service.unpaid_pool(state)
    if pool is not None:
        foes = ", ".join(pool.defeated[:4])
        if len(pool.defeated) > 4:
            foes += f", and {len(pool.defeated) - 4} more"
        if monsters is not None:
            total, _priced, unpriced = experience_service.price_pool(pool, monsters)
        else:
            total, unpriced = 0, list(pool.defeated)
        if total > 0:
            lines.append(
                f"Encounter experience waiting: the party defeated {foes}, worth {total} XP "
                "from their statblocks; call award_encounter_xp once to divide it."
            )
        elif unpriced:
            lines.append(
                f"Encounter experience waiting: the party defeated {foes}, but none has a "
                "bestiary value; if the adventure states an award for the encounter, call "
                "award_encounter_xp with that total."
            )
    return lines


def _short_cause(cause: str, limit: int = 60) -> str:
    text = " ".join(cause.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def speaker_profile(state: CampaignState, name: str, spec: CharacterSpec) -> str:
    """The NPC details a speech step needs."""
    npc = _character_named(state, name)
    if npc.kind != NPC_KIND and not npc.hireling:
        raise InvalidInput(f"{npc.name} is the player character and does not need speaking for")
    quirks = "; ".join(npc.quirks) or "none"
    lines = [f"Speaker: {npc.name}", f"Who they are: {npc.description}"]
    if npc.personality:
        lines.append(f"Personality: {npc.personality}")
    if npc.accent:
        lines.append(f"Accent: {npc.accent}")
    lines += [f"Quirks: {quirks}", f"Location: {npc.location}"]
    sheet = _sheet_text(spec, npc)
    if sheet:
        lines.append(sheet)
    return "\n".join(lines)


def _place_point(state: CampaignState, name: str | None) -> tuple[float, float] | None:
    """Where a place stands on the world map: its own position, or, when it has none, the nearest
    place above it that has one. None when the name is no place or nothing above it is placed."""
    seen: set[str] = set()
    while name is not None and name_key(name) not in seen:
        seen.add(name_key(name))
        place = state.named(name)
        if not isinstance(place, Place):
            return None
        if place.position is not None:
            return (place.position.x, place.position.y)
        name = place.parent
    return None


def _map_place(state: CampaignState, pc: Character | None = None) -> Place | None:
    """The place the map marks as the player's: the player character's own place, or the nearest
    place above it that has a position. None when there is no player character or no placed place
    above it."""
    pc = pc if pc is not None else state.pc()
    name = pc.location if pc is not None else None
    seen: set[str] = set()
    while name is not None and name_key(name) not in seen:
        seen.add(name_key(name))
        place = state.named(name)
        if not isinstance(place, Place):
            return None
        if place.position is not None:
            return place
        name = place.parent
    return None


def _km_text(km: float) -> str:
    return f"{abs(km):.1f}".rstrip("0").rstrip(".")


def _offset_text(dx: float, dy: float) -> str:
    east = "east" if dx >= 0 else "west"
    north = "north" if dy >= 0 else "south"
    return f"{_km_text(dx)} km {east}, {_km_text(dy)} km {north}"


def time_view(state: CampaignState, clock: ClockRules | None) -> TimeView | None:
    """The clock's day and part. The last part of the day is night, as the wilderness rules count it."""
    if clock is None or not clock.parts:
        return None
    index = state.clock.part
    return TimeView(
        day=state.clock.day,
        part=clock.parts[index],
        night=index == len(clock.parts) - 1,
        hour=state.clock.hour,
        hours_per_part=clock.hours_per_part,
    )


def map_view(
    state: CampaignState,
    terrain: Mapping[str, WorldTerrain] | None = None,
    *,
    pc: Character | None = None,
    roads: Mapping[str, RoadKind] | None = None,
    threats: Mapping[str, ThreatDefinition] | None = None,
) -> MapView:
    """The player's map. Only discovered places appear on it. Every region is drawn, but only known
    regions are named, and only they set the map's reach. Each marker is placed on a square centered
    on the player character's place, sized to fit the farthest discovered place, known region
    corner, known road, or visible threat plus a margin. The player's place is marked as theirs, or,
    when it is inside another place, the nearest place above it that has a position. The player's
    own token is always drawn at the board's middle, even when no place stands there, so the map
    always says where the party is. `terrain` gives the colour and texture of each region's kind,
    `roads` the colour and width of each road kind, and `threats` the icon of each threat
    definition."""
    places = sorted(
        (place for place in state.places.values() if place.discovered),
        key=lambda place: name_key(place.name),
    )
    # The map centers on the viewing player's place, and marks it as theirs.
    viewer = pc if pc is not None else state.pc()
    marked = _map_place(state, viewer)
    marked_name = marked.name if marked is not None else None
    center = None if marked is None or marked.position is None else marked.position
    cx, cy = (center.x, center.y) if center is not None else (0.0, 0.0)
    at = viewer.location if viewer is not None else None
    party = None
    if viewer is not None:
        tip = f"You are here: {at}" if at else "You are here"
        party = MapParty(name=viewer.name, place=at or "", tip=tip)
    placed = [(place, place.position) for place in places if place.position is not None]
    known = [region for region in state.regions.values() if _region_known(state, region)]
    travelled = [road for road in state.roads.values() if _road_known(state, road)]
    # A threat holds a place rather than a point, so a horde in a room sits on the building.
    held = [
        (threat, point)
        for threat in state.threats.values()
        if threat.visible and threat.magnitude >= 1
        for point in [_place_point(state, threat.location)]
        if point is not None
    ]
    corners = [point for region in known for point in region.points]
    corners += [point for road in travelled for point in road.points]
    # A lost place no longer sizes the map: it is behind the party and must be allowed to fall
    # off the edge as the road goes on.
    reach = max(
        [MIN_MAP_RADIUS_KM]
        + [max(abs(pos.x - cx), abs(pos.y - cy)) for place, pos in placed if place.lost_day is None]
        + [max(abs(x - cx), abs(y - cy)) for x, y in corners]
        + [max(abs(x - cx), abs(y - cy)) for _, (x, y) in held]
    )
    radius = reach * MAP_MARGIN
    markers = [
        MapMarker(
            name=place.name,
            left=round(50 + (pos.x - cx) / radius * 50, 2),
            top=round(50 - (pos.y - cy) / radius * 50, 2),
            here=place.name == marked_name,
            icon=place.icon,
            lost=place.lost_day is not None,
        )
        for place, pos in placed
    ]
    # A lost place behind the party drifts off the board as the map recenters; keep only the
    # ones still in frame so the markup does not collect invisible markers.
    markers = [
        marker
        for marker in markers
        if not marker.lost or (0 <= marker.left <= 100 and 0 <= marker.top <= 100)
    ]
    where: dict[str, str] = {}
    for place in places:
        if place.lost_day is not None:
            where[place.name] = "Lost to the horde"
        elif place.parent:
            where[place.name] = f"Inside {place.parent}"
        elif place.name == at or place.name == marked_name:
            where[place.name] = "You are here"
        elif place.position is not None and center is not None:
            where[place.name] = _offset_text(place.position.x - cx, place.position.y - cy)
    origin_left = round(50 - cx / radius * 50, 2)
    origin_top = round(50 + cy / radius * 50, 2)
    on_board = 0 <= origin_left <= 100 and 0 <= origin_top <= 100
    kinds = terrain or {}
    # Large ground goes down first, so a lake or clearing forced over a marsh stays visible.
    area_order = sorted(
        state.regions.values(), key=lambda region: abs(signed_area(region.points)), reverse=True
    )
    regions = []
    label_points: list[tuple[float, float]] = []
    for region in area_order:
        mapped = _map_region(region, kinds, cx, cy, radius, _region_known(state, region))
        if (
            mapped.name is not None
            and mapped.label_left is not None
            and mapped.label_top is not None
        ):
            point = (mapped.label_left, mapped.label_top)
            gap = min(24.0, 6.0 + len(mapped.name) * 0.55)
            crowded = any(
                math.hypot(point[0] - left, point[1] - top) < gap for left, top in label_points
            )
            if crowded:
                mapped = replace(mapped, label_left=None, label_top=None)
            else:
                chosen = point
                if any(
                    math.hypot(point[0] - marker.left, point[1] - marker.top) < 8.0
                    for marker in markers
                ):
                    # A marker often sits at the middle of its region. Move the name aside
                    # rather than leave the ground unnamed.
                    for dx, dy in ((0, -9), (0, 9), (-9, 0), (9, 0), (-8, -8), (8, 8)):
                        candidate = (point[0] + dx, point[1] + dy)
                        if not 0 <= candidate[0] <= 100 or not 0 <= candidate[1] <= 100:
                            continue
                        if any(
                            math.hypot(candidate[0] - marker.left, candidate[1] - marker.top) < 8.0
                            for marker in markers
                        ):
                            continue
                        chosen = candidate
                        break
                label_points.append(chosen)
                mapped = replace(mapped, label_left=chosen[0], label_top=chosen[1])
        regions.append(mapped)
    patterns = {
        _pattern_id(kind.id): MapPattern(id=_pattern_id(kind.id), shape=kind.pattern, ink=kind.ink)
        for kind in kinds.values()
        if kind.pattern is not None and kind.ink is not None
    }
    for region in state.regions.values():
        kind = kinds.get(region.terrain)
        pattern_id = _region_pattern(region, kind)
        if pattern_id is not None and pattern_id not in patterns:
            shape, ink = _region_pattern_style(region, kind)
            patterns[pattern_id] = MapPattern(id=pattern_id, shape=shape, ink=ink)
    kinds_of_road = roads or {}
    drawn_roads = [_map_road(road, kinds_of_road, cx, cy, radius) for road in travelled]
    return MapView(
        radius_km=round(radius, 2),
        markers=markers,
        places=places,
        where=where,
        origin=(origin_left, origin_top) if on_board else None,
        regions=regions,
        roads=drawn_roads,
        patterns=list(patterns.values()),
        style=state.world_map_style,
        threats=_map_threats(threats or {}, at, cx, cy, radius, held),
        party=party,
    )


def _map_threats(
    definitions: Mapping[str, ThreatDefinition],
    player_place: str | None,
    cx: float,
    cy: float,
    radius: float,
    held: Sequence[tuple[Threat, tuple[float, float]]],
) -> list[MapThreat]:
    """The threats on the map, farthest from the player first, so the nearest draws on top. A threat
    that is not visible, that is a single monster, or that holds no placed place is left out: the
    first two belong to the scene, and an unplaced threat has nowhere to stand on the map."""
    found: list[tuple[float, str, MapThreat]] = []
    for threat, (x, y) in held:
        dx = x - cx
        dy = y - cy
        here = (
            bool(threat.location)
            and player_place is not None
            and name_key(threat.location) == name_key(player_place)
        )
        where = "here" if here else _offset_text(dx, dy)
        parts = [threat.kind] if threat.kind else []
        if threat.magnitude > 1:
            parts.append(f"magnitude {threat.magnitude}")
        parts.append(where)
        definition = definitions.get(threat.definition)
        found.append(
            (
                -max(abs(dx), abs(dy)),
                threat.name.casefold(),
                MapThreat(
                    name=threat.name,
                    left=round(50 + dx / radius * 50, 2),
                    top=round(50 - dy / radius * 50, 2),
                    icon=definition.icon if definition is not None else None,
                    magnitude=threat.magnitude,
                    tip=f"{threat.name} ({', '.join(parts)})",
                ),
            )
        )
    found.sort(key=lambda entry: (entry[0], entry[1]))
    return [threat for _, _, threat in found]


def _road_known(state: CampaignState, road: Road) -> bool:
    """A road is known once it is discovered, or once a discovered place with a map point stands
    on it or beside it."""
    if road.discovered or not road.points:
        return True
    return any(
        place.discovered
        and place.position is not None
        and _path_distance((place.position.x, place.position.y), road.points) <= ROAD_KNOWN_KM
        for place in state.places.values()
    )


def _map_road(
    road: Road,
    kinds: Mapping[str, RoadKind],
    cx: float,
    cy: float,
    radius: float,
) -> MapRoad:
    """One road, projected onto the board, with its name at the middle of its length."""
    kind = kinds.get(road.kind)
    points = tuple(
        (round(50 + (x - cx) / radius * 50, 2), round(50 - (y - cy) / radius * 50, 2))
        for x, y in road.points
    )
    middle = _path_middle(road.points)
    label_left = round(50 + (middle[0] - cx) / radius * 50, 2)
    label_top = round(50 - (middle[1] - cy) / radius * 50, 2)
    name = kind.name if kind is not None else road.kind
    text = (
        f"{road.name} ({name})."
        if kind is None or not kind.rule
        else (f"{road.name} ({kind.name}). {kind.rule}")
    )
    on_board = 0 <= label_left <= 100 and 0 <= label_top <= 100
    return MapRoad(
        name=road.name,
        text=text,
        color=kind.color if kind is not None else "#8a8a8a",
        points=points,
        width=kind.width if kind is not None else 0.6,
        dashed=kind.dashed if kind is not None else False,
        label_left=label_left if on_board else None,
        label_top=label_top if on_board else None,
    )


def _path_middle(points: Sequence[tuple[float, float]]) -> tuple[float, float]:
    """The point halfway along a road by its length, so a long bend is named in its middle."""
    lengths = [math.dist(start, end) for start, end in itertools.pairwise(points)]
    total = sum(lengths)
    if total <= 0:
        return points[0]
    halfway = total / 2
    for index, length in enumerate(lengths):
        if halfway <= length:
            start, end = points[index], points[index + 1]
            part = halfway / length if length else 0
            return (
                start[0] + (end[0] - start[0]) * part,
                start[1] + (end[1] - start[1]) * part,
            )
        halfway -= length
    return points[-1]


def _path_distance(point: tuple[float, float], points: Sequence[tuple[float, float]]) -> float:
    """How far a point is from the nearest stretch of a road, in kilometers."""
    best = math.inf
    for start, end in itertools.pairwise(points):
        dx, dy = end[0] - start[0], end[1] - start[1]
        length = dx * dx + dy * dy
        if length <= 0:
            best = min(best, math.dist(point, start))
            continue
        part = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length
        part = max(0.0, min(1.0, part))
        nearest = (start[0] + dx * part, start[1] + dy * part)
        best = min(best, math.dist(point, nearest))
    return best


def _region_known(state: CampaignState, region: Region) -> bool:
    """A region is known once it is discovered, or once a discovered place with a map point lies
    inside it."""
    if region.discovered:
        return True
    return any(
        place.discovered
        and place.position is not None
        and contains((place.position.x, place.position.y), region.points)
        for place in state.places.values()
    )


def _pattern_id(kind: str) -> str:
    return f"terrain-{kind}"


def _map_region(
    region: Region,
    kinds: Mapping[str, WorldTerrain],
    cx: float,
    cy: float,
    radius: float,
    known: bool,
) -> MapRegion:
    kind = kinds.get(region.terrain)
    color = region.color or (kind.color if kind is not None else "#888888")
    name = text = None
    label_left = label_top = None
    if known:
        name = region.label or region.name
        text = region.name if kind is None else f"{region.name} ({kind.name}). {kind.rule}"
        label_x, label_y = representative_point(region.points)
        label_left = round(50 + (label_x - cx) / radius * 50, 2)
        label_top = round(50 - (label_y - cy) / radius * 50, 2)
    points = tuple(
        (round(50 + (x - cx) / radius * 50, 2), round(50 - (y - cy) / radius * 50, 2))
        for x, y in region.points
    )
    return MapRegion(
        name=name,
        text=text,
        color=color,
        points=points,
        pattern=_region_pattern(region, kind),
        label_left=label_left,
        label_top=label_top,
    )


def _region_pattern(region: Region, kind: WorldTerrain | None) -> str | None:
    """The texture an area draws: its terrain's own, a custom pattern, or none when the region
    explicitly sets an empty pattern."""
    if region.pattern is None:
        if kind is None or kind.pattern is None:
            return None
        return _pattern_id(kind.id)
    if region.pattern == "":
        return None
    shape, ink = _region_pattern_style(region, kind)
    return f"custom-{shape}-{ink.lstrip('#')}"


def _region_pattern_style(region: Region, kind: WorldTerrain | None) -> tuple[str, str]:
    """The shape and ink of a region's custom texture, falling back to its terrain's ink."""
    ink = region.ink or (kind.ink if kind is not None else None) or "#5b4a2a"
    return region.pattern or "", ink


def story_view(state: CampaignState) -> StoryView:
    """The player-facing Story page. The focused thread comes first, the other active threads
    follow, deactivated threads come last, and resolved threads get their own section. Only
    names, summaries, and resolutions are exposed; the GM's private fields stay private."""
    focused = state.focused_storyline()
    active = [
        storyline
        for storyline in state.active_storylines()
        if focused is None or storyline.id != focused.id
    ]
    inactive = [
        storyline
        for storyline in state.storylines.values()
        if not storyline.active and not storyline.resolved
    ]
    resolved = [storyline for storyline in state.storylines.values() if storyline.resolved]
    ordered = ([focused] if focused is not None else []) + active + inactive
    return StoryView(
        storylines=tuple(
            StorylineView(
                name=storyline.name,
                summary=storyline.summary,
                active=storyline.active,
                focused=focused is not None and storyline.id == focused.id,
            )
            for storyline in ordered
        ),
        resolved=tuple(
            StorylineView(
                name=storyline.name,
                summary=storyline.summary,
                active=False,
                focused=False,
                resolved=True,
                resolution=storyline.resolution,
            )
            for storyline in resolved
        ),
    )


def scene_view(
    state: CampaignState,
    spec: CharacterSpec,
    inventory: InventoryRules | None = None,
    relations: Mapping[str, RelationRules] | None = None,
    *,
    conditions: Mapping[str, ConditionRules] | None = None,
    counters: Mapping[str, CounterRules] | None = None,
    pc: Character | None = None,
    item_links: Mapping[str, str] | None = None,
    ability_links: Mapping[str, str] | None = None,
    creature_links: Mapping[str, str] | None = None,
    place_links: Mapping[str, str] | None = None,
    sheet_links: Mapping[str, str] | None = None,
    track_inventory: bool = True,
    wage_currency: str = "",
    hp_stat: str | None = None,
    hooks: Hooks | None = None,
    level_up: LevelUpRules | None = None,
    quick_actions: QuickActionContext | None = None,
    rule_data: Mapping[str, object] | None = None,
    vehicle_slots: Mapping[str, Any] | None = None,
    improvement_definitions: Mapping[str, Any] | None = None,
    vehicle_definitions: Mapping[str, Any] | None = None,
    vehicle_fault_definitions: Mapping[str, Any] | None = None,
) -> SceneView:
    """The player's view. It shows only what is at the player character's location, including any
    hirelings there, and everyone the player has met. The pack shows the player character's items
    when the rule set has an inventory. The link maps name the compendium entries behind carried
    items, the player character's features, met NPCs' creatures, and the current place. The rule
    set's HP stat, when it has one, gives every sheet its current and maximum hit points. The
    rule set's hooks add status lines, such as the spell a character is concentrating on."""
    links = item_links or {}
    ability_entries = ability_links or {}
    creature_entries = creature_links or {}
    place_entries = place_links or {}
    sheet_entries = sheet_links or {}
    pc = pc if pc is not None else state.pc()
    location = pc.location if pc is not None else None
    found = state.named(location) if location is not None else None
    place = found if isinstance(found, Place) else None
    npcs = _npcs_at(state, place.name) if place is not None else []
    sheet = _sheet_text(spec, pc).splitlines() if pc is not None else []
    if pc is not None and conditions is not None:
        sheet += _status_lines(pc, conditions, None, hooks, None)
    abilities = _feature_links(spec, pc, ability_entries) if pc is not None else ()
    reactions = _reaction_links(spec, pc) if pc is not None else ()
    pc_sheet = None
    if pc is not None:
        pc_sheet = character_sheet_view(
            spec,
            pc,
            conditions=conditions,
            counters=counters,
            ability_entries=ability_entries,
            sheet_entries=sheet_entries,
            hp_stat=hp_stat,
            level_up=level_up,
            options=state.options,
            quick_actions=quick_actions,
            hooks=hooks,
            rule_data=rule_data,
            wage_currency=wage_currency,
            description=pc.description,
            status_hooks=hooks,
        )
    item_icons = _item_icons(spec)
    inventory_view = (
        _inventory_view(spec, pc, inventory, links, item_icons, track_inventory)
        if pc is not None and inventory is not None
        else None
    )
    hirelings = tuple(
        c
        for c in state.characters.values()
        if c.hireling and place is not None and c.location == place.name
    )
    controlled = _controlled_hirelings(state, pc)
    hireling_sheets = _hireling_sheets(
        controlled,
        spec,
        conditions,
        counters,
        ability_entries,
        sheet_entries,
        wage_currency=wage_currency,
        hp_stat=hp_stat,
        level_up=level_up,
        options=state.options,
        quick_actions=quick_actions,
        hooks=hooks,
        rule_data=rule_data,
    )
    # A hireling taking its encounter turn opens the Character and Inventory panels on its own
    # tab. Only a hireling this viewer plays for is eligible; an NPC turn leaves the PC's tab up.
    acting = state.encounter.acting if state.encounter is not None else None
    acting_hireling = next(
        (
            hireling.name
            for hireling in controlled
            if acting is not None and name_key(hireling.name) == name_key(acting)
        ),
        "",
    )
    hireling_inventories: tuple[CharacterInventoryView, ...] = ()
    if inventory is not None:
        hireling_inventories = tuple(
            _inventory_view(spec, hireling, inventory, links, item_icons, track_inventory)
            for hireling in controlled
        )
    objects = tuple(visible_objects(state, place.name)) if place is not None else ()
    location_entry = ""
    if place is not None:
        location_entry = (
            place_entries.get(place.name) or place_entries.get(name_key(place.name)) or ""
        )
    return SceneView(
        pc=pc,
        location=place,
        npcs=npcs,
        sheet=sheet,
        journal=state.journal,
        journal_entries=journal_entries(state.journal),
        inventory=inventory_view,
        hireling_inventories=hireling_inventories,
        hirelings=hirelings,
        objects=objects,
        known=_known_npc_views(state, pc, place, relations, creature_entries),
        abilities=abilities,
        reactions=reactions,
        location_entry=location_entry,
        sheet_links=sheet_entries,
        pc_sheet=pc_sheet,
        hireling_sheets=hireling_sheets,
        acting_hireling=acting_hireling,
        in_encounter=state.encounter is not None,
        encounter_acting=(state.encounter.acting or "") if state.encounter is not None else "",
        clocks=tuple(clock for clock in state.campaign_clocks.values() if clock.visible),
        threats_here=tuple(
            sorted(
                (
                    threat
                    for threat in state.threats.values()
                    if threat.visible
                    and threat.magnitude < 1
                    and place is not None
                    and threat.location
                    and name_key(threat.location) == name_key(place.name)
                ),
                key=lambda threat: threat.name.casefold(),
            )
        ),
        vehicles=tuple(state.vehicles.values()),
        improvements=tuple(
            sorted(
                state.improvements.values(),
                key=lambda improvement: (
                    improvement.completed,
                    improvement.site.casefold(),
                    improvement.name.casefold(),
                ),
            )
        ),
        vehicle_panels=vehicle_panels(
            state,
            vehicle_slots,
            improvement_definitions,
            location,
            vehicle_definitions,
            vehicle_fault_definitions,
        ),
    )


def scene_bar_view(
    state: CampaignState,
    spec: CharacterSpec,
    scene: SceneView,
    campaign_name: str,
    encounter: Mapping[str, Any] | None = None,
    *,
    hp_stat: str | None = None,
    counters: Mapping[str, CounterRules] | None = None,
) -> SceneBarView:
    """The top bar over the map and transcript: the campaign, the location, and the party and
    others in the scene. In an encounter the actors follow initiative order and the actor whose
    turn it is is marked."""
    location = scene.location

    def character_actor(
        character: Character,
        *,
        order: int | None = None,
        acting: bool = False,
        label: str = "",
    ) -> SceneActorView:
        points = hit_points(character, hp_stat)
        harm = _harm_track(spec, character, counters)
        harm_value = harm.get("harm")
        harm_max_value = harm.get("harm_max")
        return SceneActorView(
            name=character.name,
            label=label or character.name,
            icon=token_icon(character),
            kind=token_icon(character),
            hp=points[0] if points is not None else None,
            hp_max=points[1] if points is not None else None,
            harm=harm_value if points is None and isinstance(harm_value, int) else None,
            harm_max=(
                harm_max_value if points is None and isinstance(harm_max_value, int) else None
            ),
            dead=character.dead,
            defeated=character.defeated,
            order=order,
            acting=acting,
        )

    def threat_actor(threat: Threat) -> SceneActorView:
        icon = token_icon(threat)
        return SceneActorView(
            name=threat.name,
            label=threat.name,
            icon=icon,
            kind=icon,
            harm=threat.harm,
            harm_max=threat.harm_max,
            defeated=threat.broken,
        )

    encounter_actors: list[SceneActorView] = []
    in_encounter = encounter is not None and encounter.get("participants") is not None
    round_number = 0
    if encounter is not None and in_encounter:
        round_number = int(encounter.get("round") or 0)
        for participant in encounter["participants"]:
            character = state.characters.get(name_key(participant.get("name", "")))
            if character is None:
                continue
            encounter_actors.append(
                character_actor(
                    character,
                    order=participant.get("number"),
                    acting=bool(participant.get("acting")),
                )
            )

    party_characters: list[Character] = []
    if scene.pc is not None and not scene.pc.retired:
        party_characters.append(scene.pc)
    for character in state.pcs():
        if (
            character is not scene.pc
            and not character.retired
            and character.name not in {member.name for member in party_characters}
        ):
            party_characters.append(character)
    party_characters.sort(
        key=lambda character: (
            character is not scene.pc,
            character.dead or character.defeated,
            name_key(character.name),
        )
    )
    party = [character_actor(character) for character in party_characters]
    party += [
        character_actor(character)
        for character in sorted(
            scene.hirelings,
            key=lambda character: (character.dead or character.defeated, name_key(character.name)),
        )
    ]
    others = [
        character_actor(character)
        for character in sorted(
            scene.npcs,
            key=lambda character: (character.dead or character.defeated, name_key(character.name)),
        )
    ]
    others += [
        threat_actor(threat)
        for threat in sorted(
            scene.threats_here,
            key=lambda threat: (threat.broken, name_key(threat.name)),
        )
    ]
    return SceneBarView(
        campaign_name=campaign_name,
        location_name=location.name if location is not None else "",
        location_icon=(location.icon or "") if location is not None else "",
        in_encounter=in_encounter,
        round=round_number,
        party=tuple(party),
        others=tuple(others),
        actors=tuple(encounter_actors),
    )


def world_state_text(
    state: CampaignState,
    campaign: CampaignSpec,
    grid: EncounterGrid | None = None,
    combat: CombatRules | None = None,
    conditions: Mapping[str, ConditionRules] | None = None,
    clock_rules: ClockRules | None = None,
    inventory: InventoryRules | None = None,
    terrain: Mapping[str, EncounterTerrain] | None = None,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
    hooks: Hooks | None = None,
    counters: Mapping[str, CounterRules] | None = None,
    levels: Mapping[str, LevelUpRules] | None = None,
    tallies: Mapping[str, TallyRules] | None = None,
    unwritten_world: bool = False,
    track_inventory: bool = True,
    currency: str = "",
    housekeeping: HousekeepingRules | None = None,
    track_survival_needs: bool = True,
    gm_plays_hirelings: bool = False,
    character: CharacterSpec | None = None,
    monsters: Mapping[str, MonsterTemplate] | None = None,
    species: Sequence[Species] = (),
    opening: bool = False,
) -> str:
    """The GM's orientation at the start of a turn: the campaign options, the day, the player
    character and where they are, the NPCs there, the factions and their cup, and any encounter in
    progress. The rest is looked up with the lookup tools. `opening` also reports the options that
    matter only while the campaign opens, such as the starting scenario and the starting party,
    and asks for any starting companions the opening still owes."""
    pcs = state.pcs()
    pc = state.pc()
    if pc is None:
        return ""
    multiplayer = len(pcs) > 1
    # A campaign option with only one value is fixed, not a choice, so it is not reported. An
    # option the log does not name yet takes its declared default, so an older campaign still
    # tells the GM which leveling method it uses. A starting option is left out after the
    # opening, since it only settles how the campaign begins; the starting party has its own
    # line below.
    lines = []
    for option_field in campaign.offered_fields():
        if option_field.starting_party or (option_field.starting and not opening):
            continue
        value = state.options.get(option_field.id) or option_field.default
        if value:
            lines.append(f"Campaign {option_field.name.lower()}: {value}.")
    if opening and campaign.starting_party() is not None:
        wanted = starting_party_size(campaign, state.options)
        present = sum(
            1 for member in state.characters.values() if member.hireling and not member.out_of_play
        )
        if wanted > present:
            missing = wanted - present
            noun = "companion" if missing == 1 else "companions"
            lines.append(
                f"Starting companions still missing: {missing} of {wanted}. Hire each one with "
                "hire_hireling during this opening, before the opening reply, following the "
                "starting-party instructions: a rounded crew that does not repeat the player "
                f"character's playbook or trained skills. The missing {noun} travel with the "
                "party and are played by the player."
            )
    if multiplayer:
        lines.append(
            "Several players share this campaign. Each player message names the character it "
            "speaks for and the account that wrote it. Address the players together, and never "
            "speak or act for any player character."
        )
    if state.settings:
        lines.append("Setting:")
        lines.extend(f"  {topic}: {detail}" for topic, detail in state.settings.items())
    if getattr(state, "custom_content", None):
        entries = []
        for key in sorted(state.custom_content):
            data = state.custom_content[key]
            if not isinstance(data, Mapping):
                continue
            name = data.get("name") or data.get("label") or data.get("id") or key
            entries.append(f"{data.get('type')} {data.get('id')} ({str(name)[:80]})")
        if entries:
            lines.append(
                "Campaign custom content: "
                + "; ".join(entries)
                + ". Use list_custom_content for full definitions."
            )
    if species:
        lines.append(
            "Peoples of this world: "
            + "; ".join(f"{entry.name} — {entry.blurb}" for entry in species)
            + "."
        )
        lines.append(
            "Vary the peoples of places and NPCs: a settlement is usually mostly one people, "
            "with travelers, settlers, and exiles from the others, and a person's trade, dress, "
            "and manner follow their people's culture. Give a new place that people live in its "
            "majority people with create_location's majority_species. create_npc takes species, "
            "which defaults to the place's majority people, so give it only for someone of "
            "another people. Use lookup_species to read a people's customs when a scene turns "
            "on them."
        )
    if state.roads:
        named = sorted(state.roads.values(), key=lambda road: name_key(road.name))
        shown = ", ".join(f"{road.name} [{road.ref}] ({road.kind})" for road in named)
        lines.append(f"Roads on the world map: {shown}.")
    if unwritten_world and not state.world_description:
        lines.append(
            "Player-facing world overview: not written yet. Write two or three sentences with "
            "describe_world, with no GM-only secrets, so the compendium can show it."
        )
    missing_summaries = sorted(
        (
            f"{place.name} [{place.ref}]"
            for place in state.places.values()
            if place.discovered and not place.summary
        ),
    )
    if missing_summaries:
        shown = ", ".join(missing_summaries)
        lines.append(
            f"Discovered places with no player-facing summary: {shown}. Write one for each with "
            "update_location's summary, with no GM-only secrets."
        )
    missing_character_summaries = sorted(
        [
            f"{character.name} [{character.ref}]"
            for character in state.characters.values()
            if (character.kind == PC_KIND or character.hireling) and not character.summary
        ]
        + [
            f"{knowledge.name} [{state.characters[key].ref}]"
            for key, knowledge in state.known.items()
            if not knowledge.summary
            and key in state.characters
            and state.characters[key].kind == NPC_KIND
        ]
    )
    if missing_character_summaries:
        shown = ", ".join(missing_character_summaries)
        lines.append(
            f"Characters with no player-facing summary: {shown}. Write one for each with "
            "describe_character, with no GM-only secrets."
        )
    if state.factions:
        standings = []
        for faction in sorted(state.factions.values(), key=lambda item: item.name.casefold()):
            points = state.tallies.get(faction.tally, {}).get(faction.entry, 0)
            if not faction.tally:
                cup = ""
            else:
                cup = (
                    tallies[faction.tally].label
                    if tallies is not None and faction.tally in tallies
                    else "points"
                )
            trait = f" ({faction.trait})" if faction.trait else ""
            handle = f" [{faction.ref}]" if faction.ref else ""
            standing = (
                f"{faction.name}{handle}{trait}: {points} {cup}"
                if cup
                else f"{faction.name}{handle}{trait}"
            )
            if faction.assets:
                assets = ", ".join(
                    f"{asset.name} [{asset.ref}] {asset.hp}/{asset.hp_max} HP "
                    f"{'ready' if faction.asset_ready(asset) else 'acted'}"
                    for asset in sorted(
                        faction.assets.values(), key=lambda item: item.name.casefold()
                    )
                )
                standing += f" [Turn {faction.turn}: {assets}]"
            elif faction.turn != 1:
                standing += f" [Turn {faction.turn}]"
            standings.append(standing)
        lines.append("Factions: " + "; ".join(standings) + ".")
    if clock_rules is not None:
        when = f"day {state.clock.day}, {clock_rules.parts[state.clock.part]}"
        if clock_rules.hours_per_part > 1:
            when += f", hour {state.clock.hour + 1} of {clock_rules.hours_per_part}"
        lines.append(f"It is {when}.")
    lines.extend(_clock_lines(state))
    lines.extend(_threat_lines(state))
    lines.extend(_vehicle_lines(state))
    lines.extend(_storyline_lines(state))
    if housekeeping is not None:
        seen_locations: set[str] = set()
        for player in pcs:
            if player.retired or player.location is None or player.location in seen_locations:
                continue
            seen_locations.add(player.location)
            place = _place_named(state, player.location)
            tasks = housekeeping_service.scene_tasks(state, place, housekeeping)
            if tasks:
                lines.append(f"Housekeeping suggestions at {place.name}:")
                lines.extend(f"- {task.text}" for task in tasks)
    lines.extend(_player_lines(state, pcs))
    if state.encounter is None and character is not None and combat is not None:
        # The state step otherwise spends a round on get_statblock for facts it can see here.
        locations: list[str] = []
        for player in pcs:
            if player.retired or player.location is None or player.location in locations:
                continue
            locations.append(player.location)
        names = [npc.name for location in locations for npc in _npcs_at(state, location)]
        heading = (
            "NPC combat stats where the players are:" if multiplayer else "NPC combat stats here:"
        )
        lines.extend(_npc_stat_lines(state, names, character, combat, monsters, heading))
    hirelings = [c for c in state.characters.values() if c.hireling]
    if hirelings:
        if gm_plays_hirelings:
            controller = "the GM"
            note = (
                " You play the hirelings' turns: their encounter turn waits for Start and you "
                "act for them, attacking with hireling_attack; the engine rolls their checks "
                "and saves."
            )
        else:
            controller = "the players" if multiplayer else "the player"
            note = " Their turns are the player's, so do not act for them."
        lines.append(
            f"Hirelings, played by {controller}: "
            + "; ".join(
                f"{h.name}{_hireling_role(character, h)}, at {h.location or 'no location'}, "
                f"hired by {h.employer} at {h.wage} a day"
                for h in hirelings
            )
            + "."
            + note
        )
        lines.append(
            "Hirelings level with their employer and earn no experience of their own; award "
            "experience to the employer, never to the hireling."
        )
        for h in hirelings:
            if h.pronouns:
                lines.append(f"Pronouns: {h.name}, {h.pronouns}.")
    wind = _npcs_in_the_wind(state)
    if wind:
        lines.append(
            "NPCs in the wind, at no location (search_notes for where they went, and bring "
            f"one back with move_actor when needed): {', '.join(wind)}."
        )
    if multiplayer:
        for player in pcs:
            if player.retired:
                continue
            for line in _status_lines(
                player, conditions, inventory, hooks, counters, track_inventory, currency
            ):
                lines.append(f"{player.name}: {line}")
    elif not pc.retired:
        lines.extend(
            _status_lines(pc, conditions, inventory, hooks, counters, track_inventory, currency)
        )
    lines.extend(_experience_lines(state, pcs, levels, counters, monsters))
    if inventory is not None and not track_inventory:
        lines.append(
            "Inventory space is not tracked in this campaign; characters may carry anything "
            "reasonable, so do not refuse a possession for its slots."
        )
    if not track_survival_needs:
        lines.append(
            "Survival needs are not tracked in this campaign; rests spend no rations or "
            "water, and hunger and thirst are not conditions."
        )
    lines.extend(
        _encounter_lines(
            state,
            grid,
            combat,
            terrain,
            encounter_objects,
            character=character,
            monsters=monsters,
            gm_plays_hirelings=gm_plays_hirelings,
        )
    )
    if state.encounter is None:
        if multiplayer:
            seen: set[str] = set()
            for player in pcs:
                if player.retired or player.location is None or player.location in seen:
                    continue
                seen.add(player.location)
                lines.extend(_local_map_lines(state, grid, terrain, encounter_objects, player))
        else:
            lines.extend(_local_map_lines(state, grid, terrain, encounter_objects, pc))
    return "\n".join(lines)


def _clock_lines(state: CampaignState) -> list[str]:
    """The campaign clocks the players can see, each with the handle advance_clock takes."""
    clocks = sorted(
        (clock for clock in state.campaign_clocks.values() if clock.visible),
        key=lambda clock: (clock.name.casefold(), clock.id),
    )
    if not clocks:
        return []
    shown = "; ".join(
        f"{clock.name} [{clock.ref}] {clock.filled}/{clock.segments}" for clock in clocks
    )
    return [f"Clocks: {shown}."]


def _threat_lines(state: CampaignState) -> list[str]:
    """The threats in play, each with the handle harm_threat and threat_move take."""
    threats = sorted(
        (threat for threat in state.threats.values() if threat.visible),
        key=lambda threat: (threat.name.casefold(), threat.id),
    )
    if not threats:
        return []
    lines = ["Threats:"]
    for threat in threats:
        where = threat.location or "no place"
        shape = f"{threat.kind}, harm {threat.harm}/{threat.harm_max}"
        if threat.magnitude is not None:
            shape += f", magnitude {threat.magnitude}"
        lines.append(f"- {threat.name} [{threat.ref}] ({shape}, at {where})")
    return lines


def _fault_effect(fault: Any) -> str:
    """What a recorded fault costs, in one line for the vehicle panel and the GM."""
    parts: list[str] = []
    if fault.blocks_travel:
        parts.append("will not move")
    if fault.wear_per_leg:
        parts.append(f"+{fault.wear_per_leg} wear a leg")
    if fault.fuel_per_leg:
        parts.append(f"+{fault.fuel_per_leg} fuel a leg")
    if fault.noise:
        parts.append(f"+{fault.noise} noise")
    return ", ".join(parts)


def _vehicle_lines(state: CampaignState) -> list[str]:
    """The party's vehicles and the fittings on each, with the handles the vehicle tools take.
    A moving party's base is one of these, so the GM should see its fuel and condition every
    turn rather than look them up."""
    if not state.vehicles:
        return []
    fittings: dict[str, list[str]] = {}
    for improvement in sorted(state.improvements.values(), key=lambda i: i.name.casefold()):
        if improvement.owner_kind != "vehicle":
            continue
        label = improvement.name
        if not improvement.completed:
            label += f" ({improvement.progress}/{improvement.target})"
        elif improvement.condition < 6:
            label += f" (condition {improvement.condition})"
        fittings.setdefault(alias_key(improvement.site), []).append(label)
    lines = ["Party vehicles:"]
    for vehicle in sorted(state.vehicles.values(), key=lambda v: v.name.casefold()):
        shape = f"condition {vehicle.condition}/{vehicle.condition_max}"
        capacity = vehicles_service.fuel_capacity(state, vehicle)
        if capacity:
            shape += f", fuel {vehicle.fuel}/{capacity}"
        shape += f", seats {vehicle.seats}, cargo {vehicle.cargo}"
        if vehicle.armor:
            shape += f", armor {vehicle.armor}"
        if vehicle.noise:
            shape += f", noise {vehicle.noise}"
        if vehicle.location:
            shape += f", at {vehicle.location}"
        fitted = fittings.get(alias_key(vehicle.name))
        if fitted:
            shape += f", fittings: {', '.join(fitted)}"
        if vehicle.faults:
            shape += ", faults: " + "; ".join(
                f"{fault.name} ({_fault_effect(fault) or 'no cost'})" for fault in vehicle.faults
            )
        lines.append(f"- {vehicle.name} [{vehicle.ref}] ({shape})")
    return lines


def _storyline_lines(state: CampaignState) -> list[str]:
    """The active storylines for the GM's turn orientation. The focused one comes first; inactive
    storylines are left out and must be found with search_storylines."""
    active = state.active_storylines()
    if not active:
        return []
    focused = state.focused_storyline()
    ordered = ([focused] if focused is not None else []) + [
        storyline for storyline in active if focused is None or storyline.id != focused.id
    ]
    lines = [
        (
            "Situations (storylines; the focused one is what the player is engaging now, "
            "the others are secondary):"
        )
    ]
    for storyline in ordered:
        role = "focused" if focused is not None and storyline.id == focused.id else "secondary"
        lines.append(f"- {storyline.name} [{storyline.ref}] ({role}): {storyline.summary}")
        if storyline.question:
            lines.append(f"  Question: {storyline.question}")
        else:
            lines.append(
                "  Question: (none recorded yet; decide what this older situation asks and "
                "record it with update_storyline)"
            )
        if storyline.plot:
            lines.append(f"  Situation: {storyline.plot}")
        if storyline.forces:
            lines.append(f"  Forces: {'; '.join(storyline.forces)}")
        if storyline.pressure:
            lines.append(f"  Pressure: {storyline.pressure}")
        if storyline.characters:
            lines.append(f"  Characters: {', '.join(storyline.characters)}")
        if storyline.locations:
            lines.append(f"  Locations: {', '.join(storyline.locations)}")
        if storyline.objects:
            lines.append(f"  Objects: {', '.join(storyline.objects)}")
        if storyline.notes:
            lines.append(f"  Notes: {storyline.notes}")
    return lines


def _player_controller(character: Character) -> str:
    """How the GM should refer to the account that plays a character."""
    if character.unclaimed:
        return "shared by the table"
    if character.player_name:
        return f"played by {character.player_name}"
    return "played by the campaign owner"


def _hireling_role(character: CharacterSpec | None, hireling: Character) -> str:
    """The template names a hireling's sheet gives, in brackets after their name, so the GM
    describes and uses them by the role the engine actually rolled."""
    if character is None:
        return ""
    names = [
        character.templates[template_id].name
        for template_id in hireling.templates.values()
        if template_id in character.templates
    ]
    return f" ({' / '.join(names)})" if names else ""


def _player_lines(state: CampaignState, pcs: Sequence[Character]) -> list[str]:
    """The player character section of the GM's orientation. A single-player campaign keeps the
    original wording exactly; a shared campaign lists every player, where they are, and the
    people and things at each of their places."""
    if len(pcs) <= 1:
        pc = pcs[0] if pcs else None
        if pc is None:
            return []
        lines: list[str] = []
        if pc.pronouns:
            lines.append(f"Pronouns: {pc.name}, {pc.pronouns}.")
        if pc.defense_tracked:
            lines.append(
                f"Armor: {pc.armor}; worn armor: {pc.equipped_armor or 'none'}; "
                f"wielded shield: {pc.equipped_shield or 'none'}."
            )
        if pc.dead:
            where = f" the body lies at {pc.location}." if pc.location is not None else ""
            lines.append(f"Player character {pc.name} is dead;{where}".rstrip(".") + ".")
        elif pc.retired:
            lines.append(f"Player character {pc.name} has left the story.")
        elif pc.location is None:
            lines.append(
                f"Player character: {pc.name}, not yet placed; place them with move_actor on "
                "your first turn."
            )
        else:
            lines.append(f"Player character: {pc.name}, at {pc.location}.")
            lines.extend(_place_here_lines(state, pc.location, "NPCs here", "Objects here"))
            lines.extend(_known_here_lines(state, pc.location))
        return lines

    lines = ["Player characters:"]
    for pc in pcs:
        lines.append(f"- {pc.name} ({_player_controller(pc)}).")
        if pc.pronouns:
            lines.append(f"  Pronouns: {pc.name}, {pc.pronouns}.")
        if pc.defense_tracked:
            lines.append(
                f"  Armor: {pc.name}, {pc.armor}; worn armor: {pc.equipped_armor or 'none'}; "
                f"wielded shield: {pc.equipped_shield or 'none'}."
            )
        if pc.dead:
            where = f" the body lies at {pc.location}." if pc.location is not None else ""
            lines.append(f"  {pc.name} is dead;{where}".rstrip(".") + ".")
        elif pc.retired:
            lines.append(f"  {pc.name} has left the story.")
        elif pc.location is None:
            lines.append(
                f"  {pc.name} is not yet placed; bring them into the scene with move_actor at "
                "the next suitable moment."
            )
        else:
            lines.append(f"  {pc.name} is at {pc.location}.")
    seen_locations: set[str] = set()
    for pc in pcs:
        if pc.retired or pc.location is None or pc.location in seen_locations:
            continue
        seen_locations.add(pc.location)
        lines.extend(
            _place_here_lines(
                state,
                pc.location,
                f"NPCs at {pc.location}",
                f"Objects at {pc.location}",
            )
        )
        lines.extend(_known_here_lines(state, pc.location))
    return lines


def _known_here_lines(state: CampaignState, location: str) -> list[str]:
    """The player's current notes on the people in this scene. The GM sees what the Characters
    page shows, so a stale summary or relationship can be refreshed when this turn changes it."""
    known = [
        knowledge
        for npc in _npcs_at(state, location)
        if (knowledge := state.known.get(name_key(npc.name))) is not None
    ]
    if not known:
        return []
    lines = ["What the player knows of the people here:"]
    for knowledge in sorted(known, key=lambda item: item.name.casefold()):
        detail = (
            f'summary "{_excerpt(knowledge.summary, 160)}"'
            if knowledge.summary
            else "no player-facing summary yet"
        )
        detail += (
            f'; relationship "{_excerpt(knowledge.relationship, 120)}"'
            if knowledge.relationship
            else "; no relationship recorded"
        )
        lines.append(f"- {knowledge.name}: {detail}.")
    lines.append(
        "When this action changes what the player knows of anyone here, refresh their summary "
        "with describe_character and their relationship or whereabouts with update_npc_knowledge "
        "in this step."
    )
    return lines


def _excerpt(text: str, limit: int) -> str:
    """One line of text, cut to `limit` characters with an ellipsis when it is longer."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _npc_state_name(npc: Character) -> str:
    """An NPC as the turn orientation lists them: the name, its handle, and the traits a player can
    see. The personality is there so the GM can weigh how likely the NPC is to speak unprompted."""
    tags = [npc.species] if npc.species else []
    if npc.story_only:
        tags.append("story only, no stats yet")
    if npc.dead:
        tags.append("dead body")
    elif npc.defeated:
        tags.append("defeated" if npc.important else "body")
    elif npc.personality:
        tags.append(npc.personality)
    handle = f" [{npc.ref}]" if npc.ref else ""
    return f"{npc.name}{handle} ({'; '.join(tags)})" if tags else f"{npc.name}{handle}"


# A crowded place would otherwise repeat every statblock in every prompt. The rest stay a
# lookup away.


def npc_stat_line(
    state: CampaignState,
    name: str,
    spec: CharacterSpec,
    combat: CombatRules,
    monsters: Mapping[str, MonsterTemplate] | None,
) -> str | None:
    """One NPC's combat facts for the turn orientation, or None when it has no stats. The GM
    sees these every turn, so a fight or a social scene does not need a get_statblock round for
    facts already here."""
    character = state.characters.get(name_key(name))
    if character is None or character.kind != NPC_KIND or not character.stats:
        return None
    parts: list[str] = []
    hp = hit_points(character, combat.hit_pool)
    if hp is not None:
        parts.append(f"HP {hp[0]}/{hp[1]}")
    for line in _combat_lines(character, spec, combat, monsters):
        if line.startswith(("Armor:", "Attacks:", "Attacks per action:", "Status:")):
            parts.append(line)
    return f"{character.name} [{character.ref}]: {'; '.join(parts)}." if parts else None


def _npc_stat_lines(
    state: CampaignState,
    names: Sequence[str],
    spec: CharacterSpec,
    combat: CombatRules,
    monsters: Mapping[str, MonsterTemplate] | None,
    heading: str,
) -> list[str]:
    """The combat facts of the NPCs worth showing, with a note that no lookup is needed."""
    seen: set[str] = set()
    lines: list[str] = []
    for name in names:
        key = name_key(name)
        if key in seen:
            continue
        seen.add(key)
        line = npc_stat_line(state, name, spec, combat, monsters)
        if line is None:
            continue
        lines.append(f"- {line}")
    if not lines:
        return []
    lines.append("Do not call get_statblock for an NPC listed above; its combat facts are here.")
    return [heading, *lines]


def _place_here_lines(
    state: CampaignState, location: str, npc_heading: str, object_heading: str
) -> list[str]:
    """The NPCs, their personalities, their pronouns, the objects, and the nested places at one
    location."""
    lines: list[str] = []
    names = [_npc_state_name(npc) for npc in _npcs_at(state, location)]
    lines.append(f"{npc_heading}: {', '.join(names) if names else 'none'}.")
    for npc in _npcs_at(state, location):
        if npc.pronouns:
            lines.append(f"Pronouns: {npc.name}, {npc.pronouns}.")
    things = [o.contents for o in visible_objects(state, location)]
    if things:
        lines.append(f"{object_heading}: {'; '.join(things)}.")
    here = _place_named(state, location)
    if here.majority_species == MIXED_PEOPLES:
        lines.append(f"{here.name} has no single majority people; many peoples live here.")
    elif here.majority_species:
        lines.append(f"{here.name} is mostly {here.majority_species}.")
    if here.parent is not None:
        lines.append(f"{here.name} is inside {here.parent}.")
    inside = [_place_named(state, name) for name in _children_of(state, here.name)]
    if inside:
        rooms = ", ".join(
            f"{room.name} ({'discovered' if room.discovered else 'not yet discovered'})"
            for room in inside
        )
        lines.append(f"Places inside {here.name}: {rooms}.")
    return lines


def _local_map_lines(
    state: CampaignState,
    grid: EncounterGrid | None,
    terrain: Mapping[str, EncounterTerrain] | None,
    encounter_objects: Mapping[str, EncounterObject] | None,
    pc: Character,
) -> list[str]:
    """The local map outside an encounter, so the GM sees the logical position of everyone
    placed on it. Only tokens place a character; an unplaced one is listed without a cell."""
    view = encounters.local_map_view(
        state, grid, terrain, encounter_objects, state.characters, pc.location
    )
    if view is None:
        return []
    lines = [
        (
            f"Local map: {view['map']} at {view['location']}, {view['columns']} by "
            f"{view['rows']} cells, columns and rows counted from 0 at the top left, each cell a "
            f"few paces across. {view['description']}"
        )
    ]
    if view["background"] is not None:
        lines.append(_terrain_sentence("Background", view["background"]))
    background_name = (view["background"] or {}).get("name", "")
    marks = _map_marks_summary(view["marked_cells"], background_name)
    if marks:
        lines.append(f"Objects and terrain on the map: {marks}.")
    unplaced: list[str] = []
    for who in view["participants"]:
        cell = who["cell"]
        if cell is None:
            lines.append(f"- {who['name']} ({who['kind']}), not yet placed.")
            unplaced.append(who["name"])
        else:
            lines.append(f"- {who['name']} ({who['kind']}), column {cell[0]}, row {cell[1]}.")
    if unplaced:
        lines.append(
            "Place every unplaced character with place_map_token before narrating where they stand."
        )
    lines.append(
        "Whenever the player's message takes a character toward a person or thing, across the "
        "room, or to a door, move that character's token with place_map_token in this state step "
        "and before the narration, onto a free cell beside what they approach; a message that "
        "also speaks or acts still moves them. A token left in the old cell contradicts the "
        "narration the player sees."
    )
    return lines


def _map_marks_summary(cells: Sequence[dict[str, Any]], background: str = "") -> str:
    """What a local map holds, counted by name: "Table x6, Wall (blocks) x54". Terrain that
    matches the background is already named once, so it is left out of the count."""
    counts: dict[str, int] = {}
    for cell in cells:
        if cell["object"]:
            name = f"{cell['object']} (blocks)" if cell["blocks"] else cell["object"]
        elif cell["terrain"] and cell["terrain"] != background:
            name = f"{cell['terrain']} (difficult)" if cell["difficult"] else cell["terrain"]
        else:
            continue
        counts[name] = counts.get(name, 0) + 1
    return ", ".join(f"{name} x{count}" for name, count in sorted(counts.items()))


def _encounter_lines(
    state: CampaignState,
    grid: EncounterGrid | None,
    combat: CombatRules | None,
    terrain: Mapping[str, EncounterTerrain] | None = None,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
    character: CharacterSpec | None = None,
    monsters: Mapping[str, MonsterTemplate] | None = None,
    gm_plays_hirelings: bool = False,
) -> list[str]:
    view = encounters.encounter_view(state, grid, combat, terrain, encounter_objects)
    if view is None:
        return []
    scale = f" Each cell is {grid.cell_feet} feet." if grid is not None else ""
    lines = [
        f"Encounter in progress on the map {view['map']} at {view['location']}, round {view['round']}.",
        (
            f"Map: {view['columns']} by {view['rows']} cells, columns and rows counted from 0 "
            f"at the top left.{scale} {view['description']}"
        ),
    ]
    if view["background"] is not None:
        lines.append(_terrain_sentence("Background", view["background"]))
    if view["marked_cells"]:
        marked = [_marked_cell_text(cell) for cell in view["marked_cells"]]
        lines.append("Marked cells: " + "; ".join(marked) + ".")
    if view["awaiting_initiative"]:
        if combat is not None and combat.initiative is not None:
            # An engine-rolled initiative, individual (D&D) or by side (WWN), settles the whole
            # order from one tool call. Only a save-based rule set asks each player to roll.
            lines.append(
                "Initiative is not set yet. Roll it for every combatant with roll_initiative "
                "before the first turn."
            )
        else:
            waiting = ", ".join(view["awaiting_initiative"])
            lines.append(
                f"Initiative is not set yet. {waiting} must roll for initiative with "
                "player_initiative."
            )
    if view["side_initiative"] and not view["settled"]:
        lines.append(
            "Initiative is not set yet. Roll initiative for the sides with roll_initiative "
            "before the first turn."
        )
    if view["acting"] is not None:
        left: list[str] = []
        if view["attacks_left"] is not None:
            left.append(f"{view['attacks_left']} of {view['attacks_per_turn']} attacks")
        if view["moves_left"] is not None:
            left.append(f"{view['moves_left']} of {view['move_cells']} cells of movement")
        suffix = f", with {' and '.join(left)} left" if left else ""
        line = f"Taking their turn now: {view['acting']}{suffix}."
        actor = state.characters.get(name_key(str(view["acting"])))
        if view.get("gm_played") and actor is not None and actor.hireling:
            line += (
                " You play this hireling's turn; their attack happens only with hireling_attack, "
                "and the engine rolls their other dice."
            )
        elif not view.get("gm_played"):
            # The player controls this character. An action that does not name another
            # character belongs to the one whose turn is running, not to whoever might be
            # able to do it.
            line += (
                " The player controls this character: an action in the player's message that "
                "names no other character is theirs."
            )
        if not view["has_acted"]:
            line += " No attack or movement has been recorded for them yet this turn."
        lines.append(line)
    elif not view["awaiting_initiative"] and not (view["side_initiative"] and not view["settled"]):
        upcoming = next((who for who in view["participants"] if who["next"]), None)
        if upcoming is not None:
            lines.append(
                f"No one is taking a turn; {upcoming['name']} is next. The player presses "
                "Start for an NPC or a GM-played hireling; a player character's own turn starts "
                "on its own, and nobody acts before their turn begins."
            )
    if not view["participants"]:
        lines.append("No participants yet.")
    acting_cell = next(
        (who["cell"] for who in view["participants"] if who["acting"] and who["cell"]),
        None,
    )
    for who in view["participants"]:
        cell = who["cell"]
        where = f"column {cell[0]}, row {cell[1]}" if cell else "not yet placed"
        gap = ""
        if grid is not None and acting_cell is not None and cell is not None and not who["acting"]:
            cells = max(abs(cell[0] - acting_cell[0]), abs(cell[1] - acting_cell[1]))
            gap = f", {cells} cells ({cells * grid.cell_feet} feet) from {view['acting']}"
        kind = "player character" if who["is_pc"] else "NPC"
        status = f", {who['status']}" if who["status"] else ""
        if who.get("reactions_left") == 0:
            status += ", reaction spent"
        actor = state.characters.get(name_key(who["name"]))
        handle = f" [{actor.ref}]" if actor is not None and actor.ref else ""
        lines.append(
            f"- {who['number']}. {who['name']}{handle} ({kind}, {who['side']} side{status}), "
            f"{where}{gap}."
        )
    if character is not None and combat is not None:
        names = [who["name"] for who in view["participants"] if not who["is_pc"]]
        lines.extend(
            _npc_stat_lines(
                state,
                names,
                character,
                combat,
                monsters,
                "NPC combat stats in the encounter:",
            )
        )
    return lines


def _terrain_sentence(label: str, terrain: dict[str, Any]) -> str:
    difficult = (
        " It is difficult: each cell entered costs two moves." if terrain["difficult"] else ""
    )
    return f"{label} terrain: {terrain['name']}.{difficult}"


def _marked_cell_text(cell: dict[str, Any]) -> str:
    parts = []
    if cell["terrain"]:
        parts.append(f"{cell['terrain']}{' (difficult)' if cell['difficult'] else ''}")
    if cell["object"]:
        parts.append(f"{cell['object']}{' (blocks)' if cell['blocks'] else ''}")
    return f"column {cell['column']}, row {cell['row']}: {', '.join(parts)}"


def _location_entry(place: Place) -> dict[str, Any]:
    position = None
    if place.position is not None:
        position = {"x": place.position.x, "y": place.position.y}
    entry: dict[str, Any] = {
        "name": place.name,
        "description": place.description,
        "summary": place.summary,
        "discovered": place.discovered,
        "position_km": position,
        "parent": place.parent,
    }
    if place.majority_species:
        entry["majority_species"] = place.majority_species
    return entry


def _npcs_at(state: CampaignState, location: str) -> list[Character]:
    return [c for c in state.characters.values() if c.kind == NPC_KIND and c.location == location]


def _known_npc_views(
    state: CampaignState,
    pc: Character | None,
    place: Place | None,
    relations: Mapping[str, RelationRules] | None,
    creature_links: Mapping[str, str] | None = None,
) -> tuple[KnownNpcView, ...]:
    """Everyone the player has met, with the rule set's named relation where the player character
    holds one. The living come first and the fallen last, each by name. A known NPC whose record
    was removed is left out."""
    views = []
    for key, knowledge in state.known.items():
        npc = state.characters.get(key)
        if npc is None or npc.kind != NPC_KIND:
            continue
        relation = ""
        if pc is not None:
            for relation_id, names in pc.relations.items():
                if any(name_key(name) == key for name in names):
                    rules = relations.get(relation_id) if relations is not None else None
                    relation = rules.label if rules is not None else relation_id.capitalize()
                    break
        creature = npc.creature
        creature_entry = ""
        if creature_links is not None and creature:
            creature_entry = (
                creature_links.get(creature) or creature_links.get(name_key(creature)) or ""
            )
        views.append(
            KnownNpcView(
                name=knowledge.name,
                description=knowledge.description,
                personality=knowledge.personality,
                accent=knowledge.accent,
                quirks=knowledge.quirks,
                pronouns=knowledge.pronouns,
                relationship=knowledge.relationship,
                relation=relation,
                location=knowledge.location,
                here=place is not None and npc.location == place.name,
                dead=npc.dead,
                fallen=npc.dead or (npc.defeated and not npc.important),
                summary=knowledge.summary,
                creature=creature,
                creature_entry=creature_entry,
            )
        )
    views.sort(key=lambda view: (view.fallen, view.name.casefold()))
    return tuple(views)


def present_rules_text(state: CampaignState, rules: Mapping[str, str]) -> str:
    """The text of the rules attached to what is present: the place the player character is in,
    the NPCs there, defeated or not, and the items the player character carries. Empty when
    nothing is attached."""
    pc = state.pc()
    if pc is None:
        return ""
    sources: dict[str, list[str]] = {}
    if pc.location is not None:
        place = state.places.get(name_key(pc.location))
        if place is not None:
            for rule_id in place.rules:
                sources.setdefault(rule_id, []).append(place.name)
        for npc in _npcs_at(state, pc.location):
            for rule_id in npc.rules:
                sources.setdefault(rule_id, []).append(npc.name)
    for item in pc.items:
        for rule_id in item.rules:
            sources.setdefault(rule_id, []).append(item.name)
    lines = [
        f"- {rule_id} (from {', '.join(names)}): {rules.get(rule_id, '')}"
        for rule_id, names in sources.items()
    ]
    if not lines:
        return ""
    return "\n".join(
        [
            "These rules belong to the place, NPCs, and items present now. Follow them as written.",
            *lines,
        ]
    )


def _npcs_in_the_wind(state: CampaignState) -> list[str]:
    return sorted(
        c.name for c in state.characters.values() if c.kind == NPC_KIND and c.location is None
    )


def _npc_summary(npc: Character) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": npc.name,
        "location": npc.location,
        "description": npc.description,
        "personality": npc.personality,
        "accent": npc.accent,
        "quirks": list(npc.quirks),
        "pronouns": npc.pronouns,
        "defeated": npc.defeated,
    }
    if npc.species:
        entry["species"] = npc.species
    return entry


def _npc_words(npc: Character) -> list[str]:
    return [
        npc.name,
        npc.location or "",
        npc.species,
        npc.description,
        npc.personality,
        npc.accent,
        *npc.quirks,
    ]


def _flag_text(flags: Sequence[str]) -> str:
    """The flags of one attack as a suffix for the record, such as " (blast)", or "" if none."""
    return f" ({', '.join(flags)})" if flags else ""


def _sheet_of(character: Character) -> Sheet:
    return Sheet(
        stats=character.stats,
        templates=character.templates,
        features=character.features,
        items=character.template_items,
        fields=character.fields,
        class_levels=character.class_levels,
        counters=character.counters,
        skills=character.skills,
        feature_choices=character.feature_choices,
        stat_modifiers=character.stat_modifiers,
    )


def _is_stat_allocation_feature(feature: Feature) -> bool:
    """A feature that only records a stat-score allocation already shown in the stats."""
    return bool(feature.picks) and all(
        pick.kind == "stat" and pick.grant == "score" for pick in feature.picks
    )


def _feature_links(
    spec: CharacterSpec, character: Character, ability_entries: Mapping[str, str]
) -> tuple[FeatureLink, ...]:
    """The features a character has, with compendium links, in the rule set's order."""
    effective = custom_features.merged_features(spec, character)
    links = []
    seen: set[str] = set()
    for feature_id, feature in effective.items():
        if feature_id not in character.features:
            continue
        # A stat allocation is bookkeeping, already shown as the scores.
        if _is_stat_allocation_feature(feature):
            continue
        key = feature.name.casefold()
        if key in seen:
            continue
        seen.add(key)
        links.append(
            FeatureLink(
                id=feature_id,
                name=feature.name,
                entry=ability_entries.get(feature_id)
                or ability_entries.get(name_key(feature.name))
                or "",
                detail=_feature_choice_detail(spec, character, feature_id),
            )
        )
    return tuple(links)


def _feature_choice_detail(spec: CharacterSpec, character: Character, feature_id: str) -> str:
    """The readable values a feature's choices took, such as "Longsword, Javelin". A pattern
    entry only records the shape of an ability-score increase, so it is left out."""
    return ", ".join(
        choice_value_name(spec, value)
        for key, values in character.feature_choices.items()
        if key.startswith(f"{feature_id}:") and not key.endswith(":pattern")
        for value in values
    )


def _feature_counter_id(spec: CharacterSpec, feature: Feature) -> str:
    """The counter a feature spends, named directly or by the feature's own name."""
    if feature.resource_counter:
        return feature.resource_counter
    for counter_id, rules in spec.counters.items():
        if rules.label.casefold() == feature.name.casefold():
            return counter_id
    return ""


def _feature_cost(spec: CharacterSpec, feature: Feature) -> str:
    """The action and resource cost a feature shows beside its name."""
    labels: list[str] = []
    if feature.turn_resource:
        labels.append(feature.turn_resource.replace("_", " ").capitalize())
    counter_id = _feature_counter_id(spec, feature)
    if counter_id:
        counter = spec.counters.get(counter_id)
        label = counter.label if counter is not None else counter_id
        if label.casefold() != feature.name.casefold():
            labels.append(label)
    if feature.reactions:
        labels.append("Reaction")
    return " · ".join(dict.fromkeys(labels))


def _sheet_ability_sections(
    spec: CharacterSpec,
    character: Character,
    ability_entries: Mapping[str, str],
    tag_icons: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Split the character's features and spells into the parts a player reads first: spells by
    slot level, active features, passive features, and tool training."""
    icons = tag_icons or {}
    effective = custom_features.merged_features(spec, character)
    prepared = character.marks.get("prepared")
    by_class = character.marks.get("prepared_by_class")
    if isinstance(prepared, list):
        prepared_ids: set[str] | None = {str(item) for item in prepared}
    elif isinstance(by_class, Mapping) and by_class:
        prepared_ids = {
            str(item)
            for entries in by_class.values()
            if isinstance(entries, list)
            for item in entries
        }
    else:
        # A sheet with no preparation mark keeps every known spell prepared.
        prepared_ids = None
    always_choices = always_prepared_spells(spec, character)
    always_marked = character.marks.get("always_prepared")
    if isinstance(always_marked, (list, tuple)):
        always_choices.update(str(item) for item in always_marked)
    active: list[SheetFeature] = []
    passive: list[SheetFeature] = []
    spells_by_level: dict[int, list[SheetSpell]] = {}
    tools: list[str] = []
    seen_tools: set[str] = set()
    seen: set[str] = set()
    for feature_id, feature in effective.items():
        if feature_id not in character.features:
            continue
        for tool in feature.tool_training:
            key = tool.casefold()
            if key not in seen_tools:
                seen_tools.add(key)
                tools.append(tool)
        entry = ability_entries.get(feature_id) or ability_entries.get(name_key(feature.name)) or ""
        if feature.feature_type == "spell":
            is_prepared = (
                (prepared_ids is None or feature_id in prepared_ids)
                or feature.always_prepared
                or feature_id in always_choices
            )
            spells_by_level.setdefault(feature.rank, []).append(
                SheetSpell(
                    name=feature.name,
                    level=feature.rank,
                    entry=entry,
                    prepared=is_prepared,
                    icon=feature_icon(feature, icons, "rune-circle"),
                    id=feature_id,
                )
            )
            continue
        if _is_stat_allocation_feature(feature):
            continue
        key = feature.name.casefold()
        if key in seen:
            continue
        seen.add(key)
        item = SheetFeature(
            name=feature.name,
            entry=entry,
            cost=_feature_cost(spec, feature),
            detail=_feature_choice_detail(spec, character, feature_id),
            icon=feature_icon(feature, icons, "skill"),
        )
        if feature.turn_resource or _feature_counter_id(spec, feature) or feature.reactions:
            active.append(item)
        else:
            passive.append(item)
    slots: dict[int, int] = {}
    for counter_id in spec.counters:
        if not counter_id.startswith("slot_"):
            continue
        try:
            level = int(counter_id.removeprefix("slot_"))
        except ValueError:
            continue
        rules = spec.counters[counter_id]
        slots[level] = int(character.counters.get(counter_id, rules.initial))
    groups = []
    for level in sorted(spells_by_level):
        groups.append(
            SheetSpellGroup(
                label="Cantrips" if level == 0 else f"Level {level}",
                slots=slots.get(level) if level else None,
                spells=tuple(spells_by_level[level]),
            )
        )
    return {
        "active_features": tuple(active),
        "passive_features": tuple(passive),
        "spell_groups": tuple(groups),
        "tools": tuple(tools),
    }


def _prepared_links(
    spec: CharacterSpec, character: Character, ability_entries: Mapping[str, str]
) -> tuple[FeatureLink, ...]:
    """The features a character set aside for the day. Worlds Without Number records prepared
    spells in the `prepared` mark as feature ids."""
    chosen = character.marks.get("prepared")
    if not isinstance(chosen, list):
        return ()
    links = []
    for feature_id in chosen:
        feature = spec.features.get(str(feature_id))
        if feature is None:
            continue
        links.append(
            FeatureLink(
                id=feature.id,
                name=feature.name,
                entry=ability_entries.get(feature.id)
                or ability_entries.get(name_key(feature.name))
                or "",
            )
        )
    return tuple(links)


def _reaction_links(spec: CharacterSpec, character: Character) -> tuple[ReactionLink, ...]:
    """The limited reactions a character has, with their remaining uses."""
    effective = custom_features.merged_features(spec, character)
    return tuple(
        ReactionLink(
            feature=feature.id,
            name=feature.name,
            text=reaction.sheet or reaction_effect_text(reaction, feature),
            uses=reaction.uses,
            used=character.reaction_uses.get(
                f"{reaction.reset}:{feature.id}:{reaction.shared or reaction.id}", 0
            ),
            reset=reaction.reset,
        )
        for feature in effective.values()
        if feature.id in character.features
        for reaction in feature.reactions
        if reaction.uses > 0
    )


def _controlled_hirelings(state: CampaignState, pc: Character | None) -> tuple[Character, ...]:
    """Every hireling the player plays for, wherever it is. A hireling's employer may be any
    character the player controls, so a hireling of a hireling is included too."""
    if pc is None:
        return ()
    player_id = state.owner_of(pc)
    if player_id is None:
        return ()
    found = []
    for character in state.characters.values():
        if not character.hireling or character.kind != PC_KIND:
            continue
        employer = state.named(character.employer)
        if not isinstance(employer, Character) or not state.owned_by(employer, player_id):
            continue
        found.append(character)
    return tuple(sorted(found, key=lambda character: name_key(character.name)))


def _harm_track(
    spec: CharacterSpec,
    character: Character,
    counters: Mapping[str, CounterRules] | None = None,
) -> dict[str, object]:
    """The harm counter as a sheet track, when the rule set has one."""
    reference = spec.counters.get("harm")
    rules = counters.get("harm") if counters is not None else None
    if reference is None and rules is None:
        return {}
    initial = reference.initial if reference is not None else rules.initial
    maximum = rules.maximum if rules is not None else reference.maximum
    return {
        "harm": character.counters.get("harm", initial),
        "harm_max": maximum,
        "harm_thresholds": tuple(sorted(rules.thresholds)) if rules is not None else (),
    }


def character_sheet_view(
    spec: CharacterSpec,
    character: Character,
    *,
    conditions: Mapping[str, ConditionRules] | None = None,
    counters: Mapping[str, CounterRules] | None = None,
    ability_entries: Mapping[str, str] | None = None,
    sheet_entries: Mapping[str, str] | None = None,
    hp_stat: str | None = None,
    level_up: LevelUpRules | None = None,
    options: Mapping[str, Any] | None = None,
    quick_actions: QuickActionContext | None = None,
    hooks: Hooks | None = None,
    rule_data: Mapping[str, object] | None = None,
    wage_currency: str = "",
    description: str = "",
    status_hooks: Hooks | None = None,
) -> CharacterSheetView:
    """One character's readable sheet view, shared by the Character panel and the statblock
    dialog."""
    ability_entries = ability_entries or {}
    sheet_entries = sheet_entries or {}
    lines = _sheet_text(spec, character).splitlines()
    if conditions is not None:
        lines += _status_lines(character, conditions, None, status_hooks, None)
    tag_icons = quick_actions.rules.tag_icons if quick_actions is not None else {}
    sections = {
        **_sheet_sections(
            spec,
            lines,
            sheet_entries,
            _level_progress(level_up, options or {}, character, counters),
            hireling_employer=character.employer if character.hireling else "",
        ),
        **_sheet_ability_sections(spec, character, ability_entries, tag_icons),
    }
    pools = _resource_pools(
        spec,
        character,
        sections["resources"],
        hooks=hooks,
        rule_data=rule_data,
        tag_icons=tag_icons,
        counters=counters,
    )
    if sections["resources"]:
        pool_icons = {pool.label.casefold(): pool.icon for pool in pools if pool.icon}
        sections["resources"] = tuple(
            replace(
                resource,
                icon=pool_icons.get(resource.label.casefold())
                or keyword_icon(resource.label)
                or "rune-circle",
            )
            for resource in sections["resources"]
        )
    actions = (
        _quick_actions(spec, character, quick_actions, pools) if quick_actions is not None else ()
    )
    action_pool_ids = {action.resource_id for action in actions if action.resource_id}
    pools = tuple(replace(pool, in_actions=pool.id in action_pool_ids) for pool in pools)
    points = hit_points(character, hp_stat)
    wage = ""
    if character.hireling:
        wage = (
            f"{character.wage} {wage_currency} a day"
            if wage_currency
            else f"{character.wage} a day"
        )
    return CharacterSheetView(
        name=character.name,
        pronouns=character.pronouns or "",
        description=description,
        sheet=lines,
        hp=points[0] if points is not None else None,
        hp_max=points[1] if points is not None else None,
        **_harm_track(spec, character, counters),
        defense=character.armor if character.defense_tracked else None,
        abilities=_feature_links(spec, character, ability_entries),
        prepared=_prepared_links(spec, character, ability_entries),
        reactions=_reaction_links(spec, character),
        dead=character.dead,
        location=character.location or "",
        employer=character.employer,
        wage=wage,
        sheet_links=sheet_entries,
        quick_actions=actions,
        action_groups=_action_groups(actions),
        pinned_actions=_pinned_actions(actions, character),
        resource_pools=pools,
        **sections,
    )


def _hireling_sheets(
    hirelings: tuple[Character, ...],
    spec: CharacterSpec,
    conditions: Mapping[str, ConditionRules] | None,
    counters: Mapping[str, CounterRules] | None,
    ability_entries: Mapping[str, str],
    sheet_entries: Mapping[str, str],
    *,
    wage_currency: str = "",
    hp_stat: str | None = None,
    level_up: LevelUpRules | None = None,
    options: Mapping[str, Any] | None = None,
    quick_actions: QuickActionContext | None = None,
    hooks: Hooks | None = None,
    rule_data: Mapping[str, object] | None = None,
) -> tuple[CharacterSheetView, ...]:
    """Every hireling's sheet, with the same detail as the player's own sheet."""
    return tuple(
        character_sheet_view(
            spec,
            character,
            conditions=conditions,
            counters=counters,
            ability_entries=ability_entries,
            sheet_entries=sheet_entries,
            hp_stat=hp_stat,
            level_up=level_up,
            options=options,
            quick_actions=quick_actions,
            hooks=hooks,
            rule_data=rule_data,
            status_hooks=hooks,
            wage_currency=wage_currency,
            description=character.summary or character.description,
        )
        for character in hirelings
    )


def _item_icons(spec: CharacterSpec) -> dict[str, str]:
    """The icon each item names, by that item's name key."""
    return {name_key(item.name): item.icon for item in spec.items.values() if item.icon}


QUICK_ACTION_GROUPS: tuple[tuple[str, str], ...] = (
    ("weapons", "Weapons"),
    ("spells", "Spells"),
    ("abilities", "Abilities"),
    ("items", "Items"),
    ("say", "Say"),
)


_SLOT_ORDINALS = {
    1: "1st",
    2: "2nd",
    3: "3rd",
    4: "4th",
    5: "5th",
    6: "6th",
    7: "7th",
    8: "8th",
    9: "9th",
}
_POOL_EXCLUDED_COUNTERS = frozenset({"xp", "level", "harm", "death_saves", "death_successes"})


def _resource_pools(
    spec: CharacterSpec,
    character: Character,
    sheet_resources: Sequence[SheetResource],
    *,
    hooks: Hooks | None = None,
    rule_data: Mapping[str, object] | None = None,
    tag_icons: Mapping[str, str] | None = None,
    counters: Mapping[str, CounterRules] | None = None,
) -> tuple[ResourcePool, ...]:
    """The character's spendable pools for the resource bar above the message box.

    A rule set's `resource_maximums` hook gives the full size of spell slots, Pact Magic slots,
    class resources, and Hit Point Dice; rule sets without the hook fall back to the catalogue
    counter's own maximum. Slots come first in spell-level order, then the other pools in the
    rule set's counter order."""
    maxima: dict[str, int] = {}
    hook_context = HookContext(None, None, hooks, None, rule_data=rule_data or {})
    found = call_hook(hooks, "resource_maximums", hook_context, character, default={})
    if isinstance(found, Mapping):
        for key, raw in found.items():
            try:
                maximum = int(raw)
            except (TypeError, ValueError):
                continue
            if maximum > 0:
                maxima[str(key)] = maximum
    icons = tag_icons or {}
    effective = custom_features.merged_features(spec, character)

    def feature_for(counter_id: str) -> Feature | None:
        for feature_id, feature in effective.items():
            if (
                feature_id in character.features
                and _feature_counter_id(spec, feature) == counter_id
            ):
                return feature
        return None

    def build(counter_id: str, maximum: int, *, slot: bool = False) -> ResourcePool:
        rules = spec.counters.get(counter_id)
        label = rules.label if rules is not None else counter_id.replace("_", " ").title()
        left = int(character.counters.get(counter_id, rules.initial if rules is not None else 0))
        if counter_id.startswith("slot_"):
            try:
                level = int(counter_id.removeprefix("slot_"))
            except ValueError:
                level = 0
            short = _SLOT_ORDINALS.get(level, str(level))
        elif counter_id == "pact_slots":
            short = "Pact"
        else:
            short = ""
        feature = feature_for(counter_id)
        icon = feature_icon(feature, icons, "") if feature is not None else ""
        detail_rules = counters.get(counter_id) if counters is not None else None
        detail = detail_rules.description.strip() if detail_rules is not None else ""
        description = f"{detail} {left} of {maximum} left.".strip()
        return ResourcePool(
            id=counter_id,
            label=label,
            left=left,
            maximum=maximum,
            kind="slot" if slot or counter_id.startswith("slot_") else "pool",
            short=short,
            icon=icon,
            description=description,
        )

    def is_slot_counter(key: str) -> bool:
        return key == "pact_slots" or (
            key.startswith("slot_") and key.removeprefix("slot_").isdigit()
        )

    slot_ids = sorted(
        (key for key in maxima if is_slot_counter(key)),
        key=lambda key: (
            key == "pact_slots",
            int(key.removeprefix("slot_")) if key.startswith("slot_") else 0,
        ),
    )
    pools: list[ResourcePool] = [build(key, maxima[key], slot=True) for key in slot_ids]
    seen = {pool.id for pool in pools}
    other_ids = [
        key
        for key in spec.counters
        if key in maxima and key not in seen and key not in _POOL_EXCLUDED_COUNTERS
    ]
    other_ids += [
        key
        for key in maxima
        if key not in seen and key not in other_ids and key not in _POOL_EXCLUDED_COUNTERS
    ]
    for key in other_ids:
        pools.append(build(key, maxima[key]))
        seen.add(key)
    # Rule sets without the maxima hook, or counters it does not report, still show the sheet's
    # own resources when their catalogue counter declares a maximum.
    for resource in sheet_resources:
        counter_id = next(
            (key for key, rules in spec.counters.items() if rules.label == resource.label),
            "",
        )
        if not counter_id or counter_id in seen or counter_id in _POOL_EXCLUDED_COUNTERS:
            continue
        rules = spec.counters.get(counter_id)
        maximum = rules.maximum if rules is not None else None
        if maximum is None or maximum <= 0:
            continue
        pools.append(build(counter_id, int(maximum)))
        seen.add(counter_id)
    return tuple(pools)


def _action_groups(
    actions: Sequence[QuickAction],
) -> tuple[tuple[str, tuple[QuickAction, ...]], ...]:
    """The action palette's groups in reading order, with empty groups left out."""
    groups = []
    for key, label in QUICK_ACTION_GROUPS:
        items = tuple(action for action in actions if action.group == key)
        if items:
            groups.append((label, items))
    return tuple(groups)


def _pinned_actions(
    actions: Sequence[QuickAction], character: Character
) -> tuple[QuickAction, ...]:
    """The actions pinned to the character's bar, in pinned order. A stale pinned id from an
    action the character no longer has is skipped."""
    by_id = {action.id: action for action in actions}
    return tuple(by_id[action_id] for action_id in character.pinned_actions if action_id in by_id)


def _quick_actions(
    spec: CharacterSpec,
    character: Character,
    context: QuickActionContext,
    resource_pools: Sequence[ResourcePool] = (),
) -> tuple[QuickAction, ...]:
    """Every action the palette offers one character: each carried weapon, an unarmed attack
    when the rule set has one, the spells they can cast, the abilities they can use, their
    consumables, and Say. The same data that fills the sheet decides what is offered, so every
    rule set gets the palette; a rule set only changes the wording or names passive features
    that still count as abilities."""
    rules = context.rules
    item_icons = _item_icons(spec)
    templates = {name_key(entry.name): entry for entry in spec.items.values()}
    pools = {pool.id: pool for pool in resource_pools}
    pinned_ids = set(character.pinned_actions)
    actions: list[QuickAction] = []
    seen: set[str] = set()

    def add(action: QuickAction, *, group: str, meta: str, resource_id: str = "") -> None:
        if action.id in seen:
            return
        seen.add(action.id)
        pool = pools.get(resource_id)
        actions.append(
            replace(
                action,
                order=len(actions),
                short=quick_actions_service.short_label(action.label),
                group=group,
                meta=meta,
                resource_id=pool.id if pool is not None else "",
                resource_left=pool.left if pool is not None else None,
                resource_max=pool.maximum if pool is not None else None,
                resource_kind=pool.kind if pool is not None else "",
                resource_label=pool.label if pool is not None else "",
                pinned=action.id in pinned_ids,
            )
        )

    def template(item: Item) -> ItemTemplate | None:
        return templates.get(name_key(item.name))

    def is_weapon(item: Item) -> bool:
        """A carried weapon. A rule set that deals fixed harm, such as Hordes, keeps that
        harm on its catalogue entry rather than on the carried item."""
        entry = template(item)
        return bool(item.damage or (entry is not None and (entry.damage or entry.harm)))

    def item_icon(item: Item) -> str:
        return (
            item_icons.get(name_key(item.name))
            or item_icon_id(item.kind, item.damage, context.item_kind_icons)
            or "generic-item"
        )

    for item in character.items:
        if item.condition == "broken":
            continue
        if is_weapon(item):
            entry = template(item)
            damage = item.damage or (entry.damage if entry is not None else "") or ""
            if damage:
                meta = f"Damage {damage}"
            elif entry is not None and entry.harm:
                meta = f"Harm {entry.harm}"
            else:
                meta = "Weapon"
            add(
                QuickAction(
                    id=f"weapon:{name_key(item.name)}",
                    label=item.name,
                    text=rules.attack.format(name=item.name),
                    icon=item_icon(item),
                ),
                group="weapons",
                meta=meta,
            )
    if context.unarmed:
        add(
            QuickAction(
                id="unarmed",
                label="Fists",
                text=rules.unarmed.format(name="fists"),
                icon="fist",
            ),
            group="weapons",
            meta="Unarmed strike",
        )
    prepared = character.marks.get("prepared")
    prepared_ids = {str(entry) for entry in prepared} if isinstance(prepared, list) else None
    always = character.marks.get("always_prepared")
    always_ids = {str(entry) for entry in always} if isinstance(always, list) else set()
    always_choices = always_prepared_spells(spec, character)
    seen_names: set[str] = set()
    for feature_id, feature in custom_features.merged_features(spec, character).items():
        if feature_id not in character.features:
            continue
        if feature.feature_type == "spell":
            if context.prepared_magic and feature.rank > 0:
                is_always = (
                    feature.always_prepared
                    or feature_id in always_ids
                    or feature_id in always_choices
                )
                if prepared_ids is not None and feature_id not in prepared_ids and not is_always:
                    continue
            slot_id = ""
            if feature.rank > 0:
                slot_id = f"slot_{feature.rank}"
                if slot_id not in pools and "pact_slots" in pools:
                    slot_id = "pact_slots"
            add(
                QuickAction(
                    id=f"spell:{feature_id}",
                    label=feature.name,
                    text=rules.spell.format(name=feature.name),
                    icon=feature_icon(feature, rules.tag_icons, "rune-circle"),
                ),
                group="spells",
                meta="Cantrip" if feature.rank == 0 else f"Level {feature.rank} spell",
                resource_id=slot_id,
            )
            continue
        if _is_stat_allocation_feature(feature):
            continue
        key = feature.name.casefold()
        if key in seen_names:
            continue
        counter_id = _feature_counter_id(spec, feature)
        usable = bool(
            feature.turn_resource
            or counter_id
            or feature.reactions
            or feature.feature_type in rules.ability_types
            or feature.tag in rules.ability_tags
        )
        if not usable:
            continue
        seen_names.add(key)
        add(
            QuickAction(
                id=f"ability:{feature_id}",
                label=feature.name,
                text=rules.ability.format(name=feature.name),
                icon=feature_icon(feature, rules.tag_icons, "skill"),
            ),
            group="abilities",
            meta=_feature_cost(spec, feature) or "Ability",
            resource_id=counter_id,
        )
    for item in character.items:
        if item.condition == "broken" or item.max_uses < 1 or is_weapon(item):
            continue
        uses = f"{item.uses} of {item.max_uses} uses" if item.max_uses else "Consumable"
        add(
            QuickAction(
                id=f"item:{name_key(item.name)}",
                label=item.name,
                text=rules.item.format(name=item.name),
                icon=item_icon(item),
            ),
            group="items",
            meta=uses,
        )
    # The one always-offered action: quotes with the caret between them, ready for a line.
    add(
        QuickAction(id="say", label="Say", text='""', icon="speech", caret=-1),
        group="say",
        meta="Speak in your own words",
    )
    # Recently used actions lead, in the order the campaign remembers. Everything else keeps
    # the rule set's default order.
    recent = {action_id: index for index, action_id in enumerate(character.quick_actions)}
    actions.sort(key=lambda action: (recent.get(action.id, len(recent)), action.order))
    return tuple(actions)


def _currency_views(spec: CharacterSpec, character: Character) -> tuple[CurrencyView, ...]:
    """The kinds of coin the character carries, in the rule set's order."""
    return tuple(
        CurrencyView(
            name=item.name,
            amount=character.currency[item_id],
            icon=item.icon or "",
        )
        for item_id, item in spec.items.items()
        if item.currency and item_id in character.currency
    )


PACK_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("weapons", "Weapons", "Weapon"),
    ("gear", "Gear & tools", "Gear"),
    ("consumables", "Consumables", "Consumable"),
    ("other", "Other", "Item"),
)


def _pack_category(item: PackItem, template: ItemTemplate | None) -> str:
    """Which card section an item belongs in. Weapons are the items that deal damage, and
    anything with finite uses is a consumable; everything else is gear. A stray special item
    with no catalogue entry goes under Other."""
    if item.damage or (template is not None and (template.damage or template.harm)):
        return "weapons"
    if item.uses or item.max_uses or (template is not None and (template.uses or template.healing)):
        return "consumables"
    if template is None and item.kind:
        return "other"
    return "gear"


def _pack_stack_key(item: PackItem) -> tuple[object, ...]:
    """The identity of one card stack: identical items share a card, while a worn torch and a
    serviceable one stay apart."""
    return (
        name_key(item.name),
        item.size,
        item.slots,
        item.uses,
        item.max_uses,
        item.kind,
        item.text,
        item.damage,
        item.ready,
        item.equipped,
        item.entry,
        item.loaded,
        item.capacity,
        item.caliber,
        item.condition,
        item.icon,
    )


def _pack_groups(
    items: Sequence[PackItem], templates: Mapping[str, ItemTemplate]
) -> tuple[PackGroup, ...]:
    """Arrange carried items into the card sections, stacking identical copies in carried
    order."""
    buckets: dict[str, dict[tuple[object, ...], PackStack]] = {}
    for item in items:
        template = templates.get(name_key(item.name))
        category = _pack_category(item, template)
        stacks = buckets.setdefault(category, {})
        key = _pack_stack_key(item)
        existing = stacks.get(key)
        if existing is None:
            stacks[key] = PackStack(item=item, count=1, slots=item.slots)
        else:
            stacks[key] = PackStack(
                item=existing.item,
                count=existing.count + 1,
                slots=existing.slots + item.slots,
            )
    groups = []
    for group_id, label, singular in PACK_GROUPS:
        stacks = tuple(buckets.get(group_id, {}).values())
        if not stacks:
            continue
        groups.append(
            PackGroup(
                id=group_id,
                label=label,
                singular=singular,
                stacks=stacks,
                item_count=sum(stack.count for stack in stacks),
                slots=sum(stack.slots for stack in stacks),
            )
        )
    return tuple(groups)


def _inventory_view(
    spec: CharacterSpec,
    character: Character,
    inventory: InventoryRules,
    links: Mapping[str, str],
    item_icons: Mapping[str, str],
    track_inventory: bool,
) -> CharacterInventoryView:
    """One character's pack, coins, and equipped armor, as the player sees them."""
    armor, shield = character.equipped_armor, character.equipped_shield
    items = []
    for item in character.items:
        equipped = ""
        if armor and same_item_name(item.name, armor):
            equipped, armor = "Worn", ""
        elif shield and same_item_name(item.name, shield):
            equipped, shield = "Wielded", ""
        items.append(
            PackItem(
                name=item.name,
                size=item.size,
                slots=item.slots,
                uses=item.uses,
                max_uses=item.max_uses,
                kind=item.kind,
                text=item.text,
                damage=item.damage,
                ready=item.ready,
                equipped=equipped,
                entry=links.get(item.name) or links.get(name_key(item.name)) or "",
                icon=item_icons.get(name_key(item.name), ""),
                loaded=item.loaded,
                capacity=item.capacity,
                caliber=item.caliber,
                condition=item.condition,
                ref=item.ref,
            )
        )
    templates = {name_key(template.name): template for template in spec.items.values()}
    used = inventory_service.used_slots(character)
    capacity = inventory_service.capacity_of(character, inventory, spec)
    percent = min(100, round(used / capacity * 100)) if track_inventory and capacity else 0
    pack = PackView(
        items=items,
        used=used,
        capacity=capacity,
        has_readied=bool(inventory.readied_stat or any(pool.ready for pool in inventory.pools)),
        tracked=track_inventory,
        groups=_pack_groups(items, templates),
        percent=percent,
        over_capacity=bool(track_inventory and capacity and used > capacity),
    )
    return CharacterInventoryView(
        name=character.name,
        pack=pack,
        currency=_currency_views(spec, character),
        employer=character.employer,
        location=character.location or "",
        dead=character.dead,
        armor=character.armor,
        equipped_armor=character.equipped_armor,
        equipped_shield=character.equipped_shield,
        defense_tracked=character.defense_tracked,
    )


def character_inventory_view(
    spec: CharacterSpec,
    character: Character,
    inventory: InventoryRules,
    links: Mapping[str, str],
    *,
    track_inventory: bool = True,
) -> CharacterInventoryView:
    """One character's pack as the player reads it, with the rule set's item icons."""
    return _inventory_view(spec, character, inventory, links, _item_icons(spec), track_inventory)


def inventory_item_detail(
    spec: CharacterSpec,
    character: Character,
    inventory: InventoryRules,
    links: Mapping[str, str],
    track_inventory: bool,
    item_key: str,
) -> tuple[CharacterInventoryView, PackGroup, PackStack] | None:
    """The pack view and the stack one inventory card names. `item_key` is the carried item's
    reference handle when it has one, or its name as a fallback for old or fixture items."""
    if not item_key:
        return None
    view = character_inventory_view(
        spec, character, inventory, links, track_inventory=track_inventory
    )
    for group in view.pack.groups:
        for stack in group.stacks:
            if stack.item.ref and stack.item.ref == item_key:
                return view, group, stack
    wanted = name_key(item_key)
    for group in view.pack.groups:
        for stack in group.stacks:
            if name_key(stack.item.name) == wanted:
                return view, group, stack
    return None


def _own_sheet_counter_hidden(character: Character, rules: CounterRules) -> bool:
    """Whether a counter is tracked for the character but kept off their own sheet. A hireling
    has no experience of their own: the hireling follows the employer's level."""
    if not character.hireling:
        return False
    return rules.id == "xp" or rules.label.casefold() == "experience"


def _own_sheet_hidden_counters(spec: CharacterSpec, character: Character) -> tuple[str, ...]:
    """The counter ids left off this character's own sheet."""
    return tuple(
        counter_id
        for counter_id, rules in spec.counters.items()
        if _own_sheet_counter_hidden(character, rules)
    )


def _sheet_text(spec: CharacterSpec, character: Character, *, include_fields: bool = True) -> str:
    """A character's sheet as text. A player character's sheet leaves out the rule set's
    statblock defaults: stats it derives with no inputs, such as a monster's Morale, which a
    statblock supplies to an NPC and a player character never uses. A stat the character has
    taken harm to shows its remaining value beside its score, so a wounded character reads as
    wounded. `include_fields=False` leaves out the character options, such as an NPC's goal,
    which are GM records. A hireling has no experience of its own, so that counter is left out;
    the hireling levels with their employer."""
    sheet = _sheet_of(character)
    if not include_fields:
        sheet = replace(sheet, fields={})
    own = {
        stat: value
        for stat, value in sheet.stats.items()
        if stat in spec.stats and not spec.stats[stat].sheet_hidden
    }
    if character.kind == PC_KIND:
        own = {stat: value for stat, value in own.items() if not _is_statblock_default(spec, stat)}
    effective = replace(spec, features=custom_features.merged_features(spec, character))
    text = describe(
        effective,
        replace(sheet, stats=own),
        show_all_counters=character.kind == PC_KIND or character.hireling,
        skip_counters=_own_sheet_hidden_counters(spec, character),
    )
    harmed = []
    for stat, taken in character.harm.items():
        if taken <= 0 or stat not in spec.stats:
            continue
        score = own.get(stat, character.stats.get(stat, 0))
        harmed.append(f"{spec.stats[stat].name} {current(character, stat)} of {score}")
    if harmed:
        text = f"{text}\nCurrent: {', '.join(harmed)}"
    return text


def _level_progress(
    level_up: LevelUpRules | None,
    options: Mapping[str, Any],
    character: Character,
    counters: Mapping[str, CounterRules] | None,
) -> LevelProgress | None:
    """The character's level progress, or None when the rule set has no levels."""
    if level_up is None or counters is None:
        return None
    return level_up.progress(options, character.counters, counters)


def _sheet_sections(
    spec: CharacterSpec,
    lines: Sequence[str],
    sheet_entries: Mapping[str, str],
    level_progress: LevelProgress | None = None,
    hireling_employer: str = "",
) -> dict[str, Any]:
    """Split the sheet text into the compact sections the play view renders. The text lines
    stay the complete record used by statblocks; this only decides what a player sees first."""
    identity: list[tuple[str, str]] = []
    flavor: list[tuple[str, str]] = []
    stats: list[SheetStat] = []
    skills: list[SheetSkill] = []
    resources: list[SheetResource] = []
    notes: list[str] = []
    conditions = ""
    counter_ids = {rules.label: counter_id for counter_id, rules in spec.counters.items()}
    stat_ids = {rules.name: stat_id for stat_id, rules in spec.stats.items()}
    flavor_labels = {entry.name for entry in spec.fields.values() if entry.flavor}
    skill_icons = {entry.name.casefold(): entry.icon for entry in spec.skills.values()}
    first_skill = spec.skill_progression.first_level if spec.skill_progression else 1
    in_features = False
    for line in lines:
        if line == "Features:":
            in_features = True
            continue
        if in_features and line.startswith("• "):
            continue
        if in_features:
            in_features = False
        if line.startswith("Stats: "):
            for part in line.removeprefix("Stats: ").split(", "):
                name, _, raw = part.rpartition(" ")
                stat = spec.stats.get(stat_ids.get(name, ""))
                if stat is None or stat.hidden or stat.sheet_hidden or stat.derived is not None:
                    continue
                if stat.id == "hp":
                    continue
                try:
                    value = int(raw)
                except ValueError:
                    continue
                modifier = stat.modifier(value) if stat.modifier_bands else None
                stats.append(SheetStat(name=stat.name, value=value, modifier=modifier))
            continue
        if line.startswith("Skills: "):
            for part in line.removeprefix("Skills: ").split(", "):
                name, _, raw = part.rpartition(" ")
                try:
                    level = int(raw)
                except ValueError:
                    continue
                skills.append(
                    SheetSkill(
                        name=name,
                        level=level,
                        expertise=level > first_skill,
                        entry=sheet_entries.get(name, ""),
                        icon=skill_icons.get(name.strip().casefold(), "skill"),
                    )
                )
            continue
        if line.startswith("Conditions:"):
            value = line.partition(": ")[2].strip()
            conditions = "" if value.casefold() == "none" else value
            continue
        if line.startswith("Current:"):
            notes.append(line)
            continue
        label, separator, value = line.partition(": ")
        if separator and label in counter_ids:
            counter_id = counter_ids[label]
            try:
                amount = int(value)
            except ValueError:
                continue
            if counter_id == "xp" and level_progress is not None:
                # Show what the next level needs; the bare total does not say how close it is.
                if level_progress.milestone:
                    identity.append(("Leveling", "Milestone (the GM decides)"))
                elif level_progress.next_xp is None:
                    identity.append((label, f"{amount:,} (highest level)"))
                elif amount >= level_progress.next_xp:
                    identity.append(
                        (label, f"{amount:,} / {level_progress.next_xp:,} (level ready)")
                    )
                else:
                    identity.append(
                        (
                            label,
                            (
                                f"{amount:,} / {level_progress.next_xp:,} "
                                f"({level_progress.to_next:,} to go)"
                            ),
                        )
                    )
            elif counter_id in ("level", "xp"):
                identity.append((label, value))
            elif not counter_id.startswith("slot_"):
                # Harm has its own pips track on the sheet, so it is not repeated as a chip.
                if counter_id == "harm" and "harm" in spec.counters:
                    continue
                # Advancement picks are spent on the advancement page, not a resource pool.
                if counter_id.endswith("_picks"):
                    continue
                entry = sheet_entries.get(label, "")
                if amount != 0 or counter_id == "hit_dice":
                    resources.append(SheetResource(label=label, value=amount, entry=entry))
            continue
        if separator and label in flavor_labels:
            # Appearance, biography, and other color belong in About, not in a chip row beside
            # the character's class and level.
            if value.strip():
                flavor.append((label, value))
            continue
        if separator and len(value) <= 120:
            identity.append((label, value))
    if hireling_employer and level_progress is not None:
        identity.append(("Levels with", hireling_employer))
    # A short role such as "Dwarf Cleric 3" or "Elf Wizard" puts the people before the class;
    # background, level, and experience stay as traits beside it. A multiclass sheet already
    # names its classes together, so its separate class kinds are not repeated in the role.
    species = next(
        (
            value
            for label in ("Species", "Ancestry")
            for current_label, value in identity
            if current_label == label
        ),
        "",
    )
    if any(label == "Classes" for label, _value in identity):
        class_value = next(value for label, value in identity if label == "Classes")
        used_role_labels = {"Classes"}
    elif any(label == "Playbook" for label, _value in identity):
        class_value = next(value for label, value in identity if label == "Playbook")
        used_role_labels = {"Playbook"}
    else:
        class_value = " ".join(
            value for label, value in identity if label in ("Class", "Second Class")
        )
        used_role_labels = {"Class", "Second Class"}
    role_parts = [part for part in (species, class_value) if part]
    if species:
        used_role_labels |= {"Species", "Ancestry"}
    traits = tuple((label, value) for label, value in identity if label not in used_role_labels)
    return {
        "identity": tuple(identity),
        "role": " ".join(role_parts).strip(),
        "traits": traits,
        "flavor": tuple(flavor),
        "stats": tuple(stats),
        "skills": tuple(skills),
        "resources": tuple(resources),
        "conditions": conditions,
        "notes": tuple(notes),
    }


def _is_statblock_default(spec: CharacterSpec, stat: str) -> bool:
    """A derived stat with no inputs is a value a statblock supplies, not one computed from the
    character's own scores, skills, counters, or templates."""
    found = spec.stats.get(stat)
    if found is None or found.derived is None:
        return False
    derived = found.derived
    return not any(
        (
            derived.plus,
            derived.minus_counters,
            derived.best_modifier,
            derived.best_score,
            derived.plus_skills,
            derived.plus_skill_picks,
            derived.minus_best_modifier,
            derived.minus_templates,
        )
    )


def _place_named(state: CampaignState, name: str) -> Place:
    entry = state.named(name)
    if isinstance(entry, Character):
        raise InvalidInput(f"{entry.name!r} is a character, not a place")
    if not isinstance(entry, Place):
        raise InvalidInput(_no_ref(state, "place", name))
    return entry


def _no_ref(state: CampaignState, kind: str, ref: str) -> str:
    """What to say when a ref names nothing: the refs that would have worked."""
    refs = [entity.ref for entity in state.refs.by_ref.values() if entity.kind_of == kind]
    if not refs:
        return f"there is no {kind} with ref {ref!r}; no {kind} has been created yet"
    shown = ", ".join(sorted(refs)[:12])
    return f"there is no {kind} with ref {ref!r}; the {kind} refs are {shown}"


def _children_of(state: CampaignState, name: str) -> list[str]:
    return sorted(p.name for p in state.places.values() if p.parent == name)


def _character_named(state: CampaignState, name: str) -> Character:
    entry = state.named(name)
    if isinstance(entry, Place):
        raise InvalidInput(f"{entry.name!r} is a place, not a character")
    if not isinstance(entry, Character):
        raise InvalidInput(_no_ref(state, "character", name))
    return entry
