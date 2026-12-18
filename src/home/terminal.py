"""Durable terminal ledger. Only a complete backpack scan can change stock or credit a request."""

import json
import math
import os
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QLockFile

from src.core.user_data import HOME_TERMINAL_FILE
from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids, stock_count
from src.home.planner import PARTICLES, Order, Plan, plan_items

MAX_QUANTITY = 99999
MIN_EQUIP_QUANTITY = 1
MAX_EQUIP_QUANTITY = 999
MIN_EQUIP_TARGET = MIN_EQUIP_QUANTITY
MAX_EQUIP_TARGET = MAX_EQUIP_QUANTITY


@dataclass(slots=True)
class Rule:
    threshold: int
    quantity: int
    enabled: bool = True
    kiln: bool = False


@dataclass(slots=True)
class Request:
    item: int
    quantity: int
    source: str
    done: int = 0
    kiln: bool = False

    owner: str = ""

    @property
    def remaining(self):
        return self.quantity - self.done


@dataclass(slots=True)
class EquipRequest:
    item: int
    quantity: int
    done: int = 0
    baseline: int | None = None
    current: int = 0
    checked: bool = False
    started: int = 0
    in_flight: int = 0
    recipe: str = ""
    status: str = ""

    @property
    def remaining(self) -> int:
        return max(0, self.quantity - self.done)

    @property
    def needs_review(self) -> bool:
        return self.status == "批次待核对"


@dataclass(slots=True)
class Slot:
    building: str
    index: int
    item: int
    quantity: int
    started: float
    baseline: float
    observed: int = 0
    id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(slots=True)
