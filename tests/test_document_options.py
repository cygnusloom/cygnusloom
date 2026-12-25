"""Automatic document indexing: whole-book indexes and extracted character options."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from cygnusloom.db.models import Campaign, CampaignDocument, CreditEntry, LlmModel, User
from cygnusloom.llm.base import ChatReply, LLMError, ToolRequest
from cygnusloom.llm.fake import FakeProvider
from cygnusloom.rules import dnd_srd_2024
from cygnusloom.services import credits, custom_content, level_up
from cygnusloom.services import documents as documents_service
from cygnusloom.services.document_options import (
    GLANCE_TOOL_NAME,
    MAX_CONCURRENT_EXTRACTIONS,
    MAX_SCAN_CHUNKS,
    TOOL_NAME,
    ScanChunk,
    _extract_chunk,
    _fallback_definition,
    _finalize_prepared,
    _glance_system_prompt,
    _merge_repaired_definition,
    _prepare_candidates,
    _repair_rows,
    _request_repair,
    _system_prompt,
    split_passages,
)
from cygnusloom.services.documents import DocumentSection
from cygnusloom.services.events import load_state
from tests.conftest import csrf_token
from tests.factories import (
    close_opening,
    create_campaign_direct,
    create_character_direct,
    rules_for,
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


def _script_index_provider(
    fake: FakeProvider,
    options: list[dict],
    *,
    selected: list[int] | None = None,
    summary: str = "A source document with playable options.",
    contents: list[str] | None = None,
    entries: list[dict] | None = None,
    on_glance: Callable[[], None] | None = None,
) -> list[tuple[list[dict], list[str]]]:
    """Script automatic indexing: the glance returns an index, extraction returns options."""
    calls: list[tuple[list[dict], list[str]]] = []

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        names = [spec["function"]["name"] for spec in tools or []]
        calls.append((messages, names))
        if GLANCE_TOOL_NAME in names:
            if on_glance is not None:
                on_glance()
            arguments = {
                "summary": summary,
                "contents": list(contents or ["character_option"]),
                "entries": entries
                if entries is not None
                else [
                    {
                        "title": "Character options",
                        "kind": "character_option",
                        "excerpt": (selected or [1])[0],
                        "summary": "Playable choices in this document.",
                        "keywords": ["options"],
                    }
                ],
                "character_excerpts": list(selected or []),
            }
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="glance",
                        name=GLANCE_TOOL_NAME,
                        arguments=json.dumps(arguments),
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


def _document_with_options(heading: str = "# Chapter 4: Character Origins") -> str:
    body = (
        "The shipwright builds and repairs vessels along every river town, choosing timber "
        "carefully and keeping the yard's tools in order. " * 3
    )
    return f"{heading}\n\n{body}\n"


def _wait_for_index(
    client: TestClient,
    campaign_id: int,
    *,
    timeout: float = 5.0,
) -> dict:
    deadline = time.monotonic() + timeout
    payload: dict = {}
    while time.monotonic() < deadline:
        response = client.get(f"/campaigns/{campaign_id}/documents/status")
        assert response.status_code == 200, response.text
        payload = response.json()
        if not payload.get("active"):
            return payload
        time.sleep(0.02)
    raise AssertionError(f"document indexing did not finish: {payload}")


def _state_index(
    app: FastAPI, campaign_id: int, document_id: int
) -> documents_service.DocumentIndex:
    with Session(app.state.engine) as session:
        row = session.get(CampaignDocument, document_id)
        assert row is not None
        return documents_service.document_index(row)


def test_repair_rows_merge_multiple_issues_for_one_definition() -> None:
    definition = {
        "type": "template",
        "id": "doc-class-test",
        "kind": "class",
        "name": "Test",
    }
    rows = _repair_rows(
        [
            {
                "definition": definition,
                "problem": "[training] Class text mentions armor training.",
                "excerpt": "Armor Training: Light and Medium armor and Shields",
            },
            {
                "definition": dict(definition),
                "problem": "[spell-list] progression.spell_list skips level 3.",
                "excerpt": "LEVEL 3 TEST SPELLS\nBlink\nHaste",
            },
        ],
        {},
        {},
    )
    assert len(rows) == 1
    assert "[training]" in rows[0]["problem"]
    assert "[spell-list]" in rows[0]["problem"]
    assert "Armor Training" in rows[0]["source_excerpt"]
    assert "LEVEL 3 TEST SPELLS" in rows[0]["source_excerpt"]


def test_ai_repair_splits_a_truncated_multi_item_reply_and_retries_each_item() -> None:
    fake = FakeProvider()
    rows_seen: list[int] = []

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        user = messages[1]["content"]
        rows = json.loads(user[user.index("[") :])
        rows_seen.append(len(rows))
        if len(rows) > 1:
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="truncated",
                        name=TOOL_NAME,
                        arguments='{"options": [{"definition":',
                    ),
                ),
            )
        fixed = {**rows[0]["definition"], "description": "Repaired by the model."}
        return ChatReply(
            text="",
            tool_requests=(
                ToolRequest(
                    id="fixed",
                    name=TOOL_NAME,
                    arguments=json.dumps({"options": [{"definition": fixed}]}),
                ),
            ),
        )

    fake.chat = chat  # type: ignore[method-assign]
    issues = [
        {
            "definition": {
                "type": "feature",
                "id": f"doc-feat-{index}",
                "name": f"Feat {index}",
                "feature_type": "feat",
                "description": "Placeholder.",
            },
            "problem": f"[feature-text] First problem {index}.",
            "excerpt": f"Source text for feat {index}.",
        }
        for index in (1, 2)
    ]
    repaired = asyncio.run(
        _request_repair(
            fake, "fake/scripted", "SYSTEM", "Test book", issues, {}, {}
        )
    )
    assert rows_seen == [2, 1, 1]
    assert [item["id"] for item in repaired] == ["doc-feat-1", "doc-feat-2"]
    assert all(item["description"] == "Repaired by the model." for item in repaired)


def test_ai_repair_retries_a_single_malformed_reply_once() -> None:
    fake = FakeProvider()
    calls = 0

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ChatReply(text="not json at all")
        row = json.loads(messages[1]["content"][messages[1]["content"].index("[") :])[0]
        fixed = {**row["definition"], "description": "Repaired by the model."}
        return ChatReply(
            text="",
            tool_requests=(
                ToolRequest(
                    id="fixed",
                    name=TOOL_NAME,
                    arguments=json.dumps({"options": [{"definition": fixed}]}),
                ),
            ),
        )

    fake.chat = chat  # type: ignore[method-assign]
    repaired = asyncio.run(
        _request_repair(
            fake,
            "fake/scripted",
            "SYSTEM",
            "Test book",
            [
                {
                    "definition": {
                        "type": "feature",
                        "id": "doc-feat-one",
                        "name": "Only Feat",
                        "feature_type": "feat",
                        "description": "Placeholder.",
                    },
                    "problem": "[feature-text] Repair me.",
                }
            ],
            {},
            {},
        )
    )
    assert calls == 2
    assert len(repaired) == 1
    assert repaired[0]["description"] == "Repaired by the model."


def test_repair_merge_keeps_extracted_class_fields_the_answer_omits() -> None:
    existing = {
        "type": "template",
        "id": "doc-class-test",
        "kind": "class",
        "name": "Test",
        "description": "A test class.",
        "features": ["doc-feature-one", "doc-feature-two"],
        "grant": {"silver": 150},
        "progression": {"hit_die": 8, "spell_list": {"0": ["Fire Bolt"]}},
    }
    incoming = {
        "type": "template",
        "id": "doc-class-test",
        "name": "Test",
        "progression": {
            "hit_die": 12,
            "casting": "half",
            "subclasses": ["doc-feature-marker"],
        },
    }
    merged = _merge_repaired_definition(existing, incoming)
    assert merged["features"] == ["doc-feature-one", "doc-feature-two"]
    assert merged["grant"] == {"silver": 150}
    assert merged["progression"]["hit_die"] == 8
    assert merged["progression"]["spell_list"] == {"0": ["Fire Bolt"]}
    assert merged["progression"]["casting"] == "half"
    assert merged["progression"]["subclasses"] == ["doc-feature-marker"]

    feature = _merge_repaired_definition(
        {
            "type": "feature",
            "id": "doc-feat-test",
            "name": "Test",
            "feature_type": "feat",
            "tag": "dragonmark",
            "rank": 1,
            "description": "Short placeholder.",
            "learn_spells": ["spell-mending"],
            "always_prepared": True,
        },
        {
            "type": "feature",
            "id": "doc-feat-test",
            "name": "Renamed",
            "feature_type": "trait",
            "tag": "subclass:other",
            "rank": 9,
            "description": "A repaired description that is longer than the placeholder.",
            "learn_spells": ["spell-magic-weapon"],
        },
    )
    assert feature["name"] == "Test"
    assert feature["feature_type"] == "feat"
    assert feature["tag"] == "dragonmark"
    assert feature["rank"] == 1
    assert feature["description"].startswith("A repaired description")
    assert feature["learn_spells"] == ["spell-mending", "spell-magic-weapon"]
    assert feature["always_prepared"] is True

    cleaned = _merge_repaired_definition(
        {
            "type": "feature",
            "id": "doc-feature-battle-smith-tools",
            "name": "Tools of the Trade",
            "feature_type": "trait",
            "tag": "subclass:battle-smith",
            "rank": 3,
            "description": "When you reach an Artificer level specified in the Alchemist Spells table...",
        },
        {
            "type": "feature",
            "id": "doc-feature-battle-smith-tools",
            "name": "Tools of the Trade",
            "feature_type": "trait",
            "tag": "subclass:battle-smith",
            "rank": 3,
            "description": "You gain proficiency with Smith's Tools.",
        },
    )
    assert cleaned["description"] == "You gain proficiency with Smith's Tools."


def test_same_named_subclass_features_are_deduplicated_by_tag() -> None:
    raw = [
        (
            "Alchemist",
            {
                "type": "feature",
                "id": "doc-feature-alchemist-tools",
                "name": "Tools of the Trade",
                "feature_type": "trait",
                "tag": "subclass:alchemist",
                "rank": 3,
                "description": "You gain proficiency with Alchemist's Supplies.",
                "tool_training": ["Alchemist's Supplies"],
            },
        ),
        (
            "Battle Smith",
            {
                "type": "feature",
                "id": "doc-feature-battle-smith-tools",
                "name": "Tools of the Trade",
                "feature_type": "trait",
                "tag": "subclass:battle-smith",
                "rank": 3,
                "description": "You gain proficiency with Smith's Tools.",
                "tool_training": ["Smith's Tools"],
            },
        ),
    ]
    prepared, skipped, failed = _prepare_candidates(raw, rules_for(RULE_SET), set())
    assert not failed
    assert not skipped
    by_tag = {item["tag"]: item for item in prepared}
    assert set(by_tag) == {"subclass:alchemist", "subclass:battle-smith"}
    assert by_tag["subclass:alchemist"]["description"].startswith("You gain proficiency")
    assert by_tag["subclass:alchemist"]["tool_training"] == ["Alchemist's Supplies"]
    assert by_tag["subclass:battle-smith"]["tool_training"] == ["Smith's Tools"]


def test_subclass_review_repair_keeps_other_same_named_features(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    alchemist = {
        "type": "feature",
        "id": "doc-feature-alchemist-tools",
        "name": "Tools of the Trade",
        "feature_type": "trait",
        "tag": "subclass:alchemist",
        "rank": 3,
        "description": "You gain proficiency with Alchemist's Supplies and the Herbalism Kit.",
    }
    battle_smith = {
        "type": "feature",
        "id": "doc-feature-battle-smith-tools",
        "name": "Tools of the Trade",
        "feature_type": "trait",
        "tag": "subclass:battle-smith",
        "rank": 3,
        "description": (
            "As detailed in the Artificer class description, you gain this feature at level 3."
        ),
    }
    fixed = {
        **battle_smith,
        "description": "You gain proficiency with Smith's Tools.",
    }
    source = (
        "LEVEL 3: TOOLS OF THE TRADE\n"
        "You gain proficiency with Smith's Tools. If you already have this proficiency, you "
        "gain proficiency with one other type of Artisan's Tools of your choice.\n"
    )

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        names = [spec["function"]["name"] for spec in tools or []]
        if GLANCE_TOOL_NAME in names:
            arguments = {
                "summary": "Artificer subclasses.",
                "contents": ["character_option"],
                "entries": [
                    {
                        "title": "Tools of the Trade",
                        "kind": "character_option",
                        "excerpt": 1,
                        "summary": "Subclass tool proficiencies.",
                    }
                ],
                "character_excerpts": [1],
            }
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="glance",
                        name=GLANCE_TOOL_NAME,
                        arguments=json.dumps(arguments),
                    ),
                ),
            )
        if "REPAIR TASK:" in messages[0]["content"]:
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="repair",
                        name=TOOL_NAME,
                        arguments=json.dumps({"options": [{"definition": fixed}]}),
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
                        {
                            "options": [
                                {"definition": alchemist},
                                {"definition": battle_smith},
                            ]
                        }
                    ),
                ),
            ),
        )

    fake.chat = chat  # type: ignore[method-assign]
    _add_document(client, campaign_id, source, filename="subclasses.md")
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["options"] == 2
    assert entry["repaired_options"] == 1
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    stored_alchemist = state.custom_content["feature:doc-feature-alchemist-tools"]
    assert stored_alchemist["tag"] == "subclass:alchemist"
    assert stored_alchemist["description"].startswith("You gain proficiency with Alchemist's")
    stored_battle_smith = state.custom_content["feature:doc-feature-battle-smith-tools"]
    assert stored_battle_smith["description"] == "You gain proficiency with Smith's Tools."


def test_minimal_template_fallback_keeps_its_progression_and_mechanics() -> None:
    fallback = _fallback_definition(
        {
            "type": "template",
            "id": "doc-class-test",
            "kind": "class",
            "name": "Test",
            "description": "A test class.",
            "features": ["doc-feature-one", "missing-feature"],
            "skill_picks": [{"id": "class_skills", "table": "missing-table"}],
            "grant": {"options": [{"id": "a", "silver": 150}]},
            "progression": {"hit_die": 8, "casting": "half"},
        },
        {"doc-feature-one"},
        {},
        minimal=True,
    )
    assert fallback is not None
    assert fallback["features"] == ["doc-feature-one"]
    assert "skill_picks" not in fallback
    assert fallback["grant"] == {"options": [{"id": "a", "silver": 150}]}
    assert fallback["progression"] == {"hit_die": 8, "casting": "half"}


def test_class_templates_drop_references_to_builtin_feats() -> None:
    unique = [
        {
            "type": "template",
            "id": "doc-class-test",
            "kind": "class",
            "name": "Test Class",
            "description": "A playable class.",
            "features": ["doc-feature-start", "feat-alert"],
            "progression": {"hit_die": 8},
        },
        {
            "type": "feature",
            "id": "doc-feature-start",
            "name": "Start",
            "feature_type": "trait",
            "tag": "class:test",
            "rank": 1,
            "description": "A starting trait.",
        },
        {
            "type": "template",
            "id": "doc-background-test",
            "kind": "background",
            "name": "Test Background",
            "description": "A playable background.",
            "features": ["feat-alert"],
            "skills": {"arcana": 1},
        },
    ]
    result = _finalize_prepared(unique, rules_for(RULE_SET), [], [])
    by_id = {item["id"]: item for item in result}
    assert by_id["doc-class-test"]["features"] == ["doc-feature-start"]
    assert by_id["doc-background-test"]["features"] == ["feat-alert"]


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


class _DocTools(documents_service.DocumentToolsMixin):
    def __init__(self, app: FastAPI, campaign_id: int) -> None:
        self.engine = app.state.engine
        self.campaign_id = campaign_id


def test_upload_indexes_document_and_adds_character_options_for_creation_and_level_up(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    _script_index_provider(fake, _options(), selected=[1])
    _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["indexed"] is True
    assert entry["summary"] == "A source document with playable options."
    assert entry["options"] == 3
    assert entry["topics"] == 1
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "template:doc-background-artisan" in state.custom_content
    assert "feature:doc-background-artisan-tools" in state.custom_content
    assert "feature:doc-feat-tested-talent" in state.custom_content

    page = client.get(f"/campaigns/{campaign_id}").text
    assert "Scan for character options" not in page
    assert "A source document with playable options." in page
    assert "Artisan" in page
    fragment = client.get(f"/campaigns/{campaign_id}/compendium").text
    assert "Tested Talent" in fragment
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
        world = custom_content.effective_world_content(app.state.content, campaign, state, rules)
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


def test_index_keeps_extracted_background_mechanics_and_feat_links(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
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
    _script_index_provider(fake, options, selected=[1])
    _add_document(client, campaign_id, _document_with_options())
    _wait_for_index(client, campaign_id)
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


def test_a_document_with_no_options_is_indexed_without_a_separate_charge(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    text = (
        "# Introduction: How to Use a Monster\n\n"
        "A monster entry explains statistics and tactics for the Game Master. "
        * 4
        + "\n# Appendix A: Animals\n\nA list of animals. "
    )
    _add_document(client, campaign_id, text)
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["summary"] == "A source document."
    assert entry["contents"] == ["other"]
    assert entry["options"] == 0
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
        assert state.custom_content == {}
        assert (
            session.exec(
                select(CreditEntry).where(CreditEntry.reason == credits.DOCUMENT_SCAN_REASON)
            ).all()
            == []
        )
    assert _account(app).credit_balance == 0


def test_automatic_indexing_shows_progress_then_makes_options_available(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    gate = threading.Event()

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        names = [spec["function"]["name"] for spec in tools or []]
        if GLANCE_TOOL_NAME in names:
            while not gate.is_set():
                import asyncio

                await asyncio.sleep(0.02)
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="glance",
                        name=GLANCE_TOOL_NAME,
                        arguments=json.dumps(
                            {
                                "summary": "A craft handbook.",
                                "contents": ["character_option"],
                                "entries": [
                                    {
                                        "title": "Artisan",
                                        "kind": "character_option",
                                        "excerpt": 1,
                                    }
                                ],
                                "character_excerpts": [1],
                            }
                        ),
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
                        {"options": [{"definition": option} for option in _options()]}
                    ),
                ),
            ),
        )

    fake.chat = chat  # type: ignore[method-assign]
    _add_document(client, campaign_id, _document_with_options())
    deadline = time.monotonic() + 5
    entry: dict = {}
    while time.monotonic() < deadline:
        payload = client.get(f"/campaigns/{campaign_id}/documents/status").json()
        assert payload["active"] is True
        entry = payload["documents"][0]
        if entry["status"] == "working" and "Glancing" in entry["stage"]:
            break
        time.sleep(0.02)
    assert entry["status"] == "working"
    assert entry["stage"] == "Glancing over the document"
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "data-document-index-progress" in page
    assert "Indexing source document" in page
    assert "Glancing over the document" in page
    assert "Scan for character options" not in page
    gate.set()
    payload = _wait_for_index(client, campaign_id)
    assert payload["documents"][0]["status"] == "ready"
    assert payload["documents"][0]["options"] == 3
    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'value="doc-background-artisan"' in page


def test_a_failed_index_is_shown_and_can_be_retried(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)

    async def failing(model: str, messages: list[dict], tools: list[dict] | None = None):
        raise LLMError("the provider is unavailable")

    fake.chat = failing  # type: ignore[method-assign]
    document_id = _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "failed"
    assert "the provider is unavailable" in entry["error"]
    assert _state_index(app, campaign_id, document_id).error == "the provider is unavailable"
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "Indexing failed." in page
    assert "Retry indexing" in page
    assert "the provider is unavailable" in page

    _script_index_provider(fake, _options(), selected=[1])
    response = client.post(
        f"/campaigns/{campaign_id}/documents/{document_id}/index",
        data={"csrf_token": csrf_token(client, f"/campaigns/{campaign_id}")},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Indexing options.md" in response.text
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["options"] == 3
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "template:doc-background-artisan" in state.custom_content


def test_a_second_document_skips_options_already_in_the_campaign(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    _script_index_provider(fake, _options(), selected=[1])
    _add_document(client, campaign_id, _document_with_options(), filename="one.md")
    _wait_for_index(client, campaign_id)
    _add_document(client, campaign_id, _document_with_options(), filename="two.md")
    payload = _wait_for_index(client, campaign_id)
    second = payload["documents"][1]
    assert second["status"] == "ready"
    assert second["options"] == 0
    assert second["skipped"] == 3
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert len(state.custom_content) == 3


def test_a_malformed_option_falls_back_to_a_minimal_valid_definition(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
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
            "skills": {"not-a-skill": 99, "insight": 1},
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
    _script_index_provider(fake, options, selected=[1])
    document_id = _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    assert payload["documents"][0]["status"] == "ready"
    assert payload["documents"][0]["repaired_options"] >= 1
    assert payload["documents"][0]["failed_options"] == 0
    assert _state_index(app, campaign_id, document_id).repaired >= 1
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "template:doc-background-broken" in state.custom_content
    assert "feature:doc-feat-broken" in state.custom_content


def test_ai_repair_fixes_an_invalid_option_and_counts_it_as_repaired(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    broken = {
        "type": "feature",
        "id": "doc-feat-repaired",
        "name": "Repaired Feat",
        "feature_type": "feat",
        "tag": "general",
        "rank": 4,
        "description": "A feat whose optional picks were malformed.",
        "picks": {"not": "a list"},
    }
    fixed = {
        **broken,
        "description": "A feat whose picks were repaired by the model.",
    }
    fixed.pop("picks")
    calls: list[tuple[list[dict], list[str]]] = []

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        names = [spec["function"]["name"] for spec in tools or []]
        calls.append((messages, names))
        if GLANCE_TOOL_NAME in names:
            arguments = {
                "summary": "A short source with a feat.",
                "contents": ["character_option"],
                "entries": [{"title": "Repaired Feat", "kind": "character_option", "excerpt": 1}],
                "character_excerpts": [1],
            }
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="glance",
                        name=GLANCE_TOOL_NAME,
                        arguments=json.dumps(arguments),
                    ),
                ),
            )
        if "REPAIR TASK:" in messages[0]["content"]:
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="repair",
                        name=TOOL_NAME,
                        arguments=json.dumps({"options": [{"definition": fixed}]}),
                    ),
                ),
            )
        return ChatReply(
            text="",
            tool_requests=(
                ToolRequest(
                    id="extract",
                    name=TOOL_NAME,
                    arguments=json.dumps({"options": [{"definition": broken}]}),
                ),
            ),
        )

    fake.chat = chat  # type: ignore[method-assign]
    _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["options"] == 1
    assert entry["repaired_options"] == 1
    assert entry["failed_options"] == 0
    page = client.get(f"/campaigns/{campaign_id}").text
    assert "1 option repaired automatically" in page
    repair_calls = [call for call in calls if "REPAIR TASK:" in call[0][0]["content"]]
    assert len(repair_calls) == 1
    repair_user = repair_calls[0][0][1]["content"]
    assert "failed content validation" in repair_user
    assert "source_excerpt" in repair_user
    assert "Repaired Feat" in repair_user
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "feature:doc-feat-repaired" in state.custom_content
    assert state.custom_content["feature:doc-feat-repaired"]["description"] == (
        "A feat whose picks were repaired by the model."
    )


def test_ai_repair_adds_missing_class_training_before_import(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    template = {
        "type": "template",
        "id": "doc-class-test-artificer",
        "kind": "class",
        "name": "Test Artificer",
        "description": "Armor Training: Light and Medium armor and Shields.",
        "features": ["doc-feature-test-spellcasting"],
        "progression": {
            "hit_die": 8,
            "saves": ["con", "int"],
            "casting": "half",
            "ability": "int",
            "slot_table": "half",
            "prepares_from_list": True,
            "subclass_level": 3,
            "asi_levels": [4, 8, 12, 16, 19],
            "fighting_style_levels": [],
            "expertise_levels": [],
            "cantrips": [2] * 20,
            "spells": [2] * 20,
            "primary": ["int"],
            "primary_any": False,
            "multiclass_armor": ["light", "medium", "shield"],
            "multiclass_skills": 0,
            "multiclass_tools": [],
            "spell_list": {"0": ["Acid Splash"]},
            "subclasses": [],
        },
    }
    spellcasting = {
        "type": "feature",
        "id": "doc-feature-test-spellcasting",
        "name": "Spellcasting",
        "feature_type": "trait",
        "tag": "class:test-artificer",
        "rank": 1,
        "description": "You cast spells using Intelligence.",
    }
    fixed_template = {
        **template,
        "features": ["doc-feature-test-spellcasting", "doc-feature-test-training"],
    }
    training = {
        "type": "feature",
        "id": "doc-feature-test-training",
        "name": "Artificer Training",
        "feature_type": "trait",
        "tag": "class:test-artificer",
        "rank": 1,
        "description": "You gain training with light and medium armor and shields.",
        "armor_training": ["light", "medium", "shield"],
        "weapon_training": ["simple"],
        "tool_training": ["Tinker's Tools"],
    }
    calls: list[tuple[list[dict], list[str]]] = []

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        names = [spec["function"]["name"] for spec in tools or []]
        calls.append((messages, names))
        if GLANCE_TOOL_NAME in names:
            arguments = {
                "summary": "An Artificer class.",
                "contents": ["character_option"],
                "entries": [{"title": "Artificer", "kind": "character_option", "excerpt": 1}],
                "character_excerpts": [1],
            }
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="glance",
                        name=GLANCE_TOOL_NAME,
                        arguments=json.dumps(arguments),
                    ),
                ),
            )
        options = (
            [fixed_template, training]
            if "REPAIR TASK:" in messages[0]["content"]
            else [template, spellcasting]
        )
        return ChatReply(
            text="",
            tool_requests=(
                ToolRequest(
                    id="extract",
                    name=TOOL_NAME,
                    arguments=json.dumps({"options": [{"definition": item} for item in options]}),
                ),
            ),
        )

    fake.chat = chat  # type: ignore[method-assign]
    _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["options"] == 3
    assert entry["repaired_options"] == 2
    assert entry["failed_options"] == 0
    repair_calls = [call for call in calls if "REPAIR TASK:" in call[0][0]["content"]]
    assert len(repair_calls) == 1
    assert "Class text mentions armor training" in repair_calls[0][0][1]["content"]
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    restored = state.custom_content["feature:doc-feature-test-training"]
    assert restored["armor_training"] == ["light", "medium", "shield"]
    assert restored["weapon_training"] == ["simple"]
    assert restored["tool_training"] == ["Tinker's Tools"]
    stored_template = state.custom_content["template:doc-class-test-artificer"]
    assert "doc-feature-test-training" in stored_template["features"]


def test_source_completion_survives_a_review_repair(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    marker = {
        "type": "feature",
        "id": "doc-feature-battle-smith",
        "name": "Battle Smith",
        "feature_type": "trait",
        "tag": "subclass",
        "rank": 3,
        "description": "A Battle Smith is a combination of protector and medic.",
    }
    placeholder = {
        "type": "feature",
        "id": "doc-feature-battle-smith-flash-of-genius",
        "name": "Flash of Genius",
        "feature_type": "trait",
        "tag": "subclass:battle-smith",
        "rank": 7,
        "description": "As detailed in the Artificer class description, you gain this feature.",
    }
    fixed = {
        **placeholder,
        "description": (
            "When you or a creature you can see within 30 feet of you fails a check, you can "
            "use a Reaction to add your Intelligence modifier to the roll."
        ),
    }
    source = (
        "# Artificer Subclasses\n\n"
        "BATTLE SMITH\n"
        "Command a Construct Guardian\n"
        "A Battle Smith is a combination of protector and medic.\n"
        "LEVEL 3: TOOLS OF THE TRADE\n"
        "You gain the following benefits.\n"
        "Tool Proficiency. You gain proficiency with Smith's Tools. If you already have "
        "this proficiency, you gain proficiency with one other type of Artisan's Tools of "
        "your choice.\n"
        "LEVEL 7: FLASH OF GENIUS\n"
        "When you or a creature you can see within 30 feet of you fails a check, you can "
        "use a Reaction to add your Intelligence modifier to the roll. You can use this "
        "Reaction a number of times equal to your Intelligence modifier, and you regain "
        "all expended uses when you finish a Long Rest.\n"
    )
    repair_prompts: list[str] = []

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        names = [spec["function"]["name"] for spec in tools or []]
        if GLANCE_TOOL_NAME in names:
            arguments = {
                "summary": "Artificer subclasses.",
                "contents": ["character_option"],
                "entries": [
                    {
                        "title": "Character options",
                        "kind": "character_option",
                        "excerpt": 1,
                        "summary": "Subclass features.",
                    }
                ],
                "character_excerpts": [1],
            }
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="glance",
                        name=GLANCE_TOOL_NAME,
                        arguments=json.dumps(arguments),
                    ),
                ),
            )
        if "REPAIR TASK:" in messages[0]["content"]:
            repair_prompts.append(messages[1]["content"])
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="repair",
                        name=TOOL_NAME,
                        arguments=json.dumps({"options": [{"definition": fixed}]}),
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
                        {"options": [{"definition": marker}, {"definition": placeholder}]}
                    ),
                ),
            ),
        )

    fake.chat = chat  # type: ignore[method-assign]
    _add_document(client, campaign_id, source, filename="subclasses.md")
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["failed_options"] == 0
    assert repair_prompts, "the placeholder feature should have triggered a repair"
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    tools_feature = next(
        (
            item
            for key, item in state.custom_content.items()
            if key.startswith("feature:") and item.get("name") == "Tools of the Trade"
        ),
        None,
    )
    assert tools_feature is not None
    assert tools_feature["tag"] == "subclass:battle-smith"
    assert tools_feature["tool_training"] == ["Smith's Tools"]
    assert state.custom_content["feature:doc-feature-battle-smith-flash-of-genius"][
        "description"
    ].startswith("When you or a creature")


def test_index_entries_are_stored_and_searchable_by_the_gm(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    _script_index_provider(
        fake,
        [],
        summary="A small mill setting.",
        contents=["place"],
        entries=[
            {
                "title": "The Mill",
                "kind": "place",
                "excerpt": 1,
                "summary": "A lantern-lit mill beside the river.",
                "keywords": ["flour", "wheel"],
            }
        ],
    )
    document_id = _add_document(
        client,
        campaign_id,
        "# The Mill\n\nA lantern burns in the mill window. Sacks of flour fill the loft.\n\n"
        "The wheel turns slowly beside the river road, and millers carry grain inside.\n",
    )
    _wait_for_index(client, campaign_id)
    index = _state_index(app, campaign_id, document_id)
    assert index.ready
    assert index.summary == "A small mill setting."
    assert index.contents == ("place",)
    assert index.entries[0].title == "The Mill"
    assert index.entries[0].keywords == ("flour", "wheel")
    tools = _DocTools(app, campaign_id)
    listing = tools.list_documents()
    document = listing["documents"][0]
    assert document["summary"] == "A small mill setting."
    assert document["contents"] == ["place"]
    assert document["index"][0]["title"] == "The Mill"
    found = tools.search_documents("flour")
    assert found["index_matches"]
    assert found["index_matches"][0]["title"] == "The Mill"
    assert found["matches"]
    assert found["matches"][0]["kind"] == "place"
    assert found["matches"][0]["index_entry"] == "The Mill"
    state_text = documents_service.state_text(
        documents_service.document_summaries(app.state.engine, campaign_id)
    )
    assert "A small mill setting." in state_text
    assert "place" in state_text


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
def test_document_indexing_uses_each_rulesets_own_character_model(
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
    calls = _script_index_provider(fake, options, selected=[1])
    _add_document(client, campaign_id, _sample(sample), filename=sample)
    payload = _wait_for_index(client, campaign_id)
    assert payload["documents"][0]["status"] == "ready"
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    for key in expected_keys:
        assert key in state.custom_content
    assert calls[0][1] == [GLANCE_TOOL_NAME]
    assert calls[-1][1] == [TOOL_NAME]
    system = calls[-1][0][0]["content"]
    user = calls[-1][0][1]["content"]
    for expected in prompt_checks:
        assert expected in system
    assert "D&D 2024" not in system
    markers = ("Steady Hands", "Ember Sight", "Requisition", "Chronomancy")
    assert any(marker in user for marker in markers)


def test_a_large_document_is_glanced_indexed_and_only_selected_excerpts_are_extracted(
    app: FastAPI, client_factory: Callable[[], TestClient], fake: FakeProvider
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    paragraphs = [
        ("EMBER KIT " if index == 9 else f"FILLER SEGMENT {index} ")
        + ("quiet road and empty hills " * 400)
        for index in range(MAX_SCAN_CHUNKS + 1)
    ]
    text = "\n\n".join(paragraphs)
    passages = split_passages(text)
    assert len(passages) > MAX_SCAN_CHUNKS
    selected = next(
        passage.index + 1
        for passage in passages
        if "EMBER KIT" in text[passage.start : passage.end]
    )
    calls = _script_index_provider(fake, _options(), selected=[selected])
    document_id = _add_document(client, campaign_id, text)
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["options"] == 3
    assert calls[0][1] == [GLANCE_TOOL_NAME]
    assert calls[1][1] == [TOOL_NAME]
    glance_system = calls[0][0][0]["content"]
    glance_user = calls[0][0][1]["content"]
    extraction_user = calls[1][0][1]["content"]
    assert "Template kinds available" in glance_system
    assert "EMBER KIT" in glance_user
    assert "FILLER SEGMENT" in glance_user
    assert "EMBER KIT" in extraction_user
    assert "FILLER SEGMENT 0" not in extraction_user
    index = _state_index(app, campaign_id, document_id)
    excerpt = passages[selected - 1]
    assert index.entries[0].offset == excerpt.start
    assert index.entries[0].title == "Character options"
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "template:doc-background-artisan" in state.custom_content


def test_a_large_document_with_no_selected_excerpts_is_indexed_without_options(
    app: FastAPI, client_factory: Callable[[], TestClient], fake: FakeProvider
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    text = "\n\n".join(
        f"FILLER SEGMENT {index} " + ("quiet road and empty hills " * 450)
        for index in range(MAX_SCAN_CHUNKS + 1)
    )
    calls = _script_index_provider(
        fake,
        _options(),
        selected=[],
        summary="A long reference work with no playable options.",
        contents=["lore"],
        entries=[{"title": "Regional history", "kind": "lore", "excerpt": 2}],
    )
    document_id = _add_document(client, campaign_id, text)
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["summary"] == "A long reference work with no playable options."
    assert entry["options"] == 0
    assert entry["topics"] == 1
    assert calls[0][1] == [GLANCE_TOOL_NAME]
    assert len(calls) == 1
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert state.custom_content == {}
    index = _state_index(app, campaign_id, document_id)
    assert index.ready
    assert index.contents == ("lore",)
    assert index.entries[0].title == "Regional history"
    assert _account(app).credit_balance == 0


def _artificer_options() -> list[dict]:
    return [
        {
            "type": "table",
            "id": "doc-table-skills-artificer",
            "name": "Artificer Skills",
            "options": [
                "arcana",
                "history",
                "investigation",
                "medicine",
                "nature",
                "perception",
                "sleight_of_hand",
            ],
        },
        {
            "type": "feature",
            "id": "doc-feature-artificer-spellcasting",
            "name": "Spellcasting",
            "feature_type": "trait",
            "tag": "class:artificer",
            "rank": 1,
            "description": "You cast Artificer spells using Intelligence.",
            "effects": [
                {"op": "counter", "id": "cantrip_picks", "delta": 2},
                {"op": "counter", "id": "spell_picks", "delta": 2},
            ],
        },
        {
            "type": "feature",
            "id": "doc-feature-artificer-tinkers-magic",
            "name": "Tinker's Magic",
            "feature_type": "trait",
            "tag": "class:artificer",
            "rank": 1,
            "description": "You can create tiny magic items.",
        },
        {
            "type": "feature",
            "id": "doc-feature-artificer-armor-training",
            "name": "Armor Training",
            "feature_type": "trait",
            "tag": "class:artificer",
            "rank": 1,
            "description": (
                "You gain training with light and medium armor and shields, simple weapons, "
                "and proficiency with Thieves' Tools and Tinker's Tools."
            ),
        },
        {
            "type": "feature",
            "id": "doc-feature-artificer-replicate-magic-item",
            "name": "Replicate Magic Item",
            "feature_type": "trait",
            "tag": "class:artificer",
            "rank": 2,
            "description": "You can replicate a magic item plan you know.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist",
            "name": "Alchemist",
            "feature_type": "trait",
            "tag": "subclass",
            "rank": 3,
            "description": "An Artificer subclass: craft magic elixirs and potions.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist-experimental-elixir",
            "name": "Experimental Elixir",
            "feature_type": "trait",
            "tag": "subclass:alchemist",
            "rank": 3,
            "description": "You can brew experimental elixirs.",
        },
        {
            "type": "feature",
            "id": "doc-feature-alchemist-spells",
            "name": "Alchemist Spells",
            "feature_type": "trait",
            "tag": "subclass:alchemist",
            "rank": 3,
            "description": (
                "When you reach an Artificer level specified in the Alchemist Spells table, "
                "you thereafter always have the listed spells prepared."
            ),
            "learn_spells_by_level": {
                "3": ["Healing Word", "Ray of Sickness"],
            },
        },
        {
            "type": "template",
            "id": "doc-class-artificer",
            "kind": "class",
            "name": "Artificer",
            "description": "A master of invention who channels magic through tools.",
            "stats": {"hp": 7, "attack_bonus": 1},
            "counters": {
                "hit_dice": 1,
                "slot_1": 2,
                "cantrip_picks": 2,
                "spell_picks": 2,
            },
            "features": [
                "doc-feature-artificer-spellcasting",
                "doc-feature-artificer-tinkers-magic",
                "doc-feature-artificer-armor-training",
            ],
            "skill_picks": [
                {
                    "id": "class_skills",
                    "count": 2,
                    "table": "doc-table-skills-artificer",
                    "max_level": 2,
                }
            ],
            "tables": ["doc-table-skills-artificer"],
            "grant": {
                "options": [
                    {
                        "id": "a",
                        "label": "A: tinker kit",
                        "items": [
                            "Dagger",
                            "Thieves' Tools",
                            "Tinker's Tools",
                            "Dungeoneer's Pack",
                        ],
                        "equip": ["Studded Leather Armor"],
                        "silver": 160,
                    },
                    {"id": "b", "label": "B: 150 GP", "silver": 1500},
                ]
            },
            "progression": {
                "hit_die": 8,
                "saves": ["con", "int"],
                "casting": "half",
                "ability": "int",
                "slot_table": "half",
                "prepares_from_list": True,
                "subclass_level": 3,
                "asi_levels": [4, 8, 12, 16, 19],
                "fighting_style_levels": [],
                "expertise_levels": [],
                "cantrips": [2, 2, 2, 2, 2, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 4, 4, 4],
                "spells": [2, 3, 4, 5, 6, 6, 7, 7, 9, 9, 10, 10, 11, 11, 12, 12, 13, 13, 14, 14],
                "primary": ["int"],
                "primary_any": False,
                "multiclass_armor": ["light", "medium", "shield"],
                "multiclass_skills": 1,
                "multiclass_tools": ["Thieves' Tools", "Tinker's Tools"],
                "subclasses": ["doc-feature-alchemist"],
                "spell_list": {
                    "0": ["Acid Splash", "Fire Bolt", "Prestidigitation"],
                    "1": ["Cure Wounds", "Grease", "Detect Magic"],
                },
            },
        },
    ]


def test_an_indexed_custom_class_supports_accurate_dnd_character_creation(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    _script_index_provider(fake, _artificer_options(), selected=[1])
    _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["options"] == 9
    creation = client.get(f"/campaigns/{campaign_id}").text
    assert 'value="doc-class-artificer"' in creation
    assert "Artificer" in creation
    fields = {
        "stat-str": "8",
        "stat-dex": "14",
        "stat-con": "13",
        "stat-int": "15",
        "stat-wis": "12",
        "stat-cha": "10",
        "campaign-xp_rate": "Standard",
        "template-species": "human",
        "template-background": "soldier",
        "template-class": "doc-class-artificer",
        "pick-skill-class_skills-0": "arcana",
        "pick-skill-class_skills-1": "investigation",
        "grant-doc-class-artificer": "a",
        "creation-pick-doc-class-artificer-cantrips-0": "spell-acid-splash",
        "creation-pick-doc-class-artificer-cantrips-1": "spell-fire-bolt",
        "creation-pick-doc-class-artificer-spells-0": "spell-cure-wounds",
        "creation-pick-doc-class-artificer-spells-1": "spell-grease",
        "feature-choice-background-asi-soldier-scores-0": "str",
        "feature-choice-background-asi-soldier-scores-1": "dex",
        "feature-choice-background-asi-soldier-scores-2": "con",
    }
    create_character_direct(client, campaign_id, name="Rook", fields=fields)
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        rules = custom_content.effective_rule_set(app.state.content, campaign, state)
        training = state.custom_content["feature:doc-feature-artificer-armor-training"]
        assert training["armor_training"] == ["light", "medium", "shield"]
        assert training["weapon_training"] == ["simple"]
        assert training["tool_training"] == ["Thieves' Tools", "Tinker's Tools"]
        spellcasting = state.custom_content["feature:doc-feature-artificer-spellcasting"]
        assert all(effect.get("op") != "counter" for effect in spellcasting.get("effects", []))
        alchemist_spells = state.custom_content["feature:doc-feature-alchemist-spells"]
        assert alchemist_spells["learn_spells_by_level"] == {
            "3": ["spell-healing-word", "spell-ray-of-sickness"]
        }
    character = state.characters["rook"]
    spec = rules.character
    assert character.templates["class"] == "doc-class-artificer"
    assert rules.character.templates["doc-class-artificer"].tables == ()
    assert spec.features["doc-feature-artificer-armor-training"].armor_training == (
        "light",
        "medium",
        "shield",
    )
    assert spec.features["doc-feature-artificer-armor-training"].weapon_training == ("simple",)
    assert spec.features["doc-feature-artificer-armor-training"].tool_training == (
        "Thieves' Tools",
        "Tinker's Tools",
    )
    assert character.stats["hp"] == 8 + character.modifier(spec, "con")
    assert spec.skill_level(character.skills, "arcana") >= 2
    assert spec.skill_level(character.skills, "investigation") == 2
    assert "doc-feature-artificer-spellcasting" in character.features
    assert "doc-feature-artificer-tinkers-magic" in character.features
    assert "doc-feature-artificer-armor-training" in character.features
    assert "spell-acid-splash" in character.features
    assert "spell-fire-bolt" in character.features
    assert "spell-cure-wounds" in character.features
    assert "spell-grease" in character.features
    assert character.counters["slot_1"] == 2
    progression = rules.rule_data["progression"]
    alchemist = progression.subclasses["doc-feature-alchemist"]
    assert alchemist.always_prepared is True
    assert alchemist.spells[3] == ("spell-healing-word", "spell-ray-of-sickness")
    assert dnd_srd_2024._save_bonus(character, spec, progression, "con") == (
        character.modifier(spec, "con") + 2
    )
    assert dnd_srd_2024._save_bonus(character, spec, progression, "int") == (
        character.modifier(spec, "int") + 2
    )
    assert dnd_srd_2024._save_bonus(character, spec, progression, "str") == (
        character.modifier(spec, "str")
    )
    carried = {item.name for item in character.items}
    assert {"Dagger", "Thieves' Tools", "Tinker's Tools", "Dungeoneer's Pack"} <= carried
    assert character.equipped_armor == "Studded Leather Armor"
    assert character.currency.get("silver", 0) >= 160
    assert "doc-feature-artificer-replicate-magic-item" not in character.features
    close_opening(client, campaign_id)
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        rules = custom_content.effective_rule_set(app.state.content, campaign, state)
        world = custom_content.effective_world_content(app.state.content, campaign, state, rules)
    ctx = level_up.tool_context(app.state.engine, campaign_id, rules, world)
    tools = tools_for(client.app, campaign_id, rule_set=RULE_SET)
    tools.adjust_counter("Rook", "xp", 300)
    dnd_srd_2024.apply_level_up("Rook", ctx)
    with Session(app.state.engine) as session:
        promoted = load_state(session, campaign_id).characters["rook"]
    assert "doc-feature-artificer-replicate-magic-item" in promoted.features
    tools.adjust_counter("Rook", "xp", 600)
    dnd_srd_2024.apply_level_up("Rook", ctx)
    options = dnd_srd_2024.subclass_options("Rook", None, ctx)
    assert any(option["id"] == "doc-feature-alchemist" for option in options)
    dnd_srd_2024.apply_subclass_pick(
        "Rook", SimpleNamespace(counter="subclass_picks"), "doc-feature-alchemist", ctx
    )
    with Session(app.state.engine) as session:
        chosen = load_state(session, campaign_id).characters["rook"]
    assert "doc-feature-alchemist-spells" in chosen.features
    assert "spell-healing-word" in chosen.features
    assert "spell-ray-of-sickness" in chosen.features
    assert set(chosen.marks.get("always_prepared", [])) >= {
        "spell-healing-word",
        "spell-ray-of-sickness",
    }


def test_extracted_feat_picks_drop_unknown_model_keys(
    app: FastAPI, client_factory: Callable[[], TestClient], fake: FakeProvider
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    options = [
        {
            "type": "feature",
            "id": "doc-feature-marked-origin",
            "name": "Marked Origin",
            "feature_type": "feat",
            "tag": "origin",
            "rank": 1,
            "description": "You carry a dragonmark.",
        },
        {
            "type": "template",
            "id": "doc-species-marked",
            "kind": "species",
            "name": "Marked",
            "description": "A marked people.",
            "feat_picks": [
                {
                    "id": "origin",
                    "count": 1,
                    "feature_type": "feat",
                    "tags": ["origin"],
                    "label": "Origin feat",
                }
            ],
        },
    ]
    _script_index_provider(fake, options, selected=[1])
    _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["options"] == 2
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "label" not in state.custom_content["template:doc-species-marked"]["feat_picks"][0]
    assert state.custom_content["template:doc-species-marked"]["feat_picks"][0]["id"] == "origin"


def test_duplicate_tables_remap_choices_and_hollow_templates_are_skipped(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    options = [
        {
            "type": "table",
            "id": "doc-table-instinct-skills",
            "name": "Instinct Skills",
            "options": ["Deception", "Insight", "Intimidation", "Performance", "Persuasion"],
        },
        {
            "type": "table",
            "id": "doc-table-instinct-skills-b",
            "name": "Instinct Skills",
            "options": ["deception", "insight", "intimidation", "performance", "persuasion"],
        },
        {
            "type": "table",
            "id": "doc-table-shifting-options",
            "name": "Shifting Options",
            "options": [
                {"name": "Beasthide", "description": "You gain temporary hit points."},
                {"name": "Longtooth", "description": "You can bite as a bonus action."},
            ],
        },
        {
            "type": "feature",
            "id": "doc-feature-instincts",
            "name": "Instincts",
            "feature_type": "trait",
            "tag": "species",
            "description": "Choose two skills from the table.",
            "picks": [
                {
                    "id": "instincts",
                    "kind": "option",
                    "label": "Instinct Skills",
                    "count": 2,
                    "table": "doc-table-instinct-skills-b",
                }
            ],
        },
        {
            "type": "feature",
            "id": "doc-feature-shifting",
            "name": "Shifting",
            "feature_type": "trait",
            "tag": "species",
            "description": "Choose a shifting option when you shift.",
        },
        {
            "type": "template",
            "id": "doc-species-test",
            "kind": "species",
            "name": "Test Species",
            "description": "A playable people.",
            "features": ["doc-feature-instincts", "doc-feature-shifting"],
            "tables": ["doc-table-instinct-skills-b", "doc-table-shifting-options"],
        },
        {
            "type": "template",
            "id": "doc-background-hollow",
            "kind": "background",
            "name": "Hollow Background",
            "description": "A background shell whose mechanics never printed.",
        },
    ]
    _script_index_provider(fake, options, selected=[1])
    _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["options"] == 5
    assert entry["skipped"] == 2
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "table:doc-table-instinct-skills" in state.custom_content
    assert state.custom_content["table:doc-table-instinct-skills"]["options"] == [
        "deception",
        "insight",
        "intimidation",
        "performance",
        "persuasion",
    ]
    assert "table:doc-table-instinct-skills-b" not in state.custom_content
    instincts = state.custom_content["feature:doc-feature-instincts"]
    assert instincts["picks"][0]["table"] == "doc-table-instinct-skills"
    species = state.custom_content["template:doc-species-test"]
    assert species["tables"] == ["doc-table-shifting-options"]
    assert "template:doc-background-hollow" not in state.custom_content
    creation = client.get(f"/campaigns/{campaign_id}").text
    assert "Test Species" in creation
    assert "Hollow Background" not in creation


def test_feat_options_offer_dragonmark_feats_until_the_character_has_one(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    create_character_direct(client, campaign_id, name="Rook", fields=FIGHTER_FIELDS)
    close_opening(client, campaign_id)
    tools = tools_for(client.app, campaign_id, rule_set=RULE_SET)
    tools.create_custom_content(
        {
            "type": "feature",
            "id": "doc-feat-mark-test",
            "name": "Mark of Test",
            "feature_type": "feat",
            "tag": "dragonmark",
            "rank": 0,
            "description": "You bear a dragonmark.",
        }
    )
    tools.create_custom_content(
        {
            "type": "feature",
            "id": "doc-feat-mark-second",
            "name": "Mark of Second",
            "feature_type": "feat",
            "tag": "dragonmark",
            "rank": 0,
            "description": "You bear another possible dragonmark.",
        }
    )
    tools.create_custom_content(
        {
            "type": "feature",
            "id": "doc-feat-general-test",
            "name": "Test General Feat",
            "feature_type": "feat",
            "tag": "general",
            "rank": 4,
            "description": "A general feat.",
        }
    )
    tools.create_custom_content(
        {
            "type": "feature",
            "id": "doc-feat-greater-test",
            "name": "Greater Mark of Test",
            "feature_type": "feat",
            "tag": "general",
            "rank": 4,
            "description": "A greater mark feat.",
            "requires_feature": "doc-feat-mark-test",
        }
    )
    tools.create_custom_content(
        {
            "type": "feature",
            "id": "doc-feat-greater-second",
            "name": "Greater Mark of Second",
            "feature_type": "feat",
            "tag": "general",
            "rank": 4,
            "description": "Another greater mark feat.",
            "requires_feature": "doc-feat-mark-second",
        }
    )
    tools.create_custom_content(
        {
            "type": "feature",
            "id": "doc-feat-epic-test",
            "name": "Test Epic Boon",
            "feature_type": "feat",
            "tag": "epic-boon",
            "rank": 19,
            "description": "An epic boon feat.",
        }
    )
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        rules = custom_content.effective_rule_set(app.state.content, campaign, state)
        world = custom_content.effective_world_content(app.state.content, campaign, state, rules)
    ctx = level_up.tool_context(app.state.engine, campaign_id, rules, world)

    offered = {option["id"] for option in dnd_srd_2024.feat_options("Rook", None, ctx, level=4)}
    assert {"doc-feat-mark-test", "doc-feat-mark-second", "doc-feat-general-test"} <= offered
    assert "doc-feat-greater-test" not in offered
    assert "doc-feat-greater-second" not in offered
    assert "doc-feat-epic-test" not in offered

    tools.grant_custom_feature("Rook", "doc-feat-mark-test")
    offered = {option["id"] for option in dnd_srd_2024.feat_options("Rook", None, ctx, level=4)}
    assert "doc-feat-mark-test" not in offered
    assert "doc-feat-mark-second" not in offered
    assert "doc-feat-general-test" in offered
    assert "doc-feat-greater-test" in offered
    assert "doc-feat-greater-second" not in offered


def test_indexed_table_definitions_supply_template_skill_picks(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    options = [
        {
            "type": "table",
            "id": "doc-skills-artificer",
            "name": "Artificer Skills",
            "options": [
                "arcana",
                "history",
                "investigation",
                "medicine",
                "nature",
                "perception",
                "sleight_of_hand",
            ],
        },
        {
            "type": "template",
            "id": "doc-background-tinker",
            "kind": "background",
            "name": "Tinker",
            "description": "You learned a trade in a crowded workshop.",
            "skill_picks": [
                {
                    "id": "tinker_skills",
                    "count": 1,
                    "table": "doc-skills-artificer",
                    "max_level": 2,
                }
            ],
        },
    ]
    _script_index_provider(fake, options, selected=[1])
    _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["options"] == 2
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        rules = custom_content.effective_rule_set(app.state.content, campaign, state)
    assert "table:doc-skills-artificer" in state.custom_content
    table = rules.character.tables["doc-skills-artificer"]
    assert {option.value for option in table} >= {"arcana", "history", "sleight_of_hand"}
    template = rules.character.templates["doc-background-tinker"]
    assert template.skill_picks[0].table == "doc-skills-artificer"
    assert template.skill_picks[0].count == 1
    creation = client.get(f"/campaigns/{campaign_id}").text
    assert 'value="doc-background-tinker"' in creation


def test_a_legacy_document_without_an_index_is_indexed_when_the_page_opens(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    text = (
        "# Old Options\n\n"
        + ("A shipwright chooses timber carefully and keeps the yard in order. " * 4)
        + "\n"
    )
    from cygnusloom.db.models import utcnow

    with Session(app.state.engine) as session:
        row = CampaignDocument(
            campaign_id=campaign_id,
            name="old-options.md",
            kind="markdown",
            characters=len(text),
            credits=0,
            text=text,
            sections="[]",
            index_data="",
            created_at=utcnow(),
        )
        session.add(row)
        session.commit()
        document_id = row.id or 0
    assert _state_index(app, campaign_id, document_id).ready is False
    page = client.get(f"/campaigns/{campaign_id}")
    assert page.status_code == 200
    payload = _wait_for_index(client, campaign_id)
    entry = payload["documents"][0]
    assert entry["status"] == "ready"
    assert entry["indexed"] is True
    assert entry["summary"] == "A source document."
    assert _state_index(app, campaign_id, document_id).ready


def test_a_small_no_option_document_skips_an_extraction_call(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    calls = _script_index_provider(
        fake,
        _options(),
        selected=[],
        summary="A reference page.",
        contents=["lore"],
        entries=[{"title": "Lore", "kind": "lore", "excerpt": 1}],
    )
    _add_document(client, campaign_id, _document_with_options())
    payload = _wait_for_index(client, campaign_id)
    assert payload["documents"][0]["status"] == "ready"
    assert payload["documents"][0]["options"] == 0
    assert len(calls) == 1
    assert calls[0][1] == [GLANCE_TOOL_NAME]


def test_extraction_runs_with_bounded_concurrency_and_preserves_order(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    paragraphs = [
        f"CHUNK MARKER {index} " + ("quiet road and empty hills " * 400)
        for index in range(MAX_SCAN_CHUNKS + 1)
    ]
    text = "\n\n".join(paragraphs)
    selected = list(range(1, 9))
    active = 0
    peak = 0

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        nonlocal active, peak
        names = [spec["function"]["name"] for spec in tools or []]
        if GLANCE_TOOL_NAME in names:
            arguments = {
                "summary": "An options manual.",
                "contents": ["character_option"],
                "entries": [
                    {
                        "title": f"Option {index}",
                        "kind": "character_option",
                        "excerpt": index,
                    }
                    for index in selected
                ],
                "character_excerpts": selected,
            }
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="glance",
                        name=GLANCE_TOOL_NAME,
                        arguments=json.dumps(arguments),
                    ),
                ),
            )
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.05)
            user = messages[1]["content"]
            match = re.search(r"CHUNK MARKER (\d+)", user)
            assert match is not None
            index = int(match.group(1))
            option = {
                "type": "feature",
                "id": f"doc-feature-option-{index}",
                "name": f"Option {index}",
                "feature_type": "trait",
                "tag": "general",
                "description": "A playable choice.",
            }
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="extract",
                        name=TOOL_NAME,
                        arguments=json.dumps({"options": [{"definition": option}]}),
                    ),
                ),
            )
        finally:
            active -= 1

    fake.chat = chat  # type: ignore[method-assign]
    _add_document(client, campaign_id, text)
    payload = _wait_for_index(client, campaign_id)
    assert payload["documents"][0]["status"] == "ready"
    assert payload["documents"][0]["options"] == len(selected)
    assert 1 < peak <= MAX_CONCURRENT_EXTRACTIONS
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert list(state.custom_content) == [
        f"feature:doc-feature-option-{index}" for index in range(len(selected))
    ]


def test_extraction_keeps_all_candidates_beyond_the_old_scan_cap(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
):
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, world_template=WORLD, rule_set=RULE_SET)
    paragraphs = [
        f"CHUNK MARKER {index} " + ("quiet road and empty hills " * 400)
        for index in range(MAX_SCAN_CHUNKS)
    ]
    text = "\n\n".join(paragraphs)
    selected = list(range(1, MAX_SCAN_CHUNKS + 1))
    per_chunk = 20

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        names = [spec["function"]["name"] for spec in tools or []]
        if GLANCE_TOOL_NAME in names:
            arguments = {
                "summary": "An options manual.",
                "contents": ["character_option"],
                "entries": [
                    {
                        "title": f"Option {index}",
                        "kind": "character_option",
                        "excerpt": index,
                    }
                    for index in selected
                ],
                "character_excerpts": selected,
            }
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="glance",
                        name=GLANCE_TOOL_NAME,
                        arguments=json.dumps(arguments),
                    ),
                ),
            )
        user = messages[1]["content"]
        match = re.search(r"CHUNK MARKER (\d+)", user)
        assert match is not None
        index = int(match.group(1))
        options = [
            {
                "definition": {
                    "type": "feature",
                    "id": f"doc-feature-option-{index}-{number}",
                    "name": f"Option {index} {number}",
                    "feature_type": "trait",
                    "tag": "general",
                    "description": "A playable choice.",
                }
            }
            for number in range(per_chunk)
        ]
        return ChatReply(
            text="",
            tool_requests=(
                ToolRequest(
                    id="extract",
                    name=TOOL_NAME,
                    arguments=json.dumps({"options": options}),
                ),
            ),
        )

    fake.chat = chat  # type: ignore[method-assign]
    _add_document(client, campaign_id, text)
    payload = _wait_for_index(client, campaign_id)
    assert payload["documents"][0]["status"] == "ready"
    assert payload["documents"][0]["options"] == len(selected) * per_chunk
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert len(state.custom_content) == len(selected) * per_chunk
    assert "feature:doc-feature-option-11-19" in state.custom_content


def test_truncated_excerpt_retries_in_parallel_parts():
    chunk = ScanChunk(
        title="Option chapter",
        text=("FIRST PART " * 220) + "\n\n" + ("SECOND PART " * 220),
        start=0,
        end=0,
    )
    calls: list[str] = []

    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        user = messages[1]["content"]
        calls.append(user)
        if "FIRST PART" in user and "SECOND PART" in user:
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="truncated",
                        name=TOOL_NAME,
                        arguments='{"options": [{"definition": {"id":',
                    ),
                ),
            )
        marker = "first" if "FIRST PART" in user else "second"
        option = {
            "type": "feature",
            "id": f"doc-feature-{marker}",
            "name": marker.title(),
            "feature_type": "trait",
            "tag": "general",
            "description": "A playable choice.",
        }
        return ChatReply(
            text="",
            tool_requests=(
                ToolRequest(
                    id="part",
                    name=TOOL_NAME,
                    arguments=json.dumps({"options": [{"definition": option}]}),
                ),
            ),
        )

    provider = SimpleNamespace(chat=chat)

    async def run() -> list[dict]:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_EXTRACTIONS)
        return await _extract_chunk(
            provider,
            "model",
            "system prompt",
            "options.md",
            1,
            1,
            chunk,
            semaphore,
        )

    found = asyncio.run(run())
    assert [item["id"] for item in found] == [
        "doc-feature-first",
        "doc-feature-second",
    ]
    assert len(calls) == 3


def test_the_document_profile_hook_is_owned_by_its_rule_set(app: FastAPI):
    rules = app.state.content.rule_sets
    dnd = rules["dnd-srd-2024"]
    cairn = rules["cairn2e"]
    assert dnd.document_profile is not None
    assert cairn.document_profile is None
    dnd_prompt = _system_prompt(dnd)
    assert "D&D class level-progression object" in dnd_prompt
    assert "hit_die (integer, optional): Hit Point Die size" in dnd_prompt
    assert "Choices: none, full, half, pact" in dnd_prompt
    assert "D&D subclass always has prepared" in dnd_prompt
    assert "Hit Point Die size" not in _system_prompt(cairn)
    assert "D&D subclass always has prepared" not in _system_prompt(cairn)
    assert "Class Progression" not in _glance_system_prompt(cairn)


def test_document_guides_document_every_loader_field() -> None:
    from cygnusloom.content import custom_guides
    from cygnusloom.content.library import CHARACTER_DEFINITION_KEYS

    for kind in ("feature", "template"):
        documented = {field.name for field in custom_guides.guide(kind).fields}
        assert CHARACTER_DEFINITION_KEYS[kind] <= documented
