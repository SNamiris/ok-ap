"""料理铺按队列优先级连续排产，工位满或队列耗尽后结束。"""

from __future__ import annotations

from src.core.config_migration import kitchen_queue_with_quality
from src.core.detector import TemplateDetector
from src.data.feature_list import FeatureList
from src.data.page import page_home_building, page_main
from src.icons import Icons
from src.tasks.home_orders.interface import crop, is_workshop
from src.tasks.onetime.home_production_task import HomeProductionTask, _idle_positions

# 队列保存稳定的模板名。配方底色与右侧的食材品质是两套独立信息。
DISHES = {
    FeatureList.food_tomato_juice: "紫色 · 红茄汁",
    FeatureList.food_tomato_meatballs: "紫色 · 茄红肉丸",
    FeatureList.food_tomato_pasta: "紫色 · 浓郁茄汁烩面",
    FeatureList.food_harvest_blessing: "紫色 · 丰获恩典",
    FeatureList.food_pumpkin_jack_cake: "紫色 · 南瓜杰克蛋糕",
    FeatureList.food_pearl_mashed_potatoes: "紫色 · 珍珠薯泥",
    FeatureList.food_warm_stew: "金色 · 暖洋洋炖菜",
    FeatureList.food_golden_wheat_ham_sandwich: "金色 · 金麦腿扒千层",
}

_TITLE = (0.046, 0.15, 0.182, 0.196)
_RECENT = (0.291, 0.169)
_ALL = (0.366, 0.169)
_GRID = (0.248, 0.224, 0.633, 0.865)
_DETAIL = (0.655, 0.186, 0.765, 0.225)
_PREFERENCE = (0.638, 0.490, 0.736, 0.523)
_TOGGLE = (2612 / 3840, 1095 / 2160)  # 「优先高/低品质食材」中第三个字的中心
_MAX = (0.865, 0.754)
_MAX_CONSECUTIVE_FAILURES = 2


