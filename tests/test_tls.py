from __future__ import annotations

import logging
import ssl

import pytest

from cygnusloom import tls
from tests.conftest import make_app


@pytest.fixture(autouse=True)
def unwarmed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tls, "_warmed", False)


def test_a_failed_first_context_is_reported_and_not_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """python-build-standalone's first TLS context can fail on a host OpenSSL configuration
    that its bundled OpenSSL does not understand; the next one works, so keep it a warning."""

    def fail():
        raise ssl.SSLError("unknown error (_ssl.c:3036)")

    monkeypatch.setattr(tls.ssl, "create_default_context", fail)
    with caplog.at_level(logging.WARNING, logger=tls.__name__):
        tls.warm_tls_context()
    assert "first TLS context" in caplog.text


def test_the_context_is_created_once_per_process(monkeypatch: pytest.MonkeyPatch):
    calls = []
    monkeypatch.setattr(tls.ssl, "create_default_context", lambda: calls.append(1))
    tls.warm_tls_context()
    tls.warm_tls_context()
    assert calls == [1]


def test_the_app_warms_the_context_when_it_starts(settings, monkeypatch: pytest.MonkeyPatch):
    from cygnusloom.web import app as app_module

    calls = []
    monkeypatch.setattr(app_module, "warm_tls_context", lambda: calls.append(1))
    make_app(settings)
    assert calls == [1]
