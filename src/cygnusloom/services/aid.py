"""Aid for a dying player character. Stabilizing it stops its clock: an aid item used on it, or the
GM's decision that aid has held. A dying condition that ends by aid ends with it."""

from __future__ import annotations

import random
from collections.abc import Mapping
from typing import Any

from sqlmodel import Session

from cygnusloom.content.character import CharacterSpec
from cygnusloom.content.library import (
    ClockRules,
    CombatRules,
    ConditionRules,
    InventoryRules,
    Marketplace,
    RuleSet,
    TimerDefinition,
)
from cygnusloom.rules.dice import roll_total
from cygnusloom.services import inventory as inventory_service
from cygnusloom.services import timers as timers_service
from cygnusloom.services.combat import damage as damage_service
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.conditions import end_condition
from cygnusloom.services.effects import gain_condition
from cygnusloom.services.events import (
    PC_KIND,
    CharacterStabilized,
    load_state,
    name_key,
    record,
    same_item_name,
)


def stabilize(
    db: Session,
    campaign_id: int,
    name: str,
    by: str,
    combat: CombatRules,
    conditions: Mapping[str, ConditionRules],
    rng: random.Random,
    *,
    plus: str,
    spec: CharacterSpec | None = None,
    rule_set: RuleSet | None = None,
) -> dict[str, Any]:
    """Stop a dying player character's clock. It stays out of action until the GM recovers it.
    A lasting condition held now ends by aid, which runs its on-end effects."""
    character = load_state(db, campaign_id).characters.get(name_key(name))
    if character is None:
        raise InvalidInput(f"there is no character named {name!r}")
    if character.kind != PC_KIND and not character.important:
        raise InvalidInput(f"{character.name} is not a player character")
    if character.dead:
        raise InvalidInput(f"{character.name} is dead and cannot be stabilized")
    if (
        character.dying_hours is None
        and character.dying_rounds is None
        and not (combat.stabilize_without_clock and character.defeated)
    ):
        raise InvalidInput(f"{character.name} is not dying")
    record(db, campaign_id, CharacterStabilized(name=character.name, by=by))
    for condition in combat.stabilize_conditions:
        gain_condition(
            db,
            campaign_id,
            character.name,
            condition,
            "stabilization",
            combat,
        )
    hook = getattr(combat.module, "stabilized", None) if combat.module is not None else None
    if callable(hook):
        hook(db, campaign_id, character.name)
    if rule_set is not None:
        from cygnusloom.services.triggers import fire_triggers

        fire_triggers(
            db,
            campaign_id,
            rule_set,
            "stabilized",
            characters=[character.name],
            context={"by": by},
            cause=by,
        )
    db.commit()
    ended = []
    for cid in combat.dying_conditions:
        rules = conditions.get(cid)
        if cid in character.conditions and rules is not None and "aid" in rules.ends:
            end_condition(
                db,
                campaign_id,
                character.name,
                cid,
                "aid",
                combat,
                conditions,
                rng,
                plus=plus,
                spec=spec,
            )
            ended.append(cid)
    return {"character": character.name, "stabilized": True, "ended": ended}


def use_item(
    db: Session,
    campaign_id: int,
    inventory: InventoryRules,
    combat: CombatRules | None,
    conditions: Mapping[str, ConditionRules],
    rng: random.Random,
    name: str,
    item: str,
    target: str | None,
    charged_kind: str = "",
    *,
    plus: str,
    spec: CharacterSpec | None = None,
    ignore_ready: bool = False,
    clock_rules: ClockRules | None = None,
    marketplace: Marketplace | None = None,
    timer_definitions: Mapping[str, TimerDefinition] | None = None,
    rule_set: RuleSet | None = None,
) -> dict[str, Any]:
    """Spend one use of a consumable the character carries. An aid item the rule set lists may be
    used on a dying character, and using it stabilizes them. Any other item is spent on the holder.
    `ignore_ready` spends a stowed item, for an automatic use such as a day's rations."""
    aid = combat is not None and any(same_item_name(item, a) for a in combat.aid_items)
    if target is None or name_key(target) == name_key(name):
        target = name
    elif not aid:
        raise InvalidInput(f"{item!r} can only be used on the character carrying it")
    if aid:
        patient = load_state(db, campaign_id).characters.get(name_key(target))
        if patient is None:
            raise InvalidInput(f"there is no character named {target!r}")
        if patient.dying_hours is None and patient.dying_rounds is None:
            raise InvalidInput(f"{patient.name} is not dying, so {item} has nothing to stop")
    result = inventory_service.use_item(
        db, campaign_id, inventory, name, item, charged_kind, ignore_ready=ignore_ready
    )
    feature = None
    if spec is not None:
        feature = next(
            (entry for entry in spec.items.values() if same_item_name(entry.name, item)),
            None,
        )
    timer_hours = feature.timer_hours if feature is not None else 0
    timer_label = feature.timer_label if feature is not None else ""
    timer_id = feature.timer if feature is not None else ""
    healing = feature.healing if feature is not None else ""
    if timer_id and timer_definitions is not None:
        timer_definition = timer_definitions.get(timer_id)
        if timer_definition is not None:
            timer_hours = timer_hours or timer_definition.hours
            timer_label = timer_label or timer_definition.label
    if not timer_hours and marketplace is not None:
        listed = next(
            (entry for entry in marketplace.items if same_item_name(entry.name, item)), None
        )
        if listed is not None:
            timer_hours, timer_label = listed.timer_hours, listed.timer_label
            healing = healing or listed.healing
    if timer_hours > 0 and clock_rules is not None:
        result["timer"] = timers_service.start_timer(
            db,
            campaign_id,
            clock_rules,
            name,
            str(result.get("item") or item),
            hours=timer_hours,
            label=timer_label,
            timer_id=timer_id,
        )
    if healing and combat is not None and combat.healing_stat:
        patient = load_state(db, campaign_id).characters.get(name_key(target))
        if patient is not None and not patient.dead:
            amount = roll_total(healing, rng, plus=plus)
            healed = damage_service.heal_character(
                db,
                campaign_id,
                patient.name,
                combat.healing_stat,
                amount,
                f"drinking {item}",
                combat,
                rule_set=rule_set,
            )
            result["healing"] = healed
    if aid and combat is not None:
        result["stabilized"] = stabilize(
            db,
            campaign_id,
            target,
            f"{name} uses {item} on {target}",
            combat,
            conditions,
            rng,
            plus=plus,
            spec=spec,
            rule_set=rule_set,
        )
    return result
