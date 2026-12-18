from __future__ import annotations

import re
from dataclasses import dataclass
from typing import ClassVar

from ok import CannotFindException, TaskDisabledException, WaitFailedException, find_boxes_by_name

from src.combat import Combat
from src.core.base_game_task import BaseGameTask
from src.core.detector.ocr_detector import OcrDetector
from src.data.feature_list import FeatureList
from src.data.page import (
    Page,
    PageNotFoundError,
    page_commission_daily_boss,
    page_commission_daily_equipment,
    page_commission_daily_material,
    page_main,
)
from src.icons import Icons
from src.image.button_detector import ButtonThresholds
from src.image.numeric_ocr import decode_digit_pair, recognize_crops, split_power_count
from src.tasks.queue_members import InvalidMember, ReviewRequired, run_as_preset

# 中文名用于持久化配置，语义键对应 assets/lang/commission.json 的游戏内名称。
COMMISSION_NAME_KEYS = {
    "daily_material": {
        "银光闪闪": "silver_glimmer",
        "结晶萃取": "crystal_extraction",
        "千锤百炼": "hundredfold_tempering",
    },
    "daily_boss": {
        "无惧之战砧": "fearless_anvil",
        "凋零的挽歌": "withering_elegy",
        "温和的雷鸣": "gentle_thunder",
        "深巢梦魇": "deep_nest_nightmare",
        "林间幻梦": "forest_dream",
        "吞噬之渊": "devouring_abyss",
        "焚灼之域": "scorching_domain",
    },
    "daily_equipment": {
        "苍雷之卫": "azure_thunder_guard",
        "烈炎之佑": "blazing_flame_guard",
        "常青之庇": "evergreen_shelter",
        "湍流之守": "torrent_guard",
        "丘薮之陲": "hill_frontier",
        "长风之护": "gale_guard",
        "厚岩之盾": "stone_shield",
        "严寒之屏": "frost_barrier",
        "日月之捍": "sun_moon_guard",
        "急炽之御": "searing_guard",
    },
    "event": {"祖灵战歌": "ancestral_war_song"},
}
ALL_COMISSIONS = {group: list(stages) for group, stages in COMMISSION_NAME_KEYS.items()}

COMMISSION_PAGES = {
    "daily_material": page_commission_daily_material,
    "daily_boss": page_commission_daily_boss,
    "daily_equipment": page_commission_daily_equipment,
}

COMMISSION_COSTS = {
    "daily_material": 30,
    "daily_boss": 30,
    "daily_equipment": 40,
}

# 卡片名称随卡面高低错落，详情标题的高度也随界面布局变化。
COMMISSION_LABEL_BOX = (0.082, 0.52, 0.645, 0.743)
COMMISSION_TITLE_BOX = (0.681, 0.219, 0.981, 0.320)
# 副本内左上角的当前目标，下面另列的三星条件在战斗期间也会显示。
COMMISSION_OBJECTIVE_BOX = (0.012, 0.110, 0.350, 0.150)
# 两种布局中「单人挑战」都位于「多人匹配」右侧。
COMMISSION_SOLO_BOXES = ((0.863, 0.716, 0.953, 0.746), (0.837, 0.800, 0.956, 0.838))
COMMISSION_SOLO_BUTTON = ButtonThresholds.for_dark_button(
    require_backdrop=True,
    min_backdrop_ratio=0.78,
    center_x_range=(0.1, 0.9),
    box_name="commission_solo",
)

# 取按钮内侧避开圆角，中央检测区域为不同语言的文字留出宽度。
COMMISSION_START_BOX = (0.728, 0.851, 0.914, 0.897)
COMMISSION_START_BUTTON = ButtonThresholds.for_button(
    text_hsv=((8, 65, 35), (36, 255, 155)),
    backdrop_hsv=((18, 60, 195), (35, 255, 255)),
    name="commission_start",
    center_x_range=(0.15, 0.85),
    min_backdrop_ratio=0.80,
)
# 结算页两个深灰按钮并排，「返回」在「再次挑战」左侧。
COMMISSION_RETURN_BOX = (0.608, 0.853, 0.727, 0.894)
COMMISSION_RETURN_BUTTON = ButtonThresholds.for_dark_button(
    require_backdrop=True,
    min_backdrop_ratio=0.80,
    center_x_range=(0.15, 0.85),
    box_name="commission_return",
)

