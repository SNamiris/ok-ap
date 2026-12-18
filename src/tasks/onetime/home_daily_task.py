from __future__ import annotations

from ok import TaskDisabledException, WaitFailedException

from src.account.session import session_account
from src.core.base_game_task import BaseGameTask
from src.core.config_migration import migrate_hatch_config
from src.data.feature_list import FeatureList
from src.data.page import page_home
from src.home.harvest import claim_home
from src.home.hatch_config import HOME_KEYS
from src.icons import Icons
from src.image.seed_shop import storage_state
from src.super_queue.scheduler import Done
from src.tasks.account_session import home_store_for
from src.tasks.home_production.conflicts import pending_conflicts
from src.tasks.queue_members import InvalidMember, run_as_preset


class HomeDailyTask(BaseGameTask):
    """提交家园每日预设，并提供队列调用的收获和加种步骤。"""

    uses_home = True

    config_key_migrations = HOME_KEYS
    sub_task_default_config: dict = {
        "自动孵化": True,
        "自动买种子": False,
        "自动添加种子": False,
    }
    # 与 sub_task_default_config 同键的说明文案
    sub_task_config_description: dict = {
        "自动孵化": "按「自动孵化」任务的设置领取奇波或补蛋。",
        "自动买种子": "在「自动买种子」任务中勾选种子。每种买到当日上限，未勾选时跳过。",
        "自动添加种子": "进入耕作小屋，在种子仓库点击一键添加。",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "家园每日"
        self.icon = Icons.Task
        self.description = "完成家园每日任务"
        self.default_config.update(self.sub_task_default_config)
        self.config_description.update(self.sub_task_config_description)

    def load_config(self):
        # The framework discards obsolete keys when loading this task.
        migrate_hatch_config()
        super().load_config()

    def claim(self):
        ctx = vars(self).get("queue_context")
        store = home_store_for(self, ctx)
        state = store.read()
        account = self.current_account_id if ctx else session_account(self)
        if state.account != account:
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
        if state.updated and not state.stale:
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

    def run(self):
        if not run_as_preset(self, allow_idle=True):
            raise InvalidMember(self.tr("任务执行失败"))
