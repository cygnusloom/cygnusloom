"""A campaign's event log: the only stored state of a campaign.

Every change to the world, the chat, and the GM's turn is an event appended with `record`. There
are no tables of current state. `load_state` folds the log into a `CampaignState`, the same way
each time: a rollback removes events, so the next fold no longer sees them.

To add an event, subclass `GameEvent` as a frozen dataclass with a unique `kind`, a `channel`, an
`apply` that changes the state, and a `render` if it appears in the Log. The fields are the JSON
payload. Store resolved values (names, rolled traits, the text the model was given) rather than
the inputs used to compute them, so replaying the log gives the same result. Refer to places and
characters by name, which is unique within a campaign and never changes."""

from __future__ import annotations

import copy
import json
import pickle
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from functools import cache, lru_cache
from typing import Any, ClassVar

from sqlalchemy import Engine, delete, func
from sqlmodel import Session, select

from cygnusloom.db.models import Campaign, Event, User
from cygnusloom.llm.base import ToolRequest
from cygnusloom.services import refs
from cygnusloom.services.accounts import public_name_for
from cygnusloom.services.state import (  # noqa: F401
    CAMPAIGN_WIDE,
    CHARS_PER_TOKEN,
    DEFAULT_DIMENSION,
    FOES_SIDE,
    MORALE_LABELS,
    NPC_KIND,
    PARTY_SIDE,
    PC_KIND,
    CampaignClock,
    CampaignState,
    CellMark,
    Channel,
    Character,
    Clock,
    ContextPart,
    CustomFeature,
    DebugInjection,
    Encounter,
    EncounterExperience,
    EncounterMap,
    ExperienceAward,
    Faction,
    FactionAsset,
    Item,
    KnownNpc,
    MusicCue,
    Note,
    Place,
    Position,
    Project,
    Region,
    RestRecord,
    Road,
    SiteImprovement,
    Storyline,
    Threat,
    Timer,
    Turn,
    Vehicle,
    VehicleFault,
    WorldMapStyle,
    WorldObject,
    _count_attack_action,
    _counts_toward_turn,
    _is_up_next,
    _next_round,
    _player_present,
    _position,
    _remember_npc,
    _reset_turn_budget,
    _skip_defeated,
    alias_key,
    current,
    defeat_status,
    estimate_tokens,
    group_by_side,
    hit_points,
    marks_from_list,
    modifier_value,
    name_key,
    normalize_journal,
    out_of_fight,
    player_sides,
    same_item_name,
    side_key,
    speaker_name,
    token_label,
    token_labels,
)
from cygnusloom.services.tools import Ask

EVENT_TYPES: dict[str, type[GameEvent]] = {}


class GameEvent:
    kind: ClassVar[str]
    # Whether the player's transcript hides events of this kind. An event class declares its own
    # visibility next to its kind, so there is no central list to update when adding an event.
    hidden: ClassVar[bool] = False
    # Whether a per-row `secret` flag hides the row. A check with a secret cause sets this false:
    # its own dice and outcome stay visible, while its render() leaves out the cause and target.
    secret_hides_row: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.LOG
    # Payload fields that hold another event's id, mapped to the kinds that event must have.
    # Importing a campaign allocates new event ids, so these fields need remapping.
    id_refs: ClassVar[dict[str, tuple[str, ...]]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        kind = cls.__dict__.get("kind")
        if not kind:
            raise TypeError(f"{cls.__name__} must set a kind")
        if kind in EVENT_TYPES:
            raise TypeError(f"event kind {kind!r} is already registered")
        EVENT_TYPES[kind] = cls

    def apply(self, state: CampaignState, event_id: int) -> None:
        """Change the state this event affects. Most events affect none."""

    def render(self) -> str | None:
        """The Log text, or None when the Log does not show this event."""
        raise NotImplementedError(f"{type(self).__name__} has no Log text")


_ABBREVIATED_STATS = frozenset(
    {"hp", "str", "dex", "con", "int", "wis", "cha", "wil", "luc", "mov", "sav"}
)


def _stat_label(stat: str) -> str:
    """A stat's name as the Log writes it: an abbreviation stays uppercase, and a longer id such
    as `effort_high` becomes readable words instead of a raw content id."""
    lowered = stat.casefold()
    if lowered in _ABBREVIATED_STATS:
        return stat.upper()
    return " ".join(part.capitalize() for part in stat.replace("_", " ").split())


def _currency_label(feature: str, amount: int) -> str:
    """A currency feature's unit for an amount, such as `gold_pieces` -> `gold piece` or
    `gold pieces`."""
    words = feature.replace("_", " ").casefold().strip()
    if abs(amount) != 1 and words.endswith("s") and not words.endswith("ss"):
        return words
    if abs(amount) == 1 and words.endswith("s") and not words.endswith("ss"):
        return words[:-1]
    return words


def roll_breakdown(
    dice: str,
    rolls: Sequence[int],
    modifiers: Sequence[tuple[str, int]],
    total: int,
    *,
    target: int | None = None,
    target_label: str = "",
    note: str = "",
) -> dict[str, Any]:
    """How one roll reached its total, for the Log: the dice, each die face, every named modifier,
    the total, and the target it was measured against. Empty modifiers are left out."""
    breakdown: dict[str, Any] = {
        "dice": dice,
        "rolls": list(rolls),
        "modifiers": [{"label": label, "value": value} for label, value in modifiers if value],
        "total": total,
    }
    if target is not None:
        breakdown["target"] = target
        breakdown["target_label"] = target_label
    if note:
        breakdown["note"] = note
    return breakdown


def breakdown_text(breakdown: Mapping[str, Any] | None) -> str:
    """The Log text for a stored roll breakdown: `1d20 8 + 1 Stab + 1 Dexterity = 10 vs
    difficulty 10`. Empty when there is no breakdown, so older events render as they did."""
    if not breakdown:
        return ""
    dice = str(breakdown.get("dice") or "")
    rolls = list(breakdown.get("rolls") or [])
    nonzero = [
        (str(modifier.get("label") or "modifier"), int(modifier.get("value", 0)))
        for modifier in breakdown.get("modifiers") or []
        if int(modifier.get("value", 0))
    ]
    total = int(breakdown.get("total", 0))
    if dice:
        if len(rolls) == 1:
            parts = [f"{dice} {rolls[0]}"]
        elif rolls:
            parts = [f"{dice} [{', '.join(str(value) for value in rolls)}]"]
        else:
            parts = [dice]
        note = str(breakdown.get("note") or "")
        if note:
            parts.append(f"({note})")
        parts.extend(f"{value:+d} {label}" for label, value in nonzero)
        text = f"{' '.join(parts)} = {total}"
    elif nonzero:
        # A breakdown with no dice is a flat bonus such as Shock. Lead with its first part so it
        # reads as "Shock 2 +1 Dexterity = 3" rather than "+2 Shock +1 Dexterity = 3".
        first_label, first_value = nonzero[0]
        parts = [f"{first_label} {first_value}"]
        parts.extend(f"{value:+d} {label}" for label, value in nonzero[1:])
        text = " ".join(parts)
        if len(nonzero) > 1:
            text += f" = {total}"
    else:
        text = str(total)
    target = breakdown.get("target")
    if target is not None:
        text += f" vs {breakdown.get('target_label') or 'target'} {target}"
    return text


def record(db: Session, campaign_id: int, event: GameEvent) -> int:
    """Append an event to the campaign's log and return its id."""
    newest = db.exec(select(func.max(Event.seq)).where(Event.campaign_id == campaign_id)).one()
    row = Event(
        campaign_id=campaign_id,
        seq=(newest or 0) + 1,
        channel=event.channel.value,
        kind=event.kind,
        payload=json.dumps(asdict(event)),
    )
    db.add(row)
    db.flush()
    if row.id is None:
        raise RuntimeError("the event was not assigned an id")
    return row.id


@cache
def _payload_fields(cls: type[GameEvent]) -> frozenset[str]:
    """The payload fields an event class has today. Cached because every fold decodes many."""
    return frozenset(f.name for f in fields(cls))


@lru_cache(maxsize=2048)
def _decode_event(kind: str, payload: str) -> GameEvent:
    """Decode one stored payload. The result is shared by every fold that reads that row.

    Events are frozen and `apply` never changes them, so one decoded copy can be replayed
    any number of times. A campaign page or a GM turn folds the log dozens of times, and
    parsing the same JSON over and over used to be most of that work.
    """
    cls = EVENT_TYPES[kind]
    known = _payload_fields(cls)
    data = json.loads(payload)
    return cls(**{key: value for key, value in data.items() if key in known})


def decode(row: Event) -> GameEvent:
    """The event a row stores. Payload keys the event no longer has are ignored."""
    return _decode_event(row.kind, row.payload)


@dataclass(frozen=True)
class _StateCacheEntry:
    """One folded state kept for reuse: its state, and where in the log it stops."""

    packed: bytes
    count: int
    last_id: int
    last_seq: int


# A fold replays the whole log, and a turn folds it many times. The newest fold of each
# campaign view is kept here; a later load unpacks it and applies only the events appended
# since. Entries are per process, like the turn jobs: a deployment with several worker
# processes simply folds once per process, and every write invalidates the matching entries
# in the process that made it.
_STATE_CACHE_LIMIT = 8
# The engine is part of the key: campaign ids restart at 1 in every test database, and two
# servers in one process must not share a fold.
_STATE_CACHE: OrderedDict[tuple[Engine, int, int | None], _StateCacheEntry] = OrderedDict()
_STATE_CACHE_LOCK = threading.Lock()


def _cached_fold(engine: Engine, campaign_id: int, before: int | None) -> _StateCacheEntry | None:
    key = (engine, campaign_id, before)
    with _STATE_CACHE_LOCK:
        entry = _STATE_CACHE.get(key)
        if entry is not None:
            _STATE_CACHE.move_to_end(key)
        return entry


def _store_fold(
    engine: Engine,
    campaign_id: int,
    before: int | None,
    state: CampaignState,
    count: int,
    last_id: int,
    last_seq: int,
) -> None:
    packed = pickle.dumps(state, protocol=pickle.HIGHEST_PROTOCOL)
    key = (engine, campaign_id, before)
    with _STATE_CACHE_LOCK:
        _STATE_CACHE[key] = _StateCacheEntry(packed, count, last_id, last_seq)
        _STATE_CACHE.move_to_end(key)
        while len(_STATE_CACHE) > _STATE_CACHE_LIMIT:
            _STATE_CACHE.popitem(last=False)


def invalidate_state_cache(campaign_id: int | None = None, engine: Engine | None = None) -> None:
    """Forget folded states after the log changed in a way a plain append cannot describe,
    such as a rollback. Without a campaign id, every campaign in `engine` is forgotten, or
    every campaign at all, which tests use to isolate each other."""
    with _STATE_CACHE_LOCK:
        if campaign_id is None:
            if engine is None:
                _STATE_CACHE.clear()
                return
            for key in [key for key in _STATE_CACHE if key[0] is engine]:
                del _STATE_CACHE[key]
            return
        for key in [
            key
            for key in _STATE_CACHE
            if key[1] == campaign_id and (engine is None or key[0] is engine)
        ]:
            del _STATE_CACHE[key]


def _log_bounds(db: Session, campaign_id: int, before: int | None) -> tuple[int, int, int]:
    """The number of events, the newest event id, and the newest seq in the view."""
    statement = select(func.count(Event.id), func.max(Event.id), func.max(Event.seq)).where(
        Event.campaign_id == campaign_id
    )
    if before is not None:
        statement = statement.where(Event.id < before)
    count, last_id, last_seq = db.exec(statement).one()
    return int(count or 0), int(last_id or 0), int(last_seq or 0)


def _apply_rows(state: CampaignState, rows: Sequence[Event]) -> None:
    for row in rows:
        event = decode(row)
        event.apply(state, row.id or 0)
        stored = getattr(event, "ref", "")
        name = getattr(event, "name", "")
        if stored and name and isinstance(name, str) and event.kind in refs.CREATION_KINDS:
            # A creation payload's handle is what the entity keeps from then on, so replay never
            # derives a different one from a name that may since have changed.
            state.stored_refs.setdefault(name_key(name), stored)
        if state.turn is not None and not isinstance(event, TurnFailed):
            state.turn.failed = None


def load_state(db: Session, campaign_id: int, before: int | None = None) -> CampaignState:
    """Fold the campaign's log into its state. With `before`, only the events before that id.

    The newest fold of each campaign view is cached, so a load after the turn made more
    events unpacks that state and applies only the new rows. Rollbacks call
    `invalidate_state_cache`, since a deleted row is not an append."""
    # The owner is configuration rather than part of the log, but a character with no recorded
    # player belongs to it, so the fold needs it once.
    owner_id = db.exec(select(Campaign.owner_id).where(Campaign.id == campaign_id)).one_or_none()
    engine = db.get_bind()
    count, last_id, last_seq = _log_bounds(db, campaign_id, before)
    cached = _cached_fold(engine, campaign_id, before)
    if cached is not None and cached.count <= count and cached.last_id <= last_id:
        appended_statement = select(Event).where(
            Event.campaign_id == campaign_id, Event.id > cached.last_id
        )
        if before is not None:
            appended_statement = appended_statement.where(Event.id < before)
        appended = list(db.exec(appended_statement.order_by(Event.seq)))
        # A later fold must be the cached one plus whole rows. A count that does not add up, or
        # a seq that went backwards, means rows were removed or replaced, so fold from the start.
        if cached.count + len(appended) == count and all(
            (row.seq or 0) > cached.last_seq for row in appended
        ):
            state = pickle.loads(cached.packed)
            state.owner_id = owner_id
            _apply_rows(state, appended)
            refs.sync(state)
            _resolve_player_names(db, state)
            _store_fold(engine, campaign_id, before, state, count, last_id, last_seq)
            return state
    statement = select(Event).where(Event.campaign_id == campaign_id)
    if before is not None:
        statement = statement.where(Event.id < before)
    state = CampaignState(owner_id=owner_id)
    rows = list(db.exec(statement.order_by(Event.seq)))
    _apply_rows(state, rows)
    refs.sync(state)
    _resolve_player_names(db, state)
    _store_fold(engine, campaign_id, before, state, count, last_id, last_seq)
    return state


def _resolve_player_names(db: Session, state: CampaignState) -> None:
    """Put each player's current display name into the folded state.

    The log stores only the account id. A character with no player id belongs to the campaign
    owner unless it was deliberately unclaimed, which keeps logs recorded before sharing worked
    exactly as they did."""
    player_ids: set[int] = set()
    if state.owner_id is not None:
        player_ids.add(state.owner_id)
    for character in state.characters.values():
        if character.player_id is not None:
            player_ids.add(character.player_id)
    if state.turn is not None and state.turn.player_id is not None:
        player_ids.add(state.turn.player_id)
    names: dict[int, str] = {}
    if player_ids:
        rows = db.exec(select(User.id, User.display_name).where(User.id.in_(player_ids))).all()
        names = {
            int(user_id): public_name_for(int(user_id), display_name)
            for user_id, display_name in rows
            if user_id is not None
        }
    for character in state.characters.values():
        if character.unclaimed:
            character.player_name = ""
            continue
        player_id = character.player_id if character.player_id is not None else state.owner_id
        character.player_name = names.get(player_id, "") if player_id is not None else ""
    if state.turn is not None:
        player_id = state.turn.player_id
        state.turn.player_name = names.get(player_id, "") if player_id is not None else ""


def events_since(
    db: Session, campaign_id: int, after: int = 0, channel: Channel | None = None
) -> list[Event]:
    statement = select(Event).where(Event.campaign_id == campaign_id, Event.id > after)
    if channel is not None:
        statement = statement.where(Event.channel == channel.value)
    return list(db.exec(statement.order_by(Event.seq)))


def events_before(
    db: Session,
    campaign_id: int,
    before: int,
    limit: int,
    channel: Channel | None = None,
) -> list[Event]:
    """The newest `limit` events recorded before event id `before`, oldest first. With more
    rows than the limit, the older ones are left out."""
    statement = select(Event).where(Event.campaign_id == campaign_id, Event.id < before)
    if channel is not None:
        statement = statement.where(Event.channel == channel.value)
    rows = db.exec(statement.order_by(Event.seq.desc()).limit(limit))
    return list(reversed(list(rows)))


def last_event_id(db: Session, campaign_id: int) -> int:
    """The id of the campaign's newest event, or 0 when it has none."""
    newest = db.exec(select(func.max(Event.id)).where(Event.campaign_id == campaign_id)).one()
    return newest or 0


def truncate(db: Session, campaign_id: int, after: int) -> None:
    """Remove the campaign's events after `after`."""
    db.exec(delete(Event).where(Event.campaign_id == campaign_id, Event.id > after))
    invalidate_state_cache(campaign_id, db.get_bind())


def _open_turn(state: CampaignState) -> Turn:
    if state.turn is None:
        raise RuntimeError("the log has a turn event with no turn open")
    return state.turn


def _parts(items: list[dict[str, str]]) -> list[ContextPart]:
    return [ContextPart(**item) for item in items]


@dataclass(frozen=True)
class RollMade(GameEvent):
    """A generic record of a roll whose outcome a feature or a rule set's module already knows."""

    kind: ClassVar[str] = "roll.made"

    name: str
    roll: str
    total: int
    cause: str = ""

    def render(self) -> str:
        return f"{self.name} rolls {self.roll}: {self.total} ({self.cause})."


@dataclass(frozen=True)
class CharacterRenamed(GameEvent):
    """A character's display name changed. The handle did not, so every tool call the GM already
    made still names the same character."""

    kind: ClassVar[str] = "character.renamed"

    ref: str
    before: str
    after: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.rename(self.before, self.after, self.ref)

    def render(self) -> str:
        return f"{self.before} is now called {self.after}."


@dataclass(frozen=True)
class LocationRenamed(GameEvent):
    """A place's display name changed. The handle did not."""

    kind: ClassVar[str] = "location.renamed"

    ref: str
    before: str
    after: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.rename(self.before, self.after, self.ref)

    def render(self) -> str:
        return f"{self.before} is now called {self.after}."


@dataclass(frozen=True)
class StatChanged(GameEvent):
    """A generic change to one of a character's current stat scores. `before` and `after` are the
    current values, not the maximums."""

    kind: ClassVar[str] = "character.stat_changed"
    hidden: ClassVar[bool] = True

    name: str
    stat: str
    before: int
    after: int
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.harm[self.stat] = max(0, character.stats.get(self.stat, 0) - self.after)

    def render(self) -> str:
        return f"{self.name}'s {_stat_label(self.stat)} changes from {self.before} to {self.after}."


@dataclass(frozen=True)
class ResourceChanged(GameEvent):
    """A generic change to a feature count or a counter, such as silver, a charge, or Experience."""

    kind: ClassVar[str] = "character.resource_changed"
    hidden: ClassVar[bool] = True

    name: str
    resource: str
    before: int
    after: int
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        if self.resource in character.counters:
            character.counters[self.resource] = self.after
        else:
            character.features[self.resource] = max(0, self.after)

    def render(self) -> str:
        return f"{self.name}'s {self.resource} changes from {self.before} to {self.after}."


@dataclass(frozen=True)
class ConditionChanged(GameEvent):
    """A generic condition change for a rule-set module or a feature that already decided the
    outcome. Stored conditions are added or removed directly."""

    kind: ClassVar[str] = "character.condition_changed"
    hidden: ClassVar[bool] = True

    name: str
    condition: str
    active: bool
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        if self.active:
            if self.condition not in character.conditions:
                character.conditions.append(self.condition)
        elif self.condition in character.conditions:
            character.conditions.remove(self.condition)

    def render(self) -> str:
        state = "gains" if self.active else "loses"
        return f"{self.name} {state} the {self.condition} condition ({self.cause})."


@dataclass(frozen=True)
class LocationAdded(GameEvent):
    kind: ClassVar[str] = "location.added"
    hidden: ClassVar[bool] = True

    name: str
    description: str
    discovered: bool = False
    x: float | None = None
    y: float | None = None
    parent: str | None = None
    icon: str | None = None
    # What the player sees of the place, written without secrets. None when it was never written.
    summary: str | None = None
    # The ids of rules attached to the place. Their text reaches the GM while the player is here.
    rules: list[str] = field(default_factory=list)
    # Authored overland routes from this place, by destination location id.
    routes: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The world's id for this place. Authored route keys use it. None for older campaigns and
    # for places the GM invented.
    location_id: str | None = None
    # The people most of this place's folk belong to, or "mixed", or None when not recorded.
    majority_species: str | None = None
    # The site type this place was generated from, or None for an ordinary place.
    site_type: str | None = None
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.places[name_key(self.name)] = Place(
            self.name,
            self.description,
            self.discovered,
            _position(self.x, self.y),
            self.parent,
            icon=self.icon,
            summary=self.summary,
            rules=tuple(self.rules),
            routes={key: dict(route) for key, route in self.routes.items()},
            location_id=self.location_id,
            majority_species=self.majority_species,
            site_type=self.site_type,
            ref=self.ref,
        )

    def render(self) -> str:
        return f"New location: {self.name}."


@dataclass(frozen=True)
class SiteSearched(GameEvent):
    """A zone of a typed site searched, with the loot the search produced and the site's danger
    after it. It is hidden; the move and the item events are the visible record."""

    kind: ClassVar[str] = "site.searched"
    hidden: ClassVar[bool] = True

    site: str
    zone: str
    character: str
    total: int
    danger: int
    searched_zones: list[str] = field(default_factory=list)
    found: list[dict[str, Any]] = field(default_factory=list)

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.site)
        place = state.places.get(key)
        if place is None:
            return
        state.places[key] = replace(
            place,
            site_danger=self.danger,
            searched_zones=tuple(self.searched_zones),
        )

    def render(self) -> str:
        return f"{self.character} searches the {self.zone} at {self.site}."


@dataclass(frozen=True)
class RegionAdded(GameEvent):
    """An area of ground on the world map. The GM can add one the world's data lacks. Unless it is
    forced, the ground already there is cut away, so regions do not overlap; it is drawn on the
    player's map once it is discovered or a discovered place lies inside it."""

    kind: ClassVar[str] = "region.added"
    hidden: ClassVar[bool] = True

    name: str
    terrain: str
    points: list[list[float]]
    discovered: bool = False
    color: str | None = None
    pattern: str | None = None
    ink: str | None = None
    label: str | None = None
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.regions[name_key(self.name)] = Region(
            self.name,
            self.terrain,
            tuple((x, y) for x, y in self.points),
            discovered=self.discovered,
            color=self.color,
            pattern=self.pattern,
            ink=self.ink,
            label=self.label,
            ref=self.ref,
        )

    def render(self) -> str:
        return f"New region: {self.name}."


@dataclass(frozen=True)
class RegionUpdated(GameEvent):
    """A region's ground, outline, discovery, or look after an update. The service resolves every
    field, so apply replaces them all; None keeps the terrain kind's own colour or texture."""

    kind: ClassVar[str] = "region.updated"
    hidden: ClassVar[bool] = True

    name: str
    terrain: str
    points: list[list[float]]
    discovered: bool
    color: str | None = None
    pattern: str | None = None
    ink: str | None = None
    label: str | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        previous = state.regions.get(name_key(self.name))
        state.regions[name_key(self.name)] = Region(
            self.name,
            self.terrain,
            tuple((x, y) for x, y in self.points),
            discovered=self.discovered,
            color=self.color,
            pattern=self.pattern,
            ink=self.ink,
            label=self.label,
            ref=getattr(previous, "ref", ""),
        )

    def render(self) -> str:
        return f"Region updated: {self.name}."


@dataclass(frozen=True)
class RoadAdded(GameEvent):
    """A road on the world map. The GM lays one when the story establishes a highway, street, or
    track between places; it is drawn once it is discovered or a discovered place stands on it."""

    kind: ClassVar[str] = "road.added"
    hidden: ClassVar[bool] = True

    name: str
    road_kind: str
    points: list[list[float]]
    discovered: bool = False
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.roads[name_key(self.name)] = Road(
            self.name,
            self.road_kind,
            tuple((x, y) for x, y in self.points),
            discovered=self.discovered,
            ref=self.ref,
        )

    def render(self) -> str:
        return f"New road: {self.name}."


