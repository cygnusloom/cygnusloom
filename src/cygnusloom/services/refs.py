"""Stable handles for the things a campaign is made of.

Every campaign entity carries a **ref**: a short, readable slug that never changes and is never
reused. Tools take refs and nothing else, so a tool call can only ever mean one thing. Fuzzy
matching lives in the `find` tool, where turning half-remembered words into a ref is the job.

A ref is allocated while the log is replayed, so it is deterministic: the same events always
produce the same handles, for new campaigns, old ones, imports, and rollback alike. The handle is
also written into the creation payload, which is what lets `rename` change a display name without
changing identity.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from cygnusloom.services.common import InvalidInput

# How long a handle may be. Long enough to read, short enough to repeat in every prompt. A name is
# cut at a word boundary rather than mid-word, so `brenna-the-younger` beats `brenna-the-younge`.
MAX_REF_LENGTH = 24

# The kinds that live in the campaign's own state, in the order `find` reports them.
CAMPAIGN_KINDS: tuple[str, ...] = (
    "character",
    "place",
    "carried_item",
    "object",
    "faction",
    "asset",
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

# The kinds that come from a rule set's or a world's content.
CONTENT_KINDS: tuple[str, ...] = (
    "item",
    "monster",
    "condition",
    "feature",
    "spell",
    "move",
    "rule",
    "site_type",
)

# Every kind an argument may declare. `feature` is a union: it covers a rule set's features and the
# ones a character invented, which carry a `custom-` prefix and so can never collide with them.
# `actor` is a union too: a single monster can be a character or a scale threat, and a move aimed
# at one should not care which.
KINDS: frozenset[str] = frozenset({*CAMPAIGN_KINDS, *CONTENT_KINDS, "actor"})

# Kinds that answer for more than one shape of entity.
UNION_KINDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {"feature": ("feature", "custom_feature"), "actor": ("character", "threat")}
)

# The kinds an event creates, by event kind. A creation payload's `ref` is the one handle its
# entity keeps from then on, so only these events may stamp one: an event that names an existing
# thing in `name` — an item added to a character, say — carries that thing's name, not a new one.
CREATION_KINDS: Mapping[str, str] = MappingProxyType(
    {
        "location.added": "place",
        "region.added": "region",
        "road.added": "road",
        "pc.added": "character",
        "npc.added": "character",
        "npc.statted": "character",
        "hireling.added": "character",
        "faction.added": "faction",
        "faction.asset_added": "asset",
        "campaign_clock.started": "clock",
        "threat.added": "threat",
        "vehicle.added": "vehicle",
        "improvement.added": "improvement",
        "map.created": "map",
        "storyline.created": "storyline",
        "project.started": "project",
        "custom_feature.created": "custom_feature",
    }
)

# The kinds a handle belongs to when a caller has not said. A create tool keeps `name`, so this is
# only used for error text and for `find` labels.
_KIND_LABELS = {
    "carried_item": "item",
    "custom_feature": "custom feature",
    "actor": "character or threat",
}


class RefError(InvalidInput):
    """A ref names nothing this tool can use. The message lists what it could have meant."""


def kind_label(kind: str) -> str:
    """How a kind reads in a sentence."""
    return _KIND_LABELS.get(kind, kind)


def slug(name: str) -> str:
    """A name as a handle: transliterated, kebab-cased, and cut at a word boundary.

    `Eowyn` for "Éowyn", not `owyn` — the ASCII-only key in `state.alias_key` would drop the accent
    and hand a name written in a script with no Latin letters an empty key, which would give every
    such entity the same handle. A name that transliterates to nothing returns an empty string, and
    the caller falls back to the kind.
    """
    folded = unicodedata.normalize("NFKD", name)
    words = re.findall(r"[a-z0-9]+", folded.encode("ascii", "ignore").decode("ascii").casefold())
    kept = ""
    for word in words:
        candidate = f"{kept}-{word}" if kept else word
        if len(candidate) > MAX_REF_LENGTH:
            if not kept:
                kept = word[:MAX_REF_LENGTH]
            break
        kept = candidate
    return kept


@dataclass
class RefRegistry:
    """What a campaign's handles are, and which entity each one names.

    Built while the log is replayed, so it is never stale and needs no storage of its own. Only the
    creation payload carries the handle, which is what makes it survive a rename.
    """

    by_ref: dict[str, Any] = field(default_factory=dict)
    # The entity each display name belongs to, by `state.name_key`, so a rename moves one entry.
    by_name: dict[str, Any] = field(default_factory=dict)
    # Every handle ever handed out. A handle is never reused, even after its entity is gone.
    taken: set[str] = field(default_factory=set)
    # The names an entity used to have, by handle, so `find` still answers a player who uses one.
    # They are search fodder only: no prompt shows them.
    former: dict[str, list[str]] = field(default_factory=dict)

    def remember_former(self, ref: str, name: str) -> None:
        """Keep an old display name, so a lookup by the old name still finds the entity."""
        if not ref or not name:
            return
        names = self.former.setdefault(ref, [])
        if name not in names:
            names.append(name)

    def former_names(self, entity: Any) -> list[str]:
        return list(self.former.get(getattr(entity, "ref", ""), ()))

    def claim(self, kind: str, name: str, stored: str = "") -> str:
        """The handle for a new entity: the stored one when it is free, otherwise a free variant.

        A log written before handles existed carries no stored handle, so one is derived from the
        name. Replay is ordered, so the derived handle is stable for as long as the log is.
        """
        base = stored or slug(name) or kind
        candidate = base
        index = 2
        while candidate in self.taken:
            candidate = f"{base}-{index}"
            index += 1
        self.taken.add(candidate)
        return candidate

    def adopt(self, entity: Any) -> None:
        """Record a new entity under its ref and its display name."""
        ref = getattr(entity, "ref", "")
        if ref:
            self.by_ref[ref] = entity
            # A handle the log already stamped is taken just as one this registry handed out
            # is, so nothing made later can be given the same one.
            self.taken.add(ref)
        name = getattr(entity, "name", "")
        if name:
            self.by_name[_name_key(name)] = entity

    def renamed(self, old_name: str, entity: Any) -> None:
        """Move the name index after a rename."""
        self.by_name.pop(_name_key(old_name), None)
        self.adopt(entity)

    def forget(self, entity: Any) -> None:
        """Drop an entity that left play. Its handle stays taken, so it is never reused."""
        ref = getattr(entity, "ref", "")
        self.by_ref.pop(ref, None)
        name = getattr(entity, "name", "")
        self.by_name.pop(_name_key(name), None)

    def get(self, ref: str) -> Any | None:
        return self.by_ref.get(ref)

    def of_kind(self, kind: str) -> list[Any]:
        """Every live entity of one kind, in the order the log made them."""
        return [entity for entity in self.by_ref.values() if getattr(entity, "kind_of", "") == kind]


def _name_key(name: str) -> str:
    # Imported lazily to keep this module free of a state import cycle.
    from cygnusloom.services.state import name_key

    return name_key(name)


def _alias_key(name: str) -> str:
    """The looser key the engine compares authored ids with, such as "isthmus-town"."""
    from cygnusloom.services.state import alias_key

    return alias_key(name)


class RefTable(dict[str, Any]):
    """A state table whose keys are handles.

    Identity is the handle: every entry is stored under it, iteration yields it, and a lookup by a
    handle is the normal read. A display-name read still works, through an index this table keeps,
    because the engine's internals name the thing they are acting on and a name is what the log's
    older events carry. The index is never identity: it points at a handle, and a rename moves one
    entry rather than re-keying anything.
    """

    def __init__(self) -> None:
        super().__init__()
        self.by_name: dict[str, str] = {}

    def __setitem__(self, key: str, entity: Any) -> None:
        ref = getattr(entity, "ref", "") or key
        super().__setitem__(ref, entity)
        self._index(entity, ref)

    def __getitem__(self, key: str) -> Any:
        try:
            return dict.__getitem__(self, key)
        except KeyError:
            ref = self._ref_for(key)
            if ref is None:
                raise
            return dict.__getitem__(self, ref)

    def __delitem__(self, key: str) -> None:
        entity = self.get(key)
        if entity is not None:
            self.by_name.pop(_name_key(getattr(entity, "name", "")), None)
        super().__delitem__(getattr(entity, "ref", "") or key)

    def __contains__(self, key: object) -> bool:
        if dict.__contains__(self, key):
            return True
        return isinstance(key, str) and self._ref_for(key) is not None

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def _ref_for(self, key: str) -> str | None:
        """The handle a ref-or-name key names. A name matches however it is written, because the
        index is keyed on the folded name."""
        ref = self.by_name.get(key)
        return ref if ref is not None else self.by_name.get(_name_key(key))

    def pop(self, key: str, *default: Any) -> Any:
        entity = self.get(key, None)
        if entity is None:
            if default:
                return default[0]
            raise KeyError(key)
        super().__delitem__(getattr(entity, "ref", "") or key)
        self.by_name.pop(_name_key(getattr(entity, "name", "")), None)
        return entity

    def _index(self, entity: Any, ref: str) -> None:
        name = getattr(entity, "name", "")
        if not name:
            return
        self.by_name[_name_key(name)] = ref
        # The engine also compares names with punctuation ignored, such as a world's authored id
        # against the place's display name, so the looser key points at the same handle.
        self.by_name.setdefault(_alias_key(name), ref)

    def reindex(self, entity: Any, former: str = "") -> None:
        """Point the name index at an entity's current name, dropping one it used to have."""
        if former:
            self.by_name.pop(_name_key(former), None)
            self.by_name.pop(_alias_key(former), None)
        self._index(entity, getattr(entity, "ref", ""))

    def key_of(self, key: str) -> str | None:
        """The handle a handle-or-name key names, or None."""
        if dict.__contains__(self, key):
            return key
        return self._ref_for(key)

    def __reduce__(self) -> Any:
        """A stored table keeps its name index, which the fold cache pickles."""
        return (_rebuild_table, (dict(self), dict(self.by_name)))


