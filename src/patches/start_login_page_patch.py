"""ok-script 3.0.27 启动闸门。本机启动等登录页，云端从大厅进入时也接受已登录画面。

背景：游戏窗口在启动初期就会达到目标分辨率并保持稳定（如厂商 Logo、加载页、
热更检查），框架自带的 StartController 此时会认为启动完成并立即执行任务，
导致任务在登录页出现前因 Unknown page 报错。

脚本拉起游戏后，遇到资源更新或更新后重启提示时分别确认，继续等待 page_login，允许取消或退出。
游戏原本已连接时只检查设备校验用的首帧，命中更新提示才进入同一等待流程。
升级 ok-script 前复核 StartController 契约。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from enum import Enum
from functools import cache, partial, wraps
from typing import Protocol, cast

from ok import Logger, og
from ok.core.events import communicate
from ok.core.notifications import alert_info
from ok.device.capture import BaseWindowsCaptureMethod
from ok.feature.Box import relative_box

from src.core.game_window import ManualCaptureError, capture_window
from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.interaction.child_session import (
    device_uses_child_session,
    is_child_session_window,
    track_child_session_launch,
)
from src.interaction.cloud_game import CloudCapture
from src.patches.native_standby import NativeDeviceManager

logger = Logger.get_logger(__name__)

_PATCH_INSTALLED = False
_FEATURE_VALUES = frozenset(entry.value for entry in FeatureList)

LOGIN_PAGE_POLL_INTERVAL = 0.2
LOGIN_PAGE_REFRESH_INTERVAL = 2.0
LOGIN_PAGE_ERROR_LOG_INTERVAL = 10.0
LOGIN_PAGE_CAPTURE_BUSY_WAIT = 0.5
UPDATE_CONFIRM_RETRY_INTERVAL = 5.0
CLOUD_EMPTY_TIMEOUT = 15.0
CLOUD_READY_TIMEOUT = 180.0


def _get_login_page():
    from src.data.page import page_login

    return page_login


def _cloud_ready_pages():
    from src.data.page import page_claim_popup, page_login, page_main, page_small_month_card

    return page_login, page_main, page_small_month_card, page_claim_popup


def _cloud_failed(controller, message="云游戏窗口已关闭，请重试。"):
    logger.warning(f"cloud startup failed: {message}")
    communicate.starting_emulator.emit(True, controller.tr(message), 0)  # ty: ignore[missing-attribute]
    return False


def _start_cloud(controller, dm):
    from cloud.stream_recovery import enter_cloud_stream

    if controller._cancelled() or controller.exit_event.is_set():
        return False
    try:
        connected = dm.ensure_cloud_connected()
    except Exception as exc:
        return _cloud_failed(controller, str(exc))
    if controller._cancelled() or controller.exit_event.is_set():
        return False
    capture = dm.capture_method
    if not connected or not isinstance(capture, CloudCapture) or not capture.connected():
        return _cloud_failed(controller)

    def notify_status(phase, message):
        logger.info(f"cloud startup [{phase}]: {message}")
        if phase in ("queue", "start", "resume", "ended", "error"):
            alert_info(controller.tr(message))

    def same_device():
        return og.device_manager is dm and dm.cloud_selected and dm.capture_method is capture

    ready, from_lobby, error = enter_cloud_stream(
        capture.session,
        capture,
        device_manager=dm,
        exit_event=controller.exit_event,
        is_cancelled=lambda: controller._cancel_requested.is_set() or not same_device(),
        on_status=notify_status,
        frame_wait=controller.LOGIN_PAGE_CAPTURE_BUSY_WAIT,
    )
    # A manual retry can reuse the same browser, capture and HWND. Once we saw the lobby,
    # none of those identifiers still proves that the previously verified account is playing.
    if from_lobby and same_device() and og.executor is not None:
        og.executor._verified_session = None
    if controller._cancelled() or controller.exit_event.is_set():
        return False
    if error:
        return _cloud_failed(controller, error)
    if not ready or not same_device() or not capture.connected():
        return _cloud_failed(controller)
    controller._cloud_start_capture = capture
    controller._last_start_entered_cloud = from_lobby
    controller._wait_login_page_after_ready = from_lobby
    return True


def _normalize_feature_name(name) -> str:
    return name.value if isinstance(name, Enum) else str(name)


def _resolve_feature_name(base_name, width: int) -> str:
    raw = _normalize_feature_name(base_name)
    if width >= 3800:
        suffixes = ("_4k", "_2k", "")
    elif width >= 2500:
        suffixes = ("_2k", "_4k", "")
    else:
        suffixes = ("", "_2k", "_4k")
    for suffix in suffixes:
        candidate = raw + suffix
        if candidate in _FEATURE_VALUES:
            return candidate
    return raw


def _is_page_login_visible(frame, feature_set, page=None) -> bool:
    """使用启动校验帧识别就绪页面，执行器尚未启动时不能调用任务取帧。"""
    if frame is None or feature_set is None:
        return False
    target_page = _get_login_page() if page is None else page
    features = getattr(target_page, "check_feature", None)
    if features is None:
        return False
    if getattr(frame, "ndim", 0) < 2:
        return False
    height, width = frame.shape[:2]
    if width <= 0 or height <= 0:
        return False

    if features == FeatureList.char_button:
        from src.core.base_mixin.ui_mixin import main_button_match_options

        name = _resolve_feature_name(features, width)
        options = main_button_match_options(feature_set, frame, name)
        return options is not None and bool(feature_set.find_feature(frame, name, limit=1, **options))

    check_kwargs = dict(getattr(target_page, "check_kwargs", None) or {})
    rel_box = getattr(target_page, "relative_box", None)
    if rel_box is not None:
        x1, y1, x2, y2 = rel_box
        check_kwargs["box"] = relative_box(width, height, x1, y1, to_x=x2, to_y=y2)

    feature_list = features if isinstance(features, (list, tuple)) else (features,)
    for feature in feature_list:
        feature_name = _resolve_feature_name(feature, width)
        if feature_set.find_feature(frame, feature_name, limit=1, **check_kwargs):
            return True
    return False


@cache
def _update_patterns():
    login = get_lang_accessor().login
    return {kind: login.matchers_for_all_locales(kind) for kind in ("update_restart", "resource_update")}


def _find_resource_update_confirm(frame, executor):
    """确认勾也用于退出等弹窗，必须用同一帧的正文区分下载、更新重启和其他提示。"""
    buttons = executor.feature_set.find_feature(
        frame, FeatureList.confirm_button.value, limit=1, horizontal_variance=0.02, vertical_variance=0.015
    )
    if not buttons:
        return None

    height, width = frame.shape[:2]
    body = relative_box(width, height, 0.26, 0.44, to_x=0.74, to_y=0.57)
    # 启动阶段执行器尚未运行，任务的 ocr() 会等待解除暂停。直接复用已配置的 ONNX OCR。
    result = executor.ocr_lib().ocr(body.crop_frame(frame))
    if not result or not result[0]:
        return None
    text = "".join(part for _, (part, score) in result[0] if score >= 0.7)
    text = "".join(text.split())
    for kind, patterns in _update_patterns().items():
        if any(re.search(pattern, text) for pattern in patterns):
            return kind, buttons[0]
    return None


def _confirm_update(device, method, kind, button, restart: ExitStack):
    """本机重启要跟踪旧窗口退出，下载确认和远程设备只需继续等登录页。"""
    restart.close()
    click = partial(device.interaction.click, *button.center(), down_time=0.05)
    if (
        kind == "update_restart"
        and isinstance(device, NativeDeviceManager)
        and isinstance(method, BaseWindowsCaptureMethod)
    ):
        window = restart.enter_context(device.confirm_update_restart(method, click))
        clicked = window is not None
    else:
        window = None
        clicked = click() is not False
    if not clicked:
        logger.warning(f"{kind} click failed, will retry if still visible")
    elif kind == "update_restart":
        logger.info("confirmed game restart after update, waiting for page_login")
    else:
        logger.info("confirmed game resource update, waiting for page_login")
    return window


def _startup_capture(device):
    """仅在子会话内恢复最小化的游戏。"""
    method = getattr(device, "capture_method", None)
    window = getattr(method, "hwnd_window", None)
    if is_child_session_window(window):
        info_fn = getattr(window, "info", None)
        info = info_fn() if callable(info_fn) else {}
        if isinstance(info, dict) and info.get("iconic"):
            return capture_window(device, method)
    elif isinstance(method, BaseWindowsCaptureMethod) and method.connected():
        return capture_window(device, method)
    return nullcontext(method)


def _wait_until_login_page(self, first_capture=None, *, wait_for_login=True) -> bool | None:
    """成功或取消返回布尔值。更新导致本机旧窗口关闭时返回 None，交由启动流程重新验窗。"""
    with ExitStack() as restart:
        return _poll_login_page(self, first_capture, wait_for_login, restart)


def _poll_login_page(self, first_capture, wait_for_login, restart: ExitStack) -> bool | None:
    if wait_for_login:
        logger.info("waiting for page_login after launching game")
    cloud = getattr(self, "_cloud_start_capture", None)
    ready_pages = _cloud_ready_pages() if cloud is not None else (_get_login_page(),)
    cloud_empty_since = None
    cloud_ready_by = time.monotonic() + CLOUD_READY_TIMEOUT if cloud is not None else None
    last_refresh = None
    last_error_log = None
    retry_update_at = {}
    restart_window = None

    while not self.exit_event.is_set():
        if self._cancelled():
            return False

        device_manager = getattr(og, "device_manager", None)
        if cloud is not None and (
            getattr(device_manager, "capture_method", None) is not cloud or not cloud.connected()
        ):
            return _cloud_failed(self)
        if restart_window is not None and getattr(device_manager, "hwnd_window", None) is not restart_window:
            if device_manager is restart_window.device_manager and restart_window.game_exited():
                return None
            return False
        try:
            if device_manager is None:
                raise RuntimeError("device_manager is unavailable")
            if first_capture is not None:
                method, frame = first_capture
                first_capture = None
                connected = device_manager.capture_method is method
            else:
                with _startup_capture(device_manager) as method:
                    connected = method is not None and method.connected()
                    frame = method.get_frame(busy_wait=self.LOGIN_PAGE_CAPTURE_BUSY_WAIT) if connected else None

            if self.exit_event.is_set() or self._cancelled():
                return False
            if cloud is not None:
                if device_manager.capture_method is not cloud or not cloud.connected():
                    return _cloud_failed(self)
                now = time.monotonic()
                if frame is not None:
                    cloud_empty_since = None
                elif cloud_empty_since is None:
                    cloud_empty_since = now
                elif now - cloud_empty_since >= CLOUD_EMPTY_TIMEOUT:
                    from cloud.stream_recovery import _page

                    if _page(cloud.session) != "queue":
                        return _cloud_failed(self, "等待云游戏画面超时，请检查云游戏窗口。")
                    cloud_empty_since = now
                    cloud_ready_by = now + CLOUD_READY_TIMEOUT
            if not connected:
                if cloud is not None:
                    return _cloud_failed(self)
                now = time.monotonic()
                if last_refresh is None or now - last_refresh >= self.LOGIN_PAGE_REFRESH_INTERVAL:
                    last_refresh = now
                    device_manager.do_refresh(True)
            elif frame is not None:
                executor = og.executor
                if executor is None or executor.feature_set is None:
                    raise RuntimeError("feature_set is unavailable")
                prompt = _find_resource_update_confirm(frame, executor)
                if prompt is not None:
                    kind, confirm = prompt
                    wait_for_login = True
                    if cloud is not None:
                        cloud_ready_by = time.monotonic() + CLOUD_READY_TIMEOUT
                    # OCR 期间用户可能取消启动或切换设备。重试也必须重新核对弹窗。
                    if self.exit_event.is_set() or self._cancelled():
                        return False
                    same_device = og.device_manager is device_manager and device_manager.capture_method is method
                    if same_device and time.monotonic() >= retry_update_at.get(kind, 0.0):
                        retry_update_at[kind] = time.monotonic() + UPDATE_CONFIRM_RETRY_INTERVAL
                        restart_window = _confirm_update(device_manager, method, kind, confirm, restart)
                elif wait_for_login and any(
                    _is_page_login_visible(frame, executor.feature_set, page=page) for page in ready_pages
                ):
                    logger.info("cloud game ready page detected" if cloud is not None else "page_login detected")
                    return True
        except Exception as exc:
            now = time.monotonic()
            if last_error_log is None or now - last_error_log >= self.LOGIN_PAGE_ERROR_LOG_INTERVAL:
                last_error_log = now
                logger.warning(f"waiting for page_login failed: {exc}")

        if not wait_for_login:
            return True
        if cloud_ready_by is not None and time.monotonic() >= cloud_ready_by:
            return _cloud_failed(self, "等待云游戏画面超时，请检查云游戏窗口。")
        self.exit_event.wait(self.LOGIN_PAGE_POLL_INTERVAL)

    logger.info("exit requested while waiting for page_login")
    return False


def _require_upstream_contract(StartController) -> None:
    required = (
        "start_device",
        "_wait_until_device_ready",
        "_wait_until_started_window_stable",
        "check_device_error",
        "check_resolution",
        "_cancelled",
    )
    missing = [name for name in required if not hasattr(StartController, name)]
    if missing:
        raise RuntimeError(f"start_login_page_patch missing StartController attrs: {missing}")


class _PatchableStartController(Protocol):
    LOGIN_PAGE_POLL_INTERVAL: float
    LOGIN_PAGE_REFRESH_INTERVAL: float
    LOGIN_PAGE_ERROR_LOG_INTERVAL: float
    LOGIN_PAGE_CAPTURE_BUSY_WAIT: float
    _wait_until_login_page: Callable[..., bool | None]
    _wait_until_device_ready: Callable[..., bool]
    check_device_error: Callable[..., object]
    check_resolution: Callable[..., object]
    start_device: Callable[..., object]


def install_start_login_page_patch():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from ok.core.start_controller import StartController

    _require_upstream_contract(StartController)

    original_start_device = StartController.start_device
    original_wait_until_device_ready = StartController._wait_until_device_ready
    original_check_device_error = StartController.check_device_error
    original_check_resolution = StartController.check_resolution

    @wraps(original_start_device)
    def start_device(self, initial_refresh_done=False):
        dm = og.device_manager
        device = dm.get_preferred_device() if dm is not None else None
        previous = getattr(self, "_wait_login_page_after_ready", False)
        self._last_start_entered_cloud = False
        if device and device.get("device") == "browser":
            try:
                if not _start_cloud(self, dm):
                    return False
                return original_start_device(self, initial_refresh_done=initial_refresh_done)
            finally:
                self._cloud_start_capture = None
                self._wait_login_page_after_ready = previous

        if device_uses_child_session(dm, device):
            self._wait_login_page_after_ready = False

            def mark_launched():
                self._wait_login_page_after_ready = True

            try:
                with track_child_session_launch(dm, mark_launched):
                    return original_start_device(self, initial_refresh_done=initial_refresh_done)
            finally:
                self._wait_login_page_after_ready = previous

        launched_by_script = bool(device and not device.get("connected"))
        self._wait_login_page_after_ready = launched_by_script
        try:
            return original_start_device(self, initial_refresh_done=initial_refresh_done)
        finally:
            self._wait_login_page_after_ready = previous

    @wraps(original_wait_until_device_ready)
    def wait_until_device_ready(self, refresh_first=True):
        launched = getattr(self, "_wait_login_page_after_ready", False)
        while True:
            self._login_first_capture = None
            try:
                if not original_wait_until_device_ready(self, refresh_first=launched or refresh_first):
                    return False
                first_capture = self._login_first_capture
            finally:
                del self._login_first_capture
            self._wait_login_page_after_ready = False
            if not launched and first_capture is None:
                return True
            result = self._wait_until_login_page(first_capture, wait_for_login=launched)
            if result is not None:
                return result
            # 客户端会自行重启。重新创建窗口跟踪器，沿用常规启动的稳定性、首帧和分辨率检查。
            device_manager = og.device_manager
            if device_manager is None or self.exit_event.is_set() or self._cancelled():
                return False
            device_manager.do_refresh(True)
            if not self._wait_until_started_window_stable():
                return False
            launched = True

    @wraps(original_check_resolution)
    def check_resolution(self, frame=None):
        # 静止弹窗下 WGC 可能没有第二帧。只在设备就绪检查期间传递本次校验的画面。
        device_manager = og.device_manager
        if frame is not None and device_manager is not None and hasattr(self, "_login_first_capture"):
            self._login_first_capture = (device_manager.capture_method, frame)
        return original_check_resolution(self, frame=frame)

    @wraps(original_check_device_error)
    def check_device_error(self):
        method = getattr(og.device_manager, "capture_method", None)
        if isinstance(method, BaseWindowsCaptureMethod):
            # 框架会尝试用 SetWindowPos 居中无效窗口，可能在检查首帧时激活游戏。
            if method.connected() and not method.hwnd_window.pos_valid:
                return self.tr("Window is minimized or out of screen, and don't use full-screen exclusive mode!")
        elif not getattr(self, "_wait_login_page_after_ready", False):
            return original_check_device_error(self)
        try:
            with _startup_capture(og.device_manager):
                return original_check_device_error(self)
        except ManualCaptureError:
            return self.tr("Capture failed, please check game window")

    target = cast(_PatchableStartController, StartController)
    target.LOGIN_PAGE_POLL_INTERVAL = LOGIN_PAGE_POLL_INTERVAL
    target.LOGIN_PAGE_REFRESH_INTERVAL = LOGIN_PAGE_REFRESH_INTERVAL
    target.LOGIN_PAGE_ERROR_LOG_INTERVAL = LOGIN_PAGE_ERROR_LOG_INTERVAL
    target.LOGIN_PAGE_CAPTURE_BUSY_WAIT = LOGIN_PAGE_CAPTURE_BUSY_WAIT
    target._wait_until_login_page = _wait_until_login_page
    target._wait_until_device_ready = wait_until_device_ready
    target.check_device_error = check_device_error
    target.check_resolution = check_resolution
    target.start_device = start_device

    _PATCH_INSTALLED = True
    logger.info("start_login_page_patch installed")