@dataclass(frozen=True)
class RoadUpdated(GameEvent):
    """A road's kind, path, or discovery after an update. The service resolves every field, so
    apply replaces them all."""

    kind: ClassVar[str] = "road.updated"
    hidden: ClassVar[bool] = True

    name: str
    road_kind: str
    points: list[list[float]]
    discovered: bool

    def apply(self, state: CampaignState, event_id: int) -> None:
        previous = state.roads.get(name_key(self.name))
        state.roads[name_key(self.name)] = Road(
            self.name,
            self.road_kind,
            tuple((x, y) for x, y in self.points),
            discovered=self.discovered,
            ref=getattr(previous, "ref", ""),
        )

    def render(self) -> str:
        return f"Road updated: {self.name}."


@dataclass(frozen=True)
class WorldMapStyleChanged(GameEvent):
    """The player's world map changes chart, palette, ambient light, colours, or detail. The
    service resolves every field, so apply sets them all rather than merging them."""

    kind: ClassVar[str] = "map.world_style_changed"
    hidden: ClassVar[bool] = True

    palette: str
    ambient: str
    background_color: str = ""
    line_color: str = ""
    show_clouds: bool = True
    show_contours: bool = True
    # The chart style: "chart", "atlas", or "blueprint". Older events lack it.
    chart: str = "chart"

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.world_map_style = WorldMapStyle(
            chart=self.chart,
            palette=self.palette,
            ambient=self.ambient,
            background_color=self.background_color,
            line_color=self.line_color,
            show_clouds=self.show_clouds,
            show_contours=self.show_contours,
        )

    def render(self) -> str:
        return "World map restyled."


@dataclass(frozen=True)
class PcAdded(GameEvent):
    kind: ClassVar[str] = "pc.added"

    name: str
    location: str | None = None
    pronouns: str | None = None
    stats: dict[str, int] = field(default_factory=dict)
    templates: dict[str, str] = field(default_factory=dict)
    features: dict[str, int] = field(default_factory=dict)
    items: dict[str, int] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    skills: dict[str, int] = field(default_factory=dict)
    attack_shock: dict[str, list[int]] = field(default_factory=dict)
    # Structured feature choices, keyed "feature:pick", made when the character was created.
    feature_choices: dict[str, list[str]] = field(default_factory=dict)
    # Extra modifiers from feature choices, by stat id.
    stat_modifiers: dict[str, int] = field(default_factory=dict)
    # The account that plays the character. Older logs leave this out, and those characters
    # belong to the campaign owner. The account's display name is resolved when the log is
    # folded, never stored in the event.
    player_id: int | None = None
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)] = Character(
            kind=PC_KIND,
            name=self.name,
            location=self.location,
            description="",
            personality="",
            accent="",
            quirks=[],
            pronouns=self.pronouns,
            stats=dict(self.stats),
            templates=dict(self.templates),
            features=dict(self.features),
            template_items=dict(self.items),
            fields=dict(self.fields),
            counters=dict(self.counters),
            skills=dict(self.skills),
            attack_shock={name: list(pair) for name, pair in self.attack_shock.items()},
            feature_choices={key: list(values) for key, values in self.feature_choices.items()},
            stat_modifiers=dict(self.stat_modifiers),
            player_id=self.player_id,
            ref=self.ref,
        )

    def render(self) -> str:
        if self.location is None:
            return f"{self.name} is ready to begin."
        return f"{self.name} begins at {self.location}."


@dataclass(frozen=True)
class CampaignOptionsChosen(GameEvent):
    """The options every character in the campaign shares. They are chosen before the player
    character and may be changed later from the campaign's settings; the newest event holds
    the options in force. They are given to the GM through the state text rather than the chat."""

    kind: ClassVar[str] = "campaign.options"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    options: dict[str, str]

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.options = dict(self.options)


@dataclass(frozen=True)
class ModuleUsed(GameEvent):
    """The GM brought a mini module into play. A one-shot mini module is not offered again.
    This is bookkeeping, not plot progress."""

    kind: ClassVar[str] = "module.used"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    module: str
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.used_modules.add(self.module)


@dataclass(frozen=True)
class MusicCued(GameEvent):
    """The GM chose a background-music mood for the current scene. The cue is presentation, not
    a fact of the world, so it is hidden from the transcript and the Log. `scene` ties it to the
    encounter, place, and day-part it was chosen for."""

    kind: ClassVar[str] = "music.cued"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    mood: str
    source: str = "gm"
    scene: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.music = MusicCue(
            mood=self.mood,
            source=self.source,
            scene=self.scene,
        )


@dataclass(frozen=True)
class CampaignConverted(GameEvent):
    """A campaign made for another major version was converted to this contract. It is visible
    in the Log so the table can see when the rules and tools changed under the story."""

    kind: ClassVar[str] = "campaign.converted"
    channel: ClassVar[Channel] = Channel.LOG

    from_major: int
    to_major: int
    from_version: str = ""
    to_version: str = ""

    def render(self) -> str:
        return (
            f"This campaign was upgraded from Cygnus Loom {self.from_major} to "
            f"Cygnus Loom {self.to_major}. The rules and tools may have changed; the story "
            "continues from here."
        )


@dataclass(frozen=True)
class NpcAdded(GameEvent):
    kind: ClassVar[str] = "npc.added"
    hidden: ClassVar[bool] = True

    name: str
    location: str
    description: str
    personality: str
    accent: str
    quirks: list[str]
    pronouns: str | None = None
    stats: dict[str, int] = field(default_factory=dict)
    templates: dict[str, str] = field(default_factory=dict)
    features: dict[str, int] = field(default_factory=dict)
    items: dict[str, int] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    armor: int = 0
    attacks: dict[str, str] = field(default_factory=dict)
    attack_flags: dict[str, list[str]] = field(default_factory=dict)
    attack_shock: dict[str, list[int]] = field(default_factory=dict)
    attack_reach: dict[str, int] = field(default_factory=dict)
    attack_ranges: dict[str, dict[str, int | None]] = field(default_factory=dict)
    attacks_per_action: int = 0
    creature: str = ""
    large_group: bool = False
    story_only: bool = False
    # A named NPC the story treats as important: at 0 HP it is mortally wounded, not dead.
    important: bool = False
    # The rule set's HP tier the NPC was given instead of a statblock, such as "serious".
    hp_tier: str = ""
    rules: list[str] = field(default_factory=list)
    skills: dict[str, int] = field(default_factory=dict)
    feature_choices: dict[str, list[str]] = field(default_factory=dict)
    stat_modifiers: dict[str, int] = field(default_factory=dict)
    # The NPC's people, in the singular as in "Dwarf". Empty when not recorded.
    species: str = ""
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        npc = Character(
            kind=NPC_KIND,
            name=self.name,
            location=self.location,
            description=self.description,
            personality=self.personality,
            accent=self.accent,
            quirks=list(self.quirks),
            pronouns=self.pronouns,
            species=self.species,
            stats=dict(self.stats),
            templates=dict(self.templates),
            features=dict(self.features),
            template_items=dict(self.items),
            fields=dict(self.fields),
            counters=dict(self.counters),
            armor=self.armor,
            attacks=dict(self.attacks),
            attack_flags={name: list(flags) for name, flags in self.attack_flags.items()},
            attack_shock={name: list(pair) for name, pair in self.attack_shock.items()},
            attack_reach=dict(self.attack_reach),
            attack_ranges={name: dict(bands) for name, bands in self.attack_ranges.items()},
            attacks_per_action=self.attacks_per_action,
            creature=self.creature,
            large_group=self.large_group,
            story_only=self.story_only,
            important=self.important,
            hp_tier=self.hp_tier,
            rules=list(self.rules),
            skills=dict(self.skills),
            feature_choices={key: list(values) for key, values in self.feature_choices.items()},
            stat_modifiers=dict(self.stat_modifiers),
            ref=self.ref,
        )
        state.characters[name_key(self.name)] = npc
        pc = _player_present(state)
        if pc is not None and pc.location == npc.location:
            _remember_npc(state, npc)

    def render(self) -> str:
        return f"New character: {self.name}, at {self.location}."


@dataclass(frozen=True)
class NpcStatted(GameEvent):
    """A story-only NPC is given its stats. The values are the resolved ones."""

    kind: ClassVar[str] = "npc.statted"
    hidden: ClassVar[bool] = True

    name: str
    stats: dict[str, int]
    templates: dict[str, str]
    features: dict[str, int]
    items: dict[str, int] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)
    armor: int = 0
    attacks: dict[str, str] = field(default_factory=dict)
    attack_flags: dict[str, list[str]] = field(default_factory=dict)
    attack_shock: dict[str, list[int]] = field(default_factory=dict)
    attack_reach: dict[str, int] = field(default_factory=dict)
    attack_ranges: dict[str, dict[str, int | None]] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    skills: dict[str, int] = field(default_factory=dict)
    feature_choices: dict[str, list[str]] = field(default_factory=dict)
    stat_modifiers: dict[str, int] = field(default_factory=dict)

    def apply(self, state: CampaignState, event_id: int) -> None:
        npc = state.characters[name_key(self.name)]
        npc.stats = dict(self.stats)
        npc.templates = dict(self.templates)
        npc.features = dict(self.features)
        npc.template_items = dict(self.items)
        npc.fields = dict(self.fields)
        npc.counters = dict(self.counters)
        npc.armor = self.armor
        npc.attacks = dict(self.attacks)
        npc.attack_flags = {name: list(flags) for name, flags in self.attack_flags.items()}
        npc.attack_shock = {name: list(pair) for name, pair in self.attack_shock.items()}
        npc.attack_reach = dict(self.attack_reach)
        npc.attack_ranges = {name: dict(bands) for name, bands in self.attack_ranges.items()}
        npc.skills = dict(self.skills)
        npc.feature_choices = {key: list(values) for key, values in self.feature_choices.items()}
        npc.stat_modifiers = dict(self.stat_modifiers)
        npc.story_only = False
        # Resolved stats replace any tier the NPC was given before it had a sheet.
        npc.hp_tier = ""

    def render(self) -> str:
        return f"Character given stats: {self.name}."


@dataclass(frozen=True)
class NpcArmed(GameEvent):
    """An NPC's attacks or armor change without touching the rest of their sheet, such as when
    they pick up a weapon before a fight. An attack list given here replaces the old one; a
    missing list leaves the attacks as they are."""

    kind: ClassVar[str] = "npc.armed"
    hidden: ClassVar[bool] = True

    name: str
    attacks: dict[str, str] | None = None
    attack_flags: dict[str, list[str]] = field(default_factory=dict)
    attack_shock: dict[str, list[int]] = field(default_factory=dict)
    attack_reach: dict[str, int] = field(default_factory=dict)
    attack_ranges: dict[str, dict[str, int | None]] = field(default_factory=dict)
    armor: int | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        npc = state.characters[name_key(self.name)]
        if self.attacks is not None:
            npc.attacks = dict(self.attacks)
            npc.attack_flags = {name: list(flags) for name, flags in self.attack_flags.items()}
            npc.attack_shock = {name: list(pair) for name, pair in self.attack_shock.items()}
            npc.attack_reach = dict(self.attack_reach)
            npc.attack_ranges = {name: dict(bands) for name, bands in self.attack_ranges.items()}
        if self.armor is not None:
            npc.armor = self.armor

    def render(self) -> str:
        return f"Character's weapons or armor change: {self.name}."


@dataclass(frozen=True)
class NpcTierSet(GameEvent):
    """A statblock-less NPC is given the rule set's hit points for its role, such as a
    companion who fights rather than a bystander. The tier is remembered so the engine knows
    the hit points were chosen rather than left at the placeholder."""

    kind: ClassVar[str] = "npc.tier_set"

    name: str
    tier: str
    stat: str
    before: int
    after: int
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        npc = state.characters[name_key(self.name)]
        npc.stats[self.stat] = self.after
        npc.hp_tier = self.tier

    def render(self) -> str:
        text = (
            f"{self.name}'s {_stat_label(self.stat)} goes from {self.before} to "
            f"{self.after} (the {self.tier} tier)"
        )
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class HirelingAdded(GameEvent):
    """A hireling joins a party member's company. It has the player character's sheet shape and
    is controlled by the player, paid `wage` a day from its employer's currency."""

    kind: ClassVar[str] = "hireling.added"

    name: str
    employer: str
    wage: int
    # A hireling made during party setup has no location yet; they join the employer where the
    # opening places the party.
    location: str | None
    description: str
    personality: str
    accent: str
    quirks: list[str]
    pronouns: str | None = None
    stats: dict[str, int] = field(default_factory=dict)
    templates: dict[str, str] = field(default_factory=dict)
    features: dict[str, int] = field(default_factory=dict)
    items: dict[str, int] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)
    skills: dict[str, int] = field(default_factory=dict)
    attack_shock: dict[str, list[int]] = field(default_factory=dict)
    # Generated the way an NPC's are. The hireling's passive defense starts from these.
    counters: dict[str, int] = field(default_factory=dict)
    armor: int = 0
    feature_choices: dict[str, list[str]] = field(default_factory=dict)
    stat_modifiers: dict[str, int] = field(default_factory=dict)
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)] = Character(
            kind=PC_KIND,
            name=self.name,
            location=self.location,
            description=self.description,
            personality=self.personality,
            accent=self.accent,
            quirks=list(self.quirks),
            pronouns=self.pronouns,
            stats=dict(self.stats),
            templates=dict(self.templates),
            features=dict(self.features),
            template_items=dict(self.items),
            fields=dict(self.fields),
            counters=dict(self.counters),
            armor=self.armor,
            skills=dict(self.skills),
            attack_shock={name: list(pair) for name, pair in self.attack_shock.items()},
            feature_choices={key: list(values) for key, values in self.feature_choices.items()},
            stat_modifiers=dict(self.stat_modifiers),
            hireling=True,
            employer=self.employer,
            wage=self.wage,
            ref=self.ref,
        )

    def render(self) -> str:
        if self.location is None:
            return f"{self.name} joins {self.employer}'s company as a hireling."
        return f"{self.name} joins {self.employer}'s company as a hireling, at {self.location}."


@dataclass(frozen=True)
class NpcHired(GameEvent):
    """An NPC already in the story joins a player character's company as a hireling. The NPC's
    name, description, personality, accent, quirks, pronouns, and summary stay as they were; its
    sheet is replaced by the character options the GM chose for it."""

    kind: ClassVar[str] = "npc.hired"

    name: str
    employer: str
    wage: int
    location: str
    summary: str = ""
    stats: dict[str, int] = field(default_factory=dict)
    templates: dict[str, str] = field(default_factory=dict)
    features: dict[str, int] = field(default_factory=dict)
    items: dict[str, int] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    skills: dict[str, int] = field(default_factory=dict)
    attack_shock: dict[str, list[int]] = field(default_factory=dict)
    armor: int = 0
    feature_choices: dict[str, list[str]] = field(default_factory=dict)
    stat_modifiers: dict[str, int] = field(default_factory=dict)

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        if self.summary:
            character.summary = self.summary
        character.kind = PC_KIND
        character.hireling = True
        character.employer = self.employer
        character.wage = self.wage
        character.location = self.location
        character.stats = dict(self.stats)
        character.templates = dict(self.templates)
        character.features = dict(self.features)
        character.template_items = dict(self.items)
        character.fields = dict(self.fields)
        character.counters = dict(self.counters)
        character.skills = dict(self.skills)
        character.attack_shock = {name: list(pair) for name, pair in self.attack_shock.items()}
        character.feature_choices = {
            key: list(values) for key, values in self.feature_choices.items()
        }
        character.stat_modifiers = dict(self.stat_modifiers)
        character.armor = self.armor
        # A hireling fights from its character sheet, not an NPC statblock.
        character.attacks = {}
        character.attack_flags = {}
        character.creature = ""
        character.story_only = False
        character.important = False
        character.large_group = False
        # The old NPC's defense is replaced by the sheet's armor when the hireling is created.
        character.defense_tracked = False
        character.equipped_armor = ""
        character.equipped_armor_value = 0
        character.equipped_shield = ""
        character.equipped_shield_value = 0
        character.shield_bonus = 0
        character.innate_defense = 0
        character.defense_adjustment = 0

    def render(self) -> str:
        return f"{self.name} joins {self.employer}'s company as a hireling."


@dataclass(frozen=True)
class HirelingWageChanged(GameEvent):
    """A hireling's daily wage changes, such as when employer and hireling agree to new terms.
    A wage of 0 means the hireling serves without pay."""

    kind: ClassVar[str] = "hireling.wage_changed"

    name: str
    wage: int

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].wage = self.wage

    def render(self) -> str:
        if self.wage == 0:
            return f"{self.name} now serves without pay."
        return f"{self.name}'s wage is now {self.wage} a day."


@dataclass(frozen=True)
class HirelingDismissed(GameEvent):
    """A hireling leaves its employer's company and becomes an ordinary NPC where it stands."""

    kind: ClassVar[str] = "hireling.dismissed"

    name: str
    cause: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.kind = NPC_KIND
        character.hireling = False
        character.employer = ""
        character.wage = 0
        # The player knew the hireling while they were in the company.
        _remember_npc(state, character)

    def render(self) -> str:
        return f"{self.name} leaves the company: {self.cause}."


@dataclass(frozen=True)
class HirelingPromoted(GameEvent):
    """A hireling takes over as the player character after the old one died. It keeps its sheet
    and gear and stops being paid by its employer. The account that played the old character
    plays the promoted one."""

    kind: ClassVar[str] = "hireling.promoted"

    name: str
    employer: str
    player_id: int | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.hireling = False
        character.employer = ""
        character.wage = 0
        character.player_id = self.player_id

    def render(self) -> str:
        return (
            f"{self.name} takes up the player character's part, leaving {self.employer}'s company."
        )


@dataclass(frozen=True)
class PcUnclaimed(GameEvent):
    """A player left the campaign and their character stays in the story. The character has no
    player; any player at the table may act for them and the GM keeps them in the party."""

    kind: ClassVar[str] = "pc.unclaimed"

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.player_id = None
        character.player_name = ""
        character.unclaimed = True

    def render(self) -> str:
        return f"{self.name} has no player; the table shares the part."


@dataclass(frozen=True)
class HirelingUnpaid(GameEvent):
    """The employer could not pay a hireling's wage for the day. The GM decides what the hireling
    does about it."""

    kind: ClassVar[str] = "hireling.unpaid"

    name: str
    employer: str
    wage: int
    currency: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        pass

    def render(self) -> str:
        return (
            f"{self.employer} cannot pay {self.name}'s wage of {self.wage} {self.currency}. "
            "The GM decides whether the hireling stays."
        )


@dataclass(frozen=True)
class ActorMoved(GameEvent):
    kind: ClassVar[str] = "actor.moved"

    name: str
    location: str | None
    # The player's Log shows their own move. Another character's move is left to the narration,
    # so the Log does not reveal where someone went when the player was not there.
    quiet: bool

    def apply(self, state: CampaignState, event_id: int) -> None:
        actor = state.characters[name_key(self.name)]
        actor.location = self.location
        place = state.places.get(name_key(self.location)) if self.location else None
        if place is not None:
            state.places[name_key(place.name)] = replace(place, visited_day=state.clock.day)
        pc = _player_present(state)
        if pc is None or self.location is None:
            return
        if actor.kind == PC_KIND:
            # Coming into a place shows the player who is there. Hirelings travel with the
            # player character, who is the one whose sight matters.
            if actor.hireling:
                return
            for npc in state.characters.values():
                if npc.kind == NPC_KIND and npc.location == self.location:
                    _remember_npc(state, npc)
        elif actor.kind == NPC_KIND and actor.location == pc.location:
            # An NPC coming to the player's place is seen at once.
            _remember_npc(state, actor)

    def render(self) -> str | None:
        if self.quiet:
            return None
        if self.location is None:
            return f"{self.name} went into the wind."
        return f"{self.name} moved to {self.location}."


@dataclass(frozen=True)
class NoteAdded(GameEvent):
    kind: ClassVar[str] = "note.added"
    hidden: ClassVar[bool] = True

    text: str
    # The name of the place or character the note is about, or None for the whole campaign.
    subject: str | None = None
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        subject = CAMPAIGN_WIDE if self.subject is None else self.subject
        state.notes.append(Note(id=event_id, subject=subject, text=self.text, ref=self.ref))

    def render(self) -> str:
        if self.subject is None:
            return f"Note: {self.text}"
        return f"Note about {self.subject}: {self.text}"


@dataclass(frozen=True)
class SettingRecorded(GameEvent):
    """One fact about the world the GM invented, keyed by topic. Recording a topic again replaces
    the old fact, so the GM can revise the setting as play makes it concrete."""

    kind: ClassVar[str] = "setting.recorded"
    hidden: ClassVar[bool] = True

    topic: str
    detail: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.settings[self.topic] = self.detail

    def render(self) -> str:
        return f"Setting, {self.topic}: {self.detail}"


@dataclass(frozen=True)
class WorldDescribed(GameEvent):
    """The player-facing overview of the world, written by the GM without secrets."""

    kind: ClassVar[str] = "world.described"
    hidden: ClassVar[bool] = True

    description: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.world_description = self.description

    def render(self) -> str:
        return "World overview written."


@dataclass(frozen=True)
class LocationUpdated(GameEvent):
    """A location's details after an update. The position is the resolved one, and None if the
    place has none. Discovery is not changed here; `LocationDiscovered` does that."""

    kind: ClassVar[str] = "location.updated"
    hidden: ClassVar[bool] = True

    name: str
    description: str
    x: float | None = None
    y: float | None = None
    icon: str | None = None
    # Old events have no icon or summary fields, so only a change touches them.
    icon_changed: bool = False
    summary: str | None = None
    summary_changed: bool = False
    # Old events have no majority species fields, so only a change touches them.
    majority_species: str | None = None
    majority_species_changed: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.name)
        before = state.places[key]
        state.places[key] = replace(
            before,
            name=self.name,
            description=self.description,
            position=_position(self.x, self.y),
            icon=self.icon if self.icon_changed else before.icon,
            summary=self.summary if self.summary_changed else before.summary,
            majority_species=(
                self.majority_species if self.majority_species_changed else before.majority_species
            ),
            fight_day=None if self.description != before.description else before.fight_day,
        )

    def render(self) -> str:
        return f"Location updated: {self.name}."


@dataclass(frozen=True)
class LocationDiscovered(GameEvent):
    kind: ClassVar[str] = "location.discovered"

    name: str
    summary: str | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.name)
        before = state.places[key]
        # A place created with a player-facing summary keeps it when the move discovers it.
        state.places[key] = replace(
            before,
            discovered=True,
            summary=before.summary if self.summary is None else self.summary,
        )

    def render(self) -> str:
        return f"Discovered: {self.name}."


@dataclass(frozen=True)
class LocationLost(GameEvent):
    """A place overrun by the horde or another disaster. It stays in the record, drawn as lost
    behind the party, and no longer sets the world map's reach."""

    kind: ClassVar[str] = "location.lost"

    name: str
    cause: str = ""
    day: int | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.name)
        before = state.places[key]
        state.places[key] = replace(
            before, lost_day=self.day if self.day is not None else state.clock.day
        )

    def render(self) -> str:
        cause = self.cause.rstrip(". ") if self.cause else ""
        return f"{self.name} is lost" + (f": {cause}." if cause else ".")


@dataclass(frozen=True)
class LocationSummarized(GameEvent):
    """A new player-facing summary for a place that is already discovered."""

    kind: ClassVar[str] = "location.summarized"
    hidden: ClassVar[bool] = True

    name: str
    summary: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.name)
        state.places[key] = replace(state.places[key], summary=self.summary)

    def render(self) -> str:
        return f"Summary updated: {self.name}."


@dataclass(frozen=True)
class LocationRemoved(GameEvent):
    kind: ClassVar[str] = "location.removed"
    hidden: ClassVar[bool] = True

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        del state.places[name_key(self.name)]

    def render(self) -> str:
        return f"Location removed: {self.name}."


@dataclass(frozen=True)
class CharacterSummarized(GameEvent):
    """The short player-facing summary of what the player knows of a character. It is separate
    from the GM's private description, so the player reads only what the GM chose to show."""

    kind: ClassVar[str] = "character.summarized"
    hidden: ClassVar[bool] = True

    name: str
    summary: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].summary = self.summary

    def render(self) -> str:
        return f"Character summary updated: {self.name}."