def _rebuild_table(entries: dict[str, Any], by_name: dict[str, str]) -> RefTable:
    """Restore a table from the fold cache."""
    table = RefTable()
    dict.update(table, entries)
    table.by_name = by_name
    return table


def resolve(state: Any, ref: str, kind: str, *, content: Mapping[str, Mapping[str, Any]] | None = None) -> Any:
    """The one entity, content entry, or custom feature that `ref` names.

    A handle is matched exactly. Failing that, the value is matched against the display name of
    every live entity of the kind asked for, and settles the call only when exactly one of them
    carries that name: a name the campaign holds for one thing is not ambiguous, and refusing it
    costs the table a round for nothing. Several matches, or none, are refused with what would
    have worked.
    """
    wanted = (ref or "").strip()
    if kind not in KINDS:
        raise RefError(f"{kind!r} is not a kind of thing a campaign can look up")
    if not wanted:
        raise RefError(f"a {kind_label(kind)} ref is required; use find to get one")
    registry: RefRegistry = state.refs
    found = registry.get(wanted)
    if found is not None:
        if _matches(found, kind, state):
            return found
        raise RefError(
            f"{wanted} is a {kind_label(_kind_of(found))}, not a {kind_label(kind)}; "
            f"{_available(registry, kind, state, content)}"
        )
    if kind in CONTENT_KINDS or kind == "feature":
        entry = _content_entry(kind, wanted, content)
        if entry is not None:
            return entry
        if kind == "feature":
            located = _custom_feature(state, wanted)
            if located is not None:
                return located
    named = _by_name(registry, wanted, kind, state)
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        choices = ", ".join(sorted(getattr(entity, "ref", "") for entity in named))
        raise RefError(
            f"{wanted!r} names {len(named)} {kind_label(kind)}s; use one of their refs: {choices}"
        )
    pointer = _near_miss(registry, wanted, kind, state)
    raise RefError(
        f"there is no {kind_label(kind)} with ref {wanted!r}; "
        f"{pointer}{_available(registry, kind, state, content)}"
    )


