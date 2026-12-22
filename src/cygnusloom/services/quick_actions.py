"""Remember which quick action a player used, so the strip orders by recent use."""

from __future__ import annotations

from typing import Any

from sqlmodel import Session

from cygnusloom.services.common import InvalidInput, bounded_text
from cygnusloom.services.events import (
    PC_KIND,
    QuickActionPinned,
    QuickActionUsed,
    load_state,
    name_key,
    record,
)

MAX_ACTION_ID = 120
# Words a short label leaves out, so "Potion of Healing" reads PH, not POH, while
# "Lay On Hands" keeps its LOH.
_SKIPPED_WORDS = frozenset({"a", "an", "the", "of", "and"})
_TRIM = "'\"()[]{}.,:;!?"


def short_label(name: str) -> str:
    """The tag under a quick action's icon: initials for a multi-word name, or its first
    three letters for a single word. It has to fit under a small icon and still tell two
    spells apart."""
    words = [word.strip(_TRIM) for word in name.split()]
    words = [word for word in words if word and word.casefold() not in _SKIPPED_WORDS]
    if not words:
        words = [word.strip(_TRIM) for word in name.split()]
        words = [word for word in words if word]
    if not words:
        return (name.strip()[:3] or "?").upper()
    if len(words) == 1:
        return words[0][:3].upper()
    return "".join(word[0] for word in words)[:3].upper()


def record_quick_action(
    db: Session, campaign_id: int, player_id: int, character: str, action: str
) -> dict[str, Any]:
    """Record a quick-action tap on the campaign. The character must be one this player
    controls. Repeating the action it already leads with records nothing."""
    name = bounded_text(character, "character", 80)
    action = bounded_text(action, "action", MAX_ACTION_ID)
    state = load_state(db, campaign_id)
    found = state.characters.get(name_key(name))
    if found is None or found.kind != PC_KIND:
        raise InvalidInput(f"{name} is not a player character or hireling")
    if state.controller_of(found) not in (None, player_id):
        raise InvalidInput(f"{found.name} is not yours to act for")
    if found.quick_actions and found.quick_actions[0] == action:
        return {"character": found.name, "action": action, "recorded": False}
    record(db, campaign_id, QuickActionUsed(name=found.name, action=action))
    db.commit()
    return {"character": found.name, "action": action, "recorded": True}


def pin_quick_action(
    db: Session,
    campaign_id: int,
    player_id: int,
    character: str,
    action: str,
    pinned: bool,
) -> dict[str, Any]:
    """Pin or unpin a quick action on a character's action bar. The character must be one this
    player controls; repeating the current state records nothing."""
    name = bounded_text(character, "character", 80)
    action = bounded_text(action, "action", MAX_ACTION_ID)
    state = load_state(db, campaign_id)
    found = state.characters.get(name_key(name))
    if found is None or found.kind != PC_KIND:
        raise InvalidInput(f"{name} is not a player character or hireling")
    if state.controller_of(found) not in (None, player_id):
        raise InvalidInput(f"{found.name} is not yours to act for")
    already = action in found.pinned_actions
    if already == pinned:
        return {
            "character": found.name,
            "action": action,
            "pinned": pinned,
            "recorded": False,
        }
    record(db, campaign_id, QuickActionPinned(name=found.name, action=action, pinned=pinned))
    db.commit()
    return {"character": found.name, "action": action, "pinned": pinned, "recorded": True}
