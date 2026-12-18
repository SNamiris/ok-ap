"""Semantic keys, cascading option metadata, UI slot ordering, and target equipment models for the forge."""

from dataclasses import dataclass

from src.data.home_recipes import (
    EQUIPMENT_SLOTS,
    FORGING_RECIPES_BY_ID,
    ForgingRecipe,
    IngredientSlot,
    Item,
)

ROMAN_DIFFICULTY: dict[int, str] = {
    1: "I",
    2: "II",
    3: "III",
    4: "IV",
}

UNSET_EQUIPMENT_GROUPS: dict[int, str] = {
    2: "蓝色装备",
    3: "紫色武器",
    4: "金色武器",
}

FORGING_RECIPE_IDS: dict[str, int] = {
    "azure_thunder_guard_1": 1,
    "azure_thunder_guard_2": 2,
    "azure_thunder_guard_3": 3,
    "azure_thunder_guard_4": 4,
    "blazing_flame_guard_1": 5,
    "blazing_flame_guard_2": 6,
    "blazing_flame_guard_3": 7,
    "blazing_flame_guard_4": 8,
    "gale_guard_4": 9,
    "stone_shield_4": 10,
    "evergreen_shelter_2": 11,
    "evergreen_shelter_3": 12,
    "evergreen_shelter_4": 13,
    "torrent_guard_2": 14,
    "torrent_guard_3": 15,
    "torrent_guard_4": 16,
    "frost_barrier_4": 17,
    "sun_moon_guard_4": 18,
    "searing_guard_4": 19,
    "hill_thicket_frontier_2": 20,
    "hill_thicket_frontier_3": 21,
    "hill_thicket_frontier_4": 22,
}

FORGING_RECIPES: dict[str, ForgingRecipe] = {
    key: FORGING_RECIPES_BY_ID[recipe_id] for key, recipe_id in FORGING_RECIPE_IDS.items()
}


@dataclass(frozen=True, slots=True)
class ForgingCandidate:
    """One forging recipe capable of dropping a target equipment piece."""

    recipe_key: str
    recipe: ForgingRecipe
    weight_bps: int
    particle_cost: int


@dataclass(frozen=True, slots=True)
class EquipmentTarget:
    """A single forgeable equipment piece and its prioritized candidate recipes."""

    key: str
    item: Item
    slot: int
    rarity: int
    set_id: int
    set_name: str
    candidates: tuple[ForgingCandidate, ...]

    @property
    def slot_name(self) -> str:
        return EQUIPMENT_SLOTS[self.slot]

    @property
    def group_name(self) -> str:
        if self.set_id > 0 and self.set_name:
            return self.set_name
        return UNSET_EQUIPMENT_GROUPS[self.rarity]


def forging_recipe_label(recipe: ForgingRecipe) -> str:
    """Format a forging tier label as '<set name> <roman numeral>'."""
    return f"{recipe.name} {ROMAN_DIFFICULTY[recipe.difficulty]}"


def recipe_particle_cost(recipe: ForgingRecipe) -> int:
    """Return the elemental particle cost (item_type == 10) for a single craft of ``recipe``."""
    total = 0
    for slot in recipe.ingredients:
        particle_counts = [opt.count for opt in slot.options if opt.item.item_type == 10]
        if particle_counts:
            total += min(particle_counts)
    return total


def _build_option_groups() -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for key, recipe in FORGING_RECIPES.items():
        groups.setdefault(recipe.name, []).append(key)
    return groups


FORGING_OPTION_GROUPS: dict[str, list[str]] = _build_option_groups()

FORGING_OPTION_LABELS: dict[str, str] = {key: forging_recipe_label(recipe) for key, recipe in FORGING_RECIPES.items()}


def _build_set_tiers() -> dict[str, tuple[int, ...]]:
    by_set: dict[str, set[int]] = {}
    for recipe in FORGING_RECIPES_BY_ID.values():
        by_set.setdefault(recipe.name, set()).add(recipe.difficulty)
    return {name: tuple(sorted(tiers)) for name, tiers in by_set.items()}


_FORGING_SET_TIERS: dict[str, tuple[int, ...]] = _build_set_tiers()


