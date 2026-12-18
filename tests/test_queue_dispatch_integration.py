"""Integration of ordinary launchers, the queue host, and group scheduling without game input."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok import TaskDisabledException

from src.account import store as accounts
from src.account.session import bind_session
from src.home.account_ledger import ledger_for
from src.home.scheduler import Visit
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteInputReleaseError
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import Done
from src.super_queue.shiny import ShinyGuard
from src.tasks.onetime.chiyo_task import ChiyoTask
from src.tasks.onetime.home_inventory_task import HomeInventoryTask
from src.tasks.queue_members import InvalidMember
from tests.test_super_queue_host import ITEM, QueueFixture


class DispatchIntegration(QueueFixture):
    def setUp(self):
        super().setUp()
        self.guard = ShinyGuard(self.root / "shiny.json")
        self.enterContext(patch("src.tasks.onetime.super_queue_task.shiny_guard", self.guard))

    def step(self, number, **kwargs):
        return Member("task", self.member.target, options={"count": number}, **kwargs)

    def test_due_atom_waits_for_action_and_due_group_waits_for_group_even_past_grace(self):
        slot = datetime(2026, 12, 15, 8, tzinfo=UTC).timestamp()
        clock = self.enterContext(patch("src.tasks.onetime.super_queue_task.time"))
        clock.time.return_value = slot - 2
        schedule = Schedule(grace=0)
        route = Member("group", "route", children=tuple(self.step(i) for i in (1, 2, 3)))
        daily = Member("group", "daily", schedule=schedule, children=(self.step(5), self.step(6)))
        extra = self.step(4, schedule=schedule)
        seen = []

        def work():
            number = self.child.config["count"]
            ctx = self.child.queue_context
            seen.append((number, ctx.run.id))
            if number == 2:
                clock.time.return_value = slot
                self.assertFalse(ctx.boundary({"next": 1}))
                seen.append(("end", ctx.run.id))
            if number == 4:
                clock.time.return_value = slot + 20
                self.assertFalse(ctx.should_yield())

        self.child.run.side_effect = work
        self.host.loop = Mock(return_value=range(6))
        self.host.pending_plan = Plan((route, daily, extra), production=False, offset=0)
        self.host.run()
        self.assertEqual([value for value, _ in seen], [1, 2, "end", 4, 3, 5, 6])
        self.assertEqual(len({uid for value, uid in seen if value in (1, 2, 3)}), 1)
        self.assertEqual(self.host.snapshot.history[daily.id].last_slot, slot)

    def test_explicit_failure_retries_only_opted_in_action_in_a_finite_group(self):
        first, second = self.step(1), self.step(2, retry_interval=0, retries=1)
        plan = Plan(
            (Member("group", "once", children=(first, second), min_cycle_ms=90000),), repeat=False, production=False
        )
        for replay, expected in ((True, [1, 2, 2]), (False, [1, 2])):
            with self.subTest(replay=replay):
                self.child.queue_replay_safe = replay
                seen = []

                def work():
                    number = self.child.config["count"]
                    seen.append(number)
                    return len(seen) != 2

                self.child.run.side_effect = work
                self.host.pending_plan = plan
                self.host.run()
                self.assertEqual(seen, expected)
                self.assertEqual(self.host.snapshot.history[plan.members[0].id].result, "done" if replay else "failed")
                self.assertFalse(self.host.snapshot.runs)

    def test_borrowed_executor_slot_does_not_restore_owner_after_stop(self):
        self.executor.current_task = self.child
        self.child._enabled = self.child.running = True
        self.child.exit_after_task = True
        before = self.host.info

        def stop():
            self.assertIs(self.host.preset_owner, self.child)
            self.assertIs(self.child.info, self.host.info)
            self.child._enabled = self.child.running = self.child.exit_after_task = False
            self.child._paused = True
            raise TaskDisabledException()

        self.child.run.side_effect = stop
        with self.assertRaises(TaskDisabledException):
            self.host.run_preset(Plan((self.member,), repeat=False, production=False), owner=self.child)
        self.assertFalse(self.child._enabled or self.child.running or self.child.exit_after_task)
        self.assertTrue(self.child.paused)
        self.assertIs(self.host.info, before)
        self.assertIsNone(self.host.preset_owner)
        self.assertIsNone(self.host._queue)
        self.assertFalse(self.host.snapshot.runs)

    def test_stop_policy_suppresses_popup_clicks_and_pause_after_the_final_failure(self):
        row = self.step(1, retries=0, on_failure="stop", pause_on_failure=True)
        self.child.run.side_effect = TimeoutError("missing page")
        self.host._recover_bond_level_up = Mock()
        self.host.pause = Mock()
        self.host.pending_plan = Plan((row, self.member), production=False)
        self.host.run()
        self.child.run.assert_called_once()
        self.host._recover_bond_level_up.assert_not_called()
        self.host.pause.assert_not_called()
        self.assertEqual(self.host.snapshot.history[row.id].result, "failed")

    def test_group_pause_uses_the_whole_outcome_after_the_last_step(self):
        group = Member("group", "routine", children=(self.step(1), self.step(2)), pause_on_failure=True)
        self.host.pause = Mock()
        self.host._load(Plan((group,), production=False))
        self.child.run.side_effect = [False, True]
        self.host._run_member(self.host.queue.acquire(group.id, 10))
        self.host.pause.assert_not_called()
        self.host._run_member(self.host.queue.acquire(group.id, 11))
        self.host.pause.assert_called_once()
        self.assertEqual(self.host.snapshot.history[group.id].result, "failed")

    def test_nested_launch_is_rejected_without_consuming_the_pending_request(self):
        pending = self.host.pending_plan = Plan((self.member,), production=False)
        with self.assertRaises(InvalidMember):
            self.host.run_preset(pending, owner=self.child)
        self.assertIs(self.host.pending_plan, pending)
        self.host.pending_plan = None
        for name in (
            "src.tasks.onetime.run_route_task.RunRouteTask",
            "src.tasks.test.test_screenshot_task.TestScreenshotTask",
        ):
            self.host.pending_plan = Plan((self.member, Member("task", name)), repeat=False, production=False)
            with self.assertRaises(InvalidMember):
                self.host.run()
        self.child.run.assert_not_called()

    def test_route_visit_runs_between_routes_without_starting_a_second_loop(self):
        self.enterContext(
            patch(
                "src.super_queue.store.queue_plans.read_plans",
                return_value={"farm": {"queue": [{"building": "mill", "product": "salt", "quantity": 3}]}},
            )
        )
        routes = Member(
            "group",
            "route",
            children=(Member("route", "a"), Member("route", "b")),
            options={"replenish": {"plan": "farm", "interval": 900}},
        )
        plan = Plan((routes,), production=False, repeat=False)
        seen = []
        store = self.enterContext(patch("src.tasks.onetime.super_queue_task.route_store"))
        store.load.side_effect = lambda key: SimpleNamespace(name=key, runnable=True)
        self.host.run_route = lambda route: seen.append(route.name)

        def visit(host, ctx):
            self.assertIs(host.queue_context, ctx)
            self.assertEqual(ctx.member.options["queue"][0]["quantity"], 3)
            seen.append(ctx.member.target)
            return Done()

        self.enterContext(patch("src.tasks.home_production.queue_adapter.execute_replenish", side_effect=visit))
        self.host.run_preset(plan, owner=self.child)
        self.assertEqual(seen, ["a", "farm", "b"])
        self.assertFalse(self.host.snapshot.runs)
        self.assertFalse(self.host._route_production)
        seen.clear()
        self.host.pending_plan = replace(plan, repeat=True)
        self.host.trial = True
        self.host.run()
        self.assertEqual(seen, ["a", "b"])

    def test_a_waiting_supplement_cannot_hide_another_due_group_visit(self):
        groups = [
            Member(
                "group", name, children=(Member("route", name),), options={"replenish": {"plan": name, "interval": 60}}
            )
            for name in ("first", "second")
        ]
        visits = [self.host.due_replenishment(group) for group in groups]
        self.assertEqual(self.host.due_replenishment(pending={visits[0].id}), visits[1])
        self.assertIsNone(self.host.due_replenishment(pending={visit.id for visit in visits}))

    def test_existing_order_is_pending_inside_group_and_cannot_stall_one_round(self):
        order = Member("order", str(ITEM))
        with self.home.edit() as state:
            state.queue_order(order.id, ITEM, 1)
        group = Member("group", "board", children=(order, self.member))
        self.host.pending_plan = Plan((group,), repeat=False, production=False)
        self.host.run()
        self.assertEqual(len(self.home.read().pending), 1)
        self.child.run.assert_called_once()
        self.assertFalse(self.host.snapshot.runs)

    def test_manual_inventory_refresh_uses_the_bound_terminal_without_recursion(self):
        task = HomeInventoryTask(self.executor, self.app)
        task.ensure_main = Mock()
        self.executor.onetime_tasks.append(task)
        self.executor.current_task = task
        uid = accounts.resolve_account_id("home", create_if_missing=True)
        bind_session(self.executor, uid)
        home = ledger_for(uid)
        with home.edit() as ledger:
            ledger.stale = True
        task.requested_store = home
        with patch("src.tasks.onetime.home_inventory_task.TerminalRunner") as runner:
            task.run()
        runner.assert_called_once_with(task, home)
        runner.return_value.refresh.assert_called_once()
        self.assertEqual(task.completed_runs, 1)
        self.assertEqual(self.host.last_plan_account, uid)
        self.assertFalse(hasattr(self.host.snapshot.plan, "account"))
        self.assertIsNone(task.requested_store)
        self.assertIsNone(task.active_store)
        self.assertFalse(self.host.snapshot.plan.repeat)

    def test_terminal_production_uses_the_verified_account_for_progress_and_conflicts(self):
        accounts.sync_account_list_text("first")
        owner = accounts.resolve_account_id("first")
        bind_session(self.executor, owner)
        home = ledger_for(owner)
        self.production.requested_store = home
        self.production.ensure_main = Mock()
        self.executor.current_task = self.production
        conflicts = ({"workshop"}, {ITEM})
        with (
            patch("src.tasks.onetime.home_inventory_task.pending_conflicts", return_value=conflicts) as check,
            patch("src.tasks.onetime.home_inventory_task.TerminalRunner") as runner,
        ):
            runner.return_value.manual_visit.return_value = Visit()
            self.production.run()
        check.assert_called_once_with(owner)
        runner.assert_called_once_with(self.production, home)
        self.assertEqual(runner.return_value.manual_visit.call_args.kwargs["conflicts"], conflicts)
        self.assertEqual(self.production.completed_runs, 1)
        self.assertIsNone(self.production.requested_store)
        self.assertIsNone(self.production.active_store)
        self.assertFalse(self.home.path.exists())

    def test_event_entry_uses_a_single_action_and_reports_progress(self):
        task = ChiyoTask(self.executor, self.app)
        self.executor.onetime_tasks.append(task)
        self.executor.current_task = task
        task.loop = Mock(return_value=[object()])
        task.is_loading_screen = Mock(return_value=False)
        task._step = Mock(return_value=("done", (0, 0)))
        with (
            patch("src.tasks.onetime.chiyo_task.Combat"),
            patch("src.tasks.queue_members.MemberSession.progress", autospec=True) as progress,
        ):
            task.run()
        progress.assert_called_once()
        self.assertFalse(self.host.snapshot.plan.repeat)
        self.assertEqual(len(self.host.snapshot.history), 1)
        self.assertEqual(next(iter(self.host.snapshot.history.values())).result, "done")

    def test_global_shiny_exit_never_returns_success_to_the_executor(self):
        self.executor.current_task = self.child
        self.child.config["Exit After Task"] = True
        self.host.log_info = Mock()
        self.host._execute = Mock(side_effect=RoutePause("shiny", None))
        with self.assertRaises(TaskDisabledException):
            self.host.run_preset(Plan((self.member,), repeat=False, production=False), owner=self.child)
        self.assertTrue(self.child.config["Exit After Task"])
        self.assertTrue(self.guard.stopped(""))
        self.host.log_info.assert_called_once()
        self.executor.pause.assert_called_once()

    def test_release_error_masking_shiny_is_one_protected_stop_even_at_framework_boundary(self):
        def release_failure(ctx):
            try:
                raise RoutePause("shiny", None)
            except RoutePause:
                raise RouteInputReleaseError("key up failed") from None

        self.host.log_info = Mock()
        self.host._execute = release_failure
        self.host.pending_plan = Plan((self.member,), production=False, repeat=False)
        with self.assertRaises(TaskDisabledException):
            self.host.run()
        self.assertTrue(self.guard.stopped(""))
        self.host.log_info.assert_called_once()
        self.executor.pause.assert_called_once()
