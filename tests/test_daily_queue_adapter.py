"""Run daily presets through the queue with isolated account, timing and report storage."""

from datetime import datetime
from itertools import count
from unittest.mock import Mock, call, patch

from ok import CannotFindException, TaskDisabledException, WaitFailedException

from src.data.feature_list import FeatureList as F
from src.data.home_replenishment import AUTO_KEY
from src.data.page import page_main
from src.home.hatch_config import MODE, ORDERED, REFILL, SPECIAL, STRATEGY
from src.home.orders.board import BoardScan
from src.home.planner import Order
from src.home.scheduler import Visit
from src.super_queue.model import Member, Plan, Schedule
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from tests.test_super_queue_host import QueueFixture
from tests.test_terminal_dispatch import BOARD, WOOD, TerminalQueueFixture


class DailyQueueFixture(QueueFixture):
    def setUp(self):
        super().setUp()
        self.host.loop = Mock(return_value=range(32))

    def make(self, cls):
        task = cls(self.executor, self.app)
        task.config = dict(task.default_config)
        task.ensure_main = Mock()
        task.ui_ensure = Mock(return_value=True)
        task.screenshot = Mock()
        self.executor.onetime_tasks.append(task)
        return task


class DailyQueueTests(DailyQueueFixture):
    def setUp(self):
        super().setUp()
        self.report = self.enterContext(patch("src.tasks.onetime.daily_task.create_task_summary_report"))
        self.daily = self.make(DailyTask)
        self.commission = self.make(CommissionDailyTask)
        self.actions = Mock()
        self.commission.run_once = self.actions.battle
        claims = self.make(ClaimDailyTask)
        claims.claim_mail = self.actions.mail
        claims.claim_shop = self.actions.shop
        claims.claim_active = self.actions.activity
        claims.claim_big_month_card = self.actions.monthly

    def test_daily_runs_all_selected_steps_in_order_and_reports_once(self):
        garden = self.make(HomeDailyTask)
        garden.config["自动添加种子"] = True
        garden.claim = self.actions.harvest
        garden.add_seeds = self.actions.add
        self.make(HomeHatchTask).run = self.actions.hatch
        self.make(HomeOrderTask).run = self.actions.orders
        seed = self.make(SeedShopTask)
        seed.config["红茄种子"] = True
        seed.run = self.actions.buy
        with self.home.edit() as state:
            state.request_equipment(50016, 6)
        self.daily.config.update(dict.fromkeys(self.daily.summary_sections, True))
        self.commission._get_power = Mock(side_effect=[120, 30, 30, 0])
        self.actions.produce.return_value = Visit(progressed=True)
        with patch("src.home.scheduler.TerminalRunner.replenish_once", self.actions.produce):
            self.daily.run()

        self.assertEqual(
            self.actions.mock_calls,
            [
                call.hatch(),
                call.produce(),
                call.orders(),
                call.battle(),
                call.battle(),
                call.mail(),
                call.shop(),
                call.activity(),
                call.monthly(),
                call.buy(),
                call.harvest(),
                call.add(),
            ],
        )
        garden.ensure_main.assert_called_once_with(time_out=90)
        garden.ui_ensure.assert_called_once_with(page_main)
        self.report.assert_called_once()
        summary = self.report.call_args.args[2]
        self.assertEqual(
            summary["success"], ["自动孵化", AUTO_KEY, "一键家园订单", "委托每日", "每日收菜", "自动买种子", "家园每日"]
        )
        self.assertEqual(summary["status"], "完成")
        self.assertIsNone(self.host.preset_owner)

    def test_default_daily_shares_home_from_hatching_through_harvest(self):
        hatch = self.make(HomeHatchTask)
        garden = self.make(HomeDailyTask)
        garden.claim = self.actions.harvest
        with patch("src.home.hatch.HatchCollector._scan", self.actions.hatch):
            self.daily.run()

        self.assertEqual(self.actions.mock_calls, [call.hatch(), call.harvest()])
        hatch.ensure_main.assert_called_once_with(time_out=90)
        hatch.ui_ensure.assert_not_called()
        garden.ensure_main.assert_not_called()
        garden.ui_ensure.assert_called_once_with(page_main)
        self.assertEqual(self.report.call_args.args[2]["success"], ["自动孵化", "家园每日"])

    def test_home_follows_rewards_when_shopping_is_disabled(self):
        self.daily.config.update({"自动孵化": False, "每日收菜": True})
        garden = self.make(HomeDailyTask)
        garden.config["自动添加种子"] = True
        garden.claim = self.actions.harvest
        garden.add_seeds = self.actions.add
        self.daily.run()

        self.assertEqual(
            self.actions.mock_calls,
            [call.mail(), call.shop(), call.activity(), call.monthly(), call.harvest(), call.add()],
        )
        self.assertEqual(self.report.call_args.args[2]["success"], ["每日收菜", "家园每日"])

    def test_final_timing_error_preserves_daily_summary_without_opening_or_replay(self):
        from src.workshop.store import atomic_write

        self.make(HomeHatchTask).run = self.actions.hatch
        row = Member(
            "task",
            f"{DailyTask.__module__}.DailyTask",
            options={"家园每日": False, "自动打开汇总文件": True, "生成汇总文件": True},
            cooldown=600,
        )
        self.host.pending_plan = Plan((row,), repeat=False, production=False)

        def write(path, payload):
            if path == self.timing and self.actions.hatch.called:
                raise PermissionError("timing locked")
            atomic_write(path, payload)

        with (
            patch("src.workshop.store.atomic_write", side_effect=write),
            patch("src.tasks.onetime.daily_task.open_local_path_with_default_app") as opened,
            self.assertRaisesRegex(PermissionError, "timing locked"),
        ):
            self.host.run()
        self.actions.hatch.assert_called_once()
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args[2]["success"], ["自动孵化"])
        opened.assert_not_called()

    def test_tail_retry_of_seed_purchase_stays_before_home(self):
        self.daily.config.update({"自动孵化": False, "自动买种子": True})
        seed = self.make(SeedShopTask)
        seed.config["红茄种子"] = True
        seed.run = self.actions.buy
        seed.run.side_effect = [WaitFailedException("shop unavailable"), None]
        self.host._recover_bond_level_up = Mock()
        garden = self.make(HomeDailyTask)
        garden.config["自动添加种子"] = True
        garden.claim = self.actions.harvest
        garden.add_seeds = self.actions.add
        row = Member("task", f"{DailyTask.__module__}.DailyTask", retries=1, retry_interval=0, on_failure="tail")
        self.host.pending_plan = Plan((row,), production=False, repeat=False)
        self.host.run()
        self.assertEqual(self.actions.mock_calls, [call.buy(), call.buy(), call.harvest(), call.add()])

    def test_failed_shopping_does_not_skip_home_or_existing_seeds(self):
        self.daily.config.update({"自动孵化": False, "自动买种子": True})
        seed = self.make(SeedShopTask)
        seed.config["红茄种子"] = True
        seed.run = self.actions.buy
        seed.run.side_effect = WaitFailedException("shop unavailable")
        self.host._recover_bond_level_up = Mock()
        garden = self.make(HomeDailyTask)
        garden.config["自动添加种子"] = True
        garden.claim = self.actions.harvest
        garden.add_seeds = self.actions.add
        row = Member("task", f"{DailyTask.__module__}.DailyTask", retries=0)
        self.host.pending_plan = Plan((row,), production=False, repeat=False)
        self.host.run()

        self.assertEqual(self.actions.mock_calls, [call.buy(), call.harvest(), call.add()])
        summary = self.report.call_args.args[2]
        self.assertEqual(summary["failed"], ["自动买种子"])
        self.assertEqual(summary["success"], ["家园每日"])

    def test_manual_home_and_daily_hatching_are_independent(self):
        garden = self.make(HomeDailyTask)
        self.assertNotIn("自动孵化", garden.default_config)
        self.assertNotIn("自动买种子", garden.default_config)
        self.assertTrue(self.daily.default_config["自动孵化"])
        self.assertFalse(self.daily.default_config["一键家园订单"])
        garden.config["自动添加种子"] = True
        self.host.active_time = count().__next__
        home = {F.home_kibo_manage, F.home_building_claim, F.home_ranch_claim}
        receipt = {F.home_claim_cross}
        garden.next_frame = Mock(return_value=None)
        garden.ui_goto = Mock(return_value=True)
        garden.loop = Mock(return_value=[home, receipt, home, receipt, home, home])
        garden.find_one = lambda target, *, frame: target if target in frame else None
        garden.click = self.actions.click
        garden.add_seeds = self.actions.add
        with patch("src.home.harvest._find_levelup_popup", return_value=None):
            garden.run()
        self.assertEqual(
            self.actions.mock_calls,
            [
                call.click(F.home_building_claim),
                call.click(F.home_claim_cross),
                call.click(F.home_ranch_claim),
                call.click(F.home_claim_cross),
                call.add(),
            ],
        )
        self.report.assert_not_called()

        hatch = self.make(HomeHatchTask)
        hatch.config.update({MODE: REFILL, STRATEGY: ORDERED, SPECIAL: True})
        self.daily.config["家园每日"] = False
        with patch("src.tasks.onetime.home_hatch_task.HatchIncubator") as incubator:
            self.daily.run()
        incubator.assert_called_once_with(hatch, include_special=True)
        incubator.return_value.run.assert_called_once()
        self.assertEqual(self.report.call_args.args[2]["success"], ["自动孵化"])

    def test_failed_harvest_only_skips_adding_seeds(self):
        garden = self.make(HomeDailyTask)
        garden.config["自动添加种子"] = True
        garden.claim = self.actions.harvest
        garden.claim.return_value = False
        garden.add_seeds = self.actions.add
        self.make(HomeHatchTask).run = self.actions.hatch
        row = Member("task", f"{DailyTask.__module__}.DailyTask", retries=0)
        self.host.pending_plan = Plan((row,), repeat=False, production=False)
        self.host.run()
        self.assertEqual(self.actions.mock_calls, [call.hatch(shared_visit=True), call.harvest()])
        summary = self.report.call_args.args[2]
        self.assertEqual(summary["failed"], ["家园每日"])
        self.assertEqual(summary["success"], ["自动孵化"])

    def test_unconfirmed_deduction_stops_retries_and_skips_only_dependent_rewards(self):
        self.commission._get_power = Mock(side_effect=[90, CannotFindException("balance not confirmed")])
        row = Member(
            "task",
            f"{DailyTask.__module__}.DailyTask",
            options={"家园每日": False, "自动孵化": False, "委托每日": True, "每日收菜": True},
            retries=2,
            retry_interval=0,
        )
        self.host.pending_plan = Plan((row,), production=False, repeat=False)
        result = self.host.run()
        self.assertEqual((result.status, result.review), ("failed", "待核对"))
        self.assertEqual(self.actions.mock_calls, [call.battle(), call.mail(), call.shop()])
        self.commission.screenshot.assert_called_once()
        self.report.assert_called_once()
        summary = self.report.call_args.args[2]
        self.assertEqual(summary["status"], "部分失败")
        self.assertEqual(summary["failed"], ["委托每日"])
        self.assertIn("每日收菜", summary["skipped"])


