"""One queue for manual, daily and between-route production."""

from ok import WaitFailedException

from src.core import queue_plans
from src.core.base_game_task import BaseGameTask
from src.core.user_data import PRODUCTION_PLANS_FILE
from src.data.home_products import (
    AUTO_KEY,
    CONTINUOUS,
    HOME_PRODUCTS,
    INTERVAL_KEY,
    MODE_KEY,
    ONCE,
    PLAN_KEY,
    QUEUE_KEY,
    TARGET,
)
from src.data.page import page_main
from src.home.buildings import BuildingNavigator
from src.home.reading import HomeReadError
from src.home.terminal import TerminalState, terminal_store
from src.icons import Icons
from src.super_queue.scheduler import Done
from src.tasks.home_production.conflicts import apply_terminal_limits, pending_conflicts
from src.tasks.home_production.interface import ProductionInterface
from src.tasks.home_production.models import production_entries
from src.tasks.home_production.progress import ProductionProgress, StartGuard
from src.tasks.home_production.scheduler import ProductionScheduler


class ProductionUnavailable(RuntimeError):
    """This visit could not complete. A later scheduled visit can try again."""


class ProductionUnconfirmed(ProductionUnavailable):
    """Start was requested, but the new batch could not be confirmed."""


def production_options(*, route=False):
    options = {
        AUTO_KEY: {"sub_configs": {True: [PLAN_KEY, INTERVAL_KEY] if route else [PLAN_KEY]}},
        PLAN_KEY: {"type": "production_plan"},
    }
    if route:
        options[INTERVAL_KEY] = {"min": 1, "max": 1440, "step": 1}
    return options


