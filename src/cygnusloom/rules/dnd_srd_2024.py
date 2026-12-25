"""Python side of the D&D 5.5e (SRD 5.2.1) rule set: checks, saves, spells, and advancement.

The SRD uses a d20 for everything: an attack, check, or save is a d20 plus an ability modifier,
plus the proficiency bonus when the character is proficient. The engine's skills store that
proficiency bonus as their level, so the generic check and attack paths already add it. Saves
need the DC the effect sets, which the generic save compares against a stat, so this module
rolls them itself. Spell slots, hit dice, death saves, and the class features gained at each
level are also handled here from the validated ``progression`` rule data.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from itertools import pairwise
from types import MappingProxyType
from typing import Any, Protocol

from sqlmodel import Session

from cygnusloom.content.character import (
    CharacterSpec,
    Feature,
    ItemTemplate,
    always_prepared_choices,
)
from cygnusloom.content.custom_guides import GuideField
from cygnusloom.content.definitions import ContentError
from cygnusloom.content.library import LevelGrants, RuleSet
from cygnusloom.rules import dnd_spell_targets as spell_targets
from cygnusloom.rules.context import ToolContext
from cygnusloom.rules.dice import ROLL_MODES, is_formula, roll_mode_values, roll_total
from cygnusloom.services.common import InvalidInput, whole_number
from cygnusloom.services.conditions import (
    attack_against_mode,
    condition_dice,
    condition_modifier,
    condition_roll_mode,
    prevents_actions,
    save_outcome,
)
from cygnusloom.services.events import (
    PC_KIND,
    CharacterDied,
    CharacterRecovered,
    CharacterSaved,
    CharacterStabilized,
    ClassLevelsChanged,
    ConditionEnded,
    CounterChanged,
    EffectNoted,
    EncounterAttacked,
    FeatureLearned,
    HitDicePoolsSet,
    InitiativeSettled,
    ItemRemoved,
    MarkSet,
    SpellAttackMade,
    SpellCast,
    current,
    load_state,
    name_key,
    record,
    same_item_name,
)
from cygnusloom.services.hooks import HookContext

ABILITY_ORDER = ("str", "dex", "con", "int", "wis", "cha")
ABILITY_NAMES = {
    "str": "Strength",
    "dex": "Dexterity",
    "con": "Constitution",
    "int": "Intelligence",
    "wis": "Wisdom",
    "cha": "Charisma",
}
CASTING_KINDS = ("none", "full", "half", "pact")
SLOT_TABLES = ("none", "full", "half", "pact")
DEFAULT_DC = 15
# Character marks: the leveled spells prepared for the day, the always-prepared spells a
# subclass grants, and the concentration spell being maintained.
PREPARED_MARK = "prepared"
# Each class's prepared list for a multiclass caster, so preparing one class's spells does
# not clear another class's list.
PREPARED_BY_CLASS_MARK = "prepared_by_class"
ALWAYS_PREPARED_MARK = "always_prepared"
# The concentration spell being maintained. Its value is {"id", "name", "saves"}, where "saves"
# lists the Constitution saves still due from damage; a mark recorded before saves were tracked
# is the bare spell id. Concentration ends when another concentration spell starts, after a
# long rest, on Incapacitated or falling unconscious, and when a damage save fails.
CONCENTRATION_MARK = "concentration"
# The smallest and largest Constitution save damage can force.
CONCENTRATION_SAVE_BASE = 10
CONCENTRATION_SAVE_MAX = 30
# Conditions that include Incapacitated, which breaks Concentration.
INCAPACITATING_CONDITIONS = frozenset(
    {"incapacitated", "paralyzed", "petrified", "stunned", "unconscious"}
)
# A raging Barbarian can neither cast spells nor maintain Concentration.
RAGE_MARK = "raging"
# The Magic Initiate spell cast for free since the last long rest.
MAGIC_INITIATE_MARK = "magic_initiate_free"
# Lineage and similar spells cast without a slot since the last long rest.
FREE_CAST_MARK = "free_cast"
# The magic items a character is attuned to, at most three.
ATTUNED_MARK = "attuned"
# The land a Circle of the Land druid chose for the current set of Circle spells.
LAND_MARK = "land"
# The class each prepared spell belongs to, for a multiclass caster.
SPELL_CLASS_MARK = "spell_class"
# Days in a row a character has gone without food or water, shown on the sheet as a badge.
SURVIVAL_FOOD_MARK = "survival_food"
SURVIVAL_WATER_MARK = "survival_water"
# Remaining food and water days in carried packs, keyed by the pack item's handle.
PACK_SUPPLIES_MARK = "pack_supplies"
_PACK_RATIONS = re.compile(
    r"(?:(\d+)\s+days?\s+(?:of\s+)?rations|rations\s*\(\s*(\d+)\s+days?\s*\))",
    re.IGNORECASE,
)
_PACK_WATERSKIN = re.compile(r"\bwaterskin\b", re.IGNORECASE)
# One Waterskin in the SRD holds four pints, one per long rest.
_PACK_WATERSKIN_USES = 4
# The counters the use_class_resource tool may spend.
RESOURCE_COUNTERS = frozenset(
    {
        "rage",
        "bardic_inspiration",
        "channel_divinity",
        "wild_shape",
        "second_wind",
        "action_surge",
        "indomitable",
        "focus_points",
        "lay_on_hands",
        "sorcery_points",
        "arcane_recovery",
        "favored_enemy",
        "tireless",
        "mystic_arcanum",
        "dark_ones_luck",
        "giant_ancestry",
    }
)


class _WorldWithRuleData(Protocol):
    @property
    def rule_data(self) -> object: ...


@dataclass(frozen=True)
class DndClass:
    """One class's fixed progression: hit points, saves, spellcasting, and the features and
    choices it gains at each level."""

    id: str
    hit_die: int
    saves: tuple[str, ...]
    casting: str
    ability: str
    subclass_level: int
    asi_levels: frozenset[int]
    fighting_style_levels: frozenset[int]
    expertise_levels: frozenset[int]
    cantrips: tuple[int, ...]
    spells: tuple[int, ...]
    slot_table: str
    features: Mapping[int, tuple[str, ...]]
    # Each resource counter's maximum at every level.
    resources: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    # The levels that grant Metamagic options, and how many each grants.
    metamagic_levels: frozenset[int] = frozenset()
    metamagic_counts: tuple[int, ...] = ()
    # The ability scores a multiclass character needs to take this class. `primary_any` means
    # one of them is enough, as the Fighter's Strength or Dexterity is.
    primary: tuple[str, ...] = ()
    primary_any: bool = False
    # What the class grants when it is gained after the first class.
    multiclass_armor: tuple[str, ...] = ()
    multiclass_skills: int = 0
    multiclass_tools: tuple[str, ...] = ()
    # Eldritch Invocation slots at every level.
    invocations: tuple[int, ...] = ()
    # Spells the class always has prepared, by the level that grants them.
    always_prepared: Mapping[int, tuple[str, ...]] = field(default_factory=dict)
    # Optional per-level spell picks (new spells learned), overriding the difference between
    # successive entries of `spells` when provided.
    spell_picks: tuple[int, ...] = ()
    # Whether the class prepares spells from its class list instead of its known spells.
    prepares_from_list: bool = False
    # Whether the class can cast an unprepared ritual spell straight from its spellbook.
    ritual_adept: bool = False


@dataclass(frozen=True)
class DndSubclass:
    """One subclass's feature ids by the class level that grants them, and the spells it always
    prepares."""

    id: str
    class_id: str
    features: Mapping[int, tuple[str, ...]]
    spells: Mapping[int, tuple[str, ...]] = field(default_factory=dict)
    always_prepared: bool = False
    # Circle of the Land spell tables, keyed by land name and then class level.
    land_spells: Mapping[str, Mapping[int, tuple[str, ...]]] = field(default_factory=dict)
    # The feature id the character learns to mark this subclass; bundled subclasses use
    # `subclass-{id}` while custom extracted subclasses use their own marker feature id.
    marker: str = ""


def _subclass_marker(subclass: DndSubclass) -> str:
    """The feature id that marks a character as having chosen this subclass."""
    return subclass.marker or f"subclass-{subclass.id}"


@dataclass(frozen=True)
class DndProgression:
    """The rule set's parsed class and spell tables."""

    max_level: int
    xp: Mapping[str, tuple[int, ...]]
    classes: Mapping[str, DndClass]
    subclasses: Mapping[str, DndSubclass]
    spell_lists: Mapping[str, Mapping[int, tuple[str, ...]]]
    slots: Mapping[str, tuple[tuple[int, ...], ...]]
    pact_slots: tuple[tuple[int, int], ...]


def _ability_id(value: object) -> str:
    raw = " ".join(str(value or "").strip().casefold().split())
    for ability in ABILITY_ORDER:
        if raw == ability or raw == ABILITY_NAMES[ability].casefold():
            return ability
    return ""


def _ability_ids(value: object) -> list[str]:
    """Ability ids from a list or a phrase such as 'Constitution and Intelligence'."""
    if isinstance(value, str):
        pieces: list[object] = re.split(r"\band\b|[,/;&+]", value, flags=re.IGNORECASE)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        pieces = list(value)
    else:
        pieces = []
    lookup = {
        key: ability
        for ability in ABILITY_ORDER
        for key in (ability, ABILITY_NAMES[ability].casefold())
    }
    result: list[str] = []
    for piece in pieces:
        raw = " ".join(str(piece or "").strip().casefold().split())
        ability = lookup.get(raw, "")
        if not ability:
            for word in re.split(r"[^a-z0-9']+", str(piece or "").casefold()):
                ability = lookup.get(word, "")
                if ability:
                    break
        if ability and ability not in result:
            result.append(ability)
    return result


def _slug(value: str) -> str:
    text = "".join(character if character.isalnum() else "-" for character in value.casefold())
    while "--" in text:
        text = text.replace("--", "-")
    return text.strip("-") or "class"


def _level_array(
    value: object,
    default: object,
    max_level: int,
    *,
    maximum: int = 30,
) -> list[int]:
    """A class table column as one whole number per level, padded with its last value."""
    fallback = default if isinstance(default, int) and not isinstance(default, bool) else 0
    fallback = max(0, min(maximum, fallback))
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return [fallback] * max_level
    numbers: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            numbers.append(fallback)
        else:
            numbers.append(max(0, min(maximum, item)))
    if not numbers:
        return [fallback] * max_level
    if len(numbers) < max_level:
        numbers.extend([numbers[-1]] * (max_level - len(numbers)))
    return numbers[:max_level]


def _level_set(value: object, default: Sequence[int], max_level: int) -> list[int]:
    source = default if value is None else value
    if not isinstance(source, Sequence) or isinstance(source, (str, bytes)):
        return []
    return sorted(
        {
            item
            for item in source
            if isinstance(item, int) and not isinstance(item, bool) and 1 <= item <= max_level
        }
    )


_DND_NAMED_SPELL_ALIASES: tuple[tuple[str, str], ...] = (
    ("Bigby's Hand", "Arcane Hand"),
    ("Mordenkainen's Sword", "Arcane Sword"),
    ("Otiluke's Resilient Sphere", "Resilient Sphere"),
    ("Leomund's Secret Chest", "Secret Chest"),
    ("Mordenkainen's Faithful Hound", "Faithful Hound"),
    ("Mordenkainen's Private Sanctum", "Private Sanctum"),
    ("Melf's Acid Arrow", "Acid Arrow"),
    ("Tenser's Floating Disk", "Floating Disk"),
    ("Tasha's Hideous Laughter", "Hideous Laughter"),
    ("Leomund's Tiny Hut", "Tiny Hut"),
    ("Mordenkainen's Magnificent Mansion", "Magnificent Mansion"),
)


def _spell_lookup(character: CharacterSpec) -> tuple[dict[str, str], dict[str, str]]:
    """Custom and bundled spell features by id and by normalized name."""
    by_id: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for feature in character.features.values():
        if feature.feature_type != "spell":
            continue
        by_id[feature.id.casefold()] = feature.id
        base_name = feature.name.split("(", 1)[0]
        for key in (
            name_key(feature.name),
            name_key(base_name),
            _slug(feature.name),
            _slug(base_name),
        ):
            if key:
                by_name.setdefault(key, feature.id)
    return by_id, by_name


def _spell_name_candidates(text: str) -> list[str]:
    """Printed spell names worth matching, including 2024 renames of named spells."""
    base = text.strip().replace("\u2019", "'")
    candidates = [base]
    base_no_suffix = base.split("(", 1)[0].strip()
    if base_no_suffix != base:
        candidates.append(base_no_suffix)
    if "'s " in base_no_suffix:
        candidates.append(base_no_suffix.split("'s ", 1)[1].strip())
    slug = _slug(base_no_suffix).replace("-", "")
    for printed, renamed in _DND_NAMED_SPELL_ALIASES:
        if slug == _slug(printed).replace("-", ""):
            candidates.append(renamed)
            break
    return candidates


def _resolve_spell_ref(
    value: object,
    by_id: Mapping[str, str],
    by_name: Mapping[str, str],
) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    for candidate in _spell_name_candidates(text):
        lower = candidate.casefold()
        if lower in by_id:
            return by_id[lower]
        slug = _slug(candidate)
        if f"spell-{slug}" in by_id:
            return by_id[f"spell-{slug}"]
        if slug in by_name:
            return by_name[slug]
        for key in (name_key(candidate), name_key(candidate.split("(", 1)[0])):
            if key in by_name:
                return by_name[key]
    return ""


def _resolve_spell_ids(
    raw: object,
    by_id: Mapping[str, str],
    by_name: Mapping[str, str],
) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    ids: list[str] = []
    for item in raw:
        resolved = _resolve_spell_ref(item, by_id, by_name)
        if resolved and resolved not in ids:
            ids.append(resolved)
    return ids


def _custom_spell_list(
    value: object, character: CharacterSpec, max_level: int
) -> dict[str, list[str]]:
    """A custom class's spell list, accepting spell names or ids, by spell level."""
    del max_level  # spell ranks are 0..9 in D&D
    if not isinstance(value, Mapping):
        return {}
    by_id, by_name = _spell_lookup(character)
    result: dict[str, list[str]] = {}
    for rank_key, raw in value.items():
        try:
            rank = int(rank_key)
        except (TypeError, ValueError):
            continue
        if not 0 <= rank <= 9:
            continue
        ids = _resolve_spell_ids(raw, by_id, by_name)
        if ids:
            result[str(rank)] = ids
    return result


def _custom_class_tags(template: Any) -> set[str]:
    return {
        f"class:{template.id.casefold()}",
        f"class:{_slug(template.id)}",
        f"class:{_slug(template.name)}",
        f"class:{name_key(template.name)}",
    }


def _custom_class_features(
    template: Any,
    spec: Mapping[str, Any],
    character: CharacterSpec,
    max_level: int,
) -> dict[str, list[str]]:
    """Class features by level: the template's starting features plus every feature tagged for
    this class at its rank, with optional explicit overrides from the progression object."""
    levels: dict[int, list[str]] = {}

    def add(level: int, feature_id: str) -> None:
        if 1 <= level <= max_level and feature_id in character.features:
            levels.setdefault(level, []).append(feature_id)

    for granted in template.features:
        feature = character.features.get(granted.feature)
        # A feature that names the class level it arrives at waits for that level.
        level = feature.rank if feature is not None and feature.rank > 1 else 1
        add(level, granted.feature)
    tags = _custom_class_tags(template)
    for feature in character.features.values():
        if feature.feature_type == "spell" or feature.rank < 1:
            continue
        if feature.tag.strip().casefold() in tags:
            add(feature.rank, feature.id)
    raw_features = spec.get("features")
    if isinstance(raw_features, Mapping):
        for level_key, raw_ids in raw_features.items():
            try:
                level = int(level_key)
            except (TypeError, ValueError):
                continue
            if isinstance(raw_ids, str):
                raw_ids = [raw_ids]
            if not isinstance(raw_ids, Sequence) or isinstance(raw_ids, (str, bytes)):
                continue
            for item in raw_ids:
                if isinstance(item, str):
                    add(level, item)
    return {str(level): sorted(set(ids)) for level, ids in sorted(levels.items()) if ids}


def _custom_always_prepared(
    value: object, character: CharacterSpec, max_level: int
) -> dict[str, list[str]]:
    if not isinstance(value, Mapping):
        return {}
    by_id, by_name = _spell_lookup(character)
    result: dict[str, list[str]] = {}
    for level_key, raw in value.items():
        try:
            level = int(level_key)
        except (TypeError, ValueError):
            continue
        if not 1 <= level <= max_level:
            continue
        ids = _resolve_spell_ids(raw, by_id, by_name)
        if ids:
            result[str(level)] = ids
    return result


def _custom_class_entry(
    template: Any,
    character: CharacterSpec,
    max_level: int,
) -> dict[str, Any]:
    """Build a parseable D&D class entry from a custom class template's progression object."""
    spec = template.progression if isinstance(template.progression, Mapping) else {}
    hp = template.stats.get("hp")
    raw_hit_die = spec.get("hit_die")
    if (
        isinstance(raw_hit_die, int)
        and not isinstance(raw_hit_die, bool)
        and 1 <= raw_hit_die <= 20
    ):
        hit_die = raw_hit_die
    elif isinstance(hp, int) and not isinstance(hp, bool):
        hit_die = max(1, min(20, hp + 1))
    else:
        hit_die = 8
    saves = _ability_ids(spec.get("saves"))
    if len(saves) != 2:
        raise ContentError(
            f"custom class {template.id!r}: progression.saves must name two abilities"
        )
    casting_raw = str(spec.get("casting") or "none").strip().casefold()
    casting = casting_raw if casting_raw in CASTING_KINDS else "none"
    slot_raw = str(spec.get("slot_table") or "").strip().casefold()
    slot_table = slot_raw if slot_raw in CASTING_KINDS else casting
    if slot_table == "none" and casting != "none":
        slot_table = casting
    if slot_table != "none" and casting == "none":
        casting = slot_table
    ability = _ability_id(spec.get("ability"))
    raw_subclass_level = spec.get("subclass_level")
    subclass_level = (
        raw_subclass_level
        if isinstance(raw_subclass_level, int)
        and not isinstance(raw_subclass_level, bool)
        and 1 <= raw_subclass_level <= max_level
        else min(3, max_level)
    )
    default_asi = (4, 8, 12, 16, 19)
    asi_levels = (
        _level_set(spec.get("asi_levels"), (), max_level)
        if "asi_levels" in spec
        else _level_set(None, default_asi, max_level)
    )
    counters = dict(template.counters)
    cantrips = _level_array(spec.get("cantrips"), counters.get("cantrip_picks", 0), max_level)
    spells = _level_array(spec.get("spells"), counters.get("spell_picks", 0), max_level)
    features = _custom_class_features(template, spec, character, max_level)
    class_feature_objs = [
        character.features[feature_id]
        for ids in features.values()
        for feature_id in ids
        if feature_id in character.features
    ]
    resources: dict[str, list[int]] = {}
    raw_resources = spec.get("resources")
    if isinstance(raw_resources, Mapping):
        for counter, values in raw_resources.items():
            name = str(counter)
            if name not in character.counters:
                continue
            resources[name] = _level_array(values, 0, max_level, maximum=100)
    for counter, value in counters.items():
        if counter in RESOURCE_COUNTERS and isinstance(value, int) and not isinstance(value, bool):
            resources.setdefault(counter, [max(0, min(100, value))] * max_level)
    metamagic_levels = _level_set(spec.get("metamagic_levels"), (), max_level)
    metamagic_counts = (
        [
            max(0, min(20, item))
            for item in spec.get("metamagic_counts", [])
            if isinstance(item, int) and not isinstance(item, bool)
        ]
        if isinstance(spec.get("metamagic_counts"), Sequence)
        and not isinstance(spec.get("metamagic_counts"), (str, bytes))
        else []
    )
    invocations = _level_array(spec.get("invocations"), 0, max_level)
    raw_primary = spec.get("primary")
    primary: list[str] = []
    if isinstance(raw_primary, Sequence) and not isinstance(raw_primary, (str, bytes)):
        for item in raw_primary:
            ability_id = _ability_id(item)
            if ability_id and ability_id not in primary:
                primary.append(ability_id)
    if not primary and ability:
        primary = [ability]
    raw_armor = spec.get("multiclass_armor")
    if isinstance(raw_armor, Sequence) and not isinstance(raw_armor, (str, bytes)):
        multiclass_armor = [str(item).strip() for item in raw_armor if str(item).strip()]
    else:
        multiclass_armor = sorted(
            {entry for feature in class_feature_objs for entry in feature.armor_training}
        )
    raw_tools = spec.get("multiclass_tools")
    if isinstance(raw_tools, Sequence) and not isinstance(raw_tools, (str, bytes)):
        multiclass_tools = [str(item).strip() for item in raw_tools if str(item).strip()]
    else:
        multiclass_tools = sorted(
            {entry for feature in class_feature_objs for entry in feature.tool_training}
        )
    raw_multiclass_skills = spec.get("multiclass_skills")
    multiclass_skills = (
        max(0, min(5, raw_multiclass_skills))
        if isinstance(raw_multiclass_skills, int) and not isinstance(raw_multiclass_skills, bool)
        else 0
    )
    return {
        "hit_die": hit_die,
        "saves": saves,
        "casting": casting,
        "ability": ability,
        "subclass_level": subclass_level,
        "asi_levels": asi_levels,
        "fighting_style_levels": _level_set(spec.get("fighting_style_levels"), (), max_level),
        "expertise_levels": _level_set(spec.get("expertise_levels"), (), max_level),
        "cantrips": cantrips,
        "spells": spells,
        "slot_table": slot_table,
        "features": features,
        "resources": resources,
        "metamagic_levels": metamagic_levels,
        "metamagic_counts": metamagic_counts,
        "invocations": invocations,
        "always_prepared": _custom_always_prepared(
            spec.get("always_prepared"), character, max_level
        ),
        "primary": primary,
        "primary_any": bool(spec.get("primary_any", False)),
        "multiclass_armor": multiclass_armor,
        "multiclass_skills": multiclass_skills,
        "multiclass_tools": multiclass_tools,
        "prepares_from_list": bool(spec.get("prepares_from_list", False)),
        "ritual_adept": bool(spec.get("ritual_adept", False)),
    }


def _custom_subclass_candidates(marker: Feature) -> set[str]:
    values = {
        marker.id.casefold(),
        _slug(marker.id),
        _slug(marker.name),
        _slug(marker.name.replace(" ", "")),
        name_key(marker.name).replace(" ", "-"),
    }
    for prefix in ("doc-feature-", "doc-subclass-", "doc-", "subclass-"):
        if marker.id.casefold().startswith(prefix):
            stripped = marker.id[len(prefix) :]
            values.add(stripped.casefold())
            values.add(_slug(stripped))
    return {value for value in values if value}


def _custom_subclass_entry(
    marker: Feature,
    class_id: str,
    character: CharacterSpec,
    max_level: int,
) -> dict[str, Any]:
    keys = _custom_subclass_candidates(marker)
    levels: dict[str, list[str]] = {}
    spells: dict[str, list[str]] = {}
    always_prepared = False

    def add_spells(feature: Feature) -> None:
        nonlocal always_prepared
        by_level: list[tuple[int, Sequence[str]]] = []
        if feature.learn_spells_by_level:
            by_level.extend(feature.learn_spells_by_level.items())
        elif feature.always_prepared and feature.learn_spells:
            level = feature.rank if 1 <= feature.rank <= max_level else 1
            by_level.append((level, feature.learn_spells))
        for level, ids in by_level:
            if not 1 <= level <= max_level:
                continue
            valid = [
                spell_id
                for spell_id in ids
                if getattr(character.features.get(spell_id), "feature_type", "") == "spell"
            ]
            if valid:
                spells.setdefault(str(level), []).extend(valid)
                always_prepared = True

    for feature in character.features.values():
        if feature.id == marker.id:
            add_spells(feature)
            continue
        tag = feature.tag.strip().casefold()
        if not tag.startswith("subclass:"):
            continue
        suffix = tag.split(":", 1)[1].strip()
        if suffix not in keys and _slug(suffix) not in keys:
            continue
        if 1 <= feature.rank <= max_level:
            levels.setdefault(str(feature.rank), []).append(feature.id)
        add_spells(feature)
    return {
        "class": class_id,
        "features": {
            str(level): sorted(set(ids))
            for level, ids in sorted(((int(k), v) for k, v in levels.items()))
            if ids
        },
        "spells": {
            str(level): list(dict.fromkeys(ids))
            for level, ids in sorted(((int(k), v) for k, v in spells.items()))
            if ids
        },
        "always_prepared": always_prepared,
        "land_spells": {},
        "marker": marker.id,
    }


def _subclass_markers_for_class(
    template: Any,
    spec: Mapping[str, Any],
    markers: Sequence[Feature],
    claimed: set[str],
) -> list[Feature]:
    listed = spec.get("subclasses")
    chosen: list[Feature] = []
    if isinstance(listed, Sequence) and not isinstance(listed, (str, bytes)):
        wanted = {
            str(item).strip().casefold()
            for item in listed
            if isinstance(item, (str, int)) and str(item).strip()
        }
        wanted_tokens = {token for value in wanted for token in _slug(value).split("-") if token}
        for marker in markers:
            if marker.id in claimed:
                continue
            candidates = _custom_subclass_candidates(marker) | {marker.name.casefold()}
            marker_tokens = set(_slug(marker.name).split("-"))
            if (candidates & wanted) or (marker_tokens and marker_tokens <= wanted_tokens):
                chosen.append(marker)
        if chosen:
            return chosen
    name = template.name.casefold()
    for marker in markers:
        if marker.id in claimed:
            continue
        if name and (name in marker.description.casefold() or name in marker.name.casefold()):
            chosen.append(marker)
    return chosen


def _progression_with_custom_classes(
    data: Mapping[str, Any], character: CharacterSpec
) -> Mapping[str, Any]:
    """Merge custom class templates with progression data into the D&D progression tables."""
    base_classes = data.get("classes")
    if not isinstance(base_classes, Mapping):
        return data
    custom_templates = [
        template
        for template in character.templates.values()
        if template.kind == "class"
        and template.id not in base_classes
        and isinstance(template.progression, Mapping)
        and template.progression
    ]
    if not custom_templates:
        return data
    raw_max_level = data.get("max_level", 20)
    max_level = (
        raw_max_level
        if isinstance(raw_max_level, int)
        and not isinstance(raw_max_level, bool)
        and 1 <= raw_max_level <= 20
        else 20
    )
    classes = dict(base_classes)
    base_subclasses = data.get("subclasses") if isinstance(data.get("subclasses"), Mapping) else {}
    subclasses = dict(base_subclasses)
    base_markers = {_subclass_marker_from_id(str(subclass_id)) for subclass_id in base_subclasses}
    custom_markers = [
        feature
        for feature in character.features.values()
        if feature.feature_type == "trait"
        and feature.tag.strip().casefold() == "subclass"
        and feature.id.casefold() not in base_markers
        and not name_key(feature.name).endswith(" subclass")
    ]
    raw_spell_lists = data.get("spell_lists")
    spell_lists = dict(raw_spell_lists) if isinstance(raw_spell_lists, Mapping) else {}
    claimed: set[str] = set()
    added_classes: list[str] = []
    for template in custom_templates:
        spec = template.progression
        classes[template.id] = _custom_class_entry(template, character, max_level)
        added_classes.append(template.id)
        spell_list = _custom_spell_list(spec.get("spell_list"), character, max_level)
        if spell_list:
            spell_lists[template.id] = spell_list
        for marker in _subclass_markers_for_class(template, spec, custom_markers, claimed):
            claimed.add(marker.id)
            subclasses[marker.id] = _custom_subclass_entry(
                marker, template.id, character, max_level
            )
    if len(added_classes) == 1:
        for marker in custom_markers:
            if marker.id in claimed:
                continue
            claimed.add(marker.id)
            subclasses[marker.id] = _custom_subclass_entry(
                marker, added_classes[0], character, max_level
            )
    merged = dict(data)
    merged["classes"] = classes
    merged["subclasses"] = subclasses
    merged["spell_lists"] = spell_lists
    return merged


def _subclass_marker_from_id(subclass_id: str) -> str:
    return f"subclass-{subclass_id}".casefold()


def configure_progression(
    data: Mapping[str, Any], character: CharacterSpec, label: str
) -> DndProgression:
    """Validate the rule set's ``progression`` data against its character definitions.

    Custom class templates that carry a ``progression`` object join the parsed classes and
    spell lists, and custom subclass marker features join the subclass table. This is what
    lets a class extracted from an uploaded source (such as an Artificer) gain saves, spell
    slots, spell choices, class features, and advancement like a bundled class.
    """
    if not isinstance(character, CharacterSpec):
        raise ContentError(f"{label}: progression configurator needs a CharacterSpec")
    progression = parse_progression(_progression_with_custom_classes(data, character), label)
    for class_id, rules in progression.classes.items():
        template = character.templates.get(class_id)
        if template is None or template.kind != "class":
            raise ContentError(f"{label}: class {class_id!r} has no class template of the same id")
        for feature_id in _every_feature(rules, progression.subclasses):
            feature = character.features.get(feature_id)
            if feature is None:
                raise ContentError(f"{label}: class {class_id!r} names no feature {feature_id!r}")
        for spell_id in _class_spells(progression, class_id):
            spell = character.features.get(spell_id)
            if spell is None or spell.feature_type != "spell":
                raise ContentError(
                    f"{label}: class {class_id!r} spell list names no spell {spell_id!r}"
                )
        for resource in rules.resources:
            if resource not in character.counters:
                raise ContentError(f"{label}: class {class_id!r} names no counter {resource!r}")
    for subclass_id, subclass in progression.subclasses.items():
        if subclass.class_id not in progression.classes:
            raise ContentError(
                f"{label}: subclass {subclass_id!r} names no class {subclass.class_id!r}"
            )
        for spell_ids in subclass.spells.values():
            for spell_id in spell_ids:
                spell = character.features.get(spell_id)
                if spell is None or spell.feature_type != "spell":
                    raise ContentError(
                        f"{label}: subclass {subclass_id!r} names no spell {spell_id!r}"
                    )
        for land_levels in subclass.land_spells.values():
            for spell_ids in land_levels.values():
                for spell_id in spell_ids:
                    spell = character.features.get(spell_id)
                    if spell is None or spell.feature_type != "spell":
                        raise ContentError(
                            f"{label}: subclass {subclass_id!r} names no spell {spell_id!r}"
                        )
    return progression


def _document_saving_stats(value: object, description: str = "") -> list[str]:
    """The two saving-throw ability ids from structured data or printed traits."""
    saves = _ability_ids(value)
    if len(saves) >= 2:
        return saves[:2]
    for text in (description,):
        match = re.search(r"Saving\s+Throws?\s*[:\-]\s*([^\n.;]+)", text or "", re.IGNORECASE)
        if match is not None:
            saves = _ability_ids(match.group(1))
            if len(saves) >= 2:
                return saves[:2]
    return saves


def _document_hit_die(progression: dict[str, Any], description: str) -> None:
    hit_die = progression.get("hit_die")
    if isinstance(hit_die, bool) or not isinstance(hit_die, int) or not 1 <= hit_die <= 20:
        match = re.search(
            r"Hit\s+(?:Point\s+)?Die\s*[:.]?\s*(?:D|d)?\s*(\d{1,2})",
            description or "",
            re.IGNORECASE,
        )
        if match is not None and 1 <= int(match.group(1)) <= 20:
            progression["hit_die"] = int(match.group(1))
        else:
            progression.pop("hit_die", None)


def _decimal_text(value: object, allowed: tuple[str, ...]) -> str:
    text = str(value or "").strip().casefold()
    return text if text in allowed else ""


def _merge_document_progression(
    existing: Mapping[str, Any], incoming: Mapping[str, Any]
) -> dict[str, Any]:
    """Combine two partial class progression objects found in different excerpts."""
    result = dict(existing)
    list_prefer_existing = {
        "cantrips",
        "spells",
        "invocations",
        "asi_levels",
        "fighting_style_levels",
        "expertise_levels",
        "primary",
        "multiclass_armor",
        "multiclass_tools",
    }
    for key, value in incoming.items():
        current = result.get(key)
        if current in (None, "", [], {}):
            result[key] = value
            continue
        if key == "spell_list" and isinstance(current, Mapping) and isinstance(value, Mapping):
            merged: dict[str, Any] = {
                str(rank): list(spells) if isinstance(spells, list) else spells
                for rank, spells in current.items()
            }
            for rank, spells in value.items():
                target = merged.setdefault(str(rank), [])
                if isinstance(target, list) and isinstance(spells, list):
                    for spell in spells:
                        if spell not in target:
                            target.append(spell)
            result[key] = merged
        elif isinstance(current, Mapping) and isinstance(value, Mapping):
            result[key] = _merge_document_progression(current, value)
        elif isinstance(current, list) and isinstance(value, list):
            if key == "subclasses":
                combined = list(current)
                for item in value:
                    if item not in combined:
                        combined.append(item)
                result[key] = combined
            elif key in list_prefer_existing:
                if len(value) > len(current):
                    result[key] = value
            else:
                combined = list(current)
                for item in value:
                    if item not in combined:
                        combined.append(item)
                result[key] = combined
        elif key == "description" and isinstance(value, str):
            if len(value) > len(str(current)):
                result[key] = value
    return result


@dataclass(frozen=True)
class DndSpellTargetRules:
    """D&D spell-prose range and area checks, exposed through rule data."""

    def find_spell(self, character: CharacterSpec, spell: str) -> Feature | None:
        return spell_targets.find_spell(character, spell)

    def check_targets(
        self,
        state: Any,
        cell_feet: int | None,
        caster: Any,
        spell: Feature,
        targets: Sequence[str],
        center: str = "",
    ) -> None:
        spell_targets.check_targets(state, cell_feet, caster, spell, targets, center)


def configure_spell_targets(
    data: Mapping[str, Any], character: CharacterSpec, label: str
) -> DndSpellTargetRules:
    """Rule-data configurator for D&D spell target range checks."""
    del character
    expected = {"type", "id", "python_module", "configure"}
    unknown = sorted(set(data) - expected)
    missing = sorted(expected - set(data))
    if unknown:
        raise ContentError(f"{label}: unexpected fields {', '.join(unknown)}")
    if missing:
        raise ContentError(f"{label}: missing fields {', '.join(missing)}")
    if data["type"] != "rule_data" or data["id"] != "spell_targets":
        raise ContentError(f"{label}: must be rule_data 'spell_targets'")
    if data["python_module"] != "dnd_srd_2024" or data["configure"] != "configure_spell_targets":
        raise ContentError(f"{label}: must use dnd_srd_2024.configure_spell_targets")
    return DndSpellTargetRules()


def _document_field(
    name: str,
    type_: str,
    description: str,
    *,
    required: bool = False,
    choices: tuple[str, ...] = (),
    fields: tuple[GuideField, ...] = (),
    example: str = "",
    notes: tuple[str, ...] = (),
) -> GuideField:
    """One documented extracted field. Kept beside the D&D progression schema below."""
    return GuideField(
        name=name,
        type=type_,
        required=required,
        description=description,
        choices=choices,
        fields=fields,
        example=example,
        notes=notes,
    )


# The fields of a custom class template's `progression` object, documented inline with the
# extraction profile that reads them (_custom_class_entry and normalize_progression).
DND_PROGRESSION_FIELDS: tuple[GuideField, ...] = (
    _document_field(
        "hit_die",
        "integer",
        "Hit Point Die size (1-20, e.g. 8 for a d8). Inferred from `Hit Point Die` prose "
        "when omitted.",
    ),
    _document_field(
        "saves",
        "string[]",
        'Exactly two saving-throw ability ids, lowercase (e.g. ["con", "int"]). Never a sentence.',
        choices=ABILITY_ORDER,
    ),
    _document_field(
        "casting",
        "string",
        'Caster type: "none", "full", "half", or "pact".',
        choices=CASTING_KINDS,
    ),
    _document_field(
        "ability",
        "string",
        "Spellcasting ability id (str, dex, con, int, wis, cha) or empty when none.",
        choices=ABILITY_ORDER,
    ),
    _document_field(
        "slot_table",
        "string",
        'Spell slot table: "none", "full", "half", or "pact"; defaults to `casting`.',
        choices=CASTING_KINDS,
    ),
    _document_field(
        "prepares_from_list",
        "boolean",
        "True when the class prepares spells from its class spell list rather than learning "
        "a fixed list.",
    ),
    _document_field(
        "subclass_level",
        "integer",
        "Class level where the class chooses a subclass (usually 3).",
    ),
    _document_field(
        "asi_levels",
        "integer[]",
        "Class levels that grant Ability Score Improvements, e.g. [4, 8, 12, 16, 19].",
    ),
    _document_field(
        "fighting_style_levels",
        "integer[]",
        "Class levels that grant Fighting Style choices; [] when none.",
    ),
    _document_field(
        "expertise_levels",
        "integer[]",
        "Class levels that grant Expertise choices; [] when none.",
    ),
    _document_field(
        "cantrips",
        "integer[]",
        "20 whole numbers from the class Features table: cantrips known at class levels 1-20 "
        "(0 where none).",
    ),
    _document_field(
        "spells",
        "integer[]",
        "20 whole numbers from the class Features table: spells known, or spells prepared "
        "when `prepares_from_list` is true, at class levels 1-20 (0 where none).",
    ),
    _document_field(
        "primary",
        "string[]",
        'Ability ids used as multiclass prerequisites, e.g. ["int"].',
        choices=ABILITY_ORDER,
    ),
    _document_field(
        "primary_any",
        "boolean",
        "True when any one of `primary` satisfies the multiclass prerequisite.",
    ),
    _document_field(
        "multiclass_armor",
        "string[]",
        "Armor categories granted when multiclassing into this class: light, medium, heavy, "
        "shield.",
        choices=("light", "medium", "heavy", "shield"),
    ),
    _document_field(
        "multiclass_skills",
        "integer",
        "Number of skill choices granted when multiclassing into this class; 0 when none.",
    ),
    _document_field(
        "multiclass_tools",
        "string[]",
        "Tool names granted when multiclassing into this class.",
        example='["Thieves\' Tools", "Tinker\'s Tools"]',
    ),
    _document_field(
        "spell_list",
        "object",
        "Maps spell level ('0' for cantrips) to the spell names printed for the class. Read "
        "the whole excerpt and include every printed spell-level heading (0-5), including "
        "two-column layouts and non-SRD spells.",
        example='{"0": ["Acid Splash"], "1": ["Cure Wounds", "Grease"]}',
    ),
    _document_field(
        "subclasses",
        "string[]",
        "doc-... ids of this class's subclass marker features that you output.",
        example='["doc-feature-alchemist"]',
    ),
    _document_field(
        "resources",
        "object",
        "Maps a valid counter id to 20 whole-number maximums by class level, e.g. "
        '{"second_wind": [2, 2, ...]}.',
    ),
    _document_field(
        "always_prepared",
        "object",
        "Maps a class level string to spell names or ids the class always prepares at that level.",
        example='{"1": ["Detect Magic"]}',
    ),
    _document_field("metamagic_levels", "integer[]", "Levels that grant Metamagic options."),
    _document_field("metamagic_counts", "integer[]", "Number of Metamagic options per grant."),
    _document_field("invocations", "integer[]", "Eldritch Invocations known by class level."),
    _document_field(
        "ritual_adept",
        "boolean",
        "True when the class can ritual-cast its spells without preparing them.",
    ),
)

