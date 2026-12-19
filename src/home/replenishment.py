"""Plan one terminal rule from confirmed, unreserved ingredients only."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from itertools import product

from src.data.home_orders import FOOD_PRIORITIES, TERMINAL_RECIPES
from src.home.planner import PARTICLES, Batch, _food_choices

type _Inputs = tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class _Choice:
    inputs: _Inputs  # Recipe order, including repeated sockets, for Workshop.enqueue.
    costs: _Inputs  # A repeated stack must cover all its sockets simultaneously.

    def capacity(self, stock: dict[int, int]) -> int:
        return min(stock[key] // cost for key, cost in self.costs)

    def debit(self, stock: dict[int, int], quantity: int) -> None:
        for key, cost in self.costs:
            stock[key] -= cost * quantity


@cache
def _choices(item: int) -> tuple[_Choice, ...]:
    recipe = TERMINAL_RECIPES[item]
    # The planner already orders exact weighted averages by closeness to
    # the target grade, and unrestricted food by the game's priority.
    grades = _food_choices(item) if len(recipe.products) > 1 else ((),)
    choices = {}
    for row in grades:
        selected = iter(row)
        groups = [(next(selected),) if slot.affects_quality else slot.options for slot in recipe.ingredients]
        for options in product(*groups):
            inputs = tuple((PARTICLES if o.item.item_type == 10 else o.item.item_id, o.count) for o in options)
            costs = Counter()
            for key, cost in inputs:
                costs[key] += cost
            # Particle currencies and permutations of interchangeable herbs
            # have identical costs. Keep one concrete socket assignment.
            total = tuple(sorted(costs.items()))
            choices.setdefault(total, _Choice(inputs, total))
    return tuple(choices.values())


def direct_inputs(item: int) -> set[int]:
    """Return only stacks occurring in a legal direct selection for this key."""
    return {key for choice in _choices(item) for key, _ in choice.costs}


def kiln_materials_cover(item: int, stock: Mapping[int, int], minimum: int) -> bool:
    """Forecast only the fixed inputs. A real start still requires a fresh particle read."""
    (choice,) = _choices(item)
    return all(key == PARTICLES or stock.get(key, 0) >= count * minimum for key, count in choice.costs)


def _greedy(choices, stock, slots, size, limit, priority):
    """Take the largest available batch, or the game's first usable selection."""
    selected = []
    while slots and limit:
        room = min(size, limit)
        chosen = None
        quantity = 0
        for choice in choices:
            count = min(limit, choice.capacity(stock))
            if count > quantity:
                quantity = count
                chosen = choice
                if priority or count >= room:
                    break
        if chosen is None:
            break
        # Book full slots together. Reconsider a partial tail against other
        # ingredients, unless the game dictates the selection order.
        if quantity > size and quantity < limit and not priority:
            quantity -= quantity % size
        selected.append((chosen, quantity))
        chosen.debit(stock, quantity)
        slots -= (quantity + size - 1) // size
        limit = min(limit - quantity, slots * size)
    return selected


