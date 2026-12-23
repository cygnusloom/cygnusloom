"""Document scans that turn uploaded character options into campaign custom content."""

from __future__ import annotations

import json
from collections.abc import Callable

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from cygnusloom.db.models import Campaign, CampaignDocument, CreditEntry, LlmModel, User
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services import credits, custom_content, documents, level_up
from cygnusloom.services.document_options import select_chunks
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


def _add_document(client: TestClient, campaign_id: int, text: str) -> int:
    response = client.post(
        f"/campaigns/{campaign_id}/documents",
        data={"csrf_token": csrf_token(client, f"/campaigns/{campaign_id}")},
        files={"file": ("options.md", text.encode("utf-8"), "text/markdown")},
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


def test_a_document_without_option_sections_costs_nothing_and_does_not_scan(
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
    assert "No character-option chapters" in page
    assert _account(app).credit_balance == 20
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
        assert state.custom_content == {}
        entry = session.exec(
            select(CreditEntry).where(CreditEntry.reason == credits.DOCUMENT_SCAN_REASON)
        ).first()
        assert entry is None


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


def test_select_chunks_prefers_origin_and_feat_chapters_and_skips_bestiaries():
    text = (
        "# Chapter 3: Character Classes\n\n"
        + "class text " * 100
        + "\n# Chapter 4: Character Origins\n\n"
        + "species and background text " * 100
        + "\n# Chapter 5: Feats\n\n"
        + "feat text " * 100
        + "\n# Chapter 7: Spells\n\n"
        + "spell text " * 100
    )
    sections = [
        documents.DocumentSection("Chapter 3: Character Classes", 0),
        documents.DocumentSection("Chapter 4: Character Origins", text.index("# Chapter 4")),
        documents.DocumentSection("Chapter 5: Feats", text.index("# Chapter 5")),
        documents.DocumentSection("Chapter 7: Spells", text.index("# Chapter 7")),
    ]
    chunks = select_chunks(text, sections)
    assert chunks
    assert all(chunk.title in {"Chapter 4: Character Origins", "Chapter 5: Feats"} for chunk in chunks)
    assert any("species and background" in chunk.text for chunk in chunks)
    assert any("feat text" in chunk.text for chunk in chunks)
    assert not any("spell text" in chunk.text for chunk in chunks)
    beast = "# Introduction: How to Use a Monster\n\n" + "monster text " * 100
    beast_sections = [documents.DocumentSection("Introduction: How to Use a Monster", 0)]
    assert select_chunks(beast, beast_sections) == []
