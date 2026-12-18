"""Durable production requests, slot receipts and the last explicit inventory snapshot."""

import json
import math
import os
import time
from collections import Counter
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QLockFile

from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids, stock_count
from src.home.planner import PARTICLES, Order, Plan, plan_items

MAX_QUANTITY = 99999
MIN_EQUIP_QUANTITY = 1
MAX_EQUIP_QUANTITY = 999
MIN_EQUIP_TARGET = MIN_EQUIP_QUANTITY
MAX_EQUIP_TARGET = MAX_EQUIP_QUANTITY
TERMINAL_VERSION = 3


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
    id: str = field(default_factory=lambda: uuid4().hex)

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
    allocations: dict[str, int] = field(default_factory=dict)
    kiln: bool | None = None
    review: bool = False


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
    deliver_after: int = 0
    delivery_orders: list[Order] = field(default_factory=list)
    equip_stock: dict[int, int] = field(default_factory=dict)
    equip_requests: list[EquipRequest] = field(default_factory=list)
    starting: Slot | None = None
    delivery_kiln: bool = False
    delivered: Counter[int] = field(default_factory=Counter)
    last_verified: float = 0

    @property
    def unsettled(self):
        return bool(
            self.pending
            or self.running
            or self.slots
            or self.starting
            or self.uncertain
            or self.delivery
            or self.delivery_orders
            or self.deliver_after
            or self.equip_requests
        )

    @property
    def handoff_blocked(self) -> bool:
        """Confirmed slots and ordinary requests can stay in their owner's durable ledger."""
        return bool(
            (not self.account and self.unsettled)
            or self.starting
            or self.uncertain
            or self.delivery
            or self.delivery_orders
            or self.deliver_after
            or (self.running and not self.slots)
            or any(slot.review for slot in self.slots)
            or any(request.needs_review for request in self.equip_requests)
        )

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
            type(item) is not int
            or item not in TERMINAL_RECIPES
            or (source == "board" and item in FOOD_PRIORITIES)
            or type(quantity) is not int
            or quantity <= 0
            or type(kiln) is not bool
            or source not in ("board", "manual", "queue", "rule")
        ):
            raise ValueError("Invalid crafting request")
        if source != "board" and item in self.delivery:
            # A manual request can arrive after the board. Reuse only the part
            # that has not been clicked yet; existing receipts keep their owner.
            available = quantity
            for req in self.pending:
                if req.source == "board" and req.item == item and req.kiln == kiln:
                    started = sum(s.allocations.get(req.id, 0) for s in self.slots)
                    if self.starting:
                        started += self.starting.allocations.get(req.id, 0)
                    shared = min(available, req.remaining - started)
                    req.quantity -= shared
                    available -= shared
                    if not available:
                        break
            self.requests = self.pending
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

    def _bind_slot(self, slot: Slot, kiln: bool | None):
        """Bind the observed amount once, before any later request can claim it."""
        if (
            self.uncertain
            or any(s.review for s in self.slots)
            or (self.running and not self.slots)
            or any((s.building, s.index) == (slot.building, slot.index) or s.id == slot.id for s in self.slots)
        ):
            raise ValueError("Reconcile previous batch before starting production")
        if (
            slot.item not in TERMINAL_RECIPES
            or HomeBuilding(slot.building) not in TERMINAL_RECIPES[slot.item].buildings
            or not _valid_amount(slot.quantity)
            or type(slot.index) is not int
            or not 0 <= slot.index < 4
            or (kiln is not None and type(kiln) is not bool)
        ):
            raise ValueError("Invalid starting slot")
        slot.kiln = kiln
        slot.allocations.clear()
        allocated = Counter()
        for other in self.slots:
            allocated.update(other.allocations)
        available = slot.quantity
        for req in self.pending:
            if req.item != slot.item or (kiln is not None and req.kiln != kiln):
                continue
            units = min(available, req.remaining - allocated[req.id])
            if units > 0:
                slot.allocations[req.id] = units
                available -= units
            if not available:
                break

    def reserve_start(self, item, count, *, building: str, index: int, kiln=None):
        """Journal the exact idle slot before input. An interrupted click cannot be retried blindly."""
        if self.starting:
            raise ValueError("Production start already pending")
        slot = Slot(building, index, item, count, time.time(), self.updated)
        self._bind_slot(slot, kiln)
        self.starting = slot
        self.uncertain[item] += count
        self.stale = True
        return slot

    def discard_start(self, slot_id: str):
        """Only for a verified, unchanged pre-click state."""
        slot = self.starting
        if slot is None or slot.id != slot_id or self.uncertain[slot.item] != slot.quantity:
            raise ValueError("Production start has changed")
        del self.uncertain[slot.item]
        self.starting = None

    def start_slot(self, slot: Slot, *, kiln=None):
        """Commit an observed start, also usable after a crash between the click and confirmation."""
        saved = self.starting
        if saved:
            if (slot.building, slot.index, slot.item, slot.quantity) != (
                saved.building,
                saved.index,
                saved.item,
                saved.quantity,
            ):
                raise ValueError("The occupied slot does not match the pending start")
            self.discard_start(saved.id)
            slot.id = saved.id
            slot.allocations = saved.allocations
            slot.kiln = saved.kiln
        else:
            self._bind_slot(slot, slot.kiln if kiln is None else kiln)
        self.slots.append(slot)
        self.running[slot.item] += slot.quantity
        self.stale = True
        self.last_verified = time.time()

    def mark_review(self, slot_ids):
        """Retain the evidence for a collection whose result is not yet known."""
        affected = set(slot_ids)
        for slot in self.slots:
            if slot.id in affected:
                slot.review = True
                self.stale = True

    def discard_review(self, slot_id: str):
        """A user verified the slot is gone, but cannot attest to any received units."""
        slot = next((s for s in self.slots if s.id == slot_id), None)
        if slot is None or not slot.review:
            raise ValueError("Unconfirmed slot has changed")
        slot.allocations.clear()
        self.credit_slots({slot_id: slot.quantity})

    def credit_slots(self, credits: dict[str, int], *, positions: dict[str, int] | None = None):
        """Apply verified collection deltas once. A partial receipt gets a new identity."""
        if any(type(n) is not int or n < 0 for n in credits.values()):
            raise ValueError("Invalid collected quantity")
        completed: dict[str, list[int]] = {}
        matched = False
        for slot in self.slots:
            n = credits.get(slot.id, 0)
            if not n:
                continue
            if n > slot.quantity:
                raise ValueError("Collection does not match a confirmed slot")
            matched = True
            if n == slot.quantity:
                completed.setdefault(slot.building, []).append(slot.index)
        if not matched:
            return

        # A collection can compact other slots in the same building. Positions
        # verified on screen override the inferred shift where other slots moved.
        indices = {}
        occupied = set()
        for slot in self.slots:
            if credits.get(slot.id) == slot.quantity:
                continue
            shift = sum(index < slot.index for index in completed.get(slot.building, ()))
            index = (positions or {}).get(slot.id, slot.index - shift)
            if type(index) is not int or not 0 <= index < 4 or (slot.building, index) in occupied:
                raise ValueError("Invalid slot position after collection")
            indices[slot.id] = index
            occupied.add((slot.building, index))

        remaining = []
        for slot in self.slots:
            n = credits.get(slot.id, 0)
            if slot.id in indices:
                slot.index = indices[slot.id]
                remaining.append(slot)
            if not n:
                continue
            self.running[slot.item] -= n
            if not self.running[slot.item]:
                del self.running[slot.item]
            slot.quantity -= n
            slot.observed = max(0, slot.observed - n)
            slot.review = False
            if slot.quantity:
                slot.id = uuid4().hex
            for req in self.requests:
                units = min(n, slot.allocations.get(req.id, 0))
                if units:
                    req.done += units
                    slot.allocations[req.id] -= units
                    if not slot.allocations[req.id]:
                        del slot.allocations[req.id]
                    n -= units
                if not n:
                    break
        self.slots = remaining
        self.requests = self.pending
        if not self.slots:
            self.next_check = 0
        self.last_verified = time.time()
        self.stale = True

    def snapshot(self, counts, *, verified_only=False, reconcile_only=False):
        _validate_counts(counts)
        new = Counter(counts)
        self.delta = Counter()
        if self.updated:
            self.delta.update(new)
            self.delta.subtract(self.stock)
            self.delta = Counter({k: v for k, v in self.delta.items() if v})
        self.stock = new
        self.updated = time.time()
        self.last_verified = self.updated
        self.stale = False
        if self.starting or self.slots:
            # On-demand receipts must be proved at their own slots. A global
            # inventory change cannot identify a batch or confirm a missed click.
            return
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
        if not verified_only and not reconcile_only:
            credits.update(gains)
        # Attribute each unit to at most one request, in confirmation order.
        if not self.running:
            self.next_check = 0
        for request in self.requests:
            n = min(request.remaining, credits[request.item])
            request.done += n
            credits[request.item] -= n
        self.requests = self.pending

    def replenish(self, issued: set[int], *, counts=None):
        """Run at most once per item per operation, even across multiple dependency scans."""
        if counts is None and (not self.updated or self.stale):
            return
        if counts is not None:
            _validate_counts(counts)
            if counts:
                self.last_verified = time.time()
                if self.updated and any(self.stock[k] != n for k, n in counts.items()):
                    self.stale = True
        inventory = self.stock if counts is None else counts
        busy = {r.item for r in self.pending} | self.running.keys() | self.uncertain.keys()
        for item, rule in self.rules.items():
            if (
                rule.enabled
                and item not in issued
                and item not in busy
                and (counts is None or all(key in counts for key in output_ids(item)))
                and stock_count(inventory, item) < rule.threshold
            ):
                self.request(item, rule.quantity, "rule", kiln=rule.kiln)
                issued.add(item)

    def _resize_board_request(self, item, quantity, kiln):
        """Preserve the receipt identity on a re-read. Never reassign a cancelled batch."""
        current = [r for r in self.pending if r.source == "board" and r.item == item]
        for req in current:
            keep = min(quantity, req.remaining) if req.kiln == kiln else 0
            quantity -= keep
            req.quantity = req.done + keep
            for slot in self.slots + ([self.starting] if self.starting else []):
                bound = min(keep, slot.allocations.pop(req.id, 0))
                if bound:
                    slot.allocations[req.id] = bound
                    keep -= bound
        self.requests = self.pending
        if quantity:
            self.request(item, quantity, "board", kiln=kiln)

    def order(self, targets, *, kiln, followup: Iterable[Order] = (), counts=None):
        """Reserve the board's full demand but issue only the uncovered quantities."""
        _validate_counts(targets)
        if counts is not None:
            _validate_counts(counts)
            if not targets.keys() <= counts.keys():
                raise ValueError("Missing current count for order")
        if (
            self.uncertain
            or (self.running and (not self.slots or counts is None))
            or any(slot.review for slot in self.slots)
        ):
            raise ValueError("Reconcile active batches before replacing board orders")
        cards = list(followup)
        reserved = Counter()
        for card in cards:
            if not _valid_amount(card.quantity):
                raise ValueError("Invalid delivery quantity")
            reserved[card.item] += card.quantity
        if len(cards) > 15 or (cards and reserved != Counter(targets)):
            raise ValueError("Card totals do not match delivery reservation")
        self.delivery = +Counter(targets)
        self.delivery_orders = cards
        self.delivery_kiln = bool(self.delivery and kiln)
        self.delivered.clear()
        self.deliver_after = len(self.delivery_orders)
        # Remaining includes both pending and allocated quantities. Never
        # subtract running again or count the same stock once per card.
        needed = self.delivery - (self.stock if counts is None else Counter(counts))
        old_board = set()
        for req in self.pending:
            if req.source == "board":
                old_board.add(req.item)
            elif counts is None or req.kiln == kiln:
                needed[req.item] -= req.remaining
        for key in dict.fromkeys((*self.delivery, *sorted(old_board))):
            self._resize_board_request(key, max(0, needed[key]), kiln)
        if counts is not None:
            self.last_verified = time.time()
            # Reading the board follows collection and may itself deliver stock.
            # Keep the last explicit inventory for display only.
            self.stale = True

    def confirm_delivery(self, order):
        """Only a counted submission can release one matching card's reservation."""
        self._remove_card(order)
        self.delivered[order.item] += order.quantity
        self.stale = True

    def release_delivery(self, order, *, counts=None):
        """Release a missing card without claiming that it was delivered."""
        if counts is not None:
            _validate_counts(counts)
        self._remove_card(order)
        if self.delivery[order.item]:
            requests = [req for req in self.pending if req.item == order.item]
            pending = sum(req.remaining for req in requests if req.source == "board")
            if counts is not None and order.item in counts:
                shared = sum(
                    req.remaining for req in requests if req.source != "board" and req.kiln == self.delivery_kiln
                )
                needed = min(pending, self.delivery[order.item] - counts[order.item] - shared)
            else:
                needed = pending - order.quantity
            self._resize_board_request(order.item, max(0, needed), self.delivery_kiln)

    def _remove_card(self, order):
        self.delivery_orders.remove(order)
        if self.deliver_after:
            self.deliver_after = len(self.delivery_orders)
        self.delivery -= Counter({order.item: order.quantity})
        if not self.delivery[order.item]:
            self._resize_board_request(order.item, 0, self.delivery_kiln)
        if not self.delivery:
            self.delivery_kiln = False
        self.last_verified = time.time()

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
        if not self.slots:
            self.running.clear()
            self.next_check = 0
        for slot in self.slots:
            slot.allocations.clear()
        if self.starting:
            self.starting.allocations.clear()
        else:
            self.uncertain.clear()
        self.delivery.clear()
        self.delivery_orders.clear()
        self.deliver_after = 0
        self.delivery_kiln = False
        self.issued.clear()
        self.stale = True


