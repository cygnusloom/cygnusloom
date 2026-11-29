"""Worlds Without Number magic: prepared spells, daily castings, Effort, and System Strain.

Prepared spells and committed Effort live in character marks, the way the Cairn rule set keeps
deprivation, so they replay from the log:

- ``prepared`` is a list of spell feature ids, replaced by each `prepare_spells` call.
- ``effort_committed`` is keyed by duration and then tradition, such as
  ``{"scene": {"high": 1}, "day": {"necromancer": 2}}``. Each point is also recorded as harm on the
  tradition's Effort stat, so `current(effort_high)` is what is left.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from cygnusloom.content.character import CharacterSpec, derived_stats
from cygnusloom.content.lookup import AmbiguousId, resolve_id
from cygnusloom.rules.context import ToolContext
from cygnusloom.rules.dice import roll_total
from cygnusloom.rules.wwn import (
    EFFORT_DURATIONS,
    EFFORT_MARK,
    casting_class_id,
    tradition_data,
    tradition_tags,
)
from cygnusloom.rules.wwn_progression import require_wwn_progression
from cygnusloom.services.common import InvalidInput, whole_number
from cygnusloom.services.custom_features import merged_features
from cygnusloom.services.events import (
    Character,
    CheckMade,
    EffectNoted,
    Harmed,
    Recovered,
    SpellCast,
    current,
    record,
)
from cygnusloom.services.hooks import HookContext

# The character mark that holds the spell ids prepared for the day.
PREPARED_MARK = "prepared"
MAX_EFFORT_COMMIT = 100
MAX_SPELLS = 50


def _require_conscious(found: Character) -> None:
    """A dying or defeated caster cannot cast a spell."""
    if found.dead or found.defeated:
        state = "dead" if found.dead else "defeated"
        raise InvalidInput(f"{found.name} is {state} and cannot cast spells")


def _spend_cast_action(found: Character, feature: Any, ctx: ToolContext) -> None:
    """Spend the caster's action when an encounter is running, so a spell and an attack cannot
    both fit in one turn. Outside an encounter a spell costs no tracked action."""
    in_encounter = ctx.world.with_hook_context(lambda hc: hc.state().encounter is not None)
    if not in_encounter:
        return
    ctx.world.require_turn(found.name, f"cast {feature.name}")
    ctx.world.use_turn_resource(
        found.name, "action", cause=f"casting {feature.name}"
    )


def prepare_spells(character: str, spells: Sequence[str], ctx: ToolContext) -> dict[str, Any]:
    """Prepare a set of known spells. The list replaces the old set, and may hold no more spells
    than the character's class, level, and tradition allow."""
    spec = ctx.world.character
    wanted = [str(spell) for spell in spells]
    progression = require_wwn_progression(ctx.world)

    def check(hc: HookContext) -> dict[str, Any]:
        found = hc.character(character)
        chosen: list[str] = []
        for spell in wanted:
            chosen.append(_spell(spec, spell, found).id)
        if len(set(chosen)) != len(chosen):
            raise InvalidInput("a prepared spell may not be listed twice")
        features = merged_features(spec, found)
        for spell in chosen:
            feature = features[spell]
            if spell not in found.features:
                raise InvalidInput(f"{found.name} does not know {feature.name}")
        if len(chosen) > MAX_SPELLS:
            raise InvalidInput(f"prepare at most {MAX_SPELLS} spells")
        traditions = [
            found.templates[kind]
            for kind in ("tradition", "tradition2")
            if found.templates.get(kind)
        ]
        if not traditions:
            raise InvalidInput(f"{found.name} has no magical tradition")
        tradition = ", ".join(traditions)
        casting_class = casting_class_id(found, progression)
        table_id = (
            progression.casting_class_tables.get(casting_class)
            if casting_class is not None
            else None
        )
        if table_id is None:
            raise InvalidInput(f"{found.name}'s class cannot cast spells")
        level = found.counters.get("level", 1)
        row = progression.casting_tables[table_id].get(level) if type(level) is int else None
        if row is None:
            raise InvalidInput(
                f"{found.name} is level {level}; the {table_id} casting chart supports "
                f"levels 1 through {progression.max_level}"
            )
        if len(chosen) > row.prepared:
            raise InvalidInput(
                f"{found.name} may prepare {row.prepared} spells at level "
                f"{found.counters.get('level', 1)}, not {len(chosen)}"
            )
        return {"limit": row.prepared, "tradition": tradition, "chosen": chosen}

    allowed = ctx.world.with_hook_context(check)

    def write(hc: HookContext) -> dict[str, Any]:
        found = hc.character(character)
        chosen = allowed["chosen"]
        features = merged_features(spec, found)
        names = ", ".join(features[spell].name for spell in chosen) or "no spells"
        hc.set_mark(
            found.name,
            PREPARED_MARK,
            chosen or None,
            f"{found.name} prepares {names}.",
        )
        return {
            "character": found.name,
            "prepared": chosen,
            "limit": allowed["limit"],
            "tradition": allowed["tradition"],
        }

    return ctx.world.with_hook_context(write)


