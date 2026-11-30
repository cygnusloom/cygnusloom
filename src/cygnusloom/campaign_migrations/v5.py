"""Cygnus Loom 5 -> 6 campaign payload rewrites.

Cygnus Loom 6 names every entity by a stable handle. A 5.x log only has display names, so this
step stamps a handle onto each creation payload. From then on replay uses the stamped handle
instead of deriving one, which is what keeps it unchanged when the display name changes.
"""

from __future__ import annotations

import json
from typing import Any

from cygnusloom.content.library import ContentLibrary
from cygnusloom.db.models import Campaign, Event
from cygnusloom.services.refs import slug

FROM_MAJOR = 5
TO_MAJOR = 6

# The event kinds whose payload creates an entity, with the field holding its display name. Note
# and item payloads name other things, so they are left to derive their handle at replay.
CREATION_KINDS = {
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


def _payload(row: Event) -> dict[str, Any]:
    raw = json.loads(row.payload)
    if not isinstance(raw, dict):
        raise TypeError(f"event {row.seq} has a payload that is not an object")
    return raw


def _store(row: Event, payload: dict[str, Any]) -> None:
    row.payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class Allocator:
    """Hands out the same handles the live engine would, in log order.

    A campaign keeps one namespace across every kind, so a faction and a place with the same name
    cannot share a handle. The number suffix is what resolves that.
    """

    def __init__(self) -> None:
        self.taken: set[str] = set()

    def claim(self, kind: str, name: str) -> str:
        base = slug(name) or kind
        candidate = base
        index = 2
        while candidate in self.taken:
            candidate = f"{base}-{index}"
            index += 1
        self.taken.add(candidate)
        return candidate


def rewrite(rows: list[Event], library: ContentLibrary, campaign: Campaign) -> str:
    """Stamp a handle onto every entity the 5.x log creates. Returns no source version."""
    allocator = Allocator()
    for row in rows:
        kind = CREATION_KINDS.get(row.kind)
        if kind is None:
            continue
        payload = _payload(row)
        name = str(payload.get("name", "") or "").strip()
        if not name:
            continue
        payload["ref"] = allocator.claim(kind, name)
        _store(row, payload)
    return ""
