"""Party vehicles: fuel, condition, cargo, and repairs."""

from __future__ import annotations

import itertools
import math
from collections.abc import Mapping
from typing import Any

from sqlmodel import Session

from cygnusloom.content.library import VehicleDefinition, VehicleFaultDefinition
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import (
    VehicleAdded,
    VehicleFaultAdded,
    VehicleFaultRepaired,
    VehicleRemoved,
    VehicleUpdated,
    load_state,
    record,
)
from cygnusloom.services.state import Place, Vehicle, VehicleFault, alias_key

# What a leg over each kind of ground costs the vehicle itself.
ROAD_WEAR = {"clear": 0, "rough": 1, "blocked": 2}
# What a poor Drive move adds to that cost.
DRIVE_WEAR = {10: 0, 7: 1, 6: 2}
# How far off the straight line between two places a known place may sit and still be offered
# as something the party passes on the way.
WAYSIDE_KM = 2.0
# How near a road's own line must come to a place for the road to be said to reach it.
ROAD_REACH_KM = 1.5
# How far park_vehicle may move a vehicle. Shoving, towing, or rolling it a short way is a park;
# covering ground is a drive, and a drive pays for its fuel and wear.
PARK_KM = 2.0


def vehicle_label(name: str) -> str:
    """A vehicle's name with a definite article, without doubling one it already has, so
    'The Wagon' stays 'the Wagon' and 'Camper' becomes 'the Camper'."""
    if name[:4].casefold() == "the ":
        return "the " + name[4:]
    return f"the {name}"


def _definition(name: str, definitions: Mapping[str, VehicleDefinition]) -> VehicleDefinition:
    definition = definitions.get(name)
    if definition is not None:
        return definition
    wanted = alias_key(name)
    for candidate in definitions.values():
        if alias_key(candidate.id) == wanted or alias_key(candidate.name) == wanted:
            return candidate
    raise ValueError(f"there is no vehicle definition named {name!r}")


def _find(state: Any, name: str) -> Vehicle | None:
    key = alias_key(name)
    vehicle = state.vehicles.get(key)
    if vehicle is not None:
        return vehicle
    return next((v for v in state.vehicles.values() if alias_key(v.name) == key), None)


def find_vehicle(state: Any, name: str) -> Vehicle:
    """The party's vehicle under this name or ref, or a refusal the GM can act on."""
    vehicle = _find(state, name)
    if vehicle is None:
        raise InvalidInput(f"there is no vehicle named {name!r}")
    return vehicle


def _ground_chain(state: Any, name: str | None) -> list[str]:
    """A place's key and the keys of every place it sits inside, nearest first."""
    chain: list[str] = []
    place = state.places.get(alias_key(name)) if name else None
    while isinstance(place, Place):
        key = alias_key(place.name)
        if key in chain:
            break
        chain.append(key)
        place = state.places.get(alias_key(place.parent)) if place.parent else None
    return chain


def same_ground(state: Any, left: str | None, right: str | None) -> bool:
    """Whether two places are the same place or one is inside the other, so a car parked at a
    depot counts as being with a party standing in the depot office."""
    if not left or not right:
        return False
    return bool(set(_ground_chain(state, left)) & set(_ground_chain(state, right)))


def leg_distance_km(state: Any, origin: str | None, destination: str) -> float | None:
    """How far a leg is on the world map, or None when either end has no position. A place
    inside another sits at its parent's position, as a vehicle parked in a garage does."""
    start = _place_position(state, origin)
    end = _place_position(state, destination)
    if start is None or end is None:
        return None
    return math.hypot(end[0] - start[0], end[1] - start[1])


def _place_position(state: Any, name: str | None) -> tuple[float, float] | None:
    place = state.places.get(alias_key(name)) if name else None
    while place is not None and place.position is None and place.parent is not None:
        place = state.places.get(alias_key(place.parent))
    if place is None or place.position is None:
        return None
    return (place.position.x, place.position.y)


def leg_waysides(state: Any, origin: str | None, destination: str) -> list[dict[str, Any]]:
    """The discovered places a leg passes between its ends, nearest the start first. A place is a
    wayside when it stands between the two ends and close to the straight line that joins them,
    so a known stop on the road can be offered as a detour rather than left to the GM's memory."""
    start = _place_position(state, origin)
    end = _place_position(state, destination)
    if start is None or end is None:
        return []
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    distance = math.hypot(dx, dy)
    if distance <= 0:
        return []
    leaving = alias_key(origin or "")
    arriving = alias_key(destination)
    found: list[dict[str, Any]] = []
    for place in state.places.values():
        if not place.discovered or place.position is None or place.parent:
            continue
        key = alias_key(place.name)
        if key in (leaving, arriving):
            continue
        px = place.position.x - start[0]
        py = place.position.y - start[1]
        along = (px * dx + py * dy) / distance
        if along <= 0.0 or along >= distance:
            continue
        off = abs(px * dy - py * dx) / distance
        if off > WAYSIDE_KM:
            continue
        found.append(
            {
                "name": place.name,
                "km": round(along, 1),
                "off_road_km": round(off, 1),
            }
        )
    found.sort(key=lambda item: item["km"])
    return found


