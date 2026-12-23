"""JSON event triggers: data-only hooks that run effect lists when the engine reaches a point.

A `trigger` definition names an event such as `rest` or `timer_expired`, optional `when` filters
over that event's context, and effect ops to run. A feature may also carry inline triggers,
which apply only to its holder. Python hooks in a rule set's module still work alongside these.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from typing import Any

from sqlmodel import Session

from cygnusloom.content.library import RuleSet, TriggerDefinition
from cygnusloom.services.effects import EffectContext, run_campaign_effects, run_effects
from cygnusloom.services.events import PC_KIND, load_state, name_key, same_item_name


def _same(actual: object, expected: object) -> bool:
    """JSON-style equality, keeping booleans distinct from 0 and 1."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    return actual == expected


def _matches(when: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    """Whether every `when` filter matches the context; a list means any listed value."""
    for key, expected in when.items():
        actual = context.get(key)
        values = expected if isinstance(expected, list) else [expected]
        if not any(_same(actual, value) for value in values):
            return False
    return True


def _living_characters(state: Any) -> list[str]:
    return [
        character.name
        for character in state.characters.values()
        if character.kind == PC_KIND and not character.dead
    ]


def _effect_context(rule_set: RuleSet, rng: random.Random | None) -> EffectContext:
    return EffectContext(
        rng=rng or random.Random(),
        combat=rule_set.combat,
        counters=rule_set.counters,
        conditions=rule_set.conditions,
        spec=rule_set.character,
        clock_definitions=rule_set.campaign_clocks,
        item_sizes=rule_set.item_sizes,
        clock_rules=rule_set.clock,
        timer_definitions=rule_set.timers,
        rule_set=rule_set,
    )


def _run(
    db: Session,
    campaign_id: int,
    rule_set: RuleSet,
    trigger: TriggerDefinition,
    target: str,
    context: Mapping[str, Any],
    cx: EffectContext,
    cause: str,
    plus: str,
) -> None:
    if trigger.target == "campaign":
        run_campaign_effects(db, campaign_id, trigger.effects, cx, cause, plus=plus)
        return
    if target:
        run_effects(db, campaign_id, target, trigger.effects, cx, cause, plus=plus)


def fire_triggers(
    db: Session,
    campaign_id: int,
    rule_set: RuleSet | None,
    event: str,
    *,
    characters: Sequence[str] | None = None,
    context: Mapping[str, Any] | None = None,
    rng: random.Random | None = None,
    plus: str = "sum",
    cause: str = "",
) -> list[str]:
    """Run matching JSON triggers for one engine event. Returns the ids that fired.

    `characters` names the event's subjects, such as the recovering party of a rest or the
    holder of an expired timer. When omitted, `character`-targeted triggers run on every living
    player character. Feature triggers always run on the character holding the feature.
    """
    if rule_set is None:
        return []
    state = load_state(db, campaign_id)
    data = dict(context or {})
    subjects = list(characters) if characters is not None else _living_characters(state)
    known = [name for name in subjects if name_key(name) in state.characters]
    fired: list[str] = []
    cx = _effect_context(rule_set, rng)
    event_cause = cause or f"the {event.replace('_', ' ')} trigger"
    for trigger in sorted(rule_set.triggers.values(), key=lambda item: (item.on, item.id)):
        if trigger.on != event or not _matches(trigger.when, data):
            continue
        fired.append(trigger.id)
        if trigger.target == "campaign":
            _run(db, campaign_id, rule_set, trigger, "", data, cx, event_cause, plus)
            continue
        targets = _living_characters(state) if trigger.target == "party" else known
        for target in targets:
            _run(
                db,
                campaign_id,
                rule_set,
                trigger,
                target,
                data,
                cx,
                f"{event_cause} ({trigger.id})",
                plus,
            )
    # Inline feature and carried-item triggers belong to their character only.
    for name in known:
        character = state.characters[name_key(name)]
        inline: list[tuple[TriggerDefinition, str]] = []
        for feature_id in character.features:
            feature = rule_set.character.features.get(feature_id)
            if feature is None:
                continue
            for index, raw in enumerate(feature.triggers, start=1):
                if isinstance(raw, TriggerDefinition):
                    inline.append((raw, raw.id or f"{feature.id}#{index}"))
        for carried in character.items:
            template = next(
                (
                    item
                    for item in rule_set.character.items.values()
                    if same_item_name(item.name, carried.name)
                ),
                None,
            )
            if template is None:
                continue
            for index, raw in enumerate(template.triggers, start=1):
                if isinstance(raw, TriggerDefinition):
                    inline.append((raw, raw.id or f"{template.id}#{index}"))
        for trigger, label in inline:
            if trigger.on != event or not _matches(trigger.when, data):
                continue
            fired.append(label)
            run_effects(
                db,
                campaign_id,
                character.name,
                trigger.effects,
                cx,
                f"{event_cause} ({label})",
                plus=plus,
            )
    return fired
