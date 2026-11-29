"""Morale and retreat. A side of NPCs makes a morale save at its first casualty and again at half
its number (when the rule set's morale block enables them); a lone NPC makes one when it reaches 0
on its lone stat. A failed save makes every living member of the side flee. Any character can try
to run, which takes a save on the retreat stat and a safe way out. Both checks come from the rule
set's morale block and never touch player characters' morale.

Like the rest of the world service, each function loads the campaign's state, validates the
change, records its events, and commits."""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlmodel import Session

from cygnusloom.content.library import CombatRules, MoraleRules
from cygnusloom.rules.dice import roll_total
from cygnusloom.services.combat import (
    _end_if_one_side_left,
    _living,
    _no_initiative_pending,
    current,
    resolve_save,
)
from cygnusloom.services.common import InvalidInput, whole_number
from cygnusloom.services.encounters import _participant
from cygnusloom.services.events import (
    NPC_KIND,
    PC_KIND,
    CampaignState,
    Character,
    CharacterFled,
    CharacterSurrendered,
    MoraleChecked,
    RetreatRolled,
    load_state,
    name_key,
    out_of_fight,
    record,
)
from cygnusloom.services.resolution import RollResult


def check_morale(
    db: Session,
    campaign_id: int,
    combat: CombatRules,
    rng: random.Random,
    target: str,
    *,
    plus: str,
) -> list[dict[str, Any]]:
    """Make whatever morale checks the target's side now owes after a hit on the target. Each tag
    is checked once per encounter, and each has its own save. Returns the checks made, in order."""
    morale = combat.morale
    if morale is None:
        return []
    checks: list[dict[str, Any]] = []
    while True:
        state = load_state(db, campaign_id)
        encounter = state.encounter
        if encounter is None:
            break
        character = state.characters.get(name_key(target))
        if character is None or character.kind != NPC_KIND or character.large_group:
            break
        side = encounter.sides.get(name_key(character.name), "")
        tag = _due_tag(state, side, morale)
        if tag is None:
            break
        group = _side_npcs(state, side)
        living = [member for member in group if not out_of_fight(member)]
        if morale.per_member:
            checks.extend(
                _check_each_member(db, campaign_id, combat, morale, rng, side, tag, living, plus=plus)
            )
            continue
        leader = living[0]
        result = _morale_result(combat, morale, leader, rng, plus=plus)
        record(
            db,
            campaign_id,
            MoraleChecked(
                side=side,
                tag=tag,
                leader=leader.name,
                stat=morale.save_stat,
                roll=result.roll,
                score=result.score,
                passed=result.passed,
            ),
        )
        db.commit()
        if not result.passed:
            for member in living:
                record(
                    db,
                    campaign_id,
                    _failure_event(member.name, morale.on_failure),
                )
            db.commit()
        checks.append(
            {
                "side": side,
                "tag": tag,
                "leader": leader.name,
                "stat": morale.save_stat,
                "roll": result.roll,
                "score": result.score,
                "passed": result.passed,
                "fled": [member.name for member in living] if not result.passed else [],
            }
        )
    if checks:
        _end_if_one_side_left(db, campaign_id)
    return checks


def _morale_result(
    combat: CombatRules,
    morale: MoraleRules,
    member: Character,
    rng: random.Random,
    *,
    plus: str,
) -> RollResult:
    """Resolve one morale check with the dice and comparison the rule set names."""
    score = current(member, morale.save_stat)
    if morale.dice:
        rolled = roll_total(morale.dice, rng, plus=plus)
        if morale.mode:
            passed = rolled <= score if morale.mode == "roll_under" else rolled >= score
            return RollResult(roll=rolled, score=score, passed=passed)
        return resolve_save(combat, score, roll=rolled)
    return resolve_save(combat, score, rng=rng, plus=plus)


def _failure_event(name: str, on_failure: str) -> object:
    """The event that removes a failed NPC from the fight."""
    if on_failure == "surrender":
        return CharacterSurrendered(name=name, reason="morale")
    return CharacterFled(name=name, reason="morale")


def _check_each_member(
    db: Session,
    campaign_id: int,
    combat: CombatRules,
    morale: MoraleRules,
    rng: random.Random,
    side: str,
    tag: str,
    living: Sequence[Character],
    *,
    plus: str,
) -> list[dict[str, Any]]:
    """Roll one morale check for every living NPC and remove each that fails."""
    checks: list[dict[str, Any]] = []
    for member in living:
        result = _morale_result(combat, morale, member, rng, plus=plus)
        record(
            db,
            campaign_id,
            MoraleChecked(
                side=side,
                tag=tag,
                leader=member.name,
                stat=morale.save_stat,
                roll=result.roll,
                score=result.score,
                passed=result.passed,
            ),
        )
        if not result.passed:
            record(db, campaign_id, _failure_event(member.name, morale.on_failure))
        checks.append(
            {
                "side": side,
                "tag": tag,
                "leader": member.name,
                "stat": morale.save_stat,
                "roll": result.roll,
                "score": result.score,
                "passed": result.passed,
                "fled": [] if result.passed else [member.name],
            }
        )
    db.commit()
    return checks


