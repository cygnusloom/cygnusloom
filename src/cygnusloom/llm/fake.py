"""Scripted provider for tests and development. Use the model id `fake/scripted`.

A user message may carry a directive, `__FAKE__:` followed by a JSON object:

    __FAKE__:{"turns": [
        {"text": "Hello."},
        {"rounds": [[{"name": "lookup_rule", "arguments": {"rule": "locations"}}]],
         "text": "The rule is clear."},
        {"error": "upstream exploded"}
    ]}

Each user message after the directive uses the next turn. A turn's `rounds` are the tool calls
the model makes, one list per round. The engine runs them for real, so each name must be a tool
in the rule set. A `player_input` tool pauses the turn until the test answers it, so the test
posts the answer next. Its `text` is the narration. Its `ooc` text is an out-of-character or
opening reply, and a short opening reply is retried with `ooc_retry` when it is given. Its
`error` raises LLMError; the player's message stays and the reply stays open.
Within a turn, `chat` calls (the GM's state steps) get the rounds and return no text, and `stream`
calls (the narration) get `text`. An empty or malformed narration is retried with the turn's
`retry` text. A review that undoes the narration makes the next `stream` call get `rewrite`
instead, or `retry` when that rewrite is itself malformed. A journal step (its system message
starts "Journal step.") gets the
turn's `journal` rounds, one list of tool calls per round, and no text. A turn review step (its
system message starts "Turn review step.") gets the turn's `review` passes, one list of
tool-call rounds per pass; the next pass starts after an undo. A speech step (its system message
starts "Speech step.") gets the dialogue from the turn's `speech` object, keyed by the speaker's
name. A speaker not listed there gets the intent back as its dialogue. A newer directive replaces
the older one. When the script runs out, the provider echoes the last user message. The script
lives in the transcript, so it needs no server-side state.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

from cygnusloom.llm.base import ChatReply, LLMError, TextDelta, ToolRequest

DIRECTIVE = "__FAKE__:"
SPEECH_MARKER = "Speech step."
OOC_MARKER = "Out-of-character step."
OPENING_REPLY_MARKER = "Opening reply."
# The start of the engine's retry instruction for a short opening reply.
OPENING_RETRY_MARKER = "That was not the whole introduction"
JOURNAL_MARKER = "Journal step."
JOURNAL_REVIEW_MARKER = "Journal and review step."
REVIEW_MARKER = "Turn review step."
REVISION_MARKER = "The last narration was set aside because:"
NARRATION_RETRY_MARKER = "Your last reply was empty or was a tool call"
# Must match FINISH_STATE_STEP in services/tools.py. The fake provider is the engine's scripted
# model, so it plays the same checklist protocol the real prompt asks for.
_CHECKLIST_TOOL = "finish_state_step"
_CHECKLIST_START = "Turn checklist. The state step is not finished"
_CHECKLIST_PROMPT_ITEM = re.compile(r"^- ([a-z][a-z0-9_-]*):", re.MULTILINE)
_decoder = json.JSONDecoder()
_WORDS = re.compile(r"\s*\S+|\s+")


class FakeProvider:
    name = "fake"

    def __init__(self) -> None:
        self.calls: list[list[dict[str, Any]]] = []
        self.tool_sets: list[list[str]] = []

    async def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ChatReply:
        self.calls.append(messages)
        self.tool_sets.append([spec["function"]["name"] for spec in tools or []])
        if _is_speech(messages):
            return _speech(messages)
        combined_start = _journal_review_start(messages)
        if combined_start is not None:
            return _journal_review(messages, combined_start)
        review_start = _review_start(messages)
        if review_start is not None:
            return _review(messages, review_start)
        journal_start = _journal_start(messages)
        if journal_start is not None:
            return _journal(messages, journal_start)
        # Unscripted source-document indexing gets a minimal valid answer so ordinary tests
        # that upload a document do not fail the background job. A document carrying a
        # __FAKE__ directive still gets its scripted extraction.
        if _latest_directive(messages) is None:
            document_reply = _document_tool_reply(tools)
            if document_reply is not None:
                return document_reply
        return _respond(messages, decision=True)

    async def stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[TextDelta | ChatReply]:
        self.calls.append(messages)
        self.tool_sets.append([spec["function"]["name"] for spec in tools or []])
        # Narration has no tools; a step that offers tools makes decisions, as chat does.
        reply = _respond(messages, decision=tools is not None)  # errors surface before any yield
        for piece in _WORDS.findall(reply.text):
            yield TextDelta(piece)
        yield reply


def _document_tool_reply(tools: list[dict[str, Any]] | None) -> ChatReply | None:
    """A minimal automatic-index or extraction reply for an unscripted fake document job."""
    names = {spec["function"]["name"] for spec in tools or []}
    if "submit_document_index" in names:
        arguments = {
            "summary": "A source document.",
            "contents": ["other"],
            "entries": [{"title": "Document", "kind": "other", "excerpt": 1}],
            "character_excerpts": [],
        }
        return ChatReply(
            text="",
            tool_requests=(
                ToolRequest(
                    id="fake-document-index",
                    name="submit_document_index",
                    arguments=json.dumps(arguments),
                ),
            ),
        )
    if "submit_character_options" in names:
        return ChatReply(
            text="",
            tool_requests=(
                ToolRequest(
                    id="fake-document-options",
                    name="submit_character_options",
                    arguments=json.dumps({"options": []}),
                ),
            ),
        )
    return None


def _is_speech(messages: list[dict[str, Any]]) -> bool:
    return (
        bool(messages)
        and messages[0]["role"] == "system"
        and SPEECH_MARKER in messages[0]["content"]
    )


def _journal_start(messages: list[dict[str, Any]]) -> int | None:
    """The index of the journal instruction in the current turn, or None. Tool calls and results
    follow it within a journal step, so it need not be the last message."""
    last_user = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
    for index in range(len(messages) - 1, last_user, -1):
        message = messages[index]
        if message["role"] == "system" and JOURNAL_MARKER in message["content"]:
            return index
    return None


def _journal_review_start(messages: list[dict[str, Any]]) -> int | None:
    """The index of the combined journal and review instruction, or None."""
    last_user = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
    for index in range(len(messages) - 1, last_user, -1):
        message = messages[index]
        if message["role"] == "system" and JOURNAL_REVIEW_MARKER in message["content"]:
            return index
    return None


def _review_start(messages: list[dict[str, Any]]) -> int | None:
    """The index of the turn review instruction in the current turn, or None. Tool calls and
    results follow it within a review step, so it need not be the last message."""
    last_user = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
    for index in range(len(messages) - 1, last_user, -1):
        message = messages[index]
        if message["role"] == "system" and REVIEW_MARKER in message["content"]:
            return index
    return None


def _journal_review(messages: list[dict[str, Any]], start: int) -> ChatReply:
    """The scripted combined step: journal tool-call rounds first, then the review passes."""
    current = _current_turn(messages)
    turn_index, turn = current if current is not None else (0, {})
    journal_rounds = turn.get("journal", [])
    if not isinstance(journal_rounds, list):
        raise LLMError('"journal" must be a list of tool-call lists')
    passes = turn.get("review", [])
    if not isinstance(passes, list):
        raise LLMError('"review" must be a list of review passes')
    done = sum(1 for m in messages[start + 1 :] if "tool_calls" in m)
    if done < len(journal_rounds):
        prefix = f"fake_{turn_index}_journal{done}"
        return ChatReply(text="", tool_requests=_tool_requests(journal_rounds[done], prefix))
    # The narration may have been undone once already; the rewrite's review is a plain review
    # call, so its pass number still counts the revision notes in the conversation.
    pass_no = sum(
        1 for m in messages if m["role"] == "system" and REVISION_MARKER in str(m.get("content"))
    )
    if pass_no >= len(passes):
        return ChatReply(text="")
    rounds = passes[pass_no]
    if not isinstance(rounds, list):
        raise LLMError("each review pass must be a list of tool-call rounds")
    review_done = done - len(journal_rounds)
    if review_done >= len(rounds):
        return ChatReply(text="")
    prefix = f"fake_{turn_index}_review{pass_no}_{review_done}"
    return ChatReply(text="", tool_requests=_tool_requests(rounds[review_done], prefix))


def _review(messages: list[dict[str, Any]], start: int) -> ChatReply:
    """The scripted review pass. A review pass is a list of tool-call rounds; the next pass
    starts after an undo, which the review steps record as a tool result."""
    current = _current_turn(messages)
    turn_index, turn = current if current is not None else (0, {})
    passes = turn.get("review", [])
    if not isinstance(passes, list):
        raise LLMError('"review" must be a list of review passes')
    # Each undo puts a revision note on the next narration and its review, so the passages tell
    # which review pass this is.
    pass_no = sum(
        1 for m in messages if m["role"] == "system" and REVISION_MARKER in str(m.get("content"))
    )
    if pass_no >= len(passes):
        return ChatReply(text="")
    rounds = passes[pass_no]
    if not isinstance(rounds, list):
        raise LLMError("each review pass must be a list of tool-call rounds")
    done = sum(1 for m in messages[start + 1 :] if "tool_calls" in m)
    if done >= len(rounds):
        return ChatReply(text="")
    prefix = f"fake_{turn_index}_review{pass_no}_{done}"
    return ChatReply(text="", tool_requests=_tool_requests(rounds[done], prefix))


def _journal(messages: list[dict[str, Any]], start: int) -> ChatReply:
    current = _current_turn(messages)
    turn_index, turn = current if current is not None else (0, {})
    rounds = turn.get("journal", [])
    if not isinstance(rounds, list):
        raise LLMError('"journal" must be a list of tool-call lists')
    # Journal rounds already taken are the tool-call messages after the journal instruction.
    done = sum(1 for m in messages[start + 1 :] if "tool_calls" in m)
    if done >= len(rounds):
        return ChatReply(text="")
    prefix = f"fake_{turn_index}_journal{done}"
    return ChatReply(text="", tool_requests=_tool_requests(rounds[done], prefix))


def _speech(messages: list[dict[str, Any]]) -> ChatReply:
    system = messages[0]["content"]
    current = _current_turn(messages)
    turn = current[1] if current is not None else {}
    if "error" in turn:
        raise LLMError(str(turn["error"]))
    speech = turn.get("speech", {})
    if not isinstance(speech, dict):
        raise LLMError('"speech" must be an object mapping speaker names to dialogue')
    speaker = _line_value(system, "Speaker: ")
    if speaker in speech:
        return ChatReply(text=str(speech[speaker]))
    intent = system.split("\n\nIntent: ", 1)[-1]
    return ChatReply(text=intent)


def _line_value(text: str, prefix: str) -> str:
    for line in text.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def _current_turn(messages: list[dict[str, Any]]) -> tuple[int, dict[str, Any]] | None:
    """The scripted turn for the latest user message, with its index, or None when the script
    has run out or there is none."""
    start = _latest_directive(messages)
    if start is None:
        return None
    turns = _parse_directive(messages[start]["content"])
    turn_index = sum(1 for m in messages[start:] if m["role"] == "user") - 1
    if turn_index >= len(turns):
        return None
    return turn_index, _turn(turns[turn_index])


def _respond(messages: list[dict[str, Any]], decision: bool) -> ChatReply:
    current = _current_turn(messages)
    if current is None:
        # A decision with no script still answers the engine's turn checklist, so an opening
        # without a directive does not look like a model that ignored it. Without a checklist
        # in the prompt, decisions stay silent so the narration is the only text produced.
        return _checklist_from_prompt(messages) if decision else ChatReply(text=_echo(messages))
    turn_index, turn = current
    if "error" in turn:
        raise LLMError(str(turn["error"]))
    if not decision:
        text = turn.get("text", "")
        if any(
            m["role"] == "system" and REVISION_MARKER in str(m.get("content")) for m in messages
        ):
            text = turn.get("rewrite", text)
        if any(
            m["role"] == "system" and NARRATION_RETRY_MARKER in str(m.get("content"))
            for m in messages
        ):
            text = turn.get("retry", text)
        return ChatReply(text=str(text))
    rounds = _rounds(turn)
    # Tool rounds already taken this turn are the assistant messages with tool calls since
    # the latest user message.
    last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
    done = sum(1 for m in messages[last_user + 1 :] if "tool_calls" in m)
    if done >= len(rounds):
        if _is_ooc(messages):
            # An opening reply that stopped short is asked for again: a scripted turn may give
            # the whole introduction as `ooc_retry`.
            retried = any(
                m["role"] == "system" and OPENING_RETRY_MARKER in str(m.get("content"))
                for m in messages
            )
            key = "ooc_retry" if retried else "ooc"
            return ChatReply(text=str(turn.get(key, turn.get("ooc", ""))))
        return _checklist_from_prompt(messages)
    prefix = f"fake_{turn_index}_{done}"
    return ChatReply(text="", tool_requests=_tool_requests(rounds[done], prefix))


def _checklist_from_prompt(messages: list[dict[str, Any]]) -> ChatReply:
    """A finish_state_step call with a "no change" note for every checklist area in the system
    prompt, or an empty reply when the prompt has no checklist. The engine validates the state
    step's report against the same items."""
    if not messages or messages[0].get("role") != "system":
        return ChatReply(text="")
    content = str(messages[0].get("content", ""))
    if _CHECKLIST_START not in content:
        return ChatReply(text="")
    # Only the checklist block counts: a rules list earlier in the prompt also uses "- id:".
    block = content.split(_CHECKLIST_START, 1)[1].split("\n\n", 1)[0]
    keys = [match.group(1) for match in _CHECKLIST_PROMPT_ITEM.finditer(block)]
    if not keys:
        return ChatReply(text="")
    last_user = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=0)
    taken = sum(len(m.get("tool_calls") or ()) for m in messages[last_user:])
    return ChatReply(
        text="",
        tool_requests=(
            ToolRequest(
                id=f"fake-checklist-{last_user}-{taken}",
                name=_CHECKLIST_TOOL,
                arguments=json.dumps({key: "no change" for key in keys}),
            ),
        ),
    )


