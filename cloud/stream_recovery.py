"""Refresh the existing official tab and wait for a playable stream on the task thread."""

from pathlib import Path

from ok.task.exceptions import TaskDisabledException
from playwright.async_api import Error as PlaywrightError

from src.data.page import page_login
from src.route.navigation import party_and_minimap_visible

PAGE = Path(__file__).with_name("recovery_page.js").read_text(encoding="utf-8")
LOGIN_WAIT = 300
ERROR_WAIT = 15
NO_FIELD_WAIT = 180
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


def _title_point(task, frame):
    if task.find_feature(page_login.check_feature, frame=frame, **page_login.check_kwargs):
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
        protected = phase in ("login", "queue", "outside", "navigating")
        if phase in ("login", "queue"):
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
            result = _page(session, "enter", phase)
            if result == "entering":
                task.logger.info(f"Cloud recovery: 已点击{PHASES[phase]}")
            last_enter = now
        elif target is not None and title_hits >= 2 and now - last_title >= 45:
            _check_task(task)
            if _page(session) == "play":
                device.click(*target, down_time=0.09)
                last_title = now
        task.executor.sleep(0.8)
    elapsed = round(task.active_time() - start)
    raise TimeoutError(
        f"云游戏恢复等待了 {elapsed} 秒，最后状态为{PHASES.get(previous, '等待官网')}，已请求刷新 {refreshes} 次"
    )