@dataclass(frozen=True)
class CharacterFieldSet(GameEvent):
    """A character's ruleset field changed, such as an Academia Arcana student's College. An
    empty value clears the field."""

    kind: ClassVar[str] = "character.field_set"

    name: str
    field: str
    label: str
    value: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        # An earlier build let the GM record pronouns as a forced field. The sheet then drew
        # the new value as an identity chip while the name line kept the old one, so older
        # logs fold a pronoun field into the character's own pronouns rather than the fields.
        # BACKWARDS-COMPATIBILITY: 5
        if _names_pronouns(self.field, self.label):
            _set_pronouns(state, character, self.value)
            return
        if self.value:
            character.fields[self.field] = self.value
        else:
            character.fields.pop(self.field, None)

    def render(self) -> str:
        if _names_pronouns(self.field, self.label):
            if not self.value:
                return f"{self.name}'s pronouns are cleared."
            return f"{self.name}'s pronouns are now {self.value}."
        if not self.value:
            return f"{self.name}'s {self.label} is cleared."
        return f"{self.name}'s {self.label} is now {self.value}."


@dataclass(frozen=True)
class CharacterPronounsSet(GameEvent):
    """A character's pronouns changed after creation, such as when the player or the GM picks a
    different set. The narration carries any in-story reveal; the character's name line, card,
    and the GM's orientation all read the same stored value."""

    kind: ClassVar[str] = "character.pronouns"
    hidden: ClassVar[bool] = True

    name: str
    pronouns: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        _set_pronouns(state, character, self.pronouns)

    def render(self) -> str:
        if not self.pronouns.strip():
            return f"{self.name}'s pronouns are cleared."
        return f"{self.name}'s pronouns are now {self.pronouns.strip()}."


def _names_pronouns(field_id: str, label: str) -> bool:
    """Whether a character-field event is really about the character's pronouns."""
    return any(value.strip().casefold() == "pronouns" for value in (field_id, label))


def _set_pronouns(state: CampaignState, character: Character, pronouns: str) -> None:
    """Set a character's pronouns everywhere they are read. An NPC the player has met keeps a
    snapshot of what the player knows; its pronouns follow so the Characters page card and the
    sheet never disagree."""
    value = pronouns.strip()
    character.pronouns = value or None
    key = name_key(character.name)
    known = state.known.get(key)
    if known is not None:
        state.known[key] = replace(known, pronouns=character.pronouns)


@dataclass(frozen=True)
class CharacterRespecced(GameEvent):
    """A player rebuilt a character's sheet from scratch under the campaign's respec option. The
    character keeps their name, pronouns, description, flavor details, gear, and place in the
    story; the stats, templates, skills, features, counters, and mechanical fields are replaced.
    Levels, experience, and advancement picks are refunded."""

    kind: ClassVar[str] = "character.respecced"
    hidden: ClassVar[bool] = True

    name: str
    stats: dict[str, int] = field(default_factory=dict)
    templates: dict[str, str] = field(default_factory=dict)
    features: dict[str, int] = field(default_factory=dict)
    items: dict[str, int] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    skills: dict[str, int] = field(default_factory=dict)
    class_levels: dict[str, int] = field(default_factory=dict)
    hit_dice_pools: dict[str, int] = field(default_factory=dict)
    feature_choices: dict[str, list[str]] = field(default_factory=dict)
    stat_modifiers: dict[str, int] = field(default_factory=dict)

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.stats = dict(self.stats)
        character.templates = dict(self.templates)
        character.features = dict(self.features)
        character.template_items = dict(self.items)
        character.fields = dict(self.fields)
        character.counters = dict(self.counters)
        character.skills = dict(self.skills)
        character.class_levels = dict(self.class_levels)
        character.hit_dice_pools = dict(self.hit_dice_pools)
        character.feature_choices = {
            key: list(values) for key, values in self.feature_choices.items()
        }
        character.stat_modifiers = dict(self.stat_modifiers)
        # The refund takes back everything bought with experience or granted by it, and any
        # spell preparation or concentration that belonged to the old class.
        character.advancements_taken = {}
        character.reaction_uses = {}
        for key in (
            "prepared",
            "prepared_by_class",
            "spell_class",
            "always_prepared",
            "land",
            "magic_initiate",
            "free_cast",
            "concentration",
        ):
            character.marks.pop(key, None)

    def render(self) -> str:
        return f"{self.name} begins their training again."


@dataclass(frozen=True)
class NpcUpdated(GameEvent):
    """An NPC's details after an update. The values are the resolved ones, not the changes."""

    kind: ClassVar[str] = "npc.updated"
    hidden: ClassVar[bool] = True

    name: str
    description: str
    personality: str
    accent: str
    quirks: list[str]
    # Old events have no species fields, so only a change touches them.
    species: str = ""
    species_changed: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        npc = state.characters[name_key(self.name)]
        npc.description = self.description
        npc.personality = self.personality
        npc.accent = self.accent
        npc.quirks = list(self.quirks)
        if self.species_changed:
            npc.species = self.species

    def render(self) -> str:
        return f"Character updated: {self.name}."


@dataclass(frozen=True)
class NpcKnown(GameEvent):
    """What the player character knows of an NPC: a snapshot of the details seen when the two met,
    and any relationship or last-known location the story has revealed since."""

    kind: ClassVar[str] = "npc.known"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    name: str
    description: str = ""
    personality: str = ""
    accent: str = ""
    quirks: list[str] = field(default_factory=list)
    pronouns: str | None = None
    relationship: str = ""
    location: str | None = None
    # Older logs have no summary field, so its default keeps them decoding.
    summary: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.known[name_key(self.name)] = KnownNpc(
            name=self.name,
            description=self.description,
            summary=self.summary,
            personality=self.personality,
            accent=self.accent,
            quirks=tuple(self.quirks),
            pronouns=self.pronouns,
            relationship=self.relationship,
            location=self.location,
        )


@dataclass(frozen=True)
class NpcRemoved(GameEvent):
    kind: ClassVar[str] = "npc.removed"
    hidden: ClassVar[bool] = True

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.name)
        del state.characters[key]
        # A removed NPC was only passing through, so the player no longer keeps them in mind.
        state.known.pop(key, None)
        # A leftover token would be read as a prop and block its cell forever.
        for map_key, entry in list(state.maps.items()):
            if key in entry.tokens:
                tokens = dict(entry.tokens)
                tokens.pop(key, None)
                state.maps[map_key] = replace(entry, tokens=tokens)

    def render(self) -> str:
        return f"Character removed: {self.name}."


@dataclass(frozen=True)
class NoteUpdated(GameEvent):
    kind: ClassVar[str] = "note.updated"
    hidden: ClassVar[bool] = True
    id_refs: ClassVar[dict[str, tuple[str, ...]]] = {"note_id": ("note.added",)}

    note_id: int
    text: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.notes = [
            Note(id=note.id, subject=note.subject, text=self.text)
            if note.id == self.note_id
            else note
            for note in state.notes
        ]

    def render(self) -> str:
        return f"Note updated: {self.text}"


@dataclass(frozen=True)
class NoteRemoved(GameEvent):
    kind: ClassVar[str] = "note.removed"
    hidden: ClassVar[bool] = True
    id_refs: ClassVar[dict[str, tuple[str, ...]]] = {"note_id": ("note.added",)}

    note_id: int
    # Kept for the Log, which shows the note that was removed.
    text: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.notes = [note for note in state.notes if note.id != self.note_id]

    def render(self) -> str:
        return f"Note removed: {self.text}"


@dataclass(frozen=True)
class StorylineCreated(GameEvent):
    """A live situation begins, recorded as a storyline. Its name and summary are player-facing;
    the rest is the GM's own record and may hold secrets. A storyline's id is the id of this
    event."""

    kind: ClassVar[str] = "storyline.created"
    hidden: ClassVar[bool] = True

    name: str
    summary: str
    plot: str = ""
    characters: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    objects: list[str] = field(default_factory=list)
    notes: str = ""
    # Focus the new storyline even when another one already has the focus.
    focus: bool = False
    # The dramatic question the situation asks, the forces at work, and what happens if no one
    # interferes.
    # BACKWARDS-COMPATIBILITY: 5 — optional so older records still replay.
    question: str = ""
    forces: list[str] = field(default_factory=list)
    pressure: str = ""
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        first_active = not state.active_storylines()
        state.storylines[event_id] = Storyline(
            id=event_id,
            ref=self.ref,
            name=self.name,
            summary=self.summary,
            plot=self.plot,
            characters=tuple(self.characters),
            locations=tuple(self.locations),
            objects=tuple(self.objects),
            notes=self.notes,
            question=self.question,
            forces=tuple(self.forces),
            pressure=self.pressure,
        )
        if self.focus or first_active:
            state.focus_storyline_id = event_id

    def render(self) -> str:
        return f"Storyline created: {self.name}."


@dataclass(frozen=True)
class StorylineUpdated(GameEvent):
    """A storyline's fields after an update. The values are the resolved ones, not the changes.
    Deactivating the focused storyline leaves no focus; the oldest active one takes over."""

    kind: ClassVar[str] = "storyline.updated"
    hidden: ClassVar[bool] = True
    id_refs: ClassVar[dict[str, tuple[str, ...]]] = {"storyline_id": ("storyline.created",)}

    storyline_id: int
    name: str
    summary: str
    plot: str
    characters: list[str]
    locations: list[str]
    objects: list[str]
    notes: str
    active: bool
    # The resolved situation fields.
    # BACKWARDS-COMPATIBILITY: 5 — optional so older records still replay.
    question: str = ""
    forces: list[str] = field(default_factory=list)
    pressure: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        old = state.storylines.get(self.storyline_id)
        if old is None:
            return
        state.storylines[self.storyline_id] = replace(
            old,
            name=self.name,
            summary=self.summary,
            plot=self.plot,
            characters=tuple(self.characters),
            locations=tuple(self.locations),
            objects=tuple(self.objects),
            notes=self.notes,
            active=self.active,
            question=self.question,
            forces=tuple(self.forces),
            pressure=self.pressure,
        )
        if not self.active and state.focus_storyline_id == self.storyline_id:
            state.focus_storyline_id = None

    def render(self) -> str:
        return f"Storyline updated: {self.name}."


@dataclass(frozen=True)
class StorylineFocused(GameEvent):
    """The storyline the GM is now focused on, as the main plot of the moment."""

    kind: ClassVar[str] = "storyline.focused"
    hidden: ClassVar[bool] = True
    id_refs: ClassVar[dict[str, tuple[str, ...]]] = {"storyline_id": ("storyline.created",)}

    storyline_id: int
    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.focus_storyline_id = self.storyline_id

    def render(self) -> str:
        return f"Storyline focused: {self.name}."


@dataclass(frozen=True)
class StorylineResolved(GameEvent):
    """A storyline's plot concludes. It leaves the active and focused lists but stays in the
    record, with a player-facing closing note, so a later storyline can grow from it."""

    kind: ClassVar[str] = "storyline.resolved"
    hidden: ClassVar[bool] = True
    id_refs: ClassVar[dict[str, tuple[str, ...]]] = {"storyline_id": ("storyline.created",)}

    storyline_id: int
    name: str
    resolution: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        old = state.storylines.get(self.storyline_id)
        if old is None:
            return
        state.storylines[self.storyline_id] = replace(
            old,
            active=False,
            resolved=True,
            resolution=self.resolution,
        )
        if state.focus_storyline_id == self.storyline_id:
            state.focus_storyline_id = None

    def render(self) -> str:
        return f"Storyline resolved: {self.name}."


@dataclass(frozen=True)
class JournalAppended(GameEvent):
    """Text added to the end of the journal. The journal is shown in its own panel, so the Log
    does not repeat it."""

    kind: ClassVar[str] = "journal.appended"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    text: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.journal = normalize_journal(f"{state.journal}\n{self.text}")


@dataclass(frozen=True)
class JournalReplaced(GameEvent):
    """One passage of the journal replaced by another, matched exactly once; an empty new passage
    deletes it."""

    kind: ClassVar[str] = "journal.replaced"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    old_text: str
    new_text: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.journal = normalize_journal(state.journal.replace(self.old_text, self.new_text, 1))


@dataclass(frozen=True)
class JournalStarted(GameEvent):
    """A journal step began. The log it writes from is what was recorded after this event."""

    kind: ClassVar[str] = "journal.started"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.journal_through = event_id


@dataclass(frozen=True)
class NarrationUndone(GameEvent):
    """A turn review set the just-written narration aside and will write the story again.
    The narration itself was not recorded, so this only carries the review's reason, which the
    next narration reads so it does not repeat the fault."""

    kind: ClassVar[str] = "narration.undone"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    reason: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        _open_turn(state).revision = self.reason


@dataclass(frozen=True)
class ToolRan(GameEvent):
    """A rule-set tool finished during a turn. Its messages and context are what the model is
    sent next. `activity` is the Log text for the tool, if it has any."""

    kind: ClassVar[str] = "tool.ran"

    request_id: str
    messages: list[dict[str, Any]]
    context: list[dict[str, str]]
    activity: str | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        turn = _open_turn(state)
        request = turn.queue.pop(0)
        if request.id != self.request_id:
            raise RuntimeError(f"tool {self.request_id!r} ran out of order")
        turn.messages.extend(self.messages)
        turn.context.extend(_parts(self.context))
        turn.prompt = None
        # A roll reported for this request is spent once the call succeeds; a refused call
        # keeps it so the GM's retry does not ask the player to roll again.
        if self.messages:
            content = str(self.messages[-1].get("content", ""))
            try:
                parsed = json.loads(content)
            except (TypeError, ValueError):
                parsed = None
            if not (isinstance(parsed, dict) and "error" in parsed):
                turn.reported_rolls = [
                    entry
                    for entry in turn.reported_rolls
                    if not (
                        entry.get("request_id") and entry.get("request_id") == self.request_id
                    )
                ]

    def render(self) -> str | None:
        return self.activity


@dataclass(frozen=True)
class SpeechQueued(GameEvent):
    """One NPC's dialogue intent, waiting for the speech step. The state step returns at once and
    the engine writes the line while the state step goes on, so the player does not wait a model
    round for each speaker. `replace` rewrites the speaker's waiting line instead of adding one."""

    kind: ClassVar[str] = "speech.queued"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    speaker: str
    profile: str
    intent: str
    replace: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        turn = _open_turn(state)
        entry = {
            "speaker": self.speaker,
            "profile": self.profile,
            "intent": self.intent,
            "replace": self.replace,
        }
        key = name_key(self.speaker)
        for index, queued in enumerate(turn.speech_queue):
            if name_key(str(queued.get("speaker", ""))) == key:
                turn.speech_queue[index] = entry
                return
        turn.speech_queue.append(entry)


@dataclass(frozen=True)
class SpeechWritten(GameEvent):
    """An NPC's line, written by a speech step during a tool run. The narration reads the lines
    in order. An empty `dialogue` is kept in the context only. A `replace` line takes the place of
    the speaker's queued line, if there is one."""

    kind: ClassVar[str] = "speech.written"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    speaker: str
    dialogue: str
    replace: bool
    context: list[dict[str, str]]

    def apply(self, state: CampaignState, event_id: int) -> None:
        turn = _open_turn(state)
        turn.context.extend(_parts(self.context))
        key = name_key(self.speaker)
        turn.speech_queue = [
            queued
            for queued in turn.speech_queue
            if name_key(str(queued.get("speaker", ""))) != key
        ]
        if not self.dialogue:
            return
        line = {"speaker": self.speaker, "dialogue": self.dialogue}
        index = next(
            (
                i
                for i, queued in enumerate(turn.speech)
                if queued["speaker"].casefold() == self.speaker.casefold()
            ),
            None,
        )
        if self.replace and index is not None:
            turn.speech[index] = line
        else:
            turn.speech.append(line)


@dataclass(frozen=True)
class ChatPlayer(GameEvent):
    """The player's message. A message sent while no turn is open starts one; a message sent while
    a turn is open answers its prompt. `speaker` is the character the message speaks for, and
    `player_id` identifies the account at the table that wrote it. Older logs also stored a
    display name; it is ignored, and the current name is resolved from the account."""

    kind: ClassVar[str] = "chat.player"
    channel: ClassVar[Channel] = Channel.TRANSCRIPT

    content: str
    speaker: str | None = None
    player_id: int | None = None
    # A plain turn-ending command is shown in the transcript but must not open a GM reply.
    opens_turn: bool = True

    def apply(self, state: CampaignState, event_id: int) -> None:
        if state.turn is None and self.opens_turn:
            state.turn = Turn(
                opener=event_id,
                text=self.content,
                player_id=self.player_id,
            )

    def render(self) -> str:
        return self.content


@dataclass(frozen=True)
class OpeningStarted(GameEvent):
    """The campaign's opening: the GM's first turn, which begins before the player acts. It is
    recorded with the player character, so the campaign is never left without its opening. A
    replacement character has its own opening, played by the player who made it."""

    kind: ClassVar[str] = "turn.opening"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    player_id: int | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        # The opening starts play: from here on the starting party is fixed.
        state.opened = True
        if state.turn is None:
            state.turn = Turn(
                opener=event_id,
                text="",
                opening=True,
                player_id=self.player_id,
            )


@dataclass(frozen=True)
class ChatGM(GameEvent):
    """The GM's reply. The final reply closes the turn, and the turn's context is what this reply
    was written from. A reply that is not final is an out-of-character reply that the story
    continues after."""

    kind: ClassVar[str] = "chat.gm"
    channel: ClassVar[Channel] = Channel.TRANSCRIPT

    content: str
    model: str
    final: bool = True
    # Thinking models reject a later tool request that leaves this reply's reasoning out.
    reasoning: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        # A correction belongs to the narration it was written for. Once a reply is recorded,
        # a later narration must not be told to fix that stale fault.
        if state.turn is not None:
            state.turn.revision = ""
        if self.final:
            state.turn = None
        else:
            _open_turn(state).ooc = False

    def render(self) -> str:
        return self.content


@dataclass(frozen=True)
class ChatGMEdited(GameEvent):
    """The player rewrote a GM reply in the transcript. Only the reply's text changes: its turn,
    its tool calls, and the Log stay as they were. Later turns read the edited text as history,
    and the reply's reasoning is dropped because it explains the text that was replaced."""

    kind: ClassVar[str] = "chat.gm.edited"
    channel: ClassVar[Channel] = Channel.TRANSCRIPT
    id_refs: ClassVar[dict[str, tuple[str, ...]]] = {"reply_id": ("chat.gm",)}

    reply_id: int
    content: str

    def render(self) -> None:
        return None


@dataclass(frozen=True)
class TurnFailed(GameEvent):
    """A turn step stopped with an error. The turn stays open so it can be continued."""

    kind: ClassVar[str] = "turn.failed"

    error: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        if state.turn is not None:
            state.turn.failed = self.error

    def render(self) -> str:
        return f"The GM stopped: {self.error}."


@dataclass(frozen=True)
class SummaryUpdated(GameEvent):
    """The chat up to and including event `through` is now represented by `summary`."""

    kind: ClassVar[str] = "summary.updated"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL
    id_refs: ClassVar[dict[str, tuple[str, ...]]] = {
        "through": ("chat.player", "chat.gm"),
    }

    summary: str
    through: int

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.summary = self.summary
        state.through = self.through


@dataclass(frozen=True)
class TurnBegun(GameEvent):
    """The model's context for the open turn, once it is set up."""

    kind: ClassVar[str] = "turn.begun"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    head: list[dict[str, str]]
    context: list[dict[str, str]]
    messages: list[dict[str, Any]]
    round_start: int

    def apply(self, state: CampaignState, event_id: int) -> None:
        turn = _open_turn(state)
        turn.begun = True
        turn.head = _parts(self.head)
        turn.context = _parts(self.context)
        turn.messages = list(self.messages)
        turn.round_start = self.round_start


@dataclass(frozen=True)
class StateStepMade(GameEvent):
    """One state-management step of the open turn. With `requests`, they are queued to run.
    Without, the turn moves on to the narration, and any NPC dialogue is passed to it."""

    kind: ClassVar[str] = "turn.state_step"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    requests: list[dict[str, str]]
    messages: list[dict[str, Any]]
    context: list[dict[str, str]]
    # False when the state step must continue, such as a reply that did not include the turn
    # checklist yet. Older logs have no field and always finish their step.
    final: bool = True

    def apply(self, state: CampaignState, event_id: int) -> None:
        turn = _open_turn(state)
        turn.rounds += 1
        turn.messages.extend(self.messages)
        turn.context.extend(_parts(self.context))
        turn.queue = [ToolRequest(**request) for request in self.requests]
        if not self.requests and self.final:
            turn.narrating = True
            turn.speech = []


@dataclass(frozen=True)
class ReviewStepMade(GameEvent):
    """One turn review step's tool calls and results. The review reads the actions and narration
    just written. Its exchange stays in the turn's context for the rewrite, but is left out of the
    narration messages: the review is a check, not part of the story."""

    kind: ClassVar[str] = "turn.review_step"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    messages: list[dict[str, Any]]
    context: list[dict[str, str]]

    def apply(self, state: CampaignState, event_id: int) -> None:
        turn = _open_turn(state)
        turn.context.extend(_parts(self.context))


@dataclass(frozen=True)
class OocStarted(GameEvent):
    """The open turn's player message is out of character. The out-of-character step replies
    next, and the story is narrated after that reply only when `narrate` is set."""

    kind: ClassVar[str] = "turn.ooc"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    narrate: bool

    def apply(self, state: CampaignState, event_id: int) -> None:
        turn = _open_turn(state)
        turn.ooc = True
        turn.ooc_narrate = self.narrate


@dataclass(frozen=True)
class ActionRefused(GameEvent):
    """The player's declared action could not happen as stated, so none of it happened. The log
    line tells the narration what to say and the player why; nothing else is changed."""

    kind: ClassVar[str] = "turn.action_refused"

    action: str
    reason: str
    alternative: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        if state.turn is not None:
            state.turn.refused = True

    def render(self) -> str:
        text = f"Refused: {self.action} did not happen. {self.reason}"
        if self.alternative:
            text += f" What would work: {self.alternative}"
        return text


@dataclass(frozen=True)
class TurnRollReported(GameEvent):
    """The player reported a roll for a tool call this turn. It is kept on the turn so a
    retried call can use the same dice instead of asking the player to roll again."""

    kind: ClassVar[str] = "turn.roll_reported"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    tool: str
    move: str = ""
    character: str = ""
    total: int = 0
    dice: list[int] = field(default_factory=list)
    # The queued request this roll answered, so the roll is dropped once that request runs
    # without error and is never reused by another call in the same batch.
    request_id: str = ""
    target: str = ""
    skill: str = ""
    weapon: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        turn = _open_turn(state)
        turn.reported_rolls.append(
            {
                "tool": self.tool,
                "move": self.move,
                "character": self.character,
                "total": self.total,
                "dice": list(self.dice),
                "request_id": self.request_id,
                "target": self.target,
                "skill": self.skill,
                "weapon": self.weapon,
            }
        )
        del turn.reported_rolls[:-8]

    def render(self) -> str:
        return f"{self.character or 'The player'} rolls {self.total}."


@dataclass(frozen=True)
class PromptShown(GameEvent):
    """The open turn is waiting for the player to roll or type a reply. A prompt with `choices`
    is a move band's cost the player picks after the roll; `move`, `band`, `roll`, and `total`
    identify the roll it belongs to."""

    kind: ClassVar[str] = "turn.prompted"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    text: str
    dice: str
    details: str | None = None
    # Each choice is {"id", "label", "text"} from the move band the roll reached.
    choices: list[dict[str, str]] = field(default_factory=list)
    # Optional reactions the player may allow, as feature names.
    optional: list[str] = field(default_factory=list)
    # A reaction waiting on the player's choice or reroll, with the first roll's details.
    reaction: dict[str, Any] = field(default_factory=dict)
    move: str = ""
    band: str = ""
    roll: int = 0
    total: int = 0
    # A choice to decline the action without answering, such as holding a reaction, and its
    # help text. Empty when the prompt offers no such choice.
    decline: str = ""
    decline_text: str = ""
    # The character the prompt is for; its player answers it. Empty in older logs, which keeps
    # the prompt with the turn's opener.
    character: str = ""
    # The target, skill, and weapon the move names, so a band choice can apply its effects.
    target: str = ""
    skill: str = ""
    weapon: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        _open_turn(state).prompt = Ask(
            self.text,
            self.dice,
            self.details,
            choices=tuple(self.choices),
            move=self.move,
            band=self.band,
            roll=self.roll,
            total=self.total,
            optional=tuple(self.optional),
            reaction=self.reaction or None,
            decline=self.decline,
            decline_text=self.decline_text,
            character=self.character,
            target=self.target,
            skill=self.skill,
            weapon=self.weapon,
        )