def connecting_road(state: Any, origin: str | None, destination: str) -> str:
    """The name of a road that reaches both ends of a leg, or an empty string. A leg with no road
    under it is a drive across the chart rather than along it, so the GM is told to lay one."""
    start = _place_position(state, origin)
    end = _place_position(state, destination)
    if start is None or end is None:
        return ""
    for road in state.roads.values():
        if _near_line(start, road.points) and _near_line(end, road.points):
            return road.name
    return ""


def _near_line(point: tuple[float, float], points: Any, tolerance: float = ROAD_REACH_KM) -> bool:
    """Whether a point lies within `tolerance` of a road's path."""
    corners = [(float(x), float(y)) for x, y in points]
    for (x1, y1), (x2, y2) in itertools.pairwise(corners):
        dx = x2 - x1
        dy = y2 - y1
        length = dx * dx + dy * dy
        if length <= 0:
            if math.hypot(point[0] - x1, point[1] - y1) <= tolerance:
                return True
            continue
        t = ((point[0] - x1) * dx + (point[1] - y1) * dy) / length
        t = max(0.0, min(1.0, t))
        if math.hypot(point[0] - (x1 + t * dx), point[1] - (y1 + t * dy)) <= tolerance:
            return True
    return False


def fault_costs(vehicle: Vehicle) -> dict[str, Any]:
    """What the vehicle's faults cost it: the wear and fuel a leg adds, the extra noise, and
    the faults that stop it moving at all until they are repaired."""
    faults = list(vehicle.faults)
    return {
        "wear": sum(max(0, fault.wear_per_leg) for fault in faults),
        "fuel": sum(max(0, fault.fuel_per_leg) for fault in faults),
        "noise": sum(max(0, fault.noise) for fault in faults),
        "blocked_by": [fault.name for fault in faults if fault.blocks_travel],
    }


def plan_leg(
    vehicle: Vehicle,
    distance_km: float | None,
    *,
    road: str = "clear",
    drive_total: int | None = None,
    default_km: float = 0.0,
) -> dict[str, Any]:
    """What one drive spends: the fuel for the distance, and the wear the ground, a poor Drive
    roll, and the vehicle's own faults put on it. The cost is worked out before anything moves,
    so a leg the tank cannot pay for is refused rather than stranded."""
    if road not in ROAD_WEAR:
        raise InvalidInput(f"there is no road named {road!r}; choose one of {', '.join(ROAD_WEAR)}")
    km = round(distance_km if distance_km is not None else default_km, 1)
    costs = fault_costs(vehicle)
    fuel = costs["fuel"]
    if vehicle.km_per_fuel > 0 and km > 0:
        fuel += max(1, math.ceil(km / vehicle.km_per_fuel))
    wear = ROAD_WEAR[road] + costs["wear"]
    if drive_total is not None:
        for floor in sorted(DRIVE_WEAR, reverse=True):
            if drive_total >= floor:
                wear += DRIVE_WEAR[floor]
                break
    condition_after = max(0, vehicle.condition - wear)
    return {
        "km": km,
        "fuel": fuel,
        "wear": wear,
        "condition_after": condition_after,
        "road": road,
        "breakdown": condition_after <= 0,
        "faults": [fault.name for fault in vehicle.faults],
        "blocked_by": costs["blocked_by"],
        "fault_noise": costs["noise"],
    }


def fault_check(plan: Mapping[str, Any], vehicle: Vehicle) -> bool:
    """Whether a leg is hard enough to break something: two or more points of wear in one leg,
    or any wear at all on a vehicle already worn past half. This is the rule the rule set's
    road section states, so the engine, not the GM's memory, applies it."""
    wear = int(plan.get("wear", 0))
    if wear >= 2:
        return True
    return wear > 0 and int(plan.get("condition_after", 0)) * 2 < vehicle.condition_max


def fault_here(vehicle: Vehicle, name: str) -> VehicleFault | None:
    """One of the vehicle's faults by id or name, for a repair to name."""
    wanted = alias_key(name)
    for fault in vehicle.faults:
        if alias_key(fault.id) == wanted or alias_key(fault.name) == wanted:
            return fault
    return None


def find_fault_definition(
    definitions: Mapping[str, VehicleFaultDefinition], name: str
) -> VehicleFaultDefinition:
    """A fault definition by id or name, for a tool that names one."""
    wanted = alias_key(name)
    for candidate in definitions.values():
        if alias_key(candidate.id) == wanted or alias_key(candidate.name) == wanted:
            return candidate
    known = ", ".join(sorted(definition.name for definition in definitions.values()))
    raise InvalidInput(
        f"there is no vehicle fault called {name!r}; the rule set's faults are: {known or 'none'}"
    )