class HomeKitchenTask(HomeProductionTask):
    config_value_migrations = {"料理队列": kitchen_queue_with_quality}
    MAX_BUILDINGS = 1
    # 滚到末尾时料理铺在最下排，图标底部约在屏幕高度的 81%。
    ROW_BOUNDARIES = (0.12, 0.85)
    building_feature = FeatureList.home_building_kitchen

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "料理生产"
        self.description = "在料理铺按顺序制作料理，工位满或队列执行一遍后结束。"
        self.icon = Icons.Task
        self.default_config = {"料理队列": []}
        self.config_type = {
            "料理队列": {
                "type": "kitchen_queue",
                "options_provider": self.choices,
                "option_labels": {"high": "优先高品质", "low": "优先低品质"},
            }
        }
        self.config_description = {
            "料理队列": "每行单独选择食材品质。每批取 MAX，成功后继续做同一道，连续两次未开工才换下一道。"
        }

    def choices(self):
        return {feature.value: self.tr(label) for feature, label in DISHES.items()}

    def run(self):
        values = self.config.get("料理队列")
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError(self.tr("请先添加料理。"))
        dishes = []
        for index, value in enumerate(values, 1):
            key, separator, quality = value.partition(":") if isinstance(value, str) else ("", "", "")
            if key not in DISHES or (separator and quality not in ("high", "low")):
                raise ValueError(self.tr("请为队列第 {number} 项选择料理。").format(number=index))
            dishes.append((FeatureList(key), quality != "low"))
        self._dishes = tuple(dishes)
        self.info_set(self.tr("已排产"), 0)
        self._found = False
        if self._in_kitchen(self.next_frame()):
            self.process_building()
            self.send_key("esc", after_sleep=1)
            self.ui_ensure(page_main)
            return
        super().run()
        if not self._found:
            raise RuntimeError(self.tr("未在建筑管理中找到料理铺。"))

    def _queue_error(self):
        return RuntimeError(self.tr("无法确认料理铺工位，请检查游戏画面和生产队列。"))

    def _text_matches(self, frame, box, key, *, suffix=False):
        return any(
            self._matches(key, word.name, suffix=suffix, module=self.lang.home_kitchen)
            for word in self._words(frame, box)
        )

    def _in_kitchen(self, frame):
        # 正在生产时，派驻动画会挡住建筑图标。空的「近期」页也可能没有生产按钮。
        return frame is not None and self._text_matches(frame, _TITLE, "kitchen")

    def _find_row_buildings(self):
        stations = super()._find_row_buildings()
        if stations:
            return stations
        # 生产中的建筑外形会变化。仅在建筑管理页按名称定位格子，点格子中央。
        frame = self.next_frame()
        if frame is None or not self._ui_page_appear_in_frame(page_home_building, frame):
            return {}
        left, right = self.COLUMN_BOUNDARIES
        top, bottom = self.ROW_BOUNDARIES
        column_width = (right - left) / self.COLUMN_COUNT
        for word in self._words(frame, (left, top, right, bottom - 0.09)):
            if not self._matches("kitchen", word.name, module=self.lang.home_kitchen):
                continue
            x, y = word.center()
            column = int((x / self.width - left) / column_width)
            cx = left + (column + 0.5) * column_width
            cy = y / self.height + 0.072
            row = int((cy - top) * self.ROW_COUNT / (bottom - top))
            return {(row, column): self.box_of_screen(cx - 0.015, cy - 0.02, cx + 0.015, cy + 0.02)}
        return {}

    def is_building_open(self):
        if self._in_kitchen(self.frame):
            return True
        for frame in self.loop(1.5, raise_if_time_out=False):
            if self._in_kitchen(frame):
                return True
            self.sleep(0.1)
        return False

    def _queue_visible(self, frame, recipe):
        return self._in_kitchen(frame) and (recipe is None or self._detail_matches(frame, recipe))

    def _detail_matches(self, frame, dish):
        return self._text_matches(frame, _DETAIL, dish.value, suffix=True)

    @staticmethod
    def _tab_active(frame, tab):
        x, y = tab
        icon = crop(frame, x - 0.011, y - 0.020, x + 0.011, y + 0.020)
        # 已选分类图标是橙色，未选时为灰褐色。
        return (icon[:, :, 2].astype(float) - icon[:, :, 0] > 80).mean() > 0.10

    def _open_tab(self, tab):
        self._tap(*tab)
        for frame in self.loop(3, raise_if_time_out=False):
            if frame is not None and self._tab_active(frame, tab) and self._in_kitchen(frame):
                self.sleep(0.25)
                return
            self.sleep(0.1)
        raise self._queue_error()

    def _select_dish(self, dish):
        grid = self.box_of_screen(*_GRID)
        for tab in (_RECENT, _ALL):
            self._open_tab(tab)
            # 切回分类时可能保留滚动位置。先查当前屏，再从顶端往下找。
            card = self.find_one(dish, box=grid, threshold=0.78, frame=self.next_frame())
            if card is None:
                self.scroll_relative(0.44, 0.55, 60, after_sleep=0.35)
                hit = self.detect_with_scroll(
                    TemplateDetector(dish, box=grid, threshold=0.78, use_find_one=True),
                    grid,
                    scroll_count=-8,
                    max_scrolls=12,
                    delay=0.35,
                    max_attempts=1,
                    raise_if_not_found=False,
                )
                if hit is None:
                    continue
                card = hit.box
            self._tap(*card.center())
            for frame in self.loop(2, raise_if_time_out=False):
                if self._in_kitchen(frame) and self._detail_matches(frame, dish):
                    return True
                self.sleep(0.1)
        return False

    def _quality(self, frame) -> bool | None:
        words = self._words(frame, _PREFERENCE)
        states = {
            high
            for high, key in ((True, "high"), (False, "low"))
            if any(self._matches(key, word.name, module=self.lang.home_kitchen) for word in words)
        }
        return states.pop() if len(states) == 1 else None

    def _wait_quality(self, dish, expected=None):
        for frame in self.loop(2, raise_if_time_out=False):
            if self._queue_visible(frame, dish):
                high = self._quality(frame)
                if high is not None and (expected is None or high == expected):
                    return high
            self.sleep(0.1)
        return None

    def _refresh_ingredients(self, dish, prefer_high: bool):
        current = self._wait_quality(dish)
        if current is None:
            return False
        # 先校正初始偏好，然后完整走一次高→低→高（或低→高→低）。两次点击之间等游戏响应。
        cycle = (not prefer_high, prefer_high)
        if current != prefer_high:
            cycle = (prefer_high, *cycle)
        for expected in cycle:
            self._tap(*_TOGGLE)
            if self._wait_quality(dish, expected) is None:
                return False
        return True

    def _before_start(self, dish, prefer_high: bool):
        # MAX 后从同一帧复核工位、配方和食材偏好。工位不可读时禁止重发。
        enlarge = False
        for frame in self.loop(3, raise_if_time_out=False):
            if self._in_kitchen(frame):
                queue = self._queue(frame, enlarge=enlarge)
                if queue is not None:
                    if (
                        not is_workshop(frame)
                        or not self._detail_matches(frame, dish)
                        or self._quality(frame) != prefer_high
                    ):
                        return None
                    return _idle_positions(queue)
                enlarge = not enlarge
            self.sleep(0.15)
        raise self._queue_error()

    def _produce_batch(self, dish, before, prefer_high: bool):
        """成功后返回剩余空位。每批独立计数，只有连续两次失败才放弃。"""
        for _ in range(_MAX_CONSECUTIVE_FAILURES):
            if not self._refresh_ingredients(dish, prefer_high):
                continue
            self._tap(*_MAX)
            self.sleep(0.3)
            idle = self._before_start(dish, prefer_high)
            if idle is None:
                continue
            # 上次开工的回包可能在刷新食材时才到达，不能再提交一批。
            if idle < before:
                return len(idle)
            if idle != before:
                raise self._queue_error()
            # 开工后「近期」可能重排，按料理铺左侧工位确认结果，不依赖仍选中原菜。
            remaining = self._start_production(None, before)
            if remaining is not None:
                return remaining
        return None

    def process_building(self):
        self._found = True
        idle = _idle_positions(self._collect())
        started = 0
        for index, (dish, prefer_high) in enumerate(self._dishes):
            if index:
                idle = _idle_positions(self._wait_queue())
            if not idle:
                break
            # 每次成功至少占用一个空位。留在当前详情页，只有「近期」重排丢失选中项才重选。
            for batch in range(len(idle)):
                selected = batch > 0 and self._queue_visible(self.next_frame(), dish)
                if not selected:
                    selected = self._select_dish(dish)
                remaining = self._produce_batch(dish, idle, prefer_high) if selected else None
                if remaining is None:
                    self.log_warning(self.tr("未能排产，跳过「{dish}」。").format(dish=self.tr(DISHES[dish])))
                    break
                started += 1
                self.info_set(self.tr("已排产"), started)
                if remaining == 0:
                    return
                idle = _idle_positions(self._wait_queue(lambda count, limit=remaining: count <= limit))
                if not idle:
                    return
