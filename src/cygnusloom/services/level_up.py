"""The player's level-up and Advancement page.

The rule set's JSON says which pools a level grants, what each pick costs, and which campaign
option names its experience track. The rule set's Python hooks apply the automatic level gains
and the mechanical change of each pick. This module turns that data into a page and validates
the player's submission before any change is recorded.
"""

from __future__ import annotations

import inspect
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import Engine
from sqlmodel import Session

from cygnusloom.content.character import (
    check_feature_choice_groups,
    feature_choice_options,
    feature_choice_views,
)
from cygnusloom.content.library import (
    LevelUpPick,
    LevelUpRules,
    RuleSet,
    WorldContent,
)
from cygnusloom.db.models import Campaign
from cygnusloom.rules.context import ToolContext
from cygnusloom.services import counters as counter_service
from cygnusloom.services import hireling_levels
from cygnusloom.services.advancements import learnable_features
from cygnusloom.services.common import InvalidInput, session_scope
from cygnusloom.services.events import (
    PC_KIND,
    Character,
    FeatureLearned,
    load_state,
    name_key,
    record,
)
from cygnusloom.services.world import WorldTools

# What the page shows when a level or a pool of picks is ready.
LEVEL = "level"
PICKS = "picks"
OPTION = "options"

# One field per feature pick: pick-<pick id>-<index>. The index is only used to keep the fields
# distinct; the pick id may itself contain hyphens.
FEATURE_FIELD = re.compile(r"^pick-(?P<pick>.+)-(?P<index>\d+)$")


@dataclass(frozen=True)
class AdvancementPage:
    """What the advancement page shows, and what a submission means."""

    kind: str
    character: str
    label: str
    # The level-up rules in play, if the rule set has any.
    level_up: LevelUpRules | None = None
    # The summary the rule set's hook returned: the level, XP, and automatic gains.
    summary: Mapping[str, Any] | None = None
    # The pool points the pending level will add, taken from the same projection that applies
    # the level, so planning the picks and applying them cannot disagree.
    grants: Mapping[str, int] = field(default_factory=dict)
    # The picks a player may spend now, with their options and costs.
    picks: tuple[Mapping[str, Any], ...] = ()
    # The picks grouped into the rule set's advancement layout, in its order.
    pick_sections: tuple[Mapping[str, Any], ...] = ()
    # A multiclass character's classes, so a banked pick can say which class it belongs to.
    class_options: tuple[Mapping[str, Any], ...] = ()
    class_id: str = ""
    # The rule set's Advancement options, when its counter is full.
    options: tuple[Mapping[str, Any], ...] = ()
    # The Advancement rules whose counter is available.
    advancement: Any = None
    # The character's level now, so the page can say which level its picks belong to.
    level: int = 0
    # Whether the page advances a hireling rather than the player character.
    hireling: bool = False
    # The hireling's employer, so the page can say whose level the hireling follows.
    employer: str = ""
    # Why the page is blocked, if it is.
    blocked: str = ""


def level_ready(
    state: Any,
    pc: Character,
    rules: LevelUpRules,
    counters: Mapping[str, Any],
) -> bool:
    """Whether the character has reached the next level's threshold. This is true in milestone
    mode too once the GM has granted the milestone, because that grant fills the experience to
    the threshold and the player takes the level on the same page."""
    progress = rules.progress(state.options, pc.counters, counters)
    return progress.next_xp is not None and progress.xp >= progress.next_xp


def advancement_due(state: Any, rule_set: RuleSet, pc: Character | None = None) -> bool:
    """Whether this player must choose an advancement before the game continues. Without `pc`,
    the campaign's primary player character is checked.

    A level whose XP threshold is reached pauses play. So does a point of an Advancement pool,
    because taking it is the player's choice. Unspent skill points and similar optional training
    do not pause play.
    """
    pc = pc if pc is not None else state.pc()
    if pc is None or pc.out_of_play or pc.kind != PC_KIND:
        return False
    for rules in rule_set.level_ups.values():
        if not has_leveling_template(pc, rule_set, rules):
            continue
        if level_ready(state, pc, rules, rule_set.counters):
            return True
    for advancement in rule_set.advancements.values():
        counter = rule_set.counters[advancement.counter]
        if pc.counters.get(advancement.counter, counter.initial) > 0:
            return True
    return False


def has_leveling_template(pc: Character, rule_set: RuleSet, rules: LevelUpRules) -> bool:
    """Whether the character has a template the rule set needs for a level."""
    if not rules.template_kinds:
        return True
    return any(
        rule_set.character.templates.get(template_id) is not None
        and rule_set.character.templates[template_id].kind in rules.template_kinds
        for template_id in pc.templates.values()
    )


def start_level_rules(rule_set: RuleSet) -> LevelUpRules | None:
    """The level-up rules a new character can choose a starting level with, if the rule set
    has levels at all."""
    return next(iter(rule_set.level_ups.values()), None)


def start_level_options(rule_set: RuleSet) -> tuple[int, ...]:
    """The starting levels the creation form offers, or an empty tuple without levels."""
    rules = start_level_rules(rule_set)
    return tuple(range(1, rules.max_level + 1)) if rules is not None else ()


def has_creation_picks(rule_set: RuleSet) -> bool:
    """Whether the rule set asks a new character for level-up picks while it is being built."""
    rules = start_level_rules(rule_set)
    return bool(rules is not None and rules.creation_picks)


def creation_pick_views(
    rule_set: RuleSet, ctx: ToolContext
) -> Mapping[str, tuple[Mapping[str, Any], ...]]:
    """The creation picks each template offers, by template id.

    A template offers a pick when its counters give the pick's pool points at level 1, so a
    class shows only the spells and cantrips its own starting counters buy. The rule set's
    `creation_options` hook lists the choices before the character exists; without one, the
    pick's feature type and tags list them."""
    rules = start_level_rules(rule_set)
    if rules is None or not rules.creation_picks:
        return {}
    spec = rule_set.character
    views: dict[str, list[Mapping[str, Any]]] = {}
    for template in spec.templates.values():
        offered: list[Mapping[str, Any]] = []
        for pick in rules.creation_picks:
            available = int(template.counters.get(pick.counter, 0))
            if available <= 0:
                continue
            options = _creation_options(rule_set, pick, ctx, template.id)
            if not options:
                continue
            offered.append(
                {
                    "id": pick.id,
                    "label": pick.label,
                    "available": available,
                    "options": options,
                }
            )
        if offered:
            views[template.id] = tuple(offered)
    return views


