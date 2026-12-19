"""一键日常预设与汇总文件入口。日常步骤由队列编排和执行。"""

from src.core.base_game_task import BaseGameTask
from src.core.user_data import REPORTS_DIR
from src.data.home_replenishment import AUTO_KEY
from src.icons import Icons
from src.tasks.daily.daily_summary import create_task_summary_report, open_local_path_with_default_app
from src.tasks.queue_members import InvalidMember, run_as_preset


class DailyTask(BaseGameTask):
    """为当前会话提交一次日常预设。"""

    supports_account_overrides = True
    summary_sections = ("家园每日", "自动孵化", AUTO_KEY, "一键家园订单", "委托每日", "每日收菜", "自动买种子")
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
        self.description = self.tr("按顺序执行勾选的任务。已核验账号使用「账号配置」，未核验时使用本机设置。")
        self.support_schedule_task = True
        self._init_default_config()

    def _init_default_config(self):
        """注册日常任务的配置项。"""
        self.default_config.update(
            {
                "家园每日": True,
                "自动孵化": True,
                AUTO_KEY: False,
                "一键家园订单": False,
                "委托每日": False,
                "每日收菜": False,
                "自动买种子": False,
                "生成汇总文件": True,
                "自动打开汇总文件": False,
            }
        )
        self.config_description.update(
            {
                "家园每日": self.tr("收取建筑和牧场产物，按「家园每日」设置补充种子。"),
                "自动孵化": self.tr("按「自动孵化」任务的设置领取奇波或补蛋。"),
                AUTO_KEY: "按当前账号的补货规则和已登记请求执行单轮制作，包括装备锻造，不等待出炉。",
                "一键家园订单": self.tr("先交付已备齐的订单，再补产并回访交付。开启随队制作时由队列跟进。"),
                "委托每日": "执行委托每日：消耗体力刷选定的每日委托（需先解锁自动战斗）",
                "每日收菜": "执行每日收菜：邮件、惊喜盒子、日常/周常活跃、大月卡",
                "自动买种子": self.tr("在日常最后购买「自动买种子」中勾选的种子，每种买到当日上限。"),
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
