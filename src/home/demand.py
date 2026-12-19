"""Plan from a full inventory or, with automatic inventory disabled, from recipe panels."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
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
    read_panel: Callable[[set[int]], Mapping[int, int]] | None = None,
    *,
    stock: Mapping[int, int] | None = None,
    reserved: Mapping[int, int] | None = None,
    incoming: Mapping[int, int] | None = None,
    kiln: bool = False,
    buildings: set[HomeBuilding] | None = None,
    board: bool = False,
    partial: bool = False,
    frozen: frozenset[int] | set[int] = frozenset(),
) -> tuple[list[Order], Plan, Counter[int]]:
    """Return accepted requests, jobs and raw counts before subtracting reservations.

    Full scans supply zeroes for absent items. Panel-only visits can leave
    quantities unknown. Particles are confirmed separately at the kiln.
    Confirmed incoming components can satisfy a future step, but are never
    returned as observed stock or made available to a start on this visit.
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
    future = incoming or {}
    for counts in (observed, protected, future):
        for key, value in counts.items():
            if (
                type(key) is not int
                or (key != PARTICLES and key not in BACKPACK_ITEMS)
                or type(value) is not int
                or value < 0
            ):
                raise HomeReadError(f"Invalid home count for {key}")

    def available(key, count):
        return max(0, count + future.get(key, 0) - protected.get(key, 0))

    free = Counter({k: available(k, v) for k, v in observed.items()})
    unverified: set[int] = set()
    complete = BACKPACK_ITEMS.keys() <= observed.keys()

    def read(keys: set[int], *, replan=False) -> None:
        if not keys:
            return
        if not keys <= BACKPACK_ITEMS.keys():
            raise HomeReadError("Unconfirmed production materials")
        result = read_panel(keys.copy()) if read_panel is not None else {}
        if not isinstance(result, Mapping):
            raise HomeReadError("Expected confirmed recipe panel counts")
        if partial and not board and replan:
            # Never retry an unreadable balance by recipe. Only requests still
            # depending on it are blocked after planning with the known values.
            unverified.update(keys.difference(result))
            keys = keys.intersection(result)
        elif replan and (verified := keys.intersection(result)):
            keys = verified
        for key in keys:
            value = result.get(key)
            if type(value) is not int or value < 0:
                raise HomeReadError(f"Unconfirmed material count for {key}")
            observed[key] = value
            free[key] = available(key, value)

    if board:
        read({o.item for o in requests} - observed.keys())

    def candidate(rows: list[Order]) -> Plan:
        if complete:
            return _plan_items(rows, free, extra=not board, kiln=kiln, buildings=buildings, frozen=frozen)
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

        # Each balance is either confirmed or marked unverified once per plan.
        while True:
            plan = _plan_items(
                rows, free, extra=not board, kiln=kiln, buildings=buildings, inspect=inspect, frozen=frozen
            )
            if not pending:
                return plan
            if blocked := pending & unverified:
                plan.unverified = blocked
                return plan
            read(pending, replan=True)
            pending.clear()

    plan = candidate(requests)
    if not plan.missing and not plan.unverified:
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
        if part.missing or part.unverified:
            if not partial or request.quantity == 1:
                continue
            # Fixed requests can span rounds. Never pay for unusable partial
            # ingredients: find a feasible number of whole end products first.
            low, high = 0, request.quantity
            while high - low > 1:
                count = (high + low) // 2
                trial = candidate([*accepted, replace(request, quantity=count)])
                if trial.missing or trial.unverified:
                    high = count
                else:
                    low, part = count, trial
            if not low:
                continue
            request = replace(request, quantity=low)
        accepted.append(request)
        plan = part
    plan.missing = missing
    plan.unverified = unverified
    return accepted, plan, observed
