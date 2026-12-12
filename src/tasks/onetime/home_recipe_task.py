"""料理铺和工作室共用的有序配方队列。"""

from __future__ import annotations

from dataclasses import dataclass

from src.core.detector import TemplateDetector
from src.data.feature_list import FeatureList
from src.data.page import page_home_building, page_main
from src.tasks.home_orders.interface import crop, is_workshop
from src.tasks.onetime.home_production_task import HomeProductionTask, ProductionUnavailable, _idle_positions

_TITLE = (0.046, 0.15, 0.182, 0.196)
_GRID = (0.248, 0.224, 0.633, 0.865)
_MAX_CONSECUTIVE_FAILURES = 2


@dataclass(frozen=True)
class RecipeChoice:
    recipe: FeatureList
    prefer_high: bool | None = None  # 只有料理能切换食材品质。


class HomeRecipeTask(HomeProductionTask):
    MAX_BUILDINGS = 1
    ROW_BOUNDARIES = (0.12, 0.85)
    BUILDING_KEY: str
    NOT_FOUND: str
    RECIPES: dict[FeatureList, str]
    TABS: tuple[tuple[float, float], ...]
    MAX_BUTTON: tuple[float, float]
    DETAIL_BOX = (0.655, 0.186, 0.765, 0.225)
    CARD_THRESHOLD = 0.78

    @property
    def recipe_lang(self):
        raise NotImplementedError

    def choices(self):
        return {feature.value: self.tr(label) for feature, label in self.RECIPES.items()}

    def _configured_recipes(self) -> list[RecipeChoice]:
        raise NotImplementedError

    def run(self, *, shared_visit=False):
        try:
            entries = self._configured_recipes()
        except ValueError as exc:
            if not shared_visit:
                raise
            raise ProductionUnavailable(str(exc)) from exc
        self._entries = tuple(entries)
        self.info_set(self.tr("已排产"), 0)
        self._found = False
        if not shared_visit and self._in_building(self.next_frame()):
            self.process_building()
            self.send_key("esc", after_sleep=1)
            self.ui_ensure(page_main)
            return
        super().run(shared_visit=shared_visit)
        if not self._found:
            raise ProductionUnavailable(self.tr(self.NOT_FOUND))

    def _text_matches(self, frame, box, key, *, suffix=False):
        return any(
            self._matches(key, word.name, suffix=suffix, module=self.recipe_lang) for word in self._words(frame, box)
        )

    def _in_building(self, frame):
        # 正在生产时，派驻动画会挡住建筑图标。空的「近期」页也可能没有生产按钮。
        return frame is not None and self._text_matches(frame, _TITLE, self.BUILDING_KEY)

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
            if not self._matches(self.BUILDING_KEY, word.name, module=self.recipe_lang):
                continue
            x, y = word.center()
            column = int((x / self.width - left) / column_width)
            cx = left + (column + 0.5) * column_width
            cy = y / self.height + 0.072
            row = int((cy - top) * self.ROW_COUNT / (bottom - top))
            return {(row, column): self.box_of_screen(cx - 0.015, cy - 0.02, cx + 0.015, cy + 0.02)}
        return {}

    def is_building_open(self):
        if self._in_building(self.frame):
            return True
        for frame in self.loop(1.5, raise_if_time_out=False):
            if self._in_building(frame):
                return True
            self.sleep(0.1)
        return False

    def _queue_visible(self, frame, recipe):
        return self._in_building(frame) and (recipe is None or self._detail_matches(frame, recipe))

    def _detail_matches(self, frame, recipe):
        return self._text_matches(frame, self.DETAIL_BOX, recipe.value, suffix=True)

    @staticmethod
    def _tab_active(frame, tab):
        x, y = tab
        icon = crop(frame, x - 0.011, y - 0.020, x + 0.011, y + 0.020)
        # 已选分类图标是橙色，未选时为灰褐色。
        return (icon[:, :, 2].astype(float) - icon[:, :, 0] > 80).mean() > 0.10

    def _open_tab(self, tab):
        self._tap(*tab)
        for frame in self.loop(3, raise_if_time_out=False):
            if frame is not None and self._tab_active(frame, tab) and self._in_building(frame):
                self.sleep(0.25)
                return
            self.sleep(0.1)
        raise self._queue_error()

    def _card_threshold(self, recipe):
        return self.CARD_THRESHOLD

    def _select_recipe(self, recipe):
        grid = self.box_of_screen(*_GRID)
        threshold = self._card_threshold(recipe)
        for tab in self.TABS:
            self._open_tab(tab)
            # 切回分类时可能保留滚动位置。先查当前屏，再从顶端往下找。
            card = self.find_one(recipe, box=grid, threshold=threshold, frame=self.next_frame())
            if card is None:
                self.scroll_relative(0.44, 0.55, 60, after_sleep=0.35)
                hit = self.detect_with_scroll(
                    TemplateDetector(recipe, box=grid, threshold=threshold, use_find_one=True),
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
                if self._queue_visible(frame, recipe):
                    return True
                self.sleep(0.1)
        return False

    def _prepare_choice(self, choice: RecipeChoice) -> bool:
        return self._queue_visible(self.next_frame(), choice.recipe)

    def _choice_ready(self, frame, choice: RecipeChoice) -> bool:
        return is_workshop(frame) and self._detail_matches(frame, choice.recipe)

    def _before_start(self, choice: RecipeChoice):
        # 点 MAX 后在同一帧核对工位与配方。工位不可读时禁止重发。
        enlarge = False
        for frame in self.loop(3, raise_if_time_out=False):
            if self._in_building(frame):
                queue = self._queue(frame, enlarge=enlarge)
                if queue is not None:
                    return _idle_positions(queue) if self._choice_ready(frame, choice) else None
                enlarge = not enlarge
            self.sleep(0.15)
        raise self._queue_error()

    def _produce_batch(self, choice: RecipeChoice, before):
        """成功后返回剩余空位。每批独立计数，只有连续两次失败才放弃。"""
        for _ in range(_MAX_CONSECUTIVE_FAILURES):
            if not self._prepare_choice(choice):
                continue
            self._tap(*self.MAX_BUTTON)
            self.sleep(0.3)
            idle = self._before_start(choice)
            if idle is None:
                continue
            # 上次开工的回包可能在重试期间才到达，不能再提交一批。
            if idle < before:
                return len(idle)
            if idle != before:
                raise self._queue_error()
            # 开工后列表可能重排，只按当前建筑的工位变化确认结果。
            remaining = self._start_production(None, before)
            if remaining is not None:
                return remaining
        return None

    def process_building(self):
        self._found = True
        idle = _idle_positions(self._collect())
        started = 0
        for index, choice in enumerate(self._entries):
            recipe = choice.recipe
            if index:
                idle = _idle_positions(self._wait_queue())
            if not idle:
                break
            # 每次成功至少占用一个空位。留在当前详情页，列表重排丢失选中项时重选。
            for batch in range(len(idle)):
                selected = batch > 0 and self._queue_visible(self.next_frame(), recipe)
                if not selected:
                    selected = self._select_recipe(recipe)
                remaining = self._produce_batch(choice, idle) if selected else None
                if remaining is None:
                    self.log_warning(self.tr("未能排产，跳过「{dish}」。").format(dish=self.tr(self.RECIPES[recipe])))
                    break
                started += 1
                self.info_set(self.tr("已排产"), started)
                if remaining == 0:
                    return
                idle = _idle_positions(self._wait_queue(lambda count, limit=remaining: count <= limit))
                if not idle:
                    return
