"""Refresh the existing official tab and wait for a playable stream on the task thread."""

import time
from pathlib import Path

from ok.task.exceptions import TaskDisabledException
from playwright.async_api import Error as PlaywrightError

from src.account.session import check_login_page
from src.data.page import page_login
from src.route.navigation import party_and_minimap_visible

PAGE = Path(__file__).with_name("recovery_page.js").read_text(encoding="utf-8")
LOGIN_WAIT = 300
ERROR_WAIT = 15
NO_FIELD_WAIT = 180
ENTER_RETRY_INTERVAL = 15.0
MAX_ENTER_ATTEMPTS = 3
LOGIN_NOTIFY_DELAY = 5.0
ENTER_STATUS_MESSAGES = {
    "queue": "正在官网排队，请稍候",
    "start": "正在点击开始游戏",
    "resume": "正在点击继续游戏",
    "play": "正在等待云游戏画面",
    "lobby": "正在加载云游戏大厅",
    "ended": "检测到游戏退出，准备重试",
    "error": "初始化或网络失败，准备重试",
    "outside": "正在等待返回官网",
    "navigating": "正在切换页面",
}
ENTER_ERROR_MESSAGES = {
    "manual": "自动开启新串流已关闭，请在云游戏窗口手动点击「开始游戏」后重试。",
    "login": "请在云游戏窗口完成登录后重新启动。",
    "error": "云游戏初始化或网络失败，请检查云游戏窗口后重试。",
    "ended": "云游戏已退出，请检查云游戏窗口后重试。",
    "lobby": "云游戏停留在大厅未就绪，请检查云游戏窗口。",
    "outside": "云游戏页面已离开官网，请检查云游戏窗口。",
    "navigating": "云游戏页面长时间未完成加载，请检查云游戏窗口。",
}
PHASES = {
    "play": "游戏加载",
    "lobby": "大厅加载",
    "login": "等待官网登录",
    "queue": "官网排队",
    "error": "初始化或网络失败",
    "resume": "继续游戏",
    "start": "开始游戏",
    "outside": "等待返回官网",
    "navigating": "页面切换",
    "ended": "游戏退出",
}


class CloudStreamInterrupted(ConnectionError):
    """The game document is no longer serving the active route."""


def _page(session, action="read", phase=None):
    try:
        return session._run(session.page.evaluate(PAGE, {"action": action, "phase": phase})) or "navigating"
    except (TimeoutError, PlaywrightError) as exc:
        # Reload and redirects can destroy the evaluation context before returning.
        if not session.connected():
            raise ConnectionError("云游戏窗口已关闭") from exc
        return "navigating"


def _check_task(task):
    task.executor.check_enabled()
    if not task._can_drive():
        if (
            getattr(task, "_repeat_queue", False)
            and not task.executor.exit_event.is_set()
            and not (task._control and task._control.cancel.is_set())
        ):
            raise ConnectionError("等待云游戏窗口重新就绪")
        raise TaskDisabledException()


def _auto_start_allowed(device_manager):
    # Only an explicit boolean in the active launcher's settings grants permission.
    return getattr(device_manager, "cloud_auto_start", False) is True


def _title_point(task, frame):
    if task._ui_page_appear_in_frame(page_login, frame):
        # Center of the title button used by the native page_login -> page_main transition.
        height, width = frame.shape[:2]
        return round(0.5015 * width), round(0.8921 * height)
    return None


