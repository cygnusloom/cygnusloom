"""Places, characters, and notes: the world that a campaign's GM edits.

Writes check the campaign's current state, record events, and commit. Reads work on a state that
is already folded from the log. Problems the model can fix are raised as `InvalidInput`, and their
messages are returned to the model as they are."""

from __future__ import annotations

import math
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from difflib import get_close_matches
from typing import Any, TypeVar

from sqlmodel import Session

from cygnusloom.content.character import (
    CampaignSpec,
    CharacterError,
    CharacterSpec,
    Feature,
    ItemTemplate,
    Sheet,
    TableOption,
    campaign_schema,
    check_choices,
    check_swaps,
    random_character,
    resolve,
)
from cygnusloom.content.definitions import ContentError, range_bands
from cygnusloom.content.icons import icon_ids
from cygnusloom.content.library import (
    MAP_AMBIENTS,
    TERRAIN_PATTERNS,
    WORLD_MAP_CHARTS,
    ClockRules,
    CombatRules,
    EncounterObject,
    Hooks,
    HousekeepingRules,
    InventoryRules,
    LevelUpRules,
    MagicRules,
    MapStyle,
    Marketplace,
    MonsterTemplate,
    RoadKind,
    RuleSet,
    Travel,
    Wilderness,
    WorldTemplate,
    WorldTerrain,
)
from cygnusloom.rules.context import brief
from cygnusloom.rules.dice import is_formula, roll_total
from cygnusloom.services import clock as clock_service
from cygnusloom.services import combat, encounters
from cygnusloom.services import housekeeping as housekeeping_service
from cygnusloom.services import inventory as inventory_service
from cygnusloom.services import market as market_service
from cygnusloom.services import wilderness as wilderness_service
from cygnusloom.services.attacks import ATTACK_FLAGS
from cygnusloom.services.common import (
    InvalidInput,
    bounded_text,
    whole_number,
)
from cygnusloom.services.events import (
    CAMPAIGN_WIDE,
    NPC_KIND,
    PC_KIND,
    ActorMoved,
    ArmorSet,
    CampaignOptionsChosen,
    CampaignState,
    Character,
    CharacterPronounsSet,
    CharacterSummarized,
    CurrencyChanged,
    HirelingAdded,
    HirelingDismissed,
    HirelingPromoted,
    HirelingWageChanged,
    Item,
    JournalAppended,
    JournalReplaced,
    KnownNpc,
    LocationAdded,
    LocationDiscovered,
    LocationLost,
    LocationRemoved,
    LocationSummarized,
    LocationUpdated,
    Note,
    NoteAdded,
    NoteRemoved,
    NoteUpdated,
    NpcAdded,
    NpcArmed,
    NpcHired,
    NpcKnown,
    NpcRemoved,
    NpcStatted,
    NpcTierSet,
    NpcUpdated,
    OpeningStarted,
    PcAdded,
    Place,
    RegionAdded,
    RegionUpdated,
    RoadAdded,
    RoadUpdated,
    SeasonSet,
    SettingRecorded,
    StartingItemsTransferred,
    Storyline,
    StorylineCreated,
    StorylineFocused,
    StorylineResolved,
    StorylineUpdated,
    TravelCharged,
    WorldDescribed,
    WorldMapStyleChanged,
    load_state,
    name_key,
    record,
)
from cygnusloom.services.geometry import clearance, overlaps, polygon_problem, uncovered
from cygnusloom.services.state import WORLD_MAP_PALETTES, normalize_journal
from cygnusloom.services.tools import check_arguments
from cygnusloom.services.views import (
    _character_named,
    _children_of,
    _flag_text,
    _location_entry,
    _npc_summary,
    _npc_words,
    _npcs_at,
    _place_named,
)

T = TypeVar("T")
MAX_NAME = 120
# NPC detail fields are prose, not names; the GM often needs a sentence or two.
MAX_DETAIL = 400
MAX_STAT = 999
MAX_TEXT = 2000
# One setting fact: a short paragraph about a topic, shown to the GM every turn.
MAX_SETTING = 400
# A player-facing summary of a place: a short paragraph, not the place's full description.
MAX_SUMMARY = 600
# The player-facing overview of the world, shown in the compendium: a short paragraph.
MAX_WORLD_DESCRIPTION = 1200
MAX_QUIRKS = 10
QUIRKS_PER_NPC = 2
# The most storylines the GM may keep active at once: one focused and two secondary.
MAX_ACTIVE_STORYLINES = 3
MAX_STORYLINE_RESULTS = 10
MAX_STORYLINE_LINKS = 20
# A region outline may have at most this many corners.
MAX_REGION_CORNERS = 200
# A region label, or a place icon's caption, stays short enough for the map.
MAX_MAP_LABEL = 60
# A place given a map point must lie this far inside a region's edge, so the ground around it shows.
REGION_BUFFER_KM = 0.5
# Two places count as sharing a point when their positions agree to this many kilometers.
SAME_POINT_KM = 0.01


# How a player character moves: overland takes wilderness time, in a settlement takes minutes at a
# speed, and in a dungeon takes no clock time.
OVERLAND = "overland"
IN_SETTLEMENT = "in_settlement"
IN_DUNGEON = "in_dungeon"
MOVE_MODES = (OVERLAND, IN_SETTLEMENT, IN_DUNGEON)


def _made(db: Session, campaign_id: int, table: str, name: str) -> str:
    """The handle the log gave the entity just made under this name.

    A create answers with the handle of the thing it made, so the GM never has to guess one when
    it acts on that thing next. The fold assigns handles, so this reads the log back rather than
    deriving the handle a second time; `record` has already flushed the row, so the state this
    loads includes it even before the caller commits.
    """
    made = getattr(load_state(db, campaign_id), table).get(name)
    return str(getattr(made, "ref", ""))


def seed_campaign(
    db: Session,
    campaign_id: int,
    world: WorldTemplate,
    tables: Mapping[str, Sequence[TableOption]],
    rng: random.Random,
    spec: CharacterSpec,
    *,
    monsters: Mapping[str, MonsterTemplate],
    plus: str,
    npc_hp: Mapping[str, int],
    npc_hp_stat: str | None,
    wilderness: Wilderness | None = None,
    combat_rules: CombatRules | None = None,
    inventory: InventoryRules | None = None,
    item_sizes: Mapping[str, int] | None = None,
    magic: MagicRules | None = None,
    currency: str = "",
) -> None:
    """Record a campaign's places and the world's NPCs as events. The player character is made
    later, by `create_player_character`. An NPC that names a statblock takes its stats, and an
    NPC with an HP tier and no statblock takes that tier's HP. A rule set with a wilderness
    calendar also records the season the campaign starts in."""
    if wilderness is not None:
        requested = world.start.season if world.start is not None else None
        season = wilderness_service.start_season_for(wilderness, requested)
        record(db, campaign_id, SeasonSet(season=season))
    # The handles a seed is given are claimed here rather than derived later, so a campaign
    # that adds a thing of its own with a seeded name cannot take one from it.
    state = load_state(db, campaign_id)
    # A place can be declared before the place it is inside, so every name is known first.
    names = {spot.id: spot.name for spot in world.locations}
    for spot in world.locations:
        record(
            db,
            campaign_id,
            LocationAdded(
                name=spot.name,
                description=spot.description,
                discovered=spot.discovered,
                x=spot.x,
                y=spot.y,
                parent=None if spot.parent is None else names[spot.parent],
                icon=spot.icon,
                summary=spot.summary,
                rules=list(spot.rules),
                routes={key: dict(route) for key, route in spot.routes.items()},
                location_id=spot.id,
                majority_species=spot.majority_species,
                ref=state.refs.claim("place", spot.name),
            ),
        )
    for region in world.regions:
        record(
            db,
            campaign_id,
            RegionAdded(
                name=region.name,
                terrain=region.terrain,
                points=[[x, y] for x, y in region.points],
                color=region.color,
                pattern=region.pattern,
                ink=region.ink,
                label=region.label,
                ref=state.refs.claim("region", region.name),
            ),
        )
    for road in world.roads:
        record(
            db,
            campaign_id,
            RoadAdded(
                name=road.name,
                road_kind=road.kind,
                points=[[x, y] for x, y in road.points],
                discovered=road.discovered,
                ref=state.refs.claim("road", road.name),
            ),
        )
    for npc in world.npcs:
        base = None if npc.monster is None else monsters[npc.monster]
        if base is not None:
            character: dict[str, Any] | None = {"stats": dict(base.stats)}
        elif npc.hp_tier is not None and npc_hp_stat is not None:
            character = {"stats": {npc_hp_stat: npc_hp[npc.hp_tier]}}
        else:
            character = None
        event = _npc_event(
            tables,
            rng,
            spec,
            name=npc.name,
            location=names[npc.location],
            description=npc.description,
            personality=npc.personality,
            accent=npc.accent,
            quirks=npc.quirks,
            character=character,
            plus=plus,
            story_only=npc.story_only,
            rules=npc.rules,
            hp_tier=npc.hp_tier or "",
        )
        if base is not None:
            event = _with_statblock(event, base)
        event = replace(event, ref=state.refs.claim("character", event.name))
        record(db, campaign_id, event)
        if base is None and not event.story_only:
            _initialize_generated_defense(
                db,
                campaign_id,
                event.name,
                spec,
                combat_rules,
                inventory,
                item_sizes,
                magic,
            )
    db.commit()


def set_campaign_options(
    db: Session,
    campaign_id: int,
    campaign: CampaignSpec,
    submitted: Mapping[str, Any],
    *,
    replace: bool = False,
) -> dict[str, Any]:
    """Record the campaign's shared options, such as its omen or experience track. They are
    chosen before the first character and may be changed later from the campaign's settings;
    `replace` allows that later change. The options reach the GM through the world state, so a
    change applies from the next reply. Nothing is recorded when the values are unchanged."""
    if not campaign.fields:
        if submitted:
            raise InvalidInput("this campaign has no options to choose")
        return {"chosen": "campaign"}
    state = load_state(db, campaign_id)
    if state.options and not replace:
        raise InvalidInput("the campaign options are already chosen")
    problem = check_arguments(campaign_schema(campaign), dict(submitted))
    if problem is not None:
        raise InvalidInput(problem)
    if dict(state.options) != dict(submitted):
        record(db, campaign_id, CampaignOptionsChosen(options=dict(submitted)))
    return {"chosen": "campaign"}


def _starting_item(
    feature: Feature, magic: MagicRules | None, item_sizes: Mapping[str, int]
) -> Item:
    """The inventory item a starting spell becomes when the rule set's spells are item magic."""
    if magic is None or magic.item is None:
        raise InvalidInput("this rule set's spells are not item magic")
    return Item(
        feature.name,
        magic.reusable.size,
        item_sizes[magic.reusable.size],
        kind=magic.reusable.kind,
        text=feature.description,
    )


def _take_starting_items(
    spec: CharacterSpec,
    starting_features: dict[str, int],
    starting_items: dict[str, int],
    inventory: InventoryRules | None,
    item_sizes: Mapping[str, int] | None,
    magic: MagicRules | None,
) -> tuple[list[tuple[Feature, int]], list[tuple[ItemTemplate, int]]]:
    """Take the starting spells that become magic items and the starting items that become
    inventory or money. The ids are removed from the maps the character event stores."""
    spells: list[tuple[Feature, int]] = []
    items: list[tuple[ItemTemplate, int]] = []
    if inventory is None or item_sizes is None:
        return spells, items
    if magic is not None and magic.item is not None:
        for feature_id in list(starting_features):
            feature = spec.features[feature_id]
            if feature.feature_type == "spell":
                spells.append((feature, starting_features.pop(feature_id)))
    for item_id in list(starting_items):
        template = spec.items.get(item_id)
        if template is not None:
            items.append((template, starting_items.pop(item_id)))
    return spells, items


def _carry_starting_items(
    db: Session,
    campaign_id: int,
    name: str,
    spells: Sequence[tuple[Feature, int]],
    items: Sequence[tuple[ItemTemplate, int]],
    inventory: InventoryRules | None,
    item_sizes: Mapping[str, int] | None,
    magic: MagicRules | None,
    *,
    defense: bool,
) -> tuple[tuple[str, int], tuple[str, int], int]:
    """Carry the starting spells as magic items and the starting items as inventory or
    money. Returns the best worn armor and shield and, when defense does not use
    equipment, the armor bonus the items add."""
    armor = ("", 0)
    shield = ("", 0)
    armor_bonus = 0
    if not spells and not items:
        return armor, shield, armor_bonus
    starting_inventory = _required(inventory, "inventory")
    starting_sizes = _required(item_sizes, "item sizes")
    for feature, count in spells:
        for _ in range(count):
            inventory_service.carry_item(
                db,
                campaign_id,
                starting_inventory,
                name,
                _starting_item(feature, magic, starting_sizes),
                cause="starting gear",
            )
    for template, count in items:
        if template.currency:
            record(
                db,
                campaign_id,
                CurrencyChanged(
                    name=name,
                    item=template.id,
                    amount=count,
                    cause="starting money",
                ),
            )
            continue
        flags = list(template.flags)
        is_shield = template.armor_category == "shield" or template.armor_mode.startswith("shield")
        if template.armor > 0 and not {"shield", "armor"} & set(flags):
            flags.append("shield" if is_shield else "armor")
        item = Item(
            template.name,
            template.size,
            starting_sizes[template.size],
            text=template.description,
            damage=template.damage,
            rules=list(template.rules),
            flags=tuple(flags),
            uses=template.uses,
            max_uses=template.uses,
            loaded=template.capacity,
            capacity=template.capacity,
            caliber=template.caliber,
            condition=template.condition,
        )
        for _ in range(count):
            inventory_service.carry_item(
                db,
                campaign_id,
                starting_inventory,
                name,
                item,
                cause="starting gear",
            )
        if defense:
            if is_shield and template.armor > shield[1]:
                shield = (template.name, template.armor)
            elif not is_shield and template.armor > armor[1]:
                armor = (template.name, template.armor)
        else:
            armor_bonus += template.armor * count
    return armor, shield, armor_bonus


def _initialize_generated_defense(
    db: Session,
    campaign_id: int,
    name: str,
    spec: CharacterSpec,
    rules: CombatRules | None,
    inventory: InventoryRules | None,
    item_sizes: Mapping[str, int] | None,
    magic: MagicRules | None,
) -> None:
    if rules is None or not rules.defense_base:
        return
    character = _character_named(load_state(db, campaign_id), name)
    if character.story_only or character.defense_tracked:
        return
    starting = dict(character.features)
    starting_items = dict(character.template_items)
    spells, items = _take_starting_items(
        spec, starting, starting_items, inventory, item_sizes, magic
    )
    if spells:
        record(
            db,
            campaign_id,
            StartingItemsTransferred(name=character.name, features=[f.id for f, _ in spells]),
        )
    armor, shield, _ = _carry_starting_items(
        db,
        campaign_id,
        name,
        spells,
        items,
        inventory,
        item_sizes,
        magic,
        defense=True,
    )
    combat.set_defense_equipment(
        db,
        campaign_id,
        character,
        spec,
        rules,
        armor=armor,
        shield=shield,
        adjustment=character.armor,
    )


