"""Offers a rule set's tool calls to the GM and runs the ones it requests."""

from __future__ import annotations

import copy
import difflib
import inspect
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, is_dataclass, replace
from dataclasses import field as dataclass_field
from typing import Any

from cygnusloom.content.library import (
    CONTEXT_ARGUMENT,
    PASS_REF_KEY,
    PROMPT_ARGUMENT,
    MoveChoice,
    PlayerInput,
    ToolCall,
)
from cygnusloom.llm.base import LLMError, ToolRequest
from cygnusloom.rules.context import ToolContext, brief
from cygnusloom.rules.dice import is_formula, roll_values
from cygnusloom.services.attacks import modifier_name
from cygnusloom.services.common import InvalidInput, NotFound, ReactionChoice

logger = logging.getLogger(__name__)

_PYTHON_TYPES: dict[str, type] = {"string": str, "array": list, "object": dict}
# The review may read these to check the record, even though they cannot change it.
_REVIEW_LOOKUPS = frozenset(
    {"all_at_location", "get_statblock", "lookup_condition", "lookup_feature", "lookup_rule"}
)
# Tool-schema bytes are sent on every tool-bearing round. The authored schema stays the source
# of truth for the engine; the wire copy may omit documentation and long choice lists, which the
# engine still validates. `full` keeps the authored schema for an A/B comparison.
WIRE_TOOL_SCHEMA_MODES = ("full", "compact", "summary", "brief")
_WIRE_STRUCTURAL_KEYS = (
    "type",
    "properties",
    "required",
    "items",
    "additionalProperties",
    "oneOf",
    "anyOf",
    "allOf",
    "not",
    "$ref",
    "const",
    "format",
    "pattern",
    "default",
)
_CHARACTER_SCHEMA_BYTES = 500
LOAD_TOOL = "load_tool"
# The engine's own tool that ends the state step. It takes one short note per turn-checklist
# area, so the checklist never becomes narration prose.
FINISH_STATE_STEP = "finish_state_step"
# Optional tool groups are data-like policy, not state. A tool not named here is always
# available. New ruleset tools therefore stay available until deliberately gated.
TOOL_GROUPS: dict[str, frozenset[str]] = {
    "combat": frozenset(
        {
            "attack",
            "player_attack",
            "resolve_attacks",
            "player_save",
            "roll_save",
            "player_initiative",
            "start_encounter",
            "stage_encounter",
            "end_encounter",
            "add_participant",
            "remove_participant",
            "adjust_encounter_order",
            "roll_initiative",
            "check_morale",
            "surrender",
            "retreat",
            "player_retreat",
            "resolve_group_break",
            "grapple",
            "break_grapple",
            "execute",
            "prepare_execution",
            "surprise",
            "stabilize",
            "harm_character",
            "resolve_hazard",
            "heal_character",
            "add_condition",
            "end_condition",
            "add_penalty",
            "set_condition",
            "recover_character",
            "add_strain",
            "heal_strain",
            "total_defense",
        }
    ),
    "maps": frozenset(
        {
            "map_options",
            "create_local_map",
            "update_local_map",
            "set_map_cells",
            "fill_map_cells",
            "place_map_token",
            "remove_map_token",
            "create_encounter_map",
            "update_encounter_map",
            "delete_encounter_map",
            "create_region",
            "update_region",
            "create_road",
            "update_road",
            "update_world_map",
            "travel",
            "wilderness_action",
            "dungeon_cycle",
        }
    ),
    "magic": frozenset(
        {
            "cast_spell",
            "prepare_spells",
            "learn_spell",
            "learn_focus",
            "learn_art",
            "commit_effort",
            "recover_effort",
            "create_magic_item",
            "give_spellbook",
            "give_scroll",
            "use_charge",
            "recharge_charged_item",
        }
    ),
    "advancement": frozenset(
        {
            "take_advancement",
            "level_up",
            "gain_xp",
            "spend_skill_point",
            "improve_attribute",
            "gain_growth",
            "choose_feature_choice",
            "start_project",
            "advance_project",
            "abandon_project",
            "list_projects",
            "end_period",
        }
    ),
    "factions": frozenset(
        {
            "create_faction",
            "update_faction",
            "remove_faction",
            "adjust_faction_points",
            "add_faction_asset",
            "update_faction_asset",
            "remove_faction_asset",
            "damage_faction_asset",
            "repair_faction_asset",
            "faction_asset_acted",
            "take_faction_turn",
            "list_factions",
        }
    ),
    "market": frozenset(
        {"buy_item", "buy_service", "search_marketplace", "change_currency", "transfer_currency"}
    ),
    # The record lookups are here so the first tool list stays small; a message about
    # something that already happened loads them, and load_tool can always fetch them.
    "record": frozenset({"search_log", "list_log_types", "rename"}),
    # Source document lookups are loaded automatically when a campaign has documents.
    "documents": frozenset({"list_documents", "read_document", "search_documents"}),
    # Campaign JSON content tools stay out of the default list until the GM invents or
    # manages custom rules content.
    "content": frozenset(
        {
            "list_content_types",
            "describe_content_type",
            "create_custom_content",
            "update_custom_content",
            "delete_custom_content",
            "list_custom_content",
            "grant_custom_feature",
        }
    ),
}
_CHARACTER_OPTIONS_SCHEMA = {
    "type": "object",
    "description": (
        "Optional character options: stats, templates, fields, and feature picks. Use "
        "character_options for the valid field values."
    ),
    "additionalProperties": True,
}
# Short choice lists are cheaper to keep than to have the model guess and retry a tool round. The
# line is set to hold a tool's whole fixed vocabulary — `find`'s kinds are the longest at 21 — and
# stays far below a rule set's content ids, which the lookup tools hand out one call at a time.
_WIRE_SMALL_ENUM = 24


