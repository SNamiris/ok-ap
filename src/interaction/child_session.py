"""Host-side child-session interaction and window helpers.

Extends ok-script's ``ChildSessionInteraction`` with:
- project key mapping (``src.interaction.key_mapping``) and refcounted held-key tracking
- thread-safe input serialization (``input_lock``) shared with ``Combat`` / ``CombatFlashDefense``
- ``activate`` parameter compatibility on ``send_key_down`` and boolean delivery status
- smooth multi-step relative mouse deltas (for 3D camera rotation) and smooth drags
- child-session-only window activation on task start and clean input release on teardown
"""

from __future__ import annotations

import atexit
import json
import math
import os
import time
import winreg
from collections.abc import Callable, Mapping
from contextlib import contextmanager, suppress
from functools import wraps
from threading import Lock, RLock, Timer
from typing import Any

from ok import Logger, og
from ok.device.interaction_methods.base import BaseInteraction
from ok.device.interaction_methods.child_session import ChildSessionInteraction

from src.interaction.key_mapping import key_mapping, normalize_key

logger = Logger.get_logger(__name__)

# Child-session agent maps lshift/lctrl/lalt to left modifier keys, matching GameInteraction.
_AGENT_MODIFIER_NAMES = {
    "shift": "lshift",
    "ctrl": "lctrl",
    "alt": "lalt",
}

# Longer holds use key_down + unlocked sleep + key_up so task stop/teardown is not blocked.
_SINGLE_RPC_KEY_MAX_DOWN_TIME = 0.25

BASE_WINDOWS_LAUNCH_ARGUMENTS = "-start=azurpromilia_launcher"


def child_session_launch_arguments(app_config: Mapping[str, Any] | None = None, *, include_dx11: bool = False) -> str:
    """Build Unity borderless-fullscreen launch arguments matching the child-session resolution."""
    cfg = app_config or {}
    resolution = (cfg.get("child_session") or {}).get("resolution", (1920, 1080))
    width, height = int(resolution[0]), int(resolution[1])
    parts: list[str] = []
    if include_dx11:
        global_config = getattr(og, "global_config", None)
        if global_config is not None:
            dx11_cfg = global_config.get_config("Launch with DX11")
            if dx11_cfg and dx11_cfg.get("Launch with DX11"):
                parts.append("-dx11 -d3d11 -force-d3d11")
    parts.append(BASE_WINDOWS_LAUNCH_ARGUMENTS)
    parts.append(f"-popupwindow -screen-fullscreen 0 -screen-width {width} -screen-height {height}")
    return " ".join(parts)


def is_child_session_window(window) -> bool:
    """Return True when ``window`` represents a game running in a Windows child session."""
    return getattr(window, "is_child_session", False) is True


def child_session_window_id(window) -> int:
    """Return the remote window id for tracking/dedup only (never pass to host Win32 APIs)."""
    if not is_child_session_window(window):
        return 0
    info_fn = getattr(window, "info", None)
    info = info_fn() if callable(info_fn) else {}
    if not isinstance(info, dict) or not info.get("exists"):
        return 0
    return int(info.get("hwnd") or 0)


def is_child_session_interaction(interaction) -> bool:
    """Return True when ``interaction`` sends input to a child-session agent."""
    return isinstance(interaction, ChildSessionInteraction)


def agent_key_name(target: str) -> str:
    """Convert a normalized logical/physical key name to the string accepted by the agent."""
    return _AGENT_MODIFIER_NAMES.get(target, target)


def device_uses_child_session(device_manager, device=None) -> bool:
    """Return True when ``device_manager`` is actively routing the Windows game through a child session."""
    if device is not None and device.get("device") != "windows":
        return False
    uses_fn = getattr(device_manager, "uses_child_session", None)
    return bool(callable(uses_fn) and uses_fn() is True)


