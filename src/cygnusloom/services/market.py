"""Buying from the rule set's marketplace. Catalogue items cost their listed price. The GM
prices anything else. Services are paid by the first named character, who covers the whole bill."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlmodel import Session

from cygnusloom.content.character import CharacterSpec, ItemTemplate
from cygnusloom.content.library import (
    CombatRules,
    Hooks,
    InventoryRules,
    Marketplace,
    ShopService,
)
from cygnusloom.services.combat import armor_after, set_armor, set_defense_equipment
from cygnusloom.services.common import InvalidInput, whole_number
from cygnusloom.services.events import (
    ArmorSet,
    CampaignState,
    Character,
    CurrencyChanged,
    Item,
    Recovered,
    ServiceBought,
    ServicePurchase,
    load_state,
    name_key,
    record,
    same_item_name,
)
from cygnusloom.services.hooks import HookContext, call_hook
from cygnusloom.services.inventory import (
    capacity_of,
    carry_item,
    character_named,
    tracks_inventory,
    used_slots,
)
from cygnusloom.services.recovery import recover
from cygnusloom.services.state import PC_KIND

MAX_PRICE = 100_000


def _defense_of(
    combat: CombatRules | None, character: CharacterSpec | None, buyer: Character
) -> int:
    """A character's bare Armor Class before any armor: the rule set's base defense plus the
    buyer's modifier in its defense stat, such as 10 + Dexterity. Zero when the rule set keeps
    no such defense."""
    if combat is None or not combat.defense_base:
        return 0
    bonus = 0
    if character is not None and combat.defense_modifier:
        stat = character.stats.get(combat.defense_modifier)
        score = buyer.stats.get(combat.defense_modifier)
        if stat is not None and score is not None:
            bonus = stat.modifier(score)
    return combat.defense_base + bonus


def listed_item(marketplace: Marketplace, item: str) -> ItemTemplate | None:
    return next((listed for listed in marketplace.items if same_item_name(listed.name, item)), None)


def _held(character: Character, currency: str) -> int:
    return character.currency.get(currency, 0)


def _pay(
    db: Session,
    campaign_id: int,
    marketplace: Marketplace,
    payer: Character,
    price: int,
    cause: str,
) -> int:
    """Take the price from the payer's currency. Returns what the payer has left."""
    held = _held(payer, marketplace.currency)
    if held < price:
        raise InvalidInput(
            f"{payer.name} has {held} {marketplace.currency}, not the {price} this costs"
        )
    record(
        db,
        campaign_id,
        CurrencyChanged(name=payer.name, item=marketplace.currency, amount=-price, cause=cause),
    )
    return held - price


