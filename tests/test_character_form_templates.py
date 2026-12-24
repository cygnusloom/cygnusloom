from __future__ import annotations

import json
import random
from collections.abc import Callable
from dataclasses import replace
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import FormData

from cygnusloom.content.character import (
    FeatPick,
    TableOption,
    build_character,
    check_choices,
    resolve,
)
from cygnusloom.content.definitions import Definition
from cygnusloom.services.common import InvalidInput
from cygnusloom.web.character_form import creation_view, submission_from_form
from tests.test_campaigns import _new_campaign, _signed_in


def _template(ident: str, kind: str, **data) -> Definition:
    return Definition(
        "template",
        ident,
        {
            "type": "template",
            "id": ident,
            "kind": kind,
            "name": ident,
            "description": ident,
            **data,
        },
    )


def _generic_spec():
    return build_character(
        [
            _template(
                "dual",
                "role",
                template_requirements=[
                    {
                        "kinds": ["first_domain", "second_domain"],
                        "distinct": True,
                        "missing_message": "choose two domains",
                        "duplicate_message": "choose different domains",
                    }
                ],
            ),
            _template("single", "role"),
            _template("north", "culture"),
            _template("south", "culture"),
            _template(
                "fire_first",
                "first_domain",
                compatible_with={"role": ["dual"], "culture": ["north"]},
                choice_key="fire",
            ),
            _template("open_first", "first_domain"),
            _template(
                "water_second",
                "second_domain",
                compatible_with={"role": ["dual"], "culture": ["north"]},
                choice_key="water",
            ),
            _template(
                "fire_second",
                "second_domain",
                compatible_with={"role": ["dual"], "culture": ["north"]},
                choice_key="fire",
            ),
            _template("open_second", "second_domain"),
        ],
        {},
        {},
        "generic-form-test",
    )


def _reciprocal_spec():
    return build_character(
        [
            _template(
                "voyager",
                "profession",
                compatible_with={"heritage": ["coastal"]},
            ),
            _template(
                "scholar",
                "profession",
                compatible_with={"heritage": ["academy"]},
            ),
            _template(
                "coastal",
                "heritage",
                compatible_with={"profession": ["voyager"]},
            ),
            _template(
                "academy",
                "heritage",
                compatible_with={"profession": ["scholar"]},
            ),
        ],
        {},
        {},
        "reciprocal-form-test",
    )


def _skill_spec():
    return build_character(
        [
            Definition("skill", "lore", {"type": "skill", "id": "lore", "name": "Lore"}),
            Definition(
                "skill", "survival", {"type": "skill", "id": "survival", "name": "Survival"}
            ),
            Definition("skill", "craft", {"type": "skill", "id": "craft", "name": "Craft"}),
            _template(
                "adept",
                "calling",
                skills={"lore": 1},
                skill_picks=[
                    {"id": "basic_training", "count": 2, "table": "skills", "max_level": 0}
                ],
            ),
            _template(
                "settler",
                "heritage",
                skills={"lore": 1},
                skill_picks=[
                    {"id": "field_training", "count": 1, "table": "skills", "max_level": 1}
                ],
            ),
        ],
        {
            "skills": (
                TableOption(name=None, description="lore"),
                TableOption(name=None, description="survival"),
                TableOption(name=None, description="craft"),
            )
        },
        {"skills": "Skills"},
        "skill-form-test",
        skill_progression={
            "untrained": -1,
            "first_level": 0,
            "creation_maximum": 2,
            "maximum": 4,
        },
    )


def _standard_spec(*, swap: str | None = None):
    return build_character(
        [
            Definition(
                "stat",
                ident,
                {
                    "type": "stat",
                    "id": ident,
                    "name": ident.title(),
                    "formula": "3d6",
                    "swap_group": "attributes",
                    "standard": standard,
                    **({"swap": swap} if swap else {}),
                },
            )
            for ident, standard in (("str", 15), ("dex", 14), ("con", 13))
        ],
        {},
        {},
        "standard-form-test",
    )


def _generic_form(*, role: str = "dual", culture: str = "north") -> FormData:
    return FormData(
        [
            ("template-role", role),
            ("template-culture", culture),
            ("template-first_domain", "fire_first"),
            ("template-second_domain", "water_second"),
        ]
    )


def test_creation_view_exposes_a_standard_array_in_stat_order():
    view = creation_view(_standard_spec(), {"str": 8, "dex": 9, "con": 10})

    assert view["can_reroll"] is True
    assert view["can_standard"] is True
    assert view["free_swap"] is False
    assert [stat["standard"] for stat in view["stats"]] == [15, 14, 13]
    assert [stat["swap"] for stat in view["stats"]] == ["one", "one", "one"]


