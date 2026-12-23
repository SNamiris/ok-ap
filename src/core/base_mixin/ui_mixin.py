from __future__ import annotations

from collections.abc import Callable

import numpy as np
from ok import Box, Logger, WaitFailedException

from src.core.base_mixin._typing import TaskMixinBase
from src.data.feature_list import FeatureList
from src.data.page import (
    Page,
    PageAction,
    PageNotFoundError,
    page_claim_popup,
    page_login,
    page_main,
    page_small_month_card,
)
from src.image.bond_level_up import bond_level_up_visible
from src.image.combat_hud import battle_visible, on_foot_attack_visible
from src.image.frame_processes import make_hsv_isolator, white_icon_intensity
from src.image.hsv_config import HSVRange
from src.image.loading_screen import loading_screen_visible
from src.image.route_navigation import minimap_heading, party_and_minimap_visible
from src.image.team_portraits import valid_frame

logger = Logger.get_logger(__name__)
_CHAR_BUTTON_MASK = make_hsv_isolator(HSVRange.WHITE, invert=False)


def main_button_match_options(templates, frame, name) -> dict | None:
    """启动校验和任务导航共用白色强度转换与原标注的搜索范围。"""
    if not valid_frame(frame):
        return None
    feature = templates.get_feature_by_name(frame, name)
    if feature is None:
        return None
    # 传入处理后的模板时框架默认搜索整屏，显式保留原标注位置和配置的搜索余量。
    height, width = frame.shape[:2]
    dx = max(1, round(width * templates.default_horizontal_variance))
    dy = max(1, round(height * templates.default_vertical_variance))
    return {
        "box": Box(feature.x - dx, feature.y - dy, feature.width + 2 * dx, feature.height + 2 * dy),
        "template": white_icon_intensity(feature.mat),
        "frame_processor": white_icon_intensity,
        "threshold": page_main.check_kwargs["threshold"],
    }