def _mark_used(mark: CellMark) -> bool:
    """Whether a cell mark sets anything. A mark with every field empty clears its cell."""
    return any((mark.terrain, mark.object, mark.color, mark.pattern, mark.icon, mark.label))


def _parsed_marks(
    event: Any,
) -> tuple[dict[tuple[int, int], CellMark], dict[tuple[int, int], CellMark]]:
    """The event's marks parsed once, as (all, used), shared by every fold that replays it.

    A map event carries every mark it sets, and a fold replays the whole log. Parsing the
    same list again for each fold is the largest cost in a map-heavy campaign. The decoded
    event is shared (see `_decode_event`), so the parsed dictionaries can be kept on it
    without touching the stored payload.
    """
    cached = getattr(event, "_parsed_marks_cache", None)
    if cached is None:
        everything = marks_from_list(event.marks)
        cached = (everything, {key: mark for key, mark in everything.items() if _mark_used(mark)})
        try:
            object.__setattr__(event, "_parsed_marks_cache", cached)
        except AttributeError:
            pass
    return cached


@dataclass(frozen=True)
class MapCreated(GameEvent):
    kind: ClassVar[str] = "map.created"
    hidden: ClassVar[bool] = True

    name: str
    location: str
    columns: int
    rows: int
    description: str
    background: str = ""
    palette: str = ""
    ambient: str = ""
    background_color: str = ""
    grid_color: str = ""
    # The board's style: "board", "plan", or "blueprint". Older events lack it.
    style: str = ""
    # Each item is {"column", "row", "terrain", "object", "color", "pattern", "icon", "label"}.
    marks: list[dict[str, Any]] = field(default_factory=list)
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.maps[name_key(self.name)] = EncounterMap(
            name=self.name,
            location=self.location,
            columns=self.columns,
            rows=self.rows,
            description=self.description,
            background=self.background,
            marks=dict(_parsed_marks(self)[1]),
            created=event_id,
            palette=self.palette,
            ambient=self.ambient,
            background_color=self.background_color,
            grid_color=self.grid_color,
            style=self.style,
            ref=self.ref,
        )

    def render(self) -> str:
        return (
            f"New encounter map: {self.name}, at {self.location} "
            f"({self.columns} by {self.rows} cells)."
        )


@dataclass(frozen=True)
class MapUpdated(GameEvent):
    """A map's size, description, name, or location changes. An empty `new_name` or `location`
    keeps the current one. An encounter running on the map follows it."""

    kind: ClassVar[str] = "map.updated"
    hidden: ClassVar[bool] = True

    name: str
    columns: int
    rows: int
    description: str
    new_name: str = ""
    location: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.name)
        before = state.maps.pop(key)
        name = self.new_name or before.name
        location = self.location or before.location
        # Marks and tokens outside a smaller map are dropped, so replaying the log gives the
        # same map.
        marks = {
            (column, row): mark
            for (column, row), mark in before.marks.items()
            if column < self.columns and row < self.rows
        }
        tokens = {
            key: cell
            for key, cell in before.tokens.items()
            if cell[0] < self.columns and cell[1] < self.rows
        }
        state.maps[name_key(name)] = EncounterMap(
            name=name,
            location=location,
            columns=self.columns,
            rows=self.rows,
            description=self.description,
            background=before.background,
            marks=marks,
            tokens=tokens,
            created=before.created,
            palette=before.palette,
            ambient=before.ambient,
            background_color=before.background_color,
            grid_color=before.grid_color,
            style=before.style,
            ref=before.ref,
        )
        encounter = state.encounter
        if encounter is not None and name_key(encounter.map) == key:
            encounter.map = name
            encounter.location = location

    def render(self) -> str:
        if self.new_name:
            return f"Encounter map updated: {self.name} is now {self.new_name}."
        return f"Encounter map updated: {self.name}."


@dataclass(frozen=True)
class MapStyleChanged(GameEvent):
    """A map's look changes: its style, background terrain, palette, ambient, and board colours.
    The service resolves every field, so apply sets them all rather than merging them."""

    kind: ClassVar[str] = "map.style_changed"
    hidden: ClassVar[bool] = True

    name: str
    background: str = ""
    background_color: str = ""
    grid_color: str = ""
    palette: str = ""
    ambient: str = ""
    # The board's style: "board", "plan", or "blueprint". Older events lack it.
    style: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.name)
        before = state.maps.get(key)
        if before is None:
            return
        state.maps[key] = replace(
            before,
            background=self.background,
            background_color=self.background_color,
            grid_color=self.grid_color,
            palette=self.palette,
            ambient=self.ambient,
            style=self.style,
        )

    def render(self) -> str:
        return f"Encounter map restyled: {self.name}."


@dataclass(frozen=True)
class MapExtended(GameEvent):
    """A map grows on one or more sides. Every mark, token, and encounter cell shifts by the
    offset of the new top-left corner, so extending left or up keeps the existing scene."""

    kind: ClassVar[str] = "map.extended"
    hidden: ClassVar[bool] = True

    name: str
    columns: int
    rows: int
    offset_column: int = 0
    offset_row: int = 0

    def _shift(self, cell: tuple[int, int]) -> tuple[int, int]:
        return cell[0] + self.offset_column, cell[1] + self.offset_row

    def _inside(self, cell: tuple[int, int]) -> bool:
        return 0 <= cell[0] < self.columns and 0 <= cell[1] < self.rows

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.name)
        before = state.maps.get(key)
        if before is None:
            return
        marks = {
            shifted: mark
            for (column, row), mark in before.marks.items()
            if self._inside(shifted := self._shift((column, row)))
        }
        tokens = {
            name: shifted
            for name, cell in before.tokens.items()
            if self._inside(shifted := self._shift(cell))
        }
        state.maps[key] = replace(
            before, columns=self.columns, rows=self.rows, marks=marks, tokens=tokens
        )
        encounter = state.encounter
        if encounter is not None and name_key(encounter.map) == key:
            encounter.cells = {
                name: shifted
                for name, cell in encounter.cells.items()
                if self._inside(shifted := self._shift(cell))
            }

    def render(self) -> str:
        return f"Encounter map extended: {self.name} ({self.columns} by {self.rows} cells)."


@dataclass(frozen=True)
class MapCellsChanged(GameEvent):
    """Sets cells of a map. A cell whose terrain, object, colour, pattern, icon, and label are
    all "" is cleared."""

    kind: ClassVar[str] = "map.cells_changed"
    hidden: ClassVar[bool] = True

    name: str
    # Each item is {"column", "row", "terrain", "object", "color", "pattern", "icon", "label"}.
    marks: list[dict[str, Any]] = field(default_factory=list)

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter_map = state.maps[name_key(self.name)]
        for (column, row), mark in _parsed_marks(self)[0].items():
            if _mark_used(mark):
                encounter_map.marks[(column, row)] = mark
            else:
                encounter_map.marks.pop((column, row), None)

    def render(self) -> str:
        return f"Encounter map cells changed: {self.name} ({len(self.marks)} cells)."


@dataclass(frozen=True)
class MapDeleted(GameEvent):
    kind: ClassVar[str] = "map.deleted"
    hidden: ClassVar[bool] = True

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.maps.pop(name_key(self.name), None)

    def render(self) -> str:
        return f"Encounter map deleted: {self.name}."


@dataclass(frozen=True)
class MapTokenPlaced(GameEvent):
    """A character, NPC, or prop is placed on a local map outside an encounter, or moves to a new
    cell on it. The player's Log shows the player character's own placement or move; an NPC's or
    prop's move is left to the narration, so the Log does not reveal where it went. When an
    encounter starts on the map, the character's token cell becomes their participant cell."""

    kind: ClassVar[str] = "map.token_placed"

    map: str
    name: str
    column: int
    row: int
    # Whether this placement is left out of the transcript, such as a world's setup.
    quiet: bool
    # The cell the token left, when this placement moves a token already on the map.
    from_column: int | None = None
    from_row: int | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter_map = state.maps.get(name_key(self.map))
        if encounter_map is not None:
            encounter_map.tokens[name_key(self.name)] = (self.column, self.row)

    def render(self) -> str | None:
        if self.quiet:
            return None
        cell = f"column {self.column + 1}, row {self.row + 1}"
        if self.from_column is not None and self.from_row is not None:
            left = f"column {self.from_column + 1}, row {self.from_row + 1}"
            return f"{self.name} moves from {left} to {cell} on {self.map}."
        return f"{self.name} is placed at {cell} on {self.map}."


@dataclass(frozen=True)
class MapTokenRemoved(GameEvent):
    """A token is taken off a local map outside an encounter. The player's Log shows their own
    token; an NPC's or prop's removal is left to the narration."""

    kind: ClassVar[str] = "map.token_removed"
    hidden: ClassVar[bool] = True

    map: str
    name: str
    quiet: bool

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter_map = state.maps.get(name_key(self.map))
        if encounter_map is not None:
            encounter_map.tokens.pop(name_key(self.name), None)

    def render(self) -> str | None:
        if self.quiet:
            return None
        return f"{self.name} removed from {self.map}."


@dataclass(frozen=True)
class EncounterStarted(GameEvent):
    kind: ClassVar[str] = "encounter.started"

    map: str
    location: str
    rolls_initiative: bool = False
    # Whether the rule set rolls initiative for each side, so the sides act as blocks.
    side_initiative: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.encounter = Encounter(
            map=self.map,
            location=self.location,
            rolls_initiative=self.rolls_initiative,
            side_initiative=self.side_initiative,
        )

    def render(self) -> str:
        if name_key(self.map) == name_key(self.location):
            return f"Encounter begins at {self.location}."
        return f"Encounter begins at {self.map}, {self.location}."


def _carry_cells_to_map(
    state: CampaignState,
    entry: EncounterMap,
    cells: Mapping[str, tuple[int, int]],
    *,
    local_only: bool = True,
) -> None:
    """Write final encounter cells onto a map's tokens, skipping cells another token holds."""
    tokens = dict(entry.tokens)
    occupied = {cell: name for name, cell in tokens.items()}
    for name, cell in cells.items():
        if local_only:
            character = state.characters.get(name)
            if character is not None and not state.map_covers(entry, character.location):
                continue
        if not (0 <= cell[0] < entry.columns and 0 <= cell[1] < entry.rows):
            continue
        holder = occupied.get(cell)
        if holder is not None and holder != name:
            continue
        tokens[name] = cell
        occupied[cell] = name
    state.maps[name_key(entry.name)] = replace(entry, tokens=tokens)


def _restore_temporary_defense(character: Character) -> None:
    """Remove a feature's short-term armor bonus and immunities when its duration ends."""
    if not character.temporary_defense and not character.temporary_immunities:
        return
    character.armor = max(0, character.armor - character.temporary_defense)
    character.temporary_defense = 0
    character.temporary_immunities = []


@dataclass(frozen=True)
class EncounterEnded(GameEvent):
    """The encounter is over. `reason` says why it ended early, such as a side being down.
    `defeated`, `creatures`, and `party` record who fell on the foe side, the bestiary creature
    each was built from, and the player characters who fought, so their experience can be priced
    and paid once. They are empty on a log recorded before the encounter kept them
    (BACKWARDS-COMPATIBILITY: 5)."""

    kind: ClassVar[str] = "encounter.ended"

    reason: str = ""
    defeated: tuple[str, ...] = ()
    creatures: tuple[str, ...] = ()
    party: tuple[str, ...] = ()
    location: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is not None:
            key = name_key(encounter.location)
            place = state.places.get(key)
            if place is not None:
                state.places[key] = replace(place, fight_day=state.clock.day)
            # The fight's final cells are where everyone stands once it is over. Copy them onto
            # the map the player's panel will show for that place, so the map does not go blank
            # and the GM does not have to place every survivor again. A participant whose local
            # map is elsewhere is left out, and a cell already held by another token is skipped.
            visible = state.local_map_for(encounter.location)
            if visible is not None:
                _carry_cells_to_map(state, visible, encounter.cells)
            fight_map = state.maps.get(name_key(encounter.map))
            if fight_map is not None and fight_map is not visible:
                _carry_cells_to_map(state, fight_map, encounter.cells)
        if self.defeated and self.party:
            state.encounter_experience_count += 1
            pool_key = f"encounter:{state.encounter_experience_count}"
            state.encounter_experience[pool_key] = EncounterExperience(
                key=pool_key,
                day=state.clock.day,
                location=self.location,
                party=tuple(self.party),
                defeated=tuple(self.defeated),
                creatures=tuple(self.creatures),
            )
        for character in state.characters.values():
            character.fled = False
            character.surrendered = False
            character.critical_due = False
            # Surprise belongs to the fight that just ended, so a character who never took a
            # lost turn does not carry it into the next encounter.
            character.surprised_turns = 0
            character.surprised_initiative = ""
            if character.shield_suspended:
                character.armor = max(character.armor, character.shield_suspended_armor)
                character.shield_suspended = False
                character.shield_suspended_armor = 0
            if character.total_defense:
                character.armor = character.total_defense_armor
                character.total_defense = False
                character.total_defense_armor = 0
            _restore_temporary_defense(character)
            character.grappling = ""
            character.grappled_by = ""
            if "grappled" in character.conditions:
                character.conditions.remove("grappled")
        state.encounter = None

    def render(self) -> str:
        if self.reason:
            return f"{self.reason} The encounter is over."
        return "The encounter is over."


@dataclass(frozen=True)
class MoraleChecked(GameEvent):
    """A side's morale save, made by its leader. A failed save makes the side flee.
    `tag` is "first" for the first casualty or "half" for half the side."""

    kind: ClassVar[str] = "morale.checked"

    side: str
    tag: str
    leader: str
    stat: str
    roll: int
    score: int
    passed: bool

    def apply(self, state: CampaignState, event_id: int) -> None:
        if state.encounter is not None:
            state.encounter.morale.setdefault(self.side, []).append(self.tag)

    def render(self) -> str:
        label = MORALE_LABELS.get(self.tag, self.tag)
        result = "holds" if self.passed else "breaks"
        return (
            f"The {self.side} side checks morale at the {label}: {self.leader} rolls {self.roll} "
            f"on a {_stat_label(self.stat)} save of {self.score} and the side {result}."
        )


@dataclass(frozen=True)
class CharacterFled(GameEvent):
    """A character has left the fight. `reason` is "morale" or "retreat"."""

    kind: ClassVar[str] = "character.fled"

    name: str
    reason: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].fled = True

    def render(self) -> str:
        if self.reason == "morale":
            return f"{self.name} breaks and flees."
        return f"{self.name} gets clear of the fight."


@dataclass(frozen=True)
class CharacterSurrendered(GameEvent):
    """A character has given up the fight and laid down arms."""

    kind: ClassVar[str] = "character.surrendered"

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].surrendered = True

    def render(self) -> str:
        return f"{self.name} surrenders."


@dataclass(frozen=True)
class RetreatRolled(GameEvent):
    """A save to run from the fight. Unlike SaveRolled, a failure does not defeat anyone; the
    character just stays in the fight."""

    kind: ClassVar[str] = "retreat.rolled"

    name: str
    stat: str
    roll: int
    score: int
    passed: bool

    def render(self) -> str:
        if self.passed:
            outcome = "and gets clear."
        else:
            outcome = "and cannot get clear."
        return f"{self.name} rolls {self.roll} on a {_stat_label(self.stat)} save of {self.score} {outcome}"


@dataclass(frozen=True)
class ProjectStarted(GameEvent):
    """A project, research effort, magic working, or faction turn begins."""

    kind: ClassVar[str] = "project.started"

    name: str
    project_kind: str
    goal: str
    target: int
    kind_label: str = ""
    cost: int = 0
    currency: str = ""
    owner: str = ""
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.projects[name_key(self.name)] = Project(
            name=self.name,
            kind=self.project_kind,
            kind_label=self.kind_label or self.project_kind,
            goal=self.goal,
            target=self.target,
            cost=self.cost,
            currency=self.currency,
            owner=self.owner,
            ref=self.ref,
        )

    def render(self) -> str:
        label = self.kind_label or self.project_kind
        return f"{self.name} begins ({label}): {self.goal}, {self.target} points."


@dataclass(frozen=True)
class ProjectAdvanced(GameEvent):
    """Progress on a project. A note records what the time, money, or roll bought."""

    kind: ClassVar[str] = "project.advanced"

    name: str
    amount: int
    note: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        project = state.projects.get(name_key(self.name))
        if project is None:
            return
        project.progress = min(project.target, project.progress + self.amount)
        if self.note:
            project.notes.append(self.note)
        if project.progress >= project.target:
            project.completed = True

    def render(self) -> str:
        text = f"{self.name} advances by {self.amount}"
        return f"{text} ({self.note})." if self.note else f"{text}."


@dataclass(frozen=True)
class ProjectAbandoned(GameEvent):
    kind: ClassVar[str] = "project.abandoned"

    name: str
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        project = state.projects.get(name_key(self.name))
        if project is not None:
            project.abandoned = True

    def render(self) -> str:
        text = f"{self.name} is abandoned"
        return f"{text} ({self.reason})." if self.reason else f"{text}."


@dataclass(frozen=True)
class Recovered(GameEvent):
    """A character recovers harm from one stat, by healing, a rest, paid treatment, or a rule-set
    effect. `amount` is the harm actually restored, never more than the character had taken.
    `cause` names what restored it. `restores` lists the stats a rest set out to restore, so the
    Log can say the recovery came from a rest rather than from one named cause."""

    kind: ClassVar[str] = "character.recovered_harm"

    name: str
    stat: str
    amount: int
    cause: str = ""
    restores: list[str] = field(default_factory=list)

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        taken = character.harm.get(self.stat, 0)
        remaining = taken - max(0, min(self.amount, taken))
        if remaining:
            character.harm[self.stat] = remaining
        else:
            character.harm.pop(self.stat, None)

    def render(self) -> str:
        text = f"{self.name} recovers {self.amount} {_stat_label(self.stat)}"
        if self.cause:
            return f"{text} ({self.cause})."
        if self.restores:
            return f"{text} from the rest."
        return f"{text}."


@dataclass(frozen=True)
class CharacterRecovered(GameEvent):
    """A character brought back from a dying condition or a nonlethal knockout. The GM says how
    they survived and what it cost them."""

    kind: ClassVar[str] = "character.recovered"

    name: str
    explanation: str
    consequence: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.defeated = False
        character.stable = False
        character.death_saves = False
        character.fell_day = None
        character.dying_hours = None
        character.dying_rounds = None

    def render(self) -> str:
        return f"{self.name} comes to. {self.explanation} {self.consequence}"


@dataclass(frozen=True)
class ParticipantJoined(GameEvent):
    kind: ClassVar[str] = "encounter.joined"

    name: str
    side: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        character = state.characters[name_key(self.name)]
        key = name_key(character.name)
        encounter.order.append(character.name)
        encounter.sides[key] = self.side
        if encounter.side_initiative and encounter.settled and encounter.round == 1:
            # A side keeps its block in the settled order, so a late joiner joins its side's
            # members instead of waiting behind every other side.
            side = side_key(encounter, character.name)
            last = max(
                (
                    index
                    for index, name in enumerate(encounter.order)
                    if name_key(name) != key and side_key(encounter, name) == side
                ),
                default=None,
            )
            if last is not None:
                encounter.order.remove(character.name)
                encounter.order.insert(last + 1, character.name)
                if last < encounter.up:
                    encounter.up += 1
            return
        if encounter.round > 1:
            group_by_side(
                encounter,
                keep_turn=True,
                party=player_sides(encounter, state),
                party_first=not encounter.side_initiative,
            )

    def render(self) -> str:
        return f"{self.name} joins the {self.side} side of the encounter."


@dataclass(frozen=True)
class ParticipantLeft(GameEvent):
    kind: ClassVar[str] = "encounter.left"

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        key = name_key(self.name)
        index = next(i for i, name in enumerate(encounter.order) if name_key(name) == key)
        # A character who leaves the fight but stays at the place keeps their last cell on the
        # local map; the board should not lose them when their turn in the fight ends.
        entry = state.maps.get(name_key(encounter.map))
        character = state.characters.get(key)
        cell = encounter.cells.get(key)
        if (
            entry is not None
            and character is not None
            and cell is not None
            and state.map_covers(entry, character.location)
            and not any(
                other != key and other_cell == cell for other, other_cell in entry.tokens.items()
            )
        ):
            tokens = dict(entry.tokens)
            tokens[key] = cell
            state.maps[name_key(encounter.map)] = replace(entry, tokens=tokens)
        held_budget = (encounter.acting is not None and name_key(encounter.acting) == key) or (
            encounter.acting is None and _is_up_next(encounter, self.name)
        )
        del encounter.order[index]
        encounter.cells.pop(key, None)
        encounter.sides.pop(key, None)
        encounter.initiative.pop(key, None)
        if encounter.acting is not None and name_key(encounter.acting) == key:
            encounter.acting = None
            encounter.gm_played = False
        if held_budget:
            _reset_turn_budget(encounter)
        if index < encounter.up:
            encounter.up -= 1
        if encounter.order and encounter.up >= len(encounter.order):
            _next_round(encounter, state)
        _skip_defeated(encounter, state)

    def render(self) -> str:
        return f"{self.name} leaves the encounter."


@dataclass(frozen=True)
class ParticipantPlaced(GameEvent):
    """A participant is put on a cell. `cost` is the cells moved, which only counts against the
    movement allowance when the participant is taking their turn; placing them otherwise is free."""

    kind: ClassVar[str] = "encounter.placed"

    name: str
    column: int
    row: int
    cost: int = 0

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        key = name_key(self.name)
        cell = (self.column, self.row)
        previous = encounter.cells.get(key)
        encounter.cells[key] = cell
        moving = name_key(encounter.acting or "") == key or (
            encounter.acting is None and _is_up_next(encounter, self.name)
        )
        if moving:
            encounter.moved += self.cost
            # The cell a move began from is where an opportunity attack is measured from. Only
            # a move the character makes on their own turn records it; a forced placement of
            # someone else, or a story move, does not provoke.
            if previous is not None and previous != cell and key not in encounter.move_origins:
                encounter.move_origins[key] = previous
                encounter.move_rounds[key] = encounter.round
        # Keep the map's token with the fight, so the board and statblocks agree and a fight
        # that ends on this map leaves everyone where they actually stood.
        entry = state.maps.get(name_key(encounter.map))
        character = state.characters.get(key)
        if entry is None or character is None or not state.map_covers(entry, character.location):
            return
        if any(other != key and other_cell == cell for other, other_cell in entry.tokens.items()):
            return
        tokens = dict(entry.tokens)
        tokens[key] = cell
        state.maps[name_key(encounter.map)] = replace(entry, tokens=tokens)

    def render(self) -> str:
        return f"{self.name} moves to column {self.column + 1}, row {self.row + 1}."


@dataclass(frozen=True)
class EncounterTurnBegun(GameEvent):
    """A participant's turn starts. An NPC's turn, or a hireling's turn the GM plays, opens a GM
    reply that plays it out, from the instruction recorded here. A player character's turn opens
    nothing: the player acts in chat and ends the turn with a button. `announce` is false when
    an already-started player turn is handed to the GM, so the Log does not repeat the turn."""

    kind: ClassVar[str] = "encounter.turn_begun"

    name: str
    instruction: str = ""
    # True when the GM plays this turn, such as a hireling the campaign gives to the GM.
    gm_played: bool = False
    # False when this only hands an already-begun player turn to the GM.
    announce: bool = True
    # True when control of a turn that is already running changes hands, so no new turn starts.
    resume: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        character = state.characters[name_key(self.name)]
        previous = encounter.acting
        if not self.resume:
            # Starting a turn restores a shield used to bash and a total-defense stance. Handing
            # an already-started turn to the GM is not a new turn, so those stay as they are.
            if character.shield_suspended:
                character.armor = max(character.armor, character.shield_suspended_armor)
                character.shield_suspended = False
                character.shield_suspended_armor = 0
            if character.total_defense:
                character.armor = character.total_defense_armor
                character.total_defense = False
                character.total_defense_armor = 0
            _restore_temporary_defense(character)
            key = name_key(character.name)
            # A new turn starts the character's movement afresh, and gives back the reaction
            # they spent since then.
            encounter.move_origins.pop(key, None)
            encounter.move_rounds.pop(key, None)
            encounter.reactions_used.pop(key, None)
            # Disengage lasts until the start of the character's next turn. A Disengage taken in
            # the reply that opens their own turn still protects that turn's movement.
            if encounter.disengaged.get(key, encounter.round) != encounter.round:
                encounter.disengaged.pop(key, None)
        encounter.acting = character.name
        encounter.gm_played = self.gm_played or character.kind == NPC_KIND
        if previous is not None and not self.resume:
            # A different character takes over a turn that was running; their budget is fresh.
            # With no acting character the turn is opening after a reply that may already have
            # spent the next player character's action, and that action stays spent.
            _reset_turn_budget(encounter)
        pending = getattr(encounter, "pending_attacks", None)
        if pending is not None:
            spent = pending.pop(name_key(character.name), 0)
            if spent:
                encounter.attacked += spent
                encounter.actions_used += spent
        if encounter.gm_played and state.turn is None:
            state.turn = Turn(opener=event_id, text=self.instruction, actor=character.name)
        elif state.turn is not None:
            # A reply already open now plays out this turn, so it follows the character acting.
            state.turn.actor = (
                character.name if (character.kind == NPC_KIND or self.gm_played) else None
            )

    def render(self) -> str | None:
        return f"{self.name}'s turn begins." if self.announce else None


