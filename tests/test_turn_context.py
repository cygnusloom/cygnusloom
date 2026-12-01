from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.config import Settings
from cygnusloom.llm.base import ChatReply
from cygnusloom.services.accounts import set_show_internal_thinking
from cygnusloom.services.campaigns import (
    get_turn_context,
    get_turn_transcript,
    list_messages,
)
from cygnusloom.services.events import ChatGM, record
from cygnusloom.services.prompts import STATE_INSTRUCTION
from cygnusloom.services.turns import _map_option_line, _trim_conversation, _without_old_reasoning
from tests.conftest import NARRATE_TEXT, is_journal_messages, is_review_messages, without_journal
from tests.factories import handle_of
from tests.test_campaigns import _answer, _campaign_id, _send, _signed_in
from tests.test_context import (
    RecordingProvider,
    _send_until_summarized,
    _small_window_app,
    _state,
    _stored,
)
from tests.test_tools import ROLL, _recording_provider, _script

SOURCE_ID_RE = re.compile(r"^Message #(\d+) ")


def _message_ids(app: FastAPI, campaign_id: int, role: str) -> list[int]:
    return [m.id for m in list_messages(app.state.engine, campaign_id) if m.role == role]


def _show_thinking(app: FastAPI, campaign_id: int, enabled: bool = True) -> None:
    """The reply details are a view preference, off by default."""
    set_show_internal_thinking(app.state.engine, _stored(app, campaign_id).owner_id, enabled)


def _record_legacy_reply(app: FastAPI, campaign_id: int) -> int:
    """A GM reply saved before contexts were recorded: it has no TurnContext row."""
    with Session(app.state.engine) as db:
        legacy_id = record(db, campaign_id, ChatGM(content="old", model="m"))
        db.commit()
    return legacy_id


def _context(app: FastAPI, campaign_id: int, message_id: int) -> list[Any]:
    owner_id = _stored(app, campaign_id).owner_id
    parts = get_turn_context(app.state.engine, owner_id, campaign_id, message_id)
    assert parts is not None
    return parts


def test_reply_context_lists_the_system_prompt_tools_and_the_message(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    client, campaign_id = _campaign_id(client_factory)
    _show_thinking(app, campaign_id)
    _send(client, campaign_id, "hello")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]

    parts = _context(app, campaign_id, reply_id)
    # The state step's final checklist is internal prose, not a step of the player-facing turn.
    parts = [part for part in parts if not part.source.startswith("GM state step")]

    sources = [part.source for part in parts]
    assert sources[0] == "Base prompt"
    assert any(source.startswith("Rules from rule set 'rolltest'") for source in sources)
    assert "Tool 'social_roll' from rule set 'rolltest'" in sources
    assert sources[-3:] == ["This message (player)", "State instruction", "Narrate instruction"]
    assert parts[-3].content == "hello"
    page = client.get(f"/campaigns/{campaign_id}/messages/{reply_id}/context")
    assert page.status_code == 200
    assert "Base prompt" in page.text and "This message (player)" in page.text
    assert "social_roll" in page.text


def test_recorded_system_text_is_exactly_what_the_model_received(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    recorder = _recording_provider()
    app.state.providers = lambda model_id: (recorder, model_id)
    client, campaign_id = _campaign_id(client_factory)
    _send(client, campaign_id, _script({"text": "Hello back."}))
    script = _script({"rounds": [[ROLL]], "text": "Well rolled."})
    _send(client, campaign_id, script)
    _answer(client, campaign_id, "roll")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]

    parts = _context(app, campaign_id, reply_id)

    sources = [part.source for part in parts]
    base = [
        part for part in parts[: sources.index("This message (player)")] if part.role == "system"
    ]
    calls = [
        call for call in without_journal(recorder.calls) if not is_review_messages(call["messages"])
    ]
    final_call = calls[-1]["messages"]
    state_call = next(
        call["messages"]
        for call in reversed(calls)
        if any(
            message["role"] == "system"
            and str(message["content"]).startswith("State management step.")
            for message in call["messages"]
        )
    )
    assert state_call[0] == {"role": "system", "content": "\n\n".join(p.content for p in base)}
    assert final_call[-1] == {"role": "system", "content": NARRATE_TEXT}
    assert all(message["content"] != STATE_INSTRUCTION for message in final_call)


