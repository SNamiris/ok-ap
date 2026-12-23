import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from typing import Literal, TypedDict, overload

import numpy as np
from ok import BaseTask, CannotFindException, TaskDisabledException, TriggerTask

from src.account.override_mixin import AccountOverrideMixin
from src.config import config as app_config
from src.core.base_mixin.framework_override_mixin import FrameworkOverrideMixin
from src.core.base_mixin.map_mixin import MapMixin
from src.core.base_mixin.runtime_mixin import RuntimeMixin
from src.core.base_mixin.ui_mixin import UIMixin
from src.core.config_migration import migrate_config_file_keys, migrate_config_values, migrate_trigger_task_config
from src.core.game_window import find_game_hwnd
from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.data.page import (
    PageNotFoundError,
    page_claim_popup,
    page_login,
    page_main,
    page_small_month_card,
)
from src.image.button_detector import ButtonThresholds
from src.image.frame_processes import make_hsv_isolator
from src.image.hsv_config import HSVRange
from src.image.panel_close import panel_close_visible
from src.image.stability import hamming_distance, perceptual_hash
from src.image.team_portraits import valid_frame
from src.interaction.child_session import is_child_session_window
from src.interaction.cloud_game import CloudInteraction, cloud_scroll_budget
from src.interaction.screen_position import ScreenPosition

# 剧情梗概页右侧「跳过剧情 / ストーリーをスキップ」完整按钮区域（1920x1080: 1083,770 -> 1513,826）。
# 传入完整按钮框并放宽 center_x_range，避免日文等较长文本超出中央窗口而被判 text_not_centered；
# 同时开启深灰底色校验，防止放宽横向窗口后在非按钮区域误报。
SKIP_STORY_BOX = (0.564, 0.713, 0.788, 0.765)
SKIP_STORY_BUTTON = ButtonThresholds.for_button(
    text_hsv=((0, 0, 170), (180, 100, 255)),
    backdrop_hsv=((0, 0, 30), (180, 80, 110)),
    name="skip_story",
    center_x_range=(0.15, 0.85),
    min_backdrop_ratio=0.70,
)

type TaskConfigValue = bool | int | float | str | list[str] | None


class ConfigTypeSpec(TypedDict, total=False):
    type: str
    options: Sequence[str]
    sub_configs: Mapping[str | bool, list[str]]
    option_groups: Mapping[str, Sequence[str]]
    option_labels: Mapping[str, str]
    options_provider: Callable[[], Mapping[str, str]]
    repeat_key: str
    cycle_time_key: str
    collapsible: bool
    indent: bool
    min: int | float
    max: int | float
    step: int | float


def _round_ratio(value):
    try:
        return round(float(value), 3)
    except Exception:
        return value