def _carry_granted_kit(
    db: Session,
    campaign_id: int,
    name: str,
    templates: Mapping[str, str],
    fields: Mapping[str, str],
    spec: CharacterSpec,
    marketplace: Marketplace | None,
    inventory: InventoryRules | None,
    item_sizes: Mapping[str, int] | None,
    rng: random.Random,
) -> tuple[tuple[str, int], tuple[str, int], int, str]:
    """Carry what the chosen templates grant: catalogue items, starting money, and the armor and
    shield already worn. Returns the equipped armor and shield the kit gives, the silver, and
    the shield's armor mode.
    A kind left unchosen may roll starting silver instead, such as 3d6 × 10 for a kit."""
    armor: tuple[str, int] = ("", 0)
    shield: tuple[str, int] = ("", 0)
    shield_mode = "shield"
    silver = 0
    for template_id in templates.values():
        grant = spec.templates[template_id].grant
        chosen_option = fields.get(f"grant:{template_id}")
        if chosen_option:
            match = next((option for option in grant.options if option.id == chosen_option), None)
            if match is None:
                raise InvalidInput(f"unknown starting kit {chosen_option!r}")
            grant = grant.__class__(
                items=match.items, silver=match.silver, equip=match.equip, options=grant.options
            )
        if not (grant.items or grant.equip or grant.silver):
            continue
        if marketplace is None:
            raise InvalidInput("this rule set has no marketplace to grant starting items from")
        rules = _required(inventory, "inventory")
        carried: list[ItemTemplate] = []
        for item_name in grant.items:
            listed = market_service.listed_item(marketplace, item_name)
            if listed is None:
                raise InvalidInput(f"there is no catalogue item named {item_name!r}")
            carried.append(listed)
        # Weapons go into the pack first, so a character with few Readied slots still has one at
        # the ready. Worn armor and a wielded shield protect whether or not there was room to
        # ready them.
        for listed in sorted(carried, key=lambda item: 0 if item.damage else 1):
            inventory_service.carry_listed(
                db,
                campaign_id,
                rules,
                _required(item_sizes, "item sizes"),
                name,
                listed,
                cause="starting gear",
                overflow=True,
            )
        for item_name in grant.equip:
            listed = market_service.listed_item(marketplace, item_name)
            if listed is None:
                raise InvalidInput(f"there is no catalogue item named {item_name!r}")
            if listed.armor_mode in {"shield", "shield_flat"}:
                shield = (listed.name, listed.armor)
                shield_mode = listed.armor_mode
            else:
                armor = (listed.name, listed.armor)
        if grant.silver:
            market_service.change_currency(
                db, campaign_id, marketplace, name, grant.silver, "starting silver"
            )
            silver += grant.silver
    chosen_kinds = {
        spec.templates[template_id].kind
        for template_id in templates.values()
        if template_id in spec.templates
    }
    if spec.starting_silver is not None and spec.starting_silver.kind not in chosen_kinds:
        if marketplace is None:
            raise InvalidInput("this rule set has no marketplace to grant starting silver")
        amount = roll_total(spec.starting_silver.dice, rng) * spec.starting_silver.multiplier
        market_service.change_currency(
            db, campaign_id, marketplace, name, amount, "starting silver"
        )
        silver += amount
    return armor, shield, silver, shield_mode


def create_player_character(
    db: Session,
    campaign_id: int,
    campaign: CampaignSpec,
    spec: CharacterSpec,
    name: str,
    rolled: Mapping[str, int],
    submitted: Mapping[str, Any],
    rng: random.Random,
    inventory: InventoryRules | None = None,
    item_sizes: Mapping[str, int] | None = None,
    magic: MagicRules | None = None,
    currency: str = "",
    armor_max: int = 0,
    defense_base: int = 0,
    defense_modifier: str = "",
    marketplace: Marketplace | None = None,
    *,
    pronouns: str,
    plus: str,
    combat_rules: CombatRules | None = None,
    player_id: int | None = None,
    opening: bool = True,
) -> dict[str, Any]:
    """Make the player character from the player's choices. `rolled` are the stats rolled for
    this character; the player may only keep them or swap within a swap group. Starting item
    item grants are carried as inventory items, spell features as the rule set's magic
    items, and the armor they give is worn. A template that grants a starting kit hands over its items, money, and equipment
    the same way. The currency stays a count. The pronouns are how the GM refers to the character.
    `player_id` is the account that plays it. `opening` starts the GM's opening turn for a new
    campaign or a replacement character; a player joining a running campaign does not need one."""
    state = load_state(db, campaign_id)
    current = state.player_character(player_id) if player_id is not None else state.pc()
    if current is not None and not current.out_of_play:
        raise InvalidInput("your player character already exists")
    if campaign.fields and not state.options:
        raise InvalidInput("the campaign options must be chosen before the player character")
    name = bounded_text(name, "name", MAX_NAME)
    pronouns = bounded_text(pronouns, "pronouns", MAX_NAME)
    _ensure_free_name(state, name)
    chosen = submitted.get("stats", {})
    rolled_stats = {s.id for s in spec.stats.values() if s.derived is None and not s.hidden}
    if set(chosen) != rolled_stats:
        raise InvalidInput("every stat needs a value")
    try:
        check_swaps(spec, rolled, chosen)
        check_choices(spec, submitted)
        sheet = resolve(spec, submitted, rng, plus=plus)
    except CharacterError as error:
        raise InvalidInput(str(error)) from error
    _check_sheet_text(sheet)
    fields = _sheet_fields(sheet)
    starting = fields["features"]
    starting_items = fields["items"]
    carried_spells, carried_items = _take_starting_items(
        spec, starting, starting_items, inventory, item_sizes, magic
    )
    record(
        db,
        campaign_id,
        PcAdded(
            name=name,
            pronouns=pronouns,
            player_id=player_id,
            ref=load_state(db, campaign_id).refs.claim("character", name),
            **fields,
        ),
    )
    # A rule set whose armor is its defense gives an unarmored character a base AC, such as
    # 10 + Dexterity. Focus and other feature effects add to the armor the carried features give.
    armor = defense_base
    if defense_modifier:
        armor += spec.modifier(sheet.stats, defense_modifier) + sheet.stat_modifiers.get(
            defense_modifier, 0
        )
    armor += sheet.armor
    equipped_armor, equipped_shield, item_armor = _carry_starting_items(
        db,
        campaign_id,
        name,
        carried_spells,
        carried_items,
        inventory,
        item_sizes,
        magic,
        defense=bool(combat_rules is not None and combat_rules.defense_base),
    )
    granted_armor, granted_shield, _, granted_shield_mode = _carry_granted_kit(
        db,
        campaign_id,
        name,
        sheet.templates,
        sheet.fields,
        spec,
        marketplace,
        inventory,
        item_sizes,
        rng,
    )
    if granted_armor[0]:
        equipped_armor = granted_armor
    if granted_shield[0]:
        equipped_shield = granted_shield
    armor += item_armor
    if combat_rules is not None and combat_rules.defense_base:
        created = _character_named(load_state(db, campaign_id), name)
        combat.set_defense_equipment(
            db,
            campaign_id,
            created,
            spec,
            combat_rules,
            armor=equipped_armor,
            shield=equipped_shield,
            adjustment=sheet.armor,
            shield_mode=granted_shield_mode,
        )
    elif armor:
        cap = armor_max or combat.UNCAPPED_ARMOR
        record(db, campaign_id, ArmorSet(name=name, armor=min(armor, cap)))
    if opening:
        record(
            db,
            campaign_id,
            OpeningStarted(player_id=player_id),
        )
    return {
        "created": "pc",
        "ref": _made(db, campaign_id, "characters", name),
        "name": name,
        "location": None,
    }


def create_party_hireling(
    db: Session,
    campaign_id: int,
    tables: Mapping[str, Sequence[TableOption]],
    rng: random.Random,
    spec: CharacterSpec,
    name: str,
    employer: str,
    rolled: Mapping[str, int],
    submitted: Mapping[str, Any],
    *,
    pronouns: str,
    plus: str,
    level_ups: Mapping[str, LevelUpRules],
    inventory: InventoryRules | None = None,
    item_sizes: Mapping[str, int] | None = None,
    magic: MagicRules | None = None,
    currency: str = "",
    armor_max: int = 0,
    marketplace: Marketplace | None = None,
    combat_rules: CombatRules | None = None,
    defense_base: int = 0,
    defense_modifier: str = "",
    wage: int = 0,
) -> dict[str, Any]:
    """Make a hireling from the player's own creation choices while a campaign is still being
    set up. Unlike a hireling the GM hires during play, this one is built exactly like a player
    character: the player's rolled stats and swaps are honored, and the chosen templates hand
    over their starting kit, money, and worn gear, so the party begins equipped. The hireling
    has no location yet; the opening moves the party together."""
    state = load_state(db, campaign_id)
    boss = state.characters.get(name_key(employer))
    if boss is None or boss.kind != PC_KIND or boss.hireling:
        raise InvalidInput(f"{employer} is not a player character who can hire")
    if boss.out_of_play:
        raise InvalidInput(f"{boss.name} is not in play, so cannot lead a party")
    if not isinstance(wage, int) or isinstance(wage, bool) or wage < 0:
        raise InvalidInput("the wage must be a whole number of currency, zero or more")
    name = bounded_text(name, "name", MAX_NAME)
    pronouns = bounded_text(pronouns, "pronouns", MAX_NAME)
    _ensure_free_name(state, name)
    chosen = submitted.get("stats", {})
    rolled_stats = {
        stat.id for stat in spec.stats.values() if stat.derived is None and not stat.hidden
    }
    if set(chosen) != rolled_stats:
        raise InvalidInput("every stat needs a value")
    try:
        check_swaps(spec, rolled, chosen)
        check_choices(spec, submitted)
    except CharacterError as error:
        raise InvalidInput(str(error)) from error
    _require_leveling_template(spec, submitted, name, level_ups)
    event = _npc_event(
        tables,
        rng,
        spec,
        name=name,
        location=boss.location,
        description=_party_hireling_description(spec, submitted, boss.name),
        personality=None,
        accent=None,
        quirks=None,
        character=submitted,
        plus=plus,
        pronouns=pronouns,
    )
    # Starting items become inventory or money, exactly as they do for a player character, so
    # they are taken out of the sheet before the hireling is recorded.
    features = dict(event.features)
    items = dict(event.items)
    carried_spells, carried_items = _take_starting_items(
        spec, features, items, inventory, item_sizes, magic
    )
    record(
        db,
        campaign_id,
        HirelingAdded(
            name=event.name,
            employer=boss.name,
            wage=wage,
            ref=state.refs.claim("character", event.name),
            location=event.location,
            description=event.description,
            personality=event.personality,
            accent=event.accent,
            quirks=list(event.quirks),
            pronouns=event.pronouns,
            stats=dict(event.stats),
            templates=dict(event.templates),
            features=features,
            items=items,
            fields=dict(event.fields),
            counters=dict(event.counters),
            armor=event.armor,
            skills=dict(event.skills),
            feature_choices={key: list(values) for key, values in event.feature_choices.items()},
            stat_modifiers=dict(event.stat_modifiers),
        ),
    )
    armor = defense_base
    if defense_modifier:
        armor += spec.modifier(event.stats, defense_modifier) + event.stat_modifiers.get(
            defense_modifier, 0
        )
    armor += event.armor
    equipped_armor, equipped_shield, item_armor = _carry_starting_items(
        db,
        campaign_id,
        name,
        carried_spells,
        carried_items,
        inventory,
        item_sizes,
        magic,
        defense=bool(combat_rules is not None and combat_rules.defense_base),
    )
    granted_armor, granted_shield, _, granted_shield_mode = _carry_granted_kit(
        db,
        campaign_id,
        name,
        event.templates,
        event.fields,
        spec,
        marketplace,
        inventory,
        item_sizes,
        rng,
    )
    if granted_armor[0]:
        equipped_armor = granted_armor
    if granted_shield[0]:
        equipped_shield = granted_shield
    armor += item_armor
    if combat_rules is not None and combat_rules.defense_base:
        created = _character_named(load_state(db, campaign_id), name)
        combat.set_defense_equipment(
            db,
            campaign_id,
            created,
            spec,
            combat_rules,
            armor=equipped_armor,
            shield=equipped_shield,
            adjustment=event.armor,
            shield_mode=granted_shield_mode,
        )
    elif armor:
        cap = armor_max or combat.UNCAPPED_ARMOR
        record(db, campaign_id, ArmorSet(name=name, armor=min(armor, cap)))
    return {
        "created": "hireling",
        "ref": _made(db, campaign_id, "characters", event.name),
        "name": event.name,
        "employer": boss.name,
        "wage": wage,
        "location": event.location,
    }


def _party_hireling_description(
    spec: CharacterSpec, submitted: Mapping[str, Any], employer: str
) -> str:
    """A description for a starting hireling, taken from the player's own flavor words when
    the rule set has any, so the GM meets the character the player pictured."""
    fields = submitted.get("fields")
    if isinstance(fields, Mapping):
        ordered = [field for field in spec.fields.values() if field.table is None]
        ordered += [field for field in spec.fields.values() if field.table is not None]
        for field in ordered:
            value = fields.get(field.id)
            if isinstance(value, str) and value.strip():
                return bounded_text(value, "description", MAX_TEXT)
    return f"A companion of {employer}."