@contextmanager
def track_child_session_launch(device_manager, on_launch: Callable[[], None]):
    """Invoke ``on_launch`` if ``StartController._start_child_session`` calls ``launch`` on the agent."""
    client_fn = getattr(device_manager, "child_session_client", None)
    client = client_fn() if callable(client_fn) else None
    if client is None or not callable(getattr(client, "call", None)):
        yield
        return
    client_dict = getattr(client, "__dict__", None)
    had_own_call = isinstance(client_dict, dict) and "call" in client_dict
    original_call = client.call

    def tracked_call(cmd, *args, **kwargs):
        result = original_call(cmd, *args, **kwargs)
        if cmd == "launch":
            on_launch()
        return result

    client.call = tracked_call
    try:
        yield
    finally:
        if getattr(client, "call", None) is tracked_call:
            if had_own_call:
                client.call = original_call
            else:
                delattr(client, "call")


def _serialized_input(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.input_lock:
            return method(self, *args, **kwargs)

    return locked


class GameChildSessionInteraction(ChildSessionInteraction):
    """Child-session interaction adapted for OK-AzurPromilia tasks and background operation."""

    def __init__(self, capture, hwnd_window=None, client=None):
        super().__init__(capture, hwnd_window=hwnd_window, client=client)
        self.input_lock = RLock()
        self._pressed_keys: dict[str, tuple[str, int]] = {}  # logical key -> (agent key, hold count)
        self._held_buttons: set[str] = set()
        self._agent_capabilities: tuple[tuple[object, object] | None, bool] = (None, False)

    def _call_ok(self, cmd: str, **kwargs) -> bool:
        return self._call(cmd, **kwargs) is not None

    def _supports_ap_agent(self) -> bool:
        info = self.client.agent_info() or {}
        identity = (info.get("pid"), info.get("port")) if info else None
        if identity is None:
            return False
        cached_id, supported = self._agent_capabilities
        if cached_id == identity:
            return supported
        reply = self.client.try_call("ping")
        if reply is None:
            return False
        supported = bool(reply.get("ap_agent"))
        self._agent_capabilities = (identity, supported)
        return supported

    @_serialized_input
    def click(self, x=-1, y=-1, move_back=False, name=None, move=True, down_time=0.05, key="left"):
        BaseInteraction.click(self, x, y, move_back=move_back, name=name, move=move, down_time=down_time, key=key)
        return self._call_ok("click", x=int(x), y=int(y), key=key, down_time=float(down_time))

    @_serialized_input
    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        if self._call_ok("mouse_down", x=int(x), y=int(y), key=key):
            self._held_buttons.add(key)
            return True
        return False

    @_serialized_input
    def mouse_up(self, key="left", name=None):
        ok = self._call_ok("mouse_up", key=key)
        if ok:
            self._held_buttons.discard(key)
        return ok

    @_serialized_input
    def move(self, x, y):
        return self._call_ok("move", x=int(x), y=int(y))

    @_serialized_input
    def move_relative(self, dx, dy, *, steps: int = 1, delay: float = 0.0):
        dx_i, dy_i = int(dx), int(dy)
        steps_i = max(1, int(steps))
        delay_f = max(0.0, float(delay))
        if self._supports_ap_agent():
            return self._call_ok("move_relative", dx=dx_i, dy=dy_i, steps=steps_i, delay=delay_f)
        for i in range(1, steps_i + 1):
            step_dx = round(dx_i * i / steps_i) - round(dx_i * (i - 1) / steps_i)
            step_dy = round(dy_i * i / steps_i) - round(dy_i * (i - 1) / steps_i)
            if not self._call_ok("move_relative", dx=step_dx, dy=step_dy):
                return False
            if delay_f > 0:
                time.sleep(delay_f)
        return True

    @_serialized_input
    def smooth_drag(self, start: tuple[float, float], end: tuple[float, float], duration: float = 0.12) -> bool:
        sx, sy = round(start[0]), round(start[1])
        ex, ey = round(end[0]), round(end[1])
        dur = max(0.0, float(duration))
        if self._supports_ap_agent():
            return self._call_ok("smooth_drag", from_x=sx, from_y=sy, to_x=ex, to_y=ey, duration=dur)
        distance = math.hypot(ex - sx, ey - sy)
        steps = max(2, min(40, int(distance / 5)))
        sleep_time = dur / steps
        for i in range(steps + 1):
            t = i / steps
            x = round(sx + (ex - sx) * t)
            y = round(sy + (ey - sy) * t)
            if not self._call_ok("move", x=x, y=y):
                return False
            if sleep_time > 0:
                time.sleep(sleep_time)
        return True

    @_serialized_input
    def scroll(self, x, y, scroll_amount):
        return self._call_ok("scroll", x=int(x), y=int(y), amount=int(scroll_amount))

    @_serialized_input
    def swipe(self, from_x, from_y, to_x, to_y, duration, settle_time=0):
        return self._call_ok(
            "swipe",
            from_x=int(from_x),
            from_y=int(from_y),
            to_x=int(to_x),
            to_y=int(to_y),
            duration=float(duration) / 1000,
            settle_time=float(settle_time or 0),
        )

    def send_key(self, key, down_time=0.02):
        BaseInteraction.send_key(self, key, down_time)
        source = normalize_key(key)
        duration = float(down_time)
        with self.input_lock:
            if duration <= _SINGLE_RPC_KEY_MAX_DOWN_TIME and source not in self._pressed_keys:
                target = agent_key_name(key_mapping.resolve(source))
                if not any(held == target for held, _ in self._pressed_keys.values()):
                    return self._call_ok("send_key", key=target, down_time=duration)
        if not self.send_key_down(key):
            return False
        try:
            time.sleep(max(duration, 0.01))
        finally:
            self.send_key_up(key)
        return True

    @_serialized_input
    def send_key_down(self, key, activate=True):
        if (
            not activate
            and self.hwnd_window is not None
            and not (self.hwnd_window.exists and self.hwnd_window.is_foreground())
        ):
            return False
        source = normalize_key(key)
        existing = self._pressed_keys.get(source)
        if existing is not None:
            target, count = existing
            self._pressed_keys[source] = (target, count + 1)
            return True
        target = agent_key_name(key_mapping.resolve(source))
        already_held = any(held == target for held, _ in self._pressed_keys.values())
        if not already_held and not self._call_ok("key_down", key=target):
            return False
        self._pressed_keys[source] = (target, 1)
        return True

    @_serialized_input
    def send_key_up(self, key):
        source = normalize_key(key)
        existing = self._pressed_keys.get(source)
        if existing is None:
            return True
        target, count = existing
        if count > 1:
            self._pressed_keys[source] = (target, count - 1)
            return True
        still_held = any(k != source and held == target for k, (held, _) in self._pressed_keys.items())
        if not still_held and not self._call_ok("key_up", key=target):
            return False
        del self._pressed_keys[source]
        return True

    @_serialized_input
    def input_text(self, text):
        return self._call_ok("input_text", text=str(text))

    def on_run(self):
        if self.hwnd_window is not None:
            self.hwnd_window.bring_to_front()

    @_serialized_input
    def on_destroy(self):
        client = self._client or getattr(self.capture, "client", None)
        if client is not None:
            released_keys: set[str] = set()
            for target, _ in self._pressed_keys.values():
                if target not in released_keys:
                    client.try_call("key_up", key=target)
                    released_keys.add(target)
            for button in list(self._held_buttons):
                client.try_call("mouse_up", key=button)
        self._pressed_keys.clear()
        self._held_buttons.clear()


_EXPLORER_POLICIES_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
_ROOT_NAMES = {
    winreg.HKEY_CURRENT_USER: "HKCU",
    winreg.HKEY_LOCAL_MACHINE: "HKLM",
}
_NAME_TO_ROOT = {name: root for root, name in _ROOT_NAMES.items()}
_GUARD_REGISTRY_ENTRIES: tuple[tuple[int, str], ...] = (
    (winreg.HKEY_CURRENT_USER, "DisableCurrentUserRun"),
    (winreg.HKEY_CURRENT_USER, "DisableCurrentUserRunOnce"),
    (winreg.HKEY_LOCAL_MACHINE, "DisableCurrentUserRun"),
    (winreg.HKEY_LOCAL_MACHINE, "DisableLocalMachineRun"),
    (winreg.HKEY_LOCAL_MACHINE, "DisableCurrentUserRunOnce"),
    (winreg.HKEY_LOCAL_MACHINE, "DisableLocalMachineRunOnce"),
)
_TASK_TRIGGER_LOGON = 9
_PROTECTED_TASK_PREFIXES = ("\\microsoft\\",)
_PROTECTED_TASK_NAMES = ("okscript_",)

DEFAULT_LOGON_REGISTRY_TIMEOUT = 90.0
DEFAULT_LOGON_TASK_TIMEOUT = 45.0
POST_LOGIN_REGISTRY_HOLD = 45.0
POST_LOGIN_TASK_HOLD = 5.0


def _logon_guard_state_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "ok-script", "child_session", "startup_guard_state.json")


