from collections import Counter
from time import time

from src.account.session import session_account
from src.core.base_game_task import BaseGameTask
from src.home.collection import harvest_production, invalidate_home_counts
from src.home.orders.board import BoardScan, OrderBoard
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.icons import Icons
from src.super_queue.scheduler import Defer, Done
from src.tasks.account_session import home_store_for
from src.tasks.queue_members import run_as_preset


class HomeOrderTask(BaseGameTask):
    account_settings = True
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
        # A daily order owns its follow-up unless the queue already does.
        standalone = ctx is not None and (
            getattr(ctx.host, "preset_owner", None) is self
            or (ctx.member.kind == "daily_step" and not ctx.queue.state.plan.production)
        )
        if standalone and "board_followup" in ctx.checkpoint:
            if not ctx.checkpoint["board_followup"]:
                return _result(self, ctx.checkpoint)
            return _advance_delivery(self, ctx, store)
        if ledger.delivery_orders:
            # A restart loses the scheduler checkpoint, never the original card list.
            checkpoint = {"board_followup": ledger.delivery_orders, "submitted": 0, "account": ledger.account}
            if standalone:
                ctx.checkpoint.update(checkpoint)
                return _advance_delivery(self, ctx, store)
            scan = recheck_reserved(
                self, store, expected=ledger.delivery_orders, account=ledger.account, checkpoint=checkpoint
            )
            if not scan.orders:
                return _result(self, checkpoint)
            return Done("pending", self.tr("已下单，待制作后再次交付。"))
        scan, accepted, review = _process_orders(self, store, ledger, standalone=standalone)
        unavailable = len(scan.orders) - accepted - review
        _show_counts(self, waiting=accepted, missing=unavailable, review=review)
        if unavailable:
            reason = self.tr("原料不足，无法开始生产。")
            self.log_warning(reason)
            if not accepted and not review:
                return Done("materials", reason)
        if not accepted:
            return _review_result(self) if review else Done()
        if standalone:
            orders = store.read().delivery_orders
            if len(orders) != accepted or not Counter(orders) <= Counter(scan.orders):
                ctx.retry_allowed = False
                raise HomeReadError(self.tr("运行记录已变化，请重新核对。"))
            ctx.checkpoint.update(
                board_followup=orders,
                submitted=scan.submitted,
                account=ledger.account,
                unavailable=unavailable,
                review_orders=review,
            )
            return _advance_delivery(self, ctx, store, counts=scan.counts)
        return Done("pending", self.tr("已下单，待制作后再次交付。"))


def _show_counts(task, *, waiting, missing, review):
    task.info_set(task.tr("待补产订单"), waiting)
    task.info_set(task.tr("缺料订单"), missing)
    task.info_set(task.tr("待核对订单"), review)


def _scan_board(task, store, state, **options):
    invalidate_home_counts(task, store, state)
    scan = OrderBoard(task).scan(**options)
    if ctx := vars(task).get("queue_context"):
        # Only an interruption before the first submission is safe to retry.
        # A completed scan can advance the ledger or start production.
        ctx.retry_allowed = False
    return scan


def _process_orders(task, store, ledger, *, standalone=False):
    _check_reservation(task, ledger, [], ledger.account)
    counter = task.tr("已提交订单")
    task.info_set(counter, 0)
    state = ledger
    if not ledger.interrupted_forge:
        harvest_production(task, store, ledger)
        state = store.read()
        _check_reservation(task, state, [], ledger.account)
    scan = _scan_board(
        task,
        store,
        state,
        ordinary=task.config.get("提交普通订单", False),
        on_submit=lambda n: task.info_set(counter, n),
    )
    state = store.read()
    _check_reservation(task, state, [], ledger.account)
    if not scan.orders:
        if state.delivery or state.delivered:
            with store.edit(account=state.account) as state:
                _check_reservation(task, state, [], ledger.account)
                state.order({}, kiln=False, counts={})
        return scan, 0, 0
    # Share the full inventory with the immediate delivery pass only.
    runner = TerminalRunner(task, store)
    accepted = runner.fulfil_orders(
        scan.orders,
        kiln=task.config.get("使用元素石炉转换", False),
        followup=standalone or vars(task).get("queue_production", False),
        counts=scan.counts,
    )
    task.log_info("Home order processing finished")
    return scan, accepted, runner.review_orders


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
    if state.has_unverified_batches:
        raise HomeReadError(task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))