def _creation_options(
    rule_set: RuleSet, pick: LevelUpPick, ctx: ToolContext, template_id: str
) -> list[Mapping[str, Any]]:
    """The options a new character may choose for one creation pick."""
    if pick.creation_options is not None:
        return list(pick.creation_options(pick, ctx, template_id))
    spec = rule_set.character
    return [
        {
            "id": feature.id,
            "name": feature.name,
            "description": feature.description,
            "rank": feature.rank,
            "repeatable": feature.repeatable,
        }
        for feature in spec.features.values()
        if feature.feature_type == pick.feature_type
        and (not pick.tags or feature.tag in pick.tags)
        and feature.id not in pick.exclude
    ]


def check_creation_picks(
    rule_set: RuleSet,
    ctx: ToolContext,
    templates: Mapping[str, str],
    chosen: Mapping[str, Sequence[str]],
    form: Mapping[str, Any],
) -> None:
    """Refuse a creation pick the chosen templates do not offer, before the character is made."""
    rules = start_level_rules(rule_set)
    if rules is None or not rules.creation_picks:
        return
    spec = rule_set.character
    selected = []
    seen: set[str] = set()
    for template_id in templates.values():
        template = spec.templates.get(str(template_id))
        if template is None or template.id in seen:
            continue
        seen.add(template.id)
        selected.append(template)
    preview = creation_pick_views(rule_set, ctx)
    granted = {item.feature for template in selected for item in template.features}
    # A feature choice can teach a spell of the same type, such as Magic Initiate's cantrips.
    # It is learned during creation, so a class pick cannot choose it a second time.
    for name, value in form.items():
        if not str(name).startswith("feature-choice-"):
            continue
        feature = spec.features.get(str(value))
        if feature is not None:
            granted.add(feature.id)
    for pick in rules.creation_picks:
        available = sum(int(template.counters.get(pick.counter, 0)) for template in selected)
        values = [str(value) for value in chosen.get(pick.id, ()) if value]
        if len(values) > available:
            raise InvalidInput(
                f"{pick.label} offers {available} pick{'' if available == 1 else 's'}; "
                f"{len(values)} were chosen"
            )
        allowed: dict[str, Mapping[str, Any]] = {}
        for template in selected:
            for view in preview.get(template.id, ()):
                if view["id"] == pick.id:
                    allowed.update({str(option["id"]): option for option in view["options"]})
        for value in values:
            if value not in allowed:
                raise InvalidInput(
                    f"{value!r} is not one of the {pick.label.lower()} this character can choose"
                )
            feature = spec.features.get(value)
            if feature is not None and value in granted and not feature.repeatable:
                raise InvalidInput(f"{feature.name} is already granted by another choice")
            if values.count(value) > 1 and not (feature is not None and feature.repeatable):
                name = feature.name if feature is not None else value
                raise InvalidInput(f"{name} was chosen twice")
            _check_feature_choices(spec, value, form)


def apply_creation_picks(
    engine: Engine,
    campaign_id: int,
    rule_set: RuleSet,
    world: WorldContent,
    name: str,
    chosen: Mapping[str, Sequence[str]],
    form: Mapping[str, Any],
) -> None:
    """Spend the level-up picks a newly recorded character has at creation.

    Blank picks roll a legal option, so a character begins complete; a pick with no legal
    option left stays banked for the normal advancement page rather than failing creation."""
    rules = start_level_rules(rule_set)
    if rules is None or not rules.creation_picks:
        return
    creation_rules = replace(rules, picks={pick.id: pick for pick in rules.creation_picks})
    ctx = tool_context(engine, campaign_id, rule_set, world)
    with session_scope(engine) as db:
        pc = load_state(db, campaign_id).characters.get(name_key(name))
    if pc is None or pc.kind != PC_KIND:
        raise InvalidInput(f"there is no player character named {name!r}")
    views = pick_views(pc, rule_set, creation_rules, None, {}, ctx)
    if not views:
        return
    submitted = dict(form)
    for view in views:
        offered = {str(option["id"]) for option in view.get("options", ())}
        # The form was checked before creation, but a feature choice can have taught a spell
        # since then. Keep the legal choices and roll the rest rather than leaving every pick
        # banked because one choice became known elsewhere.
        values: list[str] = []
        for value in chosen.get(str(view["id"]), ()):
            if value and str(value) in offered and str(value) not in values:
                values.append(str(value))
        for index, value in enumerate(_fill_creation_pick(view, values)):
            submitted[f"pick-{view['id']}-{index}"] = value
    page = AdvancementPage(
        kind=PICKS,
        character=pc.name,
        label="Starting picks",
        level_up=creation_rules,
        picks=tuple(views),
        level=_new_level(pc, rule_set, None),
    )
    _apply_changes(
        page,
        _plan_picks(page, engine, campaign_id, rule_set, ctx, submitted, ""),
        ctx,
        submitted,
        "",
    )


def _fill_creation_pick(view: Mapping[str, Any], chosen: Sequence[str]) -> list[str]:
    """Keep the player's choices and roll the blank picks from the options they did not take."""
    values = [str(value) for value in chosen]
    taken = set(values)
    pool = [
        str(option["id"]) for option in view.get("options", ()) if str(option["id"]) not in taken
    ]
    random.shuffle(pool)
    while len(values) < int(view["available"]) and pool:
        values.append(pool.pop())
    return values


def check_start_level(rule_set: RuleSet, start_level: int) -> None:
    """Refuse a starting level the rule set cannot grant."""
    rules = start_level_rules(rule_set)
    if rules is None:
        raise InvalidInput("this rule set has no levels to start at")
    if not isinstance(start_level, int) or not 1 <= start_level <= rules.max_level:
        raise InvalidInput(f"the starting level must be from 1 to {rules.max_level}")


