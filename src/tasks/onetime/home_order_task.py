from collections import Counter
from time import time

from src.account.session import session_account
from src.core.base_game_task import BaseGameTask
from src.home.harvest import claim_home
from src.home.orders.board import BoardScan, OrderBoard
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.icons import Icons
from src.super_queue.scheduler import Defer, Done
from src.tasks.account_session import home_store_for
from src.tasks.home_production.conflicts import pending_conflicts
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
        store = home_store_for(self, ctx)
        ledger = store.read()
        standalone = ctx is not None and getattr(ctx.host, "preset_owner", None) is self
        if standalone:
            if "board_followup" not in ctx.checkpoint and ledger.deliver_after and ledger.delivery_orders:
                # A restart loses the scheduler checkpoint, never the original card list.
                ctx.checkpoint.update(board_followup=ledger.delivery_orders, submitted=0, account=ledger.account)
            if "board_followup" in ctx.checkpoint:
                return _advance_delivery(self, ctx, store) if ctx.checkpoint["board_followup"] else Done()
        if ledger.running or ledger.slots or ledger.uncertain:
            raise RuntimeError(self.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        scan, accepted = _process_orders(self, store, ledger, standalone=standalone)
        unavailable = len(scan.orders) - accepted
        self.info_set(self.tr("待补产订单"), accepted)
        self.info_set(self.tr("缺料订单"), unavailable)
        self.info_set(self.tr("待核对订单"), 0)
        if unavailable:
            reason = self.tr("原料不足，无法开始生产。")
            self.log_warning(reason)
            if not accepted:
                return Done("materials", reason)
        if not accepted:
            return Done()
        if standalone:
            orders = store.read().delivery_orders
            if len(orders) != accepted:
                ctx.retry_allowed = False
                raise HomeReadError(self.tr("运行记录已变化，请重新核对。"))
            ctx.checkpoint.update(
                board_followup=orders, submitted=scan.submitted, account=ledger.account, unavailable=unavailable
            )
            return _advance_delivery(self, ctx, store, counts=scan.counts)
        return Done("pending", self.tr("已下单，待制作后再次交付。"))


def _process_orders(task, store, ledger, *, standalone=False):
    _check_reservation(task, ledger, ledger.delivery_orders, ledger.account)
    counter = task.tr("已提交订单")
    task.info_set(counter, 0)
    # The harvest and initial submissions can change historical display counts.
    if ledger.updated and not ledger.stale:
        with store.edit(account=ledger.account) as current:
            current.stale = True
    buildings, _ = pending_conflicts(ledger.account)
    if not buildings and not any(r.in_flight or r.needs_review for r in ledger.equip_requests):
        claim_home(task)
    board = OrderBoard(task)
    scan = board.scan(
        ordinary=task.config.get("提交普通订单", False),
        on_submit=lambda n: task.info_set(counter, n),
    )
    state = store.read()
    _check_reservation(task, state, ledger.delivery_orders, ledger.account)
    if not scan.orders:
        if state.delivery or state.delivered:
            with store.edit(account=state.account) as state:
                _check_reservation(task, state, ledger.delivery_orders, ledger.account)
                state.order({}, kiln=False)
        return scan, 0
    # The runner may add precise, targeted readings for the immediate first visit.
    accepted = TerminalRunner(task, store).fulfil_orders(
        scan.orders,
        kiln=task.config.get("使用元素石炉转换", False),
        followup=standalone or vars(task).get("queue_production", False),
        counts=scan.counts,
    )
    task.log_info("Home order processing finished")
    return scan, accepted


def _check_reservation(task, state, expected, account):
    current = getattr(task, "current_account_id", None)
    if current == "":
        environment = vars(task).get("environment")
        current = environment.scope.account_id if environment else session_account(task)
    if (
        state.account != account
        or state.delivery_orders != expected
        or (isinstance(current, str) and account != current)
    ):
        if ctx := vars(task).get("queue_context"):
            ctx.retry_allowed = False
        raise HomeReadError(task.tr("运行记录已变化，请重新核对。"))


def _visit_reserved(task, store, expected, account, checkpoint, *, recheck):
    pending = list(expected)
    state = store.read()
    _check_reservation(task, state, pending, account)
    if state.running or state.slots or state.uncertain:
        raise HomeReadError(task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))

    def submitted(order):
        with store.edit(account=account) as current:
            _check_reservation(task, current, pending, account)
            current.confirm_delivery(order)
        pending.remove(order)
        if checkpoint is not None:
            checkpoint["board_followup"] = list(pending)
            checkpoint["submitted"] += 1
            task.info_set(task.tr("待补产订单"), len(pending))
            task.info_set(task.tr("已提交订单"), checkpoint["submitted"])

    board = OrderBoard(task)
    try:
        if recheck:
            scan = board.scan(planned=list(pending), on_delivery=submitted, recheck=True)
        else:
            scan = board.scan(planned=list(pending), on_delivery=submitted)
    except HomeReadError:
        task.info_set(task.tr("待核对订单"), len(pending))
        raise
    if scan.submitted != len(expected) - len(pending) or (pending and not recheck):
        task.info_set(task.tr("待核对订单"), len(pending))
        raise HomeReadError(task.tr("订单未全部确认交付，请核对看板和终端预留。"))
    # Only a complete observation of the board may retire disappeared reservations.
    if recheck and pending:
        missing = Counter(pending) - Counter(scan.orders)
        if missing:
            with store.edit(account=account) as current:
                _check_reservation(task, current, pending, account)
                for order in missing.elements():
                    current.release_delivery(order, counts=scan.counts)
            task.log_warning(task.tr("原订单已不在看板，已解除对应预留。"))
            if checkpoint is not None:
                checkpoint["board_followup"] = current.delivery_orders
                checkpoint["released"] = checkpoint.get("released", 0) + missing.total()
                task.info_set(task.tr("待补产订单"), len(current.delivery_orders))
        _check_reservation(task, store.read(), scan.orders, account)
    return scan