class DailyOrderTests(TerminalQueueFixture, DailyQueueFixture):
    def setUp(self):
        super().setUp()
        self.report = self.enterContext(patch("src.tasks.onetime.daily_task.create_task_summary_report"))
        self.enterContext(patch("src.tasks.onetime.home_order_task.time", side_effect=lambda: self.now))
        self.daily = self.make(DailyTask)
        self.daily.config.update({"家园每日": False, "自动孵化": False, "一键家园订单": True})
        self.card = Order(BOARD, 70)
        self.live[BOARD] = self.card.quantity - 1

    def deliver(self, *, planned, on_delivery, **options):
        self.assertEqual(planned, [self.card])
        self.assertEqual(self.live[BOARD], self.card.quantity)
        self.live[BOARD] -= self.card.quantity
        on_delivery(self.card)
        return BoardScan([], 1)

    def visit_board(self, **options):
        if "planned" in options and self.live[BOARD] >= self.card.quantity:
            return self.deliver(**options)
        return BoardScan([self.card], 0, {BOARD: self.live[BOARD]})

    def test_waiting_daily_keeps_its_orders_across_scheduled_and_ordinary_peers(self):
        self.live[WOOD] = 3
        self.scan.side_effect = self.visit_board
        target = f"{DailyTask.__module__}.DailyTask"
        due = datetime.fromtimestamp(self.now)
        self.now -= 0.1  # The timer becomes due just after the first order yields.
        timer = Schedule("once", clock=due.strftime("%H:%M"), day=due.date().isoformat())
        timed = Member("task", target, schedule=timer)
        first, second = Member("task", target), Member("task", target)
        history = self.finish(first, second, self.orders, timed, production=False)

        self.assertEqual(history[first.id].result, "done")
        self.assertEqual(history[self.orders.id].result, "pending")
        self.assertEqual(history[timed.id].last_slot, due.timestamp())
        summaries = [entry.args[2] for entry in self.report.call_args_list]
        self.assertEqual([s["pending"] for s in summaries], [["一键家园订单"], ["一键家园订单"], []])
        self.assertEqual(summaries[-1]["success"], ["一键家园订单"])
        self.assertEqual(self.scan.call_count, 2)
        self.assertEqual(self.starts, [(BOARD, 1)])
        self.assertFalse(self.home.read().unsettled)

    def test_scheduled_board_cannot_take_a_daily_order_parked_behind_other_steps(self):
        self.live[WOOD] = 3
        self.scan.side_effect = self.visit_board
        visits = [None, CannotFindException("return to main"), None]
        self.enterContext(patch.object(self.board_task, "ensure_main", side_effect=visits))
        self.daily.config["每日收菜"] = True
        claims = self.make(ClaimDailyTask)
        claims.claim_mail = Mock(side_effect=lambda: self.sleep(60))
        claims.claim_shop = Mock()
        claims.claim_active = Mock()
        claims.claim_big_month_card = Mock()
        due = datetime.fromtimestamp(self.now + 60)
        timer = Schedule("once", clock=due.strftime("%H:%M"), day=due.date().isoformat())
        timed = Member("task", self.orders.target, schedule=timer)
        row = Member("task", f"{DailyTask.__module__}.DailyTask", on_failure="tail", retry_interval=1)
        history = self.finish(row, timed, production=False)

        self.assertEqual(history[timed.id].result, "pending")
        self.assertEqual(self.report.call_args.args[2]["success"], ["一键家园订单", "每日收菜"])
        self.assertEqual(self.scan.call_count, 2)
        self.assertFalse(self.home.read().unsettled)

    def test_repeating_order_peer_waits_and_later_launch_can_resume_the_reserved_card(self):
        self.live[WOOD] = 3
        self.scan.side_effect = self.visit_board
        row = Member("task", f"{DailyTask.__module__}.DailyTask")
        self.host.pending_plan = Plan((row, self.orders), repeat=True, production=False)

        def stop_while_waiting(seconds):
            if self.host.wait_message:
                raise TaskDisabledException()
            self.sleep(seconds)

        with patch.object(self.host, "sleep", side_effect=stop_while_waiting), self.assertRaises(TaskDisabledException):
            self.host.run()
        self.assertIsNone(self.host.snapshot.history[self.orders.id].start)
        self.assertEqual(self.home.read().delivery_orders, [self.card])
        self.worker.finish()
        self.finish(row, production=False)
        self.assertEqual(self.scan.call_count, 2)
        self.assertEqual(self.starts, [(BOARD, 1)])
        self.assertFalse(self.home.read().unsettled)

    def test_daily_board_revisits_reserved_orders_after_explicit_production_collects_them(self):
        row = Member("task", f"{DailyTask.__module__}.DailyTask")
        for wood in (0, 3):
            with self.subTest(wood=wood):
                self.live[WOOD] = wood
                self.scan.return_value = BoardScan([self.card], 0, {BOARD: self.live[BOARD]})
                self.finish(row, production=True)
                self.report.assert_called_once()
                self.assertEqual(self.report.call_args.args[2]["pending"], ["一键家园订单"])
                self.report.reset_mock()
                self.assertEqual(self.starts, [(BOARD, 1)] if wood else [])
                self.assertEqual(self.home.read().delivery_orders, [self.card] if wood else [])

        # This time the explicit round takes the finished board before the automatic queue pass.
        self.worker.finish()
        self.daily.config[AUTO_KEY] = True
        self.scan.reset_mock()
        self.scan.side_effect = self.deliver
        self.finish(row, production=True)
        self.scan.assert_called_once()
        self.assertEqual(self.starts, [(BOARD, 1)])
        self.assertFalse(self.home.read().delivery_orders)
        self.assertEqual(self.report.call_args.args[2]["success"], [AUTO_KEY, "一键家园订单"])

    def test_daily_waits_for_its_board_delivery_before_shopping_without_automatic_production(self):
        events = []
        self.daily.config["自动买种子"] = True
        seed = self.make(SeedShopTask)
        seed.config["红茄种子"] = True
        seed.run = Mock(side_effect=lambda: events.append("buy"))
        self.board_task.config["提交普通订单"] = True
        self.live[WOOD] = 3

        def visit(**options):
            if "planned" not in options:
                self.assertTrue(options["ordinary"])
                events.append("scan")
                return BoardScan([self.card], 0, {BOARD: self.live[BOARD]})
            events.append("deliver")
            return self.deliver(**options)

        self.scan.side_effect = visit
        with patch.object(self.executor, "current_task", self.daily):
            self.daily.run()
        self.assertEqual(events, ["scan", "deliver", "buy"])
        self.assertEqual(self.starts, [(BOARD, 1)])
        self.assertFalse(self.home.read().unsettled)
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args[2]["success"], ["一键家园订单", "自动买种子"])