def test_state_step_gets_compact_old_results_and_the_turn_log(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    recorder = _recording_provider()
    app.state.providers = lambda model_id: (recorder, model_id)
    client, campaign_id = _campaign_id(client_factory)
    move = {
        "name": "move_actor",
        "arguments": {
            "name": handle_of(app, campaign_id, "Ada"),
            "location": handle_of(app, campaign_id, "Mossbell Hollow"),
            "mode": "in_settlement",
        },
    }
    _send(
        client,
        campaign_id,
        _script({"rounds": [[move], [move], [move]], "text": "Ada settles in."}),
    )

    calls = without_journal(recorder.calls)
    state_call = next(
        call["messages"]
        for call in reversed(calls)
        if any(
            message["role"] == "system"
            and str(message["content"]).startswith("State management step.")
            for message in call["messages"]
        )
    )
    results = [message for message in state_call if message["role"] == "tool"]
    assert len(results) == 3
    # Only the newest two rounds keep their full result; the oldest is summarized.
    assert results[0]["content"].startswith("move_actor: ")
    assert results[1]["content"].startswith("{")
    assert any(
        message["role"] == "system" and "State so far" in str(message["content"])
        for message in state_call
    )


def test_the_state_step_does_not_resend_old_reasoning(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    client, campaign_id = _campaign_id(client_factory)
    recorder = _recording_provider()
    chat = recorder.chat

    async def thinking_chat(
        model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> ChatReply:
        reply = await chat(model, messages, tools)
        if (
            tools is not None
            and reply.tool_requests
            and not is_journal_messages(messages)
            and not is_review_messages(messages)
        ):
            reply = replace(reply, reasoning="a plan that must not be replayed")
        return reply

    recorder.chat = thinking_chat
    app.state.providers = lambda model_id: (recorder, model_id)
    lookup = {"name": "list_lookups", "arguments": {}}
    script = _script({"rounds": [[lookup], [lookup]], "text": "Done."})

    assert _send(client, campaign_id, script).status_code == 303

    state_calls = [
        call["messages"]
        for call in without_journal(recorder.calls)
        if any(
            message["role"] == "system"
            and str(message["content"]).startswith("State management step.")
            for message in call["messages"]
        )
    ]
    assert len(state_calls) >= 2
    replayed = [
        message
        for messages in state_calls
        for message in messages
        if message["role"] == "assistant" and message.get("tool_calls")
    ]
    assert replayed
    assert all(message.get("reasoning_content") == "" for message in replayed)


def test_old_tool_rounds_lose_their_reasoning_but_keep_the_calls():
    messages = [
        {"role": "system", "content": "system"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call-1"}],
            "reasoning_content": "first plan",
        },
        {"role": "tool", "tool_call_id": "call-1", "content": "{}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call-2"}],
            "reasoning_content": "second plan",
        },
        {"role": "tool", "tool_call_id": "call-2", "content": "{}"},
    ]

    trimmed = _without_old_reasoning(messages, keep_rounds=1)

    assert trimmed[1]["reasoning_content"] == ""
    assert trimmed[3]["reasoning_content"] == "second plan"
    assert trimmed[1]["tool_calls"] == messages[1]["tool_calls"]


def test_trimming_history_keeps_a_tool_call_with_its_result():
    messages = [
        {"role": "system", "content": "system"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call-1", "function": {"name": "move_actor"}}],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": "{}"},
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": "reply"},
    ]

    trimmed = _trim_conversation(messages, keep=1)

    roles = [message["role"] for message in trimmed]
    assert roles == ["system", "assistant", "tool", "user", "assistant"]


def test_map_ids_are_given_to_the_state_step():
    run = SimpleNamespace(
        rule_set=SimpleNamespace(
            terrain={"forest": object(), "road": object()},
            encounter_objects={"cart": object()},
            encounter_templates={"yard": object()},
        )
    )

    line = _map_option_line(run)

    assert "terrains forest, road" in line
    assert "objects cart" in line
    assert "templates yard" in line
    assert "do not call map_options" in line


def test_context_shows_history_and_this_turns_tool_rounds(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    recorder = _recording_provider()
    app.state.providers = lambda model_id: (recorder, model_id)
    client, campaign_id = _campaign_id(client_factory)
    _send(client, campaign_id, _script({"text": "Hello back."}))
    _send(client, campaign_id, "second")
    first_user, second_user = _message_ids(app, campaign_id, "user")
    first_reply = _message_ids(app, campaign_id, "assistant")[1]
    script = _script({"rounds": [[ROLL]], "text": "Well rolled."})
    _send(client, campaign_id, script)
    _answer(client, campaign_id, "roll")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]

    parts = _context(app, campaign_id, reply_id)
    parts = [part for part in parts if not part.source.startswith("GM state step")]

    sources = [part.source for part in parts]
    assert f"Message #{first_user} (player)" in sources
    assert f"Message #{first_reply} (GM, fake/scripted)" in sources
    assert f"Message #{second_user} (player)" in sources
    assert sources[-5:] == [
        "This message (player)",
        "State instruction",
        "GM tool call (round 1)",
        "Result of 'social_roll' (round 1)",
        "Narrate instruction",
    ]
    assert parts[-3].content.startswith("social_roll(")
    result = json.loads(parts[-2].content)
    assert result["total"] == result["die"] + result["relationship"] + result["circumstance"]


def test_summary_part_appears_and_folded_messages_do_not(
    settings: Settings,
):
    provider = RecordingProvider()
    app = _small_window_app(settings, provider)
    client, campaign_id = _campaign_id(lambda: TestClient(app))
    _send_until_summarized(client, app, campaign_id, sends=30)
    assert _state(app, campaign_id).summary
    _send(client, campaign_id, "final")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]
    first_user = _message_ids(app, campaign_id, "user")[0]

    parts = _context(app, campaign_id, reply_id)

    summaries = [p for p in parts if p.source.startswith("Summary of messages up to #")]
    assert len(summaries) == 1
    assert "SUMMARY" in summaries[0].content
    watermark = int(summaries[0].source.rsplit("#", 1)[1])
    assert first_user <= watermark
    kept = [int(m.group(1)) for p in parts if (m := SOURCE_ID_RE.match(p.source))]
    assert kept and all(message_id > watermark for message_id in kept)
    assert first_user not in kept


