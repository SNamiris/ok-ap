"""Explicit inventory operations and the terminal's finite production preset."""

from time import time

from src.account.session import session_account
from src.core.base_game_task import BaseGameTask
from src.home.scheduler import TerminalRunner
from src.icons import Icons
from src.super_queue.model import Member, Plan
from src.super_queue.scheduler import Defer, Done
from src.tasks.account_session import home_store_for
from src.tasks.home_production.conflicts import pending_conflicts
from src.tasks.queue_members import _temporary, run_as_preset


def _check_owner(task, store, account):
    if store.read().account != account:
        raise ValueError(task.tr("请核对账号与家园终端的归属。"))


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
        self.default_config = {"仅检查补货规则": False}
        self.config_description = {"仅检查补货规则": "仅检查已启用规则涉及的物品，低于阈值时登记补货。"}
        self.rules_only_requested = None
        self.requested_store = None
        self.active_store = None
        self.completed_runs = 0

    def run(self):
        ctx = vars(self).get("queue_context")
        if ctx is None:
            store, self.requested_store = self.requested_store, None
            if store is None:
                store = self.active_store
            account = session_account(self)
            if self.executor.current_task is self:
                try:
                    if store is not None:
                        _check_owner(self, store, account)
                    with _temporary(self, active_store=store):
                        return run_as_preset(self)
                finally:
                    self.rules_only_requested = None
            if store is None:
                store = home_store_for(self)
        else:
            store = home_store_for(self, ctx)
            account = self.current_account_id
        _check_owner(self, store, account)
        runner = TerminalRunner(self, store)
        rules_only = self.rules_only_requested
        if rules_only is None:
            rules_only = (self.config or {}).get("仅检查补货规则", False)
        if rules_only:
            runner.check_rules()
        else:
            if any(pending_conflicts(account)):
                raise ValueError(self.tr("生产与家园待办冲突"))
            runner.refresh()
        self.rules_only_requested = None
        self.completed_runs += 1


class HomeProductionTask(BaseGameTask):
    """Only the terminal's explicit button can arm this hidden entry point."""

    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45
    ensure_main_on_start = False
    owns_game = True
    uses_home = True
    target = "src.tasks.onetime.home_inventory_task.HomeProductionTask"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("制作")
        self.visible = False
        self.requested_store = None
        self.active_store = None
        self.completed_runs = 0

    def run(self):
        store, self.requested_store = self.requested_store, None
        if store is None:
            raise ValueError(self.tr("请从超级队列或家园终端启动。"))
        account = session_account(self)
        _check_owner(self, store, account)
        from src.tasks.onetime.super_queue_task import SuperQueueTask

        member = Member("task", self.target, label=self.name, retries=0)
        plan = Plan((member,), repeat=False, production=False)
        host = self.get_task_by_class(SuperQueueTask)
        with _temporary(self, active_store=store):
            return host.run_preset(plan, owner=self)

    def advance(self, ctx):
        """Run at most one ordinary visit or one forge wave under the original stop/pause owner."""
        if self.active_store is None or ctx.host.preset_owner is not self:
            raise ValueError(self.tr("请从超级队列或家园终端启动。"))
        environment = getattr(ctx.host, "environment", None)
        account = environment.scope.account_id if environment else self.current_account_id
        store = home_store_for(self, ctx)
        if store is not self.active_store:
            raise ValueError(self.tr("请核对账号与家园终端的归属。"))
        _check_owner(self, store, account)
        with _temporary(self, queue_context=ctx, _logged_in=False):
            self.ensure_main()
            runner = TerminalRunner(self, store)
            checkpoint = ctx.checkpoint
            visit = runner.manual_visit(
                checkpoint,
                should_yield=ctx.should_yield,
                conflicts=pending_conflicts(account),
            )
            if visit.progressed:
                ctx.progress()
            if visit.check_at:
                return Defer(max(time() + 0.1, visit.check_at), checkpoint)
            self.completed_runs += 1
            if visit.conflict:
                return Done("pending", self.tr("生产与家园待办冲突"))
            return Done("materials" if visit.blocked else "done")
