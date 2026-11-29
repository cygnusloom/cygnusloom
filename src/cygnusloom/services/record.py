"""The campaign's record as the GM can search it: the chat transcript and the Log.

The turn orientation carries only the newest lines of the record. These lookups reach the whole
log, back to the opening: every chat message and every Log entry, in order, with its event type,
campaign day, and how far it lies from the newest event. The engine's own bookkeeping (prompts,
rounds, queued speech) is left out unless the GM asks for the internal channel or names its event
types, because it is machinery rather than story.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Any

from sqlalchemy import Engine, func, or_
from sqlmodel import Session, select

from cygnusloom.db.models import Event
from cygnusloom.rules.context import brief
from cygnusloom.services.common import InvalidInput, session_scope
from cygnusloom.services.events import (
    EVENT_TYPES,
    ChatGM,
    ChatGMEdited,
    ChatPlayer,
    ClockAdvanced,
    GameEvent,
    decode,
    event_hidden,
    is_hidden,
)
from cygnusloom.services.state import Channel

DEFAULT_LIMIT = 10
MAX_LIMIT = 50
# One long GM reply is worth reading, but a page of them should not fill the next prompt.
MAX_EVENT_TEXT = 4_000
MAX_RESULT_CHARS = 12_000
RECORD_CHANNELS = (Channel.TRANSCRIPT.value, Channel.LOG.value)
CHANNELS = ("record", "all", "transcript", "log", "internal")
ORDERS = ("relevance", "newest", "oldest")
_TERM = re.compile(r"[^\W_]+", re.UNICODE)
# Payload fields that hold model prompts or tool machinery rather than a fact the GM can use.
_PAYLOAD_SKIP = frozenset(
    {
        "context",
        "head",
        "messages",
        "payload",
        "queue",
        "reasoning",
        "request_id",
        "round_start",
    }
)


@dataclass(frozen=True)
class RecordIndex:
    """The scale of the record, so every lookup can say how far from now it is."""

    events: int
    last_id: int
    last_seq: int
    day: int
    turns: int
    clock_seqs: tuple[int, ...]
    clock_days: tuple[int, ...]
    turn_end_seqs: tuple[int, ...]

    def day_at(self, seq: int) -> int:
        index = bisect_right(self.clock_seqs, seq)
        return self.clock_days[index - 1] if index else 1

    def turns_ago(self, seq: int) -> int:
        return len(self.turn_end_seqs) - bisect_right(self.turn_end_seqs, seq)

    def summary(self) -> dict[str, int]:
        return {
            "events": self.events,
            "last_id": self.last_id,
            "day": self.day,
            "turns": self.turns,
        }


def index(db: Session, campaign_id: int) -> RecordIndex:
    """The record's size, clock days, and turn ends."""
    events, last_id, last_seq = db.exec(
        select(func.count(Event.id), func.max(Event.id), func.max(Event.seq)).where(
            Event.campaign_id == campaign_id
        )
    ).one()
    clock_seqs: list[int] = []
    clock_days: list[int] = []
    clock_rows = db.exec(
        select(Event.seq, Event.payload)
        .where(Event.campaign_id == campaign_id, Event.kind == ClockAdvanced.kind)
        .order_by(Event.seq)
    )
    for seq, payload in clock_rows:
        clock_seqs.append(int(seq))
        clock_days.append(int(json.loads(payload).get("day") or 1))
    turn_ends: list[int] = []
    turn_rows = db.exec(
        select(Event.seq, Event.payload)
        .where(Event.campaign_id == campaign_id, Event.kind == ChatGM.kind)
        .order_by(Event.seq)
    )
    for seq, payload in turn_rows:
        if json.loads(payload).get("final", True):
            turn_ends.append(int(seq))
    return RecordIndex(
        events=int(events or 0),
        last_id=int(last_id or 0),
        last_seq=int(last_seq or 0),
        day=clock_days[-1] if clock_days else 1,
        turns=len(turn_ends),
        clock_seqs=tuple(clock_seqs),
        clock_days=tuple(clock_days),
        turn_end_seqs=tuple(turn_ends),
    )