def grant_start_level(
    db: Session,
    campaign_id: int,
    rule_set: RuleSet,
    name: str,
    start_level: int,
) -> None:
    """Give a new character the experience their starting level implies, so the normal
    advancement page offers every level from 2 up in turn and the player makes each level's
    choices there. Level 1 earns nothing."""
    check_start_level(rule_set, start_level)
    rules = start_level_rules(rule_set)
    assert rules is not None
    if start_level == 1:
        return
    state = load_state(db, campaign_id)
    character = state.characters.get(name_key(name))
    if character is None:
        raise InvalidInput(f"there is no character named {name!r}")
    rate = state.options.get(rules.rate_option) or next(iter(rules.tracks))
    track = rules.tracks.get(rate) or next(iter(rules.tracks.values()))
    earned = track[start_level - 1]
    counter = rule_set.counters[rules.xp_counter]
    current = character.counters.get(rules.xp_counter, counter.initial)
    if current >= earned:
        return
    counter_service.adjust_counter(
        db,
        campaign_id,
        character.name,
        rules.xp_counter,
        earned - current,
        counters=rule_set.counters,
        conditions=rule_set.conditions,
        combat=rule_set.combat,
        rng=random.Random(),
        plus=rule_set.plus,
        reason=f"starting at level {start_level}",
        spec=rule_set.character,
    )


def owner_pc_level(state: Any, rule_set: RuleSet) -> int | None:
    """The level of the campaign owner's player character, or None when the rule set has no
    levels or the owner has no character yet."""
    rules = start_level_rules(rule_set)
    if rules is None:
        return None
    owner_id = getattr(state, "owner_id", None)
    if owner_id is None:
        return None
    pc = state.player_character(owner_id)
    if pc is None or pc.kind != PC_KIND:
        return None
    counter = rule_set.counters.get(rules.level_counter)
    if counter is None:
        return None
    level = pc.counters.get(rules.level_counter, counter.initial)
    return level if isinstance(level, int) else None


def sync_owner_start_level(db: Session, campaign_id: int, rule_set: RuleSet, name: str) -> None:
    """Keep the campaign's starting level equal to the owner's character level while the
    campaign follows it. Only a change to the owner's own level moves it."""
    state = load_state(db, campaign_id)
    owner_id = getattr(state, "owner_id", None)
    owner = state.player_character(owner_id) if owner_id is not None else None
    if owner is None or name_key(owner.name) != name_key(name):
        return
    campaign = db.get(Campaign, campaign_id)
    if campaign is None or not campaign.follow_owner_level:
        return
    level = owner_pc_level(state, rule_set)
    if level is None or level == campaign.start_level:
        return
    campaign.start_level = level
    db.add(campaign)
    db.commit()


def controlled_characters(state: Any, player_id: int) -> list[Character]:
    """The player character this account plays and every hireling in their company. A hireling
    belongs to the player of the character who hired it, not to the campaign owner by default."""
    found: list[Character] = []
    pc = state.player_character(player_id)
    if pc is not None:
        found.append(pc)
    for character in state.characters.values():
        if not character.hireling or character.kind != PC_KIND:
            continue
        employer = state.characters.get(name_key(character.employer))
        if employer is not None and state.owned_by(employer, player_id):
            found.append(character)
    return found


def advancement_due_for_player(state: Any, rule_set: RuleSet, player_id: int) -> bool:
    """Whether any character this account controls must advance before play continues."""
    return any(
        advancement_due(state, rule_set, character)
        for character in controlled_characters(state, player_id)
    )


def pages_for_player(
    engine: Engine,
    campaign_id: int,
    rule_set: RuleSet,
    world: WorldContent,
    player_id: int,
) -> list[AdvancementPage]:
    """Every advancement page this account has waiting, the player character first."""
    with session_scope(engine) as db:
        state = load_state(db, campaign_id)
    pages: list[AdvancementPage] = []
    for character in controlled_characters(state, player_id):
        page = page_view(engine, campaign_id, rule_set, world, character.name)
        if page is not None:
            pages.append(page)
    return pages


def page_view(
    engine: Engine,
    campaign_id: int,
    rule_set: RuleSet,
    world: WorldContent,
    pc_name: str | None = None,
    class_choice: str = "",
) -> AdvancementPage | None:
    """The page for one player character's next advancement, or None when none is available.
    Without `pc_name`, the campaign's primary player character is used; a shared campaign passes
    the viewing player's character name."""
    with session_scope(engine) as db:
        state = load_state(db, campaign_id)
    pc = state.characters.get(name_key(pc_name)) if pc_name else state.pc()
    if pc is None or pc.out_of_play or pc.kind != PC_KIND:
        return None
    level_rules = next(iter(rule_set.level_ups.values()), None)
    if level_rules is not None and has_leveling_template(pc, rule_set, level_rules):
        ctx = tool_context(engine, campaign_id, rule_set, world)
        if level_ready(state, pc, level_rules, rule_set.counters):
            if level_rules.summary_class is not None:
                summary = level_rules.summary_class(pc.name, ctx, class_choice)
            elif level_rules.summary is not None:
                summary = level_rules.summary(pc.name, ctx)
            else:
                summary = {}
            summary = {
                **summary,
                "feature_choices": _new_feature_choice_views(rule_set, summary),
            }
            if level_rules.progress(state.options, pc.counters, rule_set.counters).milestone:
                summary["milestone"] = True
            grants = {
                str(counter): int(points) for counter, points in summary.get("grants", {}).items()
            }
            picked_class = class_choice or str(summary.get("class_id", ""))
            class_level = summary.get("class_level")
            picks = pick_views(
                pc,
                rule_set,
                level_rules,
                summary,
                grants,
                ctx,
                class_choice=picked_class,
                class_level=int(class_level) if class_level else None,
            )
            return AdvancementPage(
                kind=LEVEL,
                character=pc.name,
                label=level_rules.label,
                level_up=level_rules,
                summary=summary,
                grants=grants,
                picks=picks,
                pick_sections=_pick_sections(rule_set, picks),
                level=_new_level(pc, rule_set, summary),
                hireling=pc.hireling,
                employer=pc.employer,
            )
        classes = _class_choices(pc, rule_set)
        picked_class = class_choice or (str(classes[-1]["id"]) if classes else "")
        picks = pick_views(pc, rule_set, level_rules, None, {}, ctx, class_choice=picked_class)
        if picks:
            return AdvancementPage(
                kind=PICKS,
                character=pc.name,
                label="Spend picks",
                level_up=level_rules,
                picks=picks,
                pick_sections=_pick_sections(rule_set, picks),
                class_options=classes,
                class_id=picked_class,
                level=_new_level(pc, rule_set, None),
                hireling=pc.hireling,
                employer=pc.employer,
            )
    for advancement in rule_set.advancements.values():
        counter = rule_set.counters[advancement.counter]
        if pc.counters.get(advancement.counter, counter.initial) > 0:
            return AdvancementPage(
                kind=OPTION,
                character=pc.name,
                label=advancement.label,
                advancement=advancement,
                options=option_views(pc, rule_set, advancement),
                level=_new_level(pc, rule_set, None),
                hireling=pc.hireling,
                employer=pc.employer,
            )
    return None


