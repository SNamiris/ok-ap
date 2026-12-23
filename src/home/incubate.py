"""孵化桩补蛋。同一颗蛋的选择和开工逐帧核实，确认空位减少后再选下一颗。"""

import re
from unicodedata import normalize

from ok import WaitFailedException

from src.data.feature_list import FeatureList
from src.home.hatch import HatchCollector
from src.home.production import count_idle_slots
from src.home.reading import clean
from src.image.home_hatch import (
    Egg,
    egg_corner_clear,
    egg_selection_visible,
    egg_trait_rows,
    has_card_cost,
    scroll_position,
    visible_eggs,
)
from src.interaction.cloud_game import cloud_scroll_budget


class HatchIncubator(HatchCollector):
    MAX_EGG_SCROLLS = 18

    def __init__(self, task, *, include_special: bool = False):
        super().__init__(task)
        self.include_special = include_special
        self.started = 0
        self._occupied_prefix = 0
        self.exhausted = False

    def process_building(self) -> None:
        super().process_building()
        if self.exhausted:
            return
        # 只有本桩的蛋移到最前面。去掉本桩状态条和不孵的特殊蛋后，之前顺序放入的蛋仍占据列表前部。
        self._occupied_prefix = self.started
        frame, free = self._queue()
        for _ in range(free):
            if not (egg := self._select_next(frame, free)):
                self.exhausted = True
                break
            frame, free = self._queue(after_start=free, egg=egg)
            self.started += 1
            self.task.logger.info(f"孵化：已放入 {self.started} 颗，本桩剩余 {free} 个空位")

    def _queue(self, *, after_start: int | None = None, egg: Egg | None = None):
        """空位连续两帧恰好减少一个才记账。出现消耗弹窗或空位变化后不再点开始。"""
        task = self.task
        ctx = vars(task).get("queue_context")
        previous = None
        retry_at = 0.0
        submitted = False
        changed = False
        slot_changed = False
        for frame in task.loop(10, raise_if_time_out=False):
            if frame is None:
                previous = None
                continue
            if self.nav.on_building(frame, self.building) and not self._notice_visible(frame):
                free = count_idle_slots(task, frame)
                if (
                    free is not None
                    and free == previous
                    and (after_start is None or (submitted and free == after_start - 1))
                ):
                    if submitted and ctx:
                        ctx.pending_review = ""
                    return frame, free
                if after_start is not None and free is not None and free != after_start:
                    changed = slot_changed = True
                if (
                    egg is not None
                    and not changed
                    and free == previous == after_start
                    and task.active_time() >= retry_at
                    and self._ready(frame, egg)
                ):
                    # 输入后端可能先发出点击再抛异常。后续补点被拒绝也不能撤销前一次待核对。
                    if ctx and not submitted:
                        ctx.pending_review = task.tr("未能确认孵化已开始，已停止放入奇波蛋。")
                    if task.click(0.82, 0.838, after_sleep=0) is not False:
                        submitted = True
                    elif ctx and not submitted:
                        ctx.pending_review = ""
                    retry_at = task.active_time() + 1.5
                previous = free
            else:
                previous = None
                changed |= submitted
                if submitted and not slot_changed and (action := self._card_action(frame)):
                    task.click(action, after_sleep=0.5)
            task.sleep(0.12)
        if after_start is not None:
            raise WaitFailedException(task.tr("未能确认孵化已开始，已停止放入奇波蛋。"))
        raise WaitFailedException(task.tr("无法确认孵化桩的空位。"))

    def _scroll_eggs(self, position, free, *, top=False):
        attempts = 0
        ticks = 100 if top else -12
        timeout = 5 + cloud_scroll_budget(self.task, ticks, 3)
        for frame in self.task.loop(timeout, raise_if_time_out=False):
            if frame is None or not self.nav.on_building(frame, self.building) or self._notice_visible(frame):
                continue
            if count_idle_slots(self.task, frame) != free:
                continue
            current = scroll_position(frame)
            if current is None:
                continue
            if current <= 3 if top else current > position + 3:
                return frame
            if not top and attempts >= 3:
                return None
            self.task.scroll_relative(0.44, 0.49, ticks, after_sleep=0.4)
            attempts += 1
        raise WaitFailedException(self.task.tr("无法确认孵化桩的空位。"))

    def _select_next(self, frame, free: int) -> Egg | None:
        if (position := scroll_position(frame)) is not None and position > 3:
            frame = self._scroll_eggs(position, free, top=True)
        for page in range(self.MAX_EGG_SCROLLS + 1):
            position = scroll_position(frame)
            eggs = [e for e in visible_eggs(frame) if not e.busy and (self.include_special or not e.special)]
            for egg in eggs[self._occupied_prefix if page == 0 else 0 :]:
                if self._candidate(frame, egg) and self._preview(egg, free):
                    return egg
                if self.exhausted:
                    return None
                if page == 0:
                    self._occupied_prefix += 1
            if position is None or page == self.MAX_EGG_SCROLLS:
                break
            frame = self._scroll_eggs(position, free)
            if frame is None:
                break
        return None

    def _matches_text(self, frame, area, key):
        text = clean("".join(b.name for b in self.task.ocr(*area, frame=frame, threshold=0.6)))
        return any(re.search(p, text) for p in self.task.lang.home_production.matchers_for_all_locales(key))

    def _ready(self, frame, egg):
        return self._can_start(frame, egg) and self._allowed(frame, egg)

    def _candidate(self, frame, egg):
        return True

    def _allowed(self, frame, egg):
        return True

    def _can_start(self, frame, egg):
        return (
            any(
                e.selected
                and not e.busy
                and e.x == egg.x
                and abs(e.y - egg.y) < 4
                and e.special == egg.special
                and (self.include_special or not e.special)
                for e in visible_eggs(frame)
            )
            and has_card_cost(frame)
            and self._matches_text(frame, (0.774, 0.811, 0.875, 0.864), "start_hatching")
        )

    def _preview(self, egg: Egg, free: int) -> bool:
        """只在仍能定位到原格时点选，等到右页也显示可开工。"""
        task = self.task
        for frame in task.loop(4, raise_if_time_out=False):
            if frame is None or not self.nav.on_building(frame, self.building) or self._notice_visible(frame):
                continue
            if count_idle_slots(task, frame) != free:
                continue
            current = next((e for e in visible_eggs(frame) if e.x == egg.x and abs(e.y - egg.y) < 4), None)
            if current is None or current.special != egg.special:
                continue
            if current.busy or (current.special and not self.include_special):
                return False
            if not current.selected:
                task.click(current.x / 1920, current.y / 1080, after_sleep=0.35)
            elif not has_card_cost(frame):
                return False
            elif self._can_start(frame, egg):
                return self._allowed(frame, egg)
            task.sleep(0.12)
        raise WaitFailedException(task.tr("未能确认选中的奇波蛋可以孵化。"))

    def _card_action(self, frame):
        """正文可能被卡片图标分成两段。只在新帧同时读到消耗提示和勾选标记时返回确认。"""
        task = self.task
        confirm = task.find_one(
            FeatureList.confirm_button_2, box=task.box_of_screen(0.565, 0.58, 0.61, 0.65), frame=frame
        )
        if not confirm:
            return None
        check = task.find_one(
            [FeatureList.dialog_remember_uncheck, FeatureList.dialog_remember_check],
            box=task.box_of_screen(0.34, 0.494, 0.49, 0.534),
            frame=frame,
        )
        if not check:
            return None
        if not self._matches_text(frame, (0.27, 0.443, 0.73, 0.502), "hatch_card_prompt"):
            return None
        return confirm if check.name == FeatureList.dialog_remember_check else check


