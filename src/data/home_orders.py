"""Backpack and order IDs from the same release as the full home recipe catalog."""

import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from src.data.home_buildings import HOME_DIR, ITEM_DIR
from src.data.home_recipes import RECIPES_BY_ID


@dataclass(frozen=True, slots=True)
class BackpackItem:
    name: str
    tab: int
    grade: int
    rarity: int
    icon: Path


def _load():
    data = json.loads((HOME_DIR / "orders/orders.json").read_text(encoding="utf-8"))
    items = {int(key): BackpackItem(**{**row, "icon": ITEM_DIR / row["icon"]}) for key, row in data["items"].items()}
    demands = defaultdict(set)
    for tier, materials in data["orders"].values():
        # Even two-material ordinary orders are submitted by button state only.
        if tier == 1:
            continue
        ((item, count),) = materials
        demands[tier, count].add(item)
    return items, dict(demands)


BACKPACK_ITEMS, ORDER_DEMANDS = _load()
PARTICLE_TAB = 10
PARTICLE_IDS = frozenset(key for key, item in BACKPACK_ITEMS.items() if item.tab == PARTICLE_TAB)

# Exact requests identify a real backpack stack, including its grade.
# Equipment, construction and currencies use different ID namespaces.
ITEM_RECIPES = {
    product.item.item_id: recipe
    for recipe in RECIPES_BY_ID.values()
    if recipe.buildings
    for product in recipe.products
    if product.item.item_type == 3 and product.item.item_id in BACKPACK_ITEMS
}
CRAFTS_BY_BUILDING = defaultdict(dict)
for _recipe in ITEM_RECIPES.values():
    for _building in _recipe.buildings:
        CRAFTS_BY_BUILDING[_building][_recipe.recipe_id] = _recipe

# Negative keys are requests only. Never put them in a bag scan, a board
# delivery or the recipe card index. -1 is reserved for elemental particles.
TERMINAL_RECIPES = ITEM_RECIPES.copy()
FOOD_PRIORITIES: dict[int, str] = {}
for _recipe in RECIPES_BY_ID.values():
    if len(_recipe.products) > 1 and all(ITEM_RECIPES.get(p.item.item_id) is _recipe for p in _recipe.products):
        for _offset, _priority in enumerate(("high", "low")):
            _key = -(2 * _recipe.recipe_id + _offset)
            FOOD_PRIORITIES[_key] = _priority
            TERMINAL_RECIPES[_key] = _recipe


def output_ids(key: int) -> tuple[int, ...]:
    if key in FOOD_PRIORITIES:
        return tuple(p.item.item_id for p in TERMINAL_RECIPES[key].products)
    return (key,)


def stock_count(stock, key: int) -> int:
    return sum(stock.get(i, 0) for i in output_ids(key))
