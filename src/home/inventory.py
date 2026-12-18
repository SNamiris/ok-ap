"""Bulk backpack reads shared by home orders, terminal planning, and equipment counting."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping

import cv2
from cv2.typing import MatLike

from src.data.home_forging import EQUIPMENT_TARGETS, EquipmentTarget
from src.data.home_orders import BACKPACK_ITEMS
from src.data.home_recipes import Item
from src.data.page import page_menu
from src.home.reading import HomeReadError, item_name, recognize
from src.image.home_inventory import (
    EQUIP_TABS,
    TABS,
    active_equip_tab,
    active_tab,
    backpack_tab,
    covered_last_row,
    detect_overlap_rows,
    equip_rows,
    equip_scroll_ticks,
    equip_viewport_signature,
    grid,
    match_equip_cells,
)
from src.image.home_items import reference_frame

COMPASS_NAMES = {1830001: "praise_compass", 1830002: "fertility_compass"}
# Backpack grids use a virtual ScrollRect with ~1.5-2 pre-instantiated buffer rows.
# Chunking into 4-tick (~1 row) bursts spaced by 60ms lets the game spawn rows without Elastic rollback.
SCROLL_CHUNK_TICKS = 4
SCROLL_CHUNK_SLEEP = 0.06


class HomeInventory:
    def __init__(self, task) -> None:
        self.task = task

    def _scroll_page(self, ticks: int, *, after_sleep: float) -> None:
        self.task.executor.check_enabled()
        self.task.scroll_relative(
            0.42,
            0.65,
            -ticks,
            after_sleep=after_sleep,
            step=SCROLL_CHUNK_TICKS,
            step_sleep=SCROLL_CHUNK_SLEEP,
        )

    def _open(self) -> int | None:
        if not self.task.ui_ensure(page_menu):
            raise HomeReadError("Game menu did not open")
        # The icon appears before the menu accepts input when leaving home.
        # Only click again if the same entry is still visible in a fresh frame.
        next_click = 0.0
        for frame in self.task.loop(5, raise_if_time_out=False):
            if frame is None:
                continue
            if self.task._ui_page_appear_in_frame(page_menu, frame):
                if self.task.active_time() >= next_click:
                    self.task.click(0.598, 0.902, after_sleep=0.25)
                    next_click = self.task.active_time() + 0.75
            else:
                ref = reference_frame(frame)
                if (tab := active_tab(ref)) is not None:
                    return tab
                if active_equip_tab(ref) is not None:
                    return None
            self.task.sleep(0.05)
        raise HomeReadError("Backpack did not open")

    def _read_tab_frame(
        self,
        *,
        target_id: int,
        tabs: Mapping[int, tuple[int, int]],
        other_tabs: Mapping[int, tuple[int, int]],
        detect_active: Callable[[MatLike], int | None],
        detect_other: Callable[[MatLike], int | None],
        sample_bottom: int,
        timeout: float,
        select: bool,
        error_label: str,
    ) -> MatLike:
        x, y = tabs[target_id]
        next_click = 0.0
        last_target: tuple[int, int] | None = None
        baseline: MatLike | None = None
        stable_since = 0.0
        for frame in self.task.loop(timeout, raise_if_time_out=False):
            if frame is None:
                baseline = None
                continue
            image = reference_frame(frame)
            current = detect_active(image)
            other = detect_other(image) if current is None else None
            now = self.task.active_time()
            if current != target_id:
                baseline = None
                current_y: int | None = None
                if current is not None:
                    current_y = tabs[current][1]
                elif other is not None:
                    current_y = other_tabs[other][1]
                if select and current_y is not None:
                    # Only switch categories from a recognized backpack tab (including equipment tabs).
                    target = (187, y) if current_y != y else (x, 190)
                    if target != last_target or now >= next_click:
                        self.task.click(target[0] / 1920, target[1] / 1080, after_sleep=0.23)
                        last_target = target
                        next_click = now + 0.75
            else:
                # Two consecutive captures may show the same animation frame.
                # Compare against a fixed sample throughout the settling interval.
                sample = image[241:sample_bottom:8, 265:1310:8]
                if baseline is None or cv2.absdiff(baseline, sample).mean() >= 1.0:
                    baseline = sample.copy()
                    stable_since = now
                elif now - stable_since >= 0.18:
                    return image
            self.task.sleep(0.05)
        raise HomeReadError(error_label)

    def _tab_frame(self, tab: int, *, select: bool = False) -> MatLike:
        return self._read_tab_frame(
            target_id=tab,
            tabs=TABS,
            other_tabs=EQUIP_TABS,
            detect_active=active_tab,
            detect_other=active_equip_tab,
            sample_bottom=912,
            timeout=5 if select else 4,
            select=select,
            error_label=f"Backpack tab did not open: {tab}",
        )

    def _equipment_frame(self, slot: int, *, select: bool = False) -> MatLike:
        return self._read_tab_frame(
            target_id=slot,
            tabs=EQUIP_TABS,
            other_tabs=TABS,
            detect_active=active_equip_tab,
            detect_other=active_tab,
            sample_bottom=865,
            timeout=6 if select else 4,
            select=select,
            error_label=f"Backpack equipment tab did not open: {slot}",
        )

    def _inspect(self, cell, tab):
        for frame in self.task.loop(4, raise_if_time_out=False):
            if frame is None:
                continue
            image = reference_frame(frame)
            if active_tab(image) != tab:
                continue
            current = next(
                (c for c in grid(image, tab)[0] if c.items == cell.items and c.x == cell.x and abs(c.y - cell.y) <= 3),
                None,
            )
            if current is None:
                continue
            if not current.selected(image):
                self.task.click(current.x / 1920, (current.y + 47) / 1080, after_sleep=0.35)
                continue
            key = cell.items[0]
            if len(cell.items) > 1:
                title = item_name("".join(b.name for b in self.task.ocr(0.711, 0.317, 0.929, 0.373, frame=frame)))
                match = [
                    k
                    for k in cell.items
                    if any(
                        item_name(s) == title
                        for s in self.task.lang.home_order.matchers_for_all_locales(COMPASS_NAMES[k])
                    )
                ]
                if len(match) != 1:
                    continue
                key = match[0]
            (text,) = recognize(self.task, [reference_frame(frame)[211:244, 1367:1500]])
            if text.isdecimal() and int(text):
                return key, int(text)
        raise HomeReadError(f"Unreadable item in backpack: {cell.items}")

    def _read_tab(self, tab, image, wanted, stock, *, verify_absence=False):
        previous = None
        last_row = None
        covered = True
        ticks = 0
        misses = 0
        for page, _ in enumerate(self.task.loop(45, yield_frame=False, raise_if_time_out=False)):
            if verify_absence and active_tab(image) != tab:
                raise HomeReadError(f"Backpack tab changed during read: {tab}")
            signature = cv2.resize(image[235:919, 260:1320], (144, 90), interpolation=cv2.INTER_AREA)
            if previous is not None and cv2.absdiff(previous, signature).mean() < 1.5:
                misses += 1
                if misses >= 3:
                    if verify_absence:
                        raise HomeReadError(f"Backpack scroll did not advance: {tab}")
                    return
                self._scroll_page(ticks, after_sleep=0.35)
                image = self._tab_frame(tab)
                continue
            misses = 0
            previous = signature
            cells, ticks = grid(image, tab)
            pending = [c for c in cells if not wanted.isdisjoint(c.items)]
            counts = recognize(self.task, [cell.number(image) for cell in pending])
            if len(counts) != len(pending):
                raise HomeReadError(f"Incomplete backpack OCR results: {tab}")
            for cell, text in zip(pending, counts, strict=True):
                if len(cell.items) == 1 and text.isdecimal() and int(text):
                    key, quantity = cell.items[0], int(text)
                else:
                    key, quantity = self._inspect(cell, tab)
                # The bottom page can overlap a previous one. Each ID has one stack.
                if key in wanted:
                    stock[key] = quantity
                    wanted.remove(key)
            self.task.log_debug(
                f"Backpack tab {tab}, page {page + 1}: {len(cells)} home items, {len(pending)} relevant"
            )
            if not wanted:
                return
            if verify_absence and covered:
                # Retain one row to detect skipped pages. A positive match stays usable after a gap.
                last_row = covered_last_row(image, cells, last_row, at_end=not ticks)
                covered = last_row is not None
                if covered and ticks:
                    ticks = max(1, ticks - SCROLL_CHUNK_TICKS)
            if not ticks:
                if verify_absence:
                    if not covered:
                        raise HomeReadError(f"Incomplete backpack coverage: {tab}, items {sorted(wanted)}")
                    stock.update(dict.fromkeys(wanted, 0))
                return
            self._scroll_page(ticks, after_sleep=0.19)
            image = self._tab_frame(tab)
        raise HomeReadError(f"Backpack tab {tab} did not settle")

    def _read_equip_tab(self, slot: int, image: MatLike, icon: str) -> int:
        total = 0
        prev_sig: MatLike | None = None
        prev_image: MatLike | None = None
        prev_rows: list[int] = []
        ticks = 0
        misses = 0
        for page, _ in enumerate(self.task.loop(60, yield_frame=False, raise_if_time_out=False)):
            sig = equip_viewport_signature(image)
            if prev_sig is not None and cv2.absdiff(prev_sig, sig).mean() < 1.5:
                misses += 1
                if misses >= 3:
                    return total
                self._scroll_page(ticks, after_sleep=0.35)
                image = self._equipment_frame(slot)
                continue
            misses = 0
            rows = equip_rows(image)
            if not rows:
                return total
            overlap_k = (
                detect_overlap_rows(prev_image, prev_rows, image, rows) if prev_image is not None and prev_rows else 0
            )
            new_rows = rows[overlap_k:]
            hits = match_equip_cells(image, icon, rows=new_rows)
            total += len(hits)
            self.task.log_debug(
                f"Backpack equip slot {slot}, page {page + 1}: "
                f"{len(rows)} rows (overlap {overlap_k}), +{len(hits)} hits (total {total})"
            )
            ticks = equip_scroll_ticks(image, rows)
            if not ticks:
                return total
            prev_sig = sig
            prev_image = image
            prev_rows = rows
            self._scroll_page(ticks, after_sleep=0.19)
            image = self._equipment_frame(slot)
        raise HomeReadError(f"Backpack equipment tab {slot} did not settle")

    def _close_backpack(self) -> None:
        for frame in self.task.loop(5, raise_if_time_out=False):
            if frame is None:
                continue
            if self.task._ui_page_appear_in_frame(page_menu, frame):
                return
            image = reference_frame(frame)
            if active_tab(image) is not None or active_equip_tab(image) is not None:
                self.task.send_key("esc", after_sleep=0.4)
        raise HomeReadError("Could not close backpack")

    def scan(self, items=None) -> Counter[int]:
        """Read all catalogued home items by default. Never visits equipment tabs."""
        wanted = set(BACKPACK_ITEMS if items is None else items)
        return self._scan(wanted, verify_absence=False)

    def read_counts(self, items: Iterable[int]) -> Counter[int]:
        """Read a specific set of ordinary stacks. Every requested ID has a confirmed value or the read fails."""
        if not isinstance(items, Iterable):
            raise HomeReadError("Missing list of backpack items")
        wanted = set()
        for item in items:
            if type(item) is not int or item not in BACKPACK_ITEMS:
                raise HomeReadError(f"Unknown backpack item: {item!r}")
            wanted.add(item)
        if not wanted or len(wanted) == len(BACKPACK_ITEMS):
            raise HomeReadError("Targeted backpack reads require a nonempty subset of items")
        return self._scan(wanted, verify_absence=True)

    def _scan(self, wanted: set[int], *, verify_absence: bool) -> Counter[int]:
        tabs = {backpack_tab(i) for i in wanted}
        stock: Counter[int] = Counter()
        if not tabs:
            return stock
        self._open()
        try:
            for tab in TABS:
                if tab in tabs:
                    image = self._tab_frame(tab, select=True)
                    group = {i for i in wanted if backpack_tab(i) == tab}
                    self._read_tab(tab, image, group, stock, verify_absence=verify_absence)
        finally:
            self.task.executor.check_enabled()
            self._close_backpack()
        return stock

    def count_equipment(
        self,
        target: EquipmentTarget | Item,
        *,
        slot: int | None = None,
    ) -> int:
        """Open the backpack, switch only to ``target``'s equipment slot tab, count matching pieces, and exit."""
        if isinstance(target, EquipmentTarget):
            item = target.item
            resolved_slot = target.slot if slot is None else slot
        else:
            item = target
            if slot is not None:
                resolved_slot = slot
            elif (known := EQUIPMENT_TARGETS.get(f"equip_{item.item_id}")) is not None:
                resolved_slot = known.slot
            else:
                raise ValueError(f"Equipment slot is required for unindexed item: {item}")

        if resolved_slot not in EQUIP_TABS:
            raise ValueError(f"Invalid equipment slot: {resolved_slot}")
        if not item.icon:
            raise ValueError(f"Equipment item has no icon: {item}")

        self._open()
        try:
            image = self._equipment_frame(resolved_slot, select=True)
            return self._read_equip_tab(resolved_slot, image, item.icon)
        finally:
            self._close_backpack()
