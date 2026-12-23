"""Semantic contracts for the tool catalog.

These tests describe invariants every rule set must satisfy. They deliberately do not pin a
tool count or a full literal catalog, so a rule set can inherit, add, override, or disable tools
without making unrelated tests fail.
"""

from __future__ import annotations

import inspect
import json

import pytest

from cygnusloom.content.library import DATA_DIR, ContentLibrary
from cygnusloom.services.tools import WIRE_TOOL_SCHEMA_MODES, tool_specs, wire_tool_specs
from cygnusloom.services.world import WorldTools
from tests.conftest import bundled_library
from tests.support import content_tree

RULE_SETS = sorted(bundled_library().rule_sets)

# Universal game-loop tools that core owns so no rule set repeats their schema or binding. A
# rule set that does not offer one names it in a `disabled` stub, which keeps the loaded catalog
# exactly as it was before consolidation.
CONSOLIDATED_TOOLS = {
    "advance_time": frozenset(),
    "rest": frozenset(),
    "rest_history": frozenset({"worldswithoutnumber"}),
    "roll_tables": frozenset({"academia-arcana"}),
    "give_item": frozenset({"academia-arcana"}),
    "drop_item": frozenset({"academia-arcana"}),
    "use_item": frozenset({"academia-arcana"}),
    "buy_item": frozenset(),
    "buy_service": frozenset(),
    "find": frozenset(),
    "transfer_currency": frozenset(),
    "hire_hireling": frozenset({"academia-arcana"}),
    "hire_existing_npc": frozenset({"academia-arcana"}),
    "set_hireling_wage": frozenset({"academia-arcana"}),
    "dismiss_hireling": frozenset({"academia-arcana"}),
}

# Universal tools should be inherited, not redefined. Keep this empty unless a genuine full
# override is unavoidable; an `extends` definition is preferred and does not need an entry.
FULL_TOOL_OVERRIDES: set[tuple[str, str]] = set()


def _tool_definitions(rule_set_id: str) -> list[dict[str, object]]:
    """Every raw tool_call definition in a bundled rule set's JSON files."""
    directory = DATA_DIR / "rulesets" / rule_set_id
    found: list[dict[str, object]] = []
    for path in sorted(directory.rglob("*.json")):
        for definition in json.loads(path.read_text()):
            if isinstance(definition, dict) and definition.get("type") == "tool_call":
                found.append(definition)
    return found


def test_core_owns_full_universal_tool_definitions() -> None:
    core = bundled_library().core.tool_calls
    for tool_id in CONSOLIDATED_TOOLS:
        assert tool_id in core, tool_id
        call = core[tool_id]
        assert call.function is None
        assert call.world_method is not None
        assert call.world_method == tool_id
        # A universal tool must pass the gate core's own capabilities satisfy.
        assert call.requires == ()
        assert call.enabled_by == {}

    raw = {str(definition.get("id")): definition for definition in _tool_definitions("core")}
    for tool_id in CONSOLIDATED_TOOLS:
        assert "extends" not in raw[tool_id]
        assert not raw[tool_id].get("disabled")


def test_every_bundled_ruleset_inherits_or_opts_out_of_universal_tools() -> None:
    library = bundled_library()
    for rule_set_id, rule_set in library.rule_sets.items():
        for tool_id, opted_out in CONSOLIDATED_TOOLS.items():
            if rule_set_id in opted_out:
                assert tool_id not in rule_set.tool_calls, (rule_set_id, tool_id)
            else:
                assert tool_id in rule_set.tool_calls, (rule_set_id, tool_id)
                assert rule_set.tool_calls[tool_id].name == tool_id


def test_rulesets_do_not_redefine_universal_tools() -> None:
    for rule_set_id in RULE_SETS:
        for definition in _tool_definitions(rule_set_id):
            tool_id = str(definition.get("id"))
            if tool_id not in CONSOLIDATED_TOOLS:
                continue
            if definition.get("disabled"):
                assert rule_set_id in CONSOLIDATED_TOOLS[tool_id], (rule_set_id, tool_id)
                continue
            if "extends" in definition:
                continue
            assert (rule_set_id, tool_id) in FULL_TOOL_OVERRIDES, (rule_set_id, tool_id)


def test_rest_length_choices_come_from_each_rulesets_rest_data() -> None:
    for rule_set_id, rule_set in bundled_library().rule_sets.items():
        call = rule_set.tool_calls.get("rest")
        if call is None:
            continue
        length = call.parameters["properties"]["length"]
        assert length["enum"] == list(rule_set.time.rests), rule_set_id


def test_item_size_choices_come_from_each_rulesets_item_data() -> None:
    for rule_set_id, rule_set in bundled_library().rule_sets.items():
        for tool_id in ("buy_item", "give_item"):
            call = rule_set.tool_calls.get(tool_id)
            if call is None:
                continue
            size = call.parameters["properties"]["size"]
            assert size["enum"] == list(rule_set.item_sizes), (rule_set_id, tool_id)