def _write_guard_state(path: str, registry: list[tuple[int, str, int | None]], tasks: list[str]) -> None:
    if not registry and not tasks:
        with suppress(OSError):
            os.remove(path)
        return
    payload = {
        "owner_pid": os.getpid(),
        "registry": [
            {"root": _ROOT_NAMES[root], "name": name, "previous": previous}
            for root, name, previous in registry
            if root in _ROOT_NAMES
        ],
        "tasks": list(tasks),
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
    except OSError as exc:
        logger.debug(f"could not persist logon guard state: {exc}")


def _restore_registry_entries(entries: list[tuple[int, str, int | None]]) -> None:
    for root, value_name, previous in entries:
        try:
            with winreg.OpenKey(root, _EXPLORER_POLICIES_KEY, 0, winreg.KEY_SET_VALUE) as key:
                if previous is None:
                    with suppress(FileNotFoundError):
                        winreg.DeleteValue(key, value_name)
                else:
                    winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, int(previous))
        except OSError:
            pass


def _run_with_task_scheduler[T](action: Callable[..., T]) -> T:
    import pythoncom
    import win32com.client

    co_initialized = False
    try:
        pythoncom.CoInitialize()
        co_initialized = True
    except pythoncom.com_error:
        pass

    def _invoke():
        service = win32com.client.Dispatch("Schedule.Service")
        service.Connect()
        return action(service)

    try:
        return _invoke()
    finally:
        if co_initialized:
            pythoncom.CoUninitialize()


