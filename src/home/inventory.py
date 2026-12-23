"""Bulk backpack reads shared by home orders, terminal planning, and equipment counting."""

from collections import Counter
from collections.abc import Callable, Mapping

import cv2
from cv2.typing import MatLike

from src.data.home_forging import EQUIPMENT_TARGETS, EquipmentTarget
from src.data.home_orders import BACKPACK_ITEMS, PARTICLE_IDS
from src.data.home_recipes import Item
from src.data.page import page_menu
from src.home.reading import HomeReadError, item_name, ratio, recognize
from src.image.home_inventory import (
    EQUIP_TABS,
    EQUIP_VIEWPORT_BOTTOM,
    TABS,
    active_equip_tab,
    active_tab,
    backpack_tab,
    backpack_visible,
    detect_overlap_rows,
    equip_rows,
    equip_scroll_ticks,
    equip_viewport_signature,
    grid,
    match_equip_cells,
    particle_pill_pos,
    particle_popup_left,
    particle_popup_visible,
    particle_slots,
)
from src.image.home_items import reference_frame
from src.image.loading_screen import loading_screen_visible
from src.image.stability import RegionSettle

COMPASS_NAMES = {1830001: "praise_compass", 1830002: "fertility_compass"}
PARTICLE_DISMISS_POS = (1912 / 1920, 1072 / 1080)
# Backpack grids use a virtual ScrollRect with ~1.5-2 pre-instantiated buffer rows.
# Chunking into 4-tick (~1 row) bursts spaced by 60ms lets the game spawn rows without Elastic rollback.
SCROLL_CHUNK_TICKS = 4
SCROLL_CHUNK_SLEEP = 0.06
ITEM_SAMPLE_BOTTOM = 912


def _tab_sample(image: MatLike, bottom: int) -> MatLike:
    return image[241:bottom:8, 265:1310:8]


