"""Campaign custom JSON content: GM documentation tools, CRUD, and JSON triggers/timers."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from cygnusloom.content import custom_guides
from cygnusloom.content.library import ContentLibrary, Definition
from cygnusloom.db.models import Campaign
from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules.context import ToolContext
from cygnusloom.services import custom_content
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import FeatureLearned, load_state, record
from cygnusloom.services.tools import ToolRun, run_tool
from tests.conftest import content_library
from tests.factories import (
    close_opening,
    create_campaign_direct,
    create_character_direct,
    db,
    open_campaign,
    signed_in_client,
    tools_for,
)

HORDES_WORLD = "unwritten-apocalypse"
HORDES_RULE_SET = "hordes"
HORDES_FIELDS = {
    "template-playbook": "soldier",
    "stat-grit": "1",
    "stat-reflexes": "2",
    "stat-wits": "1",
    "stat-presence": "0",
    "stat-know_how": "-1",
    "field-drive-freeform": "Keep the shelter alive through the winter.",
    "field-burden-freeform": "A promise to a sister who never came home.",
    "field-scar-freeform": "A cut across the left hand.",
    "field-look-freeform": "Mud on the boots and a sheriff's badge in the pocket.",
    "field-background-freeform": "County sheriff before the fall.",
    "field-shelter_duty-freeform": "Watch the gate.",
    "field-personal_item-freeform": "A sheriff's badge.",
}
# A representative bundled rule set for each guide example, chosen for the standard ids the
# example uses (stats, slots, items).
EXAMPLE_RULE_SET = {
    "monster": "cairn2e",
    "move": "cairn2e",
    "improvement": "hordes",
    "recipe": "hordes",
    "site_type": "hordes",
    "vehicle": "hordes",
}


def _hordes_campaign(client_factory: Callable[[], TestClient]):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, rule_set=HORDES_RULE_SET, world_template=HORDES_WORLD
    )
    create_character_direct(client, campaign_id, name="Ada", fields=HORDES_FIELDS)
    close_opening(client, campaign_id)
    return client, campaign_id


async def _quiet_speak(speaker: str, profile: str, intent: str, replace: bool) -> None:
    return None


def _run_tool(rules: Any, tools: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    ctx = ToolContext(
        world=tools,
        speak=_quiet_speak,
        ooc=lambda narrate: None,
        rules=rules.rules,
        lookup_tools={},
    )
    request = ToolRequest(id="call_1", name=name, arguments=json.dumps(arguments))
    run = asyncio.run(run_tool(rules.tool_calls, request, None, ctx))
    assert isinstance(run, ToolRun), run
    return json.loads(run.output)


def test_content_type_docs_list_fields_and_a_valid_example(client_factory):
    client, campaign_id = _hordes_campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    rules = rules_for_campaign(client, campaign_id, HORDES_RULE_SET)

    listed = _run_tool(rules, tools, "list_content_types", {})
    kinds = {entry["type"] for entry in listed["types"]}
    assert {"feature", "item", "condition", "vehicle", "trigger", "timer"} <= kinds
    assert "stat" in listed["unavailable"]

    described = _run_tool(rules, tools, "describe_content_type", {"type": "feature"})
    assert described["type"] == "feature"
    assert any(
        field["name"] == "feature_type" and field["required"] for field in described["fields"]
    )
    assert described["example"]["type"] == "feature"
    assert "Effect lists" in described["text"]

    blocked = _run_tool(rules, tools, "describe_content_type", {"type": "python_module"})
    assert "cannot be created" in blocked["error"]


def rules_for_campaign(client: TestClient, campaign_id: int, rule_set: str):
    """The campaign's effective rule set after any custom content was defined."""
    with db(client.app) as session:
        state = load_state(session, campaign_id)
    return content_library().rule_set_with_definitions(
        rule_set, custom_content.definitions_from_state(state)
    )


