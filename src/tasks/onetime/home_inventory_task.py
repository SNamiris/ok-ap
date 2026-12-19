"""Explicit inventory operations and the terminal's finite production preset."""

from src.account.session import session_account
from src.core.base_game_task import BaseGameTask
from src.home.scheduler import TerminalRunner
from src.icons import Icons
from src.super_queue.model import Member, Plan, production_group
from src.super_queue.scheduler import Defer, Done
from src.tasks.account_session import home_store_for
from src.tasks.queue_members import _temporary, run_as_preset


def _check_owner(task, store, account):
    if store.read().account != account:
        raise ValueError(task.tr("请核对账号与家园终端的归属。"))


class HomeInventoryTask(BaseGameTask):
    """The terminal arms full refreshes. Existing queue rows may still check rules only."""

    uses_home = True
    allow_hidden_queue_member = True
    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45
    queue_replay_safe = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "更新背包库存"
        self.visible = False
        self.icon = Icons.Task
        self.default_config = {"仅检查补货规则": False}
        self.requested_store = None
        self.active_store = None
        self.completed_runs = 0

    def run(self):
        ctx = vars(self).get("queue_context")
        if ctx is None:
            store, self.requested_store = self.requested_store, None
            if store is None:
                raise ValueError(self.tr("请从超级队列或家园终端启动。"))
            _check_owner(self, store, session_account(self))
            with _temporary(self, active_store=store):
                return run_as_preset(self)
        store = home_store_for(self, ctx)
        _check_owner(self, store, self.current_account_id)
        runner = TerminalRunner(self, store)
        if ctx.host.preset_owner is not self and self.config.get("仅检查补货规则", False):
            runner.check_rules()
        else:
            runner.refresh()
        self.completed_runs += 1


def _production_plan(cycle_name=None):
    row = production_group(cycle_name) if cycle_name else Member("replenish", "terminal", retries=0)
    return Plan((row,), repeat=False, production=False)


class HomeReplenishTask(BaseGameTask):
    """A command-line shortcut to the same member used by the terminal button."""

    owns_game = True
    ensure_main_on_start = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("单轮制作")
        self.visible = False

    def run(self):
        from src.tasks.onetime.super_queue_task import SuperQueueTask

        return self.get_task_by_class(SuperQueueTask).run_preset(_production_plan(), owner=self)


class HomeProductionTask(BaseGameTask):
    """Only the terminal's explicit button can arm this hidden entry point."""

    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45
    ensure_main_on_start = False
    owns_game = True
    uses_home = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("循环制作")
        self.visible = False
        self.requested_store = None
        self.single_round_requested = False
        self.waiting_until: float = 0
        self.active_store = None
        self.last_round_result: Done | None = None
        self.completed_runs = 0

    def run(self):
        self.last_round_result = None
        self.waiting_until = 0
        store, self.requested_store = self.requested_store, None
        single_round, self.single_round_requested = self.single_round_requested, False
        if store is None:
            raise ValueError(self.tr("请从超级队列或家园终端启动。"))
        account = session_account(self)
        _check_owner(self, store, account)
        from src.tasks.onetime.super_queue_task import SuperQueueTask

        host = self.get_task_by_class(SuperQueueTask)
        name = self.tr("单轮制作") if single_round else self.name
        with _temporary(self, name=name, active_store=store, waiting_until=0):
            return host.run_preset(_production_plan(None if single_round else name), owner=self)

    def finish_round(self, result: Done | Defer) -> Done | Defer:
        """Mirror the queue result on the terminal without scheduling a separate loop."""
        if isinstance(result, Defer):
            self.waiting_until = result.due
        else:
            self.last_round_result = result
            self.completed_runs += 1
        return result