def _by_name(registry: RefRegistry, wanted: str, kind: str, state: Any) -> list[Any]:
    """Every live entity of this kind whose display name is the value asked for.

    The comparison folds case and spacing, which is what a name written in prose looks like; a
    handle is a slug, so a name only reaches this by being written as a name.
    """
    key = _name_key(wanted)
    return [
        entity
        for entity in registry.by_ref.values()
        if _matches(entity, kind, state)
        and _name_key(getattr(entity, "name", "") or "") == key
    ]


def _near_miss(registry: RefRegistry, wanted: str, kind: str, state: Any) -> str:
    """A pointer to the handle a display name was asking for, or an empty string.

    A ref is matched exactly, so writing a name where a handle belongs is an error. The commonest
    near miss is a name written the way the prompt shows it, whose handle is that name slugged:
    saying so turns a wasted round into an immediate correction, and it never picks between two
    candidates, because a handle is unique and a slug names at most one of them.
    """
    candidate = slug(wanted)
    if not candidate or candidate == wanted:
        return ""
    found = registry.get(candidate)
    if found is None or not _matches(found, kind, state):
        return ""
    return f"the {kind_label(kind)} {getattr(found, 'name', candidate)!r} is {candidate!r}; "


def _kind_of(entity: Any) -> str:
    return getattr(entity, "kind_of", "") or "thing"


def _matches(entity: Any, kind: str, state: Any) -> bool:
    """Whether an entity of some kind answers a request for `kind`."""
    actual = _kind_of(entity)
    if actual == kind:
        return True
    return actual in UNION_KINDS.get(kind, ())


def _content_entry(kind: str, ref: str, content: Mapping[str, Mapping[str, Any]] | None) -> Any:
    """The rule set entry a content ref names, or None."""
    if not content:
        return None
    table = content.get(kind)
    if table is None and kind == "feature":
        table = content.get("feature")
    if not table:
        return None
    return table.get(ref)


