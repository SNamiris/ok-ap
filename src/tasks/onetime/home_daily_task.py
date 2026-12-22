from __future__ import annotations

from ok import TaskDisabledException, WaitFailedException

from src.account.session import session_account
from src.core.base_game_task import BaseGameTask
from src.core.config_migration import migrate_hatch_config
from src.data.feature_list import FeatureList
from src.data.page import page_home
from src.home.collection import harvest_production
from src.icons import Icons
from src.image.seed_shop import has_bag_seeds, storage_counts
from src.super_queue.scheduler import Done
from src.tasks.account_session import home_store_for
from src.tasks.queue_members import InvalidMember, run_as_preset


class SeedStorageBlocked(RuntimeError):
    """Repeated additions left both an empty slot and seeds available in the bag."""


class HomeDailyTask(BaseGameTask):
    """提交家园每日预设，并提供队列调用的收获和加种步骤。"""

    uses_home = True

    sub_task_default_config = {"自动添加种子": False}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "家园每日"
        self.icon = Icons.Task
        self.description = self.tr("收取建筑和牧场产物，可用背包里的种子补充种子仓库。")
        self.default_config.update(self.sub_task_default_config)
        self.config_description["自动添加种子"] = self.tr("在耕作小屋使用一键添加，将背包里的种子放入种子仓库。")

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
        if state.has_unverified_batches or state.interrupted_forge:
            reason = self.tr("生产与家园待办冲突")
            self.log_warning(reason)
            return Done("pending", reason) if ctx else False
        harvest_production(self, store, state)

    def add_seeds(self):
        self._add_seeds()
        if not self.ui_ensure(page_home):
            raise TaskDisabledException()

    def _add_seeds(self) -> None:
        """家园中枢 → 耕作小屋 → 种子管理 → 种子仓库 → 一键添加。"""
        if not self.ui_ensure(page_home):
            raise TaskDisabledException()

        before = previous = None
        attempts = 0
        retry_at = 0.0
        for frame in self.loop(25, raise_if_time_out=False):
            if frame is None or self.is_loading_screen(frame):
                previous = None
                continue
            if not self.find_one(FeatureList.home_seed_storage, frame=frame, vertical_variance=0.012):
                previous = None
                if before is None and (
                    button := self.find_one(FeatureList.home_seed_manage, frame=frame)
                    or self.find_one(FeatureList.home_farm_hut, frame=frame)
                ):
                    self.click_box(button, after_sleep=0.6)
                continue

            counts = storage_counts(frame, self.executor.ocr_lib())
            if counts is None:
                previous = None
                continue
            # 逐格比较，首格正在播种时的消耗不能抵消其他格的增加。
            increased = before is not None and any(new > old for old, new in zip(before, counts, strict=True))
            full = all(counts)
            reserve = has_bag_seeds(frame) if before is not None and not full and not increased else None
            observation = (counts, reserve)
            if observation != previous:
                previous = observation
                self.sleep(0.1)
                continue
            if before is not None:
                # 给延迟生效的点击留出时间，重试时仍以当前帧的数量为新基线。
                if not increased and self.active_time() < retry_at:
                    self.sleep(0.1)
                    continue
                self.logger.info(f"种子仓库第 {attempts} 次添加后 {counts}")
                if increased:
                    self.logger.info("种子仓库数量增加，添加完成")
                    return
                if reserve is False:
                    self.logger.info("种子仓库未满，背包无余种")
                    return
                if attempts == 3:
                    if not full:
                        raise SeedStorageBlocked(
                            self.tr("已尝试一键添加 3 次，种子仓库仍有空位且背包还有种子。请检查后继续。")
                        )
                    self.logger.info("种子仓库 12 格已满，重试两次后数量无增加，结束加种")
                    return
                reason = "12 格已满且数量未增加" if full else "未满且背包还有种子"
                self.logger.info(f"种子仓库 {reason}，准备第 {attempts} 次重试")

            before = counts
            previous = None
            attempts += 1
            # 第一次点击后由这里独占重试次数。识别或返回页面超时不能让队列从头再加。
            if ctx := vars(self).get("queue_context"):
                ctx.retry_allowed = False
            self.logger.info(f"种子仓库第 {attempts} 次添加前 {before}")
            self.click(0.884, 0.896, name="home_seed_add_all")
            retry_at = self.active_time() + 1.2
        raise WaitFailedException(self.tr("无法确认种子仓库的 12 格数量。"))

    def run(self):
        if not run_as_preset(self, allow_idle=True):
            raise InvalidMember(self.tr("任务执行失败"))
