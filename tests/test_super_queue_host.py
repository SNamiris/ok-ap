import json
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import cv2
from ok import TaskDisabledException, og
from ok.core.start_controller import StartController
from ok.ui.qt.kit.theme import Theme, theme
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from src.account import store as accounts
from src.config import config
from src.core.base_game_task import BaseGameTask
from src.core.user_data import queue_selection_file
from src.data.feature_list import FeatureList
from src.data.home_orders import FOOD_PRIORITIES, ITEM_RECIPES
from src.gui.account_config_tab import AccountConfigTab
from src.gui.super_queue_tab import MemberDialog, SuperQueueTab
from src.home.orders.board import BoardScan
from src.home.planner import Order
from src.home.reading import HomeReadError
from src.home.scheduler import Visit
from src.home.terminal import Rule, TerminalStore
from src.route.default_scheduler import DefaultScheduler, PointResult
from src.route.navigation import RouteInputReleaseError, RouteNavigationError, RoutePathBlocked
from src.super_queue.model import PRODUCTION, Member, Plan, Schedule
from src.super_queue.scheduler import Defer, Done, Entry, Yield
from src.super_queue.store import TimingStore, legacy_plans, load_plan, save_plan
from src.tasks.daily.daily_task_runner import DailyTaskRunner
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_inventory_task import HomeProductionTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.onetime.super_queue_task import SuperQueueTask
from src.tasks.queue_members import MemberSession, ReviewRequired, registered

ITEM = next(iter(ITEM_RECIPES))


class Sample(BaseGameTask):
    def __init__(self, executor, app):
        super().__init__(executor, app)
        self.name = "sample"
        self.config = {"count": 2}
        self.default_config = {"count": 1}
        self.ensure_main = Mock()
        self.run = Mock()


class QueueFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.timing = self.root / "timing.json"
        self.enterContext(patch("src.super_queue.store.QUEUE_TIMING_FILE", self.timing))
        self.home = TerminalStore(self.root / "home.json")
        self.enterContext(patch.object(accounts, "_STORE_PATH", str(self.root / "accounts.json")))
        self.enterContext(patch.object(accounts, "_LEGACY_STORE_PATH", str(self.root / "legacy.json")))
        self.enterContext(patch.object(accounts, "_CACHE_MTIME", accounts._UNSET))
        self.enterContext(patch.object(accounts, "_CACHE_DATA", accounts._new_store()))
        self.enterContext(patch("src.tasks.onetime.super_queue_task.terminal_store", self.home))
        self.enterContext(patch("src.gui.super_queue_tab.terminal_store", self.home))
        self.executor = Mock(current_task=None, current_job=None, exclusive_owner=None, paused=False, pause_start=None)
        self.executor.device_manager.config = {"preferred": "pc"}
        self.executor.trigger_tasks = []
        self.app = SimpleNamespace(tr=str)
        self.host: Any = SuperQueueTask(self.executor, self.app)
        self.host.sleep = Mock()
        self.host.ensure_main = Mock()
        self.child: Any = Sample(self.executor, self.app)
        self.production = HomeProductionTask(self.executor, self.app)
        self.executor.onetime_tasks = [self.host, self.child, self.production]
        self.executor.get_task_by_class.side_effect = {type(t): t for t in self.executor.onetime_tasks}.__getitem__
        self.member = Member("task", next(iter(registered(self.executor))), options={"count": 4})


