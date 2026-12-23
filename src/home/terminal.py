"""Account-scoped requests, timed batches, unresolved starts and inventory snapshots."""

import json
import math
import os
import time
from collections import Counter
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import NAMESPACE_URL, uuid4, uuid5

from PySide6.QtCore import QLockFile

from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID, FORGING_RECIPES
from src.data.home_orders import (
    BACKPACK_ITEMS,
    FOOD_PRIORITIES,
    PARTICLE_IDS,
    TERMINAL_RECIPES,
    output_ids,
    stock_count,
)
from src.home.planner import PARTICLES, Order, Plan, plan_items

MAX_QUANTITY = 99999
MIN_EQUIP_QUANTITY = 1
MAX_EQUIP_QUANTITY = 999
MIN_EQUIP_TARGET = MIN_EQUIP_QUANTITY
MAX_EQUIP_TARGET = MAX_EQUIP_QUANTITY
TERMINAL_VERSION = 7
FORGE_REVIEW = "批次待核对"
FORGE_RUNNING = "制作中"
RESULT_STATUSES = frozenset(
    (
        "queued",
        "ready",
        "stock",
        "minimum",
        "full",
        "materials",
        "unavailable",
        "unknown",
        "conflict",
        "review",
        "waiting",
        "done",
        "pending",
    )
)


@dataclass(frozen=True, slots=True)
class Rule:
    item: int
    target_stock: int | None = 10
    min_order_quantity: int = 1
    enabled: bool = True
    building: str = ""
    rule_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(slots=True)
class RuleResult:
    status: str
    quantity: int = 0
    building: str = ""
    detail: str = ""


@dataclass(slots=True)
class Request:
    item: int
    quantity: int
    source: str
    done: int = 0
    kiln: bool = False

    owner: str = ""
    id: str = field(default_factory=lambda: uuid4().hex)
    rule_id: str = ""
    building: str = ""
    order_index: int = 0
    unreceived: int = 0

    @property
    def remaining(self):
        return self.quantity - self.done - self.unreceived


@dataclass(slots=True)
class EquipRequest:
    """A finite number of starts. Occupied slots can outlive this order."""

    item: int
    quantity: int
    started: int = 0
    in_flight: int = 0
    recipe: str = ""
    status: str = ""
    id: str = field(default_factory=lambda: uuid4().hex)
    order_index: int = 0
    round_id: str = ""
    legacy: bool = False
    pending_id: str = ""
    pending_count: int = 0
    previous_recipe: str = ""
    cancelled: bool = False
    started_at: float = 0
    finish_at: float = 0
    pending_at: float = 0
    pending_duration: int = 0
    # Only set after confirmation timed out and the forge returned to a known page.
    # The estimated deadline protects later starts, it never releases this hold.
    frozen_finish_at: float = 0

    @property
    def remaining(self) -> int:
        # Legacy quantities are pieces, never an instruction to forge.
        return 0 if self.legacy or self.cancelled else self.quantity - self.started

    @property
    def needs_review(self) -> bool:
        return bool(self.pending_id) or self.status == FORGE_REVIEW


@dataclass(slots=True)
class Slot:
    """A timed batch. The original slot number is diagnostic, never a cross-visit identity."""

    building: str
    index: int
    item: int
    quantity: int
    started: float
    duration: int
    finish_at: float = 0
    id: str = field(default_factory=lambda: uuid4().hex)
    allocations: dict[str, int] = field(default_factory=dict)
    kiln: bool | None = None
    instance: str = ""
    round_id: str = ""
    inputs: tuple[tuple[int, int], ...] = ()

    @property
    def position(self) -> tuple[str, str, int]:
        return self.building, self.instance, self.index


