"""Choose a feasible component order for a verified, currently usable forge recipe."""

from collections import Counter
from itertools import product

from src.data.home_forging import FORGING_RECIPES
from src.data.home_orders import TERMINAL_RECIPES
from src.home.planner import RequestPart


def ordinary_materials(keys):
    return {
        opt.item.item_id
        for key in keys
        for slot in FORGING_RECIPES[key].ingredients
        for opt in slot.options
        if opt.item.item_type == 3
    }


def component_options(request, keys, free_slots, available, incoming):
    """Consider only the next batch. Fixed noncraftable inputs must already be available."""
    for key in keys:
        slots = [s.options for s in FORGING_RECIPES[key].ingredients if s.options[0].item.item_type == 3]
        for quantity in range(min(free_slots, request.remaining), 0, -1):
            choices = []
            for selection in product(*slots):
                costs = Counter()
                for option in selection:
                    costs[option.item.item_id] += option.count * quantity
                held = costs & available
                missing = costs - held
                if not missing:
                    # A fully stocked recipe rejected on the panel cannot be
                    # fixed by issuing extra material orders.
                    return
                if not missing.keys() <= TERMINAL_RECIPES.keys():
                    continue
                needed = missing - incoming
                rows = [RequestPart(item, n, request.id, (1, request.order_index), False) for item, n in needed.items()]
                choices.append((held, missing, rows))
            # If either substitute is already coming, wait for it instead
            # of spending resources on the other recipe.
            yield from sorted(choices, key=lambda c: len(c[2]))
