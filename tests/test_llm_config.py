from __future__ import annotations

import ssl

import pytest
from sqlmodel import Session, select

from cygnusloom.config import Settings
from cygnusloom.db.models import LlmModel
from cygnusloom.db.session import create_schema, make_engine
from cygnusloom.llm.base import LLMError
from cygnusloom.llm.catalog import ModelCatalog, decrypt_api_key
from cygnusloom.llm.fake import FakeProvider
from cygnusloom.llm.registry import ProviderFactory
from cygnusloom.services.common import Conflict, InvalidInput


def _catalog(settings: Settings) -> tuple[ModelCatalog, object]:
    engine = make_engine(settings.database_url)
    create_schema(engine)
    return ModelCatalog(engine, settings), engine


def test_a_provider_that_cannot_be_built_is_reported_as_an_llm_error(settings: Settings):
    """A client that cannot even be constructed must not escape as an unexpected 500."""

    class FailingFactory(ProviderFactory):
        def _build(self, *_args):
            raise ssl.SSLError("unknown error")

    with pytest.raises(LLMError) as found:
        FailingFactory(settings)("ollama/test-model")

    assert "provider 'ollama' could not start" in str(found.value)
    assert "SSLError" in str(found.value)


def test_a_one_time_tls_failure_rebuilds_the_provider(settings: Settings):
    """The first TLS context in a process can fail once; the next attempt works."""

    attempts = []

    class OnceFailingFactory(ProviderFactory):
        def _build(self, *_args):
            attempts.append(1)
            if len(attempts) == 1:
                raise ssl.SSLError("unknown error (_ssl.c:3036)")
            return FakeProvider()

    provider, model = OnceFailingFactory(settings)("ollama/test-model")

    assert isinstance(provider, FakeProvider)
    assert model == "test-model"
    assert len(attempts) == 2


def test_environment_models_seed_the_catalog_once(settings: Settings):
    catalog, engine = _catalog(settings)
    assert catalog.seed_from_env() == 2
    assert catalog.seed_from_env() == 0
    assert catalog.source() == "database"
    assert catalog.model_ids() == ("fake/scripted", "ollama/test-model")
    assert catalog.default_model_id() == "fake/scripted"
    with Session(engine) as db:
        rows = db.exec(select(LlmModel)).all()
    assert len(rows) == 2
    assert sum(row.is_default for row in rows) == 1


def test_environment_list_is_the_seed_for_an_empty_catalog(settings: Settings):
    catalog, _ = _catalog(settings)
    assert catalog.source() == "none"
    assert catalog.model_ids() == ()
    catalog.seed_from_env()
    assert catalog.source() == "database"
    assert catalog.model_ids() == ("fake/scripted", "ollama/test-model")
    assert catalog.default_model_id() == "fake/scripted"


def test_add_encrypts_the_api_key_and_can_make_a_model_default(settings: Settings):
    catalog, engine = _catalog(settings)
    catalog.seed_from_env()
    spec = catalog.add(
        "openai",
        "gpt-4o-mini",
        "https://api.openai.com/v1",
        "sk-secret",
        is_default=True,
    )
    assert spec.model_id == "openai/gpt-4o-mini"
    assert spec.api_key_set is True
    assert catalog.default_model_id() == "openai/gpt-4o-mini"
    assert catalog.provider_config("openai") == (
        "https://api.openai.com/v1",
        "sk-secret",
    )
    with Session(engine) as db:
        row = db.exec(select(LlmModel).where(LlmModel.provider == "openai")).one()
    assert row.api_key != "sk-secret"
    assert decrypt_api_key(settings.secret_key, row.api_key) == "sk-secret"


def test_updating_blank_api_key_keeps_the_existing_key(settings: Settings):
    catalog, engine = _catalog(settings)
    spec = catalog.add("openai", "gpt-4o-mini", "https://api.openai.com/v1", "sk-secret")
    catalog.update(spec.row_id or 0, base_url="https://proxy.example.com/v1", api_key=None)
    with Session(engine) as db:
        row = db.get(LlmModel, spec.row_id)
    assert row is not None
    assert row.base_url == "https://proxy.example.com/v1"
    assert decrypt_api_key(settings.secret_key, row.api_key) == "sk-secret"

    catalog.update(spec.row_id or 0, base_url="https://api.openai.com/v1", api_key="")
    with Session(engine) as db:
        row = db.get(LlmModel, spec.row_id)
    assert row is not None and row.api_key == ""


def test_disabling_or_deleting_the_default_moves_the_default(settings: Settings):
    catalog, _ = _catalog(settings)
    catalog.seed_from_env()
    fake = next(row for row in catalog.all_specs() if row.model_id == "fake/scripted")
    catalog.set_enabled(fake.row_id or 0, False)
    assert catalog.default_model_id() == "ollama/test-model"
    catalog.set_default(fake.row_id or 0)
    assert fake.model_id == "fake/scripted"
    assert catalog.default_model_id() == "fake/scripted"
    catalog.delete(fake.row_id or 0)
    assert catalog.default_model_id() == "ollama/test-model"


