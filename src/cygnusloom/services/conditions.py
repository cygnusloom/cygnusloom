"""Conditions a character has. A stored condition is recorded on the character and ends when a
trigger the rule set names happens. A derived condition holds while the character's stats say so,
and has nothing stored to end."""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence

from sqlmodel import Session

from cygnusloom.content.character import CharacterSpec
from cygnusloom.content.library import ALL_STATS, ALWAYS_CONDITION_END, CombatRules, ConditionRules
from cygnusloom.rules.dice import roll_total
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    Character,
    CharacterDied,
    ConditionEnded,
    CounterChanged,
    current,
    load_state,
    name_key,
    record,
)
from cygnusloom.services.injuries import EffectContext, gain_condition, run_effects


def derived_holds(character: Character, rules: ConditionRules) -> bool:
    """Whether a derived condition holds: its stat is at the set score and, if it needs a maximum,
    the stat's maximum is above 0."""
    derived = rules.derived
    assert derived is not None
    if derived.stat not in character.stats:
        return False
    if current(character, derived.stat) != derived.current:
        return False
    return not derived.needs_max or character.stats.get(derived.stat, 0) > 0


def active_conditions(
    character: Character, conditions: Mapping[str, ConditionRules]
) -> list[ConditionRules]:
    """The conditions a character has now: the stored ones in the order gained, then the derived
    ones that hold."""
    stored = [conditions[cid] for cid in character.conditions if cid in conditions]
    derived = [
        rules
        for rules in conditions.values()
        if rules.derived is not None and derived_holds(character, rules)
    ]
    return stored + derived


def condition_roll_mode(
    character: Character, conditions: Mapping[str, ConditionRules] | None, kind: str
) -> str:
    """The advantage or disadvantage a character's conditions impose on one kind of roll.
    Opposing sources cancel, as the d20 rules do."""
    if not conditions:
        return "normal"
    modes = [
        rules.roll_modes.get(kind) or rules.roll_modes.get("all", "")
        for rules in active_conditions(character, conditions)
    ]
    modes = [mode for mode in modes if mode]
    if "advantage" in modes and "disadvantage" in modes:
        return "normal"
    return (
        "advantage"
        if "advantage" in modes
        else "disadvantage"
        if "disadvantage" in modes
        else "normal"
    )


def _level(character: Character, rules: ConditionRules) -> int:
    """The number of levels a leveled condition has, at least one while it is held."""
    if not rules.level_counter:
        return 1
    return max(1, int(character.counters.get(rules.level_counter, 1)))


def prevents_actions(character: Character, conditions: Mapping[str, ConditionRules] | None) -> bool:
    """Whether a condition stops every action, such as Incapacitated or Paralyzed."""
    return bool(
        conditions
        and any(rules.prevents_actions for rules in active_conditions(character, conditions))
    )


def speed_zero(character: Character, conditions: Mapping[str, ConditionRules] | None) -> bool:
    """Whether a condition fixes the character's speed at zero."""
    return bool(
        conditions and any(rules.speed_zero for rules in active_conditions(character, conditions))
    )


def speed_penalty(character: Character, conditions: Mapping[str, ConditionRules] | None) -> int:
    """How many movement cells conditions take away this turn."""
    if not conditions:
        return 0
    return sum(
        rules.speed_penalty + rules.speed_penalty_per_level * _level(character, rules)
        for rules in active_conditions(character, conditions)
    )


def save_outcome(
    character: Character, conditions: Mapping[str, ConditionRules] | None, stat: str
) -> tuple[bool, str]:
    """Whether a save fails automatically, and the roll mode to use when it does not."""
    if not conditions:
        return False, "normal"
    active = active_conditions(character, conditions)
    if any(stat in rules.auto_fail_saves for rules in active):
        return True, "normal"
    modes = ["disadvantage" if stat in rules.save_disadvantage else "" for rules in active]
    return False, "disadvantage" if "disadvantage" in modes else "normal"


