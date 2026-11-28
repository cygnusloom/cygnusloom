"""The GM is told what the record says has already happened.

The last few chat messages and the world state snapshot are not enough: a GM that sees only
those can charge a second time for a room it paid for last turn, or replay a scene it already
played. The state and narration steps are given the tail of the Log, which is the record.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from cygnusloom.llm.fake import FakeProvider
from cygnusloom.services.events import CurrencyChanged, record
from tests.conftest import is_journal_messages
from tests.factories import DEFAULT_PC, campaign_ready_fast, db, send_message

PAYMENT = f"{DEFAULT_PC} pays 15 gold for Three beds at the Stonehill Inn for the night."
STATE_HEADING = "What has already happened, by the record"
BEFORE_HEADING = "Before this turn, by the record"


def _is_state_step(messages: list[dict[str, Any]]) -> bool:
    return (
        bool(messages)
        and messages[-1].get("role") == "system"
        and str(messages[-1].get("content", "")).startswith("State management step.")
    )


def _prompt_text(messages: list[dict[str, Any]]) -> str:
    return "\n".join(str(message.get("content") or "") for message in messages)


def _pay_for_rooms(client: TestClient, campaign_id: int) -> None:
    with db(client.app) as session:
        record(
            session,
            campaign_id,
            CurrencyChanged(
                name=DEFAULT_PC,
                item="gold",
                amount=-15,
                cause="Three beds at the Stonehill Inn for the night",
            ),
        )
        session.commit()


def _script() -> str:
    return "__FAKE__:" + json.dumps({"turns": [{"text": "The room is quiet."}]})


def _turn_calls(
    client: TestClient, app: FastAPI, campaign_id: int
) -> tuple[list[list[dict[str, Any]]], list[list[dict[str, Any]]], list[list[dict[str, Any]]]]:
    """Capture one fake turn and split its calls into state, narration, and journal prompts."""
    provider = FakeProvider()
    app.state.providers = lambda model_id: (provider, model_id)
    assert send_message(client, campaign_id, _script()).status_code == 303
    states = [call for call in provider.calls if _is_state_step(call)]
    journals = [call for call in provider.calls if is_journal_messages(call)]
    narrations = [
        call
        for call in provider.calls
        if call
        and call[-1].get("role") == "system"
        and "Narration step." in str(call[-1]["content"])
    ]
    return states, narrations, journals


def test_the_state_step_is_told_what_the_record_says_already_happened(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    client, campaign_id = campaign_ready_fast(client_factory)
    _pay_for_rooms(client, campaign_id)

    states, _narrations, _journals = _turn_calls(client, app, campaign_id)

    assert states
    prompt = _prompt_text(states[0])
    assert STATE_HEADING in prompt
    assert PAYMENT in prompt


def test_the_narration_is_told_what_happened_before_it(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    client, campaign_id = campaign_ready_fast(client_factory)
    _pay_for_rooms(client, campaign_id)

    _states, narrations, _journals = _turn_calls(client, app, campaign_id)

    assert narrations
    assert PAYMENT in _prompt_text(narrations[0])
    assert BEFORE_HEADING in _prompt_text(narrations[0])


def test_a_journal_write_is_not_given_the_same_lines_twice(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    """The journal already reads every Log line since it was last written, so the before-turn
    block would repeat lines it is covering anyway."""
    client, campaign_id = campaign_ready_fast(client_factory)
    _pay_for_rooms(client, campaign_id)

    _states, _narrations, journals = _turn_calls(client, app, campaign_id)

    assert journals
    assert BEFORE_HEADING not in _prompt_text(journals[0])