def buy_item(
    db: Session,
    campaign_id: int,
    marketplace: Marketplace,
    inventory: InventoryRules,
    item_sizes: Mapping[str, int],
    name: str,
    item: str,
    price: int | None = None,
    size: str = "",
    armor_max: int = 0,
    combat: CombatRules | None = None,
    character: CharacterSpec | None = None,
) -> dict[str, Any]:
    """A character buys an item. A catalogue item costs its listed price and takes its listed
    size, and a price or size that disagrees with the listing is refused. Any other item needs a
    price and an explicit size, because the character keeps it; a service is bought with
    `buy_service` instead. Armor changes the buyer's Armor Class as its `armor_mode` says, up to
    armor_max (0 means no cap), using the rule set's base defense and defense modifier. A
    purchase that would not fit in the inventory is refused, and nothing is paid, unless the
    campaign does not track inventory space."""
    state = load_state(db, campaign_id)
    buyer = character_named(state, name)
    tracked = tracks_inventory(db, campaign_id)
    listed = listed_item(marketplace, item)
    if listed is not None:
        if price is not None and price != listed.price:
            raise InvalidInput(f"{listed.name} costs {listed.price} in the catalogue, not {price}")
        if size and size != listed.size:
            raise InvalidInput(f"{listed.name} is a {listed.size} item, not {size}")
        price, size = listed.price, listed.size
    else:
        if not size:
            raise InvalidInput(
                f"{item} is not in the catalogue. Give its size if it is an item the character "
                "keeps, or use buy_service for a room, meal, passage, toll, or other service"
            )
        if price is None:
            raise InvalidInput(
                f"{item} is not in the catalogue. Price it from similar catalogue items and pass "
                "the price"
            )
    price = whole_number(price, "price", 0, MAX_PRICE)
    if size not in item_sizes:
        raise InvalidInput(f"there is no item size named {size!r}")
    slots = item_sizes[size]
    if tracked:
        free = capacity_of(buyer, inventory) - used_slots(buyer)
        if slots > free:
            raise InvalidInput(
                f"{buyer.name} has room for {max(free, 0)} slots, and {item} takes {slots}"
            )
    left = _pay(db, campaign_id, marketplace, buyer, price, cause=f"buying {item}")
    uses = listed.uses if listed is not None else 0
    text = listed.description if listed is not None else ""
    result = carry_item(
        db,
        campaign_id,
        inventory,
        buyer.name,
        Item(
            item if listed is None else listed.name,
            size,
            slots,
            text=text,
            uses=uses,
            max_uses=uses,
            flags=("shield",)
            if listed is not None and listed.armor_mode in {"shield", "shield_flat"}
            else (),
        ),
        cause="bought",
    )
    if listed is not None and (listed.armor > 0 or listed.armor_mode != "add"):
        if (
            combat is not None
            and combat.defense_base
            and listed.armor_mode in {"max", "set", "shield", "shield_flat"}
        ):
            if character is None:
                raise InvalidInput("equipped defense requires the character rules")
            if listed.armor_mode in {"shield", "shield_flat"}:
                slot = (
                    (listed.name, listed.armor)
                    if listed.armor > buyer.equipped_shield_value
                    else None
                )
                armor = (
                    set_defense_equipment(
                        db,
                        campaign_id,
                        buyer,
                        character,
                        combat,
                        shield=slot,
                        shield_mode=listed.armor_mode,
                    )
                    if slot is not None
                    else buyer.armor
                )
            else:
                slot = (
                    (listed.name, listed.armor)
                    if listed.armor_mode == "set" or listed.armor > buyer.equipped_armor_value
                    else None
                )
                armor = (
                    set_defense_equipment(db, campaign_id, buyer, character, combat, armor=slot)
                    if slot is not None
                    else buyer.armor
                )
        else:
            defense = _defense_of(combat, character, buyer)
            armor = armor_after(buyer.armor, listed.armor, listed.armor_mode, defense)
            if armor_max > 0:
                armor = min(armor_max, armor)
            if buyer.defense_tracked and combat is not None and combat.defense_base:
                set_armor(
                    db,
                    campaign_id,
                    buyer.name,
                    armor,
                    armor_max,
                    spec=character,
                    rules=combat,
                )
            else:
                record(db, campaign_id, ArmorSet(name=buyer.name, armor=armor))
        result["armor"] = armor
    db.commit()
    result.update({"price": price, "currency_left": left, "currency": marketplace.currency})
    return result


def listed_service(marketplace: Marketplace, service: str) -> ShopService | None:
    """The marketplace's service matching an id or name, or None when it sells no such
    service."""
    key = name_key(service)
    return next(
        (
            listed
            for listed in marketplace.services
            if key in (name_key(listed.id), name_key(listed.name))
        ),
        None,
    )


@dataclass(frozen=True)
class ServiceContext:
    """What a marketplace service handler gets: the transaction, the service, and its buyers."""

    db: Session
    campaign_id: int
    marketplace: Marketplace
    listed: ShopService
    buyers: Sequence[Character]
    payer: Character
    hooks: Hooks | None


@dataclass(frozen=True)
class ServiceResult:
    served: list[str]
    price: int
    currency_left: int


def _deferred(ctx: ServiceContext) -> ServiceResult:
    raise InvalidInput(f"{ctx.listed.name} is not modelled yet, so the GM must narrate it")


def _lodge(ctx: ServiceContext) -> ServiceResult:
    rooms = math.ceil(len(ctx.buyers) / ctx.listed.fits)
    total = ctx.listed.price * rooms
    left = _pay(ctx.db, ctx.campaign_id, ctx.marketplace, ctx.payer, total, cause=ctx.listed.name)
    call_hook(
        ctx.hooks,
        "lodge",
        HookContext(ctx.db, ctx.campaign_id, ctx.hooks, None),
        [buyer.name for buyer in ctx.buyers],
        default=None,
    )
    return ServiceResult([buyer.name for buyer in ctx.buyers], total, left)