class HomeInventory:
    def __init__(self, task) -> None:
        self.task = task

    def _scroll_page(self, ticks: int, tab: int, image: MatLike, *, equipment: bool = False) -> tuple[MatLike, bool]:
        bottom = EQUIP_VIEWPORT_BOTTOM if equipment else ITEM_SAMPLE_BOTTOM
        read = self._equipment_frame if equipment else self._tab_frame
        before = _tab_sample(image, bottom).copy()
        self.task.executor.check_enabled()
        self.task.scroll_relative(
            0.42,
            0.65,
            -ticks,
            after_sleep=0,
            step=SCROLL_CHUNK_TICKS,
            step_sleep=SCROLL_CHUNK_SLEEP,
        )
        settle = RegionSettle(before, self.task.active_time(), max_settle_mean=1.0)
        image = read(tab, settle=settle)
        return image, settle.bounced(_tab_sample(image, bottom))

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
        settle: RegionSettle | None,
    ) -> MatLike:
        x, y = tabs[target_id]
        next_click = 0.0
        last_target: tuple[int, int] | None = None
        for frame in self.task.loop(timeout, raise_if_time_out=False):
            if frame is None:
                if settle is not None:
                    settle.reset_baseline()
                continue
            image = reference_frame(frame)
            current = detect_active(image)
            other = detect_other(image) if current is None else None
            now = self.task.active_time()
            if current != target_id:
                if settle is not None:
                    settle.reset_baseline()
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
                sample = _tab_sample(image, sample_bottom)
                if settle is None:
                    # 打开页签只需确认连续停稳，滚动后还要给延迟输入留出时间。
                    settle = RegionSettle(sample, now, min_wait=0, max_settle_mean=1.0)
                if settle.update(sample, now):
                    return image
            self.task.sleep(0.05)
        raise HomeReadError(error_label)

    def _tab_frame(self, tab: int, *, select: bool = False, settle: RegionSettle | None = None) -> MatLike:
        return self._read_tab_frame(
            target_id=tab,
            tabs=TABS,
            other_tabs=EQUIP_TABS,
            detect_active=active_tab,
            detect_other=active_equip_tab,
            sample_bottom=ITEM_SAMPLE_BOTTOM,
            timeout=5 if select else 4,
            select=select,
            error_label=f"Backpack tab did not open: {tab}",
            settle=settle,
        )

    def _equipment_frame(self, slot: int, *, select: bool = False, settle: RegionSettle | None = None) -> MatLike:
        return self._read_tab_frame(
            target_id=slot,
            tabs=EQUIP_TABS,
            other_tabs=TABS,
            detect_active=active_equip_tab,
            detect_other=active_tab,
            sample_bottom=EQUIP_VIEWPORT_BOTTOM,
            timeout=6 if select else 4,
            select=select,
            error_label=f"Backpack equipment tab did not open: {slot}",
            settle=settle,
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

    def _read_tab(self, tab, image, unread, stock):
        previous = None
        ticks = 0
        misses = 0
        bounced = False
        for page, _ in enumerate(self.task.loop(45, yield_frame=False, raise_if_time_out=False)):
            signature = cv2.resize(image[235:919, 260:1320], (144, 90), interpolation=cv2.INTER_AREA)
            if previous is not None and cv2.absdiff(previous, signature).mean() < 1.5:
                misses += 1
                if bounced or misses >= 3:
                    self.task.log_debug(
                        f"Backpack tab {tab}: unchanged after {misses} scrolls of {ticks} ticks, ending tab"
                    )
                    return
                image, bounced = self._scroll_page(ticks, tab, image)
                continue
            misses = 0
            previous = signature
            cells, ticks = grid(image, tab)
            pending = [c for c in cells if not unread.isdisjoint(c.items)]
            counts = recognize(self.task, [cell.number(image) for cell in pending])
            if len(counts) != len(pending):
                raise HomeReadError(f"Incomplete backpack OCR results: {tab}")
            for cell, text in zip(pending, counts, strict=True):
                if len(cell.items) == 1 and text.isdecimal() and int(text):
                    key, quantity = cell.items[0], int(text)
                else:
                    key, quantity = self._inspect(cell, tab)
                # The bottom page can overlap a previous one. Each ID has one stack.
                if key in unread:
                    stock[key] = quantity
                    unread.remove(key)
            self.task.log_debug(
                f"Backpack tab {tab}, page {page + 1}: {len(cells)} home items, {len(pending)} unread, {ticks} ticks"
            )
            if not ticks or not unread:
                return
            image, bounced = self._scroll_page(ticks, tab, image)
        raise HomeReadError(f"Backpack tab {tab} did not settle")

    def _read_equip_tab(self, slot: int, image: MatLike, icon: str) -> int:
        total = 0
        prev_sig: MatLike | None = None
        prev_image: MatLike | None = None
        prev_rows: list[int] = []
        ticks = 0
        misses = 0
        bounced = False
        for page, _ in enumerate(self.task.loop(60, yield_frame=False, raise_if_time_out=False)):
            sig = equip_viewport_signature(image)
            if prev_sig is not None and cv2.absdiff(prev_sig, sig).mean() < 1.5:
                misses += 1
                if bounced or misses >= 3:
                    return total
                image, bounced = self._scroll_page(ticks, slot, image, equipment=True)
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
            image, bounced = self._scroll_page(ticks, slot, image, equipment=True)
        raise HomeReadError(f"Backpack equipment tab {slot} did not settle")

    def _particle_counts(self, image: MatLike) -> dict[int, int] | None:
        slots = particle_slots(image)
        if not slots:
            return None
        texts = recognize(self.task, [slot.number(image) for slot in slots])
        if len(texts) != len(slots):
            return None
        # Only a verified blank tail may stand for absent stacks. A visible zero is a real reading.
        counts = dict.fromkeys(PARTICLE_IDS, 0)
        for slot, text in zip(slots, texts, strict=True):
            pair = ratio(text)
            if not pair or not pair[0].isdecimal():
                return None
            counts[slot.item] = int(pair[0])
        return counts

    def _read_particles(self) -> dict[int, int]:
        next_click = 0.0
        settle = previous = None
        for frame in self.task.loop(6, raise_if_time_out=False):
            if frame is None or loading_screen_visible(frame):
                settle = previous = None
                continue
            image = reference_frame(frame)
            now = self.task.active_time()
            left = particle_popup_left(image)
            if left is None:
                settle = previous = None
                if now >= next_click and backpack_visible(image) and (pill := particle_pill_pos(image)):
                    self.task.executor.check_enabled()
                    self.task.click_relative(pill[0] / 1920, pill[1] / 1080, after_sleep=0, keep_cursor=True)
                    next_click = now + 0.75
                    continue
            else:
                sample = image[106:660:8, left : left + 590 : 8]
                if settle is None:
                    settle = RegionSettle(sample, now, min_wait=0, max_settle_mean=1.0)
                if settle.update(sample, now):
                    counts = self._particle_counts(image)
                    if counts is not None and counts == previous:
                        self._close_backpack(popup_only=True)
                        return counts
                    previous = counts
                    if counts is None:
                        settle.reset_baseline()
                else:
                    previous = None
            self.task.sleep(0.05)
        raise HomeReadError("Elemental particles popup did not become readable")

    def _close_backpack(self, *, popup_only: bool = False) -> None:
        next_move = 0.0
        for frame in self.task.loop(3 if popup_only else 5, raise_if_time_out=False):
            if frame is None or loading_screen_visible(frame):
                continue
            if not popup_only and self.task._ui_page_appear_in_frame(page_menu, frame):
                return
            image = reference_frame(frame)
            if particle_popup_visible(image):
                now = self.task.active_time()
                if now >= next_move:
                    self.task.executor.check_enabled()
                    self.task.move_relative(*PARTICLE_DISMISS_POS)
                    next_move = now + 0.4
                    continue
            elif backpack_visible(image):
                if popup_only:
                    return
                self.task.executor.check_enabled()
                self.task.send_key("esc", after_sleep=0.4)
                continue
            self.task.sleep(0.05)
        if popup_only:
            raise HomeReadError("Elemental particles popup did not close")
        raise HomeReadError("Could not close backpack")

    def scan(self) -> Counter[int]:
        """Read the particle popup and all five ordinary tabs in a single backpack visit."""
        self._open()
        try:
            stock = Counter(self._read_particles())
            for tab in TABS:
                image = self._tab_frame(tab, select=True)
                unread = {item for item in BACKPACK_ITEMS if backpack_tab(item) == tab}
                self._read_tab(tab, image, unread, stock)
        except HomeReadError as error:
            # Close even an unreadable popup, but never send cleanup inputs after cancellation.
            try:
                self._close_backpack()
            except HomeReadError as cleanup:
                error.add_note(str(cleanup))
            raise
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
