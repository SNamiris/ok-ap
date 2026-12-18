"""Daily presets borrow the same executor slot and schedule one action at a time."""

import time
from dataclasses import replace
from unittest.mock import Mock, call, patch

from ok import FinishedException, TaskDisabledException, WaitFailedException

from src.account import store as accounts
from src.account.context import AccountScope
from src.account.session import bind_session
from src.core import queue_plans
from src.data.home_products import AUTO_KEY, PLAN_KEY
from src.data.page import page_main
from src.home.account_ledger import ledger_for
from src.home.hatch_config import COLLECT, FILTERED, MODE, ORDERED, REFILL, SPECIAL, STRATEGY
from src.home.terminal import Slot
from src.interaction.mouse import InputFocusError
from src.super_queue.control import prepare_batch_start
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import Done, History
from src.super_queue.shiny import shiny_guard
from src.super_queue.store import TimingStore, load_plan, save_plan
from src.tasks.account_batch_store import AccountBatch, AccountBlock
from src.tasks.account_session import QueueEnvironment
from src.tasks.daily.queue_adapter import expand_daily
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import (
    COMMISSION_RETURN_BOX,
    COMMISSION_START_BOX,
    EVENT_TEAM_TITLE_BOX,
    CommissionDailyTask,
    EventStage,
)
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.queue_members import InvalidMember, ReviewRequired
from tests.test_super_queue_host import ITEM, QueueFixture


def run_daily_blocks(host, path, row, identities):
    plan = Plan((row,), repeat=False, production=False)
    save_plan("daily", plan, path)
    batch = AccountBatch("daily", tuple(AccountBlock(uid, plan.id) for uid in identities))
    prepare_batch_start(host, batch, plans_path=path)
    return host.run()


class DailyQueueFixture(QueueFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(shiny_guard, "_clear_listeners", set()))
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

    def prepare_accounts(self, *names):
        accounts.sync_account_list_text("\n".join(names))
        self.login = self.enterContext(patch("src.tasks.account_batch.login_account", return_value=True))
        self.host.loop = Mock(return_value=range(16))
        self.identities = tuple(accounts.resolve_account_id(name) for name in names)
        return self.identities

    def run_blocks(self):
        return run_daily_blocks(self.host, self.root / "daily.json", self.row, self.identities)


