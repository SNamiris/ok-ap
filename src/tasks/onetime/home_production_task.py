"""磨坊、料理铺和工作室共用的生产工位识别、领取与开工确认。"""

from __future__ import annotations

import re
import unicodedata
from enum import Enum, auto

import cv2
from ok import Box

from src.core.account_override_mixin import AccountOverrideMixin
from src.data.feature_list import FeatureList
from src.tasks.home_orders.interface import item_name
from src.tasks.onetime.home_building_task import HomeBuildingTask

_START_BUTTON = (0.766, 0.839)
_QUEUE_BOX = (0.149, 0.500, 0.237, 0.874)
_QUEUE_CENTERS = (0.553, 0.645, 0.737, 0.829)


def normalize(text) -> str:
    """OCR 文本归一化：全角转半角、去掉空白、忽略大小写。"""
    return "".join(unicodedata.normalize("NFKC", text or "").split()).casefold()


class Slot(Enum):
    IDLE = auto()
    BUSY = auto()
    READY = auto()


def _idle_positions(queue: tuple[Slot, ...]) -> set[int]:
    return {index for index, state in enumerate(queue) if state is Slot.IDLE}


def _queue_row(box: Box, height: int) -> int | None:
    y = box.center()[1] / height
    index = min(range(len(_QUEUE_CENTERS)), key=lambda i: abs(y - _QUEUE_CENTERS[i]))
    return index if abs(y - _QUEUE_CENTERS[index]) <= 0.043 else None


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


class ProductionUnavailable(RuntimeError):
    """队列配置或建筑缺失，尚未开工，日常可以安全地处理下一项。"""


class HomeProductionTask(HomeBuildingTask):
    IDLE_SLOT_BOX: tuple[float, float, float, float] | None = None
    _account_override_provider = None

    def _production_config(self, key, default=None):
        """日常沿用独立任务设置，存在账号覆盖时只在本次调用中应用。"""
        value = self.config.get(key, default)
        if self._account_override_provider is not None:
            overrides = self._account_override_provider(type(self).__name__) or {}
            if key in overrides:
                return AccountOverrideMixin._coerce_override_value(value, overrides[key])
        return value

    def _queue_visible(self, frame, recipe) -> bool:
        """确认当前是对应生产页，有需要时同时核对配方。"""
        raise NotImplementedError

    def _queue_error(self) -> RuntimeError:
        raise NotImplementedError

    def _tap(self, *args):
        if self.click(*args) is False:
            raise self._queue_error()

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

    def _matches(self, key, text, *, suffix=False, module=None):
        # 游戏和脚本可以使用不同语言。保留原文供日文匹配，同时兼容简繁混识。
        if module is None:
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

    def _queue(self, frame, *, enlarge=False) -> tuple[Slot, ...] | None:
        """按固定槽位合并进度和状态。任一格缺失或矛盾时整帧待复核。"""
        if frame is None:
            return None
        rows: list[set[Slot]] = [set() for _ in _QUEUE_CENTERS]
        for word in self._words(frame, _QUEUE_BOX, enlarge=enlarge):
            index = _queue_row(word, frame.shape[0])
            if index is None:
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
        # 放大复核仍有缺行时，用同帧的空位图标补充。图标与文字矛盾时仍须重读。
        if enlarge and self.IDLE_SLOT_BOX is not None and not all(rows):
            icons = self.find_feature(
                FeatureList.home_production_idle,
                box=self.box_of_screen(*self.IDLE_SLOT_BOX),
                frame=frame,
                limit=len(rows),
            )
            for icon in icons:
                if (index := _queue_row(icon, frame.shape[0])) is not None:
                    rows[index].add(Slot.IDLE)
        if any(len(states) != 1 for states in rows):
            return None
        return tuple(next(iter(states)) for states in rows)

    def _wait_queue(self, accept_idle=None, *, recipe=None):
        enlarge = False
        for frame in self.loop(5, raise_if_time_out=False):
            if self._queue_visible(frame, recipe):
                queue = self._queue(frame, enlarge=enlarge)
                if queue is not None and (accept_idle is None or accept_idle(queue.count(Slot.IDLE))):
                    return queue
                enlarge = queue is None and not enlarge
            self.sleep(0.15)
        raise self._queue_error()

    def _start_production(self, key, before: set[int]) -> int | None:
        self._tap(*_START_BUTTON)
        unchanged = 0
        enlarge = False
        for frame in self.loop(5, raise_if_time_out=False):
            queue = None
            if self._queue_visible(frame, key):
                queue = self._queue(frame, enlarge=enlarge)
                # 放大后也可能把 0/3 读成 013。读不全就切换倍率，读全后保留有效倍率。
                if queue is None:
                    enlarge = not enlarge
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