def _validate_counts(counts):
    if any(type(k) is not int or k not in BACKPACK_ITEMS or type(v) is not int or v < 0 for k, v in counts.items()):
        raise ValueError("Invalid inventory")


def _counts(values):
    return Counter({int(k): v for k, v in values.items()})


def _valid_amount(n):
    return type(n) is int and 0 < n <= MAX_QUANTITY


def _validate_receipts(state: TerminalState):
    requests = {req.id: req for req in state.requests}
    if len(requests) != len(state.requests) or any(not isinstance(k, str) or not k for k in requests):
        raise ValueError("Invalid terminal request IDs")
    slots = list(state.slots)
    if state.starting:
        if state.starting.review or state.uncertain != {state.starting.item: state.starting.quantity}:
            raise ValueError("Invalid pending start")
        slots.append(state.starting)
    allocated = Counter()
    positions = set()
    if len({row.id for row in slots}) != len(slots):
        raise ValueError("Invalid terminal batch identities")
    for row in slots:
        if (
            not isinstance(row.id, str)
            or not row.id
            or type(row.review) is not bool
            or (row.kiln is not None and type(row.kiln) is not bool)
            or type(row.item) is not int
            or row.item not in TERMINAL_RECIPES
            or not _valid_amount(row.quantity)
            or type(row.observed) is not int
            or not 0 <= row.observed <= row.quantity
            or type(row.index) is not int
            or not 0 <= row.index < 4
            or HomeBuilding(row.building) not in TERMINAL_RECIPES[row.item].buildings
            or not all(type(v) in (float, int) and math.isfinite(v) and v >= 0 for v in (row.started, row.baseline))
            or not isinstance(row.allocations, dict)
        ):
            raise ValueError("Invalid terminal slot")
        if (row.building, row.index) in positions:
            raise ValueError("Duplicate terminal slot position")
        positions.add((row.building, row.index))
        for key, qty in row.allocations.items():
            req = requests.get(key)
            if (
                req is None
                or req.item != row.item
                or (row.kiln is not None and row.kiln != req.kiln)
                or not _valid_amount(qty)
            ):
                raise ValueError("Invalid request allocation")
            allocated[key] += qty
            if allocated[key] > req.remaining:
                raise ValueError("Allocated more than requested")
        if sum(row.allocations.values()) > row.quantity:
            raise ValueError("Allocated more than started")


