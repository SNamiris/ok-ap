"""保留 WGC 帧的 QPC 时间戳，供音游预测补偿截图和识别耗时。

ok-script 3.0.27 的 PythonWGCSession 可读取 100 ns 单位的 SystemRelativeTime，
与 time.perf_counter 使用同一时间轴。原生会话只返回像素。
"""

import os
from collections.abc import Callable
from functools import wraps
from threading import local
from typing import Protocol, cast

_INSTALLED = False


class _PatchableWgcSession(Protocol):
    convert_dx_frame: Callable[..., object]


class _PatchableWgcMethod(Protocol):
    _do_get_frame: Callable[..., object]
    get_frame: Callable[..., object]
    frame_timestamp: property


def install_capture_timestamp_patch():
    global _INSTALLED
    if _INSTALLED:
        return
    from ok.capture.windows.python_wgc import PythonWGCSession
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

    # 在设备管理器和子会话创建首个会话前选择后端。显式选择 native/auto 时保留框架行为。
    os.environ.setdefault("OK_WGC_BACKEND", "python")
    original = PythonWGCSession.convert_dx_frame
    original_get_frame = WindowsGraphicsCaptureMethod.get_frame
    original_capture = WindowsGraphicsCaptureMethod._do_get_frame

    @wraps(original)
    def convert_with_timestamp(self, frame):
        image = original(self, frame)
        if image is not None:
            # 回调仍持有会话锁，帧将在回调退出时关闭。
            self._converted_frame_timestamp = frame.SystemRelativeTime / 10_000_000
        return image

    @wraps(original_capture)
    def capture_with_timestamp(self, frame_deadline=None, recognition=None, region=None):
        # 局部读取和 GPU 识别不会替换任务缓存的整帧。
        if recognition is not None or region is not None:
            return original_capture(self, frame_deadline, recognition=recognition, region=region)
        # 取帧锁覆盖会话重建、取帧与时间戳配对，预览线程不会覆盖任务线程的结果。
        if not hasattr(self, "_capture_timestamps"):
            self._capture_timestamps = local()
        self._capture_timestamps.value = None
        image = original_capture(self, frame_deadline=frame_deadline)
        if image is not None:
            self._capture_timestamps.value = getattr(self.session, "_converted_frame_timestamp", None)
        return image

    @wraps(original_get_frame)
    def get_frame_with_timestamp(self, busy_wait=0):
        timestamps = getattr(self, "_capture_timestamps", None)
        if timestamps is not None:
            timestamps.value = None
        image = original_get_frame(self, busy_wait=busy_wait)
        if image is None and hasattr(self, "_capture_timestamps"):
            self._capture_timestamps.value = None
        return image

    def frame_timestamp(self):
        return getattr(getattr(self, "_capture_timestamps", None), "value", None)

    cast(_PatchableWgcSession, PythonWGCSession).convert_dx_frame = convert_with_timestamp
    target = cast(_PatchableWgcMethod, WindowsGraphicsCaptureMethod)
    target._do_get_frame = capture_with_timestamp
    target.get_frame = get_frame_with_timestamp
    target.frame_timestamp = property(frame_timestamp)
    _INSTALLED = True
