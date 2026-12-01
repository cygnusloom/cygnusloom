"""Shelter improvements: projects against a site or a party vehicle, with defense, security,
comfort, and storage."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlmodel import Session

from cygnusloom.content.character import CharacterSpec
from cygnusloom.content.library import ImprovementDefinition
from cygnusloom.services import vehicles as vehicles_services
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.crafting import _consume  # shared input spending
from cygnusloom.services.events import (
    ImprovementAdded,
    ImprovementAdvanced,
    ImprovementRemoved,
    load_state,
    name_key,
    record,
)
from cygnusloom.services.state import SiteImprovement, alias_key


def _definition(name: str, definitions: Mapping[str, ImprovementDefinition]) -> ImprovementDefinition:
    definition = definitions.get(name)
    if definition is not None:
        return definition
    wanted = alias_key(name)
    for candidate in definitions.values():
        if alias_key(candidate.id) == wanted or alias_key(candidate.name) == wanted:
            return candidate
    raise InvalidInput(f"there is no improvement named {name!r}")


def _find(state: Any, name: str) -> SiteImprovement | None:
    key = alias_key(name)
    found = state.improvements.get(key)
    if found is not None:
        return found
    return next((i for i in state.improvements.values() if alias_key(i.name) == key), None)


def improvement_view(improvement: SiteImprovement) -> dict[str, Any]:
    return {
        "ref": improvement.ref,
        "id": improvement.id,
        "site": improvement.site,
        "owner_kind": improvement.owner_kind,
        "improvement": improvement.improvement,
        "name": improvement.name,
        "description": improvement.description,
        "slot": improvement.slot,
        "slots": improvement.slots,
        "adds_slots": dict(improvement.adds_slots),
        "adds_fuel": improvement.adds_fuel,
        "custom": improvement.custom,
        "progress": improvement.progress,
        "target": improvement.target,
        "completed": improvement.completed,
        "condition": improvement.condition,
        "notes": list(improvement.notes),
    }


def improvement_views(state: Any, owner: str = "") -> list[dict[str, Any]]:
    wanted = alias_key(owner)
    return [
        improvement_view(improvement)
        for improvement in sorted(state.improvements.values(), key=lambda i: (i.site, i.name))
        if not wanted or alias_key(improvement.site) == wanted
    ]


def _owner_kind(state: Any, owner: str) -> str:
    """Whether this owner is a party vehicle or a shelter. A vehicle's fittings travel with it."""
    wanted = alias_key(owner)
    if any(
        alias_key(vehicle.id) == wanted or alias_key(vehicle.name) == wanted
        for vehicle in state.vehicles.values()
    ):
        return "vehicle"
    return "site"


def _definition_or_none(
    name: str, definitions: Mapping[str, ImprovementDefinition]
) -> ImprovementDefinition | None:
    try:
        return _definition(name, definitions)
    except InvalidInput:
        return None


def _vehicle_named(state: Any, name: str) -> Any:
    key = alias_key(name)
    vehicle = state.vehicles.get(key)
    if vehicle is not None:
        return vehicle
    return next((v for v in state.vehicles.values() if alias_key(v.name) == key), None)