class TerminalState:
    updated: float = 0
    stale: bool = False
    stock: Counter[int] = field(default_factory=Counter)
    delta: Counter[int] = field(default_factory=Counter)
    rules: dict[int, Rule] = field(default_factory=dict)
    requests: list[Request] = field(default_factory=list)
    running: Counter[int] = field(default_factory=Counter)
    uncertain: Counter[int] = field(default_factory=Counter)
    delivery: Counter[int] = field(default_factory=Counter)

    slots: list[Slot] = field(default_factory=list)
    next_check: float = 0
    issued: list[int] = field(default_factory=list)
    account: str = ""
    saved_rules: dict[str, dict[int, Rule]] = field(default_factory=dict)
    deliver_after: int = 0
    delivery_orders: list[Order] = field(default_factory=list)
    equip_stock: dict[int, int] = field(default_factory=dict)
    equip_requests: list[EquipRequest] = field(default_factory=list)

    @property
    def unsettled(self):
        return bool(
            self.pending
            or self.running
            or self.slots
            or self.uncertain
            or self.delivery
            or self.delivery_orders
            or self.deliver_after
            or self.equip_requests
        )

    def bind_empty(self, account):
        """Only a pristine ledger may acquire an owner without confirmation."""
        if self != TerminalState() or not account:
            raise ValueError("Home ledger already in use")
        self.account = account

    def rebind(self, account):
        if account == self.account:
            return
        if self.unsettled:
            raise ValueError("Unsettled home requests")
        if self.rules:
            self.saved_rules[self.account] = self.rules
        self.rules = self.saved_rules.pop(account, {})
        self.account = account
        self.updated = 0
        self.stale = True
        self.stock.clear()
        self.delta.clear()
        self.requests.clear()
        self.equip_stock.clear()
        self.equip_requests.clear()
        self.issued.clear()
        self.next_check = 0

    def queue_order(self, member, item, quantity, *, kiln=False):
        if any(r.owner == member for r in self.pending):
            return False
        self.request(item, quantity, "queue", kiln=kiln)
        self.requests[-1].owner = member
        return True

    @property
    def pending(self):
        return [r for r in self.requests if r.remaining]

    def request(self, item, quantity, source="manual", *, kiln=False):
        if (
            item not in TERMINAL_RECIPES
            or (source == "board" and item in FOOD_PRIORITIES)
            or type(quantity) is not int
            or quantity <= 0
        ):
            raise ValueError("Invalid crafting request")
        self.requests.append(Request(item, quantity, source, kiln=kiln))

    def request_equipment(self, item: int, quantity: int) -> None:
        if (
            type(item) is not int
            or item not in EQUIPMENT_TARGETS_BY_ID
            or type(quantity) is not int
            or not (MIN_EQUIP_QUANTITY <= quantity <= MAX_EQUIP_QUANTITY)
        ):
            raise ValueError("Invalid equipment request")
        known = self.equip_stock.get(item)
        for req in self.equip_requests:
            if req.item == item:
                if req.needs_review:
                    raise ValueError("Unconfirmed forge batch")
                req.quantity = quantity
                if req.done >= quantity:
                    req.done = 0
                    req.baseline = None
                req.status = ""
                req.in_flight = 0
                if known is not None:
                    req.current = known
                    req.checked = True
                return
        self.equip_requests.append(
            EquipRequest(
                item=item,
                quantity=quantity,
                baseline=None,
                current=known if known is not None else 0,
                checked=known is not None,
            )
        )

    def remove_equipment_request(self, item: int) -> None:
        self.equip_requests = [r for r in self.equip_requests if r.item != item]

    def snapshot(self, counts, *, verified_only=False):
        if any(k not in BACKPACK_ITEMS or type(v) is not int or v < 0 for k, v in counts.items()):
            raise ValueError("Invalid inventory")
        new = Counter(counts)
        self.delta = Counter()
        if self.updated:
            self.delta.update(new)
            self.delta.subtract(self.stock)
            self.delta = Counter({k: v for k, v in self.delta.items() if v})
        self.stock = new
        self.updated = time.time()
        self.stale = False
        gains = +self.delta
        credits = Counter()
        # A priority batch may arrive in several real stacks. Assign those
        # gains once, before making any remaining gains available to requests.
        for active in (self.running, self.uncertain):
            if verified_only and active is self.uncertain:
                continue
            for key in sorted(active, key=lambda k: k in FOOD_PRIORITIES):
                if verified_only and stock_count(gains, key) != active[key]:
                    continue
                for actual in output_ids(key):
                    received = min(active[key], gains[actual])
                    active[key] -= received
                    gains[actual] -= received
                    credits[key] += received
                if not active[key]:
                    del active[key]
        if not verified_only:
            credits.update(gains)
        # Attribute each unit to at most one request, in confirmation order.
        if not self.running:
            self.slots.clear()
            self.next_check = 0
        elif self.slots:
            # A new inventory baseline invalidates the old slot evidence.
            self.slots.clear()
            self.next_check = 0
        for request in self.requests:
            n = min(request.remaining, credits[request.item])
            request.done += n
            credits[request.item] -= n
        self.requests = self.pending

    def replenish(self, issued: set[int]):
        """Run at most once per item per operation, even across multiple dependency scans."""
        if not self.updated or self.stale:
            return
        busy = {r.item for r in self.pending} | self.running.keys() | self.uncertain.keys()
        for item, rule in self.rules.items():
            if (
                rule.enabled
                and item not in issued
                and item not in busy
                and stock_count(self.stock, item) < rule.threshold
            ):
                self.request(item, rule.quantity, "rule", kiln=rule.kiln)
                issued.add(item)

    def order(self, targets, *, kiln, followup=()):
        """Reserve the board's full demand but issue only the uncovered quantities."""
        if any(key not in BACKPACK_ITEMS for key in targets):
            raise ValueError("Invalid delivery item")
        if self.running or self.uncertain or self.slots:
            raise ValueError("Reconcile active batches before replacing board orders")
        # A successful full scan supersedes the previous board, including an empty scan.
        # Completed amounts are already reflected in stock. Other requests retain FIFO order.
        self.requests = [req for req in self.pending if req.source != "board"]
        self.delivery = Counter(targets)
        self.delivery_orders = list(followup)
        self.deliver_after = len(self.delivery_orders)
        requested = Counter()
        for req in self.pending:
            requested[req.item] += req.remaining
        for key, count in (self.delivery - self.stock - requested).items():
            self.request(key, count, "board", kiln=kiln)

    def confirm_delivery(self, order):
        """Only a counted submission can release one matching card's reservation."""
        self.delivery_orders.remove(order)
        self.deliver_after = 0
        self.delivery -= Counter({order.item: order.quantity})
        self.stale = True

    def schedule(self, particles=None, *, delivery_kiln=None):
        # Only a planning copy is debited. Keep the scanned amounts intact for the next delta.
        available = self.stock - self.delivery
        if particles is not None:
            available[PARTICLES] = particles
        if delivery_kiln is not None:
            # A finite board run may use a matching manual request but must not
            # build unrelated items or exceed the amount still needed for delivery.
            missing = self.delivery - self.stock
            targets = [Order(item, count) for item, count in missing.items()]
            return plan_items(targets, available, kiln=delivery_kiln)
        plan = Plan()
        # Plan whole groups when possible so flexible ingredients never take a
        # mandatory stack. A blocked request must not starve independent work.
        # The per-request fallback must give fixed ingredients the same
        # precedence as the combined plan, even if another request is blocked.
        pending = sorted(self.pending, key=lambda r: r.item in FOOD_PRIORITIES)
        groups = [(r.kiln, [Order(r.item, r.remaining)]) for r in pending]
        if pending and len({r.kiln for r in pending}) == 1:
            combined = plan_items([o for _, orders in groups for o in orders], available, kiln=pending[0].kiln)
            if not combined.missing:
                return combined
        for kiln, orders in groups:
            part = plan_items(orders, available, kiln=kiln)
            plan.targets.update(part.targets)
            plan.missing.update(part.missing)
            if part.missing:
                continue
            plan.used.update(part.used)
            plan.jobs.extend(part.jobs)
            available.subtract(part.used)
            if particles is None:
                available.pop(PARTICLES, None)
        return plan

    def preview(self, item, quantity, *, kiln=False):
        available = self.stock - self.delivery - self.schedule().used
        return plan_items([Order(item, quantity)], available, kiln=kiln)

    def cancel_pending(self):
        self.requests.clear()
        self.equip_requests.clear()
        self.running.clear()
        self.uncertain.clear()
        self.delivery.clear()
        self.delivery_orders.clear()
        self.deliver_after = 0
        self.issued.clear()
        self.slots.clear()
        self.next_check = 0
        self.stale = True


