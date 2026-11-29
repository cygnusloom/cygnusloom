"""Magic items by role: a reusable spell container, a single-use spell, and a charged item. A
reusable container holds one spell and a cast pays the rule set's penalty item; a single-use item
is spent by one cast; a charged item has uses that a recharge restores, as a wand has charges. The
rule set names each item kind and size in its data, and its `combat` supplies the save every magic
roll uses."""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from sqlmodel import Session

from cygnusloom.content.character import Feature
from cygnusloom.content.library import (
    CharacterSpec,
    CombatRules,
    ConditionRules,
    InventoryRules,
    ItemKind,
    MagicRules,
)
from cygnusloom.content.lookup import AmbiguousId, resolve_id
from cygnusloom.rules.dice import roll_mode_values
from cygnusloom.services import inventory as inventory_service
from cygnusloom.services import reactions
from cygnusloom.services.combat import resolve_save
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.conditions import save_outcome
from cygnusloom.services.events import (
    CampaignState,
    CharacterSaved,
    Item,
    ItemRemoved,
    ItemUsesSet,
    SpellCast,
    current,
    load_state,
    name_key,
    record,
)


def _slots(item_sizes: Mapping[str, int], size: str) -> int:
    if size not in item_sizes:
        raise InvalidInput(f"there is no item size named {size!r}")
    return item_sizes[size]


def _require_conscious(state: CampaignState, name: str) -> None:
    """Item magic still needs a caster able to act."""
    character = state.characters.get(name_key(name))
    if character is not None and (character.dead or character.defeated):
        state_name = "dead" if character.dead else "defeated"
        raise InvalidInput(f"{character.name} is {state_name} and cannot use magic")


def _held(state: CampaignState, name: str, item: str, kinds: tuple[str, ...]) -> tuple[str, Item]:
    """The character's name and the first item named `item` of one of `kinds`, in that order."""
    character = inventory_service.character_named(state, name)
    for kind in kinds:
        for held in character.items:
            if held.kind == kind and name_key(held.name) == name_key(item):
                return character.name, held
    raise InvalidInput(f"{character.name} carries no {item!r}")


def give_spell_item(
    db: Session,
    campaign_id: int,
    item_kind: ItemKind,
    inventory: InventoryRules,
    item_sizes: Mapping[str, int],
    name: str,
    spell: str,
    description: str,
) -> dict[str, Any]:
    item = Item(
        spell,
        item_kind.size,
        _slots(item_sizes, item_kind.size),
        kind=item_kind.kind,
        text=description,
    )
    result = inventory_service.carry_item(
        db, campaign_id, inventory, name, item, cause=f"a {item_kind.kind}"
    )
    db.commit()
    return result


def give_charged_item(
    db: Session,
    campaign_id: int,
    magic: MagicRules,
    inventory: InventoryRules,
    item_sizes: Mapping[str, int],
    name: str,
    item: str,
    uses: int,
    recharge: str,
    size: str,
) -> dict[str, Any]:
    if uses < 1:
        raise InvalidInput(f"a charged item needs at least one use, not {uses}")
    charged = Item(
        item,
        size,
        _slots(item_sizes, size),
        kind=magic.charged.kind,
        text=recharge,
        uses=uses,
        max_uses=uses,
    )
    result = inventory_service.carry_item(
        db, campaign_id, inventory, name, charged, cause=f"a {magic.charged.kind}"
    )
    db.commit()
    return result


def cast_spell(
    db: Session,
    campaign_id: int,
    magic: MagicRules,
    inventory: InventoryRules,
    name: str,
    spell: str,
) -> dict[str, Any]:
    """Cast from a reusable item when held, or else from a single-use item."""
    state = load_state(db, campaign_id)
    character_name, held = _held(state, name, spell, (magic.reusable.kind, magic.single_use.kind))
    _require_conscious(state, character_name)
    if held.kind == magic.single_use.kind:
        record(
            db,
            campaign_id,
            SpellCast(name=character_name, spell=held.name, source=magic.single_use.kind),
        )
        record(
            db,
            campaign_id,
            ItemRemoved(name=character_name, item=held.name, kind_of_item=magic.single_use.kind),
        )
        db.commit()
        return {
            "name": character_name,
            "spell": held.name,
            "source": magic.single_use.kind,
            "penalty": False,
        }

    record(
        db, campaign_id, SpellCast(name=character_name, spell=held.name, source=magic.reusable.kind)
    )
    penalty = inventory_service.penalty_item(inventory)
    result: dict[str, Any] = {}
    for _ in range(magic.cast_penalty):
        result = inventory_service.carry_item(
            db, campaign_id, inventory, character_name, penalty, cause=f"casting {held.name}"
        )
    db.commit()
    return {
        **result,
        "name": character_name,
        "spell": held.name,
        "source": magic.reusable.kind,
        "penalty": magic.cast_penalty > 0,
    }


