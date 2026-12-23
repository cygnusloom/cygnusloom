"""The statblock dialog: every character name opens the statblock the player may read."""

from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.services.events import CharacterDied, record
from tests.factories import handle_of, signed_in_client, tools_for
from tests.test_campaigns import _campaign_id, _place_pc
from tests.test_combat import FULL_STATS, PC, YARD, _fight_client, _foe
from tests.test_dnd_srd_play import _campaign as _dnd_campaign
from tests.test_encounter_marks import MAP, TOWN
from tests.test_encounter_marks import _call as _cairn_call
from tests.test_local_maps import _create_local_map


def _statblock(client: TestClient, campaign_id: int, name: str) -> str:
    response = client.get(f"/campaigns/{campaign_id}/statblock", params={"name": name})
    assert response.status_code == 200, response.text
    return response.text


def _location(client: TestClient, campaign_id: int) -> str:
    response = client.get(f"/campaigns/{campaign_id}/location")
    assert response.status_code == 200, response.text
    return response.text


def test_the_encounter_roster_links_every_actor_to_their_statblock(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id, tools = _fight_client(client_factory)
    _foe(tools, "Rover")

    location = _location(client, campaign_id)
    start = location.index('class="encounter-roster"')
    roster = location[start : location.index("</ul>", start)]

    assert f'data-statblock-name="{PC}"' in roster
    assert 'data-statblock-name="Rover"' in roster


def test_the_location_dialog_separates_party_alive_and_dead(
    client_factory: Callable[[], TestClient],
):
    """The location dialog reads in sections, so the party, the living, and the fallen are not
    mixed into one list."""
    client, campaign_id = _campaign_id(client_factory)
    _place_pc(client, campaign_id, "Glowcap Ring")

    panel = _location(client, campaign_id)
    party = panel.index("<strong>Party</strong>")
    alive = panel.index("<strong>Alive</strong>")
    assert party < panel.index('data-statblock-name="Ada"') < alive
    assert alive < panel.index('data-statblock-name="Brin Gallowcap"')

    with Session(client.app.state.engine) as db:
        record(db, campaign_id, CharacterDied(name="Brin Gallowcap", cause="the test"))
        db.commit()

    panel = _location(client, campaign_id)
    dead = panel.index("<strong>Dead</strong>")
    assert "<strong>Alive</strong>" not in panel
    assert dead < panel.index('data-statblock-name="Brin Gallowcap"')
    assert party < panel.index('data-statblock-name="Ada"') < dead


def test_the_characters_page_links_people_to_their_statblocks(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _campaign_id(client_factory)
    _place_pc(client, campaign_id, "Glowcap Ring")

    page = client.get(f"/campaigns/{campaign_id}").text
    characters = page[page.index('id="character-list"') :]

    assert 'data-statblock-name="Ada"' in characters
    assert 'data-statblock-name="Brin Gallowcap"' in characters


def test_the_local_map_roster_links_people_but_not_props(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _campaign_id(client_factory)
    _place_pc(client, campaign_id, TOWN)
    _create_local_map(client, campaign_id)
    _cairn_call(
        client.app,
        campaign_id,
        "create_npc",
        {
            "name": "Pip",
            "location": handle_of(client.app, campaign_id, TOWN),
            "description": "A scruffy courier.",
        },
    )
    _cairn_call(
        client.app,
        campaign_id,
        "place_map_token",
        {"map": handle_of(client.app, campaign_id, MAP), "name": "Pip", "column": 3, "row": 4},
    )
    _cairn_call(
        client.app,
        campaign_id,
        "place_map_token",
        {
            "map": handle_of(client.app, campaign_id, MAP),
            "name": "Wooden Crate",
            "column": 6,
            "row": 3,
        },
    )

    page = client.get(f"/campaigns/{campaign_id}/location").text
    roster_start = page.index('aria-label="Party on the map"')
    roster = page[page.rindex("<strong>Party</strong>", 0, roster_start) :]

    assert "<strong>Party</strong>" in roster
    assert "<strong>Alive</strong>" in roster
    assert "<strong>Props</strong>" in roster
    assert 'aria-label="Living characters on the map"' in roster
    assert 'aria-label="Props on the map"' in roster
    assert 'data-statblock-name="Ada"' in roster
    assert 'data-statblock-name="Pip"' in roster
    assert 'data-statblock-name="Wooden Crate"' not in roster


def test_a_statblock_shows_the_characters_stats_armor_and_attacks(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id, tools = _fight_client(client_factory)
    tools.create_monster("Brute", YARD, description="A brute.", stats=FULL_STATS)
    tools.update_npc("Brute", attacks=[{"name": "Claw", "dice": "1d6"}])

    block = _statblock(client, campaign_id, "Brute")

    assert "NPC" in block
    assert "Strength</a> 10" in block
    assert "Dexterity</a> 10" in block
    assert "Willpower</a> 10" in block
    assert "<dt>Armor</dt>" in block
    assert "<dd>0</dd>" in block
    assert "<dt>Attacks</dt>" in block
    assert "Claw" in block
    assert "1d6" in block


def test_a_player_character_has_a_statblock_too(client_factory: Callable[[], TestClient]):
    client, campaign_id, _tools = _fight_client(client_factory)

    block = _statblock(client, campaign_id, PC)

    assert "Player character" in block
    assert 'class="sheet-vitals"' in block
    assert 'class="sheet-stats"' in block
    assert "<dt>Attacks</dt>" in block
    assert "Sword" in block
    assert "<dt>Armor</dt>" in block
    assert "Counters:" not in block


def test_a_fighters_statblock_dialog_drops_the_zero_counters(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id, _context = _dnd_campaign(client_factory)

    block = _statblock(client, campaign_id, "Rook")

    assert "Player character" in block
    assert 'class="sheet-vitals"' in block
    assert 'class="sheet-vital sheet-ac"' in block and "Armor Class" in block
    assert "<dt>Attacks</dt>" in block
    assert "Second Wind" in block
    assert "Counters:" not in block
    assert "Level 1 Spell Slots" not in block
    assert "Death Save Failures" not in block
    assert "Carrying:" not in block


def test_a_party_members_statblock_has_character_and_inventory_tabs(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id, _context = _dnd_campaign(client_factory)
    tools_for(client.app, campaign_id, rule_set="dnd-srd-2024").give_item("Rook", "Longsword")

    block = _statblock(client, campaign_id, "Rook")

    assert 'class="tab-list statblock-tab-list"' in block
    assert 'aria-label="Rook views"' in block
    assert 'id="statblock-tab-character"' in block
    assert 'aria-controls="statblock-panel-character" aria-selected="true"' in block
    assert 'id="statblock-tab-inventory"' in block
    assert 'aria-controls="statblock-panel-inventory" aria-selected="false" tabindex="-1"' in block
    assert 'id="statblock-panel-character" aria-labelledby="statblock-tab-character"' in block
    assert (
        'id="statblock-panel-inventory" aria-labelledby="statblock-tab-inventory" hidden' in block
    )
    assert 'class="inventory-pack"' in block
    assert 'data-inventory-name="Longsword"' in block


def test_a_hireling_has_a_statblock_of_their_own(client_factory: Callable[[], TestClient]):
    client, campaign_id, tools = _fight_client(client_factory)
    tools.create_npc("Hesta Vane", YARD, "A quiet guide with a lantern of her own.")
    tools.hire_existing_npc("Hesta Vane", PC, 3, character={"class": "scrapper"})

    block = _statblock(client, campaign_id, "Hesta Vane")

    assert "Hireling" in block
    assert "A quiet guide with a lantern of her own." in block
    assert 'class="sheet-vitals"' in block
    assert 'id="statblock-tab-inventory"' in block
    assert 'class="inventory-pack"' in block


def test_a_bestiary_creature_links_its_entry_from_the_statblock(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id, tools = _fight_client(client_factory)
    tools.create_monster("Blink Dog", YARD)

    block = _statblock(client, campaign_id, "Blink Dog")

    assert "<dt>Attacks</dt>" in block
    assert "bite" in block
    assert "1d6" in block
    assert "Open the bestiary entry" in block
    assert 'data-view-link="compendium"' in block


def test_a_plain_npc_still_has_a_statblock_without_a_bestiary_entry(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _campaign_id(client_factory)
    _place_pc(client, campaign_id, "Glowcap Ring")

    block = _statblock(client, campaign_id, "Brin Gallowcap")

    assert "NPC" in block
    assert "<dt>Stats</dt>" in block
    assert "Resolve</a> 12" in block
    assert "Open the bestiary entry" not in block
    assert "statblock-tab-list" not in block
    assert "inventory-pack" not in block


def test_an_npcs_private_description_stays_out_of_the_statblock(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id, tools = _fight_client(client_factory)
    tools.create_monster("Brute", YARD, description="Hides the stolen key.", stats=FULL_STATS)
    tools.update_npc("Brute", attacks=[{"name": "Claw", "dice": "1d6"}])

    block = _statblock(client, campaign_id, "Brute")

    assert "Hides the stolen key." not in block


def test_an_npcs_gm_set_options_stay_out_of_the_statblock(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id, tools = _fight_client(client_factory)
    tools.create_npc("Brute", YARD, "A brute.", character={"physique": "Scrawny"})

    block = _statblock(client, campaign_id, "Brute")

    assert "Physique" not in block


def test_a_name_that_is_not_a_character_has_no_statblock(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id, _tools = _fight_client(client_factory)

    missing = client.get(f"/campaigns/{campaign_id}/statblock", params={"name": "Nobody"})
    location = client.get(f"/campaigns/{campaign_id}/statblock", params={"name": YARD})

    assert missing.status_code == 404
    assert location.status_code == 404


def test_another_account_cannot_open_the_statblock(
    client_factory: Callable[[], TestClient],
):
    _client, campaign_id, _tools = _fight_client(client_factory)
    stranger = signed_in_client(client_factory, email="stranger@example.com")

    response = stranger.get(f"/campaigns/{campaign_id}/statblock", params={"name": PC})

    assert response.status_code == 404