@dataclass(frozen=True)
class Ask:
    """The tool needs the player to roll `dice` or type a reply to `text` first. A prompt with
    `choices` is a move band's cost the player picks after the roll; `move`, `band`, `roll`, and
    `total` identify the roll the choice belongs to."""

    text: str
    dice: str
    details: str | None = None
    choices: tuple[MoveChoice | Mapping[str, str], ...] = ()
    move: str = ""
    band: str = ""
    roll: int = 0
    total: int = 0
    # Optional reactions the player may allow on this roll, as feature names.
    optional: tuple[str, ...] = ()
    # A reaction waiting on the player's choice or reroll, with the first roll's details.
    reaction: Mapping[str, Any] | None = None
    # A choice to decline the action without answering the prompt, such as holding a reaction
    # instead of making an opportunity attack, with a short help text. Empty when none is offered.
    decline: str = ""
    decline_text: str = ""
    # The character the prompt is for, when its tool names one. Its player answers the prompt;
    # empty keeps the prompt with the player whose message opened the turn.
    character: str = ""
    # The target, skill, and weapon the move names, so a band choice can apply its effects.
    target: str = ""
    skill: str = ""
    weapon: str = ""


@dataclass(frozen=True)
class RollAnswer:
    total: int
    # The individual dice, when the engine rolled them, so a feature can reroll 1s.
    dice: tuple[int, ...] = ()
    # Whether the player allowed the optional reactions offered with the prompt.
    use_optional: bool = False


@dataclass(frozen=True)
class TextAnswer:
    text: str


@dataclass(frozen=True)
class DeclineAnswer:
    """The player chose not to take the prompted action, such as keeping a reaction instead
    of making an opportunity attack. Nothing is rolled and nothing is spent."""


@dataclass(frozen=True)
class ChoiceAnswer:
    """The player picked one of the choices a move band offered."""

    choice: str


@dataclass(frozen=True)
class ToolRun:
    output: str
    activity: str | None
    # The handle behind each ref argument the call used, by argument name. The message the model
    # reads carries them (see `turns._tool_ran`), which is what lets it copy a handle into its
    # next call instead of writing the name it just read.
    refs: Mapping[str, str] = dataclass_field(default_factory=dict)


def tool_specs(
    tool_calls: Mapping[str, ToolCall],
    journal_step: bool = False,
    review_step: bool = False,
) -> list[dict[str, Any]] | None:
    """The tool list for a chat request, or None when there are no tools for it. The journal step
    gets only its own tools; the turn review gets only its undo tool and the review lookups, so
    it judges the narration instead of rewriting the record; every other step gets the usual
    tools."""
    if journal_step:
        selected = [tool for tool in tool_calls.values() if tool.journal_step]
    elif review_step:
        selected = [
            tool
            for tool in tool_calls.values()
            if not tool.journal_step
            and (tool.review_step or (tool.lookup and tool.name in _REVIEW_LOOKUPS))
        ]
    else:
        selected = [
            tool for tool in tool_calls.values() if not tool.journal_step and not tool.review_step
        ]
    if not selected:
        return None
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        }
        for tool in selected
    ]


def tool_groups(name: str) -> set[str]:
    """The optional groups a tool belongs to. Tools not named in TOOL_GROUPS are core."""
    return {group for group, names in TOOL_GROUPS.items() if name in names}


def tool_group_names(tool_calls: Mapping[str, ToolCall]) -> set[str]:
    """Every optional group a rule set's tools belong to, so the turn checklist covers all of
    the rule set's general areas and no others."""
    return {group for tool in tool_calls.values() for group in tool_groups(tool.name)}


def state_tool_groups(
    state: Any,
    text: str,
) -> set[str]:
    """The optional groups a state action needs. The model can load another group with
    `load_tool`; keeping the default small is what makes a long tool round cheaper."""
    groups: set[str] = set()
    lower = text.casefold()
    if getattr(state, "custom_content", None) or _mentions(
        lower,
        (
            "invent",
            "custom",
            "homebrew",
            "houserule",
            "expansion",
            "new rule",
            "new item",
            "new monster",
            "new spell",
            "new species",
            "new vehicle",
            "new condition",
            "spelljammer",
            "define a",
            "define an",
            "describe_content",
        ),
    ):
        groups.add("content")
    if getattr(state, "encounter", None) is not None or _mentions(
        lower,
        (
            "attack",
            "fight",
            "swing",
            "strike",
            "shoot",
            "defend",
            "weapon",
            "sword",
            "kill",
            "grapple",
            "surrender",
            "flee",
            "hostile",
            "encounter",
            "ambush",
            "bow",
            "hired",
            "band",
            "trap",
            "pits",
            "guard",
            "raid",
            "troop",
        ),
    ):
        groups.add("combat")
    if getattr(state, "maps", None) or _mentions(
        lower,
        (
            "map",
            "room",
            "search",
            "explore",
            "dungeon",
            "cave",
            "mill",
            "camp",
            "travel",
            "journey",
            "road",
            "shore",
            "climb",
            "enter",
        ),
    ):
        groups.add("maps")
    if _mentions(
        lower, ("spell", "cast", "magic", "enchant", "potion", "effort", "ritual", "art", "focus")
    ):
        groups.add("magic")
    if _mentions(
        lower,
        (
            "level",
            "advance",
            "experience",
            "train",
            "project",
            "skill",
            "attribute",
            "growth",
            "study",
            "xp",
            "mastery",
            "retrain",
            "drill",
        ),
    ):
        groups.add("advancement")
    if _mentions(lower, ("faction", "college", "house", "cup", "guild", "council", "factional")):
        groups.add("factions")
    if _mentions(
        lower,
        (
            "buy",
            "sell",
            "price",
            "shop",
            "market",
            "trade",
            "pay",
            "coin",
            "silver",
            "gold",
            "purchase",
        ),
    ):
        groups.add("market")
    if _mentions(
        lower,
        (
            "remember",
            "recall",
            "remind",
            "recognize",
            "recognise",
            "familiar",
            "met ",
            "heard",
            "know",
            "sure",
            "check",
            "confirm",
            "earlier",
            "previous",
            "previously",
            "last time",
            "last night",
            "yesterday",
            "history",
            "log",
            "record",
            "again",
            "already",
            "ago",
            "back",
            "return",
            "award",
            "paid",
            "pay",
            "promise",
            "promised",
            "said",
            "told",
            "who",
            "what happened",
            "where did",
            "when did",
            "how long",
            "did we",
            "did i",
            "have we",
            "had we",
            "since",
            "past",
        ),
    ):
        groups.add("record")
    return groups