def _custom_feature(state: Any, ref: str) -> Any:
    """The invented feature with this id, across the campaign's characters."""
    for character in state.characters.values():
        feature = character.custom_features.get(ref)
        if feature is not None:
            return feature
    return None


def _available(
    registry: RefRegistry,
    kind: str,
    state: Any,
    content: Mapping[str, Mapping[str, Any]] | None,
    limit: int = 12,
) -> str:
    """A short reminder of the refs that would have worked."""
    refs = [ref for ref, entity in registry.by_ref.items() if _matches(entity, kind, state)]
    if content and kind in content:
        refs.extend(content[kind])
    if kind == "feature" or kind == "custom_feature":
        refs.extend(
            feature.id
            for character in state.characters.values()
            for feature in character.custom_features.values()
        )
    unique = sorted({ref for ref in refs if ref})
    if not unique:
        return f"no {kind_label(kind)} has been created yet"
    shown = ", ".join(unique[:limit])
    if len(unique) > limit:
        shown = f"{shown} (and {len(unique) - limit} more; use find)"
    return f"the {kind_label(kind)} refs are {shown}"


def refs_of(entities: Iterable[Any]) -> list[str]:
    """The handles of several entities, skipping any without one."""
    return [ref for ref in (getattr(entity, "ref", "") for entity in entities) if ref]


def sync(state: Any) -> None:
    """Give every entity a handle if it has none, and index them all.

    Called once at the end of a fold rather than per event: the cost is one pass over the campaign's
    entities, which is small, and it keeps every `apply()` untouched. An entity that already has a
    handle keeps it, which is how a rename survives — the entity is rebuilt with its new name and
    its old handle.
    """
    registry: RefRegistry = state.refs
    for table in (
        state.characters,
        state.places,
        state.regions,
        state.roads,
        state.factions,
        state.campaign_clocks,
        state.threats,
        state.vehicles,
        state.projects,
        state.maps,
    ):
        entities = list(table.values())
        table.clear()
        if isinstance(table, RefTable):
            table.by_name.clear()
        for entity in entities:
            if not entity.ref:
                stored = state.stored_refs.get(_name_key(entity.name), "")
                entity = replace(entity, ref=registry.claim(entity.kind_of, entity.name, stored))
            table[entity.ref] = entity
            registry.adopt(entity)
    for character in state.characters.values():
        for key, feature in list(character.custom_features.items()):
            if not feature.ref:
                feature = replace(
                    feature,
                    ref=registry.claim("custom_feature", feature.name, f"custom-{slug(feature.name)}"),
                )
                character.custom_features[key] = feature
            registry.adopt(feature)
    for key, entity in list(state.objects.items()):
        if not entity.ref:
            entity = replace(entity, ref=registry.claim("object", entity.name or entity.contents))
            state.objects[key] = entity
        registry.adopt(entity)
    for character in state.characters.values():
        for index, item in enumerate(character.items):
            if not item.ref:
                character.items[index] = replace(
                    item, ref=registry.claim("carried_item", item.name)
                )
            registry.adopt(character.items[index])
    for faction in state.factions.values():
        for key, asset in list(faction.assets.items()):
            if not asset.ref:
                asset = replace(asset, ref=registry.claim("asset", asset.name))
                faction.assets[key] = asset
            registry.adopt(asset)
    for index, note in enumerate(state.notes):
        if not note.ref:
            note = replace(note, ref=registry.claim("note", note.subject or note.text[:MAX_REF_LENGTH]))
            state.notes[index] = note
        registry.adopt(note)
    # Storylines keep their own numeric id as the table key, because tools and the story tab
    # already address them by it, so they are indexed by handle without being re-keyed.
    # A shelter improvement's id is composed from its site and kind, which callers already build,
    # so it keeps that key and is indexed by handle without being re-keyed. Both tables key by
    # that id rather than by the handle, so store the entry under it directly: the table normally
    # re-keys on handle, which would leave the old entry behind and add one more on every fold.
    for key, improvement in list(state.improvements.items()):
        if not improvement.ref:
            improvement = replace(
                improvement, ref=registry.claim("improvement", improvement.name)
            )
            dict.__setitem__(state.improvements, key, improvement)
            if isinstance(state.improvements, RefTable):
                state.improvements._index(improvement, key)
        registry.adopt(improvement)
    for key, storyline in list(state.storylines.items()):
        if not storyline.ref:
            storyline = replace(
                storyline, ref=registry.claim("storyline", storyline.name)
            )
            dict.__setitem__(state.storylines, key, storyline)
            if isinstance(state.storylines, RefTable):
                state.storylines._index(storyline, key)
        registry.adopt(storyline)