@dataclass(slots=True)
class TerminalState:
    updated: float = 0
    stale: bool = False
    stock: Counter[int] = field(default_factory=Counter)
    delta: Counter[int] = field(default_factory=Counter)
    rules: list[Rule] = field(default_factory=list)
    candidates: list[str] = field(default_factory=list)
    results: dict[str, RuleResult] = field(default_factory=dict)
    requests: list[Request] = field(default_factory=list)
    running: Counter[int] = field(default_factory=Counter)
    uncertain: Counter[int] = field(default_factory=Counter)
    delivery: Counter[int] = field(default_factory=Counter)

    slots: list[Slot] = field(default_factory=list)
    next_check: float = 0
    issued: list[str] = field(default_factory=list)
    account: str = ""
    deliver_after: int = 0
    delivery_orders: list[Order] = field(default_factory=list)
    equip_requests: list[EquipRequest] = field(default_factory=list)
    prepare_inventory: bool = True
    frozen: list[Slot] = field(default_factory=list)
    starting: Slot | None = None
    delivery_kiln: bool = False
    delivered: Counter[int] = field(default_factory=Counter)
    last_verified: float = 0

    @property
    def has_work(self) -> bool:
        return bool(
            self.pending
            or self.candidates
            or self.running
            or self.slots
            or self.starting
            or self.frozen
            or self.uncertain
            or self.deliver_after
        )

    @property
    def has_production_work(self) -> bool:
        # An unresolved product alone must not generate more production visits.
        return bool(
            self.has_unverified_batches
            or self.slots
            or self.deliver_after
            or any(not self.is_frozen(r.item) for r in self.pending)
            or any(rule.enabled and not self.is_frozen(rule.item) for rule in self.rules)
            or any(
                (r.remaining or r.in_flight or r.needs_review) and not r.frozen_finish_at for r in self.equip_requests
            )
        )

    @property
    def frozen_outputs(self) -> set[int]:
        return {key for slot in self.frozen for key in output_ids(slot.item)}

    def is_frozen(self, item: int) -> bool:
        return bool(self.frozen) and not self.frozen_outputs.isdisjoint(output_ids(item))

    @property
    def has_frozen(self) -> bool:
        return bool(self.frozen or any(r.frozen_finish_at for r in self.equip_requests))

    @property
    def interrupted_forge(self) -> bool:
        return any(r.needs_review and not r.frozen_finish_at for r in self.equip_requests)

    @property
    def pending_starts(self) -> tuple[Slot, ...]:
        return (self.starting, *self.frozen) if self.starting else tuple(self.frozen)

    @property
    def unsettled(self):
        return self.has_work or bool(self.delivery or self.delivery_orders or self.equip_requests)

    @property
    def has_unverified_batches(self) -> bool:
        return bool(self.starting or self.uncertain or (self.running and not self.slots))

    @property
    def handoff_blocked(self) -> bool:
        """Confirmed slots and ordinary requests can stay in their owner's durable ledger."""
        return bool(
            (not self.account and self.unsettled)
            or self.has_unverified_batches
            or self.frozen
            or self.delivery
            or self.delivery_orders
            or self.deliver_after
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
        return [r for r in self.requests if r.remaining > 0]

    def fixed_orders(self, counts):
        """Yield (request, board share, unstarted remainder) without transferring receipts.

        A manual order is always an additional quantity. Only its compatible share
        of an outstanding card moves ahead of other requests. Stock and already
        bound batches offset the card exactly once across all matching orders.
        """
        allocated = Counter()
        for slot in (*self.slots, *self.pending_starts):
            allocated.update(slot.allocations)
        needed = self.delivery - Counter(counts)
        requests = [r for r in self.pending if r.source != "rule"]
        for req in requests:
            if req.item in self.delivery and req.kiln == self.delivery_kiln:
                needed[req.item] -= allocated[req.id]
        for req in requests:
            quantity = req.remaining - allocated[req.id]
            if quantity <= 0:
                continue
            share = 0
            if req.item in self.delivery and req.kiln == self.delivery_kiln:
                share = min(quantity, max(0, needed[req.item]))
                needed[req.item] -= share
            yield req, share, quantity - share

    def release_covered(self, amounts):
        """Shrink only unstarted board demand now covered by verified stock."""
        for req in self.pending:
            if req.id in amounts:
                if req.source != "board" or not 0 < amounts[req.id] <= req.remaining:
                    raise ValueError("Invalid board request adjustment")
                req.quantity -= amounts[req.id]
        self._drop_completed()

    def _drop_completed(self):
        for request in self.requests:
            if not request.remaining:
                self.results.pop(request.id, None)
        self.requests = self.pending

    def _next_order_index(self) -> int:
        return 1 + max((r.order_index for r in (*self.requests, *self.equip_requests)), default=-1)

    def request(self, item, quantity, source="manual", *, kiln=False):
        if (
            type(item) is not int
            or item not in TERMINAL_RECIPES
            or (source == "board" and item in FOOD_PRIORITIES)
            or type(quantity) is not int
            or quantity <= 0
            or type(kiln) is not bool
            or source not in ("board", "manual", "queue")
        ):
            raise ValueError("Invalid crafting request")
        if source != "board" and item in self.delivery:
            # A manual request can arrive after the board. Reuse only the part
            # that has not been clicked yet; existing receipts keep their owner.
            available = quantity
            for req in self.pending:
                if req.source == "board" and req.item == item and req.kiln == kiln:
                    started = sum(s.allocations.get(req.id, 0) for s in (*self.slots, *self.pending_starts))
                    shared = min(available, req.remaining - started)
                    req.quantity -= shared
                    available -= shared
                    if not available:
                        break
            self._drop_completed()
        self.requests.append(Request(item, quantity, source, kiln=kiln, order_index=self._next_order_index()))

    def request_equipment(self, item: int, quantity: int) -> None:
        if (
            type(item) is not int
            or item not in EQUIPMENT_TARGETS_BY_ID
            or type(quantity) is not int
            or not (MIN_EQUIP_QUANTITY <= quantity <= MAX_EQUIP_QUANTITY)
        ):
            raise ValueError("Invalid equipment request")
        previous = next((r for r in self.equip_requests if r.item == item), None)
        if previous and previous.needs_review:
            raise ValueError("Unconfirmed forge batch")
        if previous and previous.remaining:
            if quantity < previous.started:
                raise ValueError("Cannot undo confirmed forge starts")
            previous.quantity = quantity
            if not previous.in_flight:
                previous.status = ""
                if not previous.remaining:
                    self.equip_requests.remove(previous)
            return

        # A replacement is a new order, even when the previous one is still
        # occupying the forge. Never credit those earlier starts to the new ID.
        request = EquipRequest(item, quantity, order_index=self._next_order_index())
        if previous:
            if previous.in_flight:
                request.in_flight = previous.in_flight
                request.recipe = previous.recipe
                request.round_id = previous.round_id
                request.started_at = previous.started_at
                request.finish_at = previous.finish_at
                request.status = FORGE_RUNNING
            self.equip_requests.remove(previous)
        self.equip_requests.append(request)

    def remove_equipment_request(self, item: int) -> None:
        request = next((r for r in self.equip_requests if r.item == item), None)
        if request is None:
            return
        if request.in_flight or request.needs_review:
            request.cancelled = True
        else:
            self.equip_requests.remove(request)

    def _equipment(self, item: int) -> EquipRequest:
        request = next((r for r in self.equip_requests if r.item == item), None)
        if request is None:
            raise ValueError("Equipment request has changed")
        return request

    def reserve_equipment_start(
        self,
        item: int,
        count: int,
        *,
        recipe: str,
        duration: int,
        round_id: str = "",
        request_id: str | None = None,
    ) -> str:
        """Journal the verified preview before the first input, never on a retry."""
        request = self._equipment(item)
        if (
            (request_id is not None and request_id != request.id)
            or request.needs_review
            or not _valid_duration(duration)
            or type(count) is not int
            or not 0 < count <= min(request.remaining, 4 - request.in_flight)
            or not isinstance(round_id, str)
            or (request.in_flight and (not round_id or request.round_id != round_id))
            or not any(c.recipe_key == recipe for c in EQUIPMENT_TARGETS_BY_ID[item].candidates)
        ):
            raise ValueError("Invalid forge start")
        request.pending_id = uuid4().hex
        request.pending_count = count
        request.pending_duration = duration
        request.pending_at = time.time()
        # A second same-round preview may select a different recipe. Keep the
        # confirmed queue's timing evidence until the new intent is resolved.
        request.previous_recipe = request.recipe if request.in_flight else ""
        request.in_flight += count
        request.recipe = recipe
        request.round_id = round_id
        request.status = FORGE_REVIEW
        self.stale = True
        return request.pending_id

    def _forge_deadline(self, started_at: float) -> float:
        return max(started_at, max((max(r.finish_at, r.frozen_finish_at) for r in self.equip_requests), default=0))

    def freeze_equipment_start(self, batch_id: str) -> None:
        request = next((r for r in self.equip_requests if r.pending_id == batch_id), None)
        if not batch_id or not request or request.frozen_finish_at or not request.pending_duration:
            raise ValueError("Forge start has changed")
        request.frozen_finish_at = self._forge_deadline(time.time()) + request.pending_duration

    def _resolve_forge_batch(self, batch_id: str, count: int, *, manual=False) -> None:
        request = next((r for r in self.equip_requests if r.pending_id == batch_id), None)
        if not batch_id or request is None or type(count) is not int or not 0 <= count <= request.pending_count:
            raise ValueError("Forge start has changed")
        if count:
            # All targets use the same serial forge queue. The preview already
            # shows the total for the requested number of attempts.
            request.started_at = request.pending_at if manual and request.pending_at else time.time()
            duration = math.ceil(request.pending_duration * count / request.pending_count)
            request.finish_at = request.frozen_finish_at or self._forge_deadline(request.started_at) + duration
        request.started += count
        request.in_flight -= request.pending_count - count
        if not count:
            request.recipe = request.previous_recipe
            if not request.in_flight:
                request.round_id = ""
        request.previous_recipe = ""
        request.pending_id = ""
        request.pending_count = 0
        request.pending_duration = 0
        request.pending_at = 0
        request.frozen_finish_at = 0
        request.status = FORGE_RUNNING if request.in_flight else ""
        if not request.in_flight and request.cancelled:
            self.equip_requests.remove(request)
        self.last_verified = time.time()
        self.stale = True

    def confirm_equipment_start(self, batch_id: str, count: int) -> None:
        """Commit only the actual number proved by the post-click observation."""
        if not count:
            raise ValueError("Expected a confirmed forge start")
        self._resolve_forge_batch(batch_id, count)

    def discard_equipment_start(self, batch_id: str) -> None:
        """Release an intent only after verifying no start took place."""
        self._resolve_forge_batch(batch_id, 0)

    def resolve_equipment_start(self, item: int, *, started: bool) -> None:
        """Apply the user's decision to this item's outstanding preview only."""
        request = self._equipment(item)
        if type(started) is not bool or not request.needs_review:
            raise ValueError("Forge start has changed")
        self._resolve_forge_batch(request.pending_id, request.pending_count if started else 0, manual=True)

    def finish_equipment(self, item: int) -> None:
        """Release the time hold without changing the confirmed attempt count."""
        request = self._equipment(item)
        if request.needs_review:
            raise ValueError("Unconfirmed forge batch")
        request.in_flight = 0
        request.started_at = 0
        request.finish_at = 0
        request.status = ""
        if request.cancelled or (not request.legacy and not request.remaining):
            self.equip_requests.remove(request)
        self.last_verified = time.time()

    def _bind_slot(self, slot: Slot, kiln: bool | None, allocations: dict[str, int] | None = None):
        """Bind the observed amount once, before any later request can claim it."""
        if (
            type(slot.item) is not int
            or slot.item not in TERMINAL_RECIPES
            or not isinstance(slot.instance, str)
            or not isinstance(slot.round_id, str)
            or HomeBuilding(slot.building) not in TERMINAL_RECIPES[slot.item].buildings
            or not _valid_amount(slot.quantity)
            or type(slot.index) is not int
            or not 0 <= slot.index < 4
            or (kiln is not None and type(kiln) is not bool)
        ):
            raise ValueError("Invalid starting slot")
        if self.is_frozen(slot.item):
            raise ValueError("Product awaiting start confirmation")
        if self.uncertain or (self.running and not self.slots) or any(s.id == slot.id for s in self.slots):
            raise ValueError("Production start already pending")
        if not _valid_duration(slot.duration):
            raise ValueError("Invalid production duration")
        slot.finish_at = _batch_end(slot, (*self.slots, *self.frozen))
        slot.kiln = kiln
        allocated = Counter()
        for other in (*self.slots, *self.frozen):
            allocated.update(other.allocations)
        if allocations is not None:
            slot.allocations = allocations.copy()
            _validate_allocations(slot, {req.id: req for req in self.pending}, allocated)
            return

        slot.allocations = {}
        available = slot.quantity
        for req in self.pending:
            if not _compatible(req, slot):
                continue
            units = min(available, req.remaining - allocated[req.id])
            if units > 0:
                slot.allocations[req.id] = units
                available -= units
            if not available:
                break

    def reserve_start(
        self,
        item,
        count,
        *,
        building: str,
        index: int,
        kiln=None,
        instance: str = "",
        duration: int,
        rule_id: str = "",
        allocations: dict[str, int] | None = None,
        round_id: str = "",
        inputs: tuple[tuple[int, int], ...] = (),
    ):
        """Journal the exact idle slot before input. An interrupted click cannot be retried blindly."""
        if self.starting:
            raise ValueError("Production start already pending")
        if not isinstance(rule_id, str) or (allocations is not None and not isinstance(allocations, dict)):
            raise ValueError("Invalid batch identity or allocations")
        slot = Slot(
            building,
            index,
            item,
            count,
            time.time(),
            instance=instance,
            duration=duration,
            round_id=round_id,
            inputs=inputs,
        )
        if rule_id:
            rule = next((r for r in self.rules if r.rule_id == rule_id), None)
            if (
                rule is None
                or not rule.enabled
                or rule.item != item
                or (rule.building and rule.building != building)
                or kiln
                or allocations
                or (rule_id not in self.candidates and not any(r.rule_id == rule_id for r in self.pending))
            ):
                raise ValueError("Invalid replenishment batch")
            self._bind_slot(slot, kiln, {})
            # A batch owns exactly its own request. Do not resize a matching
            # board order or let a pending manual order claim the output.
            request = Request(
                item, count, "rule", rule_id=rule_id, building=building, order_index=self._next_order_index()
            )
            self.requests.append(request)
            slot.allocations[request.id] = count
            if rule_id in self.candidates:
                self.candidates.remove(rule_id)
        else:
            self._bind_slot(slot, kiln, allocations)
        self.starting = slot
        self.uncertain[item] += count
        self.stale = True
        return slot

    def _take_start(self, slot_id: str) -> Slot:
        slot = self.starting
        if slot is None or slot.id != slot_id or self.uncertain[slot.item] != slot.quantity:
            raise ValueError("Production start has changed")
        del self.uncertain[slot.item]
        self.starting = None
        return slot

    def _discard_rule_batch(self, slot: Slot):
        # Only actual batches give rise to rule requests. An unconfirmed
        # manual/queue/board request, in contrast, still needs its quantity.
        for request in self.requests:
            if request.rule_id and request.id in slot.allocations:
                self.results.pop(request.id, None)
                self.requests.remove(request)
                break

    def discard_start(self, slot_id: str):
        """Only for a verified, unchanged pre-click state."""
        self._discard_rule_batch(self._take_start(slot_id))

    def queued_result(self, request: Request) -> RuleResult | None:
        """Sum confirmed, uncollected allocations. Rule batches share a result key."""
        owners = {request.id}
        if request.rule_id:
            owners = {r.id for r in self.requests if r.rule_id == request.rule_id}
        total = 0
        building = ""
        for slot in self.slots:
            if units := sum(slot.allocations.get(key, 0) for key in owners):
                total += units
                building = slot.building
        return RuleResult("queued", total, building) if total else None

    def freeze_start(self, slot: Slot) -> None:
        """Keep the receipt and owners, freeing the journal for unrelated products."""
        if slot != self.starting or self.is_frozen(slot.item):
            raise LedgerConflictError("Production start changed during confirmation")
        self.frozen.append(self._take_start(slot.id))
        for req in self.requests:
            if req.id in slot.allocations:
                self.results[req.rule_id or req.id] = RuleResult("review", building=slot.building)

    def resolve_frozen(self, slot_id: str, *, started: bool) -> None:
        slot = next((s for s in self.frozen if s.id == slot_id), None)
        if slot is None or type(started) is not bool:
            raise ValueError("Frozen production start has changed")
        self.frozen.remove(slot)
        # Keep the original deadline. New batches may now be behind this one.
        if started:
            self._record_slot(slot)
        for req in self.requests:
            if req.id in slot.allocations:
                self.results[req.rule_id or req.id] = self.queued_result(req) or RuleResult("pending")
        if not started:
            self._discard_rule_batch(slot)
        # A later order or rule for the same product can be held without
        # owning any of this batch. Clear its warning alongside the receipt.
        for row in (*self.requests, *self.rules):
            key = row.rule_id if isinstance(row, Rule) else row.id
            result = self.results.get(key)
            if result and result.status == "review" and not self.is_frozen(row.item):
                self.results.pop(key)

    def start_slot(self, slot: Slot, *, kiln=None, manual=False):
        """Commit an observed start, also usable after a crash between the click and confirmation."""
        saved = self.starting
        if saved:
            if slot.position != saved.position or slot.item != saved.item or slot.quantity != saved.quantity:
                raise ValueError("The occupied slot does not match the pending start")
            self._take_start(saved.id)
            slot.id = saved.id
            slot.allocations = saved.allocations
            slot.kiln = saved.kiln
            slot.round_id = saved.round_id
            slot.duration = saved.duration
            slot.inputs = saved.inputs
            # An ignored click can delay the actual start. A manual decision
            # on a later visit must instead preserve the original time.
            slot.started = saved.started if manual else time.time()
            slot.finish_at = _batch_end(slot, (*self.slots, *self.frozen))
        else:
            self._bind_slot(slot, slot.kiln if kiln is None else kiln)
        self._record_slot(slot)

    def _record_slot(self, slot: Slot):
        self.slots.append(slot)
        self.running[slot.item] += slot.quantity
        self.next_check = min(s.finish_at for s in self.slots)
        self.stale = True
        self.last_verified = time.time()

    def retire_due(self, collected_at: float) -> bool:
        """Release batches whose estimated finish preceded a successful global harvest.

        A timed batch is evidence of a confirmed start, not of a backpack gain.
        Never manufacture inventory counts from these quantities.
        """
        finished = [slot for slot in self.slots if slot.finish_at <= collected_at]
        equipment = [
            req
            for req in self.equip_requests
            if req.in_flight and not req.needs_review and req.finish_at <= collected_at
        ]
        if not finished and not equipment:
            return False
        closed = Counter()
        for slot in finished:
            self.running[slot.item] -= slot.quantity
            if not self.running[slot.item]:
                del self.running[slot.item]
            closed.update(slot.allocations)
        self.slots = [s for s in self.slots if s.finish_at > collected_at]
        self.next_check = min((s.finish_at for s in self.slots), default=0)
        for request in self.requests:
            request.done += closed[request.id]
        open_rules = {r.rule_id for r in self.pending if r.rule_id}
        for request in self.requests:
            if request.rule_id and not request.remaining and request.rule_id not in open_rules:
                result = self.results.get(request.rule_id)
                if result and result.status == "queued":
                    result.status = "done"
        self._drop_completed()
        for request in equipment:
            self.finish_equipment(request.item)
        self.last_verified = time.time()
        self.stale = True
        return True

    def snapshot(self, counts, *, verified_only=False, reconcile_only=False):
        _validate_counts(counts)
        new = Counter(counts)
        self.delta = Counter()
        if self.updated:
            self.delta.update(new)
            self.delta.subtract(self.stock)
            # Older snapshots did not inspect the particle popup. The first
            # reading establishes a baseline, not a gain since the last visit.
            if not PARTICLE_IDS.issubset(self.stock) or not PARTICLE_IDS.issubset(new):
                for item in PARTICLE_IDS:
                    self.delta.pop(item, None)
            self.delta = Counter({k: v for k, v in self.delta.items() if v})
        self.stock = new
        self.updated = time.time()
        self.last_verified = self.updated
        self.stale = False
        if self.starting or self.slots or self.frozen:
            # A backpack delta cannot identify or confirm an individual start.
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
        self._drop_completed()

    def set_rules(self, rules: list[Rule]) -> None:
        """Move unchanged candidates with their rows; edited rows require a fresh check."""
        _validate_rules(rules)
        previous = {rule.rule_id: rule for rule in self.rules}
        retained = {r.rule_id for r in rules if r.enabled and previous.get(r.rule_id) == r}
        active = retained.intersection(self.candidates)
        self.candidates = [r.rule_id for r in rules if r.rule_id in active]
        for key in previous.keys() - retained:
            self.results.pop(key, None)
        self.issued = [key for key in self.issued if key in retained]
        self.rules = rules.copy()

    def matches_visit(self, previous: "TerminalState") -> bool:
        """A drag takes effect next round. Edits to any other evidence invalidate this visit."""
        if self.rules == previous.rules:
            return self == previous
        return (
            set(self.rules) == set(previous.rules)
            and set(self.candidates) == set(previous.candidates)
            and replace(self, rules=previous.rules, candidates=previous.candidates) == previous
        )

    def projected_stock(self, item: int, counts) -> int | None:
        """Only confirmed, still occupied slots add to the verified backpack."""
        outputs = set(output_ids(item))
        if counts is None or counts is self.stock:
            if not self.updated or self.stale:
                return None
            # Only a completed inventory can treat absent stacks as zero.
            counts = self.stock
        elif not outputs.issubset(counts):
            return None
        expected = 0
        for slot in self.slots:
            products = output_ids(slot.item)
            # A preference accepts every grade. The reverse is not guaranteed.
            if outputs.issuperset(products):
                expected += slot.quantity
        return max(0, stock_count(counts, item) + expected - stock_count(self.delivery, item))

    def replenish(self, issued: set[str], *, counts=None, check_only: bool = False):
        """A passive check refreshes results without authorizing any new start."""
        _validate_rules(self.rules)
        if counts is not None:
            _validate_counts(counts)
            if counts:
                self.last_verified = time.time()
                if self.updated and any(self.stock[k] != n for k, n in counts.items()):
                    self.stale = True
        candidates = []
        for rule in self.rules:
            key = rule.rule_id
            if not rule.enabled or (not check_only and key in issued and key not in self.candidates):
                continue
            if self.is_frozen(rule.item):
                result = RuleResult("review", building=rule.building)
            elif rule.target_stock is None:
                result = RuleResult("pending", building=rule.building)
            elif (available := self.projected_stock(rule.item, counts)) is None:
                result = RuleResult("unknown", building=rule.building)
            else:
                gap = max(0, rule.target_stock - available)
                status = "stock" if not gap else "minimum" if gap < rule.min_order_quantity else "ready"
                result = RuleResult(status, gap, rule.building)
            self.results[key] = result
            if not check_only and result.status in ("pending", "ready"):
                candidates.append(key)
                issued.add(key)
        self.candidates = candidates

    def _resize_board_request(self, item, quantity, kiln):
        """Preserve the receipt identity on a re-read. Never reassign a cancelled batch."""
        current = [r for r in self.pending if r.source == "board" and r.item == item]
        for req in current:
            keep = min(quantity, req.remaining) if req.kiln == kiln else 0
            quantity -= keep
            req.quantity = req.done + req.unreceived + keep
            for slot in (*self.slots, *self.pending_starts):
                bound = min(keep, slot.allocations.pop(req.id, 0))
                if bound:
                    slot.allocations[req.id] = bound
                    keep -= bound
        self._drop_completed()
        if quantity:
            self.request(item, quantity, "board", kiln=kiln)

    def order(self, targets, *, kiln, followup: Iterable[Order] = (), counts=None):
        """Reserve the board's full demand but issue only the uncovered quantities."""
        _validate_counts(targets)
        if counts is not None:
            _validate_counts(counts)
            if not targets.keys() <= counts.keys():
                raise ValueError("Missing current count for order")
        if self.uncertain or (self.running and (not self.slots or counts is None)):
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

    @property
    def particle_total(self) -> int | None:
        """Only a complete backpack snapshot can establish a zero balance."""
        if not self.updated or self.stale or not PARTICLE_IDS.issubset(self.stock):
            return None
        return sum(self.stock[item] for item in PARTICLE_IDS)

    def schedule(self, particles=None, *, delivery_kiln=None):
        # Only a planning copy is debited. Keep the scanned amounts intact for the next delta.
        available = self.stock - self.delivery
        frozen = self.frozen_outputs
        if particles is None:
            particles = self.particle_total
        if particles is not None:
            available[PARTICLES] = particles
        if delivery_kiln is not None:
            # A finite board run may use a matching manual request but must not
            # build unrelated items or exceed the amount still needed for delivery.
            missing = self.delivery - self.stock
            targets = [Order(item, count) for item, count in missing.items()]
            return plan_items(targets, available, kiln=delivery_kiln, frozen=frozen)
        plan = Plan()
        # Plan whole groups when possible so flexible ingredients never take a
        # mandatory stack. A blocked request must not starve independent work.
        # The per-request fallback must give fixed ingredients the same
        # precedence as the combined plan, even if another request is blocked.
        pending = sorted(self.fixed_orders(self.stock), key=lambda row: row[0].item in FOOD_PRIORITIES)
        groups = [(r.kiln, [Order(r.item, share + rest)]) for r, share, rest in pending]
        if groups and len({kiln for kiln, _ in groups}) == 1:
            combined = plan_items(
                [o for _, orders in groups for o in orders], available, kiln=groups[0][0], frozen=frozen
            )
            if not combined.missing:
                return combined
        for kiln, orders in groups:
            part = plan_items(orders, available, kiln=kiln, frozen=frozen)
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
        used = self.schedule().used
        available = self.stock - self.delivery - used
        if (particles := self.particle_total) is not None:
            available[PARTICLES] = max(0, particles - used[PARTICLES])
        return plan_items([Order(item, quantity)], available, kiln=kiln, frozen=self.frozen_outputs)

    def cancel_pending(self):
        self.candidates.clear()
        for req in self.requests:
            self.results.pop(req.id, None)
        self.requests.clear()
        for request in self.equip_requests.copy():
            self.remove_equipment_request(request.item)
        if not self.slots:
            self.running.clear()
            self.next_check = 0
        for slot in self.slots:
            slot.allocations.clear()
        for slot in self.pending_starts:
            slot.allocations.clear()
        if not self.starting:
            self.uncertain.clear()
        self.delivery.clear()
        self.delivery_orders.clear()
        self.deliver_after = 0
        self.delivery_kiln = False
        self.issued.clear()
        self.stale = True


def _valid_duration(value):
    return type(value) is int and 0 < value < 86400


def _batch_end(slot, preceding):
    # The game processes a building's queue in order, in parallel with
    # other buildings. An empty queue starts immediately.
    available = max(
        (s.finish_at for s in preceding if slot.index and (s.building, s.instance) == (slot.building, slot.instance)),
        default=0,
    )
    return max(slot.started, available) + slot.duration


def _validate_counts(counts):
    if any(type(k) is not int or k not in BACKPACK_ITEMS or type(v) is not int or v < 0 for k, v in counts.items()):
        raise ValueError("Invalid inventory")


def _counts(values):
    return Counter({int(k): v for k, v in values.items()})


def _valid_amount(n):
    return type(n) is int and 0 < n <= MAX_QUANTITY


def _valid_building(item: int, building: str) -> bool:
    return isinstance(building, str) and (not building or HomeBuilding(building) in TERMINAL_RECIPES[item].buildings)


def _validate_rules(rules: list[Rule]):
    if not isinstance(rules, list):
        raise ValueError("Invalid terminal rules")
    seen = set()
    for rule in rules:
        if (
            not isinstance(rule, Rule)
            or not isinstance(rule.rule_id, str)
            or not rule.rule_id.strip()
            or rule.rule_id in seen
            or type(rule.item) is not int
            or rule.item not in TERMINAL_RECIPES
            or type(rule.enabled) is not bool
            or not _valid_building(rule.item, rule.building)
            or not _valid_amount(rule.min_order_quantity)
            or (
                rule.target_stock is not None
                and (not _valid_amount(rule.target_stock) or rule.min_order_quantity > rule.target_stock)
            )
        ):
            raise ValueError("Invalid terminal rule")
        seen.add(rule.rule_id)


def _compatible(request: Request, slot: Slot) -> bool:
    return (
        request.item == slot.item
        and (slot.kiln is None or slot.kiln == request.kiln)
        and (not request.building or slot.building == request.building)
    )


def _validate_allocations(slot: Slot, requests: dict[str, Request], allocated: Counter[str]):
    for key, qty in slot.allocations.items():
        req = requests.get(key)
        if req is None or not _compatible(req, slot) or not _valid_amount(qty):
            raise ValueError("Invalid request allocation")
        if req.rule_id and (qty != slot.quantity or qty != req.remaining):
            raise ValueError("Replenishment batch must own its full slot")
        allocated[key] += qty
        if allocated[key] > req.remaining:
            raise ValueError("Allocated more than requested")
    if sum(slot.allocations.values()) > slot.quantity:
        raise ValueError("Allocated more than started")


def _validate_receipts(state: TerminalState):
    requests = {req.id: req for req in state.requests}
    orders = (*state.requests, *state.equip_requests)
    if (
        len({r.id for r in orders}) != len(orders)
        or len({r.order_index for r in orders}) != len(orders)
        or any(
            not isinstance(r.id, str) or not r.id or type(r.order_index) is not int or r.order_index < 0 for r in orders
        )
    ):
        raise ValueError("Invalid terminal request identity or order")
    slots = [*state.slots, *state.frozen]
    if state.starting:
        if state.uncertain != {state.starting.item: state.starting.quantity}:
            raise ValueError("Invalid pending start")
        slots.append(state.starting)
    allocated = Counter()
    if len({row.id for row in slots}) != len(slots):
        raise ValueError("Invalid terminal batch identities")
    for row in slots:
        if (
            not isinstance(row.id, str)
            or not row.id
            or not isinstance(row.round_id, str)
            or not isinstance(row.instance, str)
            or (row.kiln is not None and type(row.kiln) is not bool)
            or type(row.item) is not int
            or row.item not in TERMINAL_RECIPES
            or not _valid_amount(row.quantity)
            or not _valid_duration(row.duration)
            or type(row.index) is not int
            or not 0 <= row.index < 4
            or HomeBuilding(row.building) not in TERMINAL_RECIPES[row.item].buildings
            or not all(type(v) in (float, int) and math.isfinite(v) and v >= 0 for v in (row.started, row.finish_at))
            or row.finish_at < row.started + row.duration
            or not isinstance(row.allocations, dict)
            or any(
                type(key) is not int or (key != PARTICLES and key not in BACKPACK_ITEMS) or not _valid_amount(cost)
                for key, cost in row.inputs
            )
        ):
            raise ValueError("Invalid terminal slot")
        _validate_allocations(row, requests, allocated)
    protected = set()
    for slot in state.pending_starts:
        products = output_ids(slot.item)
        if not protected.isdisjoint(products):
            raise ValueError("Overlapping pending production starts")
        protected.update(products)
    if any(r.source == "rule" and allocated[r.id] != r.remaining for r in state.requests):
        raise ValueError("Unbound replenishment batch")


def _legacy_equipment(data, first_index: int) -> list[EquipRequest]:
    """Read piece targets for display, retaining forge evidence but no inventory baseline."""
    stock = data["equip_stock"]
    if (
        not isinstance(stock, dict)
        or len({int(k) for k in stock}) != len(stock)
        or any(int(k) not in EQUIPMENT_TARGETS_BY_ID or type(v) is not int or v < 0 for k, v in stock.items())
    ):
        raise ValueError("Invalid legacy equipment inventory")
    requests = []
    for index, row in enumerate(data["equip_requests"], first_index):
        baseline = row.get("baseline")
        done = row.get("done", 0)
        current = row.get("current", 0)
        if (
            type(done) is not int
            or not 0 <= done <= row["quantity"]
            or (baseline is not None and (type(baseline) is not int or baseline < 0))
            or type(current) is not int
            or current < 0
            or type(row.get("checked", False)) is not bool
        ):
            raise ValueError("Invalid legacy equipment request")
        # v3/v4 kept one row per item. A read must be repeatable before the
        # first edit, including the compare-and-save check after a game action.
        identity = f"ok-ap/home/{data['account']}/equipment/{row['item']}"
        request = EquipRequest(
            row["item"],
            row["quantity"],
            id=uuid5(NAMESPACE_URL, identity).hex,
            order_index=index,
            legacy=True,
            started=row.get("started", 0),
            in_flight=row.get("in_flight", 0),
            recipe=row.get("recipe", ""),
            status=row.get("status", ""),
        )
        if request.needs_review:
            request.pending_id = uuid5(NAMESPACE_URL, identity + "/pending").hex
            request.pending_count = request.in_flight
        requests.append(request)
    return requests


def _load_batches(data):
    """Convert old, already submitted rows once. Old review flags concerned collection only."""
    legacy = data["version"] < 6

    def batch(row):
        if not legacy:
            values = row.copy()
            if data["version"] >= 7:
                if not isinstance(row["inputs"], list) or not row.get("id"):
                    raise ValueError("Invalid production receipt")
                values["inputs"] = tuple(tuple(pair) for pair in row["inputs"])
            else:
                values.pop("inputs", None)
            return Slot(**values)
        values = {k: v for k, v in row.items() if k not in ("observed", "review", "sole_station", "baseline", "inputs")}
        values["duration"] = TERMINAL_RECIPES[row["item"]].seconds * row["quantity"]
        return Slot(**values)

    slots = [batch(row) for row in data["slots"]]
    starting = batch(data["starting"]) if data["starting"] else None
    if legacy:
        preceding = []
        for slot in sorted(slots, key=lambda s: s.index):
            slot.finish_at = _batch_end(slot, preceding)
            preceding.append(slot)
        if starting:
            starting.finish_at = _batch_end(starting, preceding)
    frozen = [batch(row) for row in data["frozen"]] if data["version"] >= 7 else []
    return slots, starting, frozen


def _legacy_forge_times(requests):
    end = 0
    for request in sorted(requests, key=lambda r: r.started_at):
        recipe = FORGING_RECIPES.get(request.recipe)
        if not recipe:
            continue
        count = request.in_flight - request.pending_count
        if count and request.started_at:
            end = max(end, request.started_at) + recipe.seconds * count
            request.finish_at = end
        if request.pending_count:
            request.pending_duration = recipe.seconds * request.pending_count


def _validate_equipment(requests: list[EquipRequest]):
    if len({r.item for r in requests}) != len(requests):
        raise ValueError("Duplicate equipment request")
    batches = set()
    for request in requests:
        if (
            type(request.item) is not int
            or request.item not in EQUIPMENT_TARGETS_BY_ID
            or type(request.quantity) is not int
            or not MIN_EQUIP_QUANTITY <= request.quantity <= MAX_EQUIP_QUANTITY
            or type(request.legacy) is not bool
            or type(request.cancelled) is not bool
            or type(request.started) is not int
            or request.started < 0
            or type(request.started_at) not in (int, float)
            or not math.isfinite(request.started_at)
            or request.started_at < 0
            or any(
                type(t) not in (int, float) or not math.isfinite(t) or t < 0
                for t in (request.finish_at, request.pending_at, request.frozen_finish_at)
            )
            or (
                request.frozen_finish_at
                and (
                    not request.pending_id
                    or not request.pending_duration
                    or request.frozen_finish_at < request.pending_at + request.pending_duration
                )
            )
            or type(request.pending_duration) is not int
            or (request.pending_count and not request.legacy and not _valid_duration(request.pending_duration))
            or (not request.pending_count and (request.pending_at or request.pending_duration))
            or not isinstance(request.round_id, str)
            or not isinstance(request.recipe, str)
            or not isinstance(request.status, str)
            or type(request.in_flight) is not int
            or not 0 <= request.in_flight <= 4
            or not isinstance(request.pending_id, str)
            or not isinstance(request.previous_recipe, str)
            or type(request.pending_count) is not int
            or not 0 <= request.pending_count <= request.in_flight
            or (not request.legacy and request.started + request.pending_count > request.quantity)
            or bool(request.pending_id) != (request.status == FORGE_REVIEW)
            or (not request.pending_id and (request.pending_count or request.previous_recipe))
            or (request.pending_id and not request.pending_count and not request.legacy)
            or request.pending_id in batches
        ):
            raise ValueError("Invalid equipment request")
        if request.pending_id:
            batches.add(request.pending_id)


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
            return TerminalState(account=self._owner), None, TERMINAL_VERSION
        data = self._parse(raw)
        state = self._decode(data)
        self._check_owner(state.account)
        return state, raw, data["version"]

    def _check_owner(self, account: str):
        if account != self._owner:
            raise LedgerConflictError("Home ledger account mismatch")

    @staticmethod
    def _decode(data):
        try:
            if (
                not isinstance(data, dict)
                or type(data.get("version")) is not int
                or data["version"] not in (3, 4, 5, 6, TERMINAL_VERSION)
            ):
                raise ValueError("Invalid terminal file")
            # Version 3 already has durable request IDs and slot evidence.
            # Ignore its fixed-quantity rule settings and per-item trigger list.
            old_rules = data["version"] == 3
            old_units = data["version"] < 5
            if data["version"] >= 7 and (
                type(data["prepare_inventory"]) is not bool or not isinstance(data["frozen"], list)
            ):
                raise ValueError("Invalid terminal settings or pending starts")
            rules = [] if old_rules else data["rules"]
            if not isinstance(rules, list) or any(row.keys() != Rule.__dataclass_fields__.keys() for row in rules):
                raise ValueError("Invalid terminal rule fields")
            if not isinstance(data["equip_requests"], list) or not isinstance(data["requests"], list):
                raise ValueError("Invalid terminal data")
            requests = [Request(**r) for r in data["requests"]]
            if old_units:
                for index, request in enumerate(requests):
                    request.order_index = index
                equip_requests = _legacy_equipment(data, len(requests))
            else:
                equipment_fields = set(EquipRequest.__dataclass_fields__)
                if data["version"] < 7:
                    equipment_fields.remove("frozen_finish_at")
                if data["version"] == 5:
                    equipment_fields.difference_update(("pending_at", "pending_duration", "finish_at"))
                if (
                    "equip_stock" in data
                    or any("order_index" not in row for row in data["requests"])
                    or any(row.keys() != equipment_fields for row in data["equip_requests"])
                ):
                    raise ValueError("Invalid terminal request fields")
                equip_requests = [EquipRequest(**r) for r in data["equip_requests"]]
            if data["version"] < 6:
                _legacy_forge_times(equip_requests)
            _validate_equipment(equip_requests)
            if any("id" not in row for key in ("slots", "requests") for row in data[key]) or (
                data["starting"] is not None and not data["starting"].get("id")
            ):
                raise ValueError("Missing terminal record ID")
            slots, starting, frozen = _load_batches(data)
            state = TerminalState(
                updated=data["updated"],
                slots=slots,
                starting=starting,
                frozen=frozen,
                prepare_inventory=data["prepare_inventory"] if data["version"] >= 7 else True,
                last_verified=data["last_verified"],
                delivered=_counts(data["delivered"]),
                delivery_kiln=data["delivery_kiln"],
                next_check=min((s.finish_at for s in slots), default=0),
                issued=[] if old_rules else data["issued"],
                account=data["account"],
                deliver_after=data["deliver_after"],
                delivery_orders=[Order(**row) for row in data["delivery_orders"]],
                equip_requests=equip_requests,
                stale=data["stale"],
                rules=[Rule(**row) for row in rules],
                candidates=[] if old_rules else data["candidates"],
                results={} if old_rules else {key: RuleResult(**result) for key, result in data["results"].items()},
                requests=requests,
                **{key: _counts(data[key]) for key in ("stock", "delta", "running", "uncertain", "delivery")},
            )
            try:
                # The GUI formats this value using the local system clock.
                time.localtime(state.updated)
                time.localtime(state.last_verified)
            except (OSError, OverflowError, TypeError, ValueError) as error:
                raise ValueError("Invalid terminal timestamp") from error
            _validate_rules(state.rules)
            candidates = set(state.candidates)
            if (
                not isinstance(state.candidates, list)
                or state.candidates != [r.rule_id for r in state.rules if r.enabled and r.rule_id in candidates]
                or any(
                    not isinstance(key, str)
                    or not key
                    or result.status not in RESULT_STATUSES
                    or type(result.quantity) is not int
                    or result.quantity < 0
                    or not isinstance(result.building, str)
                    or not isinstance(result.detail, str)
                    for key, result in state.results.items()
                )
            ):
                raise ValueError("Invalid terminal rule check")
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
                or type(state.stale) is not bool
                or type(state.deliver_after) is not int
                or state.deliver_after < 0
                or len(state.delivery_orders) > 15
                or (state.delivery_orders and reserved != state.delivery)
                or state.deliver_after not in (0, len(state.delivery_orders))
                or not isinstance(state.account, str)
                or not isinstance(state.issued, list)
                or any(not isinstance(k, str) or not k for k in state.issued)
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
                    type(r.item) is not int
                    or r.item not in TERMINAL_RECIPES
                    or (r.source == "board" and r.item in FOOD_PRIORITIES)
                    or type(r.quantity) is not int
                    or type(r.done) is not int
                    or type(r.unreceived) is not int
                    or type(r.kiln) is not bool
                    or r.quantity <= 0
                    or not 0 <= r.done <= r.quantity
                    or not 0 <= r.unreceived <= r.quantity - r.done
                    or not isinstance(r.owner, str)
                    or not isinstance(r.rule_id, str)
                    or (r.rule_id and r.source != "rule")
                    or not _valid_building(r.item, r.building)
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
            ):
                raise ValueError("Invalid terminal data")
            if old_rules:
                # A fixed rule is no longer an instruction to spend materials.
                # Preserve only the portion that already has a receipt.
                bound = Counter()
                for slot in (*state.slots, *state.pending_starts):
                    bound.update(slot.allocations)
                for request in state.requests:
                    if request.source == "rule":
                        request.quantity = request.done + min(request.remaining, bound[request.id])
            _validate_receipts(state)
            state._drop_completed()
            if old_units:
                # Preview results can still be displayed, but a past check
                # cannot authorize production or suppress a new evaluation.
                state.candidates.clear()
                state.issued.clear()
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
        _validate_rules(state.rules)
        data = {
            "version": TERMINAL_VERSION,
            "account": state.account,
            "issued": state.issued,
            "slots": [asdict(row) for row in state.slots],
            "frozen": [asdict(row) for row in state.frozen],
            "prepare_inventory": state.prepare_inventory,
            "starting": asdict(state.starting) if state.starting else None,
            "last_verified": state.last_verified,
            "delivered": state.delivered,
            "delivery_kiln": state.delivery_kiln,
            "next_check": state.next_check,
            "deliver_after": state.deliver_after,
            "delivery_orders": [asdict(order) for order in state.delivery_orders],
            "updated": state.updated,
            "stale": state.stale,
            "rules": [asdict(r) for r in state.rules],
            "candidates": state.candidates,
            "results": {key: asdict(result) for key, result in state.results.items()},
            "requests": [asdict(r) for r in state.requests],
            "stock": state.stock,
            "delta": state.delta,
            "running": state.running,
            "uncertain": state.uncertain,
            "delivery": state.delivery,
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
            state, previous, version = self._read_current()
            yield state
            self._check_owner(state.account)
            encoded = self._encode(state)
            if previous is not None and version < TERMINAL_VERSION:
                self._backup(version, previous)
            if self._read_bytes(self.path) != previous:
                raise LedgerConflictError("Home ledger changed during edit")
            self._replace(self.path, encoded)

    def _backup(self, version: int, previous: bytes):
        """Keep the original terminal file before the first successful rewrite."""
        backup = self.path.with_suffix(f".v{version}.bak")
        if backup.exists():
            if backup.read_bytes() == previous:
                return
            backup = self.path.with_suffix(f".v{version}.{uuid4().hex}.bak")
        with backup.open("xb") as output:
            output.write(previous)
            output.flush()
            os.fsync(output.fileno())
        if backup.read_bytes() != previous:
            raise OSError("Home ledger backup failed verification")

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
