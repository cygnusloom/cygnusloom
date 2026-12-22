"""The quick-action strip above the message box: what it offers, and when it shows."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.content.definitions import ContentError
from cygnusloom.content.icons import icon_registry
from cygnusloom.content.library import ContentLibrary
from cygnusloom.services.events import (
    MAX_PINNED_ACTIONS,
    MAX_QUICK_ACTIONS,
    PC_KIND,
    Character,
    EncounterTurnBegun,
    QuickActionPinned,
    QuickActionUsed,
    load_state,
    record,
)
from cygnusloom.services.quick_actions import short_label
from cygnusloom.services.quick_icons import _KEYWORD_ICONS, feature_icon, keyword_icon
from cygnusloom.services.state import Item
from cygnusloom.services.views import (
    CharacterSheetView,
    QuickAction,
    QuickActionContext,
    SceneView,
    _quick_actions,
)
from tests.conftest import csrf_token

from .factories import tools_for
from .support import content_tree
from .test_dnd_srd_play import _campaign, _fight
from .test_export_import import _export, _import, _imported_id
from .test_multiplayer import _joined_campaign

FIGHTER = "Rook"
HIRELING = "Hesta"


def _character(**overrides: object) -> Character:
    fields: dict[str, object] = {
        "kind": PC_KIND,
        "name": FIGHTER,
        "location": "Cave",
        "description": "A fighter.",
        "personality": "",
        "accent": "",
        "quirks": [],
        "stats": {"str": 15, "dex": 14, "con": 13, "int": 12, "wis": 10, "cha": 8},
    }
    fields.update(overrides)
    return Character(**fields)  # type: ignore[arg-type]


def _dnd() -> tuple[object, QuickActionContext]:
    rule_set = ContentLibrary.load().rule_sets["dnd-srd-2024"]
    return rule_set.character, QuickActionContext(
        rules=rule_set.quick_actions,
        unarmed=rule_set.combat is not None,
        prepared_magic=rule_set.capabilities.magic == "prepared",
    )


def _ids(actions: tuple[QuickAction, ...]) -> list[str]:
    return [action.id for action in actions]


def test_short_labels_fit_under_the_icons() -> None:
    assert short_label("Fireball") == "FIR"
    assert short_label("Longsword") == "LON"
    assert short_label("Say") == "SAY"
    assert short_label("Cure Wounds") == "CW"
    assert short_label("Lay On Hands") == "LOH"
    assert short_label("Potion of Healing") == "PH"
    assert short_label("Wand of Magic Missiles") == "WMM"
    assert short_label("Hunter's Mark") == "HM"
    assert short_label("The") == "THE"
    assert short_label("  ") == "?"


@pytest.mark.parametrize(
    ("name", "icon"),
    [
        ("Fireball", "fire"),
        ("Magic Missile", "force"),
        ("Cure Wounds", "heal"),
        ("Goodberry", "tree"),
        ("Extra Attack", "weapon"),
        ("Prestidigitation", None),
    ],
)
def test_a_features_name_picks_a_distinct_icon(name: str, icon: str | None) -> None:
    assert keyword_icon(name) == icon


def test_every_keyword_icon_is_registered() -> None:
    registry = icon_registry()
    assert {icon for icon, _ in _KEYWORD_ICONS} <= set(registry)


def test_the_strip_uses_the_spell_name_before_its_school_for_icons() -> None:
    spec, context = _dnd()
    character = _character(
        features={
            "spell-fireball": 1,
            "spell-sacred-flame": 1,
            "spell-cure-wounds": 1,
            "spell-shield": 1,
            "spell-animate-dead": 1,
            "spell-misty-step": 1,
            "spell-antimagic-field": 1,
            "spell-prestidigitation": 1,
            "spell-wish": 1,
        }
    )

    actions = _quick_actions(spec, character, context)  # type: ignore[arg-type]
    by_id = {action.id: action for action in actions}

    assert by_id["spell:spell-fireball"].icon == "fire"
    assert by_id["spell:spell-sacred-flame"].icon == "radiant"
    assert by_id["spell:spell-cure-wounds"].icon == "heal"
    assert by_id["spell:spell-shield"].icon == "shield"
    assert by_id["spell:spell-animate-dead"].icon == "skull"
    assert by_id["spell:spell-misty-step"].icon == "portal"
    # A name with no keyword falls back to the rule set's school icon.
    assert by_id["spell:spell-antimagic-field"].icon == "shield"
    assert by_id["spell:spell-prestidigitation"].icon == "anvil"
    assert by_id["spell:spell-wish"].icon == "portal"


def test_a_features_own_icon_wins_over_its_name_and_tag() -> None:
    own = SimpleNamespace(name="Fireball", icon="book", tag="evocation")
    named = SimpleNamespace(name="Fireball", icon=None, tag="evocation")
    tagged = SimpleNamespace(name="Antimagic Field", icon=None, tag="abjuration")
    bare = SimpleNamespace(name="Antimagic Field", icon=None, tag=None)

    tag_icons = {"abjuration": "shield", "evocation": "force"}
    assert feature_icon(own, tag_icons, "rune-circle") == "book"  # type: ignore[arg-type]
    assert feature_icon(named, tag_icons, "rune-circle") == "fire"  # type: ignore[arg-type]
    assert feature_icon(tagged, tag_icons, "rune-circle") == "shield"  # type: ignore[arg-type]
    assert feature_icon(bare, tag_icons, "rune-circle") == "rune-circle"  # type: ignore[arg-type]


def test_the_strip_offers_weapons_unarmed_spells_abilities_items_and_say() -> None:
    spec, context = _dnd()
    character = _character(
        features={
            "class-fighter-second-wind": 1,
            "feat-alert": 1,
            "spell-magic-missile": 1,
            "spell-fire-bolt": 1,
            "spell-fireball": 1,
        },
        items=[
            Item("Longsword", "normal", 1, damage="1d8"),
            Item("Potion of Healing", "tiny", 1, uses=1, max_uses=1),
        ],
        marks={"prepared": ["spell-magic-missile"]},
    )

    actions = _quick_actions(spec, character, context)  # type: ignore[arg-type]
    ids = _ids(actions)
    by_id = {action.id: action for action in actions}

    assert ids[0] == "weapon:longsword"
    assert ids[1] == "unarmed"
    assert ids[-1] == "say"
    assert "spell:spell-magic-missile" in ids
    # Cantrips are always usable, and an unprepared leveled spell is not.
    assert "spell:spell-fire-bolt" in ids
    assert "spell:spell-fireball" not in ids
    # Second Wind spends a resource, so it is an ability; Alert is passive.
    assert "ability:class-fighter-second-wind" in ids
    assert "ability:feat-alert" not in ids
    assert "item:potion of healing" in ids
    assert by_id["weapon:longsword"].text == "I attack with my Longsword "
    assert by_id["unarmed"].label == "Fists"
    assert by_id["spell:spell-magic-missile"].text == "I cast Magic Missile "
    assert by_id["ability:class-fighter-second-wind"].text == "I use Second Wind "
    assert by_id["item:potion of healing"].text == "I use Potion of Healing "
    assert by_id["say"].text == '""'
    assert by_id["say"].caret == -1
    assert by_id["weapon:longsword"].short == "LON"
    assert by_id["spell:spell-magic-missile"].short == "MM"
    assert by_id["item:potion of healing"].short == "PH"
    assert by_id["say"].short == "SAY"
    assert all(action.icon for action in actions)


def test_the_strip_orders_by_recent_use_from_the_campaign() -> None:
    spec, context = _dnd()
    character = _character(
        items=[Item("Longsword", "normal", 1, damage="1d8")],
        quick_actions=["say", "weapon:longsword", "ability:gone"],
    )

    actions = _quick_actions(spec, character, context)  # type: ignore[arg-type]
    ids = _ids(actions)
    by_id = {action.id: action for action in actions}

    assert ids[:2] == ["say", "weapon:longsword"]
    # A stale id from an action the character no longer has is ignored.
    assert ids[2] == "unarmed"
    # The rule set's default order is kept for the dialog's default sort.
    assert by_id["weapon:longsword"].order == 0
    assert by_id["say"].order == len(actions) - 1


def test_a_prepared_caster_with_an_empty_list_keeps_only_cantrips() -> None:
    spec, context = _dnd()
    character = _character(
        features={"spell-magic-missile": 1, "spell-fire-bolt": 1},
        marks={"prepared": []},
    )

    ids = _ids(_quick_actions(spec, character, context))  # type: ignore[arg-type]

    assert "spell:spell-fire-bolt" in ids
    assert "spell:spell-magic-missile" not in ids


def test_a_sheet_with_no_prepared_mark_keeps_every_known_spell() -> None:
    spec, context = _dnd()
    character = _character(features={"spell-magic-missile": 1}, marks={})

    ids = _ids(_quick_actions(spec, character, context))  # type: ignore[arg-type]

    assert "spell:spell-magic-missile" in ids


def test_a_rule_set_without_combat_has_no_unarmed_action() -> None:
    rule_set = ContentLibrary.load().rule_sets["academia-arcana"]
    context = QuickActionContext(
        rules=rule_set.quick_actions,
        unarmed=rule_set.combat is not None,
        prepared_magic=rule_set.capabilities.magic == "prepared",
    )
    character = _character(
        features={
            "light-step": 1,
            "tidy-room": 1,
            "fold-space": 1,
            "sealed-letter": 1,
            "steady-breath": 1,
            "crowd-of-one": 1,
            "candle-call": 1,
            "open-the-deep": 1,
        },
        items=[Item("Healing Draught", "tiny", 1, uses=1, max_uses=1)],
    )

    actions = _quick_actions(rule_set.character, character, context)
    ids = _ids(actions)
    by_id = {action.id: action for action in actions}

    assert "unarmed" not in ids
    assert "spell:light-step" in ids
    assert "item:healing draught" in ids
    assert ids[-1] == "say"
    # Arcana's subjects choose the icon when the spell's name does not.
    assert by_id["spell:light-step"].icon == "radiant"
    assert by_id["spell:tidy-room"].icon == "mind"
    assert by_id["spell:fold-space"].icon == "anvil"
    assert by_id["spell:sealed-letter"].icon == "shield"
    assert by_id["spell:steady-breath"].icon == "heal"
    assert by_id["spell:crowd-of-one"].icon == "mask"
    assert by_id["spell:candle-call"].icon == "elemental"
    assert by_id["spell:open-the-deep"].icon == "shadow"


def test_a_wwn_art_is_an_ability_from_the_rulesets_tag_config() -> None:
    rule_set = ContentLibrary.load().rule_sets["worldswithoutnumber"]
    context = QuickActionContext(
        rules=rule_set.quick_actions,
        unarmed=rule_set.combat is not None,
        prepared_magic=rule_set.capabilities.magic == "prepared",
    )
    character = _character(features={"art_inexorable_effect": 1})

    actions = _quick_actions(rule_set.character, character, context)
    ids = _ids(actions)
    by_id = {action.id: action for action in actions}

    assert "ability:art_inexorable_effect" in ids
    # A high art with no telling name falls back to the rule set's tradition icon.
    assert by_id["ability:art_inexorable_effect"].icon == "rune-circle"


def test_a_hordes_weapon_is_an_attack_from_its_catalogue_harm() -> None:
    rule_set = ContentLibrary.load().rule_sets["hordes"]
    context = QuickActionContext(
        rules=rule_set.quick_actions,
        unarmed=rule_set.combat is not None,
        prepared_magic=False,
    )
    character = _character(
        features={"radio-operation": 1},
        items=[Item("Rifle", "normal", 1)],
    )

    actions = _quick_actions(rule_set.character, character, context)
    by_id = {action.id: action for action in actions}

    assert by_id["weapon:rifle"].text == "I attack with my Rifle "
    # Hordes names its knowledge traits as abilities even though they are passive.
    assert by_id["ability:radio-operation"].text == "I use Radio Operation "
    # A feature's own icon still beats the one its knowledge tag would give it.
    assert by_id["ability:radio-operation"].icon == "bell"


def test_a_broken_weapon_is_not_offered() -> None:
    spec, context = _dnd()
    character = _character(items=[Item("Longsword", "normal", 1, damage="1d8", condition="broken")])

    ids = _ids(_quick_actions(spec, character, context))  # type: ignore[arg-type]

    assert "weapon:longsword" not in ids
    assert "unarmed" in ids


def test_the_strip_follows_the_hireling_taking_its_turn() -> None:
    pc_action = QuickAction(id="say", label="Say", text='""', icon="speech", caret=-1)
    hireling_action = QuickAction(
        id="weapon:dagger", label="Dagger", text="I attack with my Dagger ", icon="dagger"
    )
    pc = CharacterSheetView(
        name=FIGHTER, pronouns="", description="", sheet=[], quick_actions=(pc_action,)
    )
    hireling = CharacterSheetView(
        name=HIRELING, pronouns="", description="", sheet=[], quick_actions=(hireling_action,)
    )
    scene = SceneView(
        pc=None,
        location=None,
        npcs=[],
        sheet=[],
        pc_sheet=pc,
        hireling_sheets=(hireling,),
        acting_hireling=HIRELING,
    )

    assert scene.action_sheet is hireling
    assert replace(scene, acting_hireling="").action_sheet is pc


def test_the_strip_has_no_sheet_between_turns_or_for_an_npc() -> None:
    pc_action = QuickAction(id="say", label="Say", text='""', icon="speech", caret=-1)
    pc = CharacterSheetView(
        name=FIGHTER, pronouns="", description="", sheet=[], quick_actions=(pc_action,)
    )
    scene = SceneView(
        pc=None,
        location=None,
        npcs=[],
        sheet=[],
        pc_sheet=pc,
        in_encounter=True,
    )

    assert scene.action_sheet is None
    assert replace(scene, encounter_acting="Foe").action_sheet is None
    assert replace(scene, encounter_acting=FIGHTER).action_sheet is pc


def test_a_rule_set_can_reword_the_strip_and_name_passive_abilities(tmp_path) -> None:
    tree = content_tree(
        tmp_path,
        rule_set={
            "quick_actions": {
                "attack": "I swing my {name} ",
                "ability_tags": ["art"],
                "ability_types": ["trait"],
                "tag_icons": {"art": "anvil"},
            }
        },
        definitions=[
            {
                "type": "feature",
                "id": "art-blade",
                "name": "Art of the Blade",
                "feature_type": "trait",
                "tag": "art",
                "description": "A test art.",
            }
        ],
    )

    rule_set = ContentLibrary.load(tree).rule_sets["testset"]

    assert rule_set.quick_actions.attack == "I swing my {name} "
    assert rule_set.quick_actions.unarmed == "I attack with my fists "
    assert rule_set.quick_actions.ability_tags == ("art",)
    assert rule_set.quick_actions.ability_types == ("trait",)
    assert rule_set.quick_actions.tag_icons == {"art": "anvil"}


def test_a_quick_action_phrase_must_use_the_name_placeholder(tmp_path) -> None:
    tree = content_tree(
        tmp_path,
        rule_set={"quick_actions": {"spell": "I cast {spell} "}},
    )

    with pytest.raises(ContentError, match=r"\{name\}"):
        ContentLibrary.load(tree)


def test_a_quick_action_block_refuses_an_unknown_key(tmp_path) -> None:
    tree = content_tree(
        tmp_path,
        rule_set={"quick_actions": {"shout": "I shout {name} "}},
    )

    with pytest.raises(ContentError, match="shout"):
        ContentLibrary.load(tree)


def test_a_quick_action_block_refuses_an_unknown_ability_type(tmp_path) -> None:
    tree = content_tree(
        tmp_path,
        rule_set={"quick_actions": {"ability_types": ["spellbook"]}},
    )

    with pytest.raises(ContentError, match="unknown feature types"):
        ContentLibrary.load(tree)


def test_a_quick_action_block_refuses_an_unknown_ability_tag(tmp_path) -> None:
    tree = content_tree(
        tmp_path,
        rule_set={"quick_actions": {"ability_tags": ["nowhere"]}},
    )

    with pytest.raises(ContentError, match="unknown feature tags"):
        ContentLibrary.load(tree)


def test_a_quick_action_block_refuses_tag_icons_for_an_unknown_tag(tmp_path) -> None:
    tree = content_tree(
        tmp_path,
        rule_set={"quick_actions": {"tag_icons": {"nowhere": "anvil"}}},
    )

    with pytest.raises(ContentError, match="tag_icons names unknown feature tags"):
        ContentLibrary.load(tree)


def test_a_quick_action_block_refuses_tag_icons_that_are_not_a_mapping(tmp_path) -> None:
    tree = content_tree(
        tmp_path,
        rule_set={"quick_actions": {"tag_icons": ["anvil"]}},
    )

    with pytest.raises(ContentError, match="map tags to icon ids"):
        ContentLibrary.load(tree)


def _console(page: str) -> str:
    return page.partition('class="play-console"')[2].partition('class="composer"')[0]


def _hotbar(console: str) -> str:
    return console.partition('aria-label="Pinned actions"')[2].partition('class="palette-trigger"')[0]


def test_the_campaign_page_shows_the_action_palette_and_hotbar_for_the_pc(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    tools_for(client.app, campaign_id, rule_set="dnd-srd-2024").give_item(FIGHTER, "Longsword")

    page = client.get(f"/campaigns/{campaign_id}").text
    console = _console(page)

    assert "data-action-console" in console
    assert "data-action-palette" in console
    assert "data-action-search" in console
    assert 'data-quick-actions' in console
    assert 'data-hotbar role="group"' in console
    assert f'data-character="{FIGHTER}"' in console
    assert f'data-quick-action-url="/campaigns/{campaign_id}/quick-action"' in console
    assert 'data-quick-id="weapon:longsword"' in console
    assert 'data-quick-label="Longsword"' in console
    assert 'data-quick-text="I attack with my Longsword "' in console
    assert 'data-quick-id="unarmed"' in console
    assert 'data-quick-id="say"' in console
    assert 'data-quick-caret="-1"' in console
    # Each palette row has its own pin toggle and a template for the hotbar copy.
    assert 'data-pin-action data-action-id="weapon:longsword"' in console
    assert 'data-hotbar-template="weapon:longsword"' in console
    assert '<span class="action-pill-label">Longsword</span>' in console
    assert 'Pin an action to keep it here.' in console
    # The old actions dialog and icon-only strip are gone.
    assert 'id="dialog-quick-actions"' not in page
    assert 'class="quick-actions-row"' not in page
    assert 'data-quick-sort' not in page


def test_the_action_bar_opens_the_acting_inventory_in_a_popup(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    tools_for(client.app, campaign_id, rule_set="dnd-srd-2024").give_item(FIGHTER, "Longsword")

    page = client.get(f"/campaigns/{campaign_id}").text
    console = _console(page)

    assert 'class="palette-trigger inventory-trigger"' in console
    assert 'data-action-inventory-toggle' in console
    assert f'data-action-inventory-name="{FIGHTER}"' in console
    assert 'aria-controls="dialog-action-inventory"' in console
    popup = console.partition("template data-action-inventory-template")[2].partition(
        "</template>"
    )[0]
    assert 'class="inventory-pack"' in popup
    assert "Longsword" in popup
    assert 'id="dialog-action-inventory"' in page
    assert 'data-action-inventory-body' in page
    assert 'id="dialog-more-resources"' in page
    assert 'data-more-resources-body' in page


def test_a_quick_action_tap_is_stored_on_the_campaign(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    token = csrf_token(client, f"/campaigns/{campaign_id}")
    url = f"/campaigns/{campaign_id}/quick-action"

    first = client.post(
        url,
        data={"csrf_token": token, "character": FIGHTER, "action": "say"},
    )
    assert first.status_code == 200, first.text
    assert first.json() == {"character": FIGHTER, "action": "say", "recorded": True}

    # Tapping the action that already leads records nothing.
    again = client.post(
        url,
        data={"csrf_token": token, "character": FIGHTER, "action": "say"},
    )
    assert again.json()["recorded"] is False

    second = client.post(
        url,
        data={"csrf_token": token, "character": FIGHTER, "action": "unarmed"},
    )
    assert second.json()["recorded"] is True
    with Session(client.app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert state.characters[FIGHTER.casefold()].quick_actions == ["unarmed", "say"]

    page = client.get(f"/campaigns/{campaign_id}").text
    console = _console(page)
    ids = list(dict.fromkeys(re.findall(r'data-quick-id="([^"]+)"', console)))
    # The palette groups actions by kind; recent use leads within the weapons group and Say
    # remains the last group.
    assert ids[0] == "unarmed"
    assert ids[-1] == "say"


def test_the_quick_action_order_survives_export_and_import(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    token = csrf_token(client, f"/campaigns/{campaign_id}")
    url = f"/campaigns/{campaign_id}/quick-action"
    for action in ("say", "unarmed"):
        client.post(
            url,
            data={"csrf_token": token, "character": FIGHTER, "action": action},
        )

    imported_id = _imported_id(_import(client, _export(client, campaign_id).content))
    with Session(client.app.state.engine) as session:
        state = load_state(session, imported_id)

    assert state.characters[FIGHTER.casefold()].quick_actions == ["unarmed", "say"]


def test_a_quick_action_tap_must_name_a_character_the_player_controls(
    client_factory: Callable[[], TestClient],
) -> None:
    _owner, guest, campaign_id, _invite = _joined_campaign(client_factory)
    token = csrf_token(guest, f"/campaigns/{campaign_id}")
    url = f"/campaigns/{campaign_id}/quick-action"

    refused = guest.post(
        url,
        data={"csrf_token": token, "character": "Ada", "action": "say"},
    )
    assert refused.status_code == 400
    assert "not yours to act for" in refused.text

    unknown = guest.post(
        url,
        data={"csrf_token": token, "character": "Nobody", "action": "say"},
    )
    assert unknown.status_code == 400
    assert "not a player character" in unknown.text

    own = guest.post(
        url,
        data={"csrf_token": token, "character": "Brenna", "action": "say"},
    )
    assert own.status_code == 200


def test_quick_action_orders_are_kept_per_character(
    client_factory: Callable[[], TestClient],
) -> None:
    owner, guest, campaign_id, _invite = _joined_campaign(client_factory)
    url = f"/campaigns/{campaign_id}/quick-action"
    for client, character, action in (
        (owner, "Ada", "say"),
        (guest, "Brenna", "unarmed"),
    ):
        response = client.post(
            url,
            data={
                "csrf_token": csrf_token(client, f"/campaigns/{campaign_id}"),
                "character": character,
                "action": action,
            },
        )
        assert response.status_code == 200

    with Session(owner.app.state.engine) as session:
        state = load_state(session, campaign_id)

    assert state.characters["ada"].quick_actions == ["say"]
    assert state.characters["brenna"].quick_actions == ["unarmed"]


def test_the_character_keeps_only_the_newest_quick_actions(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx = _campaign(client_factory)
    with Session(app.state.engine) as session:
        for index in range(MAX_QUICK_ACTIONS + 1):
            record(
                session,
                campaign_id,
                QuickActionUsed(name=FIGHTER, action=f"action-{index}"),
            )
        session.commit()
        state = load_state(session, campaign_id)

    stored = state.characters[FIGHTER.casefold()].quick_actions
    assert len(stored) == MAX_QUICK_ACTIONS
    assert stored[0] == f"action-{MAX_QUICK_ACTIONS}"
    assert "action-0" not in stored


def test_the_action_console_is_hidden_while_an_npc_takes_its_turn(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "data-quick-actions" in page

    _fight(client, campaign_id)
    with Session(app.state.engine) as session:
        record(session, campaign_id, EncounterTurnBegun(name="Foe"))
        session.commit()

    page = client.get(f"/campaigns/{campaign_id}").text

    assert "data-quick-actions" not in page
    assert 'class="play-console"' not in page


def test_a_quick_action_can_be_pinned_and_unpinned(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    tools_for(client.app, campaign_id, rule_set="dnd-srd-2024").give_item(FIGHTER, "Longsword")
    token = csrf_token(client, f"/campaigns/{campaign_id}")
    url = f"/campaigns/{campaign_id}/quick-action"

    pinned = client.post(
        url,
        data={
            "csrf_token": token,
            "character": FIGHTER,
            "action": "weapon:longsword",
            "pinned": "1",
        },
    )
    assert pinned.status_code == 200, pinned.text
    assert pinned.json() == {
        "character": FIGHTER,
        "action": "weapon:longsword",
        "pinned": True,
        "recorded": True,
    }
    again = client.post(
        url,
        data={
            "csrf_token": token,
            "character": FIGHTER,
            "action": "weapon:longsword",
            "pinned": "1",
        },
    )
    assert again.json()["recorded"] is False

    with Session(client.app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert state.characters[FIGHTER.casefold()].pinned_actions == ["weapon:longsword"]

    page = client.get(f"/campaigns/{campaign_id}").text
    hotbar = _hotbar(_console(page))
    assert 'data-hotbar-action="weapon:longsword"' in hotbar
    assert "data-hotbar-empty hidden" in hotbar

    unpinned = client.post(
        url,
        data={
            "csrf_token": token,
            "character": FIGHTER,
            "action": "weapon:longsword",
            "pinned": "0",
        },
    )
    assert unpinned.json() == {
        "character": FIGHTER,
        "action": "weapon:longsword",
        "pinned": False,
        "recorded": True,
    }
    with Session(client.app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert state.characters[FIGHTER.casefold()].pinned_actions == []

    page = client.get(f"/campaigns/{campaign_id}").text
    hotbar = _hotbar(_console(page))
    assert "data-hotbar-action" not in hotbar
    assert "data-hotbar-empty hidden" not in hotbar


def test_pinned_actions_keep_the_order_they_were_pinned(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    token = csrf_token(client, f"/campaigns/{campaign_id}")
    url = f"/campaigns/{campaign_id}/quick-action"
    for action in ("say", "unarmed"):
        response = client.post(
            url,
            data={
                "csrf_token": token,
                "character": FIGHTER,
                "action": action,
                "pinned": "1",
            },
        )
        assert response.status_code == 200

    with Session(client.app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert state.characters[FIGHTER.casefold()].pinned_actions == ["say", "unarmed"]

    hotbar = _hotbar(_console(client.get(f"/campaigns/{campaign_id}").text))
    assert hotbar.index('data-hotbar-action="say"') < hotbar.index(
        'data-hotbar-action="unarmed"'
    )


def test_pinned_actions_survive_export_and_import(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    token = csrf_token(client, f"/campaigns/{campaign_id}")
    url = f"/campaigns/{campaign_id}/quick-action"
    for action in ("say", "unarmed"):
        client.post(
            url,
            data={
                "csrf_token": token,
                "character": FIGHTER,
                "action": action,
                "pinned": "1",
            },
        )

    imported_id = _imported_id(_import(client, _export(client, campaign_id).content))
    with Session(client.app.state.engine) as session:
        state = load_state(session, imported_id)

    assert state.characters[FIGHTER.casefold()].pinned_actions == ["say", "unarmed"]


def test_a_quick_action_pin_must_name_a_character_the_player_controls(
    client_factory: Callable[[], TestClient],
) -> None:
    _owner, guest, campaign_id, _invite = _joined_campaign(client_factory)
    token = csrf_token(guest, f"/campaigns/{campaign_id}")
    url = f"/campaigns/{campaign_id}/quick-action"

    refused = guest.post(
        url,
        data={"csrf_token": token, "character": "Ada", "action": "say", "pinned": "1"},
    )
    assert refused.status_code == 400
    assert "not yours to act for" in refused.text

    own = guest.post(
        url,
        data={"csrf_token": token, "character": "Brenna", "action": "say", "pinned": "1"},
    )
    assert own.status_code == 200
    assert own.json()["pinned"] is True


def test_a_character_keeps_only_the_newest_pinned_actions(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx = _campaign(client_factory)
    with Session(app.state.engine) as session:
        for index in range(MAX_PINNED_ACTIONS + 1):
            record(
                session,
                campaign_id,
                QuickActionPinned(name=FIGHTER, action=f"action-{index}"),
            )
        session.commit()
        state = load_state(session, campaign_id)

    stored = state.characters[FIGHTER.casefold()].pinned_actions
    assert len(stored) == MAX_PINNED_ACTIONS
    assert stored[-1] == f"action-{MAX_PINNED_ACTIONS}"
    assert "action-0" not in stored
