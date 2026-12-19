"""Advance one home visit using the current recipes, reservations and verified slots."""

import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import NamedTuple

from ok import WaitFailedException

from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID
from src.data.home_orders import FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids
from src.data.page import page_home
from src.home.buildings import BuildingNavigator
from src.home.demand import plan_demand
from src.home.forge import ForgeRunner, ForgeRunResult, ForgeStatus
from src.home.harvest import claim_home
from src.home.inventory import HomeInventory
from src.home.materials import read_recipe_counts
from src.home.planner import PARTICLES, Batch, Order
from src.home.production import InsufficientMaterials, ProductionPanel, RecipeNotFoundError
from src.home.reading import HomeReadError
from src.home.terminal import MAX_QUANTITY, EquipRequest, Slot
from src.home.workshop import Running, Workshop


@dataclass(frozen=True)
class Visit:
    check_at: float = 0
    yielded: bool = False
    progressed: bool = False
    blocked: bool = False
    delivery_ready: bool = False
    conflict: bool = False


class Location(NamedTuple):
    page: int
    target: object
    number: int | None


def estimated_check(slots, unlocks=()):
    # Jobs on one building are serial. Buildings work in parallel.
    ends = {}
    for slot in slots:
        batch = Batch(slot.item, slot.quantity, ())
        ends[slot.building] = max(ends.get(slot.building, 0), slot.started) + batch.seconds
    # Only split visits if making a component available unlocks another recipe.
    return min((ends[b] for b in unlocks if b in ends), default=max(ends.values(), default=0))


def _depends_on(item, materials, seen=None):
    """A conservative conflict check only. Actual quantities always come from this visit."""
    if item not in TERMINAL_RECIPES:
        return False
    if seen is None:
        seen = set()
    if item in seen:
        return False
    seen.add(item)
    for slot in TERMINAL_RECIPES[item].ingredients:
        for option in slot.options:
            key = option.item.item_id
            if option.item.item_type == 3 and (key in materials or _depends_on(key, materials, seen)):
                return True
    return False


