"""Places, characters, and notes: the world that a campaign's GM edits.

Writes check the campaign's current state, record events, and commit. Reads work on a state that
is already folded from the log. Problems the model can fix are raised as `InvalidInput`, and their
messages are returned to the model as they are."""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import Engine
from sqlmodel import Session

from cygnusloom.content.character import (
    CharacterSpec,
    Feature,
    ItemTemplate,
    TableOption,
)
from cygnusloom.content.library import (
    TABLE_GENRES,
    TONES,
    AdvancementRules,
    CampaignClockDefinition,
    CheckRules,
    ClockRules,
    CombatRules,
    ConditionRules,
    ContentLibrary,
    CounterRules,
    DiceTable,
    EncounterGrid,
    EncounterObject,
    EncounterTemplate,
    EncounterTerrain,
    FactionAssetDefinition,
    Hooks,
    HousekeepingRules,
    ImprovementDefinition,
    InventoryRules,
    JourneyRules,
    LevelUpRules,
    MagicRules,
    MapStyle,
    Marketplace,
    ModuleTemplate,
    MonsterTemplate,
    MoveRules,
    PeriodRules,
    ProjectDefinition,
    RecipeDefinition,
    RelationRules,
    RestLength,
    RoadKind,
    RuleSet,
    SiteTypeDefinition,
    Species,
    TallyRules,
    ThreatDefinition,
    Travel,
    VehicleDefinition,
    VehicleFaultDefinition,
    VehicleSlot,
    Wilderness,
    WorldTerrain,
)
from cygnusloom.content.lookup import AmbiguousId, resolve_id
from cygnusloom.db.models import Campaign
from cygnusloom.rules.dice import is_formula, max_total, roll_total, roll_values
from cygnusloom.services import advancements as advancements_service
from cygnusloom.services import (
    aid,
    combat,
    custom_features,
    encounters,
    morale,
    reactions,
    refs,
)
from cygnusloom.services import attacks as attack_modifiers
from cygnusloom.services import checks as checks_service
from cygnusloom.services import clock as clock_service
from cygnusloom.services import clocks as clocks_service
from cygnusloom.services import counters as counters_service
from cygnusloom.services import crafting as crafting_service
from cygnusloom.services import experience as experience_service
from cygnusloom.services import factions as factions_service
from cygnusloom.services import find as find_service
from cygnusloom.services import harm as harm_service
from cygnusloom.services import improvements as improvements_service
from cygnusloom.services import inventory as inventory_service
from cygnusloom.services import magic as magic_service
from cygnusloom.services import market as market_service
from cygnusloom.services import modules as modules_service
from cygnusloom.services import moves as moves_service
from cygnusloom.services import objects as objects_service
from cygnusloom.services import periods as periods_service
from cygnusloom.services import relations as relations_service
from cygnusloom.services import rests as rests_service
from cygnusloom.services import tallies as tallies_service
from cygnusloom.services import threats as threats_service
from cygnusloom.services import timers as timers_service
from cygnusloom.services import vehicles as vehicles_service
from cygnusloom.services import wilderness as wilderness_service
from cygnusloom.services.campaign_switches import gm_plays_hirelings, survival_needs_enabled
from cygnusloom.services.common import (
    InvalidInput,
    ReactionChoice,
    bounded_text,
    session_scope,
    whole_number,
)
from cygnusloom.services.conditions import add_condition, end_condition, prevents_actions
from cygnusloom.services.dice_tables import roll_creative as roll_creative_tables
from cygnusloom.services.dice_tables import roll_tables as roll_dice_tables
from cygnusloom.services.documents import DocumentToolsMixin
from cygnusloom.services.dungeon import dungeon_cycle as dungeon_cycle_service
from cygnusloom.services.dungeon import dungeon_rules
from cygnusloom.services.dungeon import roll_reaction as roll_reaction_service
from cygnusloom.services.effects import EffectContext, run_effects
from cygnusloom.services.events import (
    FOES_SIDE,
    PARTY_SIDE,
    PC_KIND,
    ActionRefused,
    CharacterRenamed,
    CharacterRevived,
    CharacterSaved,
    CheckMade,
    ConditionAdded,
    CurrencyChanged,
    DiceRolled,
    EncounterActionGranted,
    EncounterResourceUsed,
    ExecutionPrepared,
    ExecutionTaken,
    FeatureChoiceMade,
    FeatureChoiceReplaced,
    FeatureLearned,
    FeatureUsed,
    GrappleEnded,
    GrappleStarted,
    Harmed,
    Item,
    ItemAmmoChanged,
    ItemRemoved,
    ItemUsesSet,
    LocationRenamed,
    MarkSet,
    MaxChanged,
    ModuleUsed,
    MusicCued,
    NarrationUndone,
    NpcAgendaSet,
    ParticipantPlaced,
    ProjectAbandoned,
    ProjectAdvanced,
    ProjectStarted,
    ReactionUsed,
    Recovered,
    SaveRolled,
    SkillChanged,
    Surprised,
    TemporaryDefenseTaken,
    TemporaryHitPointsChanged,
    TotalDefenseTaken,
    alias_key,
    current,
    decode,
    events_since,
    load_state,
    name_key,
    record,
    same_item_name,
)
from cygnusloom.services.hooks import HookContext, call_hook
from cygnusloom.services.item_names import catalogue_item, item_candidates
from cygnusloom.services.music import MOODS, scene_key
from cygnusloom.services.peoples import species_by_name, species_choices
from cygnusloom.services.record import RecordToolsMixin
from cygnusloom.services.recovery import recover
from cygnusloom.services.state import Place
from cygnusloom.services.views import (
    _character_named,
    get_statblock,
    map_view,
    npc_stat_line,
    present_rules_text,
    scene_view,
    speaker_profile,
    time_view,
    world_state_text,
)

__all__ = [
    "get_statblock",
    "map_view",
    "present_rules_text",
    "scene_view",
    "speaker_profile",
    "time_view",
    "world_state_text",
]


from cygnusloom.services.world_people import PeopleMixin
from cygnusloom.services.world_places import PlacesMixin
from cygnusloom.services.world_support import *
from cygnusloom.services.world_support import _initialize_generated_defense, _required
from cygnusloom.services.world_travel import TravelMixin


def _last_successful_save(db: Session, campaign_id: int, name: str, stat: str) -> Any:
    """The most recent save this character made against `stat`, if it succeeded."""
    for row in reversed(events_since(db, campaign_id)):
        event = decode(row)
        if event.kind not in (CharacterSaved.kind, SaveRolled.kind):
            continue
        if getattr(event, "stat", "") != stat:
            continue
        if name_key(getattr(event, "name", "")) != name_key(name):
            continue
        return event if event.passed else None
    return None


def _finish_reaction_check(pending: Mapping[str, Any], total: int) -> dict[str, Any]:
    """Apply the player's reroll to a check and return the result to record."""
    bonus = int(pending["bonus"])
    difficulty = int(pending["difficulty"])
    original_roll = int(pending["original_roll"])
    original_total = int(pending["original_total"])
    original_success = bool(pending["original_success"])
    if pending.get("effect") == "reroll_ones":
        final_roll = original_roll - len(pending.get("ones") or []) + total
        final_total = final_roll + bonus
        final_success = final_total >= difficulty
    else:
        new_total = total + bonus
        new_success = new_total >= difficulty
        keep = str(pending.get("keep", "better"))
        better = (new_success and not original_success) or (
            new_success == original_success and new_total > original_total
        )
        worse = (original_success and not new_success) or (
            new_success == original_success and new_total < original_total
        )
        if (keep == "better" and better) or (keep == "worse" and worse):
            final_roll, final_total, final_success = total, new_total, new_success
        else:
            final_roll, final_total, final_success = (
                original_roll,
                original_total,
                original_success,
            )
    return {
        "name": str(pending.get("name", "")),
        "check": str(pending.get("check", "Skill Check")),
        "skill": str(pending.get("skill", "")),
        "skill_name": str(pending.get("skill_name", "")),
        "skill_level": int(pending.get("skill_level", 0)),
        "stat": str(pending.get("stat", "")),
        "stat_name": str(pending.get("stat_name", "")),
        "roll": final_roll,
        "bonus": bonus,
        "total": final_total,
        "difficulty": difficulty,
        "success": final_success,
        "armor_penalty": int(pending.get("armor_penalty", 0)),
        "cause": str(pending.get("cause", "")),
    }


def _finish_reaction_save(pending: Mapping[str, Any], total: int) -> dict[str, Any]:
    """Apply the player's reroll to a save and return the result to record."""
    score = int(pending["score"])
    original_roll = int(pending["original_roll"])
    original_success = bool(pending["original_success"])
    new_success = total >= score
    keep = str(pending.get("keep", "better"))
    better = (new_success and not original_success) or (
        new_success == original_success and total > original_roll
    )
    worse = (original_success and not new_success) or (
        new_success == original_success and total < original_roll
    )
    final_roll = (
        total if (keep == "better" and better) or (keep == "worse" and worse) else original_roll
    )
    return {
        "name": str(pending.get("name", "")),
        "stat": str(pending.get("stat", "")),
        "roll": final_roll,
        "score": score,
        "passed": final_roll >= score,
        "cause": str(pending.get("cause", "")),
    }


# Tools that may run before a refusal: they read the record, queue words, or mark the step,
# but do not change the world the refused action would have changed.
_REFUSAL_SAFE_TOOLS = frozenset(
    {"ooc", "speak", "set_music", "finish_state_step", "load_tool", "roll_dice", "refuse_action"}
)


def _with_article(phrase: str) -> str:
    """A noun phrase with its article, so a refusal reads "spend an action" rather than "a action"."""
    return f"{'an' if phrase[:1].lower() in 'aeiou' else 'a'} {phrase}"


def _threat_note(move: str, target: str, where: str) -> str:
    """A threat's move as one record line: the move, who it was on, and where, with the
    punctuation attached once instead of dangling after a full stop."""
    text = move.strip().rstrip(".")
    if target.strip():
        text += f" on {target.strip().rstrip('.')}"
    if where:
        text += f" at {where}"
    return text + "."


def _turn_tool_names(messages: Sequence[Mapping[str, Any]]) -> list[str]:
    """The tool names called so far in the open turn, from its recorded messages."""
    names: list[str] = []
    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            name = function.get("name")
            if name:
                names.append(str(name))
    return names