BOARD_POWER_BOX = (0.870, 0.038, 0.923, 0.064)

# F1 活动列表和活动关卡页共用左上标题位置。关卡页的体力在活动货币左边。
EVENT_HEADER_BOX = (0.043, 0.012, 0.19, 0.068)
EVENT_LIST_BOX = (0.012, 0.105, 0.214, 0.936)
EVENT_VIEW_BOX = (0.710, 0.773, 0.925, 0.836)
EVENT_POWER_BOX = (0.763, 0.023, 0.818, 0.058)
EVENT_COST_BOX = (0.900, 0.600, 0.921, 0.645)
EVENT_CHAPTER_BOX = (0.68, 0.150, 0.915, 0.215)
EVENT_TEAM_TITLE_BOX = (0.14, 0.34, 0.445, 0.418)
EVENT_CHALLENGE_BOX = (0.731, 0.900, 0.862, 0.942)
EVENT_OBJECTIVE_BOX = (0.022, 0.296, 0.350, 0.337)

# 开箱弹窗右侧是「领取结算」，左侧是「不领取结算」。体力位置与委托列表不同。
EVENT_CHEST_POWER_BOX = (0.797, 0.021, 0.858, 0.060)
CHEST_POWER_BOX = (0.910, 0.032, 0.963, 0.071)
CHEST_CLAIM_BOX = (0.676, 0.673, 0.781, 0.714)
CHEST_CLAIM_BUTTON = COMMISSION_RETURN_BUTTON.with_(box_name="commission_claim")
# 同一行显示消耗和当前倍数，下拉选项在其下方。按数字定位，兼容不同语言的文字宽度。
CHEST_REWARD_BOX = (0.22, 0.35, 0.805, 0.528)


@dataclass(frozen=True)
class EventStage:
    chapter: str
    power: int
    cost: int

    def same_stage(self, other: EventStage) -> bool:
        return self.chapter == other.chapter and self.cost == other.cost

    def follows(self, previous: EventStage) -> bool:
        return self.same_stage(previous) and self.power < previous.power


class CommissionUnconfirmed(RuntimeError):
    """A battle may already have spent power. Never repeat it to resolve an uncertain result."""


