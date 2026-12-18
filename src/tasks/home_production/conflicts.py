"""Share home workshops without spending reserved goods or collecting another request's batch."""

from src.data.home_orders import TERMINAL_RECIPES, output_ids
from src.data.home_products import BUILDINGS, HOME_PRODUCTS
from src.data.home_recipe_ids import RECIPE_IDS
from src.data.home_recipes import RECIPES_BY_ID, HomeRecipe
from src.home.terminal import TerminalState
from src.tasks.home_production.models import ProductionEntry
from src.tasks.home_production.progress import pending_starts, pending_targets

# These legacy names lack keys in the upstream extractor. Recipe IDs and backpack
# IDs are different namespaces. The medium and large cakes have no matching recipe.
_EXTRA_RECIPES = {
    "hardwood": 301001,
    "bright_tin_ore": 303001,
    "mirror_iron_ore": 303002,
    "void_iron_ore": 303003,
    "starbond_shard": 303004,
    "hard_stone": 305001,
    "intact_hide": 307001,
    "tomato_baked_eggs": 9104901,
}


def recipe_for(entry: ProductionEntry) -> HomeRecipe | None:
    key = entry.product
    recipe_id = RECIPE_IDS.get(key) or _EXTRA_RECIPES.get(key)
    recipe = RECIPES_BY_ID.get(recipe_id) if recipe_id is not None else None
    if (
        recipe
        and key in HOME_PRODUCTS
        and entry.building in recipe.buildings
        and recipe.name == HOME_PRODUCTS[key].name
    ):
        return recipe
    return None


def pending_conflicts(account: str) -> tuple[set[str], set[int]]:
    """Unconfirmed legacy starts must also be visible to terminal visits."""
    buildings: set[str] = set()
    products: set[int] = set()
    starts = [(record.building, record.product) for record in pending_starts(account)]
    for building, product in (*starts, *pending_targets(account)):
        if not product or product not in HOME_PRODUCTS:
            buildings.update(BUILDINGS)
            continue
        possible = (building,) if building else HOME_PRODUCTS[product].buildings
        buildings.update(possible)
        recipe = recipe_for(ProductionEntry(possible[0], product, None))
        if recipe:
            products.update(p.item.item_id for p in recipe.products if p.item.item_type == 3)
    return buildings, products


def apply_terminal_limits(
    state: TerminalState, entries: list[ProductionEntry], tr, *, pending: tuple[set[str], set[int]] | None = None
) -> bool:
    """Mark this visit's conflicting rows. Return whether collection is safe."""
    for entry in entries:
        entry.conflict = ""
    pending_buildings, pending_items = pending or (set(), set())
    if not state.unsettled and not pending_buildings:
        return True

    # A slot identifies its building type, but not which numbered instance.
    # Older records without a slot may have used any building for the recipe.
    occupied = pending_buildings | {s.building for s in state.slots}
    unknown = state.running.keys() - {s.item for s in state.slots}
    starting = state.starting
    if starting:
        occupied.add(starting.building)
    for item, count in state.uncertain.items():
        if not starting or (starting.item, starting.quantity) != (item, count):
            unknown.add(item)
    for item in unknown:
        occupied.update(b.value for b in TERMINAL_RECIPES[item].buildings)

    active = pending_items | {i for key in state.running.keys() | state.uncertain.keys() for i in output_ids(key)}
    claimed = {i for r in state.pending for i in output_ids(r.item)} | active
    reserved = {i for i, count in state.delivery.items() if count > 0}
    for entry in entries:
        if not entry.needs_batch:
            continue
        recipe = recipe_for(entry)
        if entry.building in occupied or (not recipe and (occupied or reserved)):
            entry.conflict = tr("生产与家园待办冲突")
        elif recipe:
            outputs = {p.item.item_id for p in recipe.products if p.item.item_type == 3}
            # Quality preferences can choose a different stack after each batch.
            # Without an exact live cap, do not consume any protected alternative.
            inputs = {o.item.item_id for slot in recipe.ingredients for o in slot.options if o.item.item_type == 3}
            if inputs & reserved:
                entry.conflict = tr("材料已为订单预留")
            elif outputs & (claimed | reserved) or inputs & active:
                entry.conflict = tr("生产与家园待办冲突")

    return not (occupied or any(r.in_flight or r.needs_review or r.status == "制作中" for r in state.equip_requests))