@pytest.mark.parametrize("rule_set_id", RULE_SETS)
def test_find_states_the_kinds_it_accepts_on_the_wire(rule_set_id: str) -> None:
    """`find` is how every other tool's argument is looked up, so nothing can look it up itself: the
    wire schema is the only place a model can read its kinds. A kind it has to guess is a refused
    call, so every wire mode names them, as an enum or in the description.

    A live run wrote `kind: location` for `place` and lost a round to it; that is the failure this
    guards."""
    calls = bundled_library().rule_sets[rule_set_id].tool_calls
    kinds = list(calls["find"].parameters["properties"]["kind"]["enum"])
    for mode in WIRE_TOOL_SCHEMA_MODES:
        wired = {
            spec["function"]["name"]: spec["function"]["parameters"]
            for spec in wire_tool_specs(calls, mode=mode) or []
        }
        kind = wired["find"]["properties"]["kind"]
        stated = kind.get("enum") or [
            option for option in kinds if option in str(kind.get("description", ""))
        ]
        assert stated == kinds, f"{mode} hides {sorted(set(kinds) - set(stated))}"


@pytest.mark.parametrize("rule_set_id", RULE_SETS)
def test_only_a_ruleset_that_asks_for_roads_is_offered_them(rule_set_id: str) -> None:
    """A road's kind comes from the rule set's own roads, so a rule set with none can only refuse
    the call: live play spent two of them in one turn, inventing a kind for each. Roads are
    therefore a capability, not a default — core authors the tools and a rule set opts in by
    declaring `roads` and defining its kinds."""
    rule_set = bundled_library().rule_sets[rule_set_id]
    road_tools = {"create_road", "update_road"}
    offered = road_tools & set(rule_set.tool_calls)
    if not rule_set.capabilities.roads:
        assert offered == set(), rule_set_id
        assert not rule_set.roads, rule_set_id
        return
    assert offered == road_tools, rule_set_id
    assert rule_set.roads, rule_set_id


def test_the_road_prompt_is_shown_only_where_roads_are() -> None:
    """A prompt that tells the GM to lay a road with create_road must not reach a rule set that is
    not offered the tool. Hordes words its own roads prompt and turns off the core paragraph, so
    what every road-drawing rule set shares is the sentence, not the fragment id."""
    for rule_set_id in RULE_SETS:
        rule_set = bundled_library().rule_sets[rule_set_id]
        prompts = {fragment.id for fragment in rule_set.prompt_fragments}
        assert "world_map" in prompts, rule_set_id
        mentions = any("create_road" in fragment.text for fragment in rule_set.prompt_fragments)
        assert mentions == rule_set.capabilities.roads, rule_set_id
        if not rule_set.capabilities.roads:
            assert "world_map_roads" not in prompts, rule_set_id


@pytest.mark.parametrize("rule_set_id", RULE_SETS)
def test_every_tool_has_one_resolvable_handler(rule_set_id: str) -> None:
    calls = bundled_library().rule_sets[rule_set_id].tool_calls
    names: set[str] = set()
    for call in calls.values():
        assert (call.function is None) != (call.world_method is None), call.id
        assert call.name not in names, call.name
        names.add(call.name)

        schema = call.parameters
        assert schema["type"] == "object"
        assert set(schema.get("required", [])) <= set(schema["properties"])

        if call.world_method is not None:
            method = getattr(WorldTools, call.world_method)
            assert callable(method), call.world_method
            params = inspect.signature(method).parameters
            assert set(call.bind) <= set(params), call.id
            assert set(call.rename.values()) <= set(params), call.id
            assert call.takes_context is False

        if call.function is not None:
            params = inspect.signature(call.function).parameters
            assert call.world_method is None
            assert call.takes_context == ("ctx" in params)


@pytest.mark.parametrize("rule_set_id", RULE_SETS)
def test_tool_specs_match_the_enabled_catalog_for_each_step(rule_set_id: str) -> None:
    calls = bundled_library().rule_sets[rule_set_id].tool_calls

    def offered(**step: bool) -> set[str]:
        return {spec["function"]["name"] for spec in tool_specs(calls, **step) or []}

    regular = {c.name for c in calls.values() if not c.journal_step and not c.review_step}
    journal = {c.name for c in calls.values() if c.journal_step}
    review = {
        c.name
        for c in calls.values()
        if c.review_step
        or (
            c.lookup
            and c.name
            in {
                "all_at_location",
                "get_statblock",
                "lookup_condition",
                "lookup_feature",
                "lookup_rule",
            }
        )
    }

    assert offered() == regular
    assert offered(journal_step=True) == journal
    assert offered(review_step=True) == review