class UIMixin(TaskMixinBase):
    """UI 路由导航 Mixin，提供基于 Page 拓扑的状态检测与跳转能力。"""

    once_sleep_time = 1.5
    _logged_in = False
    _last_bond_click = -1.0
    # 登录加载结束和小月卡退场时，主界面都可能短暂出现。
    LOGIN_MAIN_STABLE_SECONDS = 1.5

    def is_loading_screen(self, frame=None) -> bool:
        """判断游戏是否处于加载界面，可传入已有帧。"""
        return loading_screen_visible(self.frame if frame is None else frame)

    def _main_button_visible(self, frame) -> bool:
        """对同分辨率的模板和画面做相同的白色强度转换，不修改共享模板。"""
        if frame is None:
            frame = self.frame
        name = self.get_feature_by_resolution(FeatureList.char_button)
        options = main_button_match_options(self.executor.feature_set, frame, name)
        return options is not None and self.find_one(name, frame=frame, **options) is not None

    def _ui_page_appear_in_frame(self, page: Page | str, frame=None) -> bool:
        target_page = Page.get(page)
        if target_page is page_main:
            return self._main_button_visible(frame)
        features = target_page.check_feature
        if features is None:
            return False
        check_kwargs = dict(target_page.check_kwargs)
        if target_page.relative_box is not None:
            # find_one 的 box 使用像素坐标，需按当前画面尺寸转换。
            check_kwargs["box"] = self.box_of_screen(*target_page.relative_box)
        if frame is not None:
            check_kwargs["frame"] = frame
        if isinstance(features, (list, tuple)):
            return any(self.find_one(feature, **check_kwargs) is not None for feature in features)
        return self.find_one(features, **check_kwargs) is not None

    def ui_page_appear(self, page: Page | str) -> bool:
        """检查当前帧是否匹配指定页面的特征。"""
        return self._ui_page_appear_in_frame(page)

    def _handle_bond_level_up(self, frame) -> bool:
        """本帧有牵绊提升遮挡时只点底部空白处，由调用方在新帧核验。"""
        if not bond_level_up_visible(frame):
            return False
        if 0 <= self.active_time() - self._last_bond_click < 0.5:
            self.sleep(0.05)
        else:
            logger.info("Dismissing bond level-up popup")
            self.click(self.safe_box)
            self._last_bond_click = self.active_time()
        return True

    def _ui_route_page(self, destination: Page, frame) -> Page | None:
        if destination is page_main:
            # An overlay can coexist with the world HUD during login.
            for overlay in (page_claim_popup, page_small_month_card):
                if overlay.parent is not None and self._ui_page_appear_in_frame(overlay, frame):
                    return overlay
        if self._ui_page_appear_in_frame(destination, frame):
            return destination
        for page in Page.iter_pages():
            if (
                page.parent is not None
                and page.check_feature is not None
                and self._ui_page_appear_in_frame(page, frame)
            ):
                return page
        # 其他页面均未命中时，才用同帧的小地图箭头与原有白色掩码匹配交叉确认。
        if destination is not page_main and page_main.parent is None:
            return None
        if not valid_frame(frame) or minimap_heading(frame) is None:
            return None
        button = self.find_one(FeatureList.char_button, frame=frame, threshold=0.75, mask_function=_CHAR_BUTTON_MASK)
        return page_main if button is not None else None

    def _main_prompt_visible(self, frame) -> bool:
        """确认勾不能说明弹窗用途，归位时也不能操作被它遮挡的下层页面。"""
        markers = [
            FeatureList.confirm_button,
            FeatureList.confirm_button_2,
            FeatureList.confirm_button_3,
            FeatureList.skip_confirm,
            FeatureList.login_duplicate,
        ]
        button = self.find_one(
            markers,
            frame=frame,
            vertical_variance=0.01,
            horizontal_variance=0.02,
        )
        return button is not None

    def _unknown_main_blocked(self, frame) -> bool:
        """黑屏、淡出、战斗和漏识别的大世界都不能累计试探返回的时间。"""
        return (
            np.ptp(frame[::8, ::8, :3], axis=(0, 1)).max() < 32
            or self.find_one([FeatureList.auto_combat_check, FeatureList.auto_combat_setting], frame=frame) is not None
            or battle_visible(frame)
            or on_foot_attack_visible(frame)
            or party_and_minimap_visible(frame)
        )

    def ui_goto(
        self,
        destination: Page | str,
        time_out: float = 30.0,
        interval: float | None = None,
        page_not_found_tolerance: float = 3.0,
        *,
        on_unknown: Callable[[TaskMixinBase, np.ndarray], PageAction | None] | None = None,
    ) -> bool:
        """通过 BFS 路由拓扑导航前往目标页面。

        Args:
            destination: 目标页面实例或页面名称。
            time_out: 最大导航超时时间（秒）。
            interval: 页面切换动作后的防抖等待时间（秒），默认为 1.5。
            page_not_found_tolerance: 连续无法识别当前所在页面的最大容忍时间（秒）。
                加载帧会重置此计时。归位时战斗、疑似大世界和未核实的确认框也会重置计时。
            on_unknown: 页面图未命中时，返回当前帧已核实的退出动作或 None。

        Returns:
            bool: 是否成功到达目标页面。

        Raises:
            WaitFailedException: 导航超时或目标页面未到达。
            PageNotFoundError: 连续未识别当前页面超过 page_not_found_tolerance 秒。
            KeyError: 目标页面未在 Page 注册表中。
        """
        dest_page = Page.get(destination)

        Page.init_connection(dest_page)
        if interval is None:
            interval = self.once_sleep_time

        logger.info(f"UI goto destination: {dest_page}")
        page_not_found_time = None
        deadline = self.active_time() + time_out
        next_input = 0.0
        settling_login = dest_page is page_main and not self._logged_in
        main_since = None
        last_main = 0.0
        try:
            for frame in self.loop(time_out, raise_if_time_out=False):
                # 检查任务退出信号与禁用状态
                if (
                    hasattr(self, "executor")
                    and getattr(self.executor, "exit_event", None)
                    and self.executor.exit_event.is_set()
                ):
                    logger.info("UI goto aborted: task exit event is set")
                    return False
                is_disabled = getattr(self, "is_task_disabled", None)
                if callable(is_disabled) and is_disabled():
                    logger.info("UI goto aborted: task is disabled")
                    return False

                if on_unknown is not None and self.active_time() >= deadline:
                    break
                if (
                    frame is None
                    or (on_unknown is not None and not valid_frame(frame))
                    or self.is_loading_screen(frame)
                ):
                    page_not_found_time = None
                    main_since = None
                    if frame is not None:
                        settling_login = True
                    self.sleep(0.1)
                    continue

                if dest_page is page_main and valid_frame(frame) and self._main_prompt_visible(frame):
                    page_not_found_time = None
                    main_since = None
                    self.sleep(0.1)
                    continue

                # 牵绊提升可覆盖任意页面，关闭后重新辨认下层页面。
                if self._handle_bond_level_up(frame):
                    page_not_found_time = None
                    main_since = None
                    continue
                current_page = self._ui_route_page(dest_page, frame)
                if current_page is not page_main:
                    main_since = None
                if current_page is None:
                    now = self.active_time()
                    if dest_page is page_main and (not valid_frame(frame) or self._unknown_main_blocked(frame)):
                        page_not_found_time = None
                    elif page_not_found_time is None:
                        page_not_found_time = now
                    else:
                        # 避开切页动画。节流期间仍须检查主界面、弹窗和战斗。
                        if on_unknown is not None and now >= max(next_input, page_not_found_time + 0.3):
                            action = on_unknown(self, frame)
                            if self.active_time() >= deadline:
                                break
                            if action is not None:
                                self._ui_execute_action(action)
                                page_not_found_time = None
                                next_input = self.active_time() + max(interval, 0.5)
                                continue
                        if now - page_not_found_time >= page_not_found_tolerance:
                            raise PageNotFoundError(frame=frame)
                    self.sleep(0.1)
                    continue

                page_not_found_time = None
                if settling_login and current_page is page_main:
                    now = self.active_time()
                    # 取帧中断可能跳过整段动画，间隔过长的两帧不能证明主界面持续可见。
                    if main_since is None or now - last_main >= self.LOGIN_MAIN_STABLE_SECONDS:
                        main_since = now
                    last_main = now
                    if now - main_since < self.LOGIN_MAIN_STABLE_SECONDS:
                        self.sleep(0.1)
                        continue
                    self._logged_in = True
                    settling_login = False
                if current_page is dest_page:
                    logger.info(f"Page arrived: {dest_page}")
                    return True

                if current_page is page_login:
                    from src.account.session import check_login_page

                    check_login_page(self)
                if current_page in (page_login, page_small_month_card):
                    self._logged_in = False
                    settling_login = True
                if on_unknown is not None:
                    if self.active_time() >= deadline:
                        break
                    if self.active_time() < next_input:
                        self.sleep(0.1)
                        continue
                next_page = current_page.parent
                if next_page is not None:
                    button = current_page.links.get(next_page)
                    logger.info(f"Page switch: {current_page} -> {next_page} via {button}")
                    self._ui_execute_action(button)
                    if on_unknown is not None:
                        next_input = self.active_time() + max(interval, 0.5)
                    elif interval > 0:
                        self.sleep(interval)

            # 超时检测
            logger.error(f"UI goto {dest_page} timed out after {time_out}s")
            raise WaitFailedException(f"UI goto {dest_page} timed out after {time_out}s")
        finally:
            Page.clear_connection()

    def _ui_execute_action(self, button: PageAction | None) -> None:
        """执行页面切换动作（以 task 为参数的回调或点击目标）。"""
        if callable(button):
            button(self)
        elif button is not None:
            self.click(button)

    def ui_ensure(self, page: Page | str, time_out: float = 30.0) -> bool:
        """确保当前处于指定页面；若不在则触发导航。

        Args:
            page: 目标页面实例或页面名称。
            time_out: 导航超时时间（秒）。

        Returns:
            bool: 是否成功处于目标页面。
        """
        if Page.get(page) is page_main:
            return self.ui_goto(page, time_out=time_out)
        frame = self.next_frame()
        if (
            frame is not None
            and not self.is_loading_screen(frame)
            and self._ui_page_appear_in_frame(page, frame)
            and not bond_level_up_visible(frame)
        ):
            return True
        return self.ui_goto(page, time_out=time_out)