@dataclass(frozen=True)
class EncounterAttacked(GameEvent):
    """A combatant used one attack action this turn. An NPC's statblock resolves all its attacks
    per action inside that one action, so this is recorded once even when several strikes land.
    An attack forced outside the turn order does not spend the acting character's action. An
    extra attack, such as Cleave or the Light property, is recorded with `extra` instead and
    does not spend another attack action."""

    kind: ClassVar[str] = "encounter.attacked"
    hidden: ClassVar[bool] = True

    name: str
    # The weapon used, by name. An extra attack still records the weapon used with `extra`.
    weapon: str = ""
    # The creature the weapon hit, when the attack hit.
    target: str = ""
    # Whether the attack hit, for Cleave's requirement that the first attack hit.
    hit: bool = True
    # The extra attack this records, such as "cleave" or "light". Empty for a normal attack.
    extra: str = ""
    # Whether this extra attack spends the bonus action, as Light does without Nick.
    bonus_action: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        # A player character may attack while their turn is next but not yet opened. That is
        # still their action, so it counts; a forced strike during someone else's turn does not
        # spend the current turn, but it follows the striker into their own next turn.
        if not _counts_toward_turn(encounter, state, self.name):
            if not self.extra:
                key = name_key(self.name)
                pending = getattr(encounter, "pending_attacks", None)
                if pending is None:
                    pending = {}
                    encounter.pending_attacks = pending
                pending[key] = pending.get(key, 0) + 1
            return
        if self.extra:
            encounter.extra_attacks.append(self.extra)
            if self.bonus_action:
                encounter.bonus_actions_used += 1
            return
        if self.weapon:
            encounter.attacked_with.append(name_key(self.weapon))
            if self.hit:
                encounter.hit_with.append(name_key(self.weapon))
                if self.target:
                    encounter.hit_targets.append(name_key(self.target))
        _count_attack_action(encounter, state, self.name)

    def render(self) -> str:
        return f"{self.name} attacks."


@dataclass(frozen=True)
class EncounterResourceUsed(GameEvent):
    """A combatant spent a turn resource: an action, a bonus action, or a reaction. `disengage`
    marks an action spent on the Disengage action, so the character's movement provokes no
    opportunity attacks until their next turn begins."""

    kind: ClassVar[str] = "encounter.resource_used"
    hidden: ClassVar[bool] = True

    name: str
    resource: str
    disengage: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        if self.resource == "reaction":
            # A reaction is spent on any creature's turn, including someone else's, so it is
            # counted against the reacting creature rather than the acting one.
            key = name_key(self.name)
            encounter.reactions_used[key] = encounter.reactions_used.get(key, 0) + 1
            return
        if not _counts_toward_turn(encounter, state, self.name):
            return
        if self.resource == "action":
            encounter.actions_used += 1
        elif self.resource == "bonus_action":
            encounter.bonus_actions_used += 1
        if self.disengage:
            encounter.disengaged[name_key(self.name)] = encounter.round

    def render(self) -> str:
        resource = self.resource.replace("_", " ")
        article = "an" if resource[:1].casefold() in "aeiou" else "a"
        return f"{self.name} spends {article} {resource}."


@dataclass(frozen=True)
class EncounterActionGranted(GameEvent):
    """A feature granted an extra action this turn, such as Action Surge. The grant adds to the
    turn's action and attack budgets and is cleared when the turn begins."""

    kind: ClassVar[str] = "encounter.action_granted"
    hidden: ClassVar[bool] = True

    name: str
    amount: int = 1

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        encounter.extra_actions += max(0, self.amount)

    def render(self) -> str:
        return f"{self.name} gains an extra action."


@dataclass(frozen=True)
class EncounterTurnEnded(GameEvent):
    kind: ClassVar[str] = "encounter.turn_ended"

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        character = state.characters.get(name_key(self.name))
        if character is not None and character.surprised_turns > 0:
            character.surprised_turns -= 1
        encounter.acting = None
        encounter.gm_played = False
        _reset_turn_budget(encounter)
        encounter.up += 1
        if encounter.up >= len(encounter.order):
            _next_round(encounter, state)
        _skip_defeated(encounter, state)

    def render(self) -> str:
        return f"{self.name}'s turn ends."


@dataclass(frozen=True)
class EncounterTurnSkipped(GameEvent):
    """A participant who is out of the fight is passed over before their turn opens. The
    engine records this when the start button would otherwise open a turn for a defeated,
    fled, or surrendered character."""

    kind: ClassVar[str] = "encounter.turn_skipped"
    hidden: ClassVar[bool] = True

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None or encounter.acting is not None:
            return
        if encounter.up >= len(encounter.order):
            return
        if name_key(encounter.order[encounter.up]) != name_key(self.name):
            return
        encounter.up += 1
        if encounter.up >= len(encounter.order):
            _next_round(encounter, state)
        _skip_defeated(encounter, state)

    def render(self) -> str | None:
        return None


@dataclass(frozen=True)
class InitiativeRolled(GameEvent):
    """A player character's initiative save. Passing acts before the opponents and failing
    acts after them."""

    kind: ClassVar[str] = "encounter.initiative_rolled"

    name: str
    passed: bool
    # The die and score, when the engine recorded them. Older events carry only the outcome.
    roll: int = 0
    score: int = 0
    dice: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        encounter.initiative[name_key(self.name)] = self.passed

    def render(self) -> str:
        result = "passes" if self.passed else "fails"
        if self.dice and self.roll:
            return (
                f"{self.name} rolls {self.dice} {self.roll} against a score of {self.score} "
                f"and {result} the initiative save."
            )
        return f"{self.name} {result} the initiative save."


@dataclass(frozen=True)
class InitiativeSettled(GameEvent):
    """The round one order, once every player character has rolled for initiative."""

    kind: ClassVar[str] = "encounter.initiative_settled"

    order: list[str]
    # True when the order comes from a roll for each side rather than one for each character.
    sides: bool = False
    # Each side's die, bonus, and total, when the engine recorded them.
    rolls: list[dict[str, Any]] = field(default_factory=list)
    # True when one tool rolled every character at once, so each player character has already
    # rolled and late joiners are handled by the ordinary individual-initiative path.
    individual: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        encounter.order = list(self.order)
        encounter.up = 0
        encounter.settled = True
        # Surprise only changes this initiative roll; it leaves no marker behind.
        for name in self.order:
            character = state.characters.get(name_key(name))
            if character is not None:
                character.surprised_initiative = ""
        if self.individual:
            encounter.fixed_order = True
            for name in self.order:
                character = state.characters.get(name_key(name))
                if character is not None and character.kind == PC_KIND:
                    encounter.initiative[name_key(name)] = True
        if self.sides:
            encounter.side_initiative = True
        # Settling can reorder the sides after a player character already joined and had a turn
        # opened, so clear that provisional turn and let the settled order open the right one.
        encounter.acting = None
        encounter.gm_played = False
        _reset_turn_budget(encounter)
        _skip_defeated(encounter, state)

    def render(self) -> str:
        if self.rolls:
            parts = []
            for entry in self.rolls:
                # Older individual-initiative records stored the d20 face without naming its
                # die, so they rendered as a bare bonus. Every such roll is a d20.
                dice = str(entry.get("dice") or ("1d20" if self.individual else ""))
                mode = str(entry.get("roll_mode") or "normal")
                breakdown = roll_breakdown(
                    dice,
                    [int(entry.get("roll", 0))],
                    [(str(entry.get("bonus_label", "bonus")), int(entry.get("bonus", 0)))],
                    int(entry.get("total", 0)),
                    note="" if mode == "normal" else mode,
                )
                parts.append(
                    f"{entry.get('name') or entry.get('side', 'side')}: {breakdown_text(breakdown)}"
                )
            return "; ".join(parts) + ". Initiative is set: " + ", ".join(self.order) + "."
        return "Initiative is set: " + ", ".join(self.order) + "."


@dataclass(frozen=True)
class SpellAttackMade(GameEvent):
    """A spell attack roll against a target's Armor Class. The spell's damage is applied
    separately by the GM after a hit."""

    kind: ClassVar[str] = "combat.spell_attack"

    name: str
    spell: str
    target: str
    roll: int
    bonus: int
    total: int
    target_ac: int
    hit: bool

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        sign = f"{self.bonus:+d}" if self.bonus else ""
        result = "hits" if self.hit else "misses"
        return (
            f"{self.name} casts {self.spell} at {self.target}: 1d20 {self.roll}{sign} = "
            f"{self.total} against AC {self.target_ac} and {result}."
        )


@dataclass(frozen=True)
class EncounterOrderAdjusted(GameEvent):
    """The GM changed the turn order, whose turn is next, or whose turn is running now. The
    service validates the participant names before recording it."""

    kind: ClassVar[str] = "encounter.order_adjusted"

    order: list[str]
    next: str = ""
    current: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        encounter = state.encounter
        if encounter is None:
            return
        previous_next = encounter.order[encounter.up] if encounter.up < len(encounter.order) else ""
        encounter.order = list(self.order)
        if self.current:
            character = state.characters[name_key(self.current)]
            if encounter.acting is None or name_key(encounter.acting) != name_key(character.name):
                _reset_turn_budget(encounter)
                if character.shield_suspended:
                    character.armor = max(character.armor, character.shield_suspended_armor)
                    character.shield_suspended = False
                    character.shield_suspended_armor = 0
                if character.total_defense:
                    character.armor = character.total_defense_armor
                    character.total_defense = False
                    character.total_defense_armor = 0
            encounter.acting = character.name
            if state.turn is not None:
                state.turn.actor = character.name if character.kind == NPC_KIND else None
        if self.current or self.next:
            target = self.current or self.next
            if (
                encounter.acting is None
                and previous_next
                and name_key(previous_next) != name_key(target)
            ):
                # The order moved to another participant before any turn was opened; any action
                # already taken belongs to the participant who is no longer next.
                _reset_turn_budget(encounter)
            encounter.up = encounter.order.index(state.characters[name_key(target)].name)

    def render(self) -> str:
        order = ", ".join(self.order)
        if self.current:
            return f"The turn order is now {order}. It is {self.current}'s turn."
        return f"The turn order is now {order}."


@dataclass(frozen=True)
class ShieldBashed(GameEvent):
    """A character bashed with a shield. Its AC bonus is suspended until the character's next
    turn, when EncounterTurnBegun restores it."""

    kind: ClassVar[str] = "combat.shield_bashed"
    hidden: ClassVar[bool] = True

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        if character.shield_suspended or not character.equipped_shield_value:
            return
        character.shield_suspended_armor = character.armor
        character.shield_suspended = True
        character.armor = max(0, character.armor - character.shield_bonus)

    def render(self) -> str:
        return f"{self.name} bashes with a shield; its AC bonus is suspended until the next turn."


@dataclass(frozen=True)
class FeatureChoiceMade(GameEvent):
    """A structured choice for a feature, such as the attribute for Developed Attribute."""

    kind: ClassVar[str] = "character.feature_choice_made"

    name: str
    feature: str
    pick: str
    choice: str
    # A skill the choice trains at level 0, when the feature's pick grants training.
    skill: str = ""
    # Levels the choice adds to `skill`, when the pick grants skill levels.
    skill_amount: int = 0
    # A stat whose modifier the choice raises by one, when the pick grants a modifier.
    stat: str = ""
    # A score the choice adds to `stat`, when the pick grants a score.
    stat_amount: int = 0
    # Stats whose maximum rises with the score, such as hit points when Constitution rises.
    stat_raises: dict[str, int] = field(default_factory=dict)

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        key = f"{self.feature}:{self.pick}"
        character.feature_choices.setdefault(key, []).append(self.choice)
        if self.skill_amount:
            character.skills[self.skill] = character.skills.get(self.skill, 0) + self.skill_amount
        elif self.skill:
            character.skills.setdefault(self.skill, 0)
        if self.stat_amount:
            character.stats[self.stat] = character.stats.get(self.stat, 0) + self.stat_amount
        elif self.stat:
            character.stat_modifiers[self.stat] = character.stat_modifiers.get(self.stat, 0) + 1
        for stat_id, amount in self.stat_raises.items():
            character.stats[stat_id] = character.stats.get(stat_id, 0) + amount

    def render(self) -> str:
        return f"{self.name} chooses {self.choice} for {self.feature} ({self.pick})."


@dataclass(frozen=True)
class FeatureChoiceReplaced(GameEvent):
    """A feature choice retrained for another, such as a weapon mastery changed on a rest."""

    kind: ClassVar[str] = "character.feature_choice_replaced"

    name: str
    feature: str
    feature_name: str
    pick: str
    previous: str
    previous_name: str
    choice: str
    choice_name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        key = f"{self.feature}:{self.pick}"
        choices = character.feature_choices.setdefault(key, [])
        if self.previous in choices:
            choices[choices.index(self.previous)] = self.choice
        elif self.choice not in choices:
            choices.append(self.choice)

    def render(self) -> str:
        return (
            f"{self.name} retrains {self.feature_name}: {self.previous_name} becomes "
            f"{self.choice_name} ({self.pick})."
        )


@dataclass(frozen=True)
class ExecutionPrepared(GameEvent):
    """A character spent the preparation time for an execution attack with `weapon`."""

    kind: ClassVar[str] = "combat.execution_prepared"
    hidden: ClassVar[bool] = True

    name: str
    weapon: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.execution_prepared = True
        character.execution_weapon = self.weapon

    def render(self) -> str:
        return f"{self.name} prepares an execution attack with {self.weapon}."


@dataclass(frozen=True)
class ExecutionTaken(GameEvent):
    """An execution attack was made, clearing the preparation."""

    kind: ClassVar[str] = "combat.execution_taken"
    hidden: ClassVar[bool] = True

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.execution_prepared = False
        character.execution_weapon = ""

    def render(self) -> str:
        return f"{self.name} makes an execution attack."


@dataclass(frozen=True)
class GrappleStarted(GameEvent):
    """One character grapples another. Both carry the grappled condition, and both are linked
    until GrappleEnded."""

    kind: ClassVar[str] = "combat.grapple_started"

    holder: str
    target: str
    # Whether the holder also carries the Grappled condition, as WWN does.
    holder_condition: bool = True

    def apply(self, state: CampaignState, event_id: int) -> None:
        holder = state.characters[name_key(self.holder)]
        target = state.characters[name_key(self.target)]
        holder.grappling = target.name
        target.grappled_by = holder.name
        conditioned = (holder, target) if self.holder_condition else (target,)
        for character in conditioned:
            if "grappled" not in character.conditions:
                character.conditions.append("grappled")

    def render(self) -> str:
        return f"{self.holder} grapples {self.target}."


@dataclass(frozen=True)
class GrappleEnded(GameEvent):
    """A grapple ends, freeing both characters and removing the grappled condition."""

    kind: ClassVar[str] = "combat.grapple_ended"

    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        other_name = character.grappling or character.grappled_by
        other = state.characters.get(name_key(other_name)) if other_name else None
        character.grappling = ""
        character.grappled_by = ""
        if "grappled" in character.conditions:
            character.conditions.remove("grappled")
        if other is not None:
            other.grappling = ""
            other.grappled_by = ""
            if "grappled" in other.conditions:
                other.conditions.remove("grappled")

    def render(self) -> str:
        return f"{self.name} breaks free of the grapple."


@dataclass(frozen=True)
class Surprised(GameEvent):
    """A character was caught off guard. They lose `turns` turns, consumed as each of their
    encounter turns ends, or take `initiative` on their initiative roll, or both, as the rule
    set's surprise rule says."""

    kind: ClassVar[str] = "combat.surprised"
    hidden: ClassVar[bool] = True

    name: str
    turns: int = 1
    # The initiative roll mode the surprise applies, such as "disadvantage". Empty when the
    # rule set's surprise costs turns instead.
    initiative: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.surprised_turns = max(character.surprised_turns, self.turns)
        if self.initiative:
            character.surprised_initiative = self.initiative

    def render(self) -> str:
        if self.initiative and not self.turns:
            return f"{self.name} is surprised and has {self.initiative} on initiative."
        return f"{self.name} is surprised and loses {self.turns} turn(s)."


@dataclass(frozen=True)
class TotalDefenseTaken(GameEvent):
    """A character spent a Main action on total defense. `bonus` is added to the armor total until
    the character's next turn, when EncounterTurnBegun restores the armor before the action."""

    kind: ClassVar[str] = "combat.total_defense_taken"

    name: str
    bonus: int

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        if character.total_defense or self.bonus <= 0:
            return
        character.total_defense_armor = character.armor
        character.total_defense = True
        character.armor += self.bonus
        encounter = state.encounter
        if encounter is not None:
            _count_attack_action(encounter, state, self.name)

    def render(self) -> str:
        return f"{self.name} takes total defense; armor rises by {self.bonus} until the next turn."


@dataclass(frozen=True)
class TemporaryDefenseTaken(GameEvent):
    """A feature added its bonus to the character's armor for a short time, such as the Shield
    spell. The bonus lasts until the character's next turn begins, when EncounterTurnBegun
    removes it, or until the encounter ends. A rest also removes it."""

    kind: ClassVar[str] = "combat.temporary_defense_taken"
    hidden: ClassVar[bool] = True

    name: str
    bonus: int
    source: str = ""
    # Damage sources warded off for the same short time, such as Magic Missile under Shield.
    immunities: tuple[str, ...] = ()

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        if self.bonus <= 0 and not self.immunities:
            return
        if self.bonus > 0:
            character.temporary_defense += self.bonus
            character.armor += self.bonus
        for immunity in self.immunities:
            if immunity not in character.temporary_immunities:
                character.temporary_immunities.append(immunity)

    def render(self) -> str:
        source = f" from {self.source}" if self.source else ""
        return f"{self.name} gains {self.bonus} armor{source} until their next turn."


@dataclass(frozen=True)
class TemporaryHitPointsChanged(GameEvent):
    """A character's temporary hit point pool changed. Temporary hit points absorb damage before
    the character's own hit points and do not stack; a grant keeps the larger pool."""

    kind: ClassVar[str] = "combat.temporary_hit_points"
    hidden: ClassVar[bool] = True

    name: str
    amount: int
    source: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].temporary_hp = max(0, self.amount)

    def render(self) -> str:
        source = f" from {self.source}" if self.source else ""
        return f"{self.name} has {self.amount} temporary hit points{source}."


@dataclass(frozen=True)
class Struck(GameEvent):
    """A hit on a character after armor. `harm` is what each stat loses: hit points take what they
    can, and any overflow comes off the stat named by `save`, which the target must then save
    against. Under the "roll_vs_defense" hit mode a blow that fails to reach the target's defense
    is a miss: `hit` is false, `to_hit` is the attack roll, and no harm is done, unless the rule
    set's shock does harm on a miss, which `shock` is. `defeats` is set when the harm took the
    stat that decides defeat to 0; `status` is where that leaves the character."""

    kind: ClassVar[str] = "combat.struck"

    name: str
    attacker: str
    weapon: str
    raw: int
    armor: int
    harm: dict[str, int]
    save: str | None = None
    modifier: str = ""
    rolled: str = ""
    hit: bool = True
    to_hit: int | None = None
    # The shock a miss still did, which is part of `harm` above.
    shock: int = 0
    # The weapon mastery property that applied, and the harm its Graze did on a miss.
    mastery: str = ""
    graze: int = 0
    # The encounter round in which a shield turned this blow's Shock aside.
    shield_round: int = 0
    defeats: bool = False
    status: str = ""
    # How the hit roll, damage roll, and Shock reached their totals, when the engine recorded them.
    # Older events carry none, so the Log falls back to its original wording.
    hit_breakdown: dict[str, Any] | None = None
    damage_breakdown: dict[str, Any] | None = None
    shock_breakdown: dict[str, Any] | None = None
    critical: bool = False
    # True when the blow was struck as a reaction, such as an opportunity attack.
    reaction: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        for stat, amount in self.harm.items():
            character.harm[stat] = character.harm.get(stat, 0) + amount
        if self.save is not None:
            character.save_due = self.save
        if self.shield_round:
            character.shock_blocked_round = self.shield_round
        if self.defeats:
            character.defeated = True
            if character.fell_day is None:
                character.fell_day = state.clock.day

    def render(self) -> str:
        taken = sum(self.harm.values())
        weapon = f"{self.weapon} ({self.modifier})" if self.modifier else self.weapon
        if self.reaction:
            weapon = f"{weapon} (opportunity attack)"
        strike = f"{self.attacker}'s {weapon}"
        if not self.hit:
            text = f"{strike} misses {self.name}"
            if self.hit_breakdown:
                text += f" ({breakdown_text(self.hit_breakdown)})"
            elif self.to_hit is not None:
                text += f" (rolled {self.to_hit})"
            text += "."
            if self.shield_round:
                text += " A shield turns the shock aside."
            if self.shock:
                text += f" The shock still does {taken} harm"
                if self.shock_breakdown:
                    text += f" ({breakdown_text(self.shock_breakdown)})"
                stats = ", ".join(_stat_label(stat) for stat in self.harm)
                if stats:
                    text += f" to {stats}"
                text += "."
            elif self.graze:
                text += f" Graze still deals {self.graze} harm."
            if self.defeats:
                text += f" {self.name} is {self.status}."
            return text
        text = f"{strike} hits {self.name}"
        if self.critical:
            text += " in a critical hit"
        if self.hit_breakdown:
            text += f" ({breakdown_text(self.hit_breakdown)})"
        text += f" for {self.raw}"
        if self.damage_breakdown:
            text += f" ({breakdown_text(self.damage_breakdown)})"
        if self.armor:
            text += f", {self.armor} absorbed by armor"
        text += f"; {self.name} takes {taken} harm."
        if self.rolled:
            text += f" {self.rolled}"
        if self.save is not None:
            text += f" A {self.save.upper()} save is due."
        if self.defeats:
            text += f" {self.name} is {self.status}."
        return text


@dataclass(frozen=True)
class SaveRolled(GameEvent):
    """A save against a stat. A failed save defeats the character, leaving it `status`. A
    failed critical save on a large group leaves it to the GM's decision instead."""

    kind: ClassVar[str] = "combat.save_rolled"

    name: str
    stat: str
    roll: int
    score: int
    passed: bool
    status: str = ""
    critical: bool = False
    # A feature reaction that changed the save and leaves no use to record, such as Lucky.
    reaction: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        if character.save_due == self.stat:
            character.save_due = None
        if not self.passed:
            if self.critical:
                character.critical_due = True
            else:
                character.defeated = True
                if character.fell_day is None:
                    character.fell_day = state.clock.day

    def render(self) -> str:
        result = "succeeds" if self.passed else "fails"
        text = f"{self.name} rolls {self.roll} on a {_stat_label(self.stat)} save of {self.score} and {result}."
        if not self.passed and self.critical:
            text += f" {self.name} is broken, and the GM decides whether it is defeated or flees."
        elif not self.passed:
            text += f" {self.name} is {self.status}."
        if self.reaction:
            text += f" {self.reaction}"
        return text


