"""GM-facing documentation for campaign-level custom JSON content definitions.

This registry is the single source for the GM tools ``list_content_types`` and
``describe_content_type``. Each guide lists the fields the real content loaders read, a valid
JSON example, and notes on engine behavior. Only data-only definitions a GM can invent are
covered; Python modules, hooks, tool wiring, and rule-set schema live in ``EXCLUDED_TYPES``.

Ids that name existing content (stats, skills, items, conditions, counters, rules, vehicle
slots, threats) must match the campaign's rule set. Examples use new ids for their own
definition and a few standard ids from bundled rules where they need to reference other
content; notes say which.
"""

# ruff: noqa: ISC004

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class GuideField:
    """One field a content definition accepts, with inline documentation.

    `choices` lists accepted values when they are closed; `fields` documents the keys of a
    nested object; `example` and `notes` add short inline guidance. A rule-set document profile
    may annotate these field definitions with its own rules instead of keeping a separate
    ruleset-specific prose block.
    """

    name: str
    type: str
    required: bool
    description: str
    choices: tuple[str, ...] = ()
    fields: tuple[GuideField, ...] = ()
    example: str = ""
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContentGuide:
    """Everything the GM needs to write one kind of custom content definition."""

    kind: str
    summary: str
    fields: tuple[GuideField, ...]
    example: Mapping[str, Any]
    notes: tuple[str, ...] = ()
    effects: bool = False


def _req(
    name: str,
    type_: str,
    description: str,
    *,
    choices: tuple[str, ...] = (),
    fields: tuple[GuideField, ...] = (),
    example: str = "",
    notes: tuple[str, ...] = (),
) -> GuideField:
    """A required field."""
    return GuideField(
        name=name,
        type=type_,
        required=True,
        description=description,
        choices=choices,
        fields=fields,
        example=example,
        notes=notes,
    )


def _opt(
    name: str,
    type_: str,
    description: str,
    *,
    choices: tuple[str, ...] = (),
    fields: tuple[GuideField, ...] = (),
    example: str = "",
    notes: tuple[str, ...] = (),
) -> GuideField:
    """An optional field."""
    return GuideField(
        name=name,
        type=type_,
        required=False,
        description=description,
        choices=choices,
        fields=fields,
        example=example,
        notes=notes,
    )


def _base_fields(kind: str) -> tuple[GuideField, ...]:
    """The ``type`` and ``id`` every definition carries."""
    return (
        _req("type", "string", f'Always "{kind}".'),
        _req(
            "id",
            "string",
            "Unique id within the rule set or world; use a new id that does not collide "
            "with standard content.",
        ),
    )


def _guide(
    kind: str,
    summary: str,
    fields: Sequence[GuideField],
    example: Mapping[str, Any],
    notes: Sequence[str] = (),
    *,
    effects: bool = False,
) -> ContentGuide:
    """Build one guide, putting ``type`` and ``id`` first."""
    return ContentGuide(
        kind=kind,
        summary=summary,
        fields=(*_base_fields(kind), *fields),
        example=dict(example),
        notes=tuple(notes),
        effects=effects,
    )


# ---------------------------------------------------------------------------
# Effect ops
# ---------------------------------------------------------------------------

# Feature ``effects`` are creation-time ops, not the generic effect lists below: each
# entry is (op name, JSON keys, meaning). See content/character.py::_feature_effects.
FEATURE_EFFECT_OPS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "stat",
        ("id", "delta", "cap"),
        "Add delta to a stat score; an optional integer cap clamps the result. id must be "
        "a stat id of the rule set.",
    ),
    ("skill", ("id", "delta"), "Raise a skill by delta levels; id must be a skill id."),
    (
        "counter",
        ("id", "delta"),
        "Add delta to a counter's starting value, clamped to its bounds.",
    ),
    ("armor", ("delta",), "Add delta to the character's armor."),
    ("note", ("text",), "State a note about the feature; no mechanical change."),
)

# Every generic effect op the engine accepts, in EFFECT_RULES order. Each entry is
# (op name, JSON keys besides "op", move_only, meaning). See library.py::EFFECT_RULES and
# services/effects.py::EFFECT_EXECUTORS.
EFFECT_OPS: tuple[tuple[str, tuple[str, ...], bool, str], ...] = (
    (
        "note",
        ("text",),
        False,
        "Record an effect note on the character; no mechanical change.",
    ),
    (
        "set_max",
        ("stat", "dice", "mode"),
        False,
        "Roll dice and set the maximum of stat by mode: if_higher keeps the higher of the "
        "old maximum and the roll, if_above_current uses the roll only when it beats the "
        "current score, add adds the roll, and always sets it to the roll. stat may be "
        "$picked after a pick_stat.",
    ),
    ("condition", ("id",), False, "Give the character the stored condition id."),
    (
        "save",
        ("stat", "pass", "fail"),
        False,
        "Roll a save on stat using the rule set's combat rules, then run the pass or fail "
        "effect list (each defaults to empty).",
    ),
    (
        "mark",
        ("key", "value", "text"),
        False,
        "Set or clear a character mark: key names the mark, value is any JSON (null or "
        "omitted clears it), and text is an optional log line.",
    ),
    (
        "heal",
        ("stat", "amount", "dice"),
        False,
        "Restore points of stat (default the combat healing stat or hp); give exactly one "
        "of amount (a positive integer) or dice (such as 1d8+2).",
    ),
    (
        "timer",
        ("id", "mode", "hours"),
        False,
        "Start or end (mode start/end) the named timer definition id on the character; "
        "hours overrides the timer's own duration.",
    ),
    (
        "pick_stat",
        ("options", "dice"),
        False,
        "Roll one die (dice such as 1d6) and spread its faces evenly across options in "
        "order; the chosen stat id becomes $picked for later ops.",
    ),
    (
        "counter",
        ("id", "delta", "set", "reset"),
        True,
        "Change counter id: use exactly one of delta (add), set (absolute), or reset: true "
        "(back to its initial value); bounds and thresholds apply.",
    ),
    (
        "end_condition",
        ("id",),
        True,
        "End stored condition id, running its on_end effects; id * ends every condition "
        "the character has.",
    ),
    ("retire", (), False, "Retire the character; no extra keys."),
    (
        "raise_stat",
        ("stat", "delta", "cap"),
        False,
        "Raise the maximum of stat by positive delta, up to cap (a positive integer or "
        "{counter, bands} mapping counter values to caps); stat may be $picked.",
    ),
    (
        "harm",
        ("target", "amount", "weapon", "piercing"),
        True,
        "Deal harm to target ($target default, self, or a character name); amount is fixed "
        "harm, weapon (item name or $weapon) uses the weapon's harm, and piercing ignores "
        "armor.",
    ),
    (
        "ammo",
        ("weapon", "rounds"),
        True,
        "Spend rounds loaded ammunition from the carried weapon (weapon is an item name or "
        "$weapon).",
    ),
    (
        "noise",
        ("delta", "clock"),
        True,
        "Advance the named campaign clock (clock, default noise) by delta (default 1), "
        "firing its thresholds.",
    ),
    (
        "clock",
        ("id", "delta", "set"),
        True,
        "Advance campaign clock id by delta or set it to set (at least one is required; "
        "set wins if both are given).",
    ),
    (
        "practice",
        ("skill", "delta"),
        True,
        "Add delta (default 1) practice ticks to skill (a skill id or $skill), advancing "
        "rank at the skill progression's thresholds.",
    ),
    (
        "item",
        ("item", "mode", "condition"),
        True,
        "Act on item item: mode grant (default) adds one, consume removes one, or condition "
        "sets its condition to condition (fine, serviceable, worn, broken; default worn).",
    ),
    (
        "vehicle",
        ("vehicle", "condition", "fuel"),
        True,
        "Set the named vehicle's condition and/or fuel (at least one); values are whole "
        "numbers 0 or more.",
    ),
)


