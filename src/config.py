import os
from collections.abc import Callable
from typing import NotRequired, TypedDict

import numpy as np
from ok import ConfigOption, og
from ok.device.interaction import BaseInteraction
from ok.feature.Box import Box

from src.image.frame_processes import uid_rect
from src.interaction.child_session import (
    BASE_WINDOWS_LAUNCH_ARGUMENTS,
    child_session_launch_arguments,
    device_uses_child_session,
)
from src.interaction.game_interaction import GameInteraction
from src.patches.language_patch import install_language_patch
from src.patches.window_capture_patch import install_window_capture_patch

install_language_patch()
install_window_capture_patch()

version = "dev"


class GuiConfig(TypedDict):
    type: str


class WindowSizeConfig(TypedDict):
    width: int
    height: int
    min_width: int
    min_height: int


class OcrParamsConfig(TypedDict):
    use_openvino: bool
    use_npu: bool


class OcrBackendConfig(TypedDict):
    lib: str
    params: OcrParamsConfig


class ItemMapConfig(TypedDict):
    summary_json: str
    item_names_json: str


class WindowsConfig(TypedDict):
    exe: list[str]
    launch_arguments: NotRequired[str | Callable[[], str]]
    start_method: NotRequired[str]
    title: NotRequired[str]
    calculate_pc_exe_path: NotRequired[Callable[[str | None], str | None] | str]
    hwnd_class: str
    interaction: list[type[BaseInteraction]]
    capture_method: list[str]
    check_hdr: bool
    force_no_hdr: NotRequired[bool]


class ChildSessionConfig(TypedDict):
    resolution: tuple[int, int]


class SupportedResolutionConfig(TypedDict):
    ratio: str
    min_size: tuple[int, int]


class TemplateMatchingConfig(TypedDict):
    template_folder: str
    default_horizontal_variance: float
    default_vertical_variance: float
    default_threshold: float


class AppConfig(TypedDict):
    custom_tasks: bool
    plugin: bool
    debug: bool
    gui: GuiConfig
    window_size: WindowSizeConfig
    config_folder: str
    blur_area: Callable[[int, int], list[Box]]
    screenshot_processor: Callable[[np.ndarray], np.ndarray]
    gui_icon: str
    ocr: dict[str, OcrBackendConfig]
    item_map: ItemMapConfig
    windows: WindowsConfig
    child_session: NotRequired[ChildSessionConfig]
    start_timeout: int
    supported_resolution: SupportedResolutionConfig
    screenshots_folder: str
    gui_title: str
    template_matching: TemplateMatchingConfig
    version: str
    my_app: list[str]
    onetime_tasks: list[list[str]]
    custom_tabs: list[list[str]]
    trigger_tasks: list[list[str]]
    global_configs: NotRequired[list[ConfigOption]]
    yolo: NotRequired[dict[str, object]]


def blur_area(width: int, height: int) -> list[Box]:
    """Return the bottom-anchored UID region used for both overlay and screenshots."""
    x, y, w, h = uid_rect(width, height)
    return [Box(x, y, w, h)] if w > 0 and h > 0 else []


def _windows_launch_arguments() -> str:
    """Resolve Windows game launch arguments; use borderless resolution inside child sessions."""
    dm = getattr(og, "device_manager", None)
    if device_uses_child_session(dm):
        return child_session_launch_arguments(config, include_dx11=False)
    return BASE_WINDOWS_LAUNCH_ARGUMENTS


def make_bottom_left_black(frame: np.ndarray) -> np.ndarray:  # 可选. 某些游戏截图时遮挡UID使用
    """
    将图像左下角的一部分像素修改为黑色。

    参数:
        frame: 来自 OpenCV 的输入图像 (NumPy 数组)。

    返回:
        左下角被遮挡后的图像。如果发生错误（例如无效图像），则返回原始图像。
    """
    try:
        height, width = frame.shape[:2]
        for box in blur_area(width, height):
            frame[box.y : box.y + box.height, box.x : box.x + box.width] = 0

        return frame
    except Exception as e:
        print(f"Error processing frame: {e}")
        return frame


