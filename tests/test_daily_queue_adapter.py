"""Daily presets borrow the same executor slot and schedule one action at a time."""

import time
from dataclasses import replace
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.core import queue_plans
from src.data.home_products import AUTO_KEY, PLAN_KEY
from src.data.page import page_main
from src.home.hatch_config import (
    COLLECT,
    FILTERED,
    HATCH_TASK,
    MODE,
    OLD_INCUBATE_TASK,
    ORDERED,
    REFILL,
    SPECIAL,
    STRATEGY,
)
from src.home.terminal import Slot
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import Done, History
from src.super_queue.shiny import ShinyGuard
from src.super_queue.store import TimingStore, load_plan, save_plan
from src.tasks.daily.queue_adapter import daily_plan, expand_daily
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask, EventStage
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.queue_members import InvalidMember, ReviewRequired
from tests.test_super_queue_host import ITEM, QueueFixture


class DailyQueueCase(QueueFixture):
    def setUp(self):
        super().setUp()
        guard = self.enterContext(patch("src.tasks.onetime.super_queue_task.shiny_guard"))
        guard.stopped.return_value = guard.blocks.return_value = False
        guard.frozen.return_value = frozenset()
        self.report = self.enterContext(patch("src.tasks.onetime.daily_task.create_task_summary_report"))
        self.production_file = self.root / "production_plans.json"
        self.enterContext(patch("src.super_queue.store.PRODUCTION_PLANS_FILE", self.production_file))
        self.rows = [{"building": "mill", "product": "salt", "quantity": 4}]
        for name in ("day", "daily"):
            queue_plans.save_plan(self.production_file, name, {"queue": self.rows})
        self.daily = self.make(DailyTask)
        self.garden = self.make(HomeDailyTask)
        self.garden.claim = Mock()
        self.garden.add_seeds = Mock()
        self.collect = self.make(HomeHatchTask)
        self.collect.run = Mock()
        self.seed = self.make(SeedShopTask)
        self.seed.run = Mock()
        self.replenish = self.make(HomeProductionQueueTask)
        self.replenish.run_plan = Mock()
        self.claims = self.make(ClaimDailyTask)
        self.claims.claim_mail = Mock()
        self.claims.claim_shop = Mock()
        self.claims.claim_active = Mock()
        self.claims.claim_big_month_card = Mock()
        self.commission = self.make(CommissionDailyTask)
        self.commission.run_once = Mock()
        self.commission._get_power = Mock()
        self.row = Member("task", f"{DailyTask.__module__}.DailyTask", retry_interval=0, retries=1)

    def make(self, cls):
        task = cls(self.executor, self.app)
        task.config = dict(task.default_config)
        task.tr = str
        task.ensure_main = Mock()
        task.ui_ensure = Mock(return_value=True)
        task.log_info = Mock()
        task.screenshot = Mock()
        self.executor.onetime_tasks.append(task)
        return task

    def load(self, *extra, **options):
        row = replace(self.row, options=options)
        self.host._load(Plan((row, *extra), production=False, repeat=False, offset=0))
        return self.host.queue

    def dispatch(self, expected, *, at=None):
        queue = self.host.queue
        now = time.time() if at is None else at
        key = queue.select(now)
        self.assertIsNotNone(key)
        run = queue.acquire(key, now)
        self.assertEqual(queue.action(run).target, expected)
        self.host._run_member(run)
        return run

    def test_blueprint_keeps_local_order_and_hatch_mode(self):
        daily = {
            "家园每日": True,
            AUTO_KEY: True,
            PLAN_KEY: "day",
            "委托每日": True,
            "每日收菜": True,
            "自动买种子": True,
        }
        home = {"自动添加种子": True, "孵蛋": True}
        plan = daily_plan(daily, home_config=home)
        self.assertFalse(plan.production or plan.repeat)
        (group,) = plan.members
        self.assertEqual(
            [s.target for s in group.children],
            [
                "harvest",
                "add_seeds",
                "hatch",
                "replenish",
                "commission",
                "mail",
                "shop",
                "activity",
                "monthly",
                "seed",
            ],
        )
        self.assertEqual(group.children[2].options["settings"], {"孵化模式": "领取并补蛋", "选蛋策略": "按条件筛选"})
        self.assertEqual(group.children[3].options["name"], "day")
        self.assertEqual(group.children[7].depends_on, (group.children[4].id,))
        self.assertEqual(group.children[8].depends_on, (group.children[4].id,))

    def test_old_and_new_hatch_members_compile_to_one_step_with_the_original_timer(self):
        self.collect.config.update({MODE: REFILL, STRATEGY: ORDERED, SPECIAL: False})
        rows = [
            (Member("daily_step", "hatch"), COLLECT, ORDERED, False),
            (Member("daily_step", "incubate", options={"selective": True}), REFILL, FILTERED, False),
            (Member("daily_step", "incubate"), REFILL, ORDERED, False),
            (Member("task", OLD_INCUBATE_TASK, options={"孵化带特殊标志的蛋": True}), REFILL, ORDERED, True),
            (Member("task", HATCH_TASK, options={MODE: COLLECT}), COLLECT, ORDERED, False),
            (Member("daily_step", "hatch", options={"settings": {}}), REFILL, ORDERED, False),
        ]
        plan = Plan(
            tuple(replace(m, schedule=Schedule(clock="04:05"), cooldown=60) for m, *_ in rows), production=False
        )
        TimingStore(plan).save({m.id: History(last_slot=500) for m in plan.members})
        self.host._load(plan)
        for (original, mode, strategy, special), step in zip(rows, self.host.queue.state.plan.members, strict=True):
            self.assertEqual((step.kind, step.target, step.id), ("daily_step", "hatch", original.id))
            self.assertEqual(step.options["settings"], {MODE: mode, STRATEGY: strategy, SPECIAL: special})
            self.assertEqual(self.host.queue.state.history[step.id].last_slot, 500)
            self.assertEqual(step.cooldown, 60)
            self.assertEqual(step.schedule.clock, "04:05")
        self.assertEqual(plan.members[0].options, {})
        self.assertEqual(plan.members[3].target, OLD_INCUBATE_TASK)

    def test_hatch_settings_freeze_once_and_group_overrides_are_local(self):
        self.collect.config.update({MODE: COLLECT, STRATEGY: FILTERED})
        forced = Member("daily_step", "hatch", options={"settings": {MODE: REFILL, STRATEGY: ORDERED, SPECIAL: True}})
        other = Member("daily_step", "hatch", options={"settings": {}})
        group = Member("group", "孵化测试", children=(forced, other))
        self.host._load(Plan((group,), production=False, repeat=False))
        self.collect.config[MODE] = REFILL
        observed = []
        self.collect.run.side_effect = lambda **kw: observed.append((dict(self.collect.config), kw))
        self.dispatch("hatch")
        self.dispatch("hatch")
        self.assertEqual(
            observed,
            [
                ({MODE: REFILL, STRATEGY: ORDERED, SPECIAL: True}, {"shared_visit": True}),
                ({MODE: COLLECT, STRATEGY: FILTERED, SPECIAL: False}, {}),
            ],
        )
        self.assertFalse(self.collect.config[SPECIAL])
        self.assertEqual(self.collect.config[STRATEGY], FILTERED)

    def test_old_daily_row_flags_map_to_hatch_without_overwriting_the_task(self):
        key = f"{HomeDailyTask.__module__}.HomeDailyTask"
        for values, expected in (
            ({"自动孵化桩": False, "孵蛋": True}, []),
            ({"孵化": False}, []),
            ({"孵蛋": True, "自动孵蛋": True}, [FILTERED]),
            ({"自动孵蛋": True}, [ORDERED]),
        ):
            plan = Plan((Member("task", key, options=values),), production=False)
            group = expand_daily(plan, self.executor).members[0]
            hatches = [step for step in group.children if step.target == "hatch"]
            self.assertEqual([step.options["settings"][STRATEGY] for step in hatches], expected)
            self.assertTrue(all(step.options["settings"][MODE] == REFILL for step in hatches))
        self.assertEqual(self.collect.config[MODE], COLLECT)

    def test_standalone_uses_one_host_and_one_account_report(self):
        self.executor.current_task = self.daily
        self.host.loop = Mock(return_value=range(12))
        self.daily.running = True
        self.daily._enabled = True
        self.daily._paused = False
        self.garden.config["自动添加种子"] = True
        self.collect.config["孵化模式"] = "领取并补蛋"
        self.daily.config.update({AUTO_KEY: True, PLAN_KEY: "day", "自动买种子": True})
        with patch.object(self.host, "run_preset", wraps=self.host.run_preset) as start:
            self.daily.run()
        start.assert_called_once()
        self.garden.claim.assert_called_once()
        self.garden.add_seeds.assert_called_once()
        self.collect.run.assert_called_once_with(shared_visit=True)
        self.replenish.run_plan.assert_called_once_with("day", shared_visit=False, rows=self.rows)
        self.garden.ensure_main.assert_called_once()
        self.collect.ensure_main.assert_not_called()
        self.replenish.ensure_main.assert_not_called()
        self.seed.run.assert_called_once()
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args[2]["per_round"][0]["success"], ["家园每日", AUTO_KEY, "自动买种子"])
        self.assertIsNone(self.host.preset_owner)
        self.assertIsNone(self.host._queue)

    def test_production_alone_does_not_enter_station_or_replay_harvest_after_interruption(self):
        self.garden.config["自动添加种子"] = True
        self.collect.config["孵化模式"] = "领取并补蛋"
        urgent = Member("daily_step", "mail", schedule=Schedule("once", clock="00:01", day="1970-01-01"))
        q = self.load(urgent, 家园每日=False, 自动生产=True, 生产方案="daily")
        queue_plans.save_plan(self.production_file, "daily", {"queue": []}, overwrite=True)
        self.dispatch("harvest", at=30)
        self.dispatch("mail", at=60)
        self.dispatch("replenish", at=61)
        self.assertTrue(q.finished)
        self.garden.claim.assert_called_once()
        self.garden.add_seeds.assert_not_called()
        self.collect.run.assert_not_called()
        self.claims.claim_mail.assert_called_once()
        self.replenish.ensure_main.assert_called_once_with(time_out=90)
        self.replenish.run_plan.assert_called_once_with("daily", shared_visit=False, rows=self.rows)
        self.assertEqual(self.report.call_args.args[2]["per_round"][0]["success"], [AUTO_KEY])

    def test_only_failed_step_retries_and_settings_are_snapshotted(self):
        self.garden.config["自动孵化"] = False
        self.seed.config["金麦种子"] = True
        seen = []

        def buy():
            seen.append(self.seed._requested())
            return len(seen) > 1

        self.seed.run = buy
        q = self.load(自动买种子=True)
        self.seed.config["派派种子"] = True
        self.dispatch("harvest")
        retry = self.dispatch("seed")
        self.assertEqual(retry.phase, "retry")
        self.report.assert_not_called()
        self.assertIs(self.dispatch("seed"), retry)
        self.assertTrue(q.finished)
        self.garden.claim.assert_called_once()
        self.assertEqual(seen, [["金麦种子"], ["金麦种子"]])
        self.assertEqual(self.seed._requested(), ["金麦种子", "派派种子"])
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args[2]["status"], "完成")

    def test_commission_yields_after_each_battle_and_reads_power_again(self):
        self.commission._get_power.side_effect = [90, 60, 60, 0]
        q = self.load(家园每日=False, 委托每日=True)
        first = self.dispatch("commission")
        self.assertEqual(first.phase, "yielded")
        self.assertEqual(first.checkpoint["battles"], 1)
        self.report.assert_not_called()
        self.dispatch("commission")
        self.assertEqual(self.commission.run_once.call_count, 2)
        self.assertEqual(self.commission.ui_ensure.call_args_list.count(call(page_main)), 2)
        self.assertTrue(q.finished)
        self.report.assert_called_once()

    def test_manual_event_preserves_the_open_board_and_stops_when_power_is_low(self):
        self.executor.current_task = self.commission
        self.host.loop = Mock(return_value=range(3))
        self.commission.running = self.commission._enabled = True
        self.commission._paused = False
        self.commission.config["选择委托"] = "祖灵战歌"
        self.commission.should_ensure_main_on_start = Mock(return_value=False)
        self.commission.run_once.return_value = None
        self.commission.run()
        self.commission.ensure_main.assert_not_called()
        self.commission._get_power.assert_not_called()
        self.commission.run_once.assert_called_once_with(None)
        self.commission.ui_ensure.assert_called_once_with(page_main)
        self.assertIsNone(self.host._queue)

    def test_event_commission_keeps_the_selected_stage_across_queue_turns(self):
        self.commission.config["选择委托"] = "祖灵战歌"
        self.commission.should_ensure_main_on_start = Mock(side_effect=[False, True])
        first = EventStage("告灵之章", 61, 30)
        second = EventStage("告灵之章", 31, 30)
        self.commission.run_once.side_effect = [first, second]
        self.commission.leave_event = Mock(side_effect=[31, 1])
        q = self.load(家园每日=False, 委托每日=True)
        self.assertEqual(self.dispatch("commission").phase, "yielded")
        self.commission.ensure_main.assert_not_called()
        self.report.assert_not_called()
        self.dispatch("commission")
        self.assertTrue(q.finished)
        self.commission.ensure_main.assert_called_once_with(time_out=90)
        self.assertEqual(self.commission.run_once.call_args_list, [call(None), call(first)])
        self.assertEqual(self.commission.leave_event.call_args_list, [call(first), call(second)])
        self.commission._get_power.assert_not_called()
        self.assertEqual(self.report.call_args.args[2]["status"], "完成")

    def test_event_timeout_does_not_replay_a_possibly_settled_battle(self):
        self.commission.config["选择委托"] = "祖灵战歌"
        self.commission.should_ensure_main_on_start = Mock(return_value=False)
        self.commission.run_once.return_value = EventStage("告灵之章", 61, 30)
        self.commission.leave_event = Mock(side_effect=TimeoutError("stale event balance"))
        q = self.load(家园每日=False, 委托每日=True)
        self.dispatch("commission")
        self.assertTrue(q.finished)
        self.commission.run_once.assert_called_once_with(None)
        self.assertEqual(self.report.call_args.args[2]["per_round"][0]["failed"], ["委托每日"])

    def test_each_accepted_battle_owns_its_retry_budget(self):
        self.commission._get_power.side_effect = [None, 90, 60, None, 60, 0]
        q = self.load(家园每日=False, 委托每日=True)
        self.assertEqual(self.dispatch("commission").phase, "retry")
        self.assertEqual(self.dispatch("commission").phase, "yielded")
        self.assertEqual(self.dispatch("commission").phase, "retry")
        self.dispatch("commission")
        self.assertTrue(q.finished)
        self.assertEqual(self.commission.run_once.call_count, 2)
        self.assertEqual(self.report.call_args.args[2]["status"], "完成")

    def test_retry_opt_out_terminates_only_that_step(self):
        self.seed.queue_replay_safe = False
        self.seed.run.return_value = False
        q = self.load(家园每日=False, 自动买种子=True)
        self.dispatch("seed")
        self.assertTrue(q.finished)
        self.seed.run.assert_called_once()
        self.seed.screenshot.assert_called_once()
        self.assertEqual(self.report.call_args.args[2]["per_round"][0]["failed"], ["自动买种子"])

    def test_failed_commission_blocks_dependent_rewards_only(self):
        self.row = replace(self.row, retries=0)
        self.commission._get_power.side_effect = [90, 90]
        q = self.load(家园每日=False, 委托每日=True, 每日收菜=True)
        self.dispatch("commission")
        self.dispatch("mail")
        self.dispatch("shop")
        self.assertTrue(q.finished)
        self.claims.claim_mail.assert_called_once()
        self.claims.claim_shop.assert_called_once()
        self.claims.claim_active.assert_not_called()
        self.claims.claim_big_month_card.assert_not_called()
        self.assertEqual(self.report.call_args.args[2]["status"], "部分失败")
        self.assertEqual(self.report.call_args.args[2]["per_round"][0]["failed"], ["委托每日"])

    def test_invalid_plan_is_rejected_before_any_purchase(self):
        self.garden.config["自动买种子"] = True
        with self.assertRaisesRegex(InvalidMember, "不能同时"):
            self.load(自动买种子=True)
        with self.assertRaises(InvalidMember):
            expand_daily(Plan((Member("group", "nested", children=(self.row,)),)), self.executor)
        with self.assertRaises(InvalidMember):
            expand_daily(Plan((Member("daily_step", "unknown"),)), self.executor)
        with self.assertRaises(InvalidMember):
            expand_daily(Plan((Member("daily_step", "incubate", options={"selective": "false"}),)), self.executor)
        with self.assertRaises(InvalidMember):
            expand_daily(Plan((Member("daily_step", "seed", options={"settings": {"金麦种子": 1}}),)), self.executor)
        self.seed.run.assert_not_called()
        self.garden.claim.assert_not_called()

    def start_production(self):
        with self.home.edit() as state:
            state.request(350000, 3)
            slot = Slot("workbench", 1, 350000, 3, 100, 0)
            state.start_slot(slot)
        return slot

    def run_plan(self, *rows, production=False):
        self.host.loop = Mock(return_value=range(16))
        self.host._load(Plan(rows, production=production, repeat=False))
        self.host._dispatch()
        self.assertTrue(self.host.queue.finished)

    def test_standalone_and_explicit_seed_actions_leave_active_slots_untouched(self):
        self.start_production()
        before = self.home.path.read_bytes()
        standalone = Member("task", f"{SeedShopTask.__module__}.SeedShopTask")
        for row in (standalone, Member("daily_step", "seed")):
            with self.subTest(kind=row.kind):
                self.seed.run.reset_mock()
                self.run_plan(row)
                self.seed.run.assert_called_once()
                self.garden.claim.assert_not_called()
                self.assertEqual(self.home.path.read_bytes(), before)
                with self.assertRaises(ReviewRequired):
                    self.host._load(Plan((row,), account="other", production=False))

    def test_daily_can_buy_while_harvest_is_pending_without_replaying_or_collecting(self):
        self.start_production()
        before = self.home.path.read_bytes()
        del self.garden.claim  # Use the actual harvest guard.
        self.garden.log_warning = Mock()
        with patch("src.tasks.onetime.home_daily_task.claim_home") as claim:
            self.run_plan(replace(self.row, options={"家园每日": True, "自动买种子": True}))
        claim.assert_not_called()
        self.collect.run.assert_not_called()
        self.seed.run.assert_called_once()
        self.assertEqual(self.home.path.read_bytes(), before)
        self.report.assert_called_once()
        (summary,) = self.report.call_args.args[2]["per_round"]
        self.assertEqual(summary["all"], ["家园每日"])
        self.assertEqual(summary["success"], ["自动买种子"])

    def test_home_preset_can_buy_then_add_without_waiting_for_production(self):
        self.start_production()
        before = self.home.path.read_bytes()
        del self.garden.claim
        self.garden.log_warning = Mock()
        self.garden.config.update({"自动买种子": True, "自动添加种子": True})
        steps = Mock()
        self.seed.run = steps.buy
        self.garden.add_seeds = steps.add
        with patch("src.tasks.onetime.home_daily_task.claim_home") as claim:
            self.run_plan(Member("task", f"{HomeDailyTask.__module__}.HomeDailyTask"))
        claim.assert_not_called()
        self.assertEqual(steps.mock_calls, [call.buy(), call.add()])
        self.assertEqual(self.home.path.read_bytes(), before)

    def test_seed_visit_does_not_replay_when_production_releases_harvest(self):
        slot = self.start_production()
        self.garden.config.update({"自动买种子": True, "自动添加种子": True, "自动孵化": False})
        events = []
        self.garden.claim.side_effect = lambda: events.append("harvest")
        self.seed.run.side_effect = lambda: events.append("buy")
        self.garden.add_seeds.side_effect = lambda: events.append("add")

        def finish(_):
            events.append("production")
            with self.home.edit() as state:
                state.credit_slots({slot.id: 3})
            return Done()

        self.host._produce = finish
        self.run_plan(self.row, production=True)
        self.assertEqual(events, ["buy", "add", "production", "harvest"])
        self.report.assert_called_once()

    def test_direct_step_validates_options_and_captures_current_task_settings(self):
        self.seed.config["派派种子"] = True
        row = Member("daily_step", "seed", options={"settings": {"红茄种子": True}})
        self.host._load(Plan((row,), production=False, repeat=False))
        self.seed.config["派派种子"] = False
        seen = []
        self.seed.run = lambda: seen.append(self.seed._requested())
        self.dispatch("seed")
        self.assertEqual(seen, [["红茄种子", "派派种子"]])
        self.assertEqual(self.seed._requested(), [])
        self.report.assert_not_called()

    def test_v1_keeps_original_order_and_schedule(self):
        row = replace(
            self.row,
            target=f"{HomeDailyTask.__module__}.HomeDailyTask",
            options={"自动添加种子": True},
            schedule=Schedule("daily", "11:35"),
        )
        plan = Plan((row,), production=False, version=1)
        (group,) = expand_daily(plan, self.executor).members
        self.assertEqual((group.id, group.schedule), (row.id, row.schedule))
        self.assertEqual([s.target for s in group.children], ["harvest", "hatch", "add_seeds"])
        self.assertFalse(any(s.schedule for s in group.children))
        self.assertEqual(row.options, {"自动添加种子": True})

    def test_v1_original_order_survives_v2_save_and_reload_for_both_daily_entries(self):
        self.garden.config["自动添加种子"] = True
        path = self.root / "saved.json"
        for cls in (HomeDailyTask, DailyTask):
            with self.subTest(task=cls):
                row = replace(self.row, target=f"{cls.__module__}.{cls.__name__}")
                fresh = Plan((row,), production=False)
                self.assertEqual(
                    [s.target for s in expand_daily(fresh, self.executor).members[0].children],
                    ["harvest", "add_seeds", "hatch"],
                )
                raw = {
                    "id": fresh.id,
                    "version": 1,
                    "members": [{"id": row.id, "target": row.target, "kind": "task"}],
                }
                imported = Plan.parse(raw)
                save_plan(cls.__name__, imported, path)
                for plan in (imported, load_plan(cls.__name__, path)):
                    self.assertEqual(plan.version, 2)
                    self.assertTrue(plan.members[0].legacy_home_order)
                    self.assertEqual(
                        [s.target for s in expand_daily(plan, self.executor).members[0].children],
                        ["harvest", "hatch", "add_seeds"],
                    )

    def test_stop_keeps_one_partial_report_without_opening_a_window_or_logging_in(self):
        self.garden.config["自动孵化"] = False
        self.daily.config.update({"每日收菜": True, "自动买种子": True, "自动打开汇总文件": True})
        self.claims.claim_mail.side_effect = TaskDisabledException()
        self.daily.login_flow = Mock()
        self.host.loop = Mock(return_value=range(8))
        self.executor.current_task = self.daily
        self.daily.running = self.daily._enabled = True
        self.daily._paused = False
        with patch("src.tasks.onetime.daily_task.open_local_path_with_default_app") as opened:
            with self.assertRaises(TaskDisabledException):
                self.daily.run()
            opened.assert_not_called()
        self.report.assert_called_once()
        summary = self.report.call_args.args[2]
        self.assertEqual(summary["status"], "已中止")
        (account,) = summary["per_round"]
        self.assertEqual(account["success"], ["家园每日"])
        self.assertEqual(account["aborted"], ["每日收菜"])
        self.assertEqual(account["all"], ["自动买种子"])
        self.daily.login_flow.assert_not_called()
        self.seed.run.assert_not_called()
        self.claims.claim_shop.assert_not_called()

    def test_global_shiny_stop_for_next_account_is_observed_before_login(self):
        guard = ShinyGuard(self.root / "holds.json")
        self.daily.config.update({"多账户模式": True, "生成汇总文件": False})
        self.daily.get_account_list = Mock(
            return_value=[{"account_id": "one", "username": "first"}, {"account_id": "two", "username": "second"}]
        )
        self.daily.login_flow = Mock(return_value=True)
        self.daily.home_daily.run = Mock()
        guard.protect("one", "risky", 100000)
        guard.protect("two", "stop", 100000)
        with (
            patch("src.tasks.account_session.terminal_store", self.home),
            patch("src.tasks.daily.account_mixin.shiny_guard", guard),
            self.assertRaisesRegex(RuntimeError, "闪光保护"),
        ):
            self.daily.run()
        self.daily.login_flow.assert_called_once_with("first")
        self.daily.home_daily.run.assert_called_once_with()
        self.assertEqual(self.daily.current_account_id, "")
        self.assertEqual(len(self.daily.daily_runner.final_summary["per_round"]), 1)

    def test_new_home_request_between_accounts_blocks_second_login(self):
        self.daily.config.update({"多账户模式": True, "账号列表": "first\nsecond", "生成汇总文件": False})
        self.daily.login_flow = Mock(return_value=True)

        def new_order():
            with self.home.edit() as state:
                state.request(ITEM, 1)

        self.daily.home_daily.run = new_order
        with patch("src.tasks.account_session.terminal_store", self.home), self.assertRaisesRegex(RuntimeError, "家园"):
            self.daily.run()
        self.daily.login_flow.assert_called_once_with("first")
        self.assertEqual(self.daily.current_account_id, "")
        self.assertEqual(len(self.daily.daily_runner.final_summary["per_round"]), 1)