class HostCase(QueueFixture):
    def test_standalone_switch_only_checks_actual_home_requests(self):
        daily = DailyTask(self.executor, self.app)
        daily.config = {**daily.default_config, "多账户模式": True, "账号列表": "a\na", "生成汇总文件": False}
        daily.login_flow = Mock(return_value=True)
        daily.ensure_main = Mock()
        daily.home_daily.run = Mock()
        daily.screenshot = Mock()
        with patch("src.tasks.account_session.terminal_store", self.home):
            with self.home.edit() as state:
                state.request(ITEM, 1)
            with self.assertRaises(RuntimeError):
                daily.run()
            daily.login_flow.assert_not_called()
            with self.home.edit() as state:
                state.cancel_pending()
            daily.run()
            daily.login_flow.assert_called_once_with("a")
            daily.home_daily.run.assert_called_once()
            self.assertEqual(daily.current_account_id, "")
            self.host._load(Plan())
            self.assertTrue(self.home.read().stale)

    def test_selection_checks_both_the_list_and_the_collapsed_account_field(self):
        task = DailyTask(self.executor, self.app)
        task.find_one = Mock(return_value="switch")
        task.is_loading_screen = Mock(return_value=False)
        task._has_login_out_button = Mock(side_effect=lambda f: f == "accepted")
        task.loop = Mock(
            side_effect=[["switch", "row"], ["switch", "row", "collapsed"], ["switch", "row", "collapsed", "accepted"]]
        )
        task.active_time = Mock(side_effect=range(0, 200, 2))
        task.box_of_screen = Mock()
        task.click_at_box = Mock()
        task.find_one.side_effect = lambda feature, frame, **_: None if frame == "accepted" else feature
        task.ocr = Mock(side_effect=[["a", "b"], ["a"], [], [], ["a"], [], ["selected"]])
        self.assertFalse(task.login_flow("a.b"))
        pattern = task.ocr.call_args.kwargs["match"]
        self.assertIsNone(pattern.search("axb"))
        self.assertIsNone(pattern.search("a.b2"))
        self.assertFalse(task.login_flow("a.b"))
        self.assertNotIn(FeatureList.login_in, [args.args[0] for args in task.click_at_box.call_args_list])
        self.assertTrue(task.login_flow("13800001111"))
        self.assertTrue(task.ocr.call_args.kwargs["match"].fullmatch("138****1111"))
        task.click_at_box.assert_called_with(FeatureList.login_in)

    def test_ready_board_uses_confirmed_card_and_does_not_replace_inventory(self):
        card = Order(ITEM, 1)
        with self.home.edit() as ledger:
            ledger.snapshot({})
            ledger.order({ITEM: 1}, kiln=False, followup=[card])
            ledger.stale = True
        self.host._load(Plan())

        def submit(*, planned, on_delivery, recheck):
            self.assertTrue(recheck)
            self.assertEqual(planned, [card])
            on_delivery(card)
            return BoardScan([], 1)

        with (
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
            patch("src.home.scheduler.HomeInventory.scan") as scan,
            patch("src.home.scheduler.TerminalRunner.advance") as advance,
        ):
            board.return_value.scan.side_effect = submit
            self.host._run_member(self.host.queue.acquire(PRODUCTION.id, time.time()))
            advance.assert_not_called()
            scan.assert_not_called()
        state = self.home.read()
        self.assertTrue(state.stale)
        self.assertFalse(state.pending)
        self.assertEqual(state.delivery_orders, [])
        self.assertEqual(state.delivered, {ITEM: 1})
        self.assertEqual(self.host.queue.state.history[PRODUCTION.id].blocked_until, 0)

    def test_unowned_nonempty_ledger_never_changes_owner_on_launch(self):
        for content in ("stock", "pending", "equipment", "rules"):
            with self.subTest(content=content):
                self.home.path.unlink(missing_ok=True)
                with self.home.edit() as state:
                    if content == "stock":
                        state.snapshot({ITEM: 1})
                    elif content == "pending":
                        state.request(ITEM, 1)
                    elif content == "equipment":
                        state.request_equipment(50016, 1)
                    elif content == "rules":
                        state.rules[ITEM] = Rule(1, 1)
                before = self.home.path.read_bytes()
                with self.assertRaises(ReviewRequired):
                    self.host._load(Plan(account="other"))
                self.assertEqual(self.home.path.read_bytes(), before)

    def test_registering_local_label_cannot_merge_conflicting_ledger_owners(self):
        uid = accounts.resolve_account_id("first", create_if_missing=True)
        with self.home.edit() as ledger:
            ledger.account = "first"
            ledger.rules[ITEM] = Rule(1, 2)
            ledger.saved_rules[uid] = {ITEM: Rule(3, 4)}
        before = self.home.path.read_bytes()
        with self.assertRaises(ReviewRequired):
            self.host._load(Plan(account="first"))
        self.assertEqual(self.home.path.read_bytes(), before)
        with self.home.edit() as ledger:
            ledger.saved_rules.clear()
        self.host._load(Plan(account="first"))
        self.assertEqual(self.home.read().account, uid)
        self.assertEqual(self.home.read().rules, {ITEM: Rule(1, 2)})

    def test_nested_account_config_is_scoped_to_executor_and_row(self):
        uid = accounts.resolve_account_id("first", create_if_missing=True)
        accounts.set_account_task_overrides(uid, "HomeDailyTask", {"自动孵化": True, "自动买种子": False})
        accounts.set_account_task_overrides(
            uid, "HomeHatchTask", {"孵化模式": "领取并补蛋", "选蛋策略": "按列表顺序", "允许特殊标志蛋": False}
        )
        accounts.set_account_task_overrides(uid, "SeedShopTask", {"红茄种子": False, "派派种子": True})
        home = HomeDailyTask(self.executor, self.app)
        incubator = HomeHatchTask(self.executor, self.app)
        shop = SeedShopTask(self.executor, self.app)
        self.executor.onetime_tasks.extend([home, incubator, shop])
        original = home.config = dict(home.default_config)
        incubator.config = {"允许特殊标志蛋": True}
        shop.config = {"红茄种子": True}
        home.ensure_main = Mock()
        home.ui_ensure = Mock(return_value=True)
        seen = []
        outside = []

        def incubate(*, shared_visit=False):
            self.assertFalse(shared_visit)
            self.assertEqual(incubator.config["选蛋策略"], "按列表顺序")
            seen.append((incubator.current_account_id, incubator.config["允许特殊标志蛋"]))
            viewer = Thread(
                target=lambda: outside.append(
                    (home.config, incubator.current_account_id, incubator.config["允许特殊标志蛋"])
                )
            )
            viewer.start()
            viewer.join()
            accounts.set_account_task_overrides(uid, "SeedShopTask", {"红茄种子": True})

        incubator.run = incubate
        shop.run = lambda: seen.append((shop.current_account_id, shop._requested()))
        m = Member("task", "src.tasks.onetime.home_daily_task.HomeDailyTask", options={"自动买种子": True})
        self.host._load(Plan((m,), account="first", production=False))
        self.assertEqual(self.home.read().account, uid)
        with patch("src.tasks.onetime.home_daily_task.claim_home"):
            incubator.ensure_main = shop.ensure_main = Mock()
            for target in ("harvest", "hatch", "seed"):
                run = self.host.queue.acquire(m.id, time.time())
                self.assertEqual(self.host.queue.action(run).target, target)
                self.host._run_member(run)
        self.assertNotIn(m.id, self.host.queue.state.runs)
        self.assertEqual(seen, [(uid, False), (uid, ["派派种子"])])
        self.assertEqual(outside, [(original, "", True)])
        self.assertIs(home.config, original)
        self.assertEqual(shop._requested(), ["红茄种子"])
        self.assertEqual(shop.current_account_id, "")

    def test_multi_account_rounds_are_detached_and_do_not_lock_future_launches(self):
        daily = DailyTask(self.executor, self.app)
        self.executor.onetime_tasks.append(daily)
        original = daily.config = {**daily.default_config, "账号列表": "a\nb\nc", "生成汇总文件": False}
        for name, enabled in (("plan", False), ("a", False), ("b", True), ("c", True)):
            accounts.set_account_task_overrides(
                name, "DailyTask", {"家园每日": enabled, "每日收菜": False, "多账户模式": False}
            )
        with self.home.edit() as ledger:
            ledger.account = accounts.account_key("plan")
            ledger.snapshot({ITEM: 9})
        daily.ensure_main = Mock()
        daily.screenshot = Mock()
        daily.login_flow = Mock(side_effect=[True, True, False])
        seen = []
        daily.home_daily.run = lambda **kwargs: seen.append((daily.current_user, "home"))
        daily.claim_daily.run = lambda **kwargs: seen.append((daily.current_user, "claim"))
        member = Member(
            "task",
            "src.tasks.onetime.daily_task.DailyTask",
            options={"多账户模式": True, "多账户独立配置": True, "每日收菜": True},
        )
        plan = Plan((member,), account="plan")
        self.host._load(plan)
        with self.assertRaisesRegex(RuntimeError, "未能确认切换账号"):
            ctx = MemberSession(self.host, self.host.queue, self.host.queue.acquire(member.id, time.time()))
            ctx.task()
        self.assertEqual(seen, [("a", "claim"), ("b", "home"), ("b", "claim")])
        self.assertIs(daily.config, original)
        self.assertEqual((daily.current_user, daily.current_account_id), ("", ""))
        self.assertTrue(self.home.read().stale)
        self.host._load(plan)
        self.assertFalse(self.host.queue.state.runs)
        with self.home.edit() as ledger:
            ledger.snapshot({ITEM: 4})
        self.assertEqual(self.home.read().stock[ITEM], 4)

    def test_multi_account_login_ends_only_the_current_dispatch(self):
        daily = DailyTask(self.executor, self.app)
        daily.config = {**daily.default_config, "多账户模式": True}
        daily.run = Mock(return_value=True)
        daily.ensure_main = Mock()
        self.executor.onetime_tasks.append(daily)
        member = Member("task", "src.tasks.onetime.daily_task.DailyTask")
        self.host.pending_plan = Plan((member, self.member), production=False)
        self.host.sleep.side_effect = AssertionError("unexpected second dispatch")
        self.host.run()
        daily.run.assert_called_once()
        self.child.run.assert_not_called()
        self.host.sleep.side_effect = None
        self.host.pending_plan = Plan((self.member,), production=False)
        self.host.trial = True
        self.host.run()
        self.child.run.assert_called_once()

    def test_materials_backoff_rechecks_only_the_missing_input_and_never_credits_unrelated_gains(self):
        with self.home.edit() as ledger:
            ledger.snapshot({})
            ledger.request(350000, 1)
        self.host._load(Plan())
        queue = self.host.queue
        with (
            patch("src.home.scheduler.TerminalRunner._read_inputs", side_effect=[{300000: 0}, {300000: 3}]) as read,
            patch("src.home.scheduler.TerminalRunner._index", autospec=True) as index,
            patch("src.home.scheduler.TerminalRunner._dispatch", return_value={}) as dispatch,
            patch("src.home.scheduler.HomeInventory.scan") as scan,
        ):
            index.side_effect = lambda runner, jobs: runner.locations.update({jobs[0].recipe.buildings[0]: [(0, None)]})
            self.host._run_member(queue.acquire(PRODUCTION.id, time.time()))
            dispatch.assert_not_called()
            due = queue.state.history[PRODUCTION.id].blocked_until
            self.assertIsNone(queue.select(due - 0.1, production=True))
            self.assertEqual(queue.select(due, production=True), PRODUCTION.id)
            # The second visit finds raw wood. Starting this job still requires a free slot.
            with patch("src.home.scheduler.TerminalRunner._wait_for_wave", return_value=Visit(check_at=due + 5)):
                dispatch.return_value = {"active": True}
                self.host._run_member(queue.acquire(PRODUCTION.id, due))
            dispatch.assert_called_once()
            self.assertEqual(dispatch.call_args.args[1], {300000: 3})
            self.assertEqual([c.args[1] for c in read.call_args_list], [{300000}, {300000}])
            scan.assert_not_called()
        self.assertEqual(self.home.read().pending[0].remaining, 1)
        self.assertFalse(self.home.read().stock)

    def test_blocked_route_respects_disabled_retries_without_leaving_pending_work(self):
        member = Member("route", "demo")
        self.host._load(Plan((member,), production=False))
        actions = []

        class Demo(DefaultScheduler):
            def begin_subroute(self, subroute, lap=1):
                pass

            def go_to_point(self, index, **kwargs):
                if index == 1:
                    raise RoutePathBlocked("blocked")

            def on_point(self, index, lap):
                actions.append(index)
                return PointResult.NEXT

        self.host.run_route = lambda route: Demo(self.host, route).run()
        q = self.host.queue
        with patch("src.tasks.onetime.super_queue_task.route_store") as store:
            store.load.return_value = SimpleNamespace(directory=self.root, runnable=True, points=[1, 2])
            self.host._run_member(q.acquire(member.id, time.time()))
        self.assertEqual(actions, [0])
        self.assertFalse(q.state.runs)
        self.assertEqual(q.state.history[member.id].result, "failed")
        self.assertIsNone(q.select(time.time()))

    def test_patrol_failure_checks_bond_after_cleanup_and_keeps_retry_budget(self):
        member = Member("patrol", "demo", retries=1)
        host = self.host
        host._load(Plan((member,), production=False))
        panel = cv2.imread(str(Path(__file__).resolve().parents[1] / "ok_templates/screenshot_20260925_001303.png"))
        self.assertIsNotNone(panel)
        host.next_frame = Mock(side_effect=[panel, object()])
        host.box_of_screen = lambda *bounds: bounds
        events = []

        def patrol(folder):
            try:
                raise RouteNavigationError("lost position")
            finally:
                events.append("released")

        host.run_patrol = patrol
        host.click = lambda box: events.append(box)
        run = host.queue.acquire(member.id, time.time())
        with patch("src.patrol.queue_adapter.patrol_store") as store:
            store.load.return_value = SimpleNamespace(directory=self.root, runnable=True)
            host._run_member(run)
        self.assertEqual(events, ["released", host.safe_box])
        self.assertEqual(host.next_frame.call_count, 2)
        self.assertEqual((run.phase, run.attempts), ("retry", 1))
        host.ensure_main.assert_called_once()

    def test_recovery_does_not_replay_a_task_or_disturb_protected_exits(self):
        host = self.host
        host.next_frame = Mock(return_value=object())
        host.click = Mock()
        host._load(Plan((self.member,), production=False))
        self.child.run.side_effect = TimeoutError()
        host._run_member(host.queue.acquire(self.member.id, time.time()))
        self.child.run.assert_called_once()
        host.next_frame.assert_called_once()
        host.click.assert_not_called()
        self.assertFalse(host.queue.state.runs)
        self.assertEqual(host.queue.state.history[self.member.id].result, "failed")

        for error in (TaskDisabledException, RouteInputReleaseError, ReviewRequired):
            with self.subTest(error=error):
                host._load(Plan((self.member,), production=False))
                self.child.run.side_effect = error("stop")
                with self.assertRaises(error):
                    host._run_member(host.queue.acquire(self.member.id, time.time()))
                host.next_frame.assert_called_once()

    def test_hidden_entries_and_unarmed_launch(self):
        names = [n for _, n in config["onetime_tasks"]]
        self.assertEqual(
            names[:10],
            [
                "DailyTask",
                "HomeDailyTask",
                "HomeHatchTask",
                "CommissionDailyTask",
                "ClaimDailyTask",
                "HomeOrderTask",
                "HomeProductionQueueTask",
                "SeedShopTask",
                "RunRouteTask",
                "RunPatrolTask",
            ],
        )
        self.assertEqual(names[16:18], ["SuperQueueTask", "HomeProductionTask"])
        self.assertEqual(list(registered(self.executor).values()), [self.child])
        for task in (self.host, self.production):
            with self.assertRaises(ValueError):
                task.run()
        self.host.ensure_main.assert_not_called()

    def test_task_config_isolated_and_failure_finishes_the_row(self):
        host = self.host
        original = self.child.config

        def work():
            self.assertEqual(self.child.config, {"count": 4})
            self.child.config["count"] = 99
            raise RuntimeError("no receipt")

        self.child.run.side_effect = work
        host._load(Plan((self.member,)))
        run = host.queue.acquire(self.member.id, time.time())
        host._run_member(run)
        self.assertIs(original, self.child.config)
        self.assertEqual(original, {"count": 2})
        self.assertNotIn("queue_context", vars(self.child))
        self.child.ensure_main.assert_called_once()
        self.assertFalse(host.queue.state.runs)
        self.assertEqual(host.queue.state.history[self.member.id].result, "failed")
        self.assertIsNone(host.queue.select(time.time()))

    def test_stopping_mid_task_then_launching_same_or_edited_plan_starts_fresh(self):
        other = Member("task", self.member.target, options={"count": 7})
        plan = Plan((self.member, other), production=False)
        seen = []

        def work():
            seen.append(self.child.config["count"])
            if len(seen) == 2:
                raise TaskDisabledException()

        self.child.run.side_effect = work
        self.host.pending_plan = plan
        with self.assertRaises(TaskDisabledException):
            self.host.run()
        self.assertFalse(self.host.snapshot.runs)
        self.assertEqual(self.host.snapshot.history[other.id].result, "stopped")
        self.assertEqual(self.host.snapshot.events[-1][1:3], [other.id, "stopped"])
        self.executor.device_manager.config["preferred"] = "other"
        for next_plan in (plan, Plan((other, self.member), production=False)):
            self.host.pending_plan = next_plan
            self.host.trial = True
            self.host.run()
        self.assertEqual(seen, [4, 7, 4, 7, 7, 4])
        self.assertEqual(self.host.snapshot.cycle, 1)
        self.assertFalse(self.timing.exists())

    def test_timed_occurrence_is_saved_before_the_task_runs_even_if_stopped(self):
        now = datetime(2026, 12, 15, 8, tzinfo=UTC).timestamp()
        timed = replace(self.member, schedule=Schedule())
        plan = Plan((timed,), offset=0, production=False)
        saved = []

        def interrupt():
            saved.append(TimingStore(plan).load()[timed.id].last_slot)
            raise TaskDisabledException()

        self.child.run.side_effect = interrupt
        self.host.loop = Mock(return_value=[None])
        self.host.pending_plan = plan
        with patch("time.time", return_value=now + 1), self.assertRaises(TaskDisabledException):
            self.host.run()
        self.assertEqual(saved, [now])
        self.host._load(plan)
        self.assertFalse(self.host.queue.state.runs)
        self.assertIsNone(self.host.queue.select(now + 300))
        self.assertEqual(self.host.queue.select(now + 86400), timed.id)

    def test_trial_ignores_and_preserves_formal_cooldown(self):
        member = replace(self.member, cooldown=3600)
        plan = Plan((member,), production=False)
        self.host._load(plan)
        self.host._run_member(self.host.queue.acquire(member.id, time.time()))
        before = self.timing.read_bytes()
        self.host.trial = True
        self.host.pending_plan = plan
        self.host.run()
        self.assertEqual(self.child.run.call_count, 2)
        self.assertEqual(self.timing.read_bytes(), before)
        self.host._load(plan)
        self.assertIsNone(self.host.queue.select(time.time()))

    def test_stale_stock_cannot_authorize_delivery_without_current_card_counts(self):
        card = Order(353016, 35)
        with self.home.edit() as state:
            state.snapshot({353016: 35})
            state.order({353016: 35}, kiln=False, followup=[card])
            state.stale = True
        self.host._load(Plan())
        with (
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
            patch("src.home.scheduler.HomeInventory.scan") as scan,
            patch("src.home.scheduler.TerminalRunner.advance", return_value=Visit(blocked=True)) as advance,
        ):
            board.return_value.scan.return_value = BoardScan([card], 0, {353016: 5})
            self.host._run_member(self.host.queue.acquire(PRODUCTION.id, time.time()))
            self.assertTrue(board.return_value.scan.call_args.kwargs["recheck"])
            self.assertEqual(advance.call_args.kwargs["counts"], {353016: 5})
            scan.assert_not_called()
        current = self.home.read()
        self.assertTrue(current.stale)
        self.assertEqual(current.stock[353016], 35)
        self.assertEqual(current.delivery[353016], 35)
        self.assertEqual(current.deliver_after, 1)

    def test_delivery_releases_only_acknowledged_cards_and_preserves_remaining_on_partial_result(self):
        card = Order(ITEM, 1)
        for submitted in range(3):
            with self.home.edit() as state:
                state.snapshot({ITEM: 2})
                state.order({ITEM: 2}, kiln=False, followup=[card, card])
            self.host._load(Plan())
            q = self.host.queue
            run = q.acquire(PRODUCTION.id, time.time())

            def scan(*, planned, on_delivery, recheck):
                self.assertTrue(recheck)
                self.assertEqual(planned, [card, card])
                self.assertEqual(self.home.read().deliver_after, 2)
                for _ in range(submitted):
                    on_delivery(card)
                if submitted < 2:
                    raise HomeReadError("Unreadable card")
                return BoardScan([], submitted)

            with patch("src.tasks.onetime.home_order_task.OrderBoard") as board:
                board.return_value.scan.side_effect = scan
                if submitted < 2:
                    with self.assertRaises(ReviewRequired):
                        self.host._run_member(run)
                else:
                    self.host._run_member(run)
                    self.assertFalse(q.state.runs)
            current = self.home.read()
            self.assertEqual(current.delivery[ITEM], 2 - submitted)
            self.assertEqual(current.delivery_orders, [card] * (2 - submitted))
            self.assertEqual(current.delivered[ITEM], submitted)
            self.assertEqual(current.deliver_after, 2 - submitted)
            if submitted:
                self.assertTrue(current.stale)

    def test_task_defer_wake_and_cooperative_skip(self):
        self.child.ensure_main_on_start = False
        self.child.run.side_effect = [Defer(time.time() + 60, {"pos": 5}), Done()]
        self.host._load(Plan((self.member,)))
        q = self.host.queue
        now = time.time()
        run = q.acquire(self.member.id, now)
        self.host._run_member(run)
        self.assertEqual(run.entry, Entry.WAKE)
        self.assertIsNone(q.select(now))
        self.host._run_member(q.acquire(self.member.id, now + 65))
        self.child.ensure_main.assert_not_called()
        self.assertFalse(q.state.runs)

        def work():
            ctx = self.child.queue_context
            self.host.skip_id = ctx.run.id
            self.assertTrue(ctx.boundary({"next": 3}))

        self.child.run.side_effect = work
        self.host._run_member(q.acquire(self.member.id, now + 80))
        self.assertFalse(q.state.runs)
        self.assertEqual(q.state.history[self.member.id].result, "skipped")

    def test_priority_order_keeps_its_mode_and_quantity_when_passed_to_terminal(self):
        item = next(iter(FOOD_PRIORITIES))
        order = Member("order", str(item), options={"quantity": 2})
        self.host.pending_plan = Plan((order,))
        self.host.trial = True
        self.host.run()
        (request,) = self.home.read().pending
        self.assertEqual((request.item, request.quantity, request.owner), (item, 2, order.id))
        with self.assertRaises(ValueError):
            Member("order", "-1")

    def test_trial_orders_persist_in_the_terminal_without_duplicate_requests(self):
        order = Member("order", str(ITEM))
        self.host._produce = Mock(return_value=Done())
        self.host.pending_plan = Plan((order,))
        self.host.trial = True
        self.host.run()
        self.host._produce.assert_not_called()
        self.host.ensure_main.assert_not_called()
        self.assertEqual(len(self.home.read().pending), 1)
        self.host.pending_plan = Plan((order,))
        self.host.sleep.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.host.run()
        self.host._produce.assert_called_once()
        s = self.host.snapshot
        self.assertEqual(len(self.home.read().pending), 1)
        self.assertFalse(s.runs)
        self.assertEqual(s.history[order.id].result, "pending")

    def test_real_single_account_daily_resumes_without_repeating_or_resetting_account(self):
        daily: Any = DailyTask(self.executor, self.app)
        original = daily.config = dict(daily.default_config)
        daily.ensure_main = Mock()
        daily.log_info = Mock()
        accounts = []
        from src.tasks.onetime.claim_daily_task import ClaimDailyTask

        home = HomeDailyTask(self.executor, self.app)
        home.config = {**home.default_config, "自动孵化": False}
        home.ensure_main = Mock()
        home.ui_ensure = Mock(return_value=True)
        home.claim = Mock(side_effect=lambda: accounts.append(home.current_account_id))
        claim = ClaimDailyTask(self.executor, self.app)
        claim.config = dict(claim.default_config)
        claim.ensure_main = Mock()
        claim.ui_ensure = Mock(return_value=True)
        claim.claim_mail = Mock(side_effect=lambda: accounts.append(claim.current_account_id))
        claim.claim_shop = Mock()
        claim.claim_active = Mock()
        claim.claim_big_month_card = Mock()
        self.executor.onetime_tasks.extend([daily, home, claim])
        member = Member("task", "src.tasks.onetime.daily_task.DailyTask", options={"每日收菜": True})
        self.host._load(Plan((member,), production=False, account="first"))
        q = self.host.queue
        with (
            patch("src.tasks.onetime.daily_task.create_task_summary_report") as report,
        ):
            run = q.acquire(member.id, time.time())
            self.host._run_member(run)
            self.assertEqual(accounts, ["first"])
            self.assertEqual(q.state.runs[member.id].id, run.id)
            for step in ("mail", "shop", "activity", "monthly"):
                report.assert_not_called()
                action = q.acquire(member.id, time.time())
                self.assertEqual(q.action(action).target, step)
                self.host._run_member(action)
            report.assert_called_once()
            self.assertEqual(report.call_args.args[2]["per_round"][0]["success"], ["家园每日", "每日收菜"])
        home.claim.assert_called_once()
        claim.claim_mail.assert_called_once()
        self.assertEqual((home.current_account_id, claim.current_account_id), ("", ""))
        self.assertEqual(accounts, ["first", "first"])
        self.assertEqual(q.state.history[member.id].result, "done")
        self.assertIs(daily.config, original)
        self.assertFalse(daily.config["每日收菜"])
        self.assertEqual(daily.current_account_id, "")

    def test_daily_returns_after_one_confirmed_step_and_restores_subtasks(self):
        self.child.config = {"a": True, "b": True}
        a, b = Mock(), Mock()
        host = self.host
        host._load(Plan((self.member,)))
        q = host.queue
        run = q.acquire(self.member.id, time.time())
        session = MemberSession(host, q, run)
        session.should_yield = Mock(return_value=True)
        self.child.queue_context = session
        DailyTaskRunner(self.child, [("a", a), ("b", b)]).run()
        a.assert_called_once()
        b.assert_not_called()
        assert isinstance(session.result, Yield)
        q.apply(run, session.result, time.time())
        self.child.queue_context = MemberSession(host, q, q.acquire(self.member.id, time.time()))
        runner = DailyTaskRunner(self.child, [("a", a), ("b", b)])
        runner.run()
        a.assert_called_once()
        b.assert_called_once()
        self.assertEqual(runner.task_status["success"], ["a", "b"])

    def test_member_timeout_uses_active_time(self):
        host = self.host
        host.active_time = Mock(return_value=0)
        host._load(Plan((self.member,)))
        q = host.queue
        run = q.acquire(self.member.id, time.time())
        ctx = MemberSession(host, q, run)
        host.active_time.return_value = 905
        with self.assertRaises(TimeoutError):
            ctx.check()
        self.assertEqual(run.active, 905)

    def test_equipment_blocks_multi_account_daily_without_scheduling_production(self):
        self.executor.onetime_tasks.append(DailyTask(self.executor, self.app))
        member = Member("task", "src.tasks.onetime.daily_task.DailyTask", options={"多账户模式": True})
        self.host._load(Plan((member,), production=True, account="first"))
        with self.home.edit() as state:
            state.account = "first"
            state.request_equipment(50016, 3)
        self.assertFalse(self.host._check_home())
        self.assertIn(member.id, self.host.blocked)
        with self.home.edit() as state:
            req = state.equip_requests[0]
            req.baseline, req.current, req.checked, req.done = 10, 11, True, 1
        self.assertFalse(self.host._check_home())
        self.assertIn(member.id, self.host.blocked)
        with self.home.edit() as state:
            state.cancel_pending()
        self.host._check_home()
        self.assertNotIn(member.id, self.host.blocked)

    def test_account_mismatch_leaves_old_ledger_intact(self):
        with self.home.edit() as state:
            state.account = "a"
            state.request(ITEM, 1)
        with self.assertRaises(ReviewRequired):
            self.host._load(Plan(production=True, account="b"))
        self.assertEqual(self.home.read().account, "a")
        self.assertEqual(len(self.home.read().pending), 1)
        self.host.ensure_main.assert_not_called()

    def test_missing_route_is_isolated_and_later_tasks_continue(self):
        invalid = Member("route", "not-found")
        self.host._load(Plan((invalid, self.member)))
        q = self.host.queue
        with patch("src.tasks.onetime.super_queue_task.route_store") as store:
            store.load.side_effect = FileNotFoundError()
            self.host._run_member(q.acquire(invalid.id, time.time()))
        self.assertTrue(q.state.history[invalid.id].isolated)
        self.assertEqual(q.select(time.time()), self.member.id)
        self.host.ensure_main.assert_not_called()

    def test_yielded_or_deferred_member_is_discarded_on_stop(self):
        for outcome in (Yield({"next": 3}), Defer(time.time() + 3600, {"pos": 7})):
            with self.subTest(result=outcome):
                plan = Plan((self.member,), production=False)
                self.child.run.return_value = outcome
                self.host.pending_plan = plan
                self.host.sleep.side_effect = TaskDisabledException()
                with self.assertRaises(TaskDisabledException):
                    self.host.run()
                self.assertFalse(self.host.snapshot.runs)
                self.host._load(plan)
                q = self.host.queue
                fresh = q.acquire(self.member.id, time.time())
                self.assertEqual(fresh.entry, Entry.START)
                self.assertEqual(fresh.checkpoint, {})
                self.assertFalse(fresh.attempts)

    def test_route_records_subroute_before_retry_without_automatic_preemption(self):
        route = Member("route", "a")
        self.host._load(Plan((route,)))
        q = self.host.queue
        r = q.acquire(route.id, time.time())
        first = MemberSession(self.host, q, r)
        s: Any = object.__new__(DefaultScheduler)
        s.task = self.host
        s.route = SimpleNamespace(subroutes=[SimpleNamespace(points=[1]), SimpleNamespace(points=[2])])
        self.enterContext(patch("src.route.default_scheduler._route_subroutes", return_value=s.route.subroutes))
        s.begin_subroute = Mock()
        s.go_to_point = Mock(side_effect=[None, RouteNavigationError("lost position"), None])
        self.host.queue_context = first
        with self.assertRaises(RouteNavigationError):
            s.run()
        self.assertIsNone(first.result)
        self.assertEqual(r.checkpoint, {"next_subroute": 1})
        q.fail(r, time.time(), "lost position")
        self.host.queue_context = MemberSession(self.host, q, q.acquire(route.id, r.due))
        s.run()
        self.assertEqual([c.args[0] for c in s.go_to_point.call_args_list], [0, 1, 1])
        self.assertEqual(r.checkpoint, {"next_subroute": 2})

    def test_paused_or_stopped_cannot_advance_at_boundary(self):
        self.host._load(Plan((self.member,)))
        self.host._paused = True
        self.executor.sleep.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.host._dispatch()
        self.child.run.assert_not_called()

    def test_legacy_import_survives_bad_files_plans_and_empty_editor_rows(self):
        route = self.root / "RunRouteTask.json"
        route.write_text(json.dumps({"路线队列": ["valid", "", None, "valid"]}))
        named = self.root / "named.json"
        named.write_text(json.dumps({"": {}, "bad": {"queue": 1}, "usable": {"queue": ["missing"]}}))
        broken = self.root / "bad.json"
        broken.write_text("[")
        files = (route, named, broken)
        before = [f.read_bytes() for f in files]
        skipped = []
        plans = dict(legacy_plans(self.root, broken, named, skipped=skipped))
        self.assertEqual([m.target for m in plans["路线队列 · RunRouteTask.json"].members], ["valid", "valid"])
        self.assertEqual(plans["巡游队列 · usable"].members[0].target, "missing")
        self.assertEqual(len(skipped), 5)
        self.assertEqual(before, [f.read_bytes() for f in files])

    def test_legacy_import_preserves_order_and_source(self):
        old = self.root / "RunPatrolTask.json"
        old.write_text(json.dumps({"巡游队列": ["a", "b", "a"]}))
        before = old.read_bytes()
        plans = list(legacy_plans(self.root, self.root / "r", self.root / "p"))
        self.assertEqual([m.target for m in plans[0][1].members], ["a", "b", "a"])
        self.assertEqual(plans, list(legacy_plans(self.root, self.root / "r", self.root / "p")))
        self.assertEqual(before, old.read_bytes())


