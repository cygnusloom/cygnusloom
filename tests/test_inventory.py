from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from cygnusloom.content.library import InventoryPool, InventoryRules
from cygnusloom.services.common import InvalidInput
from cygnusloom.services.events import ItemAdded, ItemRemoved, current, load_state, record
from cygnusloom.services.inventory import carry_listed
from cygnusloom.services.market import listed_item
from cygnusloom.services.world import WorldTools
from tests.conftest import content_library
from tests.factories import signed_in_client
from tests.test_combat import CAIRN, PC, YARD, _character, _fight, _fight_client
from tests.turns import next_turn

from .test_dnd_srd_play import _range_fight, _ready_fight

CAPACITY = CAIRN.inventory.capacity


def _used(app: FastAPI, campaign_id: int) -> int:
    return sum(item.slots for item in _character(app, campaign_id, PC).items)


def _fill(app: FastAPI, campaign_id: int, tools: WorldTools) -> list[dict[str, Any]]:
    """Give normal items until full; the last result is the one that fills it."""
    needed = CAPACITY - _used(app, campaign_id)
    return [tools.give_item(PC, f"Rope {n}", force=True) for n in range(needed)]


def test_give_item_adds_a_normal_item_for_one_slot(client_factory: Callable[[], TestClient]):
    app, campaign_id, tools = _fight(client_factory)
    before = _used(app, campaign_id)
    lanterns = len([i for i in _character(app, campaign_id, PC).items if i.name == "Lantern"])
    result = tools.give_item(PC, "Lantern")
    assert result["slots_used"] == before + 1
    assert result["capacity"] == CAPACITY
    held = [i for i in _character(app, campaign_id, PC).items if i.name == "Lantern"]
    assert len(held) == lanterns + 1
    assert (held[-1].size, held[-1].slots) == ("normal", 1)