def _mentions(text: str, words: tuple[str, ...]) -> bool:
    return any(word in text for word in words)


def _load_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": LOAD_TOOL,
            "description": "Load another tool group when the action needs a tool that is not offered yet. Call it, then use the loaded tools in the next round.",
            "parameters": {
                "type": "object",
                "properties": {
                    "group": {
                        "type": "string",
                        "enum": sorted(TOOL_GROUPS),
                        "description": "The group to load.",
                    }
                },
                "required": ["group"],
            },
        },
    }


def checklist_tool_spec(items: Mapping[str, str]) -> dict[str, Any]:
    """The engine tool that ends the state step, with one argument per checklist area. Its
    arguments are internal notes for the state step, never narration, so the narrator is not
    offered this tool and the turn's narration messages leave the exchange out."""
    return {
        "type": "function",
        "function": {
            "name": FINISH_STATE_STEP,
            "description": (
                "Finish the state step after checking every area of the turn checklist. Include "
                "it in the same reply as your last changes; the engine runs it after the other "
                'calls. Give one short note per area: what changed, or "no change". You do '
                "not need the tool results to write the notes. The notes are internal and are "
                "never shown to the player."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    key: {
                        "type": "string",
                        "description": f'{text}. What changed, or "no change".',
                    }
                    for key, text in items.items()
                },
                "required": list(items),
            },
        },
    }


def wire_tool_specs(
    tool_calls: Mapping[str, ToolCall],
    journal_step: bool = False,
    review_step: bool = False,
    mode: str = "compact",
    include_groups: set[str] | None = None,
    load_tools: bool = False,
) -> list[dict[str, Any]] | None:
    """The tool list sent to a provider. `mode` controls how much of the authored schema reaches
    the wire; the engine always validates against the full schema in `tool_specs`. `brief` also
    shortens each top-level description to its first sentence."""
    if mode not in WIRE_TOOL_SCHEMA_MODES:
        raise ValueError(f"unknown tool schema mode {mode!r}")
    specs = tool_specs(tool_calls, journal_step=journal_step, review_step=review_step)
    if include_groups is not None:
        specs = [
            spec
            for spec in specs or []
            if not tool_groups(spec["function"]["name"])
            or tool_groups(spec["function"]["name"]) & include_groups
        ]
    if load_tools:
        specs = [*(specs or []), _load_tool_spec()]
    if not specs or mode == "full":
        return specs
    return [
        {
            "type": "function",
            "function": {
                "name": spec["function"]["name"],
                "description": (
                    brief(spec["function"]["description"], 240)
                    if mode in ("summary", "brief")
                    else spec["function"]["description"]
                ),
                "parameters": _wire_schema(
                    spec["function"]["parameters"],
                    description_depth=1 if mode in ("compact", "summary") else 0,
                    description_limit=80 if mode == "summary" else None,
                ),
            },
        }
        for spec in specs
    ]


