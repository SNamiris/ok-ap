"""Dispatch all buildings before waiting. A scheduler belongs to one execution only."""

import math
from dataclasses import replace
from itertools import combinations

from src.data.home_products import CONTINUOUS, HOME_PRODUCTS, MILL, ONCE, TARGET
from src.image.stability import hamming_distance
from src.tasks.home_orders.interface import OrderReadError
from src.tasks.home_production.handlers import handler_for
from src.tasks.home_production.models import TrackedSlot
from src.tasks.home_production.navigator import QUEUE_SLOT_COUNT, ProductionStation


class ProductionScheduler:
    def __init__(self, ui, progress=None):
        self.ui = ui
        self.progress = progress
        self._queues: dict[ProductionStation, list[TrackedSlot]] = {}
        self._blocked_stations: set[ProductionStation] = set()
        self._unavailable_recipes: set[tuple[ProductionStation, str]] = set()
        self._full = set()
        self._batch_limit = QUEUE_SLOT_COUNT

    def _require_station(self, frame, station):
        if self.ui._active_station != station or not self.ui._on_building(frame, station.building):
            raise OrderReadError("The production building changed")

    def _observe_at_station(self, frame, station):
        self._require_station(frame, station)
        return self.ui._observed_queue(frame)

    def _align_slots(self, station, observed, collected_index=None):
        previous = self._queues.get(station, [])
        if collected_index is None and not any(row.owned for row in previous):
            return [(None, slot, icon) for slot, icon in observed]

        compacted = collected_index is not None and len(observed) < len(previous)
        retained = []
        for indices in combinations(range(len(previous)), min(len(previous), len(observed))):
            if collected_index in indices:
                continue
            if any(
                row.slot.done < row.slot.total and (compacted or row.owned)
                for index, row in enumerate(previous)
                if index not in indices
            ):
                continue
            # Collecting a row moves those below it. The icon crop varies by position.
            if all(
                previous[index].matches(view, shifted=compacted and index != position)
                for position, (index, view) in enumerate(zip(indices, observed, strict=False))
            ):
                retained.append(indices)
        if not retained:
            raise OrderReadError("The recorded production slots could not be verified")
        for choices in zip(*retained, strict=True):
            if len(set(choices)) > 1:
                candidates = [previous[index] for index in choices]
                # Identical finished rows are interchangeable when their ownership agrees.
                if len({row.owned for row in candidates}) != 1 or any(
                    row.slot.done != row.slot.total for row in candidates
                ):
                    raise OrderReadError("The recorded production slots could not be verified")

        matched = {
            position: replace(previous[index], icon=observed[position][1])
            if compacted and index != position
            else previous[index]
            for position, index in enumerate(retained[0])
        }
        return [(matched.get(position), slot, icon) for position, (slot, icon) in enumerate(observed)]

    def _update_queue(self, station, aligned):
        self._queues[station] = [
            TrackedSlot(slot, old.icon, owned=True) if old is not None and old.owned else TrackedSlot(slot, icon)
            for old, slot, icon in aligned
        ]

    def _refresh_queue(self, station, collected_index=None):
        aligned = []
        has_free_slot = False
        before_count = len(self._queues.get(station, ()))

        def read(frame):
            nonlocal has_free_slot
            observation = self._observe_at_station(frame, station)
            if collected_index is not None and (
                not observation.has_free_slot or len(observation.slots) >= before_count
            ):
                return False
            aligned[:] = self._align_slots(station, observation.slots, collected_index)
            has_free_slot = observation.has_free_slot
            return True

        label = "a free slot after collection" if collected_index is not None else "recorded production slots"
        frame = self.ui._wait_view(read, label, timeout=4)
        self._update_queue(station, aligned)
        return frame, has_free_slot

    def _block_station(self, station, error):
        self._blocked_stations.add(station)
        details = f"{error} ({error.__cause__})" if error.__cause__ is not None else str(error)
        self.ui.log_warning(f"{station.building} / {station.number}: {details}")

    def _make_room(self, station):
        """Return a frame with a free slot, and whether collection changed inventory."""
        frame, has_free_slot = self._refresh_queue(station)
        collected = False
        for _ in range(QUEUE_SLOT_COUNT):
            queue = self._queues[station]
            index = next((i for i, row in enumerate(queue) if row.slot.done == row.slot.total), None)
            if index is None:
                break
            self.ui.click(*self.ui._collection_point(queue[index].slot))
            frame, has_free_slot = self._refresh_queue(station, collected_index=index)
            collected = True
        return (frame if has_free_slot else None), collected

    def _enqueue_on_station(self, entry, station):
        product = HOME_PRODUCTS[entry.product]
        handler = handler_for(self.ui, station.building)
        remaining = None if entry.quantity is None else entry.quantity - entry.scheduled
        may_have_started = False

        def queue_ready(frame):
            # This frame already shows the verified recipe.
            observation = self.ui._observed_queue(frame)
            self._update_queue(station, self._align_slots(station, observation.slots))
            return observation.has_free_slot

        def verify_recipe(frame):
            return handler.verify(station, entry, frame)

        def record_start(_actual):
            nonlocal may_have_started
            if self.progress:
                self.progress.save(pending=[entry.product, _actual])
            may_have_started = True

        def confirm(actual):
            before = self._queues[station]
            new_index = len(before)
            added = None
            candidate_icon = None
            stable_since = 0.0

            def check(frame):
                nonlocal added, candidate_icon, stable_since
                self._require_station(frame, station)
                observed = self.ui._observed_slot(frame, new_index)
                if observed is None or observed[0].total != actual:
                    candidate_icon = None
                    return False
                # The new row is readable before its product icon finishes fading in.
                _, icon = observed
                now = self.ui.active_time()
                if candidate_icon is None or hamming_distance(candidate_icon, icon) > 4:
                    candidate_icon = icon
                    stable_since = now
                    return False
                if now - stable_since < 0.5:
                    return False
                added = observed
                return True

            self.ui._wait_view(check, "new production slot")
            assert added is not None
            slot, icon = added
            entry.scheduled += actual
            before.append(TrackedSlot(slot, icon, owned=True))
            if self.progress:
                self.progress.save()

        try:
            actual = self.ui._enqueue_batch(
                remaining,
                verify=verify_recipe,
                before_start=record_start,
                queue_ready=queue_ready,
                after_start=confirm,
            )
            if actual == 0:
                self._mark_material_shortage(entry, station)
                return False
        except OrderReadError as exc:
            if may_have_started:
                entry.uncertain = True
                entry.reason = self.ui.tr("批次待核对")
                self._block_station(station, exc)
                if self.progress:
                    raise
                return False
            raise
        entry.reason = ""
        self.ui.log_info(
            f"Queued {station.building} / {station.number}: {product.name} x{actual} (remaining {remaining})"
        )
        return True

    def _mark_material_shortage(self, entry, station):
        entry.out_of_materials = True
        entry.reason = self.ui.tr("原材料不足以再制作 1 件")
        self.ui.log_info(
            f"{station.building} / {station.number}: {HOME_PRODUCTS[entry.product].name} has insufficient ingredients"
        )

    def _schedule_on_station(self, entry, station):
        handler = handler_for(self.ui, station.building)
        for _ in range(self._batch_limit):
            if not entry.needs_batch:
                return
            try:
                self.ui._open_station(station)
                frame, _ = self._make_room(station)
            except OrderReadError as exc:
                self._block_station(station, exc)
                entry.reason = self.ui.tr("无法读取建筑队列")
                return
            if frame is None:
                self._full.add(station)
                entry.reason = self.ui.tr("建筑忙碌")
                return
            try:
                frame = handler.select(station, entry.product, frame)
            except OrderReadError as exc:
                self._unavailable_recipes.add((station, entry.product))
                self.ui.log_warning(f"{entry.product} / {station.number}: {exc}")
                entry.reason = self.ui.tr("未找到产品")
                return
            if frame is not None:
                frame = handler.prepare(station, entry, frame)
            if frame is None or self.ui._has_red_ingredient_count(frame):
                self._mark_material_shortage(entry, station)
                return
            if not self._enqueue_on_station(entry, station):
                return

    def _dispatch(self, entry, stations):
        if not entry.needs_batch:
            return
        if not stations:
            entry.reason = self.ui.tr("未找到建筑")
            return
        if all(station in self._blocked_stations for station in stations):
            entry.reason = self.ui.tr("无法读取建筑队列")
            return
        for station in stations:
            if not entry.needs_batch:
                return
            if not self._can_visit(station, entry.product):
                continue
            if station in self._full:
                entry.reason = self.ui.tr("建筑忙碌")
                continue
            try:
                self._schedule_on_station(entry, station)
            except OrderReadError as exc:
                if entry.uncertain:
                    raise
                self._block_station(station, exc)
                entry.reason = self.ui.tr("无法核对制作数量")

    def _can_visit(self, station, product):
        return station not in self._blocked_stations and (station, product) not in self._unavailable_recipes

    def _can_wait_for_slot(self, station):
        queue = self._queues.get(station, ())
        return bool(queue) and (station in self._full or any(row.slot.done < row.slot.total for row in queue))

    def _pass(self, entries, stations):
        self._full.clear()
        # MAX mill rows rotate through available recipes. Other rows keep strict priority.
        rotate = [row for row in entries if row.building == MILL and row.quantity is None]
        for turn in range(QUEUE_SLOT_COUNT if len(rotate) > 1 else 1):
            for entry in entries:
                rotating = len(rotate) > 1 and entry in rotate
                if turn and not rotating:
                    continue
                self._batch_limit = 1 if rotating else QUEUE_SLOT_COUNT
                self._dispatch(entry, stations[entry.building])
                self.ui._publish_progress(entries)

    def run(self, entries, mode=ONCE, interval=15):
        self.ui._publish_progress(entries)
        stations = self.ui._discover_stations(tuple(dict.fromkeys(entry.building for entry in entries)))
        for _ in self.ui.loop(math.inf, yield_frame=False):
            self._pass(entries, stations)
            if mode == ONCE or any(e.uncertain for e in entries):
                return
            if mode == TARGET:
                if not any(
                    entry.needs_batch
                    and any(
                        self._can_visit(station, entry.product) and self._can_wait_for_slot(station)
                        for station in stations[entry.building]
                    )
                    for entry in entries
                ):
                    return
                self.ui.sleep(8)
            elif mode == CONTINUOUS:
                if not any(
                    not e.out_of_materials
                    and any(self._can_visit(station, e.product) for station in stations[e.building])
                    for e in entries
                ):
                    return
                self.ui.leave_building()
                self.ui.sleep(interval * 60)
                for entry in entries:
                    entry.scheduled = 0
                    entry.out_of_materials = False
                    entry.reason = ""
