"""Fill the available stations in one pass. The super queue owns future visits."""

from ok import WaitFailedException
from ok.task.exceptions import FinishedException, TaskDisabledException

from src.data.home_products import HOME_PRODUCTS, MILL
from src.home.execution import BatchStart
from src.home.reading import HomeReadError
from src.tasks.home_production.handlers import handler_for
from src.tasks.home_production.models import BatchResult
from src.tasks.home_production.navigator import QUEUE_SLOT_CENTERS, QUEUE_SLOT_COUNT, ProductionStation
from src.tasks.home_production.progress import PendingStart

MAX_COLLECTION_CLICKS = 5


class _CollectionUnconfirmed(HomeReadError):
    """The game did not acknowledge a collection on an occupied queue."""


class ProductionScheduler:
    def __init__(self, ui, progress=None, *, collect=True, start_guard=None):
        self.ui = ui
        self.progress = progress
        self.collect = collect
        self.start_guard = start_guard
        self._blocked_stations: dict[ProductionStation, str] = {}
        self._unavailable_recipes: set[tuple[ProductionStation, str]] = set()
        self._full = set()
        self._handlers = {}
        self._checked_station: ProductionStation | None = None
        self._batch_limit = QUEUE_SLOT_COUNT

    def _handler(self, building):
        if building not in self._handlers:
            self._handlers[building] = handler_for(self.ui, building)
        return self._handlers[building]

    def _require_station(self, frame, station):
        if self.ui._active_station != station or not self.ui._on_building(frame, station.building):
            raise HomeReadError("The production building changed")

    def _block_station(self, station, error):
        reason = (
            self.ui.tr("成品领取未确认")
            if isinstance(error, _CollectionUnconfirmed)
            else self.ui.tr("无法读取建筑队列")
        )
        self._blocked_stations[station] = reason
        details = f"{error} ({error.__cause__})" if error.__cause__ is not None else str(error)
        self.ui.log_warning(f"{station.building} / {station.number}: {reason} ({details})")
        return reason

    def _read_station(self, frame, station):
        try:
            return frame, self.ui._observed_queue(frame)
        except HomeReadError:
            # The title may appear before the queue. Retry once on a fresh frame.
            self.ui.sleep(0.15)
            frame = self.ui._next_production_frame()
            self._require_station(frame, station)
            return frame, self.ui._observed_queue(frame)

    def _make_room(self, station):
        frame, queue = self._read_station(self.ui._open_station(station), station)
        if not self.collect:
            # A collection click can claim multiple ready stacks at once.
            return frame if queue.free_slot is not None else None
        if self._checked_station == station and queue.free_slot is not None:
            return frame
        self._checked_station = station

        # Collect once on entry, then retry only while the queue is full and still collectible.
        for attempt in range(1, MAX_COLLECTION_CLICKS + 1):
            slot = queue.collectible
            if slot is None or (attempt > 1 and queue.free_slot is not None):
                break
            number = QUEUE_SLOT_CENTERS.index(slot.y) + 1
            self.ui.click(*self.ui._collection_point(slot), down_time=0.08, after_sleep=1)
            frame = self.ui._next_production_frame()
            self._require_station(frame, station)
            frame, queue = self._read_station(frame, station)
            self.ui.log_info(
                f"{station.building} / {station.number}: collect slot {number} ({slot.done}/{slot.total}), "
                f"attempt {attempt}: ready={queue.collectible is not None}, "
                f"free slot={queue.free_slot + 1 if queue.free_slot is not None else None}"
            )

        if queue.free_slot is not None:
            return frame
        if queue.collectible is not None:
            self.ui.screenshot(f"production_collection_{station.building}_{station.number}", frame=frame)
            raise _CollectionUnconfirmed(f"still ready after {MAX_COLLECTION_CLICKS} clicks: {queue.slots}")
        return None

    def _max_batch_size(self, frame, station, entry, index):
        # The row is already occupied. A failed read must never undo that confirmation.
        detail = ""
        try:
            slot = self.ui._observed_slot(frame, index)
            if slot is not None:
                return slot.total
        except (FinishedException, TaskDisabledException):
            raise
        except Exception as exc:
            detail = f" ({exc})"
        name = self.ui.tr(HOME_PRODUCTS[entry.product].name)
        self.ui.log_warning(
            f"{name} / {station.number} / #{index + 1}: "
            f"{self.ui.tr('已排产')} · {self.ui.tr('无法核对制作数量')}{detail}"
        )
        return None

    def _enqueue_on_station(self, entry, station):
        product = HOME_PRODUCTS[entry.product]
        handler = self._handler(station.building)
        remaining = None if entry.quantity is None else entry.quantity - entry.scheduled
        may_have_started = False
        attempt = BatchStart(self.ui)

        def verify_recipe(frame):
            return handler.verify(station, entry, frame)

        def record_start(actual):
            nonlocal may_have_started
            if self.progress:
                pending = [entry.product, actual]
                if attempt.slot is None:
                    self.progress.save(pending=pending)
                else:
                    start = PendingStart(
                        self.ui.current_account_id,
                        station.building,
                        station.number,
                        entry.product,
                        entry.quality,
                        attempt.slot,
                        actual,
                    )
                    self.progress.save(pending=pending, start=start)
            if self.start_guard is not None and attempt.slot is not None:
                self.start_guard.reserve(station, entry, attempt.slot, actual)
            may_have_started = True

        def confirm(actual, new_index):
            # Only the row that was explicitly idle at the click can earn progress.
            def check(frame):
                try:
                    self._require_station(frame, station)
                    if entry.quantity is None:
                        return attempt.confirm(frame, actual, occupied=self.ui._slot_occupied(frame, new_index))
                    slot = self.ui._observed_slot(frame, new_index)
                except HomeReadError:
                    attempt.stop_retry()
                    raise
                return attempt.confirm(frame, actual, occupied=slot is not None, total=slot.total if slot else None)

            frame = self.ui._wait_view(check, "new production slot")
            if new_index == QUEUE_SLOT_COUNT - 1:
                self._full.add(station)
            if entry.quantity is None:
                actual = self._max_batch_size(frame, station, entry, new_index)
            if actual is None:
                entry.count_incomplete = True
            else:
                entry.scheduled += actual
            if self.progress:
                self.progress.save()
            if self.start_guard is not None:
                self.start_guard.confirm(station, entry, new_index)
            self.ui.log_info(
                f"Queued {station.building} / {station.number}: {product.name} x{actual or '?'} (remaining {remaining})"
            )

        try:
            result = self.ui._enqueue_batch(
                remaining,
                verify=verify_recipe,
                before_start=record_start,
                after_start=confirm,
                attempt=attempt,
            )
            if result is BatchResult.FULL:
                self._full.add(station)
                entry.reason = self.ui.tr("建筑忙碌")
                return False
            if result is BatchResult.SHORTAGE:
                self._mark_material_shortage(entry, station)
                return False
        except (RuntimeError, TimeoutError, WaitFailedException) as exc:
            if may_have_started:
                entry.uncertain = True
                entry.reason = self.ui.tr("批次待核对")
                self.ui.log_warning(f"{entry.product} / {station.number}: {exc}")
                return False
            raise
        entry.reason = ""
        return True

    def _mark_material_shortage(self, entry, station):
        entry.out_of_materials = True
        entry.reason = self.ui.tr("原材料不足以再制作 1 件")
        self.ui.log_info(
            f"{station.building} / {station.number}: {HOME_PRODUCTS[entry.product].name} has insufficient ingredients"
        )

    def _schedule_on_station(self, entry, station):
        handler = self._handler(station.building)
        started = False
        for _ in range(self._batch_limit):
            if not entry.needs_batch:
                break
            try:
                frame = self._make_room(station)
            except (HomeReadError, TimeoutError, WaitFailedException) as exc:
                entry.reason = self._block_station(station, exc)
                break
            if frame is None:
                self._full.add(station)
                entry.reason = self.ui.tr("建筑忙碌")
                break
            reason = self.ui.tr("未找到产品")
            try:
                frame = handler.select(station, entry.product, frame)
                if frame is not None:
                    reason = self.ui.tr("无法核对原料品质")
                    frame = handler.prepare(station, entry, frame)
                if frame is None or self.ui._has_red_ingredient_count(frame):
                    self._mark_material_shortage(entry, station)
                    break
                reason = self.ui.tr("无法读取建筑队列") if entry.quantity is None else self.ui.tr("无法核对制作数量")
                if not self._enqueue_on_station(entry, station):
                    break
                started = True
            except (HomeReadError, TimeoutError, WaitFailedException) as exc:
                self._unavailable_recipes.add((station, entry.product))
                entry.reason = reason
                self.ui.log_warning(f"{entry.product} / {station.number}: {reason} ({exc})")
                break
            if station in self._full:
                if entry.needs_batch:
                    entry.reason = self.ui.tr("建筑忙碌")
                break
        return started

    def _dispatch(self, entry, stations):
        if not entry.needs_batch:
            return
        if not stations:
            entry.reason = self.ui.tr("未找到建筑")
            return
        for station in stations:
            if not entry.needs_batch:
                return
            if not self._can_visit(station, entry.product):
                continue
            if station in self._full:
                entry.reason = self.ui.tr("建筑忙碌")
                continue
            started = self._schedule_on_station(entry, station)
            if self._batch_limit == 1 and started:
                # Rotate recipes before moving on to another mill.
                return
        if entry.needs_batch and self._blocked_stations:
            for station in stations:
                if station in self._blocked_stations:
                    entry.reason = self._blocked_stations[station]
                    break

    def _can_visit(self, station, product):
        return station not in self._blocked_stations and (station, product) not in self._unavailable_recipes

    def _pass(self, entries, stations):
        self._full.clear()
        self._blocked_stations.clear()
        self._unavailable_recipes.clear()
        # Group references only. The original order indexes both UI rows and saved progress.
        groups = {}
        for index, entry in enumerate(entries):
            if entry.needs_batch:
                groups.setdefault(entry.building, []).append((index, entry))
        for building, rows in groups.items():
            available = stations[building]
            rotate = [item for item in rows if item[1].quantity is None] if building == MILL else []
            rotating = len(rotate) > 1 and bool(available)
            for turn in range(QUEUE_SLOT_COUNT * len(available) if rotating else 1):
                for index, entry in rotate if turn else rows:
                    self._batch_limit = 1 if rotating and entry.quantity is None else QUEUE_SLOT_COUNT
                    self._dispatch(entry, available)
                    self.ui._publish_progress(entries, index)
                    if entry.uncertain:
                        return
                if not rotating or not any(
                    row.needs_batch and station not in self._full and self._can_visit(station, row.product)
                    for _, row in rotate
                    for station in available
                ):
                    break

    def run(self, entries):
        self.ui._publish_progress(entries)
        buildings = tuple(dict.fromkeys(entry.building for entry in entries if entry.needs_batch))
        if not buildings:
            return
        stations = self.ui._discover_stations(buildings)
        self._checked_station = None
        self._pass(entries, stations)