def recover_stream(task, *, allow_start=False, title_point=_title_point):
    device = task.executor.interaction
    capture = device.capture
    session = capture.session
    start = task.active_time()
    deadline = start + LOGIN_WAIT
    refreshes = 0
    initial = True
    previous = None
    since = start
    field_hits = title_hits = 0
    last_enter = last_title = float("-inf")
    for _ in task.loop(time_out=2 * LOGIN_WAIT, yield_frame=False, raise_if_time_out=False):
        _check_task(task)
        if not session.connected():
            raise ConnectionError("云游戏窗口已关闭")
        now = task.active_time()
        if now >= deadline:
            break
        phase = _page(session)
        if phase != previous:
            task.logger.info(f"Cloud recovery: {PHASES[phase]} ({now - start:.0f}s)")
            if phase == "start" and allow_start and not _auto_start_allowed(task.executor.device_manager):
                task.log_warning(task.tr(ENTER_ERROR_MESSAGES["manual"]), notify=True)
            previous, since = phase, now
        field = False
        target = None
        if phase == "play":
            frame = capture.get_frame()
            if frame is not None:
                task._inspect_frame(frame)  # A shiny or cancellation takes priority over a refresh.
                field = party_and_minimap_visible(frame)
                if not field:
                    target = title_point(task, frame)
        field_hits = field_hits + 1 if field else 0
        title_hits = title_hits + 1 if target else 0
        protected = phase in ("login", "queue", "outside", "navigating", "start", "resume")
        if phase in ("login", "queue", "start", "resume"):
            initial = False  # The official service is already restoring the session.
        if field_hits >= 2:
            task.logger.info(f"Cloud recovery: 已连续确认野外画面 ({now - start:.0f}s)")
            return
        retry_due = (phase in ("error", "ended") and now - since >= ERROR_WAIT) or (
            phase in ("play", "lobby") and not field and not target and now - since >= NO_FIELD_WAIT
        )
        if retry_due and refreshes >= 2 and phase in ("error", "ended") and getattr(task, "_repeat_queue", False):
            break  # Retry with backoff. A confirmed error screen will not finish loading.
        if not protected and (initial or (refreshes < 2 and retry_due)):
            _check_task(task)
            released = session.call("release")
            if not released and phase not in ("ended", "error"):
                raise ConnectionError("尚未确认所有云游戏按键已释放")
            _check_task(task)
            result = _page(session, "lobby", phase) if refreshes and phase in ("ended", "error") else None
            if result != "navigating":
                result = _page(session, "reload", phase)
            if result in ("reloading", "navigating"):
                refreshes += 1
                initial = False
                deadline = min(start + 2 * LOGIN_WAIT, task.active_time() + LOGIN_WAIT)
                since = task.active_time()
                field_hits = title_hits = 0
                last_enter = last_title = float("-inf")
                task.logger.info(f"Cloud recovery: 已请求刷新官网页面 ({refreshes}/2)，等待登录和串流就绪")
        elif (phase == "resume" or (phase == "start" and allow_start)) and now - last_enter >= 40:
            _check_task(task)
            if phase == "start" and not _auto_start_allowed(task.executor.device_manager):
                task.executor.sleep(0.8)
                continue
            result = _page(session, "enter", phase)
            if result == "entering":
                task.logger.info(f"Cloud recovery: 已点击{PHASES[phase]}")
            last_enter = now
        elif target is not None and title_hits >= 2 and now - last_title >= 45:
            _check_task(task)
            if _page(session) == "play":
                check_login_page(task)
                device.click(*target, down_time=0.09)
                last_title = now
        task.executor.sleep(0.8)
    elapsed = round(task.active_time() - start)
    raise TimeoutError(
        f"云游戏恢复等待了 {elapsed} 秒，最后状态为{PHASES.get(previous, '等待官网')}，已请求刷新 {refreshes} 次"
    )