# D&D-specific meaning annotated inline onto the generic guide fields for document extraction.
_DND_FIELD_OVERLAYS: Mapping[str, Mapping[str, Mapping[str, Any]]] = {
    "template": {
        "progression": {
            "description": (
                "D&D class level-progression object. Include the fields the excerpt supports; "
                "templates with the same kind and name merge across excerpts."
            ),
            "fields": DND_PROGRESSION_FIELDS,
        },
        "stats": {
            "notes": (("For a D&D class: `hp` = hit_die - 1 and `attack_bonus` = 1."),),
        },
        "counters": {
            "notes": (
                (
                    "For a D&D class, fill starting counters from the level-1 Features table: "
                    "`hit_dice`: 1, `slot_1` (2 for full/half casters, 1 for pact), "
                    "`cantrip_picks`, `spell_picks`, and resource counters from valid counter ids."
                ),
                (
                    "Do not duplicate these pick counters as `counter` effects on the "
                    "Spellcasting feature; template counters are the starting values."
                ),
            ),
        },
        "skill_picks": {
            "notes": (
                (
                    "For D&D class skills, create a `table` of valid skill ids and use id "
                    '`class_skills` (e.g. count 2, table "<doc-table-id>", max_level 2).'
                ),
            ),
        },
        "tables": {
            "notes": (
                (
                    "Only player choice tables belong here. Keep class/reference tables such as "
                    "Magic Item Plans out of `tables`."
                ),
            ),
        },
        "grant": {
            "notes": (
                (
                    "For D&D equipment, use catalogue item names in `items`/`equip`; put "
                    "money in `silver` (1 GP = 10 silver, so 16 GP = 160). Use `grant.options` "
                    "for either/or starting kits."
                ),
            ),
        },
    },
    "feature": {
        "tag": {
            "notes": (
                (
                    "D&D class features use `class:<class-slug>`; a subclass marker uses "
                    "`subclass`; subclass features use `subclass:<subclass-slug>` (e.g. "
                    "`subclass:battle-smith`)."
                ),
            ),
        },
        "rank": {
            "notes": (
                (
                    "For D&D, class and subclass feature rank is the class level from the "
                    "Features table; a spell's rank is its spell level; leave 0 when unranked."
                ),
            ),
        },
        "armor_training": {
            "description": "Armor categories this D&D feature trains its holder in.",
            "choices": ("light", "medium", "heavy", "shield"),
        },
        "weapon_training": {
            "description": (
                "Weapon training this D&D feature grants: simple, martial, or a category "
                "qualified by weapon property such as martial:ammunition for Martial Ranged "
                "weapons or martial:finesse."
            ),
            "choices": ("simple", "martial", "simple:ammunition", "martial:ammunition"),
        },
        "tool_training": {
            "description": "Tool proficiency names this D&D feature grants.",
        },
        "learn_spells": {
            "description": (
                "Spell ids or printed spell names this feature teaches immediately; the "
                "extractor resolves standard names to spell ids."
            ),
        },
        "learn_spells_by_level": {
            "description": (
                "Maps class levels (strings) to the spell ids or printed names a D&D subclass "
                "always has prepared from that level."
            ),
            "example": '{"3": ["Magic Missile", "Thunderwave"], "5": ["Mirror Image"]}',
            "notes": (
                (
                    "For a D&D subclass always-prepared table, add this to the subclass feature "
                    "(or marker) that grants the table, with `always_prepared: true`, and include "
                    "every row of the table. Create `doc-spell-<name>` features (feature_type "
                    "`spell`, school as tag, spell level as rank, full rules in description) for "
                    "new spells whose stat blocks are printed."
                ),
            ),
        },
        "always_prepared": {
            "description": "Spells this feature teaches are always prepared.",
        },
        "effects": {
            "notes": (
                (
                    "Do not add `counter` effects for `cantrip_picks`, `spell_picks`, or other "
                    "starting counts already present in a D&D class template's `counters`."
                ),
            ),
        },
        "picks": {
            "notes": (
                (
                    "D&D ability-score choices use kind `stat`, grant `score`, amount 1, count 3, "
                    "max_value 20, allowed ability ids in `choices`, and patterns "
                    "`[[1, 1, 1], [2, 1]]`."
                ),
            ),
        },
    },
}


_DND_TOOL_PATTERN = re.compile(
    r"([A-Z][A-Za-z'’]*(?:-\s*\n\s*[A-Za-z'’]+)?(?:[ \t]+[A-Z][A-Za-z'’]+)*\s+"
    r"(?:Tools|Supplies|Kit|Utensils|Instrument|Set))"
)


def _document_training_sentences(text: str, noun: str) -> str:
    """The sentences in some text that mention training or proficiency with `noun`."""
    parts = re.split(r"(?<=[.!?])\s+|\n+", text or "")
    return " ".join(
        part
        for part in parts
        if noun in part.casefold()
        and ("train" in part.casefold() or "proficien" in part.casefold())
    )


def _document_armor_training(text: str, name: str = "") -> list[str]:
    """Read armor training categories from printed training prose, or return an empty list."""
    lower = f"{name}\n{text}".casefold()
    context = text if "armor training" in lower else _document_training_sentences(text, "armor")
    if not context:
        return []
    lower_context = context.casefold()
    values = [
        value
        for value in ("light", "medium", "heavy", "shield")
        if re.search(rf"\b{value}s?\b", lower_context)
    ]
    if not values and re.search(r"\ball armor\b", lower_context):
        values = ["light", "medium", "heavy", "shield"]
    return values


def _document_weapon_training(text: str, name: str = "") -> list[str]:
    """Read simple/martial weapon training from printed training prose."""
    cleaned = re.sub(r"(?<=[A-Za-z])-\s+(?=[A-Za-z])", "", f"{name}\n{text}")
    lower = cleaned.casefold()
    context = (
        cleaned if "weapon training" in lower else _document_training_sentences(cleaned, "weapon")
    )
    if not context:
        return []
    lower_context = context.casefold()
    values: list[str] = []
    for category in ("simple", "martial"):
        matches = list(re.finditer(rf"\b{category}\b", lower_context))
        if not matches:
            continue
        unqualified = False
        ranged = False
        for match in matches:
            after = lower_context[match.end() : match.end() + 24]
            before = lower_context[max(0, match.start() - 24) : match.start()]
            if re.match(r"\s+ranged\b", after) or re.search(r"\branged\s+$", before):
                ranged = True
            elif re.match(r"\s+melee\b", after) or re.search(r"\bmelee\s+$", before):
                continue
            else:
                unqualified = True
        if unqualified:
            values.append(category)
        elif ranged:
            # Ranged weapons are modelled by the Ammunition property in the D&D rule set.
            values.append(f"{category}:ammunition")
    return values


def _document_tool_training(text: str, name: str = "") -> list[str]:
    """Read named tool proficiencies from printed training prose."""
    text = re.sub(r"(?<=[A-Za-z])-\s+(?=[A-Za-z])", "", text or "")
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    granted = [
        part
        for part in parts
        if "tool" in part.casefold()
        and ("proficien" in part.casefold() or "training" in part.casefold())
        and "spellcasting focus" not in part.casefold()
        and "tools required" not in part.casefold()
    ]
    lower = f"{name}\n{text}".casefold()
    if "tool training" in lower or "tool proficienc" in lower:
        # A heading may sit on its own line above the granting sentence, so keep the whole
        # text when it explicitly labels tool proficiencies, minus focus-only sentences.
        context = text or ""
    else:
        context = " ".join(granted)
    if not context:
        return []
    context = re.split(r"(?i)\bif\s+you\s+already\b", context)[0]
    values: list[str] = []
    for match in _DND_TOOL_PATTERN.finditer(context):
        value = re.sub(r"\s+", " ", re.sub(r"-\s*\n\s*", "", match.group(1)))
        value = value.replace("’", "'").strip()
        if value not in values:
            values.append(value)
    return values


def _document_training_list(value: object, kind: str) -> list[str]:
    """Normalize an authored training array to the category values the engine checks."""
    raw: list[str] = []
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        raw = [str(item).strip() for item in value if str(item).strip()]
    if kind == "armor":
        found: set[str] = set()
        for item in raw:
            lower = item.casefold()
            if "shield" in lower:
                found.add("shield")
            for category in ("light", "medium", "heavy"):
                if re.search(rf"\b{category}\b", lower):
                    found.add(category)
        return [value for value in ("light", "medium", "heavy", "shield") if value in found]
    if kind == "weapon":
        found: set[str] = set()
        for item in raw:
            lower = re.sub(r"\s+", " ", item.casefold()).strip()
            if not lower:
                continue
            matches = list(re.finditer(r"\b(simple|martial)\b", lower))
            if not matches:
                found.add(lower)
                continue
            for match in matches:
                category = match.group(1)
                qualifier = ""
                if ":" in lower:
                    qualifier = lower.split(":", 1)[1].strip()
                else:
                    after = lower[match.end() :]
                    before = lower[: match.start()]
                    after_match = re.match(r"\s+(ranged|melee)\b", after)
                    before_match = re.search(r"\b(ranged|melee)\s+$", before)
                    if after_match is not None:
                        qualifier = after_match.group(1)
                    elif before_match is not None:
                        qualifier = before_match.group(1)
                qualifier = re.sub(r"\s+weapons?$", "", qualifier).strip()
                if qualifier == "ranged":
                    found.add(f"{category}:ammunition")
                elif qualifier:
                    found.add(f"{category}:{qualifier}")
                else:
                    found.add(category)
        for category in ("simple", "martial"):
            if category in found:
                found = {entry for entry in found if not entry.startswith(f"{category}:")}
        return sorted(found)
    cleaned = [
        re.sub(r"\s*\([^)]*\)", "", item.replace("’", "'")).strip() for item in raw
    ]
    return list(dict.fromkeys(item for item in cleaned if item))


def _document_spells_by_level(value: object) -> dict[str, list[str]]:
    """Normalize a level-to-spells map from extracted feature data."""
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, list[str]] = {}
    for raw_level, raw_spells in value.items():
        try:
            level = int(raw_level)
        except (TypeError, ValueError):
            continue
        if not 1 <= level <= 20:
            continue
        if isinstance(raw_spells, str):
            items = [part.strip() for part in re.split(r"[,;\n]", raw_spells) if part.strip()]
        elif isinstance(raw_spells, Sequence) and not isinstance(raw_spells, (str, bytes)):
            items = [str(item).strip() for item in raw_spells if str(item).strip()]
        else:
            continue
        if items:
            result[str(level)] = list(dict.fromkeys(items))
    return result


def _always_prepared_text(text: str) -> bool:
    """Whether printed text describes a subclass always-prepared spell table."""
    lower = text.casefold()
    return bool(
        re.search(r"always (?:have|has) [^.]{0,120}spells? prepared", lower)
        or "always-prepared" in lower
        or "always prepared" in lower
        or re.search(r"\bspells\b[^.]{0,80}\btable\b", lower)
    )


def _document_word_key(value: object) -> str:
    text = (
        re.sub(r"\([^)]*\)", "", str(value or ""))
        .replace("\u2019", "'")
        .replace("'", "")
    )
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _document_labeled_value(description: str, label: str) -> str:
    text = (description or "").replace("\u2019", "'")
    match = re.search(rf"(?im)(?:^|\n)\s*{re.escape(label)}\s*:\s*([^\n]+)", text)
    if match is None:
        match = re.search(rf"(?i)\b{re.escape(label)}\s*:\s*([^\n]+)", text)
    return match.group(1).strip() if match else ""


def _document_background_feat_name(raw: str) -> str:
    text = re.sub(r"\([^)]*\)", "", raw or "")
    text = re.split(r";|\u2014| - ", text)[0]
    return text.strip(" .")


def _document_equipment_grant(description: str) -> dict[str, Any] | None:
    """Turn a printed background equipment line ("Choose A or B: (A) ...; or (B) 50 GP")
    into the template grant options the creation form shows."""
    body = _document_labeled_value(description, "Equipment")
    if not body:
        return None
    body = body.strip().rstrip(".")
    a_match = re.search(r"\(A\)\s*(.*?)(?=(?:;\s*or\s*)?\(B\)|$)", body, re.IGNORECASE)
    b_match = re.search(r"\(B\)\s*(.*)$", body, re.IGNORECASE)
    if a_match and b_match:
        pieces = [
            ("a", a_match.group(1).strip(" ;,.")),
            ("b", b_match.group(1).strip(" ;,.")),
        ]
    else:
        choice = re.search(
            r"Choose [A-Z] or [A-Z]\s*:\s*(?:\([A-Z]\)\s*)?(.*)", body, re.IGNORECASE
        )
        pieces = [("a", (choice.group(1) if choice else body).strip(" ;,."))]
    options: list[dict[str, Any]] = []
    for option_id, raw in pieces:
        if not raw:
            continue
        silver = 0
        money = re.search(r"\b(\d+)\s*GP\b", raw, re.IGNORECASE)
        if money:
            silver = int(money.group(1)) * 10
            item_text = (raw[: money.start()] + raw[money.end() :]).strip()
        else:
            item_text = raw
        item_text = re.sub(
            r"^[\s,;]*(?:and\s+)?|[\s,;]*(?:and\s+)?$", "", item_text, flags=re.IGNORECASE
        )
        items: list[str] = []
        for piece in re.split(r",|\band\b", item_text, flags=re.IGNORECASE):
            piece = piece.strip(" .;")
            if not piece:
                continue
            count = 1
            quantity = re.match(r"^(\d+)\s+(.+)$", piece)
            if quantity:
                count = int(quantity.group(1))
                piece = quantity.group(2).strip()
            piece = re.sub(r"\([^)]*\)", "", piece).strip()
            if not piece:
                continue
            if count == 1 or count > 10:
                items.append(piece)
            else:
                items.extend([piece] * count)
        if not items and not silver:
            continue
        label_parts = [", ".join(items)] if items else []
        if silver:
            label_parts.append(f"{silver // 10} GP")
        option: dict[str, Any] = {
            "id": option_id,
            "label": f"{option_id.upper()}: " + (", ".join(label_parts) or raw),
        }
        if items:
            option["items"] = items
        if silver:
            option["silver"] = silver
        options.append(option)
    return {"options": options} if options else None


def _document_grant_present(grant: object) -> bool:
    if not isinstance(grant, Mapping):
        return False
    if grant.get("options"):
        return True
    return bool(grant.get("items") or grant.get("equip") or grant.get("silver"))


def _document_source_window(
    name: str,
    chunks: Sequence[str],
    *,
    before: int = 240,
    after: int = 1800,
    prefer: str = "",
) -> str:
    """The source text around a printed option name, preferring a window that looks right."""
    if not name or not chunks:
        return ""
    pattern = re.compile(re.escape(name).replace(r"\ ", r"\s+"), re.IGNORECASE)
    fallback = ""
    for chunk in chunks:
        for match in pattern.finditer(chunk):
            start = max(0, match.start() - before)
            end = min(len(chunk), match.end() + after)
            window = chunk[start:end].strip()
            if not fallback:
                fallback = window
            if not prefer or re.search(prefer, window, re.IGNORECASE):
                return window
    return fallback


def _document_feature_prose_window(
    name: str, chunks: Sequence[str], *, after: int = 1400
) -> str:
    """Source prose around a feature heading, skipping a plain class-table row."""
    if not name or not chunks:
        return ""
    pattern = re.compile(re.escape(name).replace(r"\ ", r"\s+"), re.IGNORECASE)
    for chunk in chunks:
        for match in pattern.finditer(chunk):
            line_start = chunk.rfind("\n", 0, match.start()) + 1
            line_end = chunk.find("\n", match.end())
            line = chunk[line_start : line_end if line_end >= 0 else len(chunk)]
            # A features-table row such as "10 +4 Magic Item Adept 6 4 3 9" has no prose.
            if len(re.findall(r"\b\d+\b", line)) >= 4:
                continue
            tail = chunk[match.end() : min(len(chunk), match.end() + after)]
            if len(re.sub(r"[^A-Za-z]", "", tail)) < 60:
                continue
            prefix = chunk[line_start : match.start()].strip()
            heading_prefix = bool(
                re.match(
                    r"(?i)^(?:.*\b)?(?:level|leve[lr]|levet)\s*\d{1,2}\s*:?\s*$",
                    prefix,
                )
            )
            if not prefix or heading_prefix:
                return chunk[
                    max(0, line_start - 40) : min(len(chunk), match.end() + after)
                ].strip()
    target = _document_word_key(name)
    target_words = target.split()
    if not target_words:
        return ""
    heading = re.compile(r"(?i)\b(?:level|leve[lr]|levet)\s*\d+\s*:?\s*(.+)$")
    for chunk in chunks:
        offset = 0
        for line in chunk.splitlines(keepends=True):
            found = heading.search(line.strip())
            if found is not None:
                candidate = _document_word_key(found.group(1))
                candidate_words = candidate.split()
                # OCR can garble a letter ("Macic ITEM MASTER"), but the last word and the
                # word count must still line up so a different feature is not mistaken for it.
                if (
                    len(candidate_words) == len(target_words)
                    and candidate_words[-1] == target_words[-1]
                    and SequenceMatcher(None, candidate, target).ratio() >= 0.82
                ):
                    tail = chunk[offset + len(line) : offset + len(line) + after]
                    if len(re.sub(r"[^A-Za-z]", "", tail)) >= 60:
                        return chunk[offset : offset + len(line) + after].strip()
            offset += len(line)
    return ""


def _document_spell_references(
    rule_set: RuleSet | None, definitions: Sequence[Mapping[str, Any]]
) -> list[tuple[str, str]]:
    """Printed spell names (and renamed older names) mapped to their spell feature ids."""
    entries: list[tuple[str, str]] = []

    def add(name: object, ident: object) -> None:
        text = str(name or "").replace("\u2019", "'").strip()
        spell_id = str(ident or "").strip()
        if not text or not spell_id:
            return
        base = text.split("(", 1)[0].strip()
        entries.append((base.casefold(), spell_id))
        if "'s " in base:
            short = base.split("'s ", 1)[1].strip()
            if short:
                entries.append((short.casefold(), spell_id))

    if rule_set is not None:
        for feature in rule_set.character.features.values():
            if feature.feature_type == "spell":
                add(feature.name, feature.id)
    for data in definitions:
        if (
            str(data.get("type")) == "feature"
            and str(data.get("feature_type", "")).casefold() == "spell"
        ):
            add(data.get("name"), data.get("id"))
    known = {alias: ident for alias, ident in entries}
    for alias, printed in _DND_NAMED_SPELL_ALIASES:
        ident = known.get(printed.casefold())
        if ident:
            entries.append((alias.casefold(), ident))
    ordered: dict[tuple[str, str], None] = {}
    for entry in sorted(entries, key=lambda pair: len(pair[0]), reverse=True):
        ordered[entry] = None
    return list(ordered)


_DND_SCHOOL_WORDS = (
    "abjuration",
    "conjuration",
    "divination",
    "enchantment",
    "evocation",
    "illusion",
    "necromancy",
    "transmutation",
)


def _document_spell_name_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").replace("\u2019", "'").casefold())


def _document_spell_lookup(
    rule_set: RuleSet | None, definitions: Sequence[Mapping[str, Any]]
) -> tuple[dict[str, str], dict[str, str], list[tuple[str, str]], list[tuple[str, str]]]:
    """Normalized lookup, spell id to name, fuzzy entries, and printed name aliases."""
    lookup: dict[str, str] = {}
    canonical: dict[str, str] = {}
    fuzzy: list[tuple[str, str]] = []
    printed: list[tuple[str, str]] = []
    if rule_set is not None:
        for feature in rule_set.character.features.values():
            if feature.feature_type == "spell":
                canonical.setdefault(feature.id, feature.name)
    for data in definitions:
        if (
            str(data.get("type")) == "feature"
            and str(data.get("feature_type", "")).casefold() == "spell"
            and str(data.get("id") or "").strip()
        ):
            canonical[str(data["id"]).strip()] = str(data.get("name") or data["id"]).strip()
    for alias, ident in _document_spell_references(rule_set, definitions):
        key = _document_spell_name_key(alias)
        if key:
            lookup.setdefault(key, ident)
        printed.append((alias, ident))
    for ident, name in canonical.items():
        key = _document_spell_name_key(name)
        if key:
            lookup.setdefault(key, ident)
            fuzzy.append((key, ident))
        printed.append((name, ident))
        for alias, alias_ident in list(lookup.items()):
            if alias_ident == ident and alias not in {key for key, _ in fuzzy}:
                fuzzy.append((alias, ident))
    return lookup, canonical, fuzzy, printed


