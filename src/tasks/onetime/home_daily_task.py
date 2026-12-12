from __future__ import annotations

import cv2

from src.core.account_override_mixin import AccountOverrideMixin
from src.core.base_game_task import BaseGameTask
from src.core.detector.ocr_detector import OcrDetector
from src.core.detector.template_detector import TemplateDetector
from src.data.feature_list import FeatureList
from src.data.page import page_home, page_home_building_pot, page_home_restaurant, page_main
from src.icons import Icons
from src.image.button_detector import ButtonThresholds
from src.image.frame_processes import local_contrast_map
from src.tasks.daily.daily_feature import DailyFeature
from src.tasks.onetime.home_hatch_task import HomeHatchTask

# 一键添加是黄底圆形按钮，文案可分两行。灰色按钮不操作。
_ADD_ALL_BUTTON = ButtonThresholds.for_button(
    text_hsv=((0, 0, 0), (180, 255, 140)),
    backdrop_hsv=((15, 80, 190), (35, 255, 255)),
    center_x_range=(0.12, 0.88),
    center_y_range=(0.12, 0.88),
    min_band_aspect=0.65,
    min_backdrop_ratio=0.60,
    name="home_seed_add_all",
)


def _seed_counts_changed(before, after):
    # 数量栏白字和深色底之间的变化才计入，忽略半透明背景的亮度波动。
    return before.shape == after.shape and (cv2.absdiff(before, after) > 85).mean() > 0.001