def add_fault(
    db: Session,
    campaign_id: int,
    name: str,
    fault: VehicleFaultDefinition,
    *,
    cause: str = "",
) -> dict[str, Any]:
    """Record a fault on a vehicle, with the cost the definition gives it."""
    state = load_state(db, campaign_id)
    vehicle = find_vehicle(state, name)
    if any(existing.id == fault.id for existing in vehicle.faults):
        return vehicle_view(vehicle)
    record(
        db,
        campaign_id,
        VehicleFaultAdded(
            id=vehicle.id,
            name=vehicle.name,
            fault=fault.id,
            fault_name=fault.name,
            detail=fault.description,
            blocks_travel=fault.blocks_travel,
            wear_per_leg=fault.wear_per_leg,
            fuel_per_leg=fault.fuel_per_leg,
            noise=fault.noise,
            cause=cause,
        ),
    )
    db.commit()
    return vehicle_view(find_vehicle(load_state(db, campaign_id), vehicle.name))


def repair_fault(
    db: Session, campaign_id: int, name: str, fault: str, *, cause: str = ""
) -> dict[str, Any]:
    """Clear a fault from a vehicle, so its cost is gone."""
    state = load_state(db, campaign_id)
    vehicle = find_vehicle(state, name)
    found = fault_here(vehicle, fault)
    if found is None:
        known = ", ".join(f.name for f in vehicle.faults) or "none"
        raise InvalidInput(
            f"{vehicle_label(vehicle.name)} has no fault called {fault!r}; its faults are: "
            f"{known}"
        )
    record(
        db,
        campaign_id,
        VehicleFaultRepaired(
            id=vehicle.id,
            name=vehicle.name,
            fault=found.id,
            fault_name=found.name,
            cause=cause,
        ),
    )
    db.commit()
    return vehicle_view(find_vehicle(load_state(db, campaign_id), vehicle.name))