def test_legacy_reply_without_a_recorded_context_says_so(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    client, campaign_id = _campaign_id(client_factory)
    _show_thinking(app, campaign_id)
    legacy_id = _record_legacy_reply(app, campaign_id)

    response = client.get(f"/campaigns/{campaign_id}/messages/{legacy_id}/context")

    assert response.status_code == 200
    assert "No context was recorded" in response.text


def test_context_is_only_for_the_owner_and_only_for_replies(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    owner, campaign_id = _campaign_id(client_factory)
    _show_thinking(app, campaign_id)
    _send(owner, campaign_id, "hi")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]
    user_id = _message_ids(app, campaign_id, "user")[0]
    intruder = _signed_in(client_factory, "intruder@example.com")

    assert intruder.get(f"/campaigns/{campaign_id}/messages/{reply_id}/context").status_code == 404
    assert owner.get(f"/campaigns/{campaign_id}/messages/{user_id}/context").status_code == 404
    assert owner.get(f"/campaigns/{campaign_id}/messages/999999/context").status_code == 404
    assert owner.get(f"/campaigns/{campaign_id}/messages/{reply_id}/context").status_code == 200


def test_context_fragment_escapes_html(client_factory: Callable[[], TestClient], app: FastAPI):
    client, campaign_id = _campaign_id(client_factory)
    _show_thinking(app, campaign_id)
    _send(client, campaign_id, "<img src=x onerror=alert(1)>")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]

    text = client.get(f"/campaigns/{campaign_id}/messages/{reply_id}/context").text

    assert "<img src=x" not in text
    assert "&lt;img src=x onerror=alert(1)&gt;" in text


def test_each_reply_has_a_gear_but_user_messages_do_not(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    client, campaign_id = _campaign_id(client_factory)
    _show_thinking(app, campaign_id)
    _send(client, campaign_id, "hello")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]
    user_id = _message_ids(app, campaign_id, "user")[0]

    page = client.get(f"/campaigns/{campaign_id}").text

    assert f'data-turn-context-url="/campaigns/{campaign_id}/messages/{reply_id}/context"' in page
    assert f"/messages/{user_id}/context" not in page
    assert 'id="dialog-turn-context"' in page