def cast_spell(character: str, spell: str, ctx: ToolContext) -> dict[str, Any]:
    """Cast a prepared spell, spending one of the character's daily castings."""
    spec = ctx.world.character

    def action(hc: HookContext) -> dict[str, Any]:
        found = hc.character(character)
        feature = _spell(spec, spell, found)
        _require_conscious(found)
        prepared = [str(item) for item in found.marks.get(PREPARED_MARK) or []]
        if feature.id not in prepared:
            raise InvalidInput(f"{found.name} has not prepared {feature.name}")
        if "castings" not in found.stats:
            raise InvalidInput(f"{found.name} has no castings stat")
        if current(found, "castings") < 1:
            raise InvalidInput(f"{found.name} has no spell castings left")
        _spend_cast_action(found, feature, ctx)
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            Harmed(
                name=found.name,
                stat="castings",
                taken=1,
                cause=f"casting {feature.name}",
            ),
        )
        record(
            db,
            campaign_id,
            SpellCast(name=found.name, spell=feature.name, source="prepared spell"),
        )
        return {
            "character": found.name,
            "spell": feature.id,
            "name": feature.name,
            "castings_left": current(found, "castings") - 1,
        }

    return ctx.world.with_hook_context(action)


def commit_effort(
    character: str, tradition: str, amount: int, duration: str, ctx: ToolContext
) -> dict[str, Any]:
    """Commit Effort to a tradition for a scene, a day, or indefinitely. The amount is limited by
    the character's maximum Effort and by what is left of the tradition's pool."""
    spec = ctx.world.character
    value = whole_number(amount, "amount", 1, MAX_EFFORT_COMMIT)
    duration = _duration(duration)
    progression = require_wwn_progression(ctx.world)
    tag, stat = tradition_data(tradition, progression)
    if not stat:
        raise InvalidInput(f"there is no Effort pool for the tradition {tradition!r}")

    def action(hc: HookContext) -> dict[str, Any]:
        found = hc.character(character)
        if tag not in tradition_tags(found, progression):
            raise InvalidInput(f"{found.name} cannot commit {tag} Effort without that tradition")
        if stat not in found.stats:
            raise InvalidInput(f"{found.name} has no {stat} stat")
        try:
            maximum = derived_stats(
                spec,
                found.stats,
                found.counters,
                found.skills,
                found.templates,
                fields=found.fields,
            ).get(stat, found.stats[stat])
        except ValueError as exc:
            raise InvalidInput(str(exc)) from exc
        marks = _effort_marks(found)
        committed = _committed_effort(marks, tag)
        if committed + value > maximum:
            raise InvalidInput(
                f"{found.name}'s {tag} Effort is limited to {maximum}; {committed} is already "
                f"committed, so at most {max(0, maximum - committed)} more can be"
            )
        if current(found, stat) < value:
            raise InvalidInput(
                f"{found.name} has only {current(found, stat)} {stat} left to commit"
            )
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            Harmed(
                name=found.name,
                stat=stat,
                taken=value,
                cause=f"{duration} Effort for {tag}",
            ),
        )
        held = marks.setdefault(duration, {})
        held[tag] = int(held.get(tag, 0)) + value
        hc.set_mark(
            found.name,
            EFFORT_MARK,
            marks,
            f"{found.name} commits {value} {duration} Effort to {tag}.",
        )
        return {
            "character": found.name,
            "tradition": tag,
            "stat": stat,
            "committed": committed + value,
            "duration": duration,
            "remaining": current(found, stat) - value,
            "maximum": maximum,
        }

    return ctx.world.with_hook_context(action)


def recover_effort(
    character: str, tradition: str, duration: str, ctx: ToolContext
) -> dict[str, Any]:
    """Reclaim the Effort committed to one tradition for one duration."""
    duration = _duration(duration)
    progression = require_wwn_progression(ctx.world)
    tag, stat = tradition_data(tradition, progression)
    if not stat:
        raise InvalidInput(f"there is no Effort pool for the tradition {tradition!r}")

    def action(hc: HookContext) -> dict[str, Any]:
        found = hc.character(character)
        marks = _effort_marks(found)
        held = marks.get(duration, {})
        amount = int(held.get(tag, 0))
        if amount <= 0:
            raise InvalidInput(f"{found.name} has no {duration} Effort committed to {tag}")
        db, campaign_id = hc.session()
        record(
            db,
            campaign_id,
            Recovered(
                name=found.name,
                stat=stat,
                amount=amount,
                cause=f"{duration} Effort reclaimed",
            ),
        )
        del held[tag]
        if not held:
            marks.pop(duration, None)
        committed = _committed_effort(marks, tag)
        hc.set_mark(
            found.name,
            EFFORT_MARK,
            marks or None,
            f"{found.name} reclaims {amount} {duration} Effort from {tag}.",
        )
        return {
            "character": found.name,
            "tradition": tag,
            "stat": stat,
            "recovered": amount,
            "committed": committed,
        }

    return ctx.world.with_hook_context(action)