def test_model_turn_price_and_stream_usage_are_stored_and_preserved(settings: Settings):
    catalog, engine = _catalog(settings)
    spec = catalog.add(
        "openai",
        "gpt-4o-mini",
        "https://api.openai.com/v1",
        credits_per_turn=12,
        stream_usage=False,
    )
    assert spec.credits_per_turn == 12
    assert spec.stream_usage is False

    updated = catalog.update(
        spec.row_id or 0, base_url="https://api.openai.com/v1", credits_per_turn=3
    )
    assert updated.credits_per_turn == 3
    assert updated.stream_usage is False

    updated = catalog.update(
        spec.row_id or 0, base_url="https://api.openai.com/v1", stream_usage=True
    )
    assert updated.stream_usage is True
    assert updated.credits_per_turn == 3

    with Session(engine) as db:
        row = db.get(LlmModel, spec.row_id)
    assert row is not None
    assert row.credits_per_turn == 3
    assert row.stream_usage is True

    with pytest.raises(InvalidInput, match="credits per turn"):
        catalog.add("openai", "bad-price", "https://api.openai.com/v1", credits_per_turn=-1)


def test_model_context_window_defaults_and_can_change_at_runtime(settings: Settings):
    catalog, engine = _catalog(settings)
    spec = catalog.add("openai", "gpt-4o-mini", "https://api.openai.com/v1")
    assert spec.context_tokens == 65536
    assert catalog.context_tokens(spec.model_id) == 65536

    updated = catalog.update(
        spec.row_id or 0, base_url="https://api.openai.com/v1", context_tokens=8192
    )
    assert updated.context_tokens == 8192
    assert catalog.context_tokens(spec.model_id) == 8192

    with Session(engine) as db:
        row = db.get(LlmModel, spec.row_id)
    assert row is not None and row.context_tokens == 8192

    with pytest.raises(InvalidInput, match="context tokens"):
        catalog.add("openai", "bad-window", "https://api.openai.com/v1", context_tokens=0)


def test_model_calculator_prices_and_peak_hours_are_stored_and_cleared(settings: Settings):
    catalog, engine = _catalog(settings)
    spec = catalog.add("openai", "gpt-4o-mini", "https://api.openai.com/v1")
    values = {
        "hit-peak": "0.25",
        "miss-peak": "0.5",
        "output-peak": "2",
        "hit-off-peak": "0.1",
        "miss-off-peak": "0.2",
        "output-off-peak": "1",
        "peak-start": "22:00",
        "peak-end": "06:00",
    }
    saved = catalog.set_calculator(spec.row_id or 0, values)
    assert saved.calculator == values

    updated = catalog.update(
        spec.row_id or 0, base_url="https://api.openai.com/v1", credits_per_turn=3
    )
    assert updated.calculator == values
    stored = next(row for row in catalog.all_specs() if row.model_id == "openai/gpt-4o-mini")
    assert stored.calculator == values

    blank = catalog.set_calculator(spec.row_id or 0, {**values, "hit-off-peak": ""})
    assert blank.calculator["hit-off-peak"] == "0"

    with Session(engine) as db:
        row = db.get(LlmModel, spec.row_id)
    assert row is not None
    assert '"hit-peak": "0.25"' in row.calculator_json

    with pytest.raises(InvalidInput, match="non-negative"):
        catalog.set_calculator(spec.row_id or 0, {"hit-peak": "-1"})
    with pytest.raises(InvalidInput, match="non-negative"):
        catalog.set_calculator(spec.row_id or 0, {"miss-peak": "not-a-price"})
    with pytest.raises(InvalidInput, match="HH:MM"):
        catalog.set_calculator(spec.row_id or 0, {"peak-start": "25:00"})

    assert catalog.clear_calculators() == 3
    assert all(row.calculator == {} for row in catalog.all_specs())
    with Session(engine) as db:
        row = db.get(LlmModel, spec.row_id)
    assert row is not None and row.calculator_json == "{}"


def test_model_validation_rejects_bad_providers_and_missing_base_urls(settings: Settings):
    catalog, _ = _catalog(settings)
    with pytest.raises(InvalidInput, match="provider"):
        catalog.add("bad provider", "model")
    with pytest.raises(InvalidInput, match="base URL"):
        catalog.add("openai", "model")
    with pytest.raises(InvalidInput, match="base URL"):
        catalog.add("ollama", "model")
    catalog.add("openai", "model", "https://api.openai.com/v1")
    with pytest.raises(Conflict, match="already"):
        catalog.add("openai", "model", "https://api.openai.com/v1")


def test_an_empty_environment_has_no_models(tmp_path):
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'no-models.db'}", secret_key="test")
    catalog, _ = _catalog(settings)
    assert catalog.model_ids() == ()
    assert catalog.default_model_id() == ""
    assert catalog.source() == "none"
    assert catalog.seed_from_env() == 0


def test_admin_add_on_an_environment_catalog_preserves_existing_models(settings: Settings):
    catalog, _ = _catalog(settings)
    catalog.add("openai", "gpt-4o-mini", "https://api.openai.com/v1")
    assert set(catalog.model_ids()) == {"fake/scripted", "ollama/test-model", "openai/gpt-4o-mini"}
