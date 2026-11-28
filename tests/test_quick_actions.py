"""The quick-action strip above the message box: what it offers, and when it shows."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.content.definitions import ContentError
from cygnusloom.content.library import ContentLibrary
from cygnusloom.services.events import PC_KIND, Character, EncounterTurnBegun, record
from cygnusloom.services.state import Item
from cygnusloom.services.views import (
    CharacterSheetView,
    QuickAction,
    QuickActionContext,
    SceneView,
    _quick_actions,
)

from .factories import tools_for
from .support import content_tree
from .test_dnd_srd_play import _campaign, _fight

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
    assert all(action.icon for action in actions)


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
        features={"light-step": 1},
        items=[Item("Healing Draught", "tiny", 1, uses=1, max_uses=1)],
    )

    ids = _ids(_quick_actions(rule_set.character, character, context))

    assert "unarmed" not in ids
    assert "spell:light-step" in ids
    assert "item:healing draught" in ids
    assert ids[-1] == "say"


def test_a_wwn_art_is_an_ability_from_the_rulesets_tag_config() -> None:
    rule_set = ContentLibrary.load().rule_sets["worldswithoutnumber"]
    context = QuickActionContext(
        rules=rule_set.quick_actions,
        unarmed=rule_set.combat is not None,
        prepared_magic=rule_set.capabilities.magic == "prepared",
    )
    character = _character(features={"art_inexorable_effect": 1})

    ids = _ids(_quick_actions(rule_set.character, character, context))

    assert "ability:art_inexorable_effect" in ids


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


def test_the_campaign_page_carries_the_strip_with_its_phrases(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _ctx = _campaign(client_factory)
    tools_for(client.app, campaign_id, rule_set="dnd-srd-2024").give_item(FIGHTER, "Longsword")

    page = client.get(f"/campaigns/{campaign_id}").text
    strip = page.partition('class="quick-actions-row"')[2].partition('class="composer"')[0]

    assert 'class="quick-actions"' in strip
    assert "data-quick-actions" in strip
    assert f'data-character="{FIGHTER}"' in strip
    assert 'data-quick-id="weapon:longsword"' in strip
    assert 'data-quick-label="Longsword"' in strip
    assert 'aria-label="Longsword"' in strip
    assert 'data-quick-text="I attack with my Longsword "' in strip
    assert 'data-quick-id="unarmed"' in strip
    assert 'data-quick-id="say"' in strip
    assert 'data-quick-caret="-1"' in strip
    # The strip is icons only; the labels live in the dialog it opens.
    assert '<span class="quick-action-label"' not in page
    assert 'data-dialog-target="dialog-quick-actions"' in strip
    assert 'id="dialog-quick-actions"' in page
    assert "data-quick-action-list" in page
    assert "data-quick-sort" in page
    assert '<option value="recent">Recently used</option>' in page


def test_the_strip_is_hidden_while_an_npc_takes_its_turn(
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
