"""Resolve a requested item against the catalogue before inventing one.

Every item a tool creates looks in the catalogue first: the rule set's items, the world's
items, and the marketplace built from them. An exact name or alias uses the catalogue item.
A loose name that shares the catalogue item's head noun, such as "Bow" or "Bow, hunting" for
"Bow, Large", is a candidate: one candidate resolves to it, several ask the caller to choose,
and a name with no candidate is a new item the GM invents.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from cygnusloom.content.character import ItemTemplate
from cygnusloom.content.library import Marketplace
from cygnusloom.services.market import listed_item
from cygnusloom.services.state import alias_key, same_item_name

# Words that carry no item meaning, so "Potion of Healing" and "the potion" can be compared.
_STOPWORDS = frozenset({"a", "an", "the", "of", "and", "with", "for", "to", "in", "on"})


def item_tokens(text: str) -> list[str]:
    """The meaningful words of an item name, so a catalogue name and a loose variant can be
    compared by their head noun."""
    return [
        token
        for token in re.findall(r"[a-z0-9]+", text.casefold())
        if token not in _STOPWORDS
    ]


def catalogue_item(
    item: str,
    marketplace: Marketplace | None,
    catalogues: Sequence[Mapping[str, ItemTemplate]],
) -> ItemTemplate | None:
    """The catalogue item the name names, if any: an exact name or alias, or the only loose
    match. None means no catalogue item fits, so the caller may invent one; an ambiguous name
    is None too, and `item_candidates` lists what the GM must choose between."""
    if marketplace is not None:
        found = listed_item(marketplace, item)
        if found is not None:
            return found
    for catalogue in catalogues:
        found = next(
            (
                entry
                for entry in catalogue.values()
                if same_item_name(entry.name, item) or alias_key(entry.id) == alias_key(item)
            ),
            None,
        )
        if found is not None:
            return found
    candidates = item_candidates(item, catalogues)
    return candidates[0] if len(candidates) == 1 else None


def item_candidates(
    item: str,
    catalogues: Sequence[Mapping[str, ItemTemplate]],
) -> list[ItemTemplate]:
    """Catalogue items whose name contains the requested item's head noun, so "Bow" points at
    "Bow, Large" and "Bow, Small" rather than inventing one. A material word is not a head:
    "silver ring" does not become a "Silver Knife"."""
    head = _head_noun(item)
    if not head:
        return []
    return _matching_catalogues(head, catalogues)


def _head_noun(text: str) -> str:
    """The word that names what the item is. A catalogue-style name says it before the comma
    ("Bow, hunting" is a bow); otherwise it is the last meaningful word ("silver ring" is a
    ring)."""
    head, comma, _rest = text.partition(",")
    tokens = item_tokens(head if comma else text)
    return tokens[-1] if tokens else ""


def _matching_catalogues(
    noun: str,
    catalogues: Sequence[Mapping[str, ItemTemplate]],
) -> list[ItemTemplate]:
    names: set[str] = set()
    found: list[ItemTemplate] = []
    for catalogue in catalogues:
        for entry in catalogue.values():
            if not tokens_contain(item_tokens(entry.name), noun):
                continue
            if entry.name.casefold() in names:
                continue
            names.add(entry.name.casefold())
            found.append(entry)
    return sorted(found, key=lambda entry: entry.name.casefold())


def tokens_contain(tokens: Sequence[str], noun: str) -> bool:
    """Whether a catalogue name's words include the head noun. A plural catalogue name still
    matches its singular head, so "Arrow" finds "Arrows, 20" too."""
    return (
        noun in tokens
        or f"{noun}s" in tokens
        or (noun.endswith("s") and noun[:-1] in tokens)
    )