def test_a_catalogue_item_given_keeps_its_listed_uses(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    listed = listed_item(CAIRN.marketplace, "Rations")
    assert listed is not None and listed.uses > 0
    tools.give_item(PC, "Rations")
    rations = [i for i in _character(app, campaign_id, PC).items if i.name == listed.name]
    assert rations[-1].uses == rations[-1].max_uses == listed.uses


def test_bulky_items_take_two_slots_and_petty_items_none(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    before = _used(app, campaign_id)
    assert tools.give_item(PC, "Ladder", size="bulky")["slots_used"] == before + 2
    assert tools.give_item(PC, "Coin", size="petty")["slots_used"] == before + 2
    sizes = {i.name: (i.size, i.slots) for i in _character(app, campaign_id, PC).items}
    assert sizes["Ladder"] == ("bulky", 2)
    assert sizes["Coin"] == ("petty", 0)


def _with_world_features(tools: WorldTools) -> WorldTools:
    return replace(tools, items=content_library().world_content("twin-lakes", "cairn2e").items)


def test_a_bulky_catalogue_item_takes_its_listed_size_when_none_is_given(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    before = _used(app, campaign_id)
    assert tools.give_item(PC, "Chainmail")["slots_used"] == before + 2
    (held,) = [i for i in _character(app, campaign_id, PC).items if i.name == "Chainmail"]
    assert (held.size, held.slots) == ("bulky", 2)


def test_a_bulky_world_item_takes_its_listed_size_when_none_is_given(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools = _with_world_features(tools)
    before = _used(app, campaign_id)
    result = tools.give_item(PC, "Fletcher's Ire")
    assert result["slots_used"] == before + 2
    (held,) = [i for i in _character(app, campaign_id, PC).items if i.name == "Fletcher's Ire"]
    assert (held.size, held.slots) == ("bulky", 2)
    assert held.uses == 3


def test_a_petty_world_item_takes_no_slots_when_no_size_is_given(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools = _with_world_features(tools)
    before = _used(app, campaign_id)
    assert tools.give_item(PC, "Moon Cloth")["slots_used"] == before
    (held,) = [i for i in _character(app, campaign_id, PC).items if i.name == "Moon Cloth"]
    assert (held.size, held.slots) == ("petty", 0)


def test_an_unknown_item_size_is_refused(client_factory):
    _app, _campaign_id, tools = _fight(client_factory)
    with pytest.raises(InvalidInput):
        tools.give_item(PC, "Anvil", size="huge")


def test_filling_the_inventory_drains_hp_once(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    results = _fill(app, campaign_id, tools)
    assert results, "the PC must have room to fill"
    assert all("drained" not in r for r in results[:-1])
    assert results[-1]["drained"] == "hp"
    assert results[-1]["slots_used"] == CAPACITY
    character = _character(app, campaign_id, PC)
    assert current(character, "hp") == 0


def test_going_over_capacity_is_reported_without_a_second_drain(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _fill(app, campaign_id, tools)
    result = tools.give_item(PC, "Lantern")
    assert result["over_capacity"] is True
    assert result["slots_used"] == CAPACITY + 1
    assert "drained" not in result


def test_fatigue_on_a_full_inventory_is_still_recorded(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _fill(app, campaign_id, tools)
    result = tools.add_penalty(PC, "a spell")
    assert result["over_capacity"] is True
    fatigue = [i for i in _character(app, campaign_id, PC).items if i.kind == "fatigue"]
    assert len(fatigue) == 1


def test_drop_item_removes_a_carried_item_and_its_slots(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools.give_item(PC, "Rope")
    before = _used(app, campaign_id)
    result = tools.drop_item(PC, "Rope")
    assert result["slots_used"] == before - 1
    assert "Rope" not in [i.name for i in _character(app, campaign_id, PC).items]


def test_drop_item_refuses_an_item_not_carried(client_factory):
    _app, _campaign_id, tools = _fight(client_factory)
    with pytest.raises(InvalidInput):
        tools.drop_item(PC, "Unicorn")


def test_fatigue_cannot_be_dropped_before_a_full_rest(client_factory):
    _app, _campaign_id, tools = _fight(client_factory)
    tools.add_penalty(PC, "a spell")
    with pytest.raises(InvalidInput, match="lasts until"):
        tools.drop_item(PC, "Fatigue")


def _add_consumable(app: FastAPI, campaign_id: int, item: str, uses: int, kind: str = "") -> None:
    with Session(app.state.engine) as db:
        record(
            db,
            campaign_id,
            ItemAdded(
                name=PC,
                item=item,
                size="normal",
                slots=1,
                kind_of_item=kind,
                cause="a test",
                uses=uses,
                max_uses=uses,
            ),
        )
        db.commit()


def test_use_item_spends_one_use_and_keeps_the_item(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _add_consumable(app, campaign_id, "Torch", 3)
    result = tools.use_item(PC, "Torch")
    assert result["uses_left"] == 2
    assert result["used_up"] is False
    torch = next(i for i in _character(app, campaign_id, PC).items if i.name == "Torch")
    assert torch.uses == 2


def test_use_item_on_the_last_use_removes_the_item(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _add_consumable(app, campaign_id, "Torch", 1)
    before = _used(app, campaign_id)
    result = tools.use_item(PC, "Torch")
    assert result["used_up"] is True
    assert result["slots_used"] == before - 1
    assert "Torch" not in [i.name for i in _character(app, campaign_id, PC).items]


def test_use_item_refuses_an_item_with_no_uses(client_factory):
    _app, _campaign_id, tools = _fight(client_factory)
    tools.give_item(PC, "Rope")
    with pytest.raises(InvalidInput, match="not a consumable"):
        tools.use_item(PC, "Rope")


def test_use_item_refuses_an_item_not_carried(client_factory):
    _app, _campaign_id, tools = _fight(client_factory)
    with pytest.raises(InvalidInput, match="carries no"):
        tools.use_item(PC, "Unicorn")


def test_use_item_refuses_a_relic(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _add_consumable(app, campaign_id, "Sun Charm", 3, kind=CAIRN.magic.charged.kind)
    with pytest.raises(InvalidInput, match="use_charge"):
        tools.use_item(PC, "Sun Charm")


def test_the_campaign_page_lists_the_pack(client_factory: Callable[[], TestClient]):
    client, campaign_id, tools = _fight_client(client_factory, rolled=False)
    tools.give_item(PC, "Rope")
    tools.change_currency(PC, 17, cause="test")
    gold = _character(client.app, campaign_id, PC).currency["gold"]
    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'id="tab-inventory"' in page
    start = page.index('id="panel-inventory"')
    inventory = page[start : page.index("</section>", start)]
    assert "Carrying" in inventory
    assert f"<strong>{_used(client.app, campaign_id)}</strong>" in inventory
    assert f"/ {CAPACITY} slots" in inventory
    assert 'class="inventory-card-name">Rope</span>' in inventory
    assert f"<strong>{gold}</strong> Gold Pieces" in inventory


def test_inventory_cards_group_and_stack_duplicates(client_factory: Callable[[], TestClient]):
    client, campaign_id, tools = _fight_client(client_factory, rolled=False)
    tools.give_item(PC, "Rope")
    tools.give_item(PC, "Rope")

    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'class="inventory-group"' in page
    assert "Gear &amp; tools" in page
    start = page.index('data-inventory-name="Rope"')
    card = page[start : page.index("</button>", start)]
    assert "×2" in card


def test_an_inventory_item_opens_its_own_description_and_compendium_entry(
    client_factory: Callable[[], TestClient],
):
    client, campaign_id, _tools = _fight_client(client_factory, rolled=False)
    page = client.get(f"/campaigns/{campaign_id}").text
    assert 'data-inventory-name="Sword"' in page

    response = client.get(
        f"/campaigns/{campaign_id}/inventory/item",
        params={"character": PC, "item": "Sword"},
    )
    assert response.status_code == 200
    assert "inventory-item-text" in response.text
    assert 'data-view-link="compendium"' in response.text

    stranger = signed_in_client(client_factory, email="stranger@example.com")
    refused = stranger.get(
        f"/campaigns/{campaign_id}/inventory/item",
        params={"character": PC, "item": "Sword"},
    )
    assert refused.status_code == 404


def _empty_pack(app: FastAPI, campaign_id: int, tools: WorldTools) -> None:
    """Drop the character's starting gear so a pool test starts with nothing carried."""
    for held in list(_character(app, campaign_id, PC).items):
        tools.drop_item(PC, held.name)


def _pooled(tools: WorldTools) -> WorldTools:
    """A single campaign using two named pools: two Readied slots and four Stowed."""
    return replace(
        tools,
        inventory=InventoryRules(
            capacity=0,
            penalty_name="Overloaded",
            penalty_lasts="until rest",
            penalty_item="Overload",
            penalty_slots=0,
            pools=(
                InventoryPool(id="readied", name="Readied", ready=True, capacity=2),
                InventoryPool(id="stowed", name="Stowed", capacity=4),
            ),
            default_pool="stowed",
        ),
    )


def test_transfer_item_is_refused_when_the_receivers_pool_is_full(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools = _pooled(tools)
    _empty_pack(app, campaign_id, tools)
    tools.create_npc("Bran", YARD, "A porter waiting by the well.")
    tools.give_item(PC, "Rope")
    for number in range(4):
        tools.give_item("Bran", f"Sack {number}")

    with pytest.raises(InvalidInput, match="Stowed pool is full"):
        tools.transfer_item(PC, "Bran", "Rope")

    assert "Rope" in [i.name for i in _character(app, campaign_id, PC).items]
    assert "Rope" not in [i.name for i in _character(app, campaign_id, "Bran").items]


def test_named_pools_hold_items_and_readying_moves_one_to_the_readied_pool(
    client_factory: Callable[[], TestClient],
):
    app, campaign_id, tools = _fight(client_factory)
    tools = _pooled(tools)
    _empty_pack(app, campaign_id, tools)
    first = tools.give_item(PC, "Lantern")
    assert first["pool"] == "stowed"
    assert first["pool_slots"] == 1

    result = tools.ready_item(PC, "Lantern")
    assert result["ready"] is True
    assert result["pool"] == "readied"
    assert result["readied_slots"] == 1
    assert _character(app, campaign_id, PC).items[0].ready is True


def test_a_full_readied_pool_refuses_another_item(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools = _pooled(tools)
    _empty_pack(app, campaign_id, tools)
    tools.give_item(PC, "Lantern")
    tools.give_item(PC, "Rope")
    tools.ready_item(PC, "Lantern")
    tools.ready_item(PC, "Rope")
    tools.give_item(PC, "Torch")

    with pytest.raises(InvalidInput, match="Readied pool has no room"):
        tools.ready_item(PC, "Torch")


def test_a_bulky_item_cannot_be_readied(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    _empty_pack(app, campaign_id, tools)
    rules = replace(
        _pooled(tools).inventory,
        size_pools={"bulky": "stowed"},
    )
    tools = replace(tools, inventory=rules)
    tools.give_item(PC, "Ladder", size="bulky")

    with pytest.raises(InvalidInput, match="too bulky"):
        tools.ready_item(PC, "Ladder")


def test_a_stowed_item_cannot_be_used_until_it_is_readied(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools = _pooled(tools)
    _empty_pack(app, campaign_id, tools)
    tools.give_item(PC, "Rations")

    with pytest.raises(InvalidInput, match="stowed; ready it before use"):
        tools.use_item(PC, "Rations")

    tools.ready_item(PC, "Rations")
    assert tools.use_item(PC, "Rations")["uses_left"] >= 0


def test_an_automatic_use_spends_a_stowed_item(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools = _pooled(tools)
    _empty_pack(app, campaign_id, tools)
    tools.give_item(PC, "Rations")

    assert tools.use_item(PC, "Rations", automatic=True)["uses_left"] >= 0


def test_a_named_stowed_pool_refuses_an_item_that_does_not_fit(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools = _pooled(tools)
    _empty_pack(app, campaign_id, tools)
    tools.give_item(PC, "Ladder", size="bulky")
    tools.give_item(PC, "Rope", size="bulky")

    with pytest.raises(InvalidInput, match="Stowed pool is full"):
        tools.give_item(PC, "Anvil", size="bulky")


def _carry_past_the_pool(app: FastAPI, campaign_id: int, tools: WorldTools, item: str) -> None:
    """Grant a catalogue item past its pool's capacity, as a starting kit's overflow grant does."""
    rules = tools.inventory
    assert rules is not None
    listed = listed_item(CAIRN.marketplace, item)
    assert listed is not None
    with Session(app.state.engine) as db:
        carry_listed(db, campaign_id, rules, tools.item_sizes, PC, listed, overflow=True)
        db.commit()


def _tight_pools(tools: WorldTools) -> WorldTools:
    """Two named pools holding one slot each, so a single bulky item spills the pack."""
    return replace(
        tools,
        inventory=replace(
            _pooled(tools).inventory,
            pools=(
                InventoryPool(id="readied", name="Readied", ready=True, capacity=1),
                InventoryPool(id="stowed", name="Stowed", capacity=1),
            ),
        ),
    )


def test_a_named_pool_character_over_capacity_gains_one_overload(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools = _tight_pools(tools)
    _empty_pack(app, campaign_id, tools)
    tools.give_item(PC, "Lantern")
    _carry_past_the_pool(app, campaign_id, tools, "Cart")

    kinds = [i.kind for i in _character(app, campaign_id, PC).items]
    assert kinds.count("Overload") == 1


def test_dropping_back_within_capacity_clears_the_overload(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools = _tight_pools(tools)
    _empty_pack(app, campaign_id, tools)
    tools.give_item(PC, "Lantern")
    _carry_past_the_pool(app, campaign_id, tools, "Cart")
    assert "Overload" in [i.kind for i in _character(app, campaign_id, PC).items]

    result = tools.drop_item(PC, "Cart")
    kinds = [i.kind for i in _character(app, campaign_id, PC).items]
    assert "Overload" not in kinds
    assert result["slots_used"] == 1
    assert result["capacity"] == 2


def test_a_zero_slot_item_fits_in_an_over_full_stowed_pool(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools = _pooled(tools)
    _empty_pack(app, campaign_id, tools)
    tools.give_item(PC, "Ladder", size="bulky")
    _carry_past_the_pool(app, campaign_id, tools, "Cart")
    _carry_past_the_pool(app, campaign_id, tools, "Cart")
    assert len([i for i in _character(app, campaign_id, PC).items if i.name == "Cart"]) == 2

    result = tools.give_item(PC, "Coin", size="petty")
    assert result["pool"] == "stowed"
    assert "Coin" in [i.name for i in _character(app, campaign_id, PC).items]


def test_add_penalty_twice_stacks_fatigue(client_factory):
    app, campaign_id, tools = _fight(client_factory)
    tools.add_penalty(PC, "a spell")
    second = tools.add_penalty(PC, "a spell")

    penalties = [i for i in _character(app, campaign_id, PC).items if i.kind == "fatigue"]
    assert len(penalties) == 2
    assert "already" not in second


def test_item_casting_in_cairn_spends_the_turn_action(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, tools = _fight(client_factory)
    tools.give_spell_item(PC, "Magic Missile", "A bolt of force.", role="reusable")
    tools.cast_spell(PC, "Magic Missile")
    with Session(app.state.engine) as db:
        encounter = load_state(db, campaign_id).encounter
    assert encounter is not None and encounter.actions_used == 1
    with pytest.raises(InvalidInput, match="no action left"):
        tools.cast_spell(PC, "Magic Missile")


def test_a_potion_of_healing_restores_hit_points_and_is_used_up(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.give_item("Rook", "Potion of Healing")
    before = current(_character(app, campaign_id, "Rook"), "hp")
    tools.harm_character("Rook", "hp", 10, "a test wound")

    result = tools.use_item("Rook", "Potion of Healing")

    character = _character(app, campaign_id, "Rook")
    assert result["used_up"] is True
    assert result["healing"]["restored"] >= 3
    assert current(character, "hp") == before - 10 + result["healing"]["restored"]
    assert all(item.name != "Potion of Healing" for item in character.items)


def test_a_longbow_spends_one_arrow_per_shot_and_refuses_an_empty_quiver(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _range_fight(client_factory)
    tools.give_item("Rook", "Longbow")
    tools.give_item("Rook", "Arrows (20)")
    tools.ready_item("Rook", "Longbow")
    tools.place_participant("Rook", 0, 0)
    tools.place_participant("Foe", 0, 3)
    tools.adjust_encounter_order(["Rook", "Foe"], current="Rook")

    tools.player_attack("Foe", "Longbow", attack_roll=20, damage_roll=3)

    arrows = next(
        item for item in _character(app, campaign_id, "Rook").items if item.name == "Arrows (20)"
    )
    assert arrows.uses == 19

    with Session(app.state.engine) as db:
        carried = sum(
            1 for item in _character(app, campaign_id, "Rook").items if item.name == "Arrows (20)"
        )
        for _ in range(carried):
            record(db, campaign_id, ItemRemoved(name="Rook", item="Arrows (20)"))
        db.commit()
    assert all(item.name != "Arrows (20)" for item in _character(app, campaign_id, "Rook").items)
    next_turn(tools, "Rook")
    with pytest.raises(InvalidInput, match="has no Arrows \\(20\\) left"):
        tools.player_attack("Foe", "Longbow", attack_roll=20, damage_roll=3)


def test_a_healers_kit_stabilizes_and_healing_clears_defeat(
    client_factory: Callable[[], TestClient],
) -> None:
    app, campaign_id, _ctx, tools = _ready_fight(client_factory)
    tools.give_item("Rook", "Healer's Kit")
    tools.harm_character("Rook", "hp", 99, "a test wound", force=True)

    tools.use_item("Rook", "Healer's Kit", target="Rook")
    healed = tools.heal_character("Rook", 6, cause="a potion", force=True)

    character = _character(app, campaign_id, "Rook")
    assert not character.dead
    assert "unconscious" not in character.conditions
    assert healed["recovered"] is True