def _wire_schema(
    schema: Any,
    depth: int = 0,
    description_depth: int = 1,
    description_limit: int | None = None,
) -> Any:
    """A smaller but still valid JSON Schema. Structural keys stay; descriptions deeper than
    `description_depth`, numeric bounds, and long enums are dropped. A `description_limit`
    shortens the descriptions that remain. The authored schema stays on the ToolCall and is what
    `run_tool` validates against."""
    if isinstance(schema, list):
        return [_wire_schema(item, depth, description_depth, description_limit) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key in _WIRE_STRUCTURAL_KEYS:
        if key not in schema:
            continue
        value = schema[key]
        if key == "properties" and isinstance(value, dict):
            out[key] = {
                name: _wire_property(name, child, depth + 1, description_depth, description_limit)
                for name, child in value.items()
            }
        elif key in ("items", "additionalProperties", "not"):
            out[key] = _wire_schema(value, depth + 1, description_depth, description_limit)
        elif key in ("oneOf", "anyOf", "allOf") and isinstance(value, list):
            out[key] = [
                _wire_schema(item, depth + 1, description_depth, description_limit)
                for item in value
            ]
        else:
            out[key] = value
    if "description" in schema and depth <= description_depth:
        text = schema["description"]
        if description_limit is not None:
            text = brief(text, description_limit)
        out["description"] = text
    if "enum" in schema:
        enum_type = _wire_enum_type(schema["enum"])
        if "type" not in out and enum_type is not None:
            out["type"] = enum_type
        if len(schema["enum"]) <= _WIRE_SMALL_ENUM:
            out["enum"] = schema["enum"]
        elif "description" not in out and depth <= description_depth:
            out["description"] = "A valid id from the campaign content; use its lookup tool."
    return out


def _wire_property(
    name: str,
    schema: Any,
    depth: int,
    description_depth: int,
    description_limit: int | None,
) -> Any:
    if (
        name == "character"
        and isinstance(schema, dict)
        and len(json.dumps(schema, separators=(",", ":"))) > _CHARACTER_SCHEMA_BYTES
    ):
        return dict(_CHARACTER_OPTIONS_SCHEMA)
    return _wire_schema(schema, depth, description_depth, description_limit)


def _wire_enum_type(values: Any) -> str | None:
    """The JSON type a dropped enum implies, so the wire schema is not empty."""
    if not isinstance(values, list) or not values:
        return None
    first = values[0]
    if isinstance(first, bool):
        return None
    if isinstance(first, str):
        return "string"
    if isinstance(first, int):
        return "integer"
    if isinstance(first, float):
        return "number"
    return None


def find_tool(tool_calls: Mapping[str, ToolCall], name: str) -> ToolCall | None:
    return next((t for t in tool_calls.values() if t.name == name), None)


_REFUSAL_SAFE_TOOLS = frozenset({"ooc", "speak", "set_music", "roll_dice", "refuse_action"})


def _allowed_after_refusal(tool: ToolCall) -> bool:
    """Whether a tool may run after the turn recorded a refusal. Lookups, the journal and review
    steps, dialogue, music, dice, and the refusal itself change nothing for the refused action."""
    return tool.lookup or tool.journal_step or tool.review_step or tool.name in _REFUSAL_SAFE_TOOLS


async def run_tool(
    tool_calls: Mapping[str, ToolCall],
    request: ToolRequest,
    answer: RollAnswer | TextAnswer | ChoiceAnswer | None = None,
    ctx: ToolContext | None = None,
    *,
    reaction_confirmed: bool = False,
) -> ToolRun | Ask:
    """Run one requested tool.

    A tool with `player_input` needs an answer first. Without one this returns an `Ask`
    for the player. When a move's result offers choices, the same `Ask` carries them so the
    player can pick the cost of the band the roll reached. A tool that would spend a player
    character's reaction also returns an `Ask`, unless `reaction_confirmed` says the player
    already chose to use it. Problems are returned as an `error` object rather than raised, so
    the model can recover. Provider failures (`LLMError`) are raised, because the turn cannot
    go on."""
    tool = find_tool(tool_calls, request.name)
    if tool is None:
        return ToolRun(_error(_unknown_tool(tool_calls, request.name)), None)
    arguments, problem = _parse_arguments(request.arguments)
    if problem:
        return ToolRun(_error(problem), None)
    arguments = _coerce_arguments(tool.parameters, arguments)
    problem = check_arguments(tool.parameters, arguments)
    if problem:
        return ToolRun(_error(problem), None)
    ctx = _asking_context(ctx, reaction_confirmed)
    handles: dict[str, str] = {}
    problem = _resolve_refs(tool, arguments, ctx, handles)
    if problem:
        return ToolRun(_error(problem), None)
    if ctx is not None and not _allowed_after_refusal(tool):
        refused = getattr(ctx.world, "turn_refused", None)
        if refused is not None and refused():
            return ToolRun(
                _error(
                    "the player's action was refused this turn, so nothing about it is done; "
                    "make no change for it and let the player restate the action"
                ),
                None,
            )
    if tool.player_input is None:
        return await _run_checked(tool, arguments, ctx, handles)
    character_param = tool.player_input.character_param
    character = str(arguments.get(character_param, "") or "") if character_param else ""
    if answer is None:
        answer = _reported_roll_answer(tool, arguments, ctx)
    if answer is None:
        # A tool that declares a precheck refuses an impossible request to the GM now, rather
        # than turning it into a prompt the player would answer into an error.
        if tool.player_input.precheck is not None:
            problem = _precheck(tool.player_input.precheck, arguments, ctx)
            if problem is not None:
                return ToolRun(_error(problem), None)
        dice, problem = _dice_for(tool.player_input, arguments, ctx)
        if problem is not None:
            return ToolRun(_error(problem), None)
        if not is_formula(dice):
            return ToolRun(_error(f"{dice!r} is not a dice formula such as '1d8'"), None)
        if character and ctx is not None and ctx.world.gm_plays(character):
            # The GM plays this character, so the table is never asked to roll for them. The
            # tool rolls its own dice, exactly as it does for an NPC, and a reroll reaction the
            # rule set would hand back to the player is finished here as well.
            arguments.pop(PROMPT_ARGUMENT, None)
            checked = await _run_checked(tool, arguments, ctx, handles)
            return checked if isinstance(checked, Ask) else _gm_answers(checked, ctx)
        shown = dict(arguments)
        if tool.player_input.dice_param:
            shown[tool.player_input.dice_param] = dice
        optional: tuple[str, ...] = ()
        if ctx is not None and tool.player_input.optional == "check":
            check = str(arguments.get("check") or tool.bind.get("check", ""))
            optional = tuple(
                ctx.world.optional_check_reactions(
                    character,
                    check,
                    str(arguments.get("skill", "")),
                    str(arguments.get("stat", "")),
                    str(arguments.get("cause", "")),
                )
            )
        elif ctx is not None and tool.player_input.optional == "save":
            optional = tuple(
                ctx.world.optional_save_reactions(
                    character,
                    str(arguments.get("save", "")),
                    str(arguments.get("cause", "")),
                )
            )
        # A reaction attack is the player's own choice, so the prompt offers to keep the
        # reaction unsent as well as to roll.
        decline = ""
        decline_text = ""
        if arguments.get("reaction") is True:
            decline = "Hold your reaction"
            decline_text = "Take no opportunity attack and keep your reaction."
        return Ask(
            text=arguments[PROMPT_ARGUMENT],
            dice=dice,
            details=_details(tool, shown),
            optional=optional,
            character=character,
            decline=decline,
            decline_text=decline_text,
            target=str(arguments.get("target", "") or ""),
            skill=str(arguments.get("skill", "") or ""),
            weapon=str(arguments.get("weapon", "") or ""),
        )
    prompt_text = str(arguments.get(PROMPT_ARGUMENT, ""))
    details = _details(tool, arguments)
    arguments.pop(PROMPT_ARGUMENT, None)
    if isinstance(answer, TextAnswer):
        return ToolRun(json.dumps({"player_text": answer.text}), None)
    if isinstance(answer, ChoiceAnswer):
        return ToolRun(_error("that tool does not take a choice"), None)
    if tool.player_input.dice_param:
        arguments.pop(tool.player_input.dice_param, None)
    if tool.player_input.dice_values_param is not None:
        arguments[tool.player_input.dice_values_param] = list(answer.dice)
    if tool.player_input.optional_param is not None:
        arguments[tool.player_input.optional_param] = answer.use_optional
    if tool.player_input.param is not None:
        arguments[tool.player_input.param] = answer.total
    if tool.player_input.weapon_roll_param is not None:
        arguments[tool.player_input.weapon_roll_param] = answer.total
    result = await _run_checked(tool, arguments, ctx, handles)
    if isinstance(result, Ask):
        return result
    # A check or save reaction that rerolls waits for the player's own roll, not the engine's.
    payload = _json_object(result.output)
    pending = payload.get("reaction_pending") if isinstance(payload, dict) else None
    if isinstance(pending, dict):
        return _reaction_ask(details, pending, character)
    # A move band may offer the player a cost to choose. The roll has happened, so the engine
    # asks which one the player picks instead of ending the tool here. The band's own text is
    # shown with the prompt, so the player reads the outcome they are choosing within.
    if isinstance(answer, RollAnswer) and tool.player_input.move_param is not None:
        payload = _json_object(result.output)
        choices = payload.get("choices") if payload is not None else None
        if isinstance(choices, list) and choices:
            band_text = str(payload.get("text", "")).strip()
            text = f"{prompt_text}\n\n{band_text}".strip() if band_text else prompt_text
            return Ask(
                text=text,
                dice="",
                details=details,
                choices=tuple(choices),
                move=str(payload.get("move", "")),
                band=str(payload.get("band", "")),
                roll=_whole(payload.get("roll")),
                total=_whole(payload.get("total")),
                character=character,
                target=str(payload.get("target", "") or ""),
                skill=str(payload.get("skill", "") or ""),
                weapon=str(payload.get("weapon", "") or ""),
            )
    return result


def _asking_context(
    ctx: ToolContext | None, reaction_confirmed: bool
) -> ToolContext | None:
    """The context a tool runs with. The tool layer is where a reaction becomes the player's
    choice; direct rule-set calls keep the defaults and never prompt. A test may pass a plain
    namespace instead of a ToolContext, so the flags are set on a copy either way."""
    if ctx is None:
        return None
    if is_dataclass(ctx) and not isinstance(ctx, type):
        return replace(ctx, ask_players=True, reaction_confirmed=reaction_confirmed)
    asking = copy.copy(ctx)
    # A test may hand run_tool a plain namespace rather than a ToolContext.
    asking.ask_players = True  # type: ignore[attr-defined]
    asking.reaction_confirmed = reaction_confirmed  # type: ignore[attr-defined]
    return asking


def _reported_roll_answer(
    tool: Any, arguments: Mapping[str, Any], ctx: Any
) -> RollAnswer | None:
    """The player's own roll, already reported this turn for this tool and character.

    A live turn asked a player to shoot a walker, the GM's follow-up call left out the target
    and failed, and the retry asked the player to roll the same shot again. The dice were
    already reported, so a retried call uses them rather than prompting twice for one action.
    """
    if ctx is None or tool.player_input is None:
        return None
    lookup = getattr(getattr(ctx, "world", None), "reported_roll", None)
    if lookup is None:
        return None
    character_param = tool.player_input.character_param
    character = str(arguments.get(character_param, "") or "") if character_param else ""
    move_param = tool.player_input.move_param
    move = str(arguments.get(move_param, "") or "") if move_param else ""
    found = lookup(
        tool.name,
        move,
        character,
        target=str(arguments.get("target", "") or ""),
        skill=str(arguments.get("skill", "") or ""),
        weapon=str(arguments.get("weapon", "") or ""),
    )
    if not found:
        return None
    return RollAnswer(
        total=int(found.get("total", 0)),
        dice=tuple(int(value) for value in found.get("dice", ())),
    )


async def _run_checked(
    tool: ToolCall,
    arguments: dict[str, Any],
    ctx: ToolContext | None,
    refs: Mapping[str, str] | None = None,
) -> ToolRun | Ask:
    """Run a tool, turning an engine reaction choice into the player's prompt. Nothing has been
    spent when the choice is raised: the engine asks before it records anything."""
    try:
        return await _call(tool, arguments, ctx, refs)
    except ReactionChoice as choice:
        return _reaction_choice_ask(choice)


def _reaction_choice_ask(choice: ReactionChoice) -> Ask:
    """The prompt shown when a player character would spend their reaction. The player chooses
    to use it or keep it; a kept reaction spends nothing."""
    cause = choice.cause or "this action"
    return Ask(
        text=f"{choice.character} can spend their reaction on {cause}. Use it?",
        dice="",
        choices=(
            {"id": "use", "label": "Use reaction", "text": cause},
            {"id": "decline", "label": "Keep reaction", "text": "Nothing is spent."},
        ),
        reaction={
            "kind": "reaction",
            "character": choice.character,
            "cause": cause,
            "resource": choice.resource,
        },
        character=choice.character,
    )


def _gm_answers(result: ToolRun, ctx: ToolContext) -> ToolRun:
    """Finish a reroll reaction a tool left for the player, for a character the GM plays. The
    engine rolls the reaction's dice, so the tool needs no answer from the table."""
    payload = _json_object(result.output)
    pending = payload.get("reaction_pending") if isinstance(payload, dict) else None
    if not isinstance(pending, dict):
        return result
    values, total = roll_values(str(pending.get("dice", "")), ctx.world.rng, plus=ctx.world.plus)
    final = ctx.world.resolve_reaction(pending, total, values)
    return ToolRun(json.dumps(final, separators=(",", ":"), ensure_ascii=False), None)


def _reaction_ask(details: str, pending: Mapping[str, Any], character: str = "") -> Ask:
    """The prompt a player sees when a check or save reaction can reroll."""
    feature = str(pending.get("feature_name", "the ability"))
    kind = "save" if pending.get("kind") == "save" else "check"
    original = pending.get("original_total", pending.get("original_roll", ""))
    original_text = f"First result: {original}." if original != "" else ""
    character = character or str(pending.get("name", "") or "")
    if pending.get("optional"):
        text = f"{feature} can reroll that failed {kind}. Use it?"
        choice_text = str(pending.get("sheet") or pending.get("text", ""))
        return Ask(
            text=text,
            dice="",
            details=details,
            choices=(
                {"id": "use", "label": f"Use {feature}", "text": choice_text},
                {"id": "decline", "label": "Decline", "text": "Keep the first result."},
            ),
            reaction=pending,
            character=character,
        )
    dice = str(pending.get("dice", ""))
    text = f"{feature}: roll {dice} for the reroll."
    return Ask(
        text=text,
        dice=dice,
        details=" ".join(part for part in (original_text, details) if part),
        reaction=pending,
        character=character,
    )


def _precheck(name: str, arguments: Mapping[str, Any], ctx: ToolContext | None) -> str | None:
    """Why a player-input tool refuses the request before asking the player, or None to ask.

    The named WorldTools method sees the arguments it accepts, so a tool's schema may carry
    fields the check does not use. Its refusal reaches the GM exactly like the tool's own, which
    lets the GM correct the request instead of the player rolling for an action that cannot
    happen."""
    if ctx is None:
        return "this tool cannot run without a campaign"
    method = getattr(ctx.world, name)
    accepted = inspect.signature(method).parameters
    call_arguments = {key: value for key, value in arguments.items() if key in accepted}
    try:
        method(**call_arguments)
    except ReactionChoice:
        # A reaction choice is the player's, not a refused request; the prompt comes when the
        # tool runs for real.
        return None
    except (InvalidInput, NotFound) as exc:
        return str(exc)
    except Exception:
        logger.exception("precheck %s failed", name)
        return "the tool failed"
    return None


def _unknown_tool(tool_calls: Mapping[str, ToolCall], name: str) -> str:
    """The error for a tool name that is not offered, naming the closest ones if any."""
    names = [tool.name for tool in tool_calls.values()]
    close = difflib.get_close_matches(name, names, n=3, cutoff=0.5)
    if close:
        options = ", ".join(repr(option) for option in close)
        return f"there is no tool named {name!r}; did you mean {options}?"
    return f"there is no tool named {name!r}"


def _parse_arguments(raw: str) -> tuple[Any, str | None]:
    """Parse a tool call's arguments. Models sometimes send a trailing comma or wrap the object
    in a JSON string, so those two slips are repaired before the schema check."""
    text = raw
    for _ in range(3):
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            repaired = re.sub(r",\s*([}\]])", r"\1", text)
            if repaired == text:
                return None, "the arguments were not valid JSON"
            text = repaired
            continue
        if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
            text = value
            continue
        return value, None
    return None, "the arguments were not valid JSON"


def _coerce_arguments(schema: Mapping[str, Any], arguments: Any) -> Any:
    """Fit a model's arguments to the tool's schema where that is unambiguous: a string where a
    list belongs, a numeric string where a number belongs, a JSON string where an object belongs,
    and enum spellings that differ only in case or separators. Anything still wrong is left for
    `check_arguments` to report."""
    if not isinstance(arguments, Mapping):
        return arguments
    properties = schema.get("properties", {})
    return {
        name: _coerce_value(properties[name], value)
        if isinstance(properties.get(name), Mapping)
        else value
        for name, value in arguments.items()
    }


def _coerce_value(schema: Mapping[str, Any], value: Any) -> Any:
    expected = schema.get("type")
    if expected == "object":
        if isinstance(value, str):
            parsed = _json_or_none(value)
            if isinstance(parsed, Mapping):
                value = parsed
        if isinstance(value, Mapping):
            value = _coerce_arguments(schema, value)
    elif expected == "array":
        value = _as_list(value)
        items = schema.get("items")
        if isinstance(items, Mapping) and isinstance(value, list):
            value = [_coerce_value(items, item) for item in value]
    elif expected == "integer":
        value = _as_integer(value)
    elif expected == "number":
        value = _as_number(value)
    elif expected == "boolean":
        value = _as_boolean(value)
    elif expected == "string":
        value = _as_string(value)
    if "enum" in schema:
        value = _enum_match(value, schema["enum"])
    return value


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _as_list(value: Any) -> Any:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        parsed = _json_or_none(text)
        if isinstance(parsed, list):
            return parsed
        return [part.strip() for part in re.split(r"[,\n]", text) if part.strip()]
    return [value]


def _as_integer(value: Any) -> Any:
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if not isinstance(value, str):
        return value
    text = value.strip()
    try:
        return int(text)
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        return value
    return int(number) if number.is_integer() else value


def _as_number(value: Any) -> Any:
    if isinstance(value, (bool, int, float)):
        return value
    if not isinstance(value, str):
        return value
    try:
        return int(value.strip())
    except ValueError:
        pass
    try:
        return float(value.strip())
    except ValueError:
        return value


def _as_boolean(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    lowered = value.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return value


def _as_string(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return value


def _enum_match(value: Any, options: Any) -> Any:
    """An enum value the model spelled differently but unambiguously, such as `Deep Snow` for
    `deep_snow`."""
    if not isinstance(options, list) or value in options:
        return value
    if not isinstance(value, str):
        return value
    key = _normal(value)
    for option in options:
        if isinstance(option, str) and _normal(option) == key:
            return option
    matches = difflib.get_close_matches(value, [str(option) for option in options], n=1, cutoff=0.8)
    if matches:
        return next(option for option in options if str(option) == matches[0])
    return value


def _normal(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _json_object(output: str) -> Mapping[str, Any] | None:
    """The JSON object a tool returned, or None when it did not return one."""
    try:
        payload = json.loads(output)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, Mapping) else None


def _whole(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _dice_for(
    player_input: PlayerInput, arguments: Mapping[str, Any], ctx: ToolContext | None
) -> tuple[str, str | None]:
    """The dice the player rolls, and a problem if they cannot be known. An attack modifier, when
    one is named, replaces the GM's dice with its own."""
    if player_input.weapon_param is not None:
        if ctx is None:
            return "", "this tool cannot run without a campaign"
        weapon = str(arguments.get(player_input.weapon_param, ""))
        modifier = arguments.get(player_input.modifier_param) if player_input.modifier_param else ""
        try:
            return ctx.world.attack_dice(weapon, modifier or ""), None
        except InvalidInput as exc:
            return "", str(exc)
    if player_input.move_param is not None:
        if ctx is None:
            return "", "this tool cannot run without a campaign"
        move = ctx.world.moves.get(str(arguments.get(player_input.move_param, "")))
        if move is None:
            return "", "there is no such move"
        return move.dice, None
    if player_input.check_param is not None:
        if ctx is None:
            return "", "this tool cannot run without a campaign"
        check = ctx.world.checks.get(str(arguments.get(player_input.check_param, "")))
        if check is None:
            return "", "there is no such check"
        return check.dice, None
    if player_input.dice is not None:
        return player_input.dice, None
    dice = str(arguments.get(player_input.dice_param, ""))
    if player_input.modifier_param is None:
        return dice, None
    modifier = arguments.get(player_input.modifier_param)
    if not modifier_name(modifier):
        return dice, None
    if ctx is None:
        return "", "this tool cannot run without a campaign"
    try:
        modifier_dice = ctx.world.modifier_dice(str(modifier))
    except InvalidInput as exc:
        return "", str(exc)
    return modifier_dice or dice, None


def _bound_arguments(tool: ToolCall, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The keyword arguments a tool passes on: the schema's arguments under the names the function
    or method takes, the objects the tool builds from them, and the arguments the tool fixes."""
    built = {
        source
        for value in tool.bind.values()
        if isinstance(value, Mapping)
        for source in value.values()
    }
    call_arguments = {
        tool.rename.get(name, name): value for name, value in arguments.items() if name not in built
    }
    for name, value in tool.bind.items():
        if not isinstance(value, Mapping):
            call_arguments[name] = value
            continue
        direct = arguments.get(name)
        if isinstance(direct, Mapping):
            # A schema object may be built both directly and from flat shorthand fields. Keep
            # the direct map, and let supplied shorthand fields replace matching keys.
            merged = dict(direct)
            for key, source in value.items():
                mapped = arguments.get(source)
                if mapped is not None:
                    merged[key] = mapped
            call_arguments[name] = merged
        else:
            call_arguments[name] = {key: arguments.get(source) for key, source in value.items()}
    return call_arguments


async def _call(
    tool: ToolCall,
    arguments: dict[str, Any],
    ctx: ToolContext | None,
    refs: Mapping[str, str] | None = None,
) -> ToolRun:
    call_arguments = _bound_arguments(tool, arguments)
    if tool.world_method is not None:
        if ctx is None:
            return ToolRun(_error("this tool cannot run without a campaign"), None)
        call = getattr(ctx.world, tool.world_method)
    elif tool.function is not None:
        if tool.takes_context:
            if ctx is None:
                return ToolRun(_error("this tool cannot run without a campaign"), None)
            call_arguments[CONTEXT_ARGUMENT] = ctx
        call = tool.function
    else:
        return ToolRun(_error("the tool has no function to run"), None)
    if ctx is not None and tool.world_method is not None:
        # The engine's own reaction choice flags are not part of any tool's schema: the GM
        # cannot spend a player's reaction, and the player's answer reaches the method here.
        accepted = inspect.signature(call).parameters
        if "ask_reaction" in accepted:
            call_arguments["ask_reaction"] = ctx.ask_players
        if "reaction_confirmed" in accepted:
            call_arguments["reaction_confirmed"] = ctx.reaction_confirmed
    try:
        result = call(**call_arguments)
        if inspect.isawaitable(result):
            result = await result
        if hasattr(result, "to_dict"):
            result = result.to_dict()
    except LLMError:
        raise
    except ReactionChoice:
        # The tool layer asks the player; the engine has recorded nothing yet.
        raise
    except (InvalidInput, NotFound) as exc:
        return ToolRun(_error(str(exc)), None)
    except Exception:
        logger.exception("tool %s failed", tool.name)
        return ToolRun(_error("the tool failed"), None)
    return ToolRun(
        json.dumps(result, separators=(",", ":"), ensure_ascii=False),
        _activity(tool, arguments, result),
        dict(refs or {}),
    )


def output_with_refs(output: str, refs: Mapping[str, str]) -> str:
    """A tool result as the model reads it, naming the handle behind every ref it used.

    The model writes its next call from what it just read, and a result that says only
    `{"speaker": "Pell Tallow"}` invites it to name that speaker again. Repeating the handle the
    call itself used puts it in front of the model at the moment it needs it, which is the one
    place a name-to-ref mistake can be caught before it is made.
    """
    if not refs:
        return output
    payload = _json_object(output)
    if not isinstance(payload, dict) or "error" in payload:
        return output
    return json.dumps(
        {**payload, "refs": {**payload.get("refs", {}), **refs}},
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _activity(tool: ToolCall, arguments: Mapping[str, Any], result: Any) -> str | None:
    """The player-facing line for a tool run, or None when the tool has none."""
    if tool.activity is None or not isinstance(result, Mapping):
        return None
    return _fill(tool, tool.activity, {**arguments, **result}, "an activity template")


def _details(tool: ToolCall, arguments: Mapping[str, Any]) -> str | None:
    """The line shown with a tool's prompt, such as its modifiers, or None."""
    if tool.player_input is None or tool.player_input.details is None:
        return None
    return _fill(tool, tool.player_input.details, arguments, "a details template")


def _fill(tool: ToolCall, template: str, values: Mapping[str, Any], what: str) -> str | None:
    try:
        return template.format_map(values)
    except (KeyError, IndexError, ValueError, TypeError):
        logger.exception("tool %s has %s that does not fit its values", tool.name, what)
        return None


def check_arguments(schema: Mapping[str, Any], arguments: object) -> str | None:
    if not isinstance(arguments, dict):
        return "the arguments must be a JSON object"
    return _check_object(schema, arguments, "")


def _check_object(schema: Mapping[str, Any], value: Mapping[str, Any], path: str) -> str | None:
    properties = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in value:
            return f"missing required argument {_child(path, name)!r}"
    # A schema with `additionalProperties` takes free-form keys: a stats map, for example, whose
    # keys the rule set names and whose values are all integers. Without it, an unknown key is a
    # mistake the GM should hear about rather than a value quietly dropped.
    additional = schema.get("additionalProperties")
    for name, item in value.items():
        child = _child(path, name)
        if name not in properties:
            if additional is None or additional is False:
                return _unknown_argument(child, name, properties)
            if isinstance(additional, dict):
                problem = _check_value(additional, item, child)
                if problem:
                    return problem
            continue
        spec = properties[name]
        if isinstance(spec, dict):
            problem = _check_value(spec, item, child)
            if problem:
                return problem
    return None


def _unknown_argument(child: str, name: str, properties: Mapping[str, Any]) -> str:
    allowed = ", ".join(repr(option) for option in sorted(properties))
    if not allowed:
        return f"unknown argument {child!r}; this tool takes no arguments"
    hint = difflib.get_close_matches(name, list(properties), n=1, cutoff=0.6)
    suggestion = f"did you mean {hint[0]!r}? " if hint else ""
    return f"unknown argument {child!r}; {suggestion}this tool takes {allowed}"


def _check_value(schema: Mapping[str, Any], value: Any, path: str) -> str | None:
    """Check a value against the JSON schema subset tools use: types, enums, integer bounds,
    objects, and arrays with unique items."""
    expected = schema.get("type")
    if isinstance(expected, str) and not _has_type(value, expected):
        return f"argument {path!r} must be {expected}"
    if "enum" in schema and value not in schema["enum"]:
        options = ", ".join(str(option) for option in schema["enum"])
        return f"argument {path!r} must be one of: {options}"
    if isinstance(value, int) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            return f"argument {path!r} must be at least {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"argument {path!r} must be at most {schema['maximum']}"
    if isinstance(value, dict):
        return _check_object(schema, value, path)
    if isinstance(value, list):
        if schema.get("uniqueItems") and len({repr(item) for item in value}) != len(value):
            return f"argument {path!r} must not repeat an item"
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                problem = _check_value(items, item, f"{path}[{index}]")
                if problem:
                    return problem
    return None


def _child(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _has_type(value: Any, json_type: str) -> bool:
    if json_type == "boolean":
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if json_type == "integer":
        return isinstance(value, int)
    if json_type == "number":
        return isinstance(value, int | float)
    return isinstance(value, _PYTHON_TYPES.get(json_type, object))


def _resolved(
    resolver: Any, value: str, kind: str, prop: Mapping[str, Any]
) -> str:
    """The name or id a ref argument means, or the ref itself when it names no entity yet."""
    resolved = resolver(value.strip(), kind)
    return resolved


def _resolve_refs(
    tool: ToolCall,
    arguments: dict[str, Any],
    ctx: ToolContext | None,
    handles: dict[str, str] | None = None,
) -> str | None:
    """Turn every ref argument into the name or id the tool's handler expects.

    A property that declares `ref_kind` takes a handle and nothing else, so the model cannot act on
    a thing it invented. `ref_as` names the argument the handler wants, which lets a tool call its
    only reference `ref` while the method underneath still takes a display name. An array of
    references is resolved element by element, and an array of objects resolves the property its
    `items.properties` marks, which is how a roster or a set of attacks names its people.
    """
    properties = (tool.parameters or {}).get("properties", {})
    for key, prop in properties.items():
        if not isinstance(prop, dict):
            continue
        value = arguments.get(key)
        if prop.get("ref_kind"):
            if not isinstance(value, str) or not value.strip():
                continue
            resolver = getattr(getattr(ctx, "world", None), "resolve_ref", None)
            if resolver is None:
                return f"the tool {tool.name!r} has nowhere to look up a ref"
            try:
                resolved = resolver(value.strip(), str(prop["ref_kind"]))
            except InvalidInput as exc:
                return str(exc)
            if handles is not None:
                handles[key] = value.strip()
            if prop.get(PASS_REF_KEY):
                # The handler changes the name, so it is given the handle that names the thing
                # rather than the name it currently has.
                arguments[key] = value.strip()
                continue
            target = str(prop.get("ref_as") or key)
            if target != key:
                arguments.pop(key, None)
            arguments[target] = resolved
            continue
        items = prop.get("items")
        if not isinstance(items, Mapping) or not isinstance(value, list):
            continue
        resolver = getattr(getattr(ctx, "world", None), "resolve_ref", None)
        if items.get("ref_kind"):
            # A plain array of handles, such as the characters a service is bought for.
            if resolver is None:
                return f"the tool {tool.name!r} has nowhere to look up a ref"
            collected: list[Any] = []
            for entry in value:
                if not isinstance(entry, str) or not entry.strip():
                    collected.append(entry)
                    continue
                try:
                    collected.append(resolver(entry.strip(), str(items["ref_kind"])))
                except InvalidInput as exc:
                    return str(exc)
            if handles is not None:
                handles[key] = ", ".join(entry.strip() for entry in value)
            arguments[key] = collected
            continue
        inner = items.get("properties")
        if not isinstance(inner, Mapping):
            continue
        for field, field_prop in inner.items():
            if not isinstance(field_prop, Mapping) or not field_prop.get("ref_kind"):
                continue
            if resolver is None:
                return f"the tool {tool.name!r} has nowhere to look up a ref"
            for entry in value:
                if not isinstance(entry, dict):
                    continue
                given = entry.get(field)
                if not isinstance(given, str) or not given.strip():
                    continue
                try:
                    entry[field] = resolver(given.strip(), str(field_prop["ref_kind"]))
                except InvalidInput as exc:
                    return str(exc)
    return None


def _error(message: str) -> str:
    return json.dumps({"error": message})
