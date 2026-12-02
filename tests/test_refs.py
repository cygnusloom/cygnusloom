"""A character's handle survives a rename, and the name changes everywhere it is held."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules.context import ToolContext
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    NPC_KIND,
    CampaignState,
    Character,
    KnownNpc,
    Storyline,
    ThreatAdded,
    invalidate_state_cache,
    name_key,
    record,
)
from cygnusloom.services.tools import ToolRun, output_with_refs, run_tool

from .conftest import content_library
from .factories import (
    campaign_ready_fast,
    close_opening,
    create_campaign_direct,
    create_character_direct,
    db,
    open_campaign,
    rules_for,
    signed_in_client,
    tools_for,
)
from .test_hordes import FIELDS as HORDES_FIELDS


def test_a_renamed_character_keeps_its_ref(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    _client, campaign_id = campaign_ready_fast(client_factory)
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
    _client, campaign_id = campaign_ready_fast(client_factory)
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


def test_a_maker_tool_takes_a_name_it_has_not_been_given_yet(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """A tool that creates a campaign thing is given the new thing's name, so that argument
    cannot be a handle: nothing holds it yet.

    Marking one by mistake makes the tool impossible to call. `place_object`'s object name was
    marked as a place ref for a while, so every live call was refused with the list of places
    until the GM happened to name an object after one of them.
    """
    makers = (
        "create_location",
        "create_npc",
        "create_region",
        "create_road",
        "create_site",
        "create_storyline",
        "create_local_map",
        "create_encounter_map",
        "place_object",
    )
    seen = 0
    for rule_set in content_library().rule_sets.values():
        for name in makers:
            tool = rule_set.tool_calls.get(name)
            if tool is None:
                continue
            seen += 1
            prop = tool.parameters["properties"].get("name")
            assert prop is not None, f"{name} takes the new thing's name"
            assert not prop.get("ref_kind"), f"{name}.name must stay a free name"
    assert seen, "no maker tool was checked"


def test_an_item_a_character_buys_or_is_given_is_named_not_looked_up(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """A catalogue is a convenience, not a gate: a character can buy or be given an item no rule
    set lists, naming it and its price. Marking the argument as a catalogue ref took that away,
    and a live shop visit spent seven calls on refusals for rope and a lantern.
    """
    for rule_set in content_library().rule_sets.values():
        for name in ("buy_item", "give_item", "place_object"):
            tool = rule_set.tool_calls.get(name)
            if tool is None:
                continue
            prop = tool.parameters["properties"].get("item")
            assert prop is not None, name
            assert not prop.get("ref_kind"), f"{name}.item takes any item name"


def test_equipping_armor_names_a_carried_item(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """The handler matches the armour against what the character carries, so that is the kind."""
    tool = rules_for("dnd-srd-2024").tool_calls["equip_armor"]
    assert tool.parameters["properties"]["item"]["ref_kind"] == "carried_item"


def test_a_place_object_takes_the_place_by_handle(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """The object's name is free text and the place it goes in is a handle, in the same call."""
    tool = rules_for("dnd-srd-2024").tool_calls["place_object"]
    properties = tool.parameters["properties"]
    assert properties["place"]["ref_kind"] == "place"
    assert not properties["name"].get("ref_kind")