def _restore(ctx: ServiceContext) -> ServiceResult:
    patients = [
        buyer
        for buyer in ctx.buyers
        if any(buyer.harm.get(stat, 0) > 0 for stat in ctx.listed.restores)
    ]
    if not patients:
        raise InvalidInput(f"nobody named needs {ctx.listed.name}")
    total = ctx.listed.price * len(patients)
    left = _pay(ctx.db, ctx.campaign_id, ctx.marketplace, ctx.payer, total, cause=ctx.listed.name)
    for patient in patients:
        for stat in ctx.listed.restores:
            restored = recover(patient, stat, patient.harm.get(stat, 0))
            if restored:
                record(
                    ctx.db,
                    ctx.campaign_id,
                    Recovered(
                        name=patient.name,
                        stat=stat,
                        amount=restored,
                        cause=ctx.listed.name,
                    ),
                )
    return ServiceResult([patient.name for patient in patients], total, left)


# The handlers a marketplace service's `effect` may name. Adding a service effect registers it
# here; the loader accepts exactly these names.
SHOP_EFFECTS: dict[str, Callable[[ServiceContext], ServiceResult]] = {
    "deferred": _deferred,
    "lodge": _lodge,
    "restore": _restore,
}


def _buyers(state: CampaignState, names: Sequence[str]) -> list[Character]:
    """The named characters in order, without repeats."""
    if not names:
        raise InvalidInput("name the characters the service is for")
    seen: dict[str, Character] = {}
    for named in names:
        character = character_named(state, named)
        seen.setdefault(character.name, character)
    return list(seen.values())


def _repeat_purchase(
    state: CampaignState,
    payer: str,
    buyers: Sequence[Character],
    service: str,
    price: int | None,
) -> ServicePurchase | None:
    """The purchase this one would repeat: the same service, or else the same sum, paid by the
    same character for the same people while the clock has not moved. None when it is new."""
    served = {name_key(buyer.name) for buyer in buyers}
    for purchase in reversed(state.service_purchases):
        if name_key(purchase.payer) != name_key(payer):
            continue
        if {name_key(name) for name in purchase.names} != served:
            continue
        if (purchase.day, purchase.part, purchase.hour) != (
            state.clock.day,
            state.clock.part,
            state.clock.hour,
        ):
            continue
        if name_key(purchase.service) == name_key(service):
            return purchase
        if price is not None and price == purchase.price:
            return purchase
    return None


def _check_new_purchase(
    state: CampaignState,
    marketplace: Marketplace,
    buyers: Sequence[Character],
    service: str,
    price: int | None,
    force: bool,
) -> None:
    """Refuse a service the first named character has just paid for, for the same people, with
    no time passed. A second round, a second night, or a real second purchase is asked for with
    `force`."""
    if force or not buyers:
        return
    earlier = _repeat_purchase(state, buyers[0].name, buyers, service, price)
    if earlier is None:
        return
    paid = [buyer.name for buyer in buyers]
    raise InvalidInput(
        f"{earlier.payer} just paid {earlier.price} {marketplace.currency} for "
        f"{earlier.service} on behalf of {', '.join(paid)}, and no time has passed since. "
        "A service is paid for once: nothing was charged. If this really is a second "
        "purchase, such as another round or a second night, pass force true"
    )


def _record_service(
    db: Session,
    campaign_id: int,
    state: CampaignState,
    buyers: Sequence[Character],
    service: str,
    price: int,
) -> None:
    """Keep what was just bought, so the engine can tell a repeat from a new purchase."""
    record(
        db,
        campaign_id,
        ServiceBought(
            payer=buyers[0].name,
            names=[buyer.name for buyer in buyers],
            service=service,
            price=price,
            day=state.clock.day,
            part=state.clock.part,
            hour=state.clock.hour,
        ),
    )