class HomeDailyTask(BaseGameTask):
    """收菜后按设置依次添加种子、处理孵化桩。"""

    _ADD_SEEDS_CONFIG = "自动添加种子"
    _HATCH_STATION_CONFIG = "自动孵化桩"
    _HATCH_EGGS_CONFIG = "孵蛋"

    # ── 子任务参数（供 DailyFeature 接入日常时复用） ──
    # 账号覆盖存储挂的任务名；参数配置文件即 configs/<sub_task_config_name>.json，
    # 由框架加载进本实例的 self.config。
    sub_task_config_name = "HomeDailyTask"
    # 参数声明：{配置键: 默认值}。声明后：
    #   1. 本任务面板可编辑（_init_home_daily_config 注册）
    #   2. 被日常执行时经 _sub_task_cfg 读取（多账号覆盖 → 自身配置 → 默认值）
    #   3. 「账号配置」页可按账号覆盖（account_config_tab 收集声明了参数的子任务）
    sub_task_default_config: dict = {
        _ADD_SEEDS_CONFIG: False,
        _HATCH_STATION_CONFIG: True,
        _HATCH_EGGS_CONFIG: False,
    }
    # 与 sub_task_default_config 同键的说明文案
    sub_task_config_description: dict = {
        _ADD_SEEDS_CONFIG: "收菜后、处理孵化桩前，在耕作小屋的种子管理中点击「一键添加」。",
        _HATCH_STATION_CONFIG: "进入孵化桩并领取已孵化的奇波。",
        _HATCH_EGGS_CONFIG: "领取后孵化符合条件的奇波蛋。",
    }
    # 运行时由 DailyFeature 注入：宿主的账号覆盖查询 fn(config_name) -> dict。
    # 独立运行时为 None，参数直接读自身配置。
    _account_override_provider = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "家园每日"
        self.icon = Icons.Task
        self.description = "完成家园每日任务"
        # 注册子任务参数声明
        self._init_home_daily_config()

    def _init_home_daily_config(self):
        """注册家园每日参数和孵化桩子开关。"""
        self.default_config.update(self.sub_task_default_config)
        self.config_description.update(self.sub_task_config_description)
        self.config_type[self._HATCH_STATION_CONFIG] = {"sub_configs": {True: [self._HATCH_EGGS_CONFIG]}}

    def _sub_task_cfg(self, key, default=None):
        """子任务参数取值。业务代码读参数一律走本方法，不要直接 self.config。

        解析顺序：
        1. 多账号覆盖：由 DailyFeature 注入的宿主查询（内部已判断
           任务运行中、多账户独立配置开启、已设置当前账号），命中时
           以自身配置值为基准做类型校正；
        2. 自身配置（框架已加载 configs/<任务名>.json），缺键回落默认值。
        """
        declared_default = self.sub_task_default_config.get(key, default)
        provider = self._account_override_provider
        if provider is not None:
            try:
                overrides = provider(self.sub_task_config_name) or {}
            except Exception:
                overrides = {}
            if key in overrides:
                base = self.config.get(key, declared_default)
                return AccountOverrideMixin._coerce_override_value(base, overrides.get(key))
        return self.config.get(key, declared_default)

    def _find_levelup_popup(self, frame):
        """以经验条缎带的左折角识别升级弹窗，避开与收获页共用的变色徽章。"""
        name = self.get_feature_by_resolution(FeatureList.home_levelup_popup)
        templates = self.executor.feature_set
        feature = templates.get_feature_by_name(frame, name)
        if feature is None:
            return None
        return self.find_one(
            name,
            frame=frame,
            box=templates.get_box_by_name(frame, name).scale(1.5),
            template=local_contrast_map(feature.mat),
            frame_processor=local_contrast_map,
            threshold=0.70,
        )

    _CLAIM_FEATURES = (
        FeatureList.home_building_claim,
        FeatureList.home_ranch_claim,
    )

    def claim(self):
        if not self._find_levelup_popup(self.next_frame()):
            self.ui_ensure(page_home)

        claimed = set()
        pending_claim_since = None
        idle_since = None
        for frame in self.loop(10):
            if frame is None:
                idle_since = None
                continue

            if self._find_levelup_popup(frame):
                target = self.safe_box
                pending_claim_since = None
            elif target := self.find_one(FeatureList.home_claim_cross, frame=frame):
                pending_claim_since = None
            elif not self.find_one(FeatureList.home_kibo_manage, frame=frame):
                # 收获过场中可能还会出现升级弹窗，只在回到家园后计空闲时间。
                pending_claim_since = None
                idle_since = None
                continue
            else:
                now = self.active_time()
                if pending_claim_since is not None and now - pending_claim_since < 1:
                    if idle_since is None:
                        idle_since = now
                    continue
                pending_claim_since = None
                target = None
                for feature in self._CLAIM_FEATURES:
                    if feature in claimed:
                        continue
                    if target := self.find_one(feature, frame=frame):
                        claimed.add(feature)
                        pending_claim_since = now
                        break
                if not target:
                    if idle_since is None:
                        idle_since = now
                    elif now - idle_since >= 1:
                        return
                    continue

            self.click(target)
            self.sleep(0.1)
            idle_since = None

    def _seed_storage_visible(self, frame):
        # 仓库右下角的黑猫有上下浮动的动画。
        return (
            frame is not None
            and self.find_one(FeatureList.home_seed_storage, frame=frame, vertical_variance=0.012, threshold=0.85)
            is not None
        )

    def _seed_add_button(self, frame):
        if not self._seed_storage_visible(frame):
            return None
        box = self.executor.feature_set.get_box_by_name(frame, FeatureList.box_home_seed_add_all)
        return self.find_button(box, frame=frame, thresholds=_ADD_ALL_BUTTON)

    def _add_from_seed_bag(self):
        # 黄按钮在入场动画中就已可见。先等待背包卡片下方的数量栏稳定，再复核按钮。
        for frame in self.loop(4, raise_if_time_out=False):
            if self._seed_storage_visible(frame):
                break
        else:
            self.logger.warning("自动添加种子：未识别到种子仓库，跳过")
            return
        counts = self.box_of_screen(0.155, 0.933, 0.84, 0.951)
        if not self.wait_ui_stable(method="pixel", threshold=1.5, stable_time=0.6, refresh_interval=0.15, box=counts):
            self.logger.warning("自动添加种子：种子栏未稳定，跳过")
            return
        frame = self.next_frame()
        if not (button := self._seed_add_button(frame)):
            self.logger.info("自动添加种子：未找到可用的一键添加按钮，跳过")
            return
        before = counts.crop_frame(frame).copy()
        if not self.click(button, after_sleep=0.5):
            self.logger.warning("自动添加种子：未能点击一键添加")
            return

        # 仓库已满时按钮仍为黄色，数量没有变化也不重按。
        for frame in self.loop(2, raise_if_time_out=False):
            if not self._seed_storage_visible(frame):
                continue
            if _seed_counts_changed(before, counts.crop_frame(frame)):
                self.logger.info("自动添加种子：一键添加后背包种子数量已更新")
                return
            self.sleep(0.1)
        self.logger.info("自动添加种子：未检测到背包种子数量变化，仓库可能已满，不重复添加")

    def _return_from_farm(self):
        for frame in self.loop(10):
            if frame is None:
                continue
            if self._ui_page_appear_in_frame(page_home, frame):
                return
            if self._seed_storage_visible(frame) or self.find_one(
                FeatureList.home_seed_manage, frame=frame, threshold=0.85
            ):
                self.send_key("esc", after_sleep=0.8)

    def add_seeds(self):
        """从家园中枢直达耕作小屋，添加后回到中枢供孵化桩继续。"""
        self.ui_ensure(page_home)
        for feature in (FeatureList.home_farm_hut, FeatureList.home_seed_manage):
            if not self.wait_click_feature(
                feature, threshold=0.85, time_out=4, raise_if_not_found=False, after_sleep=0.5
            ):
                self.logger.warning(f"自动添加种子：未找到 {feature}，跳过")
                break
        else:
            self._add_from_seed_bag()
        self._return_from_farm()

    def make_food(self):
        self.ui_ensure(page_home_building_pot)
        self.wait_action_result(
            action=lambda: self.click(self.box_of_screen(0.3797, 0.1565, 0.3906, 0.1731)),
            expect=TemplateDetector(FeatureList.pot_category_all_activated),
            max_attempts=3,
        )
        food_hit = self.detect_with_scroll(
            TemplateDetector(
                FeatureList.food_little_bobo,
                box=self.box_of_screen(0.2865, 0.2176, 0.6188, 0.8667),
            ),
            self.box_of_screen(0.2865, 0.2176, 0.6188, 0.8667),
        )
        if not self.wait_action_result(
            action=lambda: self.click(food_hit),
            expect=OcrDetector(
                match=self.lang.home.little_bobo, box=self.box_of_screen(0.6797, 0.1852, 0.7786, 0.2241)
            ),
            max_attempts=3,
        ):
            self.log_warning("Failed to make food.")
            return

        self.click(self.box_of_screen(0.8792, 0.7639, 0.8896, 0.7806))
        self.sleep(0.1)
        self.click(self.box_of_screen(0.7849, 0.8167, 0.8380, 0.8519))

    def feed(self):
        self.ui_ensure(page_home_restaurant)
        for frame in self.loop(10):
            boxes = self.ocr(box=self.box_of_screen(0.4557, 0.2389, 0.5427, 0.2611), frame=frame)
            if not boxes or not (result := boxes[0].name):
                continue
            if result.count("/") != 1:
                continue

            result = result.split("/")
            current = int(result[0].strip())
            total = int(result[1].strip())

            if total - current < 100:
                return

            self.click(self.box_of_screen(0.8375, 0.8667, 0.8630, 0.9157))
            self.sleep(0.2)

    def run_home_daily(self, *, shared_visit=False):
        """家园每日完整流程，独立运行与被日常执行共用。"""
        # 收菜
        self.claim()

        if self._sub_task_cfg(self._ADD_SEEDS_CONFIG):
            self.add_seeds()

        if self._sub_task_cfg(self._HATCH_STATION_CONFIG):
            run_method = "run_with_egg_hatching" if self._sub_task_cfg(self._HATCH_EGGS_CONFIG) else "run"
            hatch = DailyFeature(self, HomeHatchTask, switch_key=self._HATCH_STATION_CONFIG, run_method=run_method)
            completed = hatch.run(shared_visit=True) if shared_visit else hatch.run()
            if completed is False:
                raise RuntimeError("未找到自动孵化任务")

        # 做饭
        # self.make_food()

        # 喂饭
        # self.feed()

        if not shared_visit:
            self.ui_ensure(page_main)

    def run(self, *, shared_visit=False):
        return self.run_home_daily(shared_visit=shared_visit)
