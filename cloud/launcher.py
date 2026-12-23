"""Offer the official stream alongside native windows in ok-script's device picker."""

import threading
import time

import win32con
import win32gui
from ok import OK, ConfigOption, og
from ok.core.events import communicate
from ok.core.notifications import alert_error
from ok.device.capture_methods.browser import BrowserWindowAdapter
from ok.util.file import get_relative_path, read_json_file

from src.interaction.cloud_game import CloudCapture, CloudInteraction
from src.patches.native_standby import NativeDeviceManager

# ok-script creates its named EventSignal attributes when the event bus starts.
_devices_updated = communicate.adb_devices  # ty: ignore[missing-attribute]

CLOUD_CONFIG_FOLDER = "configs/cloud"
CLOUD_BROWSER_OPTION_NAME = "云游戏"
CLOUD_BROWSER_KEY = "浏览器路径"
CLOUD_AUTO_START_KEY = "允许自动开启新串流"

cloud_options = ConfigOption(
    CLOUD_BROWSER_OPTION_NAME,
    {CLOUD_BROWSER_KEY: "", CLOUD_AUTO_START_KEY: False},
    description="所选程序将以 ok-ap 的权限运行。请只选择可信的 Chromium 内核浏览器。",
    config_type={CLOUD_BROWSER_KEY: {"type": "file_selector", "filter": "*.exe"}},
    config_description={
        CLOUD_BROWSER_KEY: "留空则使用 Microsoft Edge",
        CLOUD_AUTO_START_KEY: "关闭时只自动继续已有的云游戏。开启后，启动任务、定时唤醒和断线恢复都可能消耗云游戏时长。",
    },
)


def saved_cloud_browser():
    """Read the standalone launcher's setting for --check without creating or resetting configs."""
    settings = read_json_file(get_relative_path(CLOUD_CONFIG_FOLDER, f"{cloud_options.name}.json"))
    path = settings.get(CLOUD_BROWSER_KEY) if isinstance(settings, dict) else None
    return path if isinstance(path, str) and path else None


def _bind_task_input(session):
    from ok.task.task import BaseTask

    from src.interaction import mouse

    previous_handlers = mouse.window_input_handlers

    def controls(hwnd):
        backend = getattr(og.device_manager, "interaction", None)
        if (
            not hwnd
            or hwnd != session.hwnd
            or not isinstance(backend, CloudInteraction)
            or backend.capture is None
            or backend.capture.session is not session
        ):
            raise ConnectionError("任务的目标窗口与云游戏窗口不一致")
        return backend

    def mouse_delta(hwnd, dx=1, dy=1, activate=True, only_activate=False, delay=0.005, steps=5):
        if not hwnd or hwnd != session.hwnd:
            return False
        backend = controls(hwnd)
        return backend.capture.connected() if only_activate else backend.delta(dx, dy, steps, delay)

    def at_position(hwnd, func, x, y, sleep_time=0.5, *args, **kwargs):
        backend = controls(hwnd)
        if func.__module__ == "pyautogui" and func.__name__ == "click":
            return backend.click(x, y)
        if (
            getattr(func, "__func__", None) in (BaseTask.scroll, BaseTask.scroll_relative)
            and func.__self__.executor.interaction is backend
        ):
            return func(*args, **kwargs)
        raise ValueError(f"云游戏不支持此鼠标操作 {func.__name__}")

    mouse.window_input_handlers = {
        "active_and_send_mouse_delta": mouse_delta,
        "click_down": lambda hwnd, x, y, key="left": controls(hwnd).mouse_down(x, y, key=key),
        "click_up": lambda hwnd, key="left": controls(hwnd).mouse_up(key=key),
        "smooth_drag": lambda hwnd, start, end, duration=0.12: controls(hwnd).drag_to(start, end, duration),
        "run_at_window_pos": at_position,
    }

    def unbind():
        mouse.window_input_handlers = previous_handlers

    return unbind