# The core create_monster schema owns the generic statblock fields every combat rule set can
# use, including document statblocks. Each rule set adds only its stat shorthand and ruleset
# specific attack fields; these explicit sets keep a future core edit from silently dropping a
# source-specific field.
MONSTER_CORE_PROPERTIES = {
    "name",
    "location",
    "description",
    "template",
    "stats",
    "armor",
    "attacks",
    "attacks_per_action",
    "force",
}
MONSTER_EXTRA_PROPERTIES = {
    "cairn2e": {"hit_points", "strength", "dexterity", "willpower", "detachment"},
    "worldswithoutnumber": {"rules"},
}
MONSTER_REQUIRED = {
    "cairn2e": ["name", "location"],
    "worldswithoutnumber": ["name", "location"],
}


def test_create_monster_is_one_core_tool_with_ruleset_extensions() -> None:
    library = bundled_library()
    core = library.core.tool_calls["create_monster"]
    assert core.world_method == "create_monster"
    assert core.requires == ("combat",)
    assert set(core.parameters["properties"]) == MONSTER_CORE_PROPERTIES
    assert core.parameters["required"] == ["name", "location"]
    assert core.parameters["properties"]["stats"]["type"] == "object"
    assert core.parameters["properties"]["attacks"]["items"]["additionalProperties"] is True

    for rule_set_id, extra in MONSTER_EXTRA_PROPERTIES.items():
        call = library.rule_sets[rule_set_id].tool_calls["create_monster"]
        assert set(call.parameters["properties"]) == MONSTER_CORE_PROPERTIES | extra
        assert call.parameters["required"] == MONSTER_REQUIRED[rule_set_id]
        assert call.world_method == "create_monster"
        assert call.description != core.description


def test_create_monster_keeps_each_rulesets_stat_model() -> None:
    library = bundled_library()
    cairn = library.rule_sets["cairn2e"].tool_calls["create_monster"]
    wwn = library.rule_sets["worldswithoutnumber"].tool_calls["create_monster"]
    cairn_properties = cairn.parameters["properties"]
    wwn_properties = wwn.parameters["properties"]

    # Cairn gives each stat as a flat, bounded number and binds them into the stats map.
    for stat in ("hit_points", "strength", "dexterity", "willpower"):
        assert cairn_properties[stat]["type"] == "integer"
        assert cairn_properties[stat]["minimum"] == 0
        assert cairn_properties[stat]["maximum"] == 999
        assert cairn_properties[stat]["description"]
    assert cairn_properties["armor"]["maximum"] == 999
    assert cairn_properties["detachment"]["type"] == "boolean"
    assert cairn.bind == {
        "stats": {
            "hp": "hit_points",
            "str": "strength",
            "dex": "dexterity",
            "wil": "willpower",
        }
    }

    # Each ruleset keeps its own attack shape while the core schema offers a generic one.
    assert set(cairn_properties["attacks"]["items"]["properties"]) == {
        "name",
        "dice",
        "flags",
    }
    assert cairn_properties["attacks"]["items"]["required"] == ["name", "dice"]
    assert set(wwn_properties["attacks"]["items"]["properties"]) == {
        "name",
        "dice",
        "shock",
        "shock_ac",
        "reach",
        "ranges",
    }
    assert wwn_properties["attacks"]["items"]["required"] == ["name", "dice"]

    # WWN takes one stats map with its own ids and now allows custom creatures without a
    # template, with its own armor cap and force default.
    assert wwn_properties["stats"]["type"] == "object"
    assert wwn_properties["stats"]["additionalProperties"] == {"type": "integer"}
    assert "castings" in wwn_properties["stats"]["description"]
    assert wwn_properties["armor"]["type"] == "integer"
    assert wwn_properties["armor"]["minimum"] == 0
    assert wwn_properties["armor"]["maximum"] == 30
    assert wwn_properties["force"]["type"] == "boolean"
    assert wwn_properties["force"]["default"] is False
    assert wwn_properties["rules"]["items"] == {"type": "string"}
    assert "attacks_per_action" in wwn_properties
    assert wwn.bind == {}


# Academia's project tools and Cairn's scroll differ from a shared base only in prose and a
# binding. These stubs name that base instead of restating a schema that must then be kept in
# sync by hand.
ACADEMIA_PROJECT_TOOLS = ("start_project", "advance_project", "abandon_project")
PROJECT_STUB_KEYS = {
    "start_project": {"type", "id", "extends", "description", "parameters"},
    "advance_project": {"type", "id", "extends", "description"},
    "abandon_project": {"type", "id", "extends", "description"},
}


def _raw_tool(rule_set_id: str, tool_id: str) -> dict[str, object]:
    matches = [d for d in _tool_definitions(rule_set_id) if d.get("id") == tool_id]
    assert len(matches) == 1, (rule_set_id, tool_id, len(matches))
    return matches[0]


