"""Actor icons: the map tokens, the encounter roster, and the location list."""

from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient

from cygnusloom.services.events import Threat
from cygnusloom.services.state import (
    TOKEN_ICON_GROUP,
    TOKEN_ICON_HIRELING,
    TOKEN_ICON_MONSTER,
    TOKEN_ICON_NEUTRAL,
    TOKEN_ICON_NPC,
    TOKEN_ICON_PC,
    Character,
    token_icon,
)
from cygnusloom.web.icons import icon_path, token_icon_path
from tests.factories import handle_of
from tests.test_encounters import _call, _encounter_with, _place
from tests.test_local_maps import MAP, TOWN, _campaign_id, _create_local_map, _place_pc


def _actor(kind: str = "npc", **values: object) -> Character:
    return Character(
        kind=kind,
        name="Someone",
        location=None,
        description="",
        personality="",
        accent="",
        quirks=[],
        **values,
    )


def test_actor_icons_follow_the_actor_kind():
    assert token_icon(_actor("pc")) == TOKEN_ICON_PC
    assert token_icon(_actor("pc", hireling=True)) == TOKEN_ICON_HIRELING
    assert token_icon(_actor(large_group=True)) == TOKEN_ICON_GROUP
    assert token_icon(_actor(creature="Goblin")) == TOKEN_ICON_MONSTER
    assert token_icon(_actor()) == TOKEN_ICON_NPC
    assert (
        token_icon(Threat(id=1, name="Tide", kind="horde", definition="horde", magnitude=2))
        == TOKEN_ICON_GROUP
    )
    assert (
        token_icon(Threat(id=2, name="Wolf", kind="monster", definition="walker"))
        == TOKEN_ICON_MONSTER
    )


def test_a_token_without_an_icon_falls_back_to_neutral():
    assert token_icon_path(None) == icon_path(TOKEN_ICON_NEUTRAL)


def test_the_local_map_board_and_roster_show_actor_icons(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _campaign_id(client_factory)
    _place_pc(client, campaign_id, TOWN)
    _create_local_map(client, campaign_id)
    _call(
        client.app,
        campaign_id,
        "create_npc",
        {"name": "Pip", "location": handle_of(client.app, campaign_id, TOWN), "description": "A scruffy courier."},
    )
    for name, column, row in (("Ada", 5, 5), ("Pip", 2, 1), ("Wooden Crate", 6, 3)):
        _call(
            client.app,
            campaign_id,
            "place_map_token",
            {"map": handle_of(client.app, campaign_id, MAP), "name": name, "column": column, "row": row},
        )

    page = client.get(f"/campaigns/{campaign_id}").text

    # Three tokens on the board, the actors in the scene bar, and the same actors again in the
    # location dialog's roster and details list.
    assert page.count('class="map-token-icon"') == 3
    # The short label is a caption under the icon's base, so the figure stays uncovered.
    assert page.count('class="map-token-base"><img class="map-token-icon"') == 3
    assert page.count('</span><span class="map-token-label"') == 3
    scene = page[page.index('class="scene-bar') : page.index('class="chat"')]
    assert f'src="{icon_path(TOKEN_ICON_PC)}"' in scene
    assert f'src="{icon_path(TOKEN_ICON_NPC)}"' in scene
    location = client.get(f"/campaigns/{campaign_id}/location").text
    assert location.count('class="actor-icon"') >= 3
    for icon in (TOKEN_ICON_PC, TOKEN_ICON_NPC, TOKEN_ICON_NEUTRAL):
        assert f'src="{icon_path(icon)}"' in location
    party = location[location.index('aria-label="Party on the map"') :]
    party = party[: party.index("</ul>")]
    assert f'src="{icon_path(TOKEN_ICON_PC)}"' in party
    alive = location[location.index('aria-label="Living characters on the map"') :]
    alive = alive[: alive.index("</ul>")]
    assert f'src="{icon_path(TOKEN_ICON_NPC)}"' in alive
    props = location[location.index('aria-label="Props on the map"') :]
    props = props[: props.index("</ul>")]
    assert f'src="{icon_path(TOKEN_ICON_NEUTRAL)}"' in props
    details = location[location.index('class="location-details"') :]
    details = details[: details.index('class="location-roster"')]
    assert f'src="{icon_path(TOKEN_ICON_PC)}"' in details
    assert f'src="{icon_path(TOKEN_ICON_NPC)}"' in details


def test_the_encounter_board_and_roster_show_actor_icons(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = _encounter_with(client_factory, columns=10, rows=10)
    _place(client.app, campaign_id, "Ada", 2, 3, grid=None)

    page = client.get(f"/campaigns/{campaign_id}").text

    assert page.count('class="map-token-icon"') == 1
    scene = page[page.index('class="scene-bar') : page.index('class="chat"')]
    for icon in (TOKEN_ICON_PC, TOKEN_ICON_NPC):
        assert f'src="{icon_path(icon)}"' in scene
    location = client.get(f"/campaigns/{campaign_id}/location").text
    assert location.count('class="actor-icon"') >= 2
    roster = location[location.index('aria-label="Turn order"') :]
    roster = roster[: roster.index("</ul>")]
    for icon in (TOKEN_ICON_PC, TOKEN_ICON_NPC):
        assert f'src="{icon_path(icon)}"' in roster