def _should_guard_task_folder(folder_path: str) -> bool:
    normalized = (folder_path or "\\").lower()
    if normalized == "\\microsoft":
        return False
    return not normalized.startswith(_PROTECTED_TASK_PREFIXES)


def _pause_user_logon_tasks() -> list[str]:
    paused: list[str] = []

    def _collect_and_pause(service) -> list[str]:
        def walk(folder):
            if not _should_guard_task_folder(folder.Path):
                return
            for task in folder.GetTasks(0):
                try:
                    if not task.Enabled:
                        continue
                    task_name = str(task.Name or "").lower()
                    if any(task_name.startswith(prefix) for prefix in _PROTECTED_TASK_NAMES):
                        continue
                    triggers = task.Definition.Triggers
                    has_logon = any(
                        getattr(trigger, "Type", None) == _TASK_TRIGGER_LOGON and getattr(trigger, "Enabled", False)
                        for trigger in triggers
                    )
                    if not has_logon:
                        continue
                    task.Enabled = False
                    paused.append(str(task.Path))
                except Exception as exc:
                    logger.debug(f"skipping logon task guard for {getattr(task, 'Path', '?')}: {exc}")
            for sub in folder.GetFolders(0):
                walk(sub)

        walk(service.GetFolder("\\"))
        return paused

    try:
        return _run_with_task_scheduler(_collect_and_pause)
    except Exception as exc:
        logger.debug(f"could not pause user logon scheduled tasks: {exc}")
        return paused