def buy_service(
    db: Session,
    campaign_id: int,
    marketplace: Marketplace,
    names: Sequence[str],
    service: str,
    hooks: Hooks | None = None,
    price: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """The named characters buy a service, and the first of them pays for all of it. A listed
    service runs its configured effect handler at its listed price. Any other service costs the
    price the GM sets, and leaves nothing in anyone's inventory. A service the party has just
    paid for is refused instead of charged again unless `force` says it is a real second
    purchase."""
    state = load_state(db, campaign_id)
    buyers = _buyers(state, names)
    listed = listed_service(marketplace, service)
    if listed is not None:
        if price is not None:
            raise InvalidInput(f"{listed.name} is a listed service; leave price out")
        handler = SHOP_EFFECTS.get(listed.effect)
        if handler is None:
            raise InvalidInput(f"{listed.name} has an unknown effect {listed.effect!r}")
        _check_new_purchase(state, marketplace, buyers, listed.name, None, force)
        result = handler(
            ServiceContext(
                db=db,
                campaign_id=campaign_id,
                marketplace=marketplace,
                listed=listed,
                buyers=buyers,
                payer=buyers[0],
                hooks=hooks,
            )
        )
        _record_service(db, campaign_id, state, buyers, listed.name, result.price)
        db.commit()
        return {
            "service": listed.name,
            "served": result.served,
            "payer": buyers[0].name,
            "price": result.price,
            "currency_left": result.currency_left,
            "currency": marketplace.currency,
        }

    if price is None:
        raise InvalidInput(
            f"{service} is not a listed service. Price it from similar services and pass the price"
        )
    price = whole_number(price, "price", 0, MAX_PRICE)
    if price == 0:
        raise InvalidInput(
            "a service that costs nothing is not a purchase, so say what was bought in the "
            "story instead; money taken by mistake is handed back with change_currency"
        )
    _check_new_purchase(state, marketplace, buyers, service, price, force)
    left = _pay(db, campaign_id, marketplace, buyers[0], price, cause=service)
    _record_service(db, campaign_id, state, buyers, service, price)
    db.commit()
    return {
        "service": service,
        "served": [buyer.name for buyer in buyers],
        "payer": buyers[0].name,
        "price": price,
        "currency_left": left,
        "currency": marketplace.currency,
    }


def change_currency(
    db: Session,
    campaign_id: int,
    marketplace: Marketplace,
    name: str,
    amount: int,
    cause: str,
) -> dict[str, Any]:
    """Give currency to a character (positive) or take it (negative) outside a purchase. Taking
    refuses if the character lacks the currency, so there is no credit."""
    amount = whole_number(amount, "the amount", -MAX_PRICE, MAX_PRICE)
    if amount == 0:
        raise InvalidInput("the amount must not be zero")
    character = character_named(load_state(db, campaign_id), name)
    if amount < 0:
        left = _pay(db, campaign_id, marketplace, character, -amount, cause=cause)
    else:
        record(
            db,
            campaign_id,
            CurrencyChanged(
                name=character.name, item=marketplace.currency, amount=amount, cause=cause
            ),
        )
        left = _held(character, marketplace.currency) + amount
    db.commit()
    return {
        "name": character.name,
        "amount": amount,
        "currency_left": left,
        "currency": marketplace.currency,
        "cause": cause,
    }


def transfer_currency(
    db: Session,
    campaign_id: int,
    marketplace: Marketplace,
    payer_name: str,
    payee_name: str,
    amount: int,
    cause: str,
) -> dict[str, Any]:
    """Move currency from one character to another: a fee, a bribe, wages, a wager, or a price
    agreed outside the marketplace. A player character pays only what its purse holds. An NPC
    with no tracked purse can pay what the story gives it, and its balance stops at zero."""
    amount = whole_number(amount, "the amount", 1, MAX_PRICE)
    state = load_state(db, campaign_id)
    payer = character_named(state, payer_name)
    payee = character_named(state, payee_name)
    if name_key(payer.name) == name_key(payee.name):
        raise InvalidInput("the payer and the payee must be different characters")
    if payer.kind == PC_KIND or marketplace.currency in payer.currency:
        payer_left = _pay(db, campaign_id, marketplace, payer, amount, cause=cause)
    else:
        record(
            db,
            campaign_id,
            CurrencyChanged(
                name=payer.name, item=marketplace.currency, amount=-amount, cause=cause
            ),
        )
        payer_left = 0
    record(
        db,
        campaign_id,
        CurrencyChanged(name=payee.name, item=marketplace.currency, amount=amount, cause=cause),
    )
    payee_left = _held(payee, marketplace.currency) + amount
    db.commit()
    return {
        "payer": payer.name,
        "payee": payee.name,
        "amount": amount,
        "payer_currency_left": payer_left,
        "payee_currency_left": payee_left,
        "currency": marketplace.currency,
        "cause": cause,
    }
