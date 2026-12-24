"""The one lookup: turn half-remembered words into a ref.

Tools take handles and nothing else, so this is where fuzzy matching is allowed to live. A row is
always a candidate, never a decision: several may come back and the GM picks one. A miss still
helps — the result names the tool that would create the thing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from difflib import SequenceMatcher
from typing import Any

from cygnusloom.services.state import (
    CampaignState,
    alias_key,
    name_key,
)

# How many rows a lookup returns before it says there are more.
MAX_ROWS = 12
# How close a name has to be to count as a near miss.
MATCH_CUTOFF = 0.6
# How many words a query may have and still be compared word by word.
MAX_QUERY_WORDS = 8

# The tool that creates a kind, so a miss can say what to do next.
CREATORS: Mapping[str, str] = {
    "character": "create_npc",
    "place": "create_location",
    "object": "place_object",
    "faction": "create_faction",
    "clock": "start_clock",
    "threat": "create_threat",
    "vehicle": "create_vehicle",
    "improvement": "build_improvement",
    "project": "start_project",
    "map": "create_local_map",
    "storyline": "create_storyline",
    "note": "add_note",
    "region": "create_region",
    "road": "create_road",
    "carried_item": "give_item",
    "custom_feature": "create_custom_feature",
    "item": "give_item",
    "monster": "create_monster",
    "condition": "add_condition",
    "feature": "use_feature",
    "spell": "cast_spell",
    "move": "lookup_move",
    "rule": "lookup_rule",
    "site_type": "create_location",
}

CAMPAIGN_KINDS = (
    "character",
    "place",
    "carried_item",
    "object",
    "faction",
    "clock",
    "threat",
    "vehicle",
    "improvement",
    "project",
    "map",
    "storyline",
    "note",
    "region",
    "road",
    "custom_feature",
)


def _split_alias(text: str) -> list[str]:
    """The meaningful words of a name, lowercased."""
    import re

    return re.findall(r"[a-z0-9]+", text.casefold())


def score(query: str, *haystacks: str) -> float:
    """How well a row matches a query, from 0 to 1.

    Token overlap first, because "the smithy" and "Vane's Smithy" share the word that matters, then
    a character-similarity fallback so a misspelling still scores.
    """
    wanted = _split_alias(query)
    if not wanted:
        return 1.0
    best = 0.0
    for haystack in haystacks:
        if not haystack:
            continue
        words = set(_split_alias(haystack))
        overlap = sum(1 for word in wanted if word in words)
        if overlap:
            best = max(best, overlap / len(wanted))
            continue
        joined = alias_key(haystack)
        for word in wanted:
            if word and word in joined:
                best = max(best, 0.7)
        if best == 0.0:
            best = max(best, SequenceMatcher(None, alias_key(query), joined).ratio())
    return best


def _row(kind: str, ref: str, name: str, **fields: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"ref": ref, "kind": kind, "name": name}
    row.update({key: value for key, value in fields.items() if value not in ("", None, [], ())})
    return row


def _character_row(entity: Any, state: CampaignState) -> dict[str, Any]:
    former = [
        entry for entry in state.former_names(entity) if name_key(entry) != name_key(entity.name)
    ]
    return _row(
        "character",
        entity.ref,
        entity.name,
        at=entity.location,
        brief=entity.summary or entity.description,
        former_names=former,
    )


def _place_row(entity: Any, state: CampaignState) -> dict[str, Any]:
    return _row(
        "place",
        entity.ref,
        entity.name,
        inside=entity.parent,
        discovered=entity.discovered,
        brief=entity.summary or entity.description,
        former_names=state.former_names(entity),
    )


def _rows(state: CampaignState, kind: str) -> list[dict[str, Any]]:
    """Every row of one campaign kind, in the order the log made them."""
    if kind == "character":
        return [_character_row(entity, state) for entity in state.characters.values()]
    if kind == "place":
        return [_place_row(entity, state) for entity in state.places.values()]
    if kind == "carried_item":
        return [
            _row("carried_item", item.ref, item.name, held_by=character.name, size=item.size)
            for character in state.characters.values()
            for item in character.items
        ]
    if kind == "object":
        return [
            _row(
                "object",
                entity.ref,
                entity.name or entity.contents,
                contents=entity.contents,
                at=entity.place,
            )
            for entity in state.objects.values()
        ]
    if kind == "faction":
        return [
            _row("faction", entity.ref, entity.name, points=entity.points, brief=entity.description)
            for entity in state.factions.values()
        ]
    if kind == "clock":
        return [
            _row("clock", entity.ref, entity.name, filled=entity.filled, segments=entity.segments)
            for entity in state.campaign_clocks.values()
        ]
    if kind == "threat":
        return [
            _row("threat", entity.ref, entity.name, harm=entity.harm, at=entity.location)
            for entity in state.threats.values()
        ]
    if kind == "vehicle":
        return [
            _row("vehicle", entity.ref, entity.name, at=entity.location)
            for entity in state.vehicles.values()
        ]
    if kind == "improvement":
        return [
            _row("improvement", entity.ref, entity.name, site=entity.site)
            for entity in state.improvements.values()
        ]
    if kind == "project":
        return [
            _row("project", entity.ref, entity.name, progress=entity.progress, needed=entity.needed)
            for entity in state.projects.values()
        ]
    if kind == "map":
        return [
            _row("map", entity.ref, entity.name, location=entity.location)
            for entity in state.maps.values()
        ]
    if kind == "storyline":
        return [
            _row("storyline", entity.ref, entity.name, active=entity.active, brief=entity.summary)
            for entity in state.storylines.values()
        ]
    if kind == "note":
        return [_row("note", note.ref, note.subject, text=note.text) for note in state.notes]
    if kind == "region":
        return [_row("region", entity.ref, entity.name) for entity in state.regions.values()]
    if kind == "road":
        return [_row("road", entity.ref, entity.name) for entity in state.roads.values()]
    if kind == "custom_feature":
        return [
            _row(
                "custom_feature",
                feature.ref,
                feature.name,
                held_by=character.name,
                feature_type=feature.feature_type,
                brief=feature.description,
            )
            for character in state.characters.values()
            for feature in character.custom_features.values()
        ]
    return []


def find(
    state: CampaignState,
    kind: str,
    query: str = "",
    *,
    limit: int = MAX_ROWS,
    content: Mapping[str, Sequence[Any]] | None = None,
    max_price: float | None = None,
) -> dict[str, Any]:
    """Rows of one kind that match `query`, and a hint when nothing matched well.

    An empty query lists the kind, so this doubles as the index the prompt deliberately does not
    carry.
    """
    if kind in CAMPAIGN_KINDS:
        rows = _rows(state, kind)
    elif content and kind in content:
        rows = [_content_row(kind, entry) for entry in content[kind]]
    else:
        return {
            "kind": kind,
            "rows": [],
            "hint": f"{kind!r} is not a kind of thing to find; kinds are {', '.join(CAMPAIGN_KINDS)} "
            "and any content kind such as item or monster",
        }
    if max_price is not None and kind == "item":
        rows = [
            row
            for row in rows
            if isinstance(row.get("price"), (int, float)) and row["price"] <= max_price
        ]
    wanted = query.strip()
    if wanted:
        scored = []
        for row in rows:
            haystacks = [
                row.get("name", ""),
                row.get("brief", ""),
                row.get("at", ""),
                row.get("held_by", ""),
            ]
            haystacks.extend(row.get("former_names", ()))
            ranked = score(wanted, *haystacks)
            if ranked >= MATCH_CUTOFF:
                scored.append((ranked, row))
        scored.sort(key=lambda pair: -pair[0])
        rows = [row for _ranked, row in scored]
    total = len(rows)
    shown = rows[:limit]
    result: dict[str, Any] = {"kind": kind, "count": total, "rows": shown}
    if total > len(shown):
        result["more"] = total - len(shown)
    if not shown:
        creator = CREATORS.get(kind)
        result["hint"] = f"no {kind.replace('_', ' ')} matches {wanted!r}" + (
            f"; create one with {creator}" if creator else ""
        )
    return result


def _content_row(kind: str, entry: Any) -> dict[str, Any]:
    """A row for a rule set entry, with the fields that kind is chosen by."""
    name = getattr(entry, "name", "") or getattr(entry, "label", "") or getattr(entry, "id", "")
    ident = getattr(entry, "id", "")
    reference = f"{kind}:{ident}" if kind == "feature" else ident
    fields: dict[str, Any] = {}
    if kind == "item":
        fields = {
            "price": getattr(entry, "price", None),
            "size": getattr(entry, "size", ""),
            "damage": getattr(entry, "damage", ""),
            "armor": getattr(entry, "armor", 0) or None,
        }
    elif kind == "monster":
        fields = {
            "hit_points": getattr(entry, "hit_points", None),
            "armor": getattr(entry, "armor", None),
            "brief": getattr(entry, "description", "") or getattr(entry, "summary", ""),
        }
    else:
        fields = {"brief": getattr(entry, "description", "")[:200]}
    return _row(kind, reference, name, **fields)


def refs_in_world_state(state: CampaignState) -> Iterable[tuple[str, str]]:
    """`(name, ref)` for every campaign entity, so a view can show the handle beside the name."""
    for entity in state.refs.by_ref.values():
        name = getattr(entity, "name", "")
        if name:
            yield name, entity.ref
