"""在游戏登录页选择并核对账号。切号互斥和配置绑定由调用方负责。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from src.data.feature_list import FeatureList
from src.image.frame_processes import make_hsv_isolator
from src.image.hsv_config import HSVRange

if TYPE_CHECKING:
    from src.core.base_game_task import BaseGameTask


def _account_pattern(username: str) -> re.Pattern[str]:
    """按完整账号名匹配，手机号也接受游戏显示的四位星号遮挡。"""
    pattern = re.escape(username)
    if re.fullmatch(r"1[0-9]{10}", username):
        pattern += rf"|{username[:3]}[*＊]{{4}}{username[-4:]}"
    return re.compile(rf"^\s*(?:{pattern})\s*$")


def login_account(task: BaseGameTask, username: str) -> bool:
    """每帧核对切号进度。只有列表和收起后的账号栏都唯一匹配，才允许登录。"""
    identity = _account_pattern(username)
    white = make_hsv_isolator(HSVRange.WHITE)
    prompted = logging_out = choosing = picked = submitted = False
    retry_at = 0.0
    for frame in task.loop(120, raise_if_time_out=False):
        if frame is None or task.is_loading_screen(frame):
            continue
        login = task.find_one(FeatureList.login_in, frame=frame)
        if submitted and not login and (task._has_login_out_button(frame) or task._map_hud(frame)):
            return True
        if task.active_time() < retry_at:
            continue
        # 下拉列表可能盖住登录按钮。先找当前帧的行，绝不复用上一次 OCR 的坐标。
        if choosing:
            rows = task.ocr(match=identity, box=task.box_of_screen(0.3702, 0.5390, 0.604, 0.7178), frame=frame)
            if len(rows) > 1:
                return False
            if rows:
                if submitted:
                    return False
                task.click_at_box(rows[0])
                picked = True
                retry_at = task.active_time() + 0.7
                continue
        if login:
            if picked:
                selected = task.ocr(match=identity, box=task.box_of_screen(0.399, 0.431, 0.605, 0.522), frame=frame)
                if len(selected) > 1:
                    return False
                if selected:
                    task.click_at_box(login)
                    submitted = True
                    retry_at = task.active_time() + 1.5
                    continue
            if not submitted and (switch := task.find_one(FeatureList.account_switch, frame=frame)):
                task.click_at_box(switch)
                choosing = True
                retry_at = task.active_time() + 0.7
            continue
        if choosing:
            continue
        if logging_out and (
            confirm := task.find_one(
                FeatureList.confirm_button_2, box=task.box_of_screen(0.5756, 0.6126, 0.5932, 0.6420), frame=frame
            )
        ):
            task.click_at_box(confirm)
            retry_at = task.active_time() + 1
        elif logout := task.find_one(FeatureList.login_out, mask_function=white, frame=frame):
            if not task.active_and_send_mouse_delta(0, 0, activate=True, only_activate=True):
                return False
            task.click_at_box(logout)
            logging_out = True
            retry_at = task.active_time() + 1
        elif not prompted and not logging_out:
            task.log_info(task.tr("请返回游戏登录页，等待切换账号。"), notify=True)
            prompted = True
    return False