def _resume_scheduled_tasks(task_paths: list[str]) -> None:
    if not task_paths:
        return

    def _resume(service) -> None:
        root = service.GetFolder("\\")
        for full_path in task_paths:
            try:
                folder_path, _, task_name = full_path.rpartition("\\")
                folder = root if not folder_path else service.GetFolder(folder_path)
                task = folder.GetTask(task_name)
                if not task.Enabled:
                    task.Enabled = True
            except Exception as exc:
                logger.warning(f"could not re-enable logon scheduled task {full_path}: {exc}")

    try:
        _run_with_task_scheduler(_resume)
    except Exception as exc:
        logger.warning(f"could not connect to Task Scheduler to restore tasks: {exc}")


def recover_stale_logon_guard(state_path: str | None = None) -> bool:
    """Restore any registry policies or logon tasks left guarded by a crashed previous process."""
    import psutil

    path = state_path or _logon_guard_state_path()
    if not os.path.exists(path):
        return False
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        with suppress(OSError):
            os.remove(path)
        return False
    owner_pid = state.get("owner_pid")
    if isinstance(owner_pid, int) and owner_pid != os.getpid() and psutil.pid_exists(owner_pid):
        return False

    reg_entries: list[tuple[int, str, int | None]] = []
    for item in state.get("registry") or ():
        root = _NAME_TO_ROOT.get(item.get("root"))
        name = item.get("name")
        if root is not None and isinstance(name, str):
            prev = item.get("previous")
            reg_entries.append((root, name, int(prev) if prev is not None else None))
    tasks = [str(p) for p in (state.get("tasks") or ()) if p]
    if tasks:
        _resume_scheduled_tasks(tasks)
    if reg_entries:
        _restore_registry_entries(reg_entries)
    with suppress(OSError):
        os.remove(path)
    logger.info(f"recovered stale child-session logon guard (registry={len(reg_entries)}, tasks={tasks})")
    return True