class DailyQueueCase(DailyQueueFixture):
    def test_blueprint_keeps_daily_order_and_dependencies(self):
        daily = {
            "家园每日": True,
            AUTO_KEY: True,
            PLAN_KEY: "day",
            "委托每日": True,
            "每日收菜": True,
            "自动买种子": True,
        }
        self.garden.config["自动添加种子"] = True
        plan = expand_daily(Plan((replace(self.row, options=daily),), production=False, repeat=False), self.executor)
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
        self.assertEqual(group.children[2].options["settings"], self.collect.config)
        self.assertEqual(group.children[3].options["name"], "day")
        self.assertEqual(group.children[7].depends_on, (group.children[4].id,))
        self.assertEqual(group.children[8].depends_on, (group.children[4].id,))

    def test_hatch_uses_current_task_settings_unless_overridden_and_preserves_timers(self):
        self.collect.config.update({MODE: REFILL, STRATEGY: ORDERED, SPECIAL: False})
        rows = [
            (Member("daily_step", "hatch"), REFILL, ORDERED, False),
            (Member("daily_step", "hatch", options={"settings": {MODE: COLLECT}}), COLLECT, ORDERED, False),
            (Member("daily_step", "hatch", options={"settings": {SPECIAL: True}}), REFILL, ORDERED, True),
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

    def test_current_account_and_explicit_block_use_the_same_daily_and_home_overrides(self):
        first, second = self.prepare_accounts("first", "second")
        accounts.set_account_task_overrides(first, "HomeDailyTask", {"自动孵化": True})
        accounts.set_account_task_overrides(second, "HomeDailyTask", {"自动孵化": False})
        accounts.set_account_task_overrides(second, "DailyTask", {"每日收菜": True})
        accounts.set_account_task_overrides(second, "ClaimDailyTask", {"删除已读邮件": False})
        observed = []
        self.garden.claim.side_effect = lambda: observed.append(("harvest", self.garden.current_account_id))
        self.collect.run.side_effect = lambda: observed.append(("hatch", self.collect.current_account_id))
        self.claims.claim_mail.side_effect = lambda: observed.append(
            ("mail", self.claims.current_account_id, self.claims.config["删除已读邮件"])
        )
        bind_session(self.host, second)
        self.daily.run()
        self.login.assert_not_called()
        expected = [("harvest", second), ("mail", second, False)]
        self.assertEqual(observed, expected)
        self.run_blocks()
        self.assertEqual(self.login.call_args_list, [call(self.host, "first"), call(self.host, "second")])
        self.assertEqual(observed, [*expected, ("harvest", first), ("hatch", first), *expected])
        reports = [item.args[2] for item in self.report.call_args_list]
        self.assertEqual([report["account_id"] for report in reports], [second, first, second])
        self.assertEqual(reports[0], reports[2])
        self.assertIsNot(reports[0], reports[2])
        self.assertTrue(self.garden.config["自动孵化"])
        self.assertTrue(self.claims.config["删除已读邮件"])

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
        self.assertEqual(self.report.call_args.args[2]["success"], ["家园每日", AUTO_KEY, "自动买种子"])
        self.assertIsNone(self.host.preset_owner)
        self.assertIsNone(self.host._queue)

    def test_direct_launch_of_commission_and_claim_reuses_the_only_host(self):
        self.assertIsNone(self.executor.current_task)
        self.host.loop = Mock(return_value=range(8))
        self.commission._get_power.side_effect = [90, 60, 60, 0]
        with patch.object(self.host, "run_preset", wraps=self.host.run_preset) as start:
            self.commission.run()
            self.claims.run()
        self.assertEqual([launch.kwargs["owner"] for launch in start.call_args_list], [self.commission, self.claims])
        self.assertEqual(self.commission.run_once.call_count, 2)
        self.claims.claim_mail.assert_called_once()
        self.claims.claim_shop.assert_called_once()
        self.claims.claim_active.assert_called_once()
        self.claims.claim_big_month_card.assert_called_once()
        self.report.assert_not_called()
        self.assertIsNone(self.host._queue)
        self.assertIsNone(self.host.environment)

    def test_same_group_reports_each_occurrence_once_without_reusing_prior_failures(self):
        self.garden.config["自动孵化"] = False
        self.garden.claim.side_effect = [False, True]
        self.garden.screenshot.side_effect = OSError("disk full")
        self.host._load(Plan((replace(self.row, retries=0),), production=False, repeat=True))
        now = time.time()
        first = self.dispatch("harvest", at=now)
        self.report.assert_called_once()
        second = self.dispatch("harvest", at=now + 60)
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(self.garden.claim.call_count, 2)
        self.garden.screenshot.assert_called_once()
        self.assertEqual(self.report.call_count, 2)
        failed, ok = [c.args[2] for c in self.report.call_args_list]
        self.assertEqual(failed["failed"], ["家园每日"])
        self.assertEqual(ok["success"], ["家园每日"])
        self.assertFalse(ok["failure_details"])

    def test_failure_to_enter_home_is_reported_without_input_or_replaying_other_steps(self):
        self.garden.ensure_main.side_effect = WaitFailedException("main unavailable")
        self.row = replace(self.row, retries=0, on_failure="stop")
        queue = self.load(每日收菜=True)
        self.dispatch("harvest")
        self.assertTrue(queue.stopped)
        self.garden.claim.assert_not_called()
        self.collect.run.assert_not_called()
        self.claims.claim_mail.assert_not_called()
        self.assertEqual(self.report.call_args.args[2]["failed"], ["家园每日"])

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
        self.assertEqual(self.report.call_args.args[2]["success"], [AUTO_KEY])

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
        self.assertNotIn(call(page_main), self.commission.ui_ensure.call_args_list)
        self.dispatch("commission")
        self.assertEqual(self.commission.run_once.call_count, 2)
        self.commission.ensure_main.assert_called_once_with(time_out=90)
        self.assertEqual(self.commission.ui_ensure.call_args_list.count(call(page_main)), 1)
        self.assertTrue(q.finished)
        self.report.assert_called_once()

    def test_manual_event_replays_two_battles_without_reopening_the_menu(self):
        task = self.commission
        del task.run_once
        self.executor.current_task = task
        task.running = task._enabled = True
        task._paused = False
        task.config.update({"选择委托": "祖灵战歌", "使用游戏内自动战斗": True})
        self.host.loop = Mock(return_value=range(6))
        # Keep the real entry, settlement, power checks and exit. Only the screen and inputs are simulated.
        now = 0
        actions = []
        boards = {"first": 120, "second": 30, "empty": 0}

        def frames():
            nonlocal now
            # The first two frames after returning still show the old balance.
            sequence = (
                "first first team combat result first first "
                "second second team combat result empty empty empty menu main"
            )
            for frame in sequence.split():
                now += 1
                yield frame
            self.fail("Extra frame after returning to the main screen")

        task.next_frame = Mock(side_effect=frames())
        task.active_time = lambda: now
        task.box_of_screen = lambda *bounds: bounds
        task.is_loading_screen = task._handle_bond_level_up = Mock(return_value=False)
        task._event_menu_visible = lambda frame: frame == "menu"
        task._event_challenge = lambda frame, names: "challenge" if frame in boards else None
        task._read_event_stage = lambda frame: EventStage("告灵之章", boards[frame], 30)
        task._game_auto_combat_enabled = lambda frame: True if frame == "combat" else None
        task._ui_page_appear_in_frame = lambda page, frame: page == page_main and frame == "main"
        task.find_button = lambda box, *, frame, thresholds: {
            (COMMISSION_START_BOX, "team"): "start",
            (COMMISSION_RETURN_BOX, "result"): "return",
        }.get((box, frame))
        task.ocr = lambda box, *, frame, match: frame == "team" and box == EVENT_TEAM_TITLE_BOX and match == "告灵之章"
        task.click = task.send_key = actions.append
        task.run()
        self.assertEqual(actions, ["challenge", "start", "return"] * 2 + ["esc", "esc"])
        task.ensure_main.assert_not_called()
        task.ui_ensure.assert_not_called()
        task.screenshot.assert_not_called()
        self.assertIsNone(self.host._queue)

    def test_single_commission_never_continues_on_spare_power(self):
        for options in ({}, {"until_empty": False}):
            with self.subTest(options=options):
                member = Member("daily_step", "commission", options=options)
                self.host._load(Plan((member,), production=False, repeat=False))
                self.commission.run_once.reset_mock()
                self.commission.ui_ensure.reset_mock()
                self.commission._get_power.side_effect = [120, 90]
                self.dispatch("commission")
                self.assertTrue(self.host.queue.finished)
                self.commission.run_once.assert_called_once()
                self.assertEqual(self.commission.ui_ensure.call_args_list.count(call(page_main)), 1)

    def _run_two_accounts(self, *, review=False):
        self.first, self.second = self.prepare_accounts("one", "two")
        self.daily.config.update({"家园每日": False, "委托每日": True})
        with (
            patch.object(self.host, "run_preset", side_effect=AssertionError("nested queue")),
            patch.object(self.commission, "run", side_effect=AssertionError("nested commission")),
        ):
            if review:
                with self.assertRaises(ReviewRequired):
                    self.run_blocks()
            else:
                self.run_blocks()
        self.assertEqual(self.commission.current_account_id, "")
        self.assertIsNone(self.host.commission_visit)
        self.assertEqual(self.report.call_count, 1 if review else 2)
        return [report.args[2] for report in self.report.call_args_list]

    def test_multi_account_runs_the_same_power_checks_without_starting_child_queues(self):
        self.commission._get_power.side_effect = [90, 60, 60, 0, 30, 0]
        battles = []
        self.commission.run_once.side_effect = lambda: battles.append(self.commission.current_account_id)
        reports = self._run_two_accounts()
        self.assertEqual(battles, [self.first, self.first, self.second])
        self.assertEqual(self.commission._get_power.call_count, 6)
        self.assertEqual(self.commission.ui_ensure.call_args_list.count(call(page_main)), 2)
        self.assertEqual([row["success"] for row in reports], [["委托每日"]] * 2)
        self.assertEqual([row["account_id"] for row in reports], [self.first, self.second])

    def test_event_chapter_and_cost_do_not_carry_across_logins(self):
        task = self.commission
        task.config["选择委托"] = "祖灵战歌"
        task.should_ensure_main_on_start = Mock(return_value=False)
        first = EventStage("告灵之章", 60, 30)
        paid = replace(first, power=30)
        other = EventStage("归胜之章", 20, 20)
        task.run_once.side_effect = [first, paid, other]
        task._confirm_event = Mock(side_effect=[paid, replace(paid, power=0), replace(other, power=0)])
        exited = []
        task.leave_event = Mock(side_effect=lambda: exited.append(task.current_account_id))
        reports = self._run_two_accounts()
        self.assertEqual(task.run_once.call_args_list, [call(None), call(paid), call(None)])
        self.assertEqual(exited, [self.first, self.second])
        self.assertEqual([row["success"] for row in reports], [["委托每日"]] * 2)

    def test_multi_account_unverified_settlement_cannot_report_success_or_switch_again(self):
        self.commission._get_power.side_effect = [90, 90]
        reports = self._run_two_accounts(review=True)
        self.commission.run_once.assert_called_once()
        self.login.assert_called_once_with(self.host, "one")
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["failed"], ["委托每日"])
        self.assertEqual(reports[0]["success"], [])

    def test_manual_event_preserves_the_open_board_and_stops_when_power_is_low(self):
        self.executor.current_task = self.commission
        self.host.loop = Mock(return_value=range(3))
        self.commission.running = self.commission._enabled = True
        self.commission._paused = False
        self.commission.config["选择委托"] = "祖灵战歌"
        self.commission.should_ensure_main_on_start = Mock(return_value=False)
        self.commission.run_once.return_value = None
        self.commission.leave_event = Mock()
        self.commission.run()
        self.commission.ensure_main.assert_not_called()
        self.commission._get_power.assert_not_called()
        self.commission.run_once.assert_called_once_with(None)
        self.commission.leave_event.assert_called_once_with()
        self.commission.ui_ensure.assert_not_called()
        self.assertIsNone(self.host._queue)

    def test_event_commission_keeps_the_selected_stage_across_queue_turns(self):
        self.commission.config["选择委托"] = "祖灵战歌"
        self.commission.should_ensure_main_on_start = Mock(return_value=False)
        first = EventStage("告灵之章", 61, 30)
        second = EventStage("告灵之章", 31, 30)
        self.commission.run_once.side_effect = [first, second]
        self.commission._confirm_event = Mock(side_effect=[second, replace(second, power=1)])
        self.commission.leave_event = Mock()
        q = self.load(家园每日=False, 委托每日=True)
        self.assertEqual(self.dispatch("commission").phase, "yielded")
        self.commission.ensure_main.assert_not_called()
        self.commission.leave_event.assert_not_called()
        self.report.assert_not_called()
        self.dispatch("commission")
        self.assertTrue(q.finished)
        self.commission.ensure_main.assert_not_called()
        self.commission.should_ensure_main_on_start.assert_called_once_with()
        self.assertEqual(self.commission.run_once.call_args_list, [call(None), call(second)])
        self.assertEqual(self.commission._confirm_event.call_args_list, [call(first), call(second)])
        self.commission.leave_event.assert_called_once_with()
        self.commission._get_power.assert_not_called()
        self.assertEqual(self.report.call_args.args[2]["status"], "完成")

    def test_event_timeout_does_not_replay_a_possibly_settled_battle(self):
        self.commission.config["选择委托"] = "祖灵战歌"
        self.commission.should_ensure_main_on_start = Mock(return_value=False)
        self.commission.run_once.return_value = EventStage("告灵之章", 61, 30)
        self.commission._confirm_event = Mock(side_effect=TimeoutError("stale event balance"))
        self.commission.leave_event = Mock()
        q = self.load(家园每日=False, 委托每日=True)
        self.dispatch("commission")
        self.assertTrue(q.finished)
        self.commission.run_once.assert_called_once_with(None)
        self.commission.screenshot.assert_called_once()
        self.commission.leave_event.assert_called_once_with()
        self.assertEqual(self.report.call_args.args[2]["failed"], ["委托每日"])

    def _event_with_due_mail(self):
        # The timer becomes due while the first battle owns the game.
        timer = Member("daily_step", "mail", schedule=Schedule("once", clock="00:01", day="1970-01-01"))
        clock = self.enterContext(patch("src.tasks.onetime.super_queue_task.time"))
        clock.time.return_value = 50
        actions = []
        task = self.commission
        task.config["选择委托"] = "祖灵战歌"
        task.should_ensure_main_on_start = Mock(side_effect=[False, True])
        task.ensure_main.side_effect = lambda **kwargs: actions.append("main")
        self.claims.claim_mail.side_effect = lambda: actions.append("mail")
        self.host.loop = Mock(return_value=range(8))
        q = self.load(timer, 家园每日=False, 委托每日=True)
        history = q.state.history[timer.id]

        def battle(previous):
            actions.append(("battle", previous))
            clock.time.return_value = 62
            return EventStage("告灵之章", 120 if previous is None else 30, 30)

        task.run_once.side_effect = battle
        task._confirm_event = Mock(side_effect=[EventStage("告灵之章", 30, 30), EventStage("告灵之章", 0, 30)])
        task.leave_event = Mock(side_effect=lambda: actions.append(("exit", history.last_slot, task.commission_name)))
        task.config["选择委托"] = "银光闪闪"
        return q, history, actions

    def test_timer_closes_original_event_before_claim_then_restores_its_checkpoint(self):
        q, history, actions = self._event_with_due_mail()
        self.host._dispatch()
        self.assertTrue(q.finished)
        self.assertEqual(history.last_slot, 60)
        self.assertEqual(
            actions,
            [
                ("battle", None),
                ("exit", -1, "祖灵战歌"),
                "mail",
                "main",
                ("battle", EventStage("告灵之章", 30, 30)),
                ("exit", 60, "祖灵战歌"),
            ],
        )
        self.assertEqual(self.commission.commission_name, "银光闪闪")
        self.assertIsNone(self.host.commission_visit)
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args[2]["success"], ["委托每日"])

    def test_failed_handoff_does_not_consume_a_timer_or_repeat_the_battle(self):
        q, history, actions = self._event_with_due_mail()
        self.commission.leave_event.side_effect = TimeoutError("no main HUD")
        with self.assertRaises(ReviewRequired):
            self.host._dispatch()
        self.assertEqual(actions, [("battle", None)])
        self.assertEqual(history.last_slot, -1)
        self.assertEqual(q.state.runs[self.row.id].checkpoint["battles"], 1)
        self.assertEqual(self.commission.current_account_id, "")
        self.assertNotIn("queue_context", vars(self.commission))
        self.commission.screenshot.assert_called_once()
        self.claims.claim_mail.assert_not_called()

    def test_interrupted_visit_is_discarded_without_input_and_restart_starts_fresh(self):
        self.executor.current_task = self.commission
        self.commission.running = self.commission._enabled = True
        self.commission._paused = False
        self.commission._get_power.side_effect = [90, 60, 60, 0]
        self.host.loop = Mock(return_value=range(4))
        self.host.sleep.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.commission.run()
        self.assertIsNone(self.host.commission_visit)
        self.assertNotIn(call(page_main), self.commission.ui_ensure.call_args_list)
        self.host.sleep.side_effect = None
        self.commission.run()
        self.assertEqual(self.commission.ensure_main.call_count, 2)
        self.assertEqual(self.commission.ui_ensure.call_args_list.count(call(page_main)), 1)
        self.assertIsNone(self.host.commission_visit)

    def test_unconfirmed_daily_deduction_never_uses_the_retry_budget(self):
        self.commission._get_power.side_effect = [120, 120]
        q = self.load(家园每日=False, 委托每日=True)
        self.dispatch("commission")
        self.assertTrue(q.finished)
        self.commission.run_once.assert_called_once()
        self.commission.screenshot.assert_called_once()
        self.assertEqual(self.host.environment.review, "待核对")
        self.assertEqual(self.report.call_args.args[2]["failed"], ["委托每日"])

    def test_stop_or_lost_focus_during_unconfirmed_settlement_diagnostics_never_exits_the_page(self):
        for signal in (TaskDisabledException(), FinishedException(), InputFocusError("focus changed")):
            with self.subTest(signal=type(signal).__name__):
                self.commission._get_power.side_effect = [90, 90]
                self.commission.screenshot.side_effect = signal
                self.commission.run_once.reset_mock()
                self.load(家园每日=False, 委托每日=True, 每日收菜=True)
                with self.assertRaises(type(signal)) as caught:
                    self.dispatch("commission")
                self.assertIs(caught.exception, signal)
                self.commission.run_once.assert_called_once()
                self.assertEqual(self.host.environment.review, "待核对")
                self.assertNotIn(call(page_main), self.commission.ui_ensure.call_args_list)
                self.claims.claim_mail.assert_not_called()

    def test_unexpected_post_battle_error_stops_before_issuing_more_input(self):
        self.commission._get_power.side_effect = [90, RuntimeError("capture failed")]
        self.load(家园每日=False, 委托每日=True, 每日收菜=True)
        with self.assertRaises(ReviewRequired):
            self.dispatch("commission")
        self.commission.run_once.assert_called_once()
        self.commission.screenshot.assert_called_once()
        self.assertNotIn(call(page_main), self.commission.ui_ensure.call_args_list)
        self.claims.claim_mail.assert_not_called()

    def test_pause_completed_between_dispatches_invalidates_the_open_board(self):
        self.commission._get_power.side_effect = [90, 60, 60, 0]
        q = self.load(家园每日=False, 委托每日=True)
        self.dispatch("commission")
        self.executor.pause_start = time.time()
        self.host.loop = Mock(return_value=range(5))
        self.host._dispatch()
        self.assertTrue(q.finished)
        self.assertEqual(self.commission.ensure_main.call_count, 2)
        self.assertEqual(self.commission.ui_ensure.call_args_list.count(call(page_main)), 2)

    def test_new_execution_blocks_handoff_without_sending_input_to_the_next_block(self):
        self.commission._get_power.side_effect = [90, 60]
        self.load(家园每日=False, 委托每日=True)
        self.dispatch("commission")
        self.host.execution_id = "new-execution"
        self.host.loop = Mock(return_value=range(4))
        with self.assertRaises(ReviewRequired):
            self.host._dispatch()
        self.assertNotIn(call(page_main), self.commission.ui_ensure.call_args_list)
        self.commission.run_once.assert_called_once()

    def test_pause_invalidates_board_and_checks_main_again_before_the_next_battle(self):
        self.commission._get_power.side_effect = [90, 60, 60, 0]
        q = self.load(家园每日=False, 委托每日=True)
        self.dispatch("commission")
        self.executor.paused = True
        self.host.loop = Mock(return_value=range(5))

        def resume(_):
            self.assertNotIn(call(page_main), self.commission.ui_ensure.call_args_list)
            self.executor.paused = False

        self.executor.sleep.side_effect = resume
        self.host._dispatch()
        self.assertTrue(q.finished)
        self.assertEqual(self.commission.ensure_main.call_count, 2)
        self.assertEqual(self.commission.ui_ensure.call_args_list.count(call(page_main)), 2)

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
        self.assertEqual(self.report.call_args.args[2]["failed"], ["自动买种子"])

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
        self.assertEqual(self.host.environment.review, "待核对")
        self.assertEqual(self.report.call_args.args[2]["failed"], ["委托每日"])

    def test_invalid_plan_is_rejected_before_any_purchase(self):
        self.garden.config["自动买种子"] = True
        with self.assertRaisesRegex(InvalidMember, "不能同时"):
            self.load(自动买种子=True)
        with self.assertRaises(InvalidMember):
            expand_daily(Plan((Member("group", "nested", children=(self.row,)),)), self.executor)
        with self.assertRaises(InvalidMember):
            expand_daily(Plan((Member("daily_step", "unknown"),)), self.executor)
        with self.assertRaises(InvalidMember):
            expand_daily(
                Plan((Member("daily_step", "hatch", options={"settings": {SPECIAL: "false"}}),)), self.executor
            )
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
                other = accounts.resolve_account_id("other", create_if_missing=True)
                bind_session(self.host, other)
                plan = Plan((row,), production=False)
                self.host._load(plan)
                self.assertEqual(self.host.home_store.read().account, other)
                self.assertFalse(self.host.home_store.read().slots)
                self.assertEqual(self.home.path.read_bytes(), before)
                with (
                    patch("src.tasks.account_session.ledger_for", return_value=self.home),
                    self.assertRaises(ReviewRequired),
                ):
                    self.host._load(plan)
                bind_session(self.host, "")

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
        summary = self.report.call_args.args[2]
        self.assertEqual(summary["pending"], ["家园每日"])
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

    def test_saved_daily_presets_keep_the_same_sequence_and_root_timer(self):
        self.garden.config["自动添加种子"] = True
        path = self.root / "saved.json"
        for cls in (HomeDailyTask, DailyTask):
            with self.subTest(task=cls):
                row = replace(self.row, target=f"{cls.__module__}.{cls.__name__}", schedule=Schedule("daily", "11:35"))
                plan = Plan((row,), production=False)
                save_plan(cls.__name__, plan, path)
                for source in (plan, load_plan(cls.__name__, path)):
                    (group,) = expand_daily(source, self.executor).members
                    self.assertEqual((group.id, group.schedule), (row.id, row.schedule))
                    self.assertEqual([s.target for s in group.children], ["harvest", "add_seeds", "hatch"])
                    self.assertFalse(any(s.schedule for s in group.children))

    def test_stop_keeps_one_partial_report_without_opening_a_window_or_logging_in(self):
        self.garden.config["自动孵化"] = False
        self.daily.config.update({"每日收菜": True, "自动买种子": True, "自动打开汇总文件": True})
        self.claims.claim_mail.side_effect = TaskDisabledException()
        login = self.enterContext(patch("src.tasks.account_batch.login_account"))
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
        self.assertEqual(summary["success"], ["家园每日"])
        self.assertEqual(summary["aborted"], ["每日收菜"])
        self.assertEqual(summary["pending"], ["自动买种子"])
        login.assert_not_called()
        self.seed.run.assert_not_called()
        self.claims.claim_shop.assert_not_called()

    def test_global_shiny_stop_for_next_account_is_observed_before_login(self):
        first, second = self.prepare_accounts("first", "second")
        self.daily.config["生成汇总文件"] = False
        self.garden.config["自动孵化"] = False

        def protect():
            self.assertEqual(self.garden.current_account_id, first)
            shiny_guard.protect(second, "stop", 100000)

        self.garden.claim.side_effect = protect
        with self.assertRaisesRegex(ReviewRequired, "闪光保护"):
            self.run_blocks()
        self.login.assert_called_once_with(self.host, "first")
        self.garden.claim.assert_called_once_with()
        self.assertEqual(self.daily.current_account_id, "")
        self.report.assert_not_called()

    def test_new_unconfirmed_start_between_accounts_blocks_second_login(self):
        first, second = self.prepare_accounts("first", "second")
        self.daily.config["生成汇总文件"] = False
        self.garden.config["自动孵化"] = False

        def new_order():
            with self.host.home_store.edit(account=first) as state:
                state.request(350000, 3)
                state.reserve_start(350000, 3, building="workbench", index=1)

        self.garden.claim.side_effect = new_order
        with self.assertRaises(ReviewRequired):
            self.run_blocks()
        self.login.assert_called_once_with(self.host, "first")
        self.assertIsNotNone(ledger_for(first).read().starting)
        self.assertFalse(ledger_for(second).read().unsettled)
        self.assertEqual(self.daily.current_account_id, "")
        self.report.assert_not_called()

    def test_new_confirmed_request_stays_in_original_ledger_across_login(self):
        first, second = self.prepare_accounts("first", "second")
        self.garden.config["自动孵化"] = False

        def new_order():
            if self.garden.current_account_id == first:
                with self.host.home_store.edit(account=first) as state:
                    state.request(ITEM, 1)

        self.garden.claim.side_effect = new_order
        self.run_blocks()
        self.assertEqual(self.login.call_args_list, [call(self.host, "first"), call(self.host, "second")])
        self.assertEqual(self.garden.claim.call_count, 2)
        self.assertEqual([request.item for request in ledger_for(first).read().pending], [ITEM])
        self.assertFalse(ledger_for(second).read().unsettled)
        self.assertEqual(self.report.call_count, 2)
        self.assertEqual([item.args[2]["account_id"] for item in self.report.call_args_list], [first, second])

    def test_block_expansion_applies_explicit_options_before_overrides_and_freezes_each_task(self):
        first, second = self.prepare_accounts("first", "second")
        daily = replace(self.row, options={"委托每日": True})
        explicit = Member("daily_step", "commission", options={"settings": {"选择委托": "结晶萃取"}})
        plan = Plan((daily, explicit), production=False, repeat=False)
        overrides = {
            "DailyTask": {"委托每日": False, "每日收菜": True},
            "HomeDailyTask": {"自动孵化": False},
            "CommissionDailyTask": {"选择委托": "祖灵战歌"},
        }
        for task, values in overrides.items():
            accounts.set_account_task_overrides(first, task, values)
        env = QueueEnvironment(AccountScope.load(first))
        group, solo = expand_daily(plan, self.executor, environment=env).members
        self.assertEqual(
            [step.target for step in group.children], ["harvest", "commission", "mail", "shop", "activity", "monthly"]
        )
        self.assertEqual(group.children[1].options["settings"]["选择委托"], "祖灵战歌")
        self.assertEqual(solo.options["settings"]["选择委托"], "结晶萃取")
        self.assertEqual(plan.members[0].options, {"委托每日": True})
        self.claims.config["删除已读邮件"] = False
        self.assertEqual(expand_daily(plan, self.executor, environment=env).members, (group, solo))
        next_env = QueueEnvironment(AccountScope.load(second))
        other = expand_daily(plan, self.executor, environment=next_env).members[0]
        self.assertEqual([step.target for step in other.children], ["harvest", "hatch", "commission"])
        self.assertEqual(other.children[-1].options["settings"]["选择委托"], "银光闪闪")
        self.login.assert_not_called()
        self.garden.claim.assert_not_called()
        self.commission.run_once.assert_not_called()