def test_the_tool_layer_places_an_object_named_after_nothing_it_holds(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """A live round could not place a tally stick: the tool layer resolved the object's own name
    as a place, so the call was refused with the list of places.

    Calling the service directly never showed it, because the marking only takes effect in the
    tool layer that resolves refs before the handler runs.
    """
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    place = next(iter(open_campaign(app, campaign_id).places.values()))
    ctx = ToolContext(
        world=world,
        speak=_never_awaited,
        ooc=lambda no_narration: None,
        rules={},
        lookup_tools={},
    )
    request = ToolRequest(
        id="call_1",
        name="place_object",
        arguments=json.dumps(
            {
                "place": place.ref,
                "name": "Sedge's tally stick",
                "contents": "A hazel stick notched in dozens of small cuts.",
                "hidden": False,
                "cause": "the GM stocked it",
            }
        ),
    )

    run = asyncio.run(run_tool(rules_for().tool_calls, request, None, ctx))

    assert isinstance(run, ToolRun)
    data = json.loads(run.output)
    assert "error" not in data, run.output
    assert data["name"] == "Sedge's tally stick"
    assert data["ref"]
    # The message the model reads repeats the handle of the place the call named, so the next
    # call can copy it rather than write the display name it just read.
    assert run.refs == {"place": place.ref}
    message = json.loads(output_with_refs(run.output, run.refs))
    assert message["refs"] == {"place": place.ref}
    assert message["name"] == "Sedge's tally stick"


async def _never_awaited(*_args: object) -> None:
    return None


def test_a_handle_does_not_move_when_the_log_is_folded_again(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """A handle is handed out when the thing is made and written into the log with it, so a cold
    fold cannot shuffle the handles between two things that share a name.

    A live campaign named a note after its village and then made the village. The note held the
    handle for the rest of the turn, and the next fold gave it to the place instead: every ref
    the GM had already been given stopped naming what it named.
    """
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    world.add_note("A quarry village on the down.", subject="Berrow")
    made = world.create_location("Berrow", "A quarry village on the down.")

    warm = _handles(app, campaign_id)
    invalidate_state_cache(campaign_id, app.state.engine)
    cold = _handles(app, campaign_id)

    assert cold == warm
    assert open_campaign(app, campaign_id).places[made["ref"]].name == "Berrow"


def _handles(app: FastAPI, campaign_id: int) -> dict[str, str]:
    """Every handle in the campaign, and what kind of thing it names."""
    state = open_campaign(app, campaign_id)
    return {ref: entity.kind_of for ref, entity in state.refs.by_ref.items()}


def test_every_kind_keeps_its_handle_across_a_cold_fold(client_factory):
    """The handle is written into the creation event, so replaying the log hands out the same
    ones in the same order, whatever a later fold's iteration order is.

    Without this a campaign's handles were re-derived on every cold fold, and a campaign that
    shared a name between two kinds could swap their handles a server restart apart.
    """
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, rule_set="hordes", world_template="unwritten-apocalypse"
    )
    create_character_direct(client, campaign_id, name="Ada", fields=HORDES_FIELDS)
    close_opening(client, campaign_id)
    world = tools_for(client.app, campaign_id, rule_set="hordes")
    world.create_region("The Flats", "ruins", [[-40, -40], [40, -40], [40, 40], [-40, 40]])
    place = world.create_location("Tin Yard", "A walled yard of stacked cars.", x=0.0, y=0.0)
    world.create_npc("Patch", "Tin Yard", "A scavenger who holds the yard.")
    world.give_item("Ada", "crowbar")
    world.place_object("Tin Yard", "a crate of nails", False, "a test")
    world.create_local_map(
        name="The Yard",
        location="Tin Yard",
        description="Stacked cars.",
        template="city_block",
        columns=8,
        rows=8,
    )
    world.start_clock("noise")
    world.create_threat("walker", name="the walker")
    world.add_note("The yard is quiet.", subject="Tin Yard")

    warm = _handles(client.app, campaign_id)
    invalidate_state_cache(campaign_id, client.app.state.engine)
    cold = _handles(client.app, campaign_id)

    assert cold == warm
    assert open_campaign(client.app, campaign_id).places[place["ref"]].name == "Tin Yard"


def test_the_rename_tool_is_given_the_handle_rather_than_the_name(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """Rename changes the name, so the tool layer cannot hand it the name it currently has.

    Every other ref argument reaches its handler as the display name; rename is the one tool that
    needs the handle, and a live turn found it being handed the name: 'there is no character or
    place with ref \'Wren\'' for the very character it was naming.
    """
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    pc = open_campaign(app, campaign_id).pcs()[0]
    ctx = ToolContext(
        world=world,
        speak=_never_awaited,
        ooc=lambda no_narration: None,
        rules={},
        lookup_tools={},
    )
    request = ToolRequest(
        id="call_1",
        name="rename",
        arguments=json.dumps({"ref": pc.ref, "name": "Ada the Grey"}),
    )

    run = asyncio.run(run_tool(rules_for().tool_calls, request, None, ctx))

    assert isinstance(run, ToolRun)
    data = json.loads(run.output)
    assert "error" not in data, run.output
    renamed = open_campaign(app, campaign_id).characters[pc.ref]
    assert renamed.name == "Ada the Grey"


def test_a_rename_refuses_a_name_another_entity_holds(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    state = open_campaign(app, campaign_id)
    pc = state.pcs()[0]
    place = next(iter(state.places.values()))

    with pytest.raises(InvalidInput):
        world.rename(pc.ref, place.name)


def test_a_rename_refuses_an_unknown_ref(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)

    with pytest.raises(InvalidInput):
        world.rename("nobody", "Someone Else")


def test_a_name_the_campaign_holds_once_names_that_thing(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """A display name resolves when exactly one thing of the kind carries it.

    Live sessions lost a round on roughly every third entity call, each time writing the name
    the campaign had shown the GM beside its handle — usually capitalised, which no amount of
    prompting in the model stopped. A name the campaign holds for one character is not ambiguous,
    so it settles the call.
    """
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    pc = open_campaign(app, campaign_id).pcs()[0]

    assert world.resolve_ref(pc.name, "character") == pc.name
    assert world.resolve_ref(pc.name.upper(), "character") == pc.name
    # The handle itself is still what a result echoes, and still resolves.
    assert world.resolve_ref(pc.ref, "character") == pc.name


def test_a_name_two_things_share_is_refused_with_their_handles(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """Two carried items may share a name, so the name alone cannot settle which is meant."""
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, rule_set="hordes", world_template="unwritten-apocalypse"
    )
    create_character_direct(client, campaign_id, name="Ada", fields=HORDES_FIELDS)
    close_opening(client, campaign_id)
    world = tools_for(client.app, campaign_id, rule_set="hordes")
    first = world.give_item("Ada", "crowbar")
    second = world.give_item("Ada", "crowbar")
    assert first["ref"] != second["ref"]

    with pytest.raises(InvalidInput) as refused:
        world.resolve_ref("Crowbar", "carried_item")

    assert "2 items" in str(refused.value)
    assert first["ref"] in str(refused.value)
    assert second["ref"] in str(refused.value)


def test_a_refusal_never_invents_a_handle_for_something_that_is_not_there(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """A near miss is a pointer to a real handle, so an entity the campaign does not hold is
    reported as missing rather than quietly found by its slug."""
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)

    with pytest.raises(InvalidInput) as refused:
        world.resolve_ref("Mother Auva Callow", "character")

    assert "there is no character with ref 'Mother Auva Callow'" in str(refused.value)
    assert "mother-auva-callow" not in str(refused.value)


def test_an_actor_ref_names_a_character_or_a_single_monster(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """A move aimed at whatever is in front of the character should not care whether the
    thing is a character or a single monster kept as a threat."""
    client, campaign_id = campaign_ready_fast(client_factory)
    with db(client.app) as session:
        record(
            session,
            campaign_id,
            ThreatAdded(id="a-walker", name="A walker", magnitude=0),
        )
        session.commit()
    world = tools_for(app, campaign_id)

    state = open_campaign(app, campaign_id)
    monster = next(iter(state.threats.values()))
    person = next(iter(state.characters.values()))

    assert world.resolve_ref(monster.ref, "actor") == monster.name
    assert world.resolve_ref(person.ref, "actor") == person.name
    with pytest.raises(InvalidInput) as refused:
        world.resolve_ref(monster.ref, "character")
    assert "is a threat, not a character" in str(refused.value)


def test_find_lists_a_kind_and_returns_refs(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)

    state = open_campaign(app, campaign_id)
    rows = world.find("character", "")["rows"]
    assert {row["ref"] for row in rows} == {character.ref for character in state.characters.values()}
    assert all(row["kind"] == "character" for row in rows)


def test_find_matches_words_and_near_misses(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    pc = open_campaign(app, campaign_id).pcs()[0]

    first_word = pc.name.split()[0]
    rows = world.find("character", first_word)["rows"]
    assert pc.ref in {row["ref"] for row in rows}


def test_find_points_at_the_creating_tool_when_nothing_matches(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)

    result = world.find("character", "zzzzzzzz")
    assert result["rows"] == []
    assert "create_npc" in result["hint"]


def test_find_finds_a_name_the_entity_used_to_have(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    pc = open_campaign(app, campaign_id).pcs()[0]
    old = pc.name
    world.rename(pc.ref, "Brand New Name")

    found = world.find("character", old)["rows"]
    assert found and found[0]["ref"] == pc.ref
    assert old in found[0]["former_names"]


def test_a_handle_survives_a_fold_after_a_rename(
    client_factory: Callable[[], TestClient], app: FastAPI
) -> None:
    """Replay derives a handle from the name, so a rename must carry the old one or it would move."""
    _client, campaign_id = campaign_ready_fast(client_factory)
    world = tools_for(app, campaign_id)
    pc = open_campaign(app, campaign_id).pcs()[0]
    before = pc.ref

    world.rename(before, "Moved Name")

    after = open_campaign(app, campaign_id)
    assert after.pcs()[0].ref == before
    assert after.pcs()[0].name == "Moved Name"


def test_a_rename_moves_every_name_the_state_holds() -> None:
    """What the player knows of an NPC and a storyline's cast are frozen records, so the sweep
    that follows a rename has to replace them rather than assign to them."""
    state = CampaignState()
    state.characters[name_key("Pip")] = Character(
        kind=NPC_KIND,
        name="Pip",
        location="The Inn",
        description="A courier.",
        personality="",
        accent="",
        quirks=[],
        ref="pip",
    )
    state.known[name_key("Pip")] = KnownNpc(name="Pip", location="The Inn")
    state.storylines[1] = Storyline(
        id=1, name="The Missing Ledger", characters=("Pip", "Ada"), locations=("The Inn",)
    )

    state.rename("Pip", "Pipkin", "pip")

    assert state.characters["pipkin"].ref == "pip"
    assert state.known["pipkin"].name == "Pipkin"
    assert state.known["pipkin"].location == "The Inn"
    assert state.storylines[1].characters == ("Pipkin", "Ada")


def test_a_tool_result_names_the_handle_of_what_it_made(client_factory):
    """A tool that makes a campaign thing returns its handle, so the GM's next call can name it.

    Clocks, threats, and storylines are made once and referred to for the rest of the campaign,
    and nothing else in the prompt carries their handles, so the result is the only place the GM
    can learn them.
    """
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set="hordes", world_template="unwritten-apocalypse")
    create_character_direct(client, campaign_id, name="Ada", fields=HORDES_FIELDS)
    close_opening(client, campaign_id)
    world = tools_for(client.app, campaign_id, rule_set="hordes")

    clock = world.start_clock("noise")
    assert clock["ref"]
    assert world.resolve_ref(clock["ref"], "clock") == clock["name"]

    threat = world.create_threat("walker", name="the walker")
    assert threat["ref"]
    assert world.resolve_ref(threat["ref"], "threat") == "the walker"


def test_a_create_answers_with_the_handle_of_the_thing_it_made(client_factory):
    """Places, people, roads, objects, and items come back with their handles.

    A live session showed why: the GM made a village and its people in one turn, then acted on
    them in the next using their display names, which are not handles. The engine refused every
    one of those calls, and the GM only recovered by retrying with the handle — which it could
    not have known, because a create's result is the only place a handle is ever shown to it.
    """
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, rule_set="hordes", world_template="unwritten-apocalypse"
    )
    create_character_direct(client, campaign_id, name="Ada", fields=HORDES_FIELDS)
    close_opening(client, campaign_id)
    world = tools_for(client.app, campaign_id, rule_set="hordes")

    ground = world.create_region(
        "The Flats", "ruins", [[-40, -40], [40, -40], [40, 40], [-40, 40]]
    )
    assert world.resolve_ref(ground["ref"], "region") == "The Flats"

    place = world.create_location("Tin Yard", "A walled yard of stacked cars.", x=0.0, y=0.0)
    assert world.resolve_ref(place["ref"], "place") == "Tin Yard"

    npc = world.create_npc("Patch", "Tin Yard", "A scavenger who holds the yard.")
    assert world.resolve_ref(npc["ref"], "character") == "Patch"

    road = world.create_road("Mill Street", "street", [[-2.0, 0.0], [2.0, 0.5]])
    assert world.resolve_ref(road["ref"], "road") == "Mill Street"

    item = world.give_item("Ada", "crowbar")
    assert item["ref"] == "crowbar"
    assert name_key(world.resolve_ref(item["ref"], "carried_item")) == "crowbar"

    placed = world.place_object("Tin Yard", "a crate of nails", False, "a test")
    assert open_campaign(client.app, campaign_id).by_ref(placed["ref"]) is not None


def test_the_orientation_shows_the_handle_of_every_clock_and_threat(client_factory):
    """A clock or threat the prompt does not name by handle cannot be advanced or harmed, because
    no other tool result carries it once the round it was made in is over."""
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, rule_set="hordes", world_template="unwritten-apocalypse"
    )
    create_character_direct(client, campaign_id, name="Ada", fields=HORDES_FIELDS)
    close_opening(client, campaign_id)
    world = tools_for(client.app, campaign_id, rule_set="hordes")
    world.start_clock("noise", visible=True)
    world.create_threat("walker", name="the walker")

    from cygnusloom.services.views import world_state_text

    state = open_campaign(client.app, campaign_id)
    assert state.campaign_clocks, "the clock was not recorded"
    text = world_state_text(state, rules_for("hordes").campaign)

    assert "Clocks: Noise [noise] 0/6." in text
    assert "the walker [the-walker]" in text
    assert "Threats:" in text and "the walker [the-walker]" in text