def test_academia_project_tools_extend_core_without_restating_schemas() -> None:
    library = bundled_library()
    core = library.core.tool_calls
    calls = library.rule_sets["academia-arcana"].tool_calls

    for tool_id in ACADEMIA_PROJECT_TOOLS:
        raw = _raw_tool("academia-arcana", tool_id)
        assert raw["extends"] == f"core:tool_call/{tool_id}", tool_id
        assert set(raw) == PROJECT_STUB_KEYS[tool_id], tool_id

        call = calls[tool_id]
        base = core[tool_id]
        # The loaded schema, required list, and handler remain exactly the core contract.
        # `start_project` adds only the Academia wording of `kind`.
        if tool_id == "start_project":
            kind = raw["parameters"]["properties"]["kind"]["description"]
            assert call.parameters["type"] == base.parameters["type"]
            assert call.parameters["required"] == base.parameters["required"]
            for name, schema in base.parameters["properties"].items():
                expected = {**schema, "description": kind} if name == "kind" else schema
                assert call.parameters["properties"][name] == expected, (tool_id, name)
        else:
            assert call.parameters == base.parameters, tool_id
        assert call.world_method == base.world_method, tool_id
        assert call.function == base.function, tool_id
        assert call.requires == ("social.projects",), tool_id
        assert call.description == raw["description"], tool_id
        assert call.description != base.description, tool_id
        assert call.lookup is False, tool_id

    # The one schema delta is the Academia wording of `kind`, not a copy of the core schema.
    kind_parameters = _raw_tool("academia-arcana", "start_project")["parameters"]
    loaded_kind = calls["start_project"].parameters["properties"]["kind"]
    assert kind_parameters == {"properties": {"kind": {"description": loaded_kind["description"]}}}


def test_cairn_scroll_extends_the_spellbook_base() -> None:
    calls = bundled_library().rule_sets["cairn2e"].tool_calls
    spellbook = calls["give_spellbook"]
    scroll = calls["give_scroll"]

    assert "extends" not in _raw_tool("cairn2e", "give_spellbook")
    raw = _raw_tool("cairn2e", "give_scroll")
    assert raw["extends"] == "tool_call/give_spellbook"
    assert set(raw) == {"type", "id", "extends", "description", "bind"}

    # Only the fixed role and the description differ; schema and handler are the base's.
    assert scroll.parameters == spellbook.parameters
    assert scroll.world_method == spellbook.world_method == "give_spell_item"
    assert scroll.name == "give_scroll" and spellbook.name == "give_spellbook"
    assert scroll.bind == {"role": "single_use"}
    assert spellbook.bind == {"role": "reusable"}
    assert scroll.description == raw["description"]
    assert scroll.description != spellbook.description
    assert not scroll.lookup and not spellbook.lookup


NOTE_TOOL = {
    "type": "tool_call",
    "id": "note",
    "name": "note",
    "world_method": "add_note",
    "description": "Keep a note.",
    "parameters": {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
    "requires": ["social"],
}


def test_capabilities_gate_inherited_tools_without_changing_core(tmp_path) -> None:
    # No capabilities block: inherited tools stay ungated for compatibility.
    plain = ContentLibrary.load(content_tree(tmp_path, core=[NOTE_TOOL]))
    assert "note" in plain.rule_sets["testset"].tool_calls

    # A declared block is authoritative: the inherited tool is dropped.
    gated_tree = content_tree(
        tmp_path / "gated",
        core=[NOTE_TOOL],
        rule_set={"capabilities": {"social": []}},
    )
    gated = ContentLibrary.load(gated_tree)
    assert "note" not in gated.rule_sets["testset"].tool_calls
    assert "note" in gated.core.tool_calls


def test_a_ruleset_can_override_a_core_tool_by_id(tmp_path) -> None:
    override = {
        **NOTE_TOOL,
        "description": "Keep a ruleset-specific note.",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "subject": {"type": "string"},
            },
            "required": ["text"],
        },
    }
    library = ContentLibrary.load(content_tree(tmp_path, core=[NOTE_TOOL], definitions=[override]))
    calls = library.rule_sets["testset"].tool_calls
    assert calls["note"].description == "Keep a ruleset-specific note."
    assert set(calls["note"].parameters["properties"]) == {"text", "subject"}
    assert sum(call.name == "note" for call in calls.values()) == 1


def test_a_ruleset_can_disable_an_inherited_core_tool(tmp_path) -> None:
    library = ContentLibrary.load(
        content_tree(
            tmp_path,
            core=[NOTE_TOOL],
            definitions=[{"type": "tool_call", "id": "note", "disabled": True}],
        )
    )
    assert "note" not in library.rule_sets["testset"].tool_calls
    assert "note" in library.core.tool_calls
