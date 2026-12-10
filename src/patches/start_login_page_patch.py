"""ok-script 3.0.23 启动闸门：脚本拉起游戏后必须等到 page_login 出现才算拉起成功。

背景：游戏窗口在启动初期就会达到目标分辨率并保持稳定（如厂商 Logo、加载页、
热更检查），框架自带的 StartController 此时会认为启动完成并立即执行任务，
导致任务在登录页出现前因 Unknown page 报错。

本补丁仅拦截「脚本自行拉起游戏」路径（device 未连接 → execute → 窗口稳定 →
设备就绪），在 start_device 宣告完成前持续阻塞并检测 src.data.page.page_login，
直到识别到 page_login 才返回成功；用户取消启动或退出应用时立即结束等待。
游戏原本已连接时不阻塞。升级 ok-script 前复核 StartController 契约。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import nullcontext
from enum import Enum
from functools import wraps
from typing import Protocol, cast

import win32gui
from ok import Logger, og
from ok.device.capture import BaseWindowsCaptureMethod, ForegroundBitBltCaptureMethod
from ok.feature.Box import relative_box

from src.core.game_window import ManualCaptureError, foreground_capture_window
from src.data.feature_list import FeatureList
from src.interaction.child_session import (
    device_uses_child_session,
    is_child_session_window,
    track_child_session_launch,
)

logger = Logger.get_logger(__name__)

_PATCH_INSTALLED = False
_FEATURE_VALUES = frozenset(entry.value for entry in FeatureList)

LOGIN_PAGE_POLL_INTERVAL = 0.2
LOGIN_PAGE_REFRESH_INTERVAL = 2.0
LOGIN_PAGE_ERROR_LOG_INTERVAL = 10.0
LOGIN_PAGE_CAPTURE_BUSY_WAIT = 0.5


def _get_login_page():
    from src.data.page import page_login

    return page_login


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
    """检查给定帧是否匹配 page_login（语义与 UIMixin.ui_page_appear 一致）。"""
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


def _startup_capture(device):
    """前台抓屏需要焦点。后台抓屏只在游戏已最小化时恢复窗口。"""
    method = getattr(device, "capture_method", None)
    window = getattr(method, "hwnd_window", None)
    if is_child_session_window(window):
        info_fn = getattr(window, "info", None)
        info = info_fn() if callable(info_fn) else {}
        if isinstance(info, dict) and info.get("iconic"):
            return foreground_capture_window(device, method)
        return nullcontext(method)
    if isinstance(method, BaseWindowsCaptureMethod):
        hwnd = (window.top_hwnd or window.hwnd) if window is not None else 0
        if isinstance(method, ForegroundBitBltCaptureMethod) or (hwnd and win32gui.IsIconic(hwnd)):
            return foreground_capture_window(device, method)
    return nullcontext(method)


def _wait_until_login_page(self) -> bool:
    """脚本拉起游戏后阻塞等待 page_login 出现；仅在检测到、取消或退出时返回。"""
    logger.info("waiting for page_login after launching game")
    login_page = _get_login_page()
    last_refresh = None
    last_error_log = None

    while not self.exit_event.is_set():
        if self._cancelled():
            return False

        device_manager = getattr(og, "device_manager", None)
        connected = False
        try:
            with _startup_capture(device_manager) as method:
                connected = method is not None and method.connected()
                frame = method.get_frame(busy_wait=self.LOGIN_PAGE_CAPTURE_BUSY_WAIT) if connected else None
        except Exception as exc:
            # 取帧期间失焦或捕获窗口被替换时，丢弃已返回的桌面像素。
            frame = None
            now = time.monotonic()
            if last_error_log is None or now - last_error_log >= self.LOGIN_PAGE_ERROR_LOG_INTERVAL:
                last_error_log = now
                logger.warning(f"waiting for page_login capture failed: {exc}")

        if self.exit_event.is_set():
            logger.info("exit requested while waiting for page_login")
            return False
        if self._cancelled():
            return False

        if not connected and device_manager is not None:
            now = time.monotonic()
            if last_refresh is None or now - last_refresh >= self.LOGIN_PAGE_REFRESH_INTERVAL:
                last_refresh = now
                try:
                    device_manager.do_refresh(True)
                except Exception as exc:
                    if last_error_log is None or now - last_error_log >= self.LOGIN_PAGE_ERROR_LOG_INTERVAL:
                        last_error_log = now
                        logger.warning(f"waiting for page_login refresh failed: {exc}")
        elif frame is not None:
            feature_set = getattr(getattr(og, "executor", None), "feature_set", None)
            if feature_set is None:
                now = time.monotonic()
                if last_error_log is None or now - last_error_log >= self.LOGIN_PAGE_ERROR_LOG_INTERVAL:
                    last_error_log = now
                    logger.warning("waiting for page_login: feature_set is unavailable")
            else:
                try:
                    if _is_page_login_visible(frame, feature_set, page=login_page):
                        logger.info("page_login detected after launching game")
                        return True
                except Exception as exc:
                    now = time.monotonic()
                    if last_error_log is None or now - last_error_log >= self.LOGIN_PAGE_ERROR_LOG_INTERVAL:
                        last_error_log = now
                        logger.warning(f"waiting for page_login detection failed: {exc}")

        time.sleep(self.LOGIN_PAGE_POLL_INTERVAL)

    logger.info("exit requested while waiting for page_login")
    return False


def _require_upstream_contract(StartController) -> None:
    required = ("start_device", "_wait_until_device_ready", "check_device_error", "_cancelled")
    missing = [name for name in required if not hasattr(StartController, name)]
    if missing:
        raise RuntimeError(f"start_login_page_patch missing StartController attrs: {missing}")


class _PatchableStartController(Protocol):
    LOGIN_PAGE_POLL_INTERVAL: float
    LOGIN_PAGE_REFRESH_INTERVAL: float
    LOGIN_PAGE_ERROR_LOG_INTERVAL: float
    LOGIN_PAGE_CAPTURE_BUSY_WAIT: float
    _wait_until_login_page: Callable[..., bool]
    _wait_until_device_ready: Callable[..., bool]
    check_device_error: Callable[..., object]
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

    @wraps(original_start_device)
    def start_device(self, initial_refresh_done=False):
        dm = og.device_manager
        device = dm.get_preferred_device() if dm is not None else None
        previous = getattr(self, "_wait_login_page_after_ready", False)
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
        if getattr(self, "_wait_login_page_after_ready", False):
            refresh_first = True
        if not original_wait_until_device_ready(self, refresh_first=refresh_first):
            return False
        if getattr(self, "_wait_login_page_after_ready", False):
            self._wait_login_page_after_ready = False
            return self._wait_until_login_page()
        return True

    @wraps(original_check_device_error)
    def check_device_error(self):
        if not getattr(self, "_wait_login_page_after_ready", False):
            return original_check_device_error(self)
        # 就绪检查本身也要取首帧，每次刷新设备后按当时选中的截图后端处理。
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
    target.start_device = start_device

    _PATCH_INSTALLED = True
    logger.info("start_login_page_patch installed")
