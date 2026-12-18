"""一键日常预设与汇总文件入口。日常步骤由队列编排和执行。"""

from src.core.base_game_task import BaseGameTask
from src.core.user_data import REPORTS_DIR
from src.data.home_products import AUTO_KEY, PLAN_KEY
from src.icons import Icons
from src.tasks.daily.daily_summary import create_task_summary_report, open_local_path_with_default_app
from src.tasks.onetime.home_production_queue_task import production_options
from src.tasks.queue_members import InvalidMember, run_as_preset


class DailyTask(BaseGameTask):
    """为当前会话提交一次日常预设。"""

    supports_account_overrides = True
    summary_sections = ("家园每日", AUTO_KEY, "委托每日", "每日收菜", "自动买种子")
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
        self.description = self.tr("按当前账号的设置执行已勾选的日常任务，完成后可生成汇总报告。")
        self.support_schedule_task = True
        self._init_default_config()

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

    def should_ensure_main_on_start(self) -> bool:
        """预检、登录核验由宿主处理，各步骤独立确认来源页面。"""
        return False

    def run(self):
        if not run_as_preset(self, allow_idle=True):
            raise InvalidMember(self.tr("任务执行失败"))

    def write_summary(self, summary: dict):
        """汇总写入失败只记日志，不影响已完成的步骤。"""
        if not self.config.get("生成汇总文件", True):
            return
        try:
            summary_path = create_task_summary_report(self, REPORTS_DIR, summary)
            if self.config.get("自动打开汇总文件", False) and summary["status"] != "已中止":
                open_local_path_with_default_app(summary_path)
                self.log_info(f"日常执行情况汇总已创建并打开: {summary_path}")
            else:
                self.log_info(f"日常执行情况汇总已创建（未打开）: {summary_path}")
        except Exception as e:
            self.log_info(f"创建日常任务汇总文件失败: {e}", notify=True)
