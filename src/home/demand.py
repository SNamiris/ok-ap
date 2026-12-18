"""Resolve the quantities needed by one home visit, without an inventory snapshot."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from functools import cache

from src.data.home_buildings import HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES
from src.home.planner import (
    PARTICLES,
    Order,
    Plan,
    _food_batches,
    _food_choices,
    _mill_input,
    _plan_items,
    _select_orders,
)
from src.home.reading import HomeReadError


def _ingredients(item: int):
    """Separate mandatory costs from the preferred choice and legal alternatives."""
    recipe = TERMINAL_RECIPES[item]
    graded = len(recipe.products) > 1
    fixed = set()
    preferred = Counter()
    options = set()
    for slot in recipe.ingredients:
        first = slot.options[0]
        if first.item.item_type != 3 or (graded and slot.affects_quality):
            continue
        if slot.material_group:
            preferred[first.item.item_id] += first.count
            options.update(o.item.item_id for o in slot.options)
        else:
            fixed.add(first.item.item_id)
    if graded:
        # Never query an arbitrary grade for a recipe with a single legal mix.
        choices = _food_choices(item)
        for o in choices[0]:
            preferred[o.item.item_id] += o.count
        options.update(o.item.item_id for row in choices for o in row)
    return fixed, preferred, options


def _mill_materials(item, quantity, available, buildings):
    """Read crops only when ready ingredients cannot cover the selected food batches."""
    if buildings is not None and HomeBuilding.MILL not in buildings:
        return set()
    choices = _food_choices(item)
    crops = {
        raw.item.item_id
        for row in choices
        for option in row
        if available[option.item.item_id] < option.count * quantity and (raw := _mill_input(option.item.item_id))
    }
    if not crops:
        return set()
    required = Counter()
    for row, runs in _food_batches(item, quantity, available, buildings):
        for option in row:
            required[option.item.item_id] += runs * option.count
    return crops if required - available else set()


def plan_demand(
    orders: Iterable[Order],
    read_counts: Callable[[set[int]], Mapping[int, int]],
    *,
    stock: Mapping[int, int] | None = None,
    reserved: Mapping[int, int] | None = None,
    kiln: bool = False,
    buildings: set[HomeBuilding] | None = None,
    board: bool = False,
) -> tuple[list[Order], Plan, Counter[int]]:
    """Return accepted requests, jobs and raw counts before subtracting reservations.

    A missing key means unobserved, including when the caller supplies a Counter.
    Only explicit zeroes establish absence. Particles are confirmed at the kiln.
    """
    requests = list(orders)
    for order in requests:
        if type(order.item) is not int or (
            order.item not in BACKPACK_ITEMS and (board or order.item not in FOOD_PRIORITIES)
        ):
            raise ValueError(f"Unknown home product: {order.item}")
        if type(order.quantity) is not int or order.quantity <= 0:
            raise ValueError("Quantity must be positive")
    observed = Counter(stock)
    ingredients = cache(_ingredients)
    protected = reserved or {}
    for counts in (observed, protected):
        for key, value in counts.items():
            if (
                type(key) is not int
                or (key != PARTICLES and key not in BACKPACK_ITEMS)
                or type(value) is not int
                or value < 0
            ):
                raise HomeReadError(f"Invalid home count for {key}")
    free = Counter({k: max(0, v - protected.get(k, 0)) for k, v in observed.items()})

    def read(keys: set[int]) -> None:
        if not keys:
            return
        if not keys < BACKPACK_ITEMS.keys():
            raise HomeReadError("Expected a targeted backpack query")
        result = read_counts(keys.copy())
        if not isinstance(result, Mapping):
            raise HomeReadError("Expected confirmed backpack counts")
        for key in keys:
            value = result.get(key)
            if type(value) is not int or value < 0:
                raise HomeReadError(f"Unconfirmed backpack count for {key}")
            observed[key] = value
            free[key] = max(0, value - protected.get(key, 0))

    if board:
        read({o.item for o in requests} - observed.keys())

    def candidate(rows: list[Order]) -> Plan:
        pending: set[int] = set()

        def inspect(item, quantity, available):
            fixed, preferred, options = ingredients(item)
            unknown = fixed.difference(observed)
            if any(available[key] < cost * quantity for key, cost in preferred.items()):
                unknown.update(options.difference(observed))
                if not unknown and len(TERMINAL_RECIPES[item].products) > 1:
                    unknown = _mill_materials(item, quantity, available, buildings).difference(observed)
            pending.update(unknown)
            return not unknown

        # Each provisional pass discovers at least one previously unknown key.
        # No jobs leave this function until all visited branches have counts.
        while True:
            plan = _plan_items(rows, free, extra=not board, kiln=kiln, buildings=buildings, inspect=inspect)
            if not pending:
                return plan
            read(pending)
            pending.clear()

    plan = candidate(requests)
    if not plan.missing:
        return requests, plan, observed
    if board:
        accepted, plan = _select_orders(requests, candidate)
        return accepted, plan, observed

    # Re-plan from the original reads so a blocked request can't consume
    # another's materials, and fixed costs still precede flexible ones.
    missing = plan.missing
    accepted: list[Order] = []
    plan = Plan()
    for request in sorted(requests, key=lambda o: o.item in FOOD_PRIORITIES):
        part = candidate([*accepted, request])
        if not part.missing:
            accepted.append(request)
            plan = part
    plan.missing = missing
    return accepted, plan, observed
