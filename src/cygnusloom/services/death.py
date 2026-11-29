"""Death for player characters. A character with a dying condition dies when its hours run out
unless aided (see the aid module). A character with a fatal condition dies on a failed critical
save. Which conditions are dying or fatal is set by the rule set."""

from __future__ import annotations

from sqlmodel import Session

from cygnusloom.content.character import CharacterSpec
from cygnusloom.content.library import CombatRules
from cygnusloom.services.events import (
    PC_KIND,
    CharacterDied,
    CharacterDying,
    CharacterSaved,
    CharacterStabilized,
    CounterChanged,
    DyingRoundsPassed,
    Recovered,
    load_state,
    name_key,
    record,
)


def _stabilizing_feature(character: object, spec: CharacterSpec | None) -> str:
    """The name of a feature that steadies its holder when mortally wounded, or empty."""
    if spec is None or not hasattr(character, "features"):
        return ""
    for feature_id in character.features:
        feature = spec.features.get(feature_id)
        if feature is not None and feature.stabilizes:
            return feature.name
    return ""


def begin_dying(
    db: Session,
    campaign_id: int,
    combat: CombatRules,
    name: str,
    cause: str = "",
    *,
    spec: CharacterSpec | None = None,
) -> None:
    """Start a player character's clock: it dies `combat.dying_hours` hours from now, or in
    `combat.dying_rounds` encounter rounds when the rule set gives that clock, unless aided. A
    character already dying or dead is left as it is."""
    character = load_state(db, campaign_id).characters.get(name_key(name))
    if character is None or character.dead:
        return
    if character.kind != PC_KIND and not character.important:
        return
    if character.dying_hours is not None or character.dying_rounds is not None:
        return
    if (
        combat.frail_condition
        and combat.frail_dies_at_zero
        and combat.frail_condition in character.conditions
    ):
        record(
            db,
            campaign_id,
            CharacterDied(name=character.name, cause=f"from {combat.frail_condition}"),
        )
        db.commit()
        return
    if combat.dying_hours < 1 and combat.dying_rounds < 1 and not combat.dying.death_saves:
        return
    stabilizer = _stabilizing_feature(character, spec)
    if stabilizer:
        record(
            db,
            campaign_id,
            CharacterStabilized(name=character.name, by=stabilizer),
        )
        db.commit()
        return
    record(
        db,
        campaign_id,
        CharacterDying(
            name=character.name,
            hours=combat.dying_hours,
            rounds=combat.dying_rounds or None,
            cause=cause,
            death_saves=combat.dying.death_saves,
        ),
    )
    db.commit()


def death_save_due(character: object) -> bool:
    """Whether a defeated player character is at 0 hit points and must make a death save when
    their turn begins. The SRD counters are the signal; other rule sets use their own clocks."""
    return bool(
        getattr(character, "kind", "") == PC_KIND
        and getattr(character, "defeated", False)
        and not getattr(character, "dead", False)
        and not getattr(character, "stable", False)
        and getattr(character, "death_saves", False)
    )


