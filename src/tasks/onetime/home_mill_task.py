"""家园磨坊生产。复用家园建筑扫描，按配置轮流排产并领取成品。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from enum import Enum, auto

import cv2
import numpy as np
from ok import Box, FinishedException, TaskDisabledException

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.page import page_home_building
from src.icons import Icons
from src.tasks.home_orders.interface import is_detail, item_name, material_choice_info
from src.tasks.onetime.home_building_task import HomeBuildingTask
from src.tasks.onetime.home_daily_task import HomeDailyTask

_RECIPE_GRID = (0.24, 0.14, 0.63, 0.82)
# 与家园订单共用的生产界面。只读标题行，排除上方类别和下方库存。
_DETAIL_TITLE = (0.655, 0.186, 0.765, 0.225)
_INGREDIENT = (0.676, 0.334)
_INGREDIENT_STATUS = (0.645, 0.363, 0.706, 0.388)
_INGREDIENT_COUNT = (0.633, 0.342, 0.716, 0.432)
_QUANTITY_MAX = (0.866, 0.770)
_QUANTITY_MIN = (0.665, 0.770)
_START_BUTTON = (0.766, 0.839)
_PICKER_COUNTS = (0.28, 0.422, 0.72, 0.485)
_PICKER_CONFIRM = (0.729, 0.694)
_PICKER_CLOSE = (0.822, 0.264)
_PICKER_BUTTON_BOX = (0.640, 0.665, 0.820, 0.725)
_QUEUE_BOX = (0.149, 0.500, 0.237, 0.874)
_QUEUE_CENTERS = (0.553, 0.645, 0.737, 0.829)
_CARD_DIM_LEVEL = 215
_CARD_DIM_DELTA = 10
_QUEUE_RECOVERY_RETRIES = 2

# 磨坊的 7 种产物：配置标签（可翻译）→ assets/lang/home_mill.json 里的匹配键。
PRODUCTS = (
    ("生产·盐", "product_salt"),
    ("生产·金麦面粉", "product_wheat_flour"),
    ("生产·新月薯泥", "product_moon_potato"),
    ("生产·狼椒粉", "product_wolf_pepper"),
    ("生产·红茄酱", "product_tomato_sauce"),
    ("生产·玉米粉", "product_corn_flour"),
    ("生产·派派粉", "product_pie_flour"),
)
PRODUCT_LABELS = {key: label for label, key in PRODUCTS}


def normalize(text) -> str:
    """OCR 文本归一化：全角转半角、去掉空白、忽略大小写。"""
    return "".join(unicodedata.normalize("NFKC", text or "").split()).casefold()


class Slot(Enum):
    IDLE = auto()
    BUSY = auto()
    READY = auto()


class MillQueueUnconfirmedError(RuntimeError):
    """The last mill action could not be verified against the production queue."""


def _idle_positions(queue: tuple[Slot, ...]) -> set[int]:
    return {index for index, state in enumerate(queue) if state is Slot.IDLE}


def _amounts(text: str) -> tuple[float, int] | None:
    """Parse a progress or material fraction."""
    text = normalize(text).replace("⁄", "/").replace("∕", "/")
    match = re.fullmatch(r"(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?([km万萬]?)/(\d{1,3}(?:,\d{3})+|\d+)", text)
    if not match:
        return None
    whole, decimal, unit, required = match.groups()
    total = int(required.replace(",", ""))
    if not total or (decimal and not unit):
        return None
    scale = {"": 1, "k": 1000, "m": 1000000, "万": 10000, "萬": 10000}[unit]
    return float(whole.replace(",", "") + (decimal or "")) * scale, total


def _material_stock_rank(text: str, unit_cost: int | None) -> int | None:
    if amounts := _amounts(text):
        owned, required = amounts
        return 0 if owned >= required else None
    if stock := _amounts(f"{text}/1"):
        owned, _ = stock
        if owned == 0:
            return None
        if unit_cost is not None:
            return 0 if owned >= unit_cost else None
        return 1
    return 2


def _stock_label_near(word: Box, x: int, y: int, width: int, height: int) -> bool:
    word_x, word_y = word.center()
    return abs(word_x - x) <= 0.031 * width and abs(word_y - y) <= 0.025 * height


def _join_words(words: list[Box]) -> list[Box]:
    """按从左到右的顺序合并同一行相邻碎片，保留跨列卡片和上下两行的独立位置。"""
    lines: list[Box] = []
    for word in sorted(words, key=lambda b: b.x):
        if not word.name:
            continue
        for i, line in enumerate(lines):
            height = max(line.height, word.height)
            gap = word.x - (line.x + line.width)
            if not -height * 0.3 <= gap <= height or abs(line.center()[1] - word.center()[1]) > height * 0.45:
                continue
            lines[i] = Box(
                line.x,
                min(line.y, word.y),
                to_x=word.x + word.width,
                to_y=max(line.y + line.height, word.y + word.height),
                name=f"{line.name}{word.name}",
            )
            break
        else:
            lines.append(word)
    return lines


def _material_choices(frame: np.ndarray) -> list[tuple[int, int]]:
    """Find quality choices by the dark bar along the bottom of each card."""
    height, width = frame.shape[:2]
    left, right = round(0.28 * width), round(0.72 * width)
    strip = frame[round(0.442 * height) : round(0.447 * height), left:right, :3]
    gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
    dark = (gray < 135).mean(axis=0) >= 0.5
    edges = np.flatnonzero(np.diff(dark, prepend=False, append=False))
    return [
        (left + (start + end) // 2, round(0.454 * height))
        for start, end in edges.reshape(-1, 2).tolist()
        if 0.05 * width <= end - start <= 0.071 * width
    ]


def _material_insufficient(frame: np.ndarray) -> bool:
    """In the recipe details, the game highlights insufficient ingredients in red."""
    height, width = frame.shape[:2]
    left, top, right, bottom = (
        round(v * axis) for v, axis in zip(_INGREDIENT_STATUS, (width, height) * 2, strict=True)
    )
    region = frame[top:bottom, left:right, :3].astype(np.int16)
    blue, green, red = cv2.split(region)
    return bool(((red > 140) & (red - green > 55) & (red - blue > 45)).mean() >= 0.005)


class HomeMillTask(HomeBuildingTask):
    """磨坊生产：先收菜，再按配置的优先级把配方排进磨坊队列。"""

    MAX_BUILDINGS = 1
    building_feature = FeatureList.home_building_mill

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "磨坊生产"
        self.description = "在家园中枢的磨坊里按优先级自动生产。"
        self.icon = Icons.Task
        self.default_config = {label: True for label, _ in PRODUCTS}
        self.default_config.update(
            {
                "优先高品质食材": False,
                "先执行家园每日收菜": True,
                "生产数量取最大": True,
                "循环执行": False,
                "循环间隔(秒)": 0,
                "灰卡用相对亮度判定": False,
            }
        )
        produce_note = "要在磨坊里生产的产物；按下面的先后顺序排队，原料不够的自动跳过。"
        self.config_description = {label: produce_note for label, _ in PRODUCTS}
        self.config_description.update(
            {
                "优先高品质食材": "当前品质无法开工时，换料重试优先挑高品质。关闭时优先挑低品质。",
                "先执行家园每日收菜": "开始生产前先跑一次「家园每日」的收菜，保证原料入账。",
                "生产数量取最大": "点「MAX」按现有原料尽量排满；关闭时每次只排 1 个（同一种产物可能占多格），"
                "方便把多种产物都排上去。",
                "循环执行": "排满 4 个队列后不结束，等队列空出位置再排下一轮（每轮从下一个产物开始试，顺序会轮转）；"
                "没有可排产物且队列已空时自动结束，其余情况一直运行到手动停止。",
                "循环间隔(秒)": "两轮之间等多久；0 表示自动等队列空出位置（推荐），填正数就固定等这么多秒。",
                "灰卡用相对亮度判定": "默认按绝对亮度判灰卡（1080p SDR 实测）。开 HDR 或显卡色彩增强时勾上，"
                "改成与同帧其它卡片比亮度：只有明显更暗才算灰卡；同帧其它产物卡片不足 2 张时不判灰卡。",
            }
        )

    def is_building_open(self) -> bool:
        # 翻书动画可能超过基类点击后的等待时间。等图标落位，避免基类再次点击详情页。
        if self._in_mill(self.frame):
            return True
        for frame in self.loop(1.5, raise_if_time_out=False):
            if self._in_mill(frame):
                return True
            if frame is not None and self._ui_page_appear_in_frame(page_home_building, frame):
                break
            self.sleep(0.1)
        return False

    def _in_mill(self, frame) -> bool:
        # 网格滚动时同一图标也可能经过详情页左侧，需排除建筑管理页。
        if frame is None:
            return False
        icon = self.find_one(
            self.building_feature,
            box=self.box_of_screen(0.1224, 0.3454, 0.2010, 0.4389),
            threshold=0.6,
            frame=frame,
        )
        return icon is not None and not self._ui_page_appear_in_frame(page_home_building, frame)

    def _in_picker(self, frame) -> bool:
        if frame is None:
            return False
        # 短文本（如日文「使用」）或禁用按钮可能不满足按钮检测，沿用家园订单的弹窗识别。
        if material_choice_info(frame) is not None:
            return True
        h, w = frame.shape[:2]
        if np.median(frame[round(0.41 * h) : round(0.43 * h), round(0.49 * w) : round(0.51 * w)]) < 200:
            return False
        if any(
            np.median(frame[int(y * h) - 3 : int(y * h) + 3, int(x * w) - 3 : int(x * w) + 3]) >= 120
            for x, y in ((0.30, 0.20), (0.05, 0.50))
        ):
            return False
        return (
            self.find_button(self.box_of_screen(*_PICKER_BUTTON_BOX), frame=frame, name="mill_material_use") is not None
        )

    def _words(self, frame, box, *, enlarge=False):
        if frame is None:
            return []
        if not enlarge:
            return _join_words(self.ocr(*box, frame=frame, threshold=0.35))
        # ok-script 的 target_height 只做缩小。小字漏检时放大局部，再映射回原帧。
        h, w = frame.shape[:2]
        left, top, right, bottom = (round(v * size) for v, size in zip(box, (w, h, w, h), strict=True))
        crop = cv2.resize(frame[top:bottom, left:right], None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        return [
            Box(left + word.x / 2, top + word.y / 2, word.width / 2, word.height / 2, name=word.name)
            for word in _join_words(self.ocr(frame=crop, threshold=0.35))
        ]

    def _matches(self, key, text, *, suffix=False):
        # 游戏和脚本可以使用不同语言。保留原文供日文匹配，同时兼容简繁混识。
        module = self.lang.home_order if key == "queue_idle" else self.lang.home_mill
        matchers = self.fix_match_regex(module.matchers_for_all_locales(key))
        for value in {normalize(text), normalize(item_name(text))}:
            for matcher in matchers:
                if isinstance(matcher, str):
                    expected = normalize(matcher)
                    if value == expected or (suffix and value.endswith(expected)):
                        return True
                elif suffix:
                    if any(m.end() == len(value) for m in matcher.finditer(value)):
                        return True
                elif matcher.fullmatch(value):
                    return True
        return False

    def _tap(self, *args):
        # ok-script 相对坐标点击不返回值，显式 False 表示没有发送。
        if self.click(*args) is False:
            raise RuntimeError(self.tr("磨坊操作未确认，请检查游戏画面和生产队列。"))

    def _leave_interrupted_mill(self):
        self._close_picker()
        if self._in_mill(self.next_frame()):
            self.send_key("esc", after_sleep=1)
            self.ui_ensure(page_home_building)

    def run(self) -> None:
        self.total_started = 0
        self._product_offset = 0
        self.info_set(self.tr("已排产"), 0)
        self._leave_interrupted_mill()
        if self.config.get("先执行家园每日收菜", True):
            self._claim_home_daily()
        self.run_with_queue_recovery(self._run_building_scan)

    def _run_building_scan(self) -> None:
        self._mill_found = False
        super().run()
        if not self._mill_found:
            raise RuntimeError(self.tr("未在建筑管理中找到磨坊，请确认磨坊建在「生产建筑」里"))

    def run_with_queue_recovery(self, run_once: Callable[[], None], *, owner: BaseGameTask | None = None) -> None:
        """Restart from the game HUD when a mill queue cannot be confirmed."""
        owner = self if owner is None else owner
        for attempt in range(_QUEUE_RECOVERY_RETRIES + 1):
            try:
                run_once()
                return
            except MillQueueUnconfirmedError:
                if attempt == _QUEUE_RECOVERY_RETRIES:
                    raise
                owner.logger.warning(f"磨坊岗位状态未确认，返回主界面重试 {attempt + 1}/{_QUEUE_RECOVERY_RETRIES}")
                owner.ensure_main(time_out=30)

    def process_building(self) -> None:
        """留在同一座磨坊内完成所有轮次，正常退出由建筑基类负责。"""
        self._mill_found = True
        keys = [key for label, key in PRODUCTS if self.config.get(label, True)]
        try:
            while True:
                queue = self._collect()
                started = self._produce(keys, queue.count(Slot.IDLE))
                after = self._collect()
                if not self.config.get("循环执行", False) or not keys:
                    break
                if not started and queue == after and all(slot is Slot.IDLE for slot in after):
                    break
                self._wait_next_round(after, started or queue != after)
        except (TaskDisabledException, FinishedException, MillQueueUnconfirmedError):
            raise
        except Exception:
            # 识别失败时尽量收起已知界面，保留原始异常。停止任务后不再发送操作。
            try:
                self._leave_interrupted_mill()
            except (TaskDisabledException, FinishedException):
                raise
            except Exception as exc:
                self.log_warning(f"Could not leave the mill: {exc}")
            raise

    def _claim_home_daily(self):
        # claim 自己通过页面拓扑回到家园中枢。
        try:
            task = self.get_task_by_class(HomeDailyTask)
            if task is not None:
                task.claim()
        except TaskDisabledException:
            raise
        except Exception as exc:
            self.log_warning(f"Home daily claim failed, continue with the mill: {exc}")

    def _wait_next_round(self, queue, made_progress):
        try:
            interval = self.config_float("循环间隔(秒)")
        except ValueError:
            interval = 0
        if interval > 0:
            self.sleep(interval)
            return
        # 有空位却无料时等一格完成，避免反复点同一批灰卡。
        if made_progress and Slot.IDLE in queue:
            return
        for frame in self.loop(6 * 3600, raise_if_time_out=False):
            if not self._in_mill(frame):
                return
            current = self._queue(frame)
            if current is None or Slot.READY in current or current != queue:
                return
            self.sleep(3)

    def _queue(self, frame, *, enlarge=False) -> tuple[Slot, ...] | None:
        """按固定槽位合并进度和状态。任一格缺失或矛盾时整帧待复核。"""
        if frame is None:
            return None
        rows: list[set[Slot]] = [set() for _ in _QUEUE_CENTERS]
        for word in self._words(frame, _QUEUE_BOX, enlarge=enlarge):
            y = word.center()[1] / frame.shape[0]
            index = min(range(len(rows)), key=lambda i: abs(y - _QUEUE_CENTERS[i]))
            if abs(y - _QUEUE_CENTERS[index]) > 0.043:
                continue
            states = rows[index]
            if amounts := _amounts(word.name):
                done, total = amounts
                if done <= total and done.is_integer():
                    states.add(Slot.READY if done == total else Slot.BUSY)
            elif self._matches("queue_idle", word.name):
                states.add(Slot.IDLE)
            elif self._matches("crafted", word.name) or self._matches("ready", word.name):
                states.add(Slot.READY)
            elif self._matches("working", word.name):
                states.add(Slot.BUSY)
        if any(len(states) != 1 for states in rows):
            return None
        return tuple(next(iter(states)) for states in rows)

    def _wait_queue(self, accept_idle=None, *, recipe=None):
        enlarge = False
        for frame in self.loop(5, raise_if_time_out=False):
            if self._in_mill(frame) and (
                recipe is None or (not self._in_picker(frame) and self._detail_matches(frame, recipe))
            ):
                queue = self._queue(frame, enlarge=enlarge)
                if queue is not None and (accept_idle is None or accept_idle(queue.count(Slot.IDLE))):
                    return queue
                enlarge = queue is None and not enlarge
            self.sleep(0.15)
        raise self._queue_error()

    def _queue_error(self) -> MillQueueUnconfirmedError:
        return MillQueueUnconfirmedError(self.tr("磨坊操作未确认，请检查游戏画面和生产队列。"))

    def _start_production(self, key, before: set[int]) -> int | None:
        self._tap(*_START_BUTTON)
        unchanged = 0
        enlarge = False
        for frame in self.loop(5, raise_if_time_out=False):
            queue = None
            if self._in_mill(frame) and not self._in_picker(frame) and self._detail_matches(frame, key):
                queue = self._queue(frame, enlarge=enlarge)
                enlarge = enlarge or queue is None
            if queue is None:
                unchanged = 0
            else:
                idle = _idle_positions(queue)
                if idle < before:
                    return len(idle)
                if idle != before:
                    raise self._queue_error()
                unchanged += 1
            self.sleep(0.15)
        # 等完整反馈窗口结束，只有末段连续确认空位没变才换料重试。
        if unchanged >= 2:
            return None
        raise self._queue_error()

    def _collect(self):
        queue = self._wait_queue()
        # 一次点击可能领取多份，余下队列会上移。确认空位增加后再按新画面操作。
        while Slot.READY in queue:
            free = queue.count(Slot.IDLE)
            self._tap(0.132, _QUEUE_CENTERS[queue.index(Slot.READY)])
            queue = self._wait_queue(lambda count, free=free: count > free)
        return queue

    def _produce(self, keys, free):
        """每轮从上次成功排产的下一项继续。满队列等待期间不推进起点。"""
        started = 0
        while free and keys:
            previous_free = free
            offset = self._product_offset
            for step in range(len(keys)):
                index = (offset + step) % len(keys)
                remaining = self.produce_recipe(keys[index], free)
                if remaining is None:
                    continue
                self._product_offset = (index + 1) % len(keys)
                free = remaining
                started += 1
                self.total_started += 1
                self.info_set(self.tr("已排产"), self.total_started)
                if not free:
                    break
            if free == previous_free:
                break
        return started

    def produce_recipe(self, key: str, free: int, *, use_max: bool | None = None) -> int | None:
        """Try the current quality first and return the confirmed idle slots on success."""
        card = self._find_recipe(key)
        if card is None:
            return None
        if not self._select_recipe(card, key):
            raise self._recipe_error(key)
        if use_max is None:
            use_max = self.config.get("生产数量取最大", True)
        self._set_recipe_amount(use_max)
        before = _idle_positions(self._wait_queue(lambda count: count == free, recipe=key))
        if (remaining := self._start_production(key, before)) is not None:
            return remaining
        return self._retry_materials(key, before, use_max)

    def _set_recipe_amount(self, use_max: bool) -> None:
        self._tap(*(_QUANTITY_MAX if use_max else _QUANTITY_MIN))
        self.sleep(0.3)

    def _recipe_error(self, key):
        return RuntimeError(
            self.tr("无法确认磨坊配方或原料品质（{product}）。").format(product=self.tr(PRODUCT_LABELS[key]))
        )

    def _select_recipe(self, card, key):
        x, y = card.center()
        for dx in (0.09, 0.0):
            self._tap(int(x + dx * self.width), int(y))
            for frame in self.loop(1.5, raise_if_time_out=False):
                if self._in_mill(frame) and self._detail_matches(frame, key):
                    return True
                self.sleep(0.15)
        return False

    def _detail_matches(self, frame, key):
        # 详情可能带品质前缀。只匹配标题末尾，防止西语 sal 命中 salsa de tomate。
        return any(self._matches(key, word.name, suffix=True) for word in self._words(frame, _DETAIL_TITLE))

    def _card_level(self, frame, word):
        """卡片标题上方那块底色的平均亮度；取不到返回 None。"""
        h, w = frame.shape[:2]
        cx, cy = word.center()
        x1, x2 = max(int(cx - 0.02 * w), 0), max(int(cx + 0.02 * w), 0)
        y1, y2 = max(int(cy - 0.035 * h), 0), max(int(cy - 0.012 * h), 0)
        roi = frame[y1:y2, x1:x2]
        return float(roi.mean()) if roi.size else None

    def _product_levels(self, frame, words, exclude=None) -> list[float]:
        """同一帧里产物卡片的底色亮度，用于相对判定（排除被比较的那张卡）。"""
        levels = []
        for word in words:
            if word is exclude:
                continue
            if not any(self._matches(key, word.name) for _, key in PRODUCTS):
                continue
            level = self._card_level(frame, word)
            if level is not None:
                levels.append(level)
        return levels

    def _card_dimmed(self, frame, word, key=None, words=None) -> bool:
        """灰色卡片 = 该产物所有品质都没有原料。取标题上方那块卡片底色判断。

        默认绝对亮度（1080p SDR 实测）。``灰卡用相对亮度判定`` 打开时改成「比同帧其它
        卡片暗 _CARD_DIM_DELTA 以上」，避免 HDR / 色彩增强下整体亮度漂移导致误判。
        """
        level = self._card_level(frame, word)
        if level is None:
            return False
        if self.config.get("灰卡用相对亮度判定", False):
            peers = self._product_levels(
                frame,
                words if words is not None else self._words(frame, _RECIPE_GRID),
                exclude=word,
            )
            if len(peers) < 2:
                return False  # 同帧其它卡片不足 2 张：宁可不跳过，也不按失准的参照判死
            reference = float(np.median(peers))
            dimmed = level < reference - _CARD_DIM_DELTA
        else:
            dimmed = level < _CARD_DIM_LEVEL
        if dimmed:
            self.log_info(f"Card looks grey (level {level:.0f}), skipped: {PRODUCT_LABELS.get(key, '')}")
        return dimmed

    def _find_recipe(self, key):
        enlarge = False
        for frame in self.loop(3, raise_if_time_out=False):
            if self._in_mill(frame):
                words = self._words(frame, _RECIPE_GRID, enlarge=enlarge)
                for word in words:
                    if self._matches(key, word.name):
                        return None if self._card_dimmed(frame, word, key, words) else word
                enlarge = True
            self.sleep(0.15)
        raise self._recipe_error(key)

    def _open_material_picker(self, key) -> tuple[np.ndarray | None, list[tuple[int, int]]]:
        self._tap(*_INGREDIENT)
        for frame in self.loop(2, raise_if_time_out=False):
            if self._in_picker(frame):
                choices = _material_choices(frame)
                if any(self._slot_selected(frame, x, y) for x, y in choices):
                    return frame, choices
            # 盐等固定原料打开物品详情。未识别到任何弹窗时不能默认选料成功。
            elif frame is not None and is_detail(frame):
                self.send_key("esc", after_sleep=0.4)
                return None, []
            self.sleep(0.15)
        raise self._recipe_error(key)

    def _confirm_material_choice(self, key, x: int, y: int) -> np.ndarray | None:
        self._tap(x, y - round(0.05 * self.height))
        for frame in self.loop(2, raise_if_time_out=False):
            if self._in_picker(frame) and self._slot_selected(frame, x, y):
                break
            self.sleep(0.15)
        else:
            raise self._recipe_error(key)
        self._tap(*_PICKER_CONFIRM)
        self.sleep(0.2)
        if (frame := self._wait_material_recipe(key)) is not None:
            return frame

        # 「使用」未生效时仍可试其他品质。此处没有点击生产或消耗原料。
        frame = self.next_frame()
        if self._in_picker(frame) and self._slot_selected(frame, x, y):
            self._close_picker()
            return None
        raise self._recipe_error(key)

    def _wait_material_recipe(self, key) -> np.ndarray | None:
        for frame in self.loop(3, raise_if_time_out=False):
            if self._in_mill(frame) and not self._in_picker(frame) and self._detail_matches(frame, key):
                return frame
            self.sleep(0.15)
        return None

    def _rank_material_choices(self, frame, choices, unit_cost: int | None) -> list[int] | None:
        selected = [index for index, (x, y) in enumerate(choices) if self._slot_selected(frame, x, y)]
        if len(selected) != 1:
            return None

        height, width = frame.shape[:2]
        words = self._words(frame, _PICKER_COUNTS)
        count = len(choices)
        indices = range(count - 1, -1, -1) if self.config.get("优先高品质食材", False) else range(count)
        ranked = []
        for index in indices:
            if index == selected[0]:
                continue
            x, y = choices[index]
            nearby = {word.name for word in words if _stock_label_near(word, x, y, width, height)}
            rank = _material_stock_rank(nearby.pop(), unit_cost) if len(nearby) == 1 else 2
            if rank is not None:
                ranked.append((rank, index))
        ranked.sort(key=lambda choice: choice[0])
        return [index for _, index in ranked]

    def _retry_materials(self, key, before: set[int], use_max: bool) -> int | None:
        if (remaining := self._late_production(key, before)) is not None:
            return remaining
        self._set_recipe_amount(False)
        frame = self._wait_material_recipe(key)
        if frame is None:
            raise self._recipe_error(key)
        costs = {amounts[1] for word in self._words(frame, _INGREDIENT_COUNT) if (amounts := _amounts(word.name))}
        unit_cost = costs.pop() if len(costs) == 1 else None
        frame, choices = self._open_material_picker(key)
        if frame is None:
            return self._late_production(key, before)
        order = self._rank_material_choices(frame, choices, unit_cost)
        if not order:
            self._close_picker()
            if order is None:
                raise self._recipe_error(key)

        original_count = len(choices)
        for attempt, index in enumerate(order):
            if attempt:
                _, choices = self._open_material_picker(key)
                if len(choices) != original_count:
                    raise self._recipe_error(key)
            frame = self._confirm_material_choice(key, *choices[index])
            if frame is None or _material_insufficient(frame):
                continue
            self._set_recipe_amount(use_max)
            if (remaining := self._late_production(key, before)) is not None:
                return remaining
            if (remaining := self._start_production(key, before)) is not None:
                return remaining
        return self._late_production(key, before)

    def _late_production(self, key, before: set[int]) -> int | None:
        # A delayed reply from the previous click may arrive during material selection.
        idle = _idle_positions(self._wait_queue(recipe=key))
        if idle < before:
            return len(idle)
        if idle != before:
            raise self._queue_error()
        return None

    @staticmethod
    def _slot_selected(frame, x, y):
        # 选中槽位的上边缘有一条连续的金色高亮，避免点空后确认了默认品质。
        h, w = frame.shape[:2]
        strip = frame[y - round(0.126 * h) : y - round(0.086 * h), x - round(0.019 * w) : x + round(0.019 * w)]
        hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
        gold = cv2.inRange(hsv, np.array([12, 32, 190]), np.array([35, 255, 255]))
        return bool((gold > 0).mean(axis=1).max() > 0.5)

    def _close_picker(self):
        if not self._in_picker(self.next_frame()):
            return
        self._tap(*_PICKER_CLOSE)
        for frame in self.loop(3, raise_if_time_out=False):
            if frame is not None and not self._in_picker(frame):
                return
            self.sleep(0.15)
        raise RuntimeError(self.tr("磨坊操作未确认，请检查游戏画面和生产队列。"))
