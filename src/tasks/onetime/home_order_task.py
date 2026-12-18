from time import time

from src.core.base_game_task import BaseGameTask
from src.home.harvest import claim_home
from src.home.orders.board import OrderBoard
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.home.terminal import terminal_store
from src.icons import Icons
from src.super_queue.scheduler import Defer, Done
from src.tasks.queue_members import run_as_preset


class HomeOrderTask(BaseGameTask):
    uses_home = True
    submits_home_orders = True
    queue_replay_safe = True
    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "一键家园订单"
        self.description = "提交可交付的家园订单，缺少的物品加入家园终端。"
        self.icon = Icons.Task
        self.default_config = {"提交普通订单": False, "使用元素石炉转换": False}

    def run(self):
        if run_as_preset(self):
            return
        ctx = vars(self).get("queue_context")
        store = ctx.host.home_store if ctx else terminal_store
        ledger = store.read()
        standalone = ctx is not None and getattr(ctx.host, "preset_owner", None) is self
        if standalone and "board_followup" in ctx.checkpoint:
            return _advance_delivery(self, ctx, store) if ctx.checkpoint["board_followup"] else Done()
        if ledger.running or ledger.uncertain:
            raise RuntimeError(self.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        scan = _process_orders(self, store, standalone=standalone)
        if standalone:
            orders = store.read().delivery_orders
            if len(orders) < len(scan.orders):
                reason = self.tr("原料不足，无法开始生产。")
                self.log_warning(reason)
                if not orders:
                    return Done("materials", reason)
            if orders:
                ctx.checkpoint.update(board_followup=orders, submitted=scan.submitted, account=ledger.account)
                return _advance_delivery(self, ctx, store)


def _process_orders(task, store, *, standalone=False):
    counter = task.tr("已提交订单")
    task.info_set(counter, 0)
    claim_home(task)
    board = OrderBoard(task)
    scan = board.scan(
        ordinary=task.config.get("提交普通订单", False),
        on_submit=lambda n: task.info_set(counter, n),
    )
    state = store.read()
    if not scan.orders and (standalone or (not state.pending and not any(r.enabled for r in state.rules.values()))):
        if state.updated or state.delivery:
            with store.edit() as state:
                state.stale = True
                state.order({}, kiln=False)
        return scan
    TerminalRunner(task, store).fulfil_orders(
        scan.orders,
        kiln=task.config.get("使用元素石炉转换", False),
        followup=standalone or vars(task).get("queue_production", False),
        replenish=not standalone,
    )
    task.log_info("Home order processing finished")
    return scan


def _advance_delivery(task, ctx, store):
    """Resume the original board reservation, without re-scanning other cards or crafting unrelated requests."""
    checkpoint = ctx.checkpoint
    state = store.read()
    if state.account != checkpoint["account"] or state.delivery_orders != checkpoint["board_followup"]:
        ctx.retry_allowed = False
        raise HomeReadError(task.tr("运行记录已变化，请重新核对。"))
    if state.stale or state.running or state.delivery - state.stock:
        visit = TerminalRunner(task, store).advance(
            threshold=0,
            should_yield=ctx.should_yield,
            delivery_kiln=task.config.get("使用元素石炉转换", False),
        )
        state = store.read()
        if visit.blocked:
            ctx.retry_allowed = False
            return Done("failed", task.tr("原料不足，已保留请求。"))
        if visit.check_at or state.running or state.delivery - state.stock:
            observed = [(slot.id, slot.observed) for slot in state.slots]
            stalled = not visit.progressed and observed == checkpoint.get("observed")
            checkpoint["stalls"] = checkpoint.get("stalls", 0) + 1 if stalled else 0
            checkpoint["observed"] = observed
            if checkpoint["stalls"] >= 6:
                ctx.retry_allowed = False
                return Done("failed", task.tr("成员长时间没有进展。"))
            if not stalled:
                ctx.progress()
            return Defer(max(time() + 1, visit.check_at), checkpoint)

    def submitted(order):
        with store.edit(account=checkpoint["account"]) as current:
            current.confirm_delivery(order)
        checkpoint["board_followup"] = current.delivery_orders
        checkpoint["submitted"] += 1
        task.info_set(task.tr("已提交订单"), checkpoint["submitted"])

    OrderBoard(task).scan(planned=state.delivery_orders, on_delivery=submitted)
    if checkpoint["board_followup"]:
        raise HomeReadError(task.tr("订单未全部确认交付，请核对看板和终端预留。"))
    return Done()
