"""领取孵化结果，并按白名单选择可以开始孵化的蛋。"""

from dataclasses import dataclass
from itertools import product
from unicodedata import normalize

from src.data.feature_list import FeatureList
from src.icons import Icons
from src.image.home_hatch import egg_corner_clear, egg_selection_visible, egg_trait_rows
from src.tasks.onetime.home_building_task import HomeBuildingTask

_EGG_COLUMNS = (780, 950, 1120, 1290, 1460)
_EGG_ROWS = (326, 524, 722, 920, 1118)
_PILLAR_TITLE = (118, 214, 299, 291)
_HATCH_IDLE = (393, 770, 560, 1233)
_DETAIL_NAME = (1674, 275, 2268, 334)
_DETAIL_DESCRIPTION = (1660, 608, 2275, 745)
_DETAIL_ACTION = (1870, 1172, 2225, 1242)
_HATCH_PROMPT = (1180, 640, 1670, 740)
_HATCH_CONFIRM_BUTTON = (1435, 818, 1882, 946)
_STOP_EGG_NAME = "曦光之蛋"


@dataclass(frozen=True)
class _EggSlot:
    row: int
    column: int

    def box(self, left, top, right, bottom):
        x = _EGG_COLUMNS[self.column]
        y = _EGG_ROWS[self.row]
        return x + left, y + top, x + right, y + bottom


def _egg_label(text: str) -> str:
    return "".join(normalize("NFKC", text).split()).rstrip(".。")


class _HatchClaimInterrupted(RuntimeError):
    """领取过程中未能回到预期界面。"""