def _is_ooc(messages: list[dict[str, Any]]) -> bool:
    return (
        bool(messages)
        and messages[-1]["role"] == "system"
        and (
            OOC_MARKER in messages[-1]["content"] or OPENING_REPLY_MARKER in messages[-1]["content"]
        )
    )


def _echo(messages: list[dict[str, Any]]) -> str:
    last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    return f"You said: {last_user}"


def _latest_directive(messages: list[dict[str, Any]]) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message["role"] == "user" and DIRECTIVE in message["content"]:
            return index
    return None


def _parse_directive(content: str) -> list[Any]:
    body = content[content.index(DIRECTIVE) + len(DIRECTIVE) :].lstrip()
    try:
        obj, _ = _decoder.raw_decode(body)
    except ValueError as exc:
        raise LLMError(f"invalid {DIRECTIVE} JSON: {exc}") from exc
    if not isinstance(obj, dict) or not isinstance(obj.get("turns", []), list):
        raise LLMError(f"{DIRECTIVE} must be a JSON object with a turns list")
    return obj.get("turns", [])


def _turn(turn: Any) -> dict[str, Any]:
    if not isinstance(turn, dict):
        raise LLMError("each scripted turn must be a JSON object")
    return turn


def _rounds(turn: dict[str, Any]) -> list[Any]:
    rounds = turn.get("rounds", [])
    if not isinstance(rounds, list):
        raise LLMError('"rounds" must be a list of tool-call lists')
    return rounds


def _tool_requests(calls: Any, prefix: str) -> tuple[ToolRequest, ...]:
    if not isinstance(calls, list):
        raise LLMError("each scripted round must be a list of tool calls")
    requests = []
    for position, call in enumerate(calls):
        if not isinstance(call, dict) or not isinstance(call.get("name"), str):
            raise LLMError("each scripted tool call needs a name")
        arguments = json.dumps(call.get("arguments", {}), sort_keys=True)
        requests.append(
            ToolRequest(id=f"{prefix}_{position}", name=call["name"], arguments=arguments)
        )
    return tuple(requests)
