"""核心 Mixin 的静态类型宿主协议（仅 TYPE_CHECKING 使用，不参与运行时 MRO）。"""

from __future__ import annotations

import re
from collections.abc import Callable, Generator
from typing import TYPE_CHECKING, Literal, overload

if TYPE_CHECKING:
    import numpy as np
    from ok import BaseTask, Box

    from src.core.base_game_task import TaskConfigValue
    from src.core.detector import Detector, Hit
    from src.data.lang import LangAccessor
    from src.data.page import Page, PageAction
    from src.image.button_detector import ButtonThresholds
    from src.interaction.mouse import InputFocusError
    from src.interaction.screen_position import ScreenPosition

    type _HSVBounds = tuple[tuple[int, int, int], tuple[int, int, int]]
    type _ClickTarget = int | float | Box | list[Box] | Hit | str | None

    class TaskMixinBase(BaseTask):
        """供 BaseGameTask 的核心 Mixin 在类型检查时继承的宿主声明。"""

        config: dict[str, TaskConfigValue]
        default_config: dict[str, TaskConfigValue]
        default_config_group: dict[str, list[str]]
        box: ScreenPosition
        lang: LangAccessor
        once_sleep_time: float

        @property
        def safe_box(self) -> Box: ...
        def active_time(self) -> float: ...
        @overload
        def loop(
            self,
            time_out: float = 10.0,
            *,
            yield_frame: Literal[False],
            raise_if_time_out: bool | Exception | type[Exception] = True,
        ) -> Generator[None, None, None]: ...
        @overload
        def loop(
            self,
            time_out: float,
            yield_frame: Literal[False],
            raise_if_time_out: bool | Exception | type[Exception] = True,
        ) -> Generator[None, None, None]: ...
        @overload
        def loop(
            self,
            time_out: float = 10.0,
            yield_frame: bool = True,
            raise_if_time_out: bool | Exception | type[Exception] = True,
        ) -> Generator[np.ndarray | None, None, None]: ...
        def get_feature_by_resolution(self, base_name: str) -> str: ...
        def get_game_hwnd(self) -> int: ...
        def recover_input_focus(
            self, error: InputFocusError, recognize: Callable[[np.ndarray], bool], *, time_out: float | None = None
        ) -> None: ...
        def is_loading_screen(self, frame: np.ndarray | None = None) -> bool: ...
        def ui_page_appear(self, page: Page | str) -> bool: ...
        def _ui_page_appear_in_frame(self, page: Page | str, frame: np.ndarray) -> bool: ...
        def ui_goto(
            self,
            destination: Page | str,
            time_out: float = 30.0,
            interval: float | None = None,
            page_not_found_tolerance: float = 3.0,
            *,
            on_unknown: Callable[[TaskMixinBase, np.ndarray], PageAction | None] | None = None,
        ) -> bool: ...
        def ui_ensure(self, page: Page | str, time_out: float = 30.0) -> bool: ...
        def detect_with_scroll(
            self,
            detector: Detector,
            box: Box,
            scroll_count: int = -10,
            max_scrolls: int = 5,
            delay: float = 0.2,
            max_attempts: int = 3,
            raise_if_not_found: bool = True,
            *,
            visible: Callable[[np.ndarray], bool] | None = None,
        ) -> Hit | None: ...
        def click(
            self,
            x: _ClickTarget = -1,
            y: int | float = -1,
            move_back: bool = False,
            name: str | None = None,
            interval: float = -1,
            move: bool = True,
            down_time: float = 0.02,
            after_sleep: float = 0,
            key: str = "left",
            hcenter: bool = False,
            vcenter: bool = False,
        ) -> bool: ...
        def click_at(
            self,
            x: int = -1,
            y: int = -1,
            alt: bool = False,
            activate: bool = False,
            after_sleep: float = 0,
        ) -> None: ...
        def click_with_alt(
            self,
            x: int | float | Box | list[Box] = -1,
            y: int | float = -1,
            move_back: bool = False,
            name: str | None = None,
            interval: int = -1,
            move: bool = True,
            down_time: float = 0.01,
            after_sleep: float = 0,
            key: str = "left",
        ) -> None: ...
        def safe_back(
            self,
            match: str | re.Pattern[str] | list[str | re.Pattern[str]] | None = None,
            feature: str | list[str] | None = None,
            box: Box | str | None = None,
            time_out: float = 30,
            once_time_out: float = 2,
        ) -> bool: ...
        def find_button(
            self,
            box: Box,
            frame: np.ndarray | None = None,
            name: str | None = None,
            thresholds: ButtonThresholds | None = None,
            text_hsv: _HSVBounds | None = None,
            backdrop_hsv: _HSVBounds | None = None,
            require_backdrop: bool | None = None,
        ) -> Box | None: ...
else:
    TaskMixinBase = object
