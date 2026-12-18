"""Dispatch independent production batches and reconcile them with a single shared scan."""

import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID
from src.data.home_orders import FOOD_PRIORITIES, output_ids
from src.data.page import page_home
from src.home.buildings import BuildingNavigator
from src.home.forge import ForgeRunner, ForgeRunResult, ForgeStatus
from src.home.harvest import claim_home
from src.home.inventory import HomeInventory
from src.home.planner import PARTICLES, Batch, plan_orders
from src.home.production import ProductionPanel
from src.home.reading import HomeReadError
from src.home.terminal import MAX_QUANTITY, EquipRequest, Slot, terminal_store
from src.home.workshop import Running, Workshop


@dataclass(frozen=True)
class Visit:
    check_at: float = 0
    yielded: bool = False
    progressed: bool = False
    blocked: bool = False


def estimated_check(slots):
    # Jobs on one building are serial. Buildings work in parallel.
    ends = {}
    for slot in slots:
        batch = Batch(slot.item, slot.quantity, ())
        ends[slot.building] = max(ends.get(slot.building, 0), slot.started) + batch.seconds
    return max(ends.values(), default=0)


class TerminalRunner:
    def __init__(self, task, store=terminal_store):
        self.store = store
        self.issued = set()
        self.task = task
        self.nav = BuildingNavigator(task)
        self.locations = defaultdict(list)
        self.page = 0
        self.current = None

    def _index(self, jobs, *, exhaustive=False):
        needed = {b for job in jobs for b in job.recipe.buildings}
        self.nav.ensure_list()
        for page in range(self.nav.MAX_SCROLLS):
            if page and self.nav.scroll(down=True):
                break
            self.page = page
            frame = self.nav.list_frame()
            for building in needed:
                for target in self.nav.cards(building, frame).values():
                    self.locations[building].append((page, target))
            if not exhaustive and all(any(b in self.locations for b in j.recipe.buildings) for j in jobs):
                break
        self.task.log_info(f"Terminal building positions: { {b.value: len(v) for b, v in self.locations.items()} }")

    def _close(self):
        if self.current:
            self.nav.close()
            self.current = None

    def _open(self, building, *, location=None):
        if location is None and self.current and self.current.building == building:
            return self.current
        self._close()
        page, target = location if location is not None else self.locations[building][0]
        self.nav.seek(self.page, page)
        self.page = page
        self.nav.open(building, target)
        self.current = Workshop(ProductionPanel(self.nav, building))
        return self.current

    def _finish_visit(self):
        self._close()
        self.nav.leave_list()
        if self.task.ui_ensure(page_home) is False:
            raise HomeReadError("Could not leave production")
        self.locations.clear()
        self.page = 0

    def refresh(self, *, collected=False, replenish=True, verified_only=False):
        with self.store.edit() as state:
            state.stale = True
            self.issued.update(r.item for r in state.pending if r.source == "rule")
        if not collected:
            claim_home(self.task)
        counts = HomeInventory(self.task).scan()
        with self.store.edit() as state:
            state.snapshot(counts, verified_only=verified_only)
            if replenish:
                state.replenish(self.issued)
        return state

    def _particles(self, plan):
        if HomeBuilding.ELEMENTAL_KILN not in self.locations:
            return 0
        job = next(j for j in plan.jobs if any(k == PARTICLES for k, _ in j.inputs))
        return self._open(HomeBuilding.ELEMENTAL_KILN).particle_stock(job.recipe, plan.used[PARTICLES])

    def fulfil_orders(self, orders, *, kiln, followup=False, replenish=True):
        """The board has already harvested and submitted ready cards. Share its one baseline scan."""
        state = self.refresh(collected=True, replenish=False)
        accepted, plan = plan_orders(orders, state.stock, kiln=kiln)
        if state.uncertain or state.running:
            raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        if plan.jobs:
            self._index(plan.jobs)
            stock = state.stock.copy()
            if plan.used[PARTICLES]:
                stock[PARTICLES] = self._particles(plan)
            if PARTICLES in stock or any(self.locations.keys().isdisjoint(j.recipe.buildings) for j in plan.jobs):
                accepted, plan = plan_orders(orders, stock, kiln=kiln, buildings=self.locations.keys())
            self._finish_visit()
        with self.store.edit() as state:
            state.order(plan.targets + plan.kept, kiln=kiln, followup=accepted if followup else ())
            if replenish:
                state.replenish(self.issued)
        return len(accepted)

    def _reserve_start(self, item, count):
        with self.store.edit() as state:
            state.uncertain[item] += count

    def _dispatch(self, jobs, available):
        """Use only inputs physically present in this snapshot. Fill free slots before scanning again."""
        # Never consume and produce the same item between two scans. Only its
        # net change would be observable, hiding completed batches.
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
        full = set()
        for _ in self.task.loop(3600, yield_frame=False):
            choices = [
                (j, [b for b in j.recipe.buildings if b in self.locations and b not in full])
                for j in pending
                if j.available(available)
            ]
            choices = [(j, bs) for j, bs in choices if bs]
            if not choices:
                return active
            job, buildings = min(choices, key=lambda pair: (len(pair[1]), -pair[0].seconds))
            building = min(buildings, key=lambda b: (len(active.get(b, ())), sum(b in bs for _, bs in choices), b))
            worker = self._open(building)
            running = worker.enqueue(
                replace(job, quantity=min(MAX_QUANTITY, job.available(available))),
                before_start=lambda n, item=job.item: self._reserve_start(item, n),
            )
            if running is None:
                # Never change the indexed building for a batch we must still observe.
                if building not in active and len(self.locations[building]) > 1:
                    self._close()
                    self.locations[building].pop(0)
                else:
                    full.add(building)
                continue
            count = running.batch.quantity
            with self.store.edit() as state:
                state.uncertain -= Counter({job.item: count})
                state.running[job.item] += count
                state.slots.append(Slot(building.value, running.slot, job.item, count, time.time(), state.updated))
                state.next_check = estimated_check(state.slots)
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
        for row in state.slots:
            batch = Batch(row.item, row.quantity, ())
            groups[HomeBuilding(row.building)].append(
                Running(batch, row.index, self.task.active_time() - max(0, now - row.started))
            )
        self._index([r.batch for group in groups.values() for r in group], exhaustive=True)
        for building, rows in groups.items():
            candidates = self.locations[building]
            if len(candidates) > 1:
                # The list may have reordered while away. Only the current visit's
                # detail panels can identify the building holding the entire wave.
                matches = []
                for location in candidates:
                    worker = self._open(building, location=location)
                    try:
                        if worker.matches_slots(rows):
                            matches.append(location)
                    finally:
                        self._close()
                self.locations[building] = matches
            if len(self.locations[building]) != 1:
                self._finish_visit()
                raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        return groups

    def _wait_for_wave(self, active, check_at, threshold, should_yield, resumed):
        # The first slot inspection and the merged inventory scan have different deadlines.
        due = {
            b: self.task.active_time()
            if resumed
            else rows[0].started + max(1, sum(r.batch.seconds for r in rows) * 0.5)
            for b, rows in active.items()
        }
        for _ in self.task.loop(float("inf"), yield_frame=False):
            if not due:
                return None
            self.task.executor.check_enabled()
            if check_at - time.time() > threshold:
                return Visit(check_at)
            if should_yield and should_yield():
                return Visit(check_at, yielded=True)
            building = min(due, key=due.__getitem__)
            delay = due[building] - self.task.active_time()
            if should_yield and delay > 0.25:
                self.task.sleep(0.25)
                continue
            self.task.sleep(max(0, delay))
            worker = self._open(building)
            for running in reversed(active[building]):
                remaining = worker.remaining(running)
                if remaining:
                    now = self.task.active_time()
                    made = running.batch.quantity - remaining
                    delay = (now - running.started) * remaining / made if made else 15
                    due[building] = now + max(1, min(delay, running.batch.seconds))
                    if resumed and should_yield:
                        # A wake checks one wave. It may not monopolize the highest priority.
                        next_check = time.time() + max(5, due[building] - now)
                        with self.store.edit() as state:
                            state.next_check = next_check
                            for slot in state.slots:
                                if slot.building == building.value and slot.index == running.slot:
                                    slot.observed = max(slot.observed, made)
                        return Visit(next_check)
                    break
            else:
                del due[building]
        return None

    def advance(self, *, threshold=math.inf, should_yield=None, refresh=False, delivery_kiln=None):
        """Visit at most one production wave. A later visit rebuilds all UI coordinates."""
        state = self.store.read()
        self.issued.update(state.issued)
        resumed = bool(state.slots and not refresh)
        if state.uncertain and not refresh:
            raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        if resumed:
            if state.next_check - time.time() > threshold:
                return Visit(state.next_check)
            active = self._restore_wave(state)
        else:
            if refresh or not state.updated or state.stale:
                state = self.refresh(replenish=delivery_kiln is None)
            if state.uncertain or state.running:
                raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
            plan = state.schedule(delivery_kiln=delivery_kiln)
            if not plan.jobs or (delivery_kiln is not None and plan.missing):
                blocked = bool(state.pending) if delivery_kiln is None else bool(state.delivery - state.stock)
                if blocked:
                    self.task.log_warning(self.task.tr("原料不足，已保留请求。"))
                return Visit(blocked=blocked)
            self._index(plan.jobs)
            available = state.stock - state.delivery
            if plan.used[PARTICLES]:
                available[PARTICLES] = self._particles(plan)
                plan = state.schedule(available[PARTICLES], delivery_kiln=delivery_kiln)
                if delivery_kiln is not None and plan.missing:
                    self._finish_visit()
                    return Visit(blocked=True)
            active = self._dispatch(plan.jobs, available)
            if not active:
                self._finish_visit()
                raise HomeReadError(self.task.tr("没有可用的建筑、空位或原料，已保留请求。"))
            state = self.store.read()
        pending = self._wait_for_wave(active, state.next_check, threshold, should_yield, resumed)
        self._finish_visit()
        if pending:
            return pending
        state = self.refresh(verified_only=resumed, replenish=delivery_kiln is None)
        if state.uncertain or state.running:
            raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        if not state.pending and state.issued:
            with self.store.edit() as update:
                update.issued.clear()
        return Visit(progressed=True)

    def _forge_one(self, req: EquipRequest, reserved: Counter[int]) -> ForgeRunResult:
        target = EQUIPMENT_TARGETS_BY_ID[req.item]
        expected = req

        def save(result: ForgeRunResult, *, final: bool = False) -> None:
            nonlocal expected
            with self.store.edit() as state:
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
            )
            save(result, final=True)
            return result
        finally:
            if result is None and expected.status == ForgeStatus.IN_PROGRESS.value:
                with self.store.edit() as state:
                    for entry in state.equip_requests:
                        if entry == expected:
                            entry.in_flight = 0
                            entry.status = ""
                            break

    def _run_equipment(self) -> None:
        for req in self.store.read().equip_requests:
            self.task.executor.check_enabled()
            state = self.store.read()
            if req not in state.equip_requests:
                continue
            if any(r.needs_review for r in state.equip_requests):
                raise HomeReadError(self.task.tr("批次待核对"))
            result = self._forge_one(req, state.delivery)
            if result.status is ForgeStatus.COMPLETED:
                continue
            if result.status in (
                ForgeStatus.OUT_OF_MATERIALS,
                ForgeStatus.RECIPE_LOCKED,
                ForgeStatus.RECIPE_NOT_FOUND,
            ):
                self.task.log_warning(f"{result.equipment.item.name}: {self.task.tr(result.status.value)}")
                continue
            raise HomeReadError(self.task.tr(result.status.value))

    def run(self, *, refresh=False):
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
        self._run_equipment()