def forging_set_tiers(recipe: ForgingRecipe) -> tuple[int, ...]:
    """Return the ascending difficulty numbers available for this equipment set."""
    tiers = _FORGING_SET_TIERS.get(recipe.name)
    if tiers is not None and recipe.difficulty in tiers:
        return tiers
    return tuple(
        sorted({r.difficulty for r in FORGING_RECIPES_BY_ID.values() if r.name == recipe.name} | {recipe.difficulty})
    )


def difficulty_slot_index(recipe: ForgingRecipe) -> tuple[int, int]:
    """Return ``(slot_index, tier_count)`` for the left-aligned difficulty strip (``0..3``)."""
    tiers = forging_set_tiers(recipe)
    return tiers.index(recipe.difficulty), len(tiers)


def forge_ui_slots(recipe: ForgingRecipe) -> tuple[IngredientSlot, ...]:
    """Order ingredient slots as displayed in the forge UI: multi-choice left, fixed single-choice right."""
    return tuple(sorted(recipe.ingredients, key=lambda slot: 0 if len(slot.options) > 1 else 1))


def _collect_output_items() -> tuple[Item, ...]:
    seen: dict[Item, None] = {}
    for recipe in FORGING_RECIPES.values():
        for product in recipe.possible_products:
            seen.setdefault(product.item, None)
    return tuple(seen)


FORGING_OUTPUT_ITEMS: tuple[Item, ...] = _collect_output_items()


def _build_equipment_targets() -> dict[str, EquipmentTarget]:
    meta_by_item: dict[Item, tuple[int, int, int, str]] = {}
    candidates_by_item: dict[Item, list[ForgingCandidate]] = {}

    for recipe_key, recipe in FORGING_RECIPES.items():
        p_cost = recipe_particle_cost(recipe)
        for product in recipe.possible_products:
            if product.slot not in EQUIPMENT_SLOTS or product.rarity is None or product.set_id is None:
                raise ValueError(f"Incomplete equipment metadata on {product.item} in {recipe_key}")
            if product.weight_bps is None or product.weight_bps <= 0:
                raise ValueError(f"Invalid drop weight_bps on {product.item} in {recipe_key}: {product.weight_bps}")
            meta = (product.slot, product.rarity, product.set_id, product.set_name)
            previous = meta_by_item.setdefault(product.item, meta)
            if previous != meta:
                raise ValueError(f"Inconsistent equipment metadata for {product.item}: {previous} vs {meta}")
            candidates_by_item.setdefault(product.item, []).append(
                ForgingCandidate(
                    recipe_key=recipe_key,
                    recipe=recipe,
                    weight_bps=product.weight_bps,
                    particle_cost=p_cost,
                )
            )

    targets: list[EquipmentTarget] = []
    for item, (slot, rarity, set_id, set_name) in meta_by_item.items():
        ordered_candidates = tuple(
            sorted(
                candidates_by_item[item],
                key=lambda c: (-c.weight_bps, c.particle_cost, c.recipe.difficulty, c.recipe.recipe_id),
            )
        )
        targets.append(
            EquipmentTarget(
                key=f"equip_{item.item_id}",
                item=item,
                slot=slot,
                rarity=rarity,
                set_id=set_id,
                set_name=set_name,
                candidates=ordered_candidates,
            )
        )

    targets.sort(key=lambda t: (t.slot, 0 if t.set_id == 0 else 1, t.set_id, t.rarity, t.item.item_id))
    return {target.key: target for target in targets}


EQUIPMENT_TARGETS: dict[str, EquipmentTarget] = _build_equipment_targets()
EQUIPMENT_TARGETS_BY_ID: dict[int, EquipmentTarget] = {t.item.item_id: t for t in EQUIPMENT_TARGETS.values()}


def _build_equipment_option_groups() -> dict[str, dict[str, list[str]]]:
    groups: dict[str, dict[str, list[str]]] = {slot_name: {} for slot_name in EQUIPMENT_SLOTS.values()}
    for key, target in EQUIPMENT_TARGETS.items():
        groups[target.slot_name].setdefault(target.group_name, []).append(key)
    return groups


EQUIPMENT_OPTION_GROUPS: dict[str, dict[str, list[str]]] = _build_equipment_option_groups()

EQUIPMENT_OPTION_LABELS: dict[str, str] = {key: target.item.name for key, target in EQUIPMENT_TARGETS.items()}