def _reply_edits(db: Session, campaign_id: int) -> dict[int, str]:
    """The current text of each edited GM reply, keyed by the reply's event id."""
    rows = db.exec(
        select(Event)
        .where(Event.campaign_id == campaign_id, Event.kind == ChatGMEdited.kind)
        .order_by(Event.seq)
    )
    edits: dict[int, str] = {}
    for row in rows:
        event = decode(row)
        if isinstance(event, ChatGMEdited):
            edits[event.reply_id] = event.content
    return edits


def _text_of(
    event: GameEvent, reply_id: int, edits: Mapping[int, str], include_textless: bool
) -> tuple[str, str]:
    """One record entry's text and the speaker it belongs to, if any. An event whose kind
    has no Log line yields its payload only when the caller named a type for it."""
    if isinstance(event, ChatPlayer):
        return event.content, str(event.speaker or "")
    if isinstance(event, ChatGM):
        return edits.get(reply_id, event.content), ""
    if type(event).render is GameEvent.render:
        return (_payload_text(event) if include_textless else ""), ""
    try:
        text = event.render()
    except NotImplementedError:
        return (_payload_text(event) if include_textless else ""), ""
    return (text or ""), ""


def _payload_text(event: GameEvent) -> str:
    """A short, searchable rendering of an event whose kind has no Log line: its fields, with
    long prompts and lists left out. This lets the GM filter by an internal type without
    reading the engine's own messages."""
    parts: list[str] = []
    for field in fields(event):
        if field.name in _PAYLOAD_SKIP:
            continue
        value = getattr(event, field.name)
        if value is None or value == "" or value is False or value == [] or value == {}:
            continue
        parts.append(f"{field.name}={_short_value(value)}")
    return f"{event.kind}: {', '.join(parts)}" if parts else event.kind


def _short_value(value: Any, limit: int = 120) -> str:
    if isinstance(value, str):
        text = " ".join(value.split())
        return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
    if isinstance(value, (list, tuple)):
        shown = ", ".join(_short_value(item, 60) for item in value[:5])
        more = ", …" if len(value) > 5 else ""
        return f"[{shown}{more}]"
    if isinstance(value, Mapping):
        shown = ", ".join(
            f"{key}={_short_value(item, 60)}" for key, item in list(value.items())[:5]
        )
        more = ", …" if len(value) > 5 else ""
        return f"{{{shown}{more}}}"
    return str(value)


# Grammatical words a GM naturally puts in a question. They are dropped from a search so
# "what did we pay the innkeeper" looks for "pay" and "innkeeper" rather than failing on
# "what", "did", and "we".
_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "but",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "she",
        "so",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "whose",
        "why",
        "with",
        "you",
        "your",
    }
)


def _terms(query: str) -> list[str]:
    return list(dict.fromkeys(term for term in _TERM.findall(query.casefold()) if len(term) >= 2))


def _search_terms(query: str) -> list[str]:
    """The words a search must find, without the grammatical words of a question."""
    words = _terms(query)
    useful = [word for word in words if word not in _STOPWORDS]
    return useful or words


def _kind_filter(prefixes: Sequence[str]):
    """An SQL filter for exact event kinds and their families; `combat` accepts
    `combat.struck` and `combat.harmed` as well."""
    clauses = []
    for prefix in prefixes:
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clauses.append(Event.kind == prefix)
        clauses.append(Event.kind.like(f"{escaped}.%", escape="\\"))
    return or_(*clauses)


def _wanted_prefixes(types: Sequence[str] | str | None) -> list[str]:
    values = [types] if isinstance(types, str) else list(types or ())
    wanted: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise InvalidInput("each event type must be text")
        prefix = value.strip().rstrip("*").rstrip(".").strip()
        if prefix:
            wanted.append(prefix)
    return list(dict.fromkeys(wanted))


