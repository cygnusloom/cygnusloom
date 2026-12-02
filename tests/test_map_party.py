"""The party token on the world map: the chart always answers "where am I?".

A place can be created off the map, and a journey can end at a stretch of road that has no
position of its own. The map is centered on the party either way, so the player's own token is
always drawn at its middle; the place's name is still placed around it by the map's declutter.
"""

from __future__ import annotations

from cygnusloom.services.events import load_state
from cygnusloom.services.views import map_view
from tests.factories import (
    create_campaign_direct,
    db,
    signed_in_client,
)
from tests.test_vehicles import _campaign

WORLD = "unwritten-apocalypse"
RULE_SET = "hordes"


def test_the_world_map_always_marks_where_the_player_is(client_factory):
    client, campaign_id, tools = _campaign(client_factory)
    tools.create_location("Waystation", "A stop on the road.", discovered=True, x=5, y=0)
    tools.move_actor("Ada", location="Waystation")

    with db(client.app) as session:
        state = load_state(session, campaign_id)
    view = map_view(state)
    assert view.party is not None
    assert view.party.name == "Ada"
    assert view.party.place == "Waystation"
    assert (view.party.left, view.party.top) == (50.0, 50.0)
    assert "Waystation" in view.party.tip

    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'class="map-marker party"' in page
    assert "You are here: Waystation" in page
    assert ">You</span>" in page


def test_the_party_token_is_drawn_even_when_the_place_is_off_the_map(client_factory):
    client, campaign_id, tools = _campaign(client_factory)
    tools.create_location(
        "The Open Flat", "A white stretch of road with no landmarks.", discovered=True
    )
    tools.move_actor("Ada", location="The Open Flat")

    with db(client.app) as session:
        state = load_state(session, campaign_id)
    view = map_view(state)
    assert view.party is not None
    assert view.party.place == "The Open Flat"
    assert "The Open Flat" not in [marker.name for marker in view.markers]
    assert not [marker for marker in view.markers if marker.here]

    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'class="map-marker party"' in page
    assert "You are here: The Open Flat" in page


def test_a_map_before_a_player_exists_has_no_party_token(client_factory):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET, world_template=WORLD)

    with db(client.app) as session:
        state = load_state(session, campaign_id)
    assert map_view(state).party is None
