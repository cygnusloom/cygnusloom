"""A character's handle survives a rename, and the name changes everywhere it is held."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cygnusloom.services.common import InvalidInput

from .factories import campaign_ready_fast, open_campaign, tools_for


def test_a_renamed_character_keeps_its_ref(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    before_state = open_campaign(app, campaign_id)
    pc = before_state.pcs()[0]
    assert pc.ref

    result = world.rename(pc.ref, "Renamed Hero")

    assert result["ref"] == pc.ref
    after = open_campaign(app, campaign_id)
    renamed = after.characters["renamed hero"]
    assert renamed.name == "Renamed Hero"
    assert renamed.ref == pc.ref
    assert after.by_ref(pc.ref) is renamed


def test_a_renamed_place_follows_the_characters_standing_in_it(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    state = open_campaign(app, campaign_id)
    pc = state.pcs()[0]
    place = next(iter(state.places.values()))

    world.rename(place.ref, "Renamed Place")

    after = open_campaign(app, campaign_id)
    assert after.places["renamed place"].ref == place.ref
    assert "Renamed Place" in [entry.name for entry in after.places.values()]
    if pc.location == place.name:
        assert after.pcs()[0].location == "Renamed Place"


def test_a_rename_refuses_a_name_another_entity_holds(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    state = open_campaign(app, campaign_id)
    pc = state.pcs()[0]
    place = next(iter(state.places.values()))

    with pytest.raises(InvalidInput):
        world.rename(pc.ref, place.name)


def test_a_rename_refuses_an_unknown_ref(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)

    with pytest.raises(InvalidInput):
        world.rename("nobody", "Someone Else")
