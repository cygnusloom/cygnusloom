"""Hordes vehicles: road legs, fitted space, and the vehicle panel."""

from __future__ import annotations

import pytest

from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import events_since, load_state
from tests.factories import (
    close_opening,
    create_campaign_direct,
    create_character_direct,
    db,
    open_campaign,
    signed_in_client,
    tools_for,
)

WORLD = "unwritten-apocalypse"
RULE_SET = "hordes"
FIELDS = {
    "template-playbook": "mechanic",
    "stat-grit": "1",
    "stat-reflexes": "1",
    "stat-wits": "0",
    "stat-presence": "-1",
    "stat-know_how": "2",
    "field-drive-freeform": "Keep the engine running.",
    "field-burden-freeform": "A brother left on the road.",
    "field-scar-freeform": "Burned hands.",
    "field-look-freeform": "Engine grease to the elbow.",
    "field-background-freeform": "Long-haul mechanic.",
    "field-shelter_duty-freeform": "Fix what breaks.",
    "field-personal_item-freeform": "A socket wrench.",
}


def _campaign(client_factory):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET, world_template=WORLD)
    create_character_direct(client, campaign_id, name="Ada", fields=FIELDS)
    close_opening(client, campaign_id)
    tools = tools_for(client.app, campaign_id, rule_set=RULE_SET)
    tools.create_region(
        "The Basin", "farmland", [[-20.0, -20.0], [240.0, -20.0], [240.0, 20.0], [-20.0, 20.0]],
        discovered=True,
    )
    tools.create_location("Mercy Bend", "A town at the river.", discovered=True, x=0, y=0)
    tools.create_location("Coldwater", "A town up the highway.", discovered=True, x=10, y=0)
    tools.move_actor("Ada", location="Mercy Bend")
    return client, campaign_id, tools


def _camper(tools, name: str = "the Camper"):
    return tools.create_vehicle("rv", name=name, location="Mercy Bend")


def test_a_road_leg_spends_fuel_moves_the_party_and_raises_noise(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)

    result = tools.drive_vehicle(
        "the Camper", "Ada", "Coldwater", road="rough", drive_total=8
    )

    assert result["km"] == 10
    assert result["fuel_spent"] == 1
    assert result["wear"] == 2
    assert result["spent"]["fuel"] == 5
    assert result["spent"]["condition"] == 4
    assert result["spent"]["location"] == "Coldwater"
    assert result["noise"]["filled"] >= 2