def test_creation_view_exposes_a_free_swap_group():
    view = creation_view(_standard_spec(swap="any"), {"str": 8, "dex": 9, "con": 10})

    assert view["free_swap"] is True
    assert [stat["swap"] for stat in view["stats"]] == ["any", "any", "any"]


def test_creation_view_exposes_generic_compatibility_requirements_and_choice_keys():
    spec = _generic_spec()
    view = creation_view(spec, {})
    templates = {
        template["id"]: template for kind in view["kinds"] for template in kind["templates"]
    }

    assert templates["fire_first"]["compatible_with"] == {
        "role": ["dual"],
        "culture": ["north"],
    }
    assert templates["fire_first"]["choice_key"] == "fire"
    assert templates["fire_second"]["choice_key"] == "fire"
    assert templates["open_first"]["choice_key"] == "open_first"
    assert templates["dual"]["template_requirements"] == [
        {
            "kinds": ["first_domain", "second_domain"],
            "distinct": True,
            "missing_message": "choose two domains",
            "duplicate_message": "choose different domains",
        }
    ]


def test_form_submission_accepts_non_class_gates_with_all_restrictions_satisfied():
    spec = _generic_spec()
    submitted = submission_from_form(spec, _generic_form())

    assert submitted["templates"] == {
        "culture": "north",
        "first_domain": "fire_first",
        "role": "dual",
        "second_domain": "water_second",
    }
    check_choices(spec, submitted)


@pytest.mark.parametrize(
    ("role", "culture"),
    [("dual", "south"), ("single", "north")],
)
def test_form_submission_rejects_a_template_when_any_gate_disallows_it(role: str, culture: str):
    with pytest.raises(InvalidInput, match="cannot be chosen"):
        submission_from_form(_generic_spec(), _generic_form(role=role, culture=culture))


def test_reciprocal_template_gates_allow_a_complete_pair_and_require_the_gate():
    spec = _reciprocal_spec()
    submitted = submission_from_form(
        spec,
        FormData([("template-profession", "voyager"), ("template-heritage", "coastal")]),
    )

    assert submitted["templates"] == {"heritage": "coastal", "profession": "voyager"}
    check_choices(spec, submitted)
    with pytest.raises(InvalidInput, match="Choose a heritage"):
        submission_from_form(spec, FormData([("template-profession", "voyager")]))


def test_unrequired_optional_template_kind_can_be_left_blank():
    spec = replace(
        build_character(
            [_template("warrior", "profession"), _template("mage", "tradition")],
            {},
            {},
            "optional-form-test",
        ),
        optional_kinds=("tradition",),
    )

    submitted = submission_from_form(
        spec,
        FormData([("template-profession", "warrior")]),
    )

    assert submitted["templates"] == {"profession": "warrior"}


def test_creation_view_lists_only_starting_class_features():
    def feature(ident: str, name: str, rank: int) -> Definition:
        return Definition(
            "feature",
            ident,
            {
                "type": "feature",
                "id": ident,
                "name": name,
                "feature_type": "trait",
                "tag": "class:artificer",
                "rank": rank,
                "description": f"{name} description.",
            },
        )

    spec = build_character(
        [
            feature("artificer-spellcasting", "Spellcasting", 1),
            feature("artificer-replicate", "Replicate Magic Item", 2),
            Definition(
                "template",
                "artificer",
                {
                    "type": "template",
                    "id": "artificer",
                    "kind": "class",
                    "name": "Artificer",
                    "description": "A master of invention.",
                    "features": ["artificer-spellcasting", "artificer-replicate"],
                },
            ),
        ],
        {},
        {},
        "class-feature-form-test",
    )

    view = creation_view(spec, {})
    template = next(
        item
        for kind in view["kinds"]
        for item in kind["templates"]
        if item["id"] == "artificer"
    )

    assert template["features"] == ["artificer-spellcasting"]
    assert template["feature_choice_defaults"] == {}
    summary = " ".join(template["grants"])
    assert "Spellcasting" in summary
    assert "Replicate Magic Item" not in summary


def test_creation_view_exposes_skill_grants_progression_and_pick_caps():
    view = creation_view(_skill_spec(), {})
    templates = {
        template["id"]: template for kind in view["kinds"] for template in kind["templates"]
    }

    assert view["skill_progression"] == {"first_level": 0, "creation_maximum": 2}
    assert templates["adept"]["skill_grants"] == {"lore": 1}
    assert templates["adept"]["skill_picks"][0]["max_level"] == 0
    assert templates["settler"]["skill_grants"] == {"lore": 1}
    assert templates["settler"]["skill_picks"][0]["max_level"] == 1


