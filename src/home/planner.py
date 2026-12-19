"""Plan backpack item requests. No screenshots, clocks, or mutable inventory here."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import cache
from itertools import combinations, product

from src.data.home_buildings import HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, ITEM_RECIPES, TERMINAL_RECIPES, output_ids

# The nine currencies are interchangeable and only visible in the kiln picker.
PARTICLES = -1


@dataclass(frozen=True, slots=True)
class Order:
    item: int
    quantity: int


@dataclass(frozen=True, slots=True)
class RequestPart(Order):
    """One registered quantity, possibly just the share needed for delivery."""

    request_id: str
    priority: tuple[int, int]
    kiln: bool


@dataclass(frozen=True, slots=True)
class Batch(Order):
    inputs: tuple[tuple[int, int], ...]
    # Prerequisites inherit their parent's position, but never its collection receipt.
    origin: RequestPart | None = field(default=None, compare=False, repr=False)

    @property
    def recipe(self):
        return TERMINAL_RECIPES[self.item]

    @property
    def seconds(self):
        return self.recipe.seconds * self.quantity

    def available(self, stock):
        costs = Counter()
        for key, count in self.inputs:
            costs[key] += count
        return min([self.quantity, *(stock.get(i, 0) // cost for i, cost in costs.items())])


@dataclass(slots=True)
class Plan:
    used: Counter[int] = field(default_factory=Counter)
    missing: Counter[int] = field(default_factory=Counter)
    jobs: list[Batch] = field(default_factory=list)
    # Existing end products reserved for delivery, never used as ingredients.
    kept: Counter[int] = field(default_factory=Counter)
    targets: Counter[int] = field(default_factory=Counter)
    # A balance invalidated by an uncertain start cannot be treated as a shortage.
    unverified: set[int] = field(default_factory=set)

    @property
    def production(self):
        result = Counter()
        for job in self.jobs:
            result[job.item] += job.quantity
        return result


@cache
def _food_choices(item):
    """A slot selects one stack for the entire batch. Unstarred sides have no weight."""
    recipe = TERMINAL_RECIPES[item]
    priority = FOOD_PRIORITIES.get(item)
    target = None if priority else BACKPACK_ITEMS[item].grade
    groups = [
        tuple(reversed(s.options)) if priority == "high" else s.options for s in recipe.ingredients if s.affects_quality
    ]
    choices = []
    for ingredients in product(*groups):
        if target and sum((o.grade - target) * o.count for o in ingredients):
            continue  # A fractional average can promote the output to another backpack ID.
        choices.append(ingredients)
    if target:
        choices.sort(key=lambda row: sum(abs(o.grade - target) * o.count for o in row))
    return tuple(choices)


@cache
def _mill_input(item):
    recipe = ITEM_RECIPES.get(item)
    if recipe and HomeBuilding.MILL in recipe.buildings:
        grade = BACKPACK_ITEMS[item].grade
        return next(o for o in recipe.ingredients[0].options if o.grade == grade)
    return None


def _constrained_mixture(rows, limits, needed):
    """Choose a row and bound how often it can be used in a complete plan."""
    capacities = [min(limits[o.item.item_id] for o in row) for row in rows]
    chosen, minimum, rank = 0, 0, None
    for slot in zip(*rows, strict=True):
        partners = defaultdict(list)
        for i, option in enumerate(slot):
            partners[option.item.item_id].append(i)
        spare = sum(limits[key] for key in partners) - needed
        if spare < 0:
            return None
        for key, matches in partners.items():
            # Even using every other grade in the slot leaves this many
            # servings that must use this grade. Prefer its scarcest matches.
            required = limits[key] - spare
            if required <= 0:
                continue
            slack = sum(capacities[i] for i in matches) - required
            if slack < 0:
                return None
            if rank is None or (len(matches), slack) < rank:
                rank = len(matches), slack
                chosen = matches[0]
                minimum = max(0, capacities[chosen] - slack)
    return chosen, minimum, capacities[chosen]


def _food_batches(item, quantity, available, buildings):
    """Choose whole batches on a copy. The regular recursion below books the actual costs."""
    choices = _food_choices(item)
    priority = item in FOOD_PRIORITIES
    mill = buildings is None or HomeBuilding.MILL in buildings
    stock = Counter(available)

    def cost(row, runs):
        # A crop can be needed both directly and as flour in the same dish.
        costs = Counter()
        for option in row:
            key = option.item.item_id
            needed = runs * option.count
            if mill and stock[key] < needed and (raw := _mill_input(key)):
                costs[raw.item.item_id] += (needed - stock[key]) * raw.count
                needed = stock[key]
            costs[key] += needed
        return costs

    def fits(row, runs):
        return all(stock[key] >= n for key, n in cost(row, runs).items())

    def servings(option):
        key = option.item.item_id
        raw = _mill_input(key) if mill else None
        extra = stock[raw.item.item_id] // raw.count if raw else 0
        return (stock[key] + extra) // option.count

    def capacity(row, limit):
        limit = min(limit, min(map(servings, row)))
        if fits(row, limit):
            return limit
        # Only a crop shared between slots can reduce this upper bound.
        if limit == 1 or not fits(row, 1):
            return 0
        low, high = 1, limit - 1
        while low < high:
            middle = (low + high + 1) // 2
            if fits(row, middle):
                low = middle
            else:
                high = middle - 1
        return low

    if priority:
        # Consume ready stacks in game order. Don't make more flour of the
        # first grade while another ready stack could supply the next batch.
        batches = []
        while quantity:
            best = None
            selected, limit = choices[0], quantity
            for row in choices:
                short = sum(max(0, n - stock[k]) for k, n in cost(row, 1).items())
                ready = [stock[o.item.item_id] // o.count for o in row]
                rank = short, ready.count(0)
                if best is None or rank < best:
                    best, selected = rank, row
                    limit = min(quantity, min((n for n in ready if n), default=quantity))
                if rank == (0, 0):
                    break
            count = capacity(selected, limit) or quantity
            batches.append((selected, count))
            stock.subtract(cost(selected, count))
            quantity -= count
        return batches

    # Try the same grade first, then mixtures needing the least extra milling.
    # Taking the maximum from one row can strand two complementary mixtures.
    rows = sorted(
        (row for row in choices if fits(row, 1)),
        key=lambda row: (row != choices[0], sum(max(0, o.count - stock[o.item.item_id]) for o in row)),
    )
    batches = []
    remaining = quantity
    for row in rows:
        if runs := capacity(row, remaining):
            batches.append((row, runs))
            remaining -= runs
            if not remaining:
                return batches
            stock.subtract(cost(row, runs))

    # A greedy split failed. If a slot has room for 20 servings and needs
    # all 20, each grade in it must be used. Resolve the grades with the
    # fewest partners first instead of enumerating all distributions.
    stock = Counter(available)
    options = {o.item.item_id: o for row in rows for o in row}

    def allocate(candidates, needed):
        nonlocal checks
        checks -= 1
        limits = {k: min(needed, servings(o)) for k, o in options.items()}
        viable = [row for row in candidates if all(limits[o.item.item_id] for o in row)]
        if not viable or not (bounds := _constrained_mixture(viable, limits, needed)):
            return None
        index, minimum, maximum = bounds
        chosen = viable.pop(index)
        for runs in range(capacity(chosen, maximum), minimum - 1, -1):
            if runs == needed:
                return [(chosen, runs)]
            if not checks or not viable:
                return None
            debit = cost(chosen, runs)
            stock.subtract(debit)
            rest = allocate(viable, needed - runs)
            stock.update(debit)
            if rest:
                return [(chosen, runs), *rest] if runs else rest
        return None

    if len(rows) > 1:
        # Bound backtracking on the GUI thread. If the first search exhausted
        # its budget, reverse tie breaks to explore a different allocation.
        for candidates in (rows, rows[::-1]):
            checks = 2048
            if alternative := allocate(candidates, quantity):
                return alternative
            if checks:
                break
    # Report missing materials at the requested grade. Never lower it.
    return [*batches, (choices[0], remaining)]


def plan_items(orders, stock, *, extra=True, kiln=False, buildings=None, frozen=frozenset()) -> Plan:
    """Reserve shared materials once. Manual requests specify additional units.

    A board order instead requests an absolute quantity including existing stock.
    Priority requests accept any grade from the same recipe.
    """
    return _plan_items(orders, stock, extra=extra, kiln=kiln, buildings=buildings, frozen=frozen)


def _plan_items(orders, stock, *, extra, kiln, buildings, inspect=None, frozen=frozenset()) -> Plan:
    """An optional inspector can defer a recipe until its immediate inputs are known."""
    available = Counter(stock)
    plan = Plan()
    orders = list(orders)
    for order in orders:
        if order.quantity <= 0:
            raise ValueError("Quantity must be positive")
        plan.targets[order.item] += order.quantity
    if not extra:
        plan.kept = available & plan.targets
        plan.targets -= plan.kept
        available -= plan.kept

    batches = Counter()

    def require(item, quantity, parents, origin):
        if parents:
            used = min(available[item], quantity)
            if used:
                available[item] -= used
                plan.used[item] += used
                quantity -= used
        if not quantity:
            return
        recipe = TERMINAL_RECIPES.get(item)
        allow_conversion = origin.kiln if origin is not None else kiln
        if (
            not recipe
            or item in parents
            or (frozen and not frozen.isdisjoint(output_ids(item)))
            or ((parents or not extra) and not allow_conversion and HomeBuilding.ELEMENTAL_KILN in recipe.buildings)
            or (buildings is not None and not any(b in buildings for b in recipe.buildings))
        ):
            plan.missing[item] += quantity
            return
        if inspect is not None and not inspect(item, quantity, available):
            return
        if len(recipe.products) > 1:
            for row, runs in _food_batches(item, quantity, available, buildings):
                selected = iter(row)
                inputs = []
                for slot in recipe.ingredients:
                    option = next(selected) if slot.affects_quality else slot.options[0]
                    key = option.item.item_id
                    require(key, option.count * runs, parents | {item}, origin)
                    inputs.append((key, option.count))
                batches[origin, item, tuple(inputs)] += runs
            return
        inputs = []
        for slot in recipe.ingredients:
            first = slot.options[0]
            if first.item.item_type == 10:
                key, cost = PARTICLES, first.count
                plan.used[key] += cost * quantity
                if key in stock:
                    short = max(0, cost * quantity - available[key])
                    if short:
                        plan.missing[key] += short
                    available[key] = max(0, available[key] - cost * quantity)
            elif slot.material_group:
                # Allocate interchangeable woods and herbs after all fixed costs.
                inputs.append(None)
                continue
            else:
                key, cost = first.item.item_id, first.count
                require(key, cost * quantity, parents | {item}, origin)
            inputs.append((key, cost))
        batches[origin, item, tuple(inputs)] += quantity

    # Only explicit dispatch needs the originating request. Board planning
    # shares a single net target across all cards and their intermediates.
    if extra and all(isinstance(order, RequestPart) for order in orders):
        for order in orders:
            require(order.item, order.quantity, set(), order)
    else:
        for item, quantity in sorted(plan.targets.items(), key=lambda pair: pair[0] in FOOD_PRIORITIES):
            require(item, quantity, set(), None)

    for (origin, item, inputs), quantity in batches.items():
        # Mandatory inputs may have used a stack that previously covered
        # every flexible slot. Discover its alternatives only if needed.
        if inspect is not None and None in inputs and not inspect(item, quantity, available):
            continue
        # Split only at a change of ingredient, never once per unit requested.
        while quantity:
            count = quantity
            chosen = list(inputs)
            costs = Counter()
            missing = Counter()
            for index, slot in enumerate(TERMINAL_RECIPES[item].ingredients):
                if inputs[index] is not None:
                    continue
                option = next(
                    (o for o in slot.options if available[o.item.item_id] - costs[o.item.item_id] >= o.count), None
                )
                if option is None:
                    first = slot.options[0]
                    missing[first.item.item_id] += first.count
                    chosen[index] = (first.item.item_id, first.count)
                    continue
                key = option.item.item_id
                chosen[index] = key, option.count
                costs[key] += option.count
                count = min(count, available[key] // costs[key])
            for key, cost in costs.items():
                available[key] -= count * cost
                plan.used[key] += count * cost
            for key, cost in missing.items():
                plan.missing[key] += count * cost
            plan.jobs.append(Batch(item, count, tuple(chosen), origin))
            quantity -= count
    return plan


def plan_orders(orders, stock, *, kiln=False, buildings=None):
    """Choose the most complete cards (at most 15), retaining board order on ties."""

    def candidate(cards):
        return plan_items(cards, stock, extra=False, kiln=kiln, buildings=buildings)

    return _select_orders(orders, candidate)


def _select_orders(orders, candidate):
    possible = [o for o in orders if o.quantity > 0 and not candidate([o]).missing]
    for size in range(len(possible), 0, -1):
        for group in combinations(possible, size):
            plan = candidate(group)
            if not plan.missing:
                return list(group), plan
    return [], Plan()