def create_location(
    db: Session,
    campaign_id: int,
    name: str,
    description: str,
    discovered: bool = False,
    x: float | None = None,
    y: float | None = None,
    force: bool = False,
    parent: str | None = None,
    icon: str | None = None,
    summary: str | None = None,
    majority_species: str | None = None,
    site_type: str | None = None,
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    name = bounded_text(name, "name", MAX_NAME)
    _ensure_free_name(state, name)
    _ensure_no_same_place(state, name)
    text = bounded_text(description, "description", MAX_TEXT)
    if not isinstance(discovered, bool):
        raise InvalidInput("discovered must be true or false")
    icon_id = _place_icon(icon)
    summary_text = _optional_text(summary, "summary", MAX_SUMMARY)
    px, py = _coordinates(x, y)
    inside = None
    if parent is not None:
        inside = _parent_for_new_place(state, parent, px, py)
        px, py = None, None
    else:
        _ensure_on_terrain(state, name, px, py)
        _ensure_open_point(state, name, px, py, force)
    record(
        db,
        campaign_id,
        LocationAdded(
            name=name,
            description=text,
            discovered=discovered,
            x=px,
            y=py,
            parent=inside,
            icon=icon_id,
            summary=summary_text,
            majority_species=majority_species,
            site_type=site_type or None,
            ref=state.refs.claim("place", name),
        ),
    )
    db.commit()
    result: dict[str, Any] = {
        "created": "location",
        "ref": _made(db, campaign_id, "places", name),
        "name": name,
        "discovered": discovered,
    }
    if majority_species is not None:
        result["majority_species"] = majority_species
    if site_type is not None:
        result["site_type"] = site_type
    return result


def _ensure_on_terrain(state: CampaignState, name: str, x: float | None, y: float | None) -> None:
    """A place with a map point must sit inside a region with ground around it, so the map shows
    the terrain under the place rather than blank space."""
    if x is None or y is None:
        return
    ground = [region.points for region in state.regions.values()]
    if clearance((x, y), ground) < REGION_BUFFER_KM:
        raise InvalidInput(
            f"{name!r} is not on the map's terrain. Create a region that covers the place and "
            f"extends at least {REGION_BUFFER_KM} km beyond it, using create_region, then add "
            "the location."
        )


def create_region(
    db: Session,
    campaign_id: int,
    kinds: Mapping[str, WorldTerrain],
    name: str,
    terrain: str,
    points: Sequence[Sequence[float]],
    force: bool = False,
    discovered: bool = False,
    color: str | None = None,
    pattern: str | None = None,
    ink: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    name = bounded_text(name, "name", MAX_NAME)
    existing = state.regions.get(name_key(name))
    if existing is not None:
        raise InvalidInput(
            f"there is already a region named {name!r}; it is {existing.terrain} ground. "
            "Use update_region to change it, or choose another name"
        )
    if terrain not in kinds:
        choices = ", ".join(sorted(kinds)) or "none"
        raise InvalidInput(f"{terrain!r} is not a terrain kind. The terrain kinds are: {choices}.")
    corners = _region_corners(points)
    problem = polygon_problem(corners)
    if problem is not None:
        raise InvalidInput(
            f"the region {problem}. Give its corners in order around the edge, in kilometers "
            "from the map's center."
        )
    if not isinstance(force, bool):
        raise InvalidInput("force must be true or false")
    if not isinstance(discovered, bool):
        raise InvalidInput("discovered must be true or false")
    chosen_color = _chosen_color(color, "color")
    chosen_pattern = _chosen_pattern(pattern)
    chosen_ink = _chosen_color(ink, "ink")
    chosen_label = _optional_text(label, "label", MAX_MAP_LABEL)
    result: dict[str, Any] = {
        "created": "region",
        "name": name,
        "terrain": terrain,
        "discovered": discovered,
    }
    if not force:
        covering = [region for region in state.regions.values() if overlaps(corners, region.points)]
        if covering:
            # Ground already there is taken away, so the new region covers only open ground.
            cut = uncovered(corners, [region.points for region in state.regions.values()])
            if not cut.parts:
                names = ", ".join(repr(region.name) for region in covering)
                if cut.holed:
                    raise InvalidInput(
                        f"cutting {name!r} to fit the ground already there would leave a hole in "
                        f"it, because {names} lies wholly inside the outline. Draw around that "
                        "ground, or pass force=true to overlap it."
                    )
                raise InvalidInput(
                    f"{name!r} lies entirely on ground that is already covered, by {names}. Give "
                    "an outline that reaches open ground, or pass force=true to overlap it."
                )
            corners = cut.parts[0]
            result["points"] = [[x, y] for x, y in corners]
            left_out = len(cut.parts) - 1 + cut.holed
            if left_out:
                result["left_out"] = left_out
    record(
        db,
        campaign_id,
        RegionAdded(
            name=name,
            terrain=terrain,
            points=[[x, y] for x, y in corners],
            discovered=discovered,
            color=chosen_color,
            pattern=chosen_pattern,
            ink=chosen_ink,
            label=chosen_label,
            ref=state.refs.claim("region", name),
        ),
    )
    db.commit()
    result["ref"] = _made(db, campaign_id, "regions", name)
    return result


def update_region(
    db: Session,
    campaign_id: int,
    kinds: Mapping[str, WorldTerrain],
    name: str,
    terrain: str | None = None,
    points: Sequence[Sequence[float]] | None = None,
    discovered: bool | None = None,
    color: str | None = None,
    pattern: str | None = None,
    ink: str | None = None,
    label: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Change an area of the world map. Left out, the terrain, outline, discovery, colour,
    pattern, ink, and label stay as they are; an empty colour or pattern goes back to the
    terrain kind's own look, and an empty label goes back to the region's name."""
    state = load_state(db, campaign_id)
    key = name_key(name)
    where = state.regions.get(key)
    if where is None:
        raise InvalidInput(f"there is no region named {name!r}")
    chosen_terrain = where.terrain if terrain is None else terrain
    if chosen_terrain not in kinds:
        choices = ", ".join(sorted(kinds)) or "none"
        raise InvalidInput(
            f"{chosen_terrain!r} is not a terrain kind. The terrain kinds are: {choices}."
        )
    corners = (
        [tuple(point) for point in where.points] if points is None else _region_corners(points)
    )
    problem = polygon_problem(corners)
    if problem is not None:
        raise InvalidInput(
            f"the region {problem}. Give its corners in order around the edge, in kilometers "
            "from the map's center."
        )
    if not isinstance(force, bool):
        raise InvalidInput("force must be true or false")
    if discovered is not None and not isinstance(discovered, bool):
        raise InvalidInput("discovered must be true or false")
    if points is not None and not force:
        for other in state.regions.values():
            if name_key(other.name) != key and overlaps(corners, other.points):
                raise InvalidInput(
                    f"the new outline overlaps the region {other.name!r}. Leave room for it, "
                    "or pass force=true to overlap it."
                )
    chosen_discovered = where.discovered if discovered is None else discovered
    chosen_color = where.color if color is None else _chosen_color(color, "color")
    chosen_pattern = where.pattern if pattern is None else _chosen_pattern(pattern)
    chosen_ink = where.ink if ink is None else _chosen_color(ink, "ink")
    chosen_label = where.label if label is None else _optional_text(label, "label", MAX_MAP_LABEL)
    record(
        db,
        campaign_id,
        RegionUpdated(
            name=where.name,
            terrain=chosen_terrain,
            points=[[x, y] for x, y in corners],
            discovered=chosen_discovered,
            color=chosen_color,
            pattern=chosen_pattern,
            ink=chosen_ink,
            label=chosen_label,
        ),
    )
    db.commit()
    return {"updated": "region", "name": where.name}


def update_world_map(
    db: Session,
    campaign_id: int,
    palette: str | None = None,
    ambient: str | None = None,
    background_color: str | None = None,
    line_color: str | None = None,
    show_clouds: bool | None = None,
    show_contours: bool | None = None,
    chart: str | None = None,
) -> dict[str, Any]:
    """Change the player's world map look. Left out, each field stays as it is; an empty colour
    goes back to the palette's own colour."""
    state = load_state(db, campaign_id)
    current = state.world_map_style
    chosen_chart = current.chart if chart is None else _choice(chart, WORLD_MAP_CHARTS, "chart")
    chosen_palette = (
        current.palette if palette is None else _choice(palette, WORLD_MAP_PALETTES, "palette")
    )
    chosen_ambient = (
        current.ambient if ambient is None else _choice(ambient, MAP_AMBIENTS, "ambient")
    )
    chosen_background = (
        current.background_color
        if background_color is None
        else _chosen_color(background_color, "background_color")
    )
    chosen_line = (
        current.line_color if line_color is None else _chosen_color(line_color, "line_color")
    )
    chosen_clouds = current.show_clouds if show_clouds is None else show_clouds
    chosen_contours = current.show_contours if show_contours is None else show_contours
    if not isinstance(chosen_clouds, bool):
        raise InvalidInput("show_clouds must be true or false")
    if not isinstance(chosen_contours, bool):
        raise InvalidInput("show_contours must be true or false")
    record(
        db,
        campaign_id,
        WorldMapStyleChanged(
            chart=chosen_chart,
            palette=chosen_palette,
            ambient=chosen_ambient,
            background_color=chosen_background,
            line_color=chosen_line,
            show_clouds=chosen_clouds,
            show_contours=chosen_contours,
        ),
    )
    db.commit()
    return {
        "updated": "world map",
        "chart": chosen_chart,
        "palette": chosen_palette,
        "ambient": chosen_ambient,
        "background_color": chosen_background,
        "line_color": chosen_line,
        "show_clouds": chosen_clouds,
        "show_contours": chosen_contours,
    }


def set_world_map_style(
    db: Session,
    campaign_id: int,
    style: MapStyle,
) -> None:
    """Record the look a rule set gives the campaign's maps, so a new campaign opens on the world
    chart its setting calls for. Nothing is recorded when the style is the core one."""
    if style == MapStyle():
        return
    record(
        db,
        campaign_id,
        WorldMapStyleChanged(
            chart=style.chart,
            palette=style.palette,
            ambient=style.ambient,
            show_clouds=style.clouds,
            show_contours=style.contours,
        ),
    )


def create_road(
    db: Session,
    campaign_id: int,
    kinds: Mapping[str, RoadKind],
    name: str,
    road_kind: str,
    points: Sequence[Sequence[float]],
    discovered: bool = False,
) -> dict[str, Any]:
    """Lay a road on the world map. Its points are kilometers from the map's center, in order
    along the road, and its kind comes from the rule set's roads."""
    state = load_state(db, campaign_id)
    name = bounded_text(name, "name", MAX_NAME)
    existing = state.roads.get(name_key(name))
    if existing is not None:
        raise InvalidInput(
            f"there is already a road named {name!r}. Use update_road to change it, or choose "
            "another name"
        )
    if road_kind not in kinds:
        raise InvalidInput(_no_such_road_kind(road_kind, kinds))
    if not isinstance(discovered, bool):
        raise InvalidInput("discovered must be true or false")
    corners = _road_points(points)
    record(
        db,
        campaign_id,
        RoadAdded(
            name=name,
            road_kind=road_kind,
            points=[[x, y] for x, y in corners],
            discovered=discovered,
            ref=state.refs.claim("road", name),
        ),
    )
    db.commit()
    return {
        "created": "road",
        "ref": _made(db, campaign_id, "roads", name),
        "name": name,
        "kind": road_kind,
        "discovered": discovered,
    }


def update_road(
    db: Session,
    campaign_id: int,
    kinds: Mapping[str, RoadKind],
    name: str,
    road_kind: str | None = None,
    points: Sequence[Sequence[float]] | None = None,
    discovered: bool | None = None,
) -> dict[str, Any]:
    """Change a road on the world map. Left out, its kind, path, and discovery stay as they are."""
    state = load_state(db, campaign_id)
    where = state.roads.get(name_key(name))
    if where is None:
        raise InvalidInput(f"there is no road named {name!r}")
    chosen_kind = where.kind if road_kind is None else road_kind
    if chosen_kind not in kinds:
        raise InvalidInput(_no_such_road_kind(chosen_kind, kinds))
    corners = [tuple(point) for point in where.points] if points is None else _road_points(points)
    if discovered is not None and not isinstance(discovered, bool):
        raise InvalidInput("discovered must be true or false")
    chosen_discovered = where.discovered if discovered is None else discovered
    record(
        db,
        campaign_id,
        RoadUpdated(
            name=where.name,
            road_kind=chosen_kind,
            points=[[x, y] for x, y in corners],
            discovered=chosen_discovered,
        ),
    )
    db.commit()
    return {"updated": "road", "name": where.name}


def _no_such_road_kind(road_kind: str, kinds: Mapping[str, RoadKind]) -> str:
    """Why a road cannot be laid with this kind.

    A world whose rule set defines no roads draws none, and saying only that the kinds are "none"
    leaves the GM guessing at another word: live sessions spent a call on each of "trail", "road",
    and "path" before giving up. Such a road is the narration's, so say that.
    """
    if not kinds:
        return (
            "this world draws no roads, so there are no road kinds to choose: describe the road "
            "in the narration and skip create_road"
        )
    choices = ", ".join(sorted(kinds))
    return f"{road_kind!r} is not a road kind. The road kinds are: {choices}."


def _road_points(points: Sequence[Sequence[float]]) -> list[tuple[float, float]]:
    """A road's points: at least two [x, y] pairs of numbers, in order along the road."""
    try:
        corners = [(float(point[0]), float(point[1])) for point in points]
    except (TypeError, ValueError, IndexError):
        raise InvalidInput(
            "points must be at least two [x, y] pairs of numbers, in kilometers from the map's "
            "center"
        ) from None
    if len(corners) < 2:
        raise InvalidInput(
            "a road needs at least two points, in order along it, in kilometers from the map's "
            "center"
        )
    for index, corner in enumerate(corners[1:], start=1):
        if corner == corners[index - 1]:
            raise InvalidInput("a road must not repeat the same point twice in a row")
    return corners


_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def _chosen_color(value: object, label: str) -> str | None:
    """A custom colour, or None to follow the terrain kind; an empty string resets it."""
    if value is None:
        return None
    if value == "":
        return ""
    if not isinstance(value, str) or not _HEX_COLOR.fullmatch(value):
        raise InvalidInput(f"{label} must be a hex colour like #3a3f47, not {value!r}")
    return value


def _chosen_pattern(value: object) -> str | None:
    """A custom texture, or None to follow the terrain kind; an empty string hides it."""
    if value is None or value == "":
        return value if value is None else ""
    if not isinstance(value, str) or value not in TERRAIN_PATTERNS:
        allowed = ", ".join(TERRAIN_PATTERNS)
        raise InvalidInput(f"pattern must be one of {allowed}, not {value!r}")
    return value


def _choice(value: object, allowed: Sequence[str], label: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise InvalidInput(f"{label} must be one of {', '.join(allowed)}, not {value!r}")
    return value


def _place_icon(value: object) -> str | None:
    """An icon id from the registry, or None when the place uses the default marker."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value not in icon_ids():
        raise InvalidInput(f"there is no icon {value!r}. Use map_options to list the place icons.")
    return value


def _region_corners(points: Sequence[Sequence[float]]) -> list[tuple[float, float]]:
    if not isinstance(points, list | tuple) or len(points) > MAX_REGION_CORNERS:
        raise InvalidInput(f"points must be a list of at most {MAX_REGION_CORNERS} [x, y] corners")
    corners: list[tuple[float, float]] = []
    for point in points:
        if (
            not isinstance(point, list | tuple)
            or len(point) != 2
            or any(isinstance(value, bool) or not isinstance(value, int | float) for value in point)
        ):
            raise InvalidInput(
                "each point must be an [x, y] pair of numbers, in kilometers from the map's center"
            )
        corners.append((float(point[0]), float(point[1])))
    return corners


def create_npc(
    db: Session,
    campaign_id: int,
    tables: Mapping[str, Sequence[TableOption]],
    rng: random.Random,
    spec: CharacterSpec,
    name: str,
    location: str,
    description: str,
    personality: str | None = None,
    accent: str | None = None,
    quirks: Sequence[str] | None = None,
    character: Mapping[str, Any] | None = None,
    *,
    monsters: Mapping[str, MonsterTemplate],
    force: bool = False,
    plus: str,
    npc_hp: Mapping[str, int],
    npc_hp_stat: str | None,
    hp_tier: str | None = None,
    pronouns: str | None = None,
    important: bool = False,
    species: str = "",
    template: str | None = None,
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    name = bounded_text(name, "name", MAX_NAME)
    _ensure_free_name(state, name)
    where = _place_named(state, location)
    try:
        check_choices(spec, character or {})
    except CharacterError as error:
        raise InvalidInput(str(error)) from error
    # An explicit template lets a named monster use a published statblock. A name that matches
    # one still works, so `Goblin` needs no template; `Grub` does.
    base: MonsterTemplate | None = None
    wanted = (template or "").strip()
    if wanted:
        base = monsters.get(wanted) or _statblock_named(monsters, wanted)
        if base is None:
            raise InvalidInput(
                f"there is no bestiary statblock {template!r}; search_monster lists them"
            )
        if (character or {}).get("stats"):
            raise InvalidInput(_statblock_conflict(base, spec))
        character = {**(character or {}), "stats": dict(base.stats)}
    elif not force:
        base = _statblock_named(monsters, name)
        if base is not None:
            if (character or {}).get("stats"):
                raise InvalidInput(_statblock_conflict(base, spec))
            character = {**(character or {}), "stats": dict(base.stats)}
    if hp_tier is not None:
        character = _with_hp_tier(
            character, hp_tier, npc_hp, npc_hp_stat, statblock=base is not None
        )
    event = _npc_event(
        tables,
        rng,
        spec,
        name=name,
        location=where.name,
        description=bounded_text(description, "description", MAX_TEXT),
        personality=_optional_text(personality, "personality", MAX_DETAIL),
        accent=_optional_text(accent, "accent", MAX_DETAIL),
        quirks=_quirks(quirks),
        character=character,
        plus=plus,
        pronouns=_optional_text(pronouns, "pronouns"),
        important=important,
        species=species,
        hp_tier=hp_tier or "",
    )
    if base is not None:
        event = _with_statblock(event, base)
    event = replace(event, ref=state.refs.claim("character", event.name))
    record(db, campaign_id, event)
    result = {
        "created": "npc",
        "ref": _made(db, campaign_id, "characters", event.name),
        "name": event.name,
        "location": event.location,
        "personality": event.personality,
        "accent": event.accent,
        "quirks": list(event.quirks),
        "pronouns": event.pronouns,
        "statblock": base.id if base else None,
    }
    if event.species:
        result["species"] = event.species
    hp_stat = npc_hp_stat or "hp"
    hp = int(event.stats.get(hp_stat, 0))
    if hp:
        result["hp"] = hp
    if base is None and not hp_tier and hp_stat in event.stats and hp <= 1:
        choices = ", ".join(sorted(npc_hp)) or "none"
        tier_path = f"an hp_tier ({choices}) with update_npc, or " if npc_hp else ""
        result["notice"] = (
            f"{event.name} has no statblock and no HP tier, so they have {hp} hit point"
            f"{'s' if hp != 1 else ''}. Give them {tier_path}a bestiary statblock before "
            "they join a fight."
        )
    return result


def _party_templates(state: CampaignState) -> dict[str, set[str]]:
    """The templates the party already has, by kind, so a rolled hireling does not repeat one."""
    avoid: dict[str, set[str]] = {}
    for member in state.characters.values():
        if member.kind == PC_KIND or member.hireling:
            for kind, template_id in member.templates.items():
                avoid.setdefault(kind, set()).add(template_id)
    return avoid


def _named_templates(spec: CharacterSpec, description: str) -> dict[str, str]:
    """The template each kind should use when the hireling's description names one, such as a
    mechanic or a medic, so the rolled sheet matches the role the GM wrote down."""
    text = description.casefold()
    preferred: dict[str, str] = {}
    for kind in spec.kinds():
        named = [
            template
            for template in spec.templates.values()
            if template.kind == kind
            and re.search(rf"(?<!\w){re.escape(template.name.casefold())}(?!\w)", text)
        ]
        if named:
            preferred[kind] = max(named, key=lambda template: len(template.name)).id
    return preferred


def _rolled_role(
    spec: CharacterSpec, templates: Mapping[str, str], skills: Mapping[str, int]
) -> str:
    """What a rolled sheet is, in words the GM can describe: its template names and training."""
    roles = [
        spec.templates[template_id].name
        for template_id in templates.values()
        if template_id in spec.templates
    ]
    training = [
        spec.skills[skill_id].name
        for skill_id, level in skills.items()
        if level and skill_id in spec.skills
    ]
    text = " / ".join(roles)
    if training:
        text = (
            f"{text}, trained in {', '.join(training)}"
            if text
            else "trained in " + ", ".join(training)
        )
    return text


def hire_hireling(
    db: Session,
    campaign_id: int,
    tables: Mapping[str, Sequence[TableOption]],
    rng: random.Random,
    spec: CharacterSpec,
    name: str,
    employer: str,
    wage: int,
    description: str,
    personality: str | None = None,
    accent: str | None = None,
    quirks: Sequence[str] | None = None,
    character: Mapping[str, Any] | None = None,
    pronouns: str | None = None,
    *,
    plus: str,
    level_ups: Mapping[str, LevelUpRules],
    avoid_repeats: bool = False,
) -> dict[str, Any]:
    """Hire a character into the employer's company, at the employer's location. The hireling is
    controlled by the player and its wage is paid each day from the employer's currency. Its sheet is
    rolled the way an NPC's is. During an opening, `avoid_repeats` steers a rolled sheet away from
    the playbooks the starting party already has, so a crew does not double up."""
    state = load_state(db, campaign_id)
    name = bounded_text(name, "name", MAX_NAME)
    _ensure_free_name(state, name)
    boss = state.characters.get(name_key(employer))
    if boss is None or boss.kind != PC_KIND or boss.hireling:
        raise InvalidInput(f"{employer} is not a player character who can hire")
    if boss.location is None:
        raise InvalidInput(f"{boss.name} has no location yet, so cannot hire anyone")
    if not isinstance(wage, int) or isinstance(wage, bool) or wage < 0:
        raise InvalidInput("the wage must be a whole number of currency, zero or more")
    if not character:
        # No character options at all: the engine rolls a whole sheet, playbook and kit
        # included, so a whole party can be hired without the GM choosing who each one is. In
        # an opening, the roll avoids the playbooks the party already has.
        avoid = (
            _party_templates(state)
            if avoid_repeats and state.turn is not None and state.turn.opening
            else None
        )
        character = random_character(
            spec, rng, avoid=avoid, prefer=_named_templates(spec, description)
        )
    try:
        check_choices(spec, character or {})
    except CharacterError as error:
        raise InvalidInput(str(error)) from error
    _require_leveling_template(spec, character, name, level_ups)
    event = _npc_event(
        tables,
        rng,
        spec,
        name=name,
        location=boss.location,
        description=bounded_text(description, "description", MAX_TEXT),
        personality=_optional_text(personality, "personality", MAX_DETAIL),
        accent=_optional_text(accent, "accent", MAX_DETAIL),
        quirks=_quirks(quirks),
        character=character,
        plus=plus,
        pronouns=_optional_text(pronouns, "pronouns"),
    )
    record(
        db,
        campaign_id,
        HirelingAdded(
            name=event.name,
            employer=boss.name,
            wage=wage,
            ref=state.refs.claim("character", event.name),
            location=event.location,
            description=event.description,
            personality=event.personality,
            accent=event.accent,
            quirks=list(event.quirks),
            pronouns=event.pronouns,
            stats=dict(event.stats),
            templates=dict(event.templates),
            features=dict(event.features),
            items=dict(event.items),
            fields=dict(event.fields),
            counters=dict(event.counters),
            armor=event.armor,
            skills=dict(event.skills),
            feature_choices={key: list(values) for key, values in event.feature_choices.items()},
            stat_modifiers=dict(event.stat_modifiers),
        ),
    )
    return {
        "hired": event.name,
        "employer": boss.name,
        "wage": wage,
        "location": event.location,
        "personality": event.personality,
        "accent": event.accent,
        "quirks": list(event.quirks),
        # The rolled sheet, so the GM can describe the hireling by what they can do.
        "templates": dict(event.templates),
        "skills": dict(event.skills),
        "describe_as": _rolled_role(spec, event.templates, event.skills),
    }


def hire_existing_npc(
    db: Session,
    campaign_id: int,
    spec: CharacterSpec,
    rng: random.Random,
    name: str,
    employer: str,
    wage: int,
    character: Mapping[str, Any] | None = None,
    *,
    plus: str,
    level_ups: Mapping[str, LevelUpRules],
) -> dict[str, Any]:
    """Hire an NPC already in the story into the employer's company, at their shared location.
    The NPC keeps their name and manner; their sheet is built from the character options the GM
    gives, so those choices can fit how they have been portrayed."""
    state = load_state(db, campaign_id)
    npc = _npc_named(state, name)
    boss = state.characters.get(name_key(employer))
    if boss is None or boss.kind != PC_KIND or boss.hireling:
        raise InvalidInput(f"{employer} is not a player character who can hire")
    if boss.location is None:
        raise InvalidInput(f"{boss.name} has no location yet, so cannot hire anyone")
    if npc.location != boss.location:
        raise InvalidInput(
            f"{npc.name} is not with {boss.name}; a hireling joins the employer where they are"
        )
    if npc.out_of_play or npc.dying_hours is not None or npc.dying_rounds is not None:
        raise InvalidInput(f"{npc.name} cannot be hired: they are not able to act")
    if state.encounter is not None and npc.name in state.encounter.order:
        raise InvalidInput(f"{npc.name} is in the encounter; finish the encounter first")
    if not isinstance(wage, int) or isinstance(wage, bool) or wage < 0:
        raise InvalidInput("the wage must be a whole number of currency, zero or more")
    try:
        check_choices(spec, character or {})
    except CharacterError as error:
        raise InvalidInput(str(error)) from error
    _require_leveling_template(spec, character, npc.name, level_ups)
    try:
        sheet = resolve(spec, character or {}, rng, plus=plus)
    except CharacterError as error:
        raise InvalidInput(str(error)) from error
    _check_sheet_text(sheet)
    known = state.known.get(name_key(npc.name))
    summary = known.summary if known is not None and known.summary else npc.summary
    record(
        db,
        campaign_id,
        NpcHired(
            name=npc.name,
            employer=boss.name,
            wage=wage,
            location=boss.location,
            summary=summary,
            stats=dict(sheet.stats),
            templates=dict(sheet.templates),
            features=dict(sheet.features),
            fields=dict(sheet.fields),
            counters=dict(sheet.counters),
            skills=dict(sheet.skills),
            feature_choices={key: list(values) for key, values in sheet.feature_choices.items()},
            stat_modifiers=dict(sheet.stat_modifiers),
            armor=sheet.armor,
        ),
    )
    return {
        "hired": npc.name,
        "employer": boss.name,
        "wage": wage,
        "location": boss.location,
    }


def set_hireling_wage(db: Session, campaign_id: int, name: str, wage: int) -> dict[str, Any]:
    """Change a hireling's daily wage. A wage of 0 means the hireling serves without pay."""
    state = load_state(db, campaign_id)
    hireling = state.characters.get(name_key(name))
    if hireling is None or not hireling.hireling:
        raise InvalidInput(f"{name} is not a hireling")
    if not isinstance(wage, int) or isinstance(wage, bool) or wage < 0:
        raise InvalidInput("the wage must be a whole number of currency, zero or more")
    record(db, campaign_id, HirelingWageChanged(name=hireling.name, wage=wage))
    db.commit()
    return {
        "updated": "hireling wage",
        "name": hireling.name,
        "employer": hireling.employer,
        "wage": wage,
    }


def dismiss_hireling(db: Session, campaign_id: int, name: str, cause: str) -> dict[str, Any]:
    """The hireling leaves its employer's company and stays where it is, as an NPC."""
    state = load_state(db, campaign_id)
    hireling = state.characters.get(name_key(name))
    if hireling is None or not hireling.hireling:
        raise InvalidInput(f"{name} is not a hireling")
    cause = bounded_text(cause, "cause", MAX_TEXT)
    employer = hireling.employer
    record(db, campaign_id, HirelingDismissed(name=hireling.name, cause=cause))
    db.commit()
    return {"dismissed": hireling.name, "employer": employer}


def promote_hireling(
    db: Session,
    campaign_id: int,
    name: str,
    player_id: int | None = None,
) -> dict[str, Any]:
    """After the player character died, a living hireling takes over as the player character.
    The account that played the dead character plays the promoted one."""
    state = load_state(db, campaign_id)
    current = state.player_character(player_id) if player_id is not None else state.pc()
    if current is not None and not current.out_of_play:
        raise InvalidInput("the player character is still alive")
    hireling = state.characters.get(name_key(name))
    if hireling is None or not hireling.hireling:
        raise InvalidInput(f"{name} is not a hireling")
    if hireling.dead or hireling.dying_hours is not None or hireling.dying_rounds is not None:
        raise InvalidInput(f"{hireling.name} cannot take up the part: they are not able to act")
    employer = hireling.employer
    record(
        db,
        campaign_id,
        HirelingPromoted(
            name=hireling.name,
            employer=employer,
            player_id=player_id,
        ),
    )
    db.commit()
    return {"promoted": hireling.name, "employer": employer}


def create_monster(
    db: Session,
    campaign_id: int,
    monsters: Mapping[str, MonsterTemplate],
    spec: CharacterSpec,
    name: str,
    location: str,
    description: str | None,
    template: str | None,
    stats: Mapping[str, int | None],
    armor: int | None,
    attacks: Sequence[Mapping[str, Any]] | None,
    armor_max: int = 0,
    force: bool = False,
    detachment: bool | None = None,
    rules: Sequence[str] | None = None,
    attacks_per_action: int | None = None,
) -> dict[str, Any]:
    """An NPC built from a statblock. A template gives the starting values, and any value given
    replaces it. Without a template, a name that matches a statblock uses it and takes no values
    of its own, unless force is set. A detachment flag overrides the statblock's group setting;
    without it, the statblock decides."""
    state = load_state(db, campaign_id)
    name = bounded_text(name, "name", MAX_NAME)
    _ensure_free_name(state, name)
    where = _place_named(state, location)
    base: MonsterTemplate | None = None
    given = {key: value for key, value in stats.items() if value is not None}
    if template is not None:
        base = monsters.get(template.strip())
        if base is None:
            raise InvalidInput(
                f"there is no monster template {template!r}; search_monster lists them"
            )
    elif not force:
        base = _statblock_named(monsters, name)
        if base is not None and (given or armor is not None or attacks is not None):
            raise InvalidInput(_statblock_conflict(base, spec))
    merged = {**(base.stats if base else {}), **given}
    unknown = [key for key in merged if key not in spec.stats]
    if unknown:
        raise InvalidInput("unknown stats: " + ", ".join(unknown))
    missing = [
        f"{spec.stats[key].name} ({key})"
        for key in spec.stats
        if key not in merged and spec.stats[key].derived is None
    ]
    if missing:
        raise InvalidInput("missing stats: " + ", ".join(missing))
    for key, value in merged.items():
        whole_number(value, f"{spec.stats[key].name}", 0, MAX_STAT)
    if description is not None:
        text = description
    elif base is not None:
        text = base.description
    else:
        raise InvalidInput("a description is needed when there is no template")
    armor_value = whole_number(
        armor if armor is not None else (base.armor if base else 0),
        "armor",
        0,
        armor_max or combat.UNCAPPED_ARMOR,
    )
    attack_map, flag_map, shock_map, reach_map, ranges_map = _attack_table(attacks, base)
    action_count = (
        whole_number(attacks_per_action, "attacks per action", 1, 20)
        if attacks_per_action is not None
        else 0
    )
    event = NpcAdded(
        name=name,
        location=where.name,
        description=bounded_text(text, "description", MAX_TEXT),
        personality="",
        accent="",
        quirks=[],
        stats=dict(merged),
        armor=armor_value,
        attacks=attack_map,
        attack_flags=flag_map,
        attack_shock=shock_map,
        attack_reach=reach_map,
        attack_ranges=ranges_map,
        attacks_per_action=action_count,
        creature=base.name if base else "",
        rules=list(rules) if rules is not None else (list(base.rules) if base else []),
        skills=dict(base.skills) if base else {},
        large_group=(detachment if detachment is not None else bool(base and base.large_group)),
        ref=state.refs.claim("character", name),
    )
    record(db, campaign_id, event)
    db.commit()
    return {
        "created": "monster",
        "ref": _made(db, campaign_id, "characters", event.name),
        "name": event.name,
        "location": event.location,
        "template": base.id if base else None,
        "stats": dict(merged),
        "armor": armor_value,
        "attacks": attack_map,
        "attack_flags": flag_map,
        "attack_shock": shock_map,
        "attack_reach": reach_map,
        "attack_ranges": ranges_map,
        "attacks_per_action": action_count or (base.attacks_per_action if base else 1),
        "detachment": event.large_group,
    }


def _attack_table(
    attacks: Sequence[Mapping[str, Any]] | None, base: MonsterTemplate | None
) -> tuple[
    dict[str, str],
    dict[str, list[str]],
    dict[str, list[int]],
    dict[str, int],
    dict[str, dict[str, int | None]],
]:
    """The attacks an NPC gets: the given ones, else the statblock's, else none. Returns the dice by
    attack name, the flags of the attacks that have any, the Shock and the armor it shocks
    through, the reach of the attacks that have one, and the ranged bands of the attacks that have
    any."""
    if attacks is not None:
        return _attacks(attacks)
    if base is None:
        return {}, {}, {}, {}, {}
    return (
        dict(base.attacks),
        {name: list(flags) for name, flags in base.attack_flags.items()},
        {name: list(pair) for name, pair in base.attack_shock.items()},
        dict(base.attack_reach),
        {name: dict(bands) for name, bands in base.attack_ranges.items()},
    )


def _attacks(
    attacks: Sequence[Mapping[str, Any]],
) -> tuple[
    dict[str, str],
    dict[str, list[str]],
    dict[str, list[int]],
    dict[str, int],
    dict[str, dict[str, int | None]],
]:
    """Each attack is {"name", "dice", "flags", "shock", "shock_ac", "reach", "ranges"}. Its dice
    must be a formula such as '1d8' or '1d6+1d6'; flags is an optional list of names from
    ATTACK_FLAGS, each listed once; shock and shock_ac say what it does to a target it misses
    whose armor is low enough; reach is how far it can strike in melee; and ranges gives the
    farthest distance in feet of each ranged band, or 0 for a band that reaches anywhere. A
    Shock value needs a shock_ac. Returns the dice, the flags, the shock, the reach, and the
    ranged bands of the attacks that have any."""
    checked: dict[str, str] = {}
    flags_by_attack: dict[str, list[str]] = {}
    shock_by_attack: dict[str, list[int]] = {}
    reach_by_attack: dict[str, int] = {}
    ranges_by_attack: dict[str, dict[str, int | None]] = {}
    seen: set[str] = set()
    for attack in attacks:
        label = bounded_text(attack.get("name", ""), "attack name", MAX_NAME)
        dice = attack.get("dice", "")
        flags = attack.get("flags", [])
        shock = attack.get("shock", 0)
        shock_ac = attack.get("shock_ac", 0)
        reach = attack.get("reach", 0)
        if label.casefold() in seen:
            raise InvalidInput(f"attack {label!r} is listed twice")
        if not isinstance(dice, str) or not is_formula(dice):
            raise InvalidInput(f"attack {label!r} needs a dice formula such as '1d8' or '1d6+1d6'")
        if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
            raise InvalidInput(f"attack {label!r} flags must be a list of names")
        unknown = [flag for flag in flags if flag not in ATTACK_FLAGS]
        if unknown or len(set(flags)) != len(flags):
            options = ", ".join(ATTACK_FLAGS)
            raise InvalidInput(f"attack {label!r} flags must each be listed once, from: {options}")
        shock_value = whole_number(shock, f"attack {label!r} shock", 0, MAX_STAT)
        shock_ac_value = whole_number(shock_ac, f"attack {label!r} shock_ac", 0, MAX_STAT)
        if shock_value and not shock_ac_value:
            raise InvalidInput(
                f"attack {label!r} gives Shock, so it needs the AC it shocks through"
            )
        reach_value = whole_number(reach, f"attack {label!r} reach", 0, MAX_STAT)
        bands: dict[str, int] = {}
        if "ranges" in attack:
            try:
                bands = range_bands(attack["ranges"], f"attack {label!r} ranges")
            except ContentError as error:
                raise InvalidInput(str(error)) from error
        seen.add(label.casefold())
        checked[label] = dice
        if flags:
            flags_by_attack[label] = list(flags)
        if shock_value:
            shock_by_attack[label] = [shock_value, shock_ac_value]
        if reach_value:
            reach_by_attack[label] = reach_value
        if bands:
            ranges_by_attack[label] = bands
    return checked, flags_by_attack, shock_by_attack, reach_by_attack, ranges_by_attack


def _statblock_conflict(base: MonsterTemplate, spec: CharacterSpec) -> str:
    """The refusal when a named statblock creature is given values of its own."""
    stats = ", ".join(
        f"{spec.stats[key].name} {value}" for key, value in base.stats.items() if key in spec.stats
    )
    attacks = "".join(
        f"; {label} {dice}{_flag_text(base.attack_flags.get(label, ()))}"
        for label, dice in base.attacks.items()
    )
    return (
        f"{base.name} has a published statblock ({stats}{attacks}). "
        "Leave out the values you would give to use it, or set force to create a custom "
        "creature with this name."
    )


def _with_statblock(event: NpcAdded, base: MonsterTemplate) -> NpcAdded:
    """The NPC event with a statblock's armor, attacks, creature, large-group flag, and rules.
    Its stats are set by the caller, before the event is made, so they are not rolled."""
    return replace(
        event,
        armor=base.armor,
        attacks=dict(base.attacks),
        attack_flags={name: list(flags) for name, flags in base.attack_flags.items()},
        attack_shock={name: list(pair) for name, pair in base.attack_shock.items()},
        attack_reach=dict(base.attack_reach),
        attack_ranges={name: dict(bands) for name, bands in base.attack_ranges.items()},
        creature=base.name,
        large_group=base.large_group,
        rules=list(dict.fromkeys([*event.rules, *base.rules])),
    )


def _with_hp_tier(
    character: Mapping[str, Any] | None,
    hp_tier: str,
    npc_hp: Mapping[str, int],
    stat: str | None,
    *,
    statblock: bool,
) -> dict[str, Any]:
    """The character with the HP of a tier. A tier is for an NPC with no statblock, and it sets
    the rule set's HP stat outright, so it cannot be combined with that stat given another way."""
    if stat is None or hp_tier not in npc_hp:
        choices = ", ".join(sorted(npc_hp)) or "none"
        raise InvalidInput(f"Unknown HP tier {hp_tier!r}; choose one of: {choices}")
    if statblock:
        raise InvalidInput(
            "A creature with a statblock takes its HP from the statblock; leave out hp_tier"
        )
    stats = dict((character or {}).get("stats") or {})
    if stat in stats:
        raise InvalidInput(f"Give either hp_tier or {stat}, not both")
    return {**(character or {}), "stats": {**stats, stat: npc_hp[hp_tier]}}


def _statblock_named(monsters: Mapping[str, MonsterTemplate], name: str) -> MonsterTemplate | None:
    """The statblock whose name or id is `name`, ignoring case, so a named module or bestiary
    creature gets its published stats without the caller supplying them."""
    wanted = name.strip().lower()
    slug = wanted.replace(" ", "-")
    for monster in monsters.values():
        if monster.id.lower() in (wanted, slug) or monster.name.lower() == wanted:
            return monster
    return None


def search_monster(
    monsters: Mapping[str, MonsterTemplate], query: str
) -> dict[str, list[dict[str, Any]]]:
    """Statblocks whose id, name, or description contain every word of `query`."""
    words = _words(query)
    matches = [
        {
            "id": monster.id,
            "name": monster.name,
            "description": monster.description,
            "stats": dict(monster.stats),
            "armor": monster.armor,
            "attacks": dict(monster.attacks),
            "attack_flags": {name: list(flags) for name, flags in monster.attack_flags.items()},
            "attack_shock": {name: list(pair) for name, pair in monster.attack_shock.items()},
        }
        for monster in monsters.values()
        if _has_words(words, monster.id, monster.name, monster.description)
    ]
    return {"monsters": matches}


def search_marketplace(marketplace: Marketplace, query: str) -> dict[str, Any]:
    """Catalogue items and services whose id, name, category, or description contain every word
    of `query`. Items come back in full, up to a limit, and `more` counts the rest."""
    words = _words(query)
    items = [
        {
            "item": item.name,
            "category": item.category,
            "price": item.price,
            "size": item.size,
            "description": item.description,
        }
        for item in marketplace.items
        if _has_words(words, item.id, item.name, item.category, item.description)
    ]
    services = [
        {"service": service.id, "name": service.name, "price": service.price}
        for service in marketplace.services
        if _has_words(words, service.id, service.name)
    ]
    return {
        "currency": marketplace.currency,
        "items": items[:MAX_MARKET_RESULTS],
        "more": max(0, len(items) - MAX_MARKET_RESULTS),
        "services": services,
    }


def update_location(
    db: Session,
    campaign_id: int,
    name: str,
    description: str | None = None,
    x: float | None = None,
    y: float | None = None,
    off_map: bool = False,
    force: bool = False,
    icon: str | None = None,
    summary: str | None = None,
    majority_species: str | None = None,
) -> dict[str, Any]:
    """Change a location's description, player-facing summary, and map position. Giving x and
    y moves it. Giving off_map takes it off the map. Without any of these the position stays as
    it is. Giving an icon changes the map marker; an empty icon goes back to the default marker.
    Leaving the description out keeps it. An empty summary clears it."""
    state = load_state(db, campaign_id)
    where = _place_named(state, name)
    text = (
        where.description
        if description is None
        else bounded_text(description, "description", MAX_TEXT)
    )
    if not isinstance(off_map, bool):
        raise InvalidInput("off_map must be true or false")
    icon_changed = icon is not None
    icon_id = _place_icon(icon) if icon_changed else where.icon
    summary_changed = summary is not None
    summary_text = (
        where.summary if not summary_changed else _optional_text(summary, "summary", MAX_SUMMARY)
    )
    majority_changed = majority_species is not None
    px, py = _coordinates(x, y)
    if where.parent is not None:
        if px is not None or py is not None:
            raise InvalidInput(f"{where.name} is inside {where.parent}, so it has no map position")
        off_map = False
    if off_map:
        if px is not None or py is not None:
            raise InvalidInput("give x and y to move the place, or off_map to take it off the map")
    elif px is None and py is None and where.position is not None:
        px, py = where.position.x, where.position.y
    _ensure_open_point(state, where.name, px, py, force)
    record(
        db,
        campaign_id,
        LocationUpdated(
            name=where.name,
            description=text,
            x=px,
            y=py,
            icon=icon_id,
            icon_changed=icon_changed,
            summary=summary_text,
            summary_changed=summary_changed,
            majority_species=majority_species,
            majority_species_changed=majority_changed,
        ),
    )
    db.commit()
    result: dict[str, Any] = {"updated": "location", "name": where.name}
    if majority_changed:
        result["majority_species"] = majority_species
    return result


def discover_location(
    db: Session, campaign_id: int, name: str, summary: str | None = None
) -> dict[str, Any]:
    """Discover a place. A given summary is what the player sees of it. Giving one for a place that
    is already discovered replaces its summary. A summary is never required."""
    state = load_state(db, campaign_id)
    where = _place_named(state, name)
    text = _optional_text(summary, "summary", MAX_SUMMARY)
    if not where.discovered:
        record(db, campaign_id, LocationDiscovered(name=where.name, summary=text))
        db.commit()
    elif text is not None and text != where.summary:
        record(db, campaign_id, LocationSummarized(name=where.name, summary=text))
        db.commit()
    return {"discovered": "location", "name": where.name}


def overrun_location(
    db: Session, campaign_id: int, name: str, cause: str = ""
) -> dict[str, Any]:
    """Mark a place lost to the horde or another disaster. The party must not still be there.
    The place stays in the record, but the world map draws it as lost and stops sizing itself by
    it. Marking it twice is a no-op."""
    state = load_state(db, campaign_id)
    where = _place_named(state, name)
    if where.lost_day is not None:
        return {"lost": where.name, "already": True}
    # An NPC or a monster in the place can be swallowed with it; the party must have left.
    present = [
        character.name
        for character in state.characters.values()
        if character.location == where.name
        and not character.out_of_play
        and (character.kind == "pc" or character.hireling)
    ]
    if present:
        raise InvalidInput(
            f"{where.name} still has {', '.join(present)} there; move them elsewhere first"
        )
    why = bounded_text(cause.strip(), "cause", MAX_SUMMARY) if cause and cause.strip() else ""
    record(db, campaign_id, LocationLost(name=where.name, cause=why))
    db.commit()
    return {"lost": where.name, "cause": why}


def delete_location(db: Session, campaign_id: int, name: str) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    where = _place_named(state, name)
    occupants = [c.name for c in state.characters.values() if c.location == where.name]
    if occupants:
        raise InvalidInput(
            f"{where.name} still has {', '.join(occupants)} there; move them elsewhere first"
        )
    inside = _children_of(state, where.name)
    if inside:
        raise InvalidInput(
            f"{where.name} still has {', '.join(inside)} inside it; delete those places first"
        )
    mapped = [m.name for m in state.maps.values() if name_key(m.location) == name_key(where.name)]
    if mapped:
        raise InvalidInput(
            f"{where.name} still has the encounter map {', '.join(mapped)}; delete the map first"
        )
    record(db, campaign_id, LocationRemoved(name=where.name))
    db.commit()
    return {"deleted": "location", "name": where.name}


def update_npc(
    db: Session,
    campaign_id: int,
    spec: CharacterSpec,
    rng: random.Random,
    name: str,
    description: str | None = None,
    personality: str | None = None,
    accent: str | None = None,
    quirks: Sequence[str] | None = None,
    character: Mapping[str, Any] | None = None,
    armor: int | None = None,
    attacks: Sequence[Mapping[str, Any]] | None = None,
    *,
    armor_max: int = 0,
    defense_base: int = 0,
    plus: str,
    species: str | None = None,
    pronouns: str | None = None,
    hp_tier: str | None = None,
    npc_hp: Mapping[str, int] | None = None,
    npc_hp_stat: str | None = None,
) -> dict[str, Any]:
    """Change the NPC's details. Only the given fields change; quirks, if given, replace the list.
    A story-only NPC can be given its stats once, with character, armor, and attacks. An NPC who
    already has stats keeps them, but their attacks and armor can still change: a GM arming an
    NPC picks up a weapon without rebuilding the sheet. A statblock-less NPC can be given an
    hp_tier, which sets the rule set's hit points for the role they play before a fight. A
    hireling's description, manner, people, and pronouns can change this way, but its sheet
    belongs to the player."""
    state = load_state(db, campaign_id)
    npc = _character_named(state, name)
    if npc.kind != NPC_KIND and not npc.hireling:
        raise InvalidInput(f"{npc.name} is the player character, not an NPC")
    text_given = any(
        value is not None for value in (description, personality, accent, quirks, species, pronouns)
    )
    stats_given = any(value is not None for value in (character, armor, attacks, hp_tier))
    if not text_given and not stats_given:
        raise InvalidInput(
            "give at least one of description, personality, accent, quirks, species, "
            "pronouns, or stats"
        )
    if npc.hireling and stats_given:
        raise InvalidInput(
            f"{npc.name} is a hireling; its sheet belongs to its player, so only its "
            "description, manner, and pronouns can change"
        )
    statted: NpcStatted | None = None
    armed: NpcArmed | None = None
    tier_set: NpcTierSet | None = None
    if stats_given:
        if hp_tier is not None and npc.creature:
            raise InvalidInput(
                f"{npc.name} is built from the {npc.creature} statblock, which sets its hit "
                "points; leave out hp_tier"
            )
        if npc.story_only:
            with_tier = character
            if hp_tier is not None:
                with_tier = _with_hp_tier(
                    character, hp_tier, npc_hp or {}, npc_hp_stat, statblock=False
                )
            try:
                check_choices(spec, with_tier or {})
                sheet = resolve(spec, with_tier or {}, rng, plus=plus)
            except CharacterError as error:
                raise InvalidInput(str(error)) from error
            _check_sheet_text(sheet)
            attack_map, attack_flags, attack_shock, attack_reach, attack_ranges = _attacks(
                attacks or []
            )
            statted = NpcStatted(
                name=npc.name,
                armor=(sheet.armor if defense_base else 0)
                if armor is None
                else whole_number(armor, "armor", 0, armor_max or combat.UNCAPPED_ARMOR),
                attacks=attack_map,
                attack_flags=attack_flags,
                attack_shock=attack_shock,
                attack_reach=attack_reach,
                attack_ranges=attack_ranges,
                **_sheet_fields(sheet),
            )
        elif character is not None:
            raise InvalidInput(
                f"{npc.name} already has stats; only a story-only NPC can be given them"
            )
        else:
            # The sheet stays; only the weapons and armor in hand change.
            attack_map = attack_flags = attack_shock = attack_reach = attack_ranges = None
            if attacks is not None:
                attack_map, attack_flags, attack_shock, attack_reach, attack_ranges = _attacks(
                    attacks
                )
            armed = NpcArmed(
                name=npc.name,
                attacks=attack_map,
                attack_flags=attack_flags or {},
                attack_shock=attack_shock or {},
                attack_reach=attack_reach or {},
                attack_ranges=attack_ranges or {},
                armor=None
                if armor is None
                else whole_number(armor, "armor", 0, armor_max or combat.UNCAPPED_ARMOR),
            )
            if hp_tier is not None:
                if npc_hp_stat is None or hp_tier not in (npc_hp or {}):
                    choices = ", ".join(sorted(npc_hp or {})) or "none"
                    raise InvalidInput(f"Unknown HP tier {hp_tier!r}; choose one of: {choices}")
                tier_set = NpcTierSet(
                    name=npc.name,
                    tier=hp_tier,
                    stat=npc_hp_stat,
                    before=int(npc.stats.get(npc_hp_stat, 0)),
                    after=int((npc_hp or {})[hp_tier]),
                    cause=f"given the {hp_tier} tier for their part in the story",
                )
    if text_given:
        record(
            db,
            campaign_id,
            NpcUpdated(
                name=npc.name,
                description=npc.description
                if description is None
                else bounded_text(description, "description", MAX_TEXT),
                personality=npc.personality
                if personality is None
                else bounded_text(personality, "personality", MAX_DETAIL),
                accent=npc.accent if accent is None else bounded_text(accent, "accent", MAX_DETAIL),
                quirks=list(npc.quirks) if quirks is None else _quirks(quirks) or [],
                species=npc.species if species is None else species,
                species_changed=species is not None,
            ),
        )
    if pronouns is not None:
        record(
            db,
            campaign_id,
            CharacterPronounsSet(
                name=npc.name, pronouns=_optional_text(pronouns, "pronouns") or ""
            ),
        )
    if statted is not None:
        record(db, campaign_id, statted)
    if armed is not None:
        record(db, campaign_id, armed)
    if tier_set is not None:
        record(db, campaign_id, tier_set)
    result: dict[str, Any] = {
        "updated": "npc",
        "name": npc.name,
        "statted": statted is not None,
    }
    if tier_set is not None:
        result["hp_tier"] = tier_set.tier
        result["hp"] = tier_set.after
    if species is not None:
        result["species"] = species
    if pronouns is not None:
        result["pronouns"] = _optional_text(pronouns, "pronouns")
    if armed is not None:
        result["armed"] = True
    return result


def update_npc_knowledge(
    db: Session,
    campaign_id: int,
    name: str,
    *,
    description: str | None = None,
    personality: str | None = None,
    accent: str | None = None,
    quirks: Sequence[str] | None = None,
    pronouns: str | None = None,
    relationship: str | None = None,
    location: str | None = None,
) -> dict[str, Any]:
    """Record what the player character has learned of an NPC. Only the given fields change. The
    NPC need not have been met yet: a rumor can put someone in the player's mind, with whatever
    was told. `location` is the place the player now knows the NPC to be."""
    state = load_state(db, campaign_id)
    npc = _character_named(state, name)
    if npc.kind != NPC_KIND and not npc.hireling:
        raise InvalidInput(f"{npc.name} is the player character, not an NPC")
    if all(
        value is None
        for value in (description, personality, accent, quirks, pronouns, relationship, location)
    ):
        raise InvalidInput(
            "give at least one of description, personality, accent, quirks, pronouns, "
            "relationship, or location"
        )
    known = state.known.get(name_key(npc.name), KnownNpc(name=npc.name))
    where = known.location
    if location is not None:
        where = _place_named(state, location).name
    record(
        db,
        campaign_id,
        NpcKnown(
            name=npc.name,
            description=known.description
            if description is None
            else bounded_text(description, "description", MAX_TEXT),
            personality=known.personality
            if personality is None
            else bounded_text(personality, "personality", MAX_DETAIL),
            accent=known.accent if accent is None else bounded_text(accent, "accent", MAX_DETAIL),
            quirks=list(known.quirks) if quirks is None else _quirks(quirks) or [],
            pronouns=known.pronouns if pronouns is None else _optional_text(pronouns, "pronouns"),
            relationship=known.relationship
            if relationship is None
            else bounded_text(relationship, "relationship", MAX_DETAIL),
            location=where,
            summary=known.summary,
        ),
    )
    db.commit()
    return {"updated": "npc knowledge", "name": npc.name}


def describe_character(db: Session, campaign_id: int, name: str, summary: str) -> dict[str, Any]:
    """Write or refresh the brief, player-facing summary of what the player knows of a character.
    A player character or hireling keeps it on their record; for an NPC it is what the player
    knows, so the entry is created if the player had not met them yet."""
    state = load_state(db, campaign_id)
    character = _character_named(state, name)
    text = bounded_text(summary, "summary", MAX_SUMMARY)
    if character.kind == PC_KIND or character.hireling:
        record(db, campaign_id, CharacterSummarized(name=character.name, summary=text))
    else:
        known = state.known.get(name_key(character.name), KnownNpc(name=character.name))
        record(
            db,
            campaign_id,
            NpcKnown(
                name=character.name,
                description=known.description,
                personality=known.personality,
                accent=known.accent,
                quirks=list(known.quirks),
                pronouns=known.pronouns,
                relationship=known.relationship,
                location=known.location,
                summary=text,
            ),
        )
    db.commit()
    return {"described": character.name}


def delete_npc(db: Session, campaign_id: int, name: str) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    npc = _npc_named(state, name)
    if state.encounter is not None and npc.name in state.encounter.order:
        raise InvalidInput(f"{npc.name} is in the encounter; remove them from the encounter first")
    record(db, campaign_id, NpcRemoved(name=npc.name))
    db.commit()
    return {"deleted": "npc", "name": npc.name}


def move_actor(
    db: Session,
    campaign_id: int,
    name: str,
    location: str | None = None,
    *,
    travel: Travel | None = None,
    speed: str | None = None,
    mode: str = IN_SETTLEMENT,
    clock_rules: ClockRules | None = None,
    hooks: Hooks | None = None,
    inventory: InventoryRules | None = None,
    encounter_objects: Mapping[str, EncounterObject] | None = None,
    housekeeping: HousekeepingRules | None = None,
    rule_set: RuleSet | None = None,
    rng: random.Random | None = None,
    plus: str = "sum",
) -> dict[str, Any]:
    """Move a character to a place. With no place, an NPC goes into the wind: it is nowhere
    in particular until a later move brings it back. A player character's move in a settlement
    takes time from the travel table at the given speed, when the rule set has one. Moves in a
    dungeon, and overland moves placed after their watches, take no clock time here. The clock
    advances by whole hours; the rest of the minutes carry to the next move. When the caller
    supplies the rule set's encounter objects, the mover and any traveling hirelings are put on
    the destination's local map if it has one."""
    state = load_state(db, campaign_id)
    actor = _character_named(state, name)
    if location is None:
        if actor.kind != NPC_KIND:
            raise InvalidInput(f"{actor.name} is the player character and cannot go into the wind")
        record(db, campaign_id, ActorMoved(name=actor.name, location=None, quiet=True))
        db.commit()
        return {"moved": actor.name, "location": "in the wind"}
    if speed is None:
        speed = travel.default_mode if travel is not None else ""
    if travel is not None and speed not in travel.modes:
        raise InvalidInput(
            f"there is no travel mode named {speed!r}; use one of {', '.join(sorted(travel.modes))}"
        )
    where = _place_named(state, location)
    if actor.location is not None and name_key(actor.location) == name_key(where.name):
        return {
            "moved": actor.name,
            "location": where.name,
            "note": f"{actor.name} is already at {where.name}.",
        }
    tasks = (
        housekeeping_service.scene_tasks(state, where, housekeeping)
        if housekeeping is not None and actor.kind == PC_KIND and not actor.hireling
        else []
    )
    minutes = None
    if travel is not None and actor.kind == PC_KIND and mode == IN_SETTLEMENT:
        minutes = _travel_minutes(state, actor, where, travel, speed)
    record(
        db,
        campaign_id,
        ActorMoved(name=actor.name, location=where.name, quiet=actor.kind != PC_KIND),
    )
    # Going somewhere in person means the player character knows the place in detail, and every
    # place that holds it: anyone inside the great hall is inside the castle too.
    if actor.kind == PC_KIND:
        for place in _enclosing_places(state, where):
            if not place.discovered:
                record(db, campaign_id, LocationDiscovered(name=place.name))
    # Hirelings travel with the player character who employs them.
    travelers = [actor.name]
    if actor.kind == PC_KIND and not actor.hireling:
        for hireling in state.characters.values():
            if hireling.hireling and hireling.employer == actor.name:
                record(
                    db,
                    campaign_id,
                    ActorMoved(name=hireling.name, location=where.name, quiet=True),
                )
                travelers.append(hireling.name)
    result: dict[str, Any] = {"moved": actor.name, "location": where.name}
    if tasks:
        result["housekeeping"] = [task.text for task in tasks]
    if encounter_objects is not None:
        placed = encounters.place_arrivals(db, campaign_id, travelers, encounter_objects)
        if placed:
            result["map_positions"] = placed
    if minutes is not None and clock_rules is not None:
        result.update(
            _charge_travel(
                db,
                campaign_id,
                state,
                minutes,
                clock_rules,
                hooks,
                inventory,
                speed,
                rule_set=rule_set,
                rng=rng,
                plus=plus,
            )
        )
    db.commit()
    return result


def _travelling_party(state: CampaignState, actor: Character) -> list[Character]:
    """The character and the hirelings who go with them, in that order."""
    if actor.hireling:
        return [actor]
    hirelings = [c for c in state.characters.values() if c.hireling and c.employer == actor.name]
    return [actor, *hirelings]


def _travel_minutes(
    state: CampaignState, actor: Character, where: Place, travel: Travel, mode: str
) -> int:
    """The whole minutes a move takes: the straight-line distance from where the actor is, at the
    mode's speed. A move with no distance to work out takes the default leg."""
    origin = _place_position(state, actor.location)
    destination = _place_position(state, where.name)
    if origin is None or destination is None:
        return travel.default_leg_minutes
    distance = math.hypot(destination[0] - origin[0], destination[1] - origin[1])
    return round(distance / travel.modes[mode].km_per_hour * 60)


def _place_position(state: CampaignState, name: str | None) -> tuple[float, float] | None:
    """The map position of a place, as kilometers (x, y). A place inside another has none of its
    own, so it is at its parent's position."""
    place = state.places.get(name_key(name)) if name else None
    if place is None:
        return None
    if place.position is None and place.parent is not None:
        place = state.places.get(name_key(place.parent))
        if place is None:
            return None
    if place.position is None:
        return None
    return (place.position.x, place.position.y)


def _authored_route(
    state: CampaignState, origin: Place | None, dest: Place
) -> Mapping[str, Any] | None:
    """The route the world authors from origin to dest, or None. Authoring keys routes by the
    destination's location id. A place inside another place uses its parent's routes, and a route
    to a place inside another leads to that parent."""
    origins = [origin]
    if origin is not None and origin.parent is not None:
        origins.append(state.places.get(name_key(origin.parent)))
    destinations = [dest]
    if dest.parent is not None:
        dest_parent = state.places.get(name_key(dest.parent))
        if dest_parent is not None:
            destinations.append(dest_parent)
    ids = {place.location_id for place in destinations if place.location_id is not None}
    for place in origins:
        if place is None:
            continue
        for key, route in place.routes.items():
            if key in ids:
                return route
    return None


def _charge_travel(
    db: Session,
    campaign_id: int,
    state: CampaignState,
    minutes: int,
    clock_rules: ClockRules,
    hooks: Hooks | None,
    inventory: InventoryRules | None,
    mode: str,
    *,
    rule_set: RuleSet | None = None,
    rng: random.Random | None = None,
    plus: str = "sum",
) -> dict[str, Any]:
    total = state.travel_minutes + minutes
    hours, carried = divmod(total, 60)
    record(db, campaign_id, TravelCharged(minutes=carried))
    result: dict[str, Any] = {"minutes": minutes, "speed": mode}
    if hours:
        start = clock_service.absolute(
            state.clock, len(clock_rules.parts), clock_rules.hours_per_part
        )
        clock = clock_service.advance_to(
            db,
            campaign_id,
            clock_rules,
            start + hours,
            hooks,
            inventory,
            rule_set=rule_set,
            rng=rng,
            plus=plus,
        )
        result["clock"] = clock
    return result


def add_note(
    db: Session, campaign_id: int, text: str, subject: str | None = None
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    text = bounded_text(text, "text", MAX_TEXT)
    subject_name: str | None = None
    label = _optional_text(subject, "subject")
    if label is not None and label.casefold() != CAMPAIGN_WIDE:
        entry = state.named(label)
        # A note may label a topic that is not yet a place or character. Keep the written label
        # rather than throwing the fact away; page links only appear when the name matches later.
        subject_name = entry.name if entry is not None else label
    handle = state.refs.claim("note", subject_name or text[:24])
    note_id = record(
        db, campaign_id, NoteAdded(text=text, subject=subject_name, ref=handle)
    )
    db.commit()
    return {
        "noted": True,
        "id": note_id,
        "subject": subject_name if subject_name is not None else CAMPAIGN_WIDE,
    }


def describe_world(db: Session, campaign_id: int, description: str) -> dict[str, Any]:
    """Write or replace the player-facing overview of the world. It is separate from the GM's
    setting facts, so the player reads only what the GM chose to show, never a secret."""
    text = bounded_text(description, "description", MAX_WORLD_DESCRIPTION)
    record(db, campaign_id, WorldDescribed(description=text))
    db.commit()
    return {"described": "world", "description": text}


def record_setting(db: Session, campaign_id: int, topic: str, detail: str) -> dict[str, Any]:
    """Record or revise one fact about the invented world, keyed by topic without case.

    The GM builds the setting as the campaign opens. Recording a topic again replaces the earlier
    fact, so the GM can sharpen a region or a people as the story settles, and the newest version
    is the one that reaches the GM's world state.
    """
    state = load_state(db, campaign_id)
    topic = bounded_text(topic, "topic", MAX_NAME)
    detail = bounded_text(detail, "detail", MAX_SETTING)
    key = next(
        (existing for existing in state.settings if name_key(existing) == name_key(topic)),
        topic,
    )
    replaced = state.settings.get(key)
    record(db, campaign_id, SettingRecorded(topic=key, detail=detail))
    db.commit()
    return {
        "recorded": key,
        "detail": detail,
        "replaced": replaced if replaced is not None and replaced != detail else None,
        "facts": len(state.settings) + (0 if replaced is not None else 1),
    }


def record_settings(db: Session, campaign_id: int, facts: list[dict[str, str]]) -> dict[str, Any]:
    """Record several setting facts in one call, so a whole world is written in a single round.

    Each fact is an object with a topic and a detail. Recording a topic again replaces it, and a
    topic repeated inside the batch keeps its last detail, which is how the list itself reads.
    Batching matters more than it looks: the opening writes six or more facts, and one call per
    fact is one model round per fact.
    """
    if not facts:
        raise InvalidInput("give at least one fact")
    state = load_state(db, campaign_id)
    keys = {name_key(topic): topic for topic in state.settings}
    recorded: list[str] = []
    for fact in facts:
        if not isinstance(fact, Mapping):
            raise InvalidInput("each fact must be an object with a topic and a detail")
        topic = bounded_text(fact.get("topic"), "topic", MAX_NAME)
        detail = bounded_text(fact.get("detail"), "detail", MAX_SETTING)
        key = keys.get(name_key(topic), topic)
        keys[name_key(topic)] = key
        record(db, campaign_id, SettingRecorded(topic=key, detail=detail))
        recorded.append(key)
    db.commit()
    return {"recorded": recorded, "facts": len(keys)}


def update_note(db: Session, campaign_id: int, note_id: int, text: str) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    _note_with_id(state, note_id)
    record(db, campaign_id, NoteUpdated(note_id=note_id, text=bounded_text(text, "text", MAX_TEXT)))
    db.commit()
    return {"updated": "note", "id": note_id}


def delete_note(db: Session, campaign_id: int, note_id: int) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    note = _note_with_id(state, note_id)
    record(db, campaign_id, NoteRemoved(note_id=note_id, text=note.text))
    db.commit()
    return {"deleted": "note", "id": note_id}


def search_notes(state: CampaignState, query: str) -> dict[str, list[dict[str, Any]]]:
    """Notes whose text or subject name contains every word of `query`, newest first."""
    words = _words(query)
    matches: list[dict[str, Any]] = []
    for note in reversed(state.notes):
        if _has_words(words, note.subject, note.text):
            matches.append({"id": note.id, "subject": note.subject, "text": note.text})
    return {"notes": matches}


def _storyline_named(state: CampaignState, reference: object) -> Storyline:
    """The storyline with this name, or with this id when the name finds none."""
    text = bounded_text(reference, "storyline", MAX_NAME)
    loose = name_key(text)
    for storyline in state.storylines.values():
        if name_key(storyline.name) == loose:
            return storyline
    if text.isdigit():
        storyline = state.storylines.get(int(text))
        if storyline is not None:
            return storyline
    raise InvalidInput(
        f"there is no storyline named {text!r}; use search_storylines to find it by name or id"
    )


def _storyline_links(
    value: Sequence[str] | None, label: str, limit: int = MAX_NAME
) -> list[str] | None:
    """A list of names or short descriptions for one storyline field, or None when it is left
    unchanged by an update."""
    if value is None:
        return None
    if isinstance(value, str) or len(value) > MAX_STORYLINE_LINKS:
        raise InvalidInput(f"{label} must be a list of up to {MAX_STORYLINE_LINKS} short texts")
    return [bounded_text(item, f"each {label} entry", limit) for item in value]


def _storyline_text(value: object, label: str, limit: int) -> str:
    """A storyline field an update may clear: None keeps it, and an empty string clears it."""
    if value is None:
        raise InvalidInput(f"{label} must be text")
    if not isinstance(value, str):
        raise InvalidInput(f"{label} must be text")
    text = value.strip()
    if len(text) > limit:
        raise InvalidInput(f"{label} must be at most {limit} characters")
    return text


def _storyline_payload(state: CampaignState, storyline: Storyline) -> dict[str, Any]:
    focused = state.focused_storyline()
    return {
        "ref": storyline.ref,
        "id": storyline.id,
        "name": storyline.name,
        "summary": storyline.summary,
        "question": storyline.question,
        "plot": storyline.plot,
        "forces": list(storyline.forces),
        "pressure": storyline.pressure,
        "characters": list(storyline.characters),
        "locations": list(storyline.locations),
        "objects": list(storyline.objects),
        "notes": storyline.notes,
        "active": storyline.active,
        "resolved": storyline.resolved,
        "resolution": storyline.resolution,
        "focused": focused is not None and focused.id == storyline.id,
    }


def create_storyline(
    db: Session,
    campaign_id: int,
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
    """Begin a live situation, recorded as a storyline. Its name and summary are the
    player-facing ones; the question, forces, pressure, and remaining fields are the GM's
    private record. The first active storyline takes the focus, and `focus` moves it to this
    one even when another storyline is already focused."""
    state = load_state(db, campaign_id)
    name = bounded_text(name, "name", MAX_NAME)
    summary = bounded_text(summary, "summary", MAX_SUMMARY)
    if any(name_key(storyline.name) == name_key(name) for storyline in state.storylines.values()):
        raise InvalidInput(f"a storyline named {name!r} already exists; update it instead")
    active = state.active_storylines()
    if len(active) >= MAX_ACTIVE_STORYLINES:
        names = ", ".join(storyline.name for storyline in active)
        raise InvalidInput(
            f"{MAX_ACTIVE_STORYLINES} storylines are already active ({names}); resolve or "
            "deactivate one with resolve_storyline or deactivate_storyline before creating another"
        )
    storyline_id = record(
        db,
        campaign_id,
        StorylineCreated(
            name=name,
            ref=state.refs.claim("storyline", name),
            summary=summary,
            plot=_storyline_text(plot, "plot", MAX_TEXT) if plot is not None else "",
            characters=_storyline_links(characters, "characters") or [],
            locations=_storyline_links(locations, "locations") or [],
            objects=_storyline_links(objects, "objects") or [],
            notes=_storyline_text(notes, "notes", MAX_TEXT) if notes is not None else "",
            focus=focus,
            question=_storyline_text(question, "question", MAX_SUMMARY)
            if question is not None
            else "",
            forces=_storyline_links(forces, "forces", MAX_DETAIL) or [],
            pressure=_storyline_text(pressure, "pressure", MAX_TEXT)
            if pressure is not None
            else "",
        ),
    )
    db.commit()
    return {
        "created": "storyline",
        "ref": load_state(db, campaign_id).storylines[storyline_id].ref,
        "id": storyline_id,
        "name": name,
        "active": True,
        "focused": focus or not active,
    }


def update_storyline(
    db: Session,
    campaign_id: int,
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
    """Change any of a storyline's fields. A field left out stays as it is; an empty string or
    list clears it. Reactivating a storyline counts it against the three-active limit."""
    state = load_state(db, campaign_id)
    old = _storyline_named(state, storyline)
    if (
        old.question == ""
        and question is None
        and any(
            value is not None
            for value in (summary, plot, characters, locations, objects, notes, forces, pressure)
        )
    ):
        raise InvalidInput(
            f"{old.name!r} has no dramatic question yet; give it one with the question argument "
            "when you update the situation"
        )
    if all(
        value is None
        for value in (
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
    ):
        raise InvalidInput("give at least one storyline field to update")
    if active is not None and not isinstance(active, bool):
        raise InvalidInput("active must be true or false")
    new_name = old.name if name is None else bounded_text(name, "name", MAX_NAME)
    if name is not None and name_key(new_name) != name_key(old.name):
        for other in state.storylines.values():
            if other.id != old.id and name_key(other.name) == name_key(new_name):
                raise InvalidInput(f"another storyline is already named {new_name!r}")
    new_active = old.active if active is None else active
    if old.resolved and new_active:
        raise InvalidInput(
            f"{old.name!r} is resolved; create a new storyline that follows it instead"
        )
    if new_active and not old.active:
        active_storylines = state.active_storylines()
        if len(active_storylines) >= MAX_ACTIVE_STORYLINES:
            names = ", ".join(item.name for item in active_storylines)
            raise InvalidInput(
                f"{MAX_ACTIVE_STORYLINES} storylines are already active ({names}); resolve or "
                "deactivate one before reactivating this storyline"
            )
    record(
        db,
        campaign_id,
        StorylineUpdated(
            storyline_id=old.id,
            name=new_name,
            summary=old.summary
            if summary is None
            else _storyline_text(summary, "summary", MAX_SUMMARY),
            plot=old.plot if plot is None else _storyline_text(plot, "plot", MAX_TEXT),
            characters=list(old.characters)
            if characters is None
            else _storyline_links(characters, "characters") or [],
            locations=list(old.locations)
            if locations is None
            else _storyline_links(locations, "locations") or [],
            objects=list(old.objects)
            if objects is None
            else _storyline_links(objects, "objects") or [],
            notes=old.notes if notes is None else _storyline_text(notes, "notes", MAX_TEXT),
            active=new_active,
            question=old.question
            if question is None
            else _storyline_text(question, "question", MAX_SUMMARY),
            forces=list(old.forces)
            if forces is None
            else _storyline_links(forces, "forces", MAX_DETAIL) or [],
            pressure=old.pressure
            if pressure is None
            else _storyline_text(pressure, "pressure", MAX_TEXT),
        ),
    )
    db.commit()
    state = load_state(db, campaign_id)
    return {"updated": "storyline", **_storyline_payload(state, state.storylines[old.id])}


def focus_storyline(db: Session, campaign_id: int, storyline: str) -> dict[str, Any]:
    """Make one active storyline the situation the player is engaging now."""
    state = load_state(db, campaign_id)
    story = _storyline_named(state, storyline)
    if story.resolved:
        raise InvalidInput(
            f"{story.name!r} is resolved; create a new storyline that follows it instead"
        )
    if not story.active:
        raise InvalidInput(
            f"{story.name!r} is deactivated; make it active with update_storyline before focusing it"
        )
    record(db, campaign_id, StorylineFocused(storyline_id=story.id, name=story.name))
    db.commit()
    return {"focused": story.name, "id": story.id}


def deactivate_storyline(db: Session, campaign_id: int, storyline: str) -> dict[str, Any]:
    """Take a storyline out of play. It leaves the active list and the turn context, the Story
    page shows it as deactivated, and search_storylines still finds it. The oldest remaining
    active storyline takes over the focus when this one had it."""
    state = load_state(db, campaign_id)
    story = _storyline_named(state, storyline)
    if story.resolved:
        return {"deactivated": story.name, "id": story.id, "already": True, "resolved": True}
    if not story.active:
        return {"deactivated": story.name, "id": story.id, "already": True}
    record(
        db,
        campaign_id,
        StorylineUpdated(
            storyline_id=story.id,
            name=story.name,
            summary=story.summary,
            plot=story.plot,
            characters=list(story.characters),
            locations=list(story.locations),
            objects=list(story.objects),
            notes=story.notes,
            active=False,
            question=story.question,
            forces=list(story.forces),
            pressure=story.pressure,
        ),
    )
    db.commit()
    state = load_state(db, campaign_id)
    focused = state.focused_storyline()
    return {
        "deactivated": story.name,
        "id": story.id,
        "focused": focused.name if focused is not None else None,
    }


def resolve_storyline(
    db: Session, campaign_id: int, storyline: str, resolution: str
) -> dict[str, Any]:
    """Mark a storyline concluded. It leaves the active and focused lists but stays in the
    record, with a player-facing closing note, for search_storylines to find later."""
    state = load_state(db, campaign_id)
    story = _storyline_named(state, storyline)
    if story.resolved:
        return {"resolved": story.name, "id": story.id, "already": True}
    text = _storyline_text(resolution, "resolution", MAX_SUMMARY)
    record(
        db,
        campaign_id,
        StorylineResolved(
            storyline_id=story.id,
            name=story.name,
            resolution=text,
        ),
    )
    db.commit()
    state = load_state(db, campaign_id)
    focused = state.focused_storyline()
    return {
        "resolved": story.name,
        "id": story.id,
        "resolution": text,
        "focused": focused.name if focused is not None else None,
    }


def search_storylines(state: CampaignState, query: str) -> dict[str, list[dict[str, Any]]]:
    """Storylines whose name, summary, plot, cast, places, objects, notes, or resolution contain
    every word of `query`. Deactivated and resolved storylines are included, since the turn
    context leaves them out."""
    words = _words(query)
    matches = [
        _storyline_payload(state, storyline)
        for storyline in state.storylines.values()
        if _has_words(
            words,
            storyline.name,
            storyline.summary,
            storyline.question,
            storyline.plot,
            storyline.pressure,
            storyline.notes,
            storyline.resolution,
            *storyline.forces,
            *storyline.characters,
            *storyline.locations,
            *storyline.objects,
        )
    ]
    matches.sort(key=lambda item: (item["resolved"], not item["active"], item["id"]))
    return {"storylines": matches[:MAX_STORYLINE_RESULTS]}


def _journal_words(text: str) -> int:
    return len(text.split())


def journal_day_word_counts(journal: str) -> dict[int, int]:
    """How many words each day's journal passage holds, for showing the writer its budget."""
    return {
        day: sum(_journal_words(entry) for entry in entries)
        for day, entries in _journal_passages(journal).items()
    }


def _journal_passages(journal: str) -> dict[int, list[str]]:
    """The journal's passages by campaign day. Each runs from its 'Day N:' heading to the next
    heading; text before the first heading belongs to no day."""
    headings = list(re.finditer(r"^[ \t]*Day\s+(\d+)\s*:", journal, re.IGNORECASE | re.MULTILINE))
    passages: dict[int, list[str]] = {}
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(journal)
        passages.setdefault(int(heading.group(1)), []).append(journal[heading.start() : end])
    return passages


def _check_journal_budget(current: str, prospective: str) -> None:
    """Refuse a journal edit that breaks a day's length budget unless it shortens the journal.

    A journal that already runs long must stay editable, so shortening or replacing text is
    always allowed. Only 'Day N:' passages are checked, which leaves the opening's first passage
    free to be written before it has a day heading. The journal has no total word budget."""
    if _journal_words(prospective) <= _journal_words(current):
        return
    passages = _journal_passages(prospective)
    for day, entries in sorted(passages.items()):
        if len(entries) > 1:
            raise InvalidInput(
                f"Day {day} has {len(entries)} passages, a duplicate day heading; a campaign "
                "day gets one passage, so rewrite the existing passage with replace_in_journal "
                "instead of appending a second one"
            )
    for day, entries in sorted(passages.items()):
        words = sum(_journal_words(entry) for entry in entries)
        if words > MAX_JOURNAL_DAY_WORDS:
            raise InvalidInput(
                f"Day {day} has {words} words, over the {MAX_JOURNAL_DAY_WORDS}-word limit for "
                "one day; condense it with replace_in_journal and keep only the important facts"
            )


def append_journal(db: Session, campaign_id: int, text: str) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    added = bounded_text(text, "text", MAX_TEXT).strip()
    if not added:
        raise InvalidInput("text must hold what to add to the journal")
    _check_journal_budget(state.journal, normalize_journal(f"{state.journal}\n{added}"))
    record(db, campaign_id, JournalAppended(text=added))
    db.commit()
    return {"added": "journal", "day": state.clock.day}


def replace_in_journal(
    db: Session, campaign_id: int, old_text: str, new_text: str
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    old = bounded_text(old_text, "old_text", MAX_TEXT)
    if not old.strip():
        raise InvalidInput("old_text must hold the passage to replace")
    new = (
        bounded_text(new_text, "new_text", MAX_TEXT).strip() if str(new_text or "").strip() else ""
    )
    count = state.journal.count(old)
    if count == 0:
        raise InvalidInput(
            "the journal has no passage matching old_text; view or search it for the exact text"
        )
    if count > 1:
        raise InvalidInput(f"old_text matches {count} places; quote more of it so it matches once")
    _check_journal_budget(state.journal, normalize_journal(state.journal.replace(old, new, 1)))
    record(db, campaign_id, JournalReplaced(old_text=old, new_text=new))
    db.commit()
    return {"replaced": "journal", "deleted": new == ""}


def view_journal(
    state: CampaignState, start_line: int = 1, end_line: int | None = None
) -> dict[str, Any]:
    """Lines `start_line` to `end_line` of the journal, numbered from 1, at most JOURNAL_VIEW_LINES."""
    lines = _journal_lines(state)
    if end_line is not None and end_line < start_line:
        raise InvalidInput("end_line must be at least start_line")
    first = max(1, start_line)
    last = min(first if end_line is None else end_line, len(lines))
    last = min(last, first + JOURNAL_VIEW_LINES - 1)
    return {
        "total_lines": len(lines),
        "lines": [
            {"number": number, "text": lines[number - 1]} for number in range(first, last + 1)
        ],
    }


def search_journal(
    state: CampaignState, query: str, context: int = 1
) -> dict[str, list[dict[str, Any]]]:
    """The passages of the journal that best match `query`, in journal order. A passage is a
    matching line with `context` lines on either side, numbered as `from_line` to `to_line`.
    Matching is fuzzy: a query word matches a journal word that contains it or is spelled nearly
    the same."""
    words = re.findall(r"\w+", bounded_text(query, "query", MAX_TEXT).casefold())
    lines = _journal_lines(state)
    context = max(0, min(context, MAX_JOURNAL_CONTEXT))
    scored = [
        (score, index)
        for index, line in enumerate(lines)
        if (score := _fuzzy_score(words, line)) > 0
    ]
    best = sorted(scored, key=lambda pair: (-pair[0], pair[1]))[:MAX_JOURNAL_RESULTS]
    ranges: list[list[int]] = []
    for _score, index in sorted(best, key=lambda pair: pair[1]):
        low, high = max(0, index - context), min(len(lines) - 1, index + context)
        if ranges and low <= ranges[-1][1] + 1:
            ranges[-1][1] = max(ranges[-1][1], high)
        else:
            ranges.append([low, high])
    return {
        "passages": [
            {
                "from_line": low + 1,
                "to_line": high + 1,
                "text": "\n".join(lines[low : high + 1]),
            }
            for low, high in ranges
        ]
    }


def _journal_lines(state: CampaignState) -> list[str]:
    return state.journal.split("\n") if state.journal else []


def _fuzzy_score(words: Sequence[str], paragraph: str) -> int:
    """How many of the query words the paragraph matches."""
    found = re.findall(r"\w+", paragraph.casefold())
    return sum(
        1
        for word in words
        if any(word in candidate for candidate in found)
        or get_close_matches(word, found, n=1, cutoff=FUZZY_CUTOFF)
    )


def all_at_location(state: CampaignState, location: str | None) -> dict[str, Any]:
    """A location as the GM needs it: its description, the NPCs there, whether the player character
    is there, and the notes about the place or the NPCs in it. Without a location, it is the
    player character's location. Statblocks are left out; `get_statblock` returns them."""
    if location is None:
        pc = state.pc()
        if pc is None or pc.location is None:
            raise InvalidInput("the player character is not at a location yet; name a location")
        location = pc.location
    place = _place_named(state, location)
    npcs = _npcs_at(state, place.name)
    pc = state.pc()
    subjects = {place.name, *(npc.name for npc in npcs)}
    return {
        "location": _location_entry(place),
        "player_character_here": pc is not None and pc.location == place.name,
        "npcs": [_npc_summary(npc) for npc in npcs],
        "notes": [
            {"id": note.id, "subject": note.subject, "text": note.text}
            for note in reversed(state.notes)
            if note.subject in subjects
        ],
    }


def search_location(state: CampaignState, query: str) -> dict[str, list[dict[str, Any]]]:
    """Locations whose name or description contains every word of `query`."""
    words = _words(query)
    matches = [
        _location_entry(place)
        for place in state.places.values()
        if _has_words(words, place.name, place.description)
    ]
    return {"locations": matches}


def search_npc(state: CampaignState, query: str) -> dict[str, list[dict[str, Any]]]:
    """NPCs anywhere in the world whose details contain every word of `query`."""
    words = _words(query)
    matches = [
        _npc_summary(npc)
        for npc in state.characters.values()
        if npc.kind == NPC_KIND and _has_words(words, *_npc_words(npc))
    ]
    return {"npcs": matches}


def lookup_index(state: CampaignState) -> dict[str, list[dict[str, Any]]]:
    """Every location and NPC by name, each with a one-sentence brief. The brief is enough to know
    what to look up; the full entry comes from the lookup tools."""
    locations = [
        {"name": place.name, "brief": brief(place.description)} for place in state.places.values()
    ]
    npcs = [
        {"name": npc.name, "location": npc.location, "brief": brief(npc.description)}
        for npc in state.characters.values()
        if npc.kind == NPC_KIND
    ]
    return {"locations": locations, "npcs": npcs}


def _required[T](value: T | None, what: str) -> T:
    if value is None:
        raise InvalidInput(f"this rule set does not track {what}")
    return value


def speaker_at_player(state: CampaignState, name: str) -> bool:
    """Whether the named NPC or hireling is at the player character's location."""
    npc = _character_named(state, name)
    pc = state.pc()
    return pc is not None and npc.location == pc.location


def _npc_event(
    tables: Mapping[str, Sequence[TableOption]],
    rng: random.Random,
    spec: CharacterSpec,
    *,
    name: str,
    location: str,
    description: str,
    personality: str | None,
    accent: str | None,
    quirks: Sequence[str] | None,
    character: Mapping[str, Any] | None = None,
    plus: str,
    story_only: bool = False,
    important: bool = False,
    rules: Sequence[str] = (),
    pronouns: str | None = None,
    species: str = "",
    hp_tier: str = "",
) -> NpcAdded:
    """The event that adds an NPC. A trait or character option that is not given is picked at
    random, so the picked values are stored in the event and replays do not roll again. A
    story-only NPC gets no stats at all."""
    trait_personality = personality or rng.choice(tables["personality"]).value
    trait_accent = accent or rng.choice(tables["accent"]).value
    if quirks is None:
        pool = [option.value for option in tables["quirk"]]
        trait_quirks = rng.sample(pool, min(QUIRKS_PER_NPC, len(pool)))
    else:
        trait_quirks = list(quirks)
    sheet_fields: dict[str, Any] = {}
    if not story_only:
        try:
            sheet = resolve(spec, character or {}, rng, plus=plus)
        except CharacterError as error:
            raise InvalidInput(str(error)) from error
        _check_sheet_text(sheet)
        sheet_fields = _sheet_fields(sheet)
        sheet_fields["armor"] = sheet.armor
    return NpcAdded(
        name=name,
        location=location,
        description=description,
        personality=trait_personality,
        accent=trait_accent,
        quirks=trait_quirks,
        story_only=story_only,
        important=important,
        rules=list(rules),
        pronouns=pronouns,
        species=species,
        hp_tier=hp_tier,
        **sheet_fields,
    )


def _sheet_fields(sheet: Sheet) -> dict[str, Any]:
    return {
        "stats": dict(sheet.stats),
        "templates": dict(sheet.templates),
        "features": dict(sheet.features),
        "items": dict(sheet.items),
        "fields": dict(sheet.fields),
        "counters": dict(sheet.counters),
        "skills": dict(sheet.skills),
        "feature_choices": {key: list(values) for key, values in sheet.feature_choices.items()},
        "stat_modifiers": dict(sheet.stat_modifiers),
    }


def _check_sheet_text(sheet: Sheet) -> None:
    for value in sheet.fields.values():
        if len(value) > MAX_TEXT:
            raise InvalidInput(f"character text must be at most {MAX_TEXT} characters")


def _require_leveling_template(
    spec: CharacterSpec,
    character: Mapping[str, Any] | None,
    name: str,
    level_ups: Mapping[str, LevelUpRules],
) -> None:
    """Refuse a character that can never gain a level because it chose no class-like template."""
    rules = next(iter(level_ups.values()), None)
    if rules is None or not rules.template_kinds:
        return
    chosen = (character or {}).get("templates", {})
    if isinstance(chosen, Mapping) and any(
        spec.templates.get(template_id) is not None
        and spec.templates[template_id].kind in rules.template_kinds
        for template_id in chosen.values()
    ):
        return
    kinds = " or ".join(repr(kind) for kind in rules.template_kinds)
    raise InvalidInput(f"choose a {kinds} template for {name} so they can gain levels")


def _ensure_free_name(state: CampaignState, name: str) -> None:
    existing = state.named(name)
    if isinstance(existing, Place):
        raise InvalidInput(
            f"the name {name!r} is already used by the location {existing.name!r}; "
            "use rename to change it, or choose another name"
        )
    if isinstance(existing, Character):
        raise InvalidInput(
            f"the name {name!r} is already used by the character {existing.name!r}; "
            "use rename to change it, or choose another name"
        )


def _ensure_no_same_place(state: CampaignState, name: str) -> None:
    """A new place may not repeat an existing one under a different article, such as "The Farming
    Path" for "Farming Path"; discover_location reveals the existing place instead."""
    bare = _without_article(name)
    for place in state.places.values():
        if _without_article(place.name) == bare:
            raise InvalidInput(
                f"there is already a location called {place.name!r}; "
                "use discover_location to reveal it"
            )


def _without_article(name: str) -> str:
    key = name_key(name)
    return key.removeprefix("the ")


def _enclosing_places(state: CampaignState, place: Place) -> list[Place]:
    """The place and the places that enclose it, nearest first."""
    chain = [place]
    parent = place.parent
    while parent is not None:
        outer = state.named(parent)
        if not isinstance(outer, Place) or any(outer is seen for seen in chain):
            break
        chain.append(outer)
        parent = outer.parent
    return chain


def _parent_for_new_place(
    state: CampaignState, parent: str, x: float | None, y: float | None
) -> str:
    """Check a place to be created inside another. Such a place has no point of its own, and only
    a top-level place can hold others."""
    if x is not None or y is not None:
        raise InvalidInput("a place inside another has no map position; leave out x and y")
    outer = _place_named(state, parent)
    if outer.parent is not None:
        raise InvalidInput(
            f"{outer.name} is itself inside {outer.parent}; place it inside {outer.parent} instead"
        )
    return outer.name


def _ensure_open_point(
    state: CampaignState, name: str, x: float | None, y: float | None, force: bool
) -> None:
    """Refuse a point that another place already has, unless the GM passes force. Places do not
    share a point by default, so their pins never sit on top of each other."""
    if not isinstance(force, bool):
        raise InvalidInput("force must be true or false")
    if x is None or y is None or force:
        return
    for other in state.places.values():
        if other.name == name or other.position is None:
            continue
        if abs(other.position.x - x) < SAME_POINT_KM and abs(other.position.y - y) < SAME_POINT_KM:
            raise InvalidInput(
                f"{other.name!r} is already at that point. Choose another point, or pass "
                "force=true to put both places there."
            )


def _npc_named(state: CampaignState, name: str) -> Character:
    npc = _character_named(state, name)
    if npc.kind != NPC_KIND:
        raise InvalidInput(f"{npc.name} is the player character, not an NPC")
    return npc


def _note_with_id(state: CampaignState, note_id: int) -> Note:
    note = next((n for n in state.notes if n.id == note_id), None)
    if note is None:
        raise InvalidInput(f"there is no note with id {note_id}")
    return note


MAX_MARKET_RESULTS = 20
MAX_JOURNAL_DAY_WORDS = 200
MAX_JOURNAL_RESULTS = 5
MAX_JOURNAL_CONTEXT = 3
JOURNAL_VIEW_LINES = 50
FUZZY_CUTOFF = 0.8


def _words(query: str) -> list[str]:
    return bounded_text(query, "query", MAX_TEXT).casefold().split()


def _has_words(words: Sequence[str], *parts: str) -> bool:
    haystack = " ".join(parts).casefold()
    return all(word in haystack for word in words)


def _optional_text(value: object, label: str, limit: int = MAX_NAME) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return bounded_text(value, label, limit)


def _coordinates(x: object, y: object) -> tuple[float | None, float | None]:
    """Both map coordinates or neither. Neither means the place has no position on the map."""
    if x is None and y is None:
        return None, None
    if x is None or y is None:
        raise InvalidInput("give both x and y, or neither")
    return _kilometers(x, "x"), _kilometers(y, "y")


def _kilometers(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise InvalidInput(f"{label} must be a number of kilometers from the map's center")
    return float(value)


def _quirks(value: Sequence[str] | None) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str) or len(value) > MAX_QUIRKS:
        raise InvalidInput(f"quirks must be a list of up to {MAX_QUIRKS} short texts")
    return [bounded_text(item, "each quirk", MAX_NAME) for item in value]
