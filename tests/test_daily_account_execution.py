"""One saved daily plan with isolated account settings and a separate local task panel."""

from unittest.mock import Mock, call, patch

from ok.util.config import Config

from src.account import store as accounts
from src.account.context import AccountScope
from src.account.session import bind_session
from src.account.settings import registered_defaults
from src.home.hatch_config import COLLECT, FILTERED, MODE, ORDERED, REFILL, SPECIAL, STRATEGY
from src.super_queue.control import prepare_batch_start, prepare_start
from src.super_queue.model import Member, Plan
from src.super_queue.store import save_plan
from src.tasks.account_batch_store import AccountBatch, AccountBlock
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from tests.test_daily_queue_adapter import DailyQueueFixture


class DailyAccountTests(DailyQueueFixture):
    def test_reading_local_settings_does_not_save_or_alias_the_framework_config(self):
        daily = self.make(DailyTask)
        daily.config = Config("DailyTask", daily.default_config, folder=str(self.root), validator=daily.validate)
        daily.config["自动买种子"] = True
        self.child.default_config["items"] = []
        self.child.config = Config("Sample", self.child.default_config, folder=str(self.root))
        self.child.config["items"] = ["one"]
        accounts.sync_account_list_text("alpha")
        scope = AccountScope.load(accounts.resolve_account_id("alpha"))

        with patch("ok.util.config.write_json_file") as write:
            local = AccountScope().config_for(daily)
            unscoped = scope.config_for(self.child)
            write.assert_not_called()
        self.assertTrue(local["自动买种子"])
        self.assertFalse(scope.config_for(daily)["自动买种子"])
        unscoped["items"].append("two")
        self.assertEqual(self.child.config["items"], ["one"])
        self.assertEqual(self.child.default_config["items"], [])

    def test_shared_daily_plan_uses_each_account_then_returns_to_the_unverified_local_panel(self):
        self.enterContext(patch.object(accounts, "_TASK_DEFAULTS", {}))
        daily = self.make(DailyTask)
        garden = self.make(HomeDailyTask)
        hatch = self.make(HomeHatchTask)
        orders = self.make(HomeOrderTask)
        commission = self.make(CommissionDailyTask)
        claims = self.make(ClaimDailyTask)
        seeds = self.make(SeedShopTask)
        daily.config["自动买种子"] = True
        garden.config["自动添加种子"] = True
        hatch.config.update({MODE: REFILL, STRATEGY: ORDERED, SPECIAL: True})
        orders.config["提交普通订单"] = True
        commission.config["选择委托"] = "结晶萃取"
        claims.config["删除已读邮件"] = False
        seeds.config["红茄种子"] = True

        accounts.sync_account_list_text("alpha\nbravo")
        a, b = accounts.registered_accounts()
        accounts.initialize_task_settings(registered_defaults(self.executor))
        accounts.set_account_task_overrides(a, "DailyTask", {"自动打开汇总文件": True})
        accounts.set_account_task_overrides(
            b,
            "DailyTask",
            {"一键家园订单": True, "委托每日": True, "每日收菜": True, "自动买种子": True, "生成汇总文件": False},
        )
        accounts.set_account_task_overrides(b, "HomeDailyTask", {"自动添加种子": True})
        accounts.set_account_task_overrides(b, "HomeHatchTask", {MODE: REFILL, STRATEGY: ORDERED})
        accounts.set_account_task_overrides(b, "SeedShopTask", {"金麦种子": True})
        before = accounts.read_account_snapshot()

        actions = Mock()

        def harvest():
            source = self.host.session.settings_sources
            origins = {s for t in (daily, garden, hatch, orders, commission, claims, seeds) for s in source(t).values()}
            actions.harvest(garden.current_account_id, origins)

        garden.claim = harvest
        garden.add_seeds = actions.add
        hatch.run = lambda **options: actions.hatch(
            hatch.config[MODE], hatch.config[STRATEGY], hatch.config[SPECIAL], **options
        )
        orders.run = lambda: actions.order(orders.config["提交普通订单"])
        commission._get_power = Mock(side_effect=[30, 0])
        commission.run_once = lambda: actions.battle(commission.commission_name)
        claims.claim_mail = lambda: actions.mail(claims.config["删除已读邮件"])
        claims.claim_shop = actions.shop
        claims.claim_active = actions.activity
        claims.claim_big_month_card = actions.monthly
        seeds.run = lambda: actions.buy(seeds._requested())
        report = self.enterContext(patch("src.tasks.onetime.daily_task.create_task_summary_report"))
        opened = self.enterContext(patch("src.tasks.onetime.daily_task.open_local_path_with_default_app"))
        plans = self.root / "plans.json"
        plan = Plan((Member("task", f"{DailyTask.__module__}.DailyTask"),), production=False, repeat=False)
        self.assertTrue(save_plan("daily", plan, plans))
        batch = AccountBatch("daily", tuple(AccountBlock(uid, plan.id) for uid in (a, b, a)))
        with patch("src.tasks.account_batch.login_account", return_value=True):
            prepare_batch_start(self.host, batch, plans_path=plans)
            self.assertEqual(self.host.run().status, "completed")

        alpha = [call.hatch(COLLECT, FILTERED, False, shared_visit=True), call.harvest(a, {"account"})]
        bravo = [
            call.hatch(REFILL, ORDERED, False),
            call.order(False),
            call.battle("银光闪闪"),
            call.mail(True),
            call.shop(),
            call.activity(),
            call.monthly(),
            call.buy(["金麦种子"]),
            call.harvest(b, {"account"}),
            call.add(),
        ]
        self.assertEqual(actions.mock_calls, alpha + bravo + alpha)
        self.assertEqual([c.args[2]["account_id"] for c in report.call_args_list], [a, a])
        self.assertEqual(opened.call_count, 2)

        bind_session(self.host, "")
        actions.reset_mock()
        prepare_start(self.host, plan)
        self.assertEqual(self.host.run().status, "completed")
        self.assertEqual(
            actions.mock_calls,
            [call.hatch(REFILL, ORDERED, True), call.buy(["红茄种子"]), call.harvest("", {"task"}), call.add()],
        )
        self.assertEqual(report.call_args.args[2]["account_id"], "")
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(accounts.read_account_snapshot(), before)
