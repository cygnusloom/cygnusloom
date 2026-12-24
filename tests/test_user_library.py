"""Private account libraries: JSON assets, compiled documents, and campaign reuse."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import replace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from cygnusloom import CAMPAIGN_MAJOR_VERSION
from cygnusloom.config import Settings
from cygnusloom.db.models import (
    Campaign,
    CampaignDocument,
    User,
    UserLibraryItem,
    UserLibraryVariant,
)
from cygnusloom.llm.base import ChatReply, ToolRequest
from cygnusloom.llm.fake import FakeProvider
from cygnusloom.services import campaign_files, credits, custom_content, user_library
from cygnusloom.services.document_options import GLANCE_TOOL_NAME, TOOL_NAME
from cygnusloom.services.events import load_state
from tests.conftest import csrf_token, make_app
from tests.factories import (
    close_opening,
    create_campaign_direct,
    create_character_direct,
    signed_in_client,
)

RULESET = "rolltest"
WORLD = "testhollow"


def _script_extract(fake: FakeProvider, definition: dict) -> None:
    async def chat(model: str, messages: list[dict], tools: list[dict] | None = None):
        names = [spec["function"]["name"] for spec in tools or []]
        if GLANCE_TOOL_NAME in names:
            arguments = {
                "summary": "A short library source with one option.",
                "contents": ["character_option"],
                "entries": [
                    {
                        "title": definition["name"],
                        "kind": "character_option",
                        "excerpt": 1,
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
        if TOOL_NAME in names:
            return ChatReply(
                text="",
                tool_requests=(
                    ToolRequest(
                        id="extract",
                        name=TOOL_NAME,
                        arguments=json.dumps({"options": [{"definition": definition}]}),
                    ),
                ),
            )
        return ChatReply(text="ok")

    fake.chat = chat  # type: ignore[method-assign]


def _set_price(app: FastAPI, model_id: str, price: int) -> None:
    from cygnusloom.db.models import LlmModel

    provider, _, model = model_id.partition("/")
    with Session(app.state.engine) as session:
        row = session.exec(
            select(LlmModel).where(LlmModel.provider == provider, LlmModel.model == model)
        ).one()
        row.credits_per_turn = price
        session.add(row)
        session.commit()


def _source_text() -> str:
    return (
        "# Library Source\n\n"
        "The old dock keeps a careful ledger of every tide and cargo. Ferry crews trust it "
        "because each entry is written twice and checked against the harbor bell.\n"
    )


def _feature_definition(ident: str = "doc-feature-library-keel") -> dict:
    return {
        "type": "feature",
        "id": ident,
        "name": "Library Keel",
        "feature_type": "trait",
        "tag": "",
        "rank": 0,
        "description": "A test trait extracted from a library document.",
    }


def _wait_variant(
    app: FastAPI,
    item_id: int,
    rule_set_id: str,
    *,
    timeout: float = 5.0,
) -> UserLibraryVariant:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with Session(app.state.engine) as session:
            row = session.exec(
                select(UserLibraryVariant).where(
                    UserLibraryVariant.item_id == item_id,
                    UserLibraryVariant.rule_set_id == rule_set_id,
                )
            ).first()
        if row is not None and row.status in ("ready", "failed"):
            return row
        time.sleep(0.02)
    raise AssertionError("library variant did not finish compiling")


def _wait_campaign_documents(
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
        if not payload.get("active") and payload.get("documents"):
            return payload
        time.sleep(0.02)
    raise AssertionError(f"campaign documents did not finish: {payload}")


def test_library_json_upload_edit_visibility_and_delete(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    other = signed_in_client(client_factory, email="other@example.com")
    page = client.get("/library")
    assert page.status_code == 200
    assert "Your library" in page.text
    definition = {
        "type": "feature",
        "id": "library-test-feature",
        "name": "Library Test Feature",
        "feature_type": "trait",
        "tag": "",
        "rank": 0,
        "description": "A feature from pasted JSON.",
    }
    response = client.post(
        "/library/json",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "name": "My JSON pack",
            "json_text": json.dumps(definition),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    with Session(app.state.engine) as session:
        rows = list(session.exec(select(UserLibraryItem)).all())
    assert len(rows) == 1
    item = rows[0]
    assert item.kind == user_library.ITEM_DEFINITIONS
    assert "My JSON pack" in client.get("/library").text
    assert "My JSON pack" not in other.get("/library").text

    bad = client.post(
        f"/library/json/{item.id}",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "name": "Broken",
            "json_text": "{not valid json",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 400
    updated = {**definition, "name": "Edited Library Feature"}
    saved = client.post(
        f"/library/json/{item.id}",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "name": "Edited pack",
            "json_text": json.dumps(updated),
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    with Session(app.state.engine) as session:
        row = session.get(UserLibraryItem, item.id)
        assert row is not None and row.name == "Edited pack"
        assert "Edited Library Feature" in row.json_data

    removed = client.post(
        f"/library/items/{item.id}/delete",
        data={"csrf_token": csrf_token(client, "/library")},
        follow_redirects=False,
    )
    assert removed.status_code == 303
    with Session(app.state.engine) as session:
        assert session.exec(select(UserLibraryItem)).first() is None


def test_library_custom_rule_set_and_world_are_snapshotted_into_campaign(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    token = csrf_token(client, "/library")
    rule_set_bundle = [
        {
            "type": "rule_set",
            "id": "library-variant",
            "name": "Library Variant",
            "description": "A private variant of the test rule set.",
            "base_rule_set": RULESET,
        }
    ]
    response = client.post(
        "/library/json",
        data={"csrf_token": token, "json_text": json.dumps(rule_set_bundle)},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    world_bundle = [
        {
            "type": "world",
            "id": "library-world",
            "name": "Library World",
            "description": "A private test world.",
            "rule_set": RULESET,
        }
    ]
    response = client.post(
        "/library/json",
        data={"csrf_token": token, "json_text": json.dumps(world_bundle)},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    new_form = client.get("/campaigns/new")
    assert new_form.status_code == 200
    assert 'value="library-variant"' in new_form.text
    assert 'value="library-world"' in new_form.text

    created = client.post(
        "/campaigns/new",
        data={
            "csrf_token": csrf_token(client, "/campaigns/new"),
            "label": "Library campaign",
            "rule_set": "library-variant",
            "world_template": "library-world",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    campaign_id = int(created.headers["location"].rsplit("/", 1)[-1])
    with Session(app.state.engine) as session:
        from cygnusloom.db.models import Campaign

        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        assert campaign.rule_set_bundle
        assert campaign.world_bundle
    page = client.get(f"/campaigns/{campaign_id}")
    assert page.status_code == 200
    assert "Library Variant" in page.text or "Library World" in page.text

    with Session(app.state.engine) as session:
        from cygnusloom.db.models import Campaign

        campaign = session.get(Campaign, campaign_id)
        state = load_state(session, campaign_id)
    effective = custom_content.rule_set_for_campaign(app.state.content, campaign, state)
    assert effective is not None and effective.name == "Library Variant"
    # Deleting the library assets does not break the campaign's snapshot.
    with Session(app.state.engine) as session:
        items = list(session.exec(select(UserLibraryItem)).all())
    for item in items:
        user_library.delete_item(app.state.engine, item.user_id, item.id or 0)
    assert client.get(f"/campaigns/{campaign_id}").status_code == 200


def test_library_definition_pack_adds_to_campaign_at_creation_and_in_settings(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    definition = {
        "type": "feature",
        "id": "library-pack-feature",
        "name": "Pack Feature",
        "feature_type": "trait",
        "tag": "",
        "rank": 0,
        "description": "A feature from a definition pack.",
    }
    uploaded = client.post(
        "/library/json",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "name": "Roll feature pack",
            "json_text": json.dumps([definition]),
            "rule_set": RULESET,
        },
        follow_redirects=False,
    )
    assert uploaded.status_code == 303, uploaded.text
    with Session(app.state.engine) as session:
        item = session.exec(select(UserLibraryItem)).one()

    form = client.get("/campaigns/new")
    assert "Roll feature pack" in form.text
    created = client.post(
        "/campaigns/new",
        data={
            "csrf_token": csrf_token(client, "/campaigns/new"),
            "label": "Pack campaign",
            "rule_set": RULESET,
            "world_template": WORLD,
            "library_items": str(item.id),
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    campaign_id = int(created.headers["location"].rsplit("/", 1)[-1])
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "feature:library-pack-feature" in state.custom_content

    second = create_campaign_direct(
        client, label="Second pack campaign", world_template=WORLD, rule_set=RULESET
    )
    create_character_direct(client, second)
    close_opening(client, second)
    settings_page = client.get(f"/campaigns/{second}")
    assert settings_page.status_code == 200
    assert "Roll feature pack" in settings_page.text
    added = client.post(
        f"/campaigns/{second}/library",
        data={
            "csrf_token": csrf_token(client, f"/campaigns/{second}"),
            "library_items": str(item.id),
        },
        follow_redirects=False,
    )
    assert added.status_code == 303, added.text
    with Session(app.state.engine) as session:
        state = load_state(session, second)
    assert "feature:library-pack-feature" in state.custom_content


def test_library_document_compiles_once_and_copies_to_campaign(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
) -> None:
    client = signed_in_client(client_factory)
    _script_extract(fake, _feature_definition())
    response = client.post(
        "/library/documents",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "rule_set": RULESET,
            "model": "fake/scripted",
            "confirm_upload": "1",
        },
        files={"file": ("library-source.md", _source_text().encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    with Session(app.state.engine) as session:
        item = session.exec(select(UserLibraryItem)).one()
    variant = _wait_variant(app, item.id or 0, RULESET)
    assert variant.status == "ready", variant.error
    assert "Library Keel" in variant.definitions
    assert variant.index_data

    campaign_id = create_campaign_direct(
        client, label="Copy campaign", world_template=WORLD, rule_set=RULESET
    )
    added = client.post(
        f"/campaigns/{campaign_id}/library",
        data={
            "csrf_token": csrf_token(client, f"/campaigns/{campaign_id}"),
            "library_items": str(item.id),
        },
        follow_redirects=False,
    )
    assert added.status_code == 303, added.text
    with Session(app.state.engine) as session:
        documents = list(
            session.exec(
                select(CampaignDocument).where(CampaignDocument.campaign_id == campaign_id)
            ).all()
        )
        state = load_state(session, campaign_id)
    assert len(documents) == 1
    assert documents[0].index_data
    assert "feature:doc-feature-library-keel" in state.custom_content


def test_campaign_document_upload_can_save_its_index_to_the_library(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
) -> None:
    client = signed_in_client(client_factory)
    _script_extract(fake, _feature_definition())
    campaign_id = create_campaign_direct(
        client, label="Save capture", world_template=WORLD, rule_set=RULESET
    )
    uploaded = client.post(
        f"/campaigns/{campaign_id}/documents",
        data={
            "csrf_token": csrf_token(client, f"/campaigns/{campaign_id}"),
            "save_to_library": "1",
            "confirm_upload": "1",
        },
        files={"file": ("campaign-source.md", _source_text().encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303, uploaded.text
    payload = _wait_campaign_documents(client, campaign_id)
    assert payload["documents"][0]["status"] == "ready"
    deadline = time.monotonic() + 5
    item = None
    while time.monotonic() < deadline:
        with Session(app.state.engine) as session:
            item = session.exec(select(UserLibraryItem)).first()
        if item is not None:
            break
        time.sleep(0.02)
    assert item is not None
    assert item.kind == user_library.ITEM_DOCUMENT
    variant = _wait_variant(app, item.id or 0, RULESET)
    assert variant.status == "ready", variant.error
    assert "Library Keel" in variant.definitions


def test_uncompiled_library_document_compiles_when_added_to_campaign(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
) -> None:
    _set_price(app, "fake/scripted", 0)
    client = signed_in_client(client_factory)
    uploaded = client.post(
        "/library/documents",
        data={"csrf_token": csrf_token(client, "/library")},
        files={"file": ("plain-source.md", _source_text().encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303, uploaded.text
    with Session(app.state.engine) as session:
        item = session.exec(select(UserLibraryItem)).one()
        assert session.exec(select(UserLibraryVariant)).first() is None
    _script_extract(fake, _feature_definition())
    campaign_id = create_campaign_direct(
        client, label="Uncompiled add", world_template=WORLD, rule_set=RULESET
    )
    added = client.post(
        f"/campaigns/{campaign_id}/library",
        data={
            "csrf_token": csrf_token(client, f"/campaigns/{campaign_id}"),
            "library_items": str(item.id),
        },
        follow_redirects=False,
    )
    assert added.status_code == 303, added.text
    with Session(app.state.engine) as session:
        document = session.exec(
            select(CampaignDocument).where(CampaignDocument.campaign_id == campaign_id)
        ).one()
        assert document.library_item_id == item.id
    payload = _wait_campaign_documents(client, campaign_id)
    assert payload["documents"][0]["status"] == "ready"
    variant = _wait_variant(app, item.id or 0, RULESET)
    assert variant.status == "ready", variant.error
    assert "Library Keel" in variant.definitions


def test_existing_campaign_document_can_be_saved_to_library(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
) -> None:
    _set_price(app, "fake/scripted", 0)
    client = signed_in_client(client_factory)
    _script_extract(fake, _feature_definition())
    campaign_id = create_campaign_direct(
        client, label="Save later", world_template=WORLD, rule_set=RULESET
    )
    uploaded = client.post(
        f"/campaigns/{campaign_id}/documents",
        data={
            "csrf_token": csrf_token(client, f"/campaigns/{campaign_id}"),
            "confirm_upload": "1",
        },
        files={"file": ("later-source.md", _source_text().encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303, uploaded.text
    _wait_campaign_documents(client, campaign_id)
    with Session(app.state.engine) as session:
        document = session.exec(
            select(CampaignDocument).where(CampaignDocument.campaign_id == campaign_id)
        ).one()
    saved = client.post(
        f"/campaigns/{campaign_id}/documents/{document.id}/save-to-library",
        data={"csrf_token": csrf_token(client, f"/campaigns/{campaign_id}")},
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text
    with Session(app.state.engine) as session:
        item = session.exec(select(UserLibraryItem)).one()
        assert item.kind == user_library.ITEM_DOCUMENT
    variant = _wait_variant(app, item.id or 0, RULESET)
    assert variant.status == "ready", variant.error
    assert "Library Keel" in variant.definitions


def test_a_library_document_can_compile_variants_for_several_rule_sets(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
) -> None:
    _set_price(app, "fake/scripted", 0)
    client = signed_in_client(client_factory)
    _script_extract(fake, _feature_definition())
    uploaded = client.post(
        "/library/documents",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "rule_set": RULESET,
            "model": "fake/scripted",
            "confirm_upload": "1",
        },
        files={"file": ("variants.md", _source_text().encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303, uploaded.text
    with Session(app.state.engine) as session:
        item = session.exec(select(UserLibraryItem)).one()
    _wait_variant(app, item.id or 0, RULESET)
    _script_extract(fake, _feature_definition("doc-feature-library-dnd"))
    compiled = client.post(
        f"/library/items/{item.id}/compile",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "rule_set": "dnd-srd-2024",
            "model": "fake/scripted",
            "confirm_upload": "1",
        },
        follow_redirects=False,
    )
    assert compiled.status_code == 303, compiled.text
    second = _wait_variant(app, item.id or 0, "dnd-srd-2024")
    assert second.status == "ready", second.error
    with Session(app.state.engine) as session:
        variants = list(
            session.exec(
                select(UserLibraryVariant).where(UserLibraryVariant.item_id == item.id)
            ).all()
        )
    assert {variant.rule_set_id for variant in variants} == {RULESET, "dnd-srd-2024"}


def test_mismatched_library_document_recompiles_and_caches_for_the_campaign(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
) -> None:
    _set_price(app, "fake/scripted", 0)
    client = signed_in_client(client_factory)
    _script_extract(fake, _feature_definition())
    uploaded = client.post(
        "/library/documents",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "rule_set": RULESET,
            "model": "fake/scripted",
            "confirm_upload": "1",
        },
        files={"file": ("mismatch.md", _source_text().encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303, uploaded.text
    with Session(app.state.engine) as session:
        item = session.exec(select(UserLibraryItem)).one()
    _wait_variant(app, item.id or 0, RULESET)
    _script_extract(fake, _feature_definition("doc-feature-library-mismatch"))
    campaign_id = create_campaign_direct(
        client, label="Mismatch campaign", world_template=WORLD, rule_set="dnd-srd-2024"
    )
    added = client.post(
        f"/campaigns/{campaign_id}/library",
        data={
            "csrf_token": csrf_token(client, f"/campaigns/{campaign_id}"),
            "library_items": str(item.id),
        },
        follow_redirects=False,
    )
    assert added.status_code == 303, added.text
    payload = _wait_campaign_documents(client, campaign_id)
    assert payload["documents"][0]["status"] == "ready"
    variant = _wait_variant(app, item.id or 0, "dnd-srd-2024")
    assert variant.status == "ready", variant.error
    assert "Library Keel" in variant.definitions
    with Session(app.state.engine) as session:
        state = load_state(session, campaign_id)
    assert "feature:doc-feature-library-mismatch" in state.custom_content


def test_campaign_export_and_import_keep_custom_rule_set_and_world_snapshots(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    settings: Settings,
    tmp_path,
) -> None:
    client = signed_in_client(client_factory)
    token = csrf_token(client, "/library")
    rule_set_bundle = [
        {
            "type": "rule_set",
            "id": "library-variant",
            "name": "Library Variant",
            "description": "A private variant of the test rule set.",
            "base_rule_set": RULESET,
        }
    ]
    assert (
        client.post(
            "/library/json",
            data={"csrf_token": token, "json_text": json.dumps(rule_set_bundle)},
            follow_redirects=False,
        ).status_code
        == 303
    )
    world_bundle = [
        {
            "type": "world",
            "id": "library-world",
            "name": "Library World",
            "description": "A private test world.",
            "rule_set": "library-variant",
        }
    ]
    assert (
        client.post(
            "/library/json",
            data={"csrf_token": token, "json_text": json.dumps(world_bundle)},
            follow_redirects=False,
        ).status_code
        == 303
    )
    created = client.post(
        "/campaigns/new",
        data={
            "csrf_token": csrf_token(client, "/campaigns/new"),
            "label": "Portable library campaign",
            "rule_set": "library-variant",
            "world_template": "library-world",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    campaign_id = int(created.headers["location"].rsplit("/", 1)[-1])
    exported = client.get(f"/campaigns/{campaign_id}/export")
    assert exported.status_code == 200
    document = campaign_files.read_export(exported.content)
    assert document["campaign"]["rule_set_bundle"] is not None
    assert document["campaign"]["world_bundle"] is not None

    target_settings = replace(
        settings,
        database_url=f"sqlite:///{tmp_path / 'target.db'}",
        auto_create_schema=True,
    )
    target_app = make_app(target_settings, FakeProvider())
    target_client = signed_in_client(lambda: TestClient(target_app))
    imported = target_client.post(
        "/campaigns/import",
        data={"csrf_token": csrf_token(target_client, "/campaigns")},
        files={"file": ("campaign.json", exported.content, "application/json")},
        follow_redirects=False,
    )
    assert imported.status_code == 303, imported.text
    new_id = int(imported.headers["location"].rsplit("/", 1)[-1])
    with Session(target_app.state.engine) as session:
        campaign = session.get(Campaign, new_id)
        assert campaign is not None
        assert campaign.rule_set_bundle
        assert campaign.world_bundle
        state = load_state(session, new_id)
    effective = custom_content.rule_set_for_campaign(target_app.state.content, campaign, state)
    assert effective is not None and effective.name == "Library Variant"
    assert target_client.get(f"/campaigns/{new_id}").status_code == 200
    assert CAMPAIGN_MAJOR_VERSION >= 6


def test_library_document_upload_quotes_and_confirms_a_paid_compilation(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
) -> None:
    _set_price(app, "fake/scripted", 2)
    client = signed_in_client(client_factory)
    with Session(app.state.engine) as session:
        user = session.exec(select(User).where(User.email == "ada@example.com")).one()
    credits.set_balance(app.state.engine, user.id or 0, 100, reason="test")
    _script_extract(fake, _feature_definition())
    quote = client.post(
        "/library/documents/quote",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "model": "fake/scripted",
            "rule_set": "",
        },
        files={"file": ("priced.md", _source_text().encode("utf-8"), "text/markdown")},
    )
    assert quote.status_code == 200, quote.text
    free = quote.json()
    assert free["total"] == 0
    assert free["token"]
    repriced = client.post(
        "/library/documents/quote",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "upload_token": free["token"],
            "model": "fake/scripted",
            "rule_set": RULESET,
        },
    )
    assert repriced.status_code == 200, repriced.text
    priced = repriced.json()
    assert priced["total"] > 0
    pending = client.post(
        "/library/documents",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "upload_token": priced["token"],
            "model": "fake/scripted",
            "rule_set": RULESET,
        },
        follow_redirects=False,
    )
    assert pending.status_code == 200
    assert "Confirm library documents" in pending.text
    with Session(app.state.engine) as session:
        assert session.exec(select(UserLibraryItem)).first() is None
    confirmed = client.post(
        "/library/documents",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "upload_token": priced["token"],
            "model": "fake/scripted",
            "rule_set": RULESET,
            "confirm_upload": "1",
        },
        follow_redirects=False,
    )
    assert confirmed.status_code == 303, confirmed.text
    with Session(app.state.engine) as session:
        item = session.exec(select(UserLibraryItem)).one()
    _wait_variant(app, item.id or 0, RULESET)
    assert credits.balance(app.state.engine, user.id or 0) == 100 - priced["total"]


def test_library_page_edits_a_compiled_variant_json(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
) -> None:
    _set_price(app, "fake/scripted", 0)
    client = signed_in_client(client_factory)
    _script_extract(fake, _feature_definition())
    uploaded = client.post(
        "/library/documents",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "rule_set": RULESET,
            "model": "fake/scripted",
            "confirm_upload": "1",
        },
        files={"file": ("editable.md", _source_text().encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303, uploaded.text
    with Session(app.state.engine) as session:
        item = session.exec(select(UserLibraryItem)).one()
    variant = _wait_variant(app, item.id or 0, RULESET)
    page = client.get("/library")
    assert "Edit compiled JSON" in page.text
    assert "Roll Test" in page.text
    edited = {**_feature_definition(), "name": "Edited Keel"}
    saved = client.post(
        f"/library/items/{item.id}/variants/{variant.id}",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "definitions_text": json.dumps([edited]),
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text
    with Session(app.state.engine) as session:
        row = session.get(UserLibraryVariant, variant.id)
        assert row is not None and "Edited Keel" in row.definitions
    bad = client.post(
        f"/library/items/{item.id}/variants/{variant.id}",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "definitions_text": "not json",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 400


def test_library_reading_room_selects_documents_and_json_assets(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    uploaded = client.post(
        "/library/documents",
        data={"csrf_token": csrf_token(client, "/library")},
        files={"file": ("plain-source.md", _source_text().encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303, uploaded.text
    with Session(app.state.engine) as session:
        document = session.exec(select(UserLibraryItem)).one()
    assert uploaded.headers["location"] == f"/library?item=doc:{document.id}"

    detail = client.get(uploaded.headers["location"])
    assert detail.status_code == 200
    assert "library-room is-detail" in detail.text
    assert "Stored only." in detail.text
    assert "Compile for another rule set" in detail.text
    assert f'href="/library?item=doc:{document.id}" aria-current="true"' in detail.text

    definition = {
        "type": "feature",
        "id": "reading-room-feature",
        "name": "Reading Room Feature",
        "feature_type": "trait",
        "tag": "",
        "rank": 0,
        "description": "A feature stored as a JSON asset.",
    }
    added = client.post(
        "/library/json",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "name": "Reading room pack",
            "json_text": json.dumps(definition),
        },
        follow_redirects=False,
    )
    assert added.status_code == 303, added.text
    with Session(app.state.engine) as session:
        pack = session.exec(select(UserLibraryItem).where(UserLibraryItem.id != document.id)).one()
    assert added.headers["location"] == f"/library?item=json:{pack.id}"

    json_detail = client.get(added.headers["location"])
    assert json_detail.status_code == 200
    assert "library-room is-detail" in json_detail.text
    assert "Contents preview" in json_detail.text
    assert "Reading Room Feature" in json_detail.text
    assert f'data-dialog-open="dialog-json-{pack.id}"' in json_detail.text
    assert f'href="/library?item=json:{pack.id}" aria-current="true"' in json_detail.text

    # A bare visit shows the list and details on desktop, and stays on the list on mobile.
    default = client.get("/library")
    assert default.status_code == 200
    assert '<div class="library-room">' in default.text
    assert "Stored only." in default.text
    assert "Reading room pack" in default.text
    unknown = client.get("/library?item=missing")
    assert unknown.status_code == 200
    assert '<div class="library-room">' in unknown.text
    assert "Stored only." in unknown.text


def test_library_reading_room_reopens_dialogs_on_errors(
    app: FastAPI,
    client_factory: Callable[[], TestClient],
    fake: FakeProvider,
) -> None:
    _set_price(app, "fake/scripted", 0)
    client = signed_in_client(client_factory)
    _script_extract(fake, _feature_definition())
    uploaded = client.post(
        "/library/documents",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "rule_set": RULESET,
            "model": "fake/scripted",
            "confirm_upload": "1",
        },
        files={"file": ("editable.md", _source_text().encode("utf-8"), "text/markdown")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303, uploaded.text
    with Session(app.state.engine) as session:
        document = session.exec(select(UserLibraryItem)).one()
    variant = _wait_variant(app, document.id or 0, RULESET)

    bad_variant = client.post(
        f"/library/items/{document.id}/variants/{variant.id}",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "definitions_text": "not json at all",
        },
        follow_redirects=False,
    )
    assert bad_variant.status_code == 400
    assert "library-room is-detail" in bad_variant.text
    variant_dialog = f"dialog-variant-{variant.id}"
    assert f'id="{variant_dialog}"' in bad_variant.text
    assert f'id="{variant_dialog}" class="app-dialog library-dialog" data-auto-open' in (
        bad_variant.text
    )
    assert "not json at all" in bad_variant.text

    saved = client.post(
        f"/library/items/{document.id}/variants/{variant.id}",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "definitions_text": json.dumps([{**_feature_definition(), "name": "Saved Keel"}]),
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text
    assert saved.headers["location"] == f"/library?item=doc:{document.id}"

    bad_add = client.post(
        "/library/json",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "name": "Broken pack",
            "json_text": "{not valid json",
        },
        follow_redirects=False,
    )
    assert bad_add.status_code == 400
    assert 'id="dialog-add-json" class="app-dialog library-dialog" data-auto-open' in (bad_add.text)
    assert 'value="Broken pack"' in bad_add.text
    assert "{not valid json" in bad_add.text

    added = client.post(
        "/library/json",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "name": "Editable pack",
            "json_text": json.dumps(
                {
                    "type": "feature",
                    "id": "dialog-feature",
                    "name": "Dialog Feature",
                    "feature_type": "trait",
                    "tag": "",
                    "rank": 0,
                    "description": "A feature edited from the JSON dialog.",
                }
            ),
        },
        follow_redirects=False,
    )
    assert added.status_code == 303, added.text
    with Session(app.state.engine) as session:
        pack = session.exec(select(UserLibraryItem).where(UserLibraryItem.id != document.id)).one()
    bad_edit = client.post(
        f"/library/json/{pack.id}",
        data={
            "csrf_token": csrf_token(client, "/library"),
            "name": "Edited broken",
            "json_text": "{broken again",
        },
        follow_redirects=False,
    )
    assert bad_edit.status_code == 400
    assert "library-room is-detail" in bad_edit.text
    assert f'id="dialog-json-{pack.id}" class="app-dialog library-dialog" data-auto-open' in (
        bad_edit.text
    )
    assert 'value="Edited broken"' in bad_edit.text
    assert "{broken again" in bad_edit.text