class HomeProductionQueueTask(ProductionInterface, BaseGameTask):
    uses_home = True
    queue_replay_safe = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "生产队列"
        self.description = "在家园建筑中为指定产品安排生产。"
        self.icon = Icons.Task
        self.support_schedule_task = True
        self.default_config = {
            MODE_KEY: ONCE,
            INTERVAL_KEY: 15,
            "进度标识": "",
            QUEUE_KEY: [],
            "灰卡用相对亮度判定": False,
        }
        self.config_type = {
            MODE_KEY: {
                "type": "drop_down",
                "options": [ONCE, TARGET, CONTINUOUS],
                "sub_configs": {CONTINUOUS: [INTERVAL_KEY], TARGET: ["进度标识"]},
            },
            INTERVAL_KEY: {"min": 1, "max": 1440, "step": 1},
            QUEUE_KEY: {"type": "home_production_queue"},
        }
        self.config_description = {
            MODE_KEY: "单轮只补空位。定量按件数续排。循环按间隔重复补产。",
            QUEUE_KEY: "先选建筑，再按优先顺序添加配方。MAX 补满空位，定量生产请填写件数。",
            "进度标识": "多账号手动切换时，为每个账号填写不同的标识以分开保存进度。",
        }
        self.production_progress: list[tuple] = []

    def info_clear(self):
        super().info_clear()
        self.production_progress.clear()

    def production_entries(self, rows):
        return production_entries(rows, self.tr)

    def _configured_entries(self):
        return self.production_entries(self.config.get(QUEUE_KEY, []))

    def _progress(self, entries):
        scope = self.config_str("进度标识").strip() or getattr(self, "current_account_id", "")
        return ProductionProgress(entries, scope, self.tr)

    def clear_progress(self):
        self._progress(self._configured_entries()).clear()
        self.info_clear()

    def _publish_progress(self, entries, changed=None):
        if len(self.production_progress) != len(entries):
            self.production_progress = [()] * len(entries)
            changed = None
        for index in range(len(entries)) if changed is None else (changed,):
            entry = entries[index]
            count = f"{entry.scheduled} / {entry.quantity or 'MAX'}"
            if entry.count_incomplete:
                count = f"{entry.scheduled}+? / MAX" if entry.scheduled else "? / MAX"
            if entry.scheduled == entry.quantity:
                status = f"✓ {self.tr('已排产')}"
            elif entry.uncertain:
                status = self.tr("批次待核对")
            elif entry.scheduled or entry.count_incomplete:
                status = self.tr("已排产")
            else:
                status = self.tr("待生产")
            reason = entry.conflict or entry.reason
            row = (entry.selection, count, status, reason)
            if self.production_progress[index] != row:
                self.production_progress[index] = row
                name = self.tr(HOME_PRODUCTS[entry.product].name)
                self.info_set(f"{index + 1}. {name}", " · ".join(filter(None, (count, status, reason))))

    def named_entries(self, name):
        try:
            plan = queue_plans.read_plans(PRODUCTION_PLANS_FILE).get(name)
            if not name or not isinstance(plan, dict):
                raise ProductionUnavailable(self.tr("请选择有效的生产方案。"))
            return self.production_entries(plan.get("queue"))
        except (OSError, ValueError, HomeReadError) as exc:
            raise ProductionUnavailable(str(exc)) from exc

    def run_plan(self, name, *, shared_visit=False, rows=None):
        """Daily callers never inherit the standalone mode or touch its checkpoint."""
        try:
            entries = self.named_entries(name) if rows is None else self.production_entries(rows)
            ctx = vars(self).get("queue_context")
            return self._execute(entries, shared_visit=shared_visit, checkpoint=ctx.checkpoint if ctx else None)
        except (HomeReadError, WaitFailedException, TimeoutError) as exc:
            raise ProductionUnavailable(str(exc)) from exc

    def run(self):
        from src.tasks.home_production.queue_adapter import production_plan
        from src.tasks.onetime.super_queue_task import SuperQueueTask

        plan = production_plan(self.config, account=self.current_account_id, tr=self.tr)
        return self.get_task_by_class(SuperQueueTask).run_preset(plan, owner=self)

    def _prepare_terminal(self, entries):
        context = vars(self).get("queue_context")
        store = context.host.home_store if context else terminal_store
        ledger = store.read()
        pending = pending_conflicts(self.current_account_id)
        if ledger.account != self.current_account_id:
            if context or ledger.unsettled:
                raise ProductionUnavailable(self.tr("请核对账号与家园终端的归属。"))
            # A multi-account daily can visit another home with its own scoped
            # settings. The independent recipe reads live slots, never that owner's stock.
            return apply_terminal_limits(TerminalState(), entries, self.tr, pending=pending)
        collect = apply_terminal_limits(ledger, entries, self.tr, pending=pending)
        if ledger.updated and not ledger.stale and any(e.needs_batch for e in entries):
            with store.edit(account=ledger.account) as state:
                collect = apply_terminal_limits(state, entries, self.tr, pending=pending)
                if any(e.needs_batch for e in entries):
                    state.stale = True
        return collect and any(e.needs_batch for e in entries)

    def _execute(self, entries, *, progress=None, shared_visit=False, checkpoint=None):
        self.info_clear()
        self._active_station = None
        # Retries keep the current pass's confirmed amounts, even for non-target
        # rows. Never carry these in-memory totals to another occurrence.
        if checkpoint is not None and not progress:
            saved = checkpoint.get("production_rows")
            if saved and [row.selection for row in entries] == [selection for selection, _, _ in saved]:
                for row, (_, count, incomplete) in zip(entries, saved, strict=True):
                    row.scheduled, row.count_incomplete = count, incomplete
        collect = self._prepare_terminal(entries)
        visit = any(e.needs_batch for e in entries)
        start_guard = None if progress else StartGuard(self.current_account_id)
        scheduler = ProductionScheduler(self, progress, collect=collect, start_guard=start_guard)
        try:
            scheduler.run(entries)
        finally:
            if checkpoint is not None and not progress:
                checkpoint["production_rows"] = [(e.selection, e.scheduled, e.count_incomplete) for e in entries]
        if any(e.uncertain for e in entries):
            raise ProductionUnconfirmed(self.tr("批次待核对"))
        if visit:
            self.leave_building()
            BuildingNavigator(self).leave_list()
        context = vars(self).get("queue_context")
        daily = context and context.member.kind == "daily_step"
        if not shared_visit and (visit or daily) and not self.ui_ensure(page_main):
            raise HomeReadError("Could not return from home production")
        if progress and all(e.scheduled == e.quantity for e in entries):
            progress.clear()
        issues = [e.reason for e in entries if e.needs_batch and e.reason and e.reason != self.tr("建筑忙碌")]
        if issues:
            raise ProductionUnavailable("、".join(dict.fromkeys(issues)))
        if checkpoint is not None:
            checkpoint.pop("production_rows", None)
        conflicts = dict.fromkeys(e.conflict for e in entries if e.conflict)
        if conflicts:
            return Done("pending", "、".join(conflicts))