@dataclass(frozen=True)
class GroupBreakResolved(GameEvent):
    """The GM's decision after a large group's critical save failed. `outcome` is
    "defeat", leaving it `status`, or "flee", breaking it up so its members run from the fight."""

    kind: ClassVar[str] = "combat.group_break_resolved"

    name: str
    outcome: str
    status: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.critical_due = False
        if self.outcome == "defeat":
            character.defeated = True
            if character.fell_day is None:
                character.fell_day = state.clock.day
        else:
            character.fled = True

    def render(self) -> str:
        if self.outcome == "defeat":
            return f"{self.name} is {self.status}."
        return f"{self.name} breaks up, and its members flee the fight."


@dataclass(frozen=True)
class TablesRolled(GameEvent):
    """The GM rolled on one or more dice tables. Each roll records its table, name, roll, and
    result."""

    kind: ClassVar[str] = "dice.tables_rolled"
    hidden: ClassVar[bool] = True

    rolls: list[dict[str, Any]]

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        return " ".join(
            f"{roll['name']}: rolls {roll['roll']} and gets {roll['result']}."
            for roll in self.rolls
        )


@dataclass(frozen=True)
class DiceRolled(GameEvent):
    """The GM rolled dice the rules called for, such as a feature die, a Bardic Inspiration
    die, or a monster's recharge. Every die face is recorded so the roll cannot be invented.
    `secret` keeps the line out of the player's default transcript, as when the roll is a hidden
    creature's Stealth or something else the players must not learn yet."""

    kind: ClassVar[str] = "dice.rolled"

    dice: str
    values: list[int]
    total: int
    reason: str = ""
    secret: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        rolled = ", ".join(str(value) for value in self.values)
        text = f"Rolled {self.dice}: {rolled} = {self.total}."
        return f"{text} ({self.reason})" if self.reason else text


@dataclass(frozen=True)
class DungeonEventRolled(GameEvent):
    """A roll on the rule set's dungeon event table. It does not move the day or hour clock."""

    kind: ClassVar[str] = "dungeon.event"
    hidden: ClassVar[bool] = True

    roll: int
    event: str
    text: str
    triggers: list[str]
    reason: str
    minutes: int = 0
    light_out: bool = False
    panicking: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        text = f"Dungeon event ({self.reason}): rolls {self.roll}, {self.event}. {self.text}"
        if self.light_out:
            text += " The party's light goes out."
        if self.panicking:
            text += " They are left in the dark and risk panic."
        return text


@dataclass(frozen=True)
class ReactionRolled(GameEvent):
    kind: ClassVar[str] = "reaction.rolled"
    hidden: ClassVar[bool] = True

    roll: int
    band: str
    reason: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        return f"Reaction ({self.reason}): rolls {self.roll}, {self.band}."


def _why(reason: str) -> str:
    return f" ({reason})" if reason else ""


@dataclass(frozen=True)
class WeatherRolled(GameEvent):
    """A roll on the weather table of the season. `weather` is the catastrophe result when a run
    of catastrophe weather reached the streak; `catastrophe` says so, and `extreme` says the roll
    itself landed on the catastrophe weather."""

    kind: ClassVar[str] = "wilderness.weather_rolled"
    hidden: ClassVar[bool] = True

    day: int
    season: str
    roll: int
    weather: str
    catastrophe: bool = False
    extreme: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.weather_day = self.day
        # A Catastrophic day ends the run, so the next Extreme starts a new one.
        if self.catastrophe or not self.extreme:
            state.weather_streak = 0
        else:
            state.weather_streak += 1

    def render(self) -> str:
        return f"Weather (day {self.day}, {self.season}): rolls {self.roll}, {self.weather}."


@dataclass(frozen=True)
class SeasonSet(GameEvent):
    """The season the campaign starts in. The wilderness calendar counts its days from here."""

    kind: ClassVar[str] = "wilderness.season_set"
    hidden: ClassVar[bool] = True

    season: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.start_season = self.season

    def render(self) -> str:
        return f"The campaign starts in {self.season}."


@dataclass(frozen=True)
class WildernessEventRolled(GameEvent):
    """A roll on the Wilderness Events table during a Wilderness Action. It does not move the clock."""

    kind: ClassVar[str] = "wilderness.event_rolled"
    hidden: ClassVar[bool] = True

    action: str
    roll: int
    event: str
    text: str
    night: bool
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        night = " at night" if self.night else ""
        return (
            f"Wilderness event ({self.action}{night}{_why(self.reason)}): "
            f"rolls {self.roll}, {self.event}. {self.text}"
        )


# Kept so logs written by earlier supply and camp actions still replay. New watches log WildernessEffectApplied.
@dataclass(frozen=True)
class SupplyGathered(GameEvent):
    """Rations found by a Supply action. The die that sets the find has `sides` faces."""

    kind: ClassVar[str] = "wilderness.supply_gathered"
    hidden: ClassVar[bool] = True

    rations: int
    sides: int
    party_size: int
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        return f"Supplies{_why(self.reason)}: found {self.rations} ration(s) on a d{self.sides}."


@dataclass(frozen=True)
class CampMade(GameEvent):
    kind: ClassVar[str] = "wilderness.camp_made"
    hidden: ClassVar[bool] = True

    party_size: int
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        return f"Camp made{_why(self.reason)} for a party of {self.party_size}."


@dataclass(frozen=True)
class WildernessEffectApplied(GameEvent):
    """One declarative effect from the rule set's wilderness hooks, applied to the party.
    `do` names the kind of effect and `text` says what it did."""

    kind: ClassVar[str] = "wilderness.effect_applied"
    hidden: ClassVar[bool] = True

    action: str
    do: str
    text: str
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        return f"Wilderness effect ({self.action}{_why(self.reason)}): {self.text}"


@dataclass(frozen=True)
class LostRolled(GameEvent):
    """A lost check on a path. `roll` is None when the path can never lose the party."""

    kind: ClassVar[str] = "wilderness.lost_rolled"
    hidden: ClassVar[bool] = True

    path: str
    roll: int | None
    lost: bool
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        if self.roll is None:
            return f"Path {self.path}{_why(self.reason)}: never lost."
        verdict = "lost" if self.lost else "not lost"
        return f"Path {self.path}{_why(self.reason)}: rolls {self.roll}, {verdict}."


@dataclass(frozen=True)
class ArmorSet(GameEvent):
    """A character's armor total changed. The character sheet and inventory tab already show the
    total, so the transcript does not announce it; the log line stays available as a hidden
    event."""

    kind: ClassVar[str] = "combat.armor_set"
    hidden: ClassVar[bool] = True

    name: str
    armor: int

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].armor = self.armor

    def render(self) -> str:
        return f"{self.name}'s armor is now {self.armor}."


@dataclass(frozen=True)
class DefenseEquipmentSet(GameEvent):
    """The armor and shield a character has equipped by explicit choice. Internal, so it adds no
    Log line of its own. `armor` is not changed here; ArmorSet still sets the armor total."""

    kind: ClassVar[str] = "combat.defense_equipment_set"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    name: str
    equipped_armor: str = ""
    equipped_armor_value: int = 0
    equipped_shield: str = ""
    equipped_shield_value: int = 0
    shield_mode: str = "shield"
    shield_bonus: int = 0
    innate_defense: int = 0
    defense_adjustment: int = 0

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.equipped_armor = self.equipped_armor
        character.equipped_armor_value = self.equipped_armor_value
        character.equipped_shield = self.equipped_shield
        character.equipped_shield_value = self.equipped_shield_value
        character.shield_mode = self.shield_mode or "shield"
        character.shield_bonus = self.shield_bonus
        character.innate_defense = self.innate_defense
        character.defense_adjustment = self.defense_adjustment
        character.defense_tracked = True


@dataclass(frozen=True)
class InvincibilitySet(GameEvent):
    """A debug buff on a player character. While it holds, no harm reaches the character. Turning
    it on cancels a save the character owes, since no harm can make it due."""

    kind: ClassVar[str] = "combat.invincibility_set"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    name: str
    active: bool

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.invincible = self.active
        if self.active:
            character.save_due = None

    def render(self) -> str:
        return f"{self.name} is {'invincible' if self.active else 'no longer invincible'}."


@dataclass(frozen=True)
class DebugStatSet(GameEvent):
    """A debug setting of a player character's current score for one stat, by recording the harm
    that leaves it at `remaining`. Internal, so the GM does not see it."""

    kind: ClassVar[str] = "combat.debug_stat_set"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    name: str
    stat: str
    remaining: int

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.harm[self.stat] = max(0, character.stats.get(self.stat, 0) - self.remaining)

    def render(self) -> str:
        return f"{self.name}'s {_stat_label(self.stat)} is set to {self.remaining}."


@dataclass(frozen=True)
class DebugCurrencyAdded(GameEvent):
    """A debug grant of the rule set's currency, for testing purchases before the game has a way to
    earn it. Internal, so the GM does not see it."""

    kind: ClassVar[str] = "character.debug_currency_added"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    name: str
    item: str
    amount: int

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.currency[self.item] = character.currency.get(self.item, 0) + self.amount

    def render(self) -> str:
        return f"{self.name} is given {self.amount} {self.item} from the debug panel."


@dataclass(frozen=True)
class DebugInjectionSet(GameEvent):
    """A one-shot fault the debug panel forces into the next GM turn: a tool call run just before
    the narration, or text that replaces it."""

    kind: ClassVar[str] = "debug.injection_set"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    mode: str
    tool: str = ""
    arguments: str = "{}"
    text: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.debug_injection = DebugInjection(
            mode=self.mode, tool=self.tool, arguments=self.arguments, text=self.text
        )


@dataclass(frozen=True)
class DebugInjectionCleared(GameEvent):
    """The pending debug injection was taken by a turn, or removed from the debug panel."""

    kind: ClassVar[str] = "debug.injection_cleared"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.debug_injection = None


@dataclass(frozen=True)
class DebugInjectionRan(GameEvent):
    """A debug-injected tool call and its result, added to the open turn so the narration and the
    review see the wrong action exactly as if the GM had made it."""

    kind: ClassVar[str] = "debug.injection_ran"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    tool: str
    messages: list[dict[str, Any]]
    context: list[dict[str, str]]

    def apply(self, state: CampaignState, event_id: int) -> None:
        turn = _open_turn(state)
        turn.messages.extend(self.messages)
        turn.context.extend(_parts(self.context))


@dataclass(frozen=True)
class EffectNoted(GameEvent):
    """A rule effect with no mechanical change, such as a location roll or a choice the GM narrates."""

    kind: ClassVar[str] = "effect.noted"
    hidden: ClassVar[bool] = True

    name: str
    text: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        return f"{self.name}: {self.text}"


@dataclass(frozen=True)
class ReactionUsed(GameEvent):
    """A feature reaction changed a roll. The use counts against the reaction's limit until its
    reset label clears it."""

    kind: ClassVar[str] = "character.reaction_used"

    name: str
    feature: str
    feature_name: str
    reaction: str
    reset: str
    text: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        key = f"{self.reset}:{self.feature}:{self.reaction}"
        character.reaction_uses[key] = character.reaction_uses.get(key, 0) + 1

    def render(self) -> str:
        return f"{self.name} uses {self.feature_name}: {self.text}"


@dataclass(frozen=True)
class ReactionsReset(GameEvent):
    """The limited reactions carrying a reset label are available again."""

    kind: ClassVar[str] = "character.reactions_reset"
    hidden: ClassVar[bool] = True

    name: str
    reset: str
    label: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        prefix = f"{self.reset}:"
        character.reaction_uses = {
            key: value
            for key, value in character.reaction_uses.items()
            if not key.startswith(prefix)
        }

    def render(self) -> str:
        return f"{self.name}: {self.label or self.reset} reactions reset."


@dataclass(frozen=True)
class MaxChanged(GameEvent):
    """A stat's maximum score changed from `before` to `after`. `cause` says what changed it."""

    kind: ClassVar[str] = "character.max_changed"

    name: str
    stat: str
    before: int
    after: int
    cause: str = ""
    # What to call the value in the log: "maximum" for a stat with a separate current score,
    # empty for a plain score.
    label: str = "maximum"

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].stats[self.stat] = self.after

    def render(self) -> str:
        prefix = f"{self.label} " if self.label else ""
        text = f"{self.name}'s {prefix}{_stat_label(self.stat)} goes from {self.before} to {self.after}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class ConditionAdded(GameEvent):
    kind: ClassVar[str] = "condition.added"

    name: str
    condition: str
    cause: str = ""
    # The creature whose next turn starts ends the condition, such as the attacker for Sap.
    until: str = ""
    # Flat Armor Class bonus the condition gives while held, such as Shield of Faith's +2.
    defense_bonus: int = 0

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.conditions.append(self.condition)
        if self.defense_bonus:
            character.armor += self.defense_bonus
        if self.until:
            character.condition_until[self.condition] = self.until
        else:
            character.condition_until.pop(self.condition, None)

    def render(self) -> str:
        text = f"{self.name} gains the condition {self.condition}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class ConditionEnded(GameEvent):
    kind: ClassVar[str] = "condition.ended"

    name: str
    condition: str
    how: str
    # Flat Armor Class bonus the condition gave while held, so ending it removes the bonus.
    defense_bonus: int = 0

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        if self.condition in character.conditions:
            character.conditions.remove(self.condition)
            if self.defense_bonus:
                character.armor = max(0, character.armor - self.defense_bonus)
        character.condition_until.pop(self.condition, None)

    def render(self) -> str:
        return f"{self.name} no longer has the condition {self.condition} (ended by {self.how})."


@dataclass(frozen=True)
class CounterChanged(GameEvent):
    """A counter a character keeps moved, such as Experience marked or Luck spent. `before` and `after`
    are its values, after the counter's bounds were applied."""

    kind: ClassVar[str] = "counter.changed"

    name: str
    counter: str
    label: str
    before: int
    after: int
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].counters[self.counter] = self.after

    def render(self) -> str:
        text = f"{self.name}'s {self.label} goes from {self.before} to {self.after}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


# How many recent awards the state keeps for the GM's orientation. The award keys are kept
# separately, so trimming the display list never lets an old award be paid again.
MAX_EXPERIENCE_AWARDS = 40


@dataclass(frozen=True)
class ExperienceAwarded(GameEvent):
    """A character gained experience for a challenge the GM paid out. `counter` is the rule set's
    experience counter, `award` is the unique key that keeps one challenge from being paid twice,
    and `encounter` names the encounter pool the award settles, if it settles one."""

    kind: ClassVar[str] = "experience.awarded"

    name: str
    counter: str
    label: str
    before: int
    after: int
    amount: int
    cause: str = ""
    award: str = ""
    encounter: str = ""
    # The campaign day the award was paid, or 0 on a log recorded before the event kept it
    # (BACKWARDS-COMPATIBILITY: 5).
    day: int = 0

    def apply(self, state: CampaignState, event_id: int) -> None:
        key = name_key(self.name)
        character = state.characters[key]
        character.counters[self.counter] = self.after
        if self.award:
            state.experience_award_keys.setdefault(key, set()).add(self.award)
        day = self.day or state.clock.day
        state.experience_amounts.setdefault(key, {}).setdefault(day, set()).add(self.amount)
        state.experience_awards.append(
            ExperienceAward(
                name=character.name,
                amount=self.amount,
                cause=self.cause,
                day=day,
                counter=self.counter,
                award=self.award,
                encounter=self.encounter,
            )
        )
        if len(state.experience_awards) > MAX_EXPERIENCE_AWARDS:
            del state.experience_awards[:-MAX_EXPERIENCE_AWARDS]
        pool = state.encounter_experience.get(self.encounter) if self.encounter else None
        if pool is not None:
            pool.awarded.add(key)
            if not pool.unpaid():
                state.encounter_experience.pop(self.encounter, None)

    def render(self) -> str:
        text = f"{self.name} gains {self.amount} {self.label.lower()}"
        if self.cause:
            text += f" for {self.cause}"
        return f"{text} ({self.label} now {self.after})."


@dataclass(frozen=True)
class ClassLevelsChanged(GameEvent):
    """A character's class levels changed, such as gaining a level in a new class. `levels`
    maps each class id to its level in that class, and `hit_dice` maps each die type to the
    dice available."""

    kind: ClassVar[str] = "character.class_levels"

    name: str
    levels: dict[str, int]
    hit_dice: dict[str, int] = field(default_factory=dict)
    class_names: dict[str, str] = field(default_factory=dict)

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.class_levels = dict(self.levels)
        character.hit_dice_pools = dict(self.hit_dice)

    def render(self) -> str:
        parts = [
            f"{self.class_names.get(class_id, class_id)} {level}"
            for class_id, level in self.levels.items()
        ]
        return f"{self.name} is now {', '.join(parts)}."


@dataclass(frozen=True)
class AdvancementTaken(GameEvent):
    """A character spent an Advancement on an option. `stat` is the stat the option raised, or ""."""

    kind: ClassVar[str] = "character.advancement_taken"

    name: str
    option: str
    label: str
    stat: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        taken = state.characters[name_key(self.name)].advancements_taken
        taken[self.option] = taken.get(self.option, 0) + 1

    def render(self) -> str:
        return f"{self.name} takes the Advancement {self.label}" + (
            f" ({_stat_label(self.stat)})." if self.stat else "."
        )


@dataclass(frozen=True)
class HitDicePoolsSet(GameEvent):
    """A rest restored the character's Hit Point Dice, by die type."""

    kind: ClassVar[str] = "character.hit_dice_pools"
    hidden: ClassVar[bool] = True

    name: str
    pools: dict[str, int]
    # The die spent when this records a spend rather than a rest, such as "d8".
    spent: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].hit_dice_pools = dict(self.pools)

    def render(self) -> str:
        if self.spent:
            return f"{self.name} spends a {self.spent} Hit Point Die."
        return f"{self.name}'s Hit Point Dice are restored."


@dataclass(frozen=True)
class RelationChanged(GameEvent):
    """A character gained or lost a relation with someone, such as a Friend or a Rival."""

    kind: ClassVar[str] = "character.relation_changed"

    name: str
    relation: str
    label: str
    other: str
    added: bool

    def apply(self, state: CampaignState, event_id: int) -> None:
        held = state.characters[name_key(self.name)].relations.setdefault(self.relation, [])
        if self.added:
            held.append(self.other)
        else:
            held.remove(self.other)

    def render(self) -> str:
        if self.added:
            return f"{self.name} makes {self.other} their {self.label}."
        return f"{self.name} is no longer {self.other}'s {self.label}."


@dataclass(frozen=True)
class TallyChanged(GameEvent):
    """A campaign tally moved for one entry, such as a House's points. `before` and `after` are its
    values for the entry."""

    kind: ClassVar[str] = "tally.changed"

    tally: str
    label: str
    entry: str
    entry_label: str
    before: int
    after: int
    cause: str = ""
    # The key that makes this award unique within its tally, or empty for no key.
    award: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.tallies.setdefault(self.tally, {})[self.entry] = self.after
        if self.award:
            state.tally_awards.setdefault(self.tally, set()).add(self.award)
        if self.after > self.before:
            gains = state.tally_gains.setdefault(self.tally, {}).setdefault(self.entry, set())
            gains.add(self.after - self.before)

    def render(self) -> str:
        text = f"{self.entry_label} {self.label} goes from {self.before} to {self.after}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class TallyReset(GameEvent):
    """A tally starts over at the end of a period. `final` holds each entry's total when it ended,
    by entry id, and `labels` names the entries."""

    kind: ClassVar[str] = "tally.reset"

    tally: str
    label: str
    final: dict[str, int]
    labels: dict[str, str]

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.tallies[self.tally] = {}
        state.tally_awards.pop(self.tally, None)
        state.tally_gains.pop(self.tally, None)

    def render(self) -> str:
        totals = ", ".join(f"{self.labels[e]} {v}" for e, v in self.final.items())
        return f"{self.label} resets. Final totals: {totals}."


@dataclass(frozen=True)
class FactionAdded(GameEvent):
    """A faction the GM invented, such as a magic-school college. Its points start in `tally`."""

    kind: ClassVar[str] = "faction.added"

    faction_id: str
    name: str
    description: str = ""
    trait: str = ""
    tally: str = ""
    entry: str = ""
    points: int = 0
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.factions[self.faction_id] = Faction(
            id=self.faction_id,
            name=self.name,
            description=self.description,
            trait=self.trait,
            tally=self.tally,
            entry=self.entry,
            points=self.points if not self.tally else 0,
            ref=self.ref,
        )
        if self.tally and self.entry:
            state.tallies.setdefault(self.tally, {})[self.entry] = self.points

    def render(self) -> str:
        trait = f" ({self.trait})" if self.trait else ""
        if not self.tally or not self.entry:
            return f"New faction: {self.name}{trait}."
        return f"New faction: {self.name}{trait}, {self.points} points."


@dataclass(frozen=True)
class FactionPointsChanged(GameEvent):
    """A tally-less faction's points changed. A faction with a tally keeps its points there."""

    kind: ClassVar[str] = "faction.points_changed"

    faction_id: str
    before: int
    after: int
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.get(self.faction_id)
        if faction is not None:
            faction.points = self.after

    def render(self) -> str:
        text = f"Faction points go from {self.before} to {self.after}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class FactionUpdated(GameEvent):
    """A faction's name, description, or trait changed. Its id and tally entry do not."""

    kind: ClassVar[str] = "faction.updated"

    faction_id: str
    name: str
    description: str = ""
    trait: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.get(self.faction_id)
        if faction is not None:
            faction.name = self.name
            faction.description = self.description
            faction.trait = self.trait

    def render(self) -> str:
        return f"Faction {self.name} is updated."


@dataclass(frozen=True)
class FactionRemoved(GameEvent):
    """A faction disbands and its cup entry is removed."""

    kind: ClassVar[str] = "faction.removed"

    faction_id: str
    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.pop(self.faction_id, None)
        if faction is not None:
            state.tallies.get(faction.tally, {}).pop(faction.entry, None)
            state.tally_gains.get(faction.tally, {}).pop(faction.entry, None)

    def render(self) -> str:
        return f"The faction {self.name} disbands."


@dataclass(frozen=True)
class FactionAssetAdded(GameEvent):
    """A faction buys an asset. Its stats are resolved from the rule set's definition now, so a
    later content change does not alter the campaign's record of what it owns."""

    kind: ClassVar[str] = "faction.asset_added"

    faction_id: str
    asset_id: str
    asset_kind: str
    name: str
    category: str
    hp_max: int
    hp: int
    magic: str
    attack: str = ""
    counter: str = ""
    qualities: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.get(self.faction_id)
        if faction is None:
            return
        faction.assets[self.asset_id] = FactionAsset(
            id=self.asset_id,
            kind=self.asset_kind,
            name=self.name,
            category=self.category,
            hp_max=self.hp_max,
            hp=max(0, min(self.hp, self.hp_max)),
            magic=self.magic,
            attack=self.attack,
            counter=self.counter,
            qualities=list(self.qualities),
            notes=list(self.notes),
            ref=self.ref,
        )

    def render(self) -> str:
        return f"New faction asset: {self.name} ({self.category})."


@dataclass(frozen=True)
class FactionAssetUpdated(GameEvent):
    """A faction asset's name, hit points, notes, or qualities changed. The event stores the full
    resolved values, so replay does not depend on the earlier event's contents."""

    kind: ClassVar[str] = "faction.asset_updated"

    faction_id: str
    asset_id: str
    name: str
    hp: int
    notes: list[str] = field(default_factory=list)
    qualities: list[str] = field(default_factory=list)

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.get(self.faction_id)
        if faction is None:
            return
        asset = faction.assets.get(self.asset_id)
        if asset is None:
            return
        asset.name = self.name
        asset.hp = max(0, min(self.hp, asset.hp_max))
        asset.notes = list(self.notes)
        asset.qualities = list(self.qualities)

    def render(self) -> str:
        return f"Faction asset {self.name} is updated."


@dataclass(frozen=True)
class FactionAssetRemoved(GameEvent):
    """A faction asset is destroyed or disbanded."""

    kind: ClassVar[str] = "faction.asset_removed"

    faction_id: str
    asset_id: str
    name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.get(self.faction_id)
        if faction is not None:
            faction.assets.pop(self.asset_id, None)

    def render(self) -> str:
        return f"The faction asset {self.name} is lost."