def first_aid(healer: str, target: str, ctx: ToolContext) -> dict[str, Any]:
    """Roll 1d6 plus Heal skill, restore that much of the target's lost hit points (never above
    their maximum), and add one System Strain to them."""
    spec = ctx.world.character

    def action(hc: HookContext) -> dict[str, Any]:
        doctor = hc.character(healer)
        patient = hc.character(target)
        if patient.dead:
            raise InvalidInput(f"{patient.name} is dead and cannot be helped by first aid")
        if "hp" not in patient.stats:
            raise InvalidInput(f"{patient.name} has no hit points")
        db, campaign_id = hc.session()
        if "strain" in patient.stats and current(patient, "strain") <= 0:
            record(
                db,
                campaign_id,
                EffectNoted(
                    name=patient.name,
                    text=(
                        f"{patient.name} is already at maximum System Strain, so "
                        f"{doctor.name}'s first aid does nothing."
                    ),
                ),
            )
            return {
                "healer": doctor.name,
                "target": patient.name,
                "roll": None,
                "bonus": 0,
                "total": 0,
                "healed": 0,
                "strain": 0,
            }
        level = spec.skill_level(doctor.skills, "heal")
        bonus = level if spec.skill_trained(doctor.skills, "heal") else -1
        roll = roll_total("1d6", ctx.world.rng)
        total = roll + bonus
        healed = min(max(0, total), patient.harm.get("hp", 0))
        record(
            db,
            campaign_id,
            CheckMade(
                name=doctor.name,
                check="First Aid",
                skill="heal",
                skill_name="Heal",
                skill_level=level,
                skill_bonus=bonus,
                roll=roll,
                bonus=bonus,
                total=total,
                difficulty=0,
                success=healed > 0,
                cause=f"first aid for {patient.name}",
            ),
        )
        if healed:
            record(
                db,
                campaign_id,
                Recovered(
                    name=patient.name,
                    stat="hp",
                    amount=healed,
                    cause=f"first aid from {doctor.name}",
                ),
            )
        strain = 0
        if "strain" in patient.stats and current(patient, "strain") > 0:
            record(
                db,
                campaign_id,
                Harmed(
                    name=patient.name,
                    stat="strain",
                    taken=1,
                    cause=f"first aid from {doctor.name}",
                ),
            )
            strain = 1
        else:
            record(
                db,
                campaign_id,
                EffectNoted(
                    name=patient.name,
                    text=(
                        f"{patient.name} has no System Strain to spare for "
                        f"{doctor.name}'s first aid."
                    ),
                ),
            )
        return {
            "healer": doctor.name,
            "target": patient.name,
            "roll": roll,
            "bonus": bonus,
            "total": total,
            "healed": healed,
            "strain": strain,
        }

    return ctx.world.with_hook_context(action)


def _spell(spec: CharacterSpec, spell: str, character: Character | None = None) -> Any:
    features = merged_features(spec, character) if character is not None else spec.features
    try:
        ident = resolve_id(
            features, spell, kind="feature", names=lambda feature: (feature.name,)
        )
    except AmbiguousId as exc:
        raise InvalidInput(str(exc)) from exc
    except LookupError:
        raise InvalidInput(f"there is no feature named {spell!r}") from None
    feature = features[ident]
    if feature.feature_type != "spell":
        raise InvalidInput(f"{feature.name} is not a spell")
    return feature


def _duration(duration: str) -> str:
    value = duration.strip().casefold()
    if value not in EFFORT_DURATIONS:
        options = ", ".join(EFFORT_DURATIONS)
        raise InvalidInput(f"duration must be one of: {options}")
    return value


def _effort_marks(character: Character) -> dict[str, dict[str, Any]]:
    """A writable copy of the character's committed Effort by duration and then tradition."""
    return {key: dict(held) for key, held in (character.marks.get(EFFORT_MARK) or {}).items()}


def _committed_effort(marks: Mapping[str, Mapping[str, Any]], tag: str) -> int:
    """Every point of one tradition's Effort committed, across all durations."""
    return sum(int(held.get(tag, 0)) for held in marks.values() if isinstance(held, Mapping))


__all__ = [
    "PREPARED_MARK",
    "cast_spell",
    "commit_effort",
    "first_aid",
    "prepare_spells",
    "recover_effort",
]