def apply_leg(
    db: Session,
    campaign_id: int,
    name: str,
    *,
    fuel: int = 0,
    wear: int = 0,
    location: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Spend a leg's fuel and wear, and park the vehicle where the party stopped."""
    state = load_state(db, campaign_id)
    vehicle = find_vehicle(state, name)
    changes: dict[str, Any] = {}
    if fuel:
        changes["fuel"] = max(0, vehicle.fuel - max(0, fuel))
    if wear:
        changes["condition"] = max(0, vehicle.condition - max(0, wear))
    if location:
        changes["location"] = location
    if changes or note:
        record(
            db, campaign_id, VehicleUpdated(id=vehicle.id, name=vehicle.name, **changes, note=note)
        )
        db.commit()
    return vehicle_view(find_vehicle(load_state(db, campaign_id), vehicle.name))


def vehicle_view(vehicle: Vehicle) -> dict[str, Any]:
    return {
        "ref": vehicle.ref,
        "id": vehicle.id,
        "name": vehicle.name,
        "definition": vehicle.definition,
        "description": vehicle.description,
        "speed": vehicle.speed,
        "handling": vehicle.handling,
        "armor": vehicle.armor,
        "condition": vehicle.condition,
        "condition_max": vehicle.condition_max,
        "fuel": vehicle.fuel,
        "fuel_max": vehicle.fuel_max,
        "seats": vehicle.seats,
        "cargo": vehicle.cargo,
        "noise": vehicle.noise,
        "km_per_fuel": vehicle.km_per_fuel,
        "travel_mode": vehicle.travel_mode,
        "slots": dict(vehicle.slots),
        "location": vehicle.location,
        "notes": list(vehicle.notes),
        "faults": [
            {
                "id": fault.id,
                "name": fault.name,
                "detail": fault.detail,
                "blocks_travel": fault.blocks_travel,
                "wear_per_leg": fault.wear_per_leg,
                "fuel_per_leg": fault.fuel_per_leg,
                "noise": fault.noise,
            }
            for fault in vehicle.faults
        ],
    }


def vehicle_views(state: Any) -> list[dict[str, Any]]:
    return [
        vehicle_view(vehicle)
        for vehicle in sorted(state.vehicles.values(), key=lambda v: (v.name, v.id))
    ]


def _fittings(state: Any, vehicle: Vehicle) -> list[Any]:
    """The improvements fitted to this vehicle, finished or in progress."""
    key = alias_key(vehicle.name)
    return [
        improvement
        for improvement in state.improvements.values()
        if improvement.owner_kind == "vehicle" and alias_key(improvement.site) == key
    ]


def fuel_capacity(state: Any, vehicle: Vehicle) -> int:
    """How much fuel the vehicle holds, counting extra tanks its finished fittings add."""
    extra = sum(i.adds_fuel for i in _fittings(state, vehicle) if i.completed)
    return vehicle.fuel_max + extra


def slot_layout(state: Any, vehicle: Vehicle) -> dict[str, dict[str, int]]:
    """Each slot kind's total space, how much is taken, and what is left. A finished fitting can
    add space of its own, such as a roof rack adding hold slots."""
    layout = {
        kind: {"capacity": count, "used": 0, "free": count}
        for kind, count in vehicle.slots.items()
    }
    for improvement in _fittings(state, vehicle):
        if improvement.completed:
            for kind, count in improvement.adds_slots.items():
                entry = layout.setdefault(kind, {"capacity": 0, "used": 0, "free": 0})
                entry["capacity"] += count
        if improvement.slot:
            entry = layout.setdefault(
                improvement.slot, {"capacity": 0, "used": 0, "free": 0}
            )
            entry["used"] += max(0, improvement.slots)
    for entry in layout.values():
        entry["free"] = entry["capacity"] - entry["used"]
    return layout


def create_vehicle(
    db: Session,
    campaign_id: int,
    definition_name: str,
    definitions: Mapping[str, VehicleDefinition],
    *,
    name: str = "",
    location: str = "",
    note: str = "",
) -> dict[str, Any]:
    definition = _definition(definition_name, definitions)
    display = name.strip() or definition.name
    state = load_state(db, campaign_id)
    record(
        db,
        campaign_id,
        VehicleAdded(
            id=alias_key(display),
            name=display,
            ref=state.refs.claim("vehicle", display),
            definition=definition.id,
            description=definition.description,
            speed=definition.speed,
            handling=definition.handling,
            armor=definition.armor,
            condition=definition.condition_max,
            condition_max=definition.condition_max,
            fuel=definition.fuel_max,
            fuel_max=definition.fuel_max,
            seats=definition.seats,
            cargo=definition.cargo,
            noise=definition.noise,
            km_per_fuel=definition.km_per_fuel,
            travel_mode=definition.travel_mode,
            slots=dict(definition.slots),
            location=location,
        ),
    )
    if note:
        record(
            db,
            campaign_id,
            VehicleUpdated(id=alias_key(display), name=display, note=note),
        )
    db.commit()
    return vehicle_view(load_state(db, campaign_id).vehicles[alias_key(display)])


def damage_vehicle(
    db: Session,
    campaign_id: int,
    name: str,
    amount: int,
    *,
    cause: str = "",
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    vehicle = _find(state, name)
    if vehicle is None:
        raise InvalidInput(f"there is no vehicle named {name!r}")
    after = max(0, vehicle.condition - max(0, amount))
    record(
        db,
        campaign_id,
        VehicleUpdated(
            id=vehicle.id,
            name=vehicle.name,
            condition=after,
            note=cause or f"takes {amount} damage",
        ),
    )
    db.commit()
    return vehicle_view(load_state(db, campaign_id).vehicles[vehicle.id])


def refuel_vehicle(
    db: Session,
    campaign_id: int,
    name: str,
    amount: int,
    *,
    cause: str = "",
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    vehicle = _find(state, name)
    if vehicle is None:
        raise InvalidInput(f"there is no vehicle named {name!r}")
    after = max(0, min(fuel_capacity(state, vehicle), vehicle.fuel + amount))
    record(
        db,
        campaign_id,
        VehicleUpdated(
            id=vehicle.id,
            name=vehicle.name,
            fuel=after,
            note=cause or f"refuels to {after}",
        ),
    )
    db.commit()
    return vehicle_view(load_state(db, campaign_id).vehicles[vehicle.id])


def repair_vehicle(
    db: Session,
    campaign_id: int,
    name: str,
    amount: int,
    *,
    cause: str = "",
) -> dict[str, Any]:
    state = load_state(db, campaign_id)
    vehicle = _find(state, name)
    if vehicle is None:
        raise InvalidInput(f"there is no vehicle named {name!r}")
    after = max(0, min(vehicle.condition_max, vehicle.condition + amount))
    record(
        db,
        campaign_id,
        VehicleUpdated(
            id=vehicle.id,
            name=vehicle.name,
            condition=after,
            note=cause or f"repairs to {after}",
        ),
    )
    db.commit()
    return vehicle_view(load_state(db, campaign_id).vehicles[vehicle.id])


def remove_vehicle(db: Session, campaign_id: int, name: str, *, reason: str = "") -> bool:
    state = load_state(db, campaign_id)
    vehicle = _find(state, name)
    if vehicle is None:
        return False
    record(db, campaign_id, VehicleRemoved(id=vehicle.id, name=vehicle.name, reason=reason))
    db.commit()
    return True
