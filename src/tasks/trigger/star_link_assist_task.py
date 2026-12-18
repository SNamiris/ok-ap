"""辅助星结触发式任务。

星结是智慧种族与奇波彼此认可后、通过星结卡缔结的更深一层契约关系。缔结过程中
需要对准目标射击，本任务就是在这一步代劳：星结界面里光标指向目标时，屏幕中心
会出现一道彩色可射击光圈（绿 / 黄 / 红，对应不同命中概率），命中即自动点击准心。

流程（每次 ``run()`` 取一帧判定一次，跨调用只保留计数与冷却时间戳）::

    next_frame ──> 有 star_link_icon? ──否──> 返回（不在星结界面，不干预）
                                     │ 是
                                     ↓
                    HSV + 圆弧拟合检测 ROI ──> 命中? ──否──> 清空连续命中计数，返回
                                     │
                                     是
                                     ↓
                        连续命中计数 +1 ── 未到「连续命中帧数」──> 返回
                                     ↓ 达到
                              冷却未到? ──是──> 返回（不重复点击）
                                     ↓ 否
                          单击左键（圆心）+ 记录冷却时间

为什么要 star_link_icon 前置
----------------------------
可射击光圈只在星结时出现，但屏幕中心那片区域的彩色元素并不少（技能特效、
场景光斑都可能拟合成圆弧）。用 ``star_link_icon`` 把检测限定在星结界面内，
等于给后面的颜色 / 形状判据加了一道「场合」闸门，避免在非星结场景乱点。

为什么检测用圆弧拟合
--------------------
那道光圈是**同一个圆上的一段弧**（实测：圆心 ≈ 屏幕中心、半径 ≈ 52px、
残差 < 1.5px、弧宽 3~6px），不是闭合环，因此不能靠「有没有内孔」判断。
颜色阈值之后再做一次最小二乘圆拟合，只有像素都落在同一个圆上才算命中。

为什么还需要两个闸门
--------------------
* **连续命中帧数**：光效出现 / 消失时有淡入淡出动画，单帧命中可能是过渡帧。
  默认 1 帧（立即点击），画面抖动误点时可上调。
* **点击冷却**：触发任务由执行器循环驱动，命中期间每轮都会进来，
  不加冷却会把一次提示点成连击。
"""

from __future__ import annotations

import threading
from time import monotonic

import win32con
import win32gui
from ok import Handler, Logger, TriggerTask
from pynput import keyboard

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.icons import Icons
from src.image.glow_target_detector import (
    ALL_GLOW_COLORS,
    DEFAULT_GLOW_THRESHOLDS,
    GLOW_COLOR_LABELS,
    GlowTargetDetector,
)
from src.patches.native_background import native_background_paused
from src.super_queue.shiny import background_blocked
from src.tasks.trigger.star_link_state import set_star_link_visible

logger = Logger.get_logger(__name__)

# ── 检测区域（比例坐标，取自 1920x1080 实测） ──────────────────
ROI_X, ROI_Y, ROI_TO_X, ROI_TO_Y = 0.4724, 0.4426, 0.5365, 0.5611

#: 颜色开关配置项 -> 颜色常量
COLOR_SWITCHES = {
    "检测绿色": "green",
    "检测黄色": "yellow",
    "检测红色": "red",
}

E_TOGGLE_KEY = "按 E 开关星结"
E_TOGGLE_DEBOUNCE = 0.2  # 秒，防止一次物理按键触发多次 toggle
SCENE_POLL_INTERVAL = 0.1  # 秒，常驻 Handler 维护识别状态的轮询间隔
E_TOGGLE_MAX_AGE = 2 * SCENE_POLL_INTERVAL
E_VK = ord("E")
INJECTED = win32con.LLKHF_INJECTED | win32con.LLKHF_LOWER_IL_INJECTED
KEY_DOWN = (win32con.WM_KEYDOWN, win32con.WM_SYSKEYDOWN)


