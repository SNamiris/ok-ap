"""Production uses the same queue from direct, daily, account and route entry points."""

from types import SimpleNamespace
from unittest.mock import Mock, call, patch, sentinel

from ok import TaskDisabledException

from src.account import store as accounts
from src.account.session import bind_session
from src.config import config
from src.core import queue_plans
from src.data.home_products import AUTO_KEY, CONTINUOUS, INTERVAL_KEY, MODE_KEY, ONCE, PLAN_KEY, QUEUE_KEY, TARGET
from src.data.page import page_home, page_main
from src.home.buildings import BuildingNavigator
from src.home.incubate import SelectiveIncubator
from src.home.reading import HomeReadError
from src.super_queue.model import Member
from src.super_queue.scheduler import Defer
from src.tasks.account_session import QueueEnvironment
from src.tasks.home_production.navigator import ProductionStation
from src.tasks.home_production.progress import PendingStart
from src.tasks.home_production.queue_adapter import execute_replenish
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
from tests.test_daily_queue_adapter import run_daily_blocks
from tests.test_super_queue_host import ITEM, QueueFixture

page_home_building = sentinel.home_building


class DailyProductionTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.events = []
        self.page = page_main
        self.daily = self.task(DailyTask)
        self.report = self.enterContext(patch("src.tasks.onetime.daily_task.create_task_summary_report"))
        self.garden = self.task(HomeDailyTask)
        self.garden.claim = Mock(side_effect=self.harvest)
        self.garden.add_seeds = Mock(side_effect=lambda: self.events.append("seeds"))
        self.hatch = self.task(HomeHatchTask)
        self.incubate = self.enterContext(patch.object(SelectiveIncubator, "run", side_effect=self.hatch_eggs))
        self.hatch.run = Mock(wraps=self.hatch.run)
        self.enterContext(patch.object(BuildingNavigator, "leave_list", side_effect=lambda: self.navigate(page_home)))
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
        self.path = self.root
        self.plans = self.path / "plans.json"
        self.enterContext(patch("src.super_queue.store.PRODUCTION_PLANS_FILE", self.plans))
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
        self.dispatch = self.enterContext(
            patch.object(ProductionScheduler, "_dispatch", side_effect=self.record_production)
        )

    def task(self, cls):
        task = cls(self.executor, self.app)
        self.executor.onetime_tasks.append(task)
        task.config = dict(task.default_config)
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

    def hatch_eggs(self, *, shared_visit):
        self.assertTrue(shared_visit)
        self.navigate(page_home_building)
        self.events.append(("hatch", True))
        self.navigate(page_home)

    def discover(self, buildings):
        self.navigate(page_home_building)
        return {b: [ProductionStation(b, 1)] for b in buildings}

    def record_production(self, row, stations):
        self.events.append((row.product, row.quantity, row.quality))

    def run_daily(self, *enabled):
        self.daily.config.update({key: key in enabled for key in self.daily.summary_sections})
        self.executor.current_task = self.daily
        self.daily.running = self.daily._enabled = True
        self.daily._paused = False
        self.host.loop = Mock(return_value=range(60))
        self.host._recover_bond_level_up = Mock()
        self.executor.get_task_by_class.side_effect = {type(t): t for t in self.executor.onetime_tasks}.__getitem__
        self.daily.run()
        self.report.assert_called_once()
        return self.report.call_args.args[2]

    def test_only_one_public_task_and_daily_defaults_off(self):
        names = [cls for _, cls in config["onetime_tasks"]]
        self.assertEqual(names.count("HomeProductionQueueTask"), 1)
        self.assertEqual(names.count("HomeProductionTask"), 1)
        self.assertFalse(self.daily.default_config[AUTO_KEY])
        self.run_daily("自动买种子")
        self.assertEqual(self.events, ["shop"])

    def _standalone_production(self):
        from src.super_queue.scheduler import Scheduler, State
        from src.tasks.queue_members import MemberSession

        host = Mock(trial=False, preset_owner=self.queue)
        host.get_task_by_class.return_value = self.queue
        host.home_store.read.return_value = SimpleNamespace(unsettled=False, updated=0, account="")
        host.use_sleep_check = self.queue.use_sleep_check
        host.active_time = self.queue.active_time
        self.queue.get_task_by_class = Mock(return_value=host)
        self.enterContext(
            patch("src.tasks.home_production.queue_adapter.claim_home", side_effect=lambda _: self.garden.claim())
        )
        self.enterContext(patch("src.tasks.home_production.queue_adapter.time", return_value=100))
        self.wakeups = []

        def run(plan, *, owner):
            self.assertIs(owner, self.queue)
            self.assertFalse(plan.repeat or plan.production)
            host.environment = QueueEnvironment.current(owner)
            host.queue = queue = Scheduler(State(plan))
            now = 100
            for _ in range(3):
                run = queue.acquire(queue.select(now), now)
                ctx = MemberSession(host, queue, run)
                result = execute_replenish(host, ctx)
                queue.apply(run, result, now)
                if not isinstance(result, Defer):
                    self.assertTrue(queue.finished)
                    return result
                self.wakeups.append(result.due)
                now = result.due
            self.fail("The production task did not finish")

        host.run_preset.side_effect = run

    def test_standalone_harvests_before_production_without_seeding_or_hatching(self):
        self._standalone_production()
        self.garden.config.update({"自动添加种子": True, "自动孵化": True})
        self.hatch.config["孵化模式"] = "领取并补蛋"
        self.queue.config[MODE_KEY] = ONCE
        self.queue.run()
        self.garden.claim.assert_called_once_with()
        self.assertEqual(
            self.events, [page_home, "harvest", page_home_building, ("salt", 10, "high"), page_home, page_main]
        )

    def test_one_visit_for_harvest_hatch_production_then_shop(self):
        # Exercise the stale-inventory write even on machines without an installed ledger.
        with self.home.edit() as ledger:
            ledger.snapshot({ITEM: 7})
        self.assertFalse(self.home.read().stale)
        self.garden.config.update({"自动添加种子": True})
        self.hatch.config["孵化模式"] = "领取并补蛋"
        status = self.run_daily("家园每日", AUTO_KEY, "自动买种子")
        self.assertTrue(self.home.read().stale)
        self.assertEqual(self.home.read().stock[ITEM], 7)
        self.assertEqual(
            self.events,
            [
                page_home,
                "harvest",
                "seeds",
                page_home_building,
                ("hatch", True),
                page_home,
                page_home_building,
                ("spirit_horn_ornament", None, "high"),
                ("tomato_juice", 3, "low"),
                page_home,
                page_main,
                "shop",
            ],
        )
        self.assertEqual(status["success"], ["家园每日", AUTO_KEY, "自动买种子"])
        self.garden.ensure_main.assert_called_once_with(time_out=90)
        self.hatch.ensure_main.assert_not_called()
        self.queue.ensure_main.assert_not_called()
        self.seed.ensure_main.assert_called_once_with(time_out=90)
        self.assertEqual(self.queue.config[MODE_KEY], TARGET)
        self.assertEqual(self.queue.config[QUEUE_KEY][0]["product"], "salt")
        self.assertFalse((self.path / "progress").exists())

    def test_production_alone_includes_harvest_but_no_hatch(self):
        status = self.run_daily(AUTO_KEY, "自动买种子")
        self.assertEqual(status["success"], [AUTO_KEY, "自动买种子"])
        self.garden.claim.assert_called_once()
        self.hatch.run.assert_not_called()
        self.incubate.assert_not_called()
        self.assertEqual(self.events[:2], [page_home, "harvest"])
        self.assertEqual(self.events[-2:], [page_main, "shop"])

    def test_missing_plan_is_rejected_before_harvest_or_purchase(self):
        self.daily.config[PLAN_KEY] = "missing"
        with self.assertRaisesRegex(ValueError, "生产方案"):
            self.run_daily(AUTO_KEY, "自动买种子")
        self.garden.claim.assert_not_called()
        self.hatch.run.assert_not_called()
        self.incubate.assert_not_called()
        self.queue._discover_stations.assert_not_called()
        self.seed.run.assert_not_called()
        self.assertEqual(self.events, [])

    def test_daily_production_uses_the_plan_of_each_account_block(self):
        names = "first\nsecond"
        accounts.sync_account_list_text(names)
        accounts.set_account_task_overrides("first", "DailyTask", {AUTO_KEY: True, PLAN_KEY: "mill"})
        accounts.set_account_task_overrides("second", "DailyTask", {AUTO_KEY: True, PLAN_KEY: "day"})
        self.daily.config["家园每日"] = False
        self.executor.get_task_by_class.side_effect = {type(t): t for t in self.executor.onetime_tasks}.__getitem__
        row = Member("task", f"{DailyTask.__module__}.DailyTask")
        ids = [accounts.resolve_account_id(name) for name in names.splitlines()]
        with patch("src.tasks.account_batch.login_account", return_value=True) as login:
            run_daily_blocks(self.host, self.root / "daily.json", row, ids)
        self.assertEqual(login.call_args_list, [call(self.host, "first"), call(self.host, "second")])
        self.assertEqual(self.garden.claim.call_count, 2)
        self.assertEqual(
            [x[0] for x in self.events if isinstance(x, tuple)], ["salt", "spirit_horn_ornament", "tomato_juice"]
        )
        reports = [entry.args[2] for entry in self.report.call_args_list]
        self.assertEqual([r["account_user"] for r in reports], ["first", "second"])
        self.assertEqual([r["success"] for r in reports], [[AUTO_KEY], [AUTO_KEY]])
        self.assertEqual(self.queue.current_account_id, "")

    def _route_entry(self, names, *, interval=15):
        from src.super_queue.shiny import ShinyGuard
        from src.tasks.onetime.super_queue_task import SuperQueueTask

        task = self.task(RunRouteTask)
        host = self.host
        task.config.update({"路线队列": names, AUTO_KEY: True, PLAN_KEY: "mill", INTERVAL_KEY: interval})
        self.executor.current_task = task
        self.executor.device_manager.config = {}
        self.executor.current_job = self.executor.pause_start = None
        self.executor.paused = False
        self.executor.get_task_by_class.side_effect = {
            HomeProductionQueueTask: self.queue,
            SuperQueueTask: host,
        }.__getitem__
        self.enterContext(patch("src.tasks.onetime.super_queue_task.shiny_guard", ShinyGuard(self.path / "holds")))
        store = self.enterContext(patch("src.tasks.onetime.super_queue_task.route_store"))
        store.load.side_effect = lambda key: SimpleNamespace(name=key, runnable=True)
        clock = SimpleNamespace(now=100.0)
        self.enterContext(patch("src.route.queue_adapter.monotonic", side_effect=lambda: clock.now))
        self.enterContext(patch("src.tasks.onetime.super_queue_task.time.time", side_effect=lambda: clock.now))

        def advance(seconds):
            clock.now += seconds

        def visit(route):
            self.events.append(route.name)
            advance(500)

        host.run_route = Mock(side_effect=visit)
        host.sleep = Mock(side_effect=advance)
        return task, host, clock

    def test_route_checks_only_at_boundaries_and_preserves_plan(self):
        task, host, _ = self._route_entry(["a", "b", "c"])
        task.run()
        self.assertEqual(
            [v for v in self.events if isinstance(v, (tuple, str))],
            ["a", ("salt", None, "high"), "b", "c", ("salt", None, "high")],
        )
        self.assertEqual(self.queue.ui_ensure.call_args_list, [call(page_main)] * 2)
        self.garden.claim.assert_not_called()
        task.single_route_key = "test"
        task.run()
        self.assertEqual(host.run_route.call_args.args[0].name, "test")
        self.assertEqual(self.queue._discover_stations.call_count, 2)

    def test_production_navigation_failure_does_not_stop_daily_tasks(self):
        self.queue._discover_stations.side_effect = HomeReadError("unreadable building list")
        with patch("src.tasks.onetime.super_queue_task.time") as clock:
            clock.time.side_effect = range(0, 600, 5)
            status = self.run_daily(AUTO_KEY, "自动买种子")
        self.assertEqual(self.queue._discover_stations.call_count, 3)
        self.garden.claim.assert_called_once()
        self.seed.run.assert_called_once()
        self.assertEqual(status["failed"], [AUTO_KEY])
        self.assertEqual(status["success"], ["自动买种子"])
        self.assertEqual(self.events[-1], "shop")

    def test_route_retries_ordinary_failure_before_next_production_interval(self):
        task, host, clock = self._route_entry(["a"], interval=2)
        self.queue._execute = Mock(side_effect=[ProductionUnavailable("recipe not visible"), None])
        task.run()
        self.assertEqual([c.args[0][0].product for c in self.queue._execute.call_args_list], ["salt", "salt"])
        host.run_route.assert_called_once()
        self.assertIsNone(host.due_replenishment())  # Finishing a finite plan disarms automatic visits.
        self.assertGreaterEqual(clock.now, 605)

    def test_route_uses_fresh_state_on_production_retry_and_respects_stop(self):
        task, host, _ = self._route_entry(["a", "b"])
        self.queue._execute = Mock(side_effect=[ProductionUnconfirmed("check"), TaskDisabledException()])
        with self.assertRaises(TaskDisabledException):
            task.run()
        self.assertEqual(self.queue._execute.call_count, 2)
        first, second = self.queue._execute.call_args_list
        self.assertIsNot(first.args[0], second.args[0])
        self.assertIs(first.kwargs["checkpoint"], second.kwargs["checkpoint"])
        self.assertEqual([c.args[0].name for c in host.run_route.call_args_list].count("a"), 1)
        self.assertIsNone(host.due_replenishment())

    def test_fixed_target_checkpoint_survives_stop_and_clears_after_completion(self):
        self._standalone_production()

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
        self.assertEqual(self.garden.claim.call_count, 2)
        self.assertFalse(self.queue._progress(self.queue._configured_entries()).path.exists())

    def test_unverified_click_blocks_replay_only_for_identical_target(self):
        self._standalone_production()
        checkpoint = self.queue._progress(self.queue._configured_entries())
        checkpoint.save(start=PendingStart("", "mill", 1, "salt", "high", 0, 4))
        with self.assertRaisesRegex(HomeReadError, "核对"):
            self.queue.run()
        self.garden.claim.assert_not_called()
        self.queue._discover_stations.assert_not_called()
        other = accounts.resolve_account_id("second", create_if_missing=True)
        bind_session(self.executor, other)
        self.assertFalse(self.queue._progress(self.queue._configured_entries()).path.exists())
        bind_session(self.executor, "")
        self.queue.clear_progress()
        self.assertFalse(checkpoint.path.exists())

    def test_no_max_in_fixed_mode(self):
        self._standalone_production()
        self.queue.config[QUEUE_KEY] = self.rows
        with self.assertRaisesRegex(ValueError, "MAX"):
            self.queue.run()
        self.garden.claim.assert_not_called()
        self.queue._discover_stations.assert_not_called()

    def test_loop_waits_only_between_rounds_and_stops_when_out(self):
        self._standalone_production()
        self.queue.config.update({MODE_KEY: CONTINUOUS, INTERVAL_KEY: 9})
        self.queue.sleep = Mock()

        def dispatch(row, stations):
            self.assertEqual(row.scheduled, 0)
            row.scheduled = 10
            row.out_of_materials = self.dispatch.call_count == 2

        self.dispatch.side_effect = dispatch
        self.queue.run()
        self.assertEqual(self.dispatch.call_count, 2)
        self.garden.claim.assert_called_once_with()
        self.assertEqual(self.wakeups, [640])
        self.queue.sleep.assert_not_called()