def test_gm_can_crud_custom_json_content(client_factory):
    client, campaign_id = _hordes_campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    rules = rules_for_campaign(client, campaign_id, HORDES_RULE_SET)
    definition = {
        "type": "rule",
        "id": "custom-ship-ballista-reload",
        "text": "Reloading a ship ballista takes a full action and a crew member at the windlass.",
    }

    created = _run_tool(rules, tools, "create_custom_content", {"definition": definition})
    assert created["created"] is True
    assert created["id"] == "custom-ship-ballista-reload"
    state = open_campaign(client.app, campaign_id)
    assert state.custom_content["rule:custom-ship-ballista-reload"]["text"] == definition["text"]
    effective = custom_content.rule_set_for_campaign(
        content_library(), _campaign_row(client, campaign_id), state
    )
    assert effective is not None
    assert effective.rules["custom-ship-ballista-reload"] == definition["text"]

    listed = _run_tool(rules, tools, "list_custom_content", {"type": "rule"})
    assert listed["count"] == 1
    assert listed["definitions"][0]["id"] == "custom-ship-ballista-reload"

    revised = {**definition, "text": "Reloading now takes a bonus action."}
    updated = _run_tool(rules, tools, "update_custom_content", {"definition": revised})
    assert updated["created"] is False
    assert (
        open_campaign(client.app, campaign_id).custom_content["rule:custom-ship-ballista-reload"][
            "text"
        ]
        == revised["text"]
    )

    deleted = _run_tool(
        rules,
        tools,
        "delete_custom_content",
        {"type": "rule", "id": "custom-ship-ballista-reload"},
    )
    assert deleted["removed"] is True
    assert open_campaign(client.app, campaign_id).custom_content == {}

    # Creating a standard id, a duplicate, or an unsupported type is refused without changing
    # the campaign.
    standard = _run_tool(
        rules,
        tools,
        "create_custom_content",
        {
            "definition": {
                "type": "condition",
                "id": "shaken",
                "label": "Shaken",
                "description": "x",
            }
        },
    )
    assert "standard condition" in standard["error"]
    assert open_campaign(client.app, campaign_id).custom_content == {}


def _campaign_row(client: TestClient, campaign_id: int):
    with db(client.app) as session:
        return session.exec(select(Campaign).where(Campaign.id == campaign_id)).one()


def test_custom_content_rejects_invalid_definitions(client_factory):
    client, campaign_id = _hordes_campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    with pytest.raises(InvalidInput, match="no stat"):
        tools.create_custom_content(
            {
                "type": "condition",
                "id": "custom-bad",
                "label": "Bad",
                "description": "x",
                "modifies": {"not_a_stat": 1},
            }
        )
    with pytest.raises(InvalidInput, match="cannot use"):
        tools.create_custom_content(
            {
                "type": "rule",
                "id": "custom-patched",
                "text": "x",
                "extends": "core:rule/anything",
            }
        )
    assert open_campaign(client.app, campaign_id).custom_content == {}


def test_json_trigger_runs_on_day_start_and_mark_effect(client_factory):
    client, campaign_id = _hordes_campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    tools.create_custom_content(
        {
            "type": "trigger",
            "id": "custom-dawn-mark",
            "on": "day_start",
            "target": "party",
            "effects": [
                {"op": "mark", "key": "dawn", "value": "warm", "text": "Dawn warms the party."}
            ],
        }
    )
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    tools.advance_time(days=1)
    state = open_campaign(client.app, campaign_id)
    assert state.characters["ada"].marks["dawn"] == "warm"


def test_inline_feature_trigger_runs_only_for_holder(client_factory):
    client, campaign_id = _hordes_campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    tools.create_custom_content(
        {
            "type": "feature",
            "id": "custom-dawn-blessing",
            "name": "Dawn Blessing",
            "feature_type": "trait",
            "description": "At dawn, the holder is steadied.",
            "triggers": [
                {
                    "on": "day_start",
                    "when": {"day": 2},
                    "effects": [{"op": "mark", "key": "blessed", "value": True}],
                }
            ],
        }
    )
    with db(client.app) as session:
        record(
            session,
            campaign_id,
            FeatureLearned(
                name="Ada", feature="custom-dawn-blessing", feature_name="Dawn Blessing"
            ),
        )
        session.commit()
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    tools.advance_time(days=1)
    state = open_campaign(client.app, campaign_id)
    assert state.characters["ada"].marks["blessed"] is True