class TerminalRunner:
    def __init__(self, task, store):
        self.store = store
        self.issued = set()
        self.task = task
        self.nav = BuildingNavigator(task)
        self.locations = defaultdict(list)
        self._forget_positions()

    def _forget_positions(self):
        self.locations.clear()
        self.page: int | None = None
        self.current = None
        self._current_location = None
        self._in_list = False
        self._all_indexed = False

    def _index(self, jobs, *, exhaustive=False):
        needed = {b for job in jobs for b in job.recipe.buildings}
        if self._in_list:
            if not exhaustive and all(any(b in self.locations for b in j.recipe.buildings) for j in jobs):
                return
            self._close()
            self.locations.clear()
            self._all_indexed = False
        previous, self.page = self.page, None
        self.nav.ensure_list()
        self._in_list = True
        self.nav.seek(previous, 0)
        complete = True
        last_page = 0
        locations = defaultdict(list)
        numbers = defaultdict(set)
        for page in range(self.nav.MAX_SCROLLS):
            if page and self.nav.scroll(down=True, numbered=True):
                break
            last_page = page
            frame = self.nav.list_frame()
            for building in needed:
                for number, target in self.nav.numbered_cards(building, frame):
                    if number is not None:
                        if number in numbers[building]:
                            continue
                        numbers[building].add(number)
                    locations[building].append(Location(page, target, number))
            if not exhaustive and all(any(b in locations for b in j.recipe.buildings) for j in jobs):
                complete = page + 1 == self.nav.MAX_SCROLLS
                break
        self.page = last_page
        self.locations = locations
        self._all_indexed = complete
        self.task.log_info(f"Terminal building positions: { {b.value: len(v) for b, v in self.locations.items()} }")

    def _close(self):
        if self.current:
            self.nav.close()
            self.current = None
            self._current_location = None

    def _recover_list(self):
        """Recover the list, never the scroll offset from before a failed input."""
        self.current = None
        self._current_location = None
        self.page = None
        self.nav.ensure_list()
        self.nav.list_frame()
        self._in_list = True

    def _open(self, building, *, location=None):
        location = location if location is not None else self.locations[building][0]
        if self.current and self.current.building == building and self._current_location is location:
            return self.current
        self._close()
        page, target, number = location
        # A numbered search can stop between indexed pages, including on
        # overlapping rows at the bottom. Never infer the viewport from a hit.
        previous, self.page = self.page, None
        if number is None:
            self.nav.seek(previous, page)
            self.nav.open(building, target)
            self.page = page
        else:
            self.nav.open(building, target, number=number)
        self.current = Workshop(ProductionPanel(self.nav, building))
        self._current_location = location
        return self.current

    def _finish_visit(self):
        if not self._in_list:
            return
        try:
            self._close()
            self.nav.leave_list()
            if self.task.ui_ensure(page_home) is False:
                raise HomeReadError("Could not leave production")
        finally:
            self._forget_positions()

    def refresh(self, *, collected=False, replenish=True, verified_only=False):
        """Only an explicit inventory operation is allowed to replace the complete snapshot."""
        account = self.store.read().account
        with self.store.edit(account=account) as state:
            if (
                state.starting
                or state.slots
                or any(
                    r.needs_review or r.in_flight or r.status == ForgeStatus.IN_PROGRESS.value
                    for r in state.equip_requests
                )
            ):
                raise HomeReadError(self.task.tr("请先核对在制工位，再更新库存。"))
            state.stale = True
            self.issued.update(r.item for r in state.pending if r.source == "rule")
        if not collected:
            claim_home(self.task)
        counts = HomeInventory(self.task).scan()
        with self.store.edit(account=account) as state:
            state.snapshot(counts, verified_only=verified_only, reconcile_only=True)
            if replenish:
                state.replenish(self.issued)
        return state

    def check_rules(self):
        """Inspect only enabled idle products. This is not a new inventory baseline."""
        initial = self.store.read()
        busy = {r.item for r in initial.pending} | initial.running.keys() | initial.uncertain.keys()
        items = {
            actual
            for key, rule in initial.rules.items()
            if rule.enabled and key not in busy
            for actual in output_ids(key)
        }
        if not items:
            return
        counts = HomeInventory(self.task).read_counts(items)
        with self.store.edit(account=initial.account) as state:
            if initial.rules != state.rules:
                raise HomeReadError(self.task.tr("运行记录已变化，请重新核对。"))
            state.replenish(self.issued, counts=counts)

    def _read_inputs(self, roots, wanted):
        """Look up single-choice ingredients at their parent recipe before leaving for the bag."""
        missing = set(wanted)
        found = {}
        parents = {}
        seen = set()

        def index(item):
            if item in seen or item not in TERMINAL_RECIPES:
                return
            seen.add(item)
            recipe = TERMINAL_RECIPES[item]
            for slot in recipe.ingredients:
                if len(slot.options) != 1:
                    continue
                option = slot.options[0]
                if option.item.item_type != 3:
                    continue
                key = option.item.item_id
                if key in missing:
                    parents.setdefault(item, set()).add(key)
                index(key)

        for item in roots:
            index(item)
        for key in wanted:
            if key in TERMINAL_RECIPES and len(TERMINAL_RECIPES[key].products) == 1 and key in roots:
                parents.setdefault(key, set()).add(key)
        for item, keys in parents.items():
            if not keys & missing:
                continue
            job = Batch(item, 1, ())
            self._index([job])
            building = next((b for b in job.recipe.buildings if self.locations.get(b)), None)
            if building is not None:
                worker = self._open(building)
                values = read_recipe_counts(worker.panel, job.recipe, keys & missing)
                found.update(values)
                missing.difference_update(values)
        if missing:
            # Navigating away invalidates every building coordinate.
            self._finish_visit()
            found.update(HomeInventory(self.task).read_counts(missing))
        return found

    def _particles(self, plan):
        if HomeBuilding.ELEMENTAL_KILN not in self.locations:
            return 0
        job = next(j for j in plan.jobs if any(k == PARTICLES for k, _ in j.inputs))
        return self._open(HomeBuilding.ELEMENTAL_KILN).particle_stock(job.recipe, plan.used[PARTICLES])

    def _plan(self, orders, *, counts=None, reserved=None, kiln=False, board=False):
        roots = {o.item for o in orders}

        def read(keys):
            return self._read_inputs(roots, keys)

        def resolve(stock, buildings=None):
            return plan_demand(
                orders, read, stock=stock, reserved=reserved, kiln=kiln, board=board, buildings=buildings
            )

        # An initial subset may only need one building type. Unvisited buildings
        # remain candidates if that subset cannot be produced at this home.
        possible = set(HomeBuilding)
        observed = counts
        for _ in range(len(possible) + 2):
            accepted, plan, observed = resolve(observed, possible)
            if not plan.jobs:
                return accepted, plan, observed
            self._index(plan.jobs)
            absent = {
                b
                for job in plan.jobs
                if not any(self.locations.get(k) for k in job.recipe.buildings)
                for b in job.recipe.buildings
            }
            if absent:
                possible.difference_update(absent)
                continue
            if plan.used[PARTICLES] and PARTICLES not in observed:
                observed[PARTICLES] = self._particles(plan)
                continue
            return accepted, plan, observed
        raise HomeReadError("Unable to verify available production buildings")

    def fulfil_orders(self, orders, *, kiln, followup=False, counts=None):
        """Keep confirmed card quantities local to this visit. Never scan the whole backpack."""
        state = self.store.read()
        if state.uncertain or state.running:
            raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        accepted, plan, observed = self._plan(orders, counts=counts, kiln=kiln, board=True)
        self._finish_visit()
        observed.pop(PARTICLES, None)
        if counts is not None:
            for item, value in observed.items():
                counts[item] = value
        with self.store.edit(account=state.account) as current:
            current.order(plan.targets + plan.kept, kiln=kiln, followup=accepted if followup else (), counts=observed)
        return len(accepted)

    def _dispatch(self, jobs, available, *, account, kiln, conflicts=None):
        """Start independent batches that can be covered by the observed, unreserved materials."""
        # Submit the consumer only after verifying collection of its precursor.
        fixed = [j for j in jobs if j.item not in FOOD_PRIORITIES]
        products = {j.item for j in fixed}
        pending = [j for j in fixed if all(key not in products for key, _ in j.inputs)]
        # Native priorities operate on the game's entire stock. Run competing
        # fixed batches first, then replan after collection. Keep the planned
        # order when a priority request spans several ingredient grades.
        occupied = products | {key for job in fixed for key, _ in job.inputs}
        for job in jobs:
            if job.item not in FOOD_PRIORITIES:
                continue
            affected = set(output_ids(job.item))
            affected.update(o.item.item_id for s in job.recipe.ingredients if s.affects_quality for o in s.options)
            if occupied.isdisjoint(affected):
                pending.append(job)
            occupied.update(affected)
        active = defaultdict(list)
        blocked_buildings, blocked_items = conflicts or (set(), set())
        full = set()
        unavailable = set()
        pending = [
            job
            for job in pending
            if blocked_items.isdisjoint(output_ids(job.item)) and not any(key in blocked_items for key, _ in job.inputs)
        ]
        unlocks = set()
        materials = {item for job in jobs for item, _ in job.inputs}

        def skip_location(building):
            # Never change the indexed building for a batch we must still observe.
            if building not in active and len(self.locations[building]) > 1:
                self._close()
                self.locations[building].pop(0)
            else:
                full.add(building)

        for _ in self.task.loop(3600, yield_frame=False):
            choices = [
                (
                    j,
                    [
                        b
                        for b in j.recipe.buildings
                        if self.locations.get(b)
                        and b.value not in blocked_buildings
                        and b not in full
                        and (j.item, b) not in unavailable
                    ],
                )
                for j in pending
                if j.available(available)
            ]
            choices = [(j, bs) for j, bs in choices if bs]
            if not choices:
                if not active and not self._all_indexed and (full or unavailable):
                    # No input was sent. A second instance may be below the visible page.
                    self._index(pending, exhaustive=True)
                    full.clear()
                    unavailable.clear()
                    continue
                return active
            job, buildings = min(choices, key=lambda pair: (len(pair[1]), -pair[0].seconds))
            building = min(buildings, key=lambda b: (len(active.get(b, ())), sum(b in bs for _, bs in choices), b))
            try:
                worker = self._open(building)
            except (WaitFailedException, TimeoutError) as exc:
                # No start has been attempted. Recover before trying another instance.
                self.task.log_warning(str(exc))
                self._recover_list()
                skip_location(building)
                continue

            def reserve(n, worker=worker, building=building, item=job.item):
                if worker.idle_slot is None:
                    raise HomeReadError(self.task.tr("无法读取建筑队列"))
                with self.store.edit(account=account) as state:
                    state.reserve_start(item, n, building=building.value, index=worker.idle_slot, kiln=kiln)

            try:
                running = worker.enqueue(
                    replace(job, quantity=min(MAX_QUANTITY, job.available(available))),
                    before_start=reserve,
                )
            except (RecipeNotFoundError, InsufficientMaterials) as exc:
                # Only pre-click failures are local to this recipe. Anything after the
                # intent was written must be reconciled before another start.
                if self.store.read().starting:
                    raise
                self.task.log_warning(str(exc))
                if isinstance(exc, InsufficientMaterials):
                    pending.remove(job)
                else:
                    unavailable.add((job.item, building))
                continue
            if running is None:
                skip_location(building)
                continue
            count = running.batch.quantity
            if job.item in materials:
                unlocks.add(building.value)
            with self.store.edit(account=account) as state:
                state.start_slot(
                    Slot(building.value, running.slot, job.item, count, time.time(), state.updated), kiln=kiln
                )
                state.next_check = estimated_check(state.slots, unlocks)
                state.issued = sorted(self.issued)
            active[building].append(running)
            for key, cost in job.inputs:
                available[key] -= cost * count
            pending.remove(job)
            if job.quantity > count:
                pending.append(replace(job, quantity=job.quantity - count))
        return active

    def _restore_wave(self, state):
        groups = defaultdict(list)
        now = time.time()
        slots = list(state.slots)
        if state.starting is not None:
            slots.append(state.starting)
        for row in slots:
            batch = Batch(row.item, row.quantity, ())
            groups[HomeBuilding(row.building)].append(
                Running(batch, row.index, self.task.active_time() - max(0, now - row.started))
            )
        self._index([r.batch for group in groups.values() for r in group], exhaustive=True)
        for building, rows in groups.items():
            # The list may reorder while we're away. Even a single candidate
            # must match the original slot, item and count on a fresh frame.
            matches = []
            try:
                for location in self.locations[building]:
                    worker = self._open(building, location=location)
                    if worker.matches_slots(rows):
                        matches.append(location)
                    self._close()
                if len(matches) != 1:
                    self._finish_visit()
                    raise HomeReadError(self.task.tr("请先核对在制工位，再更新库存。"))
            except HomeReadError:
                with self.store.edit(account=state.account) as current:
                    current.mark_review({s.id for s in slots if s.building == building.value})
                raise
            self.locations[building] = matches
        if state.starting is not None:
            with self.store.edit(account=state.account) as current:
                if current.starting != state.starting:
                    raise HomeReadError(self.task.tr("运行记录已变化，请重新核对。"))
                current.start_slot(state.starting)
                current.next_check = estimated_check(current.slots)
        return groups

    def _collect(self, worker, building, rows, account):
        """Persist the intent first: interruption after input must never schedule the batch twice."""
        with self.store.edit(account=account) as state:
            slots = {s.index: s for s in state.slots if s.building == building.value}
            if {r.slot: (r.batch.item, r.batch.quantity) for r in rows} != {
                i: (s.item, s.quantity) for i, s in slots.items()
            }:
                raise HomeReadError(self.task.tr("运行记录已变化，请重新核对。"))
            state.mark_review({s.id for s in slots.values()})
        received = worker.collect_ready(rows)
        if received != {i: s.quantity for i, s in slots.items()}:
            raise HomeReadError(self.task.tr("成品领取未确认"))
        credits = {slots[i].id: n for i, n in received.items()}
        with self.store.edit(account=account) as state:
            if not credits.keys() <= {s.id for s in state.slots}:
                raise HomeReadError(self.task.tr("运行记录已变化，请重新核对。"))
            state.credit_slots(credits)
            state.next_check = estimated_check(state.slots)

    def _wait_for_wave(self, active, check_at, threshold, should_yield, resumed, account):
        # A whole building is collected atomically. An unrelated building may still be busy.
        due = {
            b: self.task.active_time()
            if resumed
            else rows[0].started + max(1, sum(r.batch.seconds for r in rows) * 0.5)
            for b, rows in active.items()
        }
        progressed = False
        for _ in self.task.loop(float("inf"), yield_frame=False):
            if not due:
                break
            self.task.executor.check_enabled()
            if check_at - time.time() > threshold:
                return Visit(check_at, progressed=progressed)
            if should_yield and should_yield():
                return Visit(check_at, yielded=True, progressed=progressed)
            building = min(due, key=due.__getitem__)
            delay = due[building] - self.task.active_time()
            if should_yield and delay > 0.25:
                self.task.sleep(0.25)
                continue
            self.task.sleep(max(0, delay))
            worker = self._open(building)
            # Report the first working slot. A queued tail can stay at 0 for many visits.
            observed = {}
            for running in active[building]:
                remaining = worker.remaining(running)
                observed[running.slot] = running.batch.quantity - remaining
                if not remaining:
                    continue
                now = self.task.active_time()
                made = running.batch.quantity - remaining
                delay = (now - running.started) * remaining / made if made else 15
                due[building] = now + max(1, min(delay, running.batch.seconds))
                if resumed and should_yield:
                    # Schedule a later observation. Check the other due buildings first.
                    with self.store.edit(account=account) as current:
                        for slot in current.slots:
                            if slot.building == building.value and slot.index in observed:
                                slot.observed = max(slot.observed, observed[slot.index])
                    if min(due.values()) > now:
                        next_check = time.time() + max(5, min(due.values()) - now)
                        with self.store.edit(account=account) as current:
                            current.next_check = next_check
                        return Visit(next_check, progressed=progressed)
                break
            else:
                self._collect(worker, building, active[building], account)
                progressed = True
                del due[building]
                if due:
                    check_at = self.store.read().next_check
        return Visit(progressed=progressed)

    def _start_wave(self, state, delivery_kiln, counts=None, *, conflicts=None, unlocked=None):
        """Reserve actual materials once. Only a board run may spend its own reservation."""
        delivery = delivery_kiln is not None
        occupied, in_flight = conflicts or (set(), set())

        def protected(item):
            if not (occupied or in_flight):
                return False
            return (
                not in_flight.isdisjoint(output_ids(item))
                or _depends_on(item, in_flight)
                or all(b.value in occupied for b in TERMINAL_RECIPES[item].buildings)
            )

        blocked = False
        protected_goods = Counter()
        if delivery:
            # Do not let one card borrow already-reserved items from another.
            cards = []
            for card in state.delivery_orders:
                if protected(card.item):
                    protected_goods[card.item] += card.quantity
                    blocked = True
                else:
                    cards.append(card)
            groups = {delivery_kiln: cards}
        else:
            groups = {}
            still_running = {i for item in state.running for i in output_ids(item)}
            for req in state.pending:
                if unlocked is not None and (
                    not _depends_on(req.item, unlocked)
                    or _depends_on(req.item, still_running)
                    or any(slot.allocations.get(req.id) for slot in state.slots)
                ):
                    continue
                if protected(req.item):
                    blocked = True
                    continue
                groups.setdefault(req.kiln, []).append(Order(req.item, req.remaining))
        busy = False
        for kiln, orders in groups.items():
            if not orders:
                continue
            accepted, plan, observed = self._plan(
                orders,
                counts=counts,
                reserved=protected_goods if delivery else state.delivery,
                kiln=kiln,
                board=delivery,
            )
            held = protected_goods.copy()
            if delivery and len(accepted) != len(orders):
                # Another accepted card must not spend the stock held for a temporarily blocked card.
                for _ in range(len(orders)):
                    if not accepted or len(accepted) == len(orders):
                        break
                    for card in (Counter(orders) - Counter(accepted)).elements():
                        surplus = observed[card.item] - plan.kept[card.item] - held[card.item]
                        held[card.item] += min(card.quantity, max(0, surplus))
                    orders = accepted
                    accepted, plan, observed = self._plan(orders, counts=observed, reserved=held, kiln=kiln, board=True)
                if not accepted:
                    return Visit(blocked=True)
            if not plan.jobs:
                if delivery and plan.kept == state.delivery:
                    return Visit(delivery_ready=True)
                continue
            available = observed - (plan.kept + held if delivery else state.delivery)
            active = self._dispatch(plan.jobs, available, account=state.account, kiln=kiln, conflicts=conflicts)
            if active:
                return active
            if occupied or in_flight:
                blocked = True
            else:
                busy = True
        if blocked:
            self.task.log_warning(self.task.tr("生产与家园待办冲突"))
            return Visit(blocked=True, conflict=True)
        if busy:
            self._finish_visit()
            raise HomeReadError(self.task.tr("没有可用的建筑、空位或原料，已保留请求。"))
        if groups:
            self.task.log_warning(self.task.tr("原料不足，已保留请求。"))
        return Visit(blocked=bool(groups))

    def advance(
        self, *, threshold=math.inf, should_yield=None, refresh=False, delivery_kiln=None, counts=None, conflicts=None
    ):
        """Advance one bounded visit. Only an explicit refresh requests a complete inventory."""
        state = self.store.read()
        if refresh:
            state = self.refresh(replenish=delivery_kiln is None)
        if (state.uncertain and not state.starting) or (state.running and not state.slots):
            raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        resumed = bool(state.slots or state.starting)
        if resumed:
            if not state.starting and state.next_check - time.time() > threshold:
                return Visit(state.next_check)
            active = self._restore_wave(state)
        else:
            active = self._start_wave(state, delivery_kiln, counts, conflicts=conflicts)
            if isinstance(active, Visit):
                self._finish_visit()
                return active
        state = self.store.read()
        visit = self._wait_for_wave(active, state.next_check, threshold, should_yield, resumed, state.account)
        if visit.progressed and visit.check_at and not visit.yielded and delivery_kiln is None:
            # A fast component can unlock a consumer before the other buildings finish.
            current = self.store.read()
            collected = state.running - current.running
            if current.slots and collected and not current.delivery_orders and not (should_yield and should_yield()):
                busy_buildings, busy_items = conflicts or (set(), set())
                pending = {i for item in current.running for i in output_ids(item)}
                guarded = (busy_buildings | {s.building for s in current.slots}, busy_items | pending)
                extra = self._start_wave(current, None, conflicts=guarded, unlocked=collected)
                if not isinstance(extra, Visit):
                    visit = replace(visit, check_at=self.store.read().next_check)
        self._finish_visit()
        return visit

    def _forge_one(self, req: EquipRequest, reserved: Counter[int], *, account, single_wave=False) -> ForgeRunResult:
        target = EQUIPMENT_TARGETS_BY_ID[req.item]
        expected = req

        def save(result: ForgeRunResult, *, final: bool = False) -> None:
            nonlocal expected
            with self.store.edit(account=account) as state:
                entry = next((r for r in state.equip_requests if r.item == req.item), None)
                if entry is None or entry != expected or state.delivery != reserved:
                    raise HomeReadError(self.task.tr("运行记录已变化，请重新核对。"))
                # The initial notification precedes claim_home. Even an interrupted
                # forge can change the ordinary backpack and its next delta.
                state.stale = True
                if result.checked:
                    entry.current = state.equip_stock[req.item] = result.current_count
                    entry.checked = True
                if final and result.status is ForgeStatus.COMPLETED:
                    state.remove_equipment_request(req.item)
                    return
                if result.baseline is not None:
                    entry.baseline = result.baseline
                entry.done = min(entry.quantity, max(0, result.done))
                entry.started = req.started + result.started
                entry.in_flight = result.in_flight if not final or result.status is ForgeStatus.UNCONFIRMED else 0
                entry.recipe = result.active_recipe_key or ""
                entry.status = result.status.value
                expected = replace(entry)

        result = None
        try:
            result = ForgeRunner(self.task, reserved=reserved).run(
                target,
                (req.baseline or 0) + req.quantity,
                additional=req.quantity,
                baseline=req.baseline,
                done=req.done,
                previous_count=req.current if req.checked and req.baseline is not None else None,
                on_progress=save,
                single_wave=single_wave,
            )
            save(result, final=True)
            return result
        finally:
            if result is None and expected.status == ForgeStatus.IN_PROGRESS.value:
                with self.store.edit(account=account) as state:
                    for entry in state.equip_requests:
                        if entry == expected:
                            entry.in_flight = 0
                            entry.status = ""
                            break

    def manual_visit(self, checkpoint, *, should_yield=None, conflicts=None):
        """Retain only unfinished targets across visits; never retain a screenshot or a stock forecast."""
        state = self.store.read()
        if any(r.needs_review for r in state.equip_requests):
            raise HomeReadError(self.task.tr("批次待核对"))
        if not checkpoint.get("ordinary_done") and (state.pending or state.running or state.uncertain):
            visit = self.advance(threshold=0, should_yield=should_yield, conflicts=conflicts)
            if visit.check_at or visit.conflict:
                return visit
            state = self.store.read()
            if visit.progressed and state.pending:
                return Visit(check_at=time.time(), progressed=True)
            if visit.blocked:
                checkpoint["materials"] = True
            checkpoint["ordinary_done"] = True
        if state.equip_requests and conflicts and any(conflicts):
            return Visit(blocked=True, conflict=True)
        return self._equipment_visit(checkpoint, single_wave=True)

    def _equipment_visit(self, checkpoint, *, single_wave):
        attempted = checkpoint.setdefault("attempted", [])
        for req in self.store.read().equip_requests:
            if req.item in attempted:
                continue
            self.task.executor.check_enabled()
            state = self.store.read()
            if req not in state.equip_requests:
                continue
            if state.running or state.uncertain or any(r.needs_review for r in state.equip_requests):
                raise HomeReadError(self.task.tr("批次待核对"))
            result = self._forge_one(req, state.delivery, account=state.account, single_wave=single_wave)
            if result.status is ForgeStatus.IN_PROGRESS:
                return Visit(check_at=time.time(), progressed=True)
            if result.status in (ForgeStatus.OUT_OF_MATERIALS, ForgeStatus.RECIPE_LOCKED, ForgeStatus.RECIPE_NOT_FOUND):
                self.task.log_warning(f"{result.equipment.item.name}: {self.task.tr(result.status.value)}")
                checkpoint["materials"] = True
            elif result.status is not ForgeStatus.COMPLETED:
                raise HomeReadError(self.task.tr(result.status.value))
            attempted.append(req.item)
            if single_wave and any(other.item not in attempted for other in state.equip_requests):
                return Visit(check_at=time.time(), progressed=True)
        return Visit(blocked=bool(checkpoint.get("materials")))

    def run(self, *, refresh=False):
        """Synchronous compatibility entry. UI launches go through the finite manual preset."""
        state = self.store.read()
        if any(r.needs_review for r in state.equip_requests):
            raise HomeReadError(self.task.tr("批次待核对"))
        if refresh or state.pending or state.running or state.slots or state.uncertain or state.deliver_after:
            for _ in self.task.loop(float("inf"), yield_frame=False):
                self.task.executor.check_enabled()
                visit = self.advance(refresh=refresh)
                refresh = False
                if not visit.progressed:
                    break
        self._equipment_visit({}, single_wave=False)
