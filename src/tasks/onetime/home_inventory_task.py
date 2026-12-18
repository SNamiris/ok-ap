"""Update the home terminal from a fresh collection and backpack scan."""

from src.core.base_game_task import BaseGameTask
from src.home.scheduler import TerminalRunner
from src.home.terminal import terminal_store
from src.icons import Icons
from src.tasks.queue_members import run_as_preset


class HomeInventoryTask(BaseGameTask):
    uses_home = True
    refreshes_inventory = True
    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45
    queue_replay_safe = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "更新背包库存"
        self.description = "一键收集家园并扫描背包，按补货规则下单。"
        self.icon = Icons.Task
        self.completed_runs = 0

    def run(self):
        ctx = vars(self).get("queue_context")
        if ctx is None and self.executor.current_task is self:
            return run_as_preset(self, account=self.current_account_id or terminal_store.read().account)
        runner = TerminalRunner(self, ctx.host.home_store) if ctx else TerminalRunner(self)
        runner.refresh()
        # A cancelled launch also goes idle. Only a successful run can reopen a plan.
        self.completed_runs += 1


class HomeProductionTask(BaseGameTask):
    """Only the terminal's explicit button can arm this hidden entry point."""

    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45
    ensure_main_on_start = False
    owns_game = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("制作")
        self.visible = False
        self.requested_store = None
        self.completed_runs = 0

    def run(self):
        store, self.requested_store = self.requested_store, None
        if store is None:
            raise ValueError(self.tr("请从超级队列或家园终端启动。"))
        self._logged_in = False
        self.ensure_main()
        TerminalRunner(self, store).run()
        self.completed_runs += 1
