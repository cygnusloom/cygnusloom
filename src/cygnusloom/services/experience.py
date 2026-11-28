"""Experience the GM awards for a challenge, kept honest.

A challenge is paid once. Every award records what it was for and may carry a unique key, so a
repeat is refused rather than quietly doubling a character's experience. An encounter that ends
leaves its defeated foes and the party who fought them in one pool; the ruleset's tool can then
pay the bestiary experience of those foes, or the total the adventure text states, divided evenly
among the player characters. Hirelings never earn experience of their own; they level with their
employer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import zip_longest
from typing import Any

from sqlmodel import Session, select

from cygnusloom.content.library import CounterRules, LevelUpRules, MonsterTemplate
from cygnusloom.db.models import Event
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    ExperienceAwarded,
    decode,
    load_state,
    name_key,
    record,
)
from cygnusloom.services.state import (
    PC_KIND,
    CampaignState,
    EncounterExperience,
    player_sides,
)

MAX_CAUSE = 200
MAX_AWARD_KEY = 120
MAX_HISTORY = 50


def ending_roster(state: CampaignState) -> dict[str, Any]:
    """Who fell and who fought, captured on `EncounterEnded` so the fight's experience can be
    paid later without guessing from a later state. A foe that fled was not defeated; one that
    surrendered or died was."""
    encounter = state.encounter
    if encounter is None:
        return {}
    party_sides = player_sides(encounter, state)
    defeated: list[str] = []
    creatures: list[str] = []
    party: list[str] = []
    for display in encounter.order:
        character = state.characters.get(name_key(display))
        if character is None:
            continue
        if name_key(encounter.sides.get(name_key(character.name), "")) in party_sides:
            if character.kind == PC_KIND and not character.hireling and not character.out_of_play:
                party.append(character.name)
            continue
        if character.fled:
            continue
        if character.defeated or character.dead or character.surrendered:
            defeated.append(character.name)
            creatures.append(character.creature)
    return {
        "defeated": tuple(defeated),
        "creatures": tuple(creatures),
        "party": tuple(party),
        "location": encounter.location,
    }


def creature_named(monsters: Mapping[str, MonsterTemplate], name: str) -> MonsterTemplate | None:
    """The bestiary statblock whose id or name is `name`, ignoring case, so a stored
    `Character.creature` resolves to its printed experience value."""
    wanted = name.strip().casefold()
    slug = wanted.replace(" ", "-")
    return next(
        (
            monster
            for monster in monsters.values()
            if monster.id.casefold() in (wanted, slug) or monster.name.casefold() == wanted
        ),
        None,
    )


def price_pool(
    pool: EncounterExperience, monsters: Mapping[str, MonsterTemplate]
) -> tuple[int, list[dict[str, Any]], list[str]]:
    """What a defeated band is worth: the bestiary experience of every foe that has a statblock,
    and the names of the foes that do not, so the GM knows what the total leaves out."""
    total = 0
    priced: list[dict[str, Any]] = []
    unpriced: list[str] = []
    for display, creature in zip_longest(pool.defeated, pool.creatures, fillvalue=""):
        template = creature_named(monsters, creature) if creature else None
        if template is None or template.experience <= 0:
            unpriced.append(display)
            continue
        total += template.experience
        priced.append({"foe": display, "creature": template.name, "xp": template.experience})
    return total, priced, unpriced


def party_shares(total: int, party: Sequence[str]) -> list[tuple[str, int]]:
    """Divide a total evenly among the party, giving the remainder one point each to the first
    characters, so no experience is lost to rounding."""
    if not party or total <= 0:
        return []
    share, extra = divmod(total, len(party))
    return [(name, share + (1 if index < extra else 0)) for index, name in enumerate(party)]


def unpaid_pool(state: CampaignState) -> EncounterExperience | None:
    """The oldest encounter pool that still has a party member to pay, or None, so awards are
    claimed in the order the fights happened."""
    for pool in state.encounter_experience.values():
        if pool.unpaid():
            return pool
    return None


def history(
    db: Session,
    campaign_id: int,
    *,
    rules: LevelUpRules,
    query: str = "",
    character: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    """The experience awards recorded for a campaign, newest first. `query` matches words in
    the cause, character, or award key; `character` keeps one character's awards. `limit` is
    clamped to 1-50 so a lookup stays small."""
    count = max(1, min(int(limit), MAX_HISTORY))
    words = " ".join(query.split()).casefold()
    wanted = name_key(character) if character.strip() else ""
    rows = db.exec(
        select(Event)
        .where(Event.campaign_id == campaign_id, Event.kind == ExperienceAwarded.kind)
        .order_by(Event.seq.desc())
    ).all()
    awards: list[dict[str, Any]] = []
    matched = 0
    total = 0
    for row in rows:
        event = decode(row)
        if not isinstance(event, ExperienceAwarded) or event.counter != rules.xp_counter:
            continue
        total += 1
        if wanted and name_key(event.name) != wanted:
            continue
        text = f"{event.name} {event.cause} {event.award} {event.encounter}".casefold()
        if words and not all(word in text for word in words.split()):
            continue
        matched += 1
        if len(awards) >= count:
            continue
        awards.append(
            {
                "character": event.name,
                "amount": event.amount,
                "xp_after": event.after,
                "cause": event.cause,
                "day": event.day or None,
                "award": event.award,
                "encounter": event.encounter,
            }
        )
    result: dict[str, Any] = {
        "awards": awards,
        "matched": matched,
        "total": total,
        "limit": count,
    }
    if matched > len(awards):
        result["more"] = matched - len(awards)
    return result


def award_experience(
    db: Session,
    campaign_id: int,
    character: str,
    amount: int,
    cause: str,
    *,
    counters: Mapping[str, CounterRules],
    rules: LevelUpRules,
    award: str = "",
    encounter: str = "",
    force: bool = False,
    daily_guard: bool = False,
) -> dict[str, Any]:
    """Pay one character experience for one challenge. `award` is the challenge's unique key: a
    key already paid is refused, so one event is never counted twice. With `daily_guard`, an
    identical amount already paid to the character that day is refused as a likely repeat unless
    `force` is set. `encounter` names the encounter pool the award settles."""
    if isinstance(amount, bool) or not isinstance(amount, int) or not 1 <= amount <= 1_000_000:
        raise InvalidInput("the experience amount must be a whole number from 1 to 1000000")
    reason = " ".join(cause.split())[:MAX_CAUSE]
    if not reason:
        raise InvalidInput("say what earned the experience, in a few words")
    key = " ".join(award.split()).casefold()[:MAX_AWARD_KEY]
    state = load_state(db, campaign_id)
    found = state.characters.get(name_key(character))
    if found is None:
        raise InvalidInput(f"there is no character named {character!r}")
    if found.kind != PC_KIND:
        raise InvalidInput(f"{found.name} is not a player character")
    if found.hireling:
        employer = found.employer or "their employer"
        raise InvalidInput(
            f"{found.name} is a hireling and levels with {employer}; award experience to "
            f"{employer} instead"
        )
    if found.out_of_play:
        raise InvalidInput(f"{found.name} is out of play")
    paid_keys = state.experience_award_keys.get(name_key(found.name), set())
    if key and key in paid_keys:
        raise InvalidInput(
            f"{found.name} has already been paid for the award {key!r}; do not award it twice"
        )
    if daily_guard and not force:
        today = state.experience_amounts.get(name_key(found.name), {}).get(state.clock.day, set())
        if amount in today:
            raise InvalidInput(
                f"{found.name} already gained {amount} experience on day {state.clock.day}. If "
                "this is a different challenge, call again with force=true; otherwise do not "
                "award it again."
            )
    pool = None
    if encounter:
        pool = state.encounter_experience.get(encounter)
        if pool is None:
            raise InvalidInput("that encounter's experience was already paid or does not exist")
        if name_key(found.name) not in {name_key(name) for name in pool.party}:
            raise InvalidInput(f"{found.name} was not a player character in that encounter")
        if name_key(found.name) in pool.awarded:
            raise InvalidInput(f"{found.name} was already paid for that encounter")
    counter_rules = counters.get(rules.xp_counter)
    label = counter_rules.label if counter_rules is not None else "Experience"
    before = found.counters.get(rules.xp_counter, counter_rules.initial if counter_rules else 0)
    after = max(0, int(before) + amount)
    record(
        db,
        campaign_id,
        ExperienceAwarded(
            name=found.name,
            counter=rules.xp_counter,
            label=label,
            before=int(before),
            after=after,
            amount=amount,
            cause=reason,
            award=key,
            encounter=encounter,
            day=state.clock.day,
        ),
    )
    db.commit()
    result = {
        "character": found.name,
        "gained": amount,
        "xp": after,
        "cause": reason,
        "award": key,
    }
    if not encounter and unpaid_pool(state) is not None:
        result["note"] = (
            "An encounter's experience is waiting; call award_encounter_xp to pay it once."
        )
    return result


def pay_encounter(
    db: Session,
    campaign_id: int,
    *,
    counters: Mapping[str, CounterRules],
    rules: LevelUpRules,
    monsters: Mapping[str, MonsterTemplate],
    amount: int = 0,
    cause: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Pay the newest unpaid encounter. With no `amount`, the fallen foes' bestiary experience is
    the total; an amount is the adventure's stated award for the encounter. The total is divided
    evenly among the party characters still unpaid, and each character is paid once."""
    if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
        raise InvalidInput("the encounter total must be a whole number, 0 or more")
    state = load_state(db, campaign_id)
    pool = unpaid_pool(state)
    if pool is None:
        raise InvalidInput("no encounter experience is waiting to be paid")
    total, priced, unpriced = price_pool(pool, monsters)
    if amount:
        total = amount
    if total <= 0:
        names = ", ".join(pool.defeated) or "the fallen foes"
        raise InvalidInput(
            f"none of the defeated foes has a bestiary experience value ({names}); call "
            "award_xp with the award the adventure states, if the encounter was worth experience"
        )
    unpaid = pool.unpaid()
    shares = party_shares(total, unpaid)
    if not shares:
        raise InvalidInput("the encounter has no player character left to pay")
    awards = [
        award_experience(
            db,
            campaign_id,
            name,
            share,
            cause or _encounter_cause(pool),
            counters=counters,
            rules=rules,
            award=pool.key,
            encounter=pool.key,
            force=force,
        )
        for name, share in shares
        if share > 0
    ]
    return {
        "encounter": pool.key,
        "location": pool.location,
        "total": total,
        "divided": len(shares),
        "awards": [
            {"character": entry["character"], "amount": entry["gained"]} for entry in awards
        ],
        "priced": priced,
        "unpriced": unpriced,
    }


def _encounter_cause(pool: EncounterExperience) -> str:
    foes = ", ".join(pool.defeated[:6])
    if len(pool.defeated) > 6:
        foes += f", and {len(pool.defeated) - 6} more"
    if pool.location:
        return f"defeating {foes} at {pool.location}"
    return f"defeating {foes}"
