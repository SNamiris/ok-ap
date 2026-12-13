"""Mill product cards and ingredient picker. Batch confirmation is shared with the other buildings."""

from __future__ import annotations

import re
import unicodedata

import cv2
import numpy as np
from ok import Box

from src.core.detector.ocr_detector import restore_ocr_slash
from src.data.feature_list import FeatureList
from src.data.page import page_home_building
from src.tasks.home_orders.interface import OrderReadError, is_detail, item_name, material_choice_info
from src.tasks.home_production.handlers import BaseProductionHandler
from src.tasks.home_production.navigator import BUILDING_ICON, MATCH_HEIGHT

_RECIPE_GRID = (0.24, 0.14, 0.63, 0.82)
# 与家园订单共用的生产界面。只读标题行，排除上方类别和下方库存。
_DETAIL_TITLE = (0.655, 0.186, 0.765, 0.225)
_INGREDIENT = (0.676, 0.334)
_INGREDIENT_STATUS = (0.645, 0.363, 0.706, 0.388)
_INGREDIENT_COUNT = (0.633, 0.342, 0.716, 0.432)
_QUANTITY_MIN = (0.665, 0.770)
_PICKER_COUNTS = (0.28, 0.422, 0.72, 0.485)
_PICKER_CONFIRM = (0.729, 0.694)
_PICKER_CLOSE = (0.822, 0.264)
_PICKER_BUTTON_BOX = (0.640, 0.665, 0.820, 0.725)
_CARD_DIM_LEVEL = 215
_CARD_DIM_DELTA = 10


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
MILL_KEYS = dict(
    zip(
        ("salt", "wheat_flour", "moon_potato_mash", "wolf_pepper_powder", "tomato_sauce", "corn_flour", "pie_flour"),
        PRODUCT_LABELS,
        strict=True,
    )
)


def normalize(text) -> str:
    """OCR 文本归一化：全角转半角、去掉空白、忽略大小写。"""
    return "".join(unicodedata.normalize("NFKC", text or "").split()).casefold()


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


