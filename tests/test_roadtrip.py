"""The Hordes road-trip variant: shared content, car-only play, and the lost road behind."""

from __future__ import annotations

import pytest

from cygnusloom.content.definitions import ContentError
from cygnusloom.content.library import ContentLibrary
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import load_state
from cygnusloom.services.prompts import state_instruction
from cygnusloom.services.views import map_view
from tests.factories import (
    close_opening,
    create_campaign_direct,
    create_character_direct,
    db,
    open_campaign,
    signed_in_client,
    tools_for,
)
from tests.support import content_tree, rule_set_definition, write_files
from tests.test_vehicles import FIELDS as HORDES_FIELDS

VARIANT = "hordes-roadtrip"
BASE = "hordes"
WORLD = "unwritten-apocalypse"
FIELDS = {
    **HORDES_FIELDS,
    "field-road_why-freeform": "To see the coast before it is gone.",
    "field-road_left-freeform": "A brother who stayed with the shelter.",
    "field-road_rule-freeform": "Nobody gets left on the shoulder.",
}


def _variant(client_factory):
    client = signed_in_client(client_factory)
    library = client.app.state.content
    campaign_id = create_campaign_direct(client, rule_set=VARIANT, world_template=WORLD)
    create_character_direct(client, campaign_id, name="Ada", fields=FIELDS)
    close_opening(client, campaign_id)
    tools = tools_for(client.app, campaign_id, rule_set=VARIANT)
    tools.create_region(
        "The Basin",
        "farmland",
        [[-20.0, -20.0], [240.0, -20.0], [240.0, 20.0], [-20.0, 20.0]],
        discovered=True,
    )
    tools.create_location("Mercy Bend", "A town at the river.", discovered=True, x=0, y=0)
    tools.create_location("Coldwater", "A town up the highway.", discovered=True, x=60, y=0)
    tools.create_location("Far Ridge", "A ridge on the far road.", discovered=True, x=200, y=0)
    tools.move_actor("Ada", location="Mercy Bend")
    return client, campaign_id, tools, library


def _view(client, campaign_id):
    rules = client.app.state.content.rule_sets[VARIANT]
    with db(client.app) as session:
        state = load_state(session, campaign_id)
    return map_view(
        state,
        rules.world_terrain,
        pc=state.pc(),
        roads=rules.roads,
        threats=rules.threats,
    )


def test_a_variant_with_an_unknown_base_rule_set_is_refused(tmp_path):
    content_tree(tmp_path)
    write_files(
        tmp_path,
        {
            "rulesets/var/rule_set.json": [
                rule_set_definition("var", base_rule_set="missing")
            ]
        },
    )
    with pytest.raises(ContentError, match="base_rule_set names unknown rule set"):
        ContentLibrary.load(tmp_path)


def test_a_variant_cycle_is_refused(tmp_path):
    content_tree(tmp_path)
    write_files(
        tmp_path,
        {
            "rulesets/testset/rule_set.json": [
                rule_set_definition("testset", base_rule_set="var")
            ],
            "rulesets/var/rule_set.json": [
                rule_set_definition("var", base_rule_set="testset")
            ],
        },
    )
    with pytest.raises(ContentError, match="base_rule_set cycle"):
        ContentLibrary.load(tmp_path)


def test_the_variant_inherits_hordes_content_and_is_car_only(client_factory):
    _client, _campaign_id, _tools, library = _variant(client_factory)
    base = library.rule_sets[BASE]
    variant = library.rule_sets[VARIANT]

    assert variant.variant_of == BASE
    assert variant.family() == (VARIANT, BASE)
    assert "farmhouse" in variant.site_types
    assert "farmhouse" in base.site_types
    assert "roadtrip-car-trouble" in variant.dice_tables
    assert "interstate" in variant.roads
    assert "station-wagon" in variant.vehicles
    assert "sedan" in variant.vehicles
    assert "bicycle" not in variant.vehicles
    assert "motorcycle" not in variant.vehicles
    assert "boat" not in variant.vehicles
    assert library.offered_worlds(VARIANT) == library.offered_worlds(BASE)


def test_the_variant_opens_on_the_road_not_in_a_shelter(client_factory):
    _client, _campaign_id, _tools, library = _variant(client_factory)
    variant = library.rule_sets[VARIANT]
    world = library.world_templates[WORLD]

    opening = state_instruction(variant, world, opening=True)
    assert "Open on the road" in opening
    assert "station-wagon" in opening
    assert "Build a starting situation the party already holds" not in opening

    later = state_instruction(variant, world, opening=False)
    assert "Open on the road" not in later


def test_a_variant_campaign_uses_the_shared_world(client_factory):
    client, campaign_id, _tools, _library = _variant(client_factory)
    state = open_campaign(client.app, campaign_id)
    assert state.options.get("scenario") is None
    assert state.pc() is not None
    assert state.pc().location == "Mercy Bend"
    page = client.get(f"/campaigns/{campaign_id}")
    assert page.status_code == 200
    assert "Hordes: Road Trip" in page.text


def test_a_lost_place_is_drawn_as_lost_and_keeps_its_record(client_factory):
    client, campaign_id, tools, _library = _variant(client_factory)
    tools.overrun_location("Coldwater", "the front")

    with db(client.app) as session:
        state = load_state(session, campaign_id)
    assert state.places["coldwater"].lost_day is not None
    view = _view(client, campaign_id)
    marker = next(marker for marker in view.markers if marker.name == "Coldwater")
    assert marker.lost is True
    assert view.where["Coldwater"] == "Lost to the horde"

    page = client.get(f"/campaigns/{campaign_id}")
    assert "map-marker lost" in page.text
    assert "Lost to the horde" in page.text


def test_overrun_location_will_not_take_a_place_the_party_is_in(client_factory):
    _client, _campaign_id, tools, _library = _variant(client_factory)
    with pytest.raises(InvalidInput, match="still has Ada"):
        tools.overrun_location("Mercy Bend", "the front")


def test_the_front_can_move_to_the_place_behind(client_factory):
    client, campaign_id, tools, _library = _variant(client_factory)
    tools.create_threat("road-horde", name="the front", magnitude=2, location="Mercy Bend")
    tools.threat_move("the front", "rolls on", location="Coldwater")

    with db(client.app) as session:
        state = load_state(session, campaign_id)
    threat = next(threat for threat in state.threats.values() if threat.name == "the front")
    assert threat.location == "Coldwater"
    assert threat.notes == ["rolls on at Coldwater."]
    page = client.get(f"/campaigns/{campaign_id}")
    assert "map-marker threat" in page.text


def test_the_vehicle_panel_is_on_the_map_and_the_full_page_only(client_factory):
    client, campaign_id, tools, _library = _variant(client_factory)
    tools.create_vehicle("station-wagon", name="the Wagon", location="Mercy Bend", fault="flat-tyre")

    page = client.get(f"/campaigns/{campaign_id}")
    assert page.status_code == 200
    assert 'data-vehicle-set="map-vehicle"' in page.text
    assert 'data-vehicle-set="page-vehicle"' in page.text
    assert 'data-vehicle-set="side-vehicle"' not in page.text
    assert 'id="tab-vehicles"' not in page.text
    assert 'id="panel-vehicles"' not in page.text
    assert "Flat tyre" in page.text
    assert "repair:" in page.text