config: AppConfig = {
    "custom_tasks": True,
    "plugin": True,
    "debug": False,  # Optional, default: False
    "gui": {"type": "qt"},
    # The CLI supplies its own gui mapping and also reads this shared window size.
    "window_size": {"width": 1200, "height": 800, "min_width": 600, "min_height": 450},
    "config_folder": "configs",  # 最好不要修改
    "blur_area": blur_area,  # 实时 OLED 遮挡；在基础选项中独立开关。
    "screenshot_processor": make_bottom_left_black,  # 在截图的时候对frame进行修改, 可选
    "gui_icon": "icons/icon.png",  # 窗口图标, 最好不需要修改文件名
    "ocr": {
        "default": {
            "lib": "onnxocr",
            "params": {"use_openvino": True, "use_npu": True},
        },
    },
    "item_map": {
        # 物品地图数据的相对路径（如有）
        "summary_json": os.path.join("assets", "items", "map", "summary.json"),
        "item_names_json": os.path.join("assets", "items", "map", "item_names.json"),
    },
    "windows": {  # Windows游戏请填写此设置
        "exe": ["AzurPromilia.exe", "AzurPromiliaJP.exe"],  # 蓝色星原：旅谣 国服 / 日服
        "launch_arguments": _windows_launch_arguments,
        "start_method": "os.startfile",
        "hwnd_class": "UnityWndClass",  # 增加重名检查准确度
        # GUI 需要可迭代配置；设备管理器需要类对象，使用包装器同时满足两者。
        "interaction": [GameInteraction],
        "capture_method": ["WGC", "BitBlt_RenderFull"],
        "check_hdr": False,  # 当用户开启AutoHDR时候提示用户, 但不禁止使用
        "force_no_hdr": False,  # True=当用户开启AutoHDR时候禁止使用
    },
    "child_session": {
        "resolution": (1920, 1080),
    },
    "start_timeout": 60,  # default 60
    "supported_resolution": {
        "ratio": "16:9",  # 支持的游戏分辨率
        "min_size": (1920, 1080),  # 支持的最低游戏分辨率（1080P）
        # 'resize_to': [(2560, 1440), (1920, 1080), (1600, 900), (1280, 720)],  # 可选, 如果非16:9自动缩放为 resize_to
    },
    "screenshots_folder": "screenshots",  # 截图存放目录, 每次重新启动会清空目录
    "gui_title": "ok-ap",  # 窗口名
    "template_matching": {  # 可选, 如使用OpenCV的模板匹配
        "template_folder": "assets/templates",
        "default_horizontal_variance": 0.002,  # 未传 box 时，按原图标注位置向两侧扩展搜索范围
        "default_vertical_variance": 0.002,  # 默认y偏移
        "default_threshold": 0.8,  # 默认threshold
    },
    "version": version,  # 版本
    "my_app": ["src.globals", "Globals"],  # 可选. 全局单例对象, 可以存放加载的模型, 使用og.my_app调用
    "onetime_tasks": [  # 旧快捷方式和数字 CLI 依赖完整注册顺序（包括隐藏的调试项）。
        ["src.tasks.onetime.daily_task", "DailyTask"],
        ["src.tasks.onetime.home_daily_task", "HomeDailyTask"],
        ["src.tasks.onetime.home_hatch_task", "HomeHatchTask"],
        ["src.tasks.onetime.commission_daily_task", "CommissionDailyTask"],
        ["src.tasks.onetime.claim_daily_task", "ClaimDailyTask"],
        ["src.tasks.onetime.home_order_task", "HomeOrderTask"],
        ["src.tasks.onetime.home_inventory_task", "HomeReplenishTask"],  # -t 7 直接执行终端单轮制作
        ["src.tasks.onetime.seed_shop_task", "SeedShopTask"],
        ["src.tasks.onetime.run_route_task", "RunRouteTask"],
        ["src.tasks.onetime.run_patrol_task", "RunPatrolTask"],
        ["src.tasks.test.test_screenshot_task", "TestScreenshotTask"],
        ["src.tasks.test.test_interaction_task", "TestInteractionTask"],
        ["src.tasks.test.test_treasure_band_task", "TestTreasureBandTask"],
        ["src.tasks.test.test_ui_navigate_task", "TestUINavigateTask"],
        ["src.tasks.test.test_teleport_task", "TestTeleportTask"],
        ["src.tasks.onetime.home_hatch_task", "LegacyIncubateShortcut"],  # 仅保留旧 -t 16 的位置
        ["src.tasks.onetime.super_queue_task", "SuperQueueTask"],
        ["src.tasks.onetime.home_inventory_task", "HomeProductionTask"],
        ["src.tasks.onetime.home_inventory_task", "HomeInventoryTask"],
        ["src.tasks.onetime.chiyo_task", "ChiyoTask"],
    ],
    "custom_tabs": [
        ["src.gui.super_queue_tab", "SuperQueueTab"],
        ["src.gui.home_terminal_tab", "HomeTerminalTab"],
        ["src.gui.character_tab", "CharacterTab"],
        ["src.gui.combat_tab", "CombatTab"],
        ["src.gui.route_tab", "RouteTab"],
        ["src.gui.patrol_tab", "PatrolTab"],
        ["src.gui.workshop_tab", "WorkshopTab"],
        ["src.gui.account_config_tab", "AccountConfigTab"],
    ],
    "trigger_tasks": [  # 不断执行的触发式任务
        ["src.tasks.trigger.auto_flash_defense_task", "AutoFlashDefenseTask"],
        ["src.tasks.trigger.auto_combat_task", "AutoCombatTask"],
        ["src.tasks.trigger.skip_dialog_task", "SkipDialogTask"],
        ["src.tasks.trigger.star_link_assist_task", "StarLinkAssistTask"],
        ["src.tasks.trigger.auto_sprint_task", "AutoSprintTask"],
        ["src.tasks.trigger.auto_pickup_task", "AutoPickupTask"],
        ["src.tasks.trigger.auto_minigame_task", "AutoMinigameTask"],
    ],
}
