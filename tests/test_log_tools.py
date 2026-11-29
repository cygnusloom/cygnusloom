"""The GM can search the campaign's whole record, not just the lines in the turn prompt.

The record lookups reach every chat message and Log entry back to the opening, with event
types, campaign days, and how far each entry lies from the newest event. These tests cover the
filters, sorting, paging, edited replies, the type catalog, and the tool wiring.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from cygnusloom.llm.base import ToolRequest
from cygnusloom.rules.context import ToolContext, brief
from cygnusloom.services.events import (
    CharacterPronounsSet,
    ChatGM,
    ChatGMEdited,
    ChatPlayer,
    ClockAdvanced,
    CurrencyChanged,
    JournalAppended,
    NoteAdded,
    record,
)
from cygnusloom.services.tools import ToolRun, run_tool, state_tool_groups

from .factories import (
    close_opening,
    create_campaign_direct,
    create_character_direct,
    db,
    rules_for,
    signed_in_client,
    tools_for,
)

RULE_SET = "rolltest"


def _campaign(client_factory: Callable[[], TestClient]) -> tuple[TestClient, int]:
    """A signed-in client with an opened campaign on the neutral fixture rule set."""
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(client, rule_set=RULE_SET)
    create_character_direct(client, campaign_id, name="Rook")
    close_opening(client, campaign_id)
    return client, campaign_id


def _add(client: TestClient, campaign_id: int, event: Any) -> int:
    with db(client.app) as session:
        event_id = record(session, campaign_id, event)
        session.commit()
    return event_id


def test_the_newest_record_lines_come_first_with_their_position(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    bedtime = _add(
        client,
        campaign_id,
        CurrencyChanged(name="Rook", amount=-15, cause="three beds at the inn", item="silver"),
    )
    latest = _add(client, campaign_id, NoteAdded(text="The innkeeper keeps a back door key."))
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    result = tools.search_log(limit=2)

    assert result["shown"] == 2
    assert [entry["id"] for entry in result["events"]] == [latest, bedtime]
    assert result["events"][0]["text"] == "Note: The innkeeper keeps a back door key."
    assert result["events"][1]["text"] == "Rook pays 15 silver for three beds at the inn."
    assert result["events"][0]["events_ago"] == 0
    assert result["events"][1]["events_ago"] == 1
    assert result["events"][0]["day"] == 1
    assert result["record"]["last_id"] == latest


def test_the_record_can_be_filtered_by_words_type_character_day_and_channel(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    first = _add(
        client,
        campaign_id,
        CurrencyChanged(name="Rook", amount=-15, cause="three beds at the inn", item="silver"),
    )
    clock = _add(client, campaign_id, ClockAdvanced(day=2, part=0, part_name="morning"))
    second = _add(
        client,
        campaign_id,
        CurrencyChanged(name="Rook", amount=-2, cause="breakfast at the inn", item="silver"),
    )
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    by_words = tools.search_log(query="beds inn")
    assert by_words["events"][0]["id"] == first
    assert by_words["events"][0]["matched_words"] == 2
    assert by_words["query_words"] == 2
    assert by_words["events"][1]["matched_words"] == 1
    by_family = tools.search_log(types=["character"])
    assert {entry["id"] for entry in by_family["events"]} == {first, second}
    assert tools.search_log(character="Rook")["matched"] >= 2
    assert tools.search_log(character="Someone Else")["matched"] == 0
    day_two = tools.search_log(day=2)
    assert day_two["events"][0]["id"] == second
    assert {entry["id"] for entry in day_two["events"]} == {second, clock}
    assert all(entry["day"] == 2 for entry in day_two["events"])
    assert tools.search_log(query="breakfast", day=1)["matched"] == 0
    oldest = tools.search_log(types=["character.currency_changed"], order="oldest")
    assert [entry["id"] for entry in oldest["events"]] == [first, second]
    missing = tools.search_log(types=["transaction"])
    assert missing["matched"] == 0
    assert "character" in missing["note"]


def test_an_internal_type_can_be_searched_without_its_prompt_payload(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    entry = _add(client, campaign_id, JournalAppended(text="The party rested at the inn."))
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    default = tools.search_log(query="rested")
    assert default["matched"] == 0, "the record channel leaves engine bookkeeping out"
    broad = tools.search_log(query="rested", channel="all")
    assert broad["matched"] == 0, "textless engine bookkeeping needs a type filter"
    internal = tools.search_log(query="rested", channel="internal", types=["journal.appended"])

    assert [event["id"] for event in internal["events"]] == [entry]
    assert "journal.appended" in internal["events"][0]["text"]
    assert "The party rested at the inn." in internal["events"][0]["text"]


def test_search_pages_in_both_directions(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    notes = [_add(client, campaign_id, NoteAdded(text=f"note {index}")) for index in range(5)]
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    forward = tools.search_log(types=["note.added"], order="oldest", limit=2)
    assert [entry["id"] for entry in forward["events"]] == notes[:2]
    assert forward["more"] == 3
    assert forward["after_id"] == notes[1]
    second = tools.search_log(
        types=["note.added"], order="oldest", limit=2, after_id=forward["after_id"]
    )
    assert [entry["id"] for entry in second["events"]] == notes[2:4]
    assert second["after_id"] == notes[3]

    backward = tools.search_log(types=["note.added"], order="newest", limit=2)
    assert [entry["id"] for entry in backward["events"]] == [notes[4], notes[3]]
    assert backward["before_id"] == notes[3]
    older = tools.search_log(
        types=["note.added"], order="newest", limit=2, before_id=backward["before_id"]
    )
    assert [entry["id"] for entry in older["events"]] == [notes[2], notes[1]]


def test_a_reworded_gm_reply_is_found_by_what_the_player_sees(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    reply = _add(client, campaign_id, ChatGM(content="The stew smells of burnt cod.", model="test"))
    _add(
        client, campaign_id, ChatGMEdited(reply_id=reply, content="The stew smells of burnt sage.")
    )
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    result = tools.search_log(query="burnt sage", types=["chat.gm"])
    assert result["matched"] == 1
    assert result["events"][0]["matched_words"] == 2
    assert result["events"][0]["text"] == "The stew smells of burnt sage."
    near = tools.search_log(query="burnt cod", types=["chat.gm"])
    assert near["events"][0]["matched_words"] == 1
    assert near["events"][0]["text"] == "The stew smells of burnt sage."


def test_a_natural_question_still_recalls_a_payment_with_fewer_of_its_words(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    """A live question "how many times has Aelric paid for lodging at the inn" missed the
    second payment because the line said "three beds" instead of "lodging". Partial
    ranking keeps it in the result, with its score, instead of dropping it."""
    client, campaign_id = _campaign(client_factory)
    beds = _add(
        client,
        campaign_id,
        CurrencyChanged(
            name="Rook", amount=-15, cause="three beds at the Stonehill Inn", item="silver"
        ),
    )
    lodging = _add(
        client,
        campaign_id,
        CurrencyChanged(
            name="Rook", amount=-15, cause="lodging at the Stonehill Inn", item="silver"
        ),
    )
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    result = tools.search_log(query="lodging silver stonehill")

    by_id = {entry["id"]: entry for entry in result["events"]}
    assert by_id[lodging]["matched_words"] == 3
    assert by_id[beds]["matched_words"] == 2
    assert result["events"][0]["id"] == lodging
    narrow = tools.search_log(query="lodging silver stonehill payment night")
    assert lodging in {entry["id"] for entry in narrow["events"]}
    assert beds not in {entry["id"] for entry in narrow["events"]}


def test_a_player_message_keeps_its_speaker(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    _add(client, campaign_id, ChatPlayer(content="I ask the innkeeper for a room.", speaker="Rook"))
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    result = tools.search_log(query="innkeeper room", types=["chat.player"])

    assert result["matched"] == 1
    assert result["events"][0]["speaker"] == "Rook"
    assert result["events"][0]["text"] == "I ask the innkeeper for a room."


def test_hidden_events_keep_their_place_and_are_marked(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    _add(client, campaign_id, CharacterPronounsSet(name="Rook", pronouns="they/them"))
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    result = tools.search_log(query="pronouns", types=["character.pronouns"])

    assert result["matched"] == 1
    assert result["events"][0]["hidden"] is True
    assert result["events"][0]["text"] == "Rook's pronouns are now they/them."


def test_turns_ago_counts_ended_turns_not_prompts(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    old = _add(client, campaign_id, NoteAdded(text="before the second turn"))
    _add(client, campaign_id, ChatPlayer(content="We set out.", speaker="Rook"))
    _add(client, campaign_id, ChatGM(content="The road is quiet.", model="test"))
    fresh = _add(client, campaign_id, NoteAdded(text="during the second turn"))
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    old_entry = tools.search_log(query="second turn", types=["note.added"], order="oldest")
    assert old_entry["events"][0]["id"] == old
    newer = tools.search_log(query="second turn", types=["note.added"], order="newest")
    assert newer["events"][0]["id"] == fresh
    assert newer["events"][0]["turns_ago"] == 0
    assert old_entry["events"][0]["turns_ago"] == 1


def test_the_type_catalog_counts_types_and_describes_a_family(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    _add(client, campaign_id, NoteAdded(text="one"))
    _add(client, campaign_id, NoteAdded(text="two"))
    _add(client, campaign_id, JournalAppended(text="The party rested."))
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)

    catalog = tools.list_log_types()
    assert catalog["types"]["note.added"] == 2
    assert catalog["types"]["journal.appended"] == 1
    assert "search_log" in catalog["note"]

    family = tools.list_log_types(prefix="journal")
    assert [entry["type"] for entry in family["types"]] == ["journal.appended"]
    assert family["types"][0]["count"] == 1
    assert family["types"][0]["text"] is False
    assert family["types"][0]["brief"]

    notes = tools.list_log_types(prefix="note")
    assert notes["types"][0]["type"] == "note.added"
    assert notes["types"][0]["text"] is True
    assert notes["types"][0]["hidden"] is True


def test_a_history_question_offers_the_record_tools() -> None:
    state = SimpleNamespace(encounter=None, maps={})

    assert "record" in state_tool_groups(state, "What did we pay the innkeeper last time?")
    assert "record" in state_tool_groups(state, "Do I recognize this man?")
    assert "record" in state_tool_groups(state, "We are back at the mill already.")
    assert "record" not in state_tool_groups(state, "I walk north along the road.")


def test_the_record_tools_are_offered_and_bind_to_the_world(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id = _campaign(client_factory)
    _add(client, campaign_id, NoteAdded(text="the bell is cracked"))
    tools = tools_for(app, campaign_id, rule_set=RULE_SET)
    tool_calls = rules_for(RULE_SET).tool_calls
    assert tool_calls["search_log"].lookup is True
    assert tool_calls["list_log_types"].lookup is True

    async def quiet_speak(speaker: str, profile: str, intent: str, replace: bool) -> None:
        return None

    async def run(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        ctx = ToolContext(
            world=tools,
            speak=quiet_speak,
            ooc=lambda narrate: None,
            rules={},
            lookup_tools={
                tool.name: brief(tool.description) for tool in tool_calls.values() if tool.lookup
            },
        )
        result = await run_tool(
            tool_calls,
            ToolRequest(id="call_1", name=name, arguments=json.dumps(arguments)),
            ctx=ctx,
        )
        assert isinstance(result, ToolRun)
        return json.loads(result.output)

    search = asyncio.run(run("search_log", {"query": "cracked bell", "types": ["note"]}))
    assert search["matched"] == 1
    assert search["events"][0]["text"] == "Note: the bell is cracked"
    catalog = asyncio.run(run("list_log_types", {"prefix": "note"}))
    assert catalog["types"][0]["count"] == 1