def test_a_leg_reports_its_time_and_the_places_it_passes(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.create_road("The Highway", "highway", [[0.0, 0.0], [10.0, 0.0]], discovered=True)
    tools.create_location("Halfway", "A stop midway.", discovered=True, x=5, y=0)
    tools.create_location(
        "Off The Line", "A farm well south of the road.", discovered=True, x=5, y=4
    )
    tools.create_location(
        "Past The Turn", "A place beyond the destination.", discovered=True, x=14, y=0
    )

    result = tools.drive_vehicle("the Camper", "Ada", "Coldwater")

    assert result["origin"] == "Mercy Bend"
    assert result["minutes"] == 20
    assert result["hours"] == 0.33
    assert result["road_name"] == "The Highway"
    # Only the place between the ends and near the line is a wayside the GM can offer.
    assert result["waysides"] == [{"name": "Halfway", "km": 5.0, "off_road_km": 0.0}]


def test_a_leg_with_no_road_under_it_tells_the_gm_to_lay_one(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)

    result = tools.drive_vehicle("the Camper", "Ada", "Coldwater")

    assert "road_name" not in result
    assert "route_note" in result
    assert "create_road" in result["route_note"]


def test_driving_to_a_place_off_the_map_reports_the_gap(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.create_location("The Open Flat", "A white stretch of road.", discovered=True)

    result = tools.drive_vehicle("the Camper", "Ada", "The Open Flat")

    assert result["km"] == 10
    assert result["spent"]["location"] == "The Open Flat"
    assert "map_note" in result
    assert "no position" in result["map_note"]


def test_a_leg_the_tank_cannot_pay_for_is_refused_before_anything_moves(client_factory):
    _client, campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.create_location("Far Ridge", "A ridge a long way off.", discovered=True, x=200, y=0)

    with pytest.raises(InvalidInput, match="leg needs"):
        tools.drive_vehicle("the Camper", "Ada", "Far Ridge")

    with db(_client.app) as session:
        state = load_state(session, campaign_id)
    assert state.pcs()
    assert next(iter(state.vehicles.values())).fuel == 6
    assert next(iter(state.characters.values())).location == "Mercy Bend"


def test_a_car_left_behind_cannot_be_driven_from_somewhere_else(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.create_location("The Overlook", "A pull-off above the river.", discovered=True, x=3, y=3)
    tools.move_actor("Ada", location="The Overlook")

    with pytest.raises(InvalidInput, match="is at Mercy Bend"):
        tools.drive_vehicle("the Camper", "Ada", "Coldwater")

    forced = tools.drive_vehicle("the Camper", "Ada", "Coldwater", force=True)
    assert forced["spent"]["location"] == "Coldwater"


def test_a_car_brought_over_rejoins_the_party(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.create_location("The Overlook", "A pull-off above the river.", discovered=True, x=1, y=1)
    tools.move_actor("Ada", location="The Overlook")

    parked = tools.park_vehicle("the Camper", "The Overlook", cause="A tractor drags it up the track")

    assert parked["location"] == "The Overlook"
    assert parked["spent"]["condition"] == 6
    result = tools.drive_vehicle("the Camper", "Ada", "Coldwater")
    assert result["origin"] == "The Overlook"


def test_a_park_cannot_cover_a_leg_that_should_be_driven(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.create_location("Coldwater Siding", "A siding up the road.", discovered=True, x=9, y=0)

    with pytest.raises(InvalidInput, match="only shoves or tows it a short way"):
        tools.park_vehicle("the Camper", "Coldwater Siding")

    forced = tools.park_vehicle("the Camper", "Coldwater Siding", cause="Winched onto a flatbed", force=True)
    assert forced["location"] == "Coldwater Siding"


def test_a_car_inside_the_place_the_party_stands_in_counts_as_present(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.create_location("The Depot Office", "A back office.", discovered=True, parent="Mercy Bend")
    tools.move_actor("Ada", location="The Depot Office")

    result = tools.drive_vehicle("the Camper", "Ada", "Coldwater")

    assert result["spent"]["location"] == "Coldwater"


def test_a_broken_down_vehicle_cannot_be_driven(client_factory):
    _client, campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.damage_vehicle("the Camper", 3, cause="a wall in the dark")
    tools.damage_vehicle("the Camper", 3, cause="the same wall")

    with db(_client.app) as session:
        vehicle = next(iter(load_state(session, campaign_id).vehicles.values()))
    assert vehicle.condition == 0

    with pytest.raises(InvalidInput, match="broken down"):
        tools.drive_vehicle("the Camper", "Ada", "Coldwater")


def test_a_hard_leg_breaks_something_and_repair_fixes_it(client_factory):
    _client, campaign_id, tools = _campaign(client_factory)
    _camper(tools)

    result = tools.drive_vehicle(
        "the Camper", "Ada", "Coldwater", road="blocked", fault="flat tyre"
    )

    assert result["fault"]["name"] == "Flat tyre"
    faults = result["spent"]["faults"]
    assert [fault["name"] for fault in faults] == ["Flat tyre"]
    assert faults[0]["wear_per_leg"] == 1
    # The next leg carries the tyre's cost on top of the road's.
    second = tools.drive_vehicle("the Camper", "Ada", "Mercy Bend", road="clear")
    assert second["wear"] == 1
    assert second["spent"]["condition"] == result["spent"]["condition"] - 1

    repaired = tools.repair_vehicle("the Camper", 1, cause="A patch and a pump", fault="flat tyre")
    assert repaired["faults"] == []

    with db(_client.app) as session:
        vehicle = next(iter(load_state(session, campaign_id).vehicles.values()))
    assert vehicle.faults == []


def test_a_fault_that_stops_the_engine_refuses_the_drive(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    tools.create_vehicle("rv", name="the Camper", location="Mercy Bend", fault="failing starter")

    with pytest.raises(InvalidInput, match="will not move: failing starter"):
        tools.drive_vehicle("the Camper", "Ada", "Coldwater")

    tools.repair_vehicle("the Camper", 1, cause="A new solenoid", fault="failing starter")
    result = tools.drive_vehicle("the Camper", "Ada", "Coldwater")
    assert result["spent"]["location"] == "Coldwater"


def test_heavy_damage_breaks_a_part_and_records_it(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)

    view = tools.damage_vehicle("the Camper", 2, cause="A crash into a barrier")

    assert view["condition"] == 4
    assert len(view["faults"]) == 1
    assert view["faults"][0]["detail"]
    # A single point is only condition, as gunfire through the body would be.
    light = tools.damage_vehicle("the Camper", 1, cause="A stray round")
    assert len(light["faults"]) == 1


def test_a_fault_the_story_already_established_can_be_recorded(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)

    view = tools.damage_vehicle("the Camper", 0, cause="The starter has been going all week", fault="failing starter")

    assert view["condition"] == 6
    assert [fault["name"] for fault in view["faults"]] == ["Failing starter"]
    with pytest.raises(InvalidInput, match="will not move: failing starter"):
        tools.drive_vehicle("the Camper", "Ada", "Coldwater")


def test_the_vehicle_panel_shows_a_recorded_fault(client_factory):
    client, campaign_id, tools = _campaign(client_factory)
    tools.create_vehicle("rv", name="the Camper", location="Mercy Bend", fault="failing starter")

    page = client.get(f"/campaigns/{campaign_id}").text

    assert "vehicle-faults" in page
    assert "Failing starter" in page


def test_the_vehicle_panel_says_when_it_is_broken_down(client_factory):
    client, campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.damage_vehicle(
        "the Camper", 6, cause="A wall in the dark", fault="failing starter"
    )

    page = client.get(f"/campaigns/{campaign_id}").text

    assert "broken down" in page
    assert "will not move" in page
    assert "blocking" in page


def test_a_fitting_needs_a_slot_of_its_kind_and_a_roof_rack_makes_room(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    for item in ("parts", "sleeping-bag", "camp-stove", "propane-tank", "cook-pot"):
        tools.give_item("Ada", item)
    tools.give_item("Ada", "rope")
    tools.give_item("Ada", "chain")

    tools.improve_vehicle("the Camper", "bunks", "Ada", 10)
    tools.improve_vehicle("the Camper", "galley", "Ada", 10)
    tools.improve_vehicle(
        "the Camper",
        "A hammock",
        "Ada",
        10,
        description="Canvas slung across the cabin.",
        slot="cabin",
    )
    # The camper has three cabin slots, so a fourth cabin fitting has nowhere to go.
    with pytest.raises(InvalidInput, match="free cabin slot"):
        tools.improve_vehicle(
            "the Camper",
            "A second hammock",
            "Ada",
            10,
            description="Another hammock.",
            slot="cabin",
        )

    result = tools.improve_vehicle("the Camper", "roof_rack", "Ada", 10)
    assert result["slot"] == "roof"
    assert result["adds_slots"] == {"hold": 2}


def test_the_gm_can_invent_a_fitting_and_it_takes_a_slot(client_factory):
    _client, campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.give_item("Ada", "parts")
    tools.give_item("Ada", "wire-spool")

    result = tools.improve_vehicle(
        "the Camper",
        "A raised air intake",
        "Ada",
        9,
        description="A snorkel of pipe and wire so the engine breathes through water.",
        slot="chassis",
    )

    assert result["custom"] is True
    assert result["slot"] == "chassis"
    assert result["description"].startswith("A snorkel")

    with db(_client.app) as session:
        state = load_state(session, campaign_id)
    fitted = next(iter(state.improvements.values()))
    assert fitted.owner_kind == "vehicle"
    assert fitted.name == "A raised air intake"


def test_a_vehicle_fitting_cannot_be_built_at_a_shelter(client_factory):
    _client, _campaign_id, tools = _campaign(client_factory)
    with pytest.raises(InvalidInput, match="improve_vehicle"):
        tools.improve_site("Mercy Bend", "bunks", "Ada", 10)


def test_hordes_has_no_starting_scenario_and_a_car_only_variant(client_factory):
    client = signed_in_client(client_factory)
    library = client.app.state.content
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET, world_template=WORLD)

    page = client.get(f"/campaigns/{campaign_id}")
    assert page.status_code == 200
    assert "Starting scenario" not in page.text

    create_character_direct(client, campaign_id, name="Ada", fields=FIELDS)
    state = open_campaign(client.app, campaign_id)
    assert "scenario" not in state.options

    variant = library.rule_sets["hordes-roadtrip"]
    assert variant.variant_of == "hordes"
    assert "station-wagon" in variant.vehicles
    assert "bicycle" not in variant.vehicles
    assert "motorcycle" not in variant.vehicles
    assert "boat" not in variant.vehicles


def test_the_vehicle_panel_draws_slots_and_fittings(client_factory):
    client, campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.give_item("Ada", "parts")
    tools.give_item("Ada", "sleeping-bag")
    tools.improve_vehicle("the Camper", "bunks", "Ada", 10)

    page = client.get(f"/campaigns/{campaign_id}")
    assert page.status_code == 200
    assert 'id="view-vehicle"' in page.text
    assert 'data-view-target="vehicle"' in page.text
    assert 'data-vehicle-set="page-vehicle"' in page.text
    assert 'data-vehicle-set="map-vehicle"' in page.text
    assert "Bunks" in page.text
    assert "vehicle-cell fitted" in page.text
    assert "vehicle-cell slot" in page.text
    assert "vehicle-cell part part-wheel" in page.text


def test_the_vehicle_panel_fragment_renders_without_the_page(client_factory):
    client, campaign_id, tools = _campaign(client_factory)
    _camper(tools)

    fragment = client.get(f"/campaigns/{campaign_id}/map")
    assert fragment.status_code == 200
    assert 'id="tab-vehicle-map"' in fragment.text
    assert "data-vehicle-view=" in fragment.text


def test_vehicle_fittings_are_recorded_apart_from_shelter_work(client_factory):
    _client, campaign_id, tools = _campaign(client_factory)
    _camper(tools)
    tools.give_item("Ada", "parts")
    tools.give_item("Ada", "sleeping-bag")
    tools.improve_vehicle("the Camper", "bunks", "Ada", 10)

    with db(_client.app) as session:
        kinds = [event.kind for event in events_since(session, campaign_id)]
    assert "improvement.added" in kinds
