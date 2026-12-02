"""The starting-party campaign option: how many companions the opening brings in.

The option is a campaign field whose table counts people. The engine does not build the
companions itself: the GM creates them in the opening with `hire_hireling`, so each one is a
real hireling with a rolled sheet, a kit, and a story. The engine's part is to say how many are
still missing until the party has them.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cygnusloom.content.character import random_character, resolve, starting_party_size
from cygnusloom.content.definitions import ContentError
from cygnusloom.content.library import ContentLibrary
from cygnusloom.db.models import Campaign
from cygnusloom.services.campaigns import campaign_spec
from cygnusloom.services.events import load_state
from cygnusloom.services.state import name_key
from cygnusloom.services.views import world_state_text
from tests.conftest import bundled_library
from tests.factories import create_campaign_direct, create_character, db, signed_in_client
from tests.support import content_tree
from tests.test_hordes import FIELDS, _campaign

WORLD = "unwritten-apocalypse"
RULE_SET = "hordes"


def _orientation(client: TestClient, campaign_id: int) -> str:
    library = client.app.state.content
    with db(client.app) as session:
        state = load_state(session, campaign_id)
        campaign = session.get(Campaign, campaign_id)
    assert campaign is not None
    return world_state_text(state, campaign_spec(library, campaign))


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

    text = _orientation(client, campaign_id)
    assert "Starting companions still missing: 3 of 3" in text
    assert "hire_hireling" in text

    for name in ("Rook Vance", "Cass Ives", "Dee Marlow"):
        tools.hire_hireling(name, "Ada", 0, "One of the crew.")

    assert "Starting companions still missing" not in _orientation(client, campaign_id)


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
