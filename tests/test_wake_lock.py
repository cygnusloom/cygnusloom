from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient

from tests.factories import campaign_ready_fast, signed_in_client


def test_an_open_campaign_keeps_the_screen_awake(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id = campaign_ready_fast(client_factory)

    page = client.get(f"/campaigns/{campaign_id}")

    assert page.status_code == 200
    assert '<script src="/static/wake_lock.js"></script>' in page.text
    script = client.get("/static/wake_lock.js")
    assert script.status_code == 200
    assert 'wakeLock.request("screen")' in script.text
    assert '"visibilitychange"' in script.text
    assert '"pageshow"' in script.text


def test_pages_outside_a_campaign_do_not_ask_for_a_wake_lock(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)

    assert "/static/wake_lock.js" not in client.get("/campaigns").text
    assert "/static/wake_lock.js" not in client.get("/account").text
