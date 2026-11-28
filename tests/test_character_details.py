"""Changing a character's own details must reach every place that shows them.

A character sheet draws its name and pronouns on one line, the Characters page draws a card per
character, and the GM's orientation has its own pronoun line. Pronouns are stored once on the
character, so a change has to reach all three. A record kept for an NPC the player has met is a
snapshot of what the player knows; its pronouns follow the NPC so the card cannot disagree.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import CharacterFieldSet, load_state, record
from cygnusloom.services.views import world_state_text
from tests.factories import (
    campaign_ready_fast,
    character_named,
    db,
    open_campaign,
    place_pc,
    rules_for,
    tools_for,
)

PLACE = "Mossbell Hollow"


def _page(client: TestClient, campaign_id: int) -> str:
    return client.get(f"/campaigns/{campaign_id}").text


def _sheet_title(page: str, name: str = "Ada") -> str:
    name_at = page.index(f"<strong>{name}</strong>")
    start = page.rindex('class="sheet-title"', 0, name_at)
    return page[start : page.index("</div>", start)]


def _card(page: str, name: str) -> str:
    start = page.index(f'<h4><a href="#" class="statblock-name" data-statblock-name="{name}">')
    return page[start : page.index("</article>", start)]


def _gm_text(client: TestClient, campaign_id: int) -> str:
    state = open_campaign(client.app, campaign_id)
    return world_state_text(state, rules_for().campaign)


def test_the_gm_changes_a_player_characters_pronouns_everywhere(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = campaign_ready_fast(client_factory)
    tools = tools_for(client.app, campaign_id)

    result = tools.set_character_field("Ada", "pronouns", "they/them")

    assert result == {"character": "Ada", "field": "pronouns", "value": "they/them"}
    state = open_campaign(client.app, campaign_id)
    assert state.pc() is not None and state.pc().pronouns == "they/them"
    assert "pronouns" not in state.pc().fields

    page = _page(client, campaign_id)
    title = _sheet_title(page)
    assert "Pronouns: they/them." in title
    assert "Pronouns: she/her." not in title
    assert '<span class="muted">pronouns</span>' not in page
    assert "Pronouns: they/them" in _card(page, "Ada")
    assert "Pronouns: Ada, they/them." in _gm_text(client, campaign_id)


def test_a_hirelings_pronouns_change_on_its_sheet_and_card(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = campaign_ready_fast(client_factory)
    place_pc(client, campaign_id, PLACE)
    tools = tools_for(client.app, campaign_id)
    tools.hire_hireling("Wen", "Ada", 2, "A hired hand.", pronouns="he/him")

    tools.set_character_field("Wen", "Pronouns", "they/them")

    assert character_named(client.app, campaign_id, "Wen").pronouns == "they/them"
    page = _page(client, campaign_id)
    assert "Pronouns: they/them." in _sheet_title(page, "Wen")
    assert "Pronouns: they/them" in _card(page, "Wen")
    assert "Pronouns: Wen, they/them." in _gm_text(client, campaign_id)


def test_updating_an_npc_changes_its_pronouns_in_the_record_and_the_known_card(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = campaign_ready_fast(client_factory)
    place_pc(client, campaign_id, PLACE)
    tools = tools_for(client.app, campaign_id)
    tools.create_npc("Mara", PLACE, "A guide.", pronouns="he/him")

    tools.update_npc("Mara", pronouns="she/her")

    state = open_campaign(client.app, campaign_id)
    assert state.characters["mara"].pronouns == "she/her"
    assert state.known["mara"].pronouns == "she/her"
    page = _page(client, campaign_id)
    assert "Pronouns: she/her" in _card(page, "Mara")
    assert "Pronouns: Mara, she/her." in _gm_text(client, campaign_id)


def test_a_hirelings_manner_changes_but_not_its_sheet(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = campaign_ready_fast(client_factory)
    place_pc(client, campaign_id, PLACE)
    tools = tools_for(client.app, campaign_id)
    tools.hire_hireling("Wen", "Ada", 2, "A hired hand.")

    tools.update_npc("Wen", description="Watchful at the door.", pronouns="she/her")
    assert character_named(client.app, campaign_id, "Wen").description == "Watchful at the door."
    assert character_named(client.app, campaign_id, "Wen").pronouns == "she/her"

    with pytest.raises(InvalidInput, match="sheet belongs to its player"):
        tools.update_npc("Wen", armor=2)


@pytest.mark.parametrize(
    "field",
    [
        "name",
        "description",
        "summary",
        "personality",
        "accent",
        "quirks",
        "species",
        "location",
        "employer",
        "wage",
        "dead",
        "defeated",
        "retired",
        "out of play",
        "armor",
        "defense",
        "AC",
        "stats",
        "skills",
        "conditions",
        "current",
        "features",
    ],
)
def test_a_forced_field_cannot_shadow_a_built_in_character_detail(
    client_factory: Callable[[], TestClient], field: str
):
    client, campaign_id = campaign_ready_fast(client_factory)
    tools = tools_for(client.app, campaign_id)

    with pytest.raises(InvalidInput, match="is not a character field"):
        tools.set_character_field("Ada", field, "anything", force=True)

    assert field not in character_named(client.app, campaign_id, "Ada").fields


@pytest.mark.parametrize("field", ["Focus", "focus", "Resolve", "resolve"])
def test_a_forced_field_cannot_shadow_a_counter_or_stat(
    client_factory: Callable[[], TestClient], field: str
):
    # The fixture rule set tracks Focus as a counter and Resolve as a stat. A story-only label
    # with either name would draw a second, disagreeing value beside the one the sheet tracks.
    client, campaign_id = campaign_ready_fast(client_factory)
    tools = tools_for(client.app, campaign_id)

    with pytest.raises(InvalidInput, match="is not a character field"):
        tools.set_character_field("Ada", field, "anything", force=True)

    assert field not in character_named(client.app, campaign_id, "Ada").fields


def test_a_normal_character_field_still_sets_its_identity_chip(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = campaign_ready_fast(client_factory)
    tools = tools_for(client.app, campaign_id)

    result = tools.set_character_field("Ada", "appearance", "Tall, with a red scarf.")

    assert result == {"character": "Ada", "field": "appearance", "value": "Tall, with a red scarf."}
    assert character_named(client.app, campaign_id, "Ada").fields["appearance"] == (
        "Tall, with a red scarf."
    )
    assert "Tall, with a red scarf." in _page(client, campaign_id)


def test_a_defined_field_may_share_a_name_with_an_engine_detail(
    client_factory: Callable[[], TestClient],
):
    # Worlds Without Number gives the player a Personality field of their own. The engine also
    # stores an NPC's personality, but that does not make the player's field a shadow.
    from tests.test_wwn_advancement import NAME, _campaign

    app, campaign_id = _campaign(client_factory)
    tools = tools_for(app, campaign_id, rule_set="worldswithoutnumber")

    result = tools.set_character_field(NAME, "personality", "Dry and watchful.")

    assert result == {
        "character": NAME,
        "field": "personality",
        "value": "Dry and watchful.",
    }
    assert character_named(app, campaign_id, NAME).fields["personality"] == "Dry and watchful."

    # The rule set's skills are still the sheet's own, so a story-only label may not take one.
    with pytest.raises(InvalidInput, match="is not a character field"):
        tools.set_character_field(NAME, "Notice", "expert", force=True)


def test_an_old_forced_pronoun_field_folds_into_the_character(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = campaign_ready_fast(client_factory)
    place_pc(client, campaign_id, PLACE)
    tools = tools_for(client.app, campaign_id)
    tools.create_npc("Mara", PLACE, "A guide.", pronouns="he/him")
    with db(client.app) as session:
        record(
            session,
            campaign_id,
            CharacterFieldSet(name="Ada", field="Pronouns", label="Pronouns", value="they/them"),
        )
        record(
            session,
            campaign_id,
            CharacterFieldSet(name="Mara", field="pronouns", label="pronouns", value="she/her"),
        )
        session.commit()

    state = open_campaign(client.app, campaign_id)
    assert state.pc() is not None and state.pc().pronouns == "they/them"
    assert "Pronouns" not in state.pc().fields
    assert state.characters["mara"].pronouns == "she/her"
    assert state.known["mara"].pronouns == "she/her"

    page = _page(client, campaign_id)
    assert "Pronouns: they/them." in _sheet_title(page)
    assert '<span class="muted">pronouns</span>' not in page
    assert "Pronouns: she/her" in _card(page, "Mara")
    assert "Pronouns: Ada, they/them." in _gm_text(client, campaign_id)


def test_pronouns_can_be_cleared_everywhere(client_factory: Callable[[], TestClient]):
    client, campaign_id = campaign_ready_fast(client_factory)
    tools = tools_for(client.app, campaign_id)

    result = tools.set_character_field("Ada", "pronouns", "")

    assert result == {"character": "Ada", "field": "pronouns", "value": ""}
    state = open_campaign(client.app, campaign_id)
    assert state.pc() is not None and state.pc().pronouns is None
    page = _page(client, campaign_id)
    assert "Pronouns:" not in _sheet_title(page)
    assert "Pronouns: she/her" not in _card(page, "Ada")
    assert "Pronouns: Ada" not in _gm_text(client, campaign_id)


def test_a_recorded_pronoun_change_reloads_with_the_new_value(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id = campaign_ready_fast(client_factory)
    tools = tools_for(client.app, campaign_id)
    tools.set_character_field("Ada", "pronouns", "xe/xem")

    with db(client.app) as session:
        state = load_state(session, campaign_id)
    assert state.pc() is not None and state.pc().pronouns == "xe/xem"
    assert "Pronouns: Ada, xe/xem." in _gm_text(client, campaign_id)
