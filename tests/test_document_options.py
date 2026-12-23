"""Document scans that turn uploaded character options into campaign custom content."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from cygnusloom.db.models import Campaign, CampaignDocument, CreditEntry, LlmModel, User
from cygnusloom.llm.base import ChatReply, ToolRequest
from cygnusloom.llm.fake import FakeProvider
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services import credits, custom_content, level_up
from cygnusloom.services.document_options import (
    MAX_SCAN_CHUNKS,
    SELECT_TOOL_NAME,
    TOOL_NAME,
    split_passages,
)
from cygnusloom.services.documents import DocumentSection
from cygnusloom.services.events import load_state
from tests.conftest import csrf_token
from tests.factories import (
    close_opening,
    create_campaign_direct,
    create_character_direct,
    signed_in_client,
    tools_for,
)

WORLD = "testhollow"
RULE_SET = "dnd-srd-2024"
FIGHTER_FIELDS = {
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


def _account(app: FastAPI, email: str = "ada@example.com") -> User:
    with Session(app.state.engine) as session:
        return session.exec(select(User).where(User.email == email)).one()


def _set_price(app: FastAPI, model_id: str, price: int) -> None:
    provider, _, model = model_id.partition("/")
    with Session(app.state.engine) as session:
        row = session.exec(
            select(LlmModel).where(LlmModel.provider == provider, LlmModel.model == model)
        ).one()
        row.credits_per_turn = price
        session.add(row)
        session.commit()


def _add_document(
    client: TestClient, campaign_id: int, text: str, filename: str = "options.md"
) -> int:
    response = client.post(
        f"/campaigns/{campaign_id}/documents",
        data={"csrf_token": csrf_token(client, f"/campaigns/{campaign_id}")},
        files={"file": (filename, text.encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    with Session(client.app.state.engine) as session:
        row = session.exec(
            select(CampaignDocument)
            .where(CampaignDocument.campaign_id == campaign_id)
            .order_by(CampaignDocument.id.desc())
        ).first()
        assert row is not None
        return row.id or 0


def _sample(filename: str) -> str:
    return (Path(__file__).parent / "samples" / filename).read_text(encoding="utf-8")


def _script_scan_provider(
    fake: FakeProvider,
    options: list[dict],
    *,
    selected: list[int] | None = None,
) -> list[tuple[list[dict], list[str]]]:
    """Script a scan: selection returns `selected` (1-based), extraction returns options."""
    calls: list[tuple[list[dict], list[str]]] = []

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        names = [spec["function"]["name"] for spec in tools or []]
        calls.append((messages, names))
        if SELECT_TOOL_NAME in names:
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="select",
                        name=SELECT_TOOL_NAME,
                        arguments=json.dumps({"chunks": list(selected or [])}),
                    ),
                ),
            )
        return ChatReply(
            text="",
            tool_requests=(
                ToolRequest(
                    id="extract",
                    name=TOOL_NAME,
                    arguments=json.dumps(
                        {"options": [{"definition": option} for option in options]}
                    ),
                ),
            ),
        )

    fake.chat = chat  # type: ignore[method-assign]
    return calls


def _document_with_options(options: list[dict], heading: str = "# Chapter 4: Character Origins") -> str:
    script = {
        "turns": [
            {
                "rounds": [
                    [
                        {
                            "name": "submit_character_options",
                            "arguments": {"options": [{"definition": item} for item in options]},
                        }
                    ]
                ]
            }
        ]
    }
    body = (
        "The shipwright builds and repairs vessels along every river town, choosing timber "
        "carefully and keeping the yard's tools in order. " * 3
    )
    return f"{heading}\n\n{body}\n\n__FAKE__:{json.dumps(script)}\n"


def _scan(client: TestClient, campaign_id: int, document_id: int) -> tuple[int, str]:
    response = client.post(
        f"/campaigns/{campaign_id}/documents/{document_id}/scan",
        data={"csrf_token": csrf_token(client, f"/campaigns/{campaign_id}")},
        follow_redirects=True,
    )
    return response.status_code, response.text


def _options() -> list[dict]:
    return [
        {
            "type": "template",
            "id": "doc-background-artisan",
            "kind": "background",
            "name": "Artisan",
            "description": "You trained in a craft and can work tools with care.",
            "features": ["doc-background-artisan-tools"],
            "skills": {"insight": 1},
            "grant": {"items": ["Carpenter's Tools"], "silver": 80},
        },
        {
            "type": "feature",
            "id": "doc-background-artisan-tools",
            "name": "Artisan: Tools",
            "feature_type": "trait",
            "tag": "background",
            "description": "You have proficiency with one set of artisan's tools.",
        },
        {
            "type": "feature",
            "id": "doc-feat-tested-talent",
            "name": "Tested Talent",
            "feature_type": "feat",
            "tag": "general",
            "rank": 4,
            "description": "Choose one skill or tool and add your Proficiency Bonus to checks.",
        },
    ]


def test_a_document_scan_adds_character_options_for_creation_and_level_up(
    app: FastAPI, client_factory: Callable[[], TestClient]
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    document_id = _add_document(client, campaign_id, _document_with_options(_options()))
    status, page = _scan(client, campaign_id, document_id)
    assert status == 200
    assert "added 3" in page
    assert "Artisan" in page
    assert "Tested Talent" in page
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "template:doc-background-artisan" in state.custom_content
    assert "feature:doc-background-artisan-tools" in state.custom_content
    assert "feature:doc-feat-tested-talent" in state.custom_content

    creation = client.get(f"/campaigns/{campaign_id}").text
    assert 'value="doc-background-artisan"' in creation
    assert "Artisan" in creation

    create_character_direct(client, campaign_id, name="Rook", fields=FIGHTER_FIELDS)
    close_opening(client, campaign_id)
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        rules = custom_content.effective_rule_set(app.state.content, campaign, state)
        world = custom_content.effective_world_content(
            app.state.content, campaign, state, rules
        )
    ctx = level_up.tool_context(app.state.engine, campaign_id, rules, world)
    tools = tools_for(client.app, campaign_id, rule_set=RULE_SET)
    for amount in (300, 600):
        tools.adjust_counter("Rook", "xp", amount)
        dnd_srd_2024.apply_level_up("Rook", ctx)
    tools.adjust_counter("Rook", "xp", 1800)
    page = client.get(f"/campaigns/{campaign_id}/advancement?character=Rook")
    assert page.status_code == 200
    assert "Tested Talent" in page.text
    options = dnd_srd_2024.feat_options("Rook", None, ctx, level=4)
    assert any(option["id"] == "doc-feat-tested-talent" for option in options)


def test_a_scan_keeps_ai_extracted_background_mechanics_and_feat_links(
    app: FastAPI, client_factory: Callable[[], TestClient]
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    options = [
        {
            "type": "template",
            "id": "doc-background-guard",
            "kind": "background",
            "name": "Guard",
            "description": "You kept watch on a tower wall.",
            "features": [
                "doc-background-guard-asi",
                "feat-alert",
                "doc-feat-tested-talent",
            ],
            "skills": {"athletics": 1, "perception": 1},
            "grant": {
                "options": [
                    {"id": "a", "label": "A: guard kit", "items": ["Spear"], "silver": 120},
                    {"id": "b", "label": "B: coin", "silver": 500},
                ]
            },
        },
        {
            "type": "feature",
            "id": "doc-background-guard-asi",
            "name": "Guard: Ability Scores",
            "feature_type": "trait",
            "tag": "background",
            "rank": 0,
            "description": "Increase Strength, Intelligence, and Wisdom by 1 each, or +2 and +1.",
            "picks": [
                {
                    "id": "scores",
                    "kind": "stat",
                    "label": "Abilities",
                    "grant": "score",
                    "amount": 1,
                    "count": 3,
                    "max_value": 20,
                    "choices": ["str", "int", "wis"],
                    "patterns": [[1, 1, 1], [2, 1]],
                }
            ],
        },
        {
            "type": "feature",
            "id": "doc-feat-tested-talent",
            "name": "Tested Talent",
            "feature_type": "feat",
            "tag": "general",
            "rank": 4,
            "description": "Choose one skill or tool and add your Proficiency Bonus to checks.",
        },
    ]
    document_id = _add_document(client, campaign_id, _document_with_options(options))
    status, page = _scan(client, campaign_id, document_id)
    assert status == 200
    assert "added 3" in page
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        rules = custom_content.effective_rule_set(app.state.content, campaign, state)
    template = rules.character.templates["doc-background-guard"]
    granted = {entry.feature for entry in template.features}
    assert {"doc-background-guard-asi", "feat-alert"} <= granted
    asi = rules.character.features["doc-background-guard-asi"]
    assert asi.picks[0].patterns == ((1, 1, 1), (2, 1))
    assert asi.picks[0].grant == "score"
    assert rules.character.features["doc-feat-tested-talent"].rank == 4
    creation = client.get(f"/campaigns/{campaign_id}").text
    assert 'value="doc-background-guard"' in creation
    assert "feature-choice-doc-background-guard-asi-scores-mode" in creation


def test_a_document_with_no_options_is_still_a_charged_model_scan(
    app: FastAPI, client_factory: Callable[[], TestClient]
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    text = (
        "# Introduction: How to Use a Monster\n\n"
        "A monster entry explains statistics and tactics for the Game Master. " * 4
        + "\n# Appendix A: Animals\n\nA list of animals. "
    )
    document_id = _add_document(client, campaign_id, text)
    _set_price(app, "fake/scripted", 1)
    user = _account(app)
    credits.set_balance(app.state.engine, user.id, 20, reason="admin")
    status, page = _scan(client, campaign_id, document_id)
    assert status == 200
    assert "added no new options" in page
    assert "Charged 1 credit" in page
    assert _account(app).credit_balance == 19
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
        assert state.custom_content == {}
        entry = session.exec(
            select(CreditEntry).where(CreditEntry.reason == credits.DOCUMENT_SCAN_REASON)
        ).one()
    assert entry.delta == -1


def test_a_scan_costs_one_reply_and_charges_the_owner(
    app: FastAPI, client_factory: Callable[[], TestClient]
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    document_id = _add_document(client, campaign_id, _document_with_options(_options()))
    _set_price(app, "fake/scripted", 1)
    user = _account(app)
    credits.set_balance(app.state.engine, user.id, 20, reason="admin")
    status, page = _scan(client, campaign_id, document_id)
    assert status == 200
    assert "Charged 1 credit" in page
    assert _account(app).credit_balance == 19
    with Session(app.state.engine) as session:
        entry = session.exec(
            select(CreditEntry).where(CreditEntry.reason == credits.DOCUMENT_SCAN_REASON)
        ).one()
    assert entry.delta == -1
    assert "character option scan" in entry.note


def test_a_rescan_skips_options_already_in_the_campaign(
    app: FastAPI, client_factory: Callable[[], TestClient]
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    document_id = _add_document(client, campaign_id, _document_with_options(_options()))
    assert _scan(client, campaign_id, document_id)[0] == 200
    status, page = _scan(client, campaign_id, document_id)
    assert status == 200
    assert "added no new options" in page
    assert "Skipped 3" in page
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert len(state.custom_content) == 3


def test_a_malformed_option_falls_back_to_a_minimal_valid_definition(
    app: FastAPI, client_factory: Callable[[], TestClient]
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    options = [
        {
            "type": "template",
            "id": "doc-background-broken",
            "kind": "background",
            "name": "Broken Background",
            "description": "A background whose optional mechanics are malformed.",
            "tables": ["no-such-table"],
            "skills": {"not-a-skill": 99},
        },
        {
            "type": "feature",
            "id": "doc-feat-broken",
            "name": "Broken Feat",
            "feature_type": "feat",
            "tag": "general",
            "rank": 4,
            "description": "A feat whose optional picks are malformed.",
            "picks": {"not": "a list"},
        },
    ]
    document_id = _add_document(client, campaign_id, _document_with_options(options))
    status, _page = _scan(client, campaign_id, document_id)
    assert status == 200
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "template:doc-background-broken" in state.custom_content
    assert "feature:doc-feat-broken" in state.custom_content


def test_split_passages_covers_arbitrary_text_without_structure_assumptions():
    text = (
        "Monster notes describe claws, hides, and hunting grounds. " * 30
        + "\n\n"
        + "A quiet village background explains who a character was before. " * 30
    )
    passages = split_passages(text, [], chunk_chars=300)
    assert len(passages) > 1
    assert passages[0].start == 0
    assert passages[-1].end == len(text.rstrip())
    covered = " ".join(text[passage.start : passage.end] for passage in passages)
    assert "Monster notes" in covered
    assert "quiet village background" in covered
    assert all(passage.title for passage in passages)


def test_split_passages_treats_section_titles_as_hints_not_filters():
    first = "A bestiary and rules chapter with no playable choices at all. " * 30
    second = "A chapter about something else entirely, still worth reading. " * 30
    text = f"# Weird Heading One\n\n{first}\n\n# Another Heading\n\n{second}"
    sections = [
        DocumentSection("Weird Heading One", 0),
        DocumentSection("Another Heading", text.index("# Another Heading")),
    ]
    passages = split_passages(text, sections, chunk_chars=1000)
    assert len(passages) > 1
    hints = {title for passage in passages for title in passage.section_titles}
    assert {"Weird Heading One", "Another Heading"} <= hints
    covered = " ".join(text[passage.start : passage.end] for passage in passages)
    assert "no playable choices" in covered
    assert "something else entirely" in covered


@pytest.mark.parametrize(
    (
        "rule_set_id",
        "world_template",
        "sample",
        "options",
        "expected_keys",
        "prompt_checks",
    ),
    [
        (
            "cairn2e",
            "twin-lakes",
            "cairn2e_bellringer.txt",
            [
                {
                    "type": "template",
                    "id": "doc-background-bellringer",
                    "kind": "Background",
                    "name": "Bellringer",
                    "description": "A tower keeper who hears trouble before it starts.",
                    "features": ["doc-trait-steady-hands"],
                },
                {
                    "type": "feature",
                    "id": "doc-trait-steady-hands",
                    "name": "Steady Hands",
                    "feature_type": "Trait",
                    "tag": "knack",
                    "rank": 0,
                    "description": "Once per watch, brace a fall or jammed mechanism.",
                },
            ],
            ("template:doc-background-bellringer", "feature:doc-trait-steady-hands"),
            ("Rule set: Cairn 2e", "Valid stat ids: dex, hp, str, wil", "- background:"),
        ),
        (
            "worldswithoutnumber",
            "unwritten-world",
            "wwn_lantern_bearer.txt",
            [
                {
                    "type": "template",
                    "id": "doc-kit-lantern-bearer",
                    "kind": "Kit",
                    "name": "Lantern Bearer",
                    "description": "A caravan guide who reads the dark road by lamplight.",
                    "features": ["doc-feat-ember-sight"],
                },
                {
                    "type": "feature",
                    "id": "doc-feat-ember-sight",
                    "name": "Ember Sight",
                    "feature_type": "Feat",
                    "tag": "High",
                    "rank": 0,
                    "description": "Spend Effort to see heat and motion around a flame.",
                },
            ],
            ("template:doc-kit-lantern-bearer", "feature:doc-feat-ember-sight"),
            (
                "Rule set: Worlds Without Number",
                "- kit:",
                "attack_bonus, castings",
                "high (rank",
            ),
        ),
        (
            "hordes",
            "unwritten-apocalypse",
            "hordes_quartermaster.txt",
            [
                {
                    "type": "template",
                    "id": "doc-playbook-quartermaster",
                    "kind": "Playbook",
                    "name": "Quartermaster",
                    "description": "A playbook for keeping a crew supplied.",
                    "features": ["doc-trait-requisition"],
                },
                {
                    "type": "feature",
                    "id": "doc-trait-requisition",
                    "name": "Requisition",
                    "feature_type": "Trait",
                    "tag": "Knowledge",
                    "rank": 0,
                    "description": "Once per job, find a common tool or part in the area.",
                },
            ],
            ("template:doc-playbook-quartermaster", "feature:doc-trait-requisition"),
            (
                "Rule set: Hordes",
                "- playbook:",
                "Valid stat ids: grit, know_how, presence, reflexes, wits",
                "knowledge (rank",
            ),
        ),
        (
            "academia-arcana",
            "unwritten-academy",
            "academia_arcana_chronomancy.txt",
            [
                {
                    "type": "template",
                    "id": "doc-playbook-timekeeper",
                    "kind": "Playbook",
                    "name": "Timekeeper",
                    "description": "A student who measures moments and their echoes.",
                    "features": ["doc-subject-chronomancy"],
                },
                {
                    "type": "feature",
                    "id": "doc-subject-chronomancy",
                    "name": "Chronomancy",
                    "feature_type": "Subject",
                    "tag": "Divination",
                    "rank": 1,
                    "description": "The study of moments and the echoes left by events.",
                },
                {
                    "type": "feature",
                    "id": "doc-enchantment-borrowed-second",
                    "name": "Borrowed Second",
                    "feature_type": "Enchantment",
                    "tag": "Enchantments",
                    "rank": 1,
                    "description": "Reroll one failed check once per scene, then repay the moment.",
                },
            ],
            (
                "template:doc-playbook-timekeeper",
                "feature:doc-subject-chronomancy",
                "feature:doc-enchantment-borrowed-second",
            ),
            (
                "Rule set: Academia Arcana",
                "- playbook:",
                "Valid stat ids: alchemy, charm, cunning, practice, theory",
                "Valid feature types: enchantment, feat, potion, spell, subject, trait",
            ),
        ),
    ],
)
def test_document_scans_use_each_rulesets_own_character_model(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
    rule_set_id: str,
    world_template: str,
    sample: str,
    options: list[dict],
    expected_keys: tuple[str, ...],
    prompt_checks: tuple[str, ...],
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template=world_template, rule_set=rule_set_id
    )
    document_id = _add_document(client, campaign_id, _sample(sample), filename=sample)
    calls = _script_scan_provider(fake, options)
    status, page = _scan(client, campaign_id, document_id)
    assert status == 200
    assert "added" in page
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    for key in expected_keys:
        assert key in state.custom_content
    assert calls[-1][1] == [TOOL_NAME]
    system = calls[-1][0][0]["content"]
    user = calls[-1][0][1]["content"]
    for expected in prompt_checks:
        assert expected in system
    assert "D&D 2024" not in system
    markers = ("Steady Hands", "Ember Sight", "Requisition", "Chronomancy")
    assert any(marker in user for marker in markers)


def test_a_large_document_lets_the_model_select_excerpts_to_extract(
    app: FastAPI, client_factory: Callable[[], TestClient], fake: FakeProvider
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    paragraphs = [
        (
            "EMBER KIT "
            if index == 9
            else f"FILLER SEGMENT {index} "
        )
        + ("quiet road and empty hills " * 400)
        for index in range(12)
    ]
    text = "\n\n".join(paragraphs)
    passages = split_passages(text)
    assert len(passages) > MAX_SCAN_CHUNKS
    selected = next(
        passage.index + 1
        for passage in passages
        if "EMBER KIT" in text[passage.start : passage.end]
    )
    document_id = _add_document(client, campaign_id, text)
    calls = _script_scan_provider(fake, _options(), selected=[selected])
    status, page = _scan(client, campaign_id, document_id)
    assert status == 200
    assert "added 3" in page
    assert calls[0][1] == [SELECT_TOOL_NAME]
    assert calls[1][1] == [TOOL_NAME]
    selection_system = calls[0][0][0]["content"]
    selection_user = calls[0][0][1]["content"]
    extraction_user = calls[1][0][1]["content"]
    assert "Template kinds available" in selection_system
    assert "EMBER KIT" in selection_user
    assert "FILLER SEGMENT" in selection_user
    assert "EMBER KIT" in extraction_user
    assert "FILLER SEGMENT 0" not in extraction_user


def test_a_large_document_with_no_selected_excerpts_is_still_charged(
    app: FastAPI, client_factory: Callable[[], TestClient], fake: FakeProvider
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    text = "\n\n".join(
        f"FILLER SEGMENT {index} " + ("quiet road and empty hills " * 450)
        for index in range(12)
    )
    document_id = _add_document(client, campaign_id, text)
    _set_price(app, "fake/scripted", 1)
    user = _account(app)
    credits.set_balance(app.state.engine, user.id, 20, reason="admin")
    calls = _script_scan_provider(fake, _options(), selected=[])
    status, page = _scan(client, campaign_id, document_id)
    assert status == 200
    assert calls[0][1] == [SELECT_TOOL_NAME]
    assert "found no excerpts" in page
    assert "Charged 1 credit" in page
    assert _account(app).credit_balance == 19
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert state.custom_content == {}