@dataclass(frozen=True)
class FactionAssetActed(GameEvent):
    """A faction asset used its action for the current faction turn. It cannot act again until
    the faction takes another turn. The Factions tab shows the readiness, so the transcript does
    not announce the bookkeeping."""

    kind: ClassVar[str] = "faction.asset_acted"
    hidden: ClassVar[bool] = True

    faction_id: str
    asset_id: str
    name: str = ""
    note: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.get(self.faction_id)
        if faction is None:
            return
        asset = faction.assets.get(self.asset_id)
        if asset is None:
            return
        asset.acted_turn = faction.turn
        if self.note:
            asset.notes.append(self.note)

    def render(self) -> str:
        text = f"{self.name or 'A faction asset'} acts this faction turn"
        return f"{text} ({self.note})." if self.note else f"{text}."


@dataclass(frozen=True)
class FactionAssetDamaged(GameEvent):
    """A faction asset lost hit points, never below zero."""

    kind: ClassVar[str] = "faction.asset_damaged"

    faction_id: str
    asset_id: str
    amount: int
    name: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.get(self.faction_id)
        if faction is None:
            return
        asset = faction.assets.get(self.asset_id)
        if asset is not None:
            asset.hp = max(0, asset.hp - self.amount)

    def render(self) -> str:
        return f"{self.name or 'A faction asset'} takes {self.amount} damage."


@dataclass(frozen=True)
class FactionAssetRepaired(GameEvent):
    """A faction asset regained hit points, never above its maximum."""

    kind: ClassVar[str] = "faction.asset_repaired"

    faction_id: str
    asset_id: str
    amount: int
    name: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.get(self.faction_id)
        if faction is None:
            return
        asset = faction.assets.get(self.asset_id)
        if asset is not None:
            asset.hp = min(asset.hp_max, asset.hp + self.amount)

    def render(self) -> str:
        return f"{self.name or 'A faction asset'} is repaired for {self.amount} hit points."


@dataclass(frozen=True)
class FactionTurnTaken(GameEvent):
    """A faction began its next turn. Every asset that acted in an earlier turn is ready again.
    The Factions tab shows the turn, so the transcript does not announce the bookkeeping."""

    kind: ClassVar[str] = "faction.turn_taken"
    hidden: ClassVar[bool] = True

    faction_id: str
    turn: int
    name: str = ""
    note: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        faction = state.factions.get(self.faction_id)
        if faction is not None:
            faction.turn = self.turn

    def render(self) -> str:
        text = f"{self.name or 'The faction'} begins faction turn {self.turn}"
        return f"{text} ({self.note})." if self.note else f"{text}."


@dataclass(frozen=True)
class FeatureUsed(GameEvent):
    """A feature changed something outside a roll, such as Empowered Sorcery rerolling a
    spell's damage dice. A reaction on a roll shows its own text on that roll instead."""

    kind: ClassVar[str] = "character.feature_used"

    name: str
    feature: str
    feature_name: str
    text: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        return (
            f"{self.name} uses {self.feature_name}: {self.text}"
            if self.text
            else (f"{self.name} uses {self.feature_name}.")
        )


@dataclass(frozen=True)
class FeatureLearned(GameEvent):
    """A character learns a feature, such as a spell, that the rule set's Advancements teach."""

    kind: ClassVar[str] = "character.feature_learned"

    name: str
    feature: str
    feature_name: str
    cause: str = ""
    repeat: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.features[self.feature] = (
            character.features.get(self.feature, 0) + 1 if self.repeat else 1
        )

    def render(self) -> str:
        text = f"{self.name} learns {self.feature_name}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class CustomFeatureCreated(GameEvent):
    """A character invents a feature, such as a researched spell, potion, or enchantment. The
    feature is kept on the character and learned at once, so it needs no matching rule-set
    definition."""

    kind: ClassVar[str] = "character.custom_feature_created"

    name: str
    feature_id: str
    feature_name: str
    feature_type: str
    description: str
    tag: str = ""
    rank: int = 0
    subject: str = ""
    base: str = ""
    mods: list[str] = field(default_factory=list)
    stress: int = 0
    cause: str = ""
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        feature = CustomFeature(
            id=self.feature_id,
            name=self.feature_name,
            feature_type=self.feature_type,
            description=self.description,
            tag=self.tag,
            rank=self.rank,
            subject=self.subject,
            base=self.base,
            mods=list(self.mods),
            stress=self.stress,
            cause=self.cause,
            ref=self.ref,
        )
        character.custom_features[feature.id] = feature
        character.features[feature.id] = 1

    def render(self) -> str:
        text = f"{self.name} invents {self.feature_name}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class CustomFeatureUpdated(GameEvent):
    """A character's invented feature changes. Only the fields given are replaced."""

    kind: ClassVar[str] = "character.custom_feature_updated"

    name: str
    feature_id: str
    feature_name: str | None = None
    description: str | None = None
    tag: str | None = None
    rank: int | None = None
    subject: str | None = None
    base: str | None = None
    mods: list[str] | None = None
    stress: int | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        feature = character.custom_features.get(self.feature_id)
        if feature is None:
            return
        for key in (
            "feature_name",
            "description",
            "tag",
            "rank",
            "subject",
            "base",
            "mods",
            "stress",
        ):
            value = getattr(self, key)
            if value is not None:
                setattr(feature, "name" if key == "feature_name" else key, value)

    def render(self) -> str:
        name = self.feature_name or self.feature_id
        return f"{self.name} refines {name}."


@dataclass(frozen=True)
class CustomFeatureRemoved(GameEvent):
    """A character's invented feature is given up, lost, or refuted."""

    kind: ClassVar[str] = "character.custom_feature_removed"

    name: str
    feature_id: str
    feature_name: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.custom_features.pop(self.feature_id, None)
        character.features.pop(self.feature_id, None)

    def render(self) -> str:
        return f"{self.name} loses {self.feature_name}."


@dataclass(frozen=True)
class CustomContentSaved(GameEvent):
    """The GM invented or revised one JSON content definition for this campaign."""

    kind: ClassVar[str] = "campaign.custom_content_saved"
    hidden: ClassVar[bool] = True

    definition: dict[str, Any]
    created: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        data = copy.deepcopy(self.definition)
        state.custom_content[f"{data['type']}:{data['id']}"] = data

    def render(self) -> str:
        data = self.definition
        verb = "defines" if self.created else "revises"
        return f"The GM {verb} custom {data['type']} {data['id']}."


@dataclass(frozen=True)
class CustomContentRemoved(GameEvent):
    """The GM removed one custom content definition from this campaign."""

    kind: ClassVar[str] = "campaign.custom_content_removed"
    hidden: ClassVar[bool] = True

    content_type: str
    content_id: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.custom_content.pop(f"{self.content_type}:{self.content_id}", None)

    def render(self) -> str:
        return f"The GM removes custom {self.content_type} {self.content_id}."


@dataclass(frozen=True)
class SourceDocumentAdded(GameEvent):
    """The owner added a source document to the campaign. Hidden from the player transcript
    because a source's name can spoil an adventure; the next GM turn reads it as a change."""

    kind: ClassVar[str] = "campaign.document_added"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    name: str
    document_kind: str = "text"
    characters: int = 0

    def render(self) -> str:
        return (
            f'Source document "{self.name}" ({self.document_kind}, '
            f"{self.characters:,} characters) was added."
        )


@dataclass(frozen=True)
class SourceDocumentRemoved(GameEvent):
    """The owner removed a source document from the campaign. Hidden like the addition."""

    kind: ClassVar[str] = "campaign.document_removed"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    name: str
    document_kind: str = "text"

    def render(self) -> str:
        return f'Source document "{self.name}" was removed.'


@dataclass(frozen=True)
class StartingItemsTransferred(GameEvent):
    """Move starting item features out of the sheet before adding their inventory items."""

    kind: ClassVar[str] = "character.starting_items_transferred"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    name: str
    features: list[str]

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        for feature in self.features:
            del character.features[feature]


@dataclass(frozen=True)
class PeriodEnded(GameEvent):
    """A stretch of play, such as a school year, ended for every character at once."""

    kind: ClassVar[str] = "period.ended"

    period: str
    label: str

    def render(self) -> str:
        return f"The {self.label} ends."


@dataclass(frozen=True)
class InjuryGained(GameEvent):
    """An injury from the Injuries table. `roll` is the table entry it came from."""

    kind: ClassVar[str] = "injury.gained"

    name: str
    injury: str
    roll: int
    text: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].injuries.append(self.injury)

    def render(self) -> str:
        text = f"{self.name} gains the injury {self.injury} (Injuries table {self.roll})."
        return f"{text} {self.text}" if self.text else text


@dataclass(frozen=True)
class Harmed(GameEvent):
    """Harm taken from a hazard rather than an attack, which takes no armor. `defeats` is set
    when it took the stat that
    decides defeat to 0; `status` is where that leaves the character."""

    kind: ClassVar[str] = "combat.harmed"

    name: str
    stat: str
    taken: int
    cause: str = ""
    defeats: bool = False
    status: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        if self.taken:
            character.harm[self.stat] = character.harm.get(self.stat, 0) + self.taken
        if self.defeats:
            character.defeated = True
            if character.fell_day is None:
                character.fell_day = state.clock.day

    def render(self) -> str:
        text = f"{self.name} loses {self.taken} {_stat_label(self.stat)}"
        if self.cause:
            text += f" from {self.cause}"
        text += "."
        if self.defeats:
            text += f" {self.name} is {self.status}."
        return text


@dataclass(frozen=True)
class CharacterSaved(GameEvent):
    """A save made outside a fight, such as one an injury calls for. Unlike SaveRolled, a failure does
    not defeat the character; the effects of a pass or fail are recorded as their own events."""

    kind: ClassVar[str] = "character.saved"

    name: str
    stat: str
    roll: int
    score: int
    passed: bool
    cause: str = ""
    # A feature reaction that changed the save and leaves no use to record, such as Lucky.
    reaction: str = ""
    # A condition made the save fail without a roll, such as paralysis on a Strength save.
    automatic: bool = False
    # The total modifier the roll added, when the rule set records it for the visible summary.
    bonus: int | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        if self.automatic:
            text = (
                f"{self.name} automatically fails a {_stat_label(self.stat)} save "
                f"against DC {self.score}"
            )
            text = f"{text} ({self.cause})" if self.cause else text
            return f"{text}."
        result = "succeeds" if self.passed else "fails"
        if self.bonus is None:
            text = (
                f"{self.name} rolls {self.roll} on a {_stat_label(self.stat)} save "
                f"of {self.score} and {result}"
            )
        else:
            signed = (
                f"+ {self.bonus}"
                if self.bonus > 0
                else f"- {abs(self.bonus)}"
                if self.bonus < 0
                else ""
            )
            roll_text = (
                f"{self.roll} {signed} = {self.roll + self.bonus}"
                if signed
                else str(self.roll)
            )
            text = (
                f"{self.name} rolls {roll_text} on a {_stat_label(self.stat)} save "
                f"against DC {self.score} and {result}"
            )
        text = f"{text} ({self.cause})" if self.cause else text
        if self.reaction:
            return f"{text}. {self.reaction}"
        return f"{text}."


@dataclass(frozen=True)
class MoveMade(GameEvent):
    """A move rolled and landed in one of its bands. The band's effects are recorded as their own
    events, after this one."""

    kind: ClassVar[str] = "move.made"

    name: str
    move: str
    roll: int
    bonus: int
    total: int
    band: str
    text: str = ""
    cause: str = ""
    # The stat the roll added, or "" when the move rolled none.
    stat: str = ""
    # The skill the roll added, the target it was aimed at, and the weapon it used.
    skill: str = ""
    target: str = ""
    weapon: str = ""
    # How the roll reached its total, when the engine recorded it.
    breakdown: dict[str, Any] | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        if self.breakdown:
            text = f"{self.name} makes {self.move}: {breakdown_text(self.breakdown)}, {self.band}"
            if self.text:
                text = f"{text}. {self.text}"
            if self.cause:
                text = f"{text} ({self.cause})"
            return text if text.endswith((".", "!", "?")) else f"{text}."
        sign = f"{self.bonus:+d}" if self.bonus else ""
        text = (
            f"{self.name} makes {self.move}: rolls {self.roll}{sign} for {self.total}, {self.band}"
        )
        if self.text:
            text = f"{text}. {self.text}"
        if self.cause:
            text = f"{text} ({self.cause})"
        return text if text.endswith((".", "!", "?")) else f"{text}."


@dataclass(frozen=True)
class MoveChoiceMade(GameEvent):
    """The player picked one of the costs a move band offered. The choice's effects are recorded
    as their own events, after this one."""

    kind: ClassVar[str] = "move.choice_made"

    name: str
    move: str
    band: str
    choice: str
    label: str = ""
    text: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        chosen = self.label or self.choice
        text = f"{self.name} chooses {chosen} for {self.move} ({self.band})"
        if self.text:
            text = f"{text}. {self.text}"
        return text if text.endswith((".", "!", "?")) else f"{text}."


@dataclass(frozen=True)
class CheckMade(GameEvent):
    """A check rolled outside a move, such as a skill check. `check` is the check's label, and
    `skill`/`skill_name`/`skill_level` identify the skill and its level. `skill_bonus` is what the
    skill added, and `stat`/`stat_name` identify the stat. `bonus` is the whole bonus the roll got,
    and `success` is whether it reached the difficulty."""

    kind: ClassVar[str] = "check.made"
    # A secret check stays in the Log: the roller sees their own dice and outcome, without the
    # cause or the target that would give the secret away.
    secret_hides_row: ClassVar[bool] = False

    name: str
    check: str
    skill: str = ""
    skill_name: str = ""
    skill_level: int = 0
    skill_bonus: int | None = None
    stat: str = ""
    stat_name: str = ""
    roll: int = 0
    bonus: int = 0
    total: int = 0
    difficulty: int = 0
    success: bool = False
    cause: str = ""
    # The individual modifiers behind `bonus`, so the Log can show each one.
    stat_bonus: int = 0
    condition_modifier: int = 0
    situational_modifier: int = 0
    # The check's dice and the faces rolled, and the whole breakdown when the engine recorded it.
    dice: str = ""
    rolls: list[int] = field(default_factory=list)
    breakdown: dict[str, Any] | None = None
    # What worn armor took off the roll, or 0 when nothing did.
    armor_penalty: int = 0
    # A feature reaction that changed the roll and leaves no use to record, such as Lucky
    # rolling it twice. A limited reaction shows its use on its own event instead.
    reaction: str = ""
    # True when the cause or the difficulty must stay out of the player's transcript, as when
    # they name a hidden creature's Stealth. The roller's own dice and outcome still show.
    secret: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        result = "succeeds" if self.success else "fails"
        label = self.check or "check"
        article = "an" if label[:1].casefold() in "aeiou" else "a"
        breakdown = self.breakdown
        if self.secret and breakdown:
            # Drop the target rather than mark the line hidden: the player rolled these dice and
            # may see their own total and outcome, but not what they were measured against.
            breakdown = {
                key: value
                for key, value in breakdown.items()
                if key != "target" and key != "target_label"
            }
        if breakdown:
            text = f"{self.name} makes {article} {label}: {breakdown_text(breakdown)} and {result}"
            if self.cause and not self.secret:
                text = f"{text} ({self.cause})"
            if self.reaction:
                return f"{text}. {self.reaction}"
            return f"{text}."
        sign = f"{self.bonus:+d}" if self.bonus else ""
        used = []
        if self.skill_name:
            skill_bonus = self.skill_level if self.skill_bonus is None else self.skill_bonus
            used.append(f"{self.skill_name} {skill_bonus:+d}")
        if self.stat_name:
            used.append(self.stat_name)
        if self.armor_penalty:
            used.append(f"armor {self.armor_penalty:+d}")
        with_used = f" ({', '.join(used)})" if used else ""
        against = "" if self.secret else f" against difficulty {self.difficulty}"
        text = (
            f"{self.name} makes {article} {label}{with_used}: rolls {self.roll}{sign} "
            f"for {self.total}{against} and {result}"
        )
        if self.cause and not self.secret:
            text = f"{text} ({self.cause})"
        if self.reaction:
            return f"{text}. {self.reaction}"
        return f"{text}."


@dataclass(frozen=True)
class SkillChanged(GameEvent):
    """A character's level in one skill changed from `before` to `after`."""

    kind: ClassVar[str] = "character.skill_changed"

    name: str
    skill: str
    skill_name: str
    before: int
    after: int
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].skills[self.skill] = self.after

    def render(self) -> str:
        if self.before == self.after:
            text = f"{self.name} becomes trained in {self.skill_name} at level {self.after}"
        else:
            text = f"{self.name}'s {self.skill_name} goes from {self.before} to {self.after}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class ClockAdvanced(GameEvent):
    """The campaign clock moved to a new day and part. A player character in a place is there
    at the new time, so the place counts as visited."""

    kind: ClassVar[str] = "clock.advanced"

    day: int
    part: int
    part_name: str
    hour: int = 0
    # The hours this move passed, which count down a dying character's clock.
    elapsed_hours: int = 0
    new_day: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.clock = Clock(day=self.day, part=self.part, hour=self.hour)
        for character in state.characters.values():
            if character.dying_hours is not None:
                character.dying_hours = max(0, character.dying_hours - self.elapsed_hours)
        for character in state.characters.values():
            if character.kind != PC_KIND or character.location is None:
                continue
            key = name_key(character.location)
            if key in state.places:
                state.places[key] = replace(state.places[key], visited_day=self.day)

    def render(self) -> str:
        return f"It is day {self.day}, {self.part_name}."


@dataclass(frozen=True)
class TravelCharged(GameEvent):
    """Travel minutes were charged to the clock. The minutes left over from a whole hour carry to
    the next move."""

    kind: ClassVar[str] = "travel.charged"
    channel: ClassVar[Channel] = Channel.INTERNAL

    minutes: int

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.travel_minutes = self.minutes


@dataclass(frozen=True)
class CharacterDying(GameEvent):
    """A player character is out of action and bleeding out. It dies when `hours` pass unless it
    is stabilized, or sooner when the rule set gives a `rounds` clock and turns pass."""

    kind: ClassVar[str] = "character.dying"

    name: str
    hours: int
    rounds: int | None = None
    cause: str = ""
    # The rule set uses death saves rather than a clock, so the character stays in the turn
    # order until three saves resolve.
    death_saves: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.dying_hours = self.hours
        character.dying_rounds = self.rounds
        character.stable = False
        character.death_saves = self.death_saves
        character.defeated = True
        if character.fell_day is None:
            character.fell_day = state.clock.day

    def render(self) -> str:
        source = f" {self.cause}" if self.cause else ""
        if self.death_saves:
            return f"{self.name} is dying{source}. Death saves decide their fate."
        if self.rounds is not None:
            rounds = f"{self.rounds} round{'' if self.rounds == 1 else 's'}"
            return f"{self.name} is dying{source}. Death comes within {rounds} unless aided."
        hours = f"{self.hours} hour{'' if self.hours == 1 else 's'}"
        return f"{self.name} is dying{source}. Death comes within {hours} unless aided."


@dataclass(frozen=True)
class DyingRoundsPassed(GameEvent):
    """A round passed while a character was dying. At zero rounds the character dies."""

    kind: ClassVar[str] = "character.dying_rounds"

    name: str
    rounds: int

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].dying_rounds = self.rounds

    def render(self) -> str:
        return f"{self.name} has {self.rounds} round{'' if self.rounds == 1 else 's'} left."


@dataclass(frozen=True)
class TimerStarted(GameEvent):
    """A timed effect on a character began, such as a burning torch or a poison. `key` is the
    effect's stable identifier, so a second start replaces the first."""

    kind: ClassVar[str] = "character.timer_started"

    name: str
    key: str
    item: str
    label: str
    until_day: int
    until_part: int
    until_hour: int
    until_text: str
    timer_id: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].timers[self.key] = Timer(
            item=self.item,
            label=self.label,
            until_day=self.until_day,
            until_part=self.until_part,
            until_hour=self.until_hour,
            until_text=self.until_text,
            timer_id=self.timer_id,
        )

    def render(self) -> str:
        label = f" ({self.label})" if self.label else ""
        return f"{self.name} starts {self.item}{label} until {self.until_text}."


@dataclass(frozen=True)
class TimerEnded(GameEvent):
    """A timed effect ended. `expired` says the clock reached its end rather than the GM or an
    effect ending it early."""

    kind: ClassVar[str] = "character.timer_ended"

    name: str
    key: str
    item: str
    label: str = ""
    expired: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].timers.pop(self.key, None)

    def render(self) -> str:
        label = f" ({self.label})" if self.label else ""
        reason = " as its time runs out" if self.expired else ""
        return f"{self.name}'s {self.item}{label} ends{reason}."


@dataclass(frozen=True)
class CharacterStabilized(GameEvent):
    """Aid stopped a dying character's clock. It is still out of action until the GM recovers
    it."""

    kind: ClassVar[str] = "character.stabilized"

    name: str
    by: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.dying_hours = None
        character.dying_rounds = None
        character.stable = True
        character.death_saves = False

    def render(self) -> str:
        source = f" {self.by}." if self.by else ""
        return f"{self.name} is stabilized.{source}"


@dataclass(frozen=True)
class CharacterDied(GameEvent):
    """A character died. The body stays where it fell, with the gear it carried."""

    kind: ClassVar[str] = "character.died"

    name: str
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.dead = True
        character.defeated = True
        character.stable = False
        character.death_saves = False
        if character.fell_day is None:
            character.fell_day = state.clock.day
        character.dying_hours = None
        character.dying_rounds = None

    def render(self) -> str:
        return f"{self.name} dies{f', {self.cause}' if self.cause else ''}."


@dataclass(frozen=True)
class CharacterRevived(GameEvent):
    """A dead character returns to play, such as through Revivify or Raise Dead. The body keeps
    its gear and location; `hp` is the hit points it returns with."""

    kind: ClassVar[str] = "character.revived"

    name: str
    hp: int = 1
    cause: str = ""
    by: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.dead = False
        character.defeated = False
        character.stable = False
        character.death_saves = False
        character.fell_day = None
        character.dying_hours = None
        character.dying_rounds = None
        maximum = int(character.stats.get("hp", self.hp))
        character.harm["hp"] = max(0, maximum - max(0, self.hp))

    def render(self) -> str:
        by = f" by {self.by}" if self.by else ""
        return f"{self.name} returns to life{by} with {self.hp} hit points."


@dataclass(frozen=True)
class CharacterRetired(GameEvent):
    """A character left the story. It is no longer played, and the player creates a new one."""

    kind: ClassVar[str] = "character.retired"

    name: str
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.characters[name_key(self.name)].retired = True

    def render(self) -> str:
        return f"{self.name} leaves the story{f' ({self.cause})' if self.cause else ''}."


@dataclass(frozen=True)
class RestTaken(GameEvent):
    kind: ClassVar[str] = "rest.taken"

    length: str
    full: bool
    interrupted: bool
    reason: str
    day: int
    part: str
    scope: str = "party"
    name: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.rests.append(
            RestRecord(
                day=self.day,
                part=self.part,
                length=self.length,
                full=self.full,
                interrupted=self.interrupted,
                reason=self.reason,
                scope=self.scope,
                name=self.name,
            )
        )
        # A short-lived armor bonus never outlasts a rest.
        resting = (
            [state.characters[name_key(self.name)]]
            if self.name and name_key(self.name) in state.characters
            else list(state.characters.values())
        )
        for character in resting:
            _restore_temporary_defense(character)
            if self.length == "long" and not self.interrupted:
                character.temporary_hp = 0

    def render(self) -> str:
        interrupted = ", interrupted" if self.interrupted else ""
        who = self.name or "The party"
        return f"{who} rests ({self.length}{interrupted}): {self.reason.rstrip('.!? ')}."


@dataclass(frozen=True)
class CurrencyChanged(GameEvent):
    """Money changes hands. `item` is the rule set's currency item, held as a count. The
    balance never goes below zero."""

    kind: ClassVar[str] = "character.currency_changed"

    name: str
    amount: int
    cause: str
    # The currency item id.
    item: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        balance = character.currency.get(self.item, 0) + self.amount
        character.currency[self.item] = max(0, balance)

    def render(self) -> str:
        unit = _currency_label(self.item, self.amount)
        if self.amount < 0:
            return f"{self.name} pays {-self.amount} {unit} for {self.cause}."
        return f"{self.name} gains {self.amount} {unit} from {self.cause}."


# The quick actions a character remembers for ordering and the ones pinned to the action bar.
# Both lists only affect the play workspace.
MAX_QUICK_ACTIONS = 30
MAX_PINNED_ACTIONS = 30