class BaseGameTask(AccountOverrideMixin, RuntimeMixin, UIMixin, MapMixin, FrameworkOverrideMixin, BaseTask):
    """游戏自动化任务基类，提供通用的交互和识别功能。

    新项目从本类派生一次性任务；触发式任务继承
    ``BaseGameTask, TriggerTask``。
    """

    previous_trigger_config: str | None = None
    ensure_main_on_start: bool = True
    start_ensure_main_timeout: float = 90.0
    _unknown_esc_run: str | float | None = None
    default_config: dict[str, TaskConfigValue]
    config_type: dict[str, ConfigTypeSpec]

    def config_int(self, key: str, default: int = 0) -> int:
        value = self.config.get(key) if self.config is not None else self.default_config.get(key)
        if isinstance(value, (int, float, str)):
            return int(value)
        return default

    def config_float(self, key: str, default: float = 0.0) -> float:
        value = self.config.get(key) if self.config is not None else self.default_config.get(key)
        if isinstance(value, (int, float, str)):
            return float(value)
        return default

    def config_str(self, key: str, default: str = "") -> str:
        value = self.config.get(key) if self.config is not None else self.default_config.get(key)
        return value if isinstance(value, str) else default

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.default_config_group = {}  # 配置项分组信息，格式为 { "分组名称": ["配置项1", "配置项2"] }
        self.box = ScreenPosition(self)  # 屏幕位置辅助对象，提供top/bottom/left/right等边界

        # 语言访问器（按模块化 JSON 加载）
        try:
            self.lang = get_lang_accessor(self)
        except Exception:
            self.lang = get_lang_accessor(None)

        self._task_pause_started_at = None
        self._active_time_paused_total = 0.0
        self._seen_executor_pause_start = getattr(self.executor, "pause_start", None)
        self._active_time_lock = threading.Lock()
        self._sleep_checks: tuple[Callable[[], None], ...] = ()

    @property
    def safe_box(self):
        return self.box_of_screen(0.4786, 0.8722, 0.5245, 0.9120)

    # ── 暂停感知的活动计时 ─────────────────────────────
    def active_time(self) -> float:
        """Return monotonic task time with framework pauses excluded."""
        now = time.monotonic()
        executor = self.executor
        executor_pause_start = getattr(executor, "pause_start", None)
        current_executor_pause = 0.0

        with self._active_time_lock:
            if executor_pause_start is not None and executor_pause_start != self._seen_executor_pause_start:
                pause_duration = max(0.0, time.time() - executor_pause_start)
                if executor.paused:
                    current_executor_pause = pause_duration
                else:
                    self._active_time_paused_total += pause_duration
                    self._seen_executor_pause_start = executor_pause_start
            elif executor_pause_start is None:
                self._seen_executor_pause_start = None

            current_task_pause = 0.0
            if self._task_pause_started_at is not None:
                current_task_pause = max(0.0, now - self._task_pause_started_at)

            return now - self._active_time_paused_total - current_executor_pause - current_task_pause

    def sleep(self, timeout):
        """Sleep for active task time, keeping the deadline across pauses."""
        if timeout <= 0:
            return True

        deadline = self.active_time() + timeout
        while True:
            if session := vars(self).get("queue_context"):
                session.check()
            remaining = deadline - self.active_time()
            if remaining <= 0:
                return True
            super().sleep(min(remaining, 0.1))

    @contextmanager
    def use_sleep_check(self, check: Callable[[], None], interval: float) -> Generator[None, None, None]:
        """在一段任务流程内接入框架的睡眠检查，退出时恢复宿主原有检查。"""
        if interval < 0:
            yield
            return
        previous_checks = self._sleep_checks
        previous_interval = self.sleep_check_interval
        if check not in previous_checks:
            self._sleep_checks = (*previous_checks, check)
        self.sleep_check_interval = min(previous_interval, interval) if previous_interval >= 0 else interval
        try:
            yield
        finally:
            self._sleep_checks = previous_checks
            self.sleep_check_interval = previous_interval

    def sleep_check(self):
        super().sleep_check()
        for check in self._sleep_checks:
            check()

    def pause(self):
        if not isinstance(self, TriggerTask) and self._task_pause_started_at is None:
            self._task_pause_started_at = time.monotonic()
        return super().pause()

    def unpause(self):
        if self._task_pause_started_at is not None:
            self._active_time_paused_total += max(0.0, time.monotonic() - self._task_pause_started_at)
            self._task_pause_started_at = None
        return super().unpause()

    # ── 坐标 / 点击辅助（把比例坐标四舍五入到 3 位小数） ──
    def box_of_screen(
        self,
        x=0,
        y=0,
        to_x=1.0,
        to_y=1.0,
        width=0.0,
        height=0.0,
        name=None,
        hcenter=False,
        vcenter=False,
        confidence=1.0,
    ):
        return super().box_of_screen(
            _round_ratio(x),
            _round_ratio(y),
            _round_ratio(to_x),
            _round_ratio(to_y),
            width=width,
            height=height,
            name=name,
            hcenter=hcenter,
            vcenter=vcenter,
            confidence=confidence,
        )

    def box_of_screen_scaled(
        self,
        original_screen_width,
        original_screen_height,
        x_original,
        y_original,
        to_x=0,
        to_y=0,
        width_original=0,
        height_original=0,
        name=None,
        hcenter=False,
        vcenter=False,
        confidence=1.0,
    ):
        """Create a screen box scaled from original resolution coordinates with rounded ratios."""
        return super().box_of_screen_scaled(
            original_screen_width,
            original_screen_height,
            _round_ratio(x_original),
            _round_ratio(y_original),
            _round_ratio(to_x),
            _round_ratio(to_y),
            width_original=width_original,
            height_original=height_original,
            name=name,
            hcenter=hcenter,
            vcenter=vcenter,
            confidence=confidence,
        )

    def click_relative(self, x, y, *args, **kwargs):
        return super().click_relative(_round_ratio(x), _round_ratio(y), *args, **kwargs)

    def middle_click_relative(self, x, y, *args, **kwargs):
        """Middle-click at relative screen coordinates with rounded ratios."""
        return super().middle_click_relative(_round_ratio(x), _round_ratio(y), *args, **kwargs)

    @property
    def runtime_locale(self) -> str | None:
        """统一获取运行时 UI 语言。"""
        executor = getattr(self, "executor", None)
        locale_obj = getattr(executor, "locale", None)
        if locale_obj is None:
            return None
        if hasattr(locale_obj, "name"):
            try:
                name_attr = locale_obj.name
                value = name_attr() if callable(name_attr) else name_attr
                if value:
                    return str(value)
            except Exception:
                pass
        return str(locale_obj)

    # ── 配置键迁移 ──────────────────────────────────────
    def load_config(self):
        """走 MRO 收集各 mixin/任务的迁移表，执行键名复制与值转换迁移，再加载配置。

        先做纯键名复制（config_key_migrations），再做值转换（config_value_migrations），
        确保旧格式值（如布尔开关）在复制后仍能被正确转换为新格式（如列表）。
        """
        if self.previous_trigger_config:
            migrate_trigger_task_config(type(self).__name__, self.previous_trigger_config)
        key_migrations = {}
        value_migrations = {}
        for klass in type(self).__mro__:
            table = getattr(klass, "config_key_migrations", None)
            if table:
                key_migrations.update(table)
            vtable = getattr(klass, "config_value_migrations", None)
            if vtable:
                value_migrations.update(vtable)
        migrate_config_file_keys(self.__class__.__name__, key_migrations)
        migrate_config_values(self.__class__.__name__, value_migrations)
        super().load_config()

    def handle_task_exception(self, e: Exception, prefix: str):
        """统一处理任务 run() 中的异常逻辑。

        - 截图（前缀基于日期 + prefix）
        - 根据配置 `发生异常时终止游戏` 决定是继续（记录日志）还是终止（记录并不抛出）
        - 对于 `TaskDisabledException` 总是重新抛出以便上层处理
        """
        with suppress(Exception):
            self.screenshot(prefix)

        if not self.config.get("发生异常时终止游戏", False):
            self.log_info("发生异常，继续游戏", notify=True)
            raise e
        else:
            if isinstance(e, TaskDisabledException):
                self.log_info("发生异常，继续游戏", notify=True)
                raise e
            else:
                self.log_info("发生异常，终止游戏", notify=True)

    def mark_task_failure(self, message: str, task_name: str | None = None):
        """统一标记任务失败消息，并截图（包含时间和任务名称）。"""
        name = task_name or getattr(self, "current_task", None) or "UnknownTask"
        with suppress(Exception):
            self.screenshot(f"fail_{name}")
        self.log_info(str(message))

    def _ensure_main(self, esc, time_out=30.0):
        """单次尝试确保回到主界面。

        若已处于主界面或成功通过拓扑导航到达主界面，置 `_logged_in = True` 并返回 True。
        只处理能识别的登录和领奖弹窗。无明确关闭入口时，同一次归位至多试探返回一次。
        若在已知页面间拓扑导航超时（WaitFailedException），按预期不予捕获，直接向外抛出。
        """
        # 同一队列的重试、让位及后续成员会重建上下文。直到确认主界面前共用一次机会。
        session = vars(self).get("queue_context")
        owner = session.host if session else self
        run_id = session.host.execution_id if session else self.start_time
        deadline = self.active_time() + time_out
        try:
            if session and esc:
                arrived = self.ui_goto(page_main, time_out=time_out, on_unknown=session.recover_page)
            else:
                arrived = self.ui_ensure(page_main, time_out=time_out)
            if not arrived:
                raise TaskDisabledException()
            owner._unknown_esc_run = None
            self._logged_in = True
            return True
        except PageNotFoundError as exc:
            frame = exc.frame if exc.frame is not None else self.next_frame()
            if frame is None or self.is_loading_screen(frame) or self.active_time() >= deadline:
                return False
            if (
                exc.frame is None
                and valid_frame(frame)
                and (self._main_prompt_visible(frame) or self._unknown_main_blocked(frame))
            ):
                return False
            if self._handle_bond_level_up(frame):
                return False
            if self.handle_login(frame) or self.handle_claim_popup(frame):
                self.sleep(self.once_sleep_time)
            elif esc and (self.find_one(FeatureList.close_button, frame=frame) or panel_close_visible(frame)):
                self.back()
                self.sleep(self.once_sleep_time)
            elif esc and valid_frame(exc.frame) and owner._unknown_esc_run != run_id:
                # 发送前消耗机会，即使按键被吞或抛异常也不重发。下一轮只按新画面判断。
                owner._unknown_esc_run = run_id
                self.logger.info("Unknown page for 3s, trying Esc once")
                self.back()
            return False

    def ensure_main(self, esc=True, time_out=90, after_sleep=0):
        """
        确保回到主界面（游戏世界）。

        采用基于 UI 拓扑图导航与兜底恢复机制回到主界面：
        1. 将剩余活跃时间传给主界面导航，登录加载和弹窗重试共用总超时；
        2. 处理已知弹窗，优先通过可见的关闭入口返回。连续 3 秒未识别时最多试一次 Esc，
           不代为点击未知弹窗的确认按钮；
        3. 在总超时时间（`time_out`）内循环重试。若在已知页面间拓扑导航超时，
           按设计直接向外抛出 `WaitFailedException`，由调用方处理或中断任务。

        Args:
            esc: 是否允许在未登记页面通过关闭入口返回或尝试一次 Esc。
            time_out: 等待主界面的总超时时间（秒）。
            after_sleep: 成功回到主界面后额外等待时间（秒）。

        Returns:
            None

        Raises:
            RuntimeError: 当总超时仍未回到主界面时抛出。
            WaitFailedException: 当已知页面间的拓扑导航超时未到达目标时直接向外抛出。
        """
        self.check_resolution()
        self.info_set("current task", self.tr("wait main esc={esc}").format(esc=esc))
        deadline = self.active_time() + time_out
        for _ in self.loop(time_out, yield_frame=False, raise_if_time_out=False):
            remaining = deadline - self.active_time()
            if remaining <= 0:
                break
            if self._ensure_main(esc, time_out=remaining):
                if after_sleep > 0:
                    self.sleep(after_sleep)
                self.info_set("current task", self.tr("in main esc={esc}").format(esc=esc))
                return
        raise RuntimeError("Failed to ensure main.")

    def should_ensure_main_on_start(self) -> bool:
        """一次性任务由执行器启动前，是否自动处理登录并返回主界面。"""
        return (
            bool(self.ensure_main_on_start)
            and not isinstance(self, TriggerTask)
            and bool(getattr(self, "needs_frame", True))
        )

    def _has_login_out_button(self, frame=None) -> bool:
        return (
            self.find_one(
                feature=[FeatureList.login_out],
                mask_function=make_hsv_isolator(HSVRange.WHITE),
                box=self.box_of_screen(0.92, 0.65, 0.99, 0.99),
                frame=frame,
            )
            is not None
        )

    def is_login_screen(self, frame=None) -> bool:
        """判断当前画面是否处于登录页、登录加载或小月卡等启动登录阶段。"""
        current = self.frame if frame is None else frame
        if current is None:
            return False
        if self.is_loading_screen(current):
            return True
        if frame is None or frame is getattr(self.executor, "frame", None):
            return (
                self.ui_page_appear(page_login)
                or self.ui_page_appear(page_small_month_card)
                or self._has_login_out_button(frame=frame)
            )
        return (
            self._ui_page_appear_in_frame(page_login, current)
            or self._ui_page_appear_in_frame(page_small_month_card, current)
            or self._has_login_out_button(frame=current)
        )

    def handle_login(self, frame):
        """标题页可由设置图标或退出箭头识别，自动点击前先核对会话。"""
        if self._has_login_out_button(frame) or self._ui_page_appear_in_frame(page_login, frame):
            from src.account.session import check_login_page

            check_login_page(self)
            if self._logged_in:
                return False
            self.click(0.5, 0.5)
            return True
        return False

    def handle_claim_popup(self, frame=None) -> bool:
        """识别领奖标题下方的三枚菱形，点击底部空白处关闭弹窗。"""
        if not self._ui_page_appear_in_frame(page_claim_popup, frame):
            return False
        self.click(self.safe_box)
        return True

    @property
    def hwnd(self):
        # Route movement and map dragging need the selected game window. Native
        # overlays and physical hotkeys still see only DeviceManager's desktop tracker.
        interaction = getattr(self.executor, "interaction", None)
        if isinstance(interaction, CloudInteraction):
            return interaction.hwnd_window if interaction.background_route_hwnd else None
        return super().hwnd

    def get_game_hwnd(self) -> int:
        """Return the game hwnd resolved from the configured window features."""
        executor = getattr(self, "executor", None)
        device_manager = getattr(executor, "device_manager", None)
        hwnd_window = getattr(device_manager, "hwnd_window", None)
        if is_child_session_window(hwnd_window):
            return 0
        interaction = getattr(executor, "interaction", None)
        if isinstance(interaction, CloudInteraction):
            return interaction.background_route_hwnd or 0

        def disconnected():
            # 旧任务可能还在等待窗口。退出或换设备后，不能再接管手动打开的新窗口。
            return (
                getattr(device_manager, "native_standby", False) is True
                or getattr(device_manager, "cloud_selected", False) is True
                or getattr(device_manager, "hwnd_window", None) is not hwnd_window
            )

        if disconnected():
            return 0
        hwnd = find_game_hwnd(app_config.get("windows", {}), cancelled=disconnected)
        if disconnected():
            return 0
        return hwnd or getattr(hwnd_window, "hwnd", 0)

    def register_config_groups(self, groups: dict, dropdown_name: str = "配置选择"):
        """注册配置分组，支持下拉切换 + 子配置折叠显示"""
        if not hasattr(self, "default_config") or self.default_config is None:
            self.default_config = {}

        if not hasattr(self, "config_type") or self.config_type is None:
            self.config_type = {}

        # 1. 创建下拉选择框
        dropdown_key = dropdown_name
        group_names = list(groups.keys())

        if not group_names:
            print("警告: groups 为空")
            return

        # 注册下拉框配置类型
        self.config_type[dropdown_key] = {
            "type": "drop_down",
            "options": group_names,
            "sub_configs": groups,  # 关键：用于框架实现折叠逻辑
        }

        # 2. 设置默认选中第一个分组
        self.default_config[dropdown_key] = group_names[0]

        # 3. 为所有配置项补充默认值（安全处理）
        for group_items in groups.values():
            for item in group_items:
                key = item if isinstance(item, str) else str(item)

                if key not in self.default_config:
                    if hasattr(self, "config") and self.config is not None and key in self.config:
                        self.default_config[key] = self.config[key]
                    else:
                        self.default_config[key] = None

        self.config_description.update({dropdown_key: "配置默认隐藏，选择后展开对应配置项。"})

    def find_skip_story_button(self, frame=None):
        """查找剧情梗概页面的跳过剧情按钮，兼容多语言不同长度文本。"""
        return self.find_button(
            self.box_of_screen(*SKIP_STORY_BOX),
            frame=frame,
            name="skip_story",
            thresholds=SKIP_STORY_BUTTON,
        )

    def find_confirm(self):
        """查找对话框中的确认按钮，返回匹配的特征或 None。"""
        frame = self.next_frame()
        return (
            self.find_skip_story_button(frame=frame)
            or self.find_one(
                feature=[FeatureList.confirm_button, FeatureList.confirm_button_2],
                vertical_variance=0.01,
                horizontal_variance=0.02,
                frame=frame,
            )
            or self.find_one(
                feature=[FeatureList.confirm_button_2],
                box=self.box_of_screen(0.5755, 0.5935, 0.5979, 0.6352),
                frame=frame,
            )
        )

    def detect_with_scroll(
        self,
        detector,
        box,
        scroll_count=-10,
        max_scrolls=5,
        delay=0.2,
        max_attempts=3,
        raise_if_not_found=True,
        *,
        visible=None,
    ):
        """Inspect every new viewport. A lost wheel event does not count as page progress."""
        detector = self._resolve_detector(detector)
        scroll_x, scroll_y = box.center()
        previous = None
        moves = unchanged = attempt = 0
        rewinding = False
        budget = max(1, max_attempts * (max_scrolls + 1) * (delay + 0.7))
        budget += cloud_scroll_budget(self, scroll_count, max_attempts * max_scrolls * 2)
        for frame in self.loop(budget, raise_if_time_out=False):
            if frame is None:
                continue
            if visible is not None and not visible(frame):
                break
            if result := detector.detect(frame):
                return result
            if max_scrolls <= 0 or max_attempts <= 0:
                break
            current = perceptual_hash(box.crop_frame(frame))
            if previous is not None:
                if hamming_distance(previous, current) <= 1:
                    unchanged += 1
                else:
                    unchanged = 0
                    if rewinding:
                        rewinding = False
                    else:
                        moves += 1
            if unchanged >= 3 or moves >= max_scrolls:
                if rewinding:
                    rewinding = False
                else:
                    attempt += 1
                    if attempt >= max_attempts:
                        break
                    rewinding = True
                moves = unchanged = 0
            previous = current
            count = -scroll_count * max_scrolls if rewinding else scroll_count
            self.scroll(scroll_x, scroll_y, count, after_sleep=delay)
        if raise_if_not_found:
            raise CannotFindException("Cannot find with scroll.")

    @overload
    def loop(
        self,
        time_out: float = 10.0,
        *,
        yield_frame: Literal[False],
        raise_if_time_out: bool | Exception | type[Exception] = True,
    ) -> Generator[None, None, None]: ...

    @overload
    def loop(
        self,
        time_out: float,
        yield_frame: Literal[False],
        raise_if_time_out: bool | Exception | type[Exception] = True,
    ) -> Generator[None, None, None]: ...

    @overload
    def loop(
        self,
        time_out: float = 10.0,
        yield_frame: bool = True,
        raise_if_time_out: bool | Exception | type[Exception] = True,
    ) -> Generator[np.ndarray | None, None, None]: ...

    def loop(
        self,
        time_out: float = 10.0,
        yield_frame: bool = True,
        raise_if_time_out: bool | Exception | type[Exception] = True,
    ) -> Generator[np.ndarray | None, None, None]:
        """在超时时间内循环，每次迭代获取新帧并检查超时。

        基于 self.active_time() 计算活跃时长（自动排除任务暂停时间）。

        Args:
            time_out: 最大循环时间（秒），默认 10 秒。
            yield_frame: 是否在每次迭代时获取并产出下一帧（self.next_frame()）。
                为 False 时产出 None。
            raise_if_time_out: 超时未退出时的行为：
                - True（默认）：抛出 TimeoutError('Loop time out.')；
                - False / None：正常退出循环（不抛出异常）；
                - Exception 实例：直接 raise 该异常实例；
                - Exception 子类：raise 该异常类('Loop time out.')。

        Yields:
            Frame | None: 取帧超时或 yield_frame 为 False 时产出 None，否则产出图像帧。

        Raises:
            TimeoutError: 当 raise_if_time_out 为 True 且循环超时未中断时抛出。
            Exception: 当 raise_if_time_out 传入自定义异常且循环超时未中断时抛出。
        """
        start_time = self.active_time()
        while self.active_time() - start_time < time_out:
            if session := vars(self).get("queue_context"):
                session.check()
            if yield_frame:
                yield self.next_frame()
            else:
                yield None
        if raise_if_time_out:
            if isinstance(raise_if_time_out, Exception):
                raise raise_if_time_out
            if isinstance(raise_if_time_out, type) and issubclass(raise_if_time_out, Exception):
                raise raise_if_time_out("Loop time out.")
            raise TimeoutError("Loop time out.")
