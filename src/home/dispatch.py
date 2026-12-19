"""Bounded terminal production. A visit owns its slot cache and its material budget."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
from datetime import datetime

from ok import WaitFailedException

from src.data.home_orders import FOOD_PRIORITIES, output_ids
from src.home.execution import POST_START_ERRORS, verify_home_session
from src.home.grouping import compatible_buildings, group_by_building
from src.home.planner import PARTICLES, Batch
from src.home.production import QUEUE_CAPACITY, BatchUnconfirmed, InsufficientMaterials, RecipeNotFoundError
from src.home.reading import HomeReadError
from src.home.replenishment import consume_particles, direct_inputs, plan_batches
from src.home.stations import Station
from src.home.terminal import LedgerConflictError, Rule, RuleResult


@dataclass
class Fallback:
    """An otherwise rejected request can run if earlier jobs released its materials."""

    needed: Counter[int]
    downstream: Counter[int]
    granted: bool | None = None


@dataclass(eq=False)
class Line:
    """One ready job from a fixed request, or one ordered replenishment rule."""

    item: int
    batch: Batch | None = None
    kiln: bool = False
    owners: tuple[str, ...] = ()
    rule: Rule | None = None
    building: str = ""
    placed: int = 0
    status: str = ""
    actual_building: str = ""
    preview_limit: int | None = None
    failure: str = ""
    delivery_units: int = 0
    fallback: Fallback | None = None

    @property
    def maximum(self):
        return self.rule is not None and self.rule.target_stock is None

    @property
    def minimum(self):
        return max(1, self.rule.min_order_quantity - self.placed) if self.rule else 1

    def batches(self, stock, slots, gap=None, particle_stacks=None):
        if not slots:
            return []
        if self.batch is None:
            return plan_batches(
                self.item,
                stock,
                slots=slots,
                limit=gap,
                batch_limit=self.preview_limit,
                particle_stacks=particle_stacks,
            )
        amount = min(self.batch.quantity - self.placed, self.batch.available(stock))
        size = self.batch.recipe.batch_limit
        cost = _particle_cost(self.batch)
        batches = []
        for _ in range(slots):
            count = min(amount, size)
            if cost and particle_stacks is not None:
                count = min(count, max(particle_stacks) // cost)
                particle_stacks = consume_particles(particle_stacks, count * cost)
            if not count:
                break
            batches.append(replace(self.batch, quantity=count))
            amount -= count
        return batches


def _particle_cost(batch):
    return sum(count for key, count in batch.inputs if key == PARTICLES)


def ready_jobs(jobs, available):
    """Use only on-hand ingredients, even if another job is producing the same item."""
    fixed = [job for job in jobs if job.item not in FOOD_PRIORITIES]
    products = {job.item for job in fixed}
    remaining = available.copy()
    ready = []
    for job in fixed:
        available_now = max(0, job.available(remaining))
        can_start = available_now >= job.quantity
        if can_start:
            ready.append(job)
        elif available_now and job.origin is not None:
            ready.append(replace(job, quantity=available_now))
        # A waiting order still owns its existing components. In particular,
        # a later recipe cannot consume the stock set aside for a card.
        if can_start or job.origin is not None:
            debit(remaining, job)
    # Let the game re-evaluate priority after a competing fixed batch or a grade change.
    occupied = products | {key for job in fixed for key, _ in job.inputs}
    for job in jobs:
        if job.item not in FOOD_PRIORITIES:
            continue
        affected = set(output_ids(job.item))
        affected.update(o.item.item_id for s in job.recipe.ingredients if s.affects_quality for o in s.options)
        if occupied.isdisjoint(affected) and job.available(remaining) >= job.quantity:
            ready.append(job)
            debit(remaining, job)
        occupied.update(affected)
    return ready


def debit(stock, job):
    for key, amount in job.inputs:
        stock[key] -= amount * job.quantity


class _UnsafePreview(HomeReadError):
    """No click was made and this slot cannot safely be used for this preview."""


class _CapacityChanged(RuntimeError):
    """The fresh preview lowered a bound. Re-plan before recording or clicking."""


class _Defer(Exception):
    """An earlier row must try this building or spend its promised particle stack first."""

    def __init__(self, owner=None):
        self.owner = owner


class Dispatch:
    def __init__(self, runner, state, *, available, observed, stations, blocked=()):
        self.runner = runner
        self.state = state
        self.account = state.account
        self.stock = Counter(available)
        self.particle_stacks = getattr(runner, "particle_stacks", None)
        self.observed = observed
        self.stations = {b: values for b, values in stations.items() if b not in blocked and values}
        self.used_stations = set()
        self.capacity: dict[Station, int] = {}
        self.unreadable: set[Station] = set()
        self.unavailable: set[tuple[Station, int]] = set()
        self.started = 0
        self.outcomes = {}
        self._held = {}
        self._promised: dict[Line, Counter[Station]] = {}

    def _choices(self, line, preferred):
        types = compatible_buildings(line.item, line.building)
        return [
            station
            for b in sorted(types, key=lambda b: b != preferred)
            for station in self.stations.get(b, ())
            if station not in self.unreadable
            and (station, line.item) not in self.unavailable
            and not any(self.runner.may_overlap(station, other) for other in self.used_stations)
        ]

    def _room(self, station):
        if station not in self.capacity:
            try:
                worker = self.runner._station(station)
                free = worker.free_slots()
                if type(free) is not int or not 0 <= free <= QUEUE_CAPACITY:
                    raise HomeReadError("Unverified slot count")
                self.capacity[station] = free
            except (HomeReadError, WaitFailedException, TimeoutError) as exc:
                self.runner.task.log_warning(str(exc))
                self.unreadable.add(station)
                self.capacity[station] = 0
                self.runner._recover_list()
        return self._free(station)

    def _free(self, station):
        reserved = sum(hold[station] for hold in self._promised.values())
        return max(0, self.capacity.get(station, QUEUE_CAPACITY) - reserved)

    def _gap(self, line):
        if not line.rule or line.maximum:
            return None
        have = self.state.projected_stock(line.item, self.observed)
        if have is None:
            line.status = "unknown"
            return 0
        # A MAX turn has already committed these units to meet its
        # minimum. They cover a compatible target but cannot be consumed.
        outputs = set(output_ids(line.item))
        have += sum(other.minimum for other in self._promised if outputs.issuperset(output_ids(other.item)))
        return max(0, line.rule.target_stock - have)

    def _eligible(self, line, preferred):
        choices = self._choices(line, preferred)
        if not choices:
            line.status = "unavailable"
            return []
        choices = [s for s in choices if self._free(s)]
        if not choices:
            line.status = "full"
        return choices

    def _allocations(self, line, state, quantity):
        if line.rule:
            return None
        allocated = Counter()
        for slot in (*state.slots, *state.pending_starts):
            allocated.update(slot.allocations)
        result = {}
        for request in state.pending:
            if request.id not in line.owners:
                continue
            n = min(quantity, request.remaining - allocated[request.id])
            if n > 0:
                result[request.id] = n
                quantity -= n
                if not quantity:
                    break
        return result

    def _start(self, line, station, batch):
        """Journal the observed preview and bind exactly the selected request owners."""
        building = station.building.value
        rule_id = line.rule.rule_id if line.rule else ""
        intent = None

        def reserve(n, duration):
            nonlocal intent
            if type(worker.idle_slot) is not int or type(n) is not int or not 0 < n <= batch.quantity:
                raise _UnsafePreview("Preview cannot cover this order")
            live_free = QUEUE_CAPACITY - worker.idle_slot
            if not 1 <= live_free <= QUEUE_CAPACITY:
                raise _UnsafePreview("Invalid idle slot")
            if live_free < self.capacity[station]:
                self.capacity[station] = live_free
                raise _CapacityChanged
            if n < batch.quantity and n < line.minimum:
                line.preview_limit = n
                raise _CapacityChanged
            verify_home_session(self.runner.task)
            with self.runner.store.edit(account=self.account) as current:
                if not current.matches_visit(self.state):
                    raise LedgerConflictError("Terminal changed before Start")
                intent = current.reserve_start(
                    line.item,
                    n,
                    building=building,
                    instance=station.instance,
                    index=worker.idle_slot,
                    duration=duration,
                    kiln=line.kiln,
                    rule_id=rule_id,
                    allocations=self._allocations(line, current, n),
                    round_id=self.runner.round_id,
                    inputs=batch.inputs,
                )

        try:
            worker = self.runner._station(station)
            running = worker.enqueue(batch, before_start=reserve)
        except BatchUnconfirmed as exc:
            if intent is None:
                raise
            self._freeze(line, station, intent, exc)
            return False
        except (InsufficientMaterials, HomeReadError, WaitFailedException, TimeoutError) as exc:
            if intent is not None or self.runner.store.read().starting:
                raise
            self.runner.task.log_warning(str(exc))
            if isinstance(exc, InsufficientMaterials):
                line.status = "materials"
            else:
                self.unavailable.add((station, line.item))
                line.status = "unavailable" if isinstance(exc, RecipeNotFoundError) else "unknown"
                self.runner._recover_list()
            return False
        if running is None:
            if intent is not None:
                raise HomeReadError("Unconfirmed production start")
            self.capacity[station] = 0
            line.status = "full"
            return False
        if intent is None or running.batch.item != line.item:
            raise HomeReadError("Production did not return the reserved batch")
        actual = running.batch.quantity
        with self.runner.store.edit(account=self.account) as current:
            if current.starting != intent:
                raise LedgerConflictError("Terminal changed during Start")
            if actual != intent.quantity or running.slot != intent.index:
                raise HomeReadError("Production did not confirm the selected batch")
            current.start_slot(intent)
            current.issued = sorted(self.runner.issued)
            if rule_id:
                current.results[rule_id] = RuleResult("queued", line.placed + actual, building)
        self.state = current
        self.used_stations.add(station)
        self.runner.task.log_info(
            f"Production {building} #{station.instance} {line.item} × {actual}: "
            f"OCR {intent.duration}s, estimated completion {datetime.fromtimestamp(intent.finish_at):%Y-%m-%d %H:%M:%S}"
        )
        self.capacity[station] = min(self.capacity[station] - 1, QUEUE_CAPACITY - running.slot - 1)
        debit(self.stock, running.batch)
        if self.particle_stacks is not None:
            self.particle_stacks = consume_particles(self.particle_stacks, actual * _particle_cost(running.batch))
        # The same stack may be a later row's finished-stock target.
        # Its live count falls now, while the newly queued product is
        # projected through the ledger and is not available as an input.
        debit(self.observed, running.batch)
        self.runner._spent.update(key for key, _ in running.batch.inputs)
        line.placed += actual
        line.actual_building = building
        line.status = "queued"
        line.failure = ""
        self.started += 1
        return True

    def _freeze(self, line, station, intent, error):
        """A click may have spent its inputs. Keep the receipt and re-read shared resources."""
        runner = self.runner
        verify_home_session(runner.task)
        with runner.store.edit(account=self.account) as current:
            current.freeze_start(intent)
        self.state = current
        runner.task.log_warning(f"{intent.item} × {intent.quantity}: {error}")
        line.status = "review"
        self.used_stations.add(station)
        self.capacity.pop(station, None)
        # Do not offer another building for this line. Re-enter a known list
        # before making any unrelated input, even when there is no shared cost.
        try:
            remaining = {row: keys for row, keys in self._remaining.items() if not current.is_frozen(row.item)}
            measured, stations = runner.recover_frozen_start(intent, remaining)
            if stations is not None:
                self.stations = {b: stations[b] for b in self.stations if stations.get(b)}
                self.used_stations.intersection_update(s for values in self.stations.values() for s in values)
                self.capacity.clear()
            self.particle_stacks = runner.particle_stacks
            for key in {key for key, _ in intent.inputs}:
                if key not in measured:
                    # Unknown is not a zero balance. Neither spend it nor
                    # create a stock deficit from a guessed deduction.
                    self.stock.pop(key, None)
                    self.observed.pop(key, None)
                    continue
                decrease = max(0, self.observed[key] - measured[key])
                self.observed[key] = measured[key]
                self.stock[key] = max(0, self.stock[key] - decrease)
            verify_home_session(runner.task)
        except POST_START_ERRORS as exc:
            raise BatchUnconfirmed("Cannot safely leave the unconfirmed production screen") from exc

    def _hold_tail(self, line, placements):
        """Keep enough verified slots and materials for this line's minimum across MAX turns."""
        if not line.rule or line.placed >= line.rule.min_order_quantity:
            return
        remaining = line.minimum
        needed = Counter()
        positions = Counter()
        for station, batch in placements:
            count = min(remaining, batch.quantity)
            debit(needed, replace(batch, quantity=count))
            positions[station] += 1
            remaining -= count
            if not remaining:
                break
        self._held[line] = -needed
        self._promised[line] = positions

    def _try_slot(self, line, preferred, stock, waiting):
        line.status = ""
        gap = self._gap(line)
        if gap is not None and gap < line.minimum:
            if line.status != "unknown":
                line.status = "minimum" if gap else "stock"
            return False
        choices = self._eligible(line, preferred)
        if not choices:
            return False
        if not line.batches(stock, 1, gap, self.particle_stacks):
            line.status = "materials"
            return False

        # Read only as many machines as are needed to prove the whole order.
        # Reuse the actual free counts for every subsequent row and turn.
        opened = []
        for station in choices:
            if station.building.value in waiting:
                # The primary may have filled mid-order. Let the earlier
                # users of this fallback try it before resuming this line.
                raise _Defer
            if not self._room(station):
                continue
            # A partial scroll can show the same card twice. Never pool
            # capacity across pages without evidence of distinct buildings.
            opened = [other for other in opened if not self.runner.may_overlap(station, other)]
            opened.append(station)
            while opened:
                slots = [s for s in opened for _ in range(self._free(s))]
                if not slots:
                    break
                placements = list(zip(slots, line.batches(stock, len(slots), gap, self.particle_stacks), strict=False))
                if not placements:
                    line.status = "unknown"
                    break
                possible = sum(job.quantity for _, job in placements)
                if possible < line.minimum:
                    line.status = "minimum"
                    if line.rule:
                        self.outcomes[line.rule.rule_id] = RuleResult("minimum", possible, preferred, "capacity")
                    break
                target, first = placements[0]
                first = self._particle_batch(line, first, stock, len(slots))
                try:
                    started = self._start(line, target, first)
                except _CapacityChanged:
                    # Only a strictly smaller live quantity or free count can get here.
                    continue
                if started:
                    self._hold_tail(line, placements[1:])
                    return True
                line.failure = line.status
                if line.status in ("materials", "review"):
                    return False
                opened.remove(target)
        if not line.status:
            line.status = "unknown" if any(s in self.unreadable for s in choices) else "full"
        return False

    def _budget(self):
        stock = self.stock.copy()
        for cost in self._held.values():
            stock -= cost
        return stock

    def _particle_batch(self, line, first, stock, slots):
        """Do not let the picker split a stack needed for an earlier MAX minimum."""
        current_stacks = self.particle_stacks
        if current_stacks is None or not self._held or not (cost := _particle_cost(first)):
            return first
        # One kiln has four slots. With room for this batch, at most one
        # other row can have both a confirmed start and a promised tail.
        owner = next((row for row, held in self._held.items() if held[PARTICLES]), None)
        if owner is None:
            return first
        promised = (owner, self._held[owner], self._promised[owner].total(), owner.minimum)

        def fits(count):
            stacks = consume_particles(current_stacks, count * cost)
            tails = [promised]
            if count < line.minimum:
                remaining = stock.copy()
                debit(remaining, replace(first, quantity=count))
                # Numeric rows finish now. MAX rotates behind the owner.
                own = (line, remaining, slots - 1, line.minimum - count)
                tails = [promised, own] if line.maximum else [own, promised]
            for row, budget, free, needed in tails:
                jobs = row.batches(budget, free, needed, stacks)
                if sum(job.quantity for job in jobs) < needed:
                    return False
                for job in jobs:
                    stacks = consume_particles(stacks, _particle_cost(job) * job.quantity)
            return True

        if fits(first.quantity):
            return first
        # A smaller final batch can use a different page. Never shorten
        # an order past its own minimum or borrow another promised slot.
        for count in range(first.quantity - 1, line.minimum - 1, -1):
            if fits(count):
                return replace(first, quantity=count)
        raise _Defer(owner)

    def _place(self, line, preferred, *, rotate, waiting):
        before = line.placed
        if self.state.is_frozen(line.item):
            self._held.pop(line, None)
            self._promised.pop(line, None)
            line.status = "review"
            return False
        # Rejected requests share the initial reads, but must not reserve a
        # single unit until higher-ranked consumers have actually had a turn.
        if fallback := line.fallback:
            if fallback.granted is None:
                fallback.granted = not (fallback.needed - self._budget())
                if fallback.granted:
                    self.stock -= fallback.downstream
            if not fallback.granted:
                line.status = "materials"
                return False
        # One confirmed submission per MAX turn. The number of live slots
        # bounds all turns, including a line spread across several instances.
        for _ in range(max(1, QUEUE_CAPACITY * len(self._choices(line, preferred)))):
            if line.batch and line.placed == line.batch.quantity:
                break
            self._held.pop(line, None)
            self._promised.pop(line, None)
            started = self._try_slot(line, preferred, self._budget(), waiting)
            if not started or rotate:
                break
        if not line.status:
            line.status = "unavailable"
        return line.placed != before

    def _report(self, line, preferred):
        building = line.actual_building or preferred
        if line.status == "review":
            # A frozen prerequisite has no direct owner. Its parent still
            # waits for materials and has no click of its own to review.
            keys = (line.rule.rule_id,) if line.rule else line.owners
            for key in keys:
                self.outcomes[key] = RuleResult("review", line.placed, building)
            return
        reason = line.status if line.status in ("unknown", "unavailable") else line.failure
        if line.rule:
            key = line.rule.rule_id
            if line.placed:
                # Reaching the stock target or filling the available slots
                # normally ends a successful order. Keep actual preview
                # failures and a broken minimum visible alongside the count.
                if line.status != "queued" and line.placed < line.rule.min_order_quantity:
                    reason = line.status
                self.outcomes[key] = RuleResult("queued", line.placed, building, reason)
            elif line.status != "minimum" or key not in self.outcomes:
                quantity = self._gap(line) if line.status == "minimum" else line.placed
                self.outcomes[key] = RuleResult(line.status, quantity or 0, building)
            return
        if line.fallback and not line.fallback.granted and line.batch and line.batch.origin and not line.owners:
            self.outcomes.setdefault(line.batch.origin.request_id, RuleResult("materials"))
        if line.batch and line.delivery_units > line.placed and not line.fallback:
            # A full station delays the card but does not release its inputs
            # to an unrelated recipe. Leave the actual inventory untouched.
            cost = Counter()
            debit(cost, replace(line.batch, quantity=line.delivery_units - line.placed))
            self.stock -= -cost
        if line.status == "full" and line.batch and line.batch.origin:
            # A tracked slot can free a station during queue follow-up. A
            # prerequisite has no direct receipt, so remember its own building.
            choices = compatible_buildings(line.item, line.building)
            occupied = next((s.building for s in self.state.slots if s.building in choices), None)
            if occupied:
                building = occupied
                if not line.owners:
                    self.outcomes[line.batch.origin.request_id] = RuleResult(
                        "waiting", building=building, detail="full"
                    )
        for request in self.state.pending:
            if request.id not in line.owners:
                continue
            # A request can span multiple lines. Use its actual receipts,
            # including the earlier portion if a later line was blocked.
            result = self.state.queued_result(request)
            if result is None:
                result = RuleResult("waiting" if line.status == "queued" else line.status, building=building)
            elif result.quantity < request.remaining:
                result.detail = reason
            self.outcomes[request.id] = result

    def run(self, lines):
        groups = group_by_building(
            lines, item=lambda line: line.item, preferred=lambda line: line.building, available=self.stations.keys()
        )
        primary = {line: building for building, group in groups for line in group}
        rotating = {building for building, group in groups if sum(line.maximum for line in group) >= 2}
        keys = {}
        for line in lines:
            inputs = {key for key, _ in line.batch.inputs} if line.batch else direct_inputs(line.item)
            if line.fallback:
                inputs.update(line.fallback.needed)
            keys[line] = inputs.union(output_ids(line.item))
        self._remaining = keys.copy()

        # Pull independent rows forward to stay in the current building.
        # A competing row waits in its original position, so both released
        # materials and target gaps go to the next real claimant immediately.
        # Only an already started MAX minimum needs a cross-turn hold.
        again = defaultdict(list)
        rank = {line: index for index, line in enumerate(lines)}
        pending = deque(lines)
        resume = None
        while pending:
            preferred = resume or primary[pending[0]]
            resume = None
            skipped = []
            materials = set()
            waiting = set()
            while pending:
                line = pending[0]
                if primary[line] != preferred:
                    skipped.append(pending.popleft())
                    materials.update(keys[line])
                    waiting.update(compatible_buildings(line.item, line.building))
                    continue
                if not materials.isdisjoint(keys[line]):
                    break
                self.runner.task.executor.check_enabled()
                rotate = preferred in rotating and line.maximum
                try:
                    placed = self._place(line, preferred, rotate=rotate, waiting=waiting)
                except _Defer as defer:
                    if owner := defer.owner:
                        turns = again[preferred] if owner in again[preferred] else pending
                        turns.remove(owner)
                        pending.appendleft(owner)
                    break
                pending.popleft()
                if placed and rotate:
                    again[preferred].append(line)
                else:
                    self._remaining.pop(line, None)
                self._report(line, preferred)
            else:
                # Another turn requires an actual submission. A split
                # group finishes its first pass before any MAX repeats.
                if turns := again.pop(preferred, []):
                    # Stay here even after the first MAX is exhausted, but
                    # keep earlier rows in front of any fallback on this turn.
                    resume = preferred
                    skipped.extend(turns)
                    skipped.sort(key=rank.__getitem__)
            pending.extendleft(reversed(skipped))
        return self.started
