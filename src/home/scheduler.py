"""Advance one home visit using the current inventory, reservations and timed batches."""

import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from typing import NamedTuple
from uuid import uuid4

from ok import WaitFailedException

from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids
from src.data.page import page_home
from src.home.buildings import BuildingNavigator
from src.home.collection import harvest_production
from src.home.cycle import dependencies, next_round
from src.home.demand import plan_demand
from src.home.dispatch import Dispatch, Fallback, Line, debit, ready_jobs
from src.home.execution import verify_home_session
from src.home.forge import ForgeRunner, ForgeStatus
from src.home.forge_demand import component_options, ordinary_materials
from src.home.inventory import HomeInventory
from src.home.materials import read_recipe_counts
from src.home.planner import PARTICLES, Batch, RequestPart, plan_items
from src.home.production import QUEUE_CAPACITY, ProductionPanel
from src.home.reading import HomeReadError
from src.home.replenishment import direct_inputs
from src.home.stations import Station
from src.home.terminal import LedgerConflictError, RuleResult
from src.home.workshop import Workshop


@dataclass(frozen=True)
class Visit:
    check_at: float = 0
    progressed: bool = False
    blocked: bool = False
    delivery_ready: bool = False
    conflict: bool = False
    frozen: bool = False
    manual_collection: bool = False
    review_orders: int = 0
    waiting_orders: int = 0


class Location(NamedTuple):
    page: int
    target: object
    number: int | None


def _full_stock(counts):
    """Expand only successful scans. A missing panel reading is still unknown."""
    return Counter({**dict.fromkeys(BACKPACK_ITEMS, 0), **counts})


def _ordered_lines(ranked):
    """Only adjacent work with identical inputs and receipt rules may share slots."""
    lines = []
    last_priority = (-1, -1)
    for priority, line in sorted(ranked, key=lambda pair: pair[0]):
        prev = lines[-1] if lines else None
        if (
            prev
            and (last_priority[0] == priority[0] or prev.owners[-1:] == line.owners[:1])
            and prev.item == line.item
            and prev.kiln == line.kiln
            and prev.fallback is line.fallback
            and prev.batch.inputs == line.batch.inputs
            and bool(prev.owners) == bool(line.owners)
        ):
            prev.batch = replace(prev.batch, quantity=prev.batch.quantity + line.batch.quantity)
            prev.owners += tuple(owner for owner in line.owners if owner not in prev.owners)
            prev.delivery_units += line.delivery_units
        else:
            lines.append(line)
        last_priority = priority
    return lines