def auto_death_save(db: Session, campaign_id: int, name: str, *, seed: str = "") -> dict[str, object]:
    """Roll the death save a dying SRD character owes at the start of their turn. A natural 20
    restores 1 hit point; three failures kill; three successes stabilize."""
    import random

    character = load_state(db, campaign_id).characters.get(name_key(name))
    if character is None or not death_save_due(character):
        return {"character": name, "death_save": None}
    roll = random.Random(seed or character.name).randint(1, 20)
    failures = int(character.counters.get("death_saves", 0))
    successes = int(character.counters.get("death_successes", 0))
    if roll == 20:
        record(
            db,
            campaign_id,
            CharacterSaved(name=character.name, stat="death", roll=roll, score=10, passed=True),
        )
        record(
            db,
            campaign_id,
            Recovered(
                name=character.name,
                stat="hp",
                amount=1,
                cause="a natural 20 on a death save",
            ),
        )
        record(
            db,
            campaign_id,
            CharacterStabilized(name=character.name, by="a natural 20 on a death save"),
        )
        _clear_death_counters(db, campaign_id, character.name)
        db.commit()
        return {
            "character": character.name,
            "death_save": {"roll": roll, "outcome": "revived", "failures": 0, "successes": 0},
        }
    if roll == 1:
        failures += 2
        outcome = "critical failure"
    elif roll >= 10:
        successes += 1
        outcome = "success"
    else:
        failures += 1
        outcome = "failure"
    record(
        db,
        campaign_id,
        CharacterSaved(
            name=character.name,
            stat="death",
            roll=roll,
            score=10,
            passed=roll >= 10,
            cause=outcome,
        ),
    )
    _set_counter(db, campaign_id, character.name, "death_saves", "Death Save Failures", failures)
    _set_counter(
        db, campaign_id, character.name, "death_successes", "Death Save Successes", successes
    )
    if failures >= 3:
        record(db, campaign_id, CharacterDied(name=character.name, cause="three failed death saves"))
        _clear_death_counters(db, campaign_id, character.name)
        status = "dead"
    elif successes >= 3:
        record(
            db,
            campaign_id,
            CharacterStabilized(name=character.name, by="three successful death saves"),
        )
        _clear_death_counters(db, campaign_id, character.name)
        status = "stable"
    else:
        status = outcome
    db.commit()
    return {
        "character": character.name,
        "death_save": {
            "roll": roll,
            "outcome": status,
            "failures": failures,
            "successes": successes,
        },
    }


def _set_counter(
    db: Session, campaign_id: int, name: str, counter: str, label: str, value: int
) -> None:
    character = load_state(db, campaign_id).characters[name_key(name)]
    before = int(character.counters.get(counter, 0))
    after = max(0, min(3, value))
    if before != after:
        record(
            db,
            campaign_id,
            CounterChanged(
                name=character.name,
                counter=counter,
                label=label,
                before=before,
                after=after,
                cause="a death save",
            ),
        )


def _clear_death_counters(db: Session, campaign_id: int, name: str) -> None:
    for counter, label in (
        ("death_saves", "Death Save Failures"),
        ("death_successes", "Death Save Successes"),
    ):
        _set_counter(db, campaign_id, name, counter, label, 0)


def tick_dying_rounds(db: Session, campaign_id: int) -> None:
    """A round passed. Each dying character with a round clock loses one round; at zero it dies.
    Records one event per character whose clock moved."""
    state = load_state(db, campaign_id)
    changed = False
    for character in state.characters.values():
        if (
            character.kind != PC_KIND
            and not character.important
        ) or character.dead or character.dying_rounds is None:
            continue
        rounds = max(0, character.dying_rounds - 1)
        record(db, campaign_id, DyingRoundsPassed(name=character.name, rounds=rounds))
        changed = True
        if rounds == 0:
            record(
                db,
                campaign_id,
                CharacterDied(name=character.name, cause="of mortal wounds"),
            )
    if changed:
        db.commit()


def on_critical_save_failed(
    db: Session,
    campaign_id: int,
    combat: CombatRules,
    name: str,
    *,
    spec: CharacterSpec | None = None,
) -> None:
    """A player character failed its critical save. A character with a fatal condition dies at once;
    anyone else starts the dying clock, as set by the rule set."""
    character = load_state(db, campaign_id).characters.get(name_key(name))
    if character is None or (character.kind != PC_KIND and not character.important):
        return
    if any(cid in combat.fatal_conditions for cid in character.conditions):
        record(
            db,
            campaign_id,
            CharacterDied(
                name=character.name,
                cause="when the critical save failed while under a fatal condition",
            ),
        )
        db.commit()
        return
    begin_dying(db, campaign_id, combat, character.name, spec=spec)