def use_charge(
    db: Session, campaign_id: int, magic: MagicRules, name: str, item: str
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    character_name, held = _held(state, name, item, (magic.charged.kind,))
    _require_conscious(state, character_name)
    if held.uses < 1:
        raise InvalidInput(
            f"{character_name}'s {held.name} has no uses left and must recharge first"
        )
    record(
        db,
        campaign_id,
        ItemUsesSet(name=character_name, item=held.name, uses=held.uses - 1, cause="used"),
    )
    db.commit()
    return {"name": character_name, "item": held.name, "uses_left": held.uses - 1}


def recharge_charged_item(
    db: Session, campaign_id: int, magic: MagicRules, name: str, item: str
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    character_name, held = _held(state, name, item, (magic.charged.kind,))
    if held.uses == held.max_uses:
        raise InvalidInput(f"{held.name} is already fully charged")
    if held.spent_on == state.clock:
        raise InvalidInput(f"{held.name} cannot recharge until time passes")
    record(
        db,
        campaign_id,
        ItemUsesSet(name=character_name, item=held.name, uses=held.max_uses, cause="recharged"),
    )
    db.commit()
    return {"name": character_name, "item": held.name, "uses": held.max_uses}


def save_stat_id(spec: CharacterSpec, stat: str) -> str:
    """The stat id a save uses. Accepts a display name, different capitalization, and the short
    form `physical` for a rule set's `save_physical`."""
    wanted = stat.strip()
    names = lambda rules: (rules.name,)
    try:
        return resolve_id(spec.stats, wanted, kind="stat", names=names)
    except AmbiguousId as exc:
        raise InvalidInput(str(exc)) from exc
    except LookupError:
        pass
    try:
        return resolve_id(spec.stats, f"save_{wanted}", kind="stat", names=names)
    except AmbiguousId as exc:
        raise InvalidInput(str(exc)) from exc
    except LookupError:
        raise InvalidInput(f"there is no stat named {stat!r}") from None


def roll_save(
    db: Session,
    campaign_id: int,
    combat: CombatRules,
    spec: CharacterSpec,
    rng: random.Random,
    name: str,
    stat: str,
    reason: str,
    *,
    plus: str,
    natural: int | None = None,
    features: Mapping[str, Feature] | None = None,
    use_optional: bool = True,
    player_rolls_reaction: bool = False,
    modifier: int = 0,
    conditions: Mapping[str, ConditionRules] | None = None,
) -> dict[str, Any]:
    """A save against a stat, recorded with its reason. The engine rolls unless the player's own
    roll is passed as `natural`. `modifier` is a situational bonus to the save (a penalty is
    negative), such as an execution attack's combat-skill penalty. A failure only records the
    result; the GM applies what it costs."""
    if isinstance(modifier, bool) or not isinstance(modifier, int) or not -20 <= modifier <= 20:
        raise InvalidInput("the save modifier must be a whole number from -20 to 20")
    stat = save_stat_id(spec, stat)
    if stat not in spec.stats:
        raise InvalidInput(f"there is no stat named {stat!r}")
    if natural is not None and (
        isinstance(natural, bool)
        or not isinstance(natural, int)
        or not 1 <= natural <= combat.check_sides
    ):
        raise InvalidInput(f"the player's save roll must be 1 to {combat.check_sides}")
    state = load_state(db, campaign_id)
    character = inventory_service.character_named(state, name)
    if character.story_only:
        raise InvalidInput(
            f"{character.name} has no stats yet; give them stats with update_npc first"
        )
    score = current(character, stat)
    # A bonus helps the roll. In a roll-over save that lowers the score to beat; in a
    # roll-under save it raises the score to stay at or under.
    effective = score - modifier if combat.save.mode == "roll_over" else score + modifier
    auto_fail, condition_mode = save_outcome(character, conditions, stat)
    if natural is None and condition_mode != "normal":
        _, rolled = roll_mode_values(combat.check_die, rng, plus=plus, mode=condition_mode)
        result = resolve_save(combat, effective, roll=rolled, plus=plus)
    else:
        result = resolve_save(combat, effective, rng=rng, roll=natural, plus=plus)
    if auto_fail:
        result = replace(result, passed=False)
    triggered = reactions.match_save(
        character, spec, features, stat, result.roll, result.passed, reason, use_optional
    )
    pending: dict[str, Any] | None = None
    if triggered is not None and player_rolls_reaction:
        effect = triggered.reaction.effect
        if effect["op"] == "reroll":
            pending = {
                "kind": "save",
                "name": character.name,
                "feature": triggered.feature.id,
                "feature_name": triggered.feature.name,
                "reaction": triggered.reaction.id,
                "shared": triggered.reaction.shared,
                "reset": triggered.reaction.reset,
                "uses": triggered.reaction.uses,
                "text": triggered.text,
                "sheet": triggered.reaction.sheet or triggered.text,
                "optional": triggered.reaction.optional,
                "effect": "reroll",
                "keep": effect.get("keep", "better"),
                "dice": f"1d{combat.check_sides}",
                "stat": stat,
                "score": result.score,
                "original_roll": result.roll,
                "original_success": result.passed,
                "cause": reason,
            }
    if triggered is not None and pending is None:
        result = reactions.apply_save_effect(
            triggered,
            result,
            reroll=lambda: resolve_save(combat, result.score, rng=rng, plus=plus),
            resolve_total=lambda total: resolve_save(combat, result.score, roll=total, plus=plus),
        )
    record(
        db,
        campaign_id,
        CharacterSaved(
            name=character.name,
            stat=stat,
            roll=result.roll,
            score=result.score,
            passed=result.passed,
            cause=reason,
            automatic=auto_fail,
            reaction=(
                triggered.text
                if triggered is not None and pending is None and triggered.reaction.uses <= 0
                else ""
            ),
        ),
    )
    if triggered is not None and pending is None:
        reactions.use(db, campaign_id, character, triggered)
    db.commit()
    payload: dict[str, Any] = {
        "name": character.name,
        "stat": stat,
        "roll": result.roll,
        "score": result.score,
        "passed": result.passed,
    }
    if condition_mode != "normal":
        payload["roll_mode"] = condition_mode
    if auto_fail:
        payload["automatic"] = True
    if modifier:
        payload["modifier"] = modifier
        payload["base_score"] = score
    if triggered is not None and pending is None:
        payload["reaction"] = triggered.text
    if pending is not None:
        pending["initial"] = dict(payload)
        payload["reaction_pending"] = pending
    return payload