class ChildSessionLogonGuard:
    """Two-stage logon guard blocking Run/RunOnce and user AtLogon tasks during child-session sign-in.

    Unlike ok-script's default 15s guard (which expires before Windows Explorer's ~20s delayed
    startup finishes and does not cover Task Scheduler AtLogon tasks like Clash Verge), this
    guard stays active through ``on_login_complete()`` + post-login hold windows and persists
    crash-recovery state so interrupted runs restore cleanly on next start.
    """

    def __init__(
        self,
        timeout: float = DEFAULT_LOGON_REGISTRY_TIMEOUT,
        *,
        task_timeout: float = DEFAULT_LOGON_TASK_TIMEOUT,
        post_login_registry_hold: float = POST_LOGIN_REGISTRY_HOLD,
        post_login_task_hold: float = POST_LOGIN_TASK_HOLD,
        state_path: str | None = None,
    ):
        self._lock = Lock()
        self._state_path = state_path or _logon_guard_state_path()
        self._post_login_registry_hold = max(0.0, float(post_login_registry_hold))
        self._post_login_task_hold = max(0.0, float(post_login_task_hold))
        self._saved_registry: list[tuple[int, str, int | None]] = []
        self._paused_tasks: list[str] = []
        self._restoring = False
        self._restored = False
        self._reg_timer: Timer | None = None
        self._task_timer: Timer | None = None

        recover_stale_logon_guard(self._state_path)
        for root, value_name in _GUARD_REGISTRY_ENTRIES:
            self._apply_registry(root, value_name)
        self._paused_tasks = _pause_user_logon_tasks()
        _write_guard_state(self._state_path, self._saved_registry, self._paused_tasks)

        logger.info(
            f"child session logon guard enabled: registry={len(self._saved_registry)}, tasks={self._paused_tasks}"
        )
        atexit.register(self.restore)
        if task_timeout > 0 and self._paused_tasks:
            self._schedule_task_restore(task_timeout)
        if timeout > 0:
            self._schedule_registry_restore(timeout)

    def _apply_registry(self, root: int, value_name: str) -> None:
        try:
            with winreg.CreateKeyEx(
                root,
                _EXPLORER_POLICIES_KEY,
                0,
                winreg.KEY_READ | winreg.KEY_SET_VALUE,
            ) as key:
                try:
                    previous, _ = winreg.QueryValueEx(key, value_name)
                    prev_value: int | None = int(previous)
                except FileNotFoundError:
                    prev_value = None
                self._saved_registry.append((root, value_name, prev_value))
                winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, 1)
        except OSError:
            pass

    def _schedule_task_restore(self, delay: float) -> None:
        with self._lock:
            if self._restoring or self._restored or not self._paused_tasks:
                return
            if self._task_timer is not None:
                self._task_timer.cancel()
            timer = Timer(delay, self.restore_tasks)
            timer.daemon = True
            self._task_timer = timer
            timer.start()

    def _schedule_registry_restore(self, delay: float) -> None:
        with self._lock:
            if self._restoring or self._restored:
                return
            if self._reg_timer is not None:
                self._reg_timer.cancel()
            timer = Timer(delay, self.restore)
            timer.daemon = True
            self._reg_timer = timer
            timer.start()

    def on_login_complete(self) -> None:
        """Shorten scheduled-task hold right after Windows logon and keep Run guard through Explorer delay."""
        with self._lock:
            if self._restoring or self._restored:
                return
            has_tasks = bool(self._paused_tasks)
        logger.info(
            f"child session login complete: restoring tasks in {self._post_login_task_hold:.0f}s, "
            f"registry in {self._post_login_registry_hold:.0f}s"
        )
        if has_tasks:
            self._schedule_task_restore(self._post_login_task_hold)
        self._schedule_registry_restore(self._post_login_registry_hold)

    def restore_tasks(self) -> None:
        with self._lock:
            timer = self._task_timer
            self._task_timer = None
            tasks = list(self._paused_tasks)
            self._paused_tasks.clear()
        if timer is not None:
            timer.cancel()
        if not tasks:
            return
        _resume_scheduled_tasks(tasks)
        with self._lock:
            if not self._restoring and not self._restored:
                _write_guard_state(self._state_path, list(self._saved_registry), list(self._paused_tasks))
        logger.info(f"child session logon guard restored scheduled tasks: {tasks}")

    def restore(self) -> None:
        with self._lock:
            if self._restoring or self._restored:
                return
            self._restoring = True
            reg_timer = self._reg_timer
            task_timer = self._task_timer
            self._reg_timer = None
            self._task_timer = None
            saved_reg = list(self._saved_registry)
            paused_tasks = list(self._paused_tasks)
            self._saved_registry.clear()
            self._paused_tasks.clear()
        try:
            if reg_timer is not None:
                reg_timer.cancel()
            if task_timer is not None:
                task_timer.cancel()
            with suppress(Exception):
                atexit.unregister(self.restore)
            if paused_tasks:
                _resume_scheduled_tasks(paused_tasks)
                logger.info(f"child session logon guard restored scheduled tasks: {paused_tasks}")
            if saved_reg:
                _restore_registry_entries(saved_reg)
                logger.info(f"child session logon guard restored registry values ({len(saved_reg)})")
        finally:
            with self._lock:
                _write_guard_state(self._state_path, [], [])
                self._restored = True
