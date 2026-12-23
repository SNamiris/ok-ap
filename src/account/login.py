"""逐帧返回登录页、选中唯一账号并确认进入游戏。切号互斥和配置绑定由调用方负责。"""

from __future__ import annotations

import re
from enum import IntEnum, auto
from typing import TYPE_CHECKING, NamedTuple

from ok import TaskDisabledException

from src.account.login_controls import records_panel_visible, toolbar_button
from src.account.session import window_handle
from src.account.store import read_account_snapshot
from src.data.feature_list import FeatureList
from src.data.page import page_claim_popup, page_login, page_menu, page_small_month_card
from src.image.combat_hud import battle_visible
from src.interaction.cloud_game import CloudInteraction

if TYPE_CHECKING:
    from src.core.base_game_task import BaseGameTask


class _Stage(IntEnum):
    START = auto()
    RETURN_TO_LOGIN = auto()
    SIGN_OUT = auto()
    OPEN_LIST = auto()
    SELECT = auto()
    SUBMIT = auto()
    ENTER = auto()


def _account_pattern(username: str) -> re.Pattern[str]:
    """完整匹配账号；同一掩码可能代表多个登记账号时只接受完整号码。"""
    pattern = re.escape(username)
    if re.fullmatch(r"1[0-9]{10}", username):
        masked = rf"{username[:3]}[*＊]{{4}}{username[-4:]}"
        collision = re.compile(rf"{username[:3]}(?:[0-9]{{4}}|[*＊]{{4}}){username[-4:]}")
        registry = read_account_snapshot()["account_registry"]
        if not any(
            entry["username"] != username and collision.fullmatch(entry["username"]) for entry in registry.values()
        ):
            pattern += "|" + masked
    return re.compile(rf"^\s*(?:{pattern})\s*$")


class _PauseState(NamedTuple):
    executor_start: float | None
    total: float
    task_start: float | None
    paused: bool


def _pause_state(task) -> _PauseState:
    return _PauseState(
        task.executor.pause_start,
        task._active_time_paused_total,
        task._task_pause_started_at,
        task.paused is True or task.executor.paused is True,
    )


def _confirmation(task, frame, stage, button):
    """按钮、提交来源和弹窗正文必须吻合。标题页的「是否确认要退出游戏」不在白名单内。"""
    if stage not in (_Stage.RETURN_TO_LOGIN, _Stage.SIGN_OUT):
        return None
    key = "return_to_login_prompt" if stage == _Stage.RETURN_TO_LOGIN else "sign_out_prompt"
    patterns = task.lang.login.matchers_for_all_locales(key)
    rows = task.ocr(box=task.box_of_screen(0.27, 0.425, 0.73, 0.55), frame=frame)
    text = "".join("".join((row.name or "").split()) for row in rows)
    if text and any(re.fullmatch(pattern, text) for pattern in patterns):
        return stage, button
    return None


def _selection(task, frame, stage, identity, login, switch):
    """每次重新定位行和登录按钮，提交流程中任何身份变化都使原核验失效。"""
    if stage >= _Stage.OPEN_LIST or not (login and switch):
        rows = task.ocr(match=identity, box=task.box_of_screen(0.3702, 0.5390, 0.604, 0.7178), frame=frame)
        if len(rows) > 1 or (rows and stage >= _Stage.SUBMIT):
            return False
        if rows:
            return _Stage.SELECT, rows[0]
    if not login or not switch:
        return None
    if stage == _Stage.ENTER:
        return False
    if stage >= _Stage.SELECT:
        selected = task.ocr(match=identity, box=task.box_of_screen(0.399, 0.431, 0.605, 0.522), frame=frame)
        if len(selected) != 1:
            return False
        return _Stage.SUBMIT, login
    return _Stage.OPEN_LIST, switch