def _bound(viable, stock, limit, slots, size):
    """Bound possible servings per socket and pick a scarce combination first."""
    chosen = max(viable, key=viable.__getitem__)
    limit = min(limit, slots * viable[chosen])
    rank = None
    for socket in zip(*(row.inputs for row in viable), strict=True):
        partners = defaultdict(list)
        for option, row in zip(socket, viable, strict=True):
            partners[option].append(row)
        if len(partners) == 1:
            key, cost = socket[0]
            limit = min(limit, stock[key] // cost)
            continue
        capacities = {
            option: min(stock[option[0]] // option[1], sum(viable[row] for row in matches))
            for option, matches in partners.items()
        }
        total = sum(capacities.values())
        # Each socket can use at most one stack per free position.
        full = sum(n // size for n in capacities.values())
        if full < slots:
            tails = sorted((n % size for n in capacities.values()), reverse=True)
            limit = min(limit, full * size + sum(tails[: slots - full]))
        for option, matches in partners.items():
            # To reach the bound we must use this stack if all other
            # stacks in the socket combined cannot supply enough units.
            required = limit - (total - capacities[option])
            if required > 0:
                score = len(matches), sum(viable[row] for row in matches) - required
                if rank is None or score < rank:
                    rank = score
                    chosen = max(matches, key=viable.__getitem__)
    return limit, chosen


def _allocate(choices, stock, slots, size, limit, priority):
    """Try alternative mixes when taking the largest batch strands ingredients."""
    best = _greedy(choices, stock.copy(), slots, size, limit, priority)
    best_count = sum(n for _, n in best)
    # The high/low toggle picks a specific stack even when a different
    # selection could supply a larger batch.
    if priority or best_count == limit or not best or len(choices) == 1 or slots == 1:
        return best
    # Two interchangeable herb sockets draw from the same pool. A leftover
    # fraction of a socket cannot be combined with another stack.
    pools = Counter(frozenset(socket) for socket in zip(*(row.inputs for row in choices), strict=True))
    for options, copies in pools.items():
        limit = min(limit, sum(stock[key] // cost for key, cost in options) // copies)

    path = []
    # Bound work on the caller's thread even for the four-ingredient dishes.
    # Each branch assigns a combination once across all its slots.
    checks = 2048

    def search(rows, free, made, target):
        nonlocal best, best_count, checks
        checks -= 1
        if made > best_count:
            best_count = made
            best = path.copy()
        target = min(target, made + free * size)
        if target <= best_count or not rows:
            return
        viable = {row: min(n, target - made) for row in rows if (n := row.capacity(stock))}
        if not viable:
            return
        if free == 1 or len(viable) == 1:
            chosen = max(viable, key=viable.__getitem__)
            count = viable[chosen]
            if made + count > best_count:
                best_count = made + count
                best = [*path, (chosen, count)]
            return
        bound, chosen = _bound(viable, stock, target - made, free, size)
        target = made + bound
        maximum = min(viable.pop(chosen), bound)
        for count in range(maximum, -1, -1):
            if target <= best_count or not checks:
                return
            used = (count + size - 1) // size
            if count:
                path.append((chosen, count))
                chosen.debit(stock, count)
            search(viable, free - used, made + count, target)
            if count:
                chosen.debit(stock, -count)
                path.pop()

    search(choices, slots, 0, limit)
    return best


def consume_particles(stacks: tuple[int, ...], quantity: int) -> tuple[int, ...]:
    """Debit one slot's particle cost from the stack Workshop will select."""
    if quantity == 0:
        return stacks
    if quantity < 0 or quantity > max(stacks, default=0):
        raise ValueError("One particle stack must cover the entire batch")
    # The picker stops on the first five columns when possible. Within a
    # page max((count, x)) breaks ties in favour of the rightmost column.
    page = stacks[:5] if max(stacks[:5]) >= quantity else stacks
    index = max(range(len(page)), key=lambda i: (page[i], i))
    return (*stacks[:index], stacks[index] - quantity, *stacks[index + 1 :])


def plan_batches(
    item: int,
    available: Mapping[int, int],
    *,
    slots: int,
    limit: int | None = None,
    batch_limit: int | None = None,
    particle_stacks: tuple[int, ...] | None = None,
) -> list[Batch]:
    """Fill up to `slots` free positions. None means no finished-stock target."""
    size = TERMINAL_RECIPES[item].batch_limit
    if size and batch_limit is not None:
        size = min(size, batch_limit)
    if not size or size < 0 or slots <= 0 or (limit is not None and limit <= 0):
        return []
    remaining = slots * size if limit is None else min(limit, slots * size)
    stock = {}
    for key in direct_inputs(item):
        count = available.get(key)
        stock[key] = count if type(count) is int and count > 0 else 0

    if particle_stacks is not None and PARTICLES in stock:
        # Kiln recipes have one fixed input and one interchangeable particle
        # socket. The aggregate budget may already exclude other reservations.
        (choice,) = _choices(item)
        cost = dict(choice.costs)[PARTICLES]
        remaining = min(remaining, choice.capacity(stock))
        batches = []
        for _ in range(slots):
            quantity = min(size, remaining, max(particle_stacks, default=0) // cost)
            if quantity <= 0:
                break
            batches.append(Batch(item, quantity, choice.inputs))
            particle_stacks = consume_particles(particle_stacks, cost * quantity)
            remaining -= quantity
        return batches

    selected = _allocate(_choices(item), stock, slots, size, remaining, item in FOOD_PRIORITIES)
    return [
        Batch(item, min(size, quantity - start), choice.inputs)
        for choice, quantity in selected
        for start in range(0, quantity, size)
    ]
