"""The scene bar over the map and transcript, the location dialog, and the resource bar."""

from __future__ import annotations

import re
from collections.abc import Callable

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.content.library import ContentLibrary
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services.events import CharacterDied, EncounterTurnBegun, load_state, record
from cygnusloom.services.hooks import HookContext
from tests.factories import close_opening, tools_for
from tests.test_dnd_srd import _prepared_wizard
from tests.test_dnd_srd_play import _campaign, _fight


def _scene_bar(page: str) -> str:
    return page[page.index('class="scene-bar') : page.index('class="chat"')]


def _console(page: str) -> str:
    return page.partition('class="play-console"')[2].partition('class="composer"')[0]


def _chip(scene: str, name: str) -> str:
    match = re.search(
        rf'<button[^>]*data-statblock-name="{re.escape(name)}".*?</button>', scene, re.DOTALL
    )
    assert match is not None, f"no actor chip for {name}"
    return match.group(0)


def test_the_scene_bar_shows_the_campaign_location_party_and_others(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.move_actor("Rook", "Cave")
    tools.create_npc("Pip", "Cave", "A scruffy courier.")

    page = client.get(f"/campaigns/{campaign_id}").text
    scene = _scene_bar(page)

    assert 'data-dialog-target="dialog-campaign-info"' in scene
    assert "sb-campaign-name" in scene
    assert f'data-location-url="/campaigns/{campaign_id}/location"' in scene
    assert 'data-location-name="Cave"' in scene
    assert ">Party<" in scene
    assert (
        scene.index(">Party<") < scene.index('data-statblock-name="Rook"') < scene.index(">Here<")
    )
    assert scene.index(">Here<") < scene.index('data-statblock-name="Pip"')
    assert "HP " in _chip(scene, "Rook")
    assert "sb-hpbar" in _chip(scene, "Rook")

    # The campaign chip opens a dialog with the world, rules, and links to the views.
    dialog = page[page.index('id="dialog-campaign-info"') : page.index('id="dialog-statblock"')]
    assert "World" in dialog and "Rules" in dialog and "Model" in dialog
    assert 'data-view-target="settings"' in dialog
    assert 'data-view-target="map"' in dialog
    assert 'data-view-target="compendium"' in dialog

    # The Location tab is gone; the chip opens the dialog whose body is fetched on demand.
    assert 'id="tab-location"' not in page
    assert 'id="panel-location"' not in page
    assert 'id="tab-character"' in page
    assert 'aria-controls="panel-character" aria-selected="true"' in page
    assert 'id="dialog-location"' in page
    assert "data-location-body" in page
    assert 'class="location-details"' not in page

    location = client.get(f"/campaigns/{campaign_id}/location").text
    assert 'class="location-details"' in location
    assert ">Cave</a>" in location or "<strong>Cave</strong>" in location
    assert 'data-statblock-name="Rook"' in location
    assert 'data-statblock-name="Pip"' in location


def test_the_scene_bar_marks_low_health_and_fallen_actors(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.move_actor("Rook", "Cave")
    tools.create_npc("Pip", "Cave", "A scruffy courier.")
    with Session(client.app.state.engine) as session:
        state = load_state(session, campaign_id)
        hp_max = state.characters["rook"].stats["hp"]
    tools.harm_stat("Rook", "hp", hp_max - hp_max // 2, cause="a test")
    with Session(client.app.state.engine) as session:
        record(session, campaign_id, CharacterDied(name="Pip", cause="the test"))
        session.commit()

    page = client.get(f"/campaigns/{campaign_id}").text
    scene = _scene_bar(page)

    rook = _chip(scene, "Rook")
    assert " low" in rook.split(">", 1)[0]
    assert f"HP {hp_max // 2}/{hp_max}" in rook
    pip = _chip(scene, "Pip")
    assert " dead" in pip.split(">", 1)[0]
    assert "fallen" in pip


def test_the_scene_bar_orders_the_encounter_by_initiative_and_marks_the_actor(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    _fight(client, campaign_id)
    with Session(client.app.state.engine) as session:
        record(session, campaign_id, EncounterTurnBegun(name="Rook"))
        session.commit()

    page = client.get(f"/campaigns/{campaign_id}").text
    scene = _scene_bar(page)

    assert "sb-round-label" in scene
    assert re.search(r"Round \d+", scene)
    assert scene.index('data-statblock-name="Rook"') < scene.index('data-statblock-name="Foe"')
    rook = _chip(scene, "Rook")
    foe = _chip(scene, "Foe")
    assert '<span class="sb-order" aria-hidden="true">1</span>' in rook
    assert '<span class="sb-order" aria-hidden="true">2</span>' in foe
    assert "active" in rook.split(">", 1)[0]
    assert ">Acting<" in rook
    assert "active" not in foe.split(">", 1)[0]
    assert ">Party<" not in scene
    # The campaign dialog still names the party while an encounter runs.
    dialog = page[page.index('id="dialog-campaign-info"') : page.index('id="dialog-location"')]
    party_row = dialog[dialog.index("<dt>Party</dt>") :]
    assert "Rook" in party_row[:160]


def test_the_scene_bar_marks_an_npc_acting(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    _fight(client, campaign_id)
    with Session(client.app.state.engine) as session:
        record(session, campaign_id, EncounterTurnBegun(name="Foe"))
        session.commit()

    page = client.get(f"/campaigns/{campaign_id}").text
    scene = _scene_bar(page)
    foe = _chip(scene, "Foe")
    rook = _chip(scene, "Rook")
    assert "active" in foe.split(">", 1)[0]
    assert ">Acting<" in foe
    assert "active" not in rook.split(">", 1)[0]


def test_the_play_console_shows_slots_and_their_action_badges_outside_an_encounter(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    close_opening(client, campaign_id)
    dnd_srd_2024.prepare_spells("Wren", ["magic-missile"], ctx)
    tools_for(client.app, campaign_id, rule_set="dnd-srd-2024").adjust_counter("Wren", "slot_1", -1)

    page = client.get(f"/campaigns/{campaign_id}").text
    console = _console(page)

    assert "resource-bar res-c" in console
    assert 'class="rc-group rc-slots rc-vital"' in console
    assert ">Slots<" in console
    assert ">This turn<" not in console
    slot_chip = console.partition('data-turn-resource-title="Level 1 Spell Slots"')[2].partition(
        "</button>"
    )[0]
    assert "1 of 2 left" in slot_chip
    assert slot_chip.count('class="on"') == 1
    assert slot_chip.count("<i") == 2
    assert 'data-turn-resource-title="Hit Point Dice"' in console
    assert 'class="rc-group rc-secondary"' in console
    assert "data-more-resources-toggle" in console
    more = console.partition("template data-more-resources-template")[2].partition("</template>")[0]
    assert "Hit Point Dice" in more
    assert "available to spend on a short rest" in more
    # The spell's palette row carries the same slot pips as a compact badge.
    spell_row = console.partition('data-quick-id="spell:spell-magic-missile"')[2].partition(
        "</button>"
    )[0]
    assert "action-badge-pips" in spell_row
    assert spell_row.count('class="on"') == 1
    assert len(re.findall(r"<i class=", spell_row)) == 2
    assert "Level 1 Spell Slots" in spell_row


def test_the_play_console_shows_turn_resources_in_an_encounter(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    _fight(client, campaign_id)
    with Session(client.app.state.engine) as session:
        record(session, campaign_id, EncounterTurnBegun(name="Rook"))
        session.commit()

    page = client.get(f"/campaigns/{campaign_id}").text
    console = _console(page)

    assert "rc-group rc-turn rc-vital" in console
    assert ">This turn<" in console
    assert 'data-turn-resource-title="Actions"' in console
    assert 'data-turn-resource-title="Bonus actions"' in console
    assert ">Slots<" not in console  # a fighter has no spell slots
    assert 'data-turn-resource-title="Hit Point Dice"' in console


def test_a_pool_shown_in_find_action_is_not_repeated_in_the_resource_bar(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    page = client.get(f"/campaigns/{campaign_id}").text
    console = _console(page)

    # Second Wind is on the palette with its own 2/2 badge, so it stays out of the resource bar.
    assert 'data-turn-resource-title="Second Wind"' not in console
    assert 'data-quick-id="ability:class-fighter-second-wind"' in console
    second_wind = console.partition('data-quick-id="ability:class-fighter-second-wind"')[
        2
    ].partition("</button>")[0]
    assert 'title="Second Wind: 2 of 2 left"' in second_wind
    assert 'data-turn-resource-title="Hit Point Dice"' in console


def test_the_resource_maximums_hook_reports_slots_class_resources_and_hit_dice(
    client_factory: Callable[[], TestClient],
) -> None:
    _client, campaign_id, _ctx = _campaign(client_factory)
    rule_set = ContentLibrary.load().rule_sets["dnd-srd-2024"]
    with Session(_client.app.state.engine) as session:
        state = load_state(session, campaign_id)
    fighter = state.characters["rook"]
    context = HookContext(None, None, rule_set.hooks, None, rule_data=rule_set.rule_data)

    maxima = dnd_srd_2024.resource_maximums(context, fighter)

    assert maxima["hit_dice"] == 1
    assert maxima["second_wind"] == 2
    assert all(value > 0 for value in maxima.values())