def test_form_submission_preserves_manual_skill_picks_that_reach_each_cap():
    spec = _skill_spec()
    submitted = submission_from_form(
        spec,
        FormData(
            [
                ("template-calling", "adept"),
                ("template-heritage", "settler"),
                ("pick-skill-adept-basic_training-0", "survival"),
                ("pick-skill-adept-basic_training-1", "craft"),
                ("pick-skill-settler-field_training-0", "survival"),
            ]
        ),
    )

    assert submitted["skill_picks"] == {
        "basic_training": ["survival", "craft"],
        "field_training": ["survival"],
    }
    character = resolve(spec, submitted, random.Random(0), plus="sum")
    assert character.skills == {"lore": 1, "survival": 1, "craft": 0}


class _TemplateChoiceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.choice_data: dict[str, str | None] | None = None
        self.choices: list[dict[str, object]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "label":
            self.choice_data = (
                attributes if "choice" in (attributes.get("class") or "").split() else None
            )
        elif tag == "input" and self.choice_data and attributes.get("type") == "radio":
            self.choices.append(
                {
                    "name": attributes["name"],
                    "value": attributes["value"],
                    "kind": attributes.get("data-template-select"),
                    "choice_key": attributes.get("data-choice-key"),
                    "compatible_with": json.loads(
                        self.choice_data.get("data-compatible-with") or "{}"
                    ),
                    "requirements": json.loads(
                        self.choice_data.get("data-template-requirements") or "[]"
                    ),
                }
            )

    def handle_endtag(self, tag: str) -> None:
        if tag == "label":
            self.choice_data = None


class _SkillPickParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.form_attributes: dict[str, str | None] = {}
        self.grants: dict[tuple[str, str], dict[str, int]] = {}
        self.picks: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if tag == "form" and "creation-form" in classes:
            self.form_attributes = attributes
        if tag == "div" and "template-tables" in classes:
            self.grants[(attributes["data-template-group"], attributes["data-template"])] = (
                json.loads(attributes.get("data-skill-grants") or "{}")
            )
        if tag == "fieldset" and "skill-picks" in classes:
            self.picks.append(
                {
                    "template": attributes.get("data-pick-template"),
                    "id": attributes.get("data-pick-selects"),
                    "max_level": attributes.get("data-pick-max-level"),
                }
            )


@pytest.mark.parametrize(
    ("world_template", "rule_set"),
    [
        ("twin-lakes", "cairn2e"),
        ("unwritten-world", "worldswithoutnumber"),
        ("unwritten-academy", "academia-arcana"),
    ],
)
def test_creation_page_round_trips_template_metadata_for_each_ruleset(
    client_factory: Callable[[], TestClient], world_template: str, rule_set: str
):
    client = _signed_in(client_factory)
    response = _new_campaign(client, world_template=world_template, rule_set=rule_set)
    campaign_id = int(response.headers["location"].rsplit("/", 1)[1])
    page = client.get(f"/campaigns/{campaign_id}").text

    parser = _TemplateChoiceParser()
    parser.feed(page)
    choices = {
        (choice["name"], choice["value"]): choice
        for choice in parser.choices
        if choice["kind"] is not None
    }
    spec = client.app.state.content.rule_sets[rule_set].character

    for template in spec.templates.values():
        choice = choices[("template-" + template.kind, template.id)]
        assert choice["compatible_with"] == {
            kind: list(ids) for kind, ids in template.compatible_with.items()
        }
        assert choice["requirements"] == [
            {
                "kinds": list(requirement.kinds),
                "distinct": requirement.distinct,
                "missing_message": requirement.missing_message,
                "duplicate_message": requirement.duplicate_message,
            }
            for requirement in template.template_requirements
        ]
        assert choice["choice_key"] == template.choice_key


@pytest.mark.parametrize(
    ("tag", "feature_type", "label"),
    [("focus", "", "focus"), ("", "spell", "spell"), ("", "", "feature")],
)
def test_feature_pick_labels_use_the_configured_kind_or_a_generic_fallback(
    tag: str, feature_type: str, label: str
):
    spec = _skill_spec()
    template = spec.templates["adept"]
    pick = FeatPick(id="choice", count=2, tag=tag, feature_type=feature_type)
    spec = replace(
        spec,
        templates={**spec.templates, template.id: replace(template, feat_picks=(pick,))},
    )
    view = creation_view(spec, {})
    calling = next(group for group in view["kinds"] if group["kind"] == "calling")
    adept = next(item for item in calling["templates"] if item["id"] == "adept")

    assert adept["feat_picks"][0]["tag"] == label
    plural = {"focus": "foci", "spell": "spells"}.get(label, f"{label}s")
    assert adept["feat_picks"][0]["hint"].startswith(f"Pick 2 {plural}")
