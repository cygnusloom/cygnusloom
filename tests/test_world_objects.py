from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    ObjectPlaced,
    ObjectTaken,
    decode,
    events_since,
    load_state,
    name_key,
)
from cygnusloom.services.objects import visible_objects
from tests.test_combat import CAIRN, MAP, PC, YARD, _character, _fight
from tests.test_inventory import CAPACITY, _fill, _used

CURRENCY = CAIRN.marketplace.currency
NICHE = (
    "a reliquary niche cut into the wall, its arch carved with interlocking rings, "
    "its shelf heaped with the wax drippings of candles burnt long ago"
)


def _gold(app: FastAPI, campaign_id: int, name: str = PC) -> int:
    return _character(app, campaign_id, name).currency.get(CURRENCY, 0)


def _visible(app: FastAPI, campaign_id: int, place: str = YARD) -> list[str]:
    with Session(app.state.engine) as db:
        state = load_state(db, campaign_id)
    return [o.contents for o in visible_objects(state, place)]


def _events(app: FastAPI, campaign_id: int, kind: type) -> list:
    with Session(app.state.engine) as db:
        return [decode(row) for row in events_since(db, campaign_id) if row.kind == kind.kind]


def test_placing_gold_and_an_item_shows_them_in_the_place(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(YARD, "a coin purse under a flagstone", False, "a test", currency=12)
    tools.place_object(YARD, "a brass lamp", False, "a test", item="Lantern")
    assert _visible(app, campaign_id) == ["a coin purse under a flagstone", "a brass lamp"]


def test_placing_an_object_records_an_event(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(
        YARD,
        "a coin purse",
        False,
        "a test",
        currency=5,
        item="silver ring",
        item_text="a plain silver ring",
    )
    [placed] = _events(app, campaign_id, ObjectPlaced)
    assert (placed.place, placed.contents, placed.currency, placed.hidden) == (
        YARD,
        "a coin purse",
        5,
        False,
    )
    assert (placed.item, placed.item_text) == ("silver ring", "a plain silver ring")


def test_taking_gold_pays_the_character_and_removes_the_object(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    before = _gold(app, campaign_id)
    tools.place_object(YARD, "a coin purse", False, "a test", currency=7)
    result = tools.take_object("a coin purse", PC, "a test")
    assert result["currency"] == 7
    assert _gold(app, campaign_id) == before + 7
    assert _visible(app, campaign_id) == []


def test_taking_an_item_puts_it_in_the_inventory(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _fight(client_factory)
    before = _used(app, campaign_id)
    tools.place_object(YARD, "a brass lamp", False, "a test", item="Lantern")
    tools.take_object("a brass lamp", PC, "a test")
    assert _used(app, campaign_id) == before + 1
    assert any(i.name == "Lantern" for i in _character(app, campaign_id, PC).items)
    assert _visible(app, campaign_id) == []
    [placed] = _events(app, campaign_id, ObjectPlaced)
    assert placed.item_text == ""


def test_a_loose_item_name_is_placed_as_the_catalogue_item(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(YARD, "a hooded lamp", False, "a test", item="hooded lantern")
    [placed] = _events(app, campaign_id, ObjectPlaced)
    assert (placed.item, placed.item_size) == ("Lantern", "normal")
    tools.take_object("a hooded lamp", PC, "a test")
    held = next(item for item in _character(app, campaign_id, PC).items if item.name == "Lantern")
    assert held.text == "A hooded lantern that burns oil."


def test_an_ambiguous_item_name_asks_which_catalogue_item(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    with pytest.raises(InvalidInput, match="it may mean Cane Sword, Long Sword, Short Sword"):
        tools.place_object(YARD, "a sword", False, "a test", item="sword")
    assert _visible(app, campaign_id) == []


def test_taking_an_object_takes_its_token_off_the_map(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools.end_encounter()
    tools.place_object(YARD, "a lacquered box", False, "a test", item="Lacquered box")
    tools.place_map_token(MAP, "a lacquered box", 2, 2)
    tools.take_object("a lacquered box", PC, "a test")
    with Session(app.state.engine) as db:
        state = load_state(db, campaign_id)
    assert name_key("a lacquered box") not in state.maps[name_key(MAP)].tokens
    assert _visible(app, campaign_id) == []


def test_taking_an_object_records_an_event(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(YARD, "a coin purse", False, "a test", currency=3)
    tools.take_object("a coin purse", PC, "a test")
    [taken] = _events(app, campaign_id, ObjectTaken)
    assert (taken.name, taken.contents) == (PC, "a coin purse")


def test_an_item_is_refused_when_the_inventory_is_full(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _fight(client_factory)
    _fill(app, campaign_id, tools)
    assert _used(app, campaign_id) == CAPACITY
    tools.place_object(YARD, "a brass lamp", False, "a test", item="Lantern")
    with pytest.raises(InvalidInput, match="has room for 0 slots"):
        tools.take_object("a brass lamp", PC, "a test")
    assert _visible(app, campaign_id) == ["a brass lamp"]


def test_a_hidden_object_is_not_listed_and_cannot_be_taken(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    before = _gold(app, campaign_id)
    tools.place_object(YARD, "a secret cache", True, "a test", currency=50)
    assert _visible(app, campaign_id) == []
    with pytest.raises(InvalidInput, match="there is nothing here"):
        tools.take_object("a secret cache", PC, "a test")
    assert _gold(app, campaign_id) == before


def test_a_hidden_object_event_does_not_render(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(YARD, "a secret cache", True, "a test", currency=50)
    [placed] = _events(app, campaign_id, ObjectPlaced)
    assert placed.render() is None


def test_taking_an_object_not_in_the_characters_place_is_refused(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools.create_location("Far Hall", "A hall elsewhere.")
    tools.place_object("Far Hall", "a coin purse", False, "a test", currency=4)
    with pytest.raises(InvalidInput, match="there is nothing here"):
        tools.take_object("a coin purse", PC, "a test")
    assert _visible(app, campaign_id, "Far Hall") == ["a coin purse"]


def test_an_object_is_taken_by_its_short_name_once(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _fight(client_factory)
    before = _gold(app, campaign_id)
    tools.place_object(
        YARD,
        "a cracked clay jar with nine gold coins inside",
        False,
        "a test",
        currency=9,
        name="clay jar",
    )
    result = tools.take_object("clay jar", PC, "a test")
    assert result["object"] == "clay jar"
    assert _gold(app, campaign_id) == before + 9
    assert _visible(app, campaign_id) == []
    with pytest.raises(InvalidInput, match="there is nothing here"):
        tools.take_object("clay jar", PC, "a test")
    assert _gold(app, campaign_id) == before + 9


def test_an_object_is_taken_by_a_part_of_its_short_name(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(YARD, "a brass lamp", False, "a test", item="Lantern", name="brass lamp")
    tools.take_object("lamp", PC, "a test")
    assert any(i.name == "Lantern" for i in _character(app, campaign_id, PC).items)
    assert _visible(app, campaign_id) == []


def test_taking_an_object_without_an_item_puts_it_in_the_inventory(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(
        YARD,
        "a brass astrolabe with Everlight worked into its rim",
        False,
        "a test",
        name="brass astrolabe",
    )
    result = tools.take_object("brass astrolabe", PC, "a test")
    assert result["item"] == "brass astrolabe"
    held = next(
        item for item in _character(app, campaign_id, PC).items if item.name == "brass astrolabe"
    )
    assert held.text == "a brass astrolabe with Everlight worked into its rim"


def test_an_item_carries_its_own_description_not_the_objects(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(
        YARD,
        NICHE,
        False,
        "a test",
        item="brass key",
        item_text="a small brass key green with verdigris",
        name="reliquary niche",
    )
    result = tools.take_object("reliquary niche", PC, "a test")
    assert result["item"] == "brass key"
    held = next(item for item in _character(app, campaign_id, PC).items if item.name == "brass key")
    assert held.text == "a small brass key green with verdigris"


def test_an_explicit_item_without_item_text_has_no_text(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(YARD, NICHE, False, "a test", item="brass key", name="reliquary niche")
    tools.take_object("reliquary niche", PC, "a test")
    held = next(item for item in _character(app, campaign_id, PC).items if item.name == "brass key")
    assert held.text == ""


def test_an_object_is_taken_by_its_full_description(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(YARD, "a coin purse under a flagstone", False, "a test", currency=2)
    tools.take_object("a coin purse under a flagstone", PC, "a test")
    assert _visible(app, campaign_id) == []


def test_a_take_that_matches_nothing_lists_what_is_here(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools.place_object(YARD, "a coin purse", False, "a test", currency=2, name="purse")
    with pytest.raises(InvalidInput, match="Here .* can take: purse"):
        tools.take_object("dagger", PC, "a test")
    with pytest.raises(InvalidInput, match="there is no 'p' here"):
        tools.take_object("p", PC, "a test")
    assert _visible(app, campaign_id) == ["a coin purse"]


def test_an_object_needs_a_known_place(client_factory: Callable[[], TestClient]):
    _, _, tools = _fight(client_factory)
    with pytest.raises(InvalidInput, match="no place named"):
        tools.place_object("Nowhere", "a coin purse", False, "a test", currency=4)


def test_an_object_needs_a_description(client_factory: Callable[[], TestClient]):
    _, _, tools = _fight(client_factory)
    with pytest.raises(InvalidInput, match="needs a description"):
        tools.place_object(YARD, "   ", False, "a test", currency=4)


def test_gold_is_bounded(client_factory: Callable[[], TestClient]):
    _, _, tools = _fight(client_factory)
    with pytest.raises(InvalidInput):
        tools.place_object(YARD, "a heap", False, "a test", currency=-1)