class WindowChoiceApp(OK):
    def __init__(self, config, *, cloud_profile=None, cloud_browser=None):
        self.cloud_profile = cloud_profile
        self.cloud_browser = cloud_browser
        super().__init__(config)

    def do_init(self):
        # Both Qt and headless construct Globals before TaskManager. The executor is
        # fully registered here, before OK.start() can dispatch a shortcut or timer.
        initialized = super().do_init()
        if initialized and og.my_app is not None:
            og.my_app.on_tasks_ready(self.task_executor)
        return initialized

    def init_device_manager(self):
        if self.device_manager is None:
            self.device_manager = WindowDevices(
                self.config,
                self.exit_event,
                self.global_config,
                cloud_profile=self.cloud_profile,
                cloud_browser=self.cloud_browser,
            )
            og.device_manager = self.device_manager


class WindowDevices(NativeDeviceManager):
    exit_event: threading.Event

    def __init__(self, config, exit_event, global_config, *, cloud_profile=None, cloud_browser=None):
        super().__init__(config, exit_event, global_config)
        self.cloud_profile = cloud_profile
        self.cloud_browser = cloud_browser
        self._session = None
        self._unbind = None
        self._selecting_window: threading.Thread | None = None
        if cloud_profile is not None:  # The legacy launcher explicitly requests this device.
            self.config["preferred"] = "browser"
        self._background_paused = self.native_background_paused

    def _browser_executable(self):
        """The CLI path wins; an empty setting keeps the default Microsoft Edge."""
        if self.cloud_browser:
            return self.cloud_browser
        if self.global_config is None:
            return None
        return self.global_config.get_config(CLOUD_BROWSER_OPTION_NAME).get(CLOUD_BROWSER_KEY) or None

    @property
    def cloud_selected(self):
        return self.config.get("preferred") == "browser"

    @property
    def cloud_auto_start(self) -> bool:
        if not self.cloud_selected or self.global_config is None:
            return False
        return self.global_config.get_config(CLOUD_BROWSER_OPTION_NAME).get(CLOUD_AUTO_START_KEY) is True

    def update_browser_device(self):
        # The stream uses WebRTC even on desktops where WGC is unavailable.
        app = og.app
        self.device_dict["browser"] = {
            "imei": "browser",
            "device": "browser",
            "nick": app.tr("官方云游戏") if app else "官方云游戏",
            "width": 1920,
            "height": 1080,
            "resolution": "1920x1080",
            "connected": bool(self._session and self._session.connected()),
        }

    def set_capture(self, capture):
        if not self.cloud_selected:
            super().set_capture(capture)

    def set_interaction(self, interaction):
        if not self.cloud_selected:
            super().set_interaction(interaction)

    def set_preferred_device(self, imei=None, index=-1):
        if index != -1:
            imei = self.get_devices()[index]["imei"]
        current = self.get_preferred_device()
        if imei is None and current is None and not self.cloud_selected:
            imei = next((d["imei"] for d in self.get_devices() if d["device"] != "browser"), None)
            if imei is None:
                return
        executor = self.executor
        app = og.app
        starting = getattr(getattr(app, "start_controller", None), "starting", False)
        if (
            imei is not None
            and current
            and current["imei"] != imei
            and "browser" in (imei, current["imei"])
            and executor
            and (
                starting
                or not executor.paused
                or executor.current_task
                or executor.current_job
                or executor.exclusive_owner
            )
        ):
            alert_error(app.tr("请先停止正在运行的任务。") if app else "请先停止正在运行的任务。")
            _devices_updated.emit(True)
            return
        super().set_preferred_device(imei=imei)

    def start(self):
        # do_start 的循环会立即连接刚选中的窗口。不要再从设备线程刷新一次，
        # 否则首次取帧时窗口句柄可能正被第二次刷新清零。其他线程的请求仍照常入队。
        if self._selecting_window is not threading.current_thread():
            super().start()

    def do_start(self, notify=True):
        with self._switch:
            while not self._closed and not self.exit_event.is_set():
                if not self._native_selected and self._native_state != "standby":
                    self._enter_standby()
                preferred = self.get_preferred_device()
                if not preferred or preferred["device"] != "browser":
                    self._disconnect_cloud()
                    if preferred is None and self._native_selected:
                        self._selecting_window = threading.current_thread()
                        try:
                            self.set_preferred_device()
                        finally:
                            self._selecting_window = None
                    elif self.native_standby:
                        if self.hwnd_window is not None:  # Leave child-session capture without logging it off.
                            self._release_device()
                    else:
                        super().do_start(notify=False)
                else:
                    self._release_native_device()
                    if self._session is not None and not self._session.connected():
                        self._disconnect_cloud()
                    preferred["connected"] = bool(self._session and self._session.connected())
                # The UI can change the selection while we release the previous device.
                if self.get_preferred_device() is preferred:
                    break
            if self._background_paused != self.native_background_paused:
                self._sync_background()
            if notify:
                _devices_updated.emit(True)

    def _release_native_device(self):
        if self._session is not None or (
            self.interaction is None and self.capture_method is None and self.hwnd_window is None
        ):
            return
        if self.interaction is not None:
            self.interaction.on_destroy()
            self.interaction = None
        # Restore the host tracker before stopping it. DeviceManager.close() also
        # signs out the Windows child session; switching devices must leave it running.
        self._leave_child_session()
        if self.hwnd_window is not None:
            self.hwnd_window.stop()
        self.hwnd_window = None
        if self.capture_method is not None:
            self.capture_method.close()
            self.capture_method = None
        communicate.overlay_source_changed.emit()  # ty: ignore[missing-attribute]

    def ensure_cloud_connected(self) -> bool:
        """Only an explicit start may open the browser. Device refreshes must never reopen it."""
        with self._switch:
            preferred = self.get_preferred_device()
            if (
                self._closed
                or self.exit_event.is_set()
                or not self.cloud_selected
                or not preferred
                or preferred["device"] != "browser"
            ):
                return False
            try:
                self._connect_cloud()
            except Exception:
                self._disconnect_cloud()
                raise
            if self._closed or self.exit_event.is_set() or not self.cloud_selected:
                self._disconnect_cloud()
                return False
            preferred["connected"] = bool(self._session and self._session.connected())
            _devices_updated.emit(True)
            return preferred["connected"]

    def _connect_cloud(self):
        from cloud.browser import PROFILE, BrowserSession

        if self._session is not None:
            if self._session.connected() and isinstance(self.interaction, CloudInteraction):
                return
            self._disconnect_cloud()
        self._release_native_device()
        self._session = session = BrowserSession(self.cloud_profile or PROFILE, self._browser_executable())
        self._unbind = _bind_task_input(session)
        session.start_browser()
        if self._closed or self.exit_event.is_set() or not self.cloud_selected:
            return
        window = BrowserWindowAdapter(session)
        self.capture_method = CloudCapture(window, self.exit_event, session)
        self.interaction = CloudInteraction(self.capture_method, window)
        # Show the newly started game once. Refreshing a minimized game leaves it minimized.
        win32gui.ShowWindow(session.hwnd, win32con.SW_SHOWNOACTIVATE)

    def _disconnect_cloud(self):
        if self._session is None:
            return
        try:
            self._session.close()  # Releases input before disposing this private browser context.
        finally:
            self.capture_method = self.interaction = self._session = None
            if self._unbind is not None:
                self._unbind()
                self._unbind = None
            if "browser" in self.device_dict:
                self.device_dict["browser"]["connected"] = False

    def stop_hwnd(self):
        with self._switch:
            if self._session is not None or self.cloud_selected:
                self._disconnect_cloud()
            else:
                super().stop_hwnd()

    def close(self):
        with self._switch:
            self._closed = True
            try:
                self._disconnect_cloud()
            finally:
                super().close()


def check(session, timeout, enter):
    from types import SimpleNamespace

    capture = CloudCapture(SimpleNamespace(hwnd=session.hwnd), threading.Event(), session)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        frame = capture.get_frame()
        if frame is not None and frame.std() > 2:
            print(f"云游戏取帧成功 {frame.shape[1]}×{frame.shape[0]} BGR")
            return
        if enter and session.call("resume"):
            enter = False
        time.sleep(0.4)
    raise TimeoutError("未取得云游戏画面。请在云窗口完成登录、开始游戏或排队。")