def _transcript(app: FastAPI, campaign_id: int, message_id: int) -> list[Any]:
    owner_id = _stored(app, campaign_id).owner_id
    entries = get_turn_transcript(app.state.engine, owner_id, campaign_id, message_id)
    assert entries is not None
    return entries


def test_transcript_covers_only_this_round(client_factory: Callable[[], TestClient], app: FastAPI):
    recorder = _recording_provider()
    app.state.providers = lambda model_id: (recorder, model_id)
    client, campaign_id = _campaign_id(client_factory)
    _show_thinking(app, campaign_id)
    _send(client, campaign_id, _script({"text": "Hello back."}))
    _send(client, campaign_id, "second")
    first_user = _message_ids(app, campaign_id, "user")[0]
    script = _script({"rounds": [[ROLL]], "text": "Well rolled."})
    _send(client, campaign_id, script)
    _answer(client, campaign_id, "roll")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]

    entries = [
        entry
        for entry in _transcript(app, campaign_id, reply_id)
        if not entry.source.startswith("GM state step")
    ]

    assert [entry.source for entry in entries] == [
        "This message (player)",
        "State instruction",
        "GM tool call (round 1)",
        "Result of 'social_roll' (round 1)",
        "Narrate instruction",
        "Reply",
    ]
    assert f"Message #{first_user} (player)" not in [entry.source for entry in entries]
    assert entries[-1].content == "Well rolled."
    assert entries[0].content == script
    page = client.get(f"/campaigns/{campaign_id}/messages/{reply_id}/transcript")
    assert page.status_code == 200
    assert "GM tool call (round 1)" in page.text and "Well rolled." in page.text


def test_transcript_records_the_summary_exchange_when_compressing(
    settings: Settings,
):
    provider = RecordingProvider()
    app = _small_window_app(settings, provider)
    client, campaign_id = _campaign_id(lambda: TestClient(app))
    _send_until_summarized(client, app, campaign_id, sends=30)
    for reply_id in _message_ids(app, campaign_id, "assistant"):
        sources = [entry.source for entry in _transcript(app, campaign_id, reply_id)]
        if "Summary request" in sources:
            assert "Summary reply" in sources
            assert sources.index("Summary request") < sources.index("Summary reply")
            return
    raise AssertionError("no reply transcript recorded the summary")


def test_transcript_fragment_escapes_html(client_factory: Callable[[], TestClient], app: FastAPI):
    client, campaign_id = _campaign_id(client_factory)
    _show_thinking(app, campaign_id)
    _send(client, campaign_id, "<img src=x onerror=alert(1)>")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]

    text = client.get(f"/campaigns/{campaign_id}/messages/{reply_id}/transcript").text

    assert "<img src=x" not in text
    assert "&lt;img src=x onerror=alert(1)&gt;" in text


def test_transcript_is_only_for_the_owner(client_factory: Callable[[], TestClient], app: FastAPI):
    owner, campaign_id = _campaign_id(client_factory)
    _show_thinking(app, campaign_id)
    _send(owner, campaign_id, "hi")
    reply_id = _message_ids(app, campaign_id, "assistant")[-1]
    intruder = _signed_in(client_factory, "intruder@example.com")

    assert (
        intruder.get(f"/campaigns/{campaign_id}/messages/{reply_id}/transcript").status_code == 404
    )
    assert owner.get(f"/campaigns/{campaign_id}/messages/999999/transcript").status_code == 404
    assert owner.get(f"/campaigns/{campaign_id}/messages/{reply_id}/transcript").status_code == 200


def test_legacy_reply_without_a_transcript_says_so(
    client_factory: Callable[[], TestClient], app: FastAPI
):
    client, campaign_id = _campaign_id(client_factory)
    _show_thinking(app, campaign_id)
    legacy_id = _record_legacy_reply(app, campaign_id)

    response = client.get(f"/campaigns/{campaign_id}/messages/{legacy_id}/transcript")

    assert response.status_code == 200
    assert "No transcript was recorded" in response.text