class GuiCase(QueueFixture):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication(["queue", "-platform", "offscreen"])

    def close_tab(self, tab):
        # CustomTab installs an application-wide touch filter. Destroy its owner
        # while the Python wrapper and this test's executor are still alive.
        tab.close()
        tab.deleteLater()
        self.qt_app.sendPostedEvents(tab, QEvent.Type.DeferredDelete)

    def setUp(self):
        super().setUp()
        with patch("ok.core.start_controller.Handler"):
            self.controller: Any = StartController({}, Event())
        self.app.start_controller = self.controller
        self.enterContext(patch.object(og, "app", self.app))
        self.enterContext(patch.object(og, "executor", self.executor))
        self.tab = SuperQueueTab(self.root / "plans.json")
        self.tab.executor = self.executor
        self.tab.resize(920, 650)
        self.tab.show()
        self.addCleanup(self.close_tab, self.tab)
        self.tab.set_plan(
            Plan((self.member, Member("order", str(ITEM)), Member("patrol", "missing", schedule=Schedule())))
        )

    def test_account_editor_only_persists_changes_for_the_edited_account(self):
        from ok.ui.qt.tasks import config_form

        from src.patches import cascade_dropdown_patch

        self.enterContext(patch.object(config_form, "config_editor", config_form.config_editor))
        self.enterContext(
            patch.object(config_form.ConfigForm, "_init_config_content", config_form.ConfigForm._init_config_content)
        )
        self.enterContext(patch.object(cascade_dropdown_patch, "_PATCH_INSTALLED", False))
        cascade_dropdown_patch.install_cascade_dropdown_patch()
        accounts.sync_account_list_text("first\nsecond")
        daily = DailyTask(self.executor, self.app)
        daily.config = dict(daily.default_config)
        self.executor.onetime_tasks.append(daily)
        tab = AccountConfigTab()
        self.addCleanup(self.close_tab, tab)
        tab.executor = self.executor
        tab.sync_from_source()
        self.assertIs(tab.current_task, daily)
        tab.account_selector.setCurrentIndex(1)
        self.assertEqual(accounts.list_accounts(), [])
        config = tab.current_virtual_config
        assert config is not None
        self.assertNotIn("多账户模式", config)
        config["委托每日"] = True
        tab.account_selector.setCurrentIndex(0)
        self.assertFalse(daily.config["委托每日"])
        self.assertEqual(accounts.get_account_task_overrides("first", "DailyTask"), {})
        self.assertTrue(accounts.get_account_task_overrides("second", "DailyTask")["委托每日"])

    def test_terminal_targets_include_game_priorities(self):
        choices = self.tab.choices("order")
        for key, mode in FOOD_PRIORITIES.items():
            self.assertIn("优先高品质食材" if mode == "high" else "优先低品质食材", choices[str(key)])

    def test_failed_trial_does_not_block_the_next_plan(self):
        self.host.trial = True
        self.host.pending_plan = Plan((self.member,), production=False)
        self.child.run.side_effect = RuntimeError("failed")
        self.host.run()
        self.child.run.assert_called_once()
        self.tab._tick()
        assert self.tab.preview is not None
        self.assertEqual(self.tab.preview.history[self.member.id].result, "failed")
        self.assertTrue(self.tab.start.isEnabled())
        self.assertTrue(self.tab.trial.isEnabled())
        self.tab.set_plan(Plan((Member("route", "other"),), production=False))
        for button in (self.tab.start, self.tab.trial):
            button.click()
            self.assertEqual(self.host.pending_plan, self.tab.plan)
            self.assertIsNone(self.tab.preview)
            self.tab.stop.click()

    def test_trial_shows_the_result_without_setting_a_cooldown(self):
        member = Member("task", self.member.target, cooldown=3600)
        self.tab.set_plan(Plan((member,), production=False))
        self.host.pending_plan = self.tab.plan
        self.host.trial = True
        self.host.run()
        self.tab._tick()
        for page, status in (("active", "已完成"), ("loop", "—")):
            self.tab.tabs.set_current(page)
            due = self.tab.table.item(0, 4)
            result = self.tab.table.item(0, 5)
            assert due is not None and result is not None
            self.assertEqual((due.text(), result.text()), ("—", status))
        self.assertFalse(self.timing.exists())

    def test_editor_previews_next_due_time_from_saved_history(self):
        now = datetime(2026, 12, 15, 8, tzinfo=UTC).timestamp()
        timed = replace(self.member, schedule=Schedule())
        interval = Schedule("interval", "08:00", "2026-12-15", interval=60)
        cooling = Member("task", self.member.target, schedule=interval, cooldown=610)
        loop = Member("task", self.member.target, cooldown=600)
        plan = Plan((timed, cooling, loop), offset=0, production=False)
        with patch("time.time", return_value=now):
            self.host._load(plan)
            for row in plan.members:
                self.host._run_member(self.host.queue.acquire(row.id, now))
        with patch("time.time", return_value=now + 300):
            self.tab.set_plan(plan)
            for page, index, delay in (("timed", 0, 86400), ("timed", 1, 660), ("loop", 0, 600)):
                self.tab.tabs.set_current(page)
                due = self.tab.table.item(index, 4)
                status = self.tab.table.item(index, 5)
                assert due is not None and status is not None
                self.assertEqual(due.text(), time.strftime("%m-%d %H:%M:%S", time.localtime(now + delay)))
                self.assertIn(time.strftime("%m-%d %H:%M:%S", time.localtime(now)), status.text())

    def test_old_runtime_files_are_ignored_and_untouched(self):
        from contextlib import chdir

        self.enterContext(chdir(self.root))
        folder = self.root / "user_data" / "super_queue"
        folder.mkdir(parents=True)
        files = ("runtime.json", "runtime.previous.json", "runtime.trial.json", "runtime.hold")
        for name in files:
            (folder / name).write_bytes(b"old state")
        self.tab.set_plan(Plan((self.member,), production=False))
        self.tab.start.click()
        self.assertEqual(self.host.pending_plan, self.tab.plan)
        self.tab.stop.click()
        self.host.pending_plan = self.tab.plan
        self.host.trial = True
        self.host.run()
        self.child.run.assert_called_once()
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, dict.fromkeys(files, b"old state"))

    def test_rebinding_requires_explicit_confirmation_and_a_settled_terminal(self):
        with self.home.edit() as state:
            state.account = "first"
            state.snapshot({ITEM: 8})
            state.rules[ITEM] = Rule(5, 10)
            state.request(ITEM, 1)
        with patch("src.gui.super_queue_tab.Dialog.exec", return_value=True) as confirm:
            with self.assertRaises(ValueError):
                self.tab._rebind("second")
            self.assertEqual(self.home.read().account, "first")
            with self.home.edit() as state:
                state.cancel_pending()
            confirm.return_value = False
            self.assertFalse(self.tab._rebind("second"))
            self.assertEqual(self.home.read().stock[ITEM], 8)
            confirm.return_value = True
            self.assertTrue(self.tab._rebind("second"))
        changed = self.home.read()
        self.assertEqual(changed.account, "second")
        self.assertFalse(changed.stock)
        self.assertTrue(changed.stale)
        self.assertEqual(changed.rules, {})
        self.assertEqual(changed.saved_rules["first"], {ITEM: Rule(5, 10)})
        # A local label may be registered while its rules are inactive.
        uid = accounts.resolve_account_id("first", create_if_missing=True)
        with patch("src.gui.super_queue_tab.Dialog.exec", return_value=True):
            self.assertTrue(self.tab._rebind("first"))
        self.assertEqual(self.home.read().account, uid)
        self.assertFalse(self.home.read().saved_rules)
        self.assertEqual(self.home.read().rules, {ITEM: Rule(5, 10)})

    def test_cancel_editor_then_launch_queue(self):
        from ok.ui.qt.tasks.tasks_page import stop_task

        from src.gui.route_tab import start_single_route

        start_single_route(self.host, self.tab, "example")
        self.assertTrue(self.controller.is_task_pending(self.host))
        stop_task(self.host)
        self.tab.start.click()
        self.assertTrue(self.controller.is_task_pending(self.host))
        self.assertEqual(self.host.pending_plan, self.tab.plan)
        self.assertIsNone(self.host.single_route_key)
        self.assertTrue(self.tab.stop.isEnabled())
        self.tab.stop.click()

    def test_launch_once_cancel_pending_and_conflict(self):
        self.tab.start.click()
        self.tab.start.click()
        self.assertTrue(self.controller.is_task_pending(self.host), self.tab.message.text())
        self.controller.handler.post.assert_called_once()
        self.assertTrue(self.tab.stop.isEnabled())
        self.tab.stop.click()
        self.assertFalse(self.controller.is_task_pending(self.host))
        self.assertIsNone(self.host.pending_plan)
        self.production._enabled = True
        self.tab.start.click()
        self.assertFalse(self.controller.is_task_pending(self.host))

    def test_table_uses_themed_header_and_numbered_rows_without_select_all_corner(self):
        self.addCleanup(theme.set_theme, theme.mode)
        theme.install(self.tab)
        self.addCleanup(theme.uninstall, self.tab)
        table = self.tab.table
        for mode in (Theme.DARK, Theme.LIGHT):
            theme.set_theme(mode)
            for page in ("loop", "timed", "active", "events"):
                with self.subTest(theme=mode, page=page):
                    self.tab.tabs.set_current(page)
                    self.qt_app.processEvents()
                    self.assertFalse(table.isCornerButtonEnabled())
                    self.assertTrue(table.verticalHeader().isHidden())
                    image = table.grab().toImage()
                    self.assertEqual(
                        image.pixelColor(QPoint(11, 6) * image.devicePixelRatio()), theme.color("surface_alt")
                    )
                    for row in range(table.rowCount()):
                        number = table.item(row, 0)
                        assert number is not None
                        self.assertEqual(number.text(), str(row + 1))
        self.tab.tabs.set_current("loop")
        table.setCurrentCell(1, 0)
        self.assertEqual(self.tab._key(), self.tab.plan.members[1].id)

    def test_edit_two_lanes_and_member_validation(self):
        self.assertEqual(self.tab.table.rowCount(), 2)
        self.tab.copy.click()
        self.assertEqual(len({m.id for m in self.tab.plan.members}), 4)
        self.tab.down.click()
        self.assertEqual(self.tab.plan.members[1].kind, "order")
        self.tab.remove.click()
        self.assertEqual(len(self.tab.plan.members), 3)
        self.tab.tabs.set_current("timed")
        self.assertEqual(self.tab.table.rowCount(), 1)
        row = self.tab.table.item(0, 1)
        assert row is not None
        self.assertIn("missing", row.text())
        dlg = MemberDialog(self.tab, self.member)
        self.addCleanup(dlg.deleteLater)
        dlg.open()
        dlg.options.setPlainText('{"bad":1}')
        dlg.tabs.set_current("schedule")
        self.qt_app.sendEvent(dlg, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
        self.assertTrue(dlg.isVisible())
        self.assertTrue(dlg.error.isVisible())
        self.assertTrue(dlg.options.isVisible())
        dlg.options.setPlainText('{"count":7}')
        self.assertFalse(dlg.error.isVisible())
        dlg.tabs.set_current("schedule")
        dlg.mode.setCurrentIndex(dlg.mode.findData("weekly"))
        self.assertTrue(dlg.weekday.isVisible())
        self.assertFalse(dlg.date.isVisible())
        dlg.ok_button.click()
        self.assertTrue(dlg.result())
        assert dlg.member and dlg.member.schedule
        self.assertEqual(dlg.member.id, self.member.id)
        self.assertEqual(dlg.member.schedule.mode, "weekly")
        self.assertEqual(dlg.member.options, {"count": 7})

    def test_add_member_pages_follow_dialog_theme(self):
        self.addCleanup(theme.set_theme, theme.mode)
        key = "12345678-1234-5678-9abc-123456789abc"
        with patch("src.gui.super_queue_tab._folders", return_value={key: "测试路线"}):
            dlg = MemberDialog(self.tab, timed=True)
        self.addCleanup(dlg.deleteLater)
        dlg.open()
        self.assertFalse(dlg.hint.isVisible())
        self.assertEqual(dlg.target.currentText(), "测试路线")
        self.assertEqual(dlg.target.toolTip(), key)
        for mode in (Theme.DARK, Theme.LIGHT):
            theme.set_theme(mode)
            for tab, field in (("member", dlg.target), ("strategy", dlg.cooldown), ("schedule", dlg.clock)):
                with self.subTest(theme=mode, tab=tab):
                    dlg.tabs.item(tab).click()
                    self.qt_app.processEvents()
                    self.assertTrue(field.isVisible())
                    image = dlg.panel.grab().toImage()
                    point = dlg.pages.stack.mapTo(dlg.panel, QPoint(2, 2))
                    self.assertEqual(image.pixelColor(point * image.devicePixelRatio()), theme.color("surface_alt"))
            label = dlg.form.labelForField(dlg.target)
            assert label is not None
            self.assertEqual(label.palette().windowText().color(), theme.color("text"))
        dlg.mode.setCurrentIndex(dlg.mode.findData("interval"))
        dlg.interval.setValue(90)
        self.qt_app.sendEvent(dlg, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
        self.assertTrue(dlg.result())
        assert dlg.member and dlg.member.schedule
        self.assertEqual(dlg.member.target, key)
        self.assertEqual(dlg.member.schedule.interval, 90)

    def test_add_member_resizes_for_optional_fields_and_scrolls_in_small_window(self):
        with patch("src.gui.super_queue_tab._folders", side_effect=[{}, {"patrol": "巡游"}]):
            dlg = MemberDialog(self.tab)
            self.addCleanup(dlg.deleteLater)
            dlg.open()
            self.assertTrue(dlg.hint.isVisible())
            self.assertFalse(dlg.ok_button.isEnabled())
            dlg.kind.setCurrentIndex(dlg.kind.findData("patrol"))
            self.assertTrue(dlg.ok_button.isEnabled())
            self.assertFalse(dlg.hint.isVisible())
        dlg.kind.setCurrentIndex(dlg.kind.findData("order"))
        self.qt_app.processEvents()
        self.assertTrue(dlg.kiln.isVisible())
        self.assertLess(dlg.quantity.geometry().bottom(), dlg.kiln.y())
        dlg.kind.setCurrentIndex(dlg.kind.findData("task"))
        self.qt_app.processEvents()
        self.assertTrue(dlg.options.isVisible())
        self.assertFalse(dlg.kiln.isVisible())
        self.assertEqual(dlg.pages.verticalScrollBar().maximum(), 0)
        self.assertLess(dlg.options.geometry().bottom(), dlg.enabled.y())
        self.tab.resize(600, 450)
        self.qt_app.processEvents()
        self.assertTrue(dlg.rect().contains(dlg.panel.geometry()))
        self.assertGreater(dlg.pages.verticalScrollBar().maximum(), 0)
        self.assertLess(dlg.pages.geometry().bottom(), dlg.ok_button.y())
        dlg.pages.verticalScrollBar().setValue(100)
        dlg.tabs.set_current("schedule")
        self.assertEqual(dlg.pages.verticalScrollBar().value(), 0)
        self.assertTrue(dlg.mode.isVisible())
        self.assertFalse(dlg.clock.isVisible())

    def test_production_defaults_on_but_respects_saved_opt_out_and_trial(self):
        self.assertTrue(self.tab.plan.production)
        self.tab.trial.click()
        self.host._load(self.host.pending_plan)
        trial = self.host.queue.state.plan
        self.assertFalse(trial.production)
        self.assertEqual(trial.members, self.tab.plan.members[:2])
        self.tab.stop.click()
        self.assertTrue(self.tab.plan.production)
        save_plan("manual", Plan(production=False), self.tab.plans)
        self.tab.set_plan(load_plan("manual", self.tab.plans))
        self.assertFalse(self.tab.plan.production)

    def reopen_tab(self):
        tab = SuperQueueTab(self.tab.plans)
        self.addCleanup(self.close_tab, tab)
        tab.executor = self.executor
        tab.show()
        return tab

    def test_reopen_restores_last_saved_or_opened_plan_without_starting(self):
        saved = self.tab.plan
        other = Plan((self.member,), production=False)
        save_plan("夜间", other, self.tab.plans)
        with patch("src.gui.super_queue_tab.choose_plan_name", return_value="日常"):
            self.tab._save()
        self.tab.copy.click()
        self.tab.hide()
        self.tab.show()
        self.assertEqual(len(self.tab.plan.members), len(saved.members) + 1)
        tab = self.reopen_tab()
        self.assertEqual((tab.title.text(), tab.plan), ("日常", saved))
        self.assertEqual(tab.table.rowCount(), 2)

        before = self.tab.plans.read_bytes()
        with patch("src.gui.super_queue_tab.choose_plan_name", return_value="夜间"):
            self.tab._open()
        with (
            patch("src.gui.super_queue_tab.choose_plan_name", return_value="日常"),
            patch("src.gui.super_queue_tab.confirm_overwrite", return_value=False),
        ):
            self.tab._save()
        tab = self.reopen_tab()
        self.assertEqual((tab.title.text(), tab.plan), ("夜间", other))
        self.assertEqual(self.tab.plans.read_bytes(), before)
        self.assertIsNone(self.host.pending_plan)
        self.controller.handler.post.assert_not_called()

    def test_missing_or_invalid_last_plan_falls_back_to_new_plan(self):
        with patch("src.gui.super_queue_tab.choose_plan_name", return_value="日常"):
            self.tab._save()
        for data in ('{"日常": {}}', "{", "{}"):
            with self.subTest(data=data):
                self.tab.plans.write_text(data, encoding="utf-8")
                tab = self.reopen_tab()
                self.assertEqual(tab.title.text(), "新方案")
                self.assertFalse(tab.plan.members)
                self.assertEqual(self.tab.plans.read_text(encoding="utf-8"), data)

    def test_bad_selection_can_be_replaced_and_imported_drafts_do_not_change_it(self):
        plan = self.tab.plan
        save_plan("日常", plan, self.tab.plans)
        selection = queue_selection_file(self.tab.plans)
        selection.write_text('{"plan": []}', encoding="utf-8")
        tab = self.reopen_tab()
        self.assertEqual(tab.title.text(), "新方案")
        with patch("src.gui.super_queue_tab.choose_plan_name", return_value="日常"):
            tab._open()
        tab.set_plan(Plan())
        draft = Plan((self.member,), production=False)
        with (
            patch("src.gui.super_queue_tab.legacy_presets", return_value=[("旧路线", draft)]),
            patch("src.gui.super_queue_tab.choose_plan_name", return_value="旧路线"),
            patch("src.gui.super_queue_tab.Dialog.exec", return_value=True),
        ):
            tab._import()
        self.assertEqual(tab.title.text(), "旧路线")
        self.assertEqual(tab.plan, draft)
        self.assertEqual(self.reopen_tab().plan, plan)

    def test_overwrite_confirmation_and_failed_save_leave_file_unchanged(self):
        path = self.tab.plans
        original = Plan()
        save_plan("a", original, path)
        with (
            patch("src.gui.super_queue_tab.choose_plan_name", return_value="a"),
            patch("src.gui.super_queue_tab.confirm_overwrite", return_value=False),
        ):
            self.tab._save()
        self.assertEqual(load_plan("a", path), original)
        with patch("src.core.queue_plans.os.replace", side_effect=OSError), self.assertRaises(OSError):
            save_plan("a", self.tab.plan, path, overwrite=True)
        self.assertEqual(load_plan("a", path), original)