def test_item_use_effects_and_named_timer_expiry(client_factory):
    client, campaign_id = _hordes_campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    tools.create_custom_content(
        {
            "type": "timer",
            "id": "custom-venom",
            "label": "Venom",
            "hours": 1,
            "effects": [{"op": "mark", "key": "venom", "value": "burned out"}],
        }
    )
    tools.create_custom_content(
        {
            "type": "item",
            "id": "custom-venom-flask",
            "name": "Venom Flask",
            "description": "A stoppered flask of bitter green venom.",
            "uses": 1,
            "timer": "custom-venom",
            "use_effects": [{"op": "mark", "key": "drank", "value": True}],
        }
    )
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    tools.give_item("Ada", "Venom Flask")
    tools.use_item("Ada", "Venom Flask")
    state = open_campaign(client.app, campaign_id)
    assert state.characters["ada"].marks["drank"] is True
    assert "venom" not in state.characters["ada"].marks
    assert any(timer.label == "Venom" for timer in state.characters["ada"].timers.values())

    tools.advance_time(hours=2)
    state = open_campaign(client.app, campaign_id)
    assert state.characters["ada"].marks["venom"] == "burned out"
    assert not state.characters["ada"].timers


def test_grant_custom_feature_and_delete_guard(client_factory):
    client, campaign_id = _hordes_campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    definition = {
        "type": "feature",
        "id": "custom-dawn-aura",
        "name": "Dawn Aura",
        "feature_type": "trait",
        "description": "At the second dawn, a protective aura appears.",
        "triggers": [
            {
                "on": "day_start",
                "when": {"day": 2},
                "effects": [{"op": "mark", "key": "aura", "value": True}],
            }
        ],
    }
    tools.create_custom_content(definition)
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    rules = rules_for_campaign(client, campaign_id, HORDES_RULE_SET)
    granted = _run_tool(
        rules, tools, "grant_custom_feature", {"character": "Ada", "feature": "custom-dawn-aura"}
    )
    assert granted["learned"] is True
    assert "custom-dawn-aura" in open_campaign(client.app, campaign_id).characters["ada"].features

    tools.advance_time(days=1)
    assert open_campaign(client.app, campaign_id).characters["ada"].marks["aura"] is True

    with pytest.raises(InvalidInput, match="still knows"):
        tools.delete_custom_content("feature", "custom-dawn-aura")


def test_custom_content_is_visible_to_the_same_tool_object_immediately(client_factory):
    client, campaign_id = _hordes_campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set=HORDES_RULE_SET)
    tools.create_custom_content(
        {
            "type": "feature",
            "id": "custom-void-sense",
            "name": "Void Sense",
            "feature_type": "trait",
            "description": "You feel the cold between the stars.",
        }
    )
    assert tools.lookup_feature("Void Sense")["id"] == "custom-void-sense"

    tools.create_custom_content(
        {
            "type": "condition",
            "id": "custom-chilled",
            "label": "Chilled",
            "description": "The cold slows every deliberate action.",
            "ends": ["gm"],
            "modifies": {"check": -1},
        }
    )
    assert tools.lookup_condition("Chilled")["label"] == "Chilled"
    tools.add_condition("Ada", "custom-chilled", "a blast of wildspace cold", force=True)
    assert "custom-chilled" in open_campaign(client.app, campaign_id).characters["ada"].conditions


@pytest.mark.parametrize(
    "kind,rule_set",
    sorted(
        (kind, EXAMPLE_RULE_SET.get(kind, "hordes")) for kind in custom_guides.CUSTOM_CONTENT_GUIDES
    ),
)
def test_every_custom_content_guide_example_loads(kind: str, rule_set: str):
    library: ContentLibrary = content_library()
    guide = custom_guides.guide(kind)
    assert guide is not None
    definition = dict(guide.example)
    definition["type"] = kind
    normalized = custom_content.normalize_definition(definition)
    canonical, ident, data = normalized
    library.rule_set_with_definitions(rule_set, [Definition(type=canonical, id=ident, data=data)])