class HomeHatchTask(HomeBuildingTask):
    """处理孵化柱中已完成的孵化。

    孵化柱处理流程：
    ├─ 确认已进入孵化柱页面
    ├─ 领取已完成的孵化，最多 4 次
    │  ├─ 搜索并点击领取，等待结果
    │  └─ 关闭结果页面，等待返回孵化柱页面
    └─ 领取中断时返回主界面，重新扫描孵化柱
    """

    MAX_CLAIMS = 4
    MAX_CLAIM_RESTARTS = 2
    MAX_BUILDINGS = 3
    building_feature = FeatureList.home_hatch_station
    _start_eggs = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.visible = False
        self.name = "自动孵化"
        self.description = "领取已孵化的奇波"
        self.icon = Icons.Task

    def run(self, *, shared_visit: bool = False) -> None:
        for attempt in range(self.MAX_CLAIM_RESTARTS + 1):
            try:
                if shared_visit:
                    super().run(shared_visit=True)
                else:
                    super().run()
                return
            except _HatchClaimInterrupted as exc:
                self.logger.warning(f"孵化领取：{exc}，返回主界面")
                self.ensure_main()
                if attempt == self.MAX_CLAIM_RESTARTS:
                    raise

    def run_with_egg_hatching(self, *, shared_visit: bool = False) -> None:
        """本轮各桩共用蛋列表，找不到可孵化的蛋后只继续领取。"""
        self._start_eggs = True
        try:
            self.run(shared_visit=shared_visit)
        finally:
            self._start_eggs = False

    def is_building_open(self, frame=None) -> bool:
        """通过蛋列表右下角识别孵化柱详情页。"""
        return bool(
            self.find_one(
                FeatureList.tutorial_close,
                box=self.box_of_screen(0.63, 0.79, 0.69, 0.89),
                frame=frame,
            )
        )

    def process_building(self) -> None:
        """领取当前孵化柱中已完成的奇波，再按设置填补空位。"""
        claim_area = self.box_of_screen(0.18, 0.49, 0.25, 0.90)
        claimed = 0
        for _ in range(self.MAX_CLAIMS):
            claim = self._find_hatch_claim(claim_area)
            if not claim:
                break
            self.click(claim, after_sleep=1)
            self.logger.info(f"孵化领取：已点击第 {claimed + 1} 次领取，等待结果")
            self._wait_and_close_hatch_result(claim_area)
            claimed += 1
        self.logger.info(f"孵化领取：本柱完成 {claimed} 次领取")
        if self._start_eggs:
            self._start_initial_eggs()

    def _find_hatch_claim(self, claim_area):
        pillar_open = False
        for frame in self.loop(2, raise_if_time_out=False):
            if frame is None:
                continue
            pillar_open = self.is_building_open(frame)
            if pillar_open and (claim := self.find_one(FeatureList.home_hatch_collect, box=claim_area, frame=frame)):
                return claim
        if not pillar_open:
            raise _HatchClaimInterrupted("查找领取按钮时未识别到孵化柱")
        return None

    def _wait_and_close_hatch_result(self, claim_area) -> None:
        for frame in self.loop(10, raise_if_time_out=False):
            if frame is None:
                continue
            if self.find_one(FeatureList.home_hatch_result, frame=frame):
                self.click(0.5, 0.93, after_sleep=1)
                break
            # 左侧可能被危机讨伐入口占用，只在孵化柱详情页补点领取。
            if self.is_building_open(frame) and (
                claim := self.find_one(FeatureList.home_hatch_collect, box=claim_area, frame=frame)
            ):
                self.click(claim, after_sleep=1)
        else:
            raise _HatchClaimInterrupted("点击领取后未识别到孵化结果")

        for frame in self.loop(10, raise_if_time_out=False):
            if frame is None:
                continue
            if self.is_building_open(frame):
                return
            if self.find_one(FeatureList.home_hatch_result, frame=frame):
                self.click(0.5, 0.93, after_sleep=1)
        raise _HatchClaimInterrupted("关闭孵化结果后未识别到孵化柱")

    def _egg_box(self, region):
        x, y, right, bottom = region
        return self.box_of_screen(x / 2560, y / 1440, right / 2560, bottom / 1440)

    def _egg_read(self, frame, region, *keys):
        match = [pattern for key in keys for pattern in self.lang.home.matchers_for_all_locales(key)]
        return self.ocr(box=self._egg_box(region), frame=frame, match=match)

    def _egg_slot_name(self, frame, slot) -> str:
        region = slot.box(-77, 69, 77, 106)
        labels = self._egg_read(frame, region, "egg_hatch_list", "egg_hatch_stop")
        return _egg_label(labels[0].name) if len(labels) == 1 else ""

    def _egg_corner_clear(self, frame, slot):
        return egg_corner_clear(self._egg_box(slot.box(24, -75, 65, -32)).crop_frame(frame))

    def _egg_slot_selected(self, frame, slot):
        return egg_selection_visible(self._egg_box(slot.box(-12, -63, 12, -46)).crop_frame(frame))

    def _egg_traits_safe(self, frame, healthy):
        descriptions = self._egg_read(frame, _DETAIL_DESCRIPTION, "egg_hatch_plain_desc")
        if len(descriptions) != 1:
            return False
        description_y = descriptions[0].y * 1440 / frame.shape[0]
        if not 615 <= description_y <= (709 if healthy else 657):
            return False

        bottom = description_y - 8
        trait_region = (1656, 554, 2270, bottom)
        badge_box = self._egg_box((1664, 554, 1788, bottom))
        rows = egg_trait_rows(badge_box.crop_frame(frame))
        if rows is None or len(rows) != int(healthy):
            return False
        if self._egg_read(frame, trait_region, "egg_hatch_special"):
            return False

        labels = self.ocr(box=self._egg_box(trait_region), frame=frame)
        if not healthy:
            return not labels
        aptitude = self._egg_read(frame, trait_region, "egg_hatch_aptitude")
        explanation = self._egg_read(frame, trait_region, "egg_hatch_aptitude_desc")
        if len(labels) != 2 or len(aptitude) != 1 or len(explanation) != 1:
            return False
        top, end = rows[0]
        return all(
            badge_box.y + top - 5 <= part.center()[1] <= badge_box.y + end + 5 for part in (*aptitude, *explanation)
        )

    def _safe_egg_start(self, frame, slot, prefix):
        if not self._egg_slot_selected(frame, slot):
            return None
        titles = self._egg_read(frame, _DETAIL_NAME, "egg_hatch_name", "egg_hatch_stop")
        if len(titles) != 1:
            return None
        title = _egg_label(titles[0].name)
        if title == _STOP_EGG_NAME:
            return _STOP_EGG_NAME
        if not title.startswith(prefix):
            return None
        if self._egg_read(frame, _DETAIL_ACTION, "egg_hatch_cancel"):
            return None
        actions = self._egg_read(frame, _DETAIL_ACTION, "egg_hatch_start")
        healthy = bool(self._egg_read(frame, _DETAIL_NAME, "egg_hatch_healthy_name"))
        if healthy != prefix.startswith("健康的") or (not healthy and not self._egg_corner_clear(frame, slot)):
            return None
        if len(actions) == 1 and self._egg_traits_safe(frame, healthy):
            return actions[0]
        return None

    def _has_idle_hatch_slot(self, frame) -> bool:
        return bool(
            self.ocr(
                box=self._egg_box(_HATCH_IDLE),
                frame=frame,
                match=self.lang.home_order.matchers_for_all_locales("queue_idle"),
            )
        )

    def _confirm_started_egg(self) -> bool | None:
        confirmed = False
        prompt_open = False
        pillar_since = None
        for frame in self.loop(6, raise_if_time_out=False):
            if frame is None:
                continue
            prompt_open = bool(self._egg_read(frame, _HATCH_PROMPT, "egg_hatch_confirm"))
            if prompt_open:
                pillar_since = None
                if not confirmed:
                    buttons = self.ocr(
                        box=self._egg_box(_HATCH_CONFIRM_BUTTON),
                        frame=frame,
                        match=self.lang.example.matchers_for_all_locales("confirm_button"),
                    )
                    if len(buttons) == 1:
                        # 确认后游戏会延迟选中第一格，等列表重排完成再回选原格。
                        self.click(buttons[0], after_sleep=1.5)
                        confirmed = True
                continue
            if not self._egg_read(frame, _PILLAR_TITLE, "egg_hatch_pillar"):
                pillar_since = None
                continue
            now = self.active_time()
            if pillar_since is None:
                pillar_since = now
            elif now - pillar_since >= 0.2:
                return self._has_idle_hatch_slot(frame)
        if prompt_open:
            self.send_key("esc", after_sleep=0.4)
        return None

    def _mark_eggs_exhausted(self) -> None:
        self._start_eggs = False
        self.logger.info("孵蛋：仍有空位但未找到可孵化的蛋，本轮后续孵化桩只领取奇波")

    def _try_start_egg(self, slot, prefix) -> bool | None:
        """Return True to recheck this cell, False to stop, or None to advance."""
        self.click(self._egg_box(slot.box(-8, -8, 8, 8)), after_sleep=0.25)
        safe_since = None
        for frame in self.loop(2.5, raise_if_time_out=False):
            action = self._safe_egg_start(frame, slot, prefix) if frame is not None else None
            if action == _STOP_EGG_NAME:
                self._mark_eggs_exhausted()
                return False
            if action is None:
                safe_since = None
                continue
            now = self.active_time()
            if safe_since is None:
                safe_since = now
            elif now - safe_since >= 0.2:
                if not self._has_idle_hatch_slot(frame):
                    return False
                self.click(action, after_sleep=0.45)
                has_idle = self._confirm_started_egg()
                position = f"第 {slot.row + 1} 行第 {slot.column + 1} 格"
                if has_idle is not None:
                    state = "仍有空位" if has_idle else "没有空位"
                    self.logger.info(f"孵蛋：{position}提交后左侧{state}")
                else:
                    self.logger.warning(f"孵蛋：{position}提交后未确认返回孵化桩，跳过此格")
                    frame = self.next_frame()
                    if frame is None or self._egg_read(frame, _HATCH_PROMPT, "egg_hatch_confirm"):
                        return False
                return has_idle
        return None

    def _start_initial_eggs(self) -> None:
        for frame in self.loop(2.5, raise_if_time_out=False):
            if frame is not None and self._egg_read(frame, _PILLAR_TITLE, "egg_hatch_pillar"):
                break
        else:
            return
        for row, column in product(range(len(_EGG_ROWS)), range(len(_EGG_COLUMNS))):
            slot = _EggSlot(row, column)
            while True:
                if frame is None or not self._egg_read(frame, _PILLAR_TITLE, "egg_hatch_pillar"):
                    return
                if not self._has_idle_hatch_slot(frame):
                    return
                prefix = self._egg_slot_name(frame, slot)
                if prefix == _STOP_EGG_NAME:
                    self._mark_eggs_exhausted()
                    return
                if not prefix or (not prefix.startswith("健康的") and not self._egg_corner_clear(frame, slot)):
                    frame = self.next_frame()
                    break
                has_idle = self._try_start_egg(slot, prefix)
                if has_idle is False:
                    return
                frame = self.next_frame()
                if has_idle is None:
                    break
                # The game moves the queued egg to the front. Check the egg now at this position.
        self._mark_eggs_exhausted()
