from __future__ import annotations

from src.core.account_override_mixin import AccountOverrideMixin
from src.core.base_game_task import BaseGameTask
from src.core.base_mixin.map_mixin import MapUnavailableError
from src.core.detector.ocr_detector import OcrDetector
from src.core.detector.template_detector import TemplateDetector
from src.data.feature_list import FeatureList
from src.data.page import page_home, page_home_building_pot, page_home_restaurant, page_main
from src.icons import Icons
from src.image.frame_processes import local_contrast_map
from src.tasks.daily.daily_feature import DailyFeature
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_seed_shop import purchase_seed_cart


class HomeDailyTask(BaseGameTask):
    """收菜，以及可选的孵化桩处理和种子采购。"""

    _HATCH_STATION_CONFIG = "自动孵化桩"
    _HATCH_EGGS_CONFIG = "孵蛋"
    _SEED_SHOP_CONFIG = "前往家园种子商店"
    _SEED_SHOP_SIGN = (0.27, 0.30, 0.91, 0.55)
    _SEED_SHOP_INTERACT = (0.615, 0.502, 0.77, 0.55)
    _SEED_SHOP_TITLE = (0.169, 0.129, 0.30, 0.20)
    _SEED_SHOP_PRODUCTS = (0.046, 0.234, 0.417, 0.286)

    # ── 子任务参数（供 DailyFeature 接入日常时复用） ──
    # 账号覆盖存储挂的任务名；参数配置文件即 configs/<sub_task_config_name>.json，
    # 由框架加载进本实例的 self.config。
    sub_task_config_name = "HomeDailyTask"
    # 参数声明：{配置键: 默认值}。声明后：
    #   1. 本任务面板可编辑（_init_home_daily_config 注册）
    #   2. 被日常执行时经 _sub_task_cfg 读取（多账号覆盖 → 自身配置 → 默认值）
    #   3. 「账号配置」页可按账号覆盖（account_config_tab 收集声明了参数的子任务）
    sub_task_default_config: dict = {
        _HATCH_STATION_CONFIG: True,
        _HATCH_EGGS_CONFIG: False,
        _SEED_SHOP_CONFIG: False,
    }
    # 与 sub_task_default_config 同键的说明文案
    sub_task_config_description: dict = {
        _HATCH_STATION_CONFIG: "进入孵化桩并领取已孵化的奇波。",
        _HATCH_EGGS_CONFIG: "领取后孵化符合条件的奇波蛋。",
        _SEED_SHOP_CONFIG: "按 H 前往家园，购买全部可购种子，确认售罄后留存截图。",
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
        """注册任务参数和孵化桩子开关。"""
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

    def _seed_shop_labels(self, frame, key, region):
        return self.ocr(*region, frame=frame, match=self.lang.home.matchers_for_all_locales(key))

    def _approach_seed_shop(self) -> bool:
        # The home arrival faces the road. Walk up it briefly, then steer toward the NPC's nameplate.
        forward_steps = 0
        movement_steps = 0
        prompt_since = None
        for frame in self.loop(9, raise_if_time_out=False):
            if frame is None or not self._map_hud(frame):
                prompt_since = None
                continue
            if self._seed_shop_labels(frame, "seed_shop", self._SEED_SHOP_INTERACT):
                now = self.active_time()
                if prompt_since is None:
                    prompt_since = now
                elif now - prompt_since >= 0.2:
                    return True
                continue

            prompt_since = None
            if movement_steps >= 10 or not self._map_text(frame, "leave_home", self._HOME_HUD_HINT):
                continue
            signs = self._seed_shop_labels(frame, "seed_shop", self._SEED_SHOP_SIGN)
            if len(signs) != 1:
                continue
            x, y = signs[0].center()
            height, width = frame.shape[:2]
            if forward_steps < 2 and y / height < 0.43:
                key, duration = "w", 0.35
                forward_steps += 1
            elif x / width > 0.55:
                key, duration = "d", 0.24
            elif x / width < 0.45:
                key, duration = "a", 0.24
            else:
                key, duration = "w", 0.24
            self.send_key(key, down_time=duration, after_sleep=0.12)
            movement_steps += 1
        return False

    def _open_seed_shop(self) -> bool:
        try:
            self._enter_home_scene(reset_spawn=True)
        except MapUnavailableError as exc:
            self.log_warning(str(exc))
            return False
        return self._interact_seed_shop()

    def _interact_seed_shop(self) -> bool:
        if not self._approach_seed_shop():
            self.log_warning("未找到栗栗花小铺的交互选项")
            return False

        # The recording shows the shop action in the first row, above the separate talk action.
        self.send_key("f", down_time=0.08)
        for frame in self.loop(8, raise_if_time_out=False):
            if (
                frame is not None
                and self._seed_shop_labels(frame, "seed_shop", self._SEED_SHOP_TITLE)
                and len(self._seed_shop_labels(frame, "seed_product", self._SEED_SHOP_PRODUCTS)) >= 2
            ):
                return True
        self.log_warning("未确认栗栗花小铺的种子商品列表")
        return False

    def _close_seed_shop(self) -> bool:
        for frame in self.loop(3, raise_if_time_out=False):
            if frame is None:
                continue
            if self._map_hud(frame):
                return True
            if self._seed_shop_labels(frame, "seed_shop", self._SEED_SHOP_TITLE):
                self.send_key("esc", down_time=0.08, after_sleep=0.45)
        return False

    def _reopen_seed_shop(self) -> bool:
        return self._close_seed_shop() and self._interact_seed_shop()

    def _buy_home_seeds(self) -> bool:
        evidence = purchase_seed_cart(self, reopen_shop=self._reopen_seed_shop) if self._open_seed_shop() else []
        for page, frame in enumerate(evidence, 1):
            self.screenshot(f"home_seed_sold_out_{page}", frame=frame)
        if evidence:
            self.log_info(self.tr("种子已全部售罄"))

        self._close_seed_shop()
        return bool(evidence)

    def run_home_daily(self):
        """家园每日完整流程，独立运行与被日常执行共用。"""
        # 收菜
        self.claim()

        if self._sub_task_cfg(self._HATCH_STATION_CONFIG):
            run_method = "run_with_egg_hatching" if self._sub_task_cfg(self._HATCH_EGGS_CONFIG) else "run"
            hatch = DailyFeature(self, HomeHatchTask, switch_key=self._HATCH_STATION_CONFIG, run_method=run_method)
            if hatch.run() is False:
                raise RuntimeError("未找到自动孵化任务")

        # 做饭
        # self.make_food()

        # 喂饭
        # self.feed()

        self.ui_ensure(page_main)
        if self._sub_task_cfg(self._SEED_SHOP_CONFIG):
            bought = self._buy_home_seeds()
            self.ui_ensure(page_main)
            return bought

    def run(self):
        return self.run_home_daily()
