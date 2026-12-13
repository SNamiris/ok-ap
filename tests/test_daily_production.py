"""Production uses the same queue from direct, daily, account and route entry points."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from ok import Box, TaskDisabledException

from src.config import config
from src.core import queue_plans
from src.data.home_products import AUTO_KEY, CONTINUOUS, INTERVAL_KEY, MODE_KEY, ONCE, PLAN_KEY, QUEUE_KEY, TARGET
from src.data.page import page_home, page_home_building, page_main
from src.tasks.home_orders.interface import OrderReadError
from src.tasks.home_production.navigator import ProductionStation
from src.tasks.home_production.scheduler import ProductionScheduler
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_production_queue_task import (
    HomeProductionQueueTask,
    ProductionUnavailable,
    ProductionUnconfirmed,
)
from src.tasks.onetime.run_route_task import RunRouteTask
from src.tasks.onetime.seed_shop_task import SeedShopTask


class Settings(dict):
    """The account mixin binds get on the config instance."""


class DailyProductionTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.executor = Mock(onetime_tasks=[], trigger_tasks=[])
        self.page = page_main
        self.daily = self.task(DailyTask)
        self.daily.config["生成汇总文件"] = False
        self.home = self.task(HomeDailyTask)
        self.home.claim = Mock(side_effect=self.harvest)
        self.home.add_seeds = Mock(side_effect=lambda: self.events.append("seeds"))
        self.hatch = self.task(HomeHatchTask)
        self.hatch._find_row_buildings = Mock(return_value={(0, 0): Box(140, 210, 42, 42)})
        self.hatch._scroll_to_next_row_at_end = Mock(return_value=True)
        self.hatch.scroll_relative = Mock()
        self.hatch.wait_until = Mock()
        self.hatch.send_key = Mock()
        self.hatch.process_building = Mock(side_effect=lambda: self.events.append(("hatch", self.hatch._start_eggs)))
        self.seed = self.task(SeedShopTask)
        self.seed.run = Mock(side_effect=lambda: self.events.append("shop"))
        self.queue = self.task(HomeProductionQueueTask)
        self.queue.config.update(
            {MODE_KEY: TARGET, QUEUE_KEY: [{"building": "mill", "product": "salt", "quantity": 10}]}
        )
        self.queue.leave_building = Mock(side_effect=lambda: self.navigate(page_home_building))
        self.queue._discover_stations = Mock(side_effect=self.discover)
        self.queue.loop = Mock(return_value=[None, None])
        self.queue.sleep = Mock(side_effect=AssertionError("Embedded production cannot wait"))
        self.path = Path(self.enterContext(TemporaryDirectory()))
        self.plans = self.path / "plans.json"
        self.enterContext(patch("src.tasks.onetime.home_production_queue_task.PRODUCTION_PLANS_FILE", self.plans))
        self.enterContext(patch("src.tasks.home_production.progress.PRODUCTION_PROGRESS_DIR", self.path / "progress"))
        self.rows = [
            {"building": "workshop", "product": "spirit_horn_ornament", "quantity": None},
            {"building": "cooking_shop", "product": "tomato_juice", "quantity": 3, "quality": "low"},
        ]
        queue_plans.save_plan(self.plans, "day", {"queue": self.rows})
        queue_plans.save_plan(
            self.plans, "mill", {"queue": [{"building": "mill", "product": "salt", "quantity": None}]}
        )
        self.daily.config[PLAN_KEY] = "day"
        self.dispatch = self.enterContext(patch.object(ProductionScheduler, "_dispatch", side_effect=self.production))

    def task(self, cls):
        task = cls(self.executor, Mock())
        self.executor.onetime_tasks.append(task)
        task.config = Settings(task.default_config)
        task.tr = str
        task.info_set = Mock()
        task.log_info = Mock()
        task.log_warning = Mock()
        task.screenshot = Mock()
        task.ui_ensure = Mock(side_effect=self.navigate)
        task.ensure_main = Mock(side_effect=lambda **kw: self.navigate(page_main))
        return task

    def navigate(self, page):
        if self.page is not page:
            self.events.append(page)
            self.page = page
        return True

    def harvest(self):
        self.assertIs(self.page, page_main)
        self.navigate(page_home)
        self.events.append("harvest")

    def discover(self, buildings):
        self.navigate(page_home_building)
        return {b: [ProductionStation(b, 1)] for b in buildings}

    def production(self, row, stations):
        self.events.append((row.product, row.quantity, row.quality))

    def run_daily(self, *enabled):
        self.daily.config.update({key: key in enabled for key, _ in self.daily.build_task_plan()})
        self.daily.run()
        return self.daily.daily_runner.final_summary["per_round"][0]

    def test_only_one_public_task_and_daily_defaults_off(self):
        names = [cls for _, cls in config["onetime_tasks"]]
        self.assertEqual([n for n in names if n.startswith("Home") and "Production" in n], ["HomeProductionQueueTask"])
        self.assertFalse(self.daily.default_config[AUTO_KEY])
        self.run_daily("自动买种子")
        self.assertEqual(self.events, ["shop"])

    def test_standalone_harvests_before_production_without_seeding_or_hatching(self):
        self.home.config.update({"自动添加种子": True, "自动孵化桩": True, "孵蛋": True})
        self.queue.config[MODE_KEY] = ONCE
        self.queue.run()
        self.home.claim.assert_called_once_with()
        self.assertEqual(self.events, [page_home, "harvest", page_home_building, ("salt", 10, "high"), page_main])

    def test_one_visit_for_harvest_hatch_production_then_shop(self):
        self.home.config.update({"自动添加种子": True, "孵蛋": True})
        status = self.run_daily("家园每日", AUTO_KEY, "自动买种子")
        self.assertEqual(
            self.events,
            [
                page_home,
                "harvest",
                "seeds",
                page_home_building,
                ("hatch", True),
                ("spirit_horn_ornament", None, "high"),
                ("tomato_juice", 3, "low"),
                page_main,
                "shop",
            ],
        )
        self.assertEqual(status["success"], ["家园每日", AUTO_KEY, "自动买种子"])
        self.assertEqual(self.daily.ensure_main.call_count, 2)
        self.assertEqual(self.queue.config[MODE_KEY], TARGET)
        self.assertEqual(self.queue.config[QUEUE_KEY][0]["product"], "salt")
        self.assertFalse((self.path / "progress").exists())

    def test_production_alone_and_missing_plan_do_not_run_hatch(self):
        self.daily.config[PLAN_KEY] = "missing"
        status = self.run_daily(AUTO_KEY, "自动买种子")
        self.assertEqual(status["failed"], [AUTO_KEY])
        self.assertEqual(status["success"], ["自动买种子"])
        self.home.claim.assert_called_once()
        self.hatch.process_building.assert_not_called()
        self.queue._discover_stations.assert_not_called()
        self.assertEqual(self.events, [page_home, "harvest", page_main, "shop"])

    def test_account_choice_is_resolved_inside_each_round(self):
        daily = self.daily
        daily.config.update({"多账户模式": True, "多账户独立配置": True})
        daily.get_account_list = Mock(
            return_value=[{"account_id": "a", "username": "first"}, {"account_id": "b", "username": "second"}]
        )
        daily.login_flow = Mock()

        def overrides(account_id, task_name, **kw):
            if task_name != "DailyTask":
                return {}
            return {AUTO_KEY: True, PLAN_KEY: "mill" if account_id == "a" else "day"}

        with patch("src.core.account_override_mixin.get_account_task_overrides", side_effect=overrides):
            daily.running = True
            self.run_daily()
        self.assertEqual(self.home.claim.call_count, 2)
        self.assertEqual(
            [x[0] for x in self.events if isinstance(x, tuple)], ["salt", "spirit_horn_ornament", "tomato_juice"]
        )
        self.assertIsNone(self.queue._account_override_provider)

    def test_route_checks_only_at_boundaries_and_preserves_plan(self):
        task = self.task(RunRouteTask)
        task.config.update({AUTO_KEY: True, PLAN_KEY: "mill", INTERVAL_KEY: 15})
        task.get_task_by_class = Mock(return_value=self.queue)
        task._run_with_recovery = Mock(side_effect=lambda operation, **kw: operation())
        task._run_entry = Mock(side_effect=lambda key, *a: self.events.append(key))
        with patch("src.tasks.onetime.run_route_task.monotonic", side_effect=[0, 1, 2, 500, 904, 906]):
            task._run_cycle(["a", "b", "c"], 1)
        self.assertEqual(
            [v for v in self.events if isinstance(v, (tuple, str))],
            ["a", ("salt", None, "high"), "b", "c", ("salt", None, "high")],
        )
        self.assertEqual(self.queue.ui_ensure.call_args_list, [call(page_main)] * 2)
        self.home.claim.assert_not_called()
        task.single_route_key = "test"
        task.loop = Mock(return_value=[None])
        task.run()
        self.assertEqual(self.queue._discover_stations.call_count, 2)

    def test_production_navigation_failure_does_not_stop_daily_tasks(self):
        self.queue._discover_stations.side_effect = OrderReadError("unreadable building list")
        status = self.run_daily(AUTO_KEY, "自动买种子")
        self.assertEqual(status["failed"], [AUTO_KEY])
        self.assertEqual(status["success"], ["自动买种子"])
        self.assertEqual(self.events[-1], "shop")

    def test_route_defers_ordinary_failure_until_next_production_interval(self):
        task = self.task(RunRouteTask)
        task.config.update({AUTO_KEY: True, PLAN_KEY: "mill", INTERVAL_KEY: 2})
        task.get_task_by_class = Mock(return_value=self.queue)
        self.queue.run_plan = Mock(side_effect=[ProductionUnavailable("recipe not visible"), None])
        with patch("src.tasks.onetime.run_route_task.monotonic", return_value=100) as clock:
            self.assertTrue(task._produce_if_due())
            clock.return_value = 219
            self.assertFalse(task._produce_if_due())
            clock.return_value = 220
            self.assertTrue(task._produce_if_due())
        self.assertEqual(self.queue.run_plan.call_count, 2)

    def test_route_does_not_retry_production_after_uncertain_batch(self):
        task = self.task(RunRouteTask)
        task.config.update({AUTO_KEY: True, PLAN_KEY: "mill"})
        task.get_task_by_class = Mock(return_value=self.queue)
        self.queue.run_plan = Mock(side_effect=ProductionUnconfirmed("check"))
        self.assertTrue(task._produce_if_due())
        with patch("src.tasks.onetime.run_route_task.monotonic", return_value=10**12):
            self.assertFalse(task._produce_if_due())
        self.queue.run_plan.assert_called_once()
        task._next_production = 0
        self.queue.run_plan.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            task._produce_if_due()

    def test_fixed_target_checkpoint_survives_stop_and_clears_after_completion(self):
        def partial(row, stations):
            row.scheduled = 4
            self.queue._progress([row]).save()
            raise TaskDisabledException()

        self.dispatch.side_effect = partial
        with self.assertRaises(TaskDisabledException):
            self.queue.run()

        def finish(row, stations):
            self.assertEqual(row.scheduled, 4)
            row.scheduled = 10

        self.dispatch.side_effect = finish
        self.navigate(page_main)  # The executor returns to main before restarting a standalone task.
        self.queue.run()
        self.assertEqual(self.home.claim.call_count, 2)
        self.assertFalse(self.queue._progress(self.queue._configured_entries()).path.exists())

    def test_unverified_click_blocks_replay_only_for_identical_target(self):
        checkpoint = self.queue._progress(self.queue._configured_entries())
        checkpoint.save(pending=["salt", 4])
        with self.assertRaisesRegex(OrderReadError, "核对"):
            self.queue.run()
        self.home.claim.assert_not_called()
        self.queue._discover_stations.assert_not_called()
        self.queue.config["进度标识"] = "second"
        self.assertFalse(self.queue._progress(self.queue._configured_entries()).path.exists())
        self.queue.config["进度标识"] = ""
        self.queue.clear_progress()
        self.assertFalse(checkpoint.path.exists())

    def test_no_max_in_fixed_mode(self):
        self.queue.config[QUEUE_KEY] = self.rows
        with self.assertRaisesRegex(ValueError, "MAX"):
            self.queue.run()
        self.home.claim.assert_not_called()
        self.queue._discover_stations.assert_not_called()

    def test_loop_waits_only_between_rounds_and_stops_when_out(self):
        self.queue.config.update({MODE_KEY: CONTINUOUS, INTERVAL_KEY: 9})
        self.queue.sleep = Mock()

        def dispatch(row, stations):
            self.assertEqual(row.scheduled, 0)
            row.scheduled = 10
            row.out_of_materials = self.dispatch.call_count == 2

        self.dispatch.side_effect = dispatch
        self.queue.run()
        self.assertEqual(self.dispatch.call_count, 2)
        self.home.claim.assert_called_once_with()
        self.queue.sleep.assert_called_once_with(540)