class MillHandler(BaseProductionHandler):
    building_feature = FeatureList.home_building_mill

    def select(self, station, product, frame):
        key = MILL_KEYS[product]
        card = self._find_recipe(key)
        if card is None:
            return None
        if not self._select_recipe(card, key):
            raise self._recipe_error(key)
        return self.ui._next_production_frame()

    def prepare(self, station, entry, frame):
        if entry.product == "salt":
            return frame
        if control := self.ui._quality_control(frame):
            return self.ui._refresh_quality(station, entry.product, entry.quality, frame, control)
        key = MILL_KEYS[entry.product]
        self._tap(*_QUANTITY_MIN)
        self.ui.sleep(0.3)
        frame = self._require_material_recipe(key)
        try:
            return self._choose_material(key, entry.quality, frame)
        except OrderReadError:
            # A failed selection must not leave a dialog over the next recipe.
            self._close_picker()
            raise

    def _choose_material(self, key, quality, frame):
        costs = {
            amounts[1]
            for word in self._words(frame, _INGREDIENT_COUNT)
            if (amounts := _amounts(restore_ocr_slash(normalize(word.name), 3)))
        }
        unit_cost = costs.pop() if len(costs) == 1 else None
        opened = self._open_material_picker(key)
        if opened is None:
            return self._require_material_recipe(key)
        picker, choices, selected = opened
        order = self._rank_material_choices(
            picker, choices, unit_cost, selected, not _material_insufficient(frame), quality
        )
        if not order:
            self._close_picker()
            return None
        original_count = len(choices)
        for attempt, index in enumerate(order):
            if attempt:
                reopened = self._open_material_picker(key)
                if reopened is None or len(reopened[1]) != original_count:
                    raise self._recipe_error(key)
                _, choices, selected = reopened
            if index == selected:
                self._close_picker()
                frame = self._require_material_recipe(key)
            else:
                frame = self._confirm_material_choice(key, *choices[index])
            if frame is not None and not _material_insufficient(frame):
                return frame
        if frame is None:
            raise self._recipe_error(key)
        return None

    def verify(self, station, entry, frame):
        if self._in_picker(frame) or not self._detail_matches(frame, MILL_KEYS[entry.product]):
            return False
        control = self.ui._quality_control(frame) if entry.product != "salt" else None
        return (
            self.ui._active_station == station
            and self._in_mill(frame)
            and (control is None or control[0] == entry.quality)
        )

    def _words(self, frame, box, *, enlarge=False):
        if frame is None:
            return []
        if not enlarge:
            return _join_words(self.ui.ocr(*box, frame=frame, threshold=0.35))
        # ok-script 的 target_height 只做缩小。小字漏检时放大局部，再映射回原帧。
        h, w = frame.shape[:2]
        left, top, right, bottom = (round(v * size) for v, size in zip(box, (w, h, w, h), strict=True))
        crop = cv2.resize(frame[top:bottom, left:right], None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        return [
            Box(left + word.x / 2, top + word.y / 2, word.width / 2, word.height / 2, name=word.name)
            for word in _join_words(self.ui.ocr(frame=crop, threshold=0.35))
        ]

    def _matches(self, key, text, *, suffix=False, module=None):
        # 游戏和脚本可以使用不同语言。保留原文供日文匹配，同时兼容简繁混识。
        if module is None:
            module = self.ui.lang.home_order if key == "queue_idle" else self.ui.lang.home_mill
        matchers = self.ui.fix_match_regex(module.matchers_for_all_locales(key))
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

    def _in_mill(self, frame) -> bool:
        # 网格滚动时同一图标也可能经过详情页左侧，需排除建筑管理页。
        if frame is None:
            return False
        icon = self.ui.find_one(
            self.building_feature,
            box=self.ui.box_of_screen(*BUILDING_ICON),
            threshold=0.6,
            frame=frame,
            target_height=MATCH_HEIGHT,
        )
        return icon is not None and not self.ui._ui_page_appear_in_frame(page_home_building, frame)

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
            self.ui.find_button(self.ui.box_of_screen(*_PICKER_BUTTON_BOX), frame=frame, name="mill_material_use")
            is not None
        )

    def _tap(self, *args):
        # ok-script 相对坐标点击不返回值，显式 False 表示没有发送。
        if self.ui.click(*args) is False:
            raise OrderReadError(self.ui.tr("磨坊操作未确认，请检查游戏画面和生产队列。"))

    def _recipe_error(self, key):
        return OrderReadError(
            self.ui.tr("无法确认磨坊配方或原料品质（{product}）。").format(product=self.ui.tr(PRODUCT_LABELS[key]))
        )

    def _select_recipe(self, card, key):
        x, y = card.center()
        for dx in (0.09, 0.0):
            self._tap(int(x + dx * self.ui.width), int(y))
            for frame in self.ui.loop(1.5, raise_if_time_out=False):
                if self._in_mill(frame) and self._detail_matches(frame, key):
                    return True
                self.ui.sleep(0.15)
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
        if self.ui.config.get("灰卡用相对亮度判定", False):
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
            self.ui.log_info(f"Card looks grey (level {level:.0f}), skipped: {PRODUCT_LABELS.get(key, '')}")
        return dimmed

    def _find_recipe(self, key):
        enlarge = False
        for frame in self.ui.loop(3, raise_if_time_out=False):
            if self._in_mill(frame):
                words = self._words(frame, _RECIPE_GRID, enlarge=enlarge)
                for word in words:
                    if self._matches(key, word.name):
                        return None if self._card_dimmed(frame, word, key, words) else word
                enlarge = True
            self.ui.sleep(0.15)
        raise self._recipe_error(key)

    def _open_material_picker(self, key):
        self._tap(*_INGREDIENT)
        for frame in self.ui.loop(2, raise_if_time_out=False):
            if frame is not None and self._in_picker(frame):
                choices = _material_choices(frame)
                selected = [i for i, point in enumerate(choices) if self._slot_selected(frame, *point)]
                if len(selected) == 1:
                    return frame, choices, selected[0]
            # 盐等固定原料打开物品详情。未识别到任何弹窗时不能默认选料成功。
            elif frame is not None and is_detail(frame):
                self.ui.send_key("esc", after_sleep=0.4)
                return None
            self.ui.sleep(0.15)
        raise self._recipe_error(key)

    def _confirm_material_choice(self, key, x: int, y: int) -> np.ndarray | None:
        self._tap(x, y - round(0.05 * self.ui.height))
        for frame in self.ui.loop(2, raise_if_time_out=False):
            if self._in_picker(frame) and self._slot_selected(frame, x, y):
                break
            self.ui.sleep(0.15)
        else:
            raise self._recipe_error(key)
        self._tap(*_PICKER_CONFIRM)
        self.ui.sleep(0.2)
        if (frame := self._wait_material_recipe(key)) is not None:
            return frame

        # 「使用」未生效时仍可试其他品质。此处没有点击生产或消耗原料。
        frame = self.ui.next_frame()
        if self._in_picker(frame) and self._slot_selected(frame, x, y):
            self._close_picker()
            return None
        raise self._recipe_error(key)

    def _wait_material_recipe(self, key) -> np.ndarray | None:
        for frame in self.ui.loop(3, raise_if_time_out=False):
            if self._in_mill(frame) and not self._in_picker(frame) and self._detail_matches(frame, key):
                return frame
            self.ui.sleep(0.15)
        return None

    def _require_material_recipe(self, key):
        frame = self._wait_material_recipe(key)
        if frame is None:
            raise self._recipe_error(key)
        return frame

    def _rank_material_choices(self, frame, choices, unit_cost, selected, selected_available, quality):
        height, width = frame.shape[:2]
        words = self._words(frame, _PICKER_COUNTS)
        ranked = []
        for index, (x, y) in enumerate(choices):
            if index == selected:
                rank = 0 if selected_available else None
            else:
                nearby = {word.name for word in words if _stock_label_near(word, x, y, width, height)}
                rank = _material_stock_rank(nearby.pop(), unit_cost) if len(nearby) == 1 else 2
            if rank is not None:
                ranked.append((rank, index))
        ranked.sort(key=lambda choice: (choice[0], -choice[1] if quality == "high" else choice[1]))
        return [index for _, index in ranked]

    @staticmethod
    def _slot_selected(frame, x, y):
        # 选中槽位的上边缘有一条连续的金色高亮，避免点空后确认了默认品质。
        h, w = frame.shape[:2]
        strip = frame[y - round(0.126 * h) : y - round(0.086 * h), x - round(0.019 * w) : x + round(0.019 * w)]
        hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
        gold = cv2.inRange(hsv, np.array([12, 32, 190]), np.array([35, 255, 255]))
        return bool((gold > 0).mean(axis=1).max() > 0.5)

    def _close_picker(self):
        if not self._in_picker(self.ui.next_frame()):
            return
        self._tap(*_PICKER_CLOSE)
        for frame in self.ui.loop(3, raise_if_time_out=False):
            if frame is not None and not self._in_picker(frame):
                return
            self.ui.sleep(0.15)
        raise OrderReadError(self.ui.tr("磨坊操作未确认，请检查游戏画面和生产队列。"))