def enter_cloud_stream(
    session,
    capture,
    *,
    exit_event,
    device_manager=None,
    is_cancelled=None,
    on_status=None,
    wait=None,
    clock=time.monotonic,
    frame_wait=0.5,
    poll_interval=0.8,
    enter_retry_interval=ENTER_RETRY_INTERVAL,
    max_enter_attempts=MAX_ENTER_ATTEMPTS,
    login_notify_delay=LOGIN_NOTIFY_DELAY,
) -> tuple[bool, bool, str | None]:
    """Advance the official cloud tab from the lobby until the first WebRTC frame arrives.

    Returns ``(ready, entered_from_lobby, error_message)``. When cancelled or exiting,
    returns ``(False, entered_from_lobby, None)``.
    """
    cancelled = is_cancelled or (lambda: False)
    pause = wait or exit_event.wait
    entered_from_lobby = False

    def aborted():
        return exit_event.is_set() or cancelled()

    if aborted():
        return False, False, None
    if not session.connected():
        return False, False, "云游戏窗口已关闭，请重试。"
    # Already inside a live WebRTC stream: do not touch the page or trigger startup login.
    if capture.get_frame(busy_wait=frame_wait) is not None:
        return not aborted(), False, None

    previous = None
    since = clock()
    refreshes = 0
    enter_attempts = 0
    entered_clicked = False
    last_enter = float("-inf")

    def notify(phase):
        if on_status is not None:
            on_status(phase, ENTER_STATUS_MESSAGES.get(phase, PHASES.get(phase, phase)))

    while True:
        if aborted():
            return False, entered_from_lobby, None
        if not session.connected():
            return False, entered_from_lobby, "云游戏窗口已关闭，请重试。"

        now = clock()
        try:
            phase = _page(session)
        except ConnectionError:
            return False, entered_from_lobby, "云游戏窗口已关闭，请重试。"

        if aborted():
            return False, entered_from_lobby, None
        if phase == "start" and not _auto_start_allowed(device_manager):
            return False, True, ENTER_ERROR_MESSAGES["manual"]
        if phase != "play":
            entered_from_lobby = True
        if phase != previous:
            clicked_before_login = entered_clicked
            previous, since = phase, now
            if phase in ("login", "queue", "play"):
                # A redirect to /play without a decoded frame is still the same launch attempt.
                entered_clicked = False
            if phase == "login":
                # Clicking Start/Resume bounced to a login dialog: return immediately so
                # the player can sign in in the open cloud window and start again.
                # Otherwise wait briefly so an already-signed-in lobby can finish restoring its session.
                if clicked_before_login or login_notify_delay <= 0:
                    return False, entered_from_lobby, ENTER_ERROR_MESSAGES["login"]
            else:
                notify(phase)

        if phase == "login":
            if now - since >= login_notify_delay:
                return False, entered_from_lobby, ENTER_ERROR_MESSAGES["login"]
        elif phase == "play":
            if capture.get_frame(busy_wait=frame_wait) is not None:
                return not aborted(), entered_from_lobby, None
            if now - since >= NO_FIELD_WAIT:
                return False, entered_from_lobby, "等待云游戏画面超时，请检查云游戏窗口。"
        elif phase in ("resume", "start"):
            if now - last_enter >= enter_retry_interval:
                if enter_attempts >= max_enter_attempts:
                    return False, entered_from_lobby, "未能进入云游戏，请在云游戏窗口手动点击开始游戏。"
                if aborted():
                    return False, entered_from_lobby, None
                if not session.connected():
                    return False, entered_from_lobby, "云游戏窗口已关闭，请重试。"
                if phase == "start" and not _auto_start_allowed(device_manager):
                    return False, True, ENTER_ERROR_MESSAGES["manual"]
                try:
                    result = _page(session, "enter", phase)
                except ConnectionError:
                    return False, entered_from_lobby, "云游戏窗口已关闭，请重试。"
                last_enter = now
                enter_attempts += 1
                if result == "entering":
                    entered_from_lobby = True
                    entered_clicked = True
        elif phase in ("error", "ended"):
            if now - since >= ERROR_WAIT:
                if refreshes >= 2:
                    return False, entered_from_lobby, ENTER_ERROR_MESSAGES[phase]
                if aborted():
                    return False, entered_from_lobby, None
                if not session.connected():
                    return False, entered_from_lobby, "云游戏窗口已关闭，请重试。"
                try:
                    result = _page(session, "lobby", phase) if refreshes else None
                    if result != "navigating":
                        result = _page(session, "reload", phase)
                except ConnectionError:
                    return False, entered_from_lobby, "云游戏窗口已关闭，请重试。"
                if result in ("reloading", "navigating"):
                    refreshes += 1
                    since = now
                    entered_clicked = False
                    if on_status is not None:
                        on_status("navigating", ENTER_STATUS_MESSAGES["navigating"])
        elif phase in ("lobby", "outside", "navigating") and now - since >= NO_FIELD_WAIT:
            if phase == "lobby" and refreshes < 1:
                if aborted():
                    return False, entered_from_lobby, None
                if not session.connected():
                    return False, entered_from_lobby, "云游戏窗口已关闭，请重试。"
                try:
                    result = _page(session, "reload", phase)
                except ConnectionError:
                    return False, entered_from_lobby, "云游戏窗口已关闭，请重试。"
                if result == "reloading":
                    refreshes += 1
                    since = now
                    entered_clicked = False
                    if on_status is not None:
                        on_status("navigating", ENTER_STATUS_MESSAGES["navigating"])
                    pause(poll_interval)
                    continue
                if result != phase:
                    pause(poll_interval)
                    continue
            return False, entered_from_lobby, ENTER_ERROR_MESSAGES[phase]

        pause(poll_interval)
