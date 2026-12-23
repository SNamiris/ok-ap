"""Building management controls. Callers own traversal order and the exit page."""

import re
from typing import Final, NamedTuple
from weakref import ref

from cv2.typing import MatLike
from ok import WaitFailedException
from ok.feature.Box import Box

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.home_buildings import HomeBuilding
from src.data.home_orders import CRAFTS_BY_BUILDING
from src.data.page import page_home
from src.home.reading import clean
from src.image.home_buildings import (
    BUILDING_GRID,
    FIRST_ROW_CENTER,
    building_card_number,
    building_grid_clear,
    building_grid_origin,
    building_scroll_direction,
    find_building_cards,
    matches_building_detail,
)
from src.image.stability import RegionSettle, changed_pixel_ratio, stability_sample

_TILE_NUMBER = re.compile(r"no\.?([1-9][0-9]?)", re.IGNORECASE)


class _GridPosition(NamedTuple):
    origin: float | None
    sample: MatLike

    def moved_from(self, previous: "_GridPosition") -> bool:
        # Workers and product bubbles animate even when the grid is stationary.
        if self.origin is not None and previous.origin is not None:
            return abs(self.origin - previous.origin) > 30
        return changed_pixel_ratio(self.sample, previous.sample) >= 0.08


class BuildingNavigator:
    MAX_SCROLLS: Final = 5
    SCROLL_AFTER_SLEEP: Final = 0.0
    SCROLL_SETTLE_POLL: Final = 0.05
    SCROLL_SETTLE_MAX_RATIO: Final = 0.05

    def __init__(self, task: BaseGameTask):
        self.task = task
        self._number_frame = None
        self._number_labels: list[tuple[int, Box]] = []

    def queue_visible(self, frame) -> bool:
        """用队列折角确认当前帧仍是建筑详情页。"""
        return (
            frame is not None
            and self.task.find_one(
                FeatureList.home_production_queue,
                box=self.task.box_of_screen(0.175, 0.65, 0.26, 0.81),
                threshold=0.8,
                frame=frame,
            )
            is not None
        )

    def on_building(self, frame, building: HomeBuilding) -> bool:
        # 列表滚动时也会经过同一坐标，队列和建筑必须在同一帧内出现。
        return self.queue_visible(frame) and matches_building_detail(frame, building)

    def _locate_card(self, building: HomeBuilding, frame, target: Box, number: int | None) -> Box | None:
        if number is not None:
            matches = [card for n, card in self.numbered_cards(building, frame) if n == number]
            return matches[0] if len(matches) == 1 else None
        x, y = target.center()
        for card in self.cards(building, frame).values():
            cx, cy = card.center()
            if abs(cx - x) < target.width / 2 and abs(cy - y) < target.height / 2:
                return card
        return None

    def open(self, building: HomeBuilding, target: Box, *, number: int | None = None) -> None:
        """有格号时从当前屏定向查找。无格号时只接受调用方已定位的原格。"""
        last_click = None
        before = None
        settle: RegionSettle | None = None
        down = False
        reversed_once = False
        missing_labels = 0
        attempts = 0
        steps = 0
        for frame in self.task.loop(10, raise_if_time_out=False):
            if frame is not None and self.on_building(frame, building):
                # 详情页只能核实类型，进入循环前打开的可能是另一座同类建筑。
                if number is not None and last_click is None:
                    if settle is not None:
                        settle.reset_baseline()
                    continue
                return
            if last_click is not None and self.task.active_time() - last_click < 0.6:
                continue
            if frame is None or not self.list_ready(frame):
                if settle is not None:
                    settle.reset_baseline()
                continue
            # 截图后端可能复用缓冲区，识别结果只在本次迭代中共享。
            self._number_frame = None
            sample = None
            if settle is not None:
                sample = self._grid_sample(frame)
                if not settle.update(sample, self.task.active_time()):
                    self.task.sleep(self.SCROLL_SETTLE_POLL)
                    continue
            if card := self._locate_card(building, frame, target, number):
                self.task.click_box(card, after_sleep=0)
                last_click = self.task.active_time()
                settle = None
                continue
            if number is None or last_click is not None:
                continue

            current = self._position(frame, numbered=True, sample=sample)
            missing_labels = 0 if self._number_labels else missing_labels + 1
            if current.origin is not None:
                direction = building_scroll_direction(current.origin, number)
                if direction is None:
                    # 目标行在屏内，等图标可辨认，不能按推算坐标点击。
                    continue
                down = direction
            elif self._number_labels:
                # Conflicting grid numbers do not establish a safe direction.
                continue
            elif missing_labels == 1:
                # 忽略偶发的格号缺失，再用新帧确认。
                continue
            moved = before is not None and current.moved_from(before)
            if moved:
                attempts = 0
                steps += 1
            bounced = not moved and settle is not None and settle.bounced(current.sample)
            if bounced or attempts >= 3 or steps >= 2 * self.MAX_SCROLLS:
                # 没有格号时先向上试探，到顶后只反向一次。
                if reversed_once or current.origin is not None:
                    break
                down = not down
                reversed_once = True
                attempts = steps = 0
            before = current
            settle = self._scroll_grid(current, -9 if down else 9)
            attempts += 1
        raise WaitFailedException(f"Could not enter building {building} (number={number})")

    def list_visible(self, frame) -> bool:
        return frame is not None and self.task.find_one(FeatureList.home_building_check, frame=frame) is not None

    def list_ready(self, frame) -> bool:
        return self.list_visible(frame) and building_grid_clear(frame)

    def list_frame(self):
        """返回时右侧页签先于详情面板淡出，等到卡片之间露出纸面再读列表。"""
        for frame in self.task.loop(5, raise_if_time_out=False):
            if self.list_ready(frame):
                self._number_frame = None
                return frame
        raise WaitFailedException("Building Management did not appear")

    def cards(self, building: HomeBuilding, frame=None) -> dict[tuple[int, int], Box]:
        """Read one ready list frame, even when the target is absent."""
        return find_building_cards(self.list_frame() if frame is None else frame, building)

    def _labels(self, frame) -> list[tuple[int, Box]]:
        if self._number_frame is None or self._number_frame() is not frame:
            self._number_labels = [
                (int(match[1]), word)
                for word in self.task.ocr(*BUILDING_GRID, frame=frame, threshold=0.8)
                if word.name and (match := _TILE_NUMBER.fullmatch(clean(word.name)))
            ]
            self._number_frame = ref(frame)
        return self._number_labels

    def _grid_sample(self, frame) -> MatLike:
        return stability_sample(self.task.box_of_screen(*BUILDING_GRID).crop_frame(frame))

    def _position(self, frame, *, numbered: bool, sample: MatLike | None = None) -> _GridPosition:
        origin = building_grid_origin(frame, self._labels(frame)) if numbered else None
        return _GridPosition(origin, self._grid_sample(frame) if sample is None else sample)

    def _scroll_grid(self, current: _GridPosition, ticks: int) -> RegionSettle:
        self.task.scroll_relative(0.5, 0.5, ticks, after_sleep=self.SCROLL_AFTER_SLEEP)
        return RegionSettle(current.sample, self.task.active_time(), max_settle_ratio=self.SCROLL_SETTLE_MAX_RATIO)

    def numbered_cards(self, building: HomeBuilding, frame) -> list[tuple[int | None, Box]]:
        """给当前列表帧的卡片附上格号，供本次遍历去重。空读数也只在同一帧复用。"""
        if frame is None or not (cards := self.cards(building, frame)):
            return []
        labels = self._labels(frame)
        return [
            (building_card_number(frame, column, card, labels), card) for (_, column), card in sorted(cards.items())
        ]

    def _detail_visible(self, frame):
        return frame is not None and (
            self.queue_visible(frame)
            or matches_building_detail(frame, HomeBuilding.FORGE)
            or any(matches_building_detail(frame, b) for b in CRAFTS_BY_BUILDING)
        )

    def close(self) -> None:
        for frame in self.task.loop(5, raise_if_time_out=False):
            if self.list_ready(frame):
                return
            if self._detail_visible(frame):
                self.task.send_key("esc", after_sleep=0.6)
        raise WaitFailedException("Building Management did not appear")

    def leave_list(self) -> None:
        for frame in self.task.loop(6, raise_if_time_out=False):
            if frame is None:
                continue
            if self.task._ui_page_appear_in_frame(page_home, frame):
                return
            if self.list_ready(frame):
                self.task.send_key("esc", after_sleep=0.6)
        raise WaitFailedException("Could not leave Building Management")

    def ensure_list(self) -> None:
        """复用已打开的列表，从生产详情返回，或从家园主页点击管理入口。"""
        frame = self.task.next_frame()
        if frame is None:
            raise WaitFailedException("Missing frame while opening Building Management")
        if self.list_ready(frame):
            return
        if self._detail_visible(frame):
            self.close()
            return
        if not self.task.ui_ensure(page_home):
            raise WaitFailedException("Could not reach home")
        # 家园淡入时入口已经可见，但游戏可能忽略第一次点击。只在同一帧
        # 仍能确认家园和管理入口时重试，翻书或进入列表后不再点旧位置。
        retry_at = 0.0
        for frame in self.task.loop(10, raise_if_time_out=False):
            if self.list_visible(frame):
                return
            now = self.task.active_time()
            if frame is None or now < retry_at or not self.task._ui_page_appear_in_frame(page_home, frame):
                continue
            if target := self.task.find_one(FeatureList.home_building_manage, frame=frame):
                self.task.click_box(target, after_sleep=0)
                retry_at = now + 1
        raise WaitFailedException("Building Management did not appear")

    def scroll(self, *, down: bool, numbered: bool = False) -> bool:
        """滚动两行，等停稳后再判定位移。弹回原位或三次未动才视为触边。"""
        before = None
        settle: RegionSettle | None = None
        attempts = 0
        for frame in self.task.loop(8, raise_if_time_out=False):
            if frame is None or not self.list_ready(frame):
                if settle is not None:
                    settle.reset_baseline()
                continue
            self._number_frame = None
            sample = self._grid_sample(frame)
            if settle is not None and not settle.update(sample, self.task.active_time()):
                self.task.sleep(self.SCROLL_SETTLE_POLL)
                continue
            current = self._position(frame, numbered=numbered, sample=sample)
            if numbered and current.origin is None:
                # Indexed jumps need a reliable start and end. With either
                # reading missing, an animation could count as an entire page.
                continue
            if not down and current.origin is not None and abs(current.origin - FIRST_ROW_CENTER) <= 12:
                return True
            if before is not None:
                if current.moved_from(before):
                    return False
                if attempts >= 3 or (settle is not None and settle.bounced(sample)):
                    if not down and numbered:
                        raise WaitFailedException("Could not verify first building page")
                    return True
            else:
                before = current
            settle = self._scroll_grid(current, -18 if down else 18)
            attempts += 1
        raise WaitFailedException("Could not verify building grid position")

    def seek(self, current: int | None, target: int) -> None:
        """只用于建立索引和无编号格。未知位置或回退时先找页首。"""
        if current is None or target < current:
            for _ in range(self.MAX_SCROLLS):
                if self.scroll(down=False, numbered=True):
                    break
            else:
                raise WaitFailedException("Could not verify first building page")
            current = 0
        for _ in range(current, target):
            if self.scroll(down=True, numbered=True):
                raise WaitFailedException("Could not reach indexed building page")
