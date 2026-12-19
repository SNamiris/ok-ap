"""Compute when a separate production round can usefully run. Never wait or enter a building."""

from collections import Counter

from src.data.home_orders import FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids
from src.home.forge import ForgeStatus
from src.home.grouping import compatible_buildings
from src.home.planner import PARTICLES
from src.home.production import QUEUE_CAPACITY
from src.home.replenishment import direct_inputs, kiln_materials_cover, plan_batches


def dependencies(item, seen=None):
    """The set of actual intermediate outputs that could unblock this recipe."""
    if item not in TERMINAL_RECIPES:
        return set()
    if seen is None:
        seen = set()
    if item in seen:
        return set()
    seen.add(item)
    found = direct_inputs(item)
    for key in tuple(found):
        if key in TERMINAL_RECIPES:
            found.update(dependencies(key, seen))
    return found


def _rule_dependencies(rule, state, observed, possible, stacks, slot_limits):
    """A full slot is only worth revisiting if the rule can still afford its minimum."""
    result = state.results.get(rule.rule_id)
    if result is None or result.status in ("unavailable", "unknown", "conflict", "review", "stock"):
        return set()
    if result.detail in ("unavailable", "unknown"):
        return set()
    gap = None
    if rule.target_stock is not None:
        have = state.projected_stock(rule.item, observed)
        if have is None or (gap := rule.target_stock - have) < rule.min_order_quantity:
            return set()
    slots = sum(slot_limits.get(b, 0) for b in compatible_buildings(rule.item, rule.building))
    inputs = direct_inputs(rule.item)
    if result.detail == "in_flight" and PARTICLES in inputs and PARTICLES not in observed:
        # No picker visit solely for a timer. The next eligible pass checks
        # all nine stacks and the actual free slots before spending anything.
        if slots * (TERMINAL_RECIPES[rule.item].batch_limit or 0) < rule.min_order_quantity:
            return set()
        return (
            set(output_ids(rule.item)) if kiln_materials_cover(rule.item, possible, rule.min_order_quantity) else set()
        )
    jobs = plan_batches(rule.item, possible, slots=slots, limit=gap, particle_stacks=stacks)
    if sum(job.quantity for job in jobs) < rule.min_order_quantity:
        return set()
    return set(output_ids(rule.item)) | inputs


def next_round(state, now, *, board_only, observed, reserved, slot_limits, stacks, wait_items, wait_buildings):
    """Return the first useful production deadline, ignoring unrelated batches."""
    items = set()
    for key in wait_items:
        items.update(output_ids(key))
    buildings = set(wait_buildings)
    slots = state.slots
    times = []
    if board_only:
        for card in state.delivery_orders:
            items.update(output_ids(card.item))
            items.update(dependencies(card.item))
    else:
        # A new visit can skip every line solely because those outputs are
        # already in production. Estimate capacity from their original starts
        # without reopening the buildings. A fresh index takes precedence.
        limits = dict(slot_limits)
        stations = Counter(b for b, _ in {(s.building, s.instance) for s in slots})
        for building, count in stations.items():
            limits.setdefault(building, count * QUEUE_CAPACITY)
        last_end = {}
        for slot in slots:
            for product in output_ids(slot.item):
                last_end[product] = max(last_end.get(product, 0), slot.finish_at)

        def waits_for_product(item):
            # Another batch of the same product cannot start until its last
            # batch ends. Its consumers can still use earlier partial output.
            end = max(last_end.get(key, 0) for key in output_ids(item))
            if end:
                times.append(end)
            return bool(end)

        for req, _, _ in state.fixed_orders(observed):
            if state.is_frozen(req.item):
                continue
            result = state.results.get(req.id)
            if result and result.status in ("conflict", "review", "unknown", "unavailable"):
                continue
            if not waits_for_product(req.item):
                items.update(dependencies(req.item))
        incoming = Counter()
        for slot in slots:
            if slot.item not in FOOD_PRIORITIES:
                incoming[slot.item] += slot.quantity
        # Forecast only. Actual starts still require a fresh backpack read.
        # Board stock that has not been collected yet is unavailable too.
        possible = observed + incoming - reserved
        for rule in state.rules:
            if not rule.enabled or state.is_frozen(rule.item):
                continue
            relevant = _rule_dependencies(rule, state, observed, possible, stacks, limits)
            if relevant and not waits_for_product(rule.item):
                items.update(relevant)
                buildings.update(compatible_buildings(rule.item, rule.building))
        if not state.interrupted_forge:
            busy = any(r.remaining and r.status == ForgeStatus.BUSY.value for r in state.equip_requests)
            for request in state.equip_requests:
                if not request.needs_review and request.in_flight and request.finish_at and (request.remaining or busy):
                    times.append(request.finish_at)

    for slot in slots:
        if slot.building in buildings or not items.isdisjoint(output_ids(slot.item)):
            times.append(slot.finish_at)
    return max(now + 5, min(times)) if times else 0