class LedgerConflictError(ValueError):
    """The checked ledger changed owner or content while an operation was in flight."""


class TerminalStore:
    """Short transactions shared between the Qt thread and executor. Never hold a lock during game I/O."""

    def __init__(self, path: Path, *, owner: str = ""):
        self.path = path
        self._owner = owner
        self._lock = RLock()

    def read(self) -> TerminalState:
        with self._lock:
            return self._read_current()[0]

    @staticmethod
    def _read_bytes(path: Path) -> bytes | None:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    @staticmethod
    def _parse(raw: bytes):
        def fields(pairs):
            values = dict(pairs)
            if len(pairs) != len(values):
                raise ValueError("Duplicate home ledger field")
            return values

        return json.loads(raw.decode("utf-8"), object_pairs_hook=fields)

    def _read_current(self):
        raw = self._read_bytes(self.path)
        if raw is None:
            return TerminalState(account=self._owner), None
        state = self._decode(self._parse(raw))
        self._check_owner(state.account)
        return state, raw

    def _check_owner(self, account: str):
        if account != self._owner:
            raise LedgerConflictError("Home ledger account mismatch")

    @staticmethod
    def _decode(data):
        try:
            if (
                not isinstance(data, dict)
                or type(data.get("version")) is not int
                or data["version"] != TERMINAL_VERSION
            ):
                raise ValueError("Invalid terminal file")
            raw_equip_stock = data["equip_stock"]
            raw_equip_requests = data["equip_requests"]
            if not isinstance(raw_equip_stock, dict) or not isinstance(raw_equip_requests, list):
                raise ValueError("Invalid terminal data")
            try:
                equip_stock = {int(k): v for k, v in raw_equip_stock.items()}
                equip_requests = [EquipRequest(**r) for r in raw_equip_requests if isinstance(r, dict)]
            except (TypeError, ValueError) as error:
                raise ValueError("Invalid terminal data") from error
            if len(equip_requests) != len(raw_equip_requests) or len(equip_stock) != len(raw_equip_stock):
                raise ValueError("Invalid terminal data")
            if any("id" not in row for key in ("slots", "requests") for row in data[key]) or (
                data["starting"] is not None and not data["starting"].get("id")
            ):
                raise ValueError("Missing terminal record ID")
            state = TerminalState(
                updated=data["updated"],
                slots=[Slot(**row) for row in data["slots"]],
                starting=Slot(**data["starting"]) if data["starting"] is not None else None,
                last_verified=data["last_verified"],
                delivered=_counts(data["delivered"]),
                delivery_kiln=data["delivery_kiln"],
                next_check=data["next_check"],
                issued=data["issued"],
                account=data["account"],
                deliver_after=data["deliver_after"],
                delivery_orders=[Order(**row) for row in data["delivery_orders"]],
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
                time.localtime(state.last_verified)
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
                or type(state.last_verified) not in (float, int)
                or state.last_verified < 0
                or type(state.delivery_kiln) is not bool
                or not isinstance(data["requests"], list)
                or type(state.stale) is not bool
                or type(state.deliver_after) is not int
                or state.deliver_after < 0
                or len(state.delivery_orders) > 15
                or (state.delivery_orders and reserved != state.delivery)
                or state.deliver_after not in (0, len(state.delivery_orders))
                or not isinstance(state.account, str)
                or not isinstance(state.issued, list)
                or any(k not in TERMINAL_RECIPES for k in state.issued)
                or type(state.next_check) not in (int, float)
                or not math.isfinite(state.next_check)
                or state.next_check < 0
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
                    for k, v in state.rules.items()
                )
                or any(
                    type(r.item) is not int
                    or r.item not in TERMINAL_RECIPES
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
                        (state.delivered, BACKPACK_ITEMS),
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
            _validate_receipts(state)
            state.requests = state.pending
            return state
        except (TypeError, KeyError, AttributeError, OverflowError) as error:
            raise ValueError("Invalid terminal data") from error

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

    @staticmethod
    def _encode(state: TerminalState) -> bytes:
        data = {
            "version": TERMINAL_VERSION,
            "account": state.account,
            "issued": state.issued,
            "slots": [asdict(row) for row in state.slots],
            "starting": asdict(state.starting) if state.starting else None,
            "last_verified": state.last_verified,
            "delivered": state.delivered,
            "delivery_kiln": state.delivery_kiln,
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
        encoded = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
        # Never replace a readable ledger with a document we cannot reopen.
        TerminalStore._decode(json.loads(encoded))
        return encoded

    @contextmanager
    def edit(self, *, account: str | None = None):
        if account is not None:
            self._check_owner(account)
        with self._lock, self._write_lock():
            state, previous = self._read_current()
            yield state
            self._check_owner(state.account)
            encoded = self._encode(state)
            if self._read_bytes(self.path) != previous:
                raise LedgerConflictError("Home ledger changed during edit")
            self._replace(self.path, encoded)

    @staticmethod
    def _replace(path: Path, contents: bytes):
        temp = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temp = Path(output.name)
                output.write(contents)
                output.flush()
                os.fsync(output.fileno())
            if temp.read_bytes() != contents:
                raise OSError("Home ledger failed verification")
            temp.replace(path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