def _count(value: object, label: str, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= high:
        raise InvalidInput(f"{label} must be a whole number from 0 to {high}")
    return value


def _check_room(
    state: Any,
    site: str,
    slot: str,
    slots: int,
    name: str,
    slot_names: Mapping[str, str],
) -> None:
    """A vehicle fitting needs room of its kind. A fitting that adds slots makes room for the
    next one."""
    if not slot:
        return
    vehicle = _vehicle_named(state, site)
    if vehicle is None:
        raise InvalidInput(f"{name} is a vehicle fitting; fit it with improve_vehicle")
    layout = vehicles_services.slot_layout(state, vehicle)
    entry = layout.get(slot, {"capacity": 0, "used": 0, "free": 0})
    if entry["free"] >= slots:
        return
    kind = slot_names.get(slot, slot.replace("-", " "))
    if entry["capacity"] == 0:
        raise InvalidInput(
            f"the {vehicle.name} has no {kind} slot, so {name} cannot be fitted there"
        )
    raise InvalidInput(
        f"the {vehicle.name} has {entry['free']} free {kind} slot(s) and {name} needs {slots}; "
        "finish a fitting that adds more room, or clear one that takes it up"
    )


def improve_site(
    db: Session,
    campaign_id: int,
    site: str,
    improvement_name: str,
    character_name: str,
    *,
    total: int,
    spec: CharacterSpec,
    definitions: Mapping[str, ImprovementDefinition],
    owner_kind: str = "",
    design: Mapping[str, Any] | None = None,
    slot_names: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Work on an improvement at a shelter or on a party vehicle. `owner_kind` is worked out
    from the owner when the caller leaves it blank. A fitting the rule set does not define can
    be invented by giving `design`: its slot, description, and how much room it takes."""
    character = load_state(db, campaign_id).characters[name_key(character_name)]
    state = load_state(db, campaign_id)
    kind = owner_kind or _owner_kind(state, site)
    definition = _definition_or_none(improvement_name, definitions)
    if definition is None:
        if not design or not str(design.get("slot", "")).strip():
            raise InvalidInput(
                f"there is no improvement named {improvement_name!r}; to invent one, call "
                "improve_vehicle with its slot and description"
            )
        if kind != "vehicle":
            raise InvalidInput("an invented improvement must be fitted to a vehicle")
        crafted = str(improvement_name).strip()
        slot = str(design.get("slot", "")).strip()
        name = crafted
        description = str(design.get("description", "")).strip()
        slots = max(1, _count(design.get("slots", 1), "slots", 12))
        adds_slots = {
            str(key): _count(value, "adds_slots", 12)
            for key, value in dict(design.get("adds_slots") or {}).items()
        }
        adds_fuel = _count(design.get("adds_fuel", 0), "adds_fuel", 12)
        target = max(1, _count(design.get("target", 3), "target", 40))
        difficulty = max(1, _count(design.get("difficulty", 8), "difficulty", 20))
        requires: tuple[str, ...] = ()
        cost: tuple[Mapping[str, Any], ...] = ()
        improvement_id = alias_key(name)
        custom = True
    else:
        name = definition.name
        description = definition.description
        slot = definition.slot
        slots = max(1, definition.slots)
        adds_slots = dict(definition.adds_slots)
        adds_fuel = definition.adds_fuel
        target = max(1, definition.hours // 4)
        difficulty = definition.difficulty
        requires = definition.requires
        cost = definition.cost
        improvement_id = definition.id
        custom = False
    for required in requires:
        found = next(
            (
                i
                for i in state.improvements.values()
                if alias_key(i.site) == alias_key(site)
                and i.owner_kind == kind
                and alias_key(i.improvement) == alias_key(required)
                and i.completed
            ),
            None,
        )
        if found is None:
            place = f"on the {site}" if kind == "vehicle" else f"at {site}"
            raise InvalidInput(f"{name} needs {required!r} {place} first")
    existing = next(
        (
            i
            for i in state.improvements.values()
            if alias_key(i.site) == alias_key(site)
            and i.owner_kind == kind
            and alias_key(i.improvement) == alias_key(improvement_id)
        ),
        None,
    )
    if existing is not None and existing.completed:
        raise InvalidInput(f"{name} is already finished at {site}")
    if existing is None:
        _check_room(state, site, slot, slots, name, slot_names or {})
        for entry in cost:
            from cygnusloom.services.crafting import _held

            if _held(character, spec, str(entry["item"])) is None:
                raise InvalidInput(f"{character.name} lacks {entry['item']!r} for {name}")
        for entry in cost:
            _consume(
                db,
                campaign_id,
                character.name,
                spec,
                str(entry["item"]),
                int(entry.get("uses", 1)),
                f"used in {name}",
            )
        record(
            db,
            campaign_id,
            ImprovementAdded(
                id=alias_key(f"{site}-{improvement_id}"),
                site=site,
                improvement=improvement_id,
                name=name,
                target=target,
                owner_kind=kind,
                description=description,
                slot=slot,
                slots=slots,
                adds_slots=adds_slots,
                adds_fuel=adds_fuel,
                custom=custom,
            ),
        )
        existing = load_state(db, campaign_id).improvements[
            alias_key(f"{site}-{improvement_id}")
        ]
    success = total >= difficulty
    progress = existing.progress + (1 if success else 0)
    completed = progress >= existing.target
    record(
        db,
        campaign_id,
        ImprovementAdvanced(
            id=existing.id,
            name=existing.name,
            progress=progress,
            completed=completed,
            note=f"{character.name} works on it" if success else "work stalls",
        ),
    )
    db.commit()
    return improvement_view(load_state(db, campaign_id).improvements[existing.id])


def damage_base(
    db: Session,
    campaign_id: int,
    site: str,
    amount: int,
    *,
    cause: str = "",
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    kind = _owner_kind(state, site)
    found = [
        improvement
        for improvement in state.improvements.values()
        if alias_key(improvement.site) == alias_key(site) and improvement.owner_kind == kind
    ]
    for improvement in found:
        record(
            db,
            campaign_id,
            ImprovementAdvanced(
                id=improvement.id,
                name=improvement.name,
                condition=max(0, improvement.condition - amount),
                note=cause or f"takes {amount} damage",
            ),
        )
    db.commit()
    return {"site": site, "damaged": len(found)}


def repair_base(
    db: Session,
    campaign_id: int,
    site: str,
    amount: int,
    *,
    cause: str = "",
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    kind = _owner_kind(state, site)
    found = [
        improvement
        for improvement in state.improvements.values()
        if alias_key(improvement.site) == alias_key(site) and improvement.owner_kind == kind
    ]
    for improvement in found:
        record(
            db,
            campaign_id,
            ImprovementAdvanced(
                id=improvement.id,
                name=improvement.name,
                condition=min(6, improvement.condition + amount),
                note=cause or f"repaired by {amount}",
            ),
        )
    db.commit()
    return {"site": site, "repaired": len(found)}


def remove_improvement(
    db: Session, campaign_id: int, name: str, *, reason: str = ""
) -> bool:
    state = load_state(db, campaign_id)
    improvement = _find(state, name)
    if improvement is None:
        return False
    record(
        db,
        campaign_id,
        ImprovementRemoved(id=improvement.id, name=improvement.name, reason=reason),
    )
    db.commit()
    return True
