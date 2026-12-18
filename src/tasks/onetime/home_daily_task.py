from __future__ import annotations

from ok import TaskDisabledException, WaitFailedException

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.page import page_home, page_main
from src.home.harvest import claim_home
from src.home.terminal import terminal_store
from src.icons import Icons
from src.image.seed_shop import storage_state
from src.super_queue.scheduler import Done
from src.tasks.daily.daily_feature import DailyFeature
from src.tasks.home_production.conflicts import pending_conflicts
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_incubate_task import HomeIncubateTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.queue_members import run_as_preset


class HomeDailyTask(BaseGameTask):
    """本地流程先加种再处理孵化桩。上游购种配置保留购买后加种的顺序。"""

    uses_home = True

    # ── 子任务参数（供 DailyFeature 接入日常时复用） ──
    # 账号覆盖存储挂的任务名；参数配置文件即 configs/<sub_task_config_name>.json，
    # 由框架加载进本实例的 self.config。
    sub_task_config_name = "HomeDailyTask"
    # 参数声明：{配置键: 默认值}。声明后：
    #   1. 本任务面板可编辑（_init_home_daily_config 注册）
    #   2. 被日常执行时经 _sub_task_cfg 读取（多账号覆盖 → 自身配置 → 默认值）
    #   3. 「账号配置」页可按账号覆盖（account_config_tab 收集声明了参数的子任务）
    sub_task_default_config: dict = {
        "自动孵化桩": True,
        "孵蛋": False,
        "自动孵蛋": False,
        "自动买种子": False,
        "自动添加种子": False,
    }
    # 与 sub_task_default_config 同键的说明文案
    sub_task_config_description: dict = {
        "自动孵化桩": "进入孵化桩并领取已孵化的奇波。",
        "孵蛋": "领取后孵化符合条件的奇波蛋。",
        "自动孵蛋": "领取奇波后消耗星结卡孵蛋。是否孵化带特殊标志的蛋可在「自动孵蛋」任务中设置。",
        "自动买种子": "在「自动买种子」任务中勾选种子。每种买到当日上限，未勾选时跳过。",
        "自动添加种子": "进入耕作小屋，在种子仓库点击一键添加。",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "家园每日"
        self.icon = Icons.Task
        self.description = "完成家园每日任务"
        # 注册子任务参数声明
        self._init_home_daily_config()

    def _init_home_daily_config(self):
        """把参数声明注册进本任务的 default_config / config_description。"""
        self.default_config.update(self.sub_task_default_config)
        self.config_description.update(self.sub_task_config_description)
        self.config_type["自动孵化桩"] = {"sub_configs": {True: ["孵蛋", "自动孵蛋"]}}

    def claim(self):
        ctx = vars(self).get("queue_context")
        store = ctx.host.home_store if ctx else terminal_store
        state = store.read()
        account = self.current_account_id
        # An exclusive multi-account daily has a verified login scope but
        # must neither consume nor invalidate another account's ledger.
        if state.account != account and (ctx or state.unsettled or not (account and self.current_user)):
            raise RuntimeError(self.tr("请核对账号与家园终端的归属。"))
        if (
            state.running
            or state.slots
            or state.starting
            or state.uncertain
            or any(r.in_flight or r.needs_review or r.status == "制作中" for r in state.equip_requests)
            or pending_conflicts(account)[0]
        ):
            reason = self.tr("生产与家园待办冲突")
            self.log_warning(reason)
            return Done("pending", reason) if ctx else False
        if state.account == account and state.updated and not state.stale:
            with store.edit(account=account) as current:
                if current != state:
                    raise RuntimeError(self.tr("运行记录已变化，请重新核对。"))
                current.stale = True
        return claim_home(self)

    def add_seeds(self):
        self._add_seeds()
        if not self.ui_ensure(page_home):
            raise TaskDisabledException()

    def _add_seeds(self) -> None:
        """家园中枢 → 耕作小屋 → 种子管理 → 种子仓库 → 一键添加。"""
        if not self.ui_ensure(page_home):
            raise TaskDisabledException()

        stable_since = None
        for frame in self.loop(25, raise_if_time_out=WaitFailedException("Could not verify seed storage")):
            if frame is None or self.is_loading_screen(frame):
                stable_since = None
                continue
            if self.find_one(FeatureList.home_seed_storage, frame=frame, vertical_variance=0.012):
                enabled, full, reserve = storage_state(frame)
                # 满仓仍可合并同种堆叠。只有确实占满十二格或没有背包种子，
                # 才允许在稳定后结束，绝不以连续丢失输入作为成功证据。
                if full or not reserve:
                    now = self.active_time()
                    if stable_since is None:
                        stable_since = now
                    elif now - stable_since >= (3 if enabled else 1):
                        return
                else:
                    stable_since = None
                if enabled:
                    self.click(0.884, 0.896, after_sleep=0.6)
                else:
                    self.sleep(0.1)
                continue
            stable_since = None
            if button := self.find_one(FeatureList.home_seed_manage, frame=frame) or self.find_one(
                FeatureList.home_farm_hut, frame=frame
            ):
                self.click_box(button, after_sleep=0.6)

    def run_home_daily(self, *, shared_visit=False, legacy_home_order=False):
        """家园每日完整流程，独立运行与被日常执行共用。"""
        result = self.claim()
        if result is False or isinstance(result, Done):
            return result
        add = self._sub_task_cfg("自动添加种子")
        buy = self._sub_task_cfg("自动买种子")
        if add and not (buy or legacy_home_order):
            self.add_seeds()
        if self._sub_task_cfg("自动孵化桩"):
            if self._sub_task_cfg("孵蛋"):
                feature = DailyFeature(self, HomeHatchTask, "自动孵化桩", run_method="run_with_egg_hatching")
            elif self._sub_task_cfg("自动孵蛋"):
                feature = DailyFeature(self, HomeIncubateTask, "自动孵蛋")
            else:
                feature = DailyFeature(self, HomeHatchTask, "自动孵化桩")
            result = feature.run(shared_visit=True) if shared_visit and not buy else feature.run()
            if result is False:
                raise RuntimeError(self.tr("未找到自动孵蛋任务"))
        if shared_visit and not buy:
            if add and legacy_home_order:
                self.add_seeds()
            return
        if not self.ui_ensure(page_main):
            raise TaskDisabledException()
        if buy and DailyFeature(self, SeedShopTask, switch_key="自动买种子").run() is False:
            raise RuntimeError(self.tr("未找到自动买种子任务"))
        if add and (buy or legacy_home_order):
            self._add_seeds()

    def run(self, *, shared_visit=False, legacy_home_order=False):
        if not shared_visit and run_as_preset(self):
            return
        return self.run_home_daily(shared_visit=shared_visit, legacy_home_order=legacy_home_order)