def _counts(values):
    return Counter({int(k): v for k, v in values.items()})


def _valid_amount(n):
    return type(n) is int and 0 < n <= MAX_QUANTITY


class TerminalStore:
    """Short transactions shared between the Qt thread and executor. Never hold a lock during game I/O."""

    def __init__(self, path: Path = HOME_TERMINAL_FILE):
        self.path = path
        self._lock = RLock()

    def read(self) -> TerminalState:
        with self._lock:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return TerminalState()
            if not isinstance(data, dict) or data.get("version") not in (1, 2):
                raise ValueError("Invalid terminal file")
            raw_equip_stock = data.get("equip_stock", {})
            raw_equip_requests = data.get("equip_requests", [])
            if not isinstance(raw_equip_stock, dict) or not isinstance(raw_equip_requests, list):
                raise ValueError("Invalid terminal data")
            try:
                equip_stock = {int(k): v for k, v in raw_equip_stock.items()}
                equip_requests = [EquipRequest(**r) for r in raw_equip_requests if isinstance(r, dict)]
            except (TypeError, ValueError) as error:
                raise ValueError("Invalid terminal data") from error
            if len(equip_requests) != len(raw_equip_requests) or len(equip_stock) != len(raw_equip_stock):
                raise ValueError("Invalid terminal data")
            state = TerminalState(
                updated=data["updated"],
                slots=[Slot(**row) for row in data.get("slots", [])],
                next_check=data.get("next_check", 0),
                issued=data.get("issued", []),
                account=data.get("account", ""),
                saved_rules={
                    owner: {int(key): Rule(**value) for key, value in rules.items()}
                    for owner, rules in data.get("saved_rules", {}).items()
                },
                deliver_after=data.get("deliver_after", 0),
                delivery_orders=[Order(**row) for row in data.get("delivery_orders", [])],
                equip_stock=equip_stock,
                equip_requests=equip_requests,
                stale=data["stale"],
                rules={int(key): Rule(**value) for key, value in data["rules"].items()},
                requests=[Request(**r) for r in data["requests"]],
                **{key: _counts(data[key]) for key in ("stock", "delta", "running", "uncertain", "delivery")},
            )
            try:
                # The GUI formats this value using the local system clock.
                time.localtime(state.updated)
            except (OSError, OverflowError, TypeError, ValueError) as error:
                raise ValueError("Invalid terminal timestamp") from error
            reserved = Counter()
            for order in state.delivery_orders:
                if type(order.item) is not int or order.item not in BACKPACK_ITEMS or not _valid_amount(order.quantity):
                    raise ValueError("Invalid delivery order")
                reserved[order.item] += order.quantity
            if (
                type(state.updated) not in (float, int)
                or state.updated < 0
                or type(state.stale) is not bool
                or type(state.deliver_after) is not int
                or state.deliver_after < 0
                or len(state.delivery_orders) > 15
                or (state.delivery_orders and reserved != state.delivery)
                or ("delivery_orders" in data and state.deliver_after not in (0, len(state.delivery_orders)))
                or not isinstance(state.account, str)
                or state.account in state.saved_rules
                or len({row.id for row in state.slots}) != len(state.slots)
                or any(
                    not isinstance(row.id, str) or not row.id or row.baseline != state.updated for row in state.slots
                )
                or not isinstance(state.issued, list)
                or any(k not in TERMINAL_RECIPES for k in state.issued)
                or type(state.next_check) not in (int, float)
                or not math.isfinite(state.next_check)
                or state.next_check < 0
                or any(
                    row.item not in TERMINAL_RECIPES
                    or not _valid_amount(row.quantity)
                    or type(row.observed) is not int
                    or not 0 <= row.observed <= row.quantity
                    or type(row.index) is not int
                    or not 0 <= row.index < 4
                    or HomeBuilding(row.building) not in TERMINAL_RECIPES[row.item].buildings
                    or not all(
                        type(v) in (float, int) and math.isfinite(v) and v >= 0 for v in (row.started, row.baseline)
                    )
                    for row in state.slots
                )
                or (
                    state.slots
                    and any(
                        sum(s.quantity for s in state.slots if s.item == item) != state.running[item]
                        for item in state.running.keys() | {s.item for s in state.slots}
                    )
                )
                or any(
                    k not in TERMINAL_RECIPES
                    or not _valid_amount(v.threshold)
                    or not _valid_amount(v.quantity)
                    or type(v.enabled) is not bool
                    or type(v.kiln) is not bool
                    for rules in (state.rules, *state.saved_rules.values())
                    for k, v in rules.items()
                )
                or any(
                    r.item not in TERMINAL_RECIPES
                    or (r.source == "board" and r.item in FOOD_PRIORITIES)
                    or type(r.quantity) is not int
                    or type(r.done) is not int
                    or type(r.kiln) is not bool
                    or r.quantity <= 0
                    or not 0 <= r.done <= r.quantity
                    or not isinstance(r.owner, str)
                    or r.source not in ("board", "manual", "rule", "queue")
                    for r in state.requests
                )
                or any(k not in BACKPACK_ITEMS or type(v) is not int for k, v in state.delta.items())
                or any(
                    k not in allowed or type(v) is not int or v < 0
                    for table, allowed in (
                        (state.stock, BACKPACK_ITEMS),
                        (state.delivery, BACKPACK_ITEMS),
                        (state.running, TERMINAL_RECIPES),
                        (state.uncertain, TERMINAL_RECIPES),
                    )
                    for k, v in table.items()
                )
                or any(
                    type(k) is not int or k not in EQUIPMENT_TARGETS_BY_ID or type(v) is not int or v < 0
                    for k, v in state.equip_stock.items()
                )
                or len({r.item for r in state.equip_requests}) != len(state.equip_requests)
                or any(
                    type(r.item) is not int
                    or r.item not in EQUIPMENT_TARGETS_BY_ID
                    or type(r.quantity) is not int
                    or not (MIN_EQUIP_QUANTITY <= r.quantity <= MAX_EQUIP_QUANTITY)
                    or type(r.done) is not int
                    or not (0 <= r.done <= r.quantity)
                    or not (r.baseline is None or (type(r.baseline) is int and r.baseline >= 0))
                    or type(r.current) is not int
                    or r.current < 0
                    or type(r.checked) is not bool
                    or type(r.started) is not int
                    or r.started < 0
                    or type(r.in_flight) is not int
                    or not (0 <= r.in_flight <= 4)
                    or not isinstance(r.recipe, str)
                    or not isinstance(r.status, str)
                    for r in state.equip_requests
                )
            ):
                raise ValueError("Invalid terminal data")
            # Older files also stored completed requests. Drop them after validation.
            state.requests = state.pending
            if not state.delivery_orders:
                # Legacy v2 only recorded a count. Keep the reservation for a
                # manual board scan, never spend it on unidentified cards.
                state.deliver_after = 0
            return state

    @contextmanager
    def _write_lock(self):
        self.path.parent.mkdir(exist_ok=True, parents=True)
        lock = QLockFile(str(self.path) + ".lock")
        if not lock.tryLock(1000):
            raise BlockingIOError(str(self.path))
        try:
            yield
        finally:
            lock.unlock()

    @contextmanager
    def edit(self, *, account=None):
        with self._lock, self._write_lock():
            state = self.read()
            if account is not None and state.account != account:
                raise ValueError("Home account confirmation required")
            yield state
            self.path.parent.mkdir(exist_ok=True, parents=True)
            data = {
                "version": 2,
                "account": state.account,
                "saved_rules": {
                    owner: {k: asdict(v) for k, v in rules.items()} for owner, rules in state.saved_rules.items()
                },
                "issued": state.issued,
                "slots": [asdict(row) for row in state.slots],
                "next_check": state.next_check,
                "deliver_after": state.deliver_after,
                "delivery_orders": [asdict(order) for order in state.delivery_orders],
                "updated": state.updated,
                "stale": state.stale,
                "rules": {k: asdict(v) for k, v in state.rules.items()},
                "requests": [asdict(r) for r in state.requests],
                "stock": state.stock,
                "delta": state.delta,
                "running": state.running,
                "uncertain": state.uncertain,
                "delivery": state.delivery,
                "equip_stock": state.equip_stock,
                "equip_requests": [asdict(r) for r in state.equip_requests],
            }
            temp = None
            try:
                with NamedTemporaryFile(dir=self.path.parent, delete=False) as output:
                    temp = Path(output.name)
                    output.write(json.dumps(data, separators=(",", ":"), allow_nan=False).encode())
                    output.flush()
                    os.fsync(output.fileno())
                temp.replace(self.path)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)


terminal_store = TerminalStore()