class TerminalRunner:
    def __init__(self, task, store):
        self.store = store
        self.task = task
        self.nav = BuildingNavigator(task)
        self.locations = defaultdict(list)
        self._indexed = set()
        self._locations_by_station = {}
        self._forget_positions()
        self._begin_round()

    def _begin_round(self):
        """Only persistent receipts, never earlier budget reads, cross a round boundary."""
        self.round_id = uuid4().hex
        self._previous = set()
        self._wait_items = set()
        self._wait_buildings = set()
        self._started = 0
        self._rules_snapshot = ()
        self._bag_enabled = True
        self._spent = set()
        self.issued = set()
        self.particle_stacks: tuple[int, ...] | None = None
        self._observed = Counter()
        self._reserved = Counter()
        self._slot_limits = {}
        self.review_orders = 0

    def _index(self, jobs, *, exhaustive=False):
        needed = {b for job in jobs for b in job.recipe.buildings}
        if self._in_list:
            if needed <= self._indexed and (
                self._all_indexed
                or (not exhaustive and all(any(self.locations.get(b) for b in j.recipe.buildings) for j in jobs))
            ):
                return
            self._close()
            needed.update(self._indexed)
            self.locations.clear()
            self._locations_by_station.clear()
            self._indexed.clear()
            self._all_indexed = False
        previous, self.page = self.page, None
        self.nav.ensure_list()
        # Management can reopen on the previous page. A partial ingredient
        # lookup also needs a verified origin before declaring a type absent.
        self._in_list = True
        self.nav.seek(previous, 0)
        complete = True
        last_page = 0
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
                    self.locations[building].append(Location(page, target, number))
            if not exhaustive and all(any(b in self.locations for b in j.recipe.buildings) for j in jobs):
                complete = page + 1 == self.nav.MAX_SCROLLS
                break
        self.page = last_page
        self._indexed = needed
        self._all_indexed = complete
        if self._all_indexed:
            self._slot_limits.update({b.value: len(self.locations[b]) * QUEUE_CAPACITY for b in needed})
        self.task.log_info(f"Terminal building positions: { {b.value: len(v) for b, v in self.locations.items()} }")

    def _stations(self, buildings):
        """Bind only this pass's visible buildings. Never look up a past queue."""
        result = defaultdict(list)
        for building in buildings:
            for index, location in enumerate(self.locations[building]):
                token = str(location.number) if location.number is not None else f"@{index + 1}"
                key = Station(building, token)
                self._locations_by_station[key] = location
                result[building.value].append(key)
        return result

    def _station(self, station):
        return self._open(station.building, location=self._locations_by_station[station])

    def _index_lines(self, lines):
        jobs = [Batch(line.item, 1, ()) for line in lines]
        self._index(jobs, exhaustive=True)
        return self._stations(dict.fromkeys(b for job in jobs for b in job.recipe.buildings))

    def may_overlap(self, left, right):
        if left == right or left.building != right.building:
            return False
        a, b = self._locations_by_station[left], self._locations_by_station[right]
        return a.page != b.page and (a.number is None or b.number is None)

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

    def recover_frozen_start(self, slot, remaining):
        """Restore the list and re-read only balances that another ready row may use."""
        self._recover_list()
        affected = {key for key, _ in slot.inputs}
        self._spent.update(affected)
        measured = Counter()
        # A click with an uncertain result invalidates the original balance.
        # Verify shared costs on the workshop screen without reopening the bag.
        shared = affected.intersection(set().union(*remaining.values()))
        self._observe_panels((slot.item, *(row.item for row in remaining)), shared, measured)
        # A recipe lookup can re-index the list and clear station bindings
        # without leaving it. Reuse the index when valid, but always rebind.
        stations = self._index_lines(remaining) if remaining else None
        if PARTICLES in affected:
            self.particle_stacks = None
            other = next((row for row, keys in remaining.items() if PARTICLES in keys), None)
            if other and self.locations.get(HomeBuilding.ELEMENTAL_KILN):
                try:
                    measured[PARTICLES] = self._particles(TERMINAL_RECIPES[other.item], math.inf)
                except (HomeReadError, WaitFailedException, TimeoutError) as exc:
                    self.task.log_warning(str(exc))
                    self._recover_list()
        return measured, stations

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

    def _forget_positions(self):
        self.current = None
        self._current_location = None
        self.locations.clear()
        self.page: int | None = None
        self._in_list = False
        self._all_indexed = False
        self._indexed.clear()
        self._locations_by_station.clear()

    def _scan_inventory(self):
        counts = HomeInventory(self.task).scan()
        verify_home_session(self.task)
        return counts

    def refresh(self, *, collected=False, replenish=True, verified_only=False):
        """An explicit inventory refresh runs independently of the production preference."""
        state = self.store.read()
        if state.starting or state.interrupted_forge:
            raise HomeReadError(self.task.tr("请先核对开工结果，再更新库存。"))
        if not collected:
            harvest_production(self.task, self.store, state)
            state = self.store.read()
        counts = self._scan_inventory()
        with self.store.edit(account=state.account) as current:
            if not current.matches_visit(state):
                raise LedgerConflictError("Terminal changed during inventory scan")
            current.snapshot(counts, verified_only=verified_only, reconcile_only=True)
            if replenish:
                current.replenish(set(), check_only=True)
        return current

    def _observe_panels(self, roots, wanted, observed):
        """Read available production-panel values once. Never fall back to the backpack."""
        missing = set(wanted).difference(observed, {PARTICLES})
        if missing:
            observed.update(self._panel_counts(roots, missing))

    def check_rules(self, *, schedule=False, counts=None):
        """Only a production pass creates candidates. A stock inspection is passive."""
        initial = self.store.read()
        enabled = [rule for rule in initial.rules if rule.enabled and not initial.is_frozen(rule.item)]
        counts = Counter(counts)
        if not any(rule.enabled for rule in initial.rules) and not initial.candidates:
            return counts
        targets = [r.item for r in enabled if r.target_stock is not None]
        if targets and not schedule:
            counts = _full_stock(self._scan_inventory())
        elif targets and not self._bag_enabled:
            self._observe_panels(targets, {key for item in targets for key in output_ids(item)}, counts)
        with self.store.edit(account=initial.account) as state:
            if not state.matches_visit(initial):
                raise LedgerConflictError("The replenishment rules changed during inspection")
            state.replenish(self.issued if schedule else set(), counts=counts, check_only=not schedule)
        return counts

    def _panel_counts(self, roots, wanted):
        """Read fixed ingredients and products only where a recipe panel can verify them."""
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
            needed = keys & missing
            if not needed:
                continue
            job = Batch(item, 1, ())
            self._index([job])
            building = next((b for b in job.recipe.buildings if self.locations.get(b)), None)
            if building is None:
                continue
            try:
                worker = self._open(building)
                values = read_recipe_counts(worker.panel, job.recipe, needed)
            except (HomeReadError, WaitFailedException, TimeoutError) as exc:
                # Keep the other readings only after we know where the next input will land.
                self.task.log_warning(str(exc))
                self._recover_list()
                missing.difference_update(needed)
                continue
            found.update(values)
            missing.difference_update(values)
        return found

    def _particles(self, recipe, required):
        self.particle_stacks = None
        if not self.locations.get(HomeBuilding.ELEMENTAL_KILN):
            return 0
        stock = self._open(HomeBuilding.ELEMENTAL_KILN).particle_stock(recipe, required)
        if not isinstance(stock, tuple) or len(stock) != 9 or any(type(n) is not int or n < 0 for n in stock):
            raise HomeReadError("Unverified particle stacks")
        self.particle_stacks = stock
        return sum(stock)

    def _plan(self, orders, *, counts=None, reserved=None, kiln=False, board=False, incoming=None, partial=False):
        if counts is None or PARTICLES not in counts:
            self.particle_stacks = None
        roots = {o.item for o in orders}
        frozen = self.store.read().frozen_outputs

        def read_panel(keys):
            return self._panel_counts(roots, keys)

        def resolve(stock, buildings=None):
            return plan_demand(
                orders,
                None if self._bag_enabled else read_panel,
                stock=stock,
                reserved=reserved,
                kiln=kiln,
                board=board,
                buildings=buildings,
                incoming=incoming,
                partial=partial,
                frozen=frozen,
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
                job = next(j for j in plan.jobs if any(k == PARTICLES for k, _ in j.inputs))
                observed[PARTICLES] = self._particles(job.recipe, plan.used[PARTICLES])
                continue
            return accepted, plan, observed
        raise HomeReadError("Unable to verify available production buildings")

    def _board_stock(self, counts):
        """The first delivery pass can reuse the full inventory taken when accepting its cards."""
        if counts is not None and BACKPACK_ITEMS.keys() <= counts.keys():
            return Counter(counts)
        stock = _full_stock(self._scan_inventory())
        # Unambiguous card readings belong to this same visit. Replace rather
        # than add them, since the same stack is visible in both places.
        for item, amount in (counts or {}).items():
            stock[item] = amount
        return stock

    def fulfil_orders(self, orders, *, kiln, followup=False, counts=None):
        """Plan all outstanding cards against one full scan after the board submissions."""
        state = self.store.read()
        if state.has_unverified_batches:
            raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        orders = list(orders)
        stock = self._board_stock(counts) if orders else Counter()
        accepted, plan, observed = self._plan(
            orders, counts=stock, kiln=kiln, board=True, incoming=self._incoming(state)
        )
        self.review_orders = self._rejected_reviews(state, orders, accepted, plan, observed, kiln)
        self._finish_visit()
        observed.pop(PARTICLES, None)
        if counts is not None:
            for item, value in observed.items():
                counts[item] = value
        with self.store.edit(account=state.account) as current:
            if not current.matches_visit(state):
                raise LedgerConflictError("Terminal changed while checking the board")
            current.order(plan.targets + plan.kept, kiln=kiln, followup=accepted if followup else (), counts=observed)
        return len(accepted)

    def _rule_lines(self, state, observed, results, preceding):
        if PARTICLES not in observed:
            self.particle_stacks = None
        candidates = set(state.candidates)
        current_rules = set(state.rules)
        rules = []
        # The initial inventory check predates this round's starts. A later
        # numeric target can become short when an earlier row uses its stock.
        pending_inputs = {key for line in preceding for key, _ in line.batch.inputs}
        defer_gap = set()
        for rule in self._rules_snapshot:
            key = rule.rule_id
            if not rule.enabled or rule not in current_rules:
                continue
            if state.is_frozen(rule.item):
                results[key] = RuleResult("review", building=rule.building)
                continue
            if rule.target_stock is not None and not pending_inputs.isdisjoint(output_ids(rule.item)):
                defer_gap.add(key)
            if key not in candidates and (
                key in self.issued
                or rule.target_stock is None
                or (key not in defer_gap and self._spent.isdisjoint(output_ids(rule.item)))
            ):
                continue
            rules.append(rule)
            pending_inputs.update(direct_inputs(rule.item))
        if not rules:
            return []
        ingredients = {rule.item: direct_inputs(rule.item) for rule in rules}
        if not self._bag_enabled:
            needed = set().union(*ingredients.values())
            for rule in rules:
                if rule.target_stock is not None:
                    needed.update(output_ids(rule.item))
            self._observe_panels(ingredients, needed, observed)
        # A backpack read can inform the next round. Opening a kiln picker
        # makes sense only for a product that can be started on this visit.
        ready = []
        for rule in rules:
            if self._previous.isdisjoint(output_ids(rule.item)):
                ready.append(rule)
            else:
                results[rule.rule_id] = RuleResult("waiting", building=rule.building, detail="in_flight")
        particle_rule = next((r for r in ready if PARTICLES in ingredients[r.item]), None)
        if PARTICLES not in observed and particle_rule is not None:
            job = Batch(particle_rule.item, 1, ())
            self._index([job])
            if self.locations.get(HomeBuilding.ELEMENTAL_KILN):
                try:
                    observed[PARTICLES] = self._particles(job.recipe, math.inf)
                except (HomeReadError, WaitFailedException, TimeoutError) as exc:
                    self.task.log_warning(str(exc))
                    self._recover_list()
        lines = []
        for rule in ready:
            key = rule.rule_id
            if not ingredients[rule.item] <= observed.keys():
                results[key] = RuleResult("unknown", building=rule.building)
                continue
            if rule.target_stock is not None:
                stock = state.projected_stock(rule.item, observed)
                if stock is None:
                    results[key] = RuleResult("unknown", building=rule.building)
                    continue
                gap = max(0, rule.target_stock - stock)
                if gap < rule.min_order_quantity and key not in defer_gap:
                    results[key] = RuleResult("minimum" if gap else "stock", gap, rule.building)
                    continue
            lines.append(Line(rule.item, rule=rule, building=rule.building))
        extra = {line.rule.rule_id for line in lines if line.rule} - candidates
        if extra:
            candidates.update(extra)
            with self.store.edit(account=state.account) as current:
                if not current.matches_visit(state):
                    raise LedgerConflictError("Terminal changed while checking consumed products")
                current.candidates = [r.rule_id for r in current.rules if r.rule_id in candidates]
            state.candidates = current.candidates
            self.issued.update(extra)
        return lines

    def _dispatch(self, lines, state, observed, reserved, results, *, blocked_buildings=(), rules=False):
        """Share a single live budget, cache and instance index across all material policies."""
        baseline = state
        # A previous round's unfinished product blocks the same output, including
        # a prerequisite or a rule on a different station. It never blocks using
        # units of that material which are already in the backpack.
        eligible = []
        for line in lines:
            if state.is_frozen(line.item):
                for key in line.owners:
                    results[key] = RuleResult("review")
                continue
            if self._previous.isdisjoint(output_ids(line.item)):
                eligible.append(line)
                continue
            self._wait_items.add(line.item)
            for key in line.owners:
                results[key] = RuleResult("waiting")
        lines = eligible
        if lines:
            dispatch = Dispatch(
                self,
                state,
                available=observed - reserved,
                observed=observed,
                stations=self._index_lines(lines),
                blocked=blocked_buildings,
            )
            started = dispatch.run(lines)
            baseline = dispatch.state
            self._started += started
            results.update(dispatch.outcomes)
            # Carry any material protected for a blocked board job into the
            # next segment (a forge request can separate two ordinary groups).
            reserved.update((observed - reserved) - dispatch.stock)
            self.particle_stacks = dispatch.particle_stacks
            for line in lines:
                if line.batch and line.status == "full":
                    self._wait_buildings.update(b.value for b in line.batch.recipe.buildings)
        if results or (rules and state.candidates):
            with self.store.edit(account=state.account) as current:
                if not current.matches_visit(baseline):
                    raise LedgerConflictError("The terminal changed during production")
                current.results.update(results)
                if rules:
                    current.candidates = [key for key in current.candidates if key not in state.candidates]

    @staticmethod
    def _incoming(state):
        amounts = Counter()
        for slot in state.slots:
            if slot.item not in FOOD_PRIORITIES:
                amounts[slot.item] += slot.quantity
        return amounts

    def _rejected_reviews(self, state, orders, accepted, plan, observed, kiln):
        rejected = Counter(orders) - Counter(accepted)
        return self._frozen_cards(state, rejected.elements(), observed, kiln, reserved=plan.kept + plan.used)

    @classmethod
    def _frozen_cards(cls, state, orders, observed, kiln, *, reserved=None):
        """Count only cards that still need a frozen output, including a prerequisite."""
        if not state.frozen:
            return 0
        available = Counter(observed) + cls._incoming(state)
        if reserved:
            available -= reserved
        reviews = 0
        for card in orders:
            # Diagnostic only. Use the same recipe and conversion rules to
            # find what would need crafting if the hold were lifted.
            plan = plan_items([card], available, extra=False, kiln=kiln)
            if any(state.is_frozen(job.item) for job in plan.jobs):
                reviews += 1
            elif not plan.missing:
                available -= plan.kept + plan.used
        return reviews

    def _board_plan(self, state, orders, held, observed):
        """A card may spend its own reservation, never another card's share."""
        future = self._incoming(state)
        accepted, plan, observed = self._plan(
            orders, counts=observed, reserved=held, kiln=state.delivery_kiln, board=True, incoming=future
        )
        for _ in range(len(orders)):
            if not accepted or len(accepted) == len(orders):
                break
            for card in (Counter(orders) - Counter(accepted)).elements():
                surplus = observed[card.item] - plan.kept[card.item] - held[card.item]
                held[card.item] += min(card.quantity, max(0, surplus))
            orders = accepted
            accepted, plan, observed = self._plan(
                orders, counts=observed, reserved=held, kiln=state.delivery_kiln, board=True, incoming=future
            )
        return accepted, plan, observed

    def _fixed_lines(self, rows, observed, reserved, results, incoming, *, fallback=False):
        """Keep shared planning for fixed ingredients. Independently feasible rows get a second chance."""
        try:
            accepted, plan, observed = self._plan(
                rows, counts=observed, reserved=reserved, incoming=incoming, partial=True
            )
        except (HomeReadError, WaitFailedException, TimeoutError) as exc:
            # Do not retry a failed reading separately for each request.
            self.task.log_warning(str(exc))
            if self._in_list:
                self._recover_list()
            for row in rows:
                results[row.request_id] = RuleResult("unknown")
            return [], observed

        selected = {row.priority for row in accepted}
        rejected = []
        for row in rows:
            if row.priority in selected:
                results[row.request_id] = RuleResult("waiting")
            elif plan.unverified and not plan.unverified.isdisjoint(dependencies(row.item)):
                results[row.request_id] = RuleResult("unknown")
            else:
                rejected.append(row)
                results[row.request_id] = RuleResult("materials")
        available = observed - reserved
        ready = ready_jobs(plan.jobs, available)
        # Reserve only the physical remainder for waiting consumers. A future
        # component must never lock units already assigned to a ready job.
        downstream = plan.used.copy()
        on_hand = available.copy()
        for job in ready:
            debit(downstream, job)
            debit(on_hand, job)
        held = downstream & on_hand
        release = None
        if fallback:
            release = Fallback(plan.used & available, held)
        else:
            reserved.update(held)
        lines = []
        for job in ready:
            parent = job.origin
            if parent is None:
                raise ValueError("Missing fixed order origin")
            direct = parent.item == job.item
            owners = (parent.request_id,) if direct else ()
            line = Line(job.item, job, parent.kiln, owners, fallback=release)
            if parent.priority[0] == 0:
                line.delivery_units = job.quantity
            lines.append((parent.priority, line))
        if lines:
            # An earlier request can hold materials in a provisional plan and
            # later fail for lack of slots. Evaluate the rejected row against
            # the same raw reads. Dispatch debits only confirmed starts.
            for row in rejected:
                extra, observed = self._fixed_lines([row], observed, reserved, results, incoming, fallback=True)
                lines.extend(extra)
        return lines, observed

    def _plan_wave(self, state, delivery_kiln, counts, *, conflicts):
        """Plan all independent work first, then visit the buildings in stable group order."""
        occupied, in_flight = conflicts or (set(), set())

        def protected(item):
            return (
                not in_flight.isdisjoint(output_ids(item))
                or (in_flight and not in_flight.isdisjoint(dependencies(item)))
                or all(b.value in occupied for b in TERMINAL_RECIPES[item].buildings)
            )

        observed = Counter(counts)
        results = {}
        lines = []
        blocked = False
        delivery = delivery_kiln is not None
        visit = Visit()
        accepted = []
        if delivery:
            held = Counter()
            cards = []
            for card in state.delivery_orders:
                if protected(card.item):
                    held[card.item] += card.quantity
                    blocked = True
                else:
                    cards.append(card)
            if not cards:
                return Visit(blocked=True, conflict=blocked, waiting_orders=len(state.delivery_orders))
            accepted, plan, observed = self._board_plan(state, cards, held, observed)
            # A feasible card may still be waiting for a free station. Preserve
            # that distinction when a different card needs manual review.
            visit = Visit(
                review_orders=self._rejected_reviews(state, cards, accepted, plan, observed, delivery_kiln),
                waiting_orders=len(state.delivery_orders) - len(cards) + len(accepted),
            )
            if not accepted:
                return replace(visit, blocked=True, conflict=blocked)
            if not plan.jobs:
                ready = all(observed.get(item, 0) >= count for item, count in state.delivery.items())
                return replace(visit, delivery_ready=ready, blocked=not ready)
            reserved = plan.kept + held
            for job in ready_jobs(plan.jobs, observed - reserved):
                owners = tuple(
                    r.id
                    for r in state.pending
                    if r.item == job.item and r.kiln == delivery_kiln and job.item in plan.targets and not r.rule_id
                )
                lines.append(Line(job.item, job, delivery_kiln, owners))
        else:
            reserved = state.delivery.copy()
            # Shared reservations are deducted from this visit's stock.
            shared = {
                r.item
                for r in state.pending
                if r.source != "rule" and r.item in state.delivery and r.kiln == state.delivery_kiln
            }
            if not self._bag_enabled:
                self._observe_panels(shared, shared, observed)
            covered = {}
            rows = []
            for req, share, rest in state.fixed_orders(observed):
                index = req.order_index
                if state.is_frozen(req.item):
                    results[req.id] = RuleResult("review")
                    continue
                if not self._previous.isdisjoint(output_ids(req.item)):
                    results[req.id] = RuleResult("waiting", detail="in_flight")
                    continue
                if protected(req.item):
                    results[req.id] = RuleResult("conflict")
                    blocked = True
                    continue
                if req.item in shared and req.item not in observed:
                    results[req.id] = RuleResult("unknown")
                    continue
                if share:
                    rows.append(RequestPart(req.item, share, req.id, (0, index), req.kiln))
                if rest and req.source == "board" and req.item in shared:
                    covered[req.id] = rest
                elif rest:
                    tier = 2 if req.item in FOOD_PRIORITIES else 1
                    rows.append(RequestPart(req.item, rest, req.id, (tier, index), req.kiln))
            if covered:
                with self.store.edit(account=state.account) as current:
                    if not current.matches_visit(state):
                        raise LedgerConflictError("Terminal changed while checking delivery stock")
                    current.release_covered(covered)
                state = current
            lines, state, observed = self._regular_work(state, rows, results, observed, reserved, occupied=occupied)
            for line in self._rule_lines(state, observed, results, lines):
                if not in_flight.isdisjoint(output_ids(line.item)) or not in_flight.isdisjoint(
                    direct_inputs(line.item)
                ):
                    results[line.rule.rule_id] = RuleResult("conflict")
                    blocked = True
                else:
                    lines.append(line)
        self._dispatch(
            lines,
            state,
            observed,
            reserved,
            results,
            blocked_buildings=occupied,
            rules=not delivery,
        )
        self._observed = observed
        self._reserved = reserved
        if delivery:
            current = self.store.read()
            if current.frozen != state.frozen:
                reviews = self._frozen_cards(current, accepted, observed, delivery_kiln)
                visit = replace(
                    visit, review_orders=visit.review_orders + reviews, waiting_orders=visit.waiting_orders - reviews
                )
        if self._started:
            return replace(visit, progressed=True)
        unresolved = not delivery and any(r.remaining for r in state.equip_requests)
        return replace(visit, blocked=bool(lines or results or blocked or unresolved), conflict=blocked)

    def _prepare_forge(self, req, result, observed, reserved):
        """Only a verified, unlocked recipe lacking ordinary inputs may order components."""
        keys = result.preparable
        wanted = ordinary_materials(keys)
        if not self._bag_enabled:
            self._observe_panels(wanted, wanted, observed)
        if not wanted <= observed.keys():
            return
        state = self.store.read()
        incoming = self._incoming(state)
        # Only future units left after earlier orders are available to the
        # forge. A card with 89 in the bag and 1 on the way already owns 90.
        free_incoming = incoming - (reserved - observed)
        for held, missing, rows in component_options(req, keys, result.free_slots, observed - reserved, free_incoming):
            if not rows:
                self._wait_items.update(missing)
                reserved.update(held + missing)
                return
            if any(not self._previous.isdisjoint(output_ids(row.item)) for row in rows):
                self._wait_items.update(missing)
                continue
            try:
                accepted, plan, measured = self._plan(
                    rows, counts=observed, reserved=reserved + held, incoming=incoming
                )
            except (HomeReadError, WaitFailedException, TimeoutError) as exc:
                self.task.log_warning(str(exc))
                self._recover_list()
                continue
            # The plan returns all known counts, including reads from before
            # this recipe. Counter.update would add those quantities twice.
            observed.clear()
            observed.update(measured)
            if len(accepted) != len(rows):
                continue
            reserve = reserved + held
            ready = ready_jobs(plan.jobs, observed - reserve)
            downstream = plan.used.copy()
            physical = observed - reserve
            for job in ready:
                debit(downstream, job)
                debit(physical, job)
            reserved.update(held + missing)
            reserved.update(downstream & physical)
            self._wait_items.update(missing)
            self._wait_items.update(job.item for job in plan.jobs)
            # A component never owns the parent equipment's attempt receipt.
            lines = [Line(job.item, job) for job in ready]
            self._dispatch(lines, state, observed, reserved, {})
            return

    def _forge_order(self, req, observed, reserved):
        if req.in_flight or not req.remaining:
            return
        self._finish_visit()
        # One preview can use less than the available slots if a selected
        # ingredient runs out. Only a confirmed start permits another batch.
        for _ in range(QUEUE_CAPACITY):
            result = self._forge_once(req, observed, reserved)
            if not result or result.started >= min(req.remaining, result.free_slots):
                return
            req = next(row for row in self.store.read().equip_requests if row.id == req.id)

    def _forge_once(self, req, observed, reserved):
        state = self.store.read()
        if state.interrupted_forge:
            return
        if req not in state.equip_requests:
            raise LedgerConflictError("Equipment request changed before production")
        intent = None
        confirmed = 0
        preview_seconds = None

        def reserve(recipe, count, duration):
            nonlocal intent, preview_seconds
            preview_seconds = duration
            verify_home_session(self.task)
            with self.store.edit(account=state.account) as current:
                if not current.matches_visit(state):
                    raise LedgerConflictError("Equipment request changed before Start")
                intent = current.reserve_equipment_start(
                    req.item, count, recipe=recipe, duration=duration, round_id=self.round_id, request_id=req.id
                )

        def confirm(count):
            nonlocal confirmed
            if not intent or confirmed:
                raise LedgerConflictError("Forge start without a unique reserved batch")
            verify_home_session(self.task)
            with self.store.edit(account=state.account) as current:
                current.confirm_equipment_start(intent, count)
            confirmed = count
            entry = next(row for row in current.equip_requests if row.id == req.id)
            self.task.log_info(
                f"Forge {req.item} × {count}: OCR {preview_seconds}s, "
                f"estimated completion {datetime.fromtimestamp(entry.finish_at):%Y-%m-%d %H:%M:%S}"
            )

        result = ForgeRunner(self.task, reserved=reserved, stock=observed if self._bag_enabled else None).start_once(
            EQUIPMENT_TARGETS_BY_ID[req.item], req.remaining, before_start=reserve, on_started=confirm
        )
        if result.started != confirmed:
            raise LedgerConflictError("Forge start does not match its receipt")
        if result.status is ForgeStatus.UNCONFIRMED and intent:
            # ForgeRunner has returned to Home. Remove possibly spent stacks
            # from the plan so another request must obtain a fresh reading.
            verify_home_session(self.task)
            with self.store.edit(account=state.account) as current:
                current.freeze_equipment_start(intent)
            entry = next(row for row in current.equip_requests if row.id == req.id)
            affected = ordinary_materials((entry.recipe,)) | {PARTICLES}
            for key in affected:
                observed.pop(key, None)
            self._spent.update(affected)
            self.particle_stacks = None
            return
        if result.status is ForgeStatus.UNCONFIRMED or (intent and not result.started):
            raise HomeReadError(self.task.tr("批次待核对"))
        if result.started:
            self._started += 1
            self._spent.update(result.consumed)
            for key, cost in result.consumed.items():
                if key in observed:
                    observed[key] = max(0, observed[key] - cost)
            # The forge spends a specific currency. A later kiln must read
            # the nine live stacks again instead of reusing the former total.
            observed.pop(PARTICLES, None)
            self.particle_stacks = None
            return result
        if req.in_flight:
            # A failed follow-up preview does not replace an earlier receipt.
            return
        with self.store.edit(account=state.account) as current:
            if not current.matches_visit(state):
                raise LedgerConflictError("Forge request changed during preflight")
            entry = next(row for row in current.equip_requests if row.id == req.id)
            entry.status = result.status.value
        if result.preparable:
            self._prepare_forge(req, result, observed, reserved)

    def _regular_work(self, state, rows, results, observed, reserved, *, occupied):
        """Interleave equipment with groups of ordinary orders in registration order."""
        equipment = sorted(
            (r for r in state.equip_requests if r.remaining and not r.in_flight and not r.needs_review),
            key=lambda r: r.order_index,
        )
        rows.sort(key=lambda row: row.priority)
        for request in equipment:
            split = next((i for i, row in enumerate(rows) if row.priority > (1, request.order_index)), len(rows))
            if split:
                ranked, observed = self._fixed_lines(rows[:split], observed, reserved, results, self._incoming(state))
                self._dispatch(
                    _ordered_lines(ranked),
                    state,
                    observed,
                    reserved,
                    results,
                    blocked_buildings=occupied,
                )
                results.clear()
                rows = rows[split:]
            self._forge_order(request, observed, reserved)
            state = self.store.read()
        if not rows:
            return [], state, observed
        ranked, observed = self._fixed_lines(rows, observed, reserved, results, self._incoming(state))
        return _ordered_lines(ranked), state, observed

    def replenish_once(self):
        """One terminal member, shared by the button, cycle preset and queue."""
        return self.advance()

    def advance(self, *, delivery_kiln=None, counts=None, conflicts=None, harvested=False):
        """One bounded pass. Only an outer preset or standalone order may use check_at."""
        self._begin_round()
        state = self.store.read()
        if (state.uncertain and not state.starting) or (state.running and not state.slots):
            raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        self._rules_snapshot = tuple(state.rules)
        board_only = delivery_kiln is not None
        self._bag_enabled = board_only or state.prepare_inventory
        try:
            if state.starting:
                raise HomeReadError(self.task.tr("请先核对开工结果，再更新库存。"))
            collected = False
            if not harvested and state.has_production_work and not state.interrupted_forge and self._bag_enabled:
                collected = harvest_production(self.task, self.store, state)
                counts = None if board_only else _full_stock(self.refresh(collected=True, replenish=False).stock)
            if board_only:
                if state.delivery_orders:
                    counts = self._board_stock(counts)
            else:
                counts = self.check_rules(schedule=True, counts=counts)
            state = self.store.read()
            self._previous = {i for slot in state.slots for i in output_ids(slot.item)}
            visit = self._plan_wave(state, delivery_kiln, counts, conflicts=conflicts)
            self._finish_visit()
            current = self.store.read()
            check_at = next_round(
                current,
                time.time(),
                board_only=board_only,
                observed=self._observed,
                reserved=self._reserved,
                slot_limits=self._slot_limits,
                stacks=self.particle_stacks,
                wait_items=self._wait_items,
                wait_buildings=self._wait_buildings,
            )
            return replace(
                visit,
                check_at=check_at if self._bag_enabled else 0,
                progressed=bool(self._started or collected or visit.progressed),
                conflict=visit.conflict or (not board_only and current.interrupted_forge),
                frozen=current.has_frozen,
                manual_collection=bool(check_at and not self._bag_enabled),
            )
        finally:
            self._rules_snapshot = ()
            self._forget_positions()