@dataclass(frozen=True)
class QuickActionUsed(GameEvent):
    """A player tapped one of the character's quick actions. The newest-first order is kept on
    the campaign so every device shows the same list; the tap changes no game state."""

    kind: ClassVar[str] = "character.quick_action_used"
    hidden: ClassVar[bool] = True

    name: str
    action: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters.get(name_key(self.name))
        if character is None:
            return
        rest = [entry for entry in character.quick_actions if entry != self.action]
        character.quick_actions = [self.action, *rest][:MAX_QUICK_ACTIONS]

    def render(self) -> None:
        return None


@dataclass(frozen=True)
class QuickActionPinned(GameEvent):
    """A player pinned or unpinned one quick action. Pinned actions fill the action bar above
    the message box, in the order they were pinned."""

    kind: ClassVar[str] = "character.quick_action_pinned"
    hidden: ClassVar[bool] = True

    name: str
    action: str
    pinned: bool = True

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters.get(name_key(self.name))
        if character is None:
            return
        rest = [entry for entry in character.pinned_actions if entry != self.action]
        if self.pinned:
            character.pinned_actions = [*rest, self.action][-MAX_PINNED_ACTIONS:]
        else:
            character.pinned_actions = rest

    def render(self) -> None:
        return None


@dataclass(frozen=True)
class MarkSet(GameEvent):
    """A rule set's hook sets or clears a mark on a character. `value` is any JSON value, and None
    clears the key. `text` is what the event says."""

    kind: ClassVar[str] = "character.mark_set"

    name: str
    key: str
    value: Any
    text: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        marks = state.characters[name_key(self.name)].marks
        if self.value is None:
            marks.pop(self.key, None)
        else:
            marks[self.key] = self.value

    def render(self) -> str:
        return self.text


@dataclass(frozen=True)
class ItemAdded(GameEvent):
    kind: ClassVar[str] = "character.item_added"

    name: str
    item: str
    size: str
    slots: int
    kind_of_item: str = ""
    cause: str = ""
    text: str = ""
    uses: int = 0
    max_uses: int = 0
    damage: str = ""
    rules: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    ready: bool = True
    loaded: int = 0
    capacity: int = 0
    caliber: str = ""
    condition: str = "serviceable"
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.items.append(
            Item(
                name=self.item,
                size=self.size,
                slots=self.slots,
                kind=self.kind_of_item,
                text=self.text,
                damage=self.damage,
                uses=self.uses,
                max_uses=self.max_uses,
                rules=tuple(self.rules),
                flags=tuple(self.flags),
                ready=self.ready,
                loaded=self.loaded,
                capacity=self.capacity,
                caliber=self.caliber,
                condition=self.condition,
                ref=self.ref,
            )
        )

    def render(self) -> str:
        text = f"{self.name} gains {self.item}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class ObjectPlaced(GameEvent):
    """An object is put in a place. A hidden one is kept out of the log's text, so players do not
    read of it before it is found."""

    kind: ClassVar[str] = "object.placed"

    place: str
    contents: str
    item_text: str
    currency: int = 0
    item: str = ""
    item_size: str = ""
    item_slots: int = 0
    hidden: bool = False
    cause: str = ""
    name: str = ""
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.objects[event_id] = WorldObject(
            id=event_id,
            place=self.place,
            contents=self.contents,
            currency=self.currency,
            item=self.item,
            item_text=self.item_text,
            item_size=self.item_size,
            item_slots=self.item_slots,
            hidden=self.hidden,
            name=self.name,
            ref=self.ref,
        )

    def render(self) -> str | None:
        if self.hidden:
            return None
        text = self.contents.rstrip()
        if not text.endswith((".", "!", "?")):
            text += "."
        return f"{text} It is in {self.place}."


@dataclass(frozen=True)
class ObjectTaken(GameEvent):
    """A character takes an object from its place. The currency and item it held are recorded by
    their own events."""

    kind: ClassVar[str] = "object.taken"
    id_refs: ClassVar[dict[str, tuple[str, ...]]] = {"object_id": ("object.placed",)}

    object_id: int
    name: str
    contents: str
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.objects.pop(self.object_id, None)

    def render(self) -> str:
        text = f"{self.name} takes {self.contents}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class ItemUsesSet(GameEvent):
    """Sets a charged item's uses left, after a use or a recharge. `cause` says which."""

    kind: ClassVar[str] = "character.item_uses_set"

    name: str
    item: str
    uses: int
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        for index, held in enumerate(character.items):
            if name_key(held.name) == name_key(self.item):
                spent_on = state.clock if self.cause == "used" else None
                character.items[index] = replace(held, uses=self.uses, spent_on=spent_on)
                return

    def render(self) -> str:
        text = f"{self.name}'s {self.item} has {self.uses} use{'' if self.uses == 1 else 's'} left"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class SpellCast(GameEvent):
    """A spell cast from a source the rule set names, such as a spellbook or a scroll. The cost, if
    any, is recorded as its own event."""

    kind: ClassVar[str] = "magic.spell_cast"

    name: str
    spell: str
    source: str
    model: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        return None

    def render(self) -> str:
        if self.model == "move":
            return f"{self.name} casts {self.spell} with {self.source}."
        return f"{self.name} casts {self.spell} from a {self.source}."


@dataclass(frozen=True)
class ItemReadied(GameEvent):
    """An item is readied or stowed. A stowed item cannot be used until it is readied again."""

    kind: ClassVar[str] = "character.item_readied"

    name: str
    item: str
    ready: bool

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        for index, held in enumerate(character.items):
            if name_key(held.name) == name_key(self.item):
                character.items[index] = replace(held, ready=self.ready)
                return

    def render(self) -> str:
        return f"{self.name} {'readies' if self.ready else 'stows'} {self.item}."


@dataclass(frozen=True)
class ItemRemoved(GameEvent):
    """Removes the first item of the character with this name, and of this kind if one is given."""

    kind: ClassVar[str] = "character.item_removed"

    name: str
    item: str
    kind_of_item: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        for index, held in enumerate(character.items):
            if name_key(held.name) != name_key(self.item):
                continue
            if self.kind_of_item and held.kind != self.kind_of_item:
                continue
            del character.items[index]
            return

    def render(self) -> str:
        return f"{self.name} loses {self.item}."


@dataclass(frozen=True)
class ItemAmmoChanged(GameEvent):
    """A firearm's loaded rounds changed after a shot or a reload."""

    kind: ClassVar[str] = "character.item_ammo_changed"

    name: str
    item: str
    loaded: int
    capacity: int = 0
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        for index, held in enumerate(character.items):
            if name_key(held.name) == name_key(self.item):
                character.items[index] = replace(
                    held, loaded=self.loaded, capacity=self.capacity or held.capacity
                )
                return

    def render(self) -> str:
        capacity = f"/{self.capacity}" if self.capacity else ""
        text = f"{self.name}'s {self.item} has {self.loaded}{capacity} rounds"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class ItemConditionChanged(GameEvent):
    """An item, vehicle, or improvement's condition changed. `target_kind` is item, vehicle, or
    site; `target` is its name or id."""

    kind: ClassVar[str] = "character.item_condition_changed"

    name: str
    item: str
    condition: str
    cause: str = ""
    target_kind: str = "item"
    target: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        if self.target_kind == "vehicle":
            vehicle = state.vehicles.get(alias_key(self.target or self.item))
            if vehicle is not None:
                vehicle.notes.append(f"Condition is {self.condition}.")
            return
        character = state.characters[name_key(self.name)]
        for index, held in enumerate(character.items):
            if name_key(held.name) == name_key(self.item):
                character.items[index] = replace(held, condition=self.condition)
                return

    def render(self) -> str:
        text = f"{self.name}'s {self.item} is {self.condition}"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class SkillPracticed(GameEvent):
    """A skill gained a practice tick, and may have risen a rank."""

    kind: ClassVar[str] = "skill.practiced"

    name: str
    skill: str
    skill_name: str
    ticks: int
    rank_before: int = 0
    rank_after: int = 0
    scene: str = ""
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.practice[self.skill] = self.ticks
        if self.scene:
            character.practice_scene[self.skill] = self.scene
        if self.rank_after != self.rank_before:
            character.skills[self.skill] = self.rank_after

    def render(self) -> str:
        if self.rank_after != self.rank_before:
            return f"{self.name}'s {self.skill_name} rises to rank {self.rank_after}."
        text = f"{self.name} practices {self.skill_name} ({self.ticks} ticks)"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class NpcAgendaSet(GameEvent):
    """The GM recorded what an NPC wants next. It is the GM's private record."""

    kind: ClassVar[str] = "npc.agenda_set"
    hidden: ClassVar[bool] = True
    channel: ClassVar[Channel] = Channel.INTERNAL

    name: str
    agenda: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters.get(name_key(self.name))
        if character is not None:
            character.agenda = self.agenda


@dataclass(frozen=True)
class CampaignClockStarted(GameEvent):
    """A named progress clock began."""

    kind: ClassVar[str] = "campaign_clock.started"

    id: str
    name: str
    definition: str
    segments: int
    filled: int = 0
    visible: bool = True
    description: str = ""
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.campaign_clocks[alias_key(self.id or self.name)] = CampaignClock(
            id=alias_key(self.id or self.name),
            name=self.name,
            definition=self.definition,
            segments=self.segments,
            filled=self.filled,
            visible=self.visible,
            description=self.description,
            ref=self.ref,
        )

    def render(self) -> str:
        return (
            f"{_capitalized(_the_label(self.name))} clock begins at "
            f"{self.filled} of {self.segments}."
        )


@dataclass(frozen=True)
class CampaignClockAdvanced(GameEvent):
    """A named progress clock advanced or was set back."""

    kind: ClassVar[str] = "campaign_clock.advanced"

    id: str
    name: str
    filled: int
    segments: int
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        clock = state.campaign_clocks.get(alias_key(self.id or self.name))
        if clock is None:
            return
        clock.filled = self.filled
        clock.segments = self.segments

    def render(self) -> str:
        text = f"{_capitalized(_the_label(self.name))} clock is {self.filled} of {self.segments}"
        return f"{text} ({self.reason})." if self.reason else f"{text}."


@dataclass(frozen=True)
class CampaignClockEnded(GameEvent):
    """A named progress clock ended or was removed."""

    kind: ClassVar[str] = "campaign_clock.ended"

    id: str
    name: str
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.campaign_clocks.pop(alias_key(self.id or self.name), None)

    def render(self) -> str:
        text = f"{_capitalized(_the_label(self.name))} clock ends"
        return f"{text} ({self.reason})." if self.reason else f"{text}."


@dataclass(frozen=True)
class ThreatAdded(GameEvent):
    """A non-character danger entered play."""

    kind: ClassVar[str] = "threat.added"
    hidden: ClassVar[bool] = True

    id: str
    name: str
    kind_of_threat: str = "zombie"
    definition: str = ""
    description: str = ""
    harm: int = 1
    harm_max: int = 1
    armor: int = 0
    attack: int = 0
    tags: list[str] = field(default_factory=list)
    moves: list[str] = field(default_factory=list)
    magnitude: int = 0
    location: str = ""
    visible: bool = True
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.threats[alias_key(self.id or self.name)] = Threat(
            id=alias_key(self.id or self.name),
            name=self.name,
            kind=self.kind_of_threat,
            definition=self.definition,
            description=self.description,
            harm=self.harm,
            harm_max=self.harm_max,
            armor=self.armor,
            attack=self.attack,
            tags=list(self.tags),
            moves=list(self.moves),
            magnitude=self.magnitude,
            location=self.location,
            visible=self.visible,
            ref=self.ref,
        )

    def render(self) -> str:
        return f"{_indefinite(self.name)} enters the scene."


@dataclass(frozen=True)
class ThreatHarmed(GameEvent):
    """A threat lost harm. At 0 it breaks, flees, or disperses."""

    kind: ClassVar[str] = "threat.harmed"

    id: str
    name: str
    amount: int
    harm: int
    harm_max: int
    cause: str = ""
    broken: bool = False

    def apply(self, state: CampaignState, event_id: int) -> None:
        threat = state.threats.get(alias_key(self.id or self.name))
        if threat is None:
            return
        threat.harm = self.harm
        threat.harm_max = self.harm_max
        threat.broken = self.broken

    def render(self) -> str:
        text = f"{self.name} takes {self.amount} harm ({self.harm} left)"
        if self.broken:
            text = f"{text} and breaks"
        return f"{text} ({self.cause})." if self.cause else f"{text}."


@dataclass(frozen=True)
class ThreatAdvanced(GameEvent):
    """A threat's magnitude or notes changed, such as a horde growing or splitting."""

    kind: ClassVar[str] = "threat.advanced"
    hidden: ClassVar[bool] = True

    id: str
    name: str
    magnitude: int = 0
    note: str = ""
    location: str | None = None

    def apply(self, state: CampaignState, event_id: int) -> None:
        threat = state.threats.get(alias_key(self.id or self.name))
        if threat is None:
            return
        threat.magnitude = self.magnitude
        if self.note:
            threat.notes.append(self.note)
        if self.location is not None:
            threat.location = self.location

    def render(self) -> str:
        text = f"{self.name} is now magnitude {self.magnitude}"
        return f"{text} ({self.note})." if self.note else f"{text}."


@dataclass(frozen=True)
class ThreatRemoved(GameEvent):
    """A threat left play, whether broken, driven off, or gone."""

    kind: ClassVar[str] = "threat.removed"

    id: str
    name: str
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.threats.pop(alias_key(self.id or self.name), None)

    def render(self) -> str:
        text = f"{self.name} is gone"
        return f"{text} ({self.reason})." if self.reason else f"{text}."


@dataclass(frozen=True)
class VehicleAdded(GameEvent):
    """A party vehicle was acquired."""

    kind: ClassVar[str] = "vehicle.added"

    id: str
    name: str
    definition: str = ""
    description: str = ""
    speed: str = ""
    handling: int = 0
    armor: int = 0
    condition: int = 6
    condition_max: int = 6
    fuel: int = 6
    fuel_max: int = 6
    seats: int = 2
    cargo: int = 0
    noise: int = 2
    # How far one point of fuel carries it, in kilometres; 0 for a vehicle that needs none.
    km_per_fuel: int = 0
    # The rule set's travel mode it moves at, such as "car"; empty uses the default.
    travel_mode: str = ""
    # How many slots of each kind the vehicle started with.
    slots: dict[str, int] = field(default_factory=dict)
    location: str = ""
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.vehicles[alias_key(self.id or self.name)] = Vehicle(
            id=alias_key(self.id or self.name),
            name=self.name,
            definition=self.definition,
            description=self.description,
            speed=self.speed,
            handling=self.handling,
            armor=self.armor,
            condition=self.condition,
            condition_max=self.condition_max,
            fuel=self.fuel,
            fuel_max=self.fuel_max,
            seats=self.seats,
            cargo=self.cargo,
            noise=self.noise,
            km_per_fuel=self.km_per_fuel,
            travel_mode=self.travel_mode,
            slots=dict(self.slots),
            location=self.location,
            ref=self.ref,
        )

    def render(self) -> str:
        return f"The party has {_vehicle_label(self.name)}."


@dataclass(frozen=True)
class VehicleUpdated(GameEvent):
    """A vehicle's condition, fuel, or location changed."""

    kind: ClassVar[str] = "vehicle.updated"

    id: str
    name: str
    condition: int | None = None
    condition_max: int | None = None
    fuel: int | None = None
    fuel_max: int | None = None
    location: str | None = None
    note: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        vehicle = state.vehicles.get(alias_key(self.id or self.name))
        if vehicle is None:
            return
        if self.condition is not None:
            vehicle.condition = self.condition
        if self.condition_max is not None:
            vehicle.condition_max = self.condition_max
        if self.fuel is not None:
            vehicle.fuel = self.fuel
        if self.fuel_max is not None:
            vehicle.fuel_max = self.fuel_max
        if self.location is not None:
            vehicle.location = self.location
        if self.note:
            vehicle.notes.append(self.note)

    def render(self) -> str:
        parts: list[str] = []
        if self.condition is not None:
            parts.append(f"condition {self.condition}")
        if self.fuel is not None:
            parts.append(f"fuel {self.fuel}")
        if parts:
            text = f"{_capitalized(_vehicle_label(self.name))} is at " + ", ".join(parts)
            return f"{text} ({self.note})." if self.note else f"{text}."
        if self.note:
            return f"{_capitalized(_vehicle_label(self.name))}: {self.note}"
        return f"{_capitalized(_vehicle_label(self.name))} is changed."


@dataclass(frozen=True)
class VehicleFaultAdded(GameEvent):
    """Something on a vehicle wore out, failed, or was damaged. The fault carries what it
    costs while it lasts, so the vehicle really drives worse until it is repaired."""

    kind: ClassVar[str] = "vehicle.fault_added"

    id: str
    name: str
    fault: str
    fault_name: str
    detail: str = ""
    blocks_travel: bool = False
    wear_per_leg: int = 0
    fuel_per_leg: int = 0
    noise: int = 0
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        vehicle = state.vehicles.get(alias_key(self.id or self.name))
        if vehicle is None:
            return
        if any(fault.id == self.fault for fault in vehicle.faults):
            return
        vehicle.faults.append(
            VehicleFault(
                id=self.fault,
                name=self.fault_name,
                detail=self.detail,
                blocks_travel=self.blocks_travel,
                wear_per_leg=self.wear_per_leg,
                fuel_per_leg=self.fuel_per_leg,
                noise=self.noise,
            )
        )

    def render(self) -> str:
        text = f"{_capitalized(_vehicle_label(self.name))}: {self.fault_name.lower()}."
        costs: list[str] = []
        if self.blocks_travel:
            costs.append("it will not move until it is repaired")
        if self.wear_per_leg:
            costs.append(f"{_quantity(self.wear_per_leg, 'more wear')} a leg")
        if self.fuel_per_leg:
            costs.append(f"{_quantity(self.fuel_per_leg, 'more fuel')} a leg")
        if self.noise:
            costs.append(f"{_quantity(self.noise, 'more noise', 'louder')}")
        if costs:
            text += f" {', '.join(costs).capitalize()}."
        return f"{text} ({self.cause})" if self.cause else text


@dataclass(frozen=True)
class VehicleFaultRepaired(GameEvent):
    """A fault was fixed, so its cost is gone."""

    kind: ClassVar[str] = "vehicle.fault_repaired"

    id: str
    name: str
    fault: str
    fault_name: str
    cause: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        vehicle = state.vehicles.get(alias_key(self.id or self.name))
        if vehicle is None:
            return
        vehicle.faults = [fault for fault in vehicle.faults if fault.id != self.fault]

    def render(self) -> str:
        text = f"{_capitalized(_vehicle_label(self.name))}: {self.fault_name.lower()} is fixed."
        return f"{text} ({self.cause})" if self.cause else text


def _indefinite(name: str) -> str:
    """A name with 'a' or 'an' for a plain noun, or the name as it stands when it already
    carries an article, so 'the straggler' never becomes 'a the straggler'."""
    if name.casefold().startswith(("the ", "a ", "an ")):
        return name
    return f"An {name}" if name[:1].casefold() in "aeiou" else f"A {name}"


def _the_label(name: str) -> str:
    """A name with a definite article, without doubling one it already has, so a clock a GM
    named 'The pack closes in' reads 'The pack closes in clock...', not 'The The pack...'."""
    if name.casefold().startswith(("the ", "a ", "an ")):
        return name
    return f"the {name}"


def _vehicle_label(name: str) -> str:
    """A vehicle's name with a definite article, without doubling one it already has, so
    'The Camper' stays 'the Camper' and 'Bicycle' becomes 'the Bicycle'."""
    if name[:4].casefold() == "the ":
        return "the " + name[4:]
    return f"the {name}"


def _capitalized(text: str) -> str:
    """Uppercase the first letter only, leaving the rest of a name as it is."""
    return text[:1].upper() + text[1:]


def _quantity(count: int, noun: str, adjective: str = "") -> str:
    """A count with its noun, in the Log's voice: 'two more wear a leg'."""
    if adjective:
        return f"{_NUMBER_WORDS.get(count, str(count))} {adjective}"
    return f"{_NUMBER_WORDS.get(count, str(count))} {noun}"


_NUMBER_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six"}


@dataclass(frozen=True)
class VehicleRemoved(GameEvent):
    """A vehicle was lost, sold, or abandoned."""

    kind: ClassVar[str] = "vehicle.removed"

    id: str
    name: str
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.vehicles.pop(alias_key(self.id or self.name), None)

    def render(self) -> str:
        text = f"The party loses the {self.name}"
        return f"{text} ({self.reason})." if self.reason else f"{text}."


@dataclass(frozen=True)
class ImprovementAdded(GameEvent):
    """A shelter improvement began as a project."""

    kind: ClassVar[str] = "improvement.added"

    id: str
    site: str
    improvement: str
    name: str
    target: int = 1
    note: str = ""
    # "site" for a shelter, "vehicle" for fittings on a party vehicle. Older events are a
    # shelter's work.
    owner_kind: str = "site"
    # A vehicle fitting's layout, kept on the project so a fitting the GM invented and one from
    # the rule set's content render the same way.
    description: str = ""
    slot: str = ""
    slots: int = 1
    adds_slots: dict[str, int] = field(default_factory=dict)
    adds_fuel: int = 0
    custom: bool = False
    # The handle the GM names this thing by, stamped by the 5->6
    # conversion and kept from then on.
    ref: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.improvements[alias_key(self.id or self.name)] = SiteImprovement(
            id=alias_key(self.id or self.name),
            site=self.site,
            improvement=self.improvement,
            name=self.name,
            target=self.target,
            owner_kind=self.owner_kind,
            description=self.description,
            slot=self.slot,
            slots=self.slots,
            adds_slots=dict(self.adds_slots),
            adds_fuel=self.adds_fuel,
            custom=self.custom,
        )

    def render(self) -> str:
        place = f"on the {self.site}" if self.owner_kind == "vehicle" else f"at {self.site}"
        return f"Work begins on {self.name} {place}."


@dataclass(frozen=True)
class ImprovementAdvanced(GameEvent):
    """A shelter improvement gained progress or was damaged."""

    kind: ClassVar[str] = "improvement.advanced"

    id: str
    name: str
    progress: int | None = None
    condition: int | None = None
    completed: bool | None = None
    note: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        improvement = state.improvements.get(alias_key(self.id or self.name))
        if improvement is None:
            return
        if self.progress is not None:
            improvement.progress = self.progress
        if self.condition is not None:
            improvement.condition = self.condition
        if self.completed is not None:
            improvement.completed = self.completed
        if self.note:
            improvement.notes.append(self.note)

    def render(self) -> str:
        if self.completed:
            return f"{self.name} is finished."
        text = f"{self.name} is at {self.progress}"
        return f"{text} ({self.note})." if self.note else f"{text}."


@dataclass(frozen=True)
class ImprovementRemoved(GameEvent):
    """A shelter improvement was destroyed or abandoned."""

    kind: ClassVar[str] = "improvement.removed"

    id: str
    name: str
    reason: str = ""

    def apply(self, state: CampaignState, event_id: int) -> None:
        state.improvements.pop(alias_key(self.id or self.name), None)

    def render(self) -> str:
        text = f"{self.name} is lost"
        return f"{text} ({self.reason})." if self.reason else f"{text}."


@dataclass(frozen=True)
class CharacterDrained(GameEvent):
    """Harm takes a stat to 0 outside combat, such as when an over-full inventory drains a stat. It is not
    overflow, so no save is owed."""

    kind: ClassVar[str] = "character.drained"

    name: str
    stat: str
    cause: str

    def apply(self, state: CampaignState, event_id: int) -> None:
        character = state.characters[name_key(self.name)]
        character.harm[self.stat] = character.stats.get(self.stat, 0)

    def render(self) -> str:
        return f"{self.name}'s {_stat_label(self.stat)} drops to 0 ({self.cause})."


def is_hidden(kind: str) -> bool:
    """Whether the player's transcript hides events of this kind. An unknown kind raises KeyError."""
    return EVENT_TYPES[kind].hidden


def event_hidden(event: GameEvent) -> bool:
    """Whether the player's default transcript hides this event: its kind's usual visibility, or
    a single event marked secret whose class hides secret rows, such as a hidden creature's
    Stealth roll. A secret check is not hidden: its render() already leaves out the secret."""
    secret = bool(getattr(event, "secret", False)) and event.secret_hides_row
    return is_hidden(event.kind) or secret