class SelectiveIncubator(HatchIncubator):
    """Keep the original 孵蛋 filter while using the common navigation and placement checks."""

    def __init__(self, task):
        # A healthy egg can have a colored corner. Only the aptitude badge is allowed.
        super().__init__(task, include_special=True)

    def _box(self, left, top, right, bottom):
        return self.task.box_of_screen(left / 2560, top / 1440, right / 2560, bottom / 1440)

    def _read(self, frame, region, *keys):
        patterns = [pattern for key in keys for pattern in self.task.lang.home.matchers_for_all_locales(key)]
        return self.task.ocr(box=self._box(*region), frame=frame, match=patterns)

    def _matches_name(self, name, key):
        return any(re.fullmatch(p, name) for p in self.task.lang.home.matchers_for_all_locales(key))

    def _name(self, frame, region, key):
        labels = self._read(frame, region, key, "egg_hatch_stop")
        if len(labels) != 1:
            return ""
        name = "".join(normalize("NFKC", labels[0].name).split()).rstrip(".。")
        if self._matches_name(name, "egg_hatch_stop"):
            self.exhausted = True
            return ""
        return name

    def _candidate(self, frame, egg):
        x, y = egg.x * 4 / 3, egg.y * 4 / 3
        return self._name(frame, (x - 77, y + 69, x + 77, y + 106), "egg_hatch_list")

    def _allowed(self, frame, egg):
        # Recompute relative to the detected nest. A scroll may leave a partial first row.
        x, y = egg.x * 4 / 3, egg.y * 4 / 3
        if not egg_selection_visible(self._box(x - 12, y - 63, x + 12, y - 46).crop_frame(frame)):
            return False
        prefix = self._candidate(frame, egg)
        if not prefix:
            return False
        title = self._name(frame, (1674, 275, 2268, 334), "egg_hatch_name")
        if not title.startswith(prefix):
            return False
        action = (1870, 1172, 2225, 1242)
        if self._read(frame, action, "egg_hatch_cancel") or len(self._read(frame, action, "egg_hatch_start")) != 1:
            return False
        healthy = self._matches_name(title, "egg_hatch_healthy_name")
        if not healthy and not egg_corner_clear(self._box(x + 24, y - 75, x + 65, y - 32).crop_frame(frame)):
            return False
        return self._traits_safe(frame, healthy)

    def _traits_safe(self, frame, healthy):
        descriptions = self._read(frame, (1660, 608, 2275, 745), "egg_hatch_plain_desc")
        if len(descriptions) != 1:
            return False
        y = descriptions[0].y * 1440 / frame.shape[0]
        if not 615 <= y <= (709 if healthy else 657):
            return False
        region = (1656, 554, 2270, y - 8)
        badge = self._box(1664, 554, 1788, y - 8)
        rows = egg_trait_rows(badge.crop_frame(frame))
        if rows is None or len(rows) != int(healthy) or self._read(frame, region, "egg_hatch_special"):
            return False
        labels = self.task.ocr(box=self._box(*region), frame=frame)
        if not healthy:
            return not labels
        aptitude = self._read(frame, region, "egg_hatch_aptitude")
        explanation = self._read(frame, region, "egg_hatch_aptitude_desc")
        if len(labels) != 2 or len(aptitude) != 1 or len(explanation) != 1:
            return False
        top, end = rows[0]
        return all(badge.y + top - 5 <= part.center()[1] <= badge.y + end + 5 for part in (*aptitude, *explanation))