def _visit_reserved(task, store, expected, account, checkpoint, *, recheck):
    pending = list(expected)
    state = store.read()
    _check_reservation(task, state, pending, account)

    def submitted(order):
        if order not in pending:
            raise HomeReadError(task.tr("订单未全部确认交付，请核对看板和终端预留。"))
        with store.edit(account=account) as current:
            _check_reservation(task, current, pending, account)
            current.confirm_delivery(order)
        pending.remove(order)
        if ctx := vars(task).get("queue_context"):
            ctx.pending_review = ""
            ctx.retry_allowed = False
        if checkpoint is not None:
            checkpoint["board_followup"] = list(pending)
            checkpoint["submitted"] += 1
            task.info_set(task.tr("待补产订单"), len(pending))
            task.info_set(task.tr("已提交订单"), checkpoint["submitted"])

    try:
        scan = _scan_board(task, store, state, planned=list(pending), on_delivery=submitted, recheck=recheck)
    except HomeReadError:
        task.info_set(task.tr("待核对订单"), len(pending))
        raise
    if (
        scan.submitted != len(expected) - len(pending)
        or (pending and not recheck)
        or not Counter(scan.orders) <= Counter(pending)
    ):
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
    if counts is None:
        harvest_production(task, store, state)
        state = store.read()
        _check_reservation(task, state, checkpoint["board_followup"], account)
        scan = recheck_reserved(task, store, expected=state.delivery_orders, account=account, checkpoint=checkpoint)
        if not scan.orders:
            return _result(task, checkpoint)
        counts = scan.counts
    visit = TerminalRunner(task, store).advance(delivery_kiln=state.delivery_kiln, counts=counts, harvested=True)
    state = store.read()
    _check_reservation(task, state, checkpoint["board_followup"], account)
    if visit.delivery_ready:
        deliver_reserved(task, store, expected=state.delivery_orders, account=account, checkpoint=checkpoint)
        return _result(task, checkpoint)
    review = visit.review_orders + checkpoint.get("review_orders", 0)
    missing = len(state.delivery_orders) - visit.review_orders - visit.waiting_orders
    _show_counts(task, waiting=visit.waiting_orders, missing=missing + checkpoint.get("unavailable", 0), review=review)
    if not visit.check_at:
        if review:
            return _review_result(task)
        if visit.conflict:
            return Done("pending", task.tr("生产与家园待办冲突"))
        if not visit.blocked or not missing:
            return Done("pending", task.tr("本轮没有可排产的请求。"))
        ctx.retry_allowed = False
        return Done("failed", task.tr("原料不足，已保留请求。"))
    observed = [slot.id for slot in state.slots]
    stalled = not visit.progressed and observed == checkpoint.get("observed")
    checkpoint["stalls"] = checkpoint.get("stalls", 0) + 1 if stalled else 0
    checkpoint["observed"] = observed
    if checkpoint["stalls"] >= 6:
        ctx.retry_allowed = False
        return Done("failed", task.tr("成员长时间没有进展。"))
    if not stalled:
        ctx.progress()
    return Defer(max(time() + 1, visit.check_at), checkpoint)


def _review_result(task):
    return Done("pending", task.tr("部分物品已冻结，请手动核对开工结果。"))


def _result(task, checkpoint):
    # All accepted cards are gone. A delivered card no longer needs review,
    # even if its independent production receipt still does.
    _show_counts(task, waiting=0, missing=checkpoint.get("unavailable", 0), review=checkpoint.get("review_orders", 0))
    task.info_set(task.tr("已提交订单"), checkpoint["submitted"])
    if checkpoint.get("review_orders"):
        return _review_result(task)
    if checkpoint.get("unavailable"):
        return Done("materials", task.tr("原料不足，无法开始生产。"))
    if checkpoint.get("released"):
        return Done("done" if checkpoint["submitted"] else "skipped", task.tr("原订单已不在看板，已解除对应预留。"))
    return Done()
