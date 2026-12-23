"""覆写框架方法的 Mixin：在基类行为上叠加游戏级逻辑。"""

from __future__ import annotations

import cv2
from ok import Box
from ok.core.events import communicate
from ok.feature.FeatureSet import adjust_coordinates

from src.core.base_mixin._typing import TaskMixinBase
from src.interaction import mouse
from src.interaction.child_session import (
    GameChildSessionInteraction,
    is_child_session_interaction,
    is_child_session_window,
)
from src.interaction.cloud_game import CLOUD_SCROLL_CHUNK_TICKS, CloudInteraction
from src.interaction.key import release_held_input
from src.interaction.mouse import run_at_window_pos


def _scroll_chunks(count: int, step: int) -> list[int]:
    """将大额滚轮拆成不超过 step 格的小批，避免虚拟列表预加载缓冲被一次冲穿。"""
    if step <= 0 or abs(count) <= step:
        return [count]
    sign = 1 if count > 0 else -1
    remaining = abs(count)
    chunks: list[int] = []
    while remaining > 0:
        chunk = min(step, remaining)
        chunks.append(sign * chunk)
        remaining -= chunk
    return chunks


class FrameworkOverrideMixin(TaskMixinBase):
    """覆写 BaseTask 方法，处理分辨率映射和输入。"""

    scroll_cursor_delay = 0.5

    def find_feature(
        self,
        feature_name=None,
        horizontal_variance=0,
        vertical_variance=0,
        threshold=0,
        use_gray_scale=False,
        x=-1,
        y=-1,
        to_x=-1,
        to_y=-1,
        width=-1,
        height=-1,
        box=None,
        canny_lower=0,
        canny_higher=0,
        frame_processor=None,
        template=None,
        match_method=cv2.TM_CCOEFF_NORMED,
        screenshot=False,
        mask_function=None,
        frame=None,
        limit=0,
        target_height=0,
        feature=None,
    ):
        """按当前分辨率映射后执行特征识别。"""
        if feature is not None and feature_name is None:
            feature_name = feature
        if not feature_name:
            raise ValueError("必须提供 feature_name 或 feature 参数")
        if isinstance(feature_name, (list, tuple)):
            feature_name = [self.get_feature_by_resolution(name) for name in feature_name]
        else:
            feature_name = self.get_feature_by_resolution(feature_name)
        return super().find_feature(
            feature_name,
            horizontal_variance,
            vertical_variance,
            threshold,
            use_gray_scale,
            x,
            y,
            to_x,
            to_y,
            width,
            height,
            box,
            canny_lower,
            canny_higher,
            frame_processor,
            template,
            match_method,
            screenshot,
            mask_function,
            frame,
            limit,
            target_height,
        )

    def find_one(
        self,
        feature_name=None,
        horizontal_variance=0,
        vertical_variance=0,
        threshold=0,
        use_gray_scale=False,
        box=None,
        canny_lower=0,
        canny_higher=0,
        frame_processor=None,
        template=None,
        mask_function=None,
        frame=None,
        match_method=cv2.TM_CCOEFF_NORMED,
        screenshot=False,
        limit=1,
        target_height=0,
        x=-1,
        y=-1,
        to_x=-1,
        to_y=-1,
        width=-1,
        height=-1,
        feature=None,
    ):
        """按当前分辨率映射后执行单个特征识别。"""
        if feature is not None and feature_name is not None:
            raise ValueError("只能提供 feature 或 feature_name 中的一个参数，不能同时提供两者")
        if feature is None and feature_name is None:
            raise ValueError("必须提供 feature 或 feature_name 中的一个参数")
        if feature is not None and feature_name is None:
            feature_name = feature
        return super().find_one(
            feature_name,
            horizontal_variance,
            vertical_variance,
            threshold,
            use_gray_scale,
            box,
            canny_lower,
            canny_higher,
            frame_processor,
            template,
            mask_function,
            frame,
            match_method,
            screenshot,
            limit,
            target_height,
            x=x,
            y=y,
            to_x=to_x,
            to_y=to_y,
            width=width,
            height=height,
        )

    # ok-script 3.0.27 discards the interaction's False result. Keep the framework's
    # validation, debug overlays and scene resets, but let the next frame retry a refusal.
    def send_key(self, key, down_time=0.02, interval=-1, after_sleep=0):
        key = self.validate_key(key)
        self.executor.reset_scene()
        if not self.check_interval(interval):
            return False
        communicate.emit_draw_box("send_key", [Box(0, 0, 20, 20, name=f"send_key_{key}", confidence=-1)], "green")
        accepted = self.executor.interaction.send_key(key, down_time)
        if after_sleep > 0:
            self.sleep(after_sleep)
        return accepted is not False

    def send_key_down(self, key, after_sleep=0):
        key = self.validate_key(key)
        self.executor.reset_scene()
        interaction = self.executor.interaction
        if interaction.send_key_down(key) is False:
            return False
        if after_sleep > 0:
            try:
                self.sleep(after_sleep)
            except BaseException:
                release_held_input(interaction, key)
                raise
        return True

    def send_key_up(self, key, after_sleep=0):
        key = self.validate_key(key)
        self.executor.reset_scene()
        release_held_input(self.executor.interaction, key)
        if after_sleep > 0:
            self.sleep(after_sleep)
        return True

    def click(self, x=-1, y=-1, *args, **kwargs):
        """覆写 click，支持直接传入 Hit 对象与 None 空保护。"""
        if "box" in kwargs and hasattr(kwargs["box"], "box"):
            kwargs["box"] = kwargs["box"].box
        if x is None:
            if hasattr(self, "logger") and self.logger:
                self.logger.warning("click: target is None, skip click")
            return False
        if hasattr(x, "box"):
            x = x.box
        elif isinstance(x, list):
            x = [b.box if hasattr(b, "box") else b for b in x]
        if isinstance(x, (Box, list, str)) or "box" in kwargs or 0 < x < 1 or 0 < y < 1:
            return super().click(x, y, *args, **kwargs)
        return self._click_pixels(x, y, *args, **kwargs)

    def _click_pixels(
        self,
        x,
        y,
        move_back=False,
        name=None,
        interval=-1,
        move=True,
        down_time=0.02,
        after_sleep=0,
        key="left",
        hcenter=False,
        vcenter=False,
        *,
        keep_cursor=False,
    ):
        if not self.check_interval(interval):
            self.executor.reset_scene()
            return False
        marker = Box(max(0, x - 10), max(0, y - 10), 20, 20, name="click", confidence=-1)
        communicate.emit_draw_box(f"{key}_click", [marker], "green")
        try:
            extra = {"keep_cursor": True} if keep_cursor else {}
            interaction = self.executor.interaction
            if isinstance(interaction, GameChildSessionInteraction) and getattr(
                vars(self).get("queue_context"), "pending_review", ""
            ):
                extra["settlement"] = True
            accepted = interaction.click(
                x, y, move_back=move_back, name=name, move=move, down_time=down_time, key=key, **extra
            )
            if name:
                self.logger.info(f"{key}_click {name} {(x, y)} after_sleep {after_sleep}")
            if after_sleep > 0:
                self.sleep(after_sleep)
            return accepted is not False
        finally:
            self.executor.reset_scene()

    def click_relative(
        self,
        x,
        y,
        move_back=False,
        hcenter=False,
        vcenter=False,
        move=True,
        after_sleep=0,
        name=None,
        interval=-1,
        down_time=0.02,
        key="left",
        *,
        keep_cursor=False,
    ):
        if self.out_of_ratio():
            width = self.executor.device_manager.supported_ratio * self.height
            x, y, *_ = adjust_coordinates(
                x * width,
                y * self.height,
                0,
                0,
                self.screen_width,
                self.screen_height,
                width,
                self.height,
                hcenter=hcenter,
                vcenter=vcenter,
            )
        else:
            x, y = int(self.width * x), int(self.height * y)
        extra = {"keep_cursor": True} if keep_cursor else {}
        return self.click(
            x,
            y,
            move_back,
            name=name,
            move=move,
            down_time=down_time,
            after_sleep=after_sleep,
            interval=interval,
            key=key,
            **extra,
        )

    def click_box(self, box=None, *args, **kwargs):
        """覆写 click_box，支持直接传入 Hit 对象与 None 空保护。"""
        if box is None:
            if hasattr(self, "logger") and self.logger:
                self.logger.warning("click_box: box is None, skip click")
            return False
        if hasattr(box, "box"):
            box = box.box
        elif isinstance(box, list):
            box = [b.box if hasattr(b, "box") else b for b in box]
        return super().click_box(box, *args, **kwargs)

    def scroll(
        self,
        x: int | float,
        y: int | float,
        count: int,
        after_sleep: float = 0,
        *,
        step: int = 0,
        step_sleep: float = 0.0,
    ) -> None:
        """按屏幕绝对像素坐标（或 0~1 相对比例坐标）滚轮。

        ``step > 0`` 时按最多 ``step`` 格分批发送，批间等待 ``step_sleep`` 秒；
        本机模式下在同一次光标停靠内发完全部批次，避免反复移动光标。
        """
        if 0 < x < 1 or 0 < y < 1:
            return self.scroll_relative(x, y, count, after_sleep=after_sleep, step=step, step_sleep=step_sleep)
        px, py = int(x), int(y)
        interaction = getattr(getattr(self, "executor", None), "interaction", None)
        effective_step = int(step)
        if (
            isinstance(interaction, CloudInteraction)
            and effective_step <= 0
            and abs(int(count)) > CLOUD_SCROLL_CHUNK_TICKS
        ):
            effective_step = CLOUD_SCROLL_CHUNK_TICKS
        chunks = _scroll_chunks(int(count), effective_step)
        park_cursor = getattr(interaction, "park_cursor", None) if px >= 0 and py >= 0 else None
        if is_child_session_interaction(interaction) or is_child_session_window(getattr(self, "hwnd", None)):
            try:
                for idx, chunk in enumerate(chunks):
                    super().scroll(px, py, chunk)
                    if idx + 1 < len(chunks) and step_sleep > 0:
                        self.sleep(step_sleep)
            finally:
                if callable(park_cursor):
                    park_cursor()
        elif len(chunks) == 1 or mouse.window_input_handlers is not None:
            try:
                for idx, chunk in enumerate(chunks):
                    run_at_window_pos(
                        self.get_game_hwnd(), super().scroll, px, py, self.scroll_cursor_delay, px, py, chunk
                    )
                    if idx + 1 < len(chunks):
                        if step_sleep > 0:
                            self.sleep(step_sleep)
                        elif session := vars(self).get("queue_context"):
                            session.check()
            finally:
                if callable(park_cursor):
                    park_cursor()
        else:
            super_scroll = super().scroll

            def _send_chunks() -> None:
                for idx, chunk in enumerate(chunks):
                    super_scroll(px, py, chunk)
                    if idx + 1 < len(chunks) and step_sleep > 0:
                        self.sleep(step_sleep)

            run_at_window_pos(self.get_game_hwnd(), _send_chunks, px, py, self.scroll_cursor_delay)
        if after_sleep > 0:
            self.sleep(after_sleep)

    def scroll_relative(
        self,
        x: float,
        y: float,
        count: int,
        after_sleep: float = 0,
        *,
        step: int = 0,
        step_sleep: float = 0.0,
    ) -> None:
        """按屏幕相对坐标比例滚轮。"""
        self.scroll(
            int(self.width * x),
            int(self.height * y),
            count,
            after_sleep=after_sleep,
            step=step,
            step_sleep=step_sleep,
        )

    def info_set(self, key, value):
        if value is not None:
            value = str(value).replace("⭐", "")
        return super().info_set(key, value)