def damage_resisted(
    character: Character,
    conditions: Mapping[str, ConditionRules] | None,
) -> bool:
    """Whether a condition makes the character resistant to every kind of damage, typed or not."""
    if not conditions:
        return False
    return any(rules.resistance_all for rules in active_conditions(character, conditions))


def condition_immunities(
    character: Character, conditions: Mapping[str, ConditionRules] | None
) -> set[str]:
    """The conditions the character cannot gain because an active condition prevents them."""
    if not conditions:
        return set()
    return {
        condition_id
        for rules in active_conditions(character, conditions)
        for condition_id in rules.condition_immunities
    }


def auto_critical(
    character: Character,
    conditions: Mapping[str, ConditionRules] | None,
    distance_feet: int | None,
) -> bool:
    """Whether a condition makes any hit on the character a critical hit at this distance."""
    if not conditions or distance_feet is None:
        return False
    return any(
        rules.auto_crit_within and distance_feet <= rules.auto_crit_within
        for rules in active_conditions(character, conditions)
    )


def attack_against_mode(
    character: Character,
    conditions: Mapping[str, ConditionRules] | None,
    distance_feet: int | None,
) -> str:
    """The roll mode attacks against a character take at this distance. Prone grants advantage
    within reach and disadvantage beyond it, while most conditions apply the same either way."""
    if not conditions:
        return "normal"
    modes: list[str] = []
    for rules in active_conditions(character, conditions):
        near = rules.auto_crit_within or 5
        if rules.attack_against_far and distance_feet is not None and distance_feet > near:
            modes.append(rules.attack_against_far)
        else:
            modes.append(rules.roll_modes.get("attack_against", ""))
            modes.append(rules.roll_modes.get("all", ""))
    modes = [mode for mode in modes if mode]
    if "advantage" in modes and "disadvantage" in modes:
        return "normal"
    return (
        "advantage"
        if "advantage" in modes
        else "disadvantage"
        if "disadvantage" in modes
        else "normal"
    )


def condition_defense_bonus(
    character: Character, conditions: Mapping[str, ConditionRules] | None
) -> int:
    """The Armor Class bonus active conditions give, such as Shield of Faith's +2."""
    if not conditions:
        return 0
    return sum(rules.defense_bonus for rules in active_conditions(character, conditions))


def condition_modifier(
    character: Character, conditions: Mapping[str, ConditionRules] | None, kind: str
) -> int:
    """What active conditions add to one kind of roll, such as a save or an attack."""
    if not conditions:
        return 0
    total = 0
    for rules in active_conditions(character, conditions):
        level = _level(character, rules)
        for key in {kind, ALL_STATS}:
            total += rules.modifies.get(key, 0)
            total += rules.modifies_per_level.get(key, 0) * level
    return total


def condition_dice(
    character: Character,
    conditions: Mapping[str, ConditionRules] | None,
    kind: str,
    rng: random.Random,
    *,
    plus: str,
) -> tuple[int, list[tuple[str, int]]]:
    """The extra dice active conditions add to one kind of roll, rolled now. Returns the
    total and each condition's contribution by its label, so the log can show what the
    engine rolled. A formula that starts with a minus subtracts its roll, as Bane does."""
    if not conditions:
        return 0, []
    total = 0
    parts: list[tuple[str, int]] = []
    for rules in active_conditions(character, conditions):
        formula = rules.modifier_dice.get(kind)
        if not formula:
            continue
        sign = -1 if formula.startswith("-") else 1
        amount = sign * roll_total(formula.lstrip("+-"), rng, plus=plus)
        total += amount
        parts.append((rules.label, amount))
    return total, parts


