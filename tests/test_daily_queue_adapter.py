"""Run daily presets through the queue with isolated account, timing and report storage."""

from unittest.mock import Mock, call, patch

from ok import CannotFindException

from src.core.queue_plans import save_plan
from src.data.home_products import AUTO_KEY, PLAN_KEY
from src.super_queue.model import Member, Plan
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from tests.test_super_queue_host import QueueFixture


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

    def test_daily_runs_selected_steps_in_order_and_reports_once_after_the_last_battle(self):
        garden = self.make(HomeDailyTask)
        garden.config["自动添加种子"] = True
        garden.claim = self.actions.harvest
        garden.add_seeds = self.actions.add
        self.make(HomeHatchTask).run = self.actions.hatch
        seed = self.make(SeedShopTask)
        seed.config["红茄种子"] = True
        seed.run = self.actions.buy
        plans = self.root / "production_plans.json"
        rows = [{"building": "mill", "product": "salt", "quantity": 4}]
        save_plan(plans, "day", {"queue": rows})
        self.make(HomeProductionQueueTask).run_plan = self.actions.produce
        self.daily.config.update(dict.fromkeys(self.daily.summary_sections, True))
        self.daily.config[PLAN_KEY] = "day"
        self.commission._get_power = Mock(side_effect=[120, 30, 30, 0])
        with patch("src.super_queue.store.PRODUCTION_PLANS_FILE", plans):
            self.daily.run()

        self.assertEqual(
            self.actions.mock_calls,
            [
                call.harvest(),
                call.add(),
                call.hatch(shared_visit=True),
                call.produce("day", shared_visit=False, rows=rows),
                call.battle(),
                call.battle(),
                call.mail(),
                call.shop(),
                call.activity(),
                call.monthly(),
                call.buy(),
            ],
        )
        self.report.assert_called_once()
        summary = self.report.call_args.args[2]
        self.assertEqual(summary["success"], ["家园每日", AUTO_KEY, "委托每日", "每日收菜", "自动买种子"])
        self.assertEqual(summary["status"], "完成")
        self.assertIsNone(self.host.preset_owner)

    def test_unconfirmed_deduction_stops_retries_and_skips_only_dependent_rewards(self):
        self.commission._get_power = Mock(side_effect=[90, CannotFindException("balance not confirmed")])
        row = Member(
            "task",
            f"{DailyTask.__module__}.DailyTask",
            options={"家园每日": False, "委托每日": True, "每日收菜": True},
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
