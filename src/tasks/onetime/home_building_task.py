"""家园建筑列表扫描与任务基类。"""

from typing import Final

from ok.feature.Box import Box

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.page import page_home, page_home_building, page_main
from src.image.stability import hamming_distance, perceptual_hash


class HomeBuildingTask(BaseGameTask):
    """扫描并处理家园建筑。

    家园建筑扫描流程：
    ├─ 进入建筑管理
    ├─ 每轮扫描两行
    │  ├─ _find_row_buildings 多帧检测建筑，按行列去重
    │  ├─ 按行列倒序逐个调用 _visit_building
    │  │  ├─ 点击建筑，等待子类确认进入
    │  │  ├─ 调用子类处理建筑
    │  │  └─ 返回建筑管理
    │  ├─ 每处理完一个建筑计数一次，达到数量上限立即停止
    │  └─ 向下滚动两行，画面未移动则停止
    └─ 扫描结束后返回主界面
    """

    ROW_COUNT: Final = 2
    COLUMN_COUNT: Final = 4
    ROW_BOUNDARIES: tuple[float, float] = (0.20, 0.78)
    COLUMN_BOUNDARIES: Final = (0.08, 0.80)
    MAX_SCROLLS: Final = 5
    MAX_BUILDINGS: int
    building_feature: FeatureList

    def is_building_open(self) -> bool:
        """判断是否进入建筑详情页，由子类实现。

        Returns:
            bool: 已进入详情页时为 True。
        """
        raise NotImplementedError

    def process_building(self) -> None:
        """处理已打开的建筑，由子类实现。"""
        raise NotImplementedError

    def _find_row_buildings(self) -> dict[tuple[int, int], Box]:
        """多帧识别两行建筑，并按行列去重。

        Returns:
            dict[tuple[int, int], Box]: 行列序号到匹配位置的映射。
        """
        area = self.box_of_screen(
            self.COLUMN_BOUNDARIES[0], self.ROW_BOUNDARIES[0], self.COLUMN_BOUNDARIES[-1], self.ROW_BOUNDARIES[-1]
        )
        stations: dict[tuple[int, int], Box] = {}
        # 建筑图标会变化，多帧扫描并按列去重，避免漏检或重复处理。
        for frame in self.loop(2, raise_if_time_out=False):
            for station in self.find_feature(self.building_feature, box=area, frame=frame, threshold=0.8):
                column = int((station.center()[0] - area.x) * self.COLUMN_COUNT / area.width)
                row = int((station.center()[1] - area.y) * self.ROW_COUNT / area.height)
                if 0 <= column < self.COLUMN_COUNT and 0 <= row < self.ROW_COUNT and (row, column) not in stations:
                    stations[row, column] = station
            if self.MAX_BUILDINGS == 1 and stations:
                break
        return stations

    def _visit_building(self, station: Box) -> None:
        """进入建筑，处理后返回建筑管理。

        Args:
            station: 建筑模板匹配框。
        """
        self.wait_until(
            self.is_building_open,
            time_out=10,
            raise_if_not_found=True,
            pre_action=lambda station=station: self.click_box(station, after_sleep=1),
        )
        self.logger.info(f"建筑扫描：已进入坐标 {station.center()} 的建筑")
        self.process_building()
        self.send_key("esc", after_sleep=1)
        self.ui_ensure(page_home_building)

    def _scroll_to_next_row_at_end(self) -> bool:
        """向下滚动两行，并判断列表是否已到末尾。

        Returns:
            bool: 滚动前后的列表画面近似不变时返回 True。
        """
        area = self.box_of_screen(0.0880, 0.1213, 0.7995, 0.8694)
        before = perceptual_hash(area.crop_frame(self.next_frame()))
        self.scroll_relative(0.5, 0.5, -18, after_sleep=0.2)
        after = perceptual_hash(area.crop_frame(self.next_frame()))
        return hamming_distance(before, after) <= 3

    def run(self, *, shared_visit: bool = False) -> None:
        """日常连做时复用建筑管理，独立运行时从家园中枢进入并在结束后归位。"""
        if not shared_visit:
            self.ui_ensure(page_home)
            self.wait_click_feature(
                FeatureList.home_building_manage, time_out=10, raise_if_not_found=True, after_sleep=1
            )
        self.ui_ensure(page_home_building)
        matched = 0
        if shared_visit:
            # 上一座建筑可能在列表底部。单座建筑先查当前屏，命中即可省掉整次滚动。
            if self.MAX_BUILDINGS == 1 and (visible := self._find_row_buildings()):
                self._visit_building(visible[max(visible)])
                return
            self.scroll_relative(0.5, 0.5, 18 * self.MAX_SCROLLS, after_sleep=0.35)
        for scroll_index in range(self.MAX_SCROLLS):
            self.logger.info(f"建筑扫描：检查第 {scroll_index * self.ROW_COUNT + 1} 行起的两行")
            stations = self._find_row_buildings()
            # 末尾画面可能与上一屏重叠，倒数第二行可能已识别过，因此先处理最后一行。
            for indices in sorted(stations, reverse=True):
                self._visit_building(stations[indices])
                matched += 1
                if matched >= self.MAX_BUILDINGS:
                    break
            if matched >= self.MAX_BUILDINGS or self._scroll_to_next_row_at_end():
                self.logger.info("建筑扫描：结束")
                break
        else:
            self.logger.warning(f"建筑扫描：达到 {self.MAX_SCROLLS} 次滚动上限")
        if not shared_visit:
            self.ui_ensure(page_main)
