"""一键日常任务。

使用迁移的 DailyTaskRunner、daily_summary 和 AccountMixin
来构建一个支持多账户的日常任务。

职责：
1. 注册配置（包括多账户配置）
2. 声明任务清单（build_task_plan）
3. 驱动编排器（run）
4. 生成执行汇总报告
"""

from src.core.base_game_task import BaseGameTask
from src.core.user_data import REPORTS_DIR
from src.data.home_products import AUTO_KEY, PLAN_KEY
from src.data.page import page_main
from src.home.hatch import HatchClaimFailed
from src.icons import Icons
from src.tasks.daily.account_mixin import AccountMixin
from src.tasks.daily.daily_feature import DailyFeature
from src.tasks.daily.daily_summary import create_task_summary_report, open_local_path_with_default_app
from src.tasks.daily.daily_task_runner import DailyTaskRunner
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_production_queue_task import (
    HomeProductionQueueTask,
    ProductionUnavailable,
    production_options,
)
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.queue_members import run_as_preset


class DailyTask(AccountMixin, BaseGameTask):
    """一键日常任务：多账户 + 任务清单 + 汇总报告。

    继承顺序：AccountMixin 在前，确保多账户能力注入。
    子任务（如家园每日）经 DailyFeature 组合接入，不继承业务逻辑。
    """

    # 允许「多账户独立配置」按账号覆盖本任务的参数
    support_multi_account = True
    uses_home = True
    # 这些是全账号共用的开关，按账号覆盖没有意义
    account_config_blacklist = {
        "生成汇总文件",
        "自动打开汇总文件",
        "Exit After Task",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "一键日常"
        self.icon = Icons.Task
        self.description = "日常任务编排：多账户 + 任务清单 + 汇总报告"
        self.support_schedule_task = True
        self.daily_runner = None  # DailyTaskRunner 实例

        # 初始化多账户配置（必须在 super().__init__ 之后）
        self._init_account_config()
        # 初始化本任务的默认配置
        self._init_default_config()
        # 家园每日子任务：复用独立任务的执行逻辑，经包装器接入
        self.home_daily = DailyFeature(self, HomeDailyTask, switch_key="家园每日")
        self.harvest = DailyFeature(self, HomeDailyTask, switch_key="家园每日", run_method="claim")
        self.home_steps = (
            self.home_daily,
            DailyFeature(self, HomeProductionQueueTask, switch_key=AUTO_KEY, run_method="run_plan"),
        )
        # 每日收菜子任务：邮件、惊喜盒子、日常/周常活跃、大月卡
        self.claim_daily = DailyFeature(self, ClaimDailyTask, switch_key="每日收菜")
        # 委托每日子任务：消耗体力刷选定的每日委托
        self.commission_daily = DailyFeature(self, CommissionDailyTask, switch_key="委托每日")
        self.seed_shop = DailyFeature(self, SeedShopTask, switch_key="自动买种子")

    def _init_default_config(self):
        """注册日常任务的配置项。"""
        self.config_type.update(production_options())
        self.default_config.update(
            {
                "家园每日": True,
                AUTO_KEY: False,
                PLAN_KEY: "",
                "委托每日": False,
                "每日收菜": False,
                "自动买种子": False,
                "生成汇总文件": True,
                "自动打开汇总文件": False,
            }
        )
        self.config_description.update(
            {
                "家园每日": "收菜后按「家园每日」设置依次添加种子、处理孵化桩。",
                AUTO_KEY: "收菜后按所选方案补产一轮，工位满时继续日常。",
                "委托每日": "执行委托每日：消耗体力刷选定的每日委托（需先解锁自动战斗）",
                "每日收菜": "执行每日收菜：邮件、惊喜盒子、日常/周常活跃、大月卡",
                "自动买种子": "购买在「自动买种子」任务中勾选的种子。",
                "生成汇总文件": self.tr("任务结束后将执行情况写入 {folder}").format(
                    folder=REPORTS_DIR.as_posix() + "/"
                ),
                "自动打开汇总文件": "生成汇总后自动用系统默认程序打开它",
            }
        )

    # ── 任务清单 ──────────────────────────────────────────

    def should_ensure_main_on_start(self) -> bool:
        """多账户需先在登录页切号；有启用子任务时由 DailyTaskRunner 归位并记入汇总。"""
        if self.config.get("多账户模式", False):
            return False
        return not any(self.config.get(key, False) for key, _ in self.build_task_plan())

    def _run_home_daily(self, **kwargs):
        try:
            home = self.home_daily._resolve_impl()
            if home and self.config.get("自动买种子") and self.account_scope.config_for(home).get("自动买种子"):
                raise ValueError(self.tr("家园每日和一键日常不能同时启用自动买种子。"))
            if (ctx := vars(self).get("queue_context")) and ctx.member.legacy_home_order:
                kwargs["legacy_home_order"] = True
            return self.home_daily.run(**kwargs)
        except HatchClaimFailed as exc:
            # 保留失败现场。只有成功归位才允许后续任务继续，不重跑收菜或购买。
            self.screenshot("DailyTask_HatchClaimFailed")
            if self.daily_runner is not None:
                self.daily_runner.set_task_failure(str(exc), screenshot_taken=True)
            self.ensure_main(time_out=30)
            return False

    def build_task_plan(self):
        """声明日常任务执行清单。

        元素为 (任务名, 执行函数)，任务名同时是配置开关的键名。
        需要自定义开关判定时追加第三个元素「开关谓词」。
        """
        return [
            (self.home_daily.switch_key, self._run_home_daily),
            self.home_steps[1].plan_item(),
            # 委托每日在前：战斗会推进日常/周常活跃与大月卡任务进度
            self.commission_daily.plan_item(),
            # 委托结束后再领取活跃度和任务进度
            self.claim_daily.plan_item(),
            self.seed_shop.plan_item(),
        ]

    def run_daily_step(self, key, action, ensure_main_kwargs):
        """按当前账号的开关划定家园访问范围；清单仍逐项记录结果。"""
        home_keys = [step.switch_key for step in self.home_steps]
        if key not in home_keys:
            self.ensure_main(**ensure_main_kwargs)
            return action()

        enabled = [name for name in home_keys if name == key or self.config.get(name, False)]
        if key == enabled[0]:
            self.ensure_main(**ensure_main_kwargs)
            # 只勾选生产时也收一次菜，不额外触发加种和孵化。
            if key != self.home_daily.switch_key and self.harvest.run() is False:
                return False
        try:
            if key == AUTO_KEY:
                result = action(name=self.config.get(PLAN_KEY, ""), shared_visit=True)
            elif self.config.get(AUTO_KEY):
                result = action(shared_visit=True)
            else:
                return action()
        except ProductionUnavailable as exc:
            self.log_warning(str(exc))
            if self.daily_runner is not None:
                self.daily_runner.set_task_failure(str(exc), task_name=key)
            result = False
        if key == enabled[-1]:
            self.ui_ensure(page_main)
        return result

    # ── 主执行入口 ────────────────────────────────────────

    def run(self):
        """单账号按预设分派，多账号在宿主独占期间逐账号执行。"""
        if run_as_preset(self):
            return
        try:
            self.daily_runner = DailyTaskRunner(self, self.build_task_plan())
            self.daily_runner.run()
        finally:
            # 无论正常结束还是异常中断，都尝试落地汇总
            self.run_daily_finally()

    def run_daily_finally(self):
        """生成执行情况汇总 txt。整个过程失败只记日志，不影响任务本身的结果。"""
        try:
            if (ctx := vars(self).get("queue_context")) and ctx.result is not None:
                return True  # A cooperative handoff has no final summary yet.
            if not self.config.get("生成汇总文件", True):
                return True
            if not (self.daily_runner and self.daily_runner.has_summary_data()):
                self.log_info("无可用汇总信息，跳过生成汇总文件")
                return True

            summary_path = create_task_summary_report(self, REPORTS_DIR, self.daily_runner.final_summary)
            if self.config.get("自动打开汇总文件", False) and self.daily_runner.final_summary["status"] != "已中止":
                open_local_path_with_default_app(summary_path)
                self.log_info(f"日常执行情况汇总已创建并打开: {summary_path}")
            else:
                self.log_info(f"日常执行情况汇总已创建（未打开）: {summary_path}")
            return True
        except Exception as e:
            self.log_info(f"创建日常任务汇总文件失败: {e}", notify=True)
            return False