def pick_views(
    pc: Character,
    rule_set: RuleSet,
    level_rules: LevelUpRules,
    summary: Mapping[str, Any] | None,
    grants: Mapping[str, int],
    ctx: ToolContext | None,
    class_choice: str = "",
    class_level: int | None = None,
) -> tuple[Mapping[str, Any], ...]:
    """The pools a level-up or a training session lets the player spend, with their choices."""
    views: list[Mapping[str, Any]] = []
    for pick in level_rules.picks.values():
        counter = rule_set.counters[pick.counter]
        marked = pc.counters.get(pick.counter, counter.initial)
        available = marked + int(grants.get(pick.counter, 0))
        if available <= 0:
            continue
        if pick.kind == "skill":
            views.append(
                _skill_view(
                    pc,
                    rule_set,
                    pick,
                    available,
                    summary,
                    ctx,
                    class_choice,
                )
            )
        elif pick.kind == "stat":
            views.append(_stat_view(pc, rule_set, pick, available, summary))
        elif pick.kind == "feature" and ctx is not None:
            # A banked pick has no level projection; its options fall back to the class's
            # current level, so a low-level class does not offer high-level spells.
            level = (
                class_level or _new_level(pc, rule_set, summary) if summary is not None else None
            )
            options = (
                pick.options(pc.name, pick, ctx, level, class_choice=class_choice)
                if pick.options and class_choice
                else pick.options(pc.name, pick, ctx, level)
                if pick.options
                else []
            )
            if summary is not None and pick.options and not options:
                # This class grants no choice from this pool, such as a Fighter level offering no
                # spells; the banked points remain for the class that can spend them.
                continue
            for option in options:
                feature = rule_set.character.features.get(option.get("id", ""))
                if feature is not None:
                    option["picks"] = [
                        dict(choice) for choice in feature_choice_views(rule_set.character, feature)
                    ]
            views.append(
                {
                    "id": pick.id,
                    "label": pick.label,
                    "kind": pick.kind,
                    "available": available,
                    "options": options,
                    "feature_choices": [
                        {
                            "id": option["id"],
                            "name": option["name"],
                            "description": option.get("description", ""),
                            "picks": option["picks"],
                        }
                        for option in options
                        if option.get("picks")
                    ],
                }
            )
    return tuple(views)


def _pick_sections(
    rule_set: RuleSet, picks: tuple[Mapping[str, Any], ...]
) -> tuple[Mapping[str, Any], ...]:
    """Group the picks the way the rule set's advancement layout reads. A pick the layout does
    not name is shown under More choices, so a rule set can never hide one."""
    if not picks:
        return ()
    by_id = {str(pick["id"]): pick for pick in picks}
    layout = rule_set.character.layouts.get("advancement")
    sections: list[dict[str, Any]] = []
    used: set[str] = set()
    for section in layout.sections if layout is not None else ():
        chosen = [by_id[item] for item in section.items if item in by_id and item not in used]
        used.update(item for item in section.items if item in by_id)
        if chosen:
            sections.append(
                {
                    "id": section.id,
                    "label": section.label,
                    "description": section.description,
                    "picks": chosen,
                }
            )
    leftovers = [pick for pick in picks if str(pick["id"]) not in used]
    if leftovers or not sections:
        sections.append(
            {
                "id": "more",
                "label": "More choices" if sections else "Spend picks",
                "description": "",
                "picks": leftovers or list(picks),
            }
        )
    return tuple(sections)


def _skill_view(
    pc: Character,
    rule_set: RuleSet,
    pick: LevelUpPick,
    available: int,
    summary: Mapping[str, Any] | None,
    ctx: ToolContext | None = None,
    class_choice: str = "",
) -> Mapping[str, Any]:
    """Every skill's current level and the levels it could be raised to."""
    spec = rule_set.character
    first = spec.skill_progression.first_level if spec.skill_progression else 1
    level = _new_level(pc, rule_set, summary)
    allowed = _allowed_skills(pick, pc, ctx, level, class_choice)
    skills = []
    for skill in spec.skills.values():
        if allowed is not None and skill.id not in allowed:
            continue
        current = spec.skill_level(pc.skills, skill.id)
        targets = []
        for target in sorted(pick.costs):
            if target <= current:
                continue
            cost = _skill_cost(pick, current, target, first)
            minimum = max(
                (pick.minimum_levels.get(step, 0) for step in range(current + 1, target + 1)),
                default=0,
            )
            if cost is None or level < minimum:
                continue
            targets.append({"level": target, "cost": cost, "minimum_level": minimum})
        if targets:
            skills.append(
                {
                    "id": skill.id,
                    "name": skill.name,
                    "icon": skill.icon,
                    "current": current,
                    "targets": targets,
                }
            )
    return {
        "id": pick.id,
        "label": pick.label,
        "kind": pick.kind,
        "counter": pick.counter,
        "available": available,
        "skills": skills,
    }


def _allowed_skills(
    pick: LevelUpPick,
    pc: Character,
    ctx: ToolContext | None,
    level: int | None,
    class_choice: str,
) -> set[str] | None:
    """The skill ids a pick's option hook allows, or None when the pick allows every skill."""
    if pick.options is None or ctx is None:
        return None
    if class_choice:
        options = pick.options(pc.name, pick, ctx, level, class_choice=class_choice)
    else:
        options = pick.options(pc.name, pick, ctx, level)
    return {str(option) for option in options}


