from __future__ import annotations

import atexit
import functools
import os
import re
import shutil
import tempfile
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import json
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event

from cygnusloom.config import Settings
from cygnusloom.content.library import DATA_DIR, ContentLibrary
from cygnusloom.db.session import create_schema, make_engine
from cygnusloom.llm.fake import FakeProvider
from cygnusloom.services.prompts import narrate_instruction
from cygnusloom.web import app as web_app
from cygnusloom.web.app import create_app

SECRET = "test-secret-key-0123456789abcdef"
TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
FIXTURES = Path(__file__).parent / "fixtures"


@functools.cache
def content_tree() -> Path:
    """The bundled content with the test-only fixtures added. The product never loads it."""
    root = Path(tempfile.mkdtemp(prefix="cygnusloom-content-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    shutil.copytree(
        DATA_DIR,
        root,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("*.pdf", "*.md"),
    )
    shutil.copytree(FIXTURES, root, dirs_exist_ok=True)
    return root


@functools.cache
def content_library() -> ContentLibrary:
    """Loaded once per process. The library is immutable, so tests can share it."""
    return ContentLibrary.load(content_tree())


@functools.cache
def bundled_library() -> ContentLibrary:
    """The shipped content without the test-only fixtures, loaded once per process. The library
    is immutable, so tests that only read it can share one load."""
    return ContentLibrary.load()


@functools.cache
def schema_template() -> Path:
    """An empty database with the current schema, made once per worker. Each test copies it
    instead of running the same DDL again."""
    root = Path(tempfile.mkdtemp(prefix="cygnusloom-schema-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    path = root / "template.db"
    engine = create_engine(f"sqlite:///{path}")
    create_schema(engine)
    engine.dispose()
    return path


# The narration prompt for the rolltest rule set, which has no penalty item.
NARRATE_TEXT = narrate_instruction(content_library().rule_sets["rolltest"])


def make_app(
    settings: Settings,
    fake_provider: FakeProvider | None = None,
    oidc_provider=None,
) -> FastAPI:
    """An app whose content includes the test-only fixtures."""
    return create_app(
        settings,
        fake_provider=fake_provider,
        content=content_library(),
        oidc_provider=oidc_provider,
    )


def pytest_configure(config: pytest.Config) -> None:
    """Refuse a run that did not apply the project's test settings.

    `scripts/test.py` sizes the run to the free CPU and RAM it finds, and sets
    `CYGNUSLOOM_TEST_SETTINGS=1` once it has done so. CI sets the marker itself because a CI
    runner is dedicated to the job, and a debugger can set it to run one test.
    """
    if hasattr(config, "workerinput") or os.environ.get("CYGNUSLOOM_TEST_SETTINGS") == "1":
        return
    raise pytest.UsageError(
        "Run the tests with the project's test runner, which applies this machine's test "
        "settings: `uv run python scripts/test.py`. For CI or a debugger, set "
        "CYGNUSLOOM_TEST_SETTINGS=1 and run pytest directly. See README.md, Develop, "
        "and .github/skills/testing-cygnusloom/SKILL.md."
    )


@pytest.fixture(autouse=True)
def no_fsync_databases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never need durable writes; skipping fsync makes each commit much cheaper."""

    def engine_without_fsync(url: str) -> Engine:
        engine = make_engine(url)

        @event.listens_for(engine, "connect")
        def _relax_sync(dbapi_connection, _record) -> None:
            dbapi_connection.execute("PRAGMA journal_mode=MEMORY")
            dbapi_connection.execute("PRAGMA temp_store=MEMORY")
            dbapi_connection.execute("PRAGMA synchronous=OFF")

        return engine

    monkeypatch.setattr(web_app, "make_engine", engine_without_fsync)


class LiveNetworkBlocked(RuntimeError):
    """Raised when a test reaches the network through httpx's real transports."""


def _blocked(*_args: Any, **_kwargs: Any) -> None:
    raise LiveNetworkBlocked("live network call blocked in tests; use the fake provider")


@pytest.fixture(autouse=True)
def block_live_models(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _blocked)
    yield


@pytest.fixture
def settings(tmp_path) -> Settings:
    database = tmp_path / "test.db"
    shutil.copy2(schema_template(), database)
    return Settings(
        database_url=f"sqlite:///{database}",
        secret_key=SECRET,
        llm_models=("fake/scripted", "ollama/test-model"),
        llm_default_model="fake/scripted",
        test_login=True,
        base_url="http://testserver",
        auto_create_schema=False,
    )


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def app(settings: Settings, fake: FakeProvider) -> FastAPI:
    return make_app(settings, fake)


@pytest.fixture
def client_factory(app: FastAPI) -> Iterator[Callable[[], TestClient]]:
    """Each call returns a client with its own cookie jar, i.e., a separate browser.

    The clients stay entered for the whole test. TestClient otherwise starts a portal thread
    for every request; keeping it open turns that into one thread per client.
    """
    clients: list[TestClient] = []

    def make() -> TestClient:
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(client_factory: Callable[[], TestClient]) -> TestClient:
    return client_factory()


JOURNAL_STEP = "Journal step."
JOURNAL_REVIEW_STEP = "Journal and review step."
REVIEW_STEP = "Turn review step."


def is_journal_messages(messages: list[dict[str, Any]]) -> bool:
    return any(m["role"] == "system" and JOURNAL_STEP in (m.get("content") or "") for m in messages)


def is_journal_edit_messages(messages: list[dict[str, Any]]) -> bool:
    """A pure journal step or the combined journal and review step."""
    return any(
        m["role"] == "system"
        and (
            JOURNAL_STEP in (m.get("content") or "")
            or JOURNAL_REVIEW_STEP in (m.get("content") or "")
        )
        for m in messages
    )


def is_review_messages(messages: list[dict[str, Any]]) -> bool:
    return any(m["role"] == "system" and REVIEW_STEP in (m.get("content") or "") for m in messages)


def without_journal(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [call for call in calls if not is_journal_messages(call["messages"])]


_CSRF_TOKENS: weakref.WeakKeyDictionary[TestClient, tuple[str, str]] = weakref.WeakKeyDictionary()


def _session_cookie(client: TestClient) -> str:
    """The session cookie value. It changes on login and logout, which is when the CSRF token
    must be read again."""
    return "; ".join(f"{name}={value}" for name, value in sorted(client.cookies.items()))


def csrf_token(client: TestClient, path: str) -> str:
    """The session's CSRF token, cached until the session cookie changes. The product keeps one
    token for the session, so fetching it from a full page on every POST only slows the tests."""
    cookie = _session_cookie(client)
    cached = _CSRF_TOKENS.get(client)
    if cached is not None and cached[0] == cookie:
        return cached[1]
    match = TOKEN_RE.search(client.get(path).text)
    assert match, f"no csrf token on {path}"
    _CSRF_TOKENS[client] = (cookie, match.group(1))
    return match.group(1)


def remember_csrf_token(client: TestClient, page: str) -> str:
    """The token on a page a test already fetched. Remembering it avoids fetching the page
    again just because the fetch changed the session cookie, as a rolled stat does."""
    match = TOKEN_RE.search(page)
    assert match, "no csrf token on the page"
    _CSRF_TOKENS[client] = (_session_cookie(client), match.group(1))
    return match.group(1)


def register(client: TestClient, email: str = "ada@example.com", password: str | None = None):
    """Sign in a development account. The password argument is accepted and ignored so older
    call sites keep reading naturally while credentials live in the identity provider."""
    token = csrf_token(client, "/login")
    return client.post(
        "/login/test-user",
        data={"csrf_token": token, "email": email},
        follow_redirects=False,
    )


def login(client: TestClient, email: str = "ada@example.com", password: str | None = None):
    return register(client, email, password)


def _install_display_name_shim() -> None:
    """Let a scripted tool call name its subject the way a player would.

    Tools take handles and the engine has no name fallback. Tests written before handles existed
    script calls like `{"name": "Brin Gallowcap"}`, and rewriting every script would bury what the
    test is about. This turns such a name into the handle of the entity holding it, so a test keeps
    reading as the table would speak while the engine still sees a handle. It is installed at import
    time so modules that did `from ... import run_tool` bind the translated function.
    """
    from dataclasses import replace

    from sqlmodel import Session

    from cygnusloom.services import events as events_module
    from cygnusloom.services import tools as tools_module
    from cygnusloom.services import turns as turns_module

    original = tools_module.run_tool

    async def translated(tool_calls, request, answer=None, ctx=None, **kwargs):
        world = getattr(ctx, "world", None)
        arguments = getattr(request, "arguments", "")
        lookup = getattr(world, "engine", None) is not None and getattr(world, "campaign_id", None)
        if lookup and isinstance(arguments, str) and arguments.strip():
            try:
                payload = json.loads(arguments)
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                with Session(world.engine) as db:
                    state = events_module.load_state(db, world.campaign_id)
                changed = False
                # A tool whose only reference is called `ref` used to take `name`, so a script
                # that still says `name` has to be moved across as well as translated.
                tool = tool_calls.get(getattr(request, "name", ""))
                for key, prop in ((getattr(tool, "parameters", None) or {}).get("properties") or {}).items():
                    source = prop.get("ref_as") if isinstance(prop, dict) else None
                    if source and source in payload and key not in payload:
                        payload[key] = payload.pop(source)
                        changed = True
                properties = (getattr(tool, "parameters", None) or {}).get("properties") or {}
                for key, value in list(payload.items()):
                    if not isinstance(value, str) or not value.strip():
                        continue
                    prop = properties.get(key)
                    if not isinstance(prop, dict) or not prop.get("ref_kind"):
                        continue
                    found = state.refs.by_name.get(value.strip().casefold())
                    if found is not None and getattr(found, "ref", ""):
                        payload[key] = found.ref
                        changed = True
                for key, prop in properties.items():
                    items = prop.get("items") if isinstance(prop, dict) else None
                    value = payload.get(key)
                    inner = items.get("properties") if isinstance(items, dict) else None
                    if not isinstance(inner, dict) or not isinstance(value, list):
                        continue
                    for field, field_prop in inner.items():
                        if not isinstance(field_prop, dict) or not field_prop.get("ref_kind"):
                            continue
                        for entry in value:
                            if not isinstance(entry, dict):
                                continue
                            given = entry.get(field)
                            if not isinstance(given, str) or not given.strip():
                                continue
                            found = state.refs.by_name.get(given.strip().casefold())
                            if found is not None and getattr(found, "ref", ""):
                                entry[field] = found.ref
                                changed = True
                if changed:
                    request = replace(request, arguments=json.dumps(payload))
        return await original(tool_calls, request, answer, ctx, **kwargs)

    tools_module.run_tool = translated
    turns_module.run_tool = translated


_install_display_name_shim()