@dataclass(frozen=True)
class MoraleSide:
    """One side's NPCs, in turn order, and the rules that say when they check."""

    members: Sequence[Character]
    rules: MoraleRules

    @property
    def casualties(self) -> int:
        return sum(1 for member in self.members if member.defeated)


def _at_lone_zero(side: MoraleSide) -> bool:
    """A lone NPC checks when its lone stat, such as HP, reaches 0."""
    if len(side.members) != 1:
        return False
    lone = side.members[0]
    return not lone.defeated and current(lone, side.rules.lone_at) == 0


def _at_first_casualty(side: MoraleSide) -> bool:
    return len(side.members) > 1 and side.casualties > 0


def _at_half_strength(side: MoraleSide) -> bool:
    return len(side.members) > 1 and side.casualties * 2 >= len(side.members)


# The conditions a morale trigger's `when` may name. A rule set lists the triggers it wants, in
# the order it wants them; the tag in the log comes from the rule set.
MORALE_TRIGGERS: dict[str, Callable[[MoraleSide], bool]] = {
    "lone": _at_lone_zero,
    "first_casualty": _at_first_casualty,
    "half_strength": _at_half_strength,
}


def _due_tag(state: CampaignState, side: str, morale: MoraleRules) -> str | None:
    """The morale tag the side owes now, or None. The rule set's triggers are checked in the
    order it lists them, and each tag is checked once per encounter. A side with no living
    members owes nothing."""
    encounter = state.encounter
    assert encounter is not None
    group = _side_npcs(state, side)
    if not group or all(out_of_fight(member) for member in group):
        return None
    done = encounter.morale.get(side, [])
    members = MoraleSide(tuple(group), morale)
    for trigger in morale.triggers:
        if trigger.tag in done:
            continue
        due = MORALE_TRIGGERS.get(trigger.when)
        if due is not None and due(members):
            return trigger.tag
    return None


def _side_npcs(state: CampaignState, side: str) -> list[Character]:
    """The NPCs on a side, in turn order."""
    encounter = state.encounter
    assert encounter is not None
    members = []
    for display in encounter.order:
        character = state.characters[name_key(display)]
        if (
            character.kind == NPC_KIND
            and not character.large_group
            and encounter.sides.get(name_key(display), "") == side
        ):
            members.append(character)
    return members


def _retreat_stat(combat: CombatRules) -> str:
    """The stat a retreat saves against: the morale block's when there is one, otherwise the
    rule set's own top-level retreat stat."""
    if combat.morale is not None:
        return combat.morale.retreat_stat
    return combat.retreat_stat


def retreat(
    db: Session,
    campaign_id: int,
    name: str,
    safe: bool,
    combat: CombatRules,
    rng: random.Random,
    *,
    plus: str,
) -> dict[str, Any]:
    """An NPC's attempt to run from the fight: a save on the retreat stat, rolled by the engine."""
    state = load_state(db, campaign_id)
    character = _retreat_ready(state, name, safe, combat)
    if character.kind == PC_KIND:
        raise InvalidInput(f"{character.name} is a player character; use player_retreat instead")
    stat = _retreat_stat(combat)
    result = resolve_save(combat, current(character, stat), rng=rng, plus=plus)
    return _run_retreat(db, campaign_id, character, stat, result)


def player_retreat(
    db: Session,
    campaign_id: int,
    safe: bool,
    roll: int,
    combat: CombatRules,
) -> dict[str, Any]:
    """The player character's attempt to run from the fight. The player rolls the retreat save."""
    state = load_state(db, campaign_id)
    pc = state.pc()
    if pc is None:
        raise InvalidInput("there is no player character in this campaign")
    character = _retreat_ready(state, pc.name, safe, combat)
    roll = whole_number(roll, "roll", 1, combat.check_sides)
    stat = _retreat_stat(combat)
    result = resolve_save(combat, current(character, stat), roll=roll)
    return _run_retreat(db, campaign_id, character, stat, result)


def _retreat_ready(state: CampaignState, name: str, safe: bool, combat: CombatRules) -> Character:
    """Check a character may try to run now: in the encounter, living, owing no save, with a safe
    way out. Only then is a roll made."""
    if not _retreat_stat(combat):
        raise InvalidInput("this rule set has no retreat")
    _no_initiative_pending(state)
    character = _participant(state, name)
    _living(character, combat)
    if character.save_due is not None:
        raise InvalidInput(f"{character.name} must make their {character.save_due} save first")
    if not safe:
        raise InvalidInput(f"{character.name} has no safe way out of the fight")
    return character


def _run_retreat(
    db: Session,
    campaign_id: int,
    character: Character,
    stat: str,
    result: RollResult,
) -> dict[str, Any]:
    record(
        db,
        campaign_id,
        RetreatRolled(
            name=character.name,
            stat=stat,
            roll=result.roll,
            score=result.score,
            passed=result.passed,
        ),
    )
    if result.passed:
        record(db, campaign_id, CharacterFled(name=character.name, reason="retreat"))
    db.commit()
    _end_if_one_side_left(db, campaign_id)
    return {
        "character": character.name,
        "stat": stat,
        "roll": result.roll,
        "score": result.score,
        "passed": result.passed,
    }