def _document_resolve_spell_name(
    name: str,
    lookup: Mapping[str, str],
    fuzzy: Sequence[tuple[str, str]],
    *,
    threshold: float = 0.84,
) -> str:
    key = _document_spell_name_key(name)
    if not key:
        return ""
    if key in lookup:
        return lookup[key]
    best = ""
    best_ratio = 0.0
    for candidate_key, ident in fuzzy:
        if abs(len(candidate_key) - len(key)) > max(3, len(candidate_key) // 4):
            continue
        ratio = SequenceMatcher(None, key, candidate_key).ratio()
        if ratio > best_ratio:
            best_ratio, best = ratio, ident
    return best if best_ratio >= threshold else ""


def _document_source_spell_ids(
    segment: str,
    lookup: Mapping[str, str],
    fuzzy: Sequence[tuple[str, str]],
    printed: Sequence[tuple[str, str]] = (),
) -> set[str]:
    """Spell ids named in a printed class spell-list segment.

    Reads school-ended lines, and also finds known spell names printed on lines with a
    school word (or at a line start) so OCR column jams such as "AlcheRevivify" or
    "TRADEHaste" still count as printed.
    """
    if not segment:
        return set()
    text = re.sub(r"-\s*\n\s*", "", segment.replace("\u2019", "'"))
    stop_words = {
        "spell",
        "spells",
        "school",
        "special",
        "level",
        "cantrip",
        "cantrips",
        "artificer",
        "er",
    }
    found: set[str] = set()
    school_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        words = re.findall(r"[A-Za-z][A-Za-z'/\-]*", line)
        has_school = False
        for index, word in enumerate(words):
            lower_word = word.casefold()
            best_school = max(
                _DND_SCHOOL_WORDS,
                key=lambda school: SequenceMatcher(None, lower_word, school).ratio(),
            )
            if SequenceMatcher(None, lower_word, best_school).ratio() < 0.78:
                continue
            has_school = True
            before: list[str] = []
            for prior in reversed(words[:index]):
                prior_lower = prior.casefold()
                if prior_lower in stop_words:
                    break
                prior_school = max(
                    _DND_SCHOOL_WORDS,
                    key=lambda school: SequenceMatcher(None, prior_lower, school).ratio(),
                )
                if SequenceMatcher(None, prior_lower, prior_school).ratio() >= 0.78:
                    break
                before.insert(0, prior)
                if len(before) >= 6:
                    break
            if not before:
                continue
            ident = _document_resolve_spell_name(" ".join(before), lookup, fuzzy)
            if ident:
                found.add(ident)
        if has_school:
            school_lines.append(line)
    if not printed:
        return found
    school_text = "\n".join(school_lines)
    school_word_keys = {
        _document_spell_name_key(word) for word in _DND_SCHOOL_WORDS
    }
    for display, ident in printed:
        name = display.replace("\u2019", "'").strip()
        if not name or _document_spell_name_key(name) in school_word_keys:
            continue
        # Case-sensitive first: a title-case name jammed after another word
        # ("AlcheRevivify", "TRADEHaste") still starts with its capital letter.
        pattern = re.compile(re.escape(name).replace(r"\ ", r"\s+") + r"(?![A-Za-z])")
        if school_text and pattern.search(school_text):
            found.add(ident)
    for raw_line in text.splitlines():
        line = re.sub(r"^[^A-Za-z]+", "", raw_line.strip())
        if not line:
            continue
        for display, ident in printed:
            name = display.replace("\u2019", "'").strip()
            if not name:
                continue
            pattern = re.compile(
                r"^" + re.escape(name).replace(r"\ ", r"\s+") + r"(?![A-Za-z])",
                re.IGNORECASE,
            )
            if pattern.search(line):
                found.add(ident)
    return found


def _document_spell_display_words(text: str) -> list[str]:
    normalized = re.sub(r"-\s*\n\s*", "", text.replace("\u2019", "'"))
    normalized = re.sub(r"[^a-z0-9\s/]", " ", normalized.casefold())
    return normalized.split()


def _document_spell_text_match(name: str, words: Sequence[str]) -> float:
    """How closely a printed spell name appears in a normalized word list (0..1)."""
    target = _document_spell_display_words(name)
    if not target:
        return 1.0
    if not words:
        return 0.0
    size = len(target)
    if size <= 3:
        sizes = [size]
    else:
        sizes = sorted({max(1, size - 1), size, size + 1})
    best = 0.0
    target_text = " ".join(target)
    for window in sizes:
        if window > len(words):
            continue
        for start in range(len(words) - window + 1):
            ratio = SequenceMatcher(
                None, target_text, " ".join(words[start : start + window])
            ).ratio()
            best = max(best, ratio)
    return best


def _document_spell_list_text(
    class_name: str, chunks: Sequence[str]
) -> tuple[str, bool]:
    """The printed class spell list segment, and whether a subclass heading bounded it."""
    name = class_name.strip()
    if not name or not chunks:
        return "", False
    heading = re.compile(rf"{re.escape(name)}\s+spell\s+list", re.IGNORECASE)
    lines = {
        f"{name} spell list".casefold(),
        f"the {name} spell list".casefold(),
        f"spell list ({name})".casefold(),
    }

    def school_word_count(text: str) -> int:
        names: set[str] = set()
        for word in re.findall(r"[A-Za-z]+", text.casefold()):
            for school in _DND_SCHOOL_WORDS:
                if SequenceMatcher(None, word, school).ratio() >= 0.78:
                    names.add(school)
                    break
        return len(names)

    def extract(chunk_index: int, found: re.Match[str]) -> tuple[str, bool]:
        chunk = chunks[chunk_index]
        start = max(0, found.start() - 120)
        segment = chunk[start : start + 7000]
        last_line = segment.rstrip().splitlines()[-1] if segment.strip() else ""
        unfinished = (
            school_word_count(last_line) > 0
            or bool(re.search(r"(?i)\b(?:spell|spells|school|special|level|levet)\b", last_line))
            or segment.rstrip().endswith((",", "and", "or", "-"))
        )
        if unfinished and len(segment) < 7000:
            for later in chunks[chunk_index + 1 :]:
                if len(segment) >= 7000 or school_word_count(later[:600]) < 2:
                    break
                segment = segment + "\n" + later[: 7000 - len(segment)]
        segment = segment.strip()
        boundary = re.search(
            r"(?im)^\s*(?:level|leve[lr]|levet)\s+\d{1,2}\s*:\s*[^\n]*\bspells\b[^\n]*$",
            segment,
        )
        if boundary is not None and boundary.start() > 0:
            return segment[: boundary.start()].strip(), True
        return segment, False

    candidates: list[tuple[re.Match[str], int]] = []
    for chunk_index, chunk in enumerate(chunks):
        for found in heading.finditer(chunk):
            line_start = chunk.rfind("\n", 0, found.start()) + 1
            line_end = chunk.find("\n", found.end())
            line = chunk[line_start : line_end if line_end >= 0 else len(chunk)]
            stripped = line.strip().strip(".:").casefold()
            candidates.append((found, chunk_index))
            if stripped in lines or stripped == "spell list":
                return extract(chunk_index, found)
    for found, chunk_index in candidates:
        after = chunks[chunk_index][found.start() : found.start() + 900]
        if re.search(r"(?i)cantrips", after) and re.search(
            r"(?i)level\s+1|1st[- ]level", after
        ):
            return extract(chunk_index, found)
    if candidates:
        found, chunk_index = candidates[0]
        return extract(chunk_index, found)
    for chunk_index, chunk in enumerate(chunks):
        if name.casefold() not in chunk.casefold():
            continue
        found = re.search(r"spell\s+list", chunk, re.IGNORECASE)
        if found is not None:
            return extract(chunk_index, found)
    return "", False


def _document_spells_mentioned(text: str, entries: Sequence[tuple[str, str]]) -> list[str]:
    """Spell ids named in text, preferring the longest name when names overlap."""
    lower = text.replace("\u2019", "'").casefold()
    found: list[str] = []
    spans: list[tuple[int, int]] = []
    for alias, ident in entries:
        if not alias or ident in found:
            continue
        pattern = re.escape(alias).replace(r"\ ", r"\s+")
        for match in re.finditer(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", lower):
            start, end = match.span()
            if any(start < taken_end and taken_start < end for taken_start, taken_end in spans):
                continue
            spans.append((start, end))
            found.append(ident)
            break
    return found


def _document_complete_feat_spells(
    feature: dict[str, Any], entries: Sequence[tuple[str, str]]
) -> None:
    """Read printed spell grants into structured fields the engine understands."""
    if str(feature.get("feature_type", "")).casefold() == "spell" or not entries:
        return
    description = str(feature.get("description") or "").replace("\u2019", "'")
    if not description:
        return
    sentences = re.split(r"(?<=[.!?])\s+|\n+", description)
    learned: list[str] = []
    by_level: dict[str, list[str]] = {}
    prepared_found = False
    for sentence in sentences:
        lower = sentence.casefold()
        prepared = "always have" in lower and "prepared" in lower
        cantrip = "know" in lower and "cantrip" in lower
        if not (prepared or cantrip):
            continue
        matched = _document_spells_mentioned(sentence, entries)
        if not matched:
            continue
        if prepared:
            prepared_found = True
        level = re.search(r"character level\s+(\d+)", lower)
        if level:
            bucket = by_level.setdefault(level.group(1), [])
            for ident in matched:
                if ident not in bucket:
                    bucket.append(ident)
        else:
            for ident in matched:
                if ident not in learned:
                    learned.append(ident)
    existing_learned = feature.get("learn_spells")
    if isinstance(existing_learned, str):
        existing_learned = [existing_learned]
    if not isinstance(existing_learned, list):
        existing_learned = []
    if learned or existing_learned:
        feature["learn_spells"] = list(dict.fromkeys([*existing_learned, *learned]))
    existing_by_level = feature.get("learn_spells_by_level")
    combined: dict[str, Any] = {}
    if isinstance(existing_by_level, Mapping):
        for level, values in existing_by_level.items():
            combined[str(level)] = list(values) if isinstance(values, list) else values
    for level, ids in by_level.items():
        bucket = combined.setdefault(level, [])
        if isinstance(bucket, list):
            for ident in ids:
                if ident not in bucket:
                    bucket.append(ident)
        else:
            combined[level] = ids
    if combined:
        feature["learn_spells_by_level"] = combined
    if prepared_found or by_level:
        feature["always_prepared"] = True
    if str(feature.get("feature_type", "")).casefold() == "feat":
        raw_picks = feature.get("picks")
        existing_picks = [
            dict(pick) if isinstance(pick, Mapping) else pick
            for pick in (raw_picks if isinstance(raw_picks, list) else [])
        ]
        if re.search(
            r"(?i)always (?:have|has) (?:that|the|this|these|those) spell[s]? prepared",
            description,
        ):
            for pick in existing_picks:
                if not (
                    isinstance(pick, Mapping)
                    and str(pick.get("kind", "")).casefold() == "spell"
                ):
                    continue
                ranks = [pick.get("min_rank"), pick.get("max_rank")]
                if any(isinstance(rank, int) and rank >= 1 for rank in ranks):
                    pick["always_prepared"] = True
        if not any(
            isinstance(pick, Mapping) and str(pick.get("kind", "")).casefold() == "spell"
            for pick in existing_picks
        ):
            class_names = (
                "artificer",
                "bard",
                "cleric",
                "druid",
                "paladin",
                "ranger",
                "sorcerer",
                "warlock",
                "wizard",
            )
            groups: set[str] = set()
            for sentence in sentences:
                if "spell list" not in sentence.casefold():
                    continue
                for found in re.findall(
                    r"(?i)\b(" + "|".join(class_names) + r")\b", sentence
                ):
                    groups.add(found.casefold())
            if len(groups) == 1:
                group = next(iter(groups))
                pick_ids = {
                    str(pick.get("id", "")).casefold()
                    for pick in existing_picks
                    if isinstance(pick, Mapping)
                }

                def add_pick(pick: dict[str, Any]) -> None:
                    pick_id = str(pick["id"])
                    suffix = 2
                    while pick_id.casefold() in pick_ids:
                        pick_id = f"{pick['id']}-{suffix}"
                        suffix += 1
                    pick["id"] = pick_id
                    pick_ids.add(pick_id.casefold())
                    existing_picks.append(pick)

                cantrip = re.search(
                    r"(?i)\b(?:know|learn)\s+(one|two|three|four|\d+)\s+cantrips?\s+of\s+your\s+choice\b",
                    description,
                )
                if cantrip is not None:
                    word = cantrip.group(1).casefold()
                    count = {"one": 1, "two": 2, "three": 3, "four": 4}.get(
                        word, int(word) if word.isdigit() else 0
                    )
                    if count > 0:
                        add_pick(
                            {
                                "id": "cantrip" if count == 1 else "cantrips",
                                "kind": "spell",
                                "label": "Cantrip" if count == 1 else "Cantrips",
                                "grant": "learn",
                                "count": count,
                                "max_rank": 0,
                                "groups": [group],
                            }
                        )
                if re.search(
                    r"(?i)\b(?:choose|learn)\s+(?:a|one|\d+)\s+level\s*1\s+spell\b"
                    r"|\blevel\s*1\s+spell\s+from\s+that\s+spell\s+list\b",
                    description,
                ):
                    add_pick(
                        {
                            "id": "spell",
                            "kind": "spell",
                            "label": "Level 1 spell",
                            "grant": "learn",
                            "always_prepared": True,
                            "count": 1,
                            "min_rank": 1,
                            "max_rank": 1,
                            "groups": [group],
                        }
                    )
        if existing_picks:
            feature["picks"] = existing_picks
    has_spells = bool(
        feature.get("learn_spells")
        or feature.get("learn_spells_by_level")
        or any(
            isinstance(pick, Mapping) and str(pick.get("kind", "")).casefold() == "spell"
            for pick in feature.get("picks", []) or []
        )
    )
    if has_spells and re.search(
        r"(?i)\b(?:intelligence|wisdom|charisma)(?:,\s*(?:wisdom|charisma|intelligence|or\s+\w+))+\s+"
        r"is your spellcasting ability",
        description,
    ) and "choose when you select this feat" in description.casefold():
        picks = [
            dict(pick) if isinstance(pick, Mapping) else pick
            for pick in feature.get("picks", []) or []
        ]
        picks = [
            pick
            for pick in picks
            if not (
                isinstance(pick, Mapping)
                and (
                    str(pick.get("id", "")).casefold() in {"ability", "casting_ability"}
                    or "casting ability" in str(pick.get("label", "")).casefold()
                )
            )
        ]
        picks.append(
            {
                "id": "ability",
                "kind": "stat",
                "label": "Casting ability",
                "choices": ["int", "wis", "cha"],
                "count": 1,
            }
        )
        feature["picks"] = picks
    if has_spells and re.search(
        r"without (?:a|using a|expending a) spell slot", description, re.IGNORECASE
    ):
        feature["free_cast"] = True


def _document_complete_spell_rows(
    feature: dict[str, Any], entries: Sequence[tuple[str, str]]
) -> None:
    """Merge every printed 'Class Level N: spells' row into a subclass spell grant."""
    description = str(feature.get("description") or "").replace("\u2019", "'")
    lower = description.casefold()
    if "always have the listed spells prepared" not in lower and "thereafter always have" not in lower:
        return
    rows: dict[str, list[str]] = {}
    for line in description.splitlines():
        match = re.match(r"^\s*(?:[A-Za-z]+\s+)?Level\s+(\d+)\s*:\s*(.+)$", line)
        if match is None:
            continue
        text = match.group(2).strip()
        if (
            "when you reach" in text.casefold()
            or "always have" in text.casefold()
            or text.endswith(".")
        ):
            continue
        matched = _document_spells_mentioned(text, entries)
        if not matched:
            continue
        bucket = rows.setdefault(match.group(1), [])
        for ident in matched:
            if ident not in bucket:
                bucket.append(ident)
    if not rows:
        return
    existing = feature.get("learn_spells_by_level")
    combined: dict[str, Any] = {}
    if isinstance(existing, Mapping):
        for level, values in existing.items():
            combined[str(level)] = list(values) if isinstance(values, list) else values
    for level, ids in rows.items():
        bucket = combined.setdefault(level, [])
        if isinstance(bucket, list):
            for ident in ids:
                if ident not in bucket:
                    bucket.append(ident)
        else:
            combined[level] = ids
    feature["learn_spells_by_level"] = combined
    feature["always_prepared"] = True


def _document_complete_backgrounds(
    definitions: Sequence[dict[str, Any]], rule_set: RuleSet | None
) -> None:
    """Fill a background's feat link, skill proficiencies, and kit from its printed lines."""
    if rule_set is None:
        return
    feat_names: dict[str, str] = {}
    for feature in rule_set.character.features.values():
        if feature.feature_type == "feat":
            feat_names.setdefault(_document_word_key(feature.name), feature.id)
    for item in definitions:
        if (
            str(item.get("type")) == "feature"
            and str(item.get("feature_type", "")).casefold() == "feat"
        ):
            feat_names.setdefault(_document_word_key(item.get("name")), str(item.get("id") or ""))
    skill_names = {
        _document_word_key(rules.name): skill_id
        for skill_id, rules in rule_set.character.skills.items()
    }
    features_by_id = {
        str(item.get("id")): item
        for item in definitions
        if str(item.get("type")) == "feature"
    }
    additions: list[dict[str, Any]] = []
    for template in list(definitions):
        if (
            str(template.get("type")) != "template"
            or str(template.get("kind", "")).casefold() != "background"
        ):
            continue
        description = str(template.get("description") or "")
        feat_name = _document_background_feat_name(_document_labeled_value(description, "Feat"))
        if feat_name:
            feat_id = feat_names.get(_document_word_key(feat_name))
            if feat_id:
                refs = list(template.get("features") or [])
                present = {
                    ref
                    if isinstance(ref, str)
                    else ref.get("feature")
                    if isinstance(ref, Mapping)
                    else None
                    for ref in refs
                }
                if feat_id not in present:
                    refs.append(feat_id)
                    template["features"] = refs
        skills_raw = _document_labeled_value(description, "Skill Proficiencies")
        if skills_raw:
            found: dict[str, int] = {}
            for raw in re.split(r",|\band\b", skills_raw, flags=re.IGNORECASE):
                name = raw.strip(" .")
                if not name:
                    continue
                skill_id = skill_names.get(_document_word_key(name))
                if skill_id:
                    found[skill_id] = 1
            if found:
                merged = dict(found)
                existing = template.get("skills")
                if isinstance(existing, Mapping):
                    merged.update({str(key): value for key, value in existing.items()})
                template["skills"] = merged
        if not _document_grant_present(template.get("grant")):
            grant = _document_equipment_grant(description)
            if grant:
                template["grant"] = grant
        refs = template.get("features") if isinstance(template.get("features"), list) else []
        ref_ids = [
            entry
            if isinstance(entry, str)
            else entry.get("feature")
            if isinstance(entry, Mapping)
            else None
            for entry in refs
        ]

        def is_background_trait(ref: object) -> bool:
            if not isinstance(ref, str) or ref not in features_by_id:
                return False
            feature = features_by_id[ref]
            if str(feature.get("tag", "")).casefold() == "background":
                return True
            if "ability score" in str(feature.get("name", "")).casefold():
                return True
            return any(
                isinstance(pick, Mapping)
                and pick.get("kind") == "stat"
                and pick.get("grant") == "score"
                for pick in (feature.get("picks") or [])
            )

        own = next((features_by_id[ref] for ref in ref_ids if is_background_trait(ref)), None)
        if own is None:
            abilities = _ability_ids(_document_labeled_value(description, "Ability Scores"))
            if len(abilities) >= 3:
                base = _slug(
                    str(template.get("id") or template.get("name") or "background")
                ).removeprefix("doc-background-")
                ident = f"doc-feature-{base}-ability-scores"
                suffix = 2
                while ident in features_by_id:
                    ident = f"doc-feature-{base}-ability-scores-{suffix}"
                    suffix += 1
                background_name = str(template.get("name") or "Background")
                own = {
                    "type": "feature",
                    "id": ident,
                    "name": f"{background_name}: Ability Scores",
                    "feature_type": "trait",
                    "tag": "background",
                    "rank": 0,
                    "description": (
                        "Increase one ability score by 2 and a different one by 1, "
                        "or increase all three by 1."
                    ),
                    "picks": [
                        {
                            "id": "scores",
                            "kind": "stat",
                            "label": "Ability Scores",
                            "grant": "score",
                            "amount": 1,
                            "count": 3,
                            "max_value": 20,
                            "choices": abilities[:3],
                            "patterns": [[1, 1, 1], [2, 1]],
                        }
                    ],
                }
                features_by_id[ident] = own
                additions.append(own)
                template["features"] = [ident, *[ref for ref in refs if ref is not None]]
        tool_raw = _document_labeled_value(
            description, "Tool Proficiencies"
        ) or _document_labeled_value(description, "Tool Proficiency")
        tools = _document_tool_training(f"Tool Proficiency: {tool_raw}") if tool_raw else []
        if tools and own is not None:
            existing = _document_training_list(own.get("tool_training"), "tool")
            own["tool_training"] = list(dict.fromkeys([*existing, *tools]))
    if isinstance(definitions, list):
        definitions.extend(additions)


def _document_complete_class_subclasses(definitions: Sequence[dict[str, Any]]) -> None:
    """Keep a single custom class's progression.subclasses pointing at its real markers."""
    marker_ids = [
        str(item.get("id"))
        for item in definitions
        if str(item.get("type")) == "feature"
        and str(item.get("tag", "")).strip().casefold() == "subclass"
        and not name_key(str(item.get("name", ""))).endswith(" subclass")
        and str(item.get("id") or "").strip()
    ]
    if not marker_ids:
        return
    class_templates = [
        item
        for item in definitions
        if str(item.get("type")) == "template"
        and str(item.get("kind", "")).casefold() == "class"
        and isinstance(item.get("progression"), Mapping)
    ]
    if len(class_templates) != 1:
        return
    template = class_templates[0]
    progression = dict(template["progression"])
    listed = progression.get("subclasses")
    if isinstance(listed, Sequence) and not isinstance(listed, (str, bytes)):
        listed_ids = [
            str(item)
            for item in listed
            if isinstance(item, (str, int)) and str(item).strip()
        ]
    else:
        listed_ids = []
    if set(listed_ids) != set(marker_ids):
        progression["subclasses"] = marker_ids
        template["progression"] = progression


def _document_normalize_dragonmark_feats(definitions: Sequence[dict[str, Any]]) -> None:
    """Keep Dragonmark feats in their own category even when an excerpt tags them origin."""
    for item in definitions:
        if (
            str(item.get("type")) != "feature"
            or str(item.get("feature_type", "")).casefold() != "feat"
        ):
            continue
        name = str(item.get("name") or "").strip()
        lower_name = name.casefold()
        if lower_name.startswith("greater "):
            continue
        description = str(item.get("description") or "").casefold()
        is_dragonmark = (
            lower_name.startswith("mark of ")
            or lower_name == "aberrant dragonmark"
            or "dragonmark feat (" in description
            or "can't have another dragonmark feat" in description
        )
        if not is_dragonmark:
            continue
        item["tag"] = "dragonmark"
        item["rank"] = 1


def _document_dedupe_normalized_features(definitions: Sequence[dict[str, Any]]) -> None:
    """Collapse features that become identical after tag normalization, remapping refs."""
    if not isinstance(definitions, list):
        return

    def richness(item: Mapping[str, Any]) -> tuple[int, int]:
        structured = sum(
            1
            for key in (
                "picks",
                "learn_spells",
                "learn_spells_by_level",
                "always_prepared",
                "free_cast",
                "casting_ability",
                "tool_training",
                "armor_training",
                "weapon_training",
                "attacks_per_turn",
                "requires_feature",
            )
            if item.get(key) not in (None, "", [], {})
        )
        return structured, len(str(item.get("description") or ""))

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for item in definitions:
        if str(item.get("type")) != "feature":
            continue
        key = (
            str(item.get("feature_type", "")).casefold(),
            str(item.get("tag", "")).strip().casefold(),
            _document_feature_name_key(item.get("name")),
        )
        if key[2]:
            groups.setdefault(key, []).append(item)
    dropped: dict[str, str] = {}
    for group in groups.values():
        if len(group) <= 1:
            continue
        best = max(group, key=richness)
        best_id = str(best.get("id") or "")
        if not best_id:
            continue
        for other in group:
            other_id = str(other.get("id") or "")
            if other is best or not other_id or other_id == best_id:
                continue
            dropped[other_id] = best_id
    if not dropped:
        return
    definitions[:] = [
        item
        for item in definitions
        if not (
            str(item.get("type")) == "feature"
            and str(item.get("id") or "") in dropped
        )
    ]
    for item in definitions:
        if str(item.get("type")) == "template":
            refs = item.get("features")
            if isinstance(refs, list):
                remapped: list[Any] = []
                for ref in refs:
                    if isinstance(ref, str):
                        value: Any = dropped.get(ref, ref)
                    elif isinstance(ref, Mapping) and isinstance(ref.get("feature"), str):
                        value = {
                            **ref,
                            "feature": dropped.get(str(ref["feature"]), ref["feature"]),
                        }
                    else:
                        value = ref
                    if value not in remapped:
                        remapped.append(value)
                item["features"] = remapped
        elif str(item.get("type")) == "feature":
            required = item.get("requires_feature")
            if isinstance(required, str) and required in dropped:
                item["requires_feature"] = dropped[required]


def _document_complete_feat_prerequisites(
    definitions: Sequence[dict[str, Any]], rule_set: RuleSet | None
) -> None:
    """Point greater feats at the earlier feat their printed prerequisite names."""
    feat_ids: dict[str, str] = {}
    if rule_set is not None:
        for feature in rule_set.character.features.values():
            if feature.feature_type == "feat":
                feat_ids[_document_word_key(feature.name)] = feature.id
    for item in definitions:
        if (
            str(item.get("type")) == "feature"
            and str(item.get("feature_type", "")).casefold() == "feat"
        ):
            ident = str(item.get("id") or "")
            key = _document_word_key(item.get("name"))
            if key and ident:
                feat_ids.setdefault(key, ident)
    for item in definitions:
        if (
            str(item.get("type")) != "feature"
            or str(item.get("feature_type", "")).casefold() != "feat"
            or item.get("requires_feature")
        ):
            continue
        description = str(item.get("description") or "").replace("\u2019", "'")
        prerequisite = re.search(r"(?i)prerequisite\s*:\s*([^\n)]+)", description)
        if prerequisite is None:
            continue
        ident = str(item.get("id") or "")
        for raw_part in prerequisite.group(1).split(","):
            candidate = re.sub(r"(?i)^\s*level\s*\d+\s*\+?\s*", "", raw_part.strip())
            candidate = re.sub(r"(?i)\s+feat\s*$", "", candidate).strip()
            if not candidate:
                continue
            target = feat_ids.get(_document_word_key(candidate))
            if target and target != ident:
                item["requires_feature"] = target
                break


def _document_normalize_skill_tables(
    definitions: Sequence[dict[str, Any]], rule_set: RuleSet | None
) -> None:
    """Point skill-choice tables at skill ids even when the source prints display names."""
    if rule_set is None:
        return
    skill_ids: dict[str, str] = {}
    for skill_id, skill in rule_set.character.skills.items():
        skill_ids[_document_word_key(skill_id)] = skill_id
        skill_ids.setdefault(_document_word_key(skill.name), skill_id)
    for item in definitions:
        if str(item.get("type")) != "table":
            continue
        options = item.get("options")
        if not isinstance(options, list) or not options:
            continue
        mapped: list[Any] = []
        matched = 0
        for option in options:
            text = (
                option
                if isinstance(option, str)
                else option.get("name")
                if isinstance(option, Mapping)
                else ""
            )
            skill_id = skill_ids.get(_document_word_key(text))
            if skill_id is None:
                mapped.append(option)
                continue
            matched += 1
            if isinstance(option, Mapping):
                mapped.append({**option, "name": skill_id})
            else:
                mapped.append(skill_id)
        if matched == len(options):
            item["options"] = mapped


def _document_feature_name_key(value: object) -> str:
    """A feature name key that ignores a printed 'Level N:' heading prefix."""
    text = re.sub(
        r"(?i)^\s*level\s+\d{1,2}\s*[:\-–]\s*", "", str(value or "")
    ).strip()
    return _document_word_key(text)


def _document_title_name(text: str) -> str:
    words = text.split()
    if not words:
        return text
    letters = [char for char in text if char.isalpha()]
    mostly_upper = bool(letters) and sum(char.isupper() for char in letters) / len(letters) >= 0.75
    if not mostly_upper:
        return text
    minor = {"a", "an", "and", "as", "at", "by", "for", "in", "of", "on", "or", "the", "to", "with"}
    titled: list[str] = []
    for index, word in enumerate(words):
        lower = word.casefold()
        if index and lower in minor:
            titled.append(lower)
        elif word.isupper():
            titled.append(word[:1].upper() + word[1:].lower())
        else:
            titled.append(word)
    return " ".join(titled)


def _document_feature_text(excerpt: str) -> str:
    """The printed feature prose after its heading, stopping before the next heading."""
    lines = excerpt.replace("\r\n", "\n").splitlines()
    heading = re.compile(r"(?i)\b(?:level|leve[lr]|levet)\s+\d{1,2}\s*:?\s*[A-Z]")
    start = 0
    for index, line in enumerate(lines):
        if heading.search(line):
            start = index + 1
            break
    else:
        for index, line in enumerate(lines):
            if re.search(r"(?i)you gain the following benefits", line):
                start = index
                break
    selected: list[str] = []
    for line in lines[start:]:
        if selected and heading.search(line):
            break
        selected.append(line)
        if sum(len(part) for part in selected) > 1200:
            break
    text = "\n".join(selected).strip()
    return (text or excerpt.strip())[:1800]


def _document_subclass_feature_gaps(
    definitions: Sequence[Mapping[str, Any]], source_chunks: Sequence[str]
) -> list[dict[str, Any]]:
    """Printed subclass feature headings and tool grants that the extraction missed."""
    features = {
        str(item.get("id")): item
        for item in definitions
        if str(item.get("type", "")) == "feature"
    }
    subclass_markers = [
        feature
        for feature in features.values()
        if str(feature.get("tag", "")).strip().casefold() == "subclass"
        and not name_key(str(feature.get("name", ""))).endswith(" subclass")
    ]
    if not subclass_markers or not source_chunks:
        return []
    heading_pattern = re.compile(
        r"(?i:\b(?:level|leve[lr]|levet)\s+(\d{1,2})\s*:?\s*)"
        r"([A-Z][A-Za-z'’\- ]{2,40})"
    )
    school_words = {
        "abjuration",
        "conjuration",
        "divination",
        "enchantment",
        "evocation",
        "illusion",
        "necromancy",
        "transmutation",
    }
    tag_features_by_marker: dict[int, list[Mapping[str, Any]]] = {}
    existing_keys_by_marker: dict[int, set[str]] = {}
    marker_patterns: dict[int, re.Pattern[str]] = {}
    for marker in subclass_markers:
        marker_name = str(marker.get("name") or "").strip()
        marker_slug = _slug(marker_name)
        marker_patterns[id(marker)] = re.compile(
            re.escape(marker_name).replace(r"\ ", r"\s+"), re.IGNORECASE
        )
        tag_features = [
            feature
            for feature in features.values()
            if str(feature.get("tag", "")).strip().casefold().startswith("subclass:")
            and _slug(str(feature.get("tag", "")).split(":", 1)[1]) == marker_slug
        ]
        tag_features_by_marker[id(marker)] = tag_features
        existing_keys: set[str] = set()
        for feature in tag_features:
            feature_name = str(feature.get("name") or "").strip()
            for prefix in (f"{marker_name}:", f"{marker_name} -", f"{marker_name} –"):
                if feature_name.casefold().startswith(prefix.casefold()):
                    feature_name = feature_name[len(prefix) :].strip()
                    break
            key = _document_feature_name_key(feature_name)
            if key:
                existing_keys.add(key)
        existing_keys_by_marker[id(marker)] = existing_keys

    def marker_anchors(marker: Mapping[str, Any], chunk: str) -> list[int]:
        pattern = marker_patterns[id(marker)]
        matches = list(pattern.finditer(chunk))
        name_positions = [found.start() for found in matches]
        anchors: list[int] = []
        description = str(marker.get("description") or "")
        description = re.sub(r"(?i)^artificer subclass:\s*[^.]*\.\s*", "", description)
        for sentence in re.split(r"[.\n]", description):
            words = sentence.strip(" .,;:\t").split()
            if len(words) < 3:
                continue
            phrase = " ".join(words[:8])
            found = re.search(re.escape(phrase).replace(r"\ ", r"\s+"), chunk, re.IGNORECASE)
            if found is None:
                continue
            nearby = [
                position
                for position in name_positions
                if abs(position - found.start()) < 400
            ]
            if nearby:
                anchors.append(
                    min(nearby, key=lambda position: abs(position - found.start()))
                )
        if anchors:
            return sorted(set(anchors))

        def heading_like(found: re.Match[str]) -> bool:
            line_end = chunk.find("\n", found.end())
            rest = chunk[found.end() : line_end if line_end >= 0 else len(chunk)].strip()
            if rest and (rest[0].islower() or rest[0] in ",.;:)]}"):
                return False
            return not re.match(r"(?i)^subclass(?:es)?\b", rest)

        standalone = [
            found.start()
            for found in matches
            if (found.start() == 0 or chunk[found.start() - 1] == "\n")
            and heading_like(found)
        ]
        return standalone or [found.start() for found in matches if heading_like(found)]

    missing_by_marker: dict[int, dict[str, tuple[int, str, str]]] = {
        id(marker): {} for marker in subclass_markers
    }
    for chunk in source_chunks:
        anchors: list[tuple[int, Mapping[str, Any]]] = []
        for marker in subclass_markers:
            for position in marker_anchors(marker, chunk):
                anchors.append((position, marker))
        if not anchors:
            continue
        anchors.sort(key=lambda entry: entry[0])
        for match in heading_pattern.finditer(chunk):
            preceding = [entry for entry in anchors if entry[0] <= match.start()]
            if not preceding:
                continue
            anchor_position, anchor_marker = preceding[-1]
            if match.start() - anchor_position > 8000:
                continue
            level = int(match.group(1))
            if not 1 <= level <= 20:
                continue
            display_name = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", match.group(2)).strip()
            key = _document_word_key(display_name)
            if (
                not key
                or key in school_words
                or "artificer spell" in key
                or "spell list" in key
            ):
                continue
            existing_keys = existing_keys_by_marker[id(anchor_marker)]
            matched_existing = any(
                existing == key
                or key.startswith(existing + " ")
                or existing.startswith(key + " ")
                or SequenceMatcher(None, existing, key).ratio() >= 0.84
                for existing in existing_keys
            )
            if matched_existing:
                continue
            missing = missing_by_marker[id(anchor_marker)]
            overlapping = next(
                (
                    other
                    for other in missing
                    if key.startswith(other + " ") or other.startswith(key + " ")
                ),
                "",
            )
            if overlapping:
                if len(key) >= len(overlapping):
                    continue
                missing.pop(overlapping)
            excerpt = chunk[match.start() : min(len(chunk), match.end() + 1600)].strip()
            missing[key] = (level, display_name, excerpt)
    gaps: list[dict[str, Any]] = []
    for marker in subclass_markers:
        marker_name = str(marker.get("name") or "").strip()
        marker_slug = _slug(marker_name)
        marker_tag = f"subclass:{marker_slug}"
        tag_features = tag_features_by_marker[id(marker)]
        missing = missing_by_marker[id(marker)]
        tool_excerpt = ""
        for chunk in source_chunks:
            for anchor_position in marker_anchors(marker, chunk):
                window = chunk[anchor_position : anchor_position + 2600]
                if re.search(r"(?i)\btool proficienc", window) and _DND_TOOL_PATTERN.search(window):
                    start_offset = 0
                    benefits = re.search(r"(?i)you gain the following benefits", window)
                    if benefits is not None:
                        start_offset = benefits.start()
                    tool_excerpt = chunk[
                        anchor_position + start_offset : min(
                            len(chunk), anchor_position + 2200
                        )
                    ].strip()
                    break
            if tool_excerpt:
                break
        has_tool_feature = any(
            feature.get("tool_training")
            or "tool" in _document_word_key(str(feature.get("name") or ""))
            for feature in tag_features
        )
        if tool_excerpt and not has_tool_feature and not any("tool" in key for key in missing):
            missing["tools of the trade"] = (3, "Tools of the Trade", tool_excerpt)
        for level, display_name, excerpt in missing.values():
            gaps.append(
                {
                    "marker": marker,
                    "marker_name": marker_name,
                    "tag": marker_tag,
                    "level": level,
                    "name": display_name,
                    "excerpt": excerpt,
                }
            )
    return gaps


def _positive_rank(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 20:
        return 0
    return value


def _subclass_marker_slugs(marker: Mapping[str, Any]) -> set[str]:
    """Slug candidates that a subclass marker gives its tagged features."""
    marker_name = str(marker.get("name") or "")
    marker_id = str(marker.get("id") or "")
    slugs = {_slug(marker_name), _slug(marker_name.replace(" ", ""))}
    for prefix in ("doc-feature-", "doc-subclass-", "doc-", "subclass-"):
        if marker_id.casefold().startswith(prefix):
            stripped = marker_id[len(prefix) :]
            slugs.add(_slug(stripped))
            slugs.add(_slug(stripped.replace("_", "-")))
    return {value for value in slugs if value}


def _document_drop_class_duplicate_traits(definitions: Sequence[dict[str, Any]]) -> None:
    """Drop subclass-tagged copies of a class's own features (OCR repeats, column bleed)."""
    if not isinstance(definitions, list):
        return
    features_by_id = {
        str(item.get("id")): item
        for item in definitions
        if str(item.get("type")) == "feature"
    }
    class_features: list[tuple[str, int]] = []

    def add_class_feature(name: object, rank: object) -> None:
        key = _document_word_key(name)
        value = _positive_rank(rank)
        if key and value:
            class_features.append((key, value))

    for item in definitions:
        if str(item.get("type")) != "feature":
            continue
        tag = str(item.get("tag", "")).strip().casefold()
        if tag.startswith("class:"):
            add_class_feature(item.get("name"), item.get("rank"))
    for item in definitions:
        if (
            str(item.get("type")) != "template"
            or str(item.get("kind", "")).casefold() != "class"
        ):
            continue
        for ref in item.get("features", []) or []:
            feature_id = (
                ref
                if isinstance(ref, str)
                else ref.get("feature")
                if isinstance(ref, Mapping)
                else ""
            )
            feature = features_by_id.get(str(feature_id))
            if feature is None:
                continue
            tag = str(feature.get("tag", "")).strip().casefold()
            if tag.startswith("subclass"):
                continue
            add_class_feature(feature.get("name"), feature.get("rank"))
    if not class_features:
        return
    dropped: set[str] = set()
    for item in definitions:
        if str(item.get("type")) != "feature":
            continue
        tag = str(item.get("tag", "")).strip().casefold()
        if not tag.startswith("subclass:"):
            continue
        key = _document_word_key(item.get("name"))
        rank = _positive_rank(item.get("rank"))
        if not key or not rank:
            continue
        for class_key, class_rank in class_features:
            if rank != class_rank:
                continue
            if key == class_key or (
                abs(len(key) - len(class_key)) <= 2
                and SequenceMatcher(None, key, class_key).ratio() >= 0.84
            ):
                ident = str(item.get("id") or "")
                if ident:
                    dropped.add(ident)
                break
    if not dropped:
        return
    definitions[:] = [
        item
        for item in definitions
        if not (
            str(item.get("type")) == "feature"
            and str(item.get("id") or "") in dropped
        )
    ]
    for item in definitions:
        if str(item.get("type")) != "template":
            continue
        refs = item.get("features")
        if isinstance(refs, list):
            kept = [
                ref
                for ref in refs
                if str(
                    ref
                    if isinstance(ref, str)
                    else ref.get("feature")
                    if isinstance(ref, Mapping)
                    else ""
                )
                not in dropped
            ]
            if kept:
                item["features"] = kept
            else:
                item.pop("features", None)


def _document_infer_subclass_ranks(definitions: Sequence[dict[str, Any]]) -> None:
    """Fill a missing subclass feature rank from sibling subclass ranks and printed names."""
    if not isinstance(definitions, list):
        return
    templates = [
        item
        for item in definitions
        if str(item.get("type")) == "template"
        and str(item.get("kind", "")).casefold() == "class"
    ]
    markers = [
        item
        for item in definitions
        if str(item.get("type")) == "feature"
        and str(item.get("tag", "")).strip().casefold() == "subclass"
        and not name_key(str(item.get("name", ""))).endswith(" subclass")
    ]
    if not templates or not markers:
        return
    for template in templates:
        progression = template.get("progression")
        listed: set[str] = set()
        if isinstance(progression, Mapping):
            raw_listed = progression.get("subclasses")
            if isinstance(raw_listed, Sequence) and not isinstance(raw_listed, (str, bytes)):
                listed = {
                    str(value).strip().casefold()
                    for value in raw_listed
                    if isinstance(value, (str, int)) and str(value).strip()
                }
        class_markers = [
            marker
            for marker in markers
            if str(marker.get("id") or "").strip().casefold() in listed
        ]
        if not class_markers and len(templates) == 1:
            class_markers = markers
        if not class_markers:
            continue
        groups: list[list[dict[str, Any]]] = []
        all_ranks: set[int] = set()
        for marker in class_markers:
            slugs = _subclass_marker_slugs(marker)
            group: list[dict[str, Any]] = []
            for feature in definitions:
                if feature is marker or str(feature.get("type")) != "feature":
                    continue
                tag = str(feature.get("tag", "")).strip().casefold()
                if not tag.startswith("subclass:"):
                    continue
                suffix = _slug(tag.split(":", 1)[1].strip())
                if suffix in slugs:
                    group.append(feature)
            groups.append(group)
            all_ranks.update(
                rank
                for feature in group
                if (rank := _positive_rank(feature.get("rank")))
            )
        if len(all_ranks) < 2:
            continue
        # First match by printed feature name to a ranked sibling feature.
        for group in groups:
            for feature in group:
                if _positive_rank(feature.get("rank")):
                    continue
                key = _document_word_key(feature.get("name"))
                if not key:
                    continue
                matches: set[int] = set()
                for other in groups:
                    if other is group:
                        continue
                    for candidate in other:
                        rank = _positive_rank(candidate.get("rank"))
                        other_key = _document_word_key(candidate.get("name"))
                        if not rank or not other_key:
                            continue
                        if other_key == key or SequenceMatcher(None, key, other_key).ratio() >= 0.86:
                            matches.add(rank)
                if len(matches) == 1:
                    feature["rank"] = next(iter(matches))
        # Then use the one rank every sibling subclass has that this one is missing.
        for group in groups:
            ranked = {
                rank
                for feature in group
                if (rank := _positive_rank(feature.get("rank")))
            }
            unranked = [
                feature for feature in group if not _positive_rank(feature.get("rank"))
            ]
            missing = sorted(all_ranks - ranked)
            if len(unranked) == 1 and len(missing) == 1:
                unranked[0]["rank"] = missing[0]


_STATBLOCK_HEADING = re.compile(
    r"(?m)([A-Z][A-Z0-9'’\- ]{2,}?)\s+"
    r"(?:Tiny|Small|Medium|Large|Huge|Gargantuan)\s+"
    r"(?:Construct|Beast|Dragon|Fey|Fiend|Celestial|Elemental|Giant|Humanoid|Monstrosity|"
    r"Ooze|Plant|Undead)\b"
)
_PLACEHOLDER_NOTE = re.compile(
    r"\s*\((?:[^()]*(?:excerpt|appears elsewhere in the source|cut off|see text|"
    r"continuation of this|portion above|the rest of this option)[^()]*)\)",
    re.IGNORECASE,
)


def _document_clean_feature_description(
    description: str,
    feature_name: str = "",
    other_feature_names: Sequence[str] = (),
) -> str:
    """Clean OCR line breaks, LLM placeholder notes, and appended creature stat blocks."""
    text = re.sub(r"(?<=[A-Za-z])-\s+(?=[A-Za-z])", "", description or "")
    text = re.sub(r"\b(Speed is|level is) O\b", r"\1 0", text)
    text = _PLACEHOLDER_NOTE.sub("", text)
    text = re.sub(r"[ \t]{2,}", " ", text).strip()
    lead = re.search(r"(?i)\byou gain the following benefits\b", text)
    if lead is not None and 0 < lead.start() <= 80:
        prefix = text[: lead.start()]
        if re.search(r"[A-Za-z]", prefix) and not re.match(
            r"(?i)^\s*(?:at\b|level\b|when\b|you\b|this\b|the\b|as\b|in\b|while\b|"
            r"once\b|choose\b|make\b|each\b|if\b|spells?\b|cantrips?\b)",
            prefix,
        ):
            text = text[lead.start() :]
            text = re.sub(
                r"\b[A-Z]{3,}(?:\s+[A-Z]{3,})+\s+(?=[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*[.:])",
                "",
                text,
            )
    for match in _STATBLOCK_HEADING.finditer(text):
        creature = _document_word_key(match.group(1))
        name = _document_word_key(feature_name)
        if creature and name and (
            creature == name or SequenceMatcher(None, creature, name).ratio() >= 0.8
        ):
            continue
        borrowed = any(
            creature
            and other
            and (
                creature == other
                or SequenceMatcher(None, creature, other).ratio() >= 0.85
            )
            for other in (_document_word_key(value) for value in other_feature_names)
        )
        if not borrowed:
            continue
        prefix = text[: match.start()]
        end = max(prefix.rfind("."), prefix.rfind("!"), prefix.rfind("?"))
        text = prefix[: end + 1].strip() if end >= 30 else prefix.rstrip(" ,;:-").strip()
        break
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def _document_printed_unknown_spells(
    segment: str,
    lookup: Mapping[str, str],
    fuzzy: Sequence[tuple[str, str]],
    ranks: Mapping[str, int],
) -> list[tuple[int, str]]:
    """Clean printed spell names absent from the ruleset, with inferred levels."""
    if not segment:
        return []
    connectors = {
        "of",
        "the",
        "from",
        "with",
        "and",
        "to",
        "in",
        "on",
        "a",
        "an",
        "at",
        "by",
        "for",
        "into",
        "upon",
    }
    stop_words = {
        "spell",
        "spells",
        "school",
        "special",
        "level",
        "cantrip",
        "cantrips",
        "artificer",
        "er",
    }

    def clean_name(name: str) -> bool:
        words = name.split()
        if not 1 <= len(words) <= 6:
            return False
        for word in words:
            if word.casefold() in connectors:
                if not word.islower():
                    return False
                continue
            if not re.fullmatch(r"[A-Z][a-z]+(?:['\u2019\-][A-Za-z]+)*", word):
                return False
        return True

    known_lines: list[tuple[int, int]] = []
    candidates: list[tuple[int, str]] = []
    for line_index, raw_line in enumerate(segment.splitlines()):
        line = raw_line.strip()
        words = re.findall(r"[A-Za-z][A-Za-z'/\-]*", line)
        for word_index, word in enumerate(words):
            lower_word = word.casefold()
            best_school = max(
                _DND_SCHOOL_WORDS,
                key=lambda school: SequenceMatcher(
                    None, lower_word, school
                ).ratio(),
            )
            if SequenceMatcher(None, lower_word, best_school).ratio() < 0.78:
                continue
            before: list[str] = []
            for prior in reversed(words[:word_index]):
                prior_lower = prior.casefold()
                if prior_lower in stop_words:
                    break
                prior_school = max(
                    _DND_SCHOOL_WORDS,
                    key=lambda school: SequenceMatcher(
                        None, prior_lower, school
                    ).ratio(),
                )
                if SequenceMatcher(None, prior_lower, prior_school).ratio() >= 0.78:
                    break
                before.insert(0, prior)
                if len(before) >= 6:
                    break
            if before:
                name = " ".join(before)
                ident = _document_resolve_spell_name(name, lookup, fuzzy)
                rank = ranks.get(ident) if ident else None
                if rank is not None:
                    known_lines.append((line_index, rank))
                elif not ident and clean_name(name):
                    candidates.append((line_index, name))
            break
    if not known_lines or not candidates:
        return []
    found: dict[str, tuple[int, str]] = {}
    for line_index, name in candidates:
        nearest = sorted(
            known_lines, key=lambda item: (abs(item[0] - line_index), item[0])
        )[:5]
        counts: dict[int, int] = {}
        for _, rank in nearest:
            counts[rank] = counts.get(rank, 0) + 1
        rank, count = max(counts.items(), key=lambda item: (item[1], -item[0]))
        if count < 2 or count <= len(nearest) // 2:
            continue
        key = _document_spell_name_key(name)
        if key and key not in found:
            found[key] = (rank, name)
    return [found[key] for key in sorted(found, key=lambda item: found[item])]


def _document_reconcile_spell_list(
    definitions: Sequence[dict[str, Any]],
    source_chunks: Sequence[str],
    rule_set: RuleSet | None,
) -> None:
    """Drop unprinted class spells and add printed known spells the extractor missed."""
    if rule_set is None or not isinstance(definitions, list):
        return
    lookup, canonical, fuzzy, printed = _document_spell_lookup(rule_set, definitions)
    ranks: dict[str, int] = {}
    for feature in rule_set.character.features.values():
        if feature.feature_type == "spell":
            ranks[feature.id] = feature.rank
    for item in definitions:
        if (
            str(item.get("type")) == "feature"
            and str(item.get("feature_type", "")).casefold() == "spell"
        ):
            ident = str(item.get("id") or "").strip()
            rank = item.get("rank")
            if ident and isinstance(rank, int) and not isinstance(rank, bool):
                ranks[ident] = rank
    for template in definitions:
        if (
            str(template.get("type")) != "template"
            or str(template.get("kind", "")).casefold() != "class"
        ):
            continue
        progression = template.get("progression")
        if not isinstance(progression, Mapping):
            continue
        casting = str(
            progression.get("slot_table") or progression.get("casting") or "none"
        ).casefold()
        spell_list = progression.get("spell_list")
        if casting == "none" or not isinstance(spell_list, Mapping):
            continue
        class_name = str(template.get("name") or "").strip()
        segment, bounded = _document_spell_list_text(class_name, source_chunks)
        if not bounded or len(re.sub(r"[^A-Za-z]", "", segment)) < 300:
            continue
        source_ids = _document_source_spell_ids(segment, lookup, fuzzy, printed)
        if len(source_ids) < 4:
            continue
        words = _document_spell_display_words(segment)
        new_map: dict[str, Any] = {}
        changed = False
        for level, raw_spells in spell_list.items():
            level_key = str(level)
            if not isinstance(raw_spells, Sequence) or isinstance(raw_spells, (str, bytes)):
                new_map[level_key] = raw_spells
                continue
            kept: list[str] = []
            for raw_name in raw_spells:
                if not isinstance(raw_name, str) or not raw_name.strip():
                    continue
                name = raw_name.strip()
                ident = _document_resolve_spell_name(name, lookup, fuzzy)
                if _document_spell_text_match(name, words) < 0.66 and (
                    not ident or ident not in source_ids
                ):
                    changed = True
                    continue
                kept.append(name)
            new_map[level_key] = kept
        present_ids: set[str] = set()
        for names in new_map.values():
            if not isinstance(names, list):
                continue
            for raw_name in names:
                ident = _document_resolve_spell_name(str(raw_name), lookup, fuzzy)
                if ident:
                    present_ids.add(ident)
        for ident in sorted(source_ids - present_ids, key=lambda value: canonical.get(value, value)):
            rank = ranks.get(ident)
            name = canonical.get(ident)
            if rank is None or not 0 <= rank <= 9 or not name:
                continue
            bucket = new_map.setdefault(str(rank), [])
            if not isinstance(bucket, list):
                continue
            if name not in bucket:
                bucket.append(name)
                changed = True
        existing_keys = {
            _document_spell_name_key(str(name))
            for names in new_map.values()
            if isinstance(names, list)
            for name in names
        }
        for rank, name in _document_printed_unknown_spells(
            segment, lookup, fuzzy, ranks
        ):
            key = _document_spell_name_key(name)
            if not key or key in existing_keys or not 0 <= rank <= 9:
                continue
            bucket = new_map.setdefault(str(rank), [])
            if not isinstance(bucket, list):
                continue
            bucket.append(name)
            existing_keys.add(key)
            changed = True
        if not changed:
            continue
        for level_key, names in new_map.items():
            if isinstance(names, list):
                new_map[level_key] = sorted(names, key=lambda value: str(value).casefold())
        updated = dict(progression)
        updated["spell_list"] = new_map
        template["progression"] = updated


def _document_complete_feature_texts(
    definitions: Sequence[dict[str, Any]], source_chunks: Sequence[str]
) -> None:
    """Replace truncated or benefit-incomplete feature prose from its unique printed heading."""
    if not isinstance(definitions, list) or not source_chunks:
        return
    joined = "\n".join(source_chunks)
    if not joined.strip():
        return
    truncation = re.compile(
        r"(?i)\bcut off in the (?:excerpt|text)\b|"
        r"\bcontinuation of this feature\b|"
        r"\bprints only the opening\b|"
        r"\bonly the opening (?:line|portion)\b|"
        r"\(see text\)|\bsee text\b|"
        r"\b(?:not|never) (?:fully )?(?:printed|included|shown) in (?:this|the) excerpt\b|"
        r"(?:\.{3,}|\u2026)\s*$|"
        r"\b(?:your|the|a|an|to|of|for|with|and|or|in|on|at|by|as|from)\.\s*$"
    )
    label_pattern = re.compile(
        r"(?<![A-Za-z])([A-Z][A-Za-z'\u2019\-]+(?:\s+[A-Z][A-Za-z'\u2019\-]+){1,3})[:.]\s+"
        r"(?:You|When|While|As|On|The|Each|If|Once|Choose|Make)\b"
    )
    for feature in definitions:
        if str(feature.get("type")) != "feature":
            continue
        feature_type = str(feature.get("feature_type", "")).casefold()
        tag = str(feature.get("tag", "")).strip().casefold()
        if feature_type not in {"trait", "feat"}:
            continue
        if not (tag.startswith("subclass:") or feature_type == "feat"):
            continue
        description = str(feature.get("description") or "")
        if not description.strip():
            continue
        desc_labels = {
            found.group(1).casefold() for found in label_pattern.finditer(description)
        }
        needs_truncation = bool(truncation.search(description))
        if not desc_labels and not needs_truncation:
            continue
        base_name = re.sub(
            r"\s*\([^)]*\)\s*$", "", str(feature.get("name") or "")
        ).strip()
        if not base_name:
            continue
        name_pattern = re.compile(
            re.escape(base_name).replace(r"\ ", r"\s+"), re.IGNORECASE
        )
        headings: list[re.Match[str]] = []
        for found in name_pattern.finditer(joined):
            line_start = joined.rfind("\n", 0, found.start()) + 1
            prefix = joined[line_start : found.start()].strip()
            heading_prefix = bool(
                re.match(
                    r"(?i)^(?:.*\b)?(?:level|leve[lr]|levet)\s*\d{1,2}\s*:?\s*$",
                    prefix,
                )
            )
            if not prefix or heading_prefix:
                line_end = joined.find("\n", found.end())
                rest = joined[found.end() : line_end if line_end >= 0 else len(joined)].strip()
                if not re.match(r"^[A-Z]{3,}\b", rest):
                    headings.append(found)
        if len(headings) != 1:
            continue
        found = headings[0]
        tail = joined[found.end() :]
        level_boundary = re.search(
            r"(?im)^.*?\b(?:level|leve[lr]|levet)\s+\d{1,2}\s*:", tail
        )
        heading_boundary = re.search(
            r"(?m)^.*?[A-Z][A-Z0-9'\u2019\- ]{3,}\s+(?:SPELLS|FEAT)\b", tail
        )
        starts = [
            match.start()
            for match in (level_boundary, heading_boundary)
            if match is not None
        ]
        if not starts or min(starts) > 3500:
            continue
        snippet = tail[: min(starts)].strip()
        lead = re.search(
            r"(?i)(?:you gain the following benefits|dragonmark feat\s*\()", snippet
        )
        if lead is not None and lead.start() <= 160:
            snippet = snippet[lead.start() :]
        if not snippet:
            continue
        source_labels = {
            found.group(1).casefold() for found in label_pattern.finditer(snippet)
        }
        missing_labels = desc_labels and bool(source_labels - desc_labels)
        if not needs_truncation and not missing_labels:
            continue
        if len(re.sub(r"[^A-Za-z]", "", snippet)) <= len(
            re.sub(r"[^A-Za-z]", "", description)
        ):
            continue
        cleaned = _document_clean_feature_description(
            re.sub(r"\s+", " ", snippet), base_name
        )
        if cleaned:
            feature["description"] = cleaned


def _document_finalize_candidates(
    definitions: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Apply deterministic cleanup to prepared definitions just before import."""
    feature_names = [
        str(item.get("name") or "")
        for item in definitions
        if str(item.get("type")) == "feature"
    ]
    result: list[dict[str, Any]] = []
    for item in definitions:
        data = dict(item)
        if str(data.get("type")) == "feature":
            description = data.get("description")
            if isinstance(description, str) and description.strip():
                name = str(data.get("name") or "")
                data["description"] = _document_clean_feature_description(
                    description,
                    name,
                    [candidate for candidate in feature_names if candidate != name],
                )
        result.append(data)
    return result


@dataclass(frozen=True)
class DndDocumentProfile:
    """D&D-specific guidance and normalization for uploaded source documents.

    The document engine is generic; the D&D rule set owns its class-progression schema here
    so the engine only calls the optional profile methods a rule set supplies.
    """

    def glance_guidance(self) -> str:
        return (
            "For a class chapter, choose the excerpts containing the class's trait table, "
            "level features, subclass options, and spell list; classes, species, backgrounds, "
            "subclasses, feats, and traits count as playable character options."
        )

    def extraction_guidance(self) -> str:
        return (
            "SRD 5.2.1 (5E compatible) EXTRACTION WORKFLOW:\n"
            "- A playable class is a `template` with kind `class`, its `progression` object, "
            "and references to its feature definitions. The accepted progression fields, "
            "choices, and meanings are documented inline under `progression` in TEMPLATE GUIDE; "
            "fill the ones the excerpt prints and omit unknown ones.\n"
            "- Extract the level-1 class features (Spellcasting, training, and so on), every "
            "higher-level class feature, and subclass markers/features. Feature tags, ranks, "
            "and training arrays are documented inline under FEATURE GUIDE. Read the Core "
            "Traits table as well as the level features so printed training is not lost. A "
            "subclass feature with the same name as another subclass's feature (such as Tools "
            "of the Trade or Extra Attack) is still its own feature with the subclass tag and "
            "its printed level.\n"
            "- Subclass always-prepared spell tables use `learn_spells_by_level` as documented "
            "inline under FEATURE GUIDE; include every row, not only the level-3 row.\n"
            "- A feature that grants only part of a weapon category (such as Martial Ranged "
            "weapons) uses a property-qualified `weapon_training` entry like "
            "`martial:ammunition`, not the bare category.\n"
            "- A feat that says to choose a cantrip or level 1 spell from a class spell list "
            "uses `picks` with kind `spell`, `grant: learn`, the class in `groups`, "
            "`max_rank: 0` for the cantrip and `min_rank`/`max_rank` 1 with "
            "`always_prepared: true` for the level 1 spell.\n"
            "- When a new spell's stat block is printed, create a `feature` with feature_type "
            "`spell`, id `doc-spell-<name>`, its school as `tag`, and its spell level as `rank`, "
            "so class and subclass spell lists can reference it.\n"
            "- Extract backgrounds completely: template kind `background`, skill choices, saved "
            "skills, tool training on a referenced feature, origin feat or feat pick (list the "
            "feat feature id in the template's `features`), and starting equipment as `grant` "
            "options. Do not return a bare background shell or a feat that is only named "
            "without its description.\n"
            "- Dragonmark and other feats that always prepare spells or teach a named cantrip "
            "use `learn_spells`, `always_prepared: true`, and `free_cast: true` when the text "
            "allows a free cast; put character-level rows in `learn_spells_by_level` and add a "
            "casting-ability option pick when the text says to choose one.\n"
            "- Extract each species trait as its own feature, including Size (a Medium/Small "
            "option pick when the text offers both) and Speed, rather than leaving it only in "
            "the template description.\n"
            "- Output the class template and its features first, before any equipment or "
            "magic-item tables. If an excerpt shows only part of an option, still output the "
            "fields you can read; only the extractor merges same-named template fragments."
        )

    def guide_fields(self, kind: str, fields: Sequence[GuideField]) -> tuple[GuideField, ...]:
        """Annotate generic guide fields with D&D meanings inline in the extraction prompt."""
        overlays = _DND_FIELD_OVERLAYS.get(kind.casefold(), {})
        result: list[GuideField] = []
        for item in fields:
            changes = overlays.get(item.name)
            if changes:
                result.append(replace(item, **changes))
            else:
                result.append(item)
        return tuple(result)

    def normalize_feature(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Infer and clean D&D training arrays and level-keyed spell grants on a feature."""
        feature = dict(data)
        name = str(feature.get("name") or "")
        clean_name = re.sub(
            r"(?i)^\s*level\s+\d{1,2}\s*[:\-–]\s*", "", name
        ).strip()
        if clean_name and clean_name != name:
            feature["name"] = clean_name
            name = clean_name
        description = str(feature.get("description") or "")
        for key, kind, infer in (
            ("armor_training", "armor", _document_armor_training),
            ("weapon_training", "weapon", _document_weapon_training),
            ("tool_training", "tool", _document_tool_training),
        ):
            raw = feature.get(key)
            cleaned = (
                _document_training_list(raw, kind) if raw not in (None, "", [], ()) else []
            )
            inferred = infer(description, name)
            values = list(dict.fromkeys([*cleaned, *inferred]))
            if values:
                feature[key] = values
            else:
                feature.pop(key, None)
        if "spellcasting focus" in description.casefold() and "tools required" in (
            description.casefold()
        ):
            # Spellcasting's focus tools require proficiency; they do not grant it.
            feature.pop("tool_training", None)
        if "tools of the trade" in name.casefold():
            if feature.get("armor_training") and "armor" not in description.casefold():
                feature.pop("armor_training", None)
            if feature.get("weapon_training") and "weapon" not in description.casefold():
                feature.pop("weapon_training", None)
        if "learn_spells" in feature:
            raw = feature.get("learn_spells")
            if isinstance(raw, str):
                spells = [raw.strip()] if raw.strip() else []
            elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                spells = [str(item).strip() for item in raw if str(item).strip()]
            else:
                spells = []
            if spells:
                feature["learn_spells"] = list(dict.fromkeys(spells))
            else:
                feature.pop("learn_spells", None)
        if "learn_spells_by_level" in feature:
            by_level = _document_spells_by_level(feature.get("learn_spells_by_level"))
            if by_level:
                feature["learn_spells_by_level"] = by_level
                feature["always_prepared"] = True
            else:
                feature.pop("learn_spells_by_level", None)
        return feature

    def normalize_candidates(
        self,
        definitions: Sequence[Mapping[str, Any]],
        rule_set: RuleSet | None = None,
    ) -> list[dict[str, Any]]:
        """Complete structured fields from printed prose and remove duplicated starting counts."""
        result = [dict(item) for item in definitions if isinstance(item, Mapping)]
        _document_normalize_skill_tables(result, rule_set)
        _document_normalize_dragonmark_feats(result)
        _document_dedupe_normalized_features(result)
        _document_complete_class_subclasses(result)
        _document_drop_class_duplicate_traits(result)
        _document_infer_subclass_ranks(result)
        _document_complete_backgrounds(result, rule_set)
        _document_complete_feat_prerequisites(result, rule_set)
        spell_entries = _document_spell_references(rule_set, result)
        for item in result:
            if str(item.get("type", "")) == "feature":
                _document_complete_feat_spells(item, spell_entries)
                _document_complete_spell_rows(item, spell_entries)
        by_id = {
            str(item.get("id")): item for item in result if str(item.get("type", "")) == "feature"
        }
        for template in result:
            if str(template.get("type", "")) != "template":
                continue
            if str(template.get("kind", "")).casefold() != "class":
                continue
            counters = template.get("counters")
            if not isinstance(counters, Mapping):
                continue
            counters = dict(counters)
            changed_counters = False
            for ref in template.get("features", []) or []:
                feature_id = (
                    ref
                    if isinstance(ref, str)
                    else ref.get("feature")
                    if isinstance(ref, Mapping)
                    else ""
                )
                feature = by_id.get(str(feature_id))
                if feature is None:
                    continue
                effects = feature.get("effects")
                if not isinstance(effects, list):
                    continue
                kept: list[Any] = []
                changed = False
                for effect in effects:
                    if isinstance(effect, Mapping) and effect.get("op") == "counter":
                        counter = str(effect.get("id") or "")
                        current = counters.get(counter)
                        if (
                            isinstance(current, int)
                            and not isinstance(current, bool)
                            and current > 0
                        ):
                            delta = effect.get("delta")
                            if (
                                isinstance(delta, int)
                                and not isinstance(delta, bool)
                                and delta > current
                            ):
                                counters[counter] = delta
                                changed_counters = True
                            changed = True
                            continue
                    kept.append(effect)
                if changed:
                    if kept:
                        feature["effects"] = kept
                    else:
                        feature.pop("effects", None)
            if changed_counters:
                template["counters"] = counters
        return result

    def complete_from_source(
        self,
        definitions: Sequence[Mapping[str, Any]],
        source_chunks: Sequence[str],
        rule_set: RuleSet | None = None,
    ) -> list[dict[str, Any]]:
        """Add printed subclass features and spell-list entries the extractor missed."""
        items = [dict(item) for item in definitions if isinstance(item, Mapping)]
        _document_reconcile_spell_list(items, source_chunks, rule_set)
        _document_complete_feature_texts(items, source_chunks)
        gaps = _document_subclass_feature_gaps(items, source_chunks)
        if not gaps:
            return items
        existing_ids = {
            str(item.get("id")) for item in items if str(item.get("type")) == "feature"
        }
        existing_keys = {
            (str(item.get("tag", "")).casefold(), _document_feature_name_key(item.get("name")))
            for item in items
            if str(item.get("type")) == "feature"
        }
        additions: list[dict[str, Any]] = []
        for gap in gaps:
            tag = str(gap["tag"])
            name = re.sub(
                r"(?i)^\s*level\s+\d{1,2}\s*[:\-–]\s*", "", str(gap["name"])
            ).strip()
            key = _document_feature_name_key(name)
            if not key or (tag, key) in existing_keys:
                continue
            marker_slug = _slug(str(gap["marker_name"]))
            base = f"doc-feature-{marker_slug}-{_slug(name)}"
            ident = base
            suffix = 2
            while ident in existing_ids:
                ident = f"{base}-{suffix}"
                suffix += 1
            description = _document_feature_text(str(gap["excerpt"]))
            feature: dict[str, Any] = {
                "type": "feature",
                "id": ident,
                "name": _document_title_name(name),
                "feature_type": "trait",
                "tag": tag,
                "rank": int(gap["level"]),
                "description": description,
            }
            if "extra attack" in key:
                if re.search(r"(?i)\b(?:three|3)\s+times", description):
                    feature["attacks_per_turn"] = 3
                elif re.search(r"(?i)\b(?:twice|two times|2 times)", description):
                    feature["attacks_per_turn"] = 2
            feature = self.normalize_feature(feature)
            additions.append(feature)
            existing_ids.add(ident)
            existing_keys.add((tag, key))
        return items + additions

    def review_candidates(
        self,
        definitions: Sequence[Mapping[str, Any]],
        source_by_name: Mapping[str, str] | None = None,
        source_chunks: Sequence[str] = (),
        rule_set: RuleSet | None = None,
    ) -> list[dict[str, Any]]:
        """Find printed D&D details that sit in prose but are missing from structured fields."""
        items = [dict(item) for item in definitions if isinstance(item, Mapping)]
        features = {
            str(item.get("id")): item for item in items if str(item.get("type", "")) == "feature"
        }
        sources = source_by_name or {}
        joined_source = "\n".join(source_chunks)
        issues: list[dict[str, Any]] = []

        def add(
            definition: Mapping[str, Any],
            problem: str,
            topic: str,
            excerpt: str = "",
        ) -> None:
            ident = str(definition.get("id") or definition.get("name") or "")
            problem_text = f"[{topic}] {problem}"
            if any(
                item["problem"] == problem_text
                and str(item["definition"].get("id") or item["definition"].get("name") or "")
                == ident
                for item in issues
            ):
                return
            issue: dict[str, Any] = {"definition": dict(definition), "problem": problem_text}
            if excerpt.strip():
                issue["excerpt"] = excerpt.strip()
            issues.append(issue)

        def snippet(texts: Sequence[str], keyword: str) -> str:
            for unit in texts:
                lower = unit.casefold()
                at = lower.find(keyword)
                if at >= 0:
                    return " ".join(unit[max(0, at - 160) : at + 340].split())
            return ""

        def spell_list_source(class_name: str) -> str:
            return _document_spell_list_text(class_name, source_chunks)[0]

        class_templates = [
            item
            for item in items
            if str(item.get("type", "")) == "template"
            and str(item.get("kind", "")).casefold() == "class"
        ]
        single_class = len(class_templates) == 1
        for template in class_templates:
            refs: list[dict[str, Any]] = []
            for ref in template.get("features", []) or []:
                feature_id = (
                    ref
                    if isinstance(ref, str)
                    else ref.get("feature")
                    if isinstance(ref, Mapping)
                    else ""
                )
                feature = features.get(str(feature_id))
                if feature is not None:
                    refs.append(feature)
            texts = [
                f"{template.get('name', '')} {template.get('description', '')}",
                *[
                    f"{feature.get('name', '')} {feature.get('description', '')}"
                    for feature in refs
                ],
            ]
            lowered = tuple(text.casefold() for text in texts)
            source_texts: list[str] = []
            for related in (template, *refs):
                related_name = str(related.get("name") or "").strip()
                source_text = sources.get(name_key(related_name), "") if related_name else ""
                if source_text and source_text not in source_texts:
                    source_texts.append(source_text)

            def mentioned(noun: str, units: tuple[str, ...] = lowered) -> bool:
                return any(
                    noun in unit and ("train" in unit or "proficien" in unit) for unit in units
                )

            def source_training_match(
                noun: str, units: tuple[str, ...] = tuple(source_texts)
            ) -> tuple[str, int, int] | None:
                pattern = re.compile(rf"\b{re.escape(noun)}s?\b")
                for unit in units:
                    lower = unit.casefold()
                    for match in pattern.finditer(lower):
                        window = lower[max(0, match.start() - 140) : match.end() + 140]
                        if "train" in window or "proficien" in window:
                            return unit, match.start(), match.end()
                return None

            def source_mentioned(noun: str) -> bool:
                return source_training_match(noun) is not None

            def training_context(noun: str, units: tuple[str, ...] = tuple(texts)) -> str:
                found = source_training_match(noun)
                if found is not None:
                    unit, start, end = found
                    return " ".join(unit[max(0, start - 160) : end + 340].split())
                return snippet(units, noun)

            def training_source_excerpt(noun: str) -> str:
                found = source_training_match(noun)
                if found is None:
                    return ""
                unit, start, end = found
                return unit[max(0, start - 300) : end + 1000].strip()

            training_target = next(
                (
                    feature
                    for feature in refs
                    if "train" in str(feature.get("name", "")).casefold()
                    or "proficien" in str(feature.get("name", "")).casefold()
                ),
                template,
            )
            if not any(feature.get("armor_training") for feature in refs) and (
                mentioned("armor") or source_mentioned("armor")
            ):
                add(
                    training_target,
                    "Class text mentions armor training but no class feature has an "
                    "`armor_training` array. Return the corrected class training feature "
                    "(and the class template if its feature list needs it) with lowercase "
                    "`armor_training` values from light, medium, heavy, shield. Printed text: "
                    + training_context("armor"),
                    "training",
                    training_source_excerpt("armor"),
                )
            if not any(feature.get("weapon_training") for feature in refs) and (
                mentioned("weapon") or source_mentioned("weapon")
            ):
                add(
                    training_target,
                    "Class text mentions weapon proficiency or training but no class feature has "
                    "a `weapon_training` array. Return the corrected class training feature "
                    "(and the class template if its feature list needs it) with lowercase "
                    "`weapon_training` values simple and/or martial. Printed text: "
                    + training_context("weapon"),
                    "training",
                    training_source_excerpt("weapon"),
                )
            if not any(feature.get("tool_training") for feature in refs) and (
                mentioned("tool") or source_mentioned("tool")
            ):
                add(
                    training_target,
                    "Class text mentions tool proficiency or training but no class feature has "
                    "a `tool_training` array. Return the corrected class training feature "
                    "(and the class template if its feature list needs it) with the printed "
                    "tool names in `tool_training`. Printed text: " + training_context("tool"),
                    "training",
                    training_source_excerpt("tool"),
                )

            progression = template.get("progression")
            if isinstance(progression, Mapping):
                casting = str(
                    progression.get("slot_table") or progression.get("casting") or "none"
                ).casefold()
                spell_list = progression.get("spell_list")
                if casting != "none" and (
                    not isinstance(spell_list, Mapping)
                    or not any(
                        isinstance(spells, Sequence)
                        and not isinstance(spells, (str, bytes))
                        and spells
                        for spells in spell_list.values()
                    )
                ):
                    add(
                        template,
                        "Class casting is "
                        f"`{casting}` but progression.spell_list is missing or empty. Read "
                        "every printed spell-level heading in the source excerpt (levels 0-9, "
                        "including two-column layouts and non-SRD spells) and return the "
                        "complete corrected class template with progression.spell_list "
                        'mapping level strings to spell names (e.g. {"0": ["Acid Splash"], '
                        '"1": ["Cure Wounds", "Grease"]}).',
                        "spell-list",
                        spell_list_source(str(template.get("name") or "")),
                    )
                elif casting != "none" and isinstance(spell_list, Mapping):
                    numeric_levels = sorted(
                        {
                            int(text_level)
                            for raw_level in spell_list
                            if (text_level := str(raw_level).strip()).isdigit()
                            and 0 <= int(text_level) <= 9
                        }
                    )
                    if numeric_levels:
                        missing_levels = [
                            level
                            for level in range(numeric_levels[0], numeric_levels[-1] + 1)
                            if level not in numeric_levels
                        ]
                        if missing_levels:
                            missing_text = ", ".join(str(level) for level in missing_levels)
                            add(
                                template,
                                "progression.spell_list skips printed spell level(s) "
                                f"{missing_text}; present levels are "
                                f"{', '.join(str(level) for level in numeric_levels)}. "
                                "Read the printed spell list and return the complete "
                                "corrected class template with every printed spell level "
                                "filled in progression.spell_list, including the skipped "
                                "level(s) even when the source uses two columns or "
                                "interleaves headings.",
                                "spell-list",
                                spell_list_source(str(template.get("name") or "")),
                            )
                marker_ids = [
                    str(feature.get("id"))
                    for feature in features.values()
                    if str(feature.get("tag", "")).strip().casefold() == "subclass"
                    and not name_key(str(feature.get("name", ""))).endswith(" subclass")
                    and (
                        single_class
                        or name_key(str(template.get("name", "")))
                        in name_key(f"{feature.get('name', '')} {feature.get('description', '')}")
                    )
                ]
                listed_subclasses = progression.get("subclasses")
                if marker_ids and (
                    not isinstance(listed_subclasses, Sequence)
                    or isinstance(listed_subclasses, (str, bytes))
                    or not listed_subclasses
                ):
                    add(
                        template,
                        "Class has subclass marker features but progression.subclasses is "
                        "empty. Return the complete corrected class template with "
                        f"progression.subclasses set to: {json.dumps(marker_ids)}.",
                        "subclass-list",
                    )

        subclass_features = [
            feature
            for feature in features.values()
            if str(feature.get("tag", "")).strip().casefold().startswith("subclass")
        ]
        for feature in subclass_features:
            text = f"{feature.get('name', '')} {feature.get('description', '')}"
            if not _always_prepared_text(text):
                continue
            tag = str(feature.get("tag", "")).strip().casefold()
            suffix = tag.split(":", 1)[1].strip() if ":" in tag else ""
            wanted = _slug(suffix or str(feature.get("name", "")))
            related = [feature]
            for other in features.values():
                if other is feature:
                    continue
                other_tag = str(other.get("tag", "")).strip().casefold()
                other_name = _slug(str(other.get("name", "")))
                if other_tag == tag and tag and tag != "subclass":
                    related.append(other)
                elif other_tag.startswith("subclass:"):
                    other_suffix = other_tag.split(":", 1)[1].strip()
                    matches_group = _slug(other_suffix) == wanted
                    matches_marker = tag == "subclass" and _slug(other_suffix) == _slug(
                        str(feature.get("name", ""))
                    )
                    if matches_group or matches_marker:
                        related.append(other)
                elif other_tag == "subclass" and (
                    (suffix and other_name == _slug(suffix))
                    or (tag == "subclass" and other_name == wanted)
                ):
                    related.append(other)
            if any(
                other.get("learn_spells_by_level")
                or (other.get("always_prepared") and other.get("learn_spells"))
                for other in related
            ):
                continue
            add(
                feature,
                "Subclass text describes an always-prepared spell table but the subclass "
                "feature has no structured spell grant. Add `learn_spells_by_level` mapping "
                'class level strings to spell names (for example {"3": ["Magic Missile", '
                '"Thunderwave"], "5": [...]}) and `always_prepared: true` to this feature (or '
                "its subclass marker), and create `doc-spell-...` definitions for any new "
                "spells whose stat blocks are printed. Printed text: " + snippet([text], "spell"),
                "subclass-spells",
            )
        subclass_markers = [
            feature
            for feature in features.values()
            if str(feature.get("tag", "")).strip().casefold() == "subclass"
            and not name_key(str(feature.get("name", ""))).endswith(" subclass")
        ]
        if subclass_markers and source_chunks:
            heading_pattern = re.compile(
                r"(?i:\b(?:level|leve[lr]|levet)\s+(\d{1,2})\s*:?\s*)"
                r"([A-Z][A-Za-z'’\- ]{2,40})"
            )
            school_words = {
                "abjuration",
                "conjuration",
                "divination",
                "enchantment",
                "evocation",
                "illusion",
                "necromancy",
                "transmutation",
            }
            tag_features_by_marker: dict[int, list[dict[str, Any]]] = {}
            existing_keys_by_marker: dict[int, set[str]] = {}
            marker_patterns: dict[int, re.Pattern[str]] = {}
            for marker in subclass_markers:
                marker_name = str(marker.get("name") or "").strip()
                marker_slug = _slug(marker_name)
                marker_patterns[id(marker)] = re.compile(
                    re.escape(marker_name).replace(r"\ ", r"\s+"), re.IGNORECASE
                )
                tag_features = [
                    feature
                    for feature in features.values()
                    if str(feature.get("tag", "")).strip().casefold().startswith("subclass:")
                    and _slug(str(feature.get("tag", "")).split(":", 1)[1]) == marker_slug
                ]
                tag_features_by_marker[id(marker)] = tag_features
                existing_keys_by_marker[id(marker)] = {
                    _document_feature_name_key(feature.get("name"))
                    for feature in tag_features
                    if str(feature.get("name") or "").strip()
                }

            def marker_anchors(marker: Mapping[str, Any], chunk: str) -> list[int]:
                pattern = marker_patterns[id(marker)]
                matches = list(pattern.finditer(chunk))
                name_positions = [found.start() for found in matches]
                anchors: list[int] = []
                description = str(marker.get("description") or "")
                description = re.sub(
                    r"(?i)^artificer subclass:\s*[^.]*\.\s*", "", description
                )
                for sentence in re.split(r"[.\n]", description):
                    words = sentence.strip(" .,;:\t").split()
                    if len(words) < 3:
                        continue
                    phrase = " ".join(words[:8])
                    found = re.search(
                        re.escape(phrase).replace(r"\ ", r"\s+"), chunk, re.IGNORECASE
                    )
                    if found is None:
                        continue
                    nearby = [
                        position
                        for position in name_positions
                        if abs(position - found.start()) < 400
                    ]
                    if nearby:
                        anchors.append(
                            min(nearby, key=lambda position: abs(position - found.start()))
                        )
                if anchors:
                    return sorted(set(anchors))

                def heading_like(found: re.Match[str]) -> bool:
                    line_end = chunk.find("\n", found.end())
                    rest = chunk[
                        found.end() : line_end if line_end >= 0 else len(chunk)
                    ].strip()
                    if rest and (rest[0].islower() or rest[0] in ",.;:)]}"):
                        return False
                    return not re.match(r"(?i)^subclass(?:es)?\b", rest)

                standalone = [
                    found.start()
                    for found in matches
                    if (found.start() == 0 or chunk[found.start() - 1] == "\n")
                    and heading_like(found)
                ]
                return standalone or [found.start() for found in matches if heading_like(found)]

            missing_by_marker: dict[int, dict[str, tuple[str, str]]] = {
                id(marker): {} for marker in subclass_markers
            }
            for chunk in source_chunks:
                anchors: list[tuple[int, dict[str, Any]]] = []
                for marker in subclass_markers:
                    for position in marker_anchors(marker, chunk):
                        anchors.append((position, marker))
                if not anchors:
                    continue
                anchors.sort(key=lambda entry: entry[0])
                for match in heading_pattern.finditer(chunk):
                    preceding = [entry for entry in anchors if entry[0] <= match.start()]
                    if not preceding:
                        continue
                    anchor_position, anchor_marker = preceding[-1]
                    if match.start() - anchor_position > 8000:
                        continue
                    level = int(match.group(1))
                    if not 1 <= level <= 20:
                        continue
                    display_name = re.sub(
                        r"(?<=[A-Z])(?=[A-Z][a-z])", " ", match.group(2)
                    ).strip()
                    key = _document_word_key(display_name)
                    if (
                        not key
                        or key in school_words
                        or "artificer spell" in key
                        or "spell list" in key
                    ):
                        continue
                    existing_keys = existing_keys_by_marker[id(anchor_marker)]
                    matched_existing = any(
                        existing == key
                        or key.startswith(existing + " ")
                        or existing.startswith(key + " ")
                        or SequenceMatcher(None, existing, key).ratio() >= 0.84
                        for existing in existing_keys
                    )
                    if matched_existing:
                        continue
                    missing = missing_by_marker[id(anchor_marker)]
                    overlapping = next(
                        (
                            other
                            for other in missing
                            if key.startswith(other + " ") or other.startswith(key + " ")
                        ),
                        "",
                    )
                    if overlapping:
                        if len(key) >= len(overlapping):
                            continue
                        missing.pop(overlapping)
                    excerpt = chunk[
                        max(0, match.start() - 140) : min(len(chunk), match.end() + 1600)
                    ].strip()
                    missing[key] = (f"Level {level}: {display_name}", excerpt)
            rank_sets = {
                id(marker): {
                    rank
                    for feature in tag_features_by_marker[id(marker)]
                    if (rank := _positive_rank(feature.get("rank")))
                }
                for marker in subclass_markers
            }
            if len(subclass_markers) >= 2:
                rank_counts: dict[int, int] = {}
                for ranks in rank_sets.values():
                    for rank in ranks:
                        rank_counts[rank] = rank_counts.get(rank, 0) + 1
                standard_ranks = {
                    rank
                    for rank, count in rank_counts.items()
                    if count >= max(2, len(subclass_markers) // 2 + 1)
                }
                for marker in subclass_markers:
                    missing_ranks = sorted(standard_ranks - rank_sets[id(marker)])
                    if not missing_ranks:
                        continue
                    marker_name = str(marker.get("name") or "").strip()
                    marker_tag = f"subclass:{_slug(marker_name)}"
                    excerpt = ""
                    for chunk in source_chunks:
                        anchors = marker_anchors(marker, chunk)
                        if anchors:
                            excerpt = chunk[anchors[0] : anchors[0] + 6000].strip()
                            break
                    if not excerpt:
                        continue
                    levels = ", ".join(str(rank) for rank in missing_ranks)
                    add(
                        marker,
                        f"Subclass {marker_name} has no extracted feature at level(s) "
                        f"{levels} while the other subclasses have one; the printed heading "
                        "may be missing or OCR'd. Read the source excerpt and return the "
                        f"missing subclass feature(s) from the printed text tagged {marker_tag} "
                        "with the matching rank and full description.",
                        "subclass-features",
                        excerpt,
                    )
            for marker in subclass_markers:
                marker_name = str(marker.get("name") or "").strip()
                marker_slug = _slug(marker_name)
                marker_tag = f"subclass:{marker_slug}"
                tag_features = tag_features_by_marker[id(marker)]
                missing = missing_by_marker[id(marker)]
                tool_excerpt = ""
                for chunk in source_chunks:
                    for anchor_position in marker_anchors(marker, chunk):
                        window = chunk[anchor_position : anchor_position + 2600]
                        if re.search(r"(?i)\btool proficienc", window) and (
                            _DND_TOOL_PATTERN.search(window)
                        ):
                            tool_excerpt = chunk[
                                max(0, anchor_position - 160) : min(
                                    len(chunk), anchor_position + 2200
                                )
                            ].strip()
                            break
                    if tool_excerpt:
                        break
                has_tool_feature = any(
                    feature.get("tool_training")
                    or "tool" in _document_word_key(str(feature.get("name") or ""))
                    for feature in tag_features
                )
                if (
                    tool_excerpt
                    and not has_tool_feature
                    and not any("tool" in key for key in missing)
                ):
                    missing["tools of the trade"] = (
                        "Level 3: Tools of the Trade",
                        tool_excerpt,
                    )
                for label, excerpt in missing.values():
                    add(
                        marker,
                        f"Source prints {label} for {marker_name}, but no extracted feature "
                        f"tagged {marker_tag} matches it. Return the missing subclass feature "
                        "definition(s) with the printed description, structured training "
                        f"fields, rank matching the printed level, and tag {marker_tag}.",
                        "subclass-features",
                        excerpt,
                    )
                for feature in tag_features:
                    feature_name = str(feature.get("name") or "")
                    if "tool" not in _document_word_key(feature_name):
                        continue
                    if feature.get("tool_training") or not tool_excerpt:
                        continue
                    add(
                        feature,
                        f"Subclass feature {feature_name!r} grants tool proficiencies in the "
                        f"printed {marker_name} text but has no `tool_training` (and its "
                        "description may belong to another feature). Return the corrected "
                        "feature with the printed description and the printed tool names in "
                        "`tool_training`, plus any armor or weapon training the text grants.",
                        "subclass-tools",
                        tool_excerpt,
                    )
        for template in items:
            if (
                str(template.get("type", "")) != "template"
                or str(template.get("kind", "")).casefold() != "background"
            ):
                continue
            description = str(template.get("description") or "")
            name = str(template.get("name") or "")
            source_excerpt = sources.get(name_key(name), "") if name else ""
            if not source_excerpt:
                source_excerpt = _document_source_window(
                    name, source_chunks, prefer=r"ability scores|skill proficiencies"
                )
            refs = template.get("features") if isinstance(template.get("features"), list) else []
            ref_ids = [
                str(
                    ref
                    if isinstance(ref, str)
                    else ref.get("feature")
                    if isinstance(ref, Mapping)
                    else ""
                )
                for ref in refs
            ]
            ref_names = {
                _document_word_key(str((features.get(ref_id) or {}).get("name") or ""))
                for ref_id in ref_ids
            }
            ref_id_keys = {_document_word_key(ref_id.replace("-", " ")) for ref_id in ref_ids}
            feat_name = _document_background_feat_name(
                _document_labeled_value(description, "Feat")
            )
            if feat_name:
                feat_key = _document_word_key(feat_name)
                linked = feat_key in ref_names or any(
                    all(part in ref_key for part in feat_key.split())
                    for ref_key in ref_id_keys
                )
                if not linked:
                    add(
                        template,
                        f"Background prints the feat {feat_name!r} but its `features` does not "
                        "grant that feat. Add the feat feature id to the background template's "
                        "`features` (and include the feat definition when it is not already "
                        "extracted). Printed text: "
                        + snippet([description, source_excerpt], "Feat"),
                        "background",
                        source_excerpt,
                    )
            if not (
                template.get("skills") or template.get("skill_picks")
            ) and re.search(r"Skill Proficienc", description, re.IGNORECASE):
                add(
                    template,
                    "Background prints skill proficiencies but has no `skills` map or "
                    "`skill_picks`. Return the complete background with its trained skills. "
                    "Printed text: " + snippet([description, source_excerpt], "Skill Proficienc"),
                    "background",
                    source_excerpt,
                )
            if not _document_grant_present(template.get("grant")) and re.search(
                r"\bEquipment\s*:", description, re.IGNORECASE
            ):
                add(
                    template,
                    "Background prints starting equipment but has no `grant` options. Return "
                    "the complete background with `grant.options` for each lettered kit "
                    "(items, worn armor in `equip`, and money in `silver`; 1 GP = 10 silver). "
                    "Printed text: " + snippet([description, source_excerpt], "Equipment"),
                    "background",
                    source_excerpt,
                )
            has_scores = any(
                any(
                    isinstance(pick, Mapping) and str(pick.get("kind", "")).casefold() == "stat"
                    for pick in (features.get(ref_id) or {}).get("picks") or []
                )
                for ref_id in ref_ids
            )
            source_has_scores = bool(
                re.search(r"Ability Scores\s*:", source_excerpt, re.IGNORECASE)
            )
            if not has_scores and source_has_scores and (
                "Ability Scores" in description or "do not appear in this excerpt" in description
            ):
                add(
                    template,
                    "Background is missing its ability score feature. Return the complete "
                    'background with a feature whose `picks` use kind `stat`, grant `score`, '
                    "amount 1, count 3, max_value 20, allowed ability ids in `choices`, and "
                    "patterns `[[1, 1, 1], [2, 1]]`. Printed text: "
                    + snippet([description, source_excerpt], "Ability Scores"),
                    "background",
                    source_excerpt,
                )
            if "do not appear in this excerpt" in description.casefold():
                add(
                    template,
                    "Background description says its mechanics were not in the excerpt. "
                    "Return the complete background from the source excerpt (ability scores, "
                    "feat, skills, tool proficiency, and equipment).",
                    "background",
                    source_excerpt,
                )
        def feature_source_excerpt(feature_name: str) -> str:
            feature_name = (
                re.sub(r"\s*\([^)]*\)\s*$", "", feature_name).strip() or feature_name
            )
            excerpt = _document_feature_prose_window(
                feature_name, [joined_source] if joined_source else [], after=2400
            )
            if excerpt:
                target = re.search(
                    re.escape(feature_name).replace(r"\ ", r"\s+"), excerpt, re.IGNORECASE
                )
                if target is not None:
                    tail = excerpt[target.end() :]
                    next_heading = re.search(
                        r"(?im)^.*?\b(?:level|leve[lr]|levet)\s+\d{1,2}\s*:\s*.+$", tail
                    )
                    if next_heading is not None:
                        excerpt = excerpt[: target.end() + next_heading.start()].strip()
            if not excerpt:
                excerpt = _document_source_window(
                    feature_name, [joined_source] if joined_source else [], after=2200
                )
            if not excerpt:
                excerpt = sources.get(name_key(feature_name), "")
            return excerpt

        placeholder = re.compile(
            r"(?i)\bas detailed in\b[^.]{0,80}\bclass description\b|"
            r"\byou gain (?:the )?[^.]{1,80} feature at [a-z ]*level \d+"
        )
        truncation = re.compile(
            r"(?i)\bcut off in the (?:excerpt|text)\b|"
            r"\bcontinuation of this feature\b|"
            r"\bprints only the opening\b|"
            r"\bonly the opening (?:line|portion)\b|"
            r"\(see text\)|\bsee text\b|"
            r"\b(?:not|never) (?:fully )?(?:printed|included|shown) in (?:this|the) excerpt\b|"
            r"(?:\.{3,}|\u2026)\s*$|"
            r"\b(?:your|the|a|an|to|of|for|with|and|or|in|on|at|by|as|from)\.\s*$"
        )
        for feature in features.values():
            description = str(feature.get("description") or "")
            is_placeholder = len(description) <= 400 and bool(placeholder.search(description))
            is_truncated = bool(truncation.search(description))
            if not (is_placeholder or is_truncated):
                continue
            name = str(feature.get("name") or "")
            excerpt = feature_source_excerpt(name)
            if not excerpt:
                continue
            if is_truncated and len(re.sub(r"[^A-Za-z]", "", excerpt)) <= len(
                re.sub(r"[^A-Za-z]", "", description)
            ):
                continue
            add(
                feature,
                "Feature description is a placeholder or truncated copy of the printed feature. "
                "Return the complete printed feature description from the source excerpt and keep "
                "its tag, rank, and structured fields.",
                "feature-text",
                excerpt,
            )
        for feature in features.values():
            description = str(feature.get("description") or "")
            match = _STATBLOCK_HEADING.search(description)
            if match is None:
                continue
            creature_key = _document_word_key(match.group(1))
            name = str(feature.get("name") or "")
            name_key_value = _document_word_key(name)
            if creature_key and name_key_value and (
                creature_key == name_key_value
                or SequenceMatcher(None, creature_key, name_key_value).ratio() >= 0.8
            ):
                continue
            owner = next(
                (
                    other
                    for other in features.values()
                    if other is not feature
                    and _document_word_key(other.get("name"))
                    and (
                        _document_word_key(other.get("name")) == creature_key
                        or SequenceMatcher(
                            None, _document_word_key(other.get("name")), creature_key
                        ).ratio()
                        >= 0.85
                    )
                ),
                None,
            )
            if owner is None:
                continue
            excerpt = ""
            statblock_pattern = re.compile(
                re.escape(match.group(0)).replace(r"\ ", r"\s+"), re.IGNORECASE
            )
            name_pattern = re.compile(
                re.escape(name).replace(r"\ ", r"\s+"), re.IGNORECASE
            )
            for chunk in source_chunks:
                for found in name_pattern.finditer(chunk):
                    tail = chunk[found.start() : found.start() + 3200]
                    if statblock_pattern.search(tail):
                        excerpt = chunk[
                            max(0, found.start() - 120) : min(
                                len(chunk), found.start() + 1800
                            )
                        ].strip()
                        break
                if excerpt:
                    break
            add(
                feature,
                f"Feature description includes an appended creature stat block "
                f"({match.group(1).strip()}) that belongs to {owner.get('name')!r}. Return this "
                "feature's own printed text from the source excerpt without the stat block.",
                "feature-text",
                excerpt,
            )
        benefit_label = re.compile(
            r"(?<![A-Za-z])([A-Z][A-Za-z'\u2019\-]+(?:\s+[A-Z][A-Za-z'\u2019\-]+){1,3})[:.]\s+"
            r"(?:You|When|While|As|On|The|Each|If|Once|Choose|Make)\b"
        )
        for feature in features.values():
            tag = str(feature.get("tag", "")).strip().casefold()
            if not tag.startswith("subclass:"):
                continue
            feature_id = str(feature.get("id") or "")
            if feature_id and any(
                issue["problem"].startswith("[feature-text]")
                and str(issue["definition"].get("id") or "") == feature_id
                for issue in issues
            ):
                continue
            description = str(feature.get("description") or "")
            desc_keys = {
                found.group(1).casefold() for found in benefit_label.finditer(description)
            }
            if not desc_keys:
                continue
            base_name = (
                re.sub(r"\s*\([^)]*\)\s*$", "", str(feature.get("name") or "")).strip()
            )
            if not base_name:
                continue
            name_pattern = re.compile(
                re.escape(base_name).replace(r"\ ", r"\s+"), re.IGNORECASE
            )
            headings: list[re.Match[str]] = []
            for found in name_pattern.finditer(joined_source):
                line_start = joined_source.rfind("\n", 0, found.start()) + 1
                line_end = joined_source.find("\n", found.end())
                line = joined_source[
                    line_start : line_end if line_end >= 0 else len(joined_source)
                ]
                prefix = joined_source[line_start : found.start()].strip()
                heading_prefix = bool(
                    re.match(
                        r"(?i)^(?:.*\b)?(?:level|leve[lr]|levet)\s*\d{1,2}\s*:?\s*$",
                        prefix,
                    )
                )
                if not prefix or heading_prefix or ":" in line:
                    rest = joined_source[
                        found.end() : line_end if line_end >= 0 else len(joined_source)
                    ].strip()
                    if not re.match(r"^[A-Z]{3,}\b", rest):
                        headings.append(found)
            if len(headings) != 1:
                continue
            found = headings[0]
            line_start = joined_source.rfind("\n", 0, found.start()) + 1
            next_heading = re.search(
                r"(?im)^.*?\b(?:level|leve[lr]|levet)\s+\d{1,2}\s*:\s*.+$",
                joined_source[found.end() :],
            )
            if next_heading is None or next_heading.start() > 3000:
                continue
            excerpt = joined_source[
                max(0, line_start - 40) : found.end() + next_heading.start()
            ].strip()
            source_labels: dict[str, str] = {}
            for label in benefit_label.finditer(excerpt):
                source_labels.setdefault(label.group(1).casefold(), label.group(1))
            missing_labels = [
                original
                for key, original in source_labels.items()
                if key not in desc_keys
            ]
            if not missing_labels:
                continue
            add(
                feature,
                "Feature description omits printed benefit(s) "
                + ", ".join(repr(label) for label in missing_labels)
                + ". Return the complete printed feature description from the source "
                "excerpt and keep its tag, rank, and structured fields.",
                "feature-text",
                excerpt,
            )
        for feature in features.values():
            if str(feature.get("feature_type", "")).casefold() != "feat":
                continue
            description = str(feature.get("description") or "")
            if not re.search(
                r"(?i)always (?:have|has) [^.]{0,160}prepared|know the [^.]{0,80}cantrip",
                description,
            ):
                continue
            if feature.get("learn_spells") or feature.get("learn_spells_by_level"):
                continue
            if "of your choice" in description.casefold():
                continue
            name = str(feature.get("name") or "")
            excerpt = sources.get(name_key(name), "") if name else ""
            if not excerpt:
                excerpt = _document_source_window(name, source_chunks)
            add(
                feature,
                "Feat grants spells in its text but has no structured spell grant. Add "
                "`learn_spells` with the printed spell names (and `always_prepared: true`, "
                "`free_cast: true` when it allows a free cast) or `learn_spells_by_level` for "
                "character-level rows; include a casting-ability option pick when the text "
                "says to choose one.",
                "feat-spells",
                excerpt,
            )
        return issues

    def finalize_candidates(
        self, definitions: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """Clean OCR artifacts and placeholder notes before the options are imported."""
        return _document_finalize_candidates(definitions)

    def normalize_template(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Fill a class template's level-1 counters from its extracted progression."""
        template = dict(data)
        if str(template.get("kind", "")).casefold() != "class":
            return template
        progression = template.get("progression")
        if not isinstance(progression, Mapping):
            return template
        raw_counters = template.get("counters")
        counters = dict(raw_counters) if isinstance(raw_counters, Mapping) else {}
        casting = str(
            progression.get("slot_table") or progression.get("casting") or "none"
        ).casefold()
        expected_slots = 2 if casting in ("full", "half") else 1 if casting == "pact" else 0
        current_slots = counters.get("slot_1", 0)
        if expected_slots and (
            not isinstance(current_slots, int)
            or isinstance(current_slots, bool)
            or current_slots < expected_slots
        ):
            counters["slot_1"] = expected_slots
        for counter, key in (("cantrip_picks", "cantrips"), ("spell_picks", "spells")):
            values = progression.get(key)
            if not isinstance(values, Sequence) or isinstance(values, (str, bytes)) or not values:
                continue
            first = values[0]
            if isinstance(first, int) and not isinstance(first, bool) and first > 0:
                current = counters.get(counter, 0)
                if not isinstance(current, int) or isinstance(current, bool) or current < first:
                    counters[counter] = first
        resources = progression.get("resources")
        if isinstance(resources, Mapping):
            for counter, values in resources.items():
                if (
                    not isinstance(values, Sequence)
                    or isinstance(values, (str, bytes))
                    or not values
                ):
                    continue
                first = values[0]
                if isinstance(first, int) and not isinstance(first, bool) and first > 0:
                    current = counters.get(str(counter), 0)
                    if not isinstance(current, int) or isinstance(current, bool) or current < first:
                        counters[str(counter)] = first
        if counters:
            template["counters"] = counters
        return template

    def normalize_progression(self, value: object, description: str = "") -> dict[str, Any]:
        """Normalize the easy-to-mangle core fields on an extracted D&D class progression."""
        progression = dict(value) if isinstance(value, Mapping) else {}
        saves = _document_saving_stats(progression.get("saves"), description)
        if len(saves) >= 2:
            progression["saves"] = saves[:2]
        else:
            progression.pop("saves", None)
        _document_hit_die(progression, description)
        casting = _decimal_text(progression.get("casting"), CASTING_KINDS)
        if casting:
            progression["casting"] = casting
        else:
            progression.pop("casting", None)
        slot_table = _decimal_text(progression.get("slot_table"), CASTING_KINDS)
        if slot_table:
            progression["slot_table"] = slot_table
        else:
            progression.pop("slot_table", None)
        if progression.get("slot_table") is None and progression.get("casting"):
            progression["slot_table"] = progression["casting"]
        if progression.get("casting") is None and progression.get("slot_table"):
            progression["casting"] = progression["slot_table"]
        if (
            progression.get("slot_table")
            and progression.get("casting")
            and ((progression["casting"] == "none") != (progression["slot_table"] == "none"))
        ):
            progression["casting"] = progression["slot_table"]
        return progression

    def merge_progression(
        self, existing: Mapping[str, Any], incoming: Mapping[str, Any]
    ) -> dict[str, Any]:
        return _merge_document_progression(existing, incoming)

    def keep_template_table(self, kind: str, table_id: str = "") -> bool:
        """D&D class tables are reference material, not required character-creation fields."""
        del table_id
        return kind.casefold() != "class"

    def default_skill_pick_id(self) -> str:
        return "class_skills"


def configure_document_profile(
    data: Mapping[str, Any], character: CharacterSpec, label: str
) -> DndDocumentProfile:
    """Rule-data configurator for the D&D document extraction profile."""
    del character
    expected = {"type", "id", "python_module", "configure"}
    unknown = sorted(set(data) - expected)
    missing = sorted(expected - set(data))
    if unknown:
        raise ContentError(f"{label}: unexpected fields {', '.join(unknown)}")
    if missing:
        raise ContentError(f"{label}: missing fields {', '.join(missing)}")
    if data["type"] != "rule_data" or data["id"] != "document_profile":
        raise ContentError(f"{label}: must be rule_data 'document_profile'")
    if data["python_module"] != "dnd_srd_2024" or data["configure"] != "configure_document_profile":
        raise ContentError(f"{label}: must use dnd_srd_2024.configure_document_profile")
    return DndDocumentProfile()


def parse_progression(data: Mapping[str, Any], label: str = "progression") -> DndProgression:
    """Parse and check the progression mapping. Pure: no file access and no global state."""
    if not isinstance(data, Mapping):
        raise ContentError(f"{label}: must be an object")
    expected = {
        "type",
        "id",
        "python_module",
        "configure",
        "max_level",
        "xp",
        "classes",
        "subclasses",
        "spell_lists",
        "slots",
        "pact_slots",
    }
    unknown = sorted(set(data) - expected)
    missing = sorted(expected - set(data))
    if unknown:
        raise ContentError(f"{label}: unexpected fields {', '.join(unknown)}")
    if missing:
        raise ContentError(f"{label}: missing fields {', '.join(missing)}")
    if data["type"] != "rule_data" or data["id"] != "progression":
        raise ContentError(f"{label}: must be the rule_data definition 'progression'")
    max_level = _whole(data["max_level"], f"{label}.max_level", 1, 20)
    xp = _xp_tracks(data["xp"], max_level, f"{label}.xp")
    slots = _slot_tables(data["slots"], max_level, f"{label}.slots")
    pact = _pact_table(data["pact_slots"], max_level, f"{label}.pact_slots")
    classes_data = _object(data["classes"], f"{label}.classes")
    classes: dict[str, DndClass] = {}
    for class_id, raw in classes_data.items():
        class_label = f"{label}.classes[{class_id!r}]"
        entry = _object(raw, class_label)
        required_class_keys = {
            "hit_die",
            "saves",
            "casting",
            "ability",
            "subclass_level",
            "asi_levels",
            "fighting_style_levels",
            "expertise_levels",
            "cantrips",
            "spells",
            "slot_table",
            "features",
            "resources",
            "metamagic_levels",
            "metamagic_counts",
            "invocations",
            "always_prepared",
            "primary",
            "primary_any",
            "multiclass_armor",
            "multiclass_skills",
            "multiclass_tools",
        }
        optional_class_keys = {"spell_picks", "prepares_from_list", "ritual_adept"}
        _keys(entry, required_class_keys, class_label, optional=optional_class_keys)
        casting = _text(entry["casting"], f"{class_label}.casting")
        if casting not in CASTING_KINDS:
            raise ContentError(f"{class_label}.casting: must be one of {CASTING_KINDS}")
        ability = _text(entry["ability"], f"{class_label}.ability", allow_empty=True)
        if ability and ability not in ABILITY_ORDER:
            raise ContentError(f"{class_label}.ability: names no ability {ability!r}")
        slot_table = _text(entry["slot_table"], f"{class_label}.slot_table")
        if slot_table not in slots and slot_table != "pact":
            raise ContentError(f"{class_label}.slot_table: names no slot table {slot_table!r}")
        if (casting == "none") != (slot_table == "none"):
            raise ContentError(
                f"{class_label}: casting {casting!r} and slot table {slot_table!r} disagree"
            )
        if slot_table == "pact" and casting != "pact":
            raise ContentError(f"{class_label}: the pact slot table needs casting 'pact'")
        saves = _texts(entry["saves"], f"{class_label}.saves")
        if len(saves) != 2 or any(save not in ABILITY_ORDER for save in saves):
            raise ContentError(f"{class_label}.saves: must name exactly two abilities")
        classes[class_id] = DndClass(
            id=class_id,
            hit_die=_whole(entry["hit_die"], f"{class_label}.hit_die", 1, 20),
            saves=saves,
            casting=casting,
            ability=ability,
            subclass_level=_whole(
                entry["subclass_level"], f"{class_label}.subclass_level", 1, max_level
            ),
            asi_levels=_levels(entry["asi_levels"], max_level, f"{class_label}.asi_levels"),
            fighting_style_levels=_levels(
                entry["fighting_style_levels"],
                max_level,
                f"{class_label}.fighting_style_levels",
            ),
            expertise_levels=_levels(
                entry["expertise_levels"], max_level, f"{class_label}.expertise_levels"
            ),
            cantrips=_per_level(entry["cantrips"], max_level, f"{class_label}.cantrips"),
            spells=_per_level(entry["spells"], max_level, f"{class_label}.spells"),
            slot_table=slot_table,
            features=_feature_levels(entry["features"], max_level, f"{class_label}.features"),
            resources={
                resource: _resource_levels(values, max_level, f"{class_label}.resources.{resource}")
                for resource, values in _object(
                    entry.get("resources", {}), f"{class_label}.resources"
                ).items()
            },
            metamagic_levels=_levels(
                entry.get("metamagic_levels", []), max_level, f"{class_label}.metamagic_levels"
            ),
            metamagic_counts=tuple(
                _whole(value, f"{class_label}.metamagic_counts", 0, 20)
                for value in entry.get("metamagic_counts", [])
            ),
            invocations=_per_level(
                entry.get("invocations", [0] * max_level),
                max_level,
                f"{class_label}.invocations",
            ),
            always_prepared={
                int(level): _texts(values, f"{class_label}.always_prepared[{level!r}]")
                for level, values in _object(
                    entry.get("always_prepared", {}), f"{class_label}.always_prepared"
                ).items()
            },
            spell_picks=(
                _per_level(entry["spell_picks"], max_level, f"{class_label}.spell_picks")
                if "spell_picks" in entry
                else ()
            ),
            prepares_from_list=_boolean(
                entry.get("prepares_from_list", False), f"{class_label}.prepares_from_list"
            ),
            ritual_adept=_boolean(entry.get("ritual_adept", False), f"{class_label}.ritual_adept"),
            primary=_texts(entry.get("primary", []), f"{class_label}.primary"),
            primary_any=_boolean(entry.get("primary_any", False), f"{class_label}.primary_any"),
            multiclass_armor=_texts(
                entry.get("multiclass_armor", []), f"{class_label}.multiclass_armor"
            ),
            multiclass_skills=_whole(
                entry.get("multiclass_skills", 0), f"{class_label}.multiclass_skills", 0, 5
            ),
            multiclass_tools=_texts(
                entry.get("multiclass_tools", []), f"{class_label}.multiclass_tools"
            ),
        )
    subclasses_data = _object(data["subclasses"], f"{label}.subclasses")
    subclasses: dict[str, DndSubclass] = {}
    for subclass_id, raw in subclasses_data.items():
        subclass_label = f"{label}.subclasses[{subclass_id!r}]"
        entry = _object(raw, subclass_label)
        _keys(
            entry,
            {"class", "features", "spells", "always_prepared", "land_spells"},
            subclass_label,
            optional={"marker"},
        )
        marker = entry.get("marker", "")
        if not isinstance(marker, str):
            raise ContentError(f"{subclass_label}.marker must be text")
        subclass_spells: dict[int, tuple[str, ...]] = {}
        for level_key, values in _object(
            entry.get("spells", {}), f"{subclass_label}.spells"
        ).items():
            try:
                number = int(level_key)
            except (TypeError, ValueError):
                raise ContentError(
                    f"{subclass_label}.spells: level keys must be whole numbers"
                ) from None
            subclass_spells[_whole(number, f"{subclass_label}.spells level", 1, max_level)] = (
                _texts(values, f"{subclass_label}.spells[{level_key}]")
            )
        always = entry.get("always_prepared", False)
        if not isinstance(always, bool):
            raise ContentError(f"{subclass_label}.always_prepared must be true or false")
        land_spells: dict[str, Mapping[int, tuple[str, ...]]] = {}
        for land, raw_levels in _object(
            entry.get("land_spells", {}), f"{subclass_label}.land_spells"
        ).items():
            land_levels: dict[int, tuple[str, ...]] = {}
            for level_key, values in _object(
                raw_levels, f"{subclass_label}.land_spells[{land!r}]"
            ).items():
                try:
                    number = int(level_key)
                except (TypeError, ValueError):
                    raise ContentError(
                        f"{subclass_label}.land_spells: level keys must be whole numbers"
                    ) from None
                land_levels[_whole(number, f"{subclass_label}.land_spells level", 1, max_level)] = (
                    _texts(values, f"{subclass_label}.land_spells[{land!r}][{level_key}]")
                )
            land_spells[land] = MappingProxyType(land_levels)
        subclasses[subclass_id] = DndSubclass(
            id=subclass_id,
            class_id=_text(entry["class"], f"{subclass_label}.class"),
            features=_feature_levels(entry["features"], max_level, f"{subclass_label}.features"),
            spells=MappingProxyType(subclass_spells),
            always_prepared=always,
            land_spells=MappingProxyType(land_spells),
            marker=marker.strip(),
        )
    spell_lists_data = _object(data["spell_lists"], f"{label}.spell_lists")
    spell_lists: dict[str, Mapping[int, tuple[str, ...]]] = {}
    for class_id, raw in spell_lists_data.items():
        list_label = f"{label}.spell_lists[{class_id!r}]"
        entry = _object(raw, list_label)
        by_rank: dict[int, tuple[str, ...]] = {}
        for rank, values in entry.items():
            try:
                number = int(rank)
            except (TypeError, ValueError):
                raise ContentError(f"{list_label}: rank keys must be whole numbers") from None
            number = _whole(number, f"{list_label} rank", 0, 9)
            by_rank[number] = _texts(values, f"{list_label}[{rank}]")
        spell_lists[class_id] = MappingProxyType(by_rank)
    return DndProgression(
        max_level=max_level,
        xp=MappingProxyType(xp),
        classes=MappingProxyType(classes),
        subclasses=MappingProxyType(subclasses),
        spell_lists=MappingProxyType(spell_lists),
        slots=MappingProxyType(slots),
        pact_slots=pact,
    )


def require_progression(world: _WorldWithRuleData) -> DndProgression:
    """The parsed progression the rule set configured, from a world or level-up context."""
    rule_data = getattr(world, "rule_data", None)
    if not isinstance(rule_data, Mapping) or "progression" not in rule_data:
        raise InvalidInput("this rule set has no D&D progression data")
    progression = rule_data["progression"]
    if not isinstance(progression, DndProgression):
        raise InvalidInput("the rule set's progression data was not configured")
    return progression


# --- character facts -------------------------------------------------------------------


def ability_modifier(score: int) -> int:
    """The SRD ability modifier: -5 at 1, 0 at 10-11, +1 at 12-13, and so on."""
    return (score - 10) // 2


def proficiency_bonus(level: int) -> int:
    """The proficiency bonus at a character level: +2 from 1 to 4, then +1 every four levels."""
    return 2 + (level - 1) // 4


def class_id(found: Any) -> str:
    """The character's class template id, or "" when it has none."""
    template = found.templates.get("class", "")
    return str(template).strip().casefold()


def class_levels_of(found: Any) -> dict[str, int]:
    """Every class the character has levels in, by class id. A character with no recorded map
    is single-classed, so its one class holds the whole level counter."""
    stored = getattr(found, "class_levels", None) or {}
    if stored:
        levels: dict[str, int] = {}
        for key, value in stored.items():
            try:
                level = int(value)
            except (TypeError, ValueError):
                continue
            if level > 0:
                levels[str(key).strip().casefold()] = level
        if levels:
            return levels
    primary = class_id(found)
    return {primary: _level(found)} if primary else {}


def class_level_of(found: Any, chosen: str) -> int:
    """The character's level in one class, or 0 when it has none in it."""
    return class_levels_of(found).get(str(chosen).strip().casefold(), 0)


def _meets_primary(found: Any, rules: DndClass) -> bool:
    """Whether the character's scores meet a class's multiclass prerequisite."""
    scores = [int(found.stats.get(stat, 0)) for stat in rules.primary]
    if not scores:
        return True
    if rules.primary_any:
        return any(score >= 13 for score in scores)
    return all(score >= 13 for score in scores)


def multiclass_options(
    found: Any, progression: DndProgression, spec: CharacterSpec
) -> list[dict[str, Any]]:
    """The classes the character may advance in at its next level. A character must meet the
    primary abilities of every class it already has, and of the new class."""
    levels = class_levels_of(found)
    current_ok = all(
        _meets_primary(found, progression.classes[class_key])
        for class_key in levels
        if class_key in progression.classes
    )
    total = _level(found)
    options: list[dict[str, Any]] = []
    for class_key, rules in progression.classes.items():
        current = levels.get(class_key, 0)
        if current >= progression.max_level:
            continue
        if class_key in levels:
            # Continuing a class the character already has needs no new prerequisite check.
            pass
        elif not (current_ok and _meets_primary(found, rules)):
            continue
        template = spec.templates.get(class_key)
        options.append(
            {
                "id": class_key,
                "name": template.name if template is not None else class_key.title(),
                "level": current,
                "new_level": current + 1,
                "current": class_key in levels,
                "total_level": total + 1,
            }
        )
    return sorted(options, key=lambda option: (not option["current"], option["name"]))


def subclass_id(
    found: Any, spec: CharacterSpec, progression: DndProgression, chosen: str = ""
) -> str:
    """The subclass marker the character chose for a class, or "" before its subclass level."""
    chosen_class = str(chosen).strip().casefold()
    for feature_id in found.features:
        for name, subclass in progression.subclasses.items():
            if chosen_class and subclass.class_id != chosen_class:
                continue
            if feature_id == _subclass_marker(subclass):
                return name
    return ""


def _class_rules(found: Any, progression: DndProgression, chosen: str = "") -> DndClass:
    found_class = str(chosen).strip().casefold() or class_id(found)
    rules = progression.classes.get(found_class)
    if rules is None:
        raise InvalidInput(
            f"{found.name} has no class; the classes are: {', '.join(sorted(progression.classes))}"
        )
    return rules


def _level(found: Any) -> int:
    level = found.counters.get("level", 1)
    if not isinstance(level, int) or level < 1:
        raise InvalidInput(f"{found.name} has an invalid level {level!r}")
    return level


def _stored_level(found: Any) -> int:
    try:
        return _level(found)
    except InvalidInput:
        return 1


def _modifier(found: Any, spec: CharacterSpec, stat: str) -> int:
    if stat not in found.stats:
        return 0
    return found.modifier(spec, stat)


def _printed_save(found: Any, stat: str) -> int | None:
    """A statblock's printed save bonus, or None when the character has no printed save.

    Statblock save scores are stored as 11 + the bonus, so a printed +0 save is 11. A stat left
    to the rule set's default formula rolls 1, which means no save was printed either.
    """
    printed = found.stats.get(f"save_{stat}")
    if printed is None:
        return None
    value = int(printed)
    if value <= 1:
        return None
    if value <= 5:
        # Some extracted and GM-written statblocks store the printed save bonus
        # itself (for example +2 as 2) instead of 11 + bonus; a stored score below
        # 6 never appears in the bundled bestiary (its lowest is 6, for -5).
        return value
    return value - 11


def _save_bonus(found: Any, spec: CharacterSpec, progression: DndProgression, stat: str) -> int:
    """An ability save: a statblock's printed save bonus, or the modifier plus the proficiency
    bonus when the class is proficient."""
    if found.kind != PC_KIND:
        printed = _printed_save(found, stat)
        if printed is not None:
            return printed
    bonus = _modifier(found, spec, stat)
    if found.kind == PC_KIND:
        # Multiclassing does not add saving throw proficiencies, so only the class the
        # character started in counts.
        rules = progression.classes.get(class_id(found))
        if rules is not None and stat in rules.saves:
            bonus += proficiency_bonus(_level(found))
    return bonus


def _resource_targets(found: Any, rules: DndClass, level: int) -> dict[str, int]:
    """Each class resource's full value at a level, with the pools that follow a score or the
    level itself filled in."""
    targets: dict[str, int] = {}
    for counter, values in rules.resources.items():
        target = values[level - 1] if 0 < level <= len(values) else 0
        if counter == "bardic_inspiration":
            target = max(1, (int(found.stats.get("cha", 10)) - 10) // 2)
        elif counter == "lay_on_hands":
            target = 5 * level
        targets[counter] = target
    return targets


def _class_level(found: Any, rules: DndClass) -> int:
    """A class's level on the character, falling back to the total level for a single class."""
    levels = class_levels_of(found)
    if len(levels) <= 1:
        return _level(found)
    return levels.get(rules.id, 0)


def _caster_level(found: Any, progression: DndProgression) -> int:
    """The combined caster level the multiclass spellcaster table uses: full casters add
    their whole level, paladins and rangers half their level rounded up, and others nothing."""
    return _caster_level_from(class_levels_of(found), progression)


def _caster_level_from(levels: Mapping[str, int], progression: DndProgression) -> int:
    """The combined caster level for a class-level map, from each class's casting kind."""
    total = 0
    for class_key, level in levels.items():
        rules = progression.classes.get(class_key)
        if rules is None:
            continue
        if rules.casting == "full":
            total += level
        elif rules.casting == "half":
            total += (level + 1) // 2
    return total


def class_hit_dice_pools(found: Any, progression: DndProgression) -> dict[str, int]:
    """The full Hit Point Dice pool by die type, one die per level in each class."""
    pools: dict[str, int] = {}
    for class_key, level in class_levels_of(found).items():
        rules = progression.classes.get(class_key)
        if rules is None or level < 1:
            continue
        die = f"d{rules.hit_die}"
        pools[die] = pools.get(die, 0) + level
    return pools


def _spell_max_rank(found: Any, progression: DndProgression, chosen: str = "") -> int:
    """The highest spell rank a class can prepare at its class level."""
    rules = _class_rules(found, progression, chosen)
    level = max(1, min(_class_level(found, rules), progression.max_level))
    if rules.slot_table == "pact":
        return progression.pact_slots[level - 1][1]
    table = progression.slots.get(rules.slot_table, ())
    if not table:
        return 0
    row = table[level - 1]
    return max((index for index, count in enumerate(row, start=1) if count), default=0)


def _slot_counts(found: Any, progression: DndProgression) -> dict[int, int]:
    """The ordinary spell slots a character has, by spell level. A single-class warlock's
    Pact Magic keeps using the ordinary counters for compatibility; a multiclass warlock's
    pact slots live in the `pact_slots` counter."""
    levels = class_levels_of(found)
    if len(levels) <= 1:
        rules = _class_rules(found, progression)
        level = max(1, min(_class_level(found, rules), progression.max_level))
        if rules.slot_table == "pact":
            count, slot_level = progression.pact_slots[level - 1]
            return {slot_level: count}
        table = progression.slots.get(rules.slot_table, ())
        if not table:
            return {}
        return {index: count for index, count in enumerate(table[level - 1], start=1) if count > 0}
    caster = _caster_level(found, progression)
    table = progression.slots.get("full", ())
    if not caster or not table:
        return {}
    row = table[min(caster, len(table)) - 1]
    return {index: count for index, count in enumerate(row, start=1) if count > 0}


def _class_spells(progression: DndProgression, class_id: str) -> tuple[str, ...]:
    ranks = progression.spell_lists.get(class_id, {})
    return tuple(spell for spells in ranks.values() for spell in spells)


def _spell_class_rules(found: Any, feature: Any, progression: DndProgression) -> DndClass:
    """The class whose list contains a spell, so its ability and casting rules apply. A spell
    on more than one list uses the class that prepared it, then the first class in the
    character's class order."""
    marked = found.marks.get(SPELL_CLASS_MARK) or {}
    if isinstance(marked, Mapping) and feature.id in marked:
        chosen = progression.classes.get(str(marked[feature.id]))
        if chosen is not None:
            return chosen
    for class_key in class_levels_of(found):
        rules = progression.classes.get(class_key)
        if rules is not None and feature.id in _class_spells(progression, rules.id):
            return rules
    return _class_rules(found, progression)


def _every_feature(rules: DndClass, subclasses: Mapping[str, DndSubclass]) -> tuple[str, ...]:
    found = [feature for features in rules.features.values() for feature in features]
    for subclass in subclasses.values():
        if subclass.class_id == rules.id:
            found.extend(feature for features in subclass.features.values() for feature in features)
    return tuple(found)


# --- level-up ----------------------------------------------------------------------------


def level_up_summary(character: str, ctx: ToolContext) -> dict[str, Any]:
    """What the next level grants, before it is taken."""
    return level_up_summary_class(character, ctx, "")


def level_up_summary_class(character: str, ctx: ToolContext, chosen: str = "") -> dict[str, Any]:
    """The next level's projection for the class the player chose, with the classes open to
    advance in."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    granted = _project(character, ctx, chosen)
    found = _read_character(character, ctx)
    summary = {"character": character, **granted.as_summary()}
    summary["class_id"] = granted.values.get("class_id", "")
    summary["class_name"] = granted.values.get("class_name", "")
    summary["class_level"] = granted.values.get("class_level", 0)
    summary["class_options"] = multiclass_options(found, progression, spec)
    return summary


def project_level(character: str, ctx: ToolContext) -> LevelGrants:
    """The same projection, for callers that want the typed grants."""
    return _project(character, ctx)


def project_level_class(character: str, ctx: ToolContext, chosen: str = "") -> LevelGrants:
    """The projection for one chosen class, used by the class-aware level-up hooks."""
    return _project(character, ctx, chosen)


def _project(character: str, ctx: ToolContext, chosen: str = "") -> LevelGrants:
    progression = require_progression(ctx.world)
    spec = ctx.world.character

    def read(hc: HookContext) -> dict[str, Any]:
        found = hc.character(character)
        level = _level(found)
        if level >= progression.max_level:
            raise InvalidInput(
                f"{found.name} is already at the highest level, {progression.max_level}"
            )
        chosen_key = str(chosen).strip().casefold() or class_id(found)
        if chosen_key not in progression.classes:
            raise InvalidInput(f"there is no class named {chosen!r}")
        rules = progression.classes[chosen_key]
        levels = class_levels_of(found)
        if chosen_key not in levels:
            if not _meets_primary(found, rules):
                raise InvalidInput(
                    f"{found.name} does not meet the ability score prerequisite for "
                    f"{chosen_key.title()} (13 in "
                    + (" or ".join(ability.upper() for ability in rules.primary))
                    + ")"
                )
            if not all(
                _meets_primary(found, progression.classes[key])
                for key in levels
                if key in progression.classes
            ):
                raise InvalidInput(
                    f"{found.name} does not meet the ability score prerequisites for "
                    "a current class, so it cannot add a new one"
                )
        class_level = levels.get(chosen_key, 0)
        rate = _xp_rate(ctx, progression)
        track = progression.xp[rate]
        threshold = track[level]
        xp = found.counters.get("xp", 0)
        if xp < threshold:
            raise InvalidInput(
                f"{found.name} has {xp} experience; level {level + 1} needs {threshold}"
            )
        template = spec.templates.get(chosen_key)
        return {
            "name": found.name,
            "level": level,
            "xp": xp,
            "threshold": threshold,
            "rate": rate,
            "rules": rules,
            "class_key": chosen_key,
            "class_name": template.name if template is not None else chosen_key.title(),
            "class_level": class_level,
            "new_class_level": class_level + 1,
            "con": _modifier(found, spec, "con"),
            "hp": found.stats.get("hp", 0),
            "has_subclass": bool(subclass_id(found, spec, progression, chosen_key)),
            "level_hp_bonus": sum(
                spec.features[feature_id].level_hp_bonus
                for feature_id in found.features
                if feature_id in spec.features
                and (
                    spec.features[feature_id].rank == 0
                    or level + 1 > spec.features[feature_id].rank
                )
            ),
        }

    facts = ctx.world.with_hook_context(read)
    level = int(facts["level"])
    new_level = level + 1
    rules: DndClass = facts["rules"]
    class_level = int(facts["class_level"])
    new_class_level = int(facts["new_class_level"])
    # A class taken after the first starts at its level 1 with the class's own starting spells
    # and cantrips; a class the character already has uses the table's growth over the level.
    fresh = class_level == 0
    if rules.spell_picks:
        spell_picks = rules.spell_picks[new_class_level - 1]
    else:
        spell_picks = (
            rules.spells[0]
            if fresh
            else max(0, rules.spells[new_class_level - 1] - rules.spells[class_level - 1])
        )
    pools = {
        "spell_picks": spell_picks,
        "cantrip_picks": (
            rules.cantrips[0]
            if fresh
            else max(0, rules.cantrips[new_class_level - 1] - rules.cantrips[class_level - 1])
        ),
        "asi_picks": 1 if new_class_level in rules.asi_levels else 0,
        "fighting_style_picks": 1 if new_class_level in rules.fighting_style_levels else 0,
        "expertise_picks": 2 if new_class_level in rules.expertise_levels else 0,
        "subclass_picks": 1
        if new_class_level == rules.subclass_level and not facts["has_subclass"]
        else 0,
        "multiclass_skill_picks": rules.multiclass_skills if fresh else 0,
    }
    old_pb = proficiency_bonus(level)
    new_pb = proficiency_bonus(new_level)
    hp_gain = max(1, rules.hit_die // 2 + 1 + int(facts["con"]))
    # Features such as Dwarven Toughness add to every level. A feature gained at this level
    # also adds its one-time bonus; its per-level bonus starts on the next level.
    hp_gain += int(facts["level_hp_bonus"])
    values = {
        "hp_gain": hp_gain,
        "hit_die": rules.hit_die,
        "proficiency_bonus": new_pb,
        "features": tuple(rules.features.get(new_class_level, ())),
        "class_id": str(facts["class_key"]),
        "class_name": str(facts["class_name"]),
        "class_level": new_class_level,
        "old_class_level": class_level,
        "multiclass": fresh and level > 0,
    }
    con = int(facts["con"])
    lines = [
        f"Class: {facts['class_name']} {new_class_level}"
        + (f" (character level {new_level})." if fresh else "."),
        (
            f"Hit points: +{hp_gain} (d{rules.hit_die} average {rules.hit_die // 2 + 1} "
            f"{'+' if con >= 0 else '-'} {abs(con)} Constitution)."
        ),
        f"Proficiency bonus: +{new_pb}.",
    ]
    if new_pb > old_pb:
        lines.append("Every proficient skill rises with the proficiency bonus.")
    if pools["spell_picks"]:
        lines.append(f"Spells learned: {pools['spell_picks']}.")
    if pools["cantrip_picks"]:
        lines.append(f"Cantrips learned: {pools['cantrip_picks']}.")
    if pools["asi_picks"]:
        lines.append("Ability Score Improvement: choose +1 to two abilities, or +2 to one.")
    if pools["fighting_style_picks"]:
        lines.append("Fighting Style: choose a fighting style feat.")
    if pools["expertise_picks"]:
        lines.append("Expertise: choose two proficient skills to double their proficiency.")
    if pools["subclass_picks"]:
        lines.append("Choose a subclass.")
    if pools["multiclass_skill_picks"]:
        lines.append("Multiclass skill: choose one new skill proficiency.")
    if values["features"]:
        names = [
            ctx.world.character.features[f].name
            for f in values["features"]
            if f in ctx.world.character.features
        ]
        if names:
            lines.append(f"Class features: {', '.join(names)}.")
    return LevelGrants(
        level=level,
        new_level=new_level,
        xp=int(facts["xp"]),
        threshold=int(facts["threshold"]),
        rate=str(facts["rate"]),
        pools=pools,
        values=values,
        lines=tuple(lines),
    )


def apply_level_up(character: str, ctx: ToolContext) -> dict[str, Any]:
    """Raise the character one level in its current class."""
    return apply_level_up_class(character, ctx, "")


def apply_level_up_class(character: str, ctx: ToolContext, chosen: str = "") -> dict[str, Any]:
    """Raise the character one level in the chosen class and grant everything automatic.

    The player's choices (spells, ASI, subclass, fighting style, expertise) are spent on the
    advancement page through the pick hooks below.
    """
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    grants = _project(character, ctx, chosen)
    new_level = grants.new_level
    old_level = grants.level
    found = _read_character(character, ctx)
    class_key = str(grants.values["class_id"])
    rules = progression.classes[class_key]
    class_name = str(grants.values["class_name"])
    old_class_level = int(grants.values["old_class_level"])
    new_class_level = int(grants.values["class_level"])
    levels = class_levels_of(found)
    levels[class_key] = new_class_level
    pools = dict(getattr(found, "hit_dice_pools", None) or {})
    if not pools:
        primary = progression.classes.get(class_id(found))
        if primary is not None:
            pools[f"d{primary.hit_die}"] = old_level
    die = f"d{rules.hit_die}"
    pools[die] = pools.get(die, 0) + 1
    class_names = {
        key: (spec.templates[key].name if key in spec.templates else key.title()) for key in levels
    }

    def record_levels(hc: HookContext) -> None:
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            ClassLevelsChanged(
                name=found.name, levels=levels, hit_dice=pools, class_names=class_names
            ),
        )
        db.commit()

    ctx.world.with_hook_context(record_levels)
    ctx.world.adjust_counter(character, "level", 1)
    ctx.world.set_stat_max(
        character,
        "hp",
        int(found.stats.get("hp", 0)) + int(grants.values["hp_gain"]),
        cause=f"{class_name} level {new_class_level}",
    )
    _set_slots(
        ctx,
        character,
        progression,
        rules,
        new_class_level,
        refill=False,
        old_level=old_class_level,
        class_key=class_key,
    )
    ctx.world.adjust_counter(character, "hit_dice", 1)
    if grants.values.get("multiclass"):
        training = f"class-{class_key}-multiclass-training"
        if training in spec.features:
            _learn(ctx, character, training, cause=f"{class_name} multiclass training")
    new_pb = int(grants.values["proficiency_bonus"])
    old_pb = proficiency_bonus(old_level)
    ctx.world.set_stat_max(character, "attack_bonus", new_pb, cause=f"level {new_level}")
    if new_pb > old_pb:
        _raise_proficient_skills(ctx, character, spec, old_pb, new_pb)
    for counter in (
        "spell_picks",
        "cantrip_picks",
        "asi_picks",
        "fighting_style_picks",
        "subclass_picks",
        "expertise_picks",
        "multiclass_skill_picks",
    ):
        amount = grants.granted(counter)
        if amount:
            ctx.world.adjust_counter(character, counter, amount)
    newly_learned = list(grants.values["features"])
    for feature_id in grants.values["features"]:
        _learn(
            ctx,
            character,
            feature_id,
            cause=f"{class_name} level {new_class_level}",
        )
    species = found.templates.get("species")
    if species:
        template = spec.templates.get(species)
        if template is not None:
            for granted in template.features:
                feature = spec.features.get(granted.feature)
                if (
                    feature is not None
                    and feature.min_level == new_level
                    and (not feature.requires_feature or feature.requires_feature in found.features)
                ):
                    _learn(ctx, character, feature.id, cause=f"species level {new_level}")
                    newly_learned.append(feature.id)
    # A feature gained at this level may add a one-time hit-point bonus.
    for feature_id in grants.values["features"]:
        feature = spec.features.get(feature_id)
        if feature is not None and feature.rank == new_class_level and feature.flat_hp_bonus:
            ctx.world.set_stat_max(
                character,
                "hp",
                int(_read_character(character, ctx).stats.get("hp", 0)) + feature.flat_hp_bonus,
                cause=f"{feature.name} at level {new_class_level}",
            )
    old_resources = _resource_targets(found, rules, old_class_level)
    for counter, target in _resource_targets(found, rules, new_class_level).items():
        current = int(found.counters.get(counter, 0))
        spent = max(0, old_resources.get(counter, current) - current)
        value = max(max(0, target - spent), current)
        if value != current:
            ctx.world.adjust_counter(character, counter, value - current)
    if new_class_level in rules.metamagic_levels:
        order = sorted(rules.metamagic_levels)
        index = order.index(new_class_level)
        count = rules.metamagic_counts[index] if index < len(rules.metamagic_counts) else 0
        if count:
            ctx.world.adjust_counter(character, "metamagic_picks", count)
    if "giant_ancestry" in found.counters:
        current = int(found.counters.get("giant_ancestry", 0))
        target = proficiency_bonus(new_level)
        if target != current:
            ctx.world.adjust_counter(character, "giant_ancestry", target - current)
    if rules.invocations:
        before = rules.invocations[old_class_level - 1] if old_class_level else 0
        gained = rules.invocations[new_class_level - 1] - before
        if gained > 0:
            ctx.world.adjust_counter(character, "invocation_picks", gained)
    chosen_subclass = subclass_id(found, spec, progression, class_key)
    if chosen_subclass:
        subclass = progression.subclasses[chosen_subclass]
        for feature_id in subclass.features.get(new_class_level, ()):
            _learn(
                ctx,
                character,
                feature_id,
                cause=f"{subclass.id} level {new_class_level}",
            )
            newly_learned.append(feature_id)
            feature = spec.features.get(feature_id)
            if feature is not None and feature.flat_hp_bonus:
                ctx.world.set_stat_max(
                    character,
                    "hp",
                    int(_read_character(character, ctx).stats.get("hp", 0)) + feature.flat_hp_bonus,
                    cause=f"{feature.name} at level {new_class_level}",
                )
        _learn_always_prepared(ctx, character, subclass, new_class_level)
    return {
        "character": character,
        "level": new_level,
        "old_level": old_level,
        "class": class_key,
        "class_level": new_class_level,
        "hp": int(found.stats.get("hp", 0)) + int(grants.values["hp_gain"]),
        "proficiency_bonus": new_pb,
        "rate": grants.rate,
        "grants": dict(grants.pools),
        "features": newly_learned,
    }


def _raise_proficient_skills(
    ctx: ToolContext, character: str, spec: CharacterSpec, old_pb: int, new_pb: int
) -> None:
    """Raise every proficient skill with the proficiency bonus, and expertise skills twice."""
    found = _read_character(character, ctx)
    for skill_id in spec.skills:
        level = spec.skill_level(found.skills, skill_id)
        if level < old_pb:
            continue
        amount = (new_pb - old_pb) * (2 if level >= old_pb * 2 else 1)
        ctx.world.raise_skill(character, skill_id, level + amount, cause="proficiency bonus")


def _slot_targets(
    progression: DndProgression,
    rules: DndClass,
    level: int,
    levels: Mapping[str, int],
) -> tuple[dict[int, int], int]:
    """The ordinary slot counts and pact-slot count a class-level map supports."""
    targets = {index: 0 for index in range(1, 10)}
    if not levels:
        return targets, 0
    if len(levels) > 1:
        caster = _caster_level_from(levels, progression)
        table = progression.slots.get("full", ())
        if caster and table:
            for index, count in enumerate(table[min(caster, len(table)) - 1], start=1):
                targets[index] = count
        warlock_level = levels.get("warlock", 0)
        pact_count = progression.pact_slots[warlock_level - 1][0] if warlock_level else 0
        return targets, pact_count
    only_key = next(iter(levels), rules.id)
    only_rules = progression.classes.get(only_key, rules)
    only_level = levels.get(only_key, level)
    if only_rules.slot_table == "pact":
        index = min(only_level, len(progression.pact_slots)) - 1
        count, slot_level = progression.pact_slots[index]
        targets[slot_level] = count
    elif only_rules.slot_table != "none":
        table = progression.slots[only_rules.slot_table]
        row = table[min(only_level, len(table)) - 1]
        for index, count in enumerate(row, start=1):
            targets[index] = count
    return targets, 0


def _set_slots(
    ctx: ToolContext,
    character: str,
    progression: DndProgression,
    rules: DndClass,
    level: int,
    *,
    refill: bool,
    old_level: int | None = None,
    class_key: str = "",
) -> None:
    """Set the character's spell-slot counters to the tables' values for its classes. A
    level-up keeps spent slots spent; a rest refills every slot."""
    found = _read_character(character, ctx)
    levels = class_levels_of(found)
    targets, pact_count = _slot_targets(progression, rules, level, levels)
    old_targets: dict[int, int] = {}
    old_pact = 0
    if not refill and old_level is not None and class_key:
        old_levels = dict(levels)
        if old_level > 0:
            old_levels[class_key] = old_level
        else:
            old_levels.pop(class_key, None)
        old_targets, old_pact = _slot_targets(progression, rules, old_level, old_levels)
    for index in range(1, 10):
        counter = f"slot_{index}"
        if counter not in prog_counter_ids(ctx):
            continue
        current_value = found.counters.get(counter, 0)
        if refill:
            target = targets[index]
        else:
            spent = max(0, old_targets.get(index, 0) - current_value)
            target = max(max(0, targets[index] - spent), current_value)
        if target != current_value:
            ctx.world.adjust_counter(character, counter, target - current_value)
    _set_pact_slots(ctx, character, pact_count, refill=refill, old_count=old_pact)


def _set_pact_slots(
    ctx: ToolContext, character: str, count: int, *, refill: bool, old_count: int | None = None
) -> None:
    """Set the multiclass warlock's separate Pact Magic slots, keeping spent slots spent on a
    level-up."""
    found = _read_character(character, ctx)
    current = int(found.counters.get("pact_slots", 0))
    if refill:
        target = count
    else:
        spent = max(0, (old_count if old_count is not None else current) - current)
        target = max(max(0, count - spent), current)
    if target != current:
        ctx.world.adjust_counter(character, "pact_slots", target - current)


def prog_counter_ids(ctx: ToolContext) -> set[str]:
    """The counters the character spec defines, which are the ones a tool may adjust."""
    return set(ctx.world.character.counters)


def _xp_rate(ctx: ToolContext, progression: DndProgression) -> str:
    chosen = str(ctx.world.campaign_options().get("xp_rate", ""))
    if chosen and chosen in progression.xp:
        return chosen
    return next(iter(progression.xp))


# --- level-up picks ----------------------------------------------------------------------


def multiclass_skill_options(
    character: str,
    pick: Any,
    ctx: ToolContext,
    level: int | None = None,
    class_choice: str = "",
) -> list[str]:
    """The skills a new class lets a multiclass character train in, from its class table."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    found = _read_character(character, ctx)
    rules = _class_rules(found, progression, class_choice)
    if rules.multiclass_skills <= 0:
        return []
    template = spec.templates.get(rules.id)
    if template is None or not template.skill_picks:
        return []
    choice = template.skill_picks[0]
    return [
        option.value
        for option in spec.tables.get(choice.table, ())
        if option.value in spec.skills and option.value not in choice.exclude
    ]


def spell_options(
    character: str, pick: Any, ctx: ToolContext, level: int | None = None, class_choice: str = ""
) -> list[dict[str, Any]]:
    """The spells or cantrips the character can learn now from the class list."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    found = _read_character(character, ctx)
    rules = _class_rules(found, progression, class_choice)
    target_level = level or _class_level(found, rules) or _stored_level(found)
    return _class_spell_options(
        rules,
        progression,
        spec,
        pick,
        _max_rank_for(rules, progression, target_level),
        known=set(found.features),
    )


def creation_spell_options(pick: Any, ctx: ToolContext, template_id: str) -> list[dict[str, Any]]:
    """The spells or cantrips a new character of one class can choose before it exists.

    The creation form asks for a class's starting spells before the character is recorded, so
    the class's own first-level list stands in for a character that knows nothing yet."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    rules = progression.classes.get(template_id)
    if rules is None:
        return []
    return _class_spell_options(
        rules,
        progression,
        spec,
        pick,
        _max_rank_for(rules, progression, 1),
    )


def _class_spell_options(
    rules: DndClass,
    progression: DndProgression,
    spec: Any,
    pick: Any,
    max_rank: int,
    known: set[str] | None = None,
) -> list[dict[str, Any]]:
    """One class's spells or cantrips, up to the rank the class can cast."""
    cantrips = pick.id == "cantrips"
    known = known or set()
    options = []
    for rank, spell_ids in progression.spell_lists.get(rules.id, {}).items():
        if cantrips and rank != 0:
            continue
        if not cantrips and (rank == 0 or rank > max_rank):
            continue
        for spell_id in spell_ids:
            feature = spec.features.get(spell_id)
            if feature is None or spell_id in known:
                continue
            options.append(_option(feature))
    return sorted(options, key=lambda option: (option["rank"], option["name"]))


def _max_rank_for(rules: DndClass, progression: DndProgression, level: int) -> int:
    level = max(1, min(level, progression.max_level))
    if rules.slot_table == "pact":
        return progression.pact_slots[level - 1][1]
    if rules.slot_table == "none":
        return 0
    row = progression.slots[rules.slot_table][level - 1]
    return max((index for index, count in enumerate(row, start=1) if count), default=0)


def feat_options(
    character: str, pick: Any, ctx: ToolContext, level: int | None = None, class_choice: str = ""
) -> list[dict[str, Any]]:
    """The Ability Score Improvement feat, general or epic feats, and Dragonmark feats open at
    this level. A character with a Dragonmark feat cannot take another one."""
    require_progression(ctx.world)
    spec = ctx.world.character
    found = _read_character(character, ctx)
    target_level = level or _stored_level(found)
    has_dragonmark = any(
        spec.features.get(feature_id) is not None
        and spec.features[feature_id].tag == "dragonmark"
        for feature_id in found.features
    )
    options = []
    for feature in spec.features.values():
        if feature.feature_type != "feat":
            continue
        if feature.tag not in ("general", "epic-boon", "dragonmark"):
            continue
        if feature.tag == "dragonmark" and has_dragonmark:
            continue
        if feature.requires_feature and feature.requires_feature not in found.features:
            continue
        if target_level < feature.rank:
            continue
        if feature.id in found.features and not feature.repeatable:
            continue
        options.append(_option(feature))
    return sorted(options, key=lambda option: (option["rank"], option["name"]))


def fighting_style_options(
    character: str, pick: Any, ctx: ToolContext, level: int | None = None, class_choice: str = ""
) -> list[dict[str, Any]]:
    """The fighting style feats the character does not already know."""
    spec = ctx.world.character
    found = _read_character(character, ctx)
    return [
        _option(feature)
        for feature in spec.features.values()
        if feature.feature_type == "feat"
        and feature.tag == "fighting-style"
        and feature.id not in found.features
    ]


def _tagged_feat_options(
    character: str, ctx: ToolContext, tag: str, level: int | None = None
) -> list[dict[str, Any]]:
    """The feat options with a tag that the character does not already know and whose
    prerequisite level is open."""
    spec = ctx.world.character
    found = _read_character(character, ctx)
    target_level = level or _stored_level(found)
    return sorted(
        (
            _option(feature)
            for feature in spec.features.values()
            if feature.feature_type == "feat"
            and feature.tag == tag
            and feature.rank <= target_level
            and (feature.id not in found.features or feature.repeatable)
        ),
        key=lambda option: (option["rank"], option["name"]),
    )


def metamagic_options(
    character: str, pick: Any, ctx: ToolContext, level: int | None = None, class_choice: str = ""
) -> list[dict[str, Any]]:
    """The Metamagic options the sorcerer does not already know."""
    return _tagged_feat_options(character, ctx, "metamagic", level)


def invocation_options(
    character: str, pick: Any, ctx: ToolContext, level: int | None = None, class_choice: str = ""
) -> list[dict[str, Any]]:
    """The Eldritch Invocations open to the warlock at this level."""
    return _tagged_feat_options(character, ctx, "invocation", level)


def subclass_options(
    character: str, pick: Any, ctx: ToolContext, level: int | None = None, class_choice: str = ""
) -> list[dict[str, Any]]:
    """The subclasses open to the class being advanced."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    found = _read_character(character, ctx)
    rules = _class_rules(found, progression, class_choice)
    options = []
    for subclass in progression.subclasses.values():
        if subclass.class_id != rules.id:
            continue
        marker = _subclass_marker(subclass)
        if marker in spec.features and marker not in found.features:
            options.append(_option(spec.features[marker]))
    return options


def expertise_options(
    character: str, pick: Any, ctx: ToolContext, level: int | None = None, class_choice: str = ""
) -> list[dict[str, Any]]:
    """One option for each proficient skill the character can sharpen into expertise."""
    spec = ctx.world.character
    found = _read_character(character, ctx)
    proficiency = proficiency_bonus(_stored_level(found))
    options = []
    for skill_id in spec.skills:
        level = spec.skill_level(found.skills, skill_id)
        if level < proficiency:
            continue
        feature_id = f"expertise-{skill_id}"
        feature = spec.features.get(feature_id)
        if feature is None:
            continue
        options.append(_option(feature))
    return options


def apply_skill_pick(
    character: str, pick: Any, changes: Mapping[str, int], ctx: ToolContext
) -> dict[str, Any]:
    """Raise each submitted skill through the normal skill tool and spend the pick's
    points."""
    spec = ctx.world.character
    applied: list[dict[str, Any]] = []
    cost = 0
    for skill, target in changes.items():
        found = _read_character(character, ctx)
        current = spec.skill_level(found.skills, skill)
        for step in range(current + 1, int(target) + 1):
            cost += int(pick.costs.get(step, 0))
        applied.append(ctx.world.raise_skill(character, skill, int(target), cause=pick.label))
    if cost:
        remaining = ctx.world.adjust_counter(
            character, pick.counter, -cost, reason="spending a pick"
        )
        return {"character": character, "skills": applied, pick.counter: remaining["value"]}
    return {"character": character, "skills": applied}


def apply_spell_pick(
    character: str, pick: Any, choice: str, ctx: ToolContext, class_choice: str = ""
) -> dict[str, Any]:
    """Learn the chosen spell, assign it to the class the level was taken in, and spend one
    spell pick."""
    result = _learn_spell(character, choice, ctx, class_choice)
    remaining = ctx.world.adjust_counter(character, pick.counter, -1, reason="spending a pick")
    return {**result, pick.counter: remaining["value"]}


def apply_feat_pick(character: str, pick: Any, choice: str, ctx: ToolContext) -> dict[str, Any]:
    """Learn the chosen feat and spend one feat pick."""
    result = _learn(ctx, character, choice, cause=pick.label)
    remaining = ctx.world.adjust_counter(character, pick.counter, -1, reason="spending a pick")
    return {**result, pick.counter: remaining["value"]}


def apply_fighting_style_pick(
    character: str, pick: Any, choice: str, ctx: ToolContext
) -> dict[str, Any]:
    """Learn the chosen fighting style and spend one pick."""
    result = _learn(ctx, character, choice, cause="fighting style")
    remaining = ctx.world.adjust_counter(character, pick.counter, -1, reason="spending a pick")
    return {**result, pick.counter: remaining["value"]}


def _learn_always_prepared(
    ctx: ToolContext, character: str, subclass: DndSubclass, level: int
) -> None:
    """Learn a subclass's always-prepared spells and add them to the prepared mark."""
    if not subclass.always_prepared:
        return
    spell_ids = [
        spell
        for spell_level, spells in subclass.spells.items()
        if spell_level <= level
        for spell in spells
    ]
    for spell_id in spell_ids:
        _learn(ctx, character, spell_id, cause=f"{subclass.id} spells")
    if not spell_ids:
        return

    def action(hc: HookContext) -> None:
        found = hc.character(character)
        existing = [str(item) for item in found.marks.get(ALWAYS_PREPARED_MARK) or []]
        merged = list(dict.fromkeys([*existing, *spell_ids]))
        hc.set_mark(
            found.name,
            ALWAYS_PREPARED_MARK,
            merged,
            f"{found.name} always has {len(merged)} subclass spells prepared.",
        )

    ctx.world.with_hook_context(action)


def apply_subclass_pick(
    character: str, pick: Any, choice: str, ctx: ToolContext, class_choice: str = ""
) -> dict[str, Any]:
    """Choose a subclass: learn its marker and every subclass feature gained so far. The
    subclass must belong to the class this level is being taken in, so a banked pick cannot be
    spent on another class's path."""
    progression = require_progression(ctx.world)
    found = _read_character(character, ctx)
    subclass_key = choice.removeprefix("subclass-")
    subclass = progression.subclasses.get(subclass_key)
    if subclass is None:
        subclass = progression.subclasses.get(choice)
    if subclass is None:
        raise InvalidInput(f"there is no subclass named {subclass_key!r}")
    chosen_class = str(class_choice).strip().casefold() or class_id(found)
    if subclass.class_id != chosen_class:
        raise InvalidInput(
            f"{found.name} is advancing {chosen_class.title()}, not {subclass.class_id.title()}"
        )
    if subclass.class_id not in class_levels_of(found):
        raise InvalidInput(f"{found.name} has no {subclass.class_id.title()} level")
    rules = progression.classes.get(subclass.class_id)
    level = _class_level(found, rules) if rules is not None else _level(found)
    marker = _subclass_marker(subclass)
    if marker in ctx.world.character.features:
        choice = marker
    result = _learn(ctx, character, choice, cause="subclass")
    for feature_level, feature_ids in subclass.features.items():
        if feature_level <= level:
            for feature_id in feature_ids:
                _learn(ctx, character, feature_id, cause=f"{subclass.id} level {feature_level}")
    _learn_always_prepared(ctx, character, subclass, level)
    remaining = ctx.world.adjust_counter(character, pick.counter, -1, reason="spending a pick")
    return {**result, pick.counter: remaining["value"]}


def apply_expertise_pick(
    character: str, pick: Any, choice: str, ctx: ToolContext
) -> dict[str, Any]:
    """Double the chosen skill's proficiency by raising it to its current level plus PB."""
    spec = ctx.world.character
    found = _read_character(character, ctx)
    skill_id = choice.removeprefix("expertise-")
    if skill_id not in spec.skills:
        raise InvalidInput(f"{choice!r} is not an expertise option")
    current_level = spec.skill_level(found.skills, skill_id)
    bonus = proficiency_bonus(_stored_level(found))
    new_level = min(
        current_level + bonus, spec.skill_progression.maximum if spec.skill_progression else 20
    )
    result = ctx.world.raise_skill(character, skill_id, new_level, cause="expertise")
    remaining = ctx.world.adjust_counter(character, pick.counter, -1, reason="spending a pick")
    return {**result, pick.counter: remaining["value"]}


def _option(feature: Feature) -> dict[str, Any]:
    return {
        "id": feature.id,
        "name": feature.name,
        "description": feature.description,
        "rank": feature.rank,
        "repeatable": feature.repeatable,
    }


# --- concentration ------------------------------------------------------------------------


def concentration_state(character: Any) -> tuple[str, str, list[dict[str, Any]]]:
    """The spell a character is maintaining, its name, and the damage saves still due. A mark
    recorded before saves were tracked is the bare spell id and reports no name."""
    held = character.marks.get(CONCENTRATION_MARK)
    if isinstance(held, Mapping):
        saves = [dict(entry) for entry in held.get("saves") or () if isinstance(entry, Mapping)]
        return str(held.get("id") or ""), str(held.get("name") or ""), saves
    return (str(held or ""), "", [])


def _concentration_value(
    spell_id: str,
    spell_name: str,
    saves: Sequence[Mapping[str, Any]] = (),
    conditions: Sequence[str] = (),
    targets: Sequence[str] = (),
    condition_defense: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """The mark value for a concentration spell, with the saves it still owes and the
    conditions it placed on its targets."""
    value: dict[str, Any] = {"id": spell_id, "name": spell_name}
    if saves:
        value["saves"] = [dict(entry) for entry in saves]
    if conditions:
        value["conditions"] = list(conditions)
    if targets:
        value["targets"] = list(targets)
    if condition_defense:
        value["condition_defense"] = {
            str(key): int(amount) for key, amount in condition_defense.items() if amount
        }
    return value


def _spell_effects(held: Any) -> tuple[list[str], list[str]]:
    """The conditions a held concentration mark lists and their targets. A mark recorded
    before spells imposed conditions, or one that only names its spell id, has none."""
    if not isinstance(held, Mapping):
        return [], []
    conditions = [str(item) for item in held.get("conditions") or ()]
    targets = [str(item) for item in held.get("targets") or ()]
    return conditions, targets


def _end_spell_conditions(db: Session, campaign_id: int, held: Any) -> None:
    """End the conditions a concentration spell placed on its targets. The mark carries them,
    so every way concentration ends, including a failed save or a long rest, removes them.
    The conditions are spell effects, so they end by magic and have no on-end ops."""
    conditions, targets = _spell_effects(held)
    if not conditions or not targets:
        return
    defense = held.get("condition_defense") if isinstance(held, Mapping) else None
    defense_bonus = {
        str(key): int(amount)
        for key, amount in (defense.items() if isinstance(defense, Mapping) else ())
        if isinstance(amount, int) and not isinstance(amount, bool)
    }
    state = load_state(db, campaign_id)
    for target in targets:
        character = state.characters.get(name_key(target))
        if character is None:
            continue
        for condition in conditions:
            if condition in character.conditions:
                record(
                    db,
                    campaign_id,
                    ConditionEnded(
                        name=character.name,
                        condition=condition,
                        how="magic",
                        defense_bonus=defense_bonus.get(condition, 0),
                    ),
                )


def _end_concentration_record(db: Session, campaign_id: int, character: Any, text: str) -> None:
    """Clear a concentration mark and end the conditions its spell placed, from a plain event
    context."""
    _end_spell_conditions(db, campaign_id, character.marks.get(CONCENTRATION_MARK))
    record(
        db,
        campaign_id,
        MarkSet(name=character.name, key=CONCENTRATION_MARK, value=None, text=text),
    )


def _clear_concentration(hc: HookContext, character: Any, text: str) -> None:
    """Clear a concentration mark and end the conditions its spell placed, from a hook."""
    db, campaign_id = hc.session()
    _end_spell_conditions(db, campaign_id, character.marks.get(CONCENTRATION_MARK))
    hc.set_mark(character.name, CONCENTRATION_MARK, None, text)


def _spell_name(spec: CharacterSpec, spell_id: str) -> str:
    feature = spec.features.get(spell_id)
    return feature.name if feature is not None else spell_id


def concentration_save_dc(amount: int) -> int:
    """The Constitution save damage forces: DC 10 or half the damage, whichever is higher, up
    to 30."""
    return min(CONCENTRATION_SAVE_MAX, max(CONCENTRATION_SAVE_BASE, amount // 2))


def damage_taken(
    db: Session,
    campaign_id: int,
    name: str,
    amount: int,
    cause: str,
    *,
    spec: CharacterSpec | None = None,
    rng: random.Random | None = None,
    plus: str = "sum",
) -> dict[str, Any]:
    """The Constitution save a concentrating character must make after taking damage: DC 10 or
    half the damage, whichever is higher, up to 30. An NPC's save is rolled here. A player
    character's save is left for the player, and the result names the DC and cause to pass to
    player_save. Damage that has already defeated the character ends Concentration instead."""
    character = load_state(db, campaign_id).characters.get(name_key(name))
    if character is None or amount < 1:
        return {}
    spell_id, spell_name, saves = concentration_state(character)
    if not spell_id:
        return {}
    if not spell_name and spec is not None:
        spell_name = _spell_name(spec, spell_id)
    label = spell_name or spell_id
    if character.dead or character.defeated:
        fate = "die" if character.dead else "fall unconscious"
        _end_concentration_record(
            db,
            campaign_id,
            character,
            f"{character.name}'s Concentration on {label} ends as they {fate}.",
        )
        db.commit()
        return {
            "concentration": {
                "spell": label,
                "save": "con",
                "ended": True,
                "reason": "dead" if character.dead else "unconscious",
            }
        }
    dc = concentration_save_dc(amount)
    if character.kind != PC_KIND:
        bonus = _npc_save_bonus(character, spec)
        rolled = rng.randint(1, 20) if rng is not None else random.randint(1, 20)
        total = rolled + bonus
        passed = total >= dc
        record(
            db,
            campaign_id,
            CharacterSaved(
                name=character.name,
                stat="con",
                roll=rolled,
                score=dc,
                passed=passed,
                cause=f"concentration ({label})",
                bonus=bonus,
            ),
        )
        record(
            db,
            campaign_id,
            EffectNoted(
                name=character.name,
                text=(
                    f"{character.name}'s Constitution save: {rolled} "
                    f"{'+' if bonus >= 0 else '-'} {abs(bonus)} = {total} against DC {dc} "
                    f"({'success' if passed else 'failure'}) to hold Concentration on {label}."
                ),
            ),
        )
        if not passed:
            _end_concentration_record(
                db,
                campaign_id,
                character,
                f"{character.name}'s Concentration on {label} ends.",
            )
        db.commit()
        return {
            "concentration": {
                "spell": label,
                "save": "con",
                "dc": dc,
                "roll": rolled,
                "bonus": bonus,
                "total": total,
                "passed": passed,
                "ended": not passed,
            }
        }
    entry = {"dc": dc, "cause": f"{CONCENTRATION_MARK} ({label}) after {cause}"}
    conditions, targets = _spell_effects(character.marks.get(CONCENTRATION_MARK))
    record(
        db,
        campaign_id,
        MarkSet(
            name=character.name,
            key=CONCENTRATION_MARK,
            value=_concentration_value(spell_id, label, [*saves, entry], conditions, targets),
            text=(
                f"{character.name} must make a DC {dc} Constitution save to hold "
                f"Concentration on {label}."
            ),
        ),
    )
    db.commit()
    return {
        "concentration": {
            "spell": label,
            "save": "con",
            "dc": dc,
            "cause": entry["cause"],
            "pending": True,
        }
    }


def condition_gained(db: Session, campaign_id: int, name: str, condition: str, cause: str) -> None:
    """A condition that includes Incapacitated breaks Concentration."""
    if condition not in INCAPACITATING_CONDITIONS:
        return
    character = load_state(db, campaign_id).characters.get(name_key(name))
    if character is None:
        return
    spell_id, spell_name, _saves = concentration_state(character)
    if not spell_id:
        return
    _end_concentration_record(
        db,
        campaign_id,
        character,
        (
            f"{character.name}'s Concentration on {spell_name or spell_id} ends "
            f"({condition.title()})."
        ),
    )


def _resolve_concentration_save(
    db: Session, campaign_id: int, name: str, cause: str, passed: bool
) -> None:
    """Apply a player's concentration save. Only a save whose cause names concentration is
    taken up, so an ordinary Constitution save leaves a due concentration save alone. A
    failed save ends the spell even when the engine recorded no save, since the GM may call
    for one in their own words."""
    if "concentrat" not in cause.strip().casefold():
        return
    character = load_state(db, campaign_id).characters.get(name_key(name))
    if character is None:
        return
    spell_id, spell_name, saves = concentration_state(character)
    if not spell_id:
        return
    label = spell_name or spell_id
    dc: int | None = None
    remaining: list[dict[str, Any]] = []
    if saves:
        index = max(range(len(saves)), key=lambda at: int(saves[at].get("dc", 0)))
        dc = int(saves[index].get("dc", 0))
        remaining = [entry for at, entry in enumerate(saves) if at != index]
    if not passed:
        difficulty = f"the DC {dc} Constitution save" if dc is not None else "a Constitution save"
        _end_concentration_record(
            db,
            campaign_id,
            character,
            f"{character.name}'s Concentration on {label} ends (failed {difficulty}).",
        )
        return
    if not saves:
        return
    held = character.marks.get(CONCENTRATION_MARK)
    conditions, targets = _spell_effects(held)
    record(
        db,
        campaign_id,
        MarkSet(
            name=character.name,
            key=CONCENTRATION_MARK,
            value=_concentration_value(spell_id, label, remaining, conditions, targets),
            text=(
                f"{character.name} holds Concentration on {label}."
                if not remaining
                else f"{character.name} holds Concentration on {label}; "
                f"{len(remaining)} more save{'s' if len(remaining) != 1 else ''} due."
            ),
        ),
    )


def _npc_save_bonus(character: Any, spec: CharacterSpec | None) -> int:
    """An NPC's Constitution save bonus: its printed save, or its Constitution modifier."""
    printed = _printed_save(character, "con")
    if printed is not None:
        return printed
    if spec is not None:
        return _modifier(character, spec, "con")
    return (int(character.stats.get("con", 10)) - 10) // 2


def status(hc: HookContext, character: Any) -> list[str]:
    """Status lines for a character: concentration, any save it owes, and survival needs."""
    lines: list[str] = []
    spell_id, spell_name, saves = concentration_state(character)
    if spell_id:
        lines.append(f"Concentrating: {spell_name or spell_id}")
        if saves:
            dc = max(int(entry.get("dc", 0)) for entry in saves)
            lines.append(f"Concentration save due: DC {dc} Constitution")
    for mark, label in (
        (SURVIVAL_FOOD_MARK, "Hunger"),
        (SURVIVAL_WATER_MARK, "Thirst"),
    ):
        streak = character.marks.get(mark)
        if streak:
            lines.append(f"{label}: day {int(streak)}")
    return lines


# --- tools --------------------------------------------------------------------------------


def _dice_note(parts: Sequence[tuple[str, int]]) -> str:
    """The parenthetical a roll's log line adds for the dice a condition rolled, such as
    Bless's 1d4."""
    if not parts:
        return ""
    return "; " + ", ".join(f"{label} {amount:+d}" for label, amount in parts)


def roll_save(
    name: str,
    stat: str,
    dc: int,
    cause: str,
    ctx: ToolContext,
    roll: int = 0,
    roll_mode: str = "normal",
    force: bool = False,
) -> dict[str, Any]:
    """Roll an ability save against a DC, or take the player's roll, and record it."""
    spec = ctx.world.character
    stat_id = _ability_id(stat)
    difficulty = whole_number(dc, "dc", 1, 40)
    found = _read_character(name, ctx)
    ctx.world.require_effect_turn(found.name, "roll a save for", force=force)
    conditions = getattr(ctx.world, "conditions", None)
    bonus = _save_bonus(found, spec, require_progression(ctx.world), stat_id)
    condition_bonus = condition_modifier(found, conditions, "save")
    bonus += condition_bonus
    auto_fail, condition_mode = save_outcome(found, conditions, stat_id)
    if roll_mode == "normal":
        roll_mode = condition_roll_mode(found, conditions, "save")
    if condition_mode != "normal":
        roll_mode = condition_mode
    mode = _roll_mode(roll_mode)
    if auto_fail:
        rolled = whole_number(roll, "roll", 1, 20) if roll else 1
    elif roll:
        rolled = whole_number(roll, "roll", 1, 20)
        if mode != "normal":
            _, second = roll_mode_values("1d20", ctx.world.rng, mode="normal")
            rolled = max(rolled, second) if mode == "advantage" else min(rolled, second)
    else:
        _, rolled = roll_mode_values("1d20", ctx.world.rng, mode=mode)
    dice_total, dice_parts = condition_dice(
        found, conditions, "save", ctx.world.rng, plus=ctx.world.plus
    )
    bonus += dice_total
    total = rolled + bonus
    passed = not auto_fail and total >= difficulty

    def action(hc: HookContext) -> None:
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            CharacterSaved(
                name=found.name,
                stat=stat_id,
                roll=rolled,
                score=difficulty,
                passed=passed,
                cause=cause,
                automatic=auto_fail,
                bonus=bonus,
            ),
        )
        record(
            db,
            campaign_id,
            EffectNoted(
                name=found.name,
                text=(
                    f"{found.name} automatically fails their {ABILITY_NAMES[stat_id]} save "
                    f"against DC {difficulty} ({'success' if passed else 'failure'})."
                    if auto_fail
                    else (
                        f"{found.name}'s {ABILITY_NAMES[stat_id]} save: {rolled} "
                        f"{'+' if bonus >= 0 else '-'} {abs(bonus)} = {total} against DC "
                        f"{difficulty} ({'success' if passed else 'failure'}{_dice_note(dice_parts)})."
                    )
                ),
            ),
        )
        if stat_id == "con":
            _resolve_concentration_save(db, campaign_id, found.name, cause, passed)
        db.commit()

    ctx.world.with_hook_context(action)
    result: dict[str, Any] = {
        "character": found.name,
        "stat": stat_id,
        "roll": rolled,
        "bonus": bonus,
        "total": total,
        "dc": difficulty,
        "passed": passed,
        "roll_mode": mode,
    }
    if dice_parts:
        result["condition_dice"] = [
            {"condition": label, "amount": amount} for label, amount in dice_parts
        ]
    if auto_fail:
        result["automatic"] = True
    return result


def death_save(name: str, ctx: ToolContext, roll: int = 0) -> dict[str, Any]:
    """Roll a death save for a player character at 0 hit points."""
    found = _read_character(name, ctx)
    if found.kind != PC_KIND:
        raise InvalidInput("death saves are for player characters")
    if found.dead:
        raise InvalidInput(f"{found.name} is already dead")
    if current(found, "hp") > 0:
        raise InvalidInput(f"{found.name} is not at 0 hit points")
    rolled = whole_number(roll, "roll", 1, 20) if roll else roll_total("1d20", ctx.world.rng)
    failures = found.counters.get("death_saves", 0)
    successes = found.counters.get("death_successes", 0)
    outcome = "success" if rolled >= 10 else "failure"
    if rolled == 20:
        outcome = "revived"
    elif rolled == 1:
        outcome = "critical failure"
    if outcome == "revived":
        _record_death_save(ctx, found.name, rolled, True, "a natural 20 restores 1 hit point")
        ctx.world.restore_stat(found.name, "hp", 1, cause="a natural 20 on a death save")
        _reset_death_saves(ctx, found.name)
        _record_stabilized(ctx, found.name, by="a natural 20 on a death save")
        _record_recovered(ctx, found.name, "A natural 20 on a death save brings them around.")
        return {
            "character": found.name,
            "roll": rolled,
            "outcome": outcome,
            "failures": 0,
            "successes": 0,
        }
    gain = 2 if rolled == 1 else 0
    if outcome == "success":
        successes += 1
        _adjust_death_counter(ctx, found.name, "death_successes", 1)
    else:
        failures += 1 + gain
        _adjust_death_counter(ctx, found.name, "death_saves", 1 + gain)
    _record_death_save(ctx, found.name, rolled, outcome == "success", outcome)
    if failures >= 3:

        def action(hc: HookContext) -> None:
            db, campaign_id = hc.session()
            record(
                db, campaign_id, CharacterDied(name=found.name, cause="three failed death saves")
            )
            db.commit()

        ctx.world.with_hook_context(action)
        _reset_death_saves(ctx, found.name)
        return {
            "character": found.name,
            "roll": rolled,
            "outcome": "dead",
            "failures": 3,
            "successes": successes,
        }
    if successes >= 3:
        _record_stabilized(ctx, found.name, by="three successful death saves")
        _reset_death_saves(ctx, found.name)
        return {
            "character": found.name,
            "roll": rolled,
            "outcome": "stable",
            "failures": failures,
            "successes": 3,
        }
    return {
        "character": found.name,
        "roll": rolled,
        "outcome": outcome,
        "failures": failures,
        "successes": successes,
    }


def _record_recovered(ctx: ToolContext, name: str, explanation: str) -> None:
    def action(hc: HookContext) -> None:
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            CharacterRecovered(name=name, explanation=explanation, consequence=""),
        )
        db.commit()

    ctx.world.with_hook_context(action)


def _record_death_save(ctx: ToolContext, name: str, roll: int, passed: bool, cause: str) -> None:
    def action(hc: HookContext) -> None:
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            CharacterSaved(
                name=name, stat="death", roll=roll, score=10, passed=passed, cause=cause
            ),
        )
        db.commit()

    ctx.world.with_hook_context(action)


def _record_stabilized(ctx: ToolContext, name: str, *, by: str) -> None:
    def action(hc: HookContext) -> None:
        db, campaign_id = hc.session()
        record(db, campaign_id, CharacterStabilized(name=name, by=by))
        db.commit()

    ctx.world.with_hook_context(action)


def _adjust_death_counter(ctx: ToolContext, name: str, counter: str, amount: int) -> None:
    if counter in prog_counter_ids(ctx):
        ctx.world.adjust_counter(name, counter, amount)


def _reset_death_saves(ctx: ToolContext, name: str) -> None:
    found = _read_character(name, ctx)
    for counter in ("death_saves", "death_successes"):
        value = found.counters.get(counter, 0)
        if value and counter in prog_counter_ids(ctx):
            ctx.world.adjust_counter(name, counter, -value)


def spend_hit_die(name: str, ctx: ToolContext, die: str = "") -> dict[str, Any]:
    """Spend one Hit Point Die on a short rest and heal its roll plus Constitution."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    found = _read_character(name, ctx)
    if found.counters.get("hit_dice", 0) <= 0:
        raise InvalidInput(f"{found.name} has no Hit Point Dice left")
    if current(found, "hp") <= 0:
        raise InvalidInput(f"{found.name} is at 0 hit points and must stabilize first")
    pools = dict(getattr(found, "hit_dice_pools", None) or {})
    if not pools:
        primary = progression.classes.get(class_id(found))
        if primary is not None:
            pools = {f"d{primary.hit_die}": int(found.counters.get("hit_dice", 0))}
    if not pools:
        raise InvalidInput(f"{found.name} has no Hit Point Dice to spend")
    wanted = die.strip().casefold()
    if wanted:
        if not wanted.startswith("d"):
            wanted = f"d{wanted}"
        if wanted not in pools or pools[wanted] < 1:
            options = ", ".join(sorted(key for key, count in pools.items() if count > 0)) or "none"
            raise InvalidInput(f"{found.name} has no {wanted} Hit Point Dice; available: {options}")
        chosen_die = wanted
    else:
        primary = progression.classes.get(class_id(found))
        preferred = f"d{primary.hit_die}" if primary is not None else ""
        if pools.get(preferred, 0) > 0:
            chosen_die = preferred
        else:
            available = sorted(
                (key for key, count in pools.items() if count > 0),
                key=lambda key: int(key[1:]),
                reverse=True,
            )
            if not available:
                raise InvalidInput(f"{found.name} has no Hit Point Dice to spend")
            chosen_die = available[0]
    if current(found, "hp") >= int(found.stats.get("hp", 0)):
        raise InvalidInput(
            f"{found.name} is already at full hit points; no Hit Point Die is needed"
        )
    sides = int(chosen_die[1:])
    rolled = roll_total(f"1d{sides}", ctx.world.rng)
    healed = max(1, rolled + _modifier(found, spec, "con"))
    remaining_pools = dict(pools)
    remaining_pools[chosen_die] = max(0, remaining_pools.get(chosen_die, 0) - 1)
    ctx.world.adjust_counter(name, "hit_dice", -1)

    def record_pools(hc: HookContext) -> None:
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            HitDicePoolsSet(name=found.name, pools=remaining_pools, spent=chosen_die),
        )
        db.commit()

    ctx.world.with_hook_context(record_pools)
    result = ctx.world.restore_stat(name, "hp", healed, cause="spending a Hit Point Die")
    return {
        "character": found.name,
        "hit_die": chosen_die,
        "roll": rolled,
        "healed": healed,
        "hit_dice_left": found.counters.get("hit_dice", 1) - 1,
        **result,
    }


def attune_item(character: str, item: str, ctx: ToolContext) -> dict[str, Any]:
    """Attune to a carried magic item during a short rest. A character holds at most three
    attunements."""
    spec = ctx.world.character
    found = _read_character(character, ctx)
    feature = _item_feature(spec, item)
    if "attunement" not in (feature.description or "").casefold():
        raise InvalidInput(f"{feature.name} does not require attunement")
    if not any(same_item_name(carried.name, feature.name) for carried in found.items):
        raise InvalidInput(f"{found.name} does not carry {feature.name}")
    attuned = [str(entry) for entry in found.marks.get(ATTUNED_MARK) or []]
    if feature.id in attuned or feature.name in attuned:
        return {"character": found.name, "attuned": attuned, "already": True}
    if len(attuned) >= 3:
        raise InvalidInput(f"{found.name} is already attuned to three items")

    def action(hc: HookContext) -> None:
        current = hc.character(character)
        names = [*attuned, feature.name]
        hc.set_mark(
            current.name,
            ATTUNED_MARK,
            names,
            f"{current.name} attunes to {feature.name}.",
        )

    ctx.world.with_hook_context(action)
    return {
        "character": found.name,
        "attuned": [*attuned, feature.name],
        "item": feature.id,
    }


def unattune_item(character: str, item: str, ctx: ToolContext) -> dict[str, Any]:
    """End an attunement to a magic item."""
    spec = ctx.world.character
    found = _read_character(character, ctx)
    feature = _item_feature(spec, item)
    attuned = [str(entry) for entry in found.marks.get(ATTUNED_MARK) or []]
    remaining = [entry for entry in attuned if entry not in {feature.id, feature.name}]
    if len(remaining) == len(attuned):
        raise InvalidInput(f"{found.name} is not attuned to {feature.name}")

    def action(hc: HookContext) -> None:
        current = hc.character(character)
        hc.set_mark(
            current.name,
            ATTUNED_MARK,
            remaining or None,
            f"{current.name} ends the attunement to {feature.name}.",
        )

    ctx.world.with_hook_context(action)
    return {"character": found.name, "attuned": remaining, "item": feature.id}


def _item_feature(spec: CharacterSpec, item: str) -> ItemTemplate:
    wanted = item.strip().casefold()
    matches = [
        entry
        for entry in spec.items.values()
        if entry.id.casefold() == wanted or entry.name.casefold() == wanted
    ]
    if not matches:
        raise InvalidInput(f"there is no item named {item!r}")
    if len(matches) > 1:
        raise InvalidInput(f"{item!r} is ambiguous; give the item id")
    return matches[0]


def choose_land(character: str, land: str, ctx: ToolContext) -> dict[str, Any]:
    """Choose the land whose Circle spells a Circle of the Land druid has prepared."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    found = _read_character(character, ctx)
    rules = _class_rules(found, progression)
    chosen_subclass = subclass_id(found, spec, progression)
    if chosen_subclass is None:
        raise InvalidInput(f"{found.name} has no subclass")
    subclass = progression.subclasses[chosen_subclass]
    wanted = land.strip().casefold()
    if wanted not in subclass.land_spells:
        raise InvalidInput(
            f"{found.name}'s subclass has no land {land!r}; choose one of "
            + ", ".join(sorted(subclass.land_spells))
        )
    level = _level(found)
    spell_ids = [
        spell
        for spell_level, spells in subclass.land_spells[wanted].items()
        if spell_level <= level
        for spell in spells
    ]
    for spell_id in spell_ids:
        _learn(ctx, character, spell_id, cause=f"{wanted} land spells")

    def action(hc: HookContext) -> None:
        current = hc.character(character)
        hc.set_mark(
            current.name,
            LAND_MARK,
            wanted,
            f"{current.name} chooses the {wanted} land for the Circle spells.",
        )
        hc.set_mark(
            current.name,
            ALWAYS_PREPARED_MARK,
            spell_ids or None,
            f"{current.name} always has the {wanted} land spells prepared.",
        )

    ctx.world.with_hook_context(action)
    return {
        "character": found.name,
        "land": wanted,
        "spells": spell_ids,
        "class": rules.id,
    }


def award_xp(
    character: str,
    amount: int,
    ctx: ToolContext,
    cause: str = "",
    *,
    award: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Award experience for a challenge overcome: a defeated encounter, a completed quest, or
    any other goal. A challenge is paid once: give every award a unique key, and an identical
    amount already paid that day needs `force`. Levels are taken on the advancement page once
    the total reaches the next threshold. A campaign that levels by milestone does not count
    experience; milestone_level is used instead."""
    found = _read_character(character, ctx)
    gained = whole_number(amount, "amount", 1, 1_000_000)
    rules = next(iter(ctx.world.level_ups.values()), None)
    if rules is not None and rules.leveling_option:
        progress = rules.progress(ctx.world.campaign_options(), found.counters, ctx.world.counters)
        if progress.milestone:
            raise InvalidInput(
                "this campaign uses milestone leveling; call milestone_level instead"
            )
    reason = " ".join(cause.split())
    if not reason:
        raise InvalidInput("say what earned the experience, in a few words")
    return ctx.world.award_experience(
        found.name,
        gained,
        reason,
        award=award,
        force=force,
        daily_guard=True,
    )


def award_encounter_xp(
    ctx: ToolContext,
    *,
    amount: int = 0,
    cause: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Pay the experience for an encounter that just ended. With no amount, the fallen foes'
    printed bestiary experience is the total; pass the total the adventure states when it gives
    one. The engine divides it evenly among the party's player characters, records the award so
    the encounter cannot be paid twice, and leaves hirelings out because they level with their
    employer."""
    rules = next(iter(ctx.world.level_ups.values()), None)
    if rules is not None and rules.leveling_option:
        options = ctx.world.campaign_options()
        if options.get(rules.leveling_option) == rules.milestone_value:
            raise InvalidInput(
                "this campaign uses milestone leveling; call milestone_level instead"
            )
    return ctx.world.award_encounter_experience(amount=amount, cause=cause, force=force)


def milestone_level(character: str, ctx: ToolContext, cause: str = "") -> dict[str, Any]:
    """Advance a player character at a milestone. The grant fills their experience to the next
    level's threshold, so the player takes the level and its choices on the advancement page.
    Refused in an experience-leveling campaign."""
    rules = next(iter(ctx.world.level_ups.values()), None)
    if rules is None or not rules.leveling_option:
        raise InvalidInput("this rule set has no milestone leveling")
    found = _read_character(character, ctx)
    if found.kind != PC_KIND or found.hireling:
        raise InvalidInput(
            f"{found.name} is not a player character; hirelings follow their employer's level"
        )
    if found.out_of_play:
        raise InvalidInput(f"{found.name} is out of play")
    progress = rules.progress(ctx.world.campaign_options(), found.counters, ctx.world.counters)
    if not progress.milestone:
        raise InvalidInput("this campaign uses experience leveling; award experience with award_xp")
    if progress.next_xp is None:
        raise InvalidInput(f"{found.name} is already at the highest level, {progress.max_level}")
    if progress.xp >= progress.next_xp:
        raise InvalidInput(
            f"{found.name} already has enough experience; take the level on the advancement page"
        )
    gained = progress.next_xp - progress.xp
    reason = cause or "a milestone"
    result = ctx.world.adjust_counter(character, rules.xp_counter, gained, reason)
    return {
        "character": found.name,
        "gained": gained,
        "xp": result["value"],
        "next_level": progress.level + 1,
        "cause": reason,
    }


def roll_initiative(ctx: ToolContext) -> dict[str, Any]:
    """Roll initiative for every combatant: d20 plus Dexterity, highest total first. A bestiary
    NPC keeps the initiative bonus printed in its statblock when one was stored. A character
    marked surprised, or one whose conditions impose initiative Disadvantage, rolls with
    Disadvantage; conditions granting Advantage roll with Advantage. Records the order before
    the first turn, so no player has to roll a separate initiative save."""

    def action(hc: HookContext) -> dict[str, Any]:
        state = hc.state()
        encounter = state.encounter
        if encounter is None:
            raise InvalidInput("there is no encounter to roll initiative for")
        if encounter.settled:
            raise InvalidInput("initiative is already set for this encounter")
        if encounter.round > 1:
            raise InvalidInput("initiative is rolled only at the start of an encounter")
        if encounter.acting is not None:
            raise InvalidInput(f"{encounter.acting} is taking a turn; finish it first")
        if not encounter.order:
            raise InvalidInput("there is no one in the encounter to roll initiative for")
        rolls: list[dict[str, Any]] = []
        conditions = getattr(ctx.world, "conditions", {})
        for name in encounter.order:
            character = state.characters.get(name_key(name))
            if character is None:
                continue
            bonus = _initiative_bonus(
                character,
                getattr(ctx.world, "monsters", {}),
                getattr(ctx.world, "features", {}),
            )
            mode = _initiative_roll_mode(character, conditions)
            _dice, roll = roll_mode_values("1d20", ctx.world.rng, mode=mode)
            rolls.append(
                {
                    "name": character.name,
                    "dice": "1d20",
                    "roll": roll,
                    "bonus": bonus,
                    "bonus_label": "Initiative",
                    "total": roll + bonus,
                    "roll_mode": mode,
                }
            )
        if not rolls:
            raise InvalidInput("there is no one in the encounter to roll initiative for")
        order = [
            entry["name"]
            for entry in sorted(
                rolls,
                key=lambda entry: (-int(entry["total"]), encounter.order.index(entry["name"])),
            )
        ]
        db, campaign_id = hc.session()
        record(db, campaign_id, InitiativeSettled(order=order, rolls=rolls, individual=True))
        db.commit()
        return {"order": order, "rolls": rolls}

    return ctx.world.with_hook_context(action)


def _initiative_bonus(character: Any, monsters: Any = None, features: Any = None) -> int:
    """Dexterity for a player character; a bestiary NPC's printed initiative bonus when known."""
    if character.kind != PC_KIND and monsters:
        template = next(
            (
                monster
                for monster in monsters.values()
                if monster.name.casefold() == str(character.creature).casefold()
            ),
            None,
        )
        if template is not None:
            return int(template.initiative_bonus)
    printed = character.stats.get("initiative_bonus")
    if character.kind != PC_KIND and printed is not None:
        return int(printed)
    dex = int(character.stats.get("dex", 10))
    bonus = (dex - 10) // 2
    # A feature such as Alert may add a flat bonus or the proficiency bonus; the data says how.
    for feature_id in character.features:
        feature = (features or {}).get(feature_id)
        if feature is None:
            continue
        bonus += int(getattr(feature, "initiative_bonus", 0) or 0)
        if getattr(feature, "initiative_proficient", False):
            bonus += proficiency_bonus(_stored_level(character))
    return bonus


def _initiative_roll_mode(character: Any, conditions: Mapping[str, Any] | None) -> str:
    """Initiative's roll mode: the rule set's surprise marker and the character's conditions
    combine, and opposing Advantage and Disadvantage cancel, as the d20 rules do."""
    modes: list[str] = []
    if conditions:
        mode = condition_roll_mode(character, conditions, "initiative")
        if mode != "normal":
            modes.append(mode)
    surprise = str(getattr(character, "surprised_initiative", "") or "")
    if surprise:
        modes.append(surprise)
    if "advantage" in modes and "disadvantage" in modes:
        return "normal"
    if "advantage" in modes:
        return "advantage"
    return "disadvantage" if "disadvantage" in modes else "normal"


def end_concentration(name: str, ctx: ToolContext) -> dict[str, Any]:
    """End the concentration spell a character is maintaining, such as when they choose to stop or
    fail a Constitution save against damage."""

    spec = ctx.world.character

    def action(hc: HookContext) -> dict[str, Any]:
        found = hc.character(name)
        spell_id, spell_name, _saves = concentration_state(found)
        if spell_id:
            _clear_concentration(
                hc,
                found,
                f"{found.name} stops concentrating on {spell_name or _spell_name(spec, spell_id)}.",
            )
        return {"character": found.name, "ended": spell_id or None}

    return ctx.world.with_hook_context(action)


def resolve_hazard(
    hazard: str,
    targets: Sequence[str],
    ctx: ToolContext,
    save: str = "",
    dc: int = 0,
    damage: str = "",
    half_on_save: bool = False,
    condition: str = "",
    stat: str = "",
    cause: str = "",
    save_modifier: int = 0,
) -> dict[str, Any]:
    """Resolve a D&D hazard against NPCs with d20 + save bonus against the listed DC. Player
    characters roll their own save, so naming one is refused. Use this for a trap, breath
    weapon, falling rocks, or any area effect; characters that fail take damage and the named
    condition."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    difficulty = whole_number(dc, "dc", 1, 40) if save else 0
    if save and not difficulty:
        raise InvalidInput("a hazard save needs a DC")
    if half_on_save and not (save and damage):
        raise InvalidInput("half_on_save needs a save and damage")
    if not save and not damage and not condition:
        raise InvalidInput("a hazard needs a save, damage, or a condition")
    stat_id = _ability_id(stat) if stat else "hp"
    if stat_id != "hp":
        raise InvalidInput("D&D hazards take hit points; leave stat out or give hp")
    amount_formula = damage.strip()
    if amount_formula and not (amount_formula.isdigit() or is_formula(amount_formula)):
        raise InvalidInput("hazard damage must be dice such as 1d6, or a whole number")
    names = [str(target).strip() for target in targets if str(target).strip()]
    if not names:
        raise InvalidInput("a hazard needs at least one target")
    reason = cause.strip() or hazard
    results: list[dict[str, Any]] = []
    for target in names:
        found = _read_character(target, ctx)
        if found.kind == PC_KIND:
            raise InvalidInput(
                f"{found.name} is a player character; call player_save then apply the result"
            )
        result: dict[str, Any] = {"target": found.name}
        passed = False
        if save:
            stat = _ability_id(save)
            bonus = _save_bonus(found, spec, progression, stat) + save_modifier
            bonus += condition_modifier(found, getattr(ctx.world, "conditions", None), "save")
            natural = ctx.world.rng.randint(1, 20)
            dice_total, dice_parts = condition_dice(
                found,
                getattr(ctx.world, "conditions", None),
                "save",
                ctx.world.rng,
                plus=ctx.world.plus,
            )
            bonus += dice_total
            total = natural + bonus
            passed = total >= difficulty
            result["save"] = {
                "stat": stat,
                "roll": natural,
                "bonus": bonus,
                "total": total,
                "dc": difficulty,
                "passed": passed,
            }
            if dice_parts:
                result["save"]["condition_dice"] = [
                    {"condition": label, "amount": amount} for label, amount in dice_parts
                ]
        if (not save or not passed) and condition:
            ctx.world.add_condition(found.name, condition, f"{reason}: {hazard}", hazard=True)
            result["condition"] = condition
        if damage and (not save or not passed or half_on_save):
            rolled = (
                int(amount_formula)
                if amount_formula.isdigit()
                else roll_total(amount_formula, ctx.world.rng, plus="sum")
            )
            taken = rolled // 2 if save and passed and half_on_save else rolled
            if taken:
                ctx.world.harm_character(
                    found.name, "hp", taken, f"{reason}: {hazard}", hazard=True
                )
            result["damage"] = taken
        results.append(result)
    return {"hazard": hazard, "results": results}


def spell_attack(
    name: str,
    spell: str,
    target: str,
    ctx: ToolContext,
    roll: int = 0,
    roll_mode: str = "normal",
    force: bool = False,
) -> dict[str, Any]:
    """Roll a spell attack: d20 plus proficiency bonus and the class's spellcasting ability
    modifier against the target's Armor Class. Use this for Fire Bolt, Guiding Bolt, Eldritch
    Blast, and any other spell that says “spell attack”; apply the spell's damage with
    harm_character after a hit."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    found = _read_character(name, ctx)
    _require_conscious(found, getattr(ctx.world, "conditions", None))
    _require_able_to_cast(found)
    feature = _find_spell(spec, spell)
    ctx.world.require_turn(found.name, f"attack with {feature.name}", force=force)
    rules = _spell_class_rules(found, feature, progression)
    if not _knows_spell(found, feature, progression, spec):
        raise InvalidInput(f"{found.name} does not know {feature.name}")
    if feature.rank > 0 and not _is_prepared(found, feature.id, progression, spec):
        raise InvalidInput(f"{found.name} has not prepared {feature.name}")
    struck = _read_character(target, ctx)
    if struck.name == found.name:
        raise InvalidInput("a spell attack needs a target other than the caster")
    _check_spell_targets(found, feature, [struck.name], "", ctx)
    if not force:
        in_encounter = ctx.world.with_hook_context(lambda hc: hc.state().encounter is not None)
        if not in_encounter:
            raise InvalidInput("start an encounter before making a spell attack at a creature")
        ctx.world.require_attack(found.name)
    slot_used = _spend_spell_attack_slot(found, feature, name, ctx, progression, rules, spec)
    conditions = getattr(ctx.world, "conditions", None)
    modes = [
        _roll_mode(roll_mode),
        condition_roll_mode(found, conditions, "attack"),
        attack_against_mode(struck, conditions, None),
    ]
    if "advantage" in modes and "disadvantage" in modes:
        mode = "normal"
    elif "advantage" in modes:
        mode = "advantage"
    elif "disadvantage" in modes:
        mode = "disadvantage"
    else:
        mode = "normal"
    if roll:
        natural = whole_number(roll, "roll", 1, 20)
        if mode != "normal":
            _, second = roll_mode_values("1d20", ctx.world.rng, mode="normal")
            natural = max(natural, second) if mode == "advantage" else min(natural, second)
    else:
        _, natural = roll_mode_values("1d20", ctx.world.rng, mode=mode)
    modifier = _modifier(found, spec, _spellcasting_ability(found, feature, spec, rules))
    bonus = proficiency_bonus(_stored_level(found)) + modifier
    dice_total, dice_parts = condition_dice(
        found, getattr(ctx.world, "conditions", None), "attack", ctx.world.rng, plus=ctx.world.plus
    )
    bonus += dice_total
    total = natural + bonus
    hit = total >= struck.armor
    result = {
        "character": found.name,
        "spell": feature.name,
        "target": struck.name,
        "roll": natural,
        "bonus": bonus,
        "total": total,
        "target_ac": struck.armor,
        "hit": hit,
        "roll_mode": mode,
        "slot_level": slot_used or None,
    }
    if dice_parts:
        result["condition_dice"] = [
            {"condition": label, "amount": amount} for label, amount in dice_parts
        ]

    def action(hc: HookContext) -> dict[str, Any]:
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            SpellAttackMade(
                name=found.name,
                spell=feature.name,
                target=struck.name,
                roll=natural,
                bonus=bonus,
                total=total,
                target_ac=struck.armor,
                hit=hit,
            ),
        )
        record(
            db,
            campaign_id,
            EncounterAttacked(
                name=found.name,
                weapon=feature.name,
                target=struck.name,
                hit=hit,
            ),
        )
        db.commit()
        return result

    return ctx.world.with_hook_context(action)


def use_class_resource(
    character: str,
    resource: str,
    ctx: ToolContext,
    amount: int = 1,
    cause: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Spend uses from a class resource pool, such as Rages, Focus Points, or Sorcery Points."""
    spec = ctx.world.character
    found = _read_character(character, ctx)
    _require_conscious(found, getattr(ctx.world, "conditions", None))
    if resource not in RESOURCE_COUNTERS:
        raise InvalidInput("resource must be one of: " + ", ".join(sorted(RESOURCE_COUNTERS)))
    if resource not in spec.counters or resource not in found.counters:
        raise InvalidInput(f"{found.name} has no {resource} pool")
    ctx.world.require_turn(found.name, f"spend {resource}", force=force)
    spent = whole_number(amount, "amount", 1, 100)
    if int(found.counters.get(resource, 0)) < spent:
        raise InvalidInput(f"{found.name} has no {resource} uses left")
    result = ctx.world.adjust_counter(character, resource, -spent)
    restored = _recover_arcane_slots(ctx, character, found) if resource == "arcane_recovery" else {}
    payload: dict[str, Any] = {
        "character": found.name,
        "resource": resource,
        "spent": spent,
        "remaining": result["value"],
        "cause": cause or f"spending {resource}",
    }
    if restored:
        payload["slots_restored"] = restored
    return payload


def use_feature(
    character: str, feature: str, ctx: ToolContext, cause: str = "", force: bool = False
) -> dict[str, Any]:
    """Use a class or species feature, spending its resource counter and turn resource."""
    spec = ctx.world.character
    found = _read_character(character, ctx)
    _require_conscious(found, getattr(ctx.world, "conditions", None))
    wanted = feature.strip().casefold()
    matches = [
        source
        for source in spec.features.values()
        if source.id.casefold() == wanted or source.name.casefold() == wanted
    ]
    if not matches:
        raise InvalidInput(f"there is no feature named {feature!r}")
    if len(matches) > 1:
        raise InvalidInput(f"{feature!r} is ambiguous; give the feature id")
    source = matches[0]
    if source.id not in found.features:
        raise InvalidInput(f"{found.name} does not have {source.name}")
    remaining: int | None = None
    if source.resource_counter and int(found.counters.get(source.resource_counter, 0)) < 1:
        raise InvalidInput(f"{found.name} has no {source.resource_counter.replace('_', ' ')} left")
    _spend_turn_resource(found, source, ctx, cause=cause or f"using {source.name}", force=force)
    if source.resource_counter:
        changed = ctx.world.adjust_counter(character, source.resource_counter, -1)
        remaining = int(changed["value"])
    if source.active_mark == RAGE_MARK:
        # Rage cannot be maintained alongside Concentration.
        def break_concentration(hc: HookContext) -> None:
            character_now = hc.character(found.name)
            spell_id, spell_name, _saves = concentration_state(character_now)
            if spell_id:
                _clear_concentration(
                    hc,
                    character_now,
                    f"{found.name}'s Concentration on {spell_name or spell_id} ends as "
                    f"{source.name} takes hold.",
                )

        ctx.world.with_hook_context(break_concentration)
    if source.active_mark:

        def mark(hc: HookContext) -> None:
            hc.set_mark(
                found.name,
                source.active_mark,
                True,
                f"{found.name} is using {source.name}.",
            )

        ctx.world.with_hook_context(mark)
    result: dict[str, Any] = {
        "character": found.name,
        "feature": source.id,
        "feature_name": source.name,
        "resource": source.resource_counter,
        "remaining": remaining,
        "turn_resource": source.turn_resource,
        "active_mark": source.active_mark,
    }
    if source.grants_action:
        granted = ctx.world.grant_extra_action(found.name)
        result["extra_action"] = granted["extra_actions"]
        result["action_note"] = (
            f"{found.name} has another action this turn, and it can be spent on anything, "
            "including another Attack action with all its attacks."
        )
    if source.temporary_defense_bonus or source.temporary_immunities:
        applied = ctx.world.apply_temporary_defense(
            found.name,
            source.temporary_defense_bonus,
            source=source.name,
            immunities=source.temporary_immunities,
        )
        result["armor_bonus"] = applied["bonus"]
        result["armor"] = applied["armor"]
        if source.temporary_immunities:
            result["immunities"] = list(source.temporary_immunities)
    if source.resource_counter == "arcane_recovery":
        restored = _recover_arcane_slots(ctx, character, found)
        if restored:
            result["slots_restored"] = restored
    return result


def _recover_arcane_slots(ctx: ToolContext, character: str, found: Any) -> dict[str, int]:
    """Arcane Recovery: regain expended spell slots whose total level is at most half the
    wizard's level rounded up, none above level 5. Higher slots are restored first."""
    progression = require_progression(ctx.world)
    levels = class_levels_of(found)
    wizard_level = levels.get("wizard", 0)
    if wizard_level < 1:
        return {}
    rules = progression.classes.get("wizard")
    if rules is None:
        return {}
    budget = (wizard_level + 1) // 2
    targets, _pact = _slot_targets(progression, rules, wizard_level, levels)
    restored: dict[str, int] = {}
    for index in range(min(5, len(targets)), 0, -1):
        counter = f"slot_{index}"
        maximum = targets.get(index, 0)
        current_value = int(found.counters.get(counter, 0))
        missing = max(0, maximum - current_value)
        while missing > 0 and budget >= index:
            ctx.world.adjust_counter(character, counter, 1, reason="Arcane Recovery")
            restored[counter] = restored.get(counter, 0) + 1
            budget -= index
            missing -= 1
    return restored


def cast_spell(
    name: str,
    spell: str,
    ctx: ToolContext,
    slot_level: int = 0,
    ritual: bool = False,
    force: bool = False,
    targets: Sequence[str] = (),
    center: str = "",
) -> dict[str, Any]:
    """Cast a known spell, spending a slot of the chosen level or the spell's own. A prepared
    spell with the Ritual tag can be cast as a ritual instead, taking 10 minutes and no slot.
    Every named target is measured against the spell's range and area before anything is spent."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    found = _read_character(name, ctx)
    _require_conscious(found, getattr(ctx.world, "conditions", None))
    _require_able_to_cast(found)
    feature = _find_spell(spec, spell)
    if not _knows_spell(found, feature, progression, spec):
        raise InvalidInput(f"{found.name} does not know {feature.name}")
    places = [str(target).strip() for target in targets if str(target).strip()]
    if feature.imposes and not places:
        raise InvalidInput(
            f"{feature.name} affects creatures: name them in targets before the cast spends "
            "anything"
        )
    _check_spell_targets(found, feature, places, center, ctx)
    rank = feature.rank
    rules = _spell_class_rules(found, feature, progression)
    is_ritual = "| ritual" in (feature.description or "").casefold()
    if rank == 0:
        if ritual:
            raise InvalidInput(f"{feature.name} is a cantrip, not a ritual")
        _spend_cast_resource(found, feature, ctx, force=force)
        return _cast_result(found, feature, 0, ctx, spec, rules, targets=places)
    # A class with Ritual Adept casts an unprepared ritual straight from its spellbook.
    adept_ritual = ritual and rules.ritual_adept and is_ritual
    if not adept_ritual and not _is_prepared(found, feature.id, progression, spec):
        raise InvalidInput(f"{found.name} has not prepared {feature.name}")
    if ritual:
        if not is_ritual:
            raise InvalidInput(f"{feature.name} has no Ritual tag")
        if slot_level:
            raise InvalidInput("a ritual cannot be cast at a higher level")
        _set_concentration(ctx, found, feature, spec, places)
        return _cast_result(found, feature, 0, ctx, spec, rules, ritual=True, targets=places)
    chosen_slot = whole_number(slot_level, "slot_level", 0, 9) if slot_level else rank
    if chosen_slot < rank:
        raise InvalidInput(
            f"{feature.name} is level {rank}; a level {chosen_slot} slot cannot cast it"
        )
    available = {index: found.counters.get(f"slot_{index}", 0) for index in range(1, 10)}
    levels = class_levels_of(found)
    warlock_level = levels.get("warlock", 0)
    pact_count = int(found.counters.get("pact_slots", 0))
    pact_level = progression.pact_slots[warlock_level - 1][1] if warlock_level else 0
    used = 0
    if available.get(chosen_slot, 0) > 0:
        used = chosen_slot
    elif len(levels) <= 1 and rules.casting == "pact":
        candidates = [index for index, count in available.items() if count > 0 and index >= rank]
        if candidates:
            used = max(candidates)
    pact_used = 0
    if not used and len(levels) > 1 and pact_count > 0 and pact_level >= rank:
        pact_used = pact_level
    if not used and not pact_used:
        # A lineage spell or similar feature can be cast once without a slot between long rests.
        free_feature = _free_cast_feature(found, spec, feature.id)
        free_used = [str(item) for item in found.marks.get(FREE_CAST_MARK) or []]
        if free_feature is not None and feature.id not in free_used:
            _spend_cast_resource(found, feature, ctx, force=force)

            def mark_free(hc: HookContext) -> None:
                hc.set_mark(
                    found.name,
                    FREE_CAST_MARK,
                    [*free_used, feature.id],
                    f"{found.name} casts {feature.name} without a spell slot.",
                )

            ctx.world.with_hook_context(mark_free)
            return _cast_result(found, feature, 0, ctx, spec, rules, targets=places)
        # Magic Initiate's level 1 spell can be cast once without a slot between long rests.
        magic_spells = found.feature_choices.get("feat-magic-initiate:spell", [])
        if feature.id in magic_spells and found.marks.get(MAGIC_INITIATE_MARK) != feature.id:
            _spend_cast_resource(found, feature, ctx, force=force)

            def mark(hc: HookContext) -> None:
                hc.set_mark(
                    found.name,
                    MAGIC_INITIATE_MARK,
                    feature.id,
                    f"{found.name} casts {feature.name} with Magic Initiate.",
                )

            ctx.world.with_hook_context(mark)
            return _cast_result(found, feature, 0, ctx, spec, rules, targets=places)
        raise InvalidInput(
            f"{found.name} has no spell slot of level {chosen_slot} or higher available"
        )
    _spend_cast_resource(found, feature, ctx, force=force)
    if pact_used:
        ctx.world.adjust_counter(name, "pact_slots", -1)
        _set_concentration(ctx, found, feature, spec, places)
        return _cast_result(found, feature, pact_used, ctx, spec, rules, targets=places)
    ctx.world.adjust_counter(name, f"slot_{used}", -1)
    _set_concentration(ctx, found, feature, spec, places)
    return _cast_result(found, feature, used, ctx, spec, rules, targets=places)


def prepare_spells(
    character: str, spells: Sequence[str], ctx: ToolContext, class_name: str = ""
) -> dict[str, Any]:
    """Prepare the leveled spells a caster can cast today. A wizard prepares from the spellbook;
    a cleric, druid, paladin, or ranger prepares from the class list; a bard, sorcerer, or warlock
    prepares from the spells they know. A multiclass caster names the class whose list this call
    prepares. Cantrips are always available and take no slot in the list."""
    progression = require_progression(ctx.world)
    spec = ctx.world.character
    chosen: list[str] = []
    for spell in spells:
        feature = _find_spell(spec, str(spell))
        if feature.rank == 0:
            raise InvalidInput(f"{feature.name} is a cantrip and is always available")
        chosen.append(feature.id)
    if len(set(chosen)) != len(chosen):
        raise InvalidInput("a prepared spell may not be listed twice")

    def check(hc: HookContext) -> dict[str, Any]:
        found = hc.character(character)
        rules = _class_rules(found, progression, class_name)
        if rules.casting == "none":
            raise InvalidInput(f"{found.name}'s class cannot cast spells")
        level = _class_level(found, rules)
        limit = rules.spells[level - 1] if 0 < level <= len(rules.spells) else 0
        max_rank = _max_rank_for(rules, progression, level)
        for spell_id in chosen:
            feature = spec.features[spell_id]
            if feature.rank > max_rank:
                raise InvalidInput(
                    f"{feature.name} is level {feature.rank}; {found.name} has no slot of that "
                    "level"
                )
            if spell_id in found.features:
                continue
            if not rules.prepares_from_list:
                raise InvalidInput(f"{found.name} does not know {feature.name}")
            class_spells = progression.spell_lists.get(rules.id, {}).get(feature.rank, ())
            if spell_id not in class_spells:
                raise InvalidInput(f"{feature.name} is not a {rules.id} spell")
        always = always_prepared_choices(spec, found)
        counted = [spell_id for spell_id in chosen if spell_id not in always]
        if len(counted) > limit:
            raise InvalidInput(
                f"{found.name} may prepare {limit} spells at level {level}, not {len(counted)}"
            )
        return {"limit": limit, "level": level, "class_id": rules.id}

    allowed = ctx.world.with_hook_context(check)
    for spell_id in chosen:
        _learn(ctx, character, spell_id, cause="preparing spells")
    names = ", ".join(spec.features[spell_id].name for spell_id in chosen) or "no spells"

    def write(hc: HookContext) -> dict[str, Any]:
        found = hc.character(character)
        class_key = str(allowed["class_id"])
        if class_name or len(class_levels_of(found)) > 1:
            associated = dict(found.marks.get(SPELL_CLASS_MARK) or {})
            for spell_id in chosen:
                associated[spell_id] = class_key
            hc.set_mark(
                found.name,
                SPELL_CLASS_MARK,
                associated,
                f"{found.name}'s prepared spells are assigned to their classes.",
            )
            by_class = dict(found.marks.get(PREPARED_BY_CLASS_MARK) or {})
            by_class[class_key] = list(chosen)
            union = list(
                dict.fromkeys(str(item) for spells in by_class.values() for item in spells)
            )
            hc.set_mark(
                found.name,
                PREPARED_BY_CLASS_MARK,
                by_class,
                f"{found.name}'s prepared spells are kept by class.",
            )
            hc.set_mark(
                found.name,
                PREPARED_MARK,
                union or None,
                f"{found.name} prepares {names}.",
            )
        else:
            hc.set_mark(
                found.name,
                PREPARED_MARK,
                chosen,
                f"{found.name} prepares {names}.",
            )
        return {
            "character": found.name,
            "prepared": chosen,
            "limit": allowed["limit"],
            "level": allowed["level"],
            "class": class_key,
        }

    return ctx.world.with_hook_context(write)


def _knows_spell(
    found: Any,
    feature: Feature,
    progression: DndProgression | None = None,
    spec: CharacterSpec | None = None,
) -> bool:
    """Whether a character knows a spell, including a class spell that is always prepared."""
    if found.features.get(feature.id, 0) > 0:
        return True
    return progression is not None and _is_prepared(found, feature.id, progression, spec)


def _is_prepared(
    found: Any,
    spell_id: str,
    progression: DndProgression | None = None,
    spec: CharacterSpec | None = None,
) -> bool:
    """Whether a leveled spell is prepared. A sheet recorded before preparation existed has no
    mark, so its known spells stay castable until the player prepares a list. Class and
    subclass always-prepared spells are always castable."""
    if spec is not None:
        for feature_id in found.features:
            feature = spec.features.get(feature_id)
            if feature is not None and feature.always_prepared and spell_id in feature.learn_spells:
                return True
        if spell_id in always_prepared_choices(spec, found):
            return True
    always = [str(item) for item in found.marks.get(ALWAYS_PREPARED_MARK) or []]
    if spell_id in always:
        return True
    if progression is not None:
        for class_key, level in class_levels_of(found).items():
            rules = progression.classes.get(class_key)
            if rules is not None and any(
                spell_id in spells
                for spell_level, spells in rules.always_prepared.items()
                if spell_level <= level
            ):
                return True
        # A Circle of the Land druid only has the spells of the land chosen for the day.
        if any(
            feature_id.startswith("subclass-circle-of-the-land") for feature_id in found.features
        ):
            current_land = str(found.marks.get(LAND_MARK, ""))
            for subclass in progression.subclasses.values():
                for land, land_levels in subclass.land_spells.items():
                    if any(spell_id in spells for spells in land_levels.values()):
                        return land == current_land
    prepared = found.marks.get(PREPARED_MARK)
    if prepared is None:
        return not found.marks.get(PREPARED_BY_CLASS_MARK)
    return spell_id in [str(item) for item in prepared]


def _set_concentration(
    ctx: ToolContext,
    found: Any,
    feature: Feature,
    spec: CharacterSpec,
    targets: Sequence[str] = (),
) -> None:
    """Record the concentration spell being maintained, ending any earlier one and the
    conditions its spell placed. A recast replaces the effect, so any save the old casting
    still owed is dropped. The mark carries the targets and conditions of a spell that
    imposes them, so ending concentration removes them."""
    if "duration: concentration" not in (feature.description or "").casefold():
        return
    imposed = [*feature.imposes, *feature.save_conditions]
    places = list(targets) if imposed else []

    def action(hc: HookContext) -> None:
        character = hc.character(found.name)
        current_id, current_name, _saves = concentration_state(character)
        if current_id:
            db, campaign_id = hc.session()
            _end_spell_conditions(db, campaign_id, character.marks.get(CONCENTRATION_MARK))
            if current_id != feature.id:
                old_name = current_name or _spell_name(spec, current_id)
                hc.set_mark(
                    found.name,
                    CONCENTRATION_MARK,
                    None,
                    f"{found.name} stops concentrating on {old_name}.",
                )
                current_id = ""
        condition_rules = getattr(ctx.world, "conditions", None) or {}
        condition_defense = {
            condition_id: condition_rules[condition_id].defense_bonus
            for condition_id in imposed
            if condition_id in condition_rules and condition_rules[condition_id].defense_bonus
        }
        value = _concentration_value(
            feature.id,
            feature.name,
            conditions=imposed,
            targets=places,
            condition_defense=condition_defense,
        )
        hc.set_mark(
            found.name,
            CONCENTRATION_MARK,
            value,
            (
                f"{found.name} concentrates on {feature.name}."
                if current_id != feature.id
                else f"{found.name} renews {feature.name}."
            ),
        )

    ctx.world.with_hook_context(action)


def _require_able_to_cast(found: Any) -> None:
    """Refuse a spell a raging character cannot cast, and a cast that would run past the
    Constitution save damage has already made due."""
    if found.marks.get(RAGE_MARK):
        raise InvalidInput(f"{found.name} can't cast spells while raging")
    spell_id, spell_name, saves = concentration_state(found)
    if saves:
        due = max(saves, key=lambda entry: int(entry.get("dc", 0)))
        raise InvalidInput(
            f"{found.name} owes a DC {due.get('dc')} Constitution save to hold Concentration "
            f"on {spell_name or spell_id}; call player_save first"
        )


def _spend_turn_resource(
    found: Any, feature: Feature, ctx: ToolContext, *, cause: str = "", force: bool = False
) -> None:
    """Spend a feature's turn resource when the character can spend it. An action or bonus
    action is spent on the character's own turn; a reaction is spent on any creature's turn,
    including another creature's. A character who has no turn for an action or bonus action is
    refused, so a spell or feature cannot resolve before its owner's turn is begun."""
    if not feature.turn_resource:
        return

    def read(hc: HookContext) -> tuple[bool, bool]:
        encounter = hc.state().encounter
        return encounter is not None, encounter is not None and found.name in encounter.order

    in_encounter, participant = ctx.world.with_hook_context(read)
    if feature.turn_resource == "reaction":
        if participant:
            # A player character's reaction is the player's choice: the tool layer asks before
            # anything is spent, and the confirmed offer runs this call again.
            ctx.world.use_turn_resource(
                found.name,
                "reaction",
                cause=cause or f"using {feature.name}",
                ask_reaction=ctx.ask_players,
                reaction_confirmed=ctx.reaction_confirmed,
            )
        return
    if force or not in_encounter:
        return
    # The next player character's turn may still be opening in the reply that began the
    # encounter; the action they take now is charged to that turn when it begins.
    ctx.world.require_turn(  # type: ignore[attr-defined]
        found.name, f"use {feature.name}"
    )
    ctx.world.use_turn_resource(
        found.name, feature.turn_resource, cause=cause or f"using {feature.name}"
    )


def _spend_cast_resource(
    found: Any, feature: Feature, ctx: ToolContext, *, force: bool = False
) -> None:
    """Spend a spell's Action, Bonus Action, or Reaction when the caster is taking a turn."""
    _spend_turn_resource(found, feature, ctx, cause=f"casting {feature.name}", force=force)


def _free_cast_feature(found: Any, spec: CharacterSpec, spell_id: str) -> Feature | None:
    """The held feature that lets this spell be cast once without a slot."""
    for feature_id in found.features:
        source = spec.features.get(feature_id)
        if source is not None and source.free_cast and spell_id in source.learn_spells:
            return source
    return None


def _spellcasting_ability(
    found: Any, feature: Feature, spec: CharacterSpec, rules: DndClass
) -> str:
    """The ability a spell uses: Magic Initiate's chosen ability for the spells that feat
    taught, otherwise the class's spellcasting ability."""
    magic_spells = [
        *found.feature_choices.get("feat-magic-initiate:cantrips", []),
        *found.feature_choices.get("feat-magic-initiate:spell", []),
    ]
    if feature.id in magic_spells and rules.id not in feature.groups:
        # Magic Initiate's chosen ability governs its spells unless the same spell is
        # also on the caster's own class list, in which case the class ability does.
        chosen = found.feature_choices.get("feat-magic-initiate:ability", [])
        if chosen and chosen[0] in ABILITY_ORDER:
            return str(chosen[0])
    for feature_id in found.features:
        source = spec.features.get(feature_id)
        if source is None or feature.id not in source.learn_spells:
            continue
        chosen = found.feature_choices.get(f"{source.id}:ability", [])
        if chosen and chosen[0] in ABILITY_ORDER:
            return str(chosen[0])
    # A lineage's later spell features inherit the ability chosen for that lineage.
    for key, values in found.feature_choices.items():
        source_id = key.split(":", 1)[0]
        source = spec.features.get(source_id)
        if (
            key.endswith(":ability")
            and values
            and values[0] in ABILITY_ORDER
            and source is not None
            and source.tag.startswith("lineage-")
        ):
            return str(values[0])
    return rules.ability or "int"


def _cast_result(
    found: Any,
    feature: Feature,
    slot_level: int,
    ctx: ToolContext,
    spec: CharacterSpec,
    rules: DndClass,
    *,
    ritual: bool = False,
    targets: Sequence[str] = (),
) -> dict[str, Any]:
    ability = _spellcasting_ability(found, feature, spec, rules)
    modifier = _modifier(found, spec, ability)
    bonus = proficiency_bonus(_stored_level(found))
    remaining = found.counters.get(f"slot_{slot_level}", 0) - 1 if slot_level else None
    if ritual:
        source = "ritual"
    elif slot_level:
        source = f"level {slot_level} slot"
    else:
        source = "cantrip" if feature.rank == 0 else "free casting"

    def record_cast(hc: HookContext) -> None:
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            SpellCast(name=found.name, spell=feature.name, source=source),
        )
        db.commit()

    ctx.world.with_hook_context(record_cast)
    result: dict[str, Any] = {
        "character": found.name,
        "spell": feature.name,
        "id": feature.id,
        "level": feature.rank,
        "slot_level": slot_level or None,
        "slots_left": max(0, remaining) if remaining is not None else None,
        "ritual": ritual,
        "spell_attack_bonus": bonus + modifier,
        "spell_save_dc": 8 + bonus + modifier,
        "description": feature.description,
        "concentration": "duration: concentration" in (feature.description or "").casefold(),
    }
    if feature.temporary_defense_bonus or feature.temporary_immunities:
        # Shield and the like protect the caster now; the engine drops the bonus and any
        # immunity at the start of their next turn, so the triggering attack can use them.
        applied = ctx.world.apply_temporary_defense(
            found.name,
            feature.temporary_defense_bonus,
            source=feature.name,
            immunities=feature.temporary_immunities,
        )
        result["armor_bonus"] = applied["bonus"]
        result["armor"] = applied["armor"]
        if feature.temporary_immunities:
            result["immunities"] = list(feature.temporary_immunities)
    if feature.temporary_hit_points:
        formula = feature.temporary_hit_points.strip()
        amount = (
            int(formula) if formula.isdigit() else roll_total(formula, ctx.world.rng, plus="sum")
        )
        applied = ctx.world.grant_temporary_hit_points(found.name, amount, source=feature.name)
        result["temporary_hp"] = applied["temporary_hp"]
    imposed = _impose_conditions(ctx, found, feature, targets)
    if imposed:
        result["imposed"] = imposed
    return result


def _impose_conditions(
    ctx: ToolContext, found: Any, feature: Feature, targets: Sequence[str]
) -> dict[str, list[str]]:
    """Give each named target the conditions the spell imposes, and return them by target so
    the GM sees the engine applied the spell's effect."""
    if not feature.imposes:
        return {}
    imposed: dict[str, list[str]] = {}
    for target in targets:
        for condition in feature.imposes:
            ctx.world.add_condition(
                target,
                condition,
                f"{feature.name} cast by {found.name}",
                hazard=True,
            )
            imposed.setdefault(target, []).append(condition)
    return imposed


def _spend_spell_attack_slot(
    found: Any,
    feature: Feature,
    name: str,
    ctx: ToolContext,
    progression: DndProgression,
    rules: DndClass,
    spec: CharacterSpec,
) -> int:
    """Spend the slot a leveled spell attack costs, or its once-per-rest free casting. A
    cantrip costs nothing. Returns the slot level spent, or 0 for a cantrip or free casting."""
    rank = feature.rank
    if rank == 0:
        return 0
    available = {index: int(found.counters.get(f"slot_{index}", 0)) for index in range(1, 10)}
    levels = class_levels_of(found)
    warlock_level = levels.get("warlock", 0)
    pact_count = int(found.counters.get("pact_slots", 0))
    pact_level = progression.pact_slots[warlock_level - 1][1] if warlock_level else 0
    used = rank if available.get(rank, 0) > 0 else 0
    if not used and len(levels) <= 1 and rules.casting == "pact":
        candidates = [index for index, count in available.items() if count > 0 and index >= rank]
        if candidates:
            used = max(candidates)
    if used:
        ctx.world.adjust_counter(name, f"slot_{used}", -1)
        return used
    if len(levels) > 1 and pact_count > 0 and pact_level >= rank:
        ctx.world.adjust_counter(name, "pact_slots", -1)
        return pact_level
    free_feature = _free_cast_feature(found, spec, feature.id)
    free_used = [str(item) for item in found.marks.get(FREE_CAST_MARK) or []]
    if free_feature is not None and feature.id not in free_used:

        def mark_free(hc: HookContext) -> None:
            hc.set_mark(
                found.name,
                FREE_CAST_MARK,
                [*free_used, feature.id],
                f"{found.name} casts {feature.name} without a spell slot.",
            )

        ctx.world.with_hook_context(mark_free)
        return 0
    magic_spells = found.feature_choices.get("feat-magic-initiate:spell", [])
    if feature.id in magic_spells and found.marks.get(MAGIC_INITIATE_MARK) != feature.id:

        def mark(hc: HookContext) -> None:
            hc.set_mark(
                found.name,
                MAGIC_INITIATE_MARK,
                feature.id,
                f"{found.name} casts {feature.name} with Magic Initiate.",
            )

        ctx.world.with_hook_context(mark)
        return 0
    raise InvalidInput(f"{found.name} has no spell slot of level {rank} or higher available")


def _remember_prepared(ctx: ToolContext, character: str, spell_id: str) -> None:
    """Add a newly learned leveled spell to the prepared list when it has room, and start a
    list for a caster who has none yet."""
    spec = ctx.world.character
    feature = spec.features.get(spell_id)
    if feature is None or feature.rank == 0:
        return
    progression = require_progression(ctx.world)
    found = _read_character(character, ctx)
    always = always_prepared_choices(spec, found)
    always.update(
        spell
        for feature_id in found.features
        if (feature := spec.features.get(feature_id)) is not None and feature.always_prepared
        for spell in feature.learn_spells
    )
    if spell_id in always:
        return
    rules = _spell_class_rules(found, feature, progression)
    if rules.casting == "none":
        return
    level = _class_level(found, rules)
    limit = rules.spells[level - 1] if 0 < level <= len(rules.spells) else 0
    if limit <= 0:
        return
    stored = found.marks.get(PREPARED_MARK)
    stored_list = [str(item) for item in stored or []]
    levels = class_levels_of(found)
    if len(levels) > 1:
        by_class = dict(found.marks.get(PREPARED_BY_CLASS_MARK) or {})
        current = [str(item) for item in by_class.get(rules.id, [])]
        if spell_id not in current and len(current) < limit:
            current.append(spell_id)
        by_class[rules.id] = current
        prepared = list(stored_list)
        if spell_id in current and spell_id not in prepared:
            prepared.append(spell_id)
        if prepared == stored_list and by_class == (found.marks.get(PREPARED_BY_CLASS_MARK) or {}):
            return

        def write_multiclass(hc: HookContext) -> None:
            current_character = hc.character(character)
            names = ", ".join(spec.features[item].name for item in prepared) or "no spells"
            hc.set_mark(
                current_character.name,
                PREPARED_BY_CLASS_MARK,
                by_class,
                f"{current_character.name}'s prepared spells are kept by class.",
            )
            hc.set_mark(
                current_character.name,
                PREPARED_MARK,
                prepared or None,
                f"{current_character.name} has {names} prepared.",
            )

        ctx.world.with_hook_context(write_multiclass)
        return
    if stored is None:
        known = [
            found_id
            for found_id, count in found.features.items()
            if count > 0
            and found_id not in always
            and (candidate := spec.features.get(found_id)) is not None
            and candidate.feature_type == "spell"
            and candidate.rank > 0
        ]
        prepared = known[:limit]
    else:
        prepared = list(stored_list)
        if spell_id not in prepared and len(prepared) < limit:
            prepared.append(spell_id)
    if prepared == stored_list:
        return

    def action(hc: HookContext) -> None:
        current = hc.character(character)
        names = ", ".join(spec.features[item].name for item in prepared) or "no spells"
        hc.set_mark(
            current.name,
            PREPARED_MARK,
            prepared or None,
            f"{current.name} has {names} prepared.",
        )

    ctx.world.with_hook_context(action)


def learn_spell(name: str, spell: str, ctx: ToolContext) -> dict[str, Any]:
    """Learn a spell or cantrip without spending a pick, for a feature that grants one."""
    return _learn_spell(name, spell, ctx)


def _learn_spell(name: str, spell: str, ctx: ToolContext, class_name: str = "") -> dict[str, Any]:
    """Learn a spell, optionally recording which class's list it came from before the
    prepared list is updated."""
    spec = ctx.world.character
    feature = _find_spell(spec, spell)
    if class_name:
        _set_spell_class(name, feature, ctx, class_name)
    result = _learn(ctx, name, feature.id, cause="a learned spell")
    _remember_prepared(ctx, name, feature.id)
    return result


def _set_spell_class(character: str, feature: Feature, ctx: ToolContext, class_name: str) -> None:
    """Record a spell's class so its ability, prepared limit, and marks agree."""

    def write(hc: HookContext) -> None:
        found = hc.character(character)
        associated = dict(found.marks.get(SPELL_CLASS_MARK) or {})
        associated[feature.id] = class_name.strip().casefold()
        hc.set_mark(
            found.name,
            SPELL_CLASS_MARK,
            associated,
            f"{found.name}'s {feature.name} is a {class_name.title()} spell.",
        )

    ctx.world.with_hook_context(write)


def learn_feature(name: str, feature: str, ctx: ToolContext, cause: str = "") -> dict[str, Any]:
    """Learn a feature by id or name, for a species or background that grants a choice."""
    spec = ctx.world.character
    wanted = feature.strip().casefold()
    matches = [
        found
        for found in spec.features.values()
        if found.id.casefold() == wanted or found.name.casefold() == wanted
    ]
    if not matches:
        raise InvalidInput(f"there is no feature named {feature!r}")
    if len(matches) > 1:
        raise InvalidInput(f"{feature!r} is ambiguous; give the feature id")
    return _learn(ctx, name, matches[0].id, cause=cause or "a granted feature")


def _find_spell(spec: CharacterSpec, spell: str) -> Feature:
    wanted = spell.strip().casefold()
    wanted_id = wanted if wanted.startswith("spell-") else f"spell-{wanted}"
    matches = [
        feature
        for feature in spec.features.values()
        if feature.feature_type == "spell"
        and (feature.id.casefold() in (wanted, wanted_id) or feature.name.casefold() == wanted)
    ]
    if not matches:
        raise InvalidInput(f"there is no spell named {spell!r}")
    if len(matches) > 1:
        raise InvalidInput(f"{spell!r} is ambiguous; give the spell id")
    return matches[0]


def _check_spell_targets(
    found: Any, feature: Feature, targets: Sequence[str], center: str, ctx: ToolContext
) -> None:
    """Refuse a cast whose named target is out of range or outside the spell's area before a
    slot, action, or concentration is spent."""
    names = [str(target).strip() for target in targets if str(target).strip()]
    if not names:
        return
    state, cell_feet = ctx.world.with_hook_context(lambda hc: (hc.state(), ctx.world.cell_feet()))
    spell_targets.check_targets(state, cell_feet, found, feature, names, center)


# --- rest hook ----------------------------------------------------------------------------


def resource_maximums(hc: HookContext, character: Any) -> dict[str, int]:
    """The full value of each tracked resource the play console shows beside an action.

    Includes spell slots, Pact Magic slots, class resources, and Hit Point Dice. Other rule
    sets have no hook and fall back to their counter's catalogue maximum."""
    progression = hc.rule_data.get("progression")
    if not isinstance(progression, DndProgression) or character.kind != PC_KIND:
        return {}
    levels = class_levels_of(character)
    if not levels:
        return {}
    maximums: dict[str, int] = {}
    for slot_level, count in _slot_counts(character, progression).items():
        if count > 0:
            maximums[f"slot_{slot_level}"] = count
    if len(levels) > 1 and levels.get("warlock"):
        pact_count, _slot_level = progression.pact_slots[levels["warlock"] - 1]
        if pact_count > 0:
            maximums["pact_slots"] = pact_count
    for class_key, class_level in levels.items():
        rules = progression.classes.get(class_key)
        if rules is None:
            continue
        for counter, target in _resource_targets(character, rules, class_level).items():
            if target > 0:
                maximums[counter] = max(maximums.get(counter, 0), target)
    total_level = sum(levels.values())
    if total_level > 0:
        maximums["hit_dice"] = total_level
    return maximums


def _survival_items(hc: HookContext, key: str) -> tuple[str, ...]:
    """The item names the hook options list for a survival supply, with a sane default."""
    options = hc.hooks.options if hc.hooks is not None else {}
    value = options.get(key) if isinstance(options, Mapping) else None
    if isinstance(value, (list, tuple)):
        names = tuple(str(name) for name in value if isinstance(name, str) and name.strip())
        if names:
            return names
    return ("Rations",) if key == "food_items" else ("Waterskin",)


def _consume_supply(hc: HookContext, character: Any, names: Sequence[str]) -> bool:
    """Spend one use of a carried supply, or the item itself when it has no uses."""
    if hc.inventory is None:
        return False
    from cygnusloom.services import inventory as inventory_service

    db, campaign_id = hc.session()
    for held in character.items:
        if not any(inventory_service.same_item_name(held.name, name) for name in names):
            continue
        if held.max_uses >= 1:
            try:
                inventory_service.use_item(
                    db,
                    campaign_id,
                    hc.inventory,
                    character.name,
                    held.name,
                    ignore_ready=True,
                )
                return True
            except InvalidInput:
                continue
        record(
            db,
            campaign_id,
            ItemRemoved(name=character.name, item=held.name, kind_of_item=held.kind),
        )
        return True
    return False


def _pack_initial_supplies(held: Any) -> dict[str, int] | None:
    """The food and water days a pack description says it contains, or None for other items."""
    name = str(getattr(held, "name", "") or "")
    if "pack" not in name.casefold():
        return None
    text = f"{name}\n{getattr(held, 'text', '') or ''}"
    match = _PACK_RATIONS.search(text)
    if match is None:
        return None
    food = int(match.group(1) or match.group(2) or 0)
    if food < 1:
        return None
    water = _PACK_WATERSKIN_USES if _PACK_WATERSKIN.search(text) else 0
    return {"food": food, "water": water}


def _consume_pack_supply(
    hc: HookContext,
    character: Any,
    *,
    fed: bool,
    watered: bool,
) -> tuple[bool, bool]:
    """Spend food or water from a carried starting pack when no standalone item was used."""
    if fed and watered:
        return fed, watered
    raw = character.marks.get(PACK_SUPPLIES_MARK)
    supplies: dict[str, Any] = dict(raw) if isinstance(raw, Mapping) else {}
    changed = False
    refs: set[str] = set()
    for held in character.items:
        initial = _pack_initial_supplies(held)
        if initial is None:
            continue
        key = str(getattr(held, "ref", "") or held.name)
        refs.add(key)
        entry = supplies.get(key)
        if not isinstance(entry, Mapping):
            entry = initial
        food = max(0, int(entry.get("food", 0) or 0))
        water = max(0, int(entry.get("water", 0) or 0))
        if not fed and food > 0:
            food -= 1
            fed = True
            changed = True
        if not watered and water > 0:
            water -= 1
            watered = True
            changed = True
        supplies[key] = {"food": food, "water": water, "name": str(held.name)}
    stale = set(supplies) - refs
    if stale:
        for key in stale:
            supplies.pop(key, None)
        changed = True
    if changed:
        hc.set_mark(
            character.name,
            PACK_SUPPLIES_MARK,
            supplies,
            f"{character.name} uses supplies from a carried pack.",
        )
    return fed, watered


def before_rest(hc: HookContext, length: str, start: int, hours_per_part: int) -> None:
    """Spend a day's food and water from each party member's pack on a long rest, and mark
    hunger or thirst when the pack cannot cover it. Survival needs off, or a rest a host
    supplies through needs_met_by, spends nothing and clears the marks."""
    del start, hours_per_part
    if length != "long":
        return
    state = hc.state()
    party = [character for character in state.characters.values() if character.kind == PC_KIND]
    if not hc.survival_needs or hc.needs_met_by:
        reason = f"{hc.needs_met_by} provides it" if hc.needs_met_by else "survival needs are off"
        for character in party:
            for mark in (SURVIVAL_FOOD_MARK, SURVIVAL_WATER_MARK):
                if character.marks.get(mark):
                    hc.set_mark(character.name, mark, None, f"{character.name} is fed ({reason}).")
        return
    food_names = _survival_items(hc, "food_items")
    water_names = _survival_items(hc, "water_items")
    for character in party:
        fed = _consume_supply(hc, character, food_names)
        watered = _consume_supply(hc, character, water_names)
        fed, watered = _consume_pack_supply(hc, character, fed=fed, watered=watered)
        for kind, mark, ok in (
            ("food", SURVIVAL_FOOD_MARK, fed),
            ("water", SURVIVAL_WATER_MARK, watered),
        ):
            if ok:
                if character.marks.get(mark):
                    hc.set_mark(character.name, mark, None, f"{character.name} has {kind}.")
            else:
                streak = int(character.marks.get(mark) or 0) + 1
                hc.set_mark(
                    character.name,
                    mark,
                    streak,
                    f"{character.name} lacks {kind} ({streak} day(s)).",
                )


def after_rest(
    hc: HookContext,
    name: str,
    length: str,
    start: int,
    end: int,
    interrupted: bool,
) -> None:
    """Refill spell slots and Hit Point Dice when a rest finishes."""
    if interrupted:
        return
    rule_data = hc.rule_data
    progression = rule_data.get("progression")
    if not isinstance(progression, DndProgression):
        return
    character = hc.character(name)
    if character.kind != PC_KIND:
        return
    rules = progression.classes.get(class_id(character))
    if rules is None:
        return
    levels = class_levels_of(character)
    resources: dict[str, int] = {}
    for class_key, class_level in levels.items():
        class_rules = progression.classes.get(class_key)
        if class_rules is None:
            continue
        for counter, target in _resource_targets(character, class_rules, class_level).items():
            resources[counter] = max(resources.get(counter, 0), target)
    db, campaign_id = hc.session()
    level = _level(character)
    if length == "short":
        if len(levels) <= 1 and rules.slot_table == "pact":
            count, slot_level = progression.pact_slots[level - 1]
            _fill_counter(hc, character, f"slot_{slot_level}", count, maximum=4)
        elif len(levels) > 1 and levels.get("warlock"):
            pact_count = progression.pact_slots[levels["warlock"] - 1][0]
            _fill_counter(hc, character, "pact_slots", pact_count, maximum=4)
        for counter in ("rage", "channel_divinity", "wild_shape", "second_wind"):
            target = resources.get(counter, 0)
            if target and character.counters.get(counter, 0) < target:
                _fill_counter(
                    hc,
                    character,
                    counter,
                    min(target, int(character.counters.get(counter, 0)) + 1),
                    maximum=100,
                )
        for counter in ("action_surge", "focus_points"):
            if counter in resources:
                _fill_counter(hc, character, counter, resources[counter], maximum=100)
        return
    if length != "long":
        return
    if character.marks.get(MAGIC_INITIATE_MARK):
        hc.set_mark(
            character.name,
            MAGIC_INITIATE_MARK,
            None,
            f"{character.name}'s Magic Initiate spell is ready again.",
        )
    if character.marks.get(FREE_CAST_MARK):
        hc.set_mark(
            character.name,
            FREE_CAST_MARK,
            None,
            f"{character.name}'s free lineage spells are ready again.",
        )
    if character.marks.get("raging"):
        hc.set_mark(
            character.name,
            "raging",
            None,
            f"{character.name}'s Rage ends over the long rest.",
        )
    spell_id, spell_name, _saves = concentration_state(character)
    if spell_id:
        _clear_concentration(
            hc,
            character,
            f"{character.name} stops concentrating on {spell_name or spell_id} over the long rest.",
        )
    targets = {index: 0 for index in range(1, 10)}
    if len(levels) <= 1:
        if rules.slot_table == "pact":
            count, slot_level = progression.pact_slots[level - 1]
            targets[slot_level] = count
        elif rules.slot_table != "none":
            for index, count in enumerate(progression.slots[rules.slot_table][level - 1], start=1):
                targets[index] = count
    else:
        for index, count in _slot_counts(character, progression).items():
            targets[index] = count
        warlock_level = levels.get("warlock", 0)
        pact_count = progression.pact_slots[warlock_level - 1][0] if warlock_level else 0
        _fill_counter(hc, character, "pact_slots", pact_count, maximum=4)
    for index, target in targets.items():
        _fill_counter(hc, character, f"slot_{index}", target, maximum=4)
    _fill_counter(hc, character, "hit_dice", level, maximum=20)
    pools = class_hit_dice_pools(character, progression)
    if pools and pools != (getattr(character, "hit_dice_pools", None) or {}):
        record(db, campaign_id, HitDicePoolsSet(name=character.name, pools=pools))
    for counter in ("death_saves", "death_successes"):
        _fill_counter(hc, character, counter, 0, maximum=3)
    _fill_counter(
        hc,
        character,
        "giant_ancestry",
        proficiency_bonus(level) if "giant_ancestry" in character.counters else 0,
        maximum=6,
    )
    for counter, target in resources.items():
        _fill_counter(hc, character, counter, target, maximum=100)
    db.commit()


def _fill_counter(
    hc: HookContext, character: Any, counter: str, target: int, *, maximum: int
) -> None:
    """Set a counter to a rest's target, keeping it within its catalogue maximum."""
    target = min(target, maximum)
    current_value = character.counters.get(counter)
    if current_value is None or current_value == target:
        return
    db, campaign_id = hc.session()
    label = counter.replace("_", " ").title()
    record(
        db,
        campaign_id,
        CounterChanged(
            name=character.name,
            counter=counter,
            label=label,
            before=current_value,
            after=target,
            cause="a rest",
        ),
    )


# --- helpers ------------------------------------------------------------------------------


def _read_character(name: str, ctx: ToolContext) -> Any:
    holder: dict[str, Any] = {}

    def read(hc: HookContext) -> None:
        holder["character"] = hc.character(name)

    ctx.world.with_hook_context(read)
    return holder["character"]


def _require_conscious(found: Any, conditions: Any = None) -> None:
    """A defeated D&D character is unconscious or dead, and a condition such as Paralyzed or
    Stunned also stops actions until it ends."""
    if found.dead:
        raise InvalidInput(f"{found.name} is dead and cannot act")
    if found.defeated:
        raise InvalidInput(f"{found.name} is unconscious and cannot act")
    if prevents_actions(found, conditions):
        raise InvalidInput(f"{found.name} is incapacitated and cannot act")


def _learn(ctx: ToolContext, character: str, feature_id: str, *, cause: str) -> dict[str, Any]:
    spec = ctx.world.character
    feature = spec.features.get(feature_id)
    if feature is None:
        raise InvalidInput(f"there is no feature named {feature_id!r}")

    def action(hc: HookContext) -> bool:
        found = hc.character(character)
        if found.features.get(feature.id, 0) and not feature.repeatable:
            return False
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            FeatureLearned(
                name=found.name,
                feature=feature.id,
                feature_name=feature.name,
                cause=cause,
                repeat=feature.repeatable,
            ),
        )
        db.commit()
        return True

    learned = ctx.world.with_hook_context(action)
    for spell_id in feature.learn_spells:
        if spell_id != feature.id and spell_id in spec.features:
            _learn(ctx, character, spell_id, cause=f"{cause} ({feature.name})")
    return {
        "character": character,
        "feature": feature.id,
        "feature_name": feature.name,
        "learned": bool(learned),
    }


def _ability_id(stat: str) -> str:
    wanted = stat.strip().casefold()
    for name, ident in ABILITY_NAMES.items():
        if wanted in (ident.casefold(), ident[:3].casefold(), name):
            return name
    if wanted.startswith("save_"):
        return _ability_id(wanted[5:])
    raise InvalidInput(
        f"{stat!r} is not an ability; use one of {', '.join(ABILITY_NAMES.values())}"
    )


def _skill_id(spec: CharacterSpec, skill: str) -> str:
    wanted = skill.strip().casefold()
    for skill_id, rules in spec.skills.items():
        if wanted in (skill_id.casefold(), rules.name.casefold()):
            return skill_id
    raise InvalidInput(f"there is no skill named {skill!r}")


def _roll_mode(value: str) -> str:
    mode = (value or "normal").strip().casefold()
    if mode not in ROLL_MODES:
        raise InvalidInput(f"roll mode must be one of {', '.join(ROLL_MODES)}")
    return mode


def _xp_tracks(value: object, max_level: int, label: str) -> dict[str, tuple[int, ...]]:
    data = _object(value, label)
    tracks: dict[str, tuple[int, ...]] = {}
    for name, values in data.items():
        track = tuple(_whole(item, f"{label}[{name!r}]", 0, 1_000_000_000) for item in values)
        if len(track) != max_level:
            raise ContentError(f"{label}[{name!r}]: needs {max_level} levels")
        if track[0] != 0 or any(left >= right for left, right in pairwise(track)):
            raise ContentError(f"{label}[{name!r}]: thresholds must start at 0 and rise")
        tracks[str(name)] = track
    if not tracks:
        raise ContentError(f"{label}: must name at least one track")
    return tracks


def _slot_tables(
    value: object, max_level: int, label: str
) -> dict[str, tuple[tuple[int, ...], ...]]:
    data = _object(value, label)
    tables: dict[str, tuple[tuple[int, ...], ...]] = {}
    for name, rows in data.items():
        if name not in SLOT_TABLES:
            raise ContentError(f"{label}: {name!r} is not a slot table")
        parsed = []
        for index, row in enumerate(rows, start=1):
            counts = tuple(_whole(count, f"{label}[{name!r}][{index}]", 0, 9) for count in row)
            if len(counts) != 9:
                raise ContentError(f"{label}[{name!r}][{index}]: needs nine spell levels")
            parsed.append(counts)
        if len(parsed) != max_level:
            raise ContentError(f"{label}[{name!r}]: needs {max_level} levels")
        tables[name] = tuple(parsed)
    return tables


def _pact_table(value: object, max_level: int, label: str) -> tuple[tuple[int, int], ...]:
    rows = []
    for index, raw in enumerate(value, start=1):
        if not isinstance(raw, Sequence) or len(raw) != 2:
            raise ContentError(f"{label}[{index}]: needs [slot count, slot level]")
        rows.append(
            (
                _whole(raw[0], f"{label}[{index}] count", 0, 4),
                _whole(raw[1], f"{label}[{index}] level", 0, 9),
            )
        )
    if len(rows) != max_level:
        raise ContentError(f"{label}: needs {max_level} levels")
    return tuple(rows)


def _feature_levels(value: object, max_level: int, label: str) -> Mapping[int, tuple[str, ...]]:
    data = _object(value, label)
    levels: dict[int, tuple[str, ...]] = {}
    for key, features in data.items():
        try:
            number = int(key)
        except (TypeError, ValueError):
            raise ContentError(f"{label}: level keys must be whole numbers") from None
        level = _whole(number, f"{label} level", 1, max_level)
        levels[level] = _texts(features, f"{label}[{key!r}]")
    return MappingProxyType(levels)


def _per_level(value: object, max_level: int, label: str) -> tuple[int, ...]:
    if not isinstance(value, Sequence) or len(value) != max_level:
        raise ContentError(f"{label}: needs {max_level} levels")
    return tuple(_whole(item, f"{label}[{index}]", 0, 30) for index, item in enumerate(value, 1))


def _resource_levels(value: object, max_level: int, label: str) -> tuple[int, ...]:
    """A resource pool's size at each level, such as a Lay On Hands pool of 5 per level."""
    if not isinstance(value, Sequence) or len(value) != max_level:
        raise ContentError(f"{label}: needs {max_level} levels")
    return tuple(_whole(item, f"{label}[{index}]", 0, 100) for index, item in enumerate(value, 1))


def _levels(value: object, max_level: int, label: str) -> frozenset[int]:
    if not isinstance(value, list):
        raise ContentError(f"{label}: must be a list of levels")
    return frozenset(_whole(item, label, 1, max_level) for item in value)


def _object(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ContentError(f"{label}: must be an object")
    return value


def _boolean(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise ContentError(f"{label}: must be true or false")
    return value


def _keys(
    data: Mapping[str, Any],
    expected: set[str],
    label: str,
    *,
    optional: set[str] | frozenset[str] = frozenset(),
) -> None:
    missing = sorted(expected - set(data))
    unknown = sorted(set(data) - expected - set(optional))
    if missing:
        raise ContentError(f"{label}: missing {', '.join(missing)}")
    if unknown:
        raise ContentError(f"{label}: unexpected fields {', '.join(unknown)}")


def _text(value: object, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ContentError(f"{label}: must be text")
    if not allow_empty and not value.strip():
        raise ContentError(f"{label}: must not be empty")
    return value.strip()


def _texts(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ContentError(f"{label}: must be a list of names")
    return tuple(item.strip() for item in value)


def _whole(value: object, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ContentError(f"{label}: must be a whole number from {minimum} to {maximum}")
    return value