def effect_ops_text() -> str:
    """The supported effect ops, their JSON keys and meaning, and move-only restrictions."""
    lines = [
        "Effect lists (move band/choice `effects`, condition `on_end`, counter `full` and "
        "`thresholds`, campaign clock `thresholds`) use these ops in order. Each op is an "
        "object with `op` and only the listed keys:",
    ]
    for name, keys, move_only, meaning in EFFECT_OPS:
        suffix = " (move-only)" if move_only else ""
        lines.append(f"- {name} ({', '.join(keys) or 'no extra keys'}{suffix}): {meaning}")
    move_only = ", ".join(name for name, _, restricted, _ in EFFECT_OPS if restricted)
    lines.extend(
        [
            "",
            f"Move-only ops: {move_only}. A plain effect list such as a condition's "
            "`on_end` or an injury entry rejects them; they are accepted only where the "
            "rule set's counters are passed: move band and choice effects, counters "
            "(`full`/`thresholds`), campaign clock `thresholds`, periods, and advancement "
            "options.",
            "A `stat` of `$picked` is valid only after a `pick_stat`; `$target`, `$weapon`, "
            "and `$skill` resolve to the move's target, weapon, and skill.",
            "",
            "Feature `effects` are a separate creation-time op set, run once when the "
            "feature is granted:",
        ]
    )
    for name, keys, meaning in FEATURE_EFFECT_OPS:
        lines.append(f"- {name} ({', '.join(keys)}): {meaning}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Guides
# ---------------------------------------------------------------------------

CUSTOM_CONTENT_GUIDES: Mapping[str, ContentGuide] = {
    "rule": _guide(
        "rule",
        "Reusable rule text the GM reads during play and can look up.",
        [
            _req("text", "string", "The rule's prose; shown to the GM when the rule is read."),
            _opt(
                "important",
                "boolean",
                "Rule-set rules only: when true the rule appears in full in the GM's "
                "orientation; otherwise only its brief is listed. World rules accept only "
                "type, id, and text.",
            ),
        ],
        {
            "type": "rule",
            "id": "custom-ship-ballista-reload",
            "text": "Reloading a ship ballista takes a full action and needs a crew member "
            "at the windlass.",
        },
        [
            "Items, features, and monsters attach rule text by listing rule ids in their "
            "`rules` field; every name must exist in the rule set or world.",
            "Rule ids must be unique across the rule set and world; do not reuse a standard "
            "rule id.",
        ],
    ),
    "prompt": _guide(
        "prompt",
        "Extra instruction text added to a GM prompt step.",
        [
            _req("text", "string", "The instruction text to add to the prompt."),
            _opt(
                "step",
                "string",
                "`state` (default), `narration`, or `all`: which GM step receives the prompt.",
            ),
            _opt(
                "opening_only",
                "boolean",
                "When true, include the prompt only while the campaign's opening turn runs.",
            ),
            _opt(
                "unwritten_only",
                "boolean",
                "When true, include the prompt only when the campaign has no published world.",
            ),
            _opt(
                "supersedes",
                "string[]",
                "Prompt ids this prompt replaces (core or custom); the named prompts must "
                "exist and are left out of the final prompt.",
            ),
        ],
        {
            "type": "prompt",
            "id": "custom-ship-combat",
            "step": "state",
            "text": "In a ship-to-ship fight, name the range band and the sea state before "
            "any attack roll.",
        },
        [
            "Prompts are collected in file order. A prompt with `supersedes` replaces the "
            "named prompt by id.",
            "`requires` and `enabled_by` also exist for capability gating; they must match "
            "the rule set's capabilities or loading fails, so avoid them in simple custom "
            "prompts.",
        ],
    ),
    "feature": _guide(
        "feature",
        "A character option: trait, spell, feat, potion, enchantment, or subject.",
        [
            _req("name", "string", "Display name."),
            _req(
                "feature_type",
                "string",
                "One of the rule set's feature types (core defaults: trait, spell, potion, "
                "enchantment, subject, feat). `item` is rejected: items are type `item`.",
            ),
            _opt("description", "string", "Prose shown on the character sheet."),
            _opt(
                "effects",
                "object[]",
                "Creation-time ops run once when the feature is granted: `stat`, `skill`, "
                "`counter`, `armor`, or `note` (see the feature effect ops appended below). "
                "These are not the generic effect ops.",
            ),
            _opt(
                "rules",
                "string[]",
                "Ids of rules already defined in the rule set or world; their text reaches "
                "the GM while a character has the feature.",
            ),
            _opt(
                "tag",
                "string",
                "Grouping tag such as a spell's tradition or a feat's category; templates "
                "pick features by tag.",
            ),
            _opt("rank", "integer", "The feature's rank within its kind; 0 when unranked."),
            _opt(
                "groups",
                "string[]",
                "Groups the feature belongs to, such as spell class lists; picks can filter "
                "on them.",
            ),
            _opt(
                "turn_resource",
                "string",
                "`action`, `bonus_action`, or `reaction`: the turn resource using this "
                "feature spends.",
            ),
            _opt(
                "resource_counter",
                "string",
                "Counter id spent when the feature is used; must name a counter.",
            ),
            _opt("attack_bonus", "integer", "Flat bonus to attack rolls."),
            _opt("damage_bonus", "integer", "Flat bonus to damage rolls."),
            _opt("damage_dice", "string", "Extra damage dice formula granted by the feature."),
            _opt(
                "imposes",
                "string[]",
                "Stored condition ids applied to each target when the feature is cast.",
            ),
            _opt(
                "save_conditions",
                "string[]",
                "Condition ids that may land on a target that fails the feature's save; tracked with concentration.",
            ),
            _opt(
                "defense_bonus",
                "integer",
                "Flat defense bonus while the feature is held.",
            ),
            _opt(
                "temporary_defense_bonus",
                "integer",
                "Defense bonus added when the feature is used, until the next turn or the "
                "end of the encounter.",
            ),
            _opt(
                "temporary_hit_points",
                "string",
                "Dice formula or fixed number of temporary hit points granted when the "
                "feature is used.",
            ),
            _opt(
                "grants_action",
                "boolean",
                "When true, using the feature grants one extra action this turn.",
            ),
            _opt(
                "attacks_per_turn",
                "integer",
                "Attack-action budget this feature grants while its holder has it (for "
                "example 2 for Extra Attack); 0 keeps the rule set default.",
            ),
            _opt(
                "repeatable",
                "boolean",
                "When true, the feature may be taken more than once.",
            ),
            _opt(
                "level_hp_bonus",
                "integer",
                "Extra maximum hit points per character level.",
            ),
            _opt(
                "stabilizes",
                "boolean",
                "When true, the feature steadies a mortally wounded holder and stops the "
                "dying clock.",
            ),
            _opt("resistances", "string[]", "Damage types the holder resists."),
            _opt("damage_type", "string", "Damage type of this feature's own attack or effect."),
            _opt("casting_ability", "string", "Stat id this feature's spells use."),
            _opt("flat_hp_bonus", "integer", "One-time maximum hit point increase."),
            _opt("initiative_bonus", "integer", "Flat bonus to initiative rolls."),
            _opt("initiative_proficient", "boolean", "Add proficiency bonus to initiative."),
            _opt(
                "weapon_damage_reroll",
                "boolean",
                "Roll weapon damage dice twice and use the higher result.",
            ),
            _opt("weapon_kind", "string", "`melee`, `ranged`, or empty."),
            _opt(
                "damage_bonus_levels",
                "object",
                "Damage bonus keyed by character level.",
            ),
            _opt(
                "damage_dice_levels",
                "object",
                "Extra damage dice formula keyed by character level.",
            ),
            _opt("critical_min", "integer", "Earliest natural roll that scores a critical hit."),
            _opt("active_mark", "string", "Character mark required for passive bonuses."),
            _opt(
                "learn_spells",
                "string[]",
                "Spell feature ids this feature teaches immediately.",
            ),
            _opt(
                "learn_spells_by_level",
                "object",
                "Spell feature ids or names taught at each character level; keys are level "
                "numbers and values are arrays of spells.",
            ),
            _opt(
                "always_prepared",
                "boolean",
                "Spells taught by this feature are always prepared.",
            ),
            _opt(
                "free_cast",
                "boolean",
                "Spells taught by this feature cast once free per long rest.",
            ),
            _opt("requires_feature", "string", "Feature id required to gain this feature."),
            _opt("min_level", "integer", "Character level at which this feature is gained."),
            _opt(
                "armor_training",
                "string[]",
                "Armor training categories this feature grants, using the rule set's armor "
                "categories.",
            ),
            _opt(
                "weapon_training",
                "string[]",
                "Weapon training groups or weapon ids this feature grants.",
            ),
            _opt("tool_training", "string[]", "Tool training or proficiency names."),
            _opt(
                "mastery_options",
                "string[]",
                "Weapon mastery properties this feature lets its holder use.",
            ),
            _opt(
                "temporary_immunities",
                "string[]",
                "Damage sources temporarily ignored by this feature.",
            ),
            _opt(
                "defense_floor",
                "object",
                "Passive defense floor with optional restrictions.",
            ),
            _opt(
                "weapon_bonus",
                "object[]",
                "Automatic bonuses this feature adds to weapon attacks.",
            ),
            _opt(
                "picks",
                "object[]",
                "Structured choices the feature asks the player to make; each has `id`, "
                "`kind` (stat, skill, text, feature, spell, option), and `label`, plus optional "
                "`choices`, `exclude`, `count`, `grant` (`score`, `modifier`, `skill`, "
                "`trained`, `proficiency`, `expertise`, `learn`, `resistance`, `check_best`), "
                "`amount`, `max_value`, `patterns`, `feature_type`, `tags`, `min_rank`, "
                "`max_rank`, `groups`, and `table`. An ability-score choice uses kind `stat`, "
                "grant `score`, amount 1, count 3, max_value 20, the allowed stat ids in "
                "`choices`, and patterns `[[1, 1, 1], [2, 1]]`.",
            ),
            _opt(
                "reactions",
                "object[]",
                "Roll modifiers; each has `id`, `trigger` (move, check, reaction, save, "
                "attack, damage), `when`, and `effect`.",
            ),
            _opt(
                "triggers",
                "object[]",
                "Inline JSON triggers for the holder: each has `on` (an engine event such "
                "as rest, day_start, timer_expired, item_used, condition_gained, "
                "condition_ended, move_made, check_made, or clock_threshold), optional "
                "`when` filters, and `effects` (generic effect ops). See the trigger type.",
            ),
            _opt(
                "icon",
                "string",
                "Registered icon id, or use `looks_like` to borrow another icon or "
                "definition's looks.",
            ),
            _opt(
                "looks_like",
                "string",
                "Another icon id or feature id whose looks this feature borrows.",
            ),
        ],
        {
            "type": "feature",
            "id": "custom-astral-spark",
            "name": "Astral Spark",
            "feature_type": "trait",
            "description": "A mote of star-fire circles you, brightening when danger nears.",
            "tag": "custom",
            "rank": 1,
            "effects": [{"op": "armor", "delta": 1}],
        },
        [
            "A choice that increases named stats is a supporting feature with `picks`: "
            '`[{"id": "scores", "kind": "stat", "label": "Stats", '
            '"grant": "score", "amount": 1, "count": 3, "max_value": 20, '
            '"choices": [stat ids], "patterns": [[1, 1, 1], [2, 1]]}]`; reference that '
            "feature from the template. Use the stat ids, value range, and allocation "
            "patterns this rule set defines.",
            "`effects` are creation-time ops, not the generic effect ops: `stat` (`id`, "
            "`delta`, optional integer `cap`), `skill` (`id`, `delta`), `counter` (`id`, "
            "`delta`), `armor` (`delta`), and `note` (`text`). They run once when the "
            "feature is granted during character creation or a hireling's creation.",
            "`reactions` use their own effect ops (`raise_band`, `add_total`, `set_reaction`, "
            "`reroll`, `reroll_ones`, `best_of`); copy a bundled feature's shape before "
            "using them.",
            "`triggers` are generic effect lists that run only for the character holding the "
            "feature; the trigger type documents the events and filters.",
            "Other supported feature keys not listed above include `resistances`, "
            "`damage_type`, `casting_ability`, `flat_hp_bonus`, `initiative_bonus`, "
            "`initiative_proficient`, `weapon_damage_reroll`, `weapon_kind`, "
            "`damage_bonus_levels`, `damage_dice_levels`, `critical_min`, `active_mark`, "
            "`learn_spells`, `always_prepared`, `free_cast`, `requires_feature`, `min_level`, "
            "`armor_training`, `weapon_training`, `tool_training`, `mastery_options`, "
            "`temporary_immunities`, `defense_floor`, and `weapon_bonus`.",
            "A feature offered during advancement is a feature with `feature_type`, `tag`, "
            "and `rank` matching the pattern this rule set's existing features use. Read the "
            "rule set's context rather than copying another rule set's tags or rank scale.",
            "`feature_type`, `rules`, `imposes`, `resource_counter`, and pick references "
            "must match ids the rule set defines.",
        ],
        effects=True,
    ),
    "template": _guide(
        "template",
        "A character creation option with starting grants and picks. Each rule set chooses "
        "its own kinds of playable options.",
        [
            _req(
                "kind",
                "string",
                "The choice slot the template fills. Use one of this rule set's template "
                "kinds from RULE SET CONTEXT when possible; a new kind appears under More "
                "options on the creation form.",
            ),
            _req("name", "string", "Display name shown when choosing the option."),
            _req(
                "description",
                "string",
                "Player-facing description and mechanics of the option.",
            ),
            _opt(
                "features",
                "object[]",
                'Features the option grants: feature ids, or objects `{"feature": id, '
                '"choices": {...}}` fixing that feature\'s picks. Every feature id must '
                "exist in the effective rule set.",
            ),
            _opt(
                "items",
                "object[]",
                "Extra items granted at creation, each a catalogue item name or id or "
                '`{"item": name, "quantity": 1}`.',
            ),
            _opt(
                "stats",
                "object",
                'Starting stat bonuses by stat id, such as `{"str": 1}`.',
            ),
            _opt(
                "counters",
                "object",
                "Starting counter adjustments by counter id, whole numbers 0 or more.",
            ),
            _opt(
                "skills",
                "object",
                "Skill levels added by skill id, each 1 or more, such as "
                '`{"insight": 1}`; every skill must exist in the rule set.',
            ),
            _opt(
                "skill_picks",
                "object[]",
                "Skill choices from a table: each has `id`, `count`, `table`, and "
                "optional `label`, `max_level`, `exclude`.",
            ),
            _opt(
                "feat_picks",
                "object[]",
                "Feature choices by type and tag when this option is chosen. Each has "
                "`id`, `count`, `feature_type`, and `tags` using this rule set's feature "
                "types and tags.",
            ),
            _opt(
                "choose",
                "object",
                "A feature choice bound to a field: `count`, `feature_type`, "
                "`tag_field`, and optional `skip_tags`.",
            ),
            _opt(
                "grant",
                "object",
                "Starting equipment: `items` (catalogue names), `silver` (whole number), "
                "`equip` (item names), and `options` (named alternatives with `id`, "
                "`label`, `items`, `silver`, `equip`).",
            ),
            _opt(
                "tables",
                "string[]",
                "Table ids whose options the player chooses as creation fields; every id "
                "must exist in the rule set. Do not list reference tables or tables "
                "already used by `skill_picks` or `feat_picks`.",
            ),
            _opt("names", "string[]", "Suggested character names for this template."),
            _opt(
                "compatible_with",
                "object",
                "Other template kinds and the template ids this option may combine with, "
                "for example a kind key mapped to compatible template ids from this rule set.",
            ),
            _opt(
                "template_requirements",
                "object[]",
                "Requirements over selected kinds: `kinds`, optional `distinct`, "
                "`missing_message`, and `duplicate_message`.",
            ),
            _opt(
                "order",
                "integer",
                "Sort order among templates of this kind, lowest first; defaults to 0.",
            ),
            _opt(
                "choice_key",
                "string",
                "Key shared by templates that represent the same choice across kinds; "
                "defaults to the template id.",
            ),
            _opt(
                "icon",
                "string",
                "Registered icon id, or use `looks_like` to borrow another icon's looks.",
            ),
            _opt(
                "looks_like",
                "string",
                "Another icon id or definition id whose looks this template borrows.",
            ),
            _opt(
                "learning",
                "string[]",
                "Skill ids a background-like template teaches through its derived learning "
                "table.",
            ),
            _opt(
                "progression",
                "object",
                "Optional rule-set-specific data for this template. Some rule sets read it "
                "for class-like level progression; leave it out unless the rule set context "
                "describes its fields.",
            ),
        ],
        {
            "type": "template",
            "id": "custom-shipwright",
            "kind": "background",
            "name": "Shipwright",
            "description": "You built and repaired vessels. You gain proficiency with "
            "Carpenter's Tools and the ways of a shipyard.",
            "order": 90,
            "grant": {
                "items": ["Carpenter's Tools"],
                "options": [
                    {
                        "id": "a",
                        "label": "A: tools and 8 gp",
                        "items": ["Carpenter's Tools"],
                        "silver": 80,
                    },
                    {"id": "b", "label": "B: 50 gp", "silver": 500},
                ],
            },
        },
        [
            "A template is what the creation screen lists under its `kind`; standard and "
            "custom templates of the same kind appear together. A template whose kind has "
            "no required level or progression fields is immediately playable. When the rule "
            "set context describes extra `progression` data for a template, fill that object "
            "as described; omit it for rule sets that do not read it.",
            "Every feature in `features` must already exist or be imported in the same "
            "batch. Because feature grants are validated together, an option's custom trait "
            "features can be defined in the same JSON patch or document scan as the template "
            "that grants them.",
            "`grant.items` and `grant.options.items` are catalogue names; an unknown name still "
            "loads, so use names from the rule set's item list when you want an item to bind "
            "to its mechanics.",
            "`feat_picks` offers features from the effective rule set by `feature_type`, `tag` "
            "or `tags`, and `max_rank`. A rule set that uses tag-based advancement picks can "
            "therefore select custom features whose tag and rank match its existing options.",
            "Do not use a `classes` field; list compatible template kinds and ids under "
            "`compatible_with`.",
        ],
    ),
    "item": _guide(
        "item",
        "A weapon, armor, tool, consumable, coin, or marketplace item.",
        [
            _req("name", "string", "Display name."),
            _opt("description", "string", "Prose shown on the sheet and in the compendium."),
            _opt(
                "size",
                "string",
                "Item size id the rule set defines (`normal` is common); defaults to `normal`.",
            ),
            _opt(
                "uses",
                "integer",
                "Uses for a consumable; 0 when not consumed. Items with `use_effects` or "
                "`timer` need at least 1 use so `use_item` can spend one.",
            ),
            _opt(
                "healing",
                "string",
                "Dice formula of hit points restored by a consumable, such as `2d4+2`.",
            ),
            _opt("ammunition", "string", "Ammunition item name a ranged weapon consumes."),
            _opt("damage", "string", "Weapon damage dice formula, such as `1d8`."),
            _opt("damage_type", "string", "Damage type, such as slashing, piercing, or fire."),
            _opt(
                "versatile_damage",
                "string",
                "Two-handed damage formula, such as `1d10`; requires `damage`.",
            ),
            _opt(
                "mastery",
                "string",
                "Optional weapon mastery property name when this rule set uses weapon masteries.",
            ),
            _opt(
                "weapon_category",
                "string",
                "Weapon category name in this rule set, or empty when categories are not used.",
            ),
            _opt(
                "weapon_properties",
                "string[]",
                "Weapon property names, such as finesse, light, reach, heavy, loading.",
            ),
            _opt(
                "groups",
                "string[]",
                "Groups the item belongs to, such as melee, ranged, martial, simple.",
            ),
            _opt(
                "tag",
                "string",
                "The label a pick uses to offer this item, such as `weapon`; empty when "
                "not pickable.",
            ),
            _opt(
                "skill",
                "string",
                "Skill id used with this weapon, such as `stab` or `melee`.",
            ),
            _opt(
                "attributes",
                "string[]",
                "Stat ids whose modifiers add to weapon damage, such as `str` or `dex`.",
            ),
            _opt(
                "reach",
                "integer",
                "Extra melee reach in feet; 0 uses the rule set's default reach.",
            ),
            _opt(
                "ranges",
                "object",
                "Ranged bands mapping band name to farthest feet, such as "
                '{"short": 30, "long": 60}; 0 means no limit.',
            ),
            _opt("armor", "integer", "Armor Class added while worn, or a shield's bonus."),
            _opt(
                "armor_mode",
                "string",
                "How armor combines when worn: add (default), set, max, shield, shield_flat.",
            ),
            _opt(
                "armor_category",
                "string",
                "Armor category such as light, medium, heavy, or shield.",
            ),
            _opt(
                "defense_dex_cap",
                "integer",
                "Highest Dexterity modifier the armor allows when worn.",
            ),
            _opt(
                "timer_hours",
                "integer",
                "Hours a timer one use starts for, or 0 for no timer.",
            ),
            _opt(
                "timer_label",
                "string",
                "What the timer represents, such as `Light` or `Poisoned`.",
            ),
            _opt(
                "timer",
                "string",
                "A timer definition id started when a use is spent; requires `uses` 1 or "
                "more, and its hours and expiry effects apply unless timer_hours or "
                "timer_label override them.",
            ),
            _opt(
                "use_effects",
                "object[]",
                "Generic effect ops run on the user when one use is spent, such as healing, "
                "conditions, marks, counters, or starting a timer; requires `uses` 1 or more.",
            ),
            _opt(
                "triggers",
                "object[]",
                "Inline JSON triggers active while the item is carried, such as on rest, "
                "day_start, or condition_gained; each has on, when, and effects (see the "
                "trigger type).",
            ),
            _opt(
                "category",
                "string",
                "Marketplace category such as weapon or gear; set together with `price`.",
            ),
            _opt(
                "price",
                "integer",
                "Price in the marketplace's currency; a priced item needs `category` and "
                "vice versa.",
            ),
            _opt(
                "currency",
                "boolean",
                "True for a coin item; its amount is tracked as a count, not a carried object.",
            ),
            _opt("harm", "integer", "Fixed harm for PbtA-style weapons; 0 uses damage dice."),
            _opt("piercing", "boolean", "True when harm ignores armor."),
            _opt(
                "condition",
                "string",
                "Starting condition: fine, serviceable (default), worn, or broken.",
            ),
            _opt(
                "rules",
                "string[]",
                "Ids of rules attached to the item; their text reaches the GM while it is carried.",
            ),
            _opt(
                "icon",
                "string",
                "Registered icon id, or use `looks_like` to borrow another icon or "
                "definition's looks.",
            ),
            _opt(
                "looks_like",
                "string",
                "Another icon id or item id whose looks this item borrows.",
            ),
        ],
        {
            "type": "item",
            "id": "ship-ballista",
            "name": "Ship Ballista",
            "description": "A heavy deck-mounted bolt thrower, cranked by two crew.",
            "damage": "3d6",
            "damage_type": "piercing",
            "ranges": {"short": 60, "long": 240},
            "category": "weapon",
            "price": 250,
            "weapon_category": "martial",
            "weapon_properties": ["heavy", "loading"],
            "icon": "bow",
        },
        [
            "`category` and `price` must be set together; an item with only one of them "
            "fails to load. Items with both appear in the marketplace.",
            "`versatile_damage` needs `damage`; `shock` needs `shock_ac`; `capacity` needs "
            "`caliber`; `heavy` is just a property string here, not a separate flag.",
            "`ranges` maps each band name to its farthest distance in feet; a band of 0 "
            "reaches anywhere the line of sight allows.",
            "`timer_hours` with `timer_label` starts a timer when one use is spent (for "
            "example a torch or dose of poison).",
            "Reference a named `timer` definition to give that timer expiry effects.",
            "`use_effects` run on the user when one use is spent; they accept every "
            "generic effect op (see the effect ops appended below).",
            "`use_effects`, `timer`, and `timer_hours` all require `uses` 1 or more; the last "
            "use consumes the item. Updating a custom item does not rewrite a copy already "
            "carried, so set these fields before giving it (or give a fresh copy).",
            "`triggers` are inline JSON triggers active while the item is carried; they run "
            "for the carrying character and cannot name a target.",
            "Other supported keys not listed above include `shock`, `shock_ac`, "
            "`weapon_training`, `flags`, `encumbrance_checks`, `caliber`, `capacity`, `loud`, "
            "`range_text`, `trade_value`, and `armor_category`.",
        ],
    ),
    "condition": _guide(
        "condition",
        "A condition that modifies stats or rolls while a character holds it.",
        [
            _req("label", "string", "Display name shown on the sheet and in logs."),
            _req("description", "string", "What the condition means and how it ends."),
            _opt(
                "ends",
                "string[]",
                "End triggers: `gm` is always allowed; every other value must be in the rule "
                "set's `condition_ends` (for example rest, scene, time, aid).",
            ),
            _opt(
                "on_end",
                "effect[]",
                "Effect ops run when the condition ends; plain effect list, so move-only "
                "ops are rejected (see effect ops below).",
            ),
            _opt(
                "modifies",
                "object",
                "Integer modifiers keyed by a stat id, a situational key (attack, "
                "attack_against, check, save, damage, initiative, speed), or `*` for every "
                "stat.",
            ),
            _opt(
                "modifies_per_level",
                "object",
                "Like `modifies`, multiplied by the value of `level_counter` while held.",
            ),
            _opt(
                "modifier_dice",
                "object",
                'Dice added to attack, check, or save rolls, such as `{"attack": "1d4"}`; '
                "a leading minus subtracts the roll.",
            ),
            _opt(
                "roll_modes",
                "object",
                "Advantage or disadvantage for a situational key (including `all`), such as "
                '`{"check": "disadvantage"}`.',
            ),
            _opt("prevents_actions", "boolean", "True stops the character from acting."),
            _opt("speed_zero", "boolean", "True fixes the character's speed at zero."),
            _opt(
                "auto_fail_saves",
                "string[]",
                "Stat ids whose saves fail automatically.",
            ),
            _opt(
                "save_disadvantage",
                "string[]",
                "Stat ids whose saves roll with disadvantage.",
            ),
            _opt(
                "auto_crit_within",
                "integer",
                "Any hit on the character from within this many feet is a critical hit.",
            ),
            _opt(
                "attack_against_far",
                "string",
                "`advantage` or `disadvantage`: attacks against the character beyond the "
                "near distance (auto_crit_within or 5 feet) use this mode.",
            ),
            _opt(
                "resistance_all",
                "boolean",
                "True halves all damage, typed or not.",
            ),
            _opt(
                "condition_immunities",
                "string[]",
                "Condition ids the character cannot gain while this condition is active.",
            ),
            _opt(
                "dying",
                "boolean",
                "True marks this as the rule set's dying condition.",
            ),
            _opt("fatal", "boolean", "True marks this as a fatal condition."),
            _opt(
                "derived",
                "object",
                "A condition inferred from stats instead of stored: `{stat, current, "
                "needs_max}`; derived conditions cannot have `ends` or `on_end`.",
            ),
        ],
        {
            "type": "condition",
            "id": "custom-shaken",
            "label": "Shaken",
            "description": "Nerves fray, and every deliberate action is harder.",
            "ends": ["gm"],
            "modifies": {"check": -1},
            "on_end": [{"op": "note", "text": "The shaking passes."}],
        },
        [
            "`modifies` keys must be valid stat ids of the campaign's rule set, a situational "
            "key (attack, attack_against, check, save, damage, initiative, speed), or `*` "
            "for every stat. `derived` may instead name a stat with `current` and "
            "`needs_max`.",
            "`ends` may list only `gm` or values named in the rule set's `condition_ends`; "
            "an unknown trigger fails to load.",
            "`on_end` is a plain effect list: move-only ops (counter, end_condition, harm, "
            "ammo, noise, clock, practice, item, vehicle) are rejected there.",
            "`level_counter` and `level_max` scale leveled conditions; `speed_penalty` and "
            "`speed_penalty_per_level` reduce movement; `dying` and `fatal` tie into combat.",
        ],
        effects=True,
    ),
    "monster": _guide(
        "monster",
        "A bestiary statblock the GM can use in encounters.",
        [
            _req("name", "string", "Display name."),
            _req("description", "string", "Statblock prose and special behavior."),
            _req(
                "stats",
                "object",
                "Whole numbers for every non-derived stat the rule set defines; the harm "
                "stat must be at least 1.",
            ),
            _opt("armor", "integer", "Flat armor/defense value; defaults to 0."),
            _opt(
                "attacks",
                "object",
                "Map attack names to damage dice formulas or to objects with `dice` and "
                "optional `flags`, `shock`/`shock_ac`, `reach`, and `ranges`.",
            ),
            _opt(
                "attacks_per_action",
                "integer",
                "Attacks in one action; defaults to 1. Do not write the count in the "
                "description prose.",
            ),
            _opt("large_group", "boolean", "True for a group-type monster."),
            _opt(
                "rules",
                "string[]|object[]",
                "Rule ids that exist in the rule set, or objects `{id, text}` written into "
                "the statblock.",
            ),
            _opt(
                "abilities",
                "object[]",
                "Special abilities: objects with `kind` (save_or_condition, action, "
                "immunity, passive), `name`, `description`, and optional `trigger`, `save`, "
                "`condition`, `damage`.",
            ),
            _opt("skills", "object", "Map skill ids to whole-number bonuses."),
            _opt(
                "challenge_rating",
                "number",
                "Challenge rating for rule sets that use it; defaults to 0.",
            ),
            _opt(
                "experience_points",
                "integer",
                "Experience awarded for defeating it; defaults to 0.",
            ),
            _opt(
                "initiative_bonus",
                "integer",
                "Bonus added to its initiative rolls; defaults to 0.",
            ),
            _opt(
                "icon",
                "string",
                "Registered icon id, or use `looks_like` to borrow another icon or "
                "definition's looks.",
            ),
            _opt(
                "looks_like",
                "string",
                "Another icon id or monster id whose looks this monster borrows.",
            ),
        ],
        {
            "type": "monster",
            "id": "custom-reef-stalker",
            "name": "Reef Stalker",
            "description": "A long-limbed ambusher that waits in tide pools and drags prey "
            "beneath the water.",
            "stats": {"str": 14, "dex": 12, "wil": 10, "hp": 6},
            "armor": 1,
            "attacks": {"Claw": "1d6", "Bite": {"dice": "1d8", "reach": 10}},
            "abilities": [
                {
                    "kind": "passive",
                    "name": "Tidal Camouflage",
                    "description": "It is hard to see while submerged.",
                }
            ],
        },
        [
            "`stats` must give exactly the rule set's non-derived stats (the example uses "
            "Cairn 2e's str, dex, wil, hp); a missing or unknown stat fails to load.",
            "Attack objects accept `flags` from blast and ignores_armor; `shock` needs "
            "`shock_ac`; `ranges` maps band names to feet, with 0 for unlimited.",
            "Do not write '2 attacks' in the description: set `attacks_per_action` instead, "
            "or the loader rejects the prose count.",
            "`abilities[].save` and `condition` must name existing stats and conditions, and "
            "`damage` must be a dice formula.",
            "Rule ids in `rules` or written `{id, text}` entries must not clash with a rule "
            "set rule or with different text in another statblock.",
        ],
    ),
    "table": _guide(
        "table",
        "A fixed list of choices for character or campaign options.",
        [
            _opt("name", "string", "Display name; defaults to the id."),
            _req(
                "options",
                "string[]|object[]",
                "Non-empty list of option strings or objects `{name, description, group?}`; "
                "option values must be unique.",
            ),
        ],
        {
            "type": "table",
            "id": "custom-ship-morale",
            "name": "Ship Morale",
            "options": [
                {"name": "Steady", "description": "The crew holds its nerve."},
                "Restless",
                {
                    "name": "Mutinous",
                    "description": "The crew whispers below decks.",
                    "group": "danger",
                },
            ],
        },
        [
            "An option is either non-empty text or an object with non-empty `name` and "
            "`description` and an optional `group`.",
            "The stored value of an option is its `name` when present, otherwise its "
            "`description`; values must be unique within the table.",
            "Tables are referenced by character fields and option picks.",
        ],
    ),
    "dice_table": _guide(
        "dice_table",
        "A weighted random table rolled with dice.",
        [
            _opt("name", "string", "Display name; defaults to the id."),
            _req(
                "dice",
                "string",
                "One dice formula such as `1d6` or `2d6`; rows must cover every total.",
            ),
            _req(
                "rows",
                "object[]",
                "Rows covering the full range in order: objects `{roll, result, text?}` or "
                'compact arrays `[roll, result]` / `[roll, result, text]`; `roll` is "4" or '
                '"2-3".',
            ),
            _opt(
                "genres",
                "string[]",
                "Genre tags from generic, fantasy, magicschool, apocalypse; omitted fits "
                "every setting.",
            ),
        ],
        {
            "type": "dice_table",
            "id": "custom-storm-depths",
            "name": "Storm Depths",
            "dice": "1d6",
            "genres": ["generic"],
            "rows": [
                ["1-2", "Calm water", "The sea is glass."],
                ["3-4", "Rising swell", "Spray breaks over the bow."],
                ["5-6", "Storm wall", "Thunder answers every shout."],
            ],
        },
        [
            "Rows must start at 1 and cover every total the dice can roll, in order, with no "
            "gaps or overlaps; a `2d6` table runs 1 through 12.",
            "`result` is the compact outcome; the optional `text` adds detail.",
            "`genres` accepts generic, fantasy, magicschool, and apocalypse; an omitted list "
            "fits every setting.",
        ],
    ),
    "creative_table": _guide(
        "creative_table",
        "An unweighted 1dN table of prompts for GM improvisation.",
        [
            _opt("name", "string", "Display name; defaults to the id."),
            _req(
                "entries",
                "string[]",
                "Non-empty unique entry texts; the table's die is 1dN for N entries.",
            ),
            _opt(
                "role",
                "string",
                "`oracle` (default), `setting`, `site`, or `module`: when the table is rolled.",
            ),
            _opt(
                "genres",
                "string[]",
                "Genre tags from generic, fantasy, magicschool, apocalypse; omitted fits "
                "every setting.",
            ),
            _opt(
                "source",
                "string",
                "Credit or source note for the entries; checked at load but not shown to the GM.",
            ),
        ],
        {
            "type": "creative_table",
            "id": "custom-omen",
            "name": "Omen",
            "role": "oracle",
            "genres": ["generic"],
            "entries": [
                "A gull falls silent mid-cry",
                "The lantern gutters though the air is still",
                "A bell tolls once from the harbour",
            ],
        },
        [
            "`entries` becomes a 1dN roll in order; each entry must be non-empty and unique. "
            "Do not give `rows` or `dice`.",
            "`role` keeps setting tables out of scene rolls and oracle tables out of world "
            "creation: oracle is rolled during play, setting at world creation, site when "
            "generating a site, and module for an active module.",
            "`source` is a non-empty credit string; `genres` uses the same four tags as dice "
            "tables.",
        ],
    ),
    "campaign_clock": _guide(
        "campaign_clock",
        "A named progress clock whose thresholds run effects.",
        [
            _req("label", "string", "Display name shown in the clock list."),
            _opt("description", "string", "What the clock tracks and what happens at its end."),
            _opt("segments", "integer", "Number of segments, 1 through 12; defaults to 6."),
            _opt(
                "visible",
                "boolean",
                "True (default) shows the clock to players; false keeps it GM-only.",
            ),
            _opt(
                "initial",
                "integer",
                "Starting filled segments, 0 through `segments`; defaults to 0.",
            ),
            _opt(
                "thresholds",
                "object",
                "Map of segment number (string key) to an effect list run when the clock "
                "crosses that value upward.",
            ),
        ],
        {
            "type": "campaign_clock",
            "id": "custom-rising-tide",
            "label": "Rising Tide",
            "description": "The harbour floods as the tide climbs.",
            "segments": 6,
            "visible": True,
            "initial": 0,
            "thresholds": {
                "3": [{"op": "note", "text": "Water spills over the quay."}],
                "6": [{"op": "note", "text": "The harbour is lost to the sea."}],
            },
        },
        [
            "Threshold keys must be whole numbers from 1 through `segments`. Crossing several "
            "thresholds in one advance fires each crossed threshold in increasing order.",
            "Thresholds are effect lists validated with the rule set's counters, so all "
            "generic effect ops are accepted. They run against the clock's name; `note` "
            "(or `clock`/`noise`) is the usual campaign-level trigger.",
            "Campaign clocks are progress tracks, separate from a rule set's game-time "
            "`clock` parts.",
        ],
        effects=True,
    ),
    "threat": _guide(
        "threat",
        "A non-character danger such as a zombie, horde, beast, or hazard.",
        [
            _req("name", "string", "Display name."),
            _req(
                "kind",
                "string",
                "One of zombie, horde, horror, survivor, animal, hazard.",
            ),
            _req("harm", "integer", "Harm it deals; must be at least 1."),
            _opt("description", "string", "What the threat is and how it behaves."),
            _opt("armor", "integer", "Armor rating; defaults to 0."),
            _opt("attack", "integer", "Attack rating or modifier; defaults to 0."),
            _opt(
                "magnitude",
                "integer",
                "Scale from 0 through 5; defaults to 0. A horde requires at least 1.",
            ),
            _opt("tags", "string[]", "Descriptive tags."),
            _opt("moves", "string[]", "Names of moves it can use."),
            _opt(
                "icon",
                "string",
                "Registered icon id; defaults to the threat fallback `skull`.",
            ),
            _opt(
                "looks_like",
                "string",
                "Another icon id or threat id whose looks this threat borrows.",
            ),
        ],
        {
            "type": "threat",
            "id": "custom-ash-wraith",
            "name": "Ash Wraith",
            "kind": "horror",
            "description": "A smoke-thin figure that leaves scorch marks where it passes.",
            "harm": 2,
            "armor": 1,
            "attack": 3,
            "tags": ["incorporeal", "burning"],
            "moves": ["scorch", "vanish"],
            "magnitude": 0,
            "icon": "skull",
        },
        [
            "A magnitude of 0 is a single creature shown as a normal statblock; 1 through 5 "
            "is a scale threat drawn on the world map and in threat watches.",
            "A `horde` needs `magnitude` at least 1; every other kind may omit or set 0.",
            "Site types reference threats by id in their `threats` field.",
        ],
    ),
    "vehicle_slot": _guide(
        "vehicle_slot",
        "A kind of space a vehicle can have.",
        [
            _req("name", "string", "Display name shown on the vehicle panel tile."),
            _opt("description", "string", "What this kind of space holds."),
            _opt("icon", "string", "Registered icon id; defaults to `backpack`."),
            _opt(
                "looks_like",
                "string",
                "Another icon id or slot id whose looks this slot borrows.",
            ),
        ],
        {
            "type": "vehicle_slot",
            "id": "custom-sidecar",
            "name": "Sidecar",
            "description": "A bolted-on seat and small locker on the side of a bike or car.",
            "icon": "backpack",
        },
        [
            "The slot's id is the kind used by vehicle `slots` and `layout` cells and by "
            "improvement `slot`, `slots`, and `adds_slots` entries.",
            "The vehicle panel draws slot cells as tiles with the slot's name and icon.",
        ],
    ),
    "vehicle": _guide(
        "vehicle",
        "A party vehicle with stats, slots, and a layout.",
        [
            _req("name", "string", "Display name."),
            _req("speed", "string", "Speed label such as slow, normal, or fast."),
            _opt("description", "string", "Prose shown on the vehicle card."),
            _opt("handling", "integer", "Handling modifier; defaults to 0."),
            _opt("armor", "integer", "Vehicle armor; defaults to 0."),
            _opt(
                "condition_max",
                "integer",
                "Maximum condition; defaults to 6 and must be at least 1.",
            ),
            _opt("fuel_max", "integer", "Maximum fuel; defaults to 6."),
            _opt("seats", "integer", "Number of seats; defaults to 2."),
            _opt("cargo", "integer", "Cargo capacity; defaults to 0."),
            _opt("noise", "integer", "Noise made while driving; defaults to 2."),
            _opt(
                "slots",
                "object",
                'Map of vehicle_slot id to count, for example `{"cabin": 1, "hold": 2}`.',
            ),
            _opt(
                "layout",
                "object[]",
                "Rows of equal width naming fixed parts (wheel, frame, engine, seat, "
                'windshield), slot ids, or null/"" for open space.',
            ),
            _opt(
                "km_per_fuel",
                "integer",
                "Kilometres travelled per fuel point; 0 for a vehicle that uses no fuel.",
            ),
            _opt("travel_mode", "string", "Travel mode label, such as car or bike."),
            _opt("icon", "string", "Registered icon id; defaults to `backpack`."),
            _opt(
                "looks_like",
                "string",
                "Another icon id or vehicle id whose looks this vehicle borrows.",
            ),
        ],
        {
            "type": "vehicle",
            "id": "custom-dune-buggy",
            "name": "Dune Buggy",
            "description": "A stripped-down frame with a roll cage and two seats.",
            "speed": "fast",
            "handling": 2,
            "armor": 1,
            "condition_max": 5,
            "fuel_max": 4,
            "seats": 2,
            "cargo": 1,
            "noise": 3,
            "slots": {"cabin": 1, "hold": 1, "chassis": 1},
            "layout": [
                [None, "wheel", None],
                [None, "frame", None],
                [None, "cabin", None],
                [None, "hold", None],
                [None, "chassis", None],
                [None, "wheel", None],
            ],
            "km_per_fuel": 12,
            "travel_mode": "car",
            "icon": "car",
        },
        [
            "`slots` and `layout` kinds must be vehicle_slot ids defined by the rule set. "
            "Layout cells are fixed parts (wheel, frame, engine, seat, windshield), slot "
            "ids, or null/empty open space; every row must be the same width.",
            "When both are present, the count of each slot kind in `layout` must equal its "
            "`slots` count. A kind not drawn in the outline (such as a roof) may appear only "
            "in `slots` and is drawn as its own strip. If `slots` is omitted, the layout's "
            "counts are used.",
            "The example's `cabin`, `hold`, and `chassis` slots are Hordes slot ids; define "
            "matching `vehicle_slot` definitions or use other slot ids your rule set has.",
            "A vehicle with `km_per_fuel` consumes one fuel per that many kilometres driven; "
            "`travel_mode` groups it with matching travel rules.",
        ],
    ),
    "vehicle_fault": _guide(
        "vehicle_fault",
        "A vehicle fault with travel, wear, fuel, or noise costs.",
        [
            _req("name", "string", "Display name."),
            _opt("description", "string", "What the fault does."),
            _opt(
                "blocks_travel",
                "boolean",
                "True prevents the vehicle driving until repaired; defaults to false.",
            ),
            _opt("wear_per_leg", "integer", "Extra condition wear per leg; defaults to 0."),
            _opt("fuel_per_leg", "integer", "Extra fuel spent per leg; defaults to 0."),
            _opt("noise", "integer", "Extra noise per leg; defaults to 0."),
            _opt(
                "part",
                "string",
                "What repairing the fault takes, such as a part or a service.",
            ),
        ],
        {
            "type": "vehicle_fault",
            "id": "custom-clogged-filter",
            "name": "Clogged Filter",
            "description": "The engine coughs and drinks more fuel until the filter is cleared.",
            "blocks_travel": False,
            "wear_per_leg": 1,
            "fuel_per_leg": 1,
            "noise": 1,
            "part": "a clean filter or a rag and a fuel line",
        },
        [
            "A fatal fault (`blocks_travel: true`) stops `drive_vehicle` until it is "
            "repaired; other faults are costs paid on every leg.",
            "The engine adds a fault automatically on a hard drive leg (two or more wear, or "
            "any wear past half condition), and `damage_vehicle` can add one by id.",
            "`part` is free text describing what a repair needs.",
        ],
    ),
    "site_type": _guide(
        "site_type",
        "A kind of generated site with zones, loot, and threats.",
        [
            _req("name", "string", "Display name."),
            _req(
                "category",
                "string",
                "One of home, shop, food, medical, tech, faith, occult, civic, industrial, "
                "military, research, street.",
            ),
            _req(
                "find",
                "string",
                "How hard it is to find: common, uncommon, hidden, or secret.",
            ),
            _req("description", "string", "What kind of place this is."),
            _req(
                "zones",
                "object[]",
                "Non-empty list of zone objects `{id, name, description?, loot?, noise?}`; "
                "zone ids must be unique and noise is 0 through 3.",
            ),
            _opt("tier", "integer", "Site tier from 1 through 5; defaults to 1."),
            _opt("find_hint", "string", "A hint for how the GM should place it."),
            _opt("tags", "string[]", "Descriptive tags."),
            _opt("details", "string[]", "Sensory details to describe on arrival."),
            _opt("secrets", "string[]", "Hidden facts the players can discover."),
            _opt(
                "loot",
                "object[]",
                "Shared site loot entries: item ids or objects `{item, uses}`; items must "
                "exist in the rule set.",
            ),
            _opt(
                "threats",
                "string[]",
                "Threat ids that can appear here; each must be defined in the rule set.",
            ),
            _opt("complications", "string[]", "Twists that can interrupt a search."),
            _opt("icon", "string", "Registered icon id; defaults to `town`."),
        ],
        {
            "type": "site_type",
            "id": "custom-lantern-house",
            "name": "Lantern House",
            "category": "occult",
            "tier": 2,
            "find": "uncommon",
            "description": "A narrow townhouse whose windows never go dark.",
            "find_hint": "Locals cross the street after dusk and will not say why.",
            "tags": ["occult", "lanterns", "urban"],
            "details": ["Every window burns with a different colour of flame."],
            "secrets": ["The lanterns are fed by a shrine in the cellar."],
            "zones": [
                {
                    "id": "foyer",
                    "name": "Foyer",
                    "description": "A hall of mirrors and hanging lamps.",
                    "loot": ["candles"],
                    "noise": 0,
                },
                {
                    "id": "cellar",
                    "name": "Cellar",
                    "description": "Cold stone shelves lined with wax-sealed jars.",
                    "loot": ["incense"],
                    "noise": 1,
                },
            ],
            "complications": ["A lamp sputters out whenever someone speaks a lie."],
            "icon": "campfire",
        },
        [
            "Zone `loot` and top-level `loot` entries are item ids or `{item, uses}` objects; "
            "every item must exist in the rule set. `threats` must name threat ids.",
            "On a search roll of 10+ the engine finds two items (zone loot first, top-level "
            "loot for the second when present), 7-9 finds one, and 6- finds none; a found "
            "item is fine or serviceable depending on the band.",
            "`category` filters the site list when a city block is built; `find` controls "
            "how hard the site is to discover; `tier` is 1 through 5.",
            "The example's `candles` and `incense` loot ids are Hordes item ids; use item ids "
            "from your campaign's rule set.",
        ],
    ),
    "improvement": _guide(
        "improvement",
        "A shelter or vehicle fitting built during downtime.",
        [
            _req("name", "string", "Display name."),
            _req("skill", "string", "Skill id from the rule set used to build it."),
            _opt("description", "string", "What the improvement is."),
            _opt(
                "cost",
                "object[]",
                "List of `{item, uses}` entries; each item must exist in the rule set.",
            ),
            _opt("hours", "integer", "Build time in hours; defaults to 4."),
            _opt("difficulty", "integer", "Check difficulty; defaults to 8."),
            _opt("defense", "integer", "Shelter defense added; defaults to 0."),
            _opt("security", "integer", "Shelter security added; defaults to 0."),
            _opt("comfort", "integer", "Shelter comfort added; defaults to 0."),
            _opt("storage", "integer", "Shelter storage added; defaults to 0."),
            _opt(
                "requires",
                "string[]",
                "Improvement ids that must already be built; each must exist.",
            ),
            _opt(
                "slot",
                "string",
                "Vehicle slot kind this fitting occupies (a vehicle_slot id); required when "
                "using `slots` or `adds_slots`.",
            ),
            _opt(
                "slots",
                "integer",
                "Slot cells the fitting takes; defaults to 1. Needs `slot`.",
            ),
            _opt(
                "adds_slots",
                "object",
                "Map of vehicle_slot id to extra slots the fitting adds; needs `slot`.",
            ),
            _opt(
                "adds_fuel",
                "integer",
                "Extra fuel capacity the fitting adds; defaults to 0.",
            ),
            _opt("origin", "string", "Flavor line describing what it is built from."),
            _opt("icon", "string", "Registered icon id; defaults to `campfire`."),
            _opt(
                "looks_like",
                "string",
                "Another icon id or improvement id whose looks this improvement borrows.",
            ),
        ],
        {
            "type": "improvement",
            "id": "custom-cargo-net",
            "name": "Cargo Net",
            "description": "A net of braided cord over the roof rack, holding loose gear.",
            "cost": [{"item": "rope", "uses": 1}, {"item": "duct-tape", "uses": 1}],
            "hours": 1,
            "skill": "mechanics",
            "difficulty": 7,
            "storage": 1,
            "requires": [],
            "slot": "roof",
            "origin": "A length of rope and a steady hand.",
            "icon": "backpack",
        },
        [
            "A fitting with `slot`, `slots`, or `adds_slots` needs `slot` naming a "
            "vehicle_slot id; a fitting without `slot` is a shelter improvement.",
            "`slots` counts occupied slot cells (default 1); `adds_slots` maps slot kinds to "
            "extra cells; `adds_fuel` raises a vehicle's fuel capacity.",
            "`skill`, `cost` items, `requires` improvements, and `slot` must all exist in the "
            "campaign's rule set.",
            "The example uses Hordes ids (`mechanics`, `rope`, `duct-tape`, `roof`); "
            "substitute ids from your campaign's rule set.",
        ],
    ),
    "recipe": _guide(
        "recipe",
        "A crafting, repair, or salvage recipe with inputs and output.",
        [
            _req("name", "string", "Display name."),
            _req("skill", "string", "Skill id from the rule set used to make it."),
            _req(
                "output",
                "object",
                "`{item, uses?, condition?}`; item must exist in the rule set and condition "
                "is fine, serviceable (default), worn, or broken.",
            ),
            _opt("description", "string", "What the recipe makes or does."),
            _opt(
                "inputs",
                "object[]",
                "List of `{item, uses}` entries consumed by the attempt; uses defaults to 1 "
                "and each item must exist.",
            ),
            _opt(
                "tools",
                "string[]",
                "Item ids the maker must carry; tools are not consumed.",
            ),
            _opt("difficulty", "integer", "Check difficulty; defaults to 8."),
            _opt("hours", "integer", "Time in hours; defaults to 1."),
            _opt("risk", "string", "What goes wrong on a failed attempt."),
            _opt("icon", "string", "Registered icon id; defaults to `book`."),
            _opt(
                "looks_like",
                "string",
                "Another icon id or recipe id whose looks this recipe borrows.",
            ),
        ],
        {
            "type": "recipe",
            "id": "custom-flashlight-refit",
            "name": "Flashlight Refit",
            "description": "Rebuild a dead flashlight around fresh cells and a new bulb.",
            "inputs": [
                {"item": "flashlight", "uses": 1},
                {"item": "batteries", "uses": 1},
            ],
            "tools": ["toolkit"],
            "skill": "mechanics",
            "difficulty": 8,
            "hours": 1,
            "output": {"item": "flashlight", "uses": 6, "condition": "fine"},
            "risk": "On a 6-, the bulb blows and the batteries are spent.",
            "icon": "book",
        },
        [
            "`inputs`, `tools`, and `output.item` must name item ids in the campaign's rule "
            "set; `skill` must name a skill id.",
            "Inputs are consumed whether the check succeeds or fails; on success the output "
            "is granted with its `uses` and `condition`, and on failure `risk` is reported.",
            "`difficulty` defaults to 8 and `hours` to 1; the maker must be carrying every tool.",
            "The example uses Hordes ids (`mechanics`, `flashlight`, `batteries`, `toolkit`); "
            "substitute ids from your campaign's rule set.",
        ],
    ),
    "project": _guide(
        "project",
        "A long-running effort advanced toward a target.",
        [
            _req("label", "string", "Display name of the project kind."),
            _req("description", "string", "What the project is and how it advances."),
            _opt(
                "target",
                "integer",
                "Progress points needed to complete it; defaults to 1.",
            ),
            _opt("cost", "integer", "Cost paid when starting; defaults to 0."),
            _opt("currency", "string", "Currency item id for the cost, when any."),
            _opt("skill", "string", "Skill id the owner must have for the project."),
            _opt(
                "skill_level",
                "integer",
                "Minimum skill level required while cost is set; defaults to 0.",
            ),
        ],
        {
            "type": "project",
            "id": "custom-shipyard",
            "label": "Shipyard",
            "description": "Repair the hull and step a new mast before the next voyage.",
            "target": 4,
            "cost": 150,
            "currency": "silver",
            "skill": "mechanics",
            "skill_level": 1,
        },
        [
            "`target` is the progress needed; a project completes when progress reaches it.",
            "When `cost` is non-zero, starting the project pays the owner that much of "
            "`currency` and checks the owner's `skill` against `skill_level`.",
            "`skill` is not checked at content load time, but it is compared to character "
            "skills in play; use a skill id from the campaign's rule set. The example's "
            "`mechanics` and `silver` names are illustrative.",
        ],
    ),
    "faction_asset": _guide(
        "faction_asset",
        "A faction's asset with category, rating, cost, and HP.",
        [
            _req("label", "string", "Display name of the asset."),
            _req("description", "string", "What the asset is and does."),
            _req("category", "string", "One of cunning, force, wealth."),
            _req("rating", "integer", "Asset rating from 1 through 8."),
            _req("cost", "integer", "Cost to acquire; 0 or more."),
            _req("hp", "integer", "Hit points; at least 1."),
            _req("magic", "string", "One of None, Low, Medium, High."),
            _opt("attack", "string", "Free-text attack rule, such as `C v. C/1d6`."),
            _opt("counter", "string", "Free-text counter rule."),
            _opt("qualities", "string[]", "Quality names such as Subtle or Action."),
        ],
        {
            "type": "faction_asset",
            "id": "custom-lantern-spies",
            "label": "Lantern Spies",
            "description": "Watchers on the harbour roofs report the movement of rival crews.",
            "category": "cunning",
            "rating": 1,
            "cost": 2,
            "hp": 3,
            "magic": "None",
            "attack": "C v. C",
            "counter": "",
            "qualities": ["Subtle"],
        },
        [
            "`category` is cunning, force, or wealth; `magic` is None, Low, Medium, or High; "
            "`rating` is 1 through 8; `hp` is at least 1.",
            "`attack`, `counter`, and `qualities` are free-form rules text and names for the "
            "faction tools.",
        ],
    ),
    "check": _guide(
        "check",
        "The dice and difficulty rules for a kind of check.",
        [
            _req("label", "string", "Display name of the check."),
            _req("dice", "string", "One dice formula, such as `2d6` or `1d20`."),
            _opt("unskilled", "integer", "Modifier when untrained; defaults to -1."),
            _opt(
                "default_difficulty",
                "integer",
                "Difficulty when none is given; defaults to 8.",
            ),
            _opt(
                "minimum_difficulty",
                "integer",
                "Lowest allowed difficulty; defaults to 2.",
            ),
            _opt(
                "maximum_difficulty",
                "integer",
                "Highest allowed difficulty; defaults to 30.",
            ),
            _opt(
                "modifier_cap",
                "integer",
                "Largest situational modifier either way, or 0 (default) for no cap.",
            ),
        ],
        {
            "type": "check",
            "id": "custom-shipwright-check",
            "label": "Shipwright Check",
            "dice": "2d6",
            "unskilled": -1,
            "default_difficulty": 8,
            "minimum_difficulty": 2,
            "maximum_difficulty": 30,
            "modifier_cap": 2,
        },
        [
            "`default_difficulty` must lie between `minimum_difficulty` and "
            "`maximum_difficulty`, and the maximum must not be below the minimum.",
            "`modifier_cap` of 0 means no cap; otherwise situational modifiers clamp to "
            "plus or minus the cap.",
            "Move and feature reactions can reference a check id in their `when` filters.",
        ],
    ),
    "move": _guide(
        "move",
        "A roll move with result bands, effects, and choices.",
        [
            _req("label", "string", "Display name of the move."),
            _req("description", "string", "When the move triggers and what it does."),
            _req("dice", "string", "One dice formula, such as `2d6`."),
            _req(
                "bands",
                "object[]",
                "Non-empty result bands: each has `label`, optional `text`, `min` (required "
                "except on the last band, descending), `effects`, and `choices`.",
            ),
            _opt(
                "stat",
                "string",
                "Stat id added to the roll, or `highest` to roll the best of `stat_choice`.",
            ),
            _opt(
                "stat_choice",
                "string[]",
                "Stats the player may choose from when the move has no fixed `stat`.",
            ),
            _opt(
                "skill",
                "string",
                "Skill id whose level adds to the roll; cannot combine with `skill_choice`.",
            ),
            _opt("skill_choice", "string[]", "Skill ids the player may choose from."),
            _opt(
                "skill_floor",
                "integer",
                "Lowest skill level counted; requires `skill`.",
            ),
            _opt(
                "requires_feature",
                "string",
                "Feature id the character must have to make the move.",
            ),
            _opt(
                "targeted",
                "boolean",
                "True when the move targets a specific character; defaults to false.",
            ),
            _opt(
                "needs_all_conditions",
                "boolean",
                "True when the move requires every condition the rule set defines.",
            ),
            _opt("tags", "string[]", "Tags used by feature reaction filters."),
        ],
        {
            "type": "move",
            "id": "custom-ship-handling",
            "label": "Ship Handling",
            "description": "When you work a ship through dangerous water, roll +Dexterity.",
            "dice": "2d6",
            "stat": "dex",
            "tags": ["travel"],
            "bands": [
                {"label": "10+", "min": 10, "text": "You bring her through cleanly."},
                {
                    "label": "7-9",
                    "min": 7,
                    "text": "You make it, but something strains.",
                    "effects": [{"op": "note", "text": "The rigging groans under the strain."}],
                },
                {
                    "label": "6-",
                    "text": "The sea takes its price.",
                    "choices": [
                        {
                            "id": "hull",
                            "label": "Take the hit on the hull",
                            "effects": [{"op": "noise", "delta": 1}],
                        }
                    ],
                },
            ],
        },
        [
            "Bands run from the highest `min` down; every band except the last needs an "
            "integer `min`, and the last must omit it.",
            "A band's `effects` always run on that result; a `choice`'s effects run only when "
            "the player picks that cost. Choices need unique `id`s.",
            "Band and choice effect lists accept all generic effect ops, including move-only "
            "ops. `$target`, `$weapon`, and `$skill` resolve from the move.",
            "`stat`, `skill`, and `requires_feature` must name ids in the campaign's rule "
            "set. The example's `dex` is a common stat id; substitute your rule set's stat.",
        ],
        effects=True,
    ),
    "counter": _guide(
        "counter",
        "A tracked counter with bounds, thresholds, and full effects.",
        [
            _req("label", "string", "Display name shown on the sheet and in logs."),
            _opt("description", "string", "What the counter tracks."),
            _opt("min", "integer", "Minimum value; defaults to 0 and may be negative."),
            _opt("max", "integer", "Maximum value; omit for an unbounded counter."),
            _opt("initial", "integer", "Starting value, at least `min`; defaults to `min`."),
            _opt(
                "full",
                "effect[]",
                "Effect list run when the counter reaches `max`; requires `max`.",
            ),
            _opt(
                "thresholds",
                "object",
                "Map of counter value (string key) to an effect list run when crossed upward.",
            ),
        ],
        {
            "type": "counter",
            "id": "custom-hull-stress",
            "label": "Hull Stress",
            "description": "Strain the ship has taken; at 6 the hull gives way.",
            "min": 0,
            "max": 6,
            "initial": 0,
            "thresholds": {
                "3": [{"op": "note", "text": "Timbers creak below the waterline."}],
            },
            "full": [{"op": "note", "text": "The hull splits open."}],
        },
        [
            "`initial` may not exceed `max`; `max` must be at least `min`. If `initial` is "
            "omitted it starts at `min`.",
            "`full` needs `max` and runs when the counter fills; each crossed threshold runs "
            "its effect list in increasing order, and values clamp to `[min, max]`.",
            "Effect lists here are validated with the rule set's counters, so they accept "
            "move-only ops too.",
            "Counter ids are referenced by features (`resource_counter`), conditions "
            "(`level_counter`), and `raise_stat` caps.",
        ],
        effects=True,
    ),
    "species": _guide(
        "species",
        "A people with name forms, blurb, and culture notes.",
        [
            _req("name", "string", "Singular name, such as `Emberkin`."),
            _req("plural", "string", "Plural name used for groups, such as `emberkin`."),
            _req("adjective", "string", "Adjective form, such as `emberkin`."),
            _req("blurb", "string", "Short description for the GM orientation."),
            _req("culture", "string", "Longer culture notes read by `lookup_species`."),
            _opt(
                "order",
                "integer",
                "Sort order, lowest first, with ties by name; the id breaks final ties.",
            ),
        ],
        {
            "type": "species",
            "id": "custom-emberkin",
            "name": "Emberkin",
            "plural": "emberkin",
            "adjective": "emberkin",
            "order": 90,
            "blurb": "Ash-blooded wanderers who read the future in coals.",
            "culture": "Emberkin travel in small caravans, tending banked fires that they "
            "believe carry the voices of their ancestors.",
        },
        [
            "Name, plural, and adjective must not collide with another species entry "
            "(case- and spacing-insensitive); they may coincide within one entry.",
            "A world's species list replaces the rule set's list when the world defines "
            "any, so keep name forms unique across the entries that will load together.",
            "`order` sorts entries; omitting it places the people after ordered ones.",
        ],
    ),
    "trigger": _guide(
        "trigger",
        "A JSON event hook that runs effect ops when the engine reaches a named moment.",
        [
            _req(
                "on",
                "string",
                "The engine event: rest, day_start, timer_expired, item_used, "
                "healed, stabilized, condition_gained, condition_ended, move_made, "
                "check_made, project_completed, or clock_threshold.",
            ),
            _opt(
                "when",
                "object",
                "Optional filters over the event's context fields; each value is a scalar "
                "or a list meaning any listed value. Context keys by event: rest "
                "(length, full, interrupted, scope); day_start (day); timer_expired "
                "(timer, item, label); item_used (item, target); healed (stat, amount); "
                "stabilized (by); condition_gained (condition); condition_ended "
                "(condition, how); move_made (move, total, band); check_made (check, total, "
                "success); project_completed (project); clock_threshold (clock, clock_id, "
                "threshold, filled).",
            ),
            _req(
                "effects",
                "object[]",
                "Non-empty effect list run when the event fires and `when` matches.",
            ),
            _opt(
                "target",
                "string",
                "Who the effects run on: character (the event subject, default), party "
                "(every living player character), or campaign (once, for campaign-safe ops "
                "only: note, clock, noise, vehicle).",
            ),
            _opt("description", "string", "What the trigger represents."),
        ],
        {
            "type": "trigger",
            "id": "custom-rest-warmth",
            "description": "A full, uninterrupted rest leaves the party warmed.",
            "on": "rest",
            "when": {"full": True, "interrupted": False},
            "target": "party",
            "effects": [{"op": "note", "text": "The party wakes warm and rested."}],
        },
        [
            "Triggers are validated with the rule set's counters, so they accept every "
            "generic effect op, including move-only ops such as counter, harm, clock, item, "
            "timer, and vehicle.",
            "`target` defaults to character: for subject events such as rest, timer_expired, "
            "item_used, healed, stabilized, condition_gained, move_made, and check_made the "
            "effects run on the event's subject; for day_start and project_completed they run "
            "on each living player character. Use party for all living player characters, or "
            "campaign for campaign-level ops.",
            "A feature may also carry inline triggers (the feature type's `triggers` field); "
            "those run only for the character holding the feature and cannot name a target.",
            "JavaScript-style equality applies; booleans match only booleans, so true does "
            "not match 1.",
        ],
        effects=True,
    ),
    "timer": _guide(
        "timer",
        "A named clock-bound effect whose effect list runs when its time runs out.",
        [
            _req("label", "string", "Display name shown on the character's timer."),
            _opt("description", "string", "What the timer represents."),
            _opt(
                "hours",
                "integer",
                "Hours until it runs out, 1 or more; defaults to 1.",
            ),
            _opt(
                "effects",
                "object[]",
                "Effect list run on the holder when the timer expires; defaults to empty.",
            ),
        ],
        {
            "type": "timer",
            "id": "custom-venom",
            "label": "Venom",
            "description": "A burning venom works through the blood.",
            "hours": 2,
            "effects": [
                {"op": "harm", "amount": 2},
                {"op": "note", "text": "The venom burns out."},
            ],
        },
        [
            "An item's `timer` field names a timer definition id and starts it when a use "
            "is spent; its `timer_hours` and `timer_label` override the definition's hours "
            "or label.",
            "The `timer` effect op starts or ends a named timer from any effect list; the "
            "effect context must include the campaign clock, as moves, triggers, item use, "
            "and condition effects do.",
            "When a timer expires, its effects run on the character that owned it, and the "
            "`timer_expired` trigger event fires with timer, item, and label context.",
        ],
        effects=True,
    ),
}


# ---------------------------------------------------------------------------
# Lookup and text helpers
# ---------------------------------------------------------------------------


def _kind_key(kind: str) -> str:
    """A case-insensitive lookup key for a content type id."""
    return kind.strip().casefold()


_BY_KIND: Mapping[str, ContentGuide] = {
    _kind_key(kind): item for kind, item in CUSTOM_CONTENT_GUIDES.items()
}


def guide(kind: str) -> ContentGuide | None:
    """The guide for a content type id, ignoring case, or None when it has none."""
    return _BY_KIND.get(_kind_key(kind))


def custom_content_kind(kind: str) -> ContentGuide | None:
    """The guide when a type can be custom-created, otherwise None."""
    return guide(kind)


def kind_list() -> list[dict[str, str]]:
    """Every custom content type with its one-line summary, sorted by type."""
    return [
        {"type": item.kind, "summary": item.summary}
        for item in sorted(CUSTOM_CONTENT_GUIDES.values(), key=lambda item: item.kind)
    ]


def _example_json(example: Mapping[str, Any]) -> str:
    """The guide example as pretty JSON."""
    return json.dumps(example, indent=2, ensure_ascii=False)


def describe_text(kind: str) -> str:
    """A field list, notes, and JSON example for a content type, or why it is unavailable."""
    found = guide(kind)
    if found is None:
        key = _kind_key(kind)
        reason = EXCLUDED_TYPES.get(key)
        if reason:
            return f"`{key}` cannot be created as campaign custom content: {reason}"
        return (
            f"Unknown content type {kind!r}. Use list_content_types to see the types "
            "available for custom content."
        )
    required = [field for field in found.fields if field.required]
    optional = [field for field in found.fields if not field.required]
    lines = [found.summary, "", "Fields:"]
    for field in (*required, *optional):
        status = "required" if field.required else "optional"
        lines.append(f"- {field.name} ({field.type}, {status}): {field.description}")
    if found.notes:
        lines.extend(["", "Notes:"])
        lines.extend(f"- {note}" for note in found.notes)
    lines.extend(["", "Example:", "```json", _example_json(found.example), "```"])
    text = "\n".join(lines)
    if found.effects:
        text = f"{text}\n\n{effect_ops_text()}"
    return text


def list_text() -> str:
    """Every custom content type as a ``type — summary`` line, plus a pointer to describe."""
    lines = [
        f"{item.kind} — {item.summary}"
        for item in sorted(CUSTOM_CONTENT_GUIDES.values(), key=lambda item: item.kind)
    ]
    lines.extend(
        [
            "",
            "Use describe_content_type with a type name for its fields, notes, and JSON example.",
        ]
    )
    return "\n".join(lines)


# Types that exist in the content loaders but cannot be created as campaign custom JSON.
# They either need executable Python, wire engine tools, or redefine rule-set schema.
EXCLUDED_TYPES: Mapping[str, str] = {
    # Code and tool wiring.
    "python_module": "Imports Python code; a JSON definition cannot ship executable code.",
    "hooks": "Binds Python functions from a python_module.",
    "rule_data": "Runs a Python configurator from a python_module.",
    "tool_call": "Wires engine tools, schemas, and WorldTools handlers; invalid changes can "
    "break the tool loop.",
    # Rule-set schema and engine rules.
    "rule_set": "Declares a rule set and its capabilities; selected per campaign rather than "
    "created by the GM.",
    "stat": "A character-schema stat; changing it alters every sheet and check in the rule set.",
    "skill": "A character-schema skill; changing it alters progression and picks.",
    "character_field": "Schema for character creation and edit fields.",
    "campaign_field": "Schema for campaign options shown at creation and in settings.",
    "feature_type": "Names and groups the rule set's feature kinds.",
    "character_layout": "UI panel layout for the creation and advancement screens.",
    "character_template": "A ready-made standard character preset for the creation screen.",
    "injury_table": "A combat injury table tied to the combat rules.",
    "combat": "Engine combat rules such as initiative, defense, harm, and dying.",
    "encounter_grid": "Encounter grid geometry and defaults.",
    "advancement": "Advancement and level-up option rules.",
    "level_up": "Level progression tracks, thresholds, and picks.",
    "period": "Downtime or game period definitions.",
    "tally": "Structured tally rules.",
    "relation": "Relationship rules.",
    "rest": "Rest lengths and recovery rules.",
    "clock": "Game-time clock parts; use campaign_clock for a progress track.",
    "housekeeping": "Journal and housekeeping rules.",
    "checklist": "The GM's per-turn checklist.",
    "item_size": "Inventory size-to-slot mapping.",
    "inventory": "Inventory pools and slot limits.",
    "magic": "Magic model and casting rules.",
    "marketplace": "Marketplace and currency rules.",
    "service": "Marketplace services tied to a marketplace.",
    "hireling": "Hireling rules.",
    "narration": "Narration settings such as the speech sentence cap.",
    "travel": "Travel procedure rules.",
    "journey": "Journey event tables and overland rules.",
    "wilderness": "Wilderness exploration rules.",
    "encounter_terrain": "Encounter terrain kinds and movement rules.",
    "encounter_object": "The encounter object catalogue.",
    "encounter_template": "Authored local map templates.",
    "world_terrain": "World map terrain kinds.",
    "road": "Road kinds drawn on the world map.",
    # World and module structure.
    "world": "A world template is authored content, not a GM-invented definition.",
    "location": "Locations are created and changed with GM world tools.",
    "npc": "NPCs are created and changed with GM tools; world authoring only.",
    "region": "World map regions are created with GM map tools.",
    "map_road": "World map roads are edited with GM map tools.",
    "route": "Location routes are travel connections managed by GM location tools.",
    "module": "A module bundle manifest; authored separately from single custom definitions.",
}
# A second name for callers that present these as unsupported rather than excluded.
UNSUPPORTED_TYPES: Mapping[str, str] = EXCLUDED_TYPES