class _StarLinkEInput:
    """常驻监听物理 E，把请求交给 Handler 线程判定场景并 toggle 任务。

    Windows 钩子线程只置标志（不推进帧、不做特征识别、不调用 enable/disable）；
    场景判定与 toggle 都在随任务创建而常驻的 Handler 线程里完成，
    这样任务禁用时 run() 不跑也能响应 E 键。监听器始终返回 False 透传按键。
    """

    def __init__(self, task: StarLinkAssistTask):
        self.task = task
        self._lock = threading.Lock()
        self._toggle_requested_at: float | None = None
        self._star_link_detected_at: float | None = None
        self._scene_detected_at: float | None = None
        self._scene_frame: object = None
        self._last_toggle_at = 0.0
        self._closed = False
        self.listener = keyboard.Listener(win32_event_filter=self._filter)
        self._handler = Handler(task.executor.exit_event, name="star-link-e-toggle", daemon=True)

    def start(self) -> None:
        self.listener.start()
        self.listener.wait()
        self._handler.post(self._poll, delay=SCENE_POLL_INTERVAL)

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            self._toggle_requested_at = None
            self._scene_frame = None
            set_star_link_visible(False)
        try:
            self.listener.stop()
        except Exception:
            logger.exception("停止辅助星结 E 键监听失败")
        finally:
            # 不 join：_sync_e_input 持锁调用 stop()，而轮询线程可能在 toggle 里等这把锁。
            self._handler.stop()

    def _filter(self, msg: int, data) -> bool:
        """只读取物理 E 按下，返回 False 让按键照常透传给游戏。"""
        if data.flags & INJECTED or msg not in KEY_DOWN or data.vkCode != E_VK:
            return False
        with self._lock:
            if self._closed or native_background_paused(self.task.executor):
                return False
            now = monotonic()
            if self._star_link_detected_at is not None and now - self._star_link_detected_at <= E_TOGGLE_MAX_AGE:
                self._toggle_requested_at = now
        return False

    def _poll(self) -> None:
        """Handler 线程：维护星结识别状态，消费一次 toggle 请求，然后继续轮询。"""
        executor = self.task.executor
        if self._closed or self.task._destroyed or executor.exit_event.is_set() or native_background_paused(executor):
            return
        try:
            # 只要监听常驻就维护星结界面状态，供自动战斗的 E/R 做场景隔离。
            # 后台线程禁止读 self.task.frame，否则会触发 check_enabled() 并抢清 executor.current_task。
            frame = getattr(executor, "_frame", None)
            if frame is None:
                can_capture = getattr(executor, "can_capture", None)
                method = getattr(executor, "method", None)
                if callable(can_capture) and can_capture() and method is not None:
                    frame = method.get_frame(busy_wait=0)
            if frame is None:
                can_retry = self.task.toggle_key_enabled() and self._can_toggle()
                with self._lock:
                    self._star_link_detected_at = None
                    requested_at = self._toggle_requested_at
                    if not can_retry or (requested_at is not None and monotonic() - requested_at > E_TOGGLE_MAX_AGE):
                        self._toggle_requested_at = None
                return
            detected = bool(self.task.find_feature(feature_name=FeatureList.star_link_icon, frame=frame))
            can_toggle = self.task.toggle_key_enabled() and self._can_toggle()
            now = monotonic()
            with self._lock:
                # 停止时可能还有一帧正在识别，旧结果不能写回新会话。
                if self._closed or native_background_paused(executor):
                    return
                set_star_link_visible(detected)
                if frame is not self._scene_frame:
                    self._scene_frame = frame
                    self._scene_detected_at = now if detected else None
                elif not detected:
                    self._scene_detected_at = None

                if (
                    can_toggle
                    and detected
                    and self._scene_detected_at is not None
                    and now - self._scene_detected_at <= E_TOGGLE_MAX_AGE
                ):
                    self._star_link_detected_at = self._scene_detected_at
                else:
                    self._star_link_detected_at = None
                requested_at, self._toggle_requested_at = self._toggle_requested_at, None
            if can_toggle and detected and requested_at is not None and now - requested_at <= E_TOGGLE_MAX_AGE:
                self._toggle()
        except Exception:
            logger.exception("辅助星结 E 键轮询失败")
        finally:
            if not self._closed and not native_background_paused(executor):
                self._handler.post(self._poll, delay=SCENE_POLL_INTERVAL)

    def _can_toggle(self) -> bool:
        executor = self.task.executor
        window = getattr(executor.device_manager, "hwnd_window", None)
        hwnd = getattr(window, "hwnd", None)
        return bool(
            self.task.enabled  # 任务禁用时 E 不改变状态
            and not native_background_paused(executor)
            and getattr(getattr(executor, "current_task", None), "owns_game", False) is not True
            and not background_blocked(self.task)
            and hwnd
            and win32gui.GetForegroundWindow() == hwnd
            and not executor.paused
            and not executor.exit_event.is_set()
        )

    def _toggle(self) -> None:
        if self._closed or native_background_paused(self.task.executor):
            return
        now = monotonic()
        if now - self._last_toggle_at < E_TOGGLE_DEBOUNCE:
            return
        self._last_toggle_at = now
        if not self.task.enabled:
            # 任务已被 UI 开关禁用：E 不改变任何状态，避免“已武装但任务关闭”的假状态。
            self.task.log_info("自动星结未启用，请先在任务列表开启", notify=True)
            return
        if self.task.is_armed():
            # 已武装：直接关掉最外层 UI 开关，功能彻底禁用。
            self.task.disable()
            self.task.disarm()  # 显式复位，不依赖 disable() 的副作用保持状态一致
            self.task.log_info("自动星结已关闭（UI 开关已关闭）", notify=True)
        else:
            # 未武装：真正启动星结自动点击。
            self.task.arm()
            self.task.log_info("自动星结已开启", notify=True)