class CommissionDailyTask(BaseGameTask):
    """委托预设按场交回队列；各入口统一通过 advance_commission 核实结算。"""

    queue_replay_safe = True
    sub_task_default_config: ClassVar[dict] = {
        "选择委托": "银光闪闪",
        "使用游戏内自动战斗": False,
    }
    # 与 sub_task_default_config 同键的说明文案
    sub_task_config_description: ClassVar[dict] = {
        "选择委托": "活动委托会挑战游戏中当前选中的关卡，请先三星通关。",
        "使用游戏内自动战斗": "关闭时由脚本战斗，通关后开启游戏内自动战斗领取奖励。",
    }
    # 与 sub_task_default_config 同键的控件类型
    sub_task_config_type: ClassVar[dict] = {
        "选择委托": {
            "type": "drop_down",
            "options": [stage for stages in ALL_COMISSIONS.values() for stage in stages],
            "option_groups": {
                "每日委托-基础材料": ALL_COMISSIONS["daily_material"],
                "每日委托-首领挑战": ALL_COMISSIONS["daily_boss"],
                "每日委托-武备获取": ALL_COMISSIONS["daily_equipment"],
                "活动": ALL_COMISSIONS["event"],
            },
        },
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "委托每日"
        self.icon = Icons.Task
        self.description = self.tr(
            "请先解锁该关的自动战斗。出现开箱弹窗时，按当前体力选择可领取的最高倍数，最多 3 倍。"
        )
        self.default_config.update(self.sub_task_default_config)
        self.config_description.update(self.sub_task_config_description)
        self.config_type.update(self.sub_task_config_type)
        self.commission_types = {name: group for group, stages in COMMISSION_NAME_KEYS.items() for name in stages}

    @property
    def commission_name(self):
        return self._sub_task_cfg("选择委托")

    @property
    def commission_type(self):
        return self.commission_types[self.commission_name]

    def _commission_names(self):
        name = self.commission_name
        key = COMMISSION_NAME_KEYS[self.commission_types[name]][name]
        return self.lang.commission.matchers_for_all_locales(key) or [name]

    def should_ensure_main_on_start(self):
        if self.commission_type == "event":
            # 允许在 F1 菜单或手动选好章节后直接启动，保留其它页面的登录和归位流程。
            frame = self.next_frame()
            if (
                frame is not None
                and not self.is_loading_screen(frame)
                and (self._event_challenge(frame, self._commission_names()) or self._event_menu_visible(frame))
            ):
                return False
        return super().should_ensure_main_on_start()

    @property
    def scroll_box(self):
        return self.box_of_screen(*COMMISSION_LABEL_BOX)

    def _single_challenge_button(self, frame):
        for bounds in COMMISSION_SOLO_BOXES:
            if button := self.find_button(self.box_of_screen(*bounds), frame=frame, thresholds=COMMISSION_SOLO_BUTTON):
                return button
        return None

    def _ui_page_appear_in_frame(self, page, frame=None):
        if super()._ui_page_appear_in_frame(page, frame):
            return True
        # 部分布局的页签图标偏离模板位置，可用挑战按钮和该分类下的关卡标题确认页面。
        page = Page.get(page)
        group = next((group for group, target in COMMISSION_PAGES.items() if target == page), None)
        if group is None:
            return False
        if frame is None:
            frame = self.frame
        if frame is None or not self._single_challenge_button(frame):
            return False
        box = self.box_of_screen(*COMMISSION_TITLE_BOX)
        keys = COMMISSION_NAME_KEYS[group].values()
        names = [name for key in keys for name in self.lang.commission.matchers_for_all_locales(key)]
        return bool(names and self.ocr(match=names, box=box, frame=frame))

    def _read_power(self, frame, bounds) -> int | None:
        box = self.box_of_screen(*bounds)
        boxes = self.ocr(box=box, frame=frame)
        text = "".join(box.name for box in boxes)
        if match := re.fullmatch(r"\s*(\d+)\s*[/／⁄∕]\s*(\d+)\s*", text):
            return int(match[1]) if int(match[2]) > 0 else None
        # 121300 既可能是 12/300，也可能是 121/300。只从本帧字形定位分隔符。
        if frame is None or (pair := split_power_count(box.crop_frame(frame))) is None:
            return None
        readings = recognize_crops(self.executor.ocr_lib(), [image for image, _ in pair])
        counts = decode_digit_pair(pair, readings) if readings else None
        return counts[0] if counts else None

    def _get_power(self, *, before=None):
        page = COMMISSION_PAGES[self.commission_type]
        names = self._commission_names() if before is not None else None
        for frame in self.loop(10 if names else 3, raise_if_time_out=CannotFindException("Failed to get power.")):
            if frame is None or self.is_loading_screen(frame) or self._handle_bond_level_up(frame):
                continue
            if not self._ui_page_appear_in_frame(page, frame):
                continue
            # 首次进入时还未选关。结算返回后须在同一目标的详情页确认扣费。
            if names and not self.ocr(match=names, box=self.box_of_screen(*COMMISSION_TITLE_BOX), frame=frame):
                continue
            power = self._read_power(frame, BOARD_POWER_BOX)
            if power is not None and (before is None or power < before):
                return power

    def _chest_action(self, frame, claim, cost, *, power=None):
        """每帧只决定一次点击。展开、选倍数、确认领取分别使用新帧。"""
        if power is None:
            power = self._read_power(frame, CHEST_POWER_BOX)
        if power is None or power < cost:
            return None
        target = min(3, power // cost)
        boxes = self.ocr(box=self.box_of_screen(*CHEST_REWARD_BOX), frame=frame)
        amounts = []
        options = {}
        selector = None
        for box in boxes:
            digits = re.findall(r"\d+", box.name)
            if len(digits) != 1:
                continue
            value = int(digits[0])
            x, y = box.center()
            if y < self.height * 0.40:
                if x > self.width * 0.55 and 1 <= value <= 3:
                    selector = (value, box)
                else:
                    amounts.append(value)
            # 菜单按 1、2、3 倍从上到下排列。核对行位置，排除奖励图标上的数字。
            elif x > self.width * 0.55 and 1 <= value <= 3 and abs(y / self.height - (0.382 + value * 0.041)) < 0.018:
                options[value] = box

        if selector is None:
            return None
        current, button = selector
        if options:
            return options.get(target)
        if current != target:
            return button
        # 切换后等新帧中的倍数和实际消耗都更新，避免按旧值结算。
        if amounts == [target * cost]:
            self.log_info(f"Commission reward: {power} power, {target} x {cost}")
            return claim
        return None

    def _game_auto_combat_enabled(self, frame) -> bool | None:
        if self.find_one(FeatureList.auto_combat_setting, frame=frame):
            return True
        if self.find_one(FeatureList.auto_combat_check, frame=frame):
            return False
        return None

    def _fight_commission(self, objective_bounds=COMMISSION_OBJECTIVE_BOX):
        combat = Combat(self)
        time_out = 480
        deadline = self.active_time() + time_out
        combat.combat_end_condition = lambda: self.active_time() >= deadline
        objective_box = self.box_of_screen(*objective_bounds)
        investigate = self.lang.commission.matchers_for_all_locales("investigate_objective")
        reward = self.lang.commission.matchers_for_all_locales("reward_objective")
        for frame in self.loop(time_out):
            if frame is None or self.is_loading_screen(frame):
                continue
            enabled = self._game_auto_combat_enabled(frame)
            if enabled is None:
                continue
            if enabled:
                self.send_key("f1")
                self.sleep(self.once_sleep_time)
                continue
            if combat.combat_once(raise_if_not_found=False):
                # 换波和演出也可能短暂脱战，下一帧再核对委托目标。
                continue
            objective = self.ocr(box=objective_box, frame=frame)
            if find_boxes_by_name(objective, reward):
                return
            if find_boxes_by_name(objective, investigate):
                self.send_key("w", down_time=0.6)

    def _event_challenge(self, frame, names):
        button = self.find_button(
            self.box_of_screen(*EVENT_CHALLENGE_BOX), frame=frame, thresholds=COMMISSION_START_BUTTON
        )
        if button and self.ocr(box=self.box_of_screen(*EVENT_HEADER_BOX), frame=frame, match=names):
            return button
        return None

    def _read_event_stage(self, frame) -> EventStage | None:
        power = self._read_power(frame, EVENT_POWER_BOX)
        if power is None:
            return None
        costs = self.ocr(box=self.box_of_screen(*EVENT_COST_BOX), frame=frame)
        if len(costs) != 1 or costs[0].name not in ("20", "30"):
            return None
        chapters = self.ocr(box=self.box_of_screen(*EVENT_CHAPTER_BOX), frame=frame)
        if len(chapters) == 1 and chapters[0].name:
            return EventStage(chapters[0].name, power, int(costs[0].name))
        return None

    def _event_menu_visible(self, frame):
        menu = self.lang.commission.matchers_for_all_locales("event_menu")
        return bool(self.ocr(box=self.box_of_screen(*EVENT_HEADER_BOX), frame=frame, match=menu))

    def _event_menu_target(self, frame, names):
        rows = self.ocr(box=self.box_of_screen(*EVENT_LIST_BOX), frame=frame, match=names)
        if len(rows) != 1:
            return None
        # 选中行的文字会从图标旁移到立绘右侧。其它活动也有「前往查看」。
        if rows[0].x < self.width * 0.072:
            return rows[0]
        view = self.lang.commission.matchers_for_all_locales("event_view")
        buttons = self.ocr(box=self.box_of_screen(*EVENT_VIEW_BOX), frame=frame, match=view)
        return buttons[0] if len(buttons) == 1 else None

    def _confirm_event(self, previous: EventStage) -> EventStage:
        """结算页可能先显示上次的体力。核实扣费后留在关卡页。"""
        names = self._commission_names()
        error = TimeoutError(self.tr("未能确认活动入口、关卡或体力，已停止委托。"))
        for frame in self.loop(60, raise_if_time_out=error):
            if frame is None or self.is_loading_screen(frame) or self._handle_bond_level_up(frame):
                continue
            if self._event_challenge(frame, names):
                stage = self._read_event_stage(frame)
                if stage is not None and stage.follows(previous):
                    return stage
        raise error

    def leave_event(self):
        names = self._commission_names()
        next_input = 0.0
        error = TimeoutError(self.tr("未能确认活动入口、关卡或体力，已停止委托。"))
        for frame in self.loop(60, raise_if_time_out=error):
            if frame is None or self.is_loading_screen(frame) or self._handle_bond_level_up(frame):
                continue
            if self._ui_page_appear_in_frame(page_main, frame):
                return
            if self.active_time() >= next_input and (
                self._event_challenge(frame, names) or self._event_menu_visible(frame)
            ):
                self.send_key("esc")
                next_input = self.active_time() + 0.8

    def leave_commission(self):
        """在委托结束或交给其他成员时退出。未确认归位不得把输入交给下一项。"""
        try:
            if self.commission_type == "event":
                self.leave_event()
            elif not self.ui_ensure(page_main):
                raise TaskDisabledException()
        except (TimeoutError, PageNotFoundError, WaitFailedException, CannotFindException) as exc:
            raise ReviewRequired(self.tr("待核对")) from exc

    def _enter_event(self, names, previous: EventStage | None):
        """只挑战活动页当前选中的章节。previous 是上场已确认扣费的关卡。"""
        next_input = 0.0
        selected = None
        error = TimeoutError(self.tr("未能确认活动入口、关卡或体力，已停止委托。"))
        for frame in self.loop(60, raise_if_time_out=error):
            if frame is None or self.is_loading_screen(frame) or self._handle_bond_level_up(frame):
                continue
            if selected is not None and (enabled := self._game_auto_combat_enabled(frame)) is not None:
                return selected, enabled
            if self.active_time() < next_input:
                continue
            if selected is not None and (
                start := self.find_button(
                    self.box_of_screen(*COMMISSION_START_BOX), frame=frame, thresholds=COMMISSION_START_BUTTON
                )
            ):
                if not self.ocr(box=self.box_of_screen(*EVENT_TEAM_TITLE_BOX), frame=frame, match=selected.chapter):
                    continue
                self.click(start)
            elif challenge := self._event_challenge(frame, names):
                stage = self._read_event_stage(frame)
                expected = selected or previous
                if stage is None or (expected and not stage.same_stage(expected)):
                    continue
                if stage.power < stage.cost:
                    return None
                selected = stage
                self.click(challenge)
            elif self._event_menu_visible(frame):
                if not (target := self._event_menu_target(frame, names)):
                    continue
                self.click(target)
            elif self._ui_page_appear_in_frame(page_main, frame):
                self.send_key("f1")
            else:
                continue
            next_input = self.active_time() + 0.8

    def _enter_daily(self, page, names):
        if not self.ui_ensure(page):
            raise TaskDisabledException()
        scroll_box = self.scroll_box
        title_box = self.box_of_screen(*COMMISSION_TITLE_BOX)
        listing = OcrDetector(match=names, box=scroll_box)

        for frame in self.loop(120):
            if frame is None or self.is_loading_screen(frame) or self._handle_bond_level_up(frame):
                continue
            initial_auto = self._game_auto_combat_enabled(frame)
            if initial_auto is not None:
                return initial_auto

            if box := self.find_button(
                self.box_of_screen(*COMMISSION_START_BOX),
                frame=frame,
                thresholds=COMMISSION_START_BUTTON,
            ):
                self.click(box)
                self.sleep(0.1)
                continue

            if not self._ui_page_appear_in_frame(page, frame):
                continue
            if self.ocr(match=names, box=title_box, frame=frame) and (button := self._single_challenge_button(frame)):
                self.click(button)
                self.sleep(self.once_sleep_time)
                continue

            if result := self.detect_with_scroll(
                detector=listing,
                box=scroll_box,
                scroll_count=10,
                visible=lambda current: self._ui_page_appear_in_frame(page, current),
                raise_if_not_found=False,
            ):
                self.click(result)
                self.sleep(0.1)
                continue

    def run_once(self, previous: EventStage | None = None):
        use_game_auto = self._sub_task_cfg("使用游戏内自动战斗")
        group = self.commission_type
        names = self._commission_names()
        event = None
        if group == "event":
            entry = self._enter_event(names, previous)
            if entry is None:
                return None
            event, initial_auto = entry
            cost = event.cost
        else:
            initial_auto = self._enter_daily(COMMISSION_PAGES[group], names)
            cost = COMMISSION_COSTS[group]

        if not use_game_auto:
            self._fight_commission(EVENT_OBJECTIVE_BOX if event else COMMISSION_OBJECTIVE_BOX)

        self._finish_commission(use_game_auto and initial_auto, cost, event_names=names if event else None)
        return event

    def _finish_commission(self, auto_confirmed, cost, *, event_names=None):
        power_box = EVENT_CHEST_POWER_BOX if event_names else CHEST_POWER_BOX
        submitted_power = None
        settled = False
        next_return = 0.0
        for frame in self.loop(480):
            if frame is None:
                continue
            if self.is_loading_screen(frame):
                settled |= submitted_power is not None
                continue
            enabled = self._game_auto_combat_enabled(frame)
            if enabled is not None:
                if enabled:
                    auto_confirmed = True
                elif not auto_confirmed:
                    self.send_key("f1")
                # 游戏在开箱动画中会自行关闭托管，此时只需等结算。
                self.sleep(self.once_sleep_time)
                continue
            if box := self.find_button(
                self.box_of_screen(*COMMISSION_RETURN_BOX),
                frame=frame,
                thresholds=COMMISSION_RETURN_BUTTON,
            ):
                settled = True
                if self.active_time() >= next_return:
                    self.click(box)
                    next_return = self.active_time() + 0.6
                continue
            if claim := self.find_button(
                self.box_of_screen(*CHEST_CLAIM_BOX),
                frame=frame,
                thresholds=CHEST_CLAIM_BUTTON,
            ):
                power = self._read_power(frame, power_box)
                if submitted_power is not None and power is not None and power != submitted_power:
                    settled = True
                if (
                    not settled
                    and power is not None
                    and (action := self._chest_action(frame, claim, cost, power=power))
                ):
                    if action is claim:
                        submitted_power = power
                    self.click(action)
                self.sleep(self.once_sleep_time)
                continue
            if event_names:
                if settled and self._event_challenge(frame, event_names):
                    return
            elif any(self._ui_page_appear_in_frame(page, frame) for page in COMMISSION_PAGES.values()):
                break

    def advance_commission(self, checkpoint: dict, *, until_empty: bool) -> dict | None:
        """最多完成一场。只有已核实扣费且需要再战时才交回断点并保留页面。"""
        group = self.commission_type
        if group != "event":
            if not self.ui_ensure(COMMISSION_PAGES[group]):
                raise TaskDisabledException()
            cost = COMMISSION_COSTS[group]
            before = self._get_power()
            if before is None:
                raise CannotFindException(self.tr("任务执行失败"))
            if before < cost:
                self.leave_commission()
                return None

        # 从开战到核实结算期间都可能已经消耗体力。下一场有独立的重试预算。
        if ctx := vars(self).get("queue_context"):
            ctx.retry_allowed = False
        try:
            if group == "event":
                stage = self.run_once(checkpoint.get("event_stage"))
                if stage is None:
                    self.leave_commission()
                    return None
                paid = self._confirm_event(stage)
                after, cost = paid.power, paid.cost
            else:
                self.run_once()
                after = self._get_power(before=before)
                if after is None or after >= before:
                    raise CannotFindException(self.tr("待核对"))
        except (TimeoutError, CannotFindException, WaitFailedException, PageNotFoundError) as exc:
            raise CommissionUnconfirmed(self.tr("待核对")) from exc

        if not until_empty or after < cost:
            self.leave_commission()
            return None
        progress = {"battles": checkpoint.get("battles", 0) + 1}
        if group == "event":
            progress["event_stage"] = paid
        return progress

    def run(self):
        if not run_as_preset(self, allow_idle=True):
            raise InvalidMember(self.tr("任务执行失败"))