def add_condition(
    db: Session,
    campaign_id: int,
    name: str,
    condition: str,
    cause: str,
    conditions: Mapping[str, ConditionRules],
    combat: CombatRules | None,
    *,
    until: str = "",
) -> dict[str, object]:
    """Give a character a stored condition, recording `cause`. A condition that is already held is
    left as it is. `until` names the character whose next turn starting ends the condition."""
    state = load_state(db, campaign_id)
    character = state.characters.get(name_key(name))
    if character is None:
        raise InvalidInput(f"there is no character named {name!r}")
    if character.dead:
        raise InvalidInput(f"{character.name} is dead")
    rules = conditions.get(condition)
    if rules is None:
        raise InvalidInput(f"there is no condition named {condition!r}")
    if rules.derived is not None:
        raise InvalidInput(f"{rules.label} holds while the stats say so and cannot be added")
    if condition in condition_immunities(character, conditions):
        raise InvalidInput(f"{character.name} is immune to {rules.label}")
    if condition not in character.conditions and rules.level_counter:
        counter = rules.level_counter
        before = int(character.counters.get(counter, 0))
        if before < 1:
            record(
                db,
                campaign_id,
                CounterChanged(
                    name=character.name,
                    counter=counter,
                    label=counter.replace("_", " ").title(),
                    before=before,
                    after=1,
                    cause=cause,
                ),
            )
    if condition in character.conditions and rules.level_counter:
        counter = rules.level_counter
        before = int(character.counters.get(counter, 0))
        after = before + 1
        if rules.level_max:
            after = min(after, rules.level_max)
        record(
            db,
            campaign_id,
            CounterChanged(
                name=character.name,
                counter=counter,
                label=counter.replace("_", " ").title(),
                before=before,
                after=after,
                cause=cause,
            ),
        )
        if rules.level_max and after >= rules.level_max:
            record(
                db,
                campaign_id,
                CharacterDied(
                    name=character.name,
                    cause=f"from {rules.label} at level {after}",
                ),
            )
        db.commit()
        return {"character": character.name, "condition": condition, "level": after}
    gain_condition(
        db,
        campaign_id,
        character.name,
        condition,
        cause,
        combat,
        conditions=conditions,
        until=until,
    )
    db.commit()
    return {"character": character.name, "condition": condition}


def end_condition(
    db: Session,
    campaign_id: int,
    name: str,
    condition: str,
    how: str,
    combat: CombatRules | None,
    conditions: Mapping[str, ConditionRules],
    rng: random.Random,
    *,
    plus: str,
    spec: CharacterSpec | None = None,
    force: bool = False,
    condition_ends: Sequence[str] = (),
) -> dict[str, object]:
    """End a stored condition. `how` is the trigger that ends it, which must be one the condition
    lists, or `gm` for the GM ending it by decision. `condition_ends` is the rule set's trigger
    vocabulary, checked alongside the condition's own list; a trigger the rule set does not name
    is refused even when it appears in the condition. `force` ends the condition for an effect
    that names it directly, with `how` used only as the Log's explanation. Then the condition's
    on-end effects run."""
    state = load_state(db, campaign_id)
    character = state.characters.get(name_key(name))
    if character is None:
        raise InvalidInput(f"there is no character named {name!r}")
    rules = conditions.get(condition)
    if rules is None:
        raise InvalidInput(f"there is no condition named {condition!r}")
    if rules.derived is not None:
        raise InvalidInput(f"{rules.label} holds while the stats say so and cannot be ended")
    if condition not in character.conditions:
        raise InvalidInput(f"{character.name} does not have the condition {rules.label}")
    if not force:
        if condition_ends and how != ALWAYS_CONDITION_END and how not in condition_ends:
            options = ", ".join(condition_ends) or "none"
            raise InvalidInput(
                f"{how!r} is not a condition-ending trigger; the rule set has {options}"
            )
        if how != ALWAYS_CONDITION_END and how not in rules.ends:
            allowed = ", ".join(rules.ends) or "none"
            raise InvalidInput(f"{rules.label} ends by {allowed}, not by {how}")
    record(
        db,
        campaign_id,
        ConditionEnded(
            name=character.name,
            condition=condition,
            how=how,
            defense_bonus=rules.defense_bonus,
        ),
    )
    db.commit()
    run_effects(
        db,
        campaign_id,
        character.name,
        rules.on_end,
        EffectContext(rng=rng, combat=combat, spec=spec),
        f"{rules.label} ended",
        plus=plus,
    )
    return {"character": character.name, "condition": condition, "ended_by": how}