class StarLinkAssistTask(BaseGameTask, TriggerTask):
    """辅助星结触发式任务：星结界面出现可射击光圈时自动点击屏幕准心。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "辅助星结"
        self.description = "星结辅助触发式任务：缔结星结时，光标指向目标出现可射击光圈，自动点击屏幕准心完成射击。"
        self.icon = Icons.Trigger
        self.trigger_interval = 0  # 每轮都参与，靠自身冷却限流

        # 保留 TriggerTask 的 _enabled，否则配置加载时会丢弃已保存的开关。
        self.default_config.update(
            {
                "检测绿色": True,
                "检测黄色": True,
                "检测红色": True,
                "要求环形": True,
                "_最小面积": 60,
                "_连续命中帧数": 1,
                "_点击冷却(秒)": 0.35,
                "_按下时长(秒)": 0.01,
                "_点击后等待(秒)": 0.0,
                "记录点击日志": True,
                "画调试框": True,
                E_TOGGLE_KEY: True,
            }
        )
        self.config_description.update(
            {
                E_TOGGLE_KEY: "任务启用后默认待机，需在星结识别状态下按物理 E 键才会真正启动自动点击；"
                "已启动时再按 E 会关闭任务的 UI 开关（彻底禁用）。"
                "关闭后必须先到任务列表重新启用，E 键无法从禁用状态恢复。"
                "关闭本项后只能通过任务列表开关控制。",
                "要求环形": "只认圆环形 / 弧形的彩色光效（可射击标识）；关掉后退回「最大彩色团块」模式，可匹配实心提示。",
                "_最小面积": "光效像素数下限，按 1920x1080 为基准，随分辨率自动缩放。",
                "_连续命中帧数": "连续多少帧命中才点击，用于过滤淡入淡出的过渡帧。",
                "_点击冷却(秒)": "两次点击之间的最短间隔，防止一次提示被点成连击。",
            }
        )

        self._streak = 0
        self._last_click_at: float | None = None  # None = 尚未点击过，不受冷却限制
        self._detector_cache: GlowTargetDetector | None = None
        self._detector_key: tuple | None = None
        self._roi_cache = None
        self._destroyed = False
        # E 键真正启动的内部状态：UI 开关开启但默认不工作，按 E 才武装。
        self._armed = False
        self._lifecycle_lock = threading.Lock()
        self._e_input: _StarLinkEInput | None = None

    # ── E 键 toggle 生命周期 ───────────────────────────────

    def toggle_key_enabled(self) -> bool:
        """测试用 __new__ 构造时可能没有 config，回退到 default_config/默认值。"""
        config = getattr(self, "config", None) or getattr(self, "default_config", None) or {}
        return bool(config.get(E_TOGGLE_KEY, True))

    def is_armed(self) -> bool:
        """是否允许进入检测流程。

        E 快捷键开启且监听可用时才需要按 E 武装；
        关闭快捷键或监听启动失败时退回原始行为——任务列表启用即直接工作。
        """
        if not getattr(self, "toggle_key_enabled", lambda: True)():
            return True
        if getattr(self, "_e_input", None) is None:
            return True
        return bool(getattr(self, "_armed", False))

    def arm(self) -> None:
        """真正启动星结自动点击（UI 大开关保持开启）。"""
        self._armed = True

    def disarm(self) -> None:
        """停止星结自动点击，回到“UI 开关开启但默认不工作”的待机态。"""
        self._armed = False
        self._streak = 0

    def enable(self):
        super().enable()
        self._armed = False  # 重新启用后回到待机态，需再次按 E 才真正启动
        self._sync_e_input()

    def disable(self):
        super().disable()
        self._armed = False
        self._sync_e_input()

    def _sync_e_input(self) -> None:
        """常驻监听：随任务创建 / 销毁启停，不随 enable/disable 变化。"""
        if not hasattr(self, "_lifecycle_lock"):
            return
        # 测试可能用极简 executor（没有 exit_event），此时没有可绑定的生命周期，跳过监听。
        exit_event = getattr(getattr(self, "executor", None), "exit_event", None)
        if exit_event is None or not hasattr(exit_event, "bind_stop"):
            return
        with self._lifecycle_lock:
            enabled = (
                self.toggle_key_enabled()
                and not native_background_paused(self.executor)
                and not getattr(self, "_destroyed", False)
                and not exit_event.is_set()
            )
            if self._e_input:
                if enabled and self._e_input.listener.is_alive():
                    return
                try:
                    self._e_input.stop()
                finally:
                    self._e_input = None
            if enabled:
                e_input = _StarLinkEInput(self)
                try:
                    e_input.start()
                except Exception:
                    e_input.stop()
                    logger.exception("辅助星结 E 键监听启动失败，已降级为纯任务列表开关")
                    self._e_input = None
                else:
                    self._e_input = e_input

    def sync_background(self):
        self._sync_e_input()
        if native_background_paused(self.executor):
            self.disarm()
            self._last_click_at = None
            set_star_link_visible(False)

    def on_create(self):
        super().on_create()
        self._sync_e_input()

    def on_destroy(self):
        self._destroyed = True
        set_star_link_visible(False)
        self._sync_e_input()
        super().on_destroy()

    # ── 主循环 ──────────────────────────────────────────────

    def run(self):
        # 待机闸门：UI 大开关开启但未按 E 武装时，不检测不点击。
        if native_background_paused(getattr(self, "executor", None)) or not self.is_armed() or background_blocked(self):
            return
        frame = self.next_frame()
        if frame is None:
            return

        # 前置闸门：不在星结界面就完全不干预，后面所有判据都不必跑。
        if not self.find_feature(feature_name=FeatureList.star_link_icon, frame=frame):
            self._streak = 0
            return

        detection = self._detector().analyze(frame, self._roi())
        self._draw(detection)

        if not detection or detection.box is None:
            self._streak = 0
            return

        self._streak += 1
        if self._streak < max(1, self.config_int("_连续命中帧数", 1)):
            return

        now = self.active_time()
        cooldown = max(0.0, self.config_float("_点击冷却(秒)", 0.35))
        if self._last_click_at is not None and now - self._last_click_at < cooldown:
            return

        self._last_click_at = now
        self.click(
            detection.box,
            down_time=max(0.0, self.config_float("_按下时长(秒)", 0.01)),
            after_sleep=max(0.0, self.config_float("_点击后等待(秒)", 0.0)),
        )
        if self.config.get("记录点击日志", True):
            label = GLOW_COLOR_LABELS.get(detection.color, detection.color)
            center = detection.box.center()
            shape = "光圈" if detection.is_arc else "色块"
            self.log_info(
                f"检测到{label}可射击{shape}（半径 {detection.radius:.0f}px，"
                f"残差 {detection.residual:.1f}px），点击 ({center[0]}, {center[1]})"
            )

    # ── 工具 ────────────────────────────────────────────────

    def _roi(self):
        if self._roi_cache is None:
            self._roi_cache = self.box_of_screen(ROI_X, ROI_Y, ROI_TO_X, ROI_TO_Y, name="glow_roi")
        return self._roi_cache

    def _detector(self) -> GlowTargetDetector:
        """按当前配置（颜色开关 + 环形要求 + 分辨率缩放后的面积阈值）取检测器实例。"""
        colors = tuple(color for key, color in COLOR_SWITCHES.items() if self.config.get(key, True))
        if not colors:
            colors = ALL_GLOW_COLORS
        scale = self.resolution_scale()
        min_area = max(20, round(self.config_float("_最小面积", 60) * self._area_scale()))
        require_arc = bool(self.config.get("要求环形", True))
        # 半径 / 跨度同样随分辨率线性缩放：4K 下的光圈本身就比 1080p 大一圈。
        overrides = {
            "min_area": min_area,
            "require_arc": require_arc,
            "min_radius": DEFAULT_GLOW_THRESHOLDS.min_radius * scale,
            "max_radius": DEFAULT_GLOW_THRESHOLDS.max_radius * scale,
            "min_span": DEFAULT_GLOW_THRESHOLDS.min_span * scale,
        }
        key = (colors, *overrides.values())
        if self._detector_cache is None or self._detector_key != key:
            self._detector_cache = GlowTargetDetector(DEFAULT_GLOW_THRESHOLDS.with_(**overrides), colors=colors)
            self._detector_key = key
        return self._detector_cache

    def _area_scale(self) -> float:
        """面积随分辨率按平方缩放（1920x1080 为 1.0）。"""
        scale = self.resolution_scale()
        return scale * scale

    def _draw(self, detection):
        """在覆盖层画调试框；不开启时直接跳过。"""
        if not self.config.get("画调试框", True):
            return
        self.draw_boxes("glow_roi", self._roi(), color="blue")
        if detection.box is not None:
            self.draw_boxes("glow_target", detection.box, color="green")