def _next_input(task, frame, stage, identity):
    """None 表示保留现场等新帧，False 表示核验失败。"""
    if task.find_one(FeatureList.login_duplicate, frame=frame):
        return False
    band = task.box_of_screen(0.55, 0.518, 0.78, 0.65)
    for feature in (FeatureList.confirm_button_3, FeatureList.confirm_button_2):
        if confirm := task.find_one(feature, box=band, frame=frame, threshold=0.8):
            return _confirmation(task, frame, stage, confirm)
    # 登录记录面板后方仍可能有公告的「确认」按钮（screenshot_20260916_022346）。
    login = task.find_one(FeatureList.login_in, frame=frame)
    switch = task.find_one(FeatureList.account_switch, frame=frame) if login else None
    if records_panel_visible(frame):
        return _selection(task, frame, stage, identity, login, switch)
    if login or task._main_prompt_visible(frame):
        return None

    if task._ui_page_appear_in_frame(page_small_month_card, frame) or task._ui_page_appear_in_frame(
        page_claim_popup, frame
    ):
        return (_Stage.ENTER, task.safe_box) if stage >= _Stage.SUBMIT else None
    if _Stage.OPEN_LIST <= stage < _Stage.SUBMIT:
        return None
    if task._has_login_out_button(frame) or task._ui_page_appear_in_frame(page_login, frame):
        # 设置图标和退出箭头只作页面标志，输入目标必须在同一帧单独识别。
        if stage >= _Stage.SUBMIT:
            start = task.find_one(FeatureList.login_start_journey, frame=frame)
            return (_Stage.ENTER, start) if start else None
        button = toolbar_button(frame, menu=False)
        return (_Stage.SIGN_OUT, button) if button else None
    if stage >= _Stage.SUBMIT:
        return True if task._map_hud(frame) else None
    if stage == _Stage.SIGN_OUT:
        return None
    if task._ui_page_appear_in_frame(page_menu, frame):
        button = toolbar_button(frame, menu=True)
        return (_Stage.RETURN_TO_LOGIN, button) if button else None
    if stage == _Stage.START and task._map_hud(frame) and not battle_visible(frame):
        return _Stage.START, None
    return None


def login_account(task: BaseGameTask, username: str) -> bool:
    """每次输入均需新帧、原设备和有效任务，连续看到主界面后才交还控制权。"""
    username = username.strip()
    if not username:
        return False
    identity = _account_pattern(username)
    device = task.executor.interaction
    manager = task.executor.device_manager
    capture = task.executor.method
    window = window_handle(task.executor)

    def same_target():
        return (
            device is not None
            and task.executor.interaction is device
            and task.executor.device_manager is manager
            and task.executor.method is capture
            and window_handle(task.executor) == window
        )

    def check_enabled():
        task.executor.check_enabled()
        if task.executor.exit_event.is_set() is True:
            raise TaskDisabledException()

    stage = _Stage.START
    paused = _pause_state(task)
    retry_at = last_main = 0.0
    main_since = None
    for frame in task.loop(120, raise_if_time_out=False):
        now = task.active_time()
        if not same_target():
            return False
        current = _pause_state(task)
        if paused != current:
            if stage >= _Stage.SUBMIT:
                return False
            paused = current
            stage = _Stage.START
            if not current.paused:
                identity = _account_pattern(username)
            retry_at = 0.0
            continue
        if current.paused or frame is None or task.is_loading_screen(frame):
            main_since = None
            continue
        if now < retry_at and stage < _Stage.SUBMIT:
            continue
        result = _next_input(task, frame, stage, identity)
        if result is False:
            return False
        if result is True:
            if main_since is None or now - last_main >= task.LOGIN_MAIN_STABLE_SECONDS:
                main_since = now
            last_main = now
            if now - main_since >= task.LOGIN_MAIN_STABLE_SECONDS:
                check_enabled()
                return paused == _pause_state(task) and same_target()
            continue
        main_since = None
        if result is None or now < retry_at:
            continue
        next_stage, button = result
        check_enabled()
        if not same_target():
            return False
        if paused != _pause_state(task):
            continue
        verify = vars(task).get("_verify_login_target")
        if callable(verify):
            verify()
            check_enabled()
            if not same_target():
                return False
            if paused != _pause_state(task):
                continue
        foreground = button is not None and not isinstance(device, CloudInteraction)
        if foreground and not task.active_and_send_mouse_delta(0, 0, activate=True, only_activate=True):
            return False
        check_enabled()
        if not same_target():
            return False
        if paused != _pause_state(task):
            continue
        if next_stage == _Stage.START:
            task.send_key("esc")
        elif foreground:
            task.click_at_box(button, activate=False)
        else:
            task.click(button)
        stage = next_stage
        retry_at = task.active_time() + (1.5 if stage >= _Stage.SUBMIT else 0.7)
    return False
