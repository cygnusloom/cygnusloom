"""The D&D 5.5e SRD rule set loads, creates characters, and advances them."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.content.character import feature_choice_views
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services import level_up as level_up_service
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.conditions import condition_roll_mode
from cygnusloom.services.events import CharacterSaved, decode, events_since

from .factories import (
    Rolls,
    character_named,
    create_campaign_direct,
    create_character_direct,
    rules_for,
    signed_in_client,
    tools_for,
)


def _dnd_rules() -> Any:
    return rules_for("dnd-srd-2024")


def _fields() -> dict[str, str]:
    return {
        "stat-str": "15",
        "stat-dex": "14",
        "stat-con": "13",
        "stat-int": "12",
        "stat-wis": "10",
        "stat-cha": "8",
        "campaign-xp_rate": "Standard",
        "template-species": "human",
        "template-background": "soldier",
        "template-class": "fighter",
        "pick-skill-class_skills-0": "history",
        "pick-skill-class_skills-1": "perception",
        "pick-feature-fighting_style-0": "feat-defense",
        "feature-choice-background-asi-soldier-scores-0": "str",
        "feature-choice-background-asi-soldier-scores-1": "dex",
        "feature-choice-background-asi-soldier-scores-2": "con",
    }


def _campaign(
    client_factory: Callable[[], TestClient],
) -> tuple[TestClient, int]:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    create_character_direct(client, campaign_id, name="Rook", fields=_fields())
    return client, campaign_id


def test_creation_accepts_a_freely_arranged_standard_array(
    client_factory: Callable[[], TestClient],
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = _fields()
    fields.update(
        {
            "stat-str": "8",
            "stat-dex": "15",
            "stat-con": "10",
            "stat-int": "14",
            "stat-wis": "12",
            "stat-cha": "13",
        }
    )
    create_character_direct(
        client,
        campaign_id,
        name="Free",
        fields=fields,
        rolled={"str": 10, "dex": 10, "con": 10, "int": 10, "wis": 10, "cha": 10},
    )
    pc = character_named(client.app, campaign_id, "Free")
    # The background raises Strength and Dexterity; the rest keep the chosen arrangement.
    assert (pc.stats["int"], pc.stats["wis"], pc.stats["cha"]) == (14, 12, 13)


def test_a_fighter_is_created_with_srd_hit_points_and_saves(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    pc = character_named(app, campaign_id, "Rook")
    assert pc.stats["con"] == 14
    assert pc.stats["hp"] == 12  # Fighter 9 + 1d1 + Constitution modifier 2
    assert pc.stats["attack_bonus"] == 2
    assert pc.skills["history"] == 2
    assert pc.skills["perception"] == 2
    assert pc.counters.get("hit_dice") == 1
    assert "feat-defense" in pc.features
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    sheet = tools.get_statblock("Rook")["statblock"]
    assert "Strength Save" not in sheet


def test_a_character_keeps_the_starting_kit_pick_and_its_gold(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    create_character_direct(
        client,
        campaign_id,
        name="Rook",
        fields={**_fields(), "grant-fighter": "c"},
    )
    pc = character_named(app, campaign_id, "Rook")
    assert pc.fields["grant:fighter"] == "c"
    assert pc.currency.get("silver", 0) >= 1550
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    assert "grant:fighter" not in tools.get_statblock("Rook")["statblock"]


def test_a_dragonborn_chooses_an_ancestry(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_fields(),
        "template-species": "dragonborn",
        "pick-feature-dragonborn-ancestry-0": "lineage-dragonborn-black",
    }
    create_character_direct(client, campaign_id, name="Ash", fields=fields)
    pc = character_named(app, campaign_id, "Ash")
    assert "lineage-dragonborn-black" in pc.features


def test_alert_adds_proficiency_to_initiative(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_fields(),
        "pick-feature-versatile-0": "feat-alert",
    }
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    pc = character_named(app, campaign_id, "Rook")
    rules = _dnd_rules()
    assert dnd_srd_2024._initiative_bonus(pc, {}, rules.character.features) == 4


def test_a_drow_learns_lineage_cantrips_and_later_spells(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client = signed_in_client(client_factory)
    other = create_campaign_direct(client, world_template="testhollow", rule_set="dnd-srd-2024")
    fields = {
        **_wizard_fields(),
        "pick-feature-elf-lineage-0": "lineage-elf-drow",
        "feature-choice-lineage-elf-drow-ability-0": "cha",
    }
    create_character_direct(client, other, name="Drow", fields=fields)
    pc = character_named(app, other, "Drow")
    assert "spell-dancing-lights" in pc.features
    assert pc.feature_choices["lineage-elf-drow:ability"] == ["cha"]
    tools = tools_for(client.app, other, rule_set="dnd-srd-2024")
    tools.adjust_counter("Drow", "xp", 6500)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    other_ctx = level_up_service.tool_context(client.app.state.engine, other, rules, world)
    for _level in range(4):
        dnd_srd_2024.apply_level_up("Drow", other_ctx)
    levelled = character_named(app, other, "Drow")
    assert "spell-faerie-fire" in levelled.features
    assert "spell-darkness" in levelled.features
    assert "lineage-elf-drow-spell-3-spell-faerie-fire" in levelled.features
    assert "lineage-elf-drow-spell-5-spell-darkness" in levelled.features
    slots = int(levelled.counters.get("slot_1", 0))
    tools.adjust_counter("Drow", "slot_1", -slots)
    cast = dnd_srd_2024.cast_spell("Drow", "faerie-fire", other_ctx)
    assert cast["slot_level"] is None
    assert "spell-faerie-fire" in character_named(app, other, "Drow").marks["free_cast"]


def test_a_goliath_ancestry_boon_spends_its_resource(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_fields(),
        "template-species": "goliath",
        "pick-feature-goliath-lineage-0": "lineage-goliath-cloud",
    }
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    pc = character_named(app, campaign_id, "Rook")
    assert pc.counters["giant_ancestry"] == 2
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    used = dnd_srd_2024.use_feature("Rook", "lineage-goliath-cloud", ctx)
    assert used["feature"] == "lineage-goliath-cloud"
    assert used["remaining"] == 1
    assert character_named(app, campaign_id, "Rook").counters["giant_ancestry"] == 1


def test_levelling_a_fighter_grants_hit_points_and_features(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    rules = _dnd_rules()
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    before = character_named(app, campaign_id, "Rook")
    tools.adjust_counter("Rook", "xp", 300)
    grants = dnd_srd_2024.project_level("Rook", ctx)
    assert grants.new_level == 2
    dnd_srd_2024.apply_level_up("Rook", ctx)
    after = character_named(app, campaign_id, "Rook")
    assert after.counters["level"] == 2
    assert after.stats["hp"] > before.stats["hp"]
    assert after.stats["attack_bonus"] == 2
    assert after.counters["hit_dice"] == 2
    assert "class-fighter-action-surge" in after.features


def _wizard_fields() -> dict[str, str]:
    return {
        "campaign-xp_rate": "Standard",
        "stat-str": "8",
        "stat-dex": "14",
        "stat-con": "13",
        "stat-int": "15",
        "stat-wis": "12",
        "stat-cha": "10",
        "template-species": "elf",
        "template-background": "sage",
        "template-class": "wizard",
        "pick-skill-class_skills-0": "investigation",
        "pick-skill-class_skills-1": "insight",
        "feature-choice-background-asi-sage-scores-0": "int",
        "feature-choice-background-asi-sage-scores-1": "wis",
        "feature-choice-background-asi-sage-scores-2": "con",
    }


def _wizard(app: FastAPI, client_factory: Callable[[], TestClient]) -> tuple[TestClient, int, Any]:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    create_character_direct(client, campaign_id, name="Wren", fields=_wizard_fields())
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    return client, campaign_id, ctx


def test_a_wizard_starts_with_slots_and_spell_picks(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, _ctx = _wizard(app, client_factory)
    pc = character_named(app, campaign_id, "Wren")
    assert pc.stats["hp"] == 8  # Wizard 5 + 1d1 + Constitution modifier 2
    assert pc.counters["slot_1"] == 2
    assert pc.counters["cantrip_picks"] == 3
    assert pc.counters["spell_picks"] == 6


def test_the_advancement_page_teaches_the_wizards_first_spells(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, _ctx = _wizard(app, client_factory)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    page = level_up_service.page_view(client.app.state.engine, campaign_id, rules, world, "Wren")
    assert page is not None and page.kind == level_up_service.PICKS
    picks = {pick["id"]: pick for pick in page.picks}
    assert picks["cantrips"]["available"] == 3
    assert picks["spells"]["available"] == 6
    form = {
        "pick-cantrips-0": "spell-fire-bolt",
        "pick-cantrips-1": "spell-light",
        "pick-cantrips-2": "spell-mage-hand",
        "pick-spells-0": "spell-magic-missile",
        "pick-spells-1": "spell-shield",
        "pick-spells-2": "spell-sleep",
        "pick-spells-3": "spell-thunderwave",
        "pick-spells-4": "spell-detect-magic",
        "pick-spells-5": "spell-fog-cloud",
    }
    level_up_service.apply_page(client.app.state.engine, campaign_id, rules, world, form, "Wren")
    after = character_named(app, campaign_id, "Wren")
    for spell in (
        "spell-fire-bolt",
        "spell-light",
        "spell-mage-hand",
        "spell-magic-missile",
        "spell-shield",
        "spell-sleep",
        "spell-thunderwave",
        "spell-detect-magic",
        "spell-fog-cloud",
    ):
        assert spell in after.features, spell
    assert after.counters["cantrip_picks"] == 0
    assert after.counters["spell_picks"] == 0


def test_a_level_with_no_picks_still_offers_the_level_up_button(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """Some levels only raise hit points and add features, so they have no picks to show."""
    from tests.conftest import csrf_token

    client, campaign_id = _campaign(client_factory)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    level_up_service.debug_grant(
        client.app.state.engine, campaign_id, rules, world, "xp", "Rook", 300
    )
    page = client.get(f"/campaigns/{campaign_id}/advancement").text
    assert "Level up to 2" in page
    token = csrf_token(client, f"/campaigns/{campaign_id}/advancement")
    response = client.post(
        f"/campaigns/{campaign_id}/advancement",
        data={"csrf_token": token, "character": "Rook"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    after = character_named(app, campaign_id, "Rook")
    assert after.counters["level"] == 2
    assert after.stats["hp"] == 20  # 12 + 8 (d10 average 6 + Constitution 2)
    assert "class-fighter-action-surge" in after.features
    assert "class-fighter-tactical-mind" in after.features


def test_casting_spends_a_slot_and_cantrips_are_free(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _wizard(app, client_factory)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {
            "pick-cantrips-0": "spell-fire-bolt",
            "pick-cantrips-1": "spell-light",
            "pick-cantrips-2": "spell-mage-hand",
            "pick-spells-0": "spell-magic-missile",
            "pick-spells-1": "spell-shield",
            "pick-spells-2": "spell-sleep",
            "pick-spells-3": "spell-thunderwave",
            "pick-spells-4": "spell-detect-magic",
            "pick-spells-5": "spell-fog-cloud",
        },
        "Wren",
    )
    result = dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)
    assert result["slot_level"] == 1
    assert result["slots_left"] == 1
    cantrip = dnd_srd_2024.cast_spell("Wren", "fire-bolt", ctx)
    assert cantrip["slot_level"] is None
    after = character_named(app, campaign_id, "Wren")
    assert after.counters["slot_1"] == 1


def _prepared_wizard(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> tuple[TestClient, int, Any]:
    """A wizard who knows four leveled spells and three cantrips."""
    client, campaign_id, ctx = _wizard(app, client_factory)
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        _dnd_rules(),
        client.app.state.content.world_content("testhollow", "dnd-srd-2024"),
        {
            "pick-cantrips-0": "spell-fire-bolt",
            "pick-cantrips-1": "spell-light",
            "pick-cantrips-2": "spell-mage-hand",
            "pick-spells-0": "spell-magic-missile",
            "pick-spells-1": "spell-shield",
            "pick-spells-2": "spell-detect-magic",
            "pick-spells-3": "spell-fog-cloud",
            "pick-spells-4": "spell-charm-person",
            "pick-spells-5": "spell-mage-armor",
        },
        "Wren",
    )
    return client, campaign_id, ctx


def test_preparing_spells_limits_what_the_wizard_can_cast(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    result = dnd_srd_2024.prepare_spells("Wren", ["magic-missile", "shield"], ctx)
    assert result["limit"] == 4 and result["prepared"] == ["spell-magic-missile", "spell-shield"]
    pc = character_named(app, campaign_id, "Wren")
    assert pc.marks["prepared"] == ["spell-magic-missile", "spell-shield"]
    with pytest.raises(InvalidInput, match="has not prepared"):
        dnd_srd_2024.cast_spell("Wren", "fog-cloud", ctx)
    cast = dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)
    assert cast["slot_level"] == 1 and cast["slots_left"] == 1


def test_a_prepared_ritual_casts_without_a_slot(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.prepare_spells("Wren", ["detect-magic", "magic-missile"], ctx)
    before = character_named(app, campaign_id, "Wren")
    assert before.counters["slot_1"] == 2
    result = dnd_srd_2024.cast_spell("Wren", "detect-magic", ctx, ritual=True)
    assert result["ritual"] is True and result["slot_level"] is None
    after = character_named(app, campaign_id, "Wren")
    assert after.counters["slot_1"] == 2
    with pytest.raises(InvalidInput, match="no Ritual tag"):
        dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx, ritual=True)


def test_concentration_moves_to_the_new_spell(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.prepare_spells("Wren", ["detect-magic", "fog-cloud"], ctx)
    dnd_srd_2024.cast_spell("Wren", "detect-magic", ctx, ritual=True)
    wren = character_named(app, campaign_id, "Wren")
    assert dnd_srd_2024.concentration_state(wren)[:2] == (
        "spell-detect-magic",
        "Detect Magic",
    )
    dnd_srd_2024.cast_spell("Wren", "fog-cloud", ctx)
    wren = character_named(app, campaign_id, "Wren")
    assert dnd_srd_2024.concentration_state(wren)[:2] == ("spell-fog-cloud", "Fog Cloud")


def test_a_level_up_shows_and_records_new_class_feature_choices(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_fields(),
        "template-class": "ranger",
        "pick-skill-class_skills-0": "perception",
        "pick-skill-class_skills-1": "stealth",
        "pick-skill-class_skills-2": "survival",
    }
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    level_up_service.debug_grant(
        client.app.state.engine,
        campaign_id,
        _dnd_rules(),
        client.app.state.content.world_content("testhollow", "dnd-srd-2024"),
        "xp",
        "Rook",
        300,
    )
    page = client.get(f"/campaigns/{campaign_id}/advancement").text
    assert "feature-choice-class-ranger-deft-explorer-expertise-0" in page
    # The level grants Deft Explorer, so its choice panel is shown without a feature pick.
    assert "data-granted-choice" in page
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        _dnd_rules(),
        client.app.state.content.world_content("testhollow", "dnd-srd-2024"),
        {"feature-choice-class-ranger-deft-explorer-expertise-0": "stealth"},
        "Rook",
    )
    pc = character_named(app, campaign_id, "Rook")
    assert pc.feature_choices["class-ranger-deft-explorer:expertise"] == ["stealth"]


def test_magic_initiate_offers_a_described_spell_list_and_only_legal_ranks():
    spec = _dnd_rules().character
    feature = spec.features["feat-magic-initiate"]
    picks = {pick["id"]: pick for pick in feature_choice_views(spec, feature)}

    assert [option["value"] for option in picks["list"]["options"]] == [
        "cleric",
        "druid",
        "wizard",
    ]
    wizard = next(option for option in picks["list"]["options"] if option["value"] == "wizard")
    assert "Wizard spells" in wizard["detail"]
    assert [option["value"] for option in picks["ability"]["options"]] == ["int", "wis", "cha"]
    cantrips = {option["value"] for option in picks["cantrips"]["options"]}
    level_one = {option["value"] for option in picks["spell"]["options"]}
    assert cantrips == {
        spell.id
        for spell in spec.features.values()
        if spell.feature_type == "spell" and spell.rank == 0
    }
    assert level_one == {
        spell.id
        for spell in spec.features.values()
        if spell.feature_type == "spell" and spell.rank == 1
    }
    assert picks["cantrips"]["groups_from"] == "list"
    assert picks["spell"]["groups_from"] == "list"


def test_magic_initiate_refuses_a_spell_from_another_list(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_fields(),
        "template-species": "human",
        "pick-feature-versatile-0": "feat-magic-initiate",
        "feature-choice-feat-magic-initiate-list-0": "wizard",
        "feature-choice-feat-magic-initiate-cantrips-0": "spell-guidance",
        "feature-choice-feat-magic-initiate-cantrips-1": "spell-light",
        "feature-choice-feat-magic-initiate-spell-0": "spell-detect-magic",
        "feature-choice-feat-magic-initiate-ability-0": "int",
    }

    with pytest.raises(InvalidInput, match="not on the chosen spell list"):
        create_character_direct(client, campaign_id, name="Rook", fields=fields)


def _background_fields(
    background: str, abilities: tuple[str, str, str], class_skill: str
) -> dict[str, str]:
    fields = {
        key: value
        for key, value in _fields().items()
        if not key.startswith("feature-choice-background-asi-")
    }
    fields["template-background"] = background
    fields["pick-skill-class_skills-0"] = class_skill
    for index, ability in enumerate(abilities):
        fields[f"feature-choice-background-asi-{background}-scores-{index}"] = ability
    return fields


@pytest.mark.parametrize(
    ("background", "spell_list", "cantrips", "spell", "ability", "abilities", "class_skill"),
    [
        (
            "acolyte",
            "cleric",
            ("spell-guidance", "spell-sacred-flame"),
            "spell-cure-wounds",
            "wis",
            ("int", "wis", "cha"),
            "history",
        ),
        (
            "sage",
            "wizard",
            ("spell-fire-bolt", "spell-light"),
            "spell-magic-missile",
            "int",
            ("con", "int", "wis"),
            "athletics",
        ),
    ],
)
def test_a_background_fixes_the_spell_list_of_its_magic_initiate_feat(
    client_factory: Callable[[], TestClient],
    background: str,
    spell_list: str,
    cantrips: tuple[str, str],
    spell: str,
    ability: str,
    abilities: tuple[str, str, str],
    class_skill: str,
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_background_fields(background, abilities, class_skill),
        "feature-choice-feat-magic-initiate-cantrips-0": cantrips[0],
        "feature-choice-feat-magic-initiate-cantrips-1": cantrips[1],
        "feature-choice-feat-magic-initiate-spell-0": spell,
        "feature-choice-feat-magic-initiate-ability-0": ability,
    }

    create_character_direct(client, campaign_id, name="Rook", fields=fields)

    pc = character_named(client.app, campaign_id, "Rook")
    assert pc.feature_choices["feat-magic-initiate:list"] == [spell_list]


def test_a_background_refuses_a_magic_initiate_list_it_does_not_grant(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_background_fields("acolyte", ("int", "wis", "cha"), "history"),
        "feature-choice-feat-magic-initiate-list-0": "wizard",
        "feature-choice-feat-magic-initiate-cantrips-0": "spell-fire-bolt",
        "feature-choice-feat-magic-initiate-cantrips-1": "spell-light",
        "feature-choice-feat-magic-initiate-spell-0": "spell-magic-missile",
        "feature-choice-feat-magic-initiate-ability-0": "wis",
    }

    with pytest.raises(InvalidInput, match="must use the fixed spell list cleric"):
        create_character_direct(client, campaign_id, name="Rook", fields=fields)


def test_acolyte_ability_patterns_are_named_and_describe_each_ability():
    spec = _dnd_rules().character
    pick = feature_choice_views(spec, spec.features["background-asi-acolyte"])[0]

    assert [pattern["title"] for pattern in pick["patterns"]] == [
        "Each ability +1",
        "One ability +2, another +1",
    ]
    assert [pattern["count"] for pattern in pick["patterns"]] == [3, 2]
    intelligence = next(option for option in pick["options"] if option["value"] == "int")
    assert "Intelligence saves" in intelligence["detail"]


def test_weapon_mastery_offers_only_the_weapons_its_class_can_use():
    spec = _dnd_rules().character
    barbarian = feature_choice_views(spec, spec.features["class-barbarian-weapon-mastery"])[0][
        "options"
    ]
    barbarian_ids = {option["value"] for option in barbarian}
    assert "weapon-longbow" not in barbarian_ids
    assert "weapon-greataxe" in barbarian_ids
    assert all("melee" in spec.items[value].groups for value in barbarian_ids)

    rogue = feature_choice_views(spec, spec.features["class-rogue-weapon-mastery"])[0]["options"]
    rogue_ids = {option["value"] for option in rogue}
    assert "weapon-longbow" not in rogue_ids  # martial ranged is not a Rogue weapon
    assert "weapon-dagger" in rogue_ids
    assert all(
        set(spec.items[value].groups) & {"simple", "finesse", "light"} for value in rogue_ids
    )


def test_weapon_mastery_reads_as_weapon_names_with_their_mastery_property():
    spec = _dnd_rules().character
    view = feature_choice_views(spec, spec.features["class-fighter-weapon-mastery"])[0]
    battleaxe = next(option for option in view["options"] if option["value"] == "weapon-battleaxe")

    assert view["label"] == "Weapons"
    assert view["slot_label"] == "Weapon"
    assert view["empty"] == "Choose weapons"
    assert battleaxe["title"] == "Battleaxe"
    assert battleaxe["detail"] == "Martial melee · 1d8 slashing (versatile 1d10) · Mastery: Topple"
    assert battleaxe["icon"] == "axe"


def test_weapon_mastery_choices_read_as_weapon_names_on_the_sheet(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_fields(),
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-greatsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-longsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-dagger",
    }
    create_character_direct(client, campaign_id, name="Rook", fields=fields)

    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    block = "\n".join(tools.get_statblock("Rook")["statblock"])

    assert "Weapon Mastery — Greatsword, Longsword, Dagger" in block
    assert "Feature choice Weapon Mastery (Weapons): Greatsword, Longsword, Dagger" in block
    assert "weapon-greatsword" not in block


def test_weapon_mastery_can_retrain_one_weapon_on_a_rest(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_fields(),
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-greatsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-longsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-dagger",
    }
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")

    result = tools.choose_feature_choice(
        "Rook",
        "class-fighter-weapon-mastery",
        "weapons",
        "weapon-battleaxe",
        replace="weapon-longsword",
    )

    assert result["previous"] == "weapon-longsword"
    pc = character_named(client.app, campaign_id, "Rook")
    assert pc.feature_choices["class-fighter-weapon-mastery:weapons"] == [
        "weapon-greatsword",
        "weapon-battleaxe",
        "weapon-dagger",
    ]


def test_a_choice_without_retraining_cannot_be_replaced(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_background_fields("acolyte", ("int", "wis", "cha"), "history"),
        "feature-choice-feat-magic-initiate-cantrips-0": "spell-guidance",
        "feature-choice-feat-magic-initiate-cantrips-1": "spell-sacred-flame",
        "feature-choice-feat-magic-initiate-spell-0": "spell-cure-wounds",
        "feature-choice-feat-magic-initiate-ability-0": "wis",
    }
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")

    with pytest.raises(InvalidInput, match="cannot be retrained"):
        tools.choose_feature_choice(
            "Rook", "feat-magic-initiate", "list", "wizard", replace="cleric"
        )


def test_retraining_requires_a_current_choice_and_a_new_one(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_fields(),
        "feature-choice-class-fighter-weapon-mastery-weapons-0": "weapon-greatsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-1": "weapon-longsword",
        "feature-choice-class-fighter-weapon-mastery-weapons-2": "weapon-dagger",
    }
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")

    with pytest.raises(InvalidInput, match="is not one of Rook's current weapons choices"):
        tools.choose_feature_choice(
            "Rook",
            "class-fighter-weapon-mastery",
            "weapons",
            "weapon-battleaxe",
            replace="weapon-club",
        )
    with pytest.raises(InvalidInput, match="already chosen"):
        tools.choose_feature_choice(
            "Rook",
            "class-fighter-weapon-mastery",
            "weapons",
            "weapon-longsword",
            replace="weapon-longsword",
        )


def test_evocation_savant_offers_only_wizard_evocation_spells_of_levels_one_and_two():
    spec = _dnd_rules().character
    options = feature_choice_views(spec, spec.features["subclass-evoker-evocation-savant"])[0][
        "options"
    ]

    assert options
    for option in options:
        spell = spec.features[option["value"]]
        assert spell.feature_type == "spell"
        assert spell.tag == "evocation"
        assert 1 <= spell.rank <= 2
        assert "wizard" in spell.groups


def test_magic_initiates_spell_is_always_prepared_and_outside_the_prepared_limit(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_wizard_fields(),
        "template-species": "human",
        "pick-feature-versatile-0": "feat-magic-initiate",
        "feature-choice-feat-magic-initiate-list-0": "wizard",
        "feature-choice-feat-magic-initiate-cantrips-0": "spell-acid-splash",
        "feature-choice-feat-magic-initiate-cantrips-1": "spell-chill-touch",
        "feature-choice-feat-magic-initiate-spell-0": "spell-detect-magic",
        "feature-choice-feat-magic-initiate-ability-0": "int",
    }
    create_character_direct(client, campaign_id, name="Wren", fields=fields)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {
            "pick-cantrips-0": "spell-fire-bolt",
            "pick-cantrips-1": "spell-light",
            "pick-cantrips-2": "spell-mage-hand",
            "pick-spells-0": "spell-magic-missile",
            "pick-spells-1": "spell-shield",
            "pick-spells-2": "spell-sleep",
            "pick-spells-3": "spell-thunderwave",
            "pick-spells-4": "spell-fog-cloud",
            "pick-spells-5": "spell-charm-person",
        },
        "Wren",
    )
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)

    result = dnd_srd_2024.prepare_spells(
        "Wren",
        ["detect-magic", "magic-missile", "shield", "sleep", "thunderwave"],
        ctx,
    )

    assert result["limit"] == 4 and len(result["prepared"]) == 5
    assert dnd_srd_2024.cast_spell("Wren", "detect-magic", ctx, ritual=True)["ritual"]


def test_magic_initiate_casts_its_spell_once_without_a_slot(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_fields(),
        "pick-feature-versatile-0": "feat-magic-initiate",
        "feature-choice-feat-magic-initiate-list-0": "wizard",
        "feature-choice-feat-magic-initiate-cantrips-0": "spell-fire-bolt",
        "feature-choice-feat-magic-initiate-cantrips-1": "spell-light",
        "feature-choice-feat-magic-initiate-spell-0": "spell-detect-magic",
        "feature-choice-feat-magic-initiate-ability-0": "int",
    }
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    result = dnd_srd_2024.cast_spell("Rook", "detect-magic", ctx)
    assert result["slot_level"] is None
    pc = character_named(app, campaign_id, "Rook")
    assert pc.marks["magic_initiate_free"] == "spell-detect-magic"
    with pytest.raises(InvalidInput, match="no spell slot"):
        dnd_srd_2024.cast_spell("Rook", "detect-magic", ctx)


def test_a_reported_save_roll_keeps_the_better_die_with_advantage(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, _campaign_id, ctx = _wizard(app, client_factory)
    lucky = dnd_srd_2024.roll_save(
        "Wren",
        "dex",
        12,
        "a trap",
        replace(ctx, world=replace(ctx.world, rng=Rolls(18))),
        roll=3,
        roll_mode="advantage",
    )
    unlucky = dnd_srd_2024.roll_save(
        "Wren",
        "dex",
        12,
        "a trap",
        replace(ctx, world=replace(ctx.world, rng=Rolls(2))),
        roll=19,
        roll_mode="disadvantage",
    )

    assert lucky["roll"] == 18 and lucky["roll_mode"] == "advantage"
    assert unlucky["roll"] == 2 and unlucky["roll_mode"] == "disadvantage"


def test_an_npc_without_a_printed_save_uses_its_ability_modifier(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _wizard(app, client_factory)
    tools = tools_for(app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.create_npc(
        "Tobin",
        "Cave",
        "A watchful guard.",
        character={
            "stats": {
                "str": 12,
                "dex": 12,
                "con": 14,
                "int": 10,
                "wis": 10,
                "cha": 10,
            }
        },
        hp_tier="average",
        force=True,
    )

    result = dnd_srd_2024.roll_save("Tobin", "con", 10, "a test", ctx, roll=5)

    assert result["bonus"] == 2


def test_arcane_recovery_restores_expended_slots(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.prepare_spells("Wren", ["magic-missile", "shield"], ctx)
    dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)
    assert character_named(app, campaign_id, "Wren").counters["slot_1"] == 1

    result = dnd_srd_2024.use_feature("Wren", "class-wizard-arcane-recovery", ctx)

    after = character_named(app, campaign_id, "Wren")
    assert result["slots_restored"] == {"slot_1": 1}
    assert after.counters["slot_1"] == 2 and after.counters["arcane_recovery"] == 0


def test_an_npc_given_raw_save_bonuses_uses_them_directly(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _wizard(app, client_factory)
    tools = tools_for(app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave", "A low cave.")
    tools.create_npc(
        "Capped Ghoul",
        "Cave",
        "A tide-swollen thing.",
        character={
            "stats": {
                "str": 13,
                "dex": 15,
                "con": 10,
                "int": 7,
                "wis": 12,
                "cha": 6,
                "save_str": 1,
                "save_dex": 2,
                "save_con": 0,
                "save_int": 0,
                "save_wis": 1,
                "save_cha": 0,
            }
        },
        hp_tier="average",
        force=True,
    )

    dex = dnd_srd_2024.roll_save("Capped Ghoul", "dex", 12, "a test", ctx, roll=8)
    con = dnd_srd_2024.roll_save("Capped Ghoul", "con", 12, "a test", ctx, roll=8)

    assert dex["bonus"] == 2
    assert con["bonus"] == 0


def test_arcane_recovery_used_as_a_class_resource_restores_a_slot(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.prepare_spells("Wren", ["magic-missile", "shield"], ctx)
    dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)
    assert character_named(app, campaign_id, "Wren").counters["slot_1"] == 1

    result = dnd_srd_2024.use_class_resource("Wren", "arcane_recovery", ctx)

    after = character_named(app, campaign_id, "Wren")
    assert result["slots_restored"] == {"slot_1": 1}
    assert after.counters["slot_1"] == 2 and after.counters["arcane_recovery"] == 0


def test_magic_initiate_cast_uses_the_class_ability_when_the_class_also_knows_the_spell(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    fields = {
        **_cleric_fields(),
        "pick-feature-versatile-0": "feat-magic-initiate",
        "feature-choice-feat-magic-initiate-list-0": "cleric",
        "feature-choice-feat-magic-initiate-cantrips-0": "spell-sacred-flame",
        "feature-choice-feat-magic-initiate-cantrips-1": "spell-light",
        "feature-choice-feat-magic-initiate-spell-0": "spell-bless",
        "feature-choice-feat-magic-initiate-ability-0": "cha",
    }
    create_character_direct(client, campaign_id, name="Cleric", fields=fields)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)

    cast = dnd_srd_2024.cast_spell("Cleric", "sacred-flame", ctx)

    assert cast["spell_save_dc"] == 10


def test_a_class_template_gains_counters_from_its_progression() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()

    normalized = profile.normalize_template(
        {
            "kind": "class",
            "progression": {
                "casting": "full",
                "cantrips": [3, 3, 3],
                "spells": [6, 8],
                "resources": {"second_wind": [2, 2]},
            },
            "counters": {},
        }
    )

    assert normalized["counters"] == {
        "slot_1": 2,
        "cantrip_picks": 3,
        "spell_picks": 6,
        "second_wind": 2,
    }


def test_dnd_document_review_flags_missing_prose_structures() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    issues = profile.review_candidates(
        [
            {
                "type": "template",
                "id": "doc-class-test",
                "kind": "class",
                "name": "Test",
                "description": "Armor Training: Light and Medium armor and Shields.",
                "features": [],
            },
            {
                "type": "feature",
                "id": "doc-feature-test-spells",
                "name": "Test Spells",
                "feature_type": "trait",
                "tag": "subclass:test",
                "rank": 3,
                "description": "You always have the listed spells prepared.",
            },
        ]
    )
    problems = [issue["problem"] for issue in issues]
    assert any(
        problem.startswith("[training]") and "armor_training" in problem for problem in problems
    )
    assert any(
        problem.startswith("[subclass-spells]") and "learn_spells_by_level" in problem
        for problem in problems
    )


def test_dnd_document_review_flags_missing_spell_list_and_subclass_refs() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    issues = profile.review_candidates(
        [
            {
                "type": "template",
                "id": "doc-class-test",
                "kind": "class",
                "name": "Test",
                "description": "A test class.",
                "features": [],
                "progression": {"casting": "half", "slot_table": "half"},
            },
            {
                "type": "feature",
                "id": "doc-feature-test-marker",
                "name": "Test",
                "feature_type": "trait",
                "tag": "subclass",
                "rank": 3,
                "description": "A Test subclass.",
            },
            {
                "type": "feature",
                "id": "doc-feature-test-sub",
                "name": "Test Sub",
                "feature_type": "trait",
                "tag": "subclass:test",
                "rank": 3,
                "description": "A subclass feature.",
            },
        ]
    )
    problems = [issue["problem"] for issue in issues]
    assert any(problem.startswith("[spell-list]") for problem in problems)
    assert any(
        problem.startswith("[subclass-list]") and "doc-feature-test-marker" in problem
        for problem in problems
    )


def test_dnd_document_review_reads_source_excerpt_for_missing_training() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    source = (
        "Core Traits\n"
        "Weapon Proficiencies: Simple weapons\n"
        "Tool Proficiencies: Tinker's Tools\n"
        "Armor Training: Light and Medium armor and Shields\n"
    )
    issues = profile.review_candidates(
        [
            {
                "type": "template",
                "id": "doc-class-test",
                "kind": "class",
                "name": "Test",
                "description": "A test class.",
                "features": [],
            }
        ],
        source_by_name={"test": source},
    )
    training = [issue for issue in issues if issue["problem"].startswith("[training]")]
    assert len(training) == 3
    problems = "\n".join(issue["problem"] for issue in training)
    assert "`armor_training`" in problems and "Armor Training" in problems
    assert "`weapon_training`" in problems and "Simple weapons" in problems
    assert "`tool_training`" in problems and "Tinker's Tools" in problems
    assert all(issue.get("excerpt") for issue in training)


def test_dnd_document_review_flags_missing_spell_levels_from_source() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    template = {
        "type": "template",
        "id": "doc-class-test",
        "kind": "class",
        "name": "Test",
        "description": "A test class.",
        "features": [],
        "progression": {
            "casting": "half",
            "slot_table": "half",
            "spell_list": {
                "0": ["Acid Splash"],
                "1": ["Cure Wounds"],
                "2": ["Aid"],
                "4": ["Freedom of Movement"],
                "5": ["Animate Objects"],
            },
        },
    }
    source = "TEST SPELL LIST\nLEVEL 2 TEST SPELLS\nAid\nLEVEL 3 TEST SPELLS\nBlink\nHaste\n"
    issues = profile.review_candidates([template], source_chunks=[source])
    spell_issues = [issue for issue in issues if issue["problem"].startswith("[spell-list]")]
    assert len(spell_issues) == 1
    assert "3" in spell_issues[0]["problem"]
    assert "LEVEL 3" in spell_issues[0]["excerpt"]
    contiguous = {
        **template,
        "progression": {
            **template["progression"],
            "spell_list": {str(level): ["Spell"] for level in range(6)},
        },
    }
    assert not any(
        issue["problem"].startswith("[spell-list]")
        for issue in profile.review_candidates([contiguous], source_chunks=[source])
    )


def test_dnd_document_normalization_completes_backgrounds_feats_and_subclass_spells() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    definitions = [
        {
            "type": "template",
            "id": "doc-background-cannith-heir",
            "kind": "background",
            "name": "Cannith Heir",
            "description": (
                "Ability Scores: Strength, Dexterity, Intelligence\n"
                "Feat: Mark of Making (a Dragonmark feat; see \u201cDragonmark Feats\u201d)\n"
                "Skill Proficiencies: Investigation and Sleight of Hand\n"
                "Tool Proficiency: Choose one kind of Artisan's Tools\n"
                "Equipment: Choose A or B: (A) Crowbar, Fine Clothes, 2 Pouches, 17 GP; "
                "or (B) 50 GP\n"
            ),
            "features": ["doc-feature-cannith-heir-ability-scores"],
        },
        {
            "type": "feature",
            "id": "doc-feature-cannith-heir-ability-scores",
            "name": "Cannith Heir: Ability Scores",
            "feature_type": "trait",
            "tag": "background",
            "description": "Ability Scores: Strength, Dexterity, Intelligence",
        },
        {
            "type": "feature",
            "id": "doc-feat-mark-of-making",
            "name": "Mark of Making",
            "feature_type": "feat",
            "tag": "dragonmark",
            "description": (
                "Spellsmith. You know the Mending cantrip. You also always have the Magic "
                "Weapon spell prepared. You can cast it once without a spell slot, and you "
                "regain the ability to cast it in that way when you finish a Long Rest. "
                "Intelligence, Wisdom, or Charisma is your spellcasting ability for these "
                "spells (choose when you select this feat)."
            ),
            "picks": [
                {
                    "id": "casting_ability",
                    "kind": "option",
                    "label": "Spellcasting Ability",
                    "table": "doc-table-dragonmark-casting-ability",
                }
            ],
        },
        {
            "type": "feature",
            "id": "doc-feat-mark-of-detection",
            "name": "Mark of Detection",
            "feature_type": "feat",
            "tag": "origin",
            "rank": 1,
            "description": (
                "Dragonmark Feat (Prerequisite: Eberron Campaign, Can't Have Another "
                "Dragonmark Feat)\n\nMagical Detection. You always have the Detect Magic "
                "spell prepared. When you reach character level 3, you also always have the "
                "See Invisibility spell prepared."
            ),
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist-spells",
            "name": "Alchemist Spells",
            "feature_type": "trait",
            "tag": "subclass:alchemist",
            "rank": 3,
            "description": (
                "Level 3: Alchemist Spells. When you reach an Artificer level specified in "
                "the Alchemist Spells table, you thereafter always have the listed spells "
                "prepared.\n\n"
                "Artificer Level 3: Healing Word, Ray of Sickness\n"
                "Artificer Level 5: Flaming Sphere, Melf's Acid Arrow\n"
            ),
        },
        {
            "type": "feature",
            "id": "doc-feat-greater-mark-of-making",
            "name": "Greater Mark of Making",
            "feature_type": "feat",
            "tag": "general",
            "rank": 4,
            "description": (
                "General Feat (Prerequisite: Level 4+, Mark of Making Feat)\n\n"
                "Ability Score Increase. Increase one ability score of your choice by 1, to "
                "a maximum of 20."
            ),
        },
        {
            "type": "feature",
            "id": "doc-spell-friends",
            "name": "Friends",
            "feature_type": "spell",
            "tag": "enchantment",
            "rank": 0,
            "description": "Enchantment cantrip.",
        },
        {
            "type": "feature",
            "id": "doc-feature-fey-gift",
            "name": "Fey Gift",
            "feature_type": "trait",
            "tag": "species",
            "rank": 0,
            "description": (
                "You know the Friends cantrip. Whenever you finish a Long Rest, you can "
                "replace that cantrip with a different cantrip from the Wizard spell list."
            ),
        },
    ]
    normalized = {
        item["id"]: item for item in profile.normalize_candidates(definitions, rule_set=_dnd_rules())
    }
    background = normalized["doc-background-cannith-heir"]
    assert background["features"] == [
        "doc-feature-cannith-heir-ability-scores",
        "doc-feat-mark-of-making",
    ]
    assert background["skills"] == {"sleight_of_hand": 1, "investigation": 1}
    ability_scores = normalized["doc-feature-cannith-heir-ability-scores"]
    assert ability_scores["tool_training"] == ["Artisan's Tools"]
    grant = background["grant"]["options"]
    assert grant[0]["id"] == "a"
    assert grant[0]["items"] == ["Crowbar", "Fine Clothes", "Pouches", "Pouches"]
    assert grant[0]["silver"] == 170
    assert grant[1] == {"id": "b", "label": "B: 50 GP", "silver": 500}

    making = normalized["doc-feat-mark-of-making"]
    assert making["learn_spells"] == ["spell-mending", "spell-magic-weapon"]
    assert making["always_prepared"] is True
    assert making["free_cast"] is True
    assert making["picks"] == [
        {
            "id": "ability",
            "kind": "stat",
            "label": "Casting ability",
            "choices": ["int", "wis", "cha"],
            "count": 1,
        }
    ]

    detection = normalized["doc-feat-mark-of-detection"]
    assert detection["tag"] == "dragonmark"
    assert detection["rank"] == 1
    assert detection["learn_spells"] == ["spell-detect-magic"]
    assert detection["learn_spells_by_level"] == {"3": ["spell-see-invisibility"]}
    assert "spell-invisibility" not in [
        *detection.get("learn_spells", []),
        *detection.get("learn_spells_by_level", {}).get("3", []),
    ]

    alchemist = normalized["doc-feature-alchemist-spells"]
    assert alchemist["always_prepared"] is True
    assert {
        level: set(spells) for level, spells in alchemist["learn_spells_by_level"].items()
    } == {
        "3": {"spell-healing-word", "spell-ray-of-sickness"},
        "5": {"spell-flaming-sphere", "spell-acid-arrow"},
    }
    assert normalized["doc-feat-greater-mark-of-making"]["requires_feature"] == (
        "doc-feat-mark-of-making"
    )
    assert normalized["doc-feature-fey-gift"]["learn_spells"] == ["doc-spell-friends"]


def test_dnd_document_normalize_feature_ignores_spellcasting_focus_tools() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    focus = profile.normalize_feature(
        {
            "type": "feature",
            "id": "doc-feature-spellcasting",
            "name": "Spellcasting",
            "feature_type": "trait",
            "description": (
                "Tools Required. You can use Thieves' Tools, Tinker's Tools, or another kind "
                "of Artisan's Tools with which you have proficiency as a Spellcasting Focus "
                "when you cast an Artificer spell."
            ),
        }
    )
    assert "tool_training" not in focus

    trained = profile.normalize_feature(
        {
            "type": "feature",
            "id": "doc-feature-training",
            "name": "Armor Training",
            "feature_type": "trait",
            "description": (
                "Tool Proficiencies. You have proficiency with Thieves' Tools, Tinker's "
                "Tools, and Artisan's Tools."
            ),
        }
    )
    assert trained["tool_training"] == ["Thieves' Tools", "Tinker's Tools", "Artisan's Tools"]

    cleaned = profile.normalize_feature(
        {
            "type": "feature",
            "id": "doc-feature-core",
            "name": "Core Traits",
            "feature_type": "trait",
            "tool_training": ["Thieves' Tools", "Artisan's Tools (one type of your choice)"],
        }
    )
    assert cleaned["tool_training"] == ["Thieves' Tools", "Artisan's Tools"]

    prefixed = profile.normalize_feature(
        {
            "type": "feature",
            "id": "doc-feature-alchemist-tools",
            "name": "Level 3: Tools of the Trade",
            "feature_type": "trait",
            "description": "Tool Proficiency. You gain proficiency with Alchemist's Supplies.",
            "armor_training": ["heavy"],
        }
    )
    assert prefixed["name"] == "Tools of the Trade"
    assert "armor_training" not in prefixed
    assert prefixed["tool_training"] == ["Alchemist's Supplies"]

    gaming = profile.normalize_feature(
        {
            "type": "feature",
            "id": "doc-feature-gaming",
            "name": "Gaming",
            "feature_type": "trait",
            "description": "Tool Proficiency. You gain proficiency with Gaming Set.",
        }
    )
    assert gaming["tool_training"] == ["Gaming Set"]

    merged = profile.normalize_feature(
        {
            "type": "feature",
            "id": "doc-feature-training",
            "name": "Artificer Training",
            "feature_type": "trait",
            "tool_training": ["Thieves' Tools", "Tinker's Tools"],
            "description": (
                "Tool Proficiencies: Thieves' Tools, Tinker's Tools, and one type of "
                "Artisan's Tools of your choice."
            ),
        }
    )
    assert merged["tool_training"] == ["Thieves' Tools", "Tinker's Tools", "Artisan's Tools"]

    wrapped = profile.normalize_feature(
        {
            "type": "feature",
            "id": "doc-feature-cartographer-tools",
            "name": "Level 3: Tools of the Trade",
            "feature_type": "trait",
            "description": (
                "Tool Proficiency. You gain proficiency with Callig-\n"
                "rapher\u2019s Supplies and Cartographer\u2019s Tools. If you\n"
                "already have one of these proficiencies, you gain\n"
                "proficiency with one other type of Artisan\u2019s Tools.\n"
            ),
        }
    )
    assert wrapped["tool_training"] == ["Calligrapher's Supplies", "Cartographer's Tools"]


def test_dnd_renamed_spells_resolve_for_custom_class_lists() -> None:
    spec = _dnd_rules().character
    resolved = dnd_srd_2024._custom_spell_list(
        {
            "2": ["Melf's Acid Arrow"],
            "4": [
                "Leomund's Secret Chest",
                "Mordenkainen's Faithful Hound",
                "Otiluke's Resilient Sphere",
                "Mordenkainen's Private Sanctum",
                "Faithful Hound",
            ],
            "5": ["Bigby's Hand"],
            "7": ["Mordenkainen's Sword"],
        },
        spec,
        20,
    )
    assert resolved["2"] == ["spell-acid-arrow"]
    assert set(resolved["4"]) == {
        "spell-secret-chest",
        "spell-faithful-hound",
        "spell-resilient-sphere",
        "spell-private-sanctum",
    }
    assert resolved["5"] == ["spell-arcane-hand"]
    assert resolved["7"] == ["spell-arcane-sword"]


def test_dnd_document_normalization_synthesizes_a_missing_background_ability_score_feature() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    definitions = [
        {
            "type": "template",
            "id": "doc-background-cannith-heirs",
            "kind": "background",
            "name": "Cannith Heirs",
            "description": (
                "As a scion of House Cannith, you carry a proud legacy.\n\n"
                "Ability Scores: Strength, Dexterity, Intelligence\n"
                "Feat: Mark of Making (see \"Dragonmark Feats\")\n"
                "Skill Proficiencies: Investigation and Sleight of Hand\n"
                "Tool Proficiency: Choose one kind of Artisan's Tools\n"
                "Equipment: Choose A or B: (A) Crowbar, 17 GP; or (B) 50 GP"
            ),
            "features": ["doc-feat-mark-of-making"],
        },
        {
            "type": "feature",
            "id": "doc-feat-mark-of-making",
            "name": "Mark of Making",
            "feature_type": "feat",
            "tag": "dragonmark",
            "description": "You know the Mending cantrip.",
        },
    ]
    normalized = profile.normalize_candidates(definitions, rule_set=_dnd_rules())
    by_id = {item["id"]: item for item in normalized}
    background = by_id["doc-background-cannith-heirs"]
    assert background["features"][0] == "doc-feature-cannith-heirs-ability-scores"
    assert background["skills"] == {"investigation": 1, "sleight_of_hand": 1}
    scores = by_id["doc-feature-cannith-heirs-ability-scores"]
    assert scores["tag"] == "background"
    assert scores["tool_training"] == ["Artisan's Tools"]
    assert scores["picks"] == [
        {
            "id": "scores",
            "kind": "stat",
            "label": "Ability Scores",
            "grant": "score",
            "amount": 1,
            "count": 3,
            "max_value": 20,
            "choices": ["str", "dex", "int"],
            "patterns": [[1, 1, 1], [2, 1]],
        }
    ]


def test_dnd_document_review_uses_feature_prose_and_skips_choice_spells() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    source = (
        "LEVEL 7: FLASH OF GENIUS\n"
        "When you or a creature you can see within 30 feet of you fails a check, you can "
        "use a Reaction to add your Intelligence modifier to the roll. You can use this "
        "Reaction a number of times equal to your Intelligence modifier, and you regain "
        "all expended uses when you finish a Long Rest.\n"
    )
    issues = profile.review_candidates(
        [
            {
                "type": "feature",
                "id": "doc-feature-flash-of-genius",
                "name": "Flash of Genius",
                "feature_type": "trait",
                "tag": "class:artificer",
                "rank": 7,
                "description": (
                    "As detailed in the Artificer class description, you gain this feature "
                    "at level 7."
                ),
            },
            {
                "type": "feature",
                "id": "doc-feature-magic-item-adept",
                "name": "Magic Item Adept",
                "feature_type": "trait",
                "tag": "class:artificer",
                "rank": 10,
                "description": (
                    "As detailed in the Artificer class description, you gain this feature "
                    "at level 10."
                ),
            },
            {
                "type": "feature",
                "id": "doc-feat-aberrant-dragonmark",
                "name": "Aberrant Dragonmark",
                "feature_type": "feat",
                "tag": "dragonmark",
                "description": (
                    "You know one cantrip of your choice from the Sorcerer spell list. You "
                    "always have that spell prepared."
                ),
            },
        ],
        source_chunks=[source],
    )
    feature_issues = [issue for issue in issues if issue["problem"].startswith("[feature-text]")]
    assert [issue["definition"]["id"] for issue in feature_issues] == [
        "doc-feature-flash-of-genius"
    ]
    assert "FLASH OF GENIUS" in feature_issues[0]["excerpt"]
    assert not any(issue["problem"].startswith("[feat-spells]") for issue in issues)


def test_dnd_document_normalization_drops_duplicate_subclass_traits_and_infers_rank() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    definitions = [
        {
            "type": "template",
            "id": "doc-class-artificer",
            "kind": "class",
            "name": "Artificer",
            "description": "A class.",
            "features": ["doc-feature-artificer-flash-of-genius"],
            "progression": {"subclasses": []},
        },
        {
            "type": "feature",
            "id": "doc-feature-artificer-flash-of-genius",
            "name": "Flash of Genius",
            "feature_type": "trait",
            "tag": "class:artificer",
            "rank": 7,
            "description": "You can add your Intelligence modifier to a check.",
        },
        {
            "type": "feature",
            "id": "doc-feature-cartographer-flash-of-genius",
            "name": "Flash of Genius",
            "feature_type": "trait",
            "tag": "subclass:cartographer",
            "rank": 7,
            "description": "A duplicate of the class feature.",
        },
        {
            "type": "feature",
            "id": "doc-feature-battle-smith",
            "name": "Battle Smith",
            "feature_type": "trait",
            "tag": "subclass",
            "rank": 3,
            "description": "Battle Smith subclass.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist",
            "name": "Alchemist",
            "feature_type": "trait",
            "tag": "subclass",
            "rank": 3,
            "description": "Alchemist subclass.",
        },
        {
            "type": "feature",
            "id": "doc-feature-battle-smith-spells",
            "name": "Battle Smith Spells",
            "feature_type": "trait",
            "tag": "subclass:battle-smith",
            "rank": 3,
            "description": "Prepared spells.",
        },
        {
            "type": "feature",
            "id": "doc-feature-battle-smith-extra-attack",
            "name": "Extra Attack",
            "feature_type": "trait",
            "tag": "subclass:battle-smith",
            "rank": 5,
            "description": "You can attack twice.",
        },
        {
            "type": "feature",
            "id": "doc-feature-arcane-jolt",
            "name": "Arcane Jolt",
            "feature_type": "trait",
            "tag": "subclass:battle-smith",
            "rank": 0,
            "description": "When your Steel Defender hits, you can deal extra damage.",
        },
        {
            "type": "feature",
            "id": "doc-feature-improved-defender",
            "name": "Improved Defender",
            "feature_type": "trait",
            "tag": "subclass:battle-smith",
            "rank": 15,
            "description": "Your Arcane Jolt and Steel Defender improve.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist-spells",
            "name": "Alchemist Spells",
            "feature_type": "trait",
            "tag": "subclass:alchemist",
            "rank": 3,
            "description": "Prepared spells.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist-improvement",
            "name": "Alchemical Improvement",
            "feature_type": "trait",
            "tag": "subclass:alchemist",
            "rank": 5,
            "description": "An improvement.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist-mastery",
            "name": "Alchemical Mastery",
            "feature_type": "trait",
            "tag": "subclass:alchemist",
            "rank": 9,
            "description": "Mastery.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist-apotheosis",
            "name": "Alchemical Apotheosis",
            "feature_type": "trait",
            "tag": "subclass:alchemist",
            "rank": 15,
            "description": "Apotheosis.",
        },
    ]
    normalized = profile.normalize_candidates(definitions, rule_set=_dnd_rules())
    by_id = {item["id"]: item for item in normalized}
    assert "doc-feature-cartographer-flash-of-genius" not in by_id
    assert "doc-feature-artificer-flash-of-genius" in by_id
    assert by_id["doc-feature-arcane-jolt"]["rank"] == 9


def test_dnd_document_normalization_adds_feat_spell_list_picks() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    definitions = [
        {
            "type": "feature",
            "id": "doc-feature-aberrant-dragonmark",
            "name": "Aberrant Dragonmark",
            "feature_type": "feat",
            "tag": "dragonmark",
            "rank": 1,
            "casting_ability": "con",
            "description": (
                "You know one cantrip of your choice from the Sorcerer spell list. Also, "
                "choose a level 1 spell from that spell list. You always have that spell "
                "prepared. You can cast it once without a spell slot, and you regain the "
                "ability to cast it in that way when you finish a Short or Long Rest. "
                "Constitution is your spellcasting ability for this spell."
            ),
        },
        {
            "type": "feature",
            "id": "doc-feature-magic-initiate-like",
            "name": "Magic Initiate Like",
            "feature_type": "feat",
            "tag": "origin",
            "rank": 1,
            "description": (
                "You learn two cantrips of your choice from the Cleric, Druid, or Wizard "
                "spell list. Choose a level 1 spell from the same list."
            ),
        },
    ]
    normalized = profile.normalize_candidates(definitions, rule_set=_dnd_rules())
    by_id = {item["id"]: item for item in normalized}
    aberrant = by_id["doc-feature-aberrant-dragonmark"]
    picks = {pick["id"]: pick for pick in aberrant["picks"]}
    assert picks["cantrip"]["kind"] == "spell"
    assert picks["cantrip"]["grant"] == "learn"
    assert picks["cantrip"]["max_rank"] == 0
    assert picks["cantrip"]["groups"] == ["sorcerer"]
    assert picks["spell"]["min_rank"] == 1
    assert picks["spell"]["max_rank"] == 1
    assert picks["spell"]["always_prepared"] is True
    assert picks["spell"]["groups"] == ["sorcerer"]
    assert aberrant["free_cast"] is True
    assert "picks" not in by_id["doc-feature-magic-initiate-like"]


def test_dnd_document_normalization_dedupes_lore_feat_and_marks_prepared_pick() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    definitions = [
        {
            "type": "template",
            "id": "doc-background-aberrant-heir",
            "kind": "background",
            "name": "Aberrant Heir",
            "description": "You bear an aberrant dragonmark.",
            "features": ["doc-feature-aberrant-dragonmark"],
        },
        {
            "type": "feature",
            "id": "doc-feature-aberrant-dragonmark",
            "name": "Aberrant Dragonmark",
            "feature_type": "feat",
            "tag": "background",
            "description": (
                "You bear an aberrant dragonmark, a rare mark that appears on members of "
                "all species. See Dragonmark Feats for the feat's full rules."
            ),
        },
        {
            "type": "feature",
            "id": "doc-feat-aberrant-dragonmark",
            "name": "Aberrant Dragonmark",
            "feature_type": "feat",
            "tag": "dragonmark",
            "rank": 4,
            "casting_ability": "con",
            "description": (
                "Dragonmark Feat (Prerequisite: Eberron Campaign, Can't Have Another "
                "Dragonmark Feat). You gain the following benefits. Aberrant Magic. You "
                "know one cantrip of your choice from the Sorcerer spell list. Also, choose "
                "a level 1 spell from that spell list. You always have that spell prepared. "
                "You can cast it once without a spell slot, and you regain the ability to "
                "cast it in that way when you finish a Short or Long Rest."
            ),
            "picks": [
                {
                    "id": "aberrant_cantrip",
                    "kind": "spell",
                    "label": "Cantrip",
                    "grant": "learn",
                    "groups": ["sorcerer"],
                    "min_rank": 0,
                    "max_rank": 0,
                    "count": 1,
                },
                {
                    "id": "aberrant_spell",
                    "kind": "spell",
                    "label": "Level 1 spell",
                    "grant": "learn",
                    "groups": ["sorcerer"],
                    "min_rank": 1,
                    "max_rank": 1,
                    "count": 1,
                },
            ],
        },
    ]
    normalized = profile.normalize_candidates(definitions, rule_set=_dnd_rules())
    by_id = {item["id"]: item for item in normalized}
    assert "doc-feature-aberrant-dragonmark" not in by_id
    feat = by_id["doc-feat-aberrant-dragonmark"]
    assert feat["rank"] == 1
    assert feat["tag"] == "dragonmark"
    picks = {pick["id"]: pick for pick in feat["picks"]}
    assert picks["aberrant_spell"]["always_prepared"] is True
    assert "always_prepared" not in picks["aberrant_cantrip"]
    assert feat["free_cast"] is True
    background = by_id["doc-background-aberrant-heir"]
    assert background["features"] == ["doc-feat-aberrant-dragonmark"]


def test_dnd_document_completion_ignores_subclass_list_mentions_as_anchors() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    marker = {
        "type": "feature",
        "id": "doc-feature-cartographer",
        "name": "Cartographer",
        "feature_type": "trait",
        "tag": "subclass",
        "rank": 3,
        "description": "Chart Advantageous Courses through Turmoil.",
    }
    source = (
        "LEVEL 3: SUBCLASS CHOICE\n"
        "You gain a subclass of your choice. The\n"
        "Alchemist, Armorer, Artillerist, Battle Smith, and\n"
        "Cartographer subclasses are detailed after this class.\n"
        "LEVEL 6: MAGIC ITEM TINKER\n"
        "Your Replicate Magic Item feature gains options.\n"
        "LEVEL 7: FLASH OF GENIUS\n"
        "You can add your Intelligence modifier to a check.\n"
    )
    completed = profile.complete_from_source([marker], [source])
    assert completed == [marker]


def test_dnd_document_spell_lookup_resolves_printed_proper_names() -> None:
    lookup, _canonical, fuzzy, _printed = dnd_srd_2024._document_spell_lookup(_dnd_rules(), [])
    assert (
        dnd_srd_2024._document_resolve_spell_name(
            "Otiluke's Resilient Sphere", lookup, fuzzy
        )
        == "spell-resilient-sphere"
    )
    assert (
        dnd_srd_2024._document_resolve_spell_name("Bigby's Hand", lookup, fuzzy)
        == "spell-arcane-hand"
    )


def test_dnd_document_review_flags_missing_subclass_level() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    definitions = [
        {
            "type": "feature",
            "id": "doc-feature-battle-smith",
            "name": "Battle Smith",
            "feature_type": "trait",
            "tag": "subclass",
            "rank": 3,
            "description": "A Battle Smith is a combination of protector and medic.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist",
            "name": "Alchemist",
            "feature_type": "trait",
            "tag": "subclass",
            "rank": 3,
            "description": "An Alchemist combines reagents.",
        },
        {
            "type": "feature",
            "id": "doc-feature-armorer",
            "name": "Armorer",
            "feature_type": "trait",
            "tag": "subclass",
            "rank": 3,
            "description": "An Armorer modifies armor.",
        },
        {
            "type": "feature",
            "id": "doc-feature-battle-smith-spells",
            "name": "Battle Smith Spells",
            "feature_type": "trait",
            "tag": "subclass:battle-smith",
            "rank": 3,
            "description": "Prepared spells.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist-spells",
            "name": "Alchemist Spells",
            "feature_type": "trait",
            "tag": "subclass:alchemist",
            "rank": 3,
            "description": "Prepared spells.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist-mastery",
            "name": "Alchemical Mastery",
            "feature_type": "trait",
            "tag": "subclass:alchemist",
            "rank": 9,
            "description": "Mastery.",
        },
        {
            "type": "feature",
            "id": "doc-feature-armorer-improved",
            "name": "Improved Armorer",
            "feature_type": "trait",
            "tag": "subclass:armorer",
            "rank": 9,
            "description": "Improvement.",
        },
    ]
    source = (
        "A Battle Smith is a combination of protector and medic.\n"
        "Destructive Energy. The target takes an extra 2d6 Force damage.\n"
        "Restorative Energy. One creature regains 2d6 Hit Points.\n"
        "LEVEL 15: IMPROVED DEFENDER\n"
        "Your Arcane Jolt and Steel Defender have become more powerful.\n"
    )
    issues = profile.review_candidates(definitions, source_chunks=[source])
    missing = [
        issue
        for issue in issues
        if issue["problem"].startswith("[subclass-features]")
        and "level(s) 9" in issue["problem"]
    ]
    assert len(missing) == 1
    assert missing[0]["definition"]["id"] == "doc-feature-battle-smith"
    assert "Destructive Energy" in missing[0]["excerpt"]


def test_dnd_document_weapon_training_reads_ranged_qualifiers_and_ocr_hyphens() -> None:
    artillerist = (
        "Ranged Weaponry. You gain proficiency with Mar-\n"
        "tial Ranged weapons. Tool Proficiency. You gain proficiency with "
        "Wood- carver's Tools."
    )
    assert dnd_srd_2024._document_weapon_training(artillerist, "Tools of the Trade") == [
        "martial:ammunition"
    ]
    assert dnd_srd_2024._document_weapon_training(
        "Weapon Proficiencies: Simple and Martial weapons", "Training"
    ) == ["simple", "martial"]
    assert dnd_srd_2024._document_training_list(["martial:ranged"], "weapon") == [
        "martial:ammunition"
    ]
    assert dnd_srd_2024._document_training_list(
        ["Simple and martial weapons"], "weapon"
    ) == ["martial", "simple"]
    normalized = dnd_srd_2024.DndDocumentProfile().normalize_feature(
        {
            "type": "feature",
            "id": "doc-feature-artillerist-tools",
            "name": "Tools of the Trade",
            "feature_type": "trait",
            "tag": "subclass:artillerist",
            "rank": 3,
            "description": artillerist,
        }
    )
    assert normalized["weapon_training"] == ["martial:ammunition"]
    assert normalized["tool_training"] == ["Woodcarver's Tools"]
    assert "armor_training" not in normalized


def test_qualified_weapon_training_covers_matching_weapon_property() -> None:
    from types import SimpleNamespace

    from cygnusloom.services.combat.attack import _weapon_trained

    holder = SimpleNamespace(weapon_training=("martial:ammunition",))
    spec = SimpleNamespace(features={"f": holder}, item_named=lambda name: None)
    character = SimpleNamespace(features={"f"}, items=())
    longbow = SimpleNamespace(
        id="item-longbow",
        weapon_category="martial",
        weapon_properties=("ammunition", "heavy", "slow", "two-handed"),
    )
    longsword = SimpleNamespace(
        id="item-longsword", weapon_category="martial", weapon_properties=("sap", "versatile")
    )
    assert _weapon_trained(spec, character, longbow)
    assert not _weapon_trained(spec, character, longsword)
    holder.weapon_training = ("martial:ranged",)
    assert _weapon_trained(spec, character, longbow)
    assert not _weapon_trained(spec, character, longsword)


def test_dnd_document_review_reads_the_actual_feat_heading_not_a_background_link() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    source = (
        "Feat: Mark of Sentinel (see \"Dragonmark Feats\")\n"
        "House Deneith trained you as a bodyguard.\n"
        "MARK OF SENTINEL\n"
        "Dragonmark Feat (Prerequisite: Eberron Campaign, Can't Have Another Dragonmark Feat)\n"
        "Sentinel's Intuition. You can roll 1d4 and add it to a Wisdom check.\n"
        "Vigilant Guardian. You can swap places with a creature and take the hit instead. "
        "You can use this feature a number of times equal to your Proficiency Bonus and "
        "regain all expended uses when you finish a Long Rest.\n"
    )
    sentinel = {
        "type": "feature",
        "id": "doc-feat-mark-of-sentinel",
        "name": "Mark of Sentinel",
        "feature_type": "feat",
        "tag": "dragonmark",
        "rank": 1,
        "description": "Sentinel's Intuition. You can use this feature a number of times equal to your ...",
    }
    issues = profile.review_candidates([sentinel], source_chunks=[source])
    feature_text = [
        issue for issue in issues if issue["problem"].startswith("[feature-text]")
    ]
    assert len(feature_text) == 1
    assert "Sentinel's Intuition" in feature_text[0]["excerpt"]
    assert "Dragonmark Feat" in feature_text[0]["excerpt"]
    assert "Proficiency Bonus" in feature_text[0]["excerpt"]


def test_dnd_document_review_flags_truncation_and_borrowed_stat_blocks() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    source = (
        "LEVEL 3: MAPPING MAGIC\n"
        "You gain the following benefits.\n"
        "Illuminated Cartography. You can cast Faerie Fire without expending a spell slot, "
        "subject to the limits below.\n"
        "Portal Jump. On your turn, you can spend movement to teleport to an unoccupied "
        "space you can see.\n"
        "LEVEL 5: EXTRA ATTACK\n"
        "You can attack twice instead of once whenever you take the Attack action.\n"
        "STEEL DEFENDER Medium Construct, Neutral\n"
        "AC 12 + your Intelligence modifier\n"
    )
    mapping_magic = {
        "type": "feature",
        "id": "doc-feature-mapping-magic",
        "name": "Mapping Magic",
        "feature_type": "trait",
        "tag": "subclass:cartographer",
        "rank": 3,
        "description": (
            "You gain the following benefits. Illuminated Cartography. You can cast Faerie "
            "Fire without expending a spell slot, subject to the limits given in the "
            "continuation of this feature's text. (This excerpt prints only the opening "
            "line of this benefit.)"
        ),
    }
    extra_attack = {
        "type": "feature",
        "id": "doc-feature-battle-smith-extra-attack",
        "name": "Extra Attack",
        "feature_type": "trait",
        "tag": "subclass:battle-smith",
        "rank": 5,
        "description": (
            "You can attack twice instead of once whenever you take the Attack action.\n"
            "STEEL DEFENDER Medium Construct, Neutral\nAC 12 + your Intelligence modifier"
        ),
    }
    steel_defender = {
        "type": "feature",
        "id": "doc-feature-battle-smith-steel-defender",
        "name": "Steel Defender",
        "feature_type": "trait",
        "tag": "subclass:battle-smith",
        "rank": 3,
        "description": "Your Steel Defender. STEEL DEFENDER Medium Construct, Neutral.",
    }
    issues = profile.review_candidates(
        [mapping_magic, extra_attack, steel_defender], source_chunks=[source]
    )
    feature_text = [
        issue for issue in issues if issue["problem"].startswith("[feature-text]")
    ]
    by_id = {issue["definition"]["id"]: issue for issue in feature_text}
    assert set(by_id) == {
        "doc-feature-mapping-magic",
        "doc-feature-battle-smith-extra-attack",
    }
    assert "PORTAL JUMP" in by_id["doc-feature-mapping-magic"]["excerpt"].upper()
    assert "Steel Defender" in by_id["doc-feature-battle-smith-extra-attack"]["problem"]


def test_dnd_document_source_completion_recovers_truncated_feature_text() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    source = (
        "LEVEL 3: MAPPING MAGIC\n"
        "You gain the following benefits.\n"
        "Illuminated Cartography. You can cast Faerie Fire without spending a spell slot.\n"
        "Portal Jump. You can teleport to an unoccupied space you can see.\n"
        "You can't use this benefit if your Speed is O.\n"
        "LEVEL 5: EXTRA ATTACK\n"
        "You can attack twice instead of once.\n"
        "MARK OF SENTINEL\n"
        "Dragonmark Feat (Prerequisite: Eberron Campaign)\n"
        "You gain the following benefits.\n"
        "Sentinel's Intuition. You gain a bonus to initiative rolls equal to your "
        "Proficiency Bonus.\n"
        "Guardian's Shield. You can cast Shield without expending a spell slot.\n"
        "Vigilant Guardian. You can swap places with a creature and are hit by the "
        "attack instead. You can use this benefit a number of times equal to your "
        "Proficiency Bonus and regain all expended uses when you finish a Long Rest.\n"
        "MARK OF SENTINEL SPELLS\n"
        "Spell Level Spells\n"
    )
    mapping_magic = {
        "type": "feature",
        "id": "doc-feature-mapping-magic",
        "name": "Mapping Magic",
        "feature_type": "trait",
        "tag": "subclass:cartographer",
        "rank": 3,
        "description": (
            "You gain the following benefits. Illuminated Cartography. You can cast Faerie "
            "Fire without spending a spell slot."
        ),
    }
    mark_of_sentinel = {
        "type": "feature",
        "id": "doc-feature-mark-of-sentinel",
        "name": "Mark of Sentinel",
        "feature_type": "feat",
        "tag": "dragonmark",
        "rank": 1,
        "description": (
            "Dragonmark Feat. You gain the following benefits. Sentinel's Intuition. You "
            "gain a bonus to initiative rolls equal to your Proficiency Bonus. Guardian's "
            "Shield. You can cast Shield without expending a spell slot. Vigilant Guardian. "
            "You can swap places with a creature and are hit by the attack instead. You can "
            "use this benefit a number of times equal to your."
        ),
    }
    complete_feat = {
        "type": "feature",
        "id": "doc-feature-other-feat",
        "name": "Other Feat",
        "feature_type": "feat",
        "tag": "general",
        "rank": 1,
        "description": "You gain a +1 bonus to Armor Class.",
    }
    completed = profile.complete_from_source(
        [mapping_magic, mark_of_sentinel, complete_feat], [source]
    )
    by_id = {item["id"]: item for item in completed}
    mapping_text = by_id["doc-feature-mapping-magic"]["description"]
    assert "Portal Jump" in mapping_text
    assert "You can teleport to an unoccupied space you can see." in mapping_text
    assert "Speed is 0" in mapping_text
    sentinel_text = by_id["doc-feature-mark-of-sentinel"]["description"]
    assert "equal to your Proficiency Bonus" in sentinel_text
    assert "regain all expended uses when you finish a Long Rest" in sentinel_text
    assert "MARK OF SENTINEL SPELLS" not in sentinel_text
    assert by_id["doc-feature-other-feat"]["description"] == (
        "You gain a +1 bonus to Armor Class."
    )
    assert profile.review_candidates(completed, source_chunks=[source]) == []


def test_dnd_document_source_completion_reconciles_printed_spell_list() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    template = {
        "type": "template",
        "id": "doc-class-artificer",
        "kind": "class",
        "name": "Artificer",
        "description": "A class.",
        "features": [],
        "progression": {
            "casting": "half",
            "slot_table": "half",
            "spell_list": {
                "0": ["Acid Splash", "Fire Bolt"],
                "1": ["Cure Wounds", "Sleet Storm"],
                "2": ["Aid"],
                "3": ["Dispel Magic", "Flame Arrows", "Haste"],
            },
        },
    }
    source = (
        "ARTIFICER SPELL LIST\n"
        "This section presents the Artificer spell list. The spells are organized by "
        "spell level and then alphabetized, and each spell's school of magic is listed.\n"
        "Acid Splash Evocation\n"
        "Fire Bolt Evocation\n"
        "Cure Wounds Abjuration\n"
        "Create Food and Water Conjuration\n"
        "Aid Abjuration\n"
        "Blink Transmutation\n"
        "Dispel Magic Abjuration\n"
        "Elemental Weapon Transmutation\n"
        "Fly Transmutation\n"
        "Haste Transmutation\n"
        "Revivify Necromancy\n"
        "Water Breathing Transmutation\n"
        "Water Walk Transmutation\n"
        "LeveL 3: ALCHEMIST SPELLS\n"
        "When you reach an Artificer level specified in the Alchemist Spells table, "
        "you thereafter always have the listed spells prepared.\n"
    )
    completed = profile.complete_from_source(
        [template], [source], rule_set=_dnd_rules()
    )
    spell_list = completed[0]["progression"]["spell_list"]
    assert spell_list["1"] == ["Cure Wounds"]
    assert spell_list["3"] == [
        "Blink",
        "Create Food and Water",
        "Dispel Magic",
        "Elemental Weapon",
        "Fly",
        "Haste",
        "Revivify",
        "Water Breathing",
        "Water Walk",
    ]
    assert "Sleet Storm" not in [
        name for names in spell_list.values() for name in names
    ]
    assert "Flame Arrows" not in [
        name for names in spell_list.values() for name in names
    ]


def test_dnd_document_finalization_cleans_ocr_and_placeholder_notes() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    finalized = profile.finalize_candidates(
        [
            {
                "type": "feature",
                "id": "doc-feature-armorer-tools",
                "name": "Tools of the Trade",
                "description": (
                    "nUHeLASS You gain the following benefits. JOHN GRELLO  Armor Training. "
                    "You gain training with Heavy armor."
                ),
            },
            {
                "type": "feature",
                "id": "doc-feature-arcane-jolt",
                "name": "Arcane Jolt",
                "description": (
                    "When your Steel Defender hits, you can deal extra damage. (The opening "
                    "rules text of this feature appears elsewhere in the source; the portion "
                    "above is what this excerpt prints.)"
                ),
            },
            {
                "type": "feature",
                "id": "doc-feature-extra-attack",
                "name": "Extra Attack",
                "description": (
                    "You can attack twice instead of once. Va STEEL DEFENDER Medium Construct, "
                    "Neutral AC 12"
                ),
            },
            {
                "type": "feature",
                "id": "doc-feature-steel-defender",
                "name": "Steel Defender",
                "description": (
                    "Your companion. STEEL DEFENDER Medium Construct, Neutral AC 12"
                ),
            },
        ]
    )
    by_id = {item["id"]: item for item in finalized}
    assert by_id["doc-feature-armorer-tools"]["description"].startswith(
        "You gain the following benefits."
    )
    assert "JOHN GRELLO" not in by_id["doc-feature-armorer-tools"]["description"]
    assert "appears elsewhere" not in by_id["doc-feature-arcane-jolt"]["description"]
    assert by_id["doc-feature-extra-attack"]["description"] == (
        "You can attack twice instead of once."
    )
    assert "STEEL DEFENDER" in by_id["doc-feature-steel-defender"]["description"]


def test_dnd_document_normalizes_class_subclass_list() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    definitions = [
        {
            "type": "template",
            "id": "doc-class-artificer",
            "kind": "class",
            "name": "Artificer",
            "description": "A class.",
            "progression": {"subclasses": ["doc-feature-artificer-subclass"]},
        },
        {
            "type": "feature",
            "id": "doc-feature-artificer-subclass",
            "name": "Artificer Subclass",
            "feature_type": "trait",
            "tag": "subclass",
            "rank": 3,
            "description": "Choose a subclass.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist",
            "name": "Alchemist",
            "feature_type": "trait",
            "tag": "subclass",
            "rank": 3,
            "description": "An Alchemist subclass.",
        },
        {
            "type": "feature",
            "id": "doc-feature-battle-smith",
            "name": "Battle Smith",
            "feature_type": "trait",
            "tag": "subclass",
            "rank": 3,
            "description": "A Battle Smith subclass.",
        },
    ]
    normalized = {
        item["id"]: item for item in profile.normalize_candidates(definitions)
    }
    assert normalized["doc-class-artificer"]["progression"]["subclasses"] == [
        "doc-feature-alchemist",
        "doc-feature-battle-smith",
    ]


def test_dnd_document_completion_adds_missing_subclass_features_from_source() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    marker = {
        "type": "feature",
        "id": "doc-feature-battle-smith",
        "name": "Battle Smith",
        "feature_type": "trait",
        "tag": "subclass",
        "rank": 3,
        "description": (
            "Artificer Subclass: Battle Smith. Command a Construct Guardian. A Battle "
            "Smith combines protection and artifice."
        ),
    }
    source = (
        "BATTLE SMITH\n"
        "Command a Construct Guardian\n"
        "A Battle Smith is a combination of protector and medic.\n"
        "LEVEL 3: TOOLS OF THE TRADE\n"
        "You gain the following benefits.\n"
        "Tool Proficiency. You gain proficiency with Smith's Tools. If you already have "
        "this proficiency, you gain proficiency with one other type of Artisan's Tools.\n"
        "LeveL 5: EXTRA ATTACK\n"
        "You can attack twice instead of once whenever you take the Attack action.\n"
    )
    completed = profile.complete_from_source([marker], [source])
    by_name = {
        str(item.get("name")): item
        for item in completed
        if str(item.get("type")) == "feature"
    }
    assert "Tools of the Trade" in by_name
    tools = by_name["Tools of the Trade"]
    assert tools["tag"] == "subclass:battle-smith"
    assert tools["rank"] == 3
    assert tools["tool_training"] == ["Smith's Tools"]
    assert "Smith's Tools" in tools["description"]
    assert "Extra Attack" in by_name
    extra = by_name["Extra Attack"]
    assert extra["tag"] == "subclass:battle-smith"
    assert extra["rank"] == 5
    assert extra["attacks_per_turn"] == 2

    again = profile.complete_from_source(completed, [source])
    assert len(again) == len(completed)


def test_dnd_document_review_flags_missing_printed_subclass_features() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    marker = {
        "type": "feature",
        "id": "doc-feature-battle-smith",
        "name": "Battle Smith",
        "feature_type": "trait",
        "tag": "subclass",
        "rank": 3,
        "description": (
            "Artificer Subclass: Battle Smith. Command a Construct Guardian. A Battle "
            "Smith combines protection and artifice."
        ),
    }
    source = (
        "BATTLE SMITH\n"
        "Command a Construct Guardian\n"
        "A Battle Smith is a combination of protector and medic.\n"
        "LEVEL 3: TOOLS OF THE TRADE\n"
        "You gain the following benefits. Tool Proficiency. You gain proficiency with "
        "Smith's Tools.\n"
        "LeveL 5: EXTRA ATTACK\n"
        "You can attack twice instead of once whenever you take the Attack action.\n"
        "LEVEL 9: ARCANE JOLT\n"
        "When you or your Steel Defender hits a target, you can expend a spell slot.\n"
    )
    companion = {
        "type": "feature",
        "id": "doc-feature-arcane-jolt",
        "name": "Arcane Jolt (Battle Smith)",
        "feature_type": "trait",
        "tag": "subclass:battle-smith",
        "rank": 9,
        "description": "When you or your Steel Defender hits a target, you can expend a spell slot.",
    }
    issues = profile.review_candidates([marker, companion], source_chunks=[source])
    missing = [issue for issue in issues if issue["problem"].startswith("[subclass-features]")]
    problems = " ".join(issue["problem"] for issue in missing)
    assert "TOOLS OF THE TRADE" in problems.upper()
    assert "EXTRA ATTACK" in problems.upper()
    assert "ARCANE JOLT" not in problems.upper()
    assert all(issue["definition"]["id"] == "doc-feature-battle-smith" for issue in missing)
    excerpts = " ".join(issue.get("excerpt", "") for issue in missing).upper()
    assert "SMITH'S TOOLS" in excerpts or "SMITHS TOOLS" in excerpts

    complete = [
        marker,
        companion,
        {
            "type": "feature",
            "id": "doc-feature-battle-smith-tools",
            "name": "Tools of the Trade (Battle Smith)",
            "feature_type": "trait",
            "tag": "subclass:battle-smith",
            "rank": 3,
            "description": "You gain proficiency with Smith's Tools.",
            "tool_training": ["Smith's Tools"],
        },
        {
            "type": "feature",
            "id": "doc-feature-battle-smith-extra-attack",
            "name": "Extra Attack (Battle Smith)",
            "feature_type": "trait",
            "tag": "subclass:battle-smith",
            "rank": 5,
            "description": "You can attack twice instead of once.",
        },
    ]
    assert not [
        issue
        for issue in profile.review_candidates(complete, source_chunks=[source])
        if issue["problem"].startswith("[subclass-features]")
    ]


def test_dnd_document_review_spell_list_excerpt_prefers_the_printed_table() -> None:
    profile = dnd_srd_2024.DndDocumentProfile()
    template = {
        "type": "template",
        "id": "doc-class-test",
        "kind": "class",
        "name": "Test",
        "description": "A test class.",
        "features": [],
        "progression": {"casting": "half", "slot_table": "half"},
    }
    source = (
        "The spells appear in the Test spell list later in the class's description.\n"
        "Spellcasting. Cantrips. You know two Test cantrips of your choice.\n"
        "TEST SPELL LIST\n"
        "CANTRIPS (LEVEL 0 TEST SPELLS)\nAcid Splash Evocation\n"
        "LEVEL 1 TEST SPELLS\nCure Wounds Abjuration\n"
        "LEVEL 2 TEST SPELLS\nAid Abjuration\n"
        "LEVEL 3 TEST SPELLS\nBlink Transmutation\n"
        "LEVEL 4 TEST SPELLS\nFreedom of Movement Abjuration\n"
        "LEVEL 5 TEST SPELLS\nAnimate Objects Transmutation\n"
    )
    issues = profile.review_candidates([template], source_chunks=[source])
    spell_issues = [issue for issue in issues if issue["problem"].startswith("[spell-list]")]
    assert len(spell_issues) == 1
    excerpt = spell_issues[0]["excerpt"]
    assert "TEST SPELL LIST" in excerpt
    assert "LEVEL 3 TEST SPELLS" in excerpt
    assert "LEVEL 5 TEST SPELLS" in excerpt


def test_a_save_uses_the_dc_and_reports_the_total(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _wizard(app, client_factory)
    passed = dnd_srd_2024.roll_save("Wren", "dex", 12, "a falling rock", ctx, roll=12)
    assert passed["bonus"] == 2  # +2 Dexterity; a wizard is not proficient in Dexterity saves
    assert passed["total"] == 14 and passed["passed"]
    failed = dnd_srd_2024.roll_save("Wren", "str", 15, "a shove", ctx, roll=10)
    assert failed["bonus"] == -1 and not failed["passed"]
    with Session(client.app.state.engine) as db:
        saved = [
            decode(row) for row in events_since(db, campaign_id) if row.kind == CharacterSaved.kind
        ]
    visible = [event.render() for event in saved if isinstance(event, CharacterSaved)]
    assert any("12 + 2 = 14" in text and "against DC 12" in text for text in visible)
    assert any("10 - 1 = 9" in text and "against DC 15" in text for text in visible)


def test_death_saves_and_hit_dice(app: FastAPI, client_factory: Callable[[], TestClient]) -> None:
    client, campaign_id, ctx = _wizard(app, client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.harm_character("Wren", "hp", 99, "a test fall")
    first = dnd_srd_2024.death_save("Wren", ctx, roll=9)
    assert first["failures"] == 1 and first["outcome"] == "failure"
    assert dnd_srd_2024.death_save("Wren", ctx, roll=10)["successes"] == 1
    healed_result = tools.heal_character("Wren", 7)
    assert healed_result["recovered"] is True
    healed = character_named(app, campaign_id, "Wren")
    assert not healed.defeated
    assert healed.counters["hit_dice"] == 1
    tools.harm_character("Wren", "hp", 3, "a test cut")
    spent = dnd_srd_2024.spend_hit_die("Wren", ctx)
    assert spent["hit_dice_left"] == 0


def test_subclass_and_ability_score_choices_apply(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _wizard(app, client_factory)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    for amount in (300, 600, 1800):
        tools.adjust_counter("Wren", "xp", amount)
        dnd_srd_2024.apply_level_up("Wren", ctx)
    after = character_named(app, campaign_id, "Wren")
    assert after.counters["level"] == 4
    page = level_up_service.page_view(client.app.state.engine, campaign_id, rules, world, "Wren")
    assert page is not None and page.kind == level_up_service.PICKS
    picks = {pick["id"]: pick for pick in page.picks}
    assert picks["subclass"]["available"] == 1
    assert picks["asi"]["available"] == 1
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {"pick-subclass-0": "subclass-evoker"},
        "Wren",
    )
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {
            "pick-asi-0": "feat-ability-score-improvement",
            "feature-choice-feat-ability-score-improvement-first-0": "int",
            "feature-choice-feat-ability-score-improvement-second-0": "int",
        },
        "Wren",
    )
    final = character_named(app, campaign_id, "Wren")
    assert "subclass-evoker" in final.features
    assert final.stats["int"] == 15 + 1 + 2  # sage background +1, ASI +2
    assert "feat-ability-score-improvement" in final.features


def test_a_constitution_increase_raises_hit_points_at_every_level(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _wizard(app, client_factory)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    for amount in (300, 600, 1800):
        tools.adjust_counter("Wren", "xp", amount)
        dnd_srd_2024.apply_level_up("Wren", ctx)
    before = character_named(app, campaign_id, "Wren")
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {
            "pick-asi-0": "feat-ability-score-improvement",
            "feature-choice-feat-ability-score-improvement-first-0": "con",
            "feature-choice-feat-ability-score-improvement-second-0": "con",
        },
        "Wren",
    )
    after = character_named(app, campaign_id, "Wren")
    assert after.stats["con"] == before.stats["con"] + 2
    # The Constitution modifier rises by 1, which adds 1 hit point for each of the 4 levels.
    assert after.stats["hp"] == before.stats["hp"] + 4


def test_a_long_rest_restores_slots_and_hit_dice(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _wizard(app, client_factory)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {
            "pick-cantrips-0": "spell-fire-bolt",
            "pick-cantrips-1": "spell-light",
            "pick-cantrips-2": "spell-mage-hand",
            "pick-spells-0": "spell-magic-missile",
            "pick-spells-1": "spell-shield",
            "pick-spells-2": "spell-sleep",
            "pick-spells-3": "spell-thunderwave",
            "pick-spells-4": "spell-detect-magic",
            "pick-spells-5": "spell-fog-cloud",
        },
        "Wren",
    )
    dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.rest("long", advance_clock=True)
    after = character_named(app, campaign_id, "Wren")
    assert after.counters["slot_1"] == 2
    assert after.counters["hit_dice"] == 1


def test_a_bestiary_monster_is_created_from_its_statblock(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, _ctx = _wizard(app, client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave Mouth", "A low cave in a mossy hill.")
    tools.create_monster("Goblin", "Cave Mouth", template="monster-goblin-warrior")
    goblin = character_named(app, campaign_id, "Goblin")
    assert goblin.stats["hp"] == 10
    assert goblin.stats["attack_bonus"] == 4
    assert goblin.armor == 15
    assert goblin.attacks["Scimitar"] == "1d6+2"
    assert goblin.attacks["Shortbow"] == "1d6+2"
    save = dnd_srd_2024.roll_save("Goblin", "dex", 10, "a test", _ctx, roll=1)
    assert save["bonus"] == 2


def test_an_npc_template_refuses_stats_and_unknown_templates(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, _ctx = _wizard(app, client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.create_location("Cave Mouth", "A low cave in a mossy hill.")

    with pytest.raises(InvalidInput, match="published statblock"):
        tools.create_npc(
            "Grub",
            "Cave Mouth",
            "A goblin sentry.",
            template="monster-goblin-warrior",
            character={"stats": {"str": 10}},
        )
    with pytest.raises(InvalidInput, match="no bestiary statblock"):
        tools.create_npc("Grub", "Cave Mouth", "A goblin sentry.", template="not-a-thing")


def _standard_stats() -> dict[str, str]:
    return {
        "stat-str": "15",
        "stat-dex": "14",
        "stat-con": "13",
        "stat-int": "12",
        "stat-wis": "10",
        "stat-cha": "8",
        "campaign-xp_rate": "Standard",
        "template-species": "human",
    }


def _cleric_fields() -> dict[str, str]:
    return {
        **_standard_stats(),
        "template-background": "acolyte",
        "template-class": "cleric",
        "pick-skill-class_skills-0": "history",
        "pick-skill-class_skills-1": "medicine",
        "pick-feature-divine_order-0": "divine-order-protector",
        "feature-choice-background-asi-acolyte-scores-0": "int",
        "feature-choice-background-asi-acolyte-scores-1": "wis",
        "feature-choice-background-asi-acolyte-scores-2": "cha",
    }


def _sorcerer_fields() -> dict[str, str]:
    return {
        **_standard_stats(),
        "template-background": "sage",
        "template-class": "sorcerer",
        "pick-skill-class_skills-0": "insight",
        "pick-skill-class_skills-1": "religion",
        "feature-choice-background-asi-sage-scores-0": "int",
        "feature-choice-background-asi-sage-scores-1": "wis",
        "feature-choice-background-asi-sage-scores-2": "con",
    }


def _warlock_fields() -> dict[str, str]:
    return {
        **_standard_stats(),
        "template-background": "criminal",
        "template-class": "warlock",
        "pick-skill-class_skills-0": "arcana",
        "pick-skill-class_skills-1": "religion",
        "feature-choice-background-asi-criminal-scores-0": "dex",
        "feature-choice-background-asi-criminal-scores-1": "int",
        "feature-choice-background-asi-criminal-scores-2": "con",
    }


def _druid_fields() -> dict[str, str]:
    return {
        **_standard_stats(),
        "template-background": "sage",
        "template-class": "druid",
        "pick-skill-class_skills-0": "nature",
        "pick-skill-class_skills-1": "perception",
        "feature-choice-background-asi-sage-scores-0": "int",
        "feature-choice-background-asi-sage-scores-1": "wis",
        "feature-choice-background-asi-sage-scores-2": "con",
    }


def _class_campaign(
    client_factory: Callable[[], TestClient], name: str, fields: dict[str, str]
) -> tuple[TestClient, int, Any]:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    create_character_direct(client, campaign_id, name=name, fields=fields)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    return client, campaign_id, ctx


def test_a_background_can_use_the_plus_two_plus_one_ability_mode(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        key: value
        for key, value in _fields().items()
        if not key.startswith("feature-choice-background-asi-soldier-scores-")
    }
    fields.update(
        {
            "feature-choice-background-asi-soldier-scores-mode": "1",
            "feature-choice-background-asi-soldier-scores-0": "str",
            "feature-choice-background-asi-soldier-scores-1": "dex",
        }
    )
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    fighter = character_named(app, campaign_id, "Rook")
    assert fighter.stats["str"] == 17  # 15 +2
    assert fighter.stats["dex"] == 15  # 14 +1


def test_human_skillful_and_versatile_grant_a_skill_and_an_origin_feat(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {
        **_fields(),
        "pick-skill-skillful-0": "arcana",
        "pick-feature-versatile-0": "feat-magic-initiate",
        "feature-choice-feat-magic-initiate-list-0": "cleric",
        "feature-choice-feat-magic-initiate-cantrips-0": "spell-guidance",
        "feature-choice-feat-magic-initiate-cantrips-1": "spell-resistance",
        "feature-choice-feat-magic-initiate-spell-0": "spell-bless",
        "feature-choice-feat-magic-initiate-ability-0": "wis",
    }
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    fighter = character_named(app, campaign_id, "Rook")
    assert fighter.skills["arcana"] == 2  # Human Skillful
    assert fighter.features["feat-magic-initiate"] == 1
    assert fighter.features["spell-guidance"] == 1
    assert fighter.features["spell-resistance"] == 1
    assert fighter.features["spell-bless"] == 1


def test_dwarven_toughness_adds_hit_points_at_creation_and_level_up(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    fields = {**_fields(), "template-species": "dwarf"}
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    initial = character_named(app, campaign_id, "Rook")
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.adjust_counter("Rook", "xp", 300)
    dnd_srd_2024.apply_level_up("Rook", ctx)
    levelled = character_named(app, campaign_id, "Rook")
    assert levelled.stats["hp"] >= initial.stats["hp"] + 9  # d10 average 6 + Con 2 + Toughness 1


def test_a_druid_always_has_speak_with_animals_prepared(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    _client, _campaign_id, ctx = _class_campaign(client_factory, "Sela", _druid_fields())
    result = dnd_srd_2024.cast_spell("Sela", "spell-speak-with-animals", ctx)
    assert result["spell"] == "Speak with Animals"


def test_armor_training_refuses_armor_a_class_cannot_wear(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, _ctx = _class_campaign(client_factory, "Wren", _wizard_fields())
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.give_item("Wren", "Chain Mail")
    with pytest.raises(InvalidInput, match="not trained"):
        tools.equip_armor("Wren", "Chain Mail")


def test_inventory_links_items_to_the_compendium_without_dumping_descriptions(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.give_item("Rook", "Longsword")
    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'data-inventory-name="Longsword"' in page
    start = page.index('data-inventory-name="Longsword"')
    card = page[start : page.index("</button>", start)]
    assert "Longsword" in card
    assert "Sap. If you hit" not in card
    response = client.get(
        f"/campaigns/{campaign_id}/inventory/item",
        params={"character": "Rook", "item": "Longsword"},
    )
    assert response.status_code == 200
    assert 'data-view-link="compendium"' in response.text
    assert "Open in the compendium" in response.text
    assert "Sap. If you hit" in response.text


def test_a_poisoned_character_has_disadvantage_on_attacks_and_checks(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, _ctx = _class_campaign(client_factory, "Rook", _fields())
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.add_condition("Rook", "poisoned", "a test poison")
    fighter = character_named(app, campaign_id, "Rook")
    conditions = tools.conditions
    assert condition_roll_mode(fighter, conditions, "attack") == "disadvantage"
    assert condition_roll_mode(fighter, conditions, "check") == "disadvantage"


def test_class_resources_are_spent_and_refilled_by_rests(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    pc = character_named(app, campaign_id, "Rook")
    assert pc.counters["second_wind"] == 2
    dnd_srd_2024.use_class_resource("Rook", "second_wind", ctx)
    assert character_named(app, campaign_id, "Rook").counters["second_wind"] == 1
    dnd_srd_2024.use_class_resource("Rook", "second_wind", ctx)
    tools.rest("short", advance_clock=True)
    assert character_named(app, campaign_id, "Rook").counters["second_wind"] == 1
    tools.rest("long", advance_clock=True)
    assert character_named(app, campaign_id, "Rook").counters["second_wind"] == 2


def test_a_cleric_prepares_every_spell_chosen_at_creation(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """Each new spell joins the prepared list; learning the next one must not stop after the
    first because the comparison shares the stored list."""
    client, campaign_id, _ctx = _class_campaign(client_factory, "Cleric", _cleric_fields())
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {
            "pick-spells-0": "spell-guiding-bolt",
            "pick-spells-1": "spell-healing-word",
            "pick-spells-2": "spell-bless",
            "pick-spells-3": "spell-shield-of-faith",
            "pick-cantrips-0": "spell-sacred-flame",
            "pick-cantrips-1": "spell-guidance",
            "pick-cantrips-2": "spell-light",
        },
        "Cleric",
    )
    pc = character_named(app, campaign_id, "Cleric")
    assert pc.marks["prepared"] == [
        "spell-guiding-bolt",
        "spell-healing-word",
        "spell-bless",
        "spell-shield-of-faith",
    ]


def test_divine_order_and_life_domain_spells(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _class_campaign(client_factory, "Cleric", _cleric_fields())
    pc = character_named(app, campaign_id, "Cleric")
    assert "divine-order-protector" in pc.features
    assert pc.counters["channel_divinity"] == 0
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    for amount in (300, 600):
        tools.adjust_counter("Cleric", "xp", amount)
        dnd_srd_2024.apply_level_up("Cleric", ctx)
    leveled = character_named(app, campaign_id, "Cleric")
    assert leveled.counters["channel_divinity"] == 2
    page = level_up_service.page_view(client.app.state.engine, campaign_id, rules, world, "Cleric")
    assert page is not None and page.kind == level_up_service.PICKS
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {"pick-subclass-0": "subclass-life-domain"},
        "Cleric",
    )
    after = character_named(app, campaign_id, "Cleric")
    assert "spell-bless" in after.features and "spell-aid" in after.features
    assert "spell-bless" in after.marks["always_prepared"]
    dnd_srd_2024.prepare_spells("Cleric", ["cure-wounds"], ctx)
    cast = dnd_srd_2024.cast_spell("Cleric", "bless", ctx, targets=["Cleric"])
    assert cast["slot_level"] == 1


def test_metamagic_and_invocations_are_chosen_from_options(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    sorcerer_client, sorcerer_id, sorcerer_ctx = _class_campaign(
        client_factory, "Sorcerer", _sorcerer_fields()
    )
    tools = tools_for(sorcerer_client.app, sorcerer_id, rule_set="dnd-srd-2024")
    rules = _dnd_rules()
    world = sorcerer_client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    tools.adjust_counter("Sorcerer", "xp", 300)
    dnd_srd_2024.apply_level_up("Sorcerer", sorcerer_ctx)
    assert character_named(app, sorcerer_id, "Sorcerer").counters["metamagic_picks"] == 2
    level_up_service.apply_page(
        sorcerer_client.app.state.engine,
        sorcerer_id,
        rules,
        world,
        {
            "pick-metamagic-0": "metamagic-careful-spell",
            "pick-metamagic-1": "metamagic-distant-spell",
        },
        "Sorcerer",
    )
    sorcerer = character_named(app, sorcerer_id, "Sorcerer")
    assert "metamagic-careful-spell" in sorcerer.features
    assert "metamagic-distant-spell" in sorcerer.features

    warlock_client, warlock_id, _ctx = _class_campaign(client_factory, "Warlock", _warlock_fields())
    assert character_named(app, warlock_id, "Warlock").counters["invocation_picks"] == 1
    level_up_service.apply_page(
        warlock_client.app.state.engine,
        warlock_id,
        rules,
        warlock_client.app.state.content.world_content("testhollow", "dnd-srd-2024"),
        {"pick-invocations-0": "invocation-armor-of-shadows"},
        "Warlock",
    )
    warlock = character_named(app, warlock_id, "Warlock")
    assert "invocation-armor-of-shadows" in warlock.features


def test_attunement_tracks_carried_magic_items(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    tools.give_item("Rook", "Amulet of Health")
    result = dnd_srd_2024.attune_item("Rook", "Amulet of Health", ctx)
    assert result["attuned"] == ["Amulet of Health"]
    assert character_named(app, campaign_id, "Rook").marks["attuned"] == ["Amulet of Health"]
    ended = dnd_srd_2024.unattune_item("Rook", "Amulet of Health", ctx)
    assert ended["attuned"] == []


def test_circle_of_the_land_chooses_its_land_spells(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _class_campaign(client_factory, "Druid", _druid_fields())
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    for amount in (300, 600):
        tools.adjust_counter("Druid", "xp", amount)
        dnd_srd_2024.apply_level_up("Druid", ctx)
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {"pick-subclass-0": "subclass-circle-of-the-land"},
        "Druid",
    )
    result = dnd_srd_2024.choose_land("Druid", "arid", ctx)
    assert "spell-burning-hands" in result["spells"]
    after = character_named(app, campaign_id, "Druid")
    assert after.marks["land"] == "arid"
    assert "spell-burning-hands" in after.marks["always_prepared"]
    assert "spell-burning-hands" in after.features


def test_a_fighter_chooses_the_champion_and_gains_its_level_three_features(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    rules = _dnd_rules()
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    ctx = level_up_service.tool_context(client.app.state.engine, campaign_id, rules, world)
    tools = tools_for(client.app, campaign_id, rule_set="dnd-srd-2024")
    for amount in (300, 600):
        tools.adjust_counter("Rook", "xp", amount)
        dnd_srd_2024.apply_level_up("Rook", ctx)
    page = level_up_service.page_view(client.app.state.engine, campaign_id, rules, world, "Rook")
    assert page is not None and page.kind == level_up_service.PICKS
    picks = {pick["id"]: pick for pick in page.picks}
    assert picks["subclass"]["available"] == 1
    assert [option["id"] for option in picks["subclass"]["options"]] == ["subclass-champion"]
    level_up_service.apply_page(
        client.app.state.engine,
        campaign_id,
        rules,
        world,
        {"pick-subclass-0": "subclass-champion"},
        "Rook",
    )
    after = character_named(app, campaign_id, "Rook")
    assert after.counters["subclass_picks"] == 0
    assert "subclass-champion" in after.features
    assert "subclass-champion-improved-critical" in after.features
    assert "subclass-champion-remarkable-athlete" in after.features
    # Level 7's Additional Fighting Style is not part of the level-3 grant.
    assert "subclass-champion-additional-fighting-style" not in after.features


def test_level_up_keeps_spent_spell_slots_spent(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.cast_spell("Wren", "magic-missile", ctx)
    before = character_named(app, campaign_id, "Wren")
    assert before.counters["slot_1"] == 1
    rules = rules_for("dnd-srd-2024")
    world = client.app.state.content.world_content("testhollow", "dnd-srd-2024")
    level_up_service.debug_grant(
        client.app.state.engine, campaign_id, rules, world, "xp", "Wren", 300
    )

    dnd_srd_2024.apply_level_up("Wren", ctx)

    after = character_named(app, campaign_id, "Wren")
    assert after.counters["slot_1"] == 2