@dataclass(frozen=True)
class WorldTools(RecordToolsMixin, PlacesMixin, PeopleMixin, TravelMixin, DocumentToolsMixin):
    """The world as the rule set's tools use it. Each call runs in its own session and commits."""

    engine: Engine
    campaign_id: int
    tables: Mapping[str, Sequence[TableOption]]
    rng: random.Random
    character: CharacterSpec
    # The rule set's structured JSON data, indexed by definition id.
    rule_data: Mapping[str, object] = field(default_factory=dict, kw_only=True)
    # The rule set's encounter grid, or None when its encounters have no movement limit.
    grid: EncounterGrid | None = None
    # The rule set's encounter terrain, objects, and map templates by id.
    terrain: Mapping[str, EncounterTerrain] = field(default_factory=dict)
    encounter_objects: Mapping[str, EncounterObject] = field(default_factory=dict)
    encounter_templates: Mapping[str, EncounterTemplate] = field(default_factory=dict)
    # The rule set's combat, or None when it has none, and its monster statblocks by id.
    combat: CombatRules | None = None
    monsters: Mapping[str, MonsterTemplate] = field(default_factory=dict)
    # The world's own features by id.
    features: Mapping[str, Feature] = field(default_factory=dict)
    # The world's own items by id. give_item finds them by name.
    items: Mapping[str, ItemTemplate] = field(default_factory=dict)
    # The rule set's checks by id, such as its skill check.
    checks: Mapping[str, CheckRules] = field(default_factory=dict)
    # The rule set's conditions by id.
    conditions: Mapping[str, ConditionRules] = field(default_factory=dict)
    projects: Mapping[str, ProjectDefinition] = field(default_factory=dict)
    # The rule set's faction assets by id, such as Infantry or Smugglers.
    faction_assets: Mapping[str, FactionAssetDefinition] = field(default_factory=dict)
    # The rule set's campaign clocks, threats, site types, vehicles, recipes, and improvements
    # by id.
    campaign_clocks: Mapping[str, CampaignClockDefinition] = field(default_factory=dict)
    threats: Mapping[str, ThreatDefinition] = field(default_factory=dict)
    site_types: Mapping[str, SiteTypeDefinition] = field(default_factory=dict)
    vehicles: Mapping[str, VehicleDefinition] = field(default_factory=dict)
    # The kinds of space a vehicle has, by id, used to name slots in refusals.
    vehicle_slots: Mapping[str, VehicleSlot] = field(default_factory=dict)
    # Things that can go wrong with a vehicle, by id.
    vehicle_faults: Mapping[str, VehicleFaultDefinition] = field(default_factory=dict)
    recipes: Mapping[str, RecipeDefinition] = field(default_factory=dict)
    improvements: Mapping[str, ImprovementDefinition] = field(default_factory=dict)
    dice_tables: Mapping[str, DiceTable] = field(default_factory=dict)
    # Mini story seeds and the rule set's default genre selection, for seed browsing.
    modules: Mapping[str, ModuleTemplate] = field(default_factory=dict)
    # The campaign rule set and the rule sets it derives from, so a variant accepts seeds
    # built for its base.
    rule_set_family: tuple[str, ...] = ()
    table_genres: tuple[str, ...] = TABLE_GENRES
    table_tones: tuple[str, ...] = TONES
    # The rule set's moves by id.
    moves: Mapping[str, MoveRules] = field(default_factory=dict)
    # The rule set's counters by id, such as Experience or Luck.
    counters: Mapping[str, CounterRules] = field(default_factory=dict)
    advancements: Mapping[str, AdvancementRules] = field(default_factory=dict)
    # The rule set's experience levels, or empty when characters do not gain levels.
    level_ups: Mapping[str, LevelUpRules] = field(default_factory=dict, kw_only=True)
    periods: Mapping[str, PeriodRules] = field(default_factory=dict)
    tallies: Mapping[str, TallyRules] = field(default_factory=dict)
    relations: Mapping[str, RelationRules] = field(default_factory=dict)
    # Time, rest, and the rule set's hooks. Each is None or empty when the rule set does not use it.
    clock_rules: ClockRules | None = None
    rests: Mapping[str, RestLength] = field(default_factory=dict)
    interrupted_rest: str = ""
    hooks: Hooks | None = None
    condition_ends: tuple[str, ...] = ()
    inventory: InventoryRules | None = None
    item_sizes: Mapping[str, int] = field(default_factory=dict)
    magic: MagicRules | None = None
    marketplace: Marketplace | None = None
    # What "+" between dice terms means in this rule set: "sum" or "highest".
    plus: str = field(kw_only=True)
    # The rule set's HP tiers for NPCs without a statblock, by tier name.
    npc_hp: Mapping[str, int] = field(default_factory=dict)
    npc_hp_stat: str | None = None
    # The rule set's travel modes and default leg, or None when it does not charge travel time.
    travel_modes: Travel | None = None
    # The rule set's whole-day journey model, or None when travel is not measured that way.
    journey: JourneyRules | None = None
    # The rule set's wilderness calendar, weather, and Wilderness Actions, or None when it has none.
    wilderness: Wilderness | None = None
    # The kinds of ground a world map's regions can be, by id.
    world_terrain: Mapping[str, WorldTerrain] = field(default_factory=dict)
    # The kinds of road a world map's lines can be, by id.
    roads: Mapping[str, RoadKind] = field(default_factory=dict)
    # The looks the rule set gives a campaign's maps until the GM changes them.
    map_style: MapStyle = field(default_factory=MapStyle)
    # What the GM should tidy at a place earlier scenes left behind, or None for none.
    housekeeping: HousekeepingRules | None = None
    # The peoples the GM may give to NPCs and places, from the world or else the rule set.
    species: Sequence[Species] = field(default_factory=tuple)
    # Whether the campaign chose a starting party, so a rolled opening hire stays varied.
    starting_party: bool = False
    # The campaign's effective rule set (including custom definitions) and library, used by
    # JSON triggers, named timers, and custom-content tools.
    rule_set: RuleSet | None = field(default=None, repr=False, compare=False)
    base_rule_set: RuleSet | None = field(default=None, repr=False, compare=False)
    library: ContentLibrary | None = field(default=None, repr=False, compare=False)
    # The world's own content, kept so custom content changes can rebuild the merged maps.
    world_content: Any = field(default=None, repr=False, compare=False)

    def roll_tables(self, tables: list[str]) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return roll_dice_tables(
                db, self.campaign_id, tables, self.dice_tables, self.rng, plus=self.plus
            )

    def roll_dice(self, dice: str, reason: str = "", secret: bool = False) -> dict[str, Any]:
        """Roll a dice formula the rules call for, such as a feature die, a Bardic Inspiration
        die, or a monster's recharge. The engine rolls every face and records the result, so the
        GM never needs to invent one. A secret roll stays out of the player's default transcript,
        as when it rolls a hidden creature's Stealth against the party's passive Perception."""
        formula = dice.strip()
        if not is_formula(formula):
            raise InvalidInput(f"{dice!r} is not a dice formula such as '1d12' or '2d6+3'")
        values, total = roll_values(formula, self.rng, plus=self.plus)
        why = bounded_text(reason.strip(), "reason", 200) if reason.strip() else ""
        with session_scope(self.engine) as db:
            record(
                db,
                self.campaign_id,
                DiceRolled(dice=formula, values=values, total=total, reason=why, secret=secret),
            )
            db.commit()
        result = {"dice": formula, "values": values, "total": total, "reason": why}
        if secret:
            result["secret"] = True
        return result

    def list_dice_tables(self) -> dict[str, Any]:
        """The dice and creative tables this campaign offers, after genre filtering."""
        return {
            "tables": [
                {
                    "id": table.id,
                    "name": table.name,
                    "dice": table.dice,
                    "creative": table.creative,
                    "role": table.role,
                    "genres": list(table.genres),
                }
                for table in self.dice_tables.values()
            ]
        }

    def draw_character_table(self, table: str) -> str:
        """Choose one option from a character table, without recording a campaign event."""
        options = self.tables.get(table)
        if not options:
            raise InvalidInput(f"there is no character table named {table!r}")
        return self.rng.choice(options).value

    def lookup_species(self, name: str = "") -> dict[str, Any]:
        """The peoples this campaign offers, with the long culture note for each. Without a
        name it lists every people, so one call reads them all."""
        if not self.species:
            return {
                "peoples": [],
                "note": (
                    "This rule set and world declare no peoples, so leave an NPC's species and "
                    "a place's majority_species out."
                ),
            }
        if name.strip():
            entry = species_by_name(self.species, name)
            if entry is None:
                raise InvalidInput(
                    f"{name!r} is not one of the peoples here. The peoples are "
                    f"{species_choices(self.species)}."
                )
            chosen = [entry]
        else:
            chosen = list(self.species)
        return {
            "peoples": [
                {
                    "name": entry.name,
                    "plural": entry.plural,
                    "adjective": entry.adjective,
                    "summary": entry.blurb,
                    "culture": entry.culture,
                }
                for entry in chosen
            ]
        }

    def roll_creative(
        self, tables: list[str] | None = None, role: str | None = None
    ) -> dict[str, Any]:
        """Roll the creative tables. Without `tables`, every table of `role` is rolled; the role
        defaults to `oracle`. `setting` is for world generation and `module` for a story module."""
        with session_scope(self.engine) as db:
            return roll_creative_tables(
                db,
                self.campaign_id,
                tables,
                self.dice_tables,
                self.rng,
                plus=self.plus,
                role=role,
            )

    def list_modules(
        self,
        category: str = "",
        tone: str = "",
        random: bool = False,
    ) -> dict[str, Any]:
        """List the mini modules that fit this campaign and have not been used up."""
        with session_scope(self.engine) as db:
            campaign = db.get(Campaign, self.campaign_id)
            if campaign is None:
                raise InvalidInput("campaign not found")
            state = load_state(db, self.campaign_id)
        cards = [
            modules_service.module_card(module)
            for module in modules_service.available_modules(
                self.modules,
                campaign,
                state,
                default_genres=self.table_genres,
                default_tones=self.table_tones,
                category=category,
                tone=tone,
                rule_sets=self.rule_set_family,
            )
        ]
        if random:
            self.rng.shuffle(cards)
            cards = cards[:6]
        return {"modules": cards}

    def lookup_module(self, module: str) -> dict[str, Any]:
        """Read a mini module already in play."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
        found = self.modules.get(module)
        if found is None:
            raise InvalidInput(f"there is no module named {module!r}")
        if module not in state.used_modules:
            raise InvalidInput("call use_module before reading a mini module's text")
        return {"module": module, "text": modules_service.module_text(found)}

    def use_module(self, module: str, reason: str = "") -> dict[str, Any]:
        """Bring a mini module into play. A one-shot module is not offered again."""
        with session_scope(self.engine) as db:
            campaign = db.get(Campaign, self.campaign_id)
            if campaign is None:
                raise InvalidInput("campaign not found")
            state = load_state(db, self.campaign_id)
            found = self.modules.get(module)
            if found is None:
                raise InvalidInput(f"there is no module named {module!r}")
            available = {
                candidate.id
                for candidate in modules_service.available_modules(
                    self.modules,
                    campaign,
                    state,
                    default_genres=self.table_genres,
                    default_tones=self.table_tones,
                    rule_sets=self.rule_set_family,
                )
            }
            if module not in available:
                raise InvalidInput(
                    "that mini module is not available in this campaign, or it was already used"
                )
            text = modules_service.module_text(found)
            record(db, self.campaign_id, ModuleUsed(module=module, reason=reason))
            db.commit()
        return {"module": module, "text": text}

    def advance_time(self, days: int = 0, parts: int = 0, hours: int = 0) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return clock_service.advance_time(
                db,
                self.campaign_id,
                _required(self.clock_rules, "time"),
                self.hooks,
                self.inventory,
                days,
                parts,
                hours,
                rule_set=self.rule_set,
                rng=self.rng,
                plus=self.plus,
            )

    def rest(
        self,
        length: str,
        interrupted: bool = False,
        reason: str = "",
        scope: str = "party",
        character: str = "",
        advance_clock: bool | None = None,
        needs_met_by: str = "",
    ) -> dict[str, Any]:
        """Rest the party. `needs_met_by` names a village, host, or suitable country that
        supplies the day's food, water, and shelter; the rule set may then waive its upkeep."""
        with session_scope(self.engine) as db:
            return rests_service.take_rest(
                db,
                self.campaign_id,
                _required(self.clock_rules, "time"),
                self.rests,
                self.interrupted_rest,
                self.hooks,
                self.inventory,
                length,
                interrupted,
                reason,
                combat=self.combat,
                conditions=self.conditions,
                rng=self.rng,
                plus=self.plus,
                spec=self.character,
                condition_ends=self.condition_ends,
                rule_data=self.rule_data,
                scope=scope,
                character=character,
                advance_clock=advance_clock,
                needs_met_by=needs_met_by,
                rule_set=self.rule_set,
            )

    def rest_history(self) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return rests_service.rest_history(db, self.campaign_id)

    def with_hook_context(self, action: Callable[[HookContext], T]) -> T:
        with session_scope(self.engine) as db:
            hc = HookContext(db, self.campaign_id, self.hooks, self.inventory, self.rule_data)
            hc.survival_needs = survival_needs_enabled(db, self.campaign_id)
            result = action(hc)
            db.commit()
            return result

    def add_penalty(self, name: str, cause: str, force: bool = False) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            if not force and self.hooks is not None and not self.inventory.penalty_stacks:
                hc = HookContext(db, self.campaign_id, self.hooks, self.inventory)
                hc.survival_needs = survival_needs_enabled(db, self.campaign_id)
                character = inventory_service.character_named(hc.state(), name)
                reason = call_hook(self.hooks, "held_back", hc, character.name, default="")
                if reason:
                    penalty = _required(self.inventory, "inventory").penalty_name
                    raise InvalidInput(
                        f"{character.name} is held back by {reason}, so set force only if "
                        f"something besides that causes this {penalty}"
                    )
            return inventory_service.add_penalty(
                db, self.campaign_id, _required(self.inventory, "inventory"), name, cause
            )

    def buy_item(
        self, name: str, item: str, price: int | None = None, size: str = ""
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return market_service.buy_item(
                db,
                self.campaign_id,
                _required(self.marketplace, "a marketplace"),
                _required(self.inventory, "inventory"),
                self.item_sizes,
                name,
                item,
                price,
                size,
                armor_max=self.combat.armor_max if self.combat else 0,
                combat=self.combat,
                character=self.character,
            )

    def change_currency(self, name: str, amount: int, cause: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return market_service.change_currency(
                db,
                self.campaign_id,
                _required(self.marketplace, "a marketplace"),
                name,
                amount,
                cause,
            )

    def transfer_currency(self, payer: str, payee: str, amount: int, cause: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return market_service.transfer_currency(
                db,
                self.campaign_id,
                _required(self.marketplace, "a marketplace"),
                payer,
                payee,
                amount,
                cause,
            )

    def roll_currency(
        self, name: str, dice: str, multiplier: int, cause: str = ""
    ) -> dict[str, Any]:
        """Give a character currency from a roll, such as starting money: the dice total times
        `multiplier`, in the rule set's currency. The result holds the amount under the
        currency's own key, such as `silver`."""
        if not is_formula(dice):
            raise InvalidInput(f"{dice!r} is not a dice formula such as '3d6'")
        factor = whole_number(multiplier, "multiplier", 1, MAX_STAT)
        amount = roll_total(dice, self.rng, plus=self.plus) * factor
        changed = self.change_currency(name, amount, cause)
        return {"character": changed["name"], str(changed["currency"]): amount}

    def place_object(
        self,
        place: str,
        contents: str,
        hidden: bool,
        cause: str,
        currency: int | None = None,
        item: str | None = None,
        item_size: str = "",
        name: str = "",
        item_text: str = "",
    ) -> dict[str, Any]:
        catalogues = (self.items, self.character.items)
        item = (item or "").strip()
        if item:
            listed = catalogue_item(item, self.marketplace, catalogues)
            candidates = [] if listed is not None else item_candidates(item, catalogues)
            if candidates:
                names = ", ".join(entry.name for entry in candidates[:3])
                raise InvalidInput(
                    f"there is no item named {item!r} in the catalogue; it may mean {names}. "
                    "Name one of those, or, if the story needs something else, give it a name "
                    "of its own so it is not confused with a catalogue item."
                )
            if listed is not None:
                # The catalogue name and size are the truth; the description is the GM's to give,
                # and an item taken without one carries the catalogue description anyway.
                item = listed.name
                item_size = item_size or listed.size
        with session_scope(self.engine) as db:
            return objects_service.place_object(
                db,
                self.campaign_id,
                self.marketplace,
                self.item_sizes,
                place,
                contents,
                hidden,
                cause,
                currency,
                item,
                item_size,
                name,
                item_text,
            )

    def take_object(self, object_name: str, character: str, cause: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return objects_service.take_object(
                db,
                self.campaign_id,
                self.marketplace,
                self.inventory,
                self.item_sizes,
                (self.items, self.character.items),
                object_name,
                character,
                cause,
            )

    def buy_service(
        self, names: Sequence[str], service: str, price: int | None = None
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return market_service.buy_service(
                db,
                self.campaign_id,
                _required(self.marketplace, "a marketplace"),
                names,
                service,
                hooks=self.hooks,
                price=price,
            )

    def _give_catalogue_item(self, db: Session, name: str, item: str) -> bool:
        listed = self._listed(item)
        if listed is None:
            raise InvalidInput(f"this rule set has no item named {item!r} to give")
        rules = _required(self.inventory, "inventory")
        if not inventory_service.fits_listed(
            db, self.campaign_id, rules, self.item_sizes, name, listed
        ):
            return False
        inventory_service.carry_listed(db, self.campaign_id, rules, self.item_sizes, name, listed)
        return True

    def _buy_catalogue_item(self, db: Session, name: str, item: str) -> dict[str, Any]:
        """Buy one copy of a catalogue item for a character, at its listed price."""
        return market_service.buy_item(
            db,
            self.campaign_id,
            _required(self.marketplace, "a marketplace"),
            _required(self.inventory, "inventory"),
            self.item_sizes,
            name,
            item,
            armor_max=self.combat.armor_max if self.combat else 0,
            combat=self.combat,
            character=self.character,
        )

    def _listed(self, item: str) -> ItemTemplate | None:
        """An item the rule set or world defines, by name. A catalogue item wins over a world
        item with the same name."""
        if self.marketplace is not None:
            listed = market_service.listed_item(self.marketplace, item)
            if listed is not None:
                return listed
        for catalogue in (self.items, self.character.items):
            found = next(
                (
                    entry
                    for entry in catalogue.values()
                    if same_item_name(entry.name, item) or alias_key(entry.id) == alias_key(item)
                ),
                None,
            )
            if found is not None:
                return found
        return None

    def equip_armor(self, name: str, item: str, equipped: bool = True) -> dict[str, Any]:
        rules = self.combat
        if rules is None or not rules.defense_base:
            raise InvalidInput("this rule set does not track equipped defense")
        if not isinstance(equipped, bool):
            raise InvalidInput("equipped must be true or false")
        with session_scope(self.engine) as db:
            found = _character_named(load_state(db, self.campaign_id), name)
            held = next((entry for entry in found.items if same_item_name(entry.name, item)), None)
            if held is None:
                raise InvalidInput(f"{found.name} carries no {item!r}")
            listed = self._listed(held.name)
            if listed is None or listed.armor_mode not in {
                "max",
                "set",
                "shield",
                "shield_flat",
            }:
                raise InvalidInput(f"{held.name} is not equippable armor or a shield")
            if equipped:
                category = listed.armor_category
                if category and not combat.trained_for_armor(self.character, found, category):
                    raise InvalidInput(
                        f"{found.name} is not trained with {category} armor and cannot "
                        f"benefit from {held.name}"
                    )
            if equipped and not held.ready:
                raise InvalidInput(f"{held.name} is stowed; ready it before equipping it")
            is_shield = listed.armor_mode in {"shield", "shield_flat"}
            current = found.equipped_shield if is_shield else found.equipped_armor
            if not equipped and (not current or not same_item_name(current, held.name)):
                raise InvalidInput(f"{found.name} does not have {held.name} equipped")
            selected = (held.name, listed.armor) if equipped else ("", 0)
            armor = combat.set_defense_equipment(
                db,
                self.campaign_id,
                found,
                self.character,
                rules,
                armor=None if is_shield else selected,
                shield=selected if is_shield else None,
                shield_mode=listed.armor_mode if is_shield else "shield",
                conditions=self.conditions,
            )
            db.commit()
            return {
                "character": found.name,
                "item": held.name,
                "equipped": equipped,
                "armor": armor,
            }

    def _unequip_item(self, db: Session, name: str, item: str) -> None:
        rules = self.combat
        if rules is None or not rules.defense_base:
            return
        found = _character_named(load_state(db, self.campaign_id), name)
        armor = (
            ("", 0) if found.equipped_armor and same_item_name(found.equipped_armor, item) else None
        )
        shield = (
            ("", 0)
            if found.equipped_shield and same_item_name(found.equipped_shield, item)
            else None
        )
        if armor is not None or shield is not None:
            combat.set_defense_equipment(
                db,
                self.campaign_id,
                found,
                self.character,
                rules,
                armor=armor,
                shield=shield,
                conditions=self.conditions,
            )

    def give_item(
        self, name: str, item: str, size: str = "normal", damage: str = "", force: bool = False
    ) -> dict[str, Any]:
        """Give a character an item. The catalogue is consulted first: an exact name or alias is
        that item, a loose name with one candidate becomes it, and a loose name with several asks
        the GM to choose. `force` keeps an invented name even when it could mean a catalogue item;
        it is a fixture override and is not offered to the model."""
        catalogues = (self.items, self.character.items)
        listed = self._listed(item)
        candidates = [] if listed is not None else item_candidates(item, catalogues)
        if listed is None and not force:
            if len(candidates) == 1:
                listed = candidates[0]
            elif candidates:
                names = ", ".join(entry.name for entry in candidates[:3])
                raise InvalidInput(
                    f"there is no item named {item!r} in the catalogue; it may mean {names}. "
                    "Name one of those, or, if the story needs something else, give it a name "
                    "of its own so it is not confused with a catalogue item."
                )
        if listed is not None and size == "normal":
            size = listed.size
        with session_scope(self.engine) as db:
            result = inventory_service.give_item(
                db,
                self.campaign_id,
                _required(self.inventory, "inventory"),
                self.item_sizes,
                name,
                item,
                size,
                listed,
                damage,
            )
        if listed is not None and not same_item_name(listed.name, item):
            result["catalogue_note"] = f"{item!r} resolved to the catalogue's {listed.name!r}."
        elif candidates:
            result["catalogue_note"] = (
                f"{item!r} is not in the catalogue; it may mean "
                f"{', '.join(entry.name for entry in candidates[:3])}. Your name was kept "
                "because force was set."
            )
        return result

    def transfer_item(self, giver: str, receiver: str, item: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            result = inventory_service.transfer_item(
                db,
                self.campaign_id,
                _required(self.inventory, "inventory"),
                giver,
                receiver,
                item,
            )
            self._unequip_item(db, giver, item)
            db.commit()
            return result

    def drop_item(self, name: str, item: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            result = inventory_service.drop_item(
                db, self.campaign_id, _required(self.inventory, "inventory"), name, item
            )
            self._unequip_item(db, name, item)
            db.commit()
            return result

    def ready_item(self, name: str, item: str, ready: bool = True) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            result = inventory_service.set_ready(
                db,
                self.campaign_id,
                _required(self.inventory, "inventory"),
                name,
                item,
                ready,
            )
            if not ready:
                self._unequip_item(db, name, item)
            db.commit()
            return result

    def use_item(
        self, name: str, item: str, target: str | None = None, automatic: bool = False
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            found = _character_named(load_state(db, self.campaign_id), name)
            held = next((entry for entry in found.items if same_item_name(entry.name, item)), None)
            if held is not None and held.max_uses > 0 and held.uses == 1:
                self._unequip_item(db, name, item)
            result = aid.use_item(
                db,
                self.campaign_id,
                _required(self.inventory, "inventory"),
                self.combat,
                self.conditions,
                self.rng,
                name,
                item,
                target,
                self.magic.charged.kind
                if self.magic is not None and self.magic.item is not None
                else "",
                plus=self.plus,
                spec=self.character,
                ignore_ready=automatic,
                clock_rules=self.clock_rules,
                marketplace=self.marketplace,
                timer_definitions=self.rule_set.timers if self.rule_set is not None else {},
                rule_set=self.rule_set,
            )
            used_name = str(result.get("item") or item)
            template = next(
                (
                    entry
                    for entry in (*self.items.values(), *self.character.items.values())
                    if same_item_name(entry.name, used_name)
                ),
                None,
            )
            if template is not None and template.use_effects:
                run_effects(
                    db,
                    self.campaign_id,
                    found.name,
                    template.use_effects,
                    self._effect_context(),
                    f"using {template.name}",
                    plus=self.plus,
                )
            if self.rule_set is not None:
                from cygnusloom.services.triggers import fire_triggers

                fire_triggers(
                    db,
                    self.campaign_id,
                    self.rule_set,
                    "item_used",
                    characters=[found.name],
                    context={"item": used_name, "target": target or name},
                    rng=self.rng,
                    plus=self.plus,
                    cause=f"using {used_name}",
                )
            db.commit()
            return result

    def set_timer(
        self,
        name: str,
        item: str,
        action: str = "start",
        hours: int = 1,
        label: str = "",
        key: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Start, refresh, or end a generic timer on a character. Items with `timer_hours` start
        their timer automatically when used; this tool is for a timer the story starts or ends
        directly. A redundant start for the same item and ending is ignored. `force` replaces a
        different timer under the same key, changes a label, or tolerates ending one that is not
        there."""
        clock_rules = _required(self.clock_rules, "time")
        with session_scope(self.engine) as db:
            if action == "end":
                result = timers_service.end_timer(db, self.campaign_id, name, item, force=force)
            elif action == "start":
                result = timers_service.start_timer(
                    db,
                    self.campaign_id,
                    clock_rules,
                    name,
                    item,
                    hours=hours,
                    label=label,
                    key=key,
                    force=force,
                )
            else:
                raise InvalidInput(f"there is no timer action named {action!r}; use start or end")
            db.commit()
            return result

    def stabilize(self, name: str, explanation: str, force: bool = False) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            hc = HookContext(db, self.campaign_id, self.hooks, self.inventory)
            refusal = "" if force else call_hook(self.hooks, "stabilize", hc, name, default="")
            if refusal:
                raise InvalidInput(refusal)
            return aid.stabilize(
                db,
                self.campaign_id,
                name,
                explanation,
                self._rules(),
                self.conditions,
                self.rng,
                plus=self.plus,
                spec=self.character,
                rule_set=self.rule_set,
            )

    def give_spell_item(
        self, name: str, spell: str, description: str, *, role: Literal["reusable", "single_use"]
    ) -> dict[str, Any]:
        magic = _required(self.magic, "magic")
        if magic.item is None:
            raise InvalidInput("this rule set does not use item magic")
        if role == "reusable":
            item_kind = magic.reusable
        elif role == "single_use":
            item_kind = magic.single_use
        else:
            raise InvalidInput(f"unknown spell item role {role!r}")
        with session_scope(self.engine) as db:
            return magic_service.give_spell_item(
                db,
                self.campaign_id,
                item_kind,
                _required(self.inventory, "inventory"),
                self.item_sizes,
                name,
                spell,
                description,
            )

    def give_charged_item(
        self, name: str, item: str, uses: int, recharge: str, size: str = "normal"
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return magic_service.give_charged_item(
                db,
                self.campaign_id,
                _required(self.magic, "magic"),
                _required(self.inventory, "inventory"),
                self.item_sizes,
                name,
                item,
                uses,
                recharge,
                size,
            )

    def _spend_item_action(self, name: str, cause: str) -> None:
        """Spend an action for an item that acts in the caster's turn. Rule sets without an
        encounter action budget, or a character acting outside an encounter, spend nothing."""
        rules = self.combat
        if rules is None or rules.actions_per_turn <= 0:
            return
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            if state.encounter is None:
                return
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if character.name not in state.encounter.order:
                raise InvalidInput(f"{character.name} is not in the encounter")
        self.require_turn(name, cause)
        self.use_turn_resource(name, "action", cause=cause)

    def cast_spell(self, name: str, spell: str) -> dict[str, Any]:
        self._spend_item_action(name, f"casting {spell}")
        with session_scope(self.engine) as db:
            return magic_service.cast_spell(
                db,
                self.campaign_id,
                _required(self.magic, "magic"),
                _required(self.inventory, "inventory"),
                name,
                spell,
            )

    def roll_move(
        self,
        move: str,
        character: str,
        modifier: int = 0,
        stat: str | None = None,
        roll: int | None = None,
        spell: str = "",
        target: str = "",
        weapon: str = "",
        skill: str = "",
        practice: bool = True,
    ) -> dict[str, Any]:
        try:
            move_id = resolve_id(self.moves, move, kind="move", names=lambda rules: (rules.label,))
        except AmbiguousId as exc:
            raise InvalidInput(str(exc)) from exc
        except LookupError:
            raise InvalidInput(
                f"there is no move named {move!r}; choose one of {sorted(self.moves)}"
            ) from None
        with session_scope(self.engine) as db:
            result = moves_service.make_move(
                db,
                self.campaign_id,
                character,
                self.moves[move_id],
                self.rng,
                plus=self.plus,
                combat=self.combat,
                conditions=self.conditions,
                counters=self.counters,
                modifier=modifier,
                stat=stat,
                spec=self.character,
                features=self.features,
                roll=roll,
                magic=self.magic,
                spell=spell,
                target=target,
                weapon=weapon,
                skill=skill,
                practice=practice,
                clock_definitions=self.campaign_clocks,
                item_sizes=self.item_sizes,
            )
            if self.rule_set is not None:
                from cygnusloom.services.triggers import fire_triggers

                fire_triggers(
                    db,
                    self.campaign_id,
                    self.rule_set,
                    "move_made",
                    characters=[character],
                    context={
                        "move": str(result.get("move") or move),
                        "total": result.get("total", 0),
                        "band": str(result.get("band") or ""),
                    },
                    rng=self.rng,
                    plus=self.plus,
                    cause=f"{result.get('move') or move}",
                )
                db.commit()
            return result

    def choose_move_option(
        self,
        move: str,
        band: str,
        choice: str,
        target: str = "",
        skill: str = "",
        weapon: str = "",
    ) -> dict[str, Any]:
        """Pick one of the choices a move band offered the player after their roll."""
        with session_scope(self.engine) as db:
            return moves_service.choose_option(
                db,
                self.campaign_id,
                self.moves,
                move,
                band,
                choice,
                self.rng,
                plus=self.plus,
                combat=self.combat,
                conditions=self.conditions,
                counters=self.counters,
                spec=self.character,
                target=target,
                skill=skill,
                weapon=weapon,
                clock_definitions=self.campaign_clocks,
                item_sizes=self.item_sizes,
            )

    def reported_roll(
        self,
        tool: str,
        move: str,
        character: str,
        *,
        target: str = "",
        skill: str = "",
        weapon: str = "",
    ) -> dict[str, Any] | None:
        """The player's roll already reported this turn for this tool, move, character, and
        named target, skill, or weapon. A tool call that comes back without the roll reuses
        these dice instead of asking the player to roll the same action twice."""
        with session_scope(self.engine) as db:
            turn = load_state(db, self.campaign_id).turn
        if turn is None:
            return None
        wanted = alias_key(character)
        for entry in reversed(turn.reported_rolls):
            if entry.get("tool") != tool:
                continue
            if move and entry.get("move") and entry["move"] != move:
                continue
            if character and entry.get("character") and alias_key(entry["character"]) != wanted:
                continue
            mismatch = False
            for key, value in (("target", target), ("skill", skill), ("weapon", weapon)):
                stored = str(entry.get(key) or "")
                if value and stored and stored.casefold() != value.casefold():
                    mismatch = True
                    break
            if mismatch:
                continue
            return entry
        return None

    def _effect_context(self) -> EffectContext:
        return EffectContext(
            rng=self.rng,
            combat=self.combat,
            counters=self.counters,
            conditions=self.conditions,
            spec=self.character,
            clock_definitions=self.campaign_clocks,
            item_sizes=self.item_sizes,
            clock_rules=self.clock_rules,
            timer_definitions=self.rule_set.timers if self.rule_set is not None else {},
            rule_set=self.rule_set,
        )

    def apply_harm(
        self,
        target: str,
        amount: int,
        cause: str = "",
        piercing: bool = False,
        armor: int | None = None,
    ) -> dict[str, Any]:
        """Apply harm to a character, NPC, or threat. No turn or encounter is needed."""
        with session_scope(self.engine) as db:
            return harm_service.apply_harm(
                db,
                self.campaign_id,
                target,
                amount,
                cause=cause,
                cx=self._effect_context(),
                plus=self.plus,
                armor=armor,
                piercing=piercing,
            )

    def start_clock(
        self,
        name: str,
        segments: int = 6,
        visible: bool = True,
        description: str = "",
    ) -> dict[str, Any]:
        """Start a named campaign clock; a known definition supplies its default size."""
        with session_scope(self.engine) as db:
            definition = clocks_service.definition_for(name, self.campaign_clocks)
            if definition is None:
                definition = CampaignClockDefinition(
                    id=name,
                    label=name,
                    description=description,
                    segments=max(1, segments),
                    visible=visible,
                )
            clock = clocks_service.ensure_clock(db, self.campaign_id, name, definition)
            return clocks_service.clock_view(clock)

    def advance_clock(
        self,
        name: str,
        amount: int = 1,
        reason: str = "",
        set_to: int | None = None,
    ) -> dict[str, Any]:
        """Advance or set a campaign clock, firing the definition's thresholds."""
        with session_scope(self.engine) as db:
            definition = clocks_service.definition_for(name, self.campaign_clocks)
            if definition is not None:
                clocks_service.ensure_clock(db, self.campaign_id, name, definition)
            return clocks_service.advance_clock(
                db,
                self.campaign_id,
                name,
                amount,
                cause=reason,
                definitions=self.campaign_clocks,
                cx=self._effect_context(),
                plus=self.plus,
                set_to=set_to,
                rule_set=self.rule_set,
            )

    def end_clock(self, name: str, reason: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            ended = clocks_service.end_clock(db, self.campaign_id, name, cause=reason)
            return {"clock": name, "ended": ended}

    def list_clocks(self) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return {"clocks": clocks_service.clock_views(load_state(db, self.campaign_id))}

    def advance_noise(self, amount: int = 1, reason: str = "") -> dict[str, Any]:
        """Advance the shared noise clock; a missing one starts at zero."""
        return self.advance_clock("noise", amount, reason)

    def create_threat(
        self,
        threat: str,
        name: str = "",
        magnitude: int | None = None,
        location: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return threats_service.create_threat(
                db,
                self.campaign_id,
                threat,
                self.threats,
                name=name,
                magnitude=magnitude,
                location=location,
                notes=note,
            )

    def list_threats(self) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return {"threats": threats_service.threat_views(load_state(db, self.campaign_id))}

    def get_threat(self, threat: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            found = threats_service._find(state, threat)
            if found is None:
                raise InvalidInput(f"there is no threat named {threat!r}")
            return threats_service.threat_view(found)

    def harm_threat(
        self, threat: str, amount: int, cause: str = "", piercing: bool = False
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return threats_service.harm_threat(
                db,
                self.campaign_id,
                threat,
                amount,
                cause=cause,
                piercing=piercing,
            )

    def threat_move(
        self,
        threat: str,
        move: str,
        target: str = "",
        location: str = "",
        harm: int = 0,
        cause: str = "",
    ) -> dict[str, Any]:
        """Record a threat's move, moving it to a place when one is named, and apply its harm
        to a character when it reaches one."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            found = threats_service._find(state, threat)
            if found is None:
                raise InvalidInput(f"there is no threat named {threat!r}")
            where = location
            if location:
                place = state.named(location)
                if not isinstance(place, Place):
                    raise InvalidInput(f"there is no place named {location!r}")
                where = place.name
            record(
                db,
                self.campaign_id,
                threats_service.ThreatAdvanced(
                    id=found.id,
                    name=found.name,
                    magnitude=found.magnitude,
                    note=_threat_note(move, target, where),
                    location=where or None,
                ),
            )
            result: dict[str, Any] = {"threat": found.name, "move": move, "target": target}
            if target and (harm or found.attack):
                result["harm"] = harm_service.apply_harm(
                    db,
                    self.campaign_id,
                    target,
                    harm or found.attack,
                    cause=cause or f"{found.name}: {move}",
                    cx=self._effect_context(),
                    plus=self.plus,
                    piercing=False,
                )
            db.commit()
            return result

    def split_horde(
        self,
        threat: str,
        zombie: str = "walker",
        count: int = 3,
        reason: str = "",
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return threats_service.split_horde(
                db,
                self.campaign_id,
                threat,
                self.threats,
                zombie=zombie,
                count=count,
                reason=reason,
            )

    def merge_horde(self, threats: list[str], horde: str = "", reason: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return threats_service.merge_horde(
                db,
                self.campaign_id,
                threats,
                self.threats,
                horde=horde,
                reason=reason,
            )

    def remove_threat(self, threat: str, reason: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return {
                "threat": threat,
                "removed": threats_service.remove_threat(
                    db, self.campaign_id, threat, reason=reason
                ),
            }

    def create_vehicle(
        self,
        vehicle: str,
        name: str = "",
        location: str = "",
        note: str = "",
        fault: str = "",
    ) -> dict[str, Any]:
        """Create a party vehicle, with a fault already on it when the party takes it on in
        that state."""
        created = self._create_vehicle(vehicle, name=name, location=location, note=note)
        if not fault:
            return created
        definition = vehicles_service.find_fault_definition(self.vehicle_faults, fault)
        with session_scope(self.engine) as db:
            view = vehicles_service.add_fault(
                db, self.campaign_id, created["name"], definition, cause=note
            )
        return view

    def _create_vehicle(
        self, vehicle: str, name: str = "", location: str = "", note: str = ""
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return vehicles_service.create_vehicle(
                db,
                self.campaign_id,
                vehicle,
                self.vehicles,
                name=name,
                location=location,
                note=note,
            )

    def list_vehicles(self) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return {"vehicles": vehicles_service.vehicle_views(load_state(db, self.campaign_id))}

    def damage_vehicle(
        self, vehicle: str, amount: int, cause: str = "", fault: str = ""
    ) -> dict[str, Any]:
        """Damage a vehicle's condition. Heavy damage from a crash or a bad road also breaks
        something; a fault named with no damage records something already broken."""
        with session_scope(self.engine) as db:
            view = vehicles_service.damage_vehicle(
                db, self.campaign_id, vehicle, amount, cause=cause
            )
        if not self.vehicle_faults or (amount < 2 and not fault):
            return view
        definition = (
            vehicles_service.find_fault_definition(self.vehicle_faults, fault)
            if fault
            else self._pick_fault(view["name"])
        )
        if definition is None:
            return view
        with session_scope(self.engine) as db:
            return vehicles_service.add_fault(
                db,
                self.campaign_id,
                view["name"],
                definition,
                cause=cause or f"{amount} damage at once",
            )

    def _pick_fault(self, vehicle: str) -> Any:
        """A fault the vehicle does not already have, chosen with the engine's dice."""
        with session_scope(self.engine) as db:
            found = vehicles_service.find_vehicle(load_state(db, self.campaign_id), vehicle)
            taken = {fault.id for fault in found.faults}
        options = [
            definition
            for key, definition in sorted(self.vehicle_faults.items())
            if key not in taken
        ]
        if not options:
            return None
        return self.rng.choice(options)

    def repair_vehicle(
        self, vehicle: str, amount: int = 1, cause: str = "", fault: str = ""
    ) -> dict[str, Any]:
        """Repair a vehicle's condition and, when the work fixes one, clear the fault the GM
        names. A fault that stops the vehicle only ends with this call."""
        with session_scope(self.engine) as db:
            view = vehicles_service.repair_vehicle(
                db, self.campaign_id, vehicle, amount, cause=cause
            )
        if not fault:
            return view
        with session_scope(self.engine) as db:
            return vehicles_service.repair_fault(
                db, self.campaign_id, view["name"], fault, cause=cause
            )

    def refuel_vehicle(self, vehicle: str, amount: int = 1, cause: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return vehicles_service.refuel_vehicle(
                db, self.campaign_id, vehicle, amount, cause=cause
            )

    def remove_vehicle(self, vehicle: str, reason: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return {
                "vehicle": vehicle,
                "removed": vehicles_service.remove_vehicle(
                    db, self.campaign_id, vehicle, reason=reason
                ),
            }

    def park_vehicle(
        self, vehicle: str, location: str, cause: str = "", force: bool = False
    ) -> dict[str, Any]:
        """Record a vehicle being somewhere without driving it: towed, pushed, rolled, or
        brought over between scenes. Nothing is spent, so a car left behind can rejoin the
        party without inventing a leg. A park only moves it a short way; covering ground is a
        drive."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            found = vehicles_service.find_vehicle(state, vehicle)
            place = state.named(location)
            if not isinstance(place, Place):
                raise InvalidInput(f"there is no place named {location!r}")
            distance = vehicles_service.leg_distance_km(state, found.location, place.name)
            if distance is not None and distance > vehicles_service.PARK_KM and not force:
                raise InvalidInput(
                    f"{vehicles_service.vehicle_label(found.name)} is {distance:.0f} km from "
                    f"{place.name}; park_vehicle only shoves or tows it a short way. Call "
                    "drive_vehicle so the leg spends fuel and wear, or pass force true for a "
                    "story exception"
                )
            spent = vehicles_service.apply_leg(
                db,
                self.campaign_id,
                found.name,
                location=place.name,
                note=cause.strip() or f"brought to {place.name}",
            )
        return {"vehicle": found.name, "location": place.name, "spent": spent}

    def drive_vehicle(
        self,
        vehicle: str,
        character: str,
        destination: str,
        road: str = "clear",
        drive_total: int = 0,
        quiet: bool = False,
        cause: str = "",
        fault: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Drive the party to another place. The vehicle must be where the party is, since a car
        left behind cannot drive itself. The leg spends fuel for the distance and puts wear on
        the vehicle for the ground, the faults it has, and a poor Drive roll, then parks it
        where they stop. The engine checks the tank and the wheels before anything moves, so a
        leg that cannot be paid for is refused rather than stranded, and a hard leg breaks
        something. The result also names the leg's origin, the driving time it charged, the
        known places it passes as waysides, and the road that reaches both ends, so the GM can
        narrate the distance and offer a detour instead of inventing the journey."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            found = vehicles_service.find_vehicle(state, vehicle)
            actor = _character_named(state, character)
            if (
                not force
                and found.location
                and actor.location
                and not vehicles_service.same_ground(state, found.location, actor.location)
            ):
                raise InvalidInput(
                    f"{vehicles_service.vehicle_label(found.name)} is at {found.location} and "
                    f"{actor.name} is at {actor.location}; drive it from the car, or record it "
                    "being brought over with park_vehicle. Pass force true for a story exception"
                )
            if found.condition <= 0:
                raise InvalidInput(
                    f"{vehicles_service.vehicle_label(found.name)} is broken down; call "
                    "repair_vehicle before driving it"
                )
            mode = self._vehicle_travel_mode(found.travel_mode)
            distance = vehicles_service.leg_distance_km(state, actor.location, destination)
            origin = actor.location or ""
            waysides = vehicles_service.leg_waysides(state, actor.location, destination)
            road_name = vehicles_service.connecting_road(state, actor.location, destination)
            plan = vehicles_service.plan_leg(
                found,
                distance,
                road=road,
                drive_total=drive_total or None,
                default_km=self._default_leg_km(mode),
            )
            if plan["blocked_by"]:
                raise InvalidInput(
                    f"{vehicles_service.vehicle_label(found.name)} will not move: "
                    f"{', '.join(plan['blocked_by']).lower()}. "
                    "Call repair_vehicle with that fault first"
                )
            if plan["fuel"] > found.fuel:
                raise InvalidInput(
                    f"{vehicles_service.vehicle_label(found.name)} has {found.fuel} fuel and "
                    f"the leg needs {plan['fuel']}; refuel first or take a shorter leg"
                )
            name, noise = found.name, found.noise + plan["fault_noise"]
        moved = self.move_actor(actor.name, location=destination, travel=mode or None)
        when = cause.strip() or f"driving {vehicles_service.vehicle_label(name)} to {destination}"
        if str(moved.get("note", "")).startswith(actor.name):
            return {
                "vehicle": name,
                "character": actor.name,
                "destination": destination,
                "moved": moved,
                "spent": None,
                "note": f"{actor.name} is already at {destination}, so nothing was spent.",
            }
        with session_scope(self.engine) as db:
            spent = vehicles_service.apply_leg(
                db,
                self.campaign_id,
                name,
                fuel=plan["fuel"],
                wear=plan["wear"],
                location=destination,
                note=when,
            )
        result: dict[str, Any] = {
            "vehicle": name,
            "character": actor.name,
            "origin": origin,
            "destination": destination,
            "moved": moved,
            "km": plan["km"],
            "road": plan["road"],
            "fuel_spent": plan["fuel"],
            "wear": plan["wear"],
            "spent": spent,
            "breakdown": plan["breakdown"],
        }
        if moved.get("minutes") is not None:
            result["minutes"] = moved["minutes"]
            result["hours"] = round(moved["minutes"] / 60, 2)
        if moved.get("clock") is not None:
            result["clock"] = moved["clock"]
        if waysides:
            result["waysides"] = waysides
        if road_name:
            result["road_name"] = road_name
        elif self.roads:
            result["route_note"] = (
                "No road on the map reaches both ends of this leg. Lay or extend one with "
                "create_road or update_road so the route the party drives is the route the map "
                "shows."
            )
        if distance is None:
            result["map_note"] = (
                f"{destination} has no position on the world map, so the drive cannot move the "
                "map. Give it x and y with update_location, or put it inside a place that has a "
                "position, so the journey shows."
            )
        if plan["faults"]:
            result["faults"] = plan["faults"]
        if plan["breakdown"]:
            result["breakdown_note"] = (
                f"The {name} will not move again until it is repaired; call repair_vehicle."
            )
        elif vehicles_service.fault_check(plan, found) and self.vehicle_faults:
            definition = (
                vehicles_service.find_fault_definition(self.vehicle_faults, fault)
                if fault
                else self._pick_fault(name)
            )
            if definition is not None:
                with session_scope(self.engine) as db:
                    broken = vehicles_service.add_fault(
                        db, self.campaign_id, name, definition, cause=when
                    )
                result["spent"] = broken
                result["fault"] = {
                    "name": definition.name,
                    "blocks_travel": definition.blocks_travel,
                    "detail": definition.description,
                }
                result["fault_note"] = (
                    f"The hard leg breaks something: {definition.name.lower()} is now recorded "
                    "on the vehicle."
                )
        if noise and not quiet:
            result["noise"] = self.advance_noise(noise, when)
        return result

    def _vehicle_travel_mode(self, mode: str) -> str:
        """The travel mode a vehicle moves at, if the rule set's travel table has it."""
        travel = self.travel_modes
        if travel is None:
            return ""
        if mode and mode in travel.modes:
            return mode
        return travel.default_mode

    def _default_leg_km(self, mode: str) -> float:
        """The distance of a leg between places with no map position, from the travel table's
        default leg time at the mode's speed."""
        travel = self.travel_modes
        if travel is None or not mode or mode not in travel.modes:
            return 0.0
        return travel.default_leg_minutes / 60 * travel.modes[mode].km_per_hour

    def craft(self, character: str, recipe: str, total: int) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return crafting_service.craft(
                db,
                self.campaign_id,
                character,
                recipe,
                total,
                spec=self.character,
                recipes=self.recipes,
            )

    def salvage(
        self,
        character: str,
        total: int,
        difficulty: int = 8,
        parts_item: str = "parts",
        amount: int = 1,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return crafting_service.salvage(
                db,
                self.campaign_id,
                character,
                total=total,
                difficulty=difficulty,
                spec=self.character,
                parts_item=parts_item,
                amount=amount,
            )

    def repair_item(
        self,
        character: str,
        item: str,
        total: int,
        difficulty: int = 8,
        condition: str = "",
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return crafting_service.repair_item(
                db,
                self.campaign_id,
                character,
                item,
                total=total,
                difficulty=difficulty,
                spec=self.character,
                condition=condition,
            )

    def trade(self, giver: str, receiver: str, give: str, receive: str) -> dict[str, Any]:
        """Swap one carried item for another. Both sides must hold what they offer."""
        with session_scope(self.engine) as db:
            rules = _required(self.inventory, "inventory")
            first = inventory_service.transfer_item(
                db, self.campaign_id, rules, giver, receiver, give
            )
            second = inventory_service.transfer_item(
                db, self.campaign_id, rules, receiver, giver, receive
            )
            db.commit()
            return {"giver": giver, "receiver": receiver, "gave": first, "got": second}

    def improve_site(
        self, site: str, improvement: str, character: str, total: int
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return improvements_service.improve_site(
                db,
                self.campaign_id,
                site,
                improvement,
                character,
                total=total,
                spec=self.character,
                definitions=self.improvements,
                owner_kind="site",
                slot_names=self._vehicle_slot_names(),
            )

    def improve_vehicle(
        self,
        vehicle: str,
        improvement: str,
        character: str,
        total: int,
        description: str = "",
        slot: str = "",
        slots: int = 1,
    ) -> dict[str, Any]:
        """Fit or build an improvement on a party vehicle, so a moving base can grow too. An
        improvement the rule set does not define is a project the GM invents: it needs a slot
        and a description, and the GM settles what it costs."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            found = vehicles_service.find_vehicle(state, vehicle)
            design = (
                {
                    "slot": slot,
                    "slots": slots,
                    "description": description,
                }
                if slot
                else None
            )
            return improvements_service.improve_site(
                db,
                self.campaign_id,
                found.name,
                improvement,
                character,
                total=total,
                spec=self.character,
                definitions=self.improvements,
                owner_kind="vehicle",
                design=design,
                slot_names=self._vehicle_slot_names(),
            )

    def _vehicle_slot_names(self) -> dict[str, str]:
        return {slot.id: slot.name for slot in self.vehicle_slots.values()}

    def damage_base(self, site: str, amount: int = 1, cause: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return improvements_service.damage_base(db, self.campaign_id, site, amount, cause=cause)

    def repair_base(self, site: str, amount: int = 1, cause: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return improvements_service.repair_base(db, self.campaign_id, site, amount, cause=cause)

    def damage_fittings(self, vehicle: str, amount: int = 1, cause: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            found = vehicles_service.find_vehicle(load_state(db, self.campaign_id), vehicle)
            return improvements_service.damage_base(
                db, self.campaign_id, found.name, amount, cause=cause
            )

    def repair_fittings(self, vehicle: str, amount: int = 1, cause: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            found = vehicles_service.find_vehicle(load_state(db, self.campaign_id), vehicle)
            return improvements_service.repair_base(
                db, self.campaign_id, found.name, amount, cause=cause
            )

    def list_improvements(self, site: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return {
                "improvements": improvements_service.improvement_views(
                    load_state(db, self.campaign_id), site
                )
            }

    def set_npc_agenda(self, name: str, agenda: str) -> dict[str, Any]:
        """Record what an NPC wants next."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            record(db, self.campaign_id, NpcAgendaSet(name=character.name, agenda=agenda))
            db.commit()
            return {"name": character.name, "agenda": agenda}

    def train_skill(
        self, character: str, skill: str, ticks: int = 1, cause: str = ""
    ) -> dict[str, Any]:
        """Add practice ticks to a skill outside a move, such as during downtime."""
        with session_scope(self.engine) as db:
            if skill not in self.character.skills:
                raise InvalidInput(f"there is no skill named {skill!r}")
            run_effects(
                db,
                self.campaign_id,
                character,
                [{"op": "practice", "skill": skill, "delta": max(1, ticks)}],
                self._effect_context(),
                cause or f"{skill} training",
                plus=self.plus,
            )
            db.commit()
            return {"character": character, "skill": skill, "ticks": ticks}

    def learn_move(self, character: str, feature: str, cause: str = "") -> dict[str, Any]:
        """Learn a knowledge move, which the rule set represents as a feature."""
        with session_scope(self.engine) as db:
            found = self.character.features.get(feature)
            if found is None:
                raise InvalidInput(f"there is no feature named {feature!r}")
            state = load_state(db, self.campaign_id)
            if name_key(character) not in state.characters:
                raise InvalidInput(f"there is no character named {character!r}")
            record(
                db,
                self.campaign_id,
                FeatureLearned(
                    name=character,
                    feature=found.id,
                    feature_name=found.name,
                    cause=cause or "learned",
                ),
            )
            db.commit()
            return {"character": character, "feature": found.id, "name": found.name}

    def reload(self, character: str, weapon: str) -> dict[str, Any]:
        """Fill a firearm from a matching ammunition bundle."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            actor = state.characters.get(name_key(character))
            if actor is None:
                raise InvalidInput(f"there is no character named {character!r}")
            held = next((item for item in actor.items if same_item_name(item.name, weapon)), None)
            if held is None:
                raise InvalidInput(f"{actor.name} carries no {weapon!r}")
            if not held.capacity:
                raise InvalidInput(f"{held.name} does not take ammunition")
            need = held.capacity - held.loaded
            if need <= 0:
                return {"weapon": held.name, "loaded": held.loaded, "reloaded": 0}
            ammunition = next(
                (
                    item
                    for item in actor.items
                    if item.caliber
                    and item.caliber == held.caliber
                    and item.uses > 0
                    and item.name != held.name
                ),
                None,
            )
            if ammunition is None:
                raise InvalidInput(f"{actor.name} has no {held.caliber} ammunition")
            take = min(need, ammunition.uses)
            left = ammunition.uses - take
            if left <= 0:
                record(db, self.campaign_id, ItemRemoved(name=actor.name, item=ammunition.name))
            else:
                record(
                    db,
                    self.campaign_id,
                    ItemUsesSet(
                        name=actor.name,
                        item=ammunition.name,
                        uses=left,
                        cause=f"loaded into {held.name}",
                    ),
                )
            record(
                db,
                self.campaign_id,
                ItemAmmoChanged(
                    name=actor.name,
                    item=held.name,
                    loaded=held.loaded + take,
                    capacity=held.capacity,
                    cause="reload",
                ),
            )
            db.commit()
            return {"weapon": held.name, "loaded": held.loaded + take, "reloaded": take}

    def roll_loot(self, table: str, reason: str = "") -> dict[str, Any]:
        """Roll a loot table; the GM reads the result and grants the item."""
        result = self.roll_tables([table])
        if reason:
            result["reason"] = reason
        return result

    def _weapon_item(self, name: str) -> ItemTemplate | None:
        """The item a player character's attack with `name` uses: the rule set's or world's
        weapon of that name that deals damage."""
        wanted = name.strip()
        if not wanted:
            return None
        for catalogue in (self.character.items, self.items):
            held = next(
                (
                    item
                    for item in catalogue.values()
                    if same_item_name(item.name, wanted) and item.damage
                ),
                None,
            )
            if held is not None:
                return held
        return None

    def _armor_check_penalty(self, db: Session, character: str, skill: str) -> int:
        """What worn armor takes off a check for `skill`: its Encumbrance slots when the armor
        declares that check, such as medium armor on Sneak or heavy armor on Sneak and Exert."""
        skill = skill.strip()
        if not skill:
            return 0
        found = load_state(db, self.campaign_id).characters.get(name_key(character))
        if found is None:
            return 0
        penalty = 0
        for worn in (found.equipped_armor, found.equipped_shield):
            if not worn:
                continue
            listed = self._listed(worn)
            if listed is None or skill not in listed.encumbrance_checks:
                continue
            held = next((item for item in found.items if same_item_name(item.name, worn)), None)
            if held is not None:
                penalty -= held.slots
        return penalty

    def roll_check(
        self,
        check: str,
        character: str,
        skill: str = "",
        stat: str = "",
        difficulty: int | None = None,
        modifier: int = 0,
        cause: str = "",
        features: Mapping[str, Feature] | None = None,
        roll: int | None = None,
        dice_values: list[int] | None = None,
        use_optional: bool = True,
        player_rolls_reaction: bool = False,
        roll_mode: str = "normal",
        secret: bool = False,
    ) -> dict[str, Any]:
        try:
            check_id = resolve_id(
                self.checks, check, kind="check", names=lambda rules: (rules.label,)
            )
        except AmbiguousId as exc:
            raise InvalidInput(str(exc)) from exc
        except LookupError:
            options = ", ".join(sorted(self.checks)) or "none"
            raise InvalidInput(
                f"there is no check named {check!r}; the checks are: {options}"
            ) from None
        skill_id = checks_service.resolve_skill(self.character, skill)
        stat_id = checks_service.resolve_stat(self.character, stat)
        with session_scope(self.engine) as db:
            result = checks_service.roll_check(
                db,
                self.campaign_id,
                character,
                self.checks[check_id],
                self.character,
                self.rng,
                plus=self.plus,
                skill=skill_id,
                stat=stat_id,
                difficulty=difficulty,
                modifier=modifier,
                cause=cause,
                conditions=self.conditions,
                armor_penalty=self._armor_check_penalty(db, character, skill_id),
                features=features if features is not None else self.features,
                roll=roll,
                dice_values=dice_values,
                use_optional=use_optional,
                player_rolls_reaction=player_rolls_reaction,
                roll_mode=roll_mode,
                secret=secret,
            )
            if self.rule_set is not None:
                from cygnusloom.services.triggers import fire_triggers

                fire_triggers(
                    db,
                    self.campaign_id,
                    self.rule_set,
                    "check_made",
                    characters=[str(result.get("name") or character)],
                    context={
                        "check": str(result.get("check") or check),
                        "total": result.get("total", 0),
                        "success": bool(result.get("success")),
                    },
                    rng=self.rng,
                    plus=self.plus,
                    cause=str(result.get("check") or check),
                )
                db.commit()
            return result

    def optional_check_reactions(
        self, name: str, check: str, skill: str = "", stat: str = "", cause: str = ""
    ) -> list[str]:
        """The optional check reactions to offer on a player's roll prompt."""
        with session_scope(self.engine) as db:
            character = load_state(db, self.campaign_id).characters.get(name_key(name))
            rules = self.checks.get(check)
            if character is None or rules is None:
                return []
            return list(
                reactions.offered_check(
                    character, self.character, self.features, rules, skill, stat, cause
                )
            )

    def optional_save_reactions(self, name: str, stat: str, cause: str = "") -> list[str]:
        """The optional save reactions to offer on a player's roll prompt."""
        with session_scope(self.engine) as db:
            character = load_state(db, self.campaign_id).characters.get(name_key(name))
            if character is None:
                return []
            stat = magic_service.save_stat_id(self.character, stat)
            return list(
                reactions.offered_save(character, self.character, self.features, stat, cause)
            )

    def resolve_reaction(
        self, pending: Mapping[str, Any], total: int, dice: Sequence[int] = ()
    ) -> dict[str, Any]:
        """Finish a check or save reaction with the player's own reroll and record it."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(str(pending.get("name", ""))))
            if character is None:
                raise InvalidInput("the character with that reaction is no longer here")
            feature_id = str(pending.get("feature", ""))
            moved = custom_features.merged_features(self.character, character)
            feature = moved.get(feature_id) or self.features.get(feature_id)
            reaction = (
                next((item for item in feature.reactions if item.id == pending["reaction"]), None)
                if feature is not None
                else None
            )
            if feature is None or reaction is None:
                raise InvalidInput("that reaction is no longer available")
            triggered = reactions.Triggered(feature, reaction, str(pending.get("text", "")))
            if pending.get("kind") == "save":
                result = _finish_reaction_save(pending, total)
                record(
                    db,
                    self.campaign_id,
                    CharacterSaved(
                        name=character.name,
                        stat=str(pending["stat"]),
                        roll=int(result["roll"]),
                        score=int(result["score"]),
                        passed=bool(result["passed"]),
                        cause=str(pending.get("cause", "")),
                        reaction=triggered.text,
                    ),
                )
            else:
                result = _finish_reaction_check(pending, total)
                record(
                    db,
                    self.campaign_id,
                    CheckMade(
                        name=character.name,
                        check=str(pending.get("check", "Skill Check")),
                        skill=str(pending.get("skill", "")),
                        skill_name=str(pending.get("skill_name", "")),
                        skill_level=int(pending.get("skill_level", 0)),
                        skill_bonus=int(pending.get("skill_level", 0)),
                        stat=str(pending.get("stat", "")),
                        stat_name=str(pending.get("stat_name", "")),
                        roll=int(result["roll"]),
                        bonus=int(result["bonus"]),
                        total=int(result["total"]),
                        difficulty=int(result["difficulty"]),
                        success=bool(result["success"]),
                        cause=str(pending.get("cause", "")),
                        armor_penalty=int(pending.get("armor_penalty", 0)),
                        reaction=triggered.text,
                        secret=bool(pending.get("secret", False)),
                    ),
                )
            reactions.use(db, self.campaign_id, character, triggered)
            db.commit()
            result["reaction"] = triggered.text
            return result

    def raise_skill(self, name: str, skill: str, level: int, cause: str = "") -> dict[str, Any]:
        skill = checks_service.resolve_skill(self.character, skill)
        found = self.character.skills.get(skill)
        if found is None:
            options = ", ".join(sorted(self.character.skills)) or "none"
            raise InvalidInput(
                f"there is no skill named {skill!r}; the rule set's skills are: {options}"
            )
        progression = self.character.skill_progression
        if progression is None:
            raise InvalidInput("the rule set has no skill progression")
        new_level = whole_number(level, "level", progression.first_level, progression.maximum)
        with session_scope(self.engine) as db:
            character = _character_named(load_state(db, self.campaign_id), name)
            before = self.character.skill_level(character.skills, skill)
            if self.character.skill_trained(character.skills, skill) and new_level <= before:
                raise InvalidInput(
                    f"{character.name}'s {found.name} is already at level {before}; "
                    "raise_skill only raises a skill"
                )
            record(
                db,
                self.campaign_id,
                SkillChanged(
                    name=character.name,
                    skill=skill,
                    skill_name=found.name,
                    before=before,
                    after=new_level,
                    cause=bounded_text(cause, "cause", MAX_TEXT),
                ),
            )
            db.commit()
            return {
                "character": character.name,
                "skill": skill,
                "skill_name": found.name,
                "before": before,
                "level": new_level,
            }

    def restore_stat(self, name: str, stat: str, amount: int, cause: str = "") -> dict[str, Any]:
        value = whole_number(amount, "amount", 1, MAX_STAT)
        with session_scope(self.engine) as db:
            character = _character_named(load_state(db, self.campaign_id), name)
            if stat not in character.stats:
                options = ", ".join(sorted(character.stats)) or "none"
                raise InvalidInput(
                    f"{character.name} has no stat {stat!r}; the stats are: {options}"
                )
            restored = recover(character, stat, value)
            record(
                db,
                self.campaign_id,
                Recovered(
                    name=character.name,
                    stat=stat,
                    amount=restored,
                    cause=bounded_text(cause, "cause", MAX_TEXT),
                ),
            )
            db.commit()
            return {
                "character": character.name,
                "stat": stat,
                "restored": restored,
                "current": current(character, stat),
            }

    def harm_stat(self, name: str, stat: str, amount: int, cause: str) -> dict[str, Any]:
        """Add harm to a character's stat, never past its maximum: the amount is clamped to what
        is left, and a stat already at its maximum refuses any harm. Records the harm and returns
        what the stat has left and how much was taken."""
        value = whole_number(amount, "amount", 1, MAX_STAT)
        with session_scope(self.engine) as db:
            character = _character_named(load_state(db, self.campaign_id), name)
            if stat not in character.stats:
                options = ", ".join(sorted(character.stats)) or "none"
                raise InvalidInput(
                    f"{character.name} has no stat {stat!r}; the stats are: {options}"
                )
            available = current(character, stat)
            if available <= 0:
                raise InvalidInput(f"{character.name}'s {stat} is already at its maximum")
            taken = min(value, available)
            record(
                db,
                self.campaign_id,
                Harmed(
                    name=character.name,
                    stat=stat,
                    taken=taken,
                    cause=bounded_text(cause, "cause", MAX_TEXT),
                ),
            )
            db.commit()
            return {
                "character": character.name,
                stat: available - taken,
                "added": taken,
            }

    def set_stat_max(self, name: str, stat: str, value: int, cause: str = "") -> dict[str, Any]:
        new_value = whole_number(value, "value", 0, MAX_STAT)
        with session_scope(self.engine) as db:
            character = _character_named(load_state(db, self.campaign_id), name)
            if stat not in character.stats:
                options = ", ".join(sorted(character.stats)) or "none"
                raise InvalidInput(
                    f"{character.name} has no stat {stat!r}; the stats are: {options}"
                )
            before = character.stats[stat]
            record(
                db,
                self.campaign_id,
                MaxChanged(
                    name=character.name,
                    stat=stat,
                    before=before,
                    after=new_value,
                    cause=bounded_text(cause, "cause", MAX_TEXT),
                ),
            )
            if (
                self.combat is not None
                and self.combat.defense_base
                and stat == self.combat.defense_modifier
                and character.defense_tracked
            ):
                combat.recalculate_defense(
                    db,
                    self.campaign_id,
                    character.name,
                    self.character,
                    self.combat,
                    conditions=self.conditions,
                )
            db.commit()
            return {
                "character": character.name,
                "stat": stat,
                "before": before,
                "maximum": new_value,
            }

    def adjust_counter(
        self, character: str, counter: str, change: int, reason: str = ""
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return counters_service.adjust_counter(
                db,
                self.campaign_id,
                character,
                counter,
                change,
                counters=self.counters,
                conditions=self.conditions,
                combat=self.combat,
                rng=self.rng,
                plus=self.plus,
                reason=reason,
                spec=self.character,
            )

    def _level_rules(self) -> LevelUpRules:
        rules = next(iter(self.level_ups.values()), None)
        if rules is None:
            raise InvalidInput("this rule set has no levels or experience counter")
        return rules

    def award_experience(
        self,
        character: str,
        amount: int,
        cause: str,
        *,
        award: str = "",
        encounter: str = "",
        force: bool = False,
        daily_guard: bool = False,
    ) -> dict[str, Any]:
        """Pay one experience award. See `services.experience.award_experience`."""
        rules = self._level_rules()
        with session_scope(self.engine) as db:
            return experience_service.award_experience(
                db,
                self.campaign_id,
                character,
                amount,
                cause,
                counters=self.counters,
                rules=rules,
                award=award,
                encounter=encounter,
                force=force,
                daily_guard=daily_guard,
            )

    def award_encounter_experience(
        self,
        *,
        amount: int = 0,
        cause: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Pay the newest unpaid encounter's experience to the party. See
        `services.experience.pay_encounter`."""
        rules = self._level_rules()
        with session_scope(self.engine) as db:
            return experience_service.pay_encounter(
                db,
                self.campaign_id,
                counters=self.counters,
                rules=rules,
                monsters=self.monsters,
                amount=amount,
                cause=cause,
                force=force,
            )

    def experience_history(
        self,
        query: str = "",
        character: str = "",
        limit: int = 10,
    ) -> dict[str, Any]:
        """The experience awards already recorded, newest first: the campaign's answer to
        whether a challenge was already paid."""
        rules = self._level_rules()
        with session_scope(self.engine) as db:
            return experience_service.history(
                db,
                self.campaign_id,
                rules=rules,
                query=query,
                character=character,
                limit=limit,
            )

    def take_advancement(
        self,
        character: str,
        option: str,
        stat: str | None = None,
        feature: str | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            result = advancements_service.take_advancement(
                db,
                self.campaign_id,
                character,
                option,
                advancements=next(iter(self.advancements.values()), None),
                counters=self.counters,
                conditions=self.conditions,
                combat=self.combat,
                rng=self.rng,
                plus=self.plus,
                stat=stat,
                feature=feature,
                features=self.character.features,
                spec=self.character,
            )
            if self.combat is not None and self.combat.defense_base:
                found = _character_named(load_state(db, self.campaign_id), character)
                if found.defense_tracked:
                    combat.recalculate_defense(
                        db,
                        self.campaign_id,
                        found.name,
                        self.character,
                        self.combat,
                        conditions=self.conditions,
                    )
                    db.commit()
            return result

    def end_period(self, period: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return periods_service.end_period(
                db,
                self.campaign_id,
                self.periods.get(period),
                counters=self.counters,
                conditions=self.conditions,
                combat=self.combat,
                tallies=self.tallies,
                rng=self.rng,
                plus=self.plus,
                spec=self.character,
            )

    def adjust_tally(
        self,
        tally: str,
        entry: str,
        change: int,
        reason: str = "",
        award: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return tallies_service.adjust_tally(
                db,
                self.campaign_id,
                self.tallies.get(tally),
                entry,
                change,
                reason=reason,
                award=award,
                force=force,
            )

    def create_faction(
        self,
        name: str,
        description: str,
        trait: str,
        points: int = 0,
        tally: str = "",
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.create_faction(
                db,
                self.campaign_id,
                self.tallies,
                name,
                description,
                trait,
                points=points,
                tally=tally,
            )

    def update_faction(
        self,
        faction: str,
        name: str | None = None,
        description: str | None = None,
        trait: str | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.update_faction(
                db,
                self.campaign_id,
                faction,
                name=name,
                description=description,
                trait=trait,
            )

    def remove_faction(self, faction: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.remove_faction(db, self.campaign_id, faction)

    def adjust_faction_points(
        self,
        faction: str,
        change: int,
        reason: str = "",
        award: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.adjust_faction_points(
                db,
                self.campaign_id,
                self.tallies,
                faction,
                change,
                reason=reason,
                award=award,
                force=force,
            )

    def list_factions(self) -> list[dict[str, Any]]:
        with session_scope(self.engine) as db:
            return factions_service.list_factions(db, self.campaign_id, self.tallies)

    def add_faction_asset(
        self, faction: str, kind: str, name: str = "", notes: str = ""
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.add_faction_asset(
                db,
                self.campaign_id,
                self.faction_assets,
                faction,
                kind,
                name,
                notes,
            )

    def update_faction_asset(
        self,
        faction: str,
        asset: str,
        name: str | None = None,
        notes: str | None = None,
        qualities: list[str] | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.update_faction_asset(
                db,
                self.campaign_id,
                faction,
                asset,
                name=name,
                notes=notes,
                qualities=qualities,
            )

    def remove_faction_asset(self, faction: str, asset: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.remove_faction_asset(db, self.campaign_id, faction, asset)

    def faction_asset_acted(self, faction: str, asset: str, note: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.faction_asset_acted(db, self.campaign_id, faction, asset, note)

    def damage_faction_asset(self, faction: str, asset: str, amount: int) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.damage_faction_asset(
                db, self.campaign_id, faction, asset, amount
            )

    def repair_faction_asset(self, faction: str, asset: str, amount: int) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.repair_faction_asset(
                db, self.campaign_id, faction, asset, amount
            )

    def take_faction_turn(self, faction: str, note: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return factions_service.take_faction_turn(db, self.campaign_id, faction, note)

    def set_relation(
        self, character: str, relation: str, other: str, added: bool
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return relations_service.set_relation(
                db,
                self.campaign_id,
                character,
                self.relations.get(relation),
                other,
                added=added,
            )

    def use_charge(self, name: str, item: str) -> dict[str, Any]:
        self._spend_item_action(name, f"using {item}")
        with session_scope(self.engine) as db:
            return magic_service.use_charge(
                db, self.campaign_id, _required(self.magic, "magic"), name, item
            )

    def recharge_charged_item(self, name: str, item: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return magic_service.recharge_charged_item(
                db, self.campaign_id, _required(self.magic, "magic"), name, item
            )

    def dungeon_cycle(self, triggers: list[str], reason: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return dungeon_cycle_service(
                db,
                self.campaign_id,
                triggers,
                reason,
                self.dice_tables,
                self.rng,
                plus=self.plus,
                rules=dungeon_rules(self.rule_data),
                clock_rules=self.clock_rules,
                hooks=self.hooks,
                inventory=self.inventory,
                rule_set=self.rule_set,
            )

    def wilderness_action(
        self, action: str, reason: str, purchases: Sequence[Mapping[str, Any]] | None = None
    ) -> dict[str, Any]:
        """Take a Wilderness Action for the current watch, then spend that watch. The action rolls
        the day's weather and the events; the last part of the day counts as night. A resupply
        names its purchases, which are bought at the marketplace."""
        wilderness = _required(self.wilderness, "wilderness")
        clock_rules = _required(self.clock_rules, "time")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            day = state.clock.day
            night = state.clock.part == len(clock_rules.parts) - 1
            season = wilderness_service.season_for_day(
                wilderness, state.start_season or wilderness.start_season, day
            )
            # Living PCs and hirelings. Player characters come first, so a grant goes to one of them.
            party = sorted(
                (c for c in state.characters.values() if c.kind == PC_KIND and not c.dead),
                key=lambda c: c.hireling,
            )
            result = wilderness_service.wilderness_action(
                db,
                self.campaign_id,
                action,
                reason,
                wilderness,
                self.dice_tables,
                self.rng,
                plus=self.plus,
                day=day,
                season=season,
                at=clock_service.absolute(
                    state.clock, len(clock_rules.parts), clock_rules.hours_per_part
                ),
                party=[c.name for c in party],
                night=night,
                give=self._give_catalogue_item,
                hooks=self.hooks,
                buy=self._buy_catalogue_item,
                purchases=purchases,
                journey=self.journey,
            )
        with session_scope(self.engine) as db:
            result["clock"] = clock_service.advance_time(
                db,
                self.campaign_id,
                clock_rules,
                self.hooks,
                self.inventory,
                days=0,
                parts=1,
                rule_set=self.rule_set,
                rng=self.rng,
                plus=self.plus,
            )
        return result

    def roll_reaction(self, reason: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return roll_reaction_service(
                db,
                self.campaign_id,
                reason,
                self.dice_tables,
                self.rng,
                plus=self.plus,
                rules=dungeon_rules(self.rule_data),
            )

    def empowered_sorcery(
        self, dice: str, original: int | None = None, character: str = ""
    ) -> dict[str, Any]:
        """Reroll a spell effect's variable dice through the Empowered Sorcery art. The caller
        chooses which total to use; the Effort is committed separately. `character` is the
        caster, defaulting to the player character so an NPC with the art can use it too."""
        if not is_formula(dice):
            raise InvalidInput(f"{dice!r} is not a dice formula such as '3d6'")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            caster = state.characters.get(name_key(character)) if character else state.pc()
            if caster is None:
                raise InvalidInput(f"there is no character named {character!r}")
            if caster.features.get("art_empowered_sorcery", 0) <= 0:
                raise InvalidInput(f"{caster.name} does not have Empowered Sorcery")
            rerolled = roll_total(dice, self.rng, plus=self.plus)
            took = (
                f"rerolls {dice} from {original} to {rerolled}"
                if original is not None
                else f"rerolls {dice} for {rerolled}"
            )
            record(
                db,
                self.campaign_id,
                FeatureUsed(
                    name=caster.name,
                    feature="art_empowered_sorcery",
                    feature_name="Empowered Sorcery",
                    text=took,
                ),
            )
            db.commit()
            return {
                "character": caster.name,
                "dice": dice,
                "original": original,
                "rerolled": rerolled,
            }

    def inexorable_effect(
        self, target: str, stat: str, reason: str = "", character: str = ""
    ) -> dict[str, Any]:
        """Force a reroll of a successful enemy save through the Inexorable Effect art. The
        caster defaults to the player character, so an NPC with the art can use it too."""
        spec = self.character
        stat = magic_service.save_stat_id(spec, stat)
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            caster = state.characters.get(name_key(character)) if character else state.pc()
            if caster is None:
                raise InvalidInput(f"there is no character named {character!r}")
            if caster.features.get("art_inexorable_effect", 0) <= 0:
                raise InvalidInput(f"{caster.name} does not have Inexorable Effect")
            enemy = state.characters.get(name_key(target))
            if enemy is None:
                raise InvalidInput(f"there is no character named {target!r}")
            if enemy.name == caster.name:
                raise InvalidInput("Inexorable Effect targets an enemy, not the caster")
            if enemy.story_only:
                raise InvalidInput(f"{enemy.name} has no stats yet and cannot save")
            if stat not in enemy.stats:
                raise InvalidInput(f"{enemy.name} has no stat {stat!r}")
            key = "hour:art_inexorable_effect:inexorable-effect"
            if caster.reaction_uses.get(key, 0) >= 1:
                raise InvalidInput("Inexorable Effect is already used this scene")
            previous = _last_successful_save(db, self.campaign_id, enemy.name, stat)
            if previous is None:
                raise InvalidInput("Inexorable Effect needs an enemy save that just succeeded")
            rules = _required(self.combat, "combat")
            result = combat.resolve_save(rules, current(enemy, stat), rng=self.rng, plus=self.plus)
            worse = min(int(previous.roll), result.roll)
            record(
                db,
                self.campaign_id,
                CharacterSaved(
                    name=enemy.name,
                    stat=stat,
                    roll=worse,
                    score=result.score,
                    passed=worse >= result.score,
                    cause=f"Inexorable Effect: {reason}".strip(),
                ),
            )
            record(
                db,
                self.campaign_id,
                ReactionUsed(
                    name=caster.name,
                    feature="art_inexorable_effect",
                    feature_name="Inexorable Effect",
                    reaction="inexorable-effect",
                    reset="hour",
                    text="forces an enemy's successful save to reroll.",
                ),
            )
            db.commit()
            return {
                "character": caster.name,
                "target": enemy.name,
                "stat": stat,
                "original": previous.roll,
                "rerolled": result.roll,
                "roll": worse,
                "score": result.score,
                "passed": worse >= result.score,
            }

    def roll_save(
        self,
        name: str,
        stat: str,
        reason: str,
        natural: int | None = None,
        use_optional: bool = True,
        player_rolls_reaction: bool = False,
        modifier: int = 0,
        force: bool = False,
    ) -> dict[str, Any]:
        stat = magic_service.save_stat_id(self.character, stat)
        with session_scope(self.engine) as db:
            self._guard_effect(db, name, "roll a save for", force=force)
            return magic_service.roll_save(
                db,
                self.campaign_id,
                _required(self.combat, "combat"),
                self.character,
                self.rng,
                name,
                stat,
                reason,
                plus=self.plus,
                natural=natural,
                features=self.features,
                use_optional=use_optional,
                player_rolls_reaction=player_rolls_reaction,
                modifier=modifier,
                conditions=self.conditions,
            )

    def place_names(self) -> list[str]:
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            return sorted(place.name for place in state.places.values())

    def _initialize_generated_defense(self, db: Session, name: str) -> None:
        _initialize_generated_defense(
            db,
            self.campaign_id,
            name,
            self.character,
            self.combat,
            self.inventory,
            self.item_sizes,
            self.magic,
        )

    def start_encounter(self, map: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return encounters.start_encounter(
                db,
                self.campaign_id,
                map,
                rolls_initiative=self.combat is not None,
                combat=self.combat,
                character=self.character,
                rng=self.rng,
            )

    def end_encounter(self) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return encounters.end_encounter(db, self.campaign_id)

    def add_participant(
        self, name: str, side: str | None = None, auto_place: bool = False
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            result = encounters.add_participant(
                db,
                self.campaign_id,
                name,
                side,
                encounter_objects=self.encounter_objects,
                auto_place=auto_place,
            )
        self._resettle_individual_initiative()
        return result

    def stage_encounter(
        self, roster: Sequence[Mapping[str, Any]], map: str | None = None
    ) -> dict[str, Any]:
        """Start an encounter if needed, then add and place a whole roster at once."""
        with session_scope(self.engine) as db:
            result = encounters.stage_encounter(
                db,
                self.campaign_id,
                roster,
                map,
                rolls_initiative=self.combat is not None,
                combat=self.combat,
                character=self.character,
                rng=self.rng,
                grid=self.grid,
                terrain=self.terrain,
                encounter_objects=self.encounter_objects,
            )
            if self.combat is not None:
                # The roster's combat facts come back with the call, so a staged fight does not
                # need a get_statblock round for every NPC.
                state = load_state(db, self.campaign_id)
                for entry in result["staged"]:
                    line = npc_stat_line(
                        state,
                        entry["name"],
                        self.character,
                        self.combat,
                        self.monsters,
                    )
                    if line:
                        entry["stats"] = line
        self._resettle_individual_initiative()
        return result

    def _resettle_individual_initiative(self) -> None:
        """Fold a late joiner into an individual-initiative order that is already settled, as
        long as the first turn has not begun and every player character has rolled. A late player
        character blocks this until their own save is recorded."""
        if self.combat is None or self.combat.initiative is not None:
            return
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            encounter = state.encounter
            if encounter is None or not encounter.settled:
                return
            if encounter.round != 1 or encounter.up != 0 or encounter.acting is not None:
                return
            if encounters.awaiting_initiative(state):
                return
            encounters.settle_initiative(db, self.campaign_id, self.combat.initiative_order)

    def settle_side_initiative(self) -> dict[str, Any] | None:
        """Roll side initiative once the participants have joined. A GM reply calls this when it
        ends, so a fight set up without an explicit roll still begins in its side order. Does
        nothing unless the rule set uses side initiative and the encounter is unsettled with at
        least two sides present."""
        if self.combat is None or encounters.side_initiative(self.combat) is None:
            return None
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            encounter = state.encounter
            if (
                encounter is None
                or encounter.settled
                or not encounter.order
                or encounter.round > 1
                or encounter.acting is not None
            ):
                return None
            present = {
                encounter.sides.get(name_key(name), "")
                or (PARTY_SIDE if state.characters[name_key(name)].kind == PC_KIND else FOES_SIDE)
                for name in encounter.order
            }
            if len(present) < 2:
                return None
            return encounters.roll_side_initiative(
                db, self.campaign_id, self.combat, self.character, self.rng
            )

    def adjust_encounter_order(
        self, order: Sequence[str] | None = None, current: str = ""
    ) -> dict[str, Any]:
        """Change the encounter's turn order, or whose turn is running now. Reserved for a
        rules-driven exception or a correction; the turn order stands in normal play."""
        with session_scope(self.engine) as db:
            return encounters.adjust_turn_order(
                db, self.campaign_id, order=order, current=current or None
            )

    def remove_participant(self, name: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return encounters.remove_participant(
                db, self.campaign_id, name, self._initiative_order()
            )

    def search_marketplace(self, query: str) -> dict[str, Any]:
        return search_marketplace(_required(self.marketplace, "a marketplace"), query)

    def attack(
        self,
        attacker: str,
        attack: str,
        target: str,
        modifier: str = "",
        targets: Sequence[str] | None = None,
        hit_modifier: int = 0,
        damage_modifier: int = 0,
        shock_modifier: int = 0,
        count: int = 0,
        force: bool = False,
        nonlethal: bool = False,
        roll_mode: str = "normal",
        reaction: bool = False,
    ) -> dict[str, Any]:
        # A reaction attack is one melee strike; a statblock's multiattack is an attack action.
        attacks = 1 if reaction else count or self.attacks_per_action(attacker)
        if attacks > 1 and targets is None:
            entries = [
                {
                    "attacker": attacker,
                    "attack": attack,
                    "modifier": modifier,
                    "hit_modifier": hit_modifier,
                    "damage_modifier": damage_modifier,
                    "shock_modifier": shock_modifier,
                    "nonlethal": nonlethal,
                }
                for _ in range(attacks)
            ]
            return self.resolve_attacks(target, entries, force=force, roll_mode=roll_mode)
        with session_scope(self.engine) as db:
            return combat.attack(
                db,
                self.campaign_id,
                attacker,
                attack,
                target,
                self._rules(),
                self.rng,
                modifier,
                plus=self.plus,
                targets=targets,
                hit_modifier=hit_modifier,
                damage_modifier=damage_modifier,
                shock_modifier=shock_modifier,
                conditions=self.conditions,
                spec=self.character,
                force=force,
                cell_feet=self._cell_feet(),
                nonlethal=nonlethal,
                roll_mode=roll_mode,
                reaction=reaction,
                objects=self.encounter_objects,
            )

    def _cell_feet(self) -> int | None:
        """The encounter grid's cell size, which attack reach and range use."""
        return self.grid.cell_feet if self.grid is not None else None

    def cell_feet(self) -> int | None:
        """The rule set's encounter cell size in feet, or None when its encounters have no
        grid. Rule-set modules use it to measure spell targets the way attacks are measured."""
        return self._cell_feet()

    def attacks_per_action(self, name: str) -> int:
        """The number of attacks a statblock makes in one action, or 1 for a custom NPC."""
        with session_scope(self.engine) as db:
            character = load_state(db, self.campaign_id).characters.get(name_key(name))
            if character is None:
                return 1
            if character.attacks_per_action > 0:
                return character.attacks_per_action
            template = next(
                (
                    monster
                    for monster in self.monsters.values()
                    if monster.name.casefold() == character.creature.casefold()
                ),
                None,
            )
            return template.attacks_per_action if template is not None else 1

    def resolve_attacks(
        self,
        target: str,
        attacks: Sequence[Mapping[str, str]],
        force: bool = False,
        roll_mode: str = "normal",
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return combat.resolve_attacks(
                db,
                self.campaign_id,
                target,
                attacks,
                self._rules(),
                self.rng,
                plus=self.plus,
                conditions=self.conditions,
                spec=self.character,
                force=force,
                cell_feet=self._cell_feet(),
                roll_mode=roll_mode,
                objects=self.encounter_objects,
            )

    def player_attack(
        self,
        target: str,
        weapon: str,
        modifier: str = "",
        attack_roll: int | None = None,
        damage_roll: int | None = None,
        hit_modifier: int = 0,
        damage_modifier: int = 0,
        shock_modifier: int = 0,
        range_band: str = "",
        dual_wield: bool = False,
        force: bool = False,
        character: str = "",
        nonlethal: bool = False,
        two_handed: bool = False,
        roll_mode: str = "normal",
        mastery: str = "",
        extra: str = "",
        extra_from: str = "",
        gm_played: bool = False,
        reaction: bool = False,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return combat.player_attack(
                db,
                self.campaign_id,
                target,
                weapon,
                self._rules(),
                self.rng,
                modifier,
                plus=self.plus,
                spec=self.character,
                weapon_feature=self._weapon_item(weapon),
                attack_roll=attack_roll,
                damage_roll=damage_roll,
                hit_modifier=hit_modifier,
                damage_modifier=damage_modifier,
                shock_modifier=shock_modifier,
                conditions=self.conditions,
                range_band=range_band,
                dual_wield=dual_wield,
                force=force,
                character=character,
                cell_feet=self._cell_feet(),
                nonlethal=nonlethal,
                two_handed=two_handed,
                roll_mode=roll_mode,
                mastery=mastery,
                extra=extra,
                extra_from=extra_from,
                gm_played=gm_played,
                reaction=reaction,
                objects=self.encounter_objects,
            )

    def attack_dice(self, weapon: str, modifier: str = "", two_handed: bool = False) -> str:
        with session_scope(self.engine) as db:
            return combat.attack_dice(
                db,
                self.campaign_id,
                weapon,
                self._rules(),
                modifier,
                two_handed=two_handed,
                spec=self.character,
            )

    def player_attack_check(
        self,
        target: str,
        weapon: str,
        modifier: str = "",
        range_band: str = "",
        dual_wield: bool = False,
        force: bool = False,
        character: str = "",
        mastery: str = "",
        extra: str = "",
        extra_from: str = "",
        reaction: bool = False,
    ) -> None:
        """Refuse a player attack before its roll prompt is shown. It makes the same checks the
        attack itself does, so the GM hears about an attack outside the character's turn, or
        one out of reach, instead of the player being asked to roll for it. A `reaction` prompt
        checks the opportunity attack instead of the turn's attack budget."""
        with session_scope(self.engine) as db:
            combat.player_attack_check(
                db,
                self.campaign_id,
                target,
                weapon,
                self._rules(),
                modifier,
                spec=self.character,
                weapon_feature=self._weapon_item(weapon),
                range_band=range_band,
                dual_wield=dual_wield,
                force=force,
                character=character,
                cell_feet=self._cell_feet(),
                mastery=mastery,
                extra=extra,
                extra_from=extra_from,
                reaction=reaction,
                objects=self.encounter_objects,
            )

    def gm_plays(self, character: str) -> bool:
        """Whether the GM plays this character for its rolls: any NPC, or a hireling whose
        turns the campaign gives to the GM. A player-input tool for such a character rolls the
        dice itself instead of asking the player."""
        with session_scope(self.engine) as db:
            return encounters.gm_plays(
                load_state(db, self.campaign_id),
                character,
                gm_plays_hirelings(db, self.campaign_id),
            )

    def refuse_action(
        self,
        action: str,
        reason: str,
        alternative: str = "",
        read_only: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Record that the player's action could not happen as stated. A refusal must come before
        any change in the turn: once another tool has changed the world, the action is already
        under way, so the refusal is refused instead. `read_only` names the lookup tools that do
        not count as a change."""
        action_text = bounded_text(action, "action", 300)
        reason_text = bounded_text(reason, "reason", 600)
        alternative_text = (
            bounded_text(alternative, "alternative", 300) if alternative.strip() else ""
        )
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            if state.turn is not None:
                allowed = _REFUSAL_SAFE_TOOLS | set(read_only)
                changed = sorted(
                    {name for name in _turn_tool_names(state.turn.messages) if name not in allowed}
                )
                if changed:
                    raise InvalidInput(
                        "this turn already changed the world with "
                        + ", ".join(changed)
                        + "; refuse an action before any change, not after. Finish what you "
                        "started, or roll the turn back first."
                    )
            record(
                db,
                self.campaign_id,
                ActionRefused(
                    action=action_text,
                    reason=reason_text,
                    alternative=alternative_text,
                ),
            )
            db.commit()
        return {
            "refused": action_text,
            "reason": reason_text,
            "alternative": alternative_text,
        }

    def turn_refused(self) -> bool:
        """Whether the open turn recorded a refusal, so no change may be made for it."""
        with session_scope(self.engine) as db:
            turn = load_state(db, self.campaign_id).turn
        return turn is not None and turn.refused

    def require_turn(self, character: str, action: str = "act", force: bool = False) -> None:
        """Refuse an action by a character who has no turn in the encounter. An encounter runs
        on turns, so only the character whose turn is running acts; a player-controlled
        character whose turn is next may act in the reply that begins the encounter, while a
        GM-played character waits for the player to press Start. `force` is the story override
        for an action that must happen outside the order."""
        if force:
            return
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            gm_played = encounters.gm_plays(
                state, character, gm_plays_hirelings(db, self.campaign_id)
            )
            error = encounters.acting_error(
                state, character, player_control=not gm_played, action=action
            )
            if error is not None:
                raise InvalidInput(error)

    def require_effect_turn(self, name: str, action: str = "affect", force: bool = False) -> None:
        """Refuse an effect that changes an NPC's encounter state while no turn is running.
        `force` is the story override for an effect that must land outside the order."""
        with session_scope(self.engine) as db:
            self._guard_effect(db, name, action, force=force)

    def require_attack(self, character: str, force: bool = False) -> None:
        """Refuse an attack action outside the character's turn, or after the turn's attack
        actions are spent, without rolling anything."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            actor = state.characters.get(name_key(character))
            if actor is None:
                raise InvalidInput(f"there is no character named {character!r}")
            gm_played = encounters.gm_plays(
                state,
                actor.name,
                gm_plays_hirelings(db, self.campaign_id),
            )
            combat.require_attack(
                state,
                actor,
                self._rules(),
                force,
                player_control=not gm_played,
            )

    def spell_attack_check(
        self,
        name: str,
        spell: str = "",
        target: str = "",
        roll_mode: str = "normal",
        force: bool = False,
    ) -> None:
        """Refuse a spell attack before its roll prompt: outside an encounter, outside the
        caster's turn, or after the turn's attack action is spent. The spell itself is
        validated by the attack once the player rolls."""
        if force:
            return
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            caster = state.characters.get(name_key(name))
            if caster is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if state.encounter is None:
                raise InvalidInput("start an encounter before making a spell attack at a creature")
            if target and name_key(target) not in state.characters:
                raise InvalidInput(f"there is no character named {target!r}")
            target_rules = (
                self.rule_set.rule_data_value("spell_targets")
                if self.rule_set is not None
                else None
            )
            find_spell = getattr(target_rules, "find_spell", None)
            check_targets = getattr(target_rules, "check_targets", None)
            if target and callable(find_spell) and callable(check_targets):
                feature = find_spell(self.character, spell)
                if feature is not None:
                    check_targets(
                        state,
                        self.cell_feet(),
                        caster,
                        feature,
                        [target],
                    )
            gm_played = encounters.gm_plays(
                state,
                caster.name,
                gm_plays_hirelings(db, self.campaign_id),
            )
            combat.require_attack(
                state,
                caster,
                self._rules(),
                False,
                player_control=not gm_played,
            )

    def _guard_effect(
        self, db: Session, name: str, action: str, *, hazard: bool = False, force: bool = False
    ) -> None:
        """Refuse an effect that changes an NPC's encounter state while no turn is running.
        `hazard` marks harm the engine resolved through a hazard, which may land outside a
        turn. `force` is the GM's story override."""
        if hazard or force:
            return
        error = encounters.effect_error(
            load_state(db, self.campaign_id),
            name,
            hireling_turns=gm_plays_hirelings(db, self.campaign_id),
            action=action,
        )
        if error is not None:
            raise InvalidInput(error)

    def hireling_attack(
        self,
        character: str,
        target: str,
        weapon: str,
        modifier: str = "",
        hit_modifier: int = 0,
        damage_modifier: int = 0,
        shock_modifier: int = 0,
        range_band: str = "",
        dual_wield: bool = False,
        force: bool = False,
        nonlethal: bool = False,
        two_handed: bool = False,
        roll_mode: str = "normal",
        mastery: str = "",
        extra: str = "",
        extra_from: str = "",
        reaction: bool = False,
    ) -> dict[str, Any]:
        """Play a hireling's attack for the GM, when the campaign gives hireling turns to the GM.
        The engine rolls the d20 and the damage, as it does for an NPC's attack. Refused when the
        hirelings' turns are the player's, which keeps this path from acting for them. A
        `reaction` strike is the hireling's opportunity attack: it waits for no turn of its own
        and spends the hireling's reaction."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            hired = state.characters.get(name_key(character))
            if hired is None:
                raise InvalidInput(f"there is no character named {character!r}")
            if not hired.hireling:
                raise InvalidInput(
                    f"{hired.name} is not a hireling; use player_attack for a player character "
                    "or attack for an NPC"
                )
            if not gm_plays_hirelings(db, self.campaign_id):
                raise InvalidInput(
                    "this campaign's hireling turns belong to the player; the player attacks "
                    "with player_attack"
                )
            encounter = state.encounter
            if not reaction and (
                encounter is None
                or not encounter.gm_played
                or name_key(encounter.acting or "") != name_key(hired.name)
            ):
                raise InvalidInput(f"{hired.name} is not taking a GM-played turn right now")
        return self.player_attack(
            target,
            weapon,
            modifier,
            hit_modifier=hit_modifier,
            damage_modifier=damage_modifier,
            shock_modifier=shock_modifier,
            range_band=range_band,
            dual_wield=dual_wield,
            force=force,
            character=character,
            nonlethal=nonlethal,
            two_handed=two_handed,
            roll_mode=roll_mode,
            mastery=mastery,
            extra=extra,
            extra_from=extra_from,
            gm_played=True,
            reaction=reaction,
        )

    def resolve_group_break(self, name: str, outcome: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return combat.resolve_group_break(db, self.campaign_id, name, outcome, self._rules())

    def modifier_dice(self, modifier: str) -> str | None:
        return attack_modifiers.modifier_dice(self._rules().modifiers, modifier)

    def player_save(self, roll: int = 0, stat: str = "", cause: str = "") -> dict[str, Any]:
        """Record the player's own d20 for a save the combat rules have marked due, or for a
        hazard save against the named stat."""
        with session_scope(self.engine) as db:
            return combat.player_save(
                db,
                self.campaign_id,
                roll,
                self._rules(),
                conditions=self.conditions,
                rng=self.rng,
                plus=self.plus,
                spec=self.character,
                stat=stat,
                cause=cause,
                features=self.features,
            )

    def player_initiative(self, roll: int = 0) -> dict[str, Any]:
        """Record the player's own d20 for initiative in the first round."""
        with session_scope(self.engine) as db:
            return combat.player_initiative(db, self.campaign_id, roll, self._rules())

    def roll_side_initiative(self) -> dict[str, Any]:
        """Roll once for each side of the encounter, once its participants have joined."""
        with session_scope(self.engine) as db:
            return encounters.roll_side_initiative(
                db, self.campaign_id, self.combat, self.character, self.rng
            )

    def set_armor(self, name: str, armor: int) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return combat.set_armor(
                db,
                self.campaign_id,
                name,
                armor,
                self._rules().armor_max,
                spec=self.character,
                rules=self.combat,
            )

    def create_magic_item(
        self,
        name: str,
        item: str,
        description: str,
        *,
        size: str = "normal",
        damage: str = "",
        cost: int = 0,
        currency: str = "silver",
    ) -> dict[str, Any]:
        """Create a permanent magic item: charge its cost and give the character an item whose
        text records what it does. The GM calls it after the magic-item project finishes."""
        if not item.strip() or not description.strip():
            raise InvalidInput("a magic item needs a name and a description")
        if isinstance(cost, bool) or not isinstance(cost, int) or cost < 0:
            raise InvalidInput("a magic item's cost must be a whole number, 0 or more")
        if damage and not is_formula(damage):
            raise InvalidInput(f"{damage!r} is not a dice formula such as 'd6'")
        rules = _required(self.inventory, "inventory")
        if size not in self.item_sizes:
            raise InvalidInput(f"there is no item size named {size!r}")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if cost:
                if character.currency.get(currency, 0) < cost:
                    raise InvalidInput(
                        f"creating {item} costs {cost} {currency}; "
                        f"{character.name} has {character.currency.get(currency, 0)}"
                    )
                record(
                    db,
                    self.campaign_id,
                    CurrencyChanged(
                        name=character.name,
                        item=currency,
                        amount=-cost,
                        cause=f"creating {item}",
                    ),
                )
            result = inventory_service.carry_item(
                db,
                self.campaign_id,
                rules,
                character.name,
                Item(item, size, self.item_sizes[size], text=description, damage=damage),
                cause=f"a magic item created by {character.name}",
            )
            db.commit()
            return {**result, "magic_item": item, "cost": cost, "currency": currency}

    def choose_feature_choice(
        self, name: str, feature: str, pick: str, choice: str, replace: str = ""
    ) -> dict[str, Any]:
        """Record a structured choice for a feature the character has, such as the attribute
        for Developed Attribute. The choice is validated against the feature's pick. A
        `:pattern` suffix selects an ability-score allocation, and a feature or spell choice
        learns the named definition. `replace` names a current choice to retrain for
        `choice`, when the pick allows retraining such as a weapon mastery changed on a rest."""
        spec = self.character
        pattern_mode = pick.endswith(":pattern")
        pick_id = pick.removesuffix(":pattern")
        found = next(
            (
                item
                for item in spec.features.values()
                if item.id == feature or name_key(item.name) == name_key(feature)
            ),
            None,
        )
        if found is None:
            raise InvalidInput(f"there is no feature named {feature!r}")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if character.features.get(found.id, 0) <= 0:
                raise InvalidInput(f"{character.name} does not have {found.name}")
            rule = next((item for item in found.picks if item.id == pick_id), None)
            if rule is None:
                raise InvalidInput(f"{found.name} has no choice named {pick_id!r}")
            choice = choice.strip()
            if not choice:
                raise InvalidInput("a feature choice cannot be empty")
            if pattern_mode:
                if not rule.patterns:
                    raise InvalidInput(f"{found.name} has no ability-score patterns")
                try:
                    mode = int(choice)
                except ValueError:
                    raise InvalidInput("an ability-score pattern must be a number") from None
                if not 0 <= mode < len(rule.patterns):
                    raise InvalidInput(f"there is no ability-score pattern {mode}")
                record(
                    db,
                    self.campaign_id,
                    FeatureChoiceMade(
                        name=character.name,
                        feature=found.id,
                        pick=f"{pick_id}:pattern",
                        choice=str(mode),
                    ),
                )
                db.commit()
                return {
                    "character": character.name,
                    "feature": found.id,
                    "pick": f"{pick_id}:pattern",
                    "choice": str(mode),
                }
            if rule.kind == "stat" and choice not in spec.stats:
                raise InvalidInput(f"{choice!r} is not an attribute")
            if rule.kind == "skill" and choice not in spec.skills:
                raise InvalidInput(f"{choice!r} is not a skill")
            if rule.kind in ("feature", "spell"):
                if rule.feature_type == "item":
                    item = spec.items.get(choice)
                    if item is None:
                        raise InvalidInput(f"there is no item named {choice!r}")
                    if rule.tags and item.tag not in rule.tags:
                        raise InvalidInput(f"{item.name} is not one of {', '.join(rule.tags)}")
                    if rule.groups and not set(rule.groups) & set(item.groups):
                        raise InvalidInput(f"{item.name} is not one of {', '.join(rule.groups)}")
                else:
                    target = spec.features.get(choice)
                    if target is None:
                        raise InvalidInput(f"there is no feature named {choice!r}")
                    if rule.kind == "spell" and target.feature_type != "spell":
                        raise InvalidInput(f"{target.name} is not a spell")
                    if rule.feature_type and target.feature_type != rule.feature_type:
                        raise InvalidInput(f"{target.name} is not a {rule.feature_type}")
                    if rule.tags and target.tag not in rule.tags:
                        raise InvalidInput(f"{target.name} is not one of {', '.join(rule.tags)}")
                    if rule.max_rank and target.rank > rule.max_rank:
                        raise InvalidInput(f"{target.name} is above rank {rule.max_rank}")
            if rule.choices and choice not in rule.choices:
                raise InvalidInput(f"{choice!r} is not one of {', '.join(rule.choices)}")
            if choice in rule.exclude:
                raise InvalidInput(f"{choice!r} cannot be chosen for {found.name}")
            key = f"{found.id}:{pick_id}"
            taken = character.feature_choices.get(key, [])
            previous = replace.strip() if isinstance(replace, str) else ""
            if replace and not previous:
                raise InvalidInput("the choice to replace cannot be empty")
            if previous:
                if not rule.retrain:
                    raise InvalidInput(f"{found.name}'s {rule.label.lower()} cannot be retrained")
                if rule.kind != "feature" or rule.feature_type != "item":
                    raise InvalidInput(
                        f"{found.name}'s {rule.label.lower()} retraining is not supported"
                    )
                if previous not in taken:
                    raise InvalidInput(
                        f"{previous!r} is not one of {character.name}'s current "
                        f"{rule.label.lower()} choices for {found.name}"
                    )
                if previous == choice:
                    raise InvalidInput(f"{choice!r} is already chosen for {found.name}")
            allowed = rule.count * character.features.get(found.id, 0)
            if not previous and len(taken) >= allowed:
                raise InvalidInput(f"{found.name} has no {rule.label} choice left")
            if rule.kind != "text" and choice in taken and choice != previous:
                raise InvalidInput(f"{choice!r} is already chosen for {found.name}")
            skill = choice if rule.grant in ("trained", "proficiency", "expertise") else ""
            skill_amount = 0
            if rule.grant == "skill":
                skill = choice
                skill_amount = rule.amount
            elif rule.grant in ("proficiency", "expertise"):
                current = character.skills.get(choice, 0)
                proficiency = int(character.stats.get("attack_bonus", 2))
                target = proficiency * (2 if rule.grant == "expertise" else 1)
                skill_amount = max(0, target - current)
            stat = ""
            stat_amount = 0
            stat_raises: dict[str, int] = {}
            if rule.kind in ("feature", "spell") and rule.feature_type != "item":
                record(
                    db,
                    self.campaign_id,
                    FeatureLearned(
                        name=character.name,
                        feature=choice,
                        feature_name=spec.features[choice].name,
                        cause=found.name,
                    ),
                )
                db.commit()
                return {
                    "character": character.name,
                    "feature": found.id,
                    "pick": pick_id,
                    "choice": choice,
                }
            if rule.grant == "modifier":
                bonus = spec.modifier(character.stats, choice) + character.stat_modifiers.get(
                    choice, 0
                )
                if rule.max_value and bonus >= rule.max_value:
                    raise InvalidInput(
                        f"{character.name}'s {spec.stats[choice].name} modifier is already at "
                        f"{rule.max_value}; {found.name} cannot raise it further"
                    )
                stat = choice
            elif rule.grant == "score":
                score = character.stats.get(choice, 0)
                amount = rule.amount
                if rule.patterns:
                    stored_mode = int(
                        character.feature_choices.get(f"{found.id}:{pick_id}:pattern", ["0"])[0]
                    )
                    amounts = rule.patterns[stored_mode]
                    amount = amounts[min(len(taken), len(amounts) - 1)]
                if rule.max_value and score + amount > rule.max_value:
                    raise InvalidInput(
                        f"{character.name}'s {spec.stats[choice].name} is already at "
                        f"{rule.max_value}; {found.name} cannot raise it further"
                    )
                stat = choice
                stat_amount = amount
                before = spec.modifier(character.stats, choice)
                after = spec.modifier({**character.stats, choice: score + amount}, choice)
                delta = after - before
                if delta:
                    level = character.counters.get("level", 1)
                    for dependent in spec.stats.values():
                        if dependent.plus_modifier != choice or dependent.derived is not None:
                            continue
                        steps = level if dependent.plus_modifier_per_level else 1
                        stat_raises[dependent.id] = delta * steps
            if previous:
                before = spec.items.get(previous)
                after = spec.items.get(choice)
                record(
                    db,
                    self.campaign_id,
                    FeatureChoiceReplaced(
                        name=character.name,
                        feature=found.id,
                        feature_name=found.name,
                        pick=pick_id,
                        previous=previous,
                        previous_name=before.name if before is not None else previous,
                        choice=choice,
                        choice_name=after.name if after is not None else choice,
                    ),
                )
                db.commit()
                return {
                    "character": character.name,
                    "feature": found.id,
                    "pick": pick_id,
                    "previous": previous,
                    "choice": choice,
                }
            record(
                db,
                self.campaign_id,
                FeatureChoiceMade(
                    name=character.name,
                    feature=found.id,
                    pick=pick_id,
                    choice=choice,
                    skill=skill,
                    skill_amount=skill_amount,
                    stat=stat,
                    stat_amount=stat_amount,
                    stat_raises=stat_raises,
                ),
            )
            db.commit()
            return {
                "character": character.name,
                "feature": found.id,
                "pick": pick_id,
                "choice": choice,
            }

    def prepare_execution(self, name: str, weapon: str) -> dict[str, Any]:
        """Prepare an execution attack with a carried weapon. The target must be unaware or
        helpless when the attack is made."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            feature = self._weapon_item(weapon)
            held = next(
                (item for item in character.items if same_item_name(item.name, weapon)), None
            )
            if feature is None and (held is None or not held.damage):
                raise InvalidInput(f"{weapon!r} is not a carried weapon with damage dice")
            record(
                db,
                self.campaign_id,
                ExecutionPrepared(name=character.name, weapon=weapon),
            )
            db.commit()
            return {"character": character.name, "weapon": weapon, "prepared": True}

    def execute(self, target: str, weapon: str) -> dict[str, Any]:
        """Make a prepared execution attack against an unaware or helpless target. A melee
        execution hits automatically and does the weapon's maximum damage."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            pc = state.pc()
            if pc is None:
                raise InvalidInput("there is no player character in this campaign")
            if not pc.execution_prepared or not same_item_name(pc.execution_weapon, weapon):
                raise InvalidInput(f"{pc.name} has not prepared an execution with {weapon!r}")
            struck = state.characters.get(name_key(target))
            if struck is None:
                raise InvalidInput(f"there is no character named {target!r}")
            helpless = {"unaware", "unconscious"}
            if not helpless.intersection(struck.conditions):
                raise InvalidInput(f"{struck.name} is aware and cannot be executed")
            feature = self._weapon_item(weapon)
            held = next((item for item in pc.items if same_item_name(item.name, weapon)), None)
            dice = (
                feature.damage
                if feature is not None and feature.damage
                else (held.damage if held is not None else "")
            )
            if not dice:
                raise InvalidInput(f"{weapon!r} has no damage dice")
            damage = max_total(dice, self.plus)
            record(db, self.campaign_id, ExecutionTaken(name=pc.name))
            result = combat.player_attack(
                db,
                self.campaign_id,
                struck.name,
                weapon,
                self._rules(),
                self.rng,
                plus=self.plus,
                spec=self.character,
                weapon_feature=feature,
                attack_roll=20,
                damage_roll=damage,
                conditions=self.conditions,
                cell_feet=self._cell_feet(),
                objects=self.encounter_objects,
            )
            db.commit()
            return {**result, "execution": True, "damage": damage}

    def grapple(self, holder: str, target: str) -> dict[str, Any]:
        """Record a successful grapple. Both characters carry the grappled condition."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            attacker = state.characters.get(name_key(holder))
            struck = state.characters.get(name_key(target))
            if attacker is None:
                raise InvalidInput(f"there is no character named {holder!r}")
            if struck is None:
                raise InvalidInput(f"there is no character named {target!r}")
            if attacker.name == struck.name:
                raise InvalidInput("a character cannot grapple themselves")
            encounter = state.encounter
            cells = self._cell_feet()
            rules = self._rules()
            if encounter is not None and cells is not None and rules.ranges is not None:
                start = encounter.cells.get(name_key(attacker.name))
                end = encounter.cells.get(name_key(struck.name))
                if start is not None and end is not None:
                    reach = rules.ranges.melee if rules.ranges.melee is not None else cells
                    distance = max(abs(end[0] - start[0]), abs(end[1] - start[1])) * cells
                    if distance > reach:
                        raise InvalidInput(
                            f"{struck.name} is {distance} feet away; a grapple needs a target "
                            f"within {reach} feet"
                        )
            record(
                db,
                self.campaign_id,
                GrappleStarted(
                    holder=attacker.name,
                    target=struck.name,
                    holder_condition=self._rules().grapple_both_conditions,
                ),
            )
            db.commit()
            return {"holder": attacker.name, "target": struck.name}

    def shove(
        self,
        name: str,
        target: str,
        prone: bool = False,
        distance: int = 5,
        cause: str = "",
    ) -> dict[str, Any]:
        """Record a successful Shove after the target's failed save: either knock it Prone or
        push it `distance` feet directly away."""
        if isinstance(distance, bool) or not isinstance(distance, int) or distance < 0:
            raise InvalidInput("a shove distance must be a whole number, 0 or more")
        if not prone and distance < 1:
            raise InvalidInput(
                "a shove either knocks the target Prone or pushes it at least 1 foot"
            )
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            shover = state.characters.get(name_key(name))
            struck = state.characters.get(name_key(target))
            if shover is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if struck is None:
                raise InvalidInput(f"there is no character named {target!r}")
            if shover.name == struck.name:
                raise InvalidInput("a character cannot shove themselves")
            reason = cause or f"{shover.name}'s shove"
            if prone:
                record(
                    db,
                    self.campaign_id,
                    ConditionAdded(name=struck.name, condition="prone", cause=reason),
                )
            if distance:
                encounter = state.encounter
                cells = self._cell_feet()
                if encounter is None or cells is None:
                    raise InvalidInput("pushing a target needs an encounter on a grid")
                start = encounter.cells.get(name_key(shover.name))
                end = encounter.cells.get(name_key(struck.name))
                if start is None or end is None:
                    raise InvalidInput("both characters must be placed on the map to push one")
                steps = max(1, (distance + cells - 1) // cells)
                dx = end[0] - start[0]
                dy = end[1] - start[1]
                step_x = 1 if dx > 0 else -1 if dx < 0 else 0
                step_y = 1 if dy > 0 else -1 if dy < 0 else 0
                record(
                    db,
                    self.campaign_id,
                    ParticipantPlaced(
                        name=struck.name,
                        column=end[0] + step_x * steps,
                        row=end[1] + step_y * steps,
                    ),
                )
            db.commit()
            return {
                "character": shover.name,
                "target": struck.name,
                "prone": prone,
                "pushed": distance,
            }

    def break_grapple(self, name: str) -> dict[str, Any]:
        """End a grapple, freeing both characters."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if not character.grappling and not character.grappled_by:
                raise InvalidInput(f"{character.name} is not grappling")
            record(db, self.campaign_id, GrappleEnded(name=character.name))
            db.commit()
            return {"character": character.name}

    def surprise(self, name: str) -> dict[str, Any]:
        """Mark a character as surprised. The rule set decides what surprise does: it either
        costs turns or changes the character's initiative roll."""
        rules = self._rules()
        if rules.surprise_turns <= 0 and not rules.surprise_initiative:
            raise InvalidInput("this rule set has no surprise rule")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if (
                rules.surprise_initiative
                and state.encounter is not None
                and state.encounter.settled
            ):
                raise InvalidInput(
                    "initiative is already set; mark a surprised combatant before it is rolled"
                )
            record(
                db,
                self.campaign_id,
                Surprised(
                    name=character.name,
                    turns=rules.surprise_turns,
                    initiative=rules.surprise_initiative,
                ),
            )
            db.commit()
            result: dict[str, Any] = {"character": character.name}
            if rules.surprise_turns:
                result["turns"] = rules.surprise_turns
            if rules.surprise_initiative:
                result["initiative"] = rules.surprise_initiative
            return result

    def total_defense(self, name: str, force: bool = False) -> dict[str, Any]:
        """Spend a Main action on total defense. The configured bonus lasts until the
        character's next turn. `force` is the story override for an action outside the turn."""
        rules = self._rules()
        if rules.total_defense_bonus <= 0:
            raise InvalidInput("this rule set has no total defense action")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if state.encounter is None:
                raise InvalidInput("total defense is only used in an encounter")
            combat.require_attack(
                state,
                character,
                rules,
                force,
                player_control=not encounters.gm_plays(
                    state,
                    character.name,
                    gm_plays_hirelings(db, self.campaign_id),
                ),
            )
            record(
                db,
                self.campaign_id,
                TotalDefenseTaken(name=character.name, bonus=rules.total_defense_bonus),
            )
            db.commit()
            return {
                "character": character.name,
                "bonus": rules.total_defense_bonus,
                "armor": load_state(db, self.campaign_id)
                .characters[name_key(character.name)]
                .armor,
            }

    def combat_action(
        self,
        name: str,
        action: str,
        target: str = "",
        trigger: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Take a named combat action that is not an attack: Dash, Disengage, Dodge, Help,
        Hide, Ready, or Search. The action is spent and its lasting effect is recorded.
        `force` is the story override for an action outside the character's turn."""
        action = action.strip().casefold()
        allowed = {"dash", "disengage", "dodge", "help", "hide", "ready", "search"}
        if action not in allowed:
            raise InvalidInput("action must be one of: " + ", ".join(sorted(allowed)))
        if action == "ready" and not trigger.strip():
            raise InvalidInput("a Readied action needs the trigger that releases it")
        if action == "help" and not target.strip():
            raise InvalidInput("Help needs the creature being helped")
        if action == "help":
            # Help may aid an ally or distract an enemy, but the target must exist before the
            # action is spent so a typo does not cost the turn's action.
            with session_scope(self.engine) as db:
                state = load_state(db, self.campaign_id)
                helped = state.characters.get(name_key(target))
                if helped is None:
                    raise InvalidInput(f"there is no character named {target!r}")
        self.use_turn_resource(
            name,
            "action",
            cause=f"the {action.title()} action",
            disengage=action == "disengage",
            force=force,
        )
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            result: dict[str, Any] = {"character": character.name, "action": action}
            if action in {"dodge", "hide"}:
                condition = "dodging" if action == "dodge" else "hidden"
                record(
                    db,
                    self.campaign_id,
                    ConditionAdded(
                        name=character.name,
                        condition=condition,
                        cause=f"the {action.title()} action",
                        until=character.name,
                    ),
                )
                result["condition"] = condition
            elif action == "help":
                helped = state.characters[name_key(target)]
                record(
                    db,
                    self.campaign_id,
                    ConditionAdded(
                        name=helped.name,
                        condition="helped",
                        cause=f"{character.name}'s Help action",
                        until=character.name,
                    ),
                )
                result["target"] = helped.name
            elif action == "ready":
                record(
                    db,
                    self.campaign_id,
                    MarkSet(
                        name=character.name,
                        key="readied",
                        value={"trigger": trigger.strip()},
                        text=f"{character.name} readies an action for: {trigger.strip()}",
                    ),
                )
                result["trigger"] = trigger.strip()
            db.commit()
            return result

    def grant_extra_action(self, name: str, amount: int = 1) -> dict[str, Any]:
        """Grant extra actions this turn, such as Action Surge."""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 1:
            raise InvalidInput("an extra action grant must be a whole number, 1 or more")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if state.encounter is None:
                raise InvalidInput("extra actions are only granted in an encounter")
            record(
                db,
                self.campaign_id,
                EncounterActionGranted(name=character.name, amount=amount),
            )
            db.commit()
            return {"character": character.name, "extra_actions": amount}

    def use_turn_resource(
        self,
        name: str,
        resource: str,
        cause: str = "",
        disengage: bool = False,
        *,
        ask_reaction: bool = False,
        reaction_confirmed: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Spend one of the encounter's turn resources for the acting character. Rule sets
        without a configured budget do not expose this tool. `disengage` marks the action as
        the Disengage action, so the character's movement provokes no opportunity attacks until
        their next turn begins. A reaction for a player-controlled character is the player's
        choice: with `ask_reaction`, an unconfirmed reaction raises `ReactionChoice` before
        anything is spent, and `reaction_confirmed` records the player's yes. `force` is the
        story override: it spends the resource outside the character's turn or after the
        budget is spent."""
        rules = self._rules()
        if resource not in ("action", "bonus_action", "reaction"):
            raise InvalidInput("resource must be action, bonus_action, or reaction")
        if disengage and resource != "action":
            raise InvalidInput("only the Disengage action marks the character as disengaged")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if prevents_actions(character, self.conditions) and not force:
                raise InvalidInput(f"{character.name} is incapacitated and cannot act")
            encounter = state.encounter
            if encounter is None:
                raise InvalidInput("turn resources are only spent in an encounter")
            if resource == "reaction":
                # A reaction may be spent on any creature's turn, including someone else's, so
                # there is no acting check; only a participant of the encounter may spend one.
                if character.name not in encounter.order and not force:
                    raise InvalidInput(f"{character.name} is not in the encounter")
            elif force:
                pass
            elif encounter.acting is None or name_key(encounter.acting) != name_key(character.name):
                player_control = not encounters.gm_plays(
                    state,
                    character.name,
                    gm_plays_hirelings(db, self.campaign_id),
                )
                error = encounters.acting_error(
                    state,
                    character.name,
                    player_control=player_control,
                    action=f"spend {_with_article(resource.replace('_', ' '))}",
                )
                if error is not None:
                    raise InvalidInput(error)
            limit = (
                rules.actions_per_turn + encounter.extra_actions
                if resource == "action"
                else rules.bonus_actions_per_turn
                if resource == "bonus_action"
                else rules.reactions_per_round
            )
            used = (
                encounter.actions_used
                if resource == "action"
                else encounter.bonus_actions_used
                if resource == "bonus_action"
                else encounter.reactions_used.get(name_key(character.name), 0)
            )
            if limit <= 0 and not force:
                raise InvalidInput(f"this rule set does not track {resource.replace('_', ' ')}s")
            if used >= limit and not force:
                raise InvalidInput(
                    f"{character.name} has no {resource.replace('_', ' ')} left this "
                    f"{'round' if resource == 'reaction' else 'turn'}"
                )
            if (
                resource == "reaction"
                and ask_reaction
                and not reaction_confirmed
                and not encounters.gm_plays(
                    state,
                    character.name,
                    gm_plays_hirelings(db, self.campaign_id),
                )
            ):
                # The player decides whether to spend a reaction; the validation above has
                # already refused a reaction that could not be spent.
                raise ReactionChoice(
                    character.name,
                    cause or f"spending a {resource.replace('_', ' ')}",
                    resource,
                )
            record(
                db,
                self.campaign_id,
                EncounterResourceUsed(name=character.name, resource=resource, disengage=disengage),
            )
            db.commit()
            result = {
                "character": character.name,
                "resource": resource,
                "remaining": max(0, limit - used - 1),
                "cause": cause or f"spending a {resource.replace('_', ' ')}",
            }
            if force:
                result["forced"] = True
            if disengage:
                result["disengage"] = True
            return result

    def apply_temporary_defense(
        self,
        name: str,
        bonus: int,
        source: str = "",
        immunities: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Add a feature's short-term armor bonus and immunities, such as the Shield spell's.
        They end at the start of the character's next turn, when the encounter ends, or after a
        rest."""
        if bonus <= 0 and not immunities:
            raise InvalidInput("a temporary defense needs a bonus or an immunity")
        if bonus < 0:
            raise InvalidInput("a temporary defense bonus must be at least 1")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if character.out_of_play:
                raise InvalidInput(f"{character.name} can no longer act")
            record(
                db,
                self.campaign_id,
                TemporaryDefenseTaken(
                    name=character.name,
                    bonus=bonus,
                    source=source,
                    immunities=tuple(immunities),
                ),
            )
            db.commit()
            result = {
                "character": character.name,
                "bonus": bonus,
                "armor": character.armor + bonus,
                "source": source,
            }
            if immunities:
                result["immunities"] = list(immunities)
            return result

    def grant_temporary_hit_points(
        self, name: str, amount: int, source: str = "", replace: bool = False
    ) -> dict[str, Any]:
        """Give a character temporary hit points. Temporary hit points do not stack, so a new
        grant keeps the larger pool unless `replace` says the new effect replaces it."""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise InvalidInput("temporary hit points must be a whole number, 0 or more")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if character.out_of_play:
                raise InvalidInput(f"{character.name} can no longer act")
            new_value = amount if replace else max(character.temporary_hp, amount)
            record(
                db,
                self.campaign_id,
                TemporaryHitPointsChanged(name=character.name, amount=new_value, source=source),
            )
            db.commit()
            return {
                "character": character.name,
                "temporary_hp": new_value,
                "source": source,
            }

    def recalculate_defense(self, name: str) -> dict[str, Any]:
        rules = self.combat
        if rules is None or not rules.defense_base:
            raise InvalidInput("this rule set does not track equipped defense")
        with session_scope(self.engine) as db:
            found = _character_named(load_state(db, self.campaign_id), name)
            if not found.defense_tracked:
                raise InvalidInput(f"{found.name}'s equipped defense has not been recorded")
            value = combat.recalculate_defense(
                db,
                self.campaign_id,
                found.name,
                self.character,
                rules,
                conditions=self.conditions,
            )
            db.commit()
            return {"character": found.name, "armor": value}

    def revive_character(
        self, name: str, hp: int = 1, cause: str = "", by: str = ""
    ) -> dict[str, Any]:
        """Return a dead character to play with `hp` hit points."""
        if isinstance(hp, bool) or not isinstance(hp, int) or hp < 1:
            raise InvalidInput("revival must restore at least 1 hit point")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character named {name!r}")
            if not character.dead:
                raise InvalidInput(f"{character.name} is not dead")
            record(
                db,
                self.campaign_id,
                CharacterRevived(
                    name=character.name,
                    hp=hp,
                    cause=cause or "a revival spell",
                    by=by,
                ),
            )
            db.commit()
            return {"character": character.name, "revived": True, "hp": hp}

    def recover_character(self, name: str, explanation: str, consequence: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return combat.recover_character(
                db, self.campaign_id, name, explanation, consequence, self._rules()
            )

    def heal_character(
        self,
        name: str,
        amount: int,
        stat: str | None = None,
        cause: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        if stat is None:
            if self.combat is None or self.combat.healing_stat is None:
                raise InvalidInput("this rule set has no default healing stat")
            stat = self.combat.healing_stat
        with session_scope(self.engine) as db:
            self._guard_effect(db, name, "heal", force=force)
            return combat.heal_character(
                db,
                self.campaign_id,
                name,
                stat,
                amount,
                cause,
                self.combat,
                rule_set=self.rule_set,
            )

    def harm_character(
        self,
        name: str,
        stat: str,
        amount: int,
        cause: str,
        hazard: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            self._guard_effect(db, name, "harm", hazard=hazard, force=force)
            return combat.harm_character(
                db,
                self.campaign_id,
                name,
                stat,
                amount,
                cause,
                self._rules(),
                spec=self.character,
                rng=self.rng,
                plus=self.plus,
            )

    def resolve_hazard(
        self,
        hazard: str,
        targets: list[str],
        save: str = "",
        save_modifier: int = 0,
        damage: str = "",
        half_on_save: bool = False,
        condition: str = "",
        stat: str = "",
        cause: str = "",
    ) -> dict[str, Any]:
        """Resolve a trap, fall, fire, poison, or other hazard against its NPC victims."""
        with session_scope(self.engine) as db:
            return combat.resolve_hazard(
                db,
                self.campaign_id,
                _required(self.combat, "combat"),
                self.rng,
                hazard,
                targets,
                save=save,
                save_modifier=save_modifier,
                damage=damage,
                half_on_save=half_on_save,
                condition=condition,
                stat=stat,
                cause=cause,
                spec=self.character,
                conditions=self.conditions,
                features=self.features,
                plus=self.plus,
            )

    def set_debug_stat(self, name: str, stat: str, remaining: int) -> dict[str, Any]:
        """Set a player character's current score for one stat, for testing damage rules."""
        with session_scope(self.engine) as db:
            return combat.set_debug_stat(db, self.campaign_id, name, stat, remaining)

    def add_condition(
        self,
        name: str,
        condition: str,
        cause: str,
        hazard: bool = False,
        force: bool = False,
        until: str = "",
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            self._guard_effect(db, name, "add a condition to", hazard=hazard, force=force)
            result = add_condition(
                db,
                self.campaign_id,
                name,
                condition,
                cause,
                self.conditions,
                self.combat,
                until=until,
            )
            if self.rule_set is not None:
                from cygnusloom.services.triggers import fire_triggers

                fire_triggers(
                    db,
                    self.campaign_id,
                    self.rule_set,
                    "condition_gained",
                    characters=[str(result.get("character") or name)],
                    context={"condition": str(result.get("condition") or condition)},
                    rng=self.rng,
                    plus=self.plus,
                    cause=cause,
                )
                db.commit()
            return result

    def end_condition(self, name: str, condition: str, how: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            result = end_condition(
                db,
                self.campaign_id,
                name,
                condition,
                how,
                self.combat,
                self.conditions,
                self.rng,
                plus=self.plus,
                spec=self.character,
                condition_ends=self.condition_ends,
            )
            if self.rule_set is not None:
                from cygnusloom.services.triggers import fire_triggers

                fire_triggers(
                    db,
                    self.campaign_id,
                    self.rule_set,
                    "condition_ended",
                    characters=[str(result.get("character") or name)],
                    context={
                        "condition": str(result.get("condition") or condition),
                        "how": str(result.get("ended_by") or how),
                    },
                    rng=self.rng,
                    plus=self.plus,
                    cause=f"{condition} ended",
                )
                db.commit()
            return result

    def retreat(self, name: str, safe: bool) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return morale.retreat(
                db, self.campaign_id, name, safe, self._rules(), self.rng, plus=self.plus
            )

    def player_retreat(self, safe: bool, roll: int = 0) -> dict[str, Any]:
        """Record the player's own d20 for a retreat."""
        with session_scope(self.engine) as db:
            return morale.player_retreat(db, self.campaign_id, safe, roll, self._rules())

    def surrender(self, name: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return combat.surrender(db, self.campaign_id, name, self._rules())

    def _rules(self) -> CombatRules:
        if self.combat is None:
            raise InvalidInput("this rule set has no combat")
        return self.combat

    def _initiative_order(self) -> encounters.InitiativeOrder | None:
        return self.combat.initiative_order if self.combat is not None else None

    def place_participant(
        self, name: str, column: int, row: int, force: bool = False
    ) -> dict[str, Any]:
        player_control = not self.gm_plays(name)
        with session_scope(self.engine) as db:
            return encounters.place_participant(
                db,
                self.campaign_id,
                name,
                column,
                row,
                self.grid,
                self.terrain,
                self.encounter_objects,
                force=force,
                player_control=player_control,
                conditions=self.conditions,
            )

    def add_note(self, text: str, subject: str | None = None) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return add_note(db, self.campaign_id, text, subject)

    def record_setting(self, topic: str, detail: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return record_setting(db, self.campaign_id, topic, detail)

    def set_campaign_setting(self, setting: str, value: bool) -> dict[str, Any]:
        """Change a campaign-wide setting, only at the owner's explicit request."""
        # Campaigns imports this module, so the service is imported when the tool runs.
        from cygnusloom.services import campaigns as campaigns_service

        return campaigns_service.set_campaign_setting_from_turn(
            self.engine, self.campaign_id, setting, value
        )

    def set_music(self, mood: str) -> dict[str, Any]:
        """Set the background-music mood for the current scene. The browser chooses a track
        from the licensed pack; the GM never needs the catalog."""
        if mood not in MOODS:
            raise InvalidInput(f"mood must be one of: {', '.join(MOODS)}")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            scene = scene_key(state)
            cue = state.music
            if cue is not None and cue.mood == mood and cue.scene == scene:
                # The same cue in the same scene is already in the log. This keeps a model that
                # repeats the call from filling the transcript with identical events.
                return {"mood": mood}
            record(
                db,
                self.campaign_id,
                MusicCued(
                    mood=mood,
                    source="gm",
                    scene=scene,
                ),
            )
            db.commit()
        return {"mood": mood}

    def record_settings(self, facts: list[dict[str, str]]) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return record_settings(db, self.campaign_id, facts)

    def update_note(self, note_id: int, text: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return update_note(db, self.campaign_id, note_id, text)

    def delete_note(self, note_id: int) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return delete_note(db, self.campaign_id, note_id)

    def search_notes(self, query: str) -> dict[str, list[dict[str, Any]]]:
        with session_scope(self.engine) as db:
            return search_notes(load_state(db, self.campaign_id), query)

    def create_storyline(
        self,
        name: str,
        summary: str,
        plot: str | None = None,
        characters: Sequence[str] | None = None,
        locations: Sequence[str] | None = None,
        objects: Sequence[str] | None = None,
        notes: str | None = None,
        focus: bool = False,
        question: str | None = None,
        forces: Sequence[str] | None = None,
        pressure: str | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return create_storyline(
                db,
                self.campaign_id,
                name,
                summary,
                plot,
                characters,
                locations,
                objects,
                notes,
                focus,
                question,
                forces,
                pressure,
            )

    def update_storyline(
        self,
        storyline: str,
        name: str | None = None,
        summary: str | None = None,
        plot: str | None = None,
        characters: Sequence[str] | None = None,
        locations: Sequence[str] | None = None,
        objects: Sequence[str] | None = None,
        notes: str | None = None,
        active: bool | None = None,
        question: str | None = None,
        forces: Sequence[str] | None = None,
        pressure: str | None = None,
    ) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return update_storyline(
                db,
                self.campaign_id,
                storyline,
                name,
                summary,
                plot,
                characters,
                locations,
                objects,
                notes,
                active,
                question,
                forces,
                pressure,
            )

    def focus_storyline(self, storyline: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return focus_storyline(db, self.campaign_id, storyline)

    def deactivate_storyline(self, storyline: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return deactivate_storyline(db, self.campaign_id, storyline)

    def resolve_storyline(self, storyline: str, resolution: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return resolve_storyline(db, self.campaign_id, storyline, resolution)

    def search_storylines(self, query: str) -> dict[str, list[dict[str, Any]]]:
        with session_scope(self.engine) as db:
            return search_storylines(load_state(db, self.campaign_id), query)

    def append_journal(self, text: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return append_journal(db, self.campaign_id, text)

    def replace_in_journal(self, old_text: str, new_text: str) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return replace_in_journal(db, self.campaign_id, old_text, new_text)

    def search_journal(self, query: str, context: int = 1) -> dict[str, list[dict[str, Any]]]:
        with session_scope(self.engine) as db:
            return search_journal(load_state(db, self.campaign_id), query, context)

    def view_journal(self, start_line: int = 1, end_line: int | None = None) -> dict[str, Any]:
        with session_scope(self.engine) as db:
            return view_journal(load_state(db, self.campaign_id), start_line, end_line)

    def undo_narration(self, reason: str) -> dict[str, Any]:
        """Set the narration currently being reviewed aside. The narration was never recorded,
        so this records only the review's reason for the narration that replaces it."""
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            if state.turn is None or not state.turn.narrating:
                raise InvalidInput("there is no narration to review")
            note = bounded_text(reason, "reason", MAX_TEXT).strip()
            if not note:
                raise InvalidInput("reason must say what is wrong with the narration")
            record(db, self.campaign_id, NarrationUndone(reason=note))
            db.commit()
        return {"undone": "narration", "reason": note}

    def start_project(
        self,
        name: str,
        kind: str,
        goal: str,
        target: int = 0,
        force: bool = False,
        owner: str = "",
    ) -> dict[str, Any]:
        """Begin a project, research effort, magic working, or faction turn. A source-defined
        kind supplies its target, cost, currency, and required skill."""
        name = name.strip()
        kind = kind.strip()
        goal = goal.strip()
        if not name or not kind or not goal:
            raise InvalidInput("a project needs a name, a kind, and a goal")
        definition = self.projects.get(kind)
        if definition is not None:
            target = target or definition.target
        if isinstance(target, bool) or not isinstance(target, int) or target < 1:
            raise InvalidInput("a project's target must be a whole number, 1 or more")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            existing = state.projects.get(name_key(name))
            if existing is not None and not force:
                raise InvalidInput(f"there is already a project named {name!r}")
            payer = state.characters.get(name_key(owner)) if owner else state.pc()
            if definition is not None and definition.cost:
                if payer is None:
                    raise InvalidInput(f"{definition.label} needs a character to pay its cost")
                if (
                    definition.currency
                    and payer.currency.get(definition.currency, 0) < definition.cost
                ):
                    raise InvalidInput(
                        f"{definition.label} costs {definition.cost} {definition.currency}; "
                        f"{payer.name} has {payer.currency.get(definition.currency, 0)}"
                    )
                if (
                    definition.skill
                    and payer.skills.get(definition.skill, 0) < definition.skill_level
                ):
                    raise InvalidInput(
                        f"{definition.label} needs {definition.skill} "
                        f"level {definition.skill_level}"
                    )
                if definition.currency:
                    record(
                        db,
                        self.campaign_id,
                        CurrencyChanged(
                            name=payer.name,
                            item=definition.currency,
                            amount=-definition.cost,
                            cause=f"starting {name}",
                        ),
                    )
            record(
                db,
                self.campaign_id,
                ProjectStarted(
                    name=name,
                    project_kind=kind,
                    kind_label=definition.label if definition is not None else kind,
                    goal=goal,
                    target=target,
                    cost=definition.cost if definition else 0,
                    currency=definition.currency if definition else "",
                    owner=payer.name if payer else "",
                ),
            )
            db.commit()
            return self._project_view(db, name)

    def advance_project(self, name: str, amount: int, note: str = "") -> dict[str, Any]:
        """Add progress to a project, completing it when it reaches its target."""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 1:
            raise InvalidInput("progress must be a whole number, 1 or more")
        with session_scope(self.engine) as db:
            project = load_state(db, self.campaign_id).projects.get(name_key(name))
            if project is None:
                raise InvalidInput(f"there is no project named {name!r}")
            if project.completed:
                raise InvalidInput(f"{project.name} is already complete")
            if project.abandoned:
                raise InvalidInput(f"{project.name} was abandoned")
            record(
                db,
                self.campaign_id,
                ProjectAdvanced(name=project.name, amount=amount, note=note.strip()),
            )
            db.commit()
            result = self._project_view(db, project.name)
            if result.get("completed") and self.rule_set is not None:
                from cygnusloom.services.triggers import fire_triggers

                fire_triggers(
                    db,
                    self.campaign_id,
                    self.rule_set,
                    "project_completed",
                    characters=[project.owner] if project.owner else None,
                    context={"project": project.name},
                    rng=self.rng,
                    plus=self.plus,
                    cause=f"{project.name} completed",
                )
                db.commit()
            return result

    def abandon_project(self, name: str, reason: str = "") -> dict[str, Any]:
        with session_scope(self.engine) as db:
            project = load_state(db, self.campaign_id).projects.get(name_key(name))
            if project is None:
                raise InvalidInput(f"there is no project named {name!r}")
            record(db, self.campaign_id, ProjectAbandoned(name=project.name, reason=reason.strip()))
            db.commit()
            return self._project_view(db, project.name)

    def list_projects(self) -> list[dict[str, Any]]:
        with session_scope(self.engine) as db:
            return [
                self._project_view(db, project.name)
                for project in load_state(db, self.campaign_id).projects.values()
            ]

    def _project_view(self, db: Any, name: str) -> dict[str, Any]:
        project = load_state(db, self.campaign_id).projects[name_key(name)]
        return {
            "ref": project.ref,
            "name": project.name,
            "kind": project.kind,
            "kind_label": project.kind_label or project.kind,
            "goal": project.goal,
            "progress": project.progress,
            "target": project.target,
            "completed": project.completed,
            "abandoned": project.abandoned,
            "cost": project.cost,
            "currency": project.currency,
            "owner": project.owner,
            "notes": list(project.notes),
        }

    def campaign_options(self) -> dict[str, Any]:
        """The options chosen once for the campaign, such as its experience track."""
        with session_scope(self.engine) as db:
            return dict(load_state(db, self.campaign_id).options)

    def resolve_ref(self, ref: str, kind: str) -> str:
        """The display name or content id a handle names, for a tool that takes a handle.

        A campaign kind resolves in state; a content kind resolves in the rule set. `feature` is a
        union: a rule set's features and the ones a character invented, which carry a `custom-`
        prefix and so can never collide.
        """
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
        found = refs.resolve(state, ref, kind, content=self._findable_content())
        name = getattr(found, "name", "")
        if name:
            return name
        return getattr(found, "id", "") or ref

    def find(
        self,
        kind: str,
        query: str = "",
        max_price: float | None = None,
    ) -> dict[str, Any]:
        """Rows of one kind that match a query, each with the ref a tool argument needs.

        An empty query lists the kind, so this doubles as the index of what exists. A miss names
        the tool that would create the thing, so the GM never has to invent a ref.
        """
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
        return find_service.find(
            state,
            kind,
            query,
            content=self._findable_content(),
            max_price=max_price,
        )

    def _findable_content(self) -> dict[str, Any]:
        """The content tables `find` can search, by kind."""
        raw = self.items
        if hasattr(raw, "marketplace"):
            marketplace = raw.marketplace
            items = {entry.id: entry for entry in (marketplace.items if marketplace else ())}
        elif isinstance(raw, Mapping):
            items = dict(raw)
        else:
            items = {}
        return {
            "item": items,
            "monster": dict(self.monsters),
            "condition": dict(self.conditions),
            "feature": dict(self.character.features),
            "move": dict(self.moves),
        }

    def rename(self, ref: str, name: str) -> dict[str, Any]:
        """Change a character's or a place's display name, keeping its handle.

        Players refer to characters and places by name, so a name has to stay unique and has to be
        fixable. The handle is what keeps every earlier tool call pointing at the same entity.
        """
        wanted = name.strip()
        if not wanted:
            raise InvalidInput("a name is required")
        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
            found = state.by_ref(ref.strip())
            if found is None or found.kind_of not in {"character", "place"}:
                raise InvalidInput(
                    f"there is no character or place with ref {ref!r}; use find to get one"
                )
            existing = state.named(wanted)
            if existing is not None and existing is not found:
                what = "location" if existing.kind_of == "place" else "character"
                raise InvalidInput(
                    f"the name {wanted!r} is already used by the {what} {existing.name!r}; "
                    "choose another name"
                )
            event = CharacterRenamed if found.kind_of == "character" else LocationRenamed
            record(
                db,
                self.campaign_id,
                event(ref=found.ref, before=found.name, after=wanted),
            )
            db.commit()
        return {"ref": found.ref, "name": wanted, "before": found.name, "kind": found.kind_of}

    def lookup_move(self, move: str) -> dict[str, Any]:
        """A move's full definition, so the GM can see when it triggers and what its bands do."""
        found = self.moves.get(move.strip())
        if found is None:
            found = next(
                (
                    candidate
                    for candidate in self.moves.values()
                    if candidate.label.casefold() == move.strip().casefold()
                ),
                None,
            )
        if found is None:
            raise InvalidInput(f"there is no move named {move!r}")
        return {
            "id": found.id,
            "label": found.label,
            "description": found.description,
            "dice": found.dice,
            "stat": found.stat,
            "stat_choice": list(found.stat_choice),
            "skill": found.skill,
            "bands": [
                {
                    "label": band.label,
                    "min": band.min,
                    "text": band.text,
                }
                for band in found.bands
            ],
        }

    def lookup_condition(self, condition: str) -> dict[str, Any]:
        """A condition's full definition, so the GM can read what it does and how it ends."""
        wanted = condition.strip()
        found = self.conditions.get(wanted)
        if found is None:
            found = next(
                (
                    candidate
                    for candidate in self.conditions.values()
                    if candidate.label.casefold() == wanted.casefold()
                ),
                None,
            )
        if found is None:
            raise InvalidInput(f"there is no condition named {condition!r}")
        return {
            "id": found.id,
            "label": found.label,
            "description": found.description,
            "ends": list(found.ends),
            "on_end": [dict(effect) for effect in found.on_end],
            "modifies": dict(found.modifies),
            "dying": found.dying,
            "fatal": found.fatal,
        }

    def lookup_feature(self, feature: str) -> dict[str, Any]:
        """A feature's full definition, by id or name, so the GM can read a spell, art, Focus,
        or class ability before resolving it."""
        wanted = feature.strip()
        try:
            ident = resolve_id(
                self.character.features,
                wanted,
                kind="feature",
                names=lambda found: (found.name,),
            )
        except AmbiguousId as exc:
            raise InvalidInput(str(exc)) from exc
        except LookupError:
            ident = ""
        found = self.character.features.get(ident) if ident else None
        if found is None:
            with session_scope(self.engine) as db:
                state = load_state(db, self.campaign_id)
            located = custom_features.find_custom_feature_in_state(state, wanted)
            if located is not None:
                return custom_features.feature_view(located[1])
            raise InvalidInput(f"there is no feature named {feature!r}")
        return {
            "id": found.id,
            "name": found.name,
            "feature_type": found.feature_type,
            "tag": found.tag,
            "rank": found.rank,
            "description": found.description,
            "effects": [dict(effect) for effect in found.effects],
            "imposes": list(found.imposes),
            "rules": list(found.rules),
        }

    def create_custom_feature(
        self,
        character: str,
        name: str,
        feature_type: str,
        description: str,
        tag: str = "",
        rank: int = 0,
        subject: str = "",
        base: str = "",
        mods: list[str] | None = None,
        stress: int = 0,
        cause: str = "",
    ) -> dict[str, Any]:
        """Create and learn a feature invented during play."""
        with session_scope(self.engine) as db:
            return custom_features.create_custom_feature(
                db,
                self.campaign_id,
                character,
                name,
                feature_type,
                description,
                tag=tag,
                rank=rank,
                subject=subject,
                base=base,
                mods=mods,
                stress=stress,
                cause=cause,
                feature_types=self.character.feature_types,
            )

    def update_custom_feature(
        self,
        character: str,
        feature: str,
        name: str | None = None,
        description: str | None = None,
        tag: str | None = None,
        rank: int | None = None,
        subject: str | None = None,
        base: str | None = None,
        mods: list[str] | None = None,
        stress: int | None = None,
    ) -> dict[str, Any]:
        """Change one of a character's invented features."""
        with session_scope(self.engine) as db:
            return custom_features.update_custom_feature(
                db,
                self.campaign_id,
                character,
                feature,
                name=name,
                description=description,
                tag=tag,
                rank=rank,
                subject=subject,
                base=base,
                mods=mods,
                stress=stress,
            )

    def remove_custom_feature(self, character: str, feature: str) -> dict[str, Any]:
        """Give up one of a character's invented features."""
        with session_scope(self.engine) as db:
            return custom_features.remove_custom_feature(db, self.campaign_id, character, feature)

    def list_custom_features(self, character: str) -> list[dict[str, Any]]:
        """List a character's invented features."""
        with session_scope(self.engine) as db:
            return custom_features.list_custom_features(db, self.campaign_id, character)

    def list_content_types(self) -> dict[str, Any]:
        """The data-only content types a campaign may invent, with their one-line summaries."""
        from cygnusloom.content import custom_guides

        return {
            "types": custom_guides.kind_list(),
            "unavailable": sorted(custom_guides.EXCLUDED_TYPES),
            "next": (
                "Call describe_content_type with a type name for its fields, notes, and "
                "JSON example."
            ),
        }

    def describe_content_type(self, content_type: str) -> dict[str, Any]:
        """How to write one kind of campaign custom content, or why it cannot be invented."""
        from cygnusloom.content import custom_guides

        found = custom_guides.guide(content_type)
        if found is None:
            raise InvalidInput(custom_guides.describe_text(content_type))
        return {
            "type": found.kind,
            "summary": found.summary,
            "fields": [
                {
                    "name": field.name,
                    "type": field.type,
                    "required": field.required,
                    "description": field.description,
                }
                for field in found.fields
            ],
            "notes": list(found.notes),
            "example": dict(found.example),
            "text": custom_guides.describe_text(found.kind),
        }

    def _custom_content_context(self) -> tuple[ContentLibrary, str]:
        if self.library is None or self.rule_set is None:
            raise InvalidInput("this campaign has no loaded rule set for custom content")
        return self.library, self.rule_set.id

    def _refresh_content(self) -> None:
        """Rebuild this tool's merged content after the campaign's custom JSON changes."""
        if self.library is None or self.rule_set is None:
            return
        from cygnusloom.services import custom_content

        with session_scope(self.engine) as db:
            state = load_state(db, self.campaign_id)
        base = self.base_rule_set or custom_content.rule_set_without_custom(
            self.library, self.rule_set, state
        )
        object.__setattr__(self, "base_rule_set", base)
        effective = custom_content.rule_set_for(
            self.library, self.rule_set.id, state, base_rule_set=base
        )
        world = self.world_content
        updates: dict[str, Any] = {
            "rule_set": effective,
            "character": effective.character,
            "rule_data": effective.rule_data,
            "grid": effective.grid,
            "terrain": effective.terrain,
            "encounter_objects": effective.encounter_objects,
            "encounter_templates": effective.encounter_templates,
            "combat": effective.combat,
            "tables": {**effective.tables, **(world.tables if world else {})},
            "monsters": {**effective.monsters, **(world.monsters if world else {})},
            "features": dict(world.features) if world else {},
            "items": dict(world.items) if world else {},
            "checks": effective.checks,
            "conditions": effective.conditions,
            "projects": effective.projects,
            "faction_assets": effective.faction_assets,
            "campaign_clocks": effective.campaign_clocks,
            "threats": effective.threats,
            "site_types": effective.site_types,
            "vehicles": effective.vehicles,
            "vehicle_slots": effective.vehicle_slots,
            "vehicle_faults": effective.vehicle_faults,
            "recipes": effective.recipes,
            "improvements": effective.improvements,
            "dice_tables": {**effective.dice_tables, **(world.dice_tables if world else {})},
            "moves": effective.moves,
            "counters": effective.counters,
            "advancements": effective.advancements,
            "level_ups": effective.level_ups,
            "periods": effective.periods,
            "tallies": effective.tallies,
            "relations": effective.relations,
            "clock_rules": effective.clock,
            "rests": effective.rests,
            "interrupted_rest": effective.interrupted_rest,
            "hooks": effective.hooks,
            "condition_ends": effective.condition_ends,
            "inventory": effective.inventory,
            "item_sizes": effective.item_sizes,
            "magic": effective.magic,
            "marketplace": effective.marketplace,
            "plus": effective.plus,
            "npc_hp": effective.npc_hp,
            "npc_hp_stat": effective.npc_hp_stat,
            "travel_modes": effective.travel,
            "journey": effective.journey,
            "wilderness": effective.wilderness,
            "world_terrain": effective.world_terrain,
            "roads": effective.roads,
            "map_style": effective.map_style,
            "housekeeping": effective.housekeeping,
        }
        # A world that declares its own peoples replaces the rule set's list, so only
        # refresh species when this tool started with the rule set's own list.
        if tuple(self.species) == tuple(self.rule_set.species):
            updates["species"] = effective.species
        for name, value in updates.items():
            object.__setattr__(self, name, value)

    def create_custom_content(self, definition: dict[str, Any]) -> dict[str, Any]:
        """Add a new JSON definition the GM invented for this campaign."""
        from cygnusloom.services import custom_content

        library, rule_set_id = self._custom_content_context()
        with session_scope(self.engine) as db:
            result = custom_content.create_custom_content(
                db,
                self.campaign_id,
                library,
                rule_set_id,
                definition,
                base_rule_set=self.base_rule_set,
            )
        self._refresh_content()
        return result

    def update_custom_content(self, definition: dict[str, Any]) -> dict[str, Any]:
        """Replace one of the campaign's existing custom definitions."""
        from cygnusloom.services import custom_content

        library, rule_set_id = self._custom_content_context()
        with session_scope(self.engine) as db:
            result = custom_content.update_custom_content(
                db,
                self.campaign_id,
                library,
                rule_set_id,
                definition,
                base_rule_set=self.base_rule_set,
            )
        self._refresh_content()
        return result

    def delete_custom_content(self, content_type: str, content_id: str) -> dict[str, Any]:
        """Remove one of the campaign's custom definitions."""
        from cygnusloom.services import custom_content

        library, rule_set_id = self._custom_content_context()
        with session_scope(self.engine) as db:
            result = custom_content.delete_custom_content(
                db,
                self.campaign_id,
                library,
                rule_set_id,
                content_type,
                content_id,
                base_rule_set=self.base_rule_set,
            )
        self._refresh_content()
        return result

    def list_custom_content(self, kind: str = "") -> dict[str, Any]:
        """List the campaign's custom definitions, optionally only one type."""
        from cygnusloom.services import custom_content

        with session_scope(self.engine) as db:
            return custom_content.list_custom_content(db, self.campaign_id, kind)

    def grant_custom_feature(self, character: str, feature: str) -> dict[str, Any]:
        """Teach a character one of the campaign's custom feature definitions."""
        from cygnusloom.services import custom_content

        with session_scope(self.engine) as db:
            return custom_content.grant_custom_feature(db, self.campaign_id, character, feature)

    def lookup_index(self) -> dict[str, list[dict[str, Any]]]:
        with session_scope(self.engine) as db:
            return lookup_index(load_state(db, self.campaign_id))