def _channel_filter(channel: str):
    if channel == "record":
        return Event.channel.in_(RECORD_CHANNELS)
    if channel == "all":
        return None
    return Event.channel == channel


def search(
    db: Session,
    campaign_id: int,
    *,
    query: str = "",
    types: Sequence[str] | str | None = None,
    character: str = "",
    day: int | None = None,
    channel: str = "record",
    order: str = "relevance",
    limit: int = DEFAULT_LIMIT,
    before_id: int | None = None,
    after_id: int | None = None,
) -> dict[str, Any]:
    """Search or read the campaign's record. See the `search_log` tool for the parameters."""
    if channel not in CHANNELS:
        raise InvalidInput(f"channel must be one of: {', '.join(CHANNELS)}")
    if order not in ORDERS:
        raise InvalidInput(f"order must be one of: {', '.join(ORDERS)}")
    if day is not None and (isinstance(day, bool) or int(day) < 1):
        raise InvalidInput("day must be a whole campaign day, from 1")
    count = max(1, min(int(limit), MAX_LIMIT))
    wanted = _wanted_prefixes(types)
    words = _search_terms(query or "")
    phrase = " ".join(words)
    position = index(db, campaign_id)
    statement = select(Event).where(Event.campaign_id == campaign_id)
    channel_clause = _channel_filter(channel)
    if channel_clause is not None:
        statement = statement.where(channel_clause)
    if wanted:
        statement = statement.where(_kind_filter(wanted))
    if before_id is not None:
        statement = statement.where(Event.id < int(before_id))
    if after_id is not None:
        statement = statement.where(Event.id > int(after_id))
    rows = list(db.exec(statement.order_by(Event.seq)))
    edits = _reply_edits(db, campaign_id)
    # Engine bookkeeping has no Log text, so a broad search would drown the story in
    # prompts. It is still reachable by naming its types.
    include_textless = bool(wanted)
    needed = max(1, (len(words) + 1) // 2) if words else 0
    character_words = _search_terms(character or "")
    matches: list[tuple[int, int, dict[str, Any]]] = []
    for row in rows:
        if row.kind == ChatGMEdited.kind:
            continue
        event = decode(row)
        text, speaker = _text_of(event, row.id or 0, edits, include_textless)
        if not text.strip() and not include_textless:
            continue
        searchable = f"{text}\n{speaker}\n{row.kind}".casefold()
        if character_words and not all(word in searchable for word in character_words):
            continue
        at = position.day_at(row.seq)
        if day is not None and at != int(day):
            continue
        score = 0
        matched_words = 0
        if words:
            matched_words = sum(1 for word in words if word in searchable)
            if matched_words < needed:
                continue
            score = matched_words
            if len(words) > 1 and phrase in searchable:
                score += len(words) + 1
        matches.append(
            (
                score,
                int(row.seq),
                {
                    "id": int(row.id or 0),
                    "seq": int(row.seq),
                    "type": row.kind,
                    "day": at,
                    "events_ago": max(0, position.last_seq - int(row.seq)),
                    "turns_ago": position.turns_ago(int(row.seq)),
                    **({"matched_words": matched_words} if words else {}),
                    **({"speaker": speaker} if speaker else {}),
                    **({"hidden": True} if event_hidden(event) else {}),
                    "text": _clip(text),
                },
            )
        )
    if order == "relevance" and words:
        matches.sort(key=lambda match: (-match[0], -match[1]))
    elif order == "oldest":
        matches.sort(key=lambda match: match[1])
    else:
        matches.sort(key=lambda match: -match[1])
    shown: list[dict[str, Any]] = []
    chars = 0
    for _score, _seq, entry in matches:
        if len(shown) >= count or chars >= MAX_RESULT_CHARS:
            break
        shown.append(entry)
        chars += len(str(entry["text"]))
    result: dict[str, Any] = {
        "events": shown,
        "matched": len(matches),
        "shown": len(shown),
        "record": position.summary(),
    }
    if words and shown:
        result["query_words"] = len(words)
        result["note"] = (
            "An exact phrase ranks first, then more matched words, then recency; "
            "matched_words is how many of the query words each event holds."
        )
    if len(matches) > len(shown):
        result["more"] = len(matches) - len(shown)
        if order == "oldest":
            result["after_id"] = shown[-1]["id"] if shown else after_id
        elif order == "newest":
            result["before_id"] = shown[-1]["id"] if shown else before_id
    if not matches and wanted:
        families = sorted(
            {
                kind.split(".", 1)[0]
                for kind in db.exec(
                    select(Event.kind).where(Event.campaign_id == campaign_id).distinct()
                )
            }
        )
        result["note"] = (
            "No events match those types. The record's families are "
            + ", ".join(families)
            + "; list_log_types shows each family's types."
        )
    return result


def _clip(text: str) -> str:
    """One entry's text, with a very long reply cut short and marked."""
    if len(text) <= MAX_EVENT_TEXT:
        return text
    return text[: MAX_EVENT_TEXT - 1].rstrip() + "…"


def event_types(db: Session, campaign_id: int, prefix: str = "") -> dict[str, Any]:
    """The event types the campaign's record holds, with counts and, for one family, briefs."""
    position = index(db, campaign_id)
    wanted = prefix.strip().rstrip("*").rstrip(".").strip()
    rows = db.exec(
        select(Event.kind, Event.channel, func.count(Event.id))
        .where(Event.campaign_id == campaign_id)
        .group_by(Event.kind, Event.channel)
        .order_by(Event.kind)
    )
    counts: dict[str, int] = {}
    channels: dict[str, list[str]] = {}
    for kind, channel, count in rows:
        if wanted and kind != wanted and not kind.startswith(f"{wanted}."):
            continue
        counts[kind] = counts.get(kind, 0) + int(count)
        channels.setdefault(kind, []).append(channel)
    result: dict[str, Any] = {"record": position.summary()}
    if wanted:
        result["types"] = [
            {
                "type": kind,
                "count": counts[kind],
                "channels": channels[kind],
                "hidden": is_hidden(kind),
                "text": EVENT_TYPES[kind].render is not GameEvent.render
                if kind in EVENT_TYPES
                else False,
                "brief": brief(EVENT_TYPES[kind].__doc__ or "") if kind in EVENT_TYPES else "",
            }
            for kind in sorted(counts)
        ]
    else:
        result["types"] = {kind: counts[kind] for kind in sorted(counts)}
        result["note"] = (
            "Pass an exact type or a family name (the part before the first dot, such as "
            "combat, chat, or character) to search_log's types filter. list_log_types with a "
            "prefix gives one family's types with a brief."
        )
    if wanted and not counts:
        result["note"] = "No event types match that prefix. Call list_log_types with no prefix."
    return result


class RecordToolsMixin:
    """The record lookups `WorldTools` offers. Each call reads the campaign's log."""

    engine: Engine
    campaign_id: int

    def search_log(
        self,
        query: str = "",
        types: Sequence[str] | None = None,
        character: str = "",
        day: int | None = None,
        channel: str = "record",
        order: str = "relevance",
        limit: int = DEFAULT_LIMIT,
        before_id: int | None = None,
        after_id: int | None = None,
    ) -> dict[str, Any]:
        """Search the campaign's whole record, or read it in order when no query is given."""
        with session_scope(self.engine) as db:
            return search(
                db,
                self.campaign_id,
                query=query,
                types=types,
                character=character,
                day=day,
                channel=channel,
                order=order,
                limit=limit,
                before_id=before_id,
                after_id=after_id,
            )

    def list_log_types(self, prefix: str = "") -> dict[str, Any]:
        """The event types the record holds, with counts and briefs for one family."""
        with session_scope(self.engine) as db:
            return event_types(db, self.campaign_id, prefix)
