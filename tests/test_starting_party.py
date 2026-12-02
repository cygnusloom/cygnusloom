"""The starting-party campaign option: how many companions the opening brings in.

The option is a campaign field whose table counts people. The engine does not build the
companions itself: the GM creates them in the opening with `hire_hireling`, so each one is a
real hireling with a rolled sheet, a kit, and a story. The engine's part is to say how many are
still missing until the party has them.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import FormData

from cygnusloom.content.character import (
    CampaignSpec,
    Field,
    TableOption,
    random_character,
    resolve,
    starting_party_size,
)
from cygnusloom.content.definitions import ContentError
from cygnusloom.content.library import ContentLibrary
from cygnusloom.db.models import Campaign
from cygnusloom.llm.base import ChatReply, ToolRequest
from cygnusloom.llm.fake import FakeProvider, _checklist_from_prompt
from cygnusloom.services.campaigns import campaign_spec
from cygnusloom.services.events import load_state
from cygnusloom.services.prompts import state_instruction
from cygnusloom.services.state import name_key
from cygnusloom.services.views import world_state_text
from cygnusloom.web.character_form import campaign_submission_from_form, campaign_view
from tests.conftest import bundled_library, csrf_token
from tests.factories import (
    create_campaign_direct,
    create_character,
    create_character_direct,
    db,
    open_campaign,
    signed_in_client,
    tools_for,
)
from tests.support import content_tree
from tests.test_hordes import FIELDS, _campaign
from tests.test_opening import FULL_OPENING, _use_opening_script
from tests.test_tools import _saved, _script

WORLD = "unwritten-apocalypse"
RULE_SET = "hordes"
SETTINGS_MODEL = "ollama/test-model"


def _orientation(client: TestClient, campaign_id: int, *, opening: bool = False) -> str:
    library = client.app.state.content
    with db(client.app) as session:
        state = load_state(session, campaign_id)
        campaign = session.get(Campaign, campaign_id)
    assert campaign is not None
    rule_set = library.rule_sets[campaign.rule_set]
    return world_state_text(
        state,
        campaign_spec(library, campaign),
        character=rule_set.character,
        opening=opening,
    )


def test_the_creation_page_offers_a_starting_party_of_three(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET, world_template=WORLD)

    page = client.get(f"/campaigns/{campaign_id}").text

    assert "Starting companions" in page
    assert 'name="campaign-party_size"' in page
    assert 'value="3"' in page
    assert "checked" in page


def test_the_party_page_says_how_many_companions_the_opening_brings(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET, world_template=WORLD)
    create_character(client, campaign_id, start=False, fields=FIELDS)

    page = client.get(f"/campaigns/{campaign_id}").text

    assert "3 more companions" in page
    assert "rolled like any other hireling" in page


def _party_at_a_place(client_factory: Callable[[], TestClient]):
    """A Hordes campaign whose player character stands somewhere, so the GM can hire."""
    client, campaign_id, tools = _campaign(client_factory)
    tools.create_region(
        "The Basin",
        "farmland",
        [[-10.0, -8.0], [10.0, -8.0], [10.0, 8.0], [-10.0, 8.0]],
        discovered=True,
    )
    tools.create_location("Mercy Bend", "A town at the river.", discovered=True, x=0, y=0)
    tools.move_actor("Ada", location="Mercy Bend")
    return client, campaign_id, tools


def test_a_hireling_with_no_character_options_rolls_a_full_sheet(
    client_factory: Callable[[], TestClient],
) -> None:
    """The random party leaves the sheet to the engine: a name and a description in, a
    playbook, stats, skills, and a kit out."""
    client, campaign_id, tools = _party_at_a_place(client_factory)

    tools.hire_hireling("Rook Vance", "Ada", 0, "A quiet mechanic with a bad knee.")

    with db(client.app) as session:
        hireling = load_state(session, campaign_id).characters[name_key("Rook Vance")]
    assert hireling.hireling
    assert hireling.templates
    assert hireling.skills
    assert any(hireling.stats.values())
    assert hireling.template_items


def test_the_orientation_counts_the_companions_the_party_is_missing(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, tools = _party_at_a_place(client_factory)

    text = _orientation(client, campaign_id, opening=True)
    assert "Starting companions still missing: 3 of 3" in text
    assert "hire_hireling" in text

    for name in ("Rook Vance", "Cass Ives", "Dee Marlow"):
        tools.hire_hireling(name, "Ada", 0, "One of the crew.")

    assert "Starting companions still missing" not in _orientation(
        client, campaign_id, opening=True
    )


def test_a_rolled_sheet_fills_the_choices_that_must_be_made() -> None:
    """A sheet rolled with no choices at all still resolves, even where a feature asks for an
    ability-score choice the player would otherwise make by hand."""
    spec = bundled_library().rule_sets["dnd-srd-2024"].character
    rng = random.Random(7)

    options = random_character(spec, rng)
    sheet = resolve(spec, options, rng, plus="")

    assert set(sheet.templates) == {"background", "class", "species"}
    assert any(key.endswith(":pattern") for key in sheet.feature_choices)


def test_a_rolled_sheet_arranges_a_pool_of_stats_again_each_time() -> None:
    """A rule set that assigns every stat from one pool would give every companion the same
    spread, so a rolled sheet shuffles the pool."""
    spec = bundled_library().rule_sets["hordes"].character
    spreads = set()

    for seed in range(8):
        rng = random.Random(seed)
        sheet = resolve(spec, random_character(spec, rng), rng, plus="")
        spreads.add(tuple(sorted(sheet.stats.items())))

    assert len(spreads) > 1


def test_a_starting_party_option_must_count_with_whole_numbers(tmp_path: Path) -> None:
    tree = content_tree(
        tmp_path,
        definitions=[
            {"type": "table", "id": "party", "options": ["a few"]},
            {
                "type": "campaign_field",
                "id": "party_size",
                "name": "Starting companions",
                "description": "How many.",
                "table": "party",
                "starting_party": True,
            },
        ],
    )

    with pytest.raises(ContentError, match="whole numbers"):
        ContentLibrary.load(tree)


def test_only_one_campaign_option_can_be_the_starting_party(tmp_path: Path) -> None:
    tree = content_tree(
        tmp_path,
        definitions=[
            {"type": "table", "id": "party", "options": ["0", "3"]},
            {
                "type": "campaign_field",
                "id": "party_size",
                "name": "Starting companions",
                "description": "How many.",
                "table": "party",
                "starting_party": True,
            },
            {
                "type": "campaign_field",
                "id": "crew_size",
                "name": "Starting crew",
                "description": "How many again.",
                "table": "party",
                "starting_party": True,
            },
        ],
    )

    with pytest.raises(ContentError, match="only one campaign_field may be the starting party"):
        ContentLibrary.load(tree)


def test_the_option_defaults_without_a_stored_value(
    client_factory: Callable[[], TestClient],
) -> None:
    """A campaign that has never recorded the option still starts with the default three
    companions, because the default is the value the form starts on."""
    client, campaign_id, _tools = _campaign(client_factory)
    library = client.app.state.content
    with db(client.app) as session:
        campaign = session.get(Campaign, campaign_id)
    spec = campaign_spec(library, campaign)

    field = spec.starting_party()
    assert field is not None
    assert field.default == "3"
    assert starting_party_size(spec, {}) == 3


def test_a_rolled_starting_hire_avoids_the_party_playbooks(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET, world_template=WORLD)
    create_character_direct(
        client,
        campaign_id,
        fields={**FIELDS, "campaign-party_size": "3"},
    )
    tools = tools_for(client.app, campaign_id, rule_set=RULE_SET)
    tools.create_region(
        "The Basin",
        "farmland",
        [[-10.0, -8.0], [10.0, -8.0], [10.0, 8.0], [-10.0, 8.0]],
        discovered=True,
    )
    tools.create_location("Camp", "A camp at the edge of the flat.", discovered=True, x=0, y=0)
    tools.move_actor("Ada", location="Camp")

    for name in ("Bram", "Cael", "Dee"):
        tools.hire_hireling(name, "Ada", 0, "One of the crew.")

    party = [
        member
        for member in open_campaign(client.app, campaign_id).characters.values()
        if member.kind == "pc" or member.hireling
    ]
    playbooks = [member.templates.get("playbook") for member in party]
    assert "soldier" in playbooks
    assert len(playbooks) == len(set(playbooks))


def test_a_rolled_hireling_sheet_matches_the_role_named_in_their_description(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET, world_template=WORLD)
    create_character_direct(
        client,
        campaign_id,
        fields={**FIELDS, "campaign-party_size": "1"},
    )
    tools = tools_for(client.app, campaign_id, rule_set=RULE_SET)
    tools.create_region(
        "The Basin",
        "farmland",
        [[-10.0, -8.0], [10.0, -8.0], [10.0, 8.0], [-10.0, 8.0]],
        discovered=True,
    )
    tools.create_location("Camp", "A camp at the edge of the flat.", discovered=True, x=0, y=0)
    tools.move_actor("Ada", location="Camp")

    result = tools.hire_hireling(
        "Priya Nair",
        "Ada",
        0,
        "A mechanic who keeps the truck running.",
    )

    hireling = open_campaign(client.app, campaign_id).characters[name_key("Priya Nair")]
    assert hireling.templates["playbook"] == "mechanic"
    assert "mechanic" in result["describe_as"].casefold()
    assert "Priya Nair (Mechanic)" in _orientation(client, campaign_id)


def test_the_starting_options_are_reported_only_in_the_opening(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET, world_template=WORLD)
    create_character_direct(
        client,
        campaign_id,
        fields={**FIELDS, "campaign-party_size": "2"},
    )

    opening = _orientation(client, campaign_id, opening=True)
    assert "starting scenario" not in opening.casefold()
    assert "Starting companions still missing: 2 of 2." in opening
    assert "Campaign starting companions" not in opening

    later = _orientation(client, campaign_id)
    assert "starting scenario" not in later.casefold()
    assert "starting companions" not in later.casefold()


def test_the_starting_guidance_is_for_the_opening_only(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    rule_set = client.app.state.content.rule_sets[RULE_SET]
    world = client.app.state.content.world_templates[WORLD]

    opening = state_instruction(rule_set, world, opening=True)
    assert "Build the starting party" in opening
    assert "Build a starting situation the party already holds" in opening

    later = state_instruction(rule_set, world, opening=False)
    assert "Build the starting party" not in later
    assert "Build a starting situation the party already holds" not in later


def _is_state_step(messages: list[dict[str, Any]]) -> bool:
    return (
        bool(messages)
        and messages[-1].get("role") == "system"
        and str(messages[-1].get("content", "")).startswith("State management step.")
    )


def _tool(tool_name: str, prefix: str, **arguments: Any) -> ToolRequest:
    return ToolRequest(id=prefix, name=tool_name, arguments=json.dumps(arguments))


class _OpeningPartyProvider(FakeProvider):
    """A model that first finishes the checklist with no party, then tries the opening reply,
    then hires the two companions and starts the opening."""

    def __init__(self) -> None:
        super().__init__()
        self.state_replies: list[list[dict[str, Any]]] = []

    async def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ChatReply:
        if _is_state_step(messages):
            self.state_replies.append(list(messages))
            round_no = len(self.state_replies)
            if round_no == 1:
                return _checklist_from_prompt(messages)
            if round_no == 2:
                return ChatReply(
                    text="",
                    tool_requests=(_tool("ooc", "ooc-before-party", no_narration=True),),
                )
            if round_no == 3:
                return ChatReply(
                    text="",
                    tool_requests=(
                        _tool(
                            "create_region",
                            "basin",
                            name="The Basin",
                            terrain="farmland",
                            points=[[-10, -8], [10, -8], [10, 8], [-10, 8]],
                            discovered=True,
                        ),
                        _tool(
                            "create_location",
                            "camp",
                            name="Camp",
                            description="A camp at the edge of the flat.",
                            discovered=True,
                            x=0,
                            y=0,
                        ),
                        _tool(
                            "move_actor",
                            "move-ada",
                            name="Ada",
                            location="Camp",
                            mode="in_settlement",
                        ),
                        _tool(
                            "hire_hireling",
                            "hire-bram",
                            name="Bram",
                            employer="Ada",
                            wage=0,
                            description="A mechanic who keeps the camper running.",
                        ),
                        _tool(
                            "hire_hireling",
                            "hire-cael",
                            name="Cael",
                            employer="Ada",
                            wage=0,
                            description="A medic who patches wounds in the back seat.",
                        ),
                    ),
                )
            if round_no == 4:
                checklist = _checklist_from_prompt(messages)
                return ChatReply(
                    text="",
                    tool_requests=(
                        _tool("ooc", "ooc-after-party", no_narration=True),
                        *checklist.tool_requests,
                    ),
                )
        return await super().chat(model, messages, tools)


def test_the_opening_creates_the_companions_before_it_is_written(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET, world_template=WORLD)
    create_character_direct(
        client,
        campaign_id,
        fields={**FIELDS, "campaign-party_size": "2"},
    )
    provider = _OpeningPartyProvider()
    app.state.providers = lambda model_id: (provider, model_id)
    _use_opening_script(provider, _script({"ooc": FULL_OPENING}))

    events = client.post(
        f"/campaigns/{campaign_id}/pending/stream",
        data={
            "csrf_token": csrf_token(client, "/campaigns"),
            "kind": "continue",
        },
    )

    assert events.status_code == 200
    assert len(provider.state_replies) == 4
    # The finish call is told the party is missing...
    assert any(
        "The opening is not finished" in str(message.get("content", ""))
        for message in provider.state_replies[1]
        if message.get("role") == "system"
    )
    # ...and so is an attempt to start the opening reply before hiring them.
    assert any(
        "The opening is not finished" in str(message.get("content", ""))
        for message in provider.state_replies[2]
        if message.get("role") == "system"
    )

    state = open_campaign(client.app, campaign_id)
    hirelings = [member for member in state.characters.values() if member.hireling]
    assert sorted(member.name for member in hirelings) == ["Bram", "Cael"]
    assert state.options["party_size"] == "2"
    assert _saved(app, campaign_id)[-1] == ("assistant", FULL_OPENING)

    # The option settled the opening, so the settings page no longer offers it.
    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'name="campaign-party_size"' not in page
    assert 'name="campaign-scenario"' not in page

    # Saving other settings does not overwrite the stored choice.
    token = csrf_token(client, f"/campaigns/{campaign_id}")
    response = client.post(
        f"/campaigns/{campaign_id}/settings",
        data={
            "csrf_token": token,
            "model": SETTINGS_MODEL,
            "label": "Unwritten Apocalypse",
            "use_inventory_space": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert open_campaign(client.app, campaign_id).options["party_size"] == "2"


def test_a_hidden_starting_option_keeps_its_stored_value(
    client_factory: Callable[[], TestClient],
) -> None:
    spec = CampaignSpec(
        fields={
            "party_size": Field(
                id="party_size",
                name="Starting companions",
                description="",
                table="party_size",
                default="3",
                starting=True,
                starting_party=True,
            ),
            "mode": Field(
                id="mode",
                name="Mode",
                description="",
                table="mode",
                default="B",
            ),
        },
        tables={
            "party_size": (
                TableOption(name="2", description=""),
                TableOption(name="3", description=""),
            ),
            "mode": (
                TableOption(name="A", description=""),
                TableOption(name="B", description=""),
            ),
        },
        table_names={},
    )

    hidden = campaign_view(spec, {"party_size": "2", "mode": "B"}, include_starting=False)
    assert [field["id"] for field in hidden["choice_fields"]] == ["mode"]

    options = campaign_submission_from_form(
        spec,
        FormData([("campaign-mode", "A")]),
        base={"party_size": "2", "mode": "B"},
    )

    assert options == {"party_size": "2", "mode": "A"}
