"""ok-script 3.0.27 的窗口捕获兼容处理。升级框架时复核能力检查和取帧入口。"""

import ctypes
from collections.abc import Callable
from contextlib import ExitStack, suppress
from ctypes import wintypes
from typing import Protocol, cast

import numpy as np
import win32gui
from ok import Logger
from ok.device.capture_methods import bitblt, bitblt_utils, update
from ok.task.exceptions import CaptureBusyException
from ok.util import window

from src.patches.capture_timestamp_patch import install_capture_timestamp_patch

logger = Logger.get_logger(__name__)

_print_window = ctypes.WinDLL("user32", use_last_error=True).PrintWindow
_print_window.argtypes = (wintypes.HWND, wintypes.HDC, wintypes.UINT)
_print_window.restype = wintypes.BOOL
_get_bits = ctypes.WinDLL("gdi32", use_last_error=True).GetBitmapBits
_get_bits.argtypes = (wintypes.HBITMAP, wintypes.LONG, ctypes.c_void_p)
_get_bits.restype = wintypes.LONG


class _BitmapHandle(Protocol):
    def Detach(self) -> int: ...


class _CaptureModule(Protocol):
    capture_by_bitblt: Callable[..., np.ndarray | None]


def _bordered_wgc_available() -> bool:
    # Windows 10 支持窗口捕获和隐藏光标。框架在这些版本上会跳过关闭边框的调用。
    try:
        from ok.rotypes.roapi import GetActivationFactory
        from ok.rotypes.Windows.Graphics.Capture import IGraphicsCaptureItemInterop

        GetActivationFactory("Windows.Graphics.Capture.GraphicsCaptureItem").astype(IGraphicsCaptureItemInterop)
        return True
    except Exception as exc:
        logger.warning(f"WGC unavailable: {exc}")
        return False


def _capture_render_full(context, hwnd, width, height, x, y, render_full_content):
    # 框架传入窗口坐标系内的裁剪框。主窗口和合成子窗口均直接绘制到独立位图，
    # 避免 PrintWindow 失败后从窗口 DC 读到遮挡它的其他应用。
    if not hwnd or width <= 0 or height <= 0 or x < 0 or y < 0 or win32gui.IsIconic(hwnd):
        return None
    pixels = np.empty((y + height, x + width, 4), dtype=np.uint8)
    with ExitStack() as cleanup:
        handle = win32gui.CreateBitmap(x + width, y + height, 1, 32, None)
        bitmap = cast(_BitmapHandle, handle).Detach()
        cleanup.callback(win32gui.DeleteObject, bitmap)
        dc = win32gui.CreateCompatibleDC(0)
        cleanup.callback(win32gui.DeleteDC, dc)
        previous = win32gui.SelectObject(dc, bitmap)
        try:
            ctypes.set_last_error(0)
            if not _print_window(hwnd, int(dc), bitblt_utils.PW_RENDERFULLCONTENT):
                error = ctypes.get_last_error()
                raise OSError(f"PrintWindow failed (WinError {error})")
        finally:
            win32gui.SelectObject(dc, previous)
        if _get_bits(bitmap, pixels.nbytes, pixels.ctypes.data) != pixels.nbytes:
            raise OSError("GetBitmapBits returned an incomplete frame")
    return pixels[y:, x:]


def reset_restored_wgc(hwnd):
    """最小化后旧帧池可能不再回调。仅重建输入操作刚恢复的窗口的 WGC 会话。"""
    from ok import og
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

    method = getattr(og.device_manager, "capture_method", None)
    if not isinstance(method, WindowsGraphicsCaptureMethod):
        return
    # 使用已打开会话的目标，避免窗口刚切换时关闭其他窗口的会话。
    signature = method.capture_target_signature
    if signature and signature[0] == hwnd:
        method.close()
        # 3.0.27 关闭后 connected() 返回 False，执行器不会再请求帧。
        # 若其他线程已持有取帧锁，它会自行重建会话。
        if method.get_capture_hwnd() == hwnd:
            with suppress(CaptureBusyException):
                method.start_or_stop()


def install_window_capture_patch():
    install_capture_timestamp_patch()
    # OK 初始化时会先过滤截图选项，必须在构造 OK 之前安装。设备连接还会再检查一次。
    if window.WGC_MIN_BUILD <= window.WINDOWS_BUILD_NUMBER < window.WGC_NO_BORDER_MIN_BUILD:
        import ok

        ok.windows_graphics_available = _bordered_wgc_available
        update.windows_graphics_available = _bordered_wgc_available

    # 主窗口在 bitblt 中直接导入函数，附属窗口由 bitblt_utils 合成。
    for module in (bitblt, bitblt_utils):
        cast(_CaptureModule, module).capture_by_bitblt = _capture_render_full