def _stat_view(
    pc: Character,
    rule_set: RuleSet,
    pick: LevelUpPick,
    available: int,
    summary: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    """The attributes a skill point may raise, and the next boost's cost."""
    spec = rule_set.character
    level = _new_level(pc, rule_set, summary)
    bought = 0
    if pick.limit_counter:
        counter = rule_set.counters[pick.limit_counter]
        bought = pc.counters.get(pick.limit_counter, counter.initial)
    next_step = bought + 1
    cost = pick.costs.get(next_step)
    minimum = pick.minimum_levels.get(next_step)
    stats = []
    for stat in spec.stats.values():
        if stat.derived is not None:
            continue
        if pick.stat_group and stat.swap_group != pick.stat_group:
            continue
        value = pc.stats.get(stat.id, stat.low)
        if pick.maximum is not None and value >= pick.maximum:
            continue
        stats.append({"id": stat.id, "name": stat.name, "value": value})
    steps = [
        {
            "step": step,
            "cost": pick.costs[step],
            "minimum_level": pick.minimum_levels.get(step, 0),
        }
        for step in sorted(pick.costs)
        if step >= next_step
    ]
    return {
        "id": pick.id,
        "label": pick.label,
        "kind": pick.kind,
        "counter": pick.counter,
        "available": available,
        "level": level,
        "bought": bought,
        "next_cost": cost,
        "next_minimum": minimum,
        "can_raise": cost is not None and (minimum is None or level >= minimum),
        "next_step": next_step,
        "steps": steps,
        "stats": stats,
    }


def option_views(
    pc: Character, rule_set: RuleSet, advancement: Any
) -> tuple[Mapping[str, Any], ...]:
    """The Advancement options the player may take, with the stat or feature each asks for."""
    spec = rule_set.character
    views = []
    for option in advancement.options.values():
        taken = pc.advancements_taken.get(option.value, 0)
        if option.limit is not None and taken >= option.limit:
            continue
        stats = []
        if option.picks:
            maximum = option.maximum_for(pc.counters)
            stats = [
                {"id": stat.id, "name": stat.name}
                for stat in spec.stats.values()
                if stat.derived is None
                and (maximum is None or pc.stats.get(stat.id, stat.low) < maximum)
            ]
        features: list[dict[str, Any]] = [
            {
                "id": feature.id,
                "name": feature.name,
                "description": feature.description,
                "rank": str(feature.rank),
                "repeatable": "true" if feature.repeatable else "",
                "picks": [dict(choice) for choice in feature_choice_views(spec, feature)]
                if feature.picks
                else [],
            }
            for feature in learnable_features(option.learn, pc, spec.features, spec)
        ]
        views.append(
            {
                "value": option.value,
                "label": option.label,
                "text": option.text,
                "picks": option.picks,
                "stats": stats,
                "features": features,
                "feature_choices": [
                    {
                        "id": feature["id"],
                        "name": feature["name"],
                        "description": feature.get("description", ""),
                        "picks": feature["picks"],
                    }
                    for feature in features
                    if feature["picks"]
                ],
                "needs_feature": option.learn is not None,
                "available": not (option.picks and not stats)
                and not (option.learn is not None and not features),
            }
        )
    return tuple(views)


def _new_feature_choice_views(
    rule_set: RuleSet, summary: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """The choices the features a level grants ask for, so the player can answer them then."""
    views: list[dict[str, Any]] = []
    spec = rule_set.character
    for feature_id in summary.get("features", ()):
        feature = spec.features.get(str(feature_id))
        if feature is None or not feature.picks:
            continue
        views.append(
            {
                "id": feature.id,
                "name": feature.name,
                "description": feature.description,
                "picks": [dict(choice) for choice in feature_choice_views(spec, feature)],
            }
        )
    return views


def _class_choices(pc: Character, rule_set: RuleSet) -> tuple[Mapping[str, Any], ...]:
    """A multiclass character's classes, for a banked pick's class selector."""
    levels = getattr(pc, "class_levels", None) or {}
    if len(levels) < 2:
        return ()
    templates = rule_set.character.templates
    return tuple(
        {
            "id": class_id,
            "name": templates[class_id].name if class_id in templates else class_id.title(),
            "level": level,
        }
        for class_id, level in levels.items()
    )


def _new_level(pc: Character, rule_set: RuleSet, summary: Mapping[str, Any] | None) -> int:
    """The character's level after the pending level-up, or their current level."""
    rules = next(iter(rule_set.level_ups.values()), None)
    if rules is None and "level" not in rule_set.counters:
        # A rule set that advances by period or Year rather than levels has no level number to
        # show on the page.
        return 0
    counter = rules.level_counter if rules is not None else "level"
    initial = rule_set.counters[counter].initial if counter in rule_set.counters else 1
    current = int(pc.counters.get(counter, initial))
    if summary is not None:
        return int(summary.get("new_level", current))
    return current


def apply_page(
    engine: Engine,
    campaign_id: int,
    rule_set: RuleSet,
    world: WorldContent,
    form: Mapping[str, Any],
    pc_name: str | None = None,
) -> AdvancementPage:
    """Apply the player's level-up or training choices after validating every one, and return
    the page that was applied so the caller can say what just happened."""
    class_choice = str(form.get("class", "")).strip()
    view = page_view(engine, campaign_id, rule_set, world, pc_name, class_choice)
    if view is None:
        raise InvalidInput("there is no advancement to take")
    ctx = tool_context(engine, campaign_id, rule_set, world)
    if view.kind == LEVEL and view.level_up is not None:
        _apply_level(view, engine, campaign_id, rule_set, ctx, form, class_choice)
    elif view.kind == PICKS and view.level_up is not None:
        _apply_picks(view, engine, campaign_id, rule_set, ctx, form, class_choice)
    elif view.kind == OPTION:
        _apply_option(view, ctx, form)
    else:
        raise InvalidInput("there is no advancement to take")
    return view


def _apply_level(
    view: AdvancementPage,
    engine: Engine,
    campaign_id: int,
    rule_set: RuleSet,
    ctx: ToolContext,
    form: Mapping[str, Any],
    class_choice: str = "",
) -> None:
    assert view.level_up is not None
    # Check every pick against the pools the page's projection says the new level grants, then
    # apply that same plan once the level has added those pools.
    changes = _plan_picks(view, engine, campaign_id, rule_set, ctx, form, class_choice)
    for entry in (view.summary or {}).get("feature_choices", ()):
        _check_feature_choices(rule_set.character, entry["id"], form)
    if view.level_up.apply_level_class is not None:
        view.level_up.apply_level_class(view.character, ctx, class_choice)
    else:
        view.level_up.apply_level(view.character, ctx)
    _apply_changes(view, changes, ctx, form, class_choice)
    for entry in (view.summary or {}).get("feature_choices", ()):
        _apply_feature_choices(view.character, entry["id"], ctx, form)
    # While the campaign follows the owner's level, a new character joins at the level the
    # owner's own character has reached.
    with session_scope(engine) as db:
        sync_owner_start_level(db, campaign_id, rule_set, view.character)
    # A hireling is always the employer's level. Queue the catch-up levels; the player still
    # makes the choices for them on this page.
    hireling_levels.sync_employer(ctx.world, view.character)


def _apply_picks(
    view: AdvancementPage,
    engine: Engine,
    campaign_id: int,
    rule_set: RuleSet,
    ctx: ToolContext,
    form: Mapping[str, Any],
    class_choice: str = "",
) -> None:
    _apply_changes(
        view,
        _plan_picks(view, engine, campaign_id, rule_set, ctx, form, class_choice),
        ctx,
        form,
        class_choice,
    )


def _apply_changes(
    view: AdvancementPage,
    changes: list[tuple[LevelUpPick, Any]],
    ctx: ToolContext,
    form: Mapping[str, Any],
    class_choice: str = "",
) -> None:
    for pick, value in changes:
        if pick.kind == "feature":
            for choice in value:
                _apply_pick(pick, view.character, choice, ctx, class_choice)
                _apply_feature_choices(view.character, choice, ctx, form)
        else:
            _apply_pick(pick, view.character, value, ctx, class_choice)


def _apply_pick(
    pick: LevelUpPick, character: str, value: Any, ctx: ToolContext, class_choice: str
) -> None:
    """Call a pick's apply hook, passing the chosen class when the rules for it accept one."""
    if class_choice and "class_choice" in inspect.signature(pick.apply).parameters:
        pick.apply(character, pick, value, ctx, class_choice=class_choice)
    else:
        pick.apply(character, pick, value, ctx)


def _plan_picks(
    view: AdvancementPage,
    engine: Engine,
    campaign_id: int,
    rule_set: RuleSet,
    ctx: ToolContext,
    form: Mapping[str, Any],
    class_choice: str = "",
) -> list[tuple[LevelUpPick, Any]]:
    """Validate every submitted pick against the current state and return what to apply."""
    pc = character_from(engine, campaign_id, view.character)
    if pc is None:
        raise InvalidInput(f"there is no character named {view.character!r}")
    assert view.level_up is not None
    grants = view.grants
    level = _new_level(pc, rule_set, view.summary)
    # A banked pick's options fall back to its class's current level, not the character's
    # total level, so a low-level class cannot spend the pick on high-level spells.
    option_level = level if view.summary is not None else None
    changes: list[tuple[LevelUpPick, Any]] = []
    spent: dict[str, int] = {}
    for pick in view.level_up.picks.values():
        counter = rule_set.counters[pick.counter]
        available = pc.counters.get(pick.counter, counter.initial) + int(
            grants.get(pick.counter, 0)
        )
        if pick.kind == "skill":
            picked = _skill_changes(pc, rule_set, pick, form, level, ctx, class_choice)
            cost = sum(change["cost"] for change in picked)
            if cost > available:
                raise InvalidInput(f"{pick.label} cost {cost} points; {available} are available")
            spent[pick.counter] = spent.get(pick.counter, 0) + cost
            changes.append((pick, {change["skill"]: change["level"] for change in picked}))
        elif pick.kind == "stat":
            remaining = available - spent.get(pick.counter, 0)
            picked = _stat_boosts(pc, rule_set, pick, form, level, remaining)
            cost = sum(boost["cost"] for boost in picked["boosts"])
            if cost > remaining:
                raise InvalidInput(f"{pick.label} cost {cost} points; {remaining} are left")
            spent[pick.counter] = spent.get(pick.counter, 0) + cost
            changes.append((pick, picked["counts"]))
        elif pick.kind == "feature":
            choices = _feature_choices(pick, form)
            if len(choices) > available:
                raise InvalidInput(
                    f"{pick.label} offers {available} pick"
                    f"{'' if available == 1 else 's'}; {len(choices)} were chosen"
                )
            options = (
                {
                    option["id"]: option
                    for option in (
                        pick.options(pc.name, pick, ctx, option_level, class_choice=class_choice)
                        if class_choice
                        else pick.options(pc.name, pick, ctx, option_level)
                    )
                }
                if pick.options
                else {}
            )
            seen: set[str] = set()
            spec = rule_set.character
            for choice in choices:
                held = spec.features.get(choice)
                if held is not None and choice in pc.features and not held.repeatable:
                    raise InvalidInput(f"{pc.name} already has {held.name}")
                if choice not in options:
                    raise InvalidInput(f"{choice!r} is not an available {pick.label.lower()}")
                if choice in seen and not options[choice].get("repeatable"):
                    raise InvalidInput(f"{options[choice]['name']} was chosen twice")
                seen.add(choice)
                _check_feature_choices(spec, choice, form)
            changes.append((pick, choices))
    return changes


def _skill_changes(
    pc: Character,
    rule_set: RuleSet,
    pick: LevelUpPick,
    form: Mapping[str, Any],
    level: int,
    ctx: ToolContext | None = None,
    class_choice: str = "",
) -> list[dict[str, Any]]:
    spec = rule_set.character
    first = spec.skill_progression.first_level if spec.skill_progression else 1
    allowed = _allowed_skills(pick, pc, ctx, level, class_choice)
    raised: dict[str, int] = {}
    for skill in spec.skills.values():
        raw = form.get(f"skill-{pick.id}-{skill.id}", "")
        if raw in ("", None):
            continue
        if allowed is not None and skill.id not in allowed:
            raise InvalidInput(
                f"{skill.name} is not one of the skills this {pick.label.lower()} offers"
            )
        try:
            target = int(raw)
        except (TypeError, ValueError):
            raise InvalidInput(f"Choose a level for {skill.name}") from None
        current = spec.skill_level(pc.skills, skill.id)
        if target <= current:
            continue
        if target not in pick.costs:
            raise InvalidInput(f"{skill.name} cannot be raised to level {target}")
        minimum = max(
            (pick.minimum_levels.get(step, 0) for step in range(current + 1, target + 1)),
            default=0,
        )
        if level < minimum:
            raise InvalidInput(
                f"{skill.name} level {target} needs character level {minimum}; "
                f"{pc.name} will be level {level}"
            )
        if _skill_cost(pick, current, target, first) is None:
            raise InvalidInput(
                f"{skill.name} cannot be raised straight to level {target}; "
                "raise it one level at a time"
            )
        raised[skill.id] = target
    return [
        {
            "skill": skill,
            "level": target,
            "cost": _skill_cost(pick, spec.skill_level(pc.skills, skill), target, first) or 0,
        }
        for skill, target in raised.items()
    ]


def _skill_cost(pick: LevelUpPick, current: int, target: int, first_level: int = 1) -> int | None:
    """The total cost to raise a skill from `current` to `target`, or None when a step has
    none. An untrained skill starts at the rule set's first trained level, so a progression
    that begins at level 2 charges that level's cost once."""
    total = 0
    for step in range(max(current + 1, first_level), target + 1):
        cost = pick.costs.get(step)
        if cost is None:
            return None
        total += cost
    return total


def _stat_boosts(
    pc: Character,
    rule_set: RuleSet,
    pick: LevelUpPick,
    form: Mapping[str, Any],
    level: int,
    available: int,
) -> dict[str, Any]:
    spec = rule_set.character
    counter = rule_set.counters[pick.limit_counter] if pick.limit_counter else None
    bought = pc.counters.get(pick.limit_counter, counter.initial) if counter else 0
    counts: dict[str, int] = {}
    boosts: list[dict[str, int]] = []
    for stat in spec.stats.values():
        if stat.derived is not None:
            continue
        if pick.stat_group and stat.swap_group != pick.stat_group:
            continue
        raw = form.get(f"stat-{pick.id}-{stat.id}", "")
        if raw in ("", None):
            continue
        try:
            count = int(raw)
        except (TypeError, ValueError):
            raise InvalidInput(f"Choose how many boosts to buy for {stat.name}") from None
        if count < 0:
            raise InvalidInput(f"Choose how many boosts to buy for {stat.name}")
        if count == 0:
            continue
        value = pc.stats.get(stat.id, stat.low)
        if pick.maximum is not None and value + count > pick.maximum:
            raise InvalidInput(f"{stat.name} cannot rise above {pick.maximum}")
        for offset in range(count):
            step = bought + len(boosts) + 1
            cost = pick.costs.get(step)
            minimum = pick.minimum_levels.get(step)
            if cost is None:
                raise InvalidInput(f"{pc.name} cannot buy another attribute boost")
            if minimum is not None and level < minimum:
                raise InvalidInput(
                    f"attribute boost {step} needs character level {minimum}; "
                    f"{pc.name} will be level {level}"
                )
            if len(boosts) + 1 > available:
                raise InvalidInput(f"{pick.label} cost more points than are available")
            boosts.append({"stat": stat.id, "step": step, "cost": cost})
        counts[stat.id] = count
    return {"counts": counts, "boosts": boosts}


def _feature_choices(pick: LevelUpPick, form: Mapping[str, Any]) -> list[str]:
    choices: list[str] = []
    # The form has one field per available pick, so read the fields it actually sent. Match the
    # whole field name so a pick id such as "focus" cannot also collect fields for "focus-2".
    for key, value in form.items():
        match = FEATURE_FIELD.match(str(key))
        if match is None or match.group("pick") != pick.id or value in ("", None):
            continue
        choices.append(str(value))
    return choices


def _submitted_feature_choices(feature: Any, pick: Any, form: Mapping[str, Any]) -> list[str]:
    """The choices the form sent for one feature pick."""
    return [
        str(value)
        for index in range(pick.count)
        if (value := form.get(f"feature-choice-{feature.id}-{pick.id}-{index}", ""))
        not in ("", None)
    ]


def _submitted_pattern(feature: Any, pick: Any, form: Mapping[str, Any]) -> str:
    """The chosen ability-score pattern index, if the pick has patterns."""
    return str(form.get(f"feature-choice-{feature.id}-{pick.id}-mode", "") or "")


def _check_feature_choices(spec: Any, feature_id: str, form: Mapping[str, Any]) -> None:
    """Validate a learned feature's structured choices before any change is recorded."""
    feature = spec.features.get(feature_id)
    if feature is None:
        return
    given = {
        f"{feature.id}:{pick.id}": _submitted_feature_choices(feature, pick, form)
        for pick in feature.picks
    }
    for pick in feature.picks:
        values = _submitted_feature_choices(feature, pick, form)
        if len(values) > pick.count:
            raise InvalidInput(
                f"{feature.name} takes {pick.count} {pick.label.lower()} choice"
                f"{'' if pick.count == 1 else 's'}"
            )
        options = feature_choice_options(spec, pick)
        for value in values:
            if pick.kind != "text" and value not in options:
                raise InvalidInput(
                    f"{value!r} is not a valid {pick.label.lower()} for {feature.name}"
                )
        if pick.kind != "text" and len(set(values)) != len(values):
            raise InvalidInput(f"{feature.name} chooses the same {pick.label.lower()} twice")
        if pick.kind != "text":
            check_feature_choice_groups(spec, feature, pick, values, given)
        if pick.patterns:
            pattern = _submitted_pattern(feature, pick, form)
            try:
                mode = int(pattern) if pattern else -1
            except ValueError:
                mode = -1
            if mode < 0:
                matching = [
                    index
                    for index, amounts in enumerate(pick.patterns)
                    if len(amounts) == len(values)
                ]
                mode = matching[0] if matching else 0
            if not 0 <= mode < len(pick.patterns):
                raise InvalidInput(f"{feature.name} has no ability-score pattern {pattern!r}")
            expected = len(pick.patterns[mode])
            if values and len(values) != expected:
                raise InvalidInput(
                    f"{feature.name} takes {expected} {pick.label.lower()} for that pattern"
                )


def _apply_feature_choices(
    character: str, feature_id: str, ctx: ToolContext, form: Mapping[str, Any]
) -> None:
    """Record a learned feature's choices, filling blank picks with the first legal options."""
    spec = ctx.world.character
    feature = spec.features.get(feature_id)
    if feature is None:
        return
    chosen = {
        f"{feature.id}:{pick.id}": _submitted_feature_choices(feature, pick, form)
        for pick in feature.picks
    }
    for pick in feature.picks:
        values = _submitted_feature_choices(feature, pick, form)
        pattern = _submitted_pattern(feature, pick, form)
        if not values and pick.kind != "text":
            options = list(feature_choice_options(spec, pick))
            source = next((item for item in feature.picks if item.id == pick.groups_from), None)
            if source is not None:
                allowed = set(chosen.get(f"{feature.id}:{source.id}", ()))
                options = [
                    option
                    for option in options
                    if not allowed or set(spec.features[option].groups) & allowed
                ]
            count = pick.count
            if pick.patterns:
                mode = int(pattern) if pattern.isdigit() else 0
                mode = mode if 0 <= mode < len(pick.patterns) else 0
                count = len(pick.patterns[mode])
            values = options[:count]
        if pattern:
            ctx.world.choose_feature_choice(  # type: ignore[attr-defined]
                character, feature_id, f"{pick.id}:pattern", pattern
            )
        for value in values:
            ctx.world.choose_feature_choice(character, feature_id, pick.id, value)  # type: ignore[attr-defined]
        chosen[f"{feature.id}:{pick.id}"] = values


def _apply_option(view: AdvancementPage, ctx: ToolContext, form: Mapping[str, Any]) -> None:
    option = str(form.get("option", "")).strip()
    if not option:
        raise InvalidInput("Choose an Advancement")
    stat = str(form.get(f"stat-{option}", "")).strip() or None
    feature = str(form.get(f"feature-{option}", "")).strip() or None
    if feature:
        _check_feature_choices(ctx.world.character, feature, form)
    ctx.world.take_advancement(view.character, option, stat, feature)  # type: ignore[attr-defined]
    if feature:
        _apply_feature_choices(view.character, feature, ctx, form)


def tool_context(
    engine: Engine,
    campaign_id: int,
    rule_set: RuleSet,
    world: WorldContent,
) -> ToolContext:
    """A rule-set context for the page's hooks and tools, with no model to speak or narrate."""

    async def speak(_speaker: str, _profile: str, _intent: str, _replace: bool) -> None:
        return None

    def ooc(_narrate: bool) -> None:
        return None

    tools = WorldTools(
        engine,
        campaign_id,
        {**rule_set.tables, **world.tables},
        random.Random(),
        rule_set.character,
        rule_data=rule_set.rule_data,
        grid=rule_set.grid,
        terrain=rule_set.terrain,
        encounter_objects=rule_set.encounter_objects,
        encounter_templates=rule_set.encounter_templates,
        combat=rule_set.combat,
        monsters={**rule_set.monsters, **world.monsters},
        features={**world.features},
        items={**world.items},
        checks=rule_set.checks,
        conditions=rule_set.conditions,
        projects=rule_set.projects,
        faction_assets=rule_set.faction_assets,
        campaign_clocks=rule_set.campaign_clocks,
        threats=rule_set.threats,
        site_types=rule_set.site_types,
        vehicles=rule_set.vehicles,
        recipes=rule_set.recipes,
        improvements=rule_set.improvements,
        moves=rule_set.moves,
        counters=rule_set.counters,
        advancements=rule_set.advancements,
        level_ups=rule_set.level_ups,
        periods=rule_set.periods,
        tallies=rule_set.tallies,
        relations=rule_set.relations,
        dice_tables={**rule_set.dice_tables, **world.dice_tables},
        clock_rules=rule_set.clock,
        rests=rule_set.rests,
        interrupted_rest=rule_set.interrupted_rest,
        hooks=rule_set.hooks,
        condition_ends=rule_set.condition_ends,
        inventory=rule_set.inventory,
        item_sizes=rule_set.item_sizes,
        magic=rule_set.magic,
        marketplace=rule_set.marketplace,
        plus=rule_set.plus,
        npc_hp=rule_set.npc_hp,
        npc_hp_stat=rule_set.npc_hp_stat,
        travel_modes=rule_set.travel,
        journey=rule_set.journey,
        wilderness=rule_set.wilderness,
        world_terrain=rule_set.world_terrain,
        roads=rule_set.roads,
        map_style=rule_set.map_style,
    )
    return ToolContext(
        world=tools,
        speak=speak,
        ooc=ooc,
        rules=rule_set.rules,
        lookup_tools={},
    )


def character_from(engine: Engine, campaign_id: int, name: str) -> Character | None:
    with session_scope(engine) as db:
        return load_state(db, campaign_id).characters.get(name_key(name))


def debug_grant_options(
    state: Any, rule_set: RuleSet, pc: Character | None = None
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    """The XP or Advancement a debug control can grant, or None when the rule set has neither."""
    pc = pc if pc is not None else state.pc()
    if pc is None or pc.kind != PC_KIND:
        return None, None
    xp = None
    level_rules = next(iter(rule_set.level_ups.values()), None)
    if level_rules is not None:
        level = pc.counters.get(
            level_rules.level_counter, rule_set.counters[level_rules.level_counter].initial
        )
        if isinstance(level, int) and level < level_rules.max_level:
            rate = state.options.get(level_rules.rate_option) or next(iter(level_rules.tracks))
            track = level_rules.tracks.get(rate) or next(iter(level_rules.tracks.values()))
            current = pc.counters.get(
                level_rules.xp_counter, rule_set.counters[level_rules.xp_counter].initial
            )
            xp = {"amount": max(1, track[level] - int(current))}
    advancement = None
    advancement_rules = next(iter(rule_set.advancements.values()), None)
    if advancement_rules is not None:
        advancement = {
            "counter": advancement_rules.counter,
            "label": advancement_rules.label,
        }
    return xp, advancement


def debug_grant(
    engine: Engine,
    campaign_id: int,
    rule_set: RuleSet,
    world: WorldContent,
    kind: str,
    name: str,
    amount: int = 0,
    feature: str = "",
) -> None:
    """Give a character XP, an Advancement, or a feature from the debug panel.

    This is an explicit tester control, not a GM tool: it writes the counter directly through
    the normal world tool, outside a GM turn, so the turn review never sees it. A feature may
    go to any character, including an NPC, so NPC class abilities can be tried out.
    """
    if kind == "feature":
        found = rule_set.character.features.get(feature)
        if found is None:
            raise InvalidInput(f"there is no feature named {feature!r}")
        with session_scope(engine) as db:
            state = load_state(db, campaign_id)
            character = state.characters.get(name_key(name))
            if character is None:
                raise InvalidInput(f"there is no character called {name!r}")
            record(
                db,
                campaign_id,
                FeatureLearned(
                    name=character.name,
                    feature=found.id,
                    feature_name=found.name,
                    cause="debug grant",
                ),
            )
            db.commit()
        return
    ctx = tool_context(engine, campaign_id, rule_set, world)
    if kind == "xp":
        level_rules = next(iter(rule_set.level_ups.values()), None)
        if level_rules is None:
            raise InvalidInput("this rule set has no levels")
        if amount < 1:
            raise InvalidInput("experience must be a whole number above 0")
        ctx.world.adjust_counter(name, level_rules.xp_counter, amount)
        return
    if kind == "advancement":
        advancement_rules = next(iter(rule_set.advancements.values()), None)
        if advancement_rules is None:
            raise InvalidInput("this rule set has no Advancements")
        ctx.world.adjust_counter(name, advancement_rules.counter, 1)
        return
    raise InvalidInput("kind must be 'xp', 'advancement', or 'feature'")