def deliver_reserved(task, store, *, expected, account, checkpoint=None) -> BoardScan:
    """Deliver the reserved cards only, durably acknowledging each confirmed count drop."""
    return _visit_reserved(task, store, expected, account, checkpoint, recheck=False)


def recheck_reserved(task, store, *, expected, account, checkpoint=None) -> BoardScan:
    """Reconcile a deferred order before starting another batch. Never take new cards."""
    return _visit_reserved(task, store, expected, account, checkpoint, recheck=True)


def _advance_delivery(task, ctx, store, *, counts=None):
    """Never carry a prior visit's inventory reads across a scheduler handoff."""
    checkpoint = ctx.checkpoint
    account = checkpoint["account"]
    state = store.read()
    _check_reservation(task, state, checkpoint["board_followup"], account)
    if counts is None and not (state.running or state.slots or state.uncertain):
        scan = recheck_reserved(task, store, expected=state.delivery_orders, account=account, checkpoint=checkpoint)
        if not scan.orders:
            return _result(task, checkpoint)
        counts = scan.counts
    visit = TerminalRunner(task, store).advance(
        threshold=0,
        should_yield=ctx.should_yield,
        delivery_kiln=state.delivery_kiln,
        counts=counts,
        conflicts=pending_conflicts(account),
    )
    state = store.read()
    _check_reservation(task, state, checkpoint["board_followup"], account)
    if visit.delivery_ready:
        deliver_reserved(task, store, expected=state.delivery_orders, account=account, checkpoint=checkpoint)
        return _result(task, checkpoint)
    if visit.blocked:
        if visit.conflict:
            return Done("pending", task.tr("生产与家园待办冲突"))
        ctx.retry_allowed = False
        task.info_set(task.tr("缺料订单"), len(state.delivery_orders) + checkpoint.get("unavailable", 0))
        return Done("failed", task.tr("原料不足，已保留请求。"))
    if visit.progressed and not (state.running or state.slots or state.uncertain):
        # A successful collection may only have produced an intermediate.
        scan = recheck_reserved(task, store, expected=state.delivery_orders, account=account, checkpoint=checkpoint)
        if not scan.orders:
            return _result(task, checkpoint)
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


def _result(task, checkpoint):
    if checkpoint.get("unavailable"):
        return Done("materials", task.tr("原料不足，无法开始生产。"))
    if checkpoint.get("released"):
        return Done("done" if checkpoint["submitted"] else "skipped", task.tr("原订单已不在看板，已解除对应预留。"))
    return Done()
