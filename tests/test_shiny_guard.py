import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok import TaskDisabledException
from PIL import Image

from src.account import store as accounts
from src.combat.flash_defense import FlashDefenseSettings, StandaloneFlashDefense
from src.core import strategies
from src.data.game_map import map_catalog
from src.patrol import PatrolPoint, PatrolStore
from src.remote.events import SHINY_MESSAGE, StopEvents
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteInputReleaseError
from src.route.store import RoutePose, RouteStore
from src.super_queue import shiny
from src.super_queue.model import PRODUCTION, Member, Plan
from src.super_queue.scheduler import Done, Scheduler, State
from src.super_queue.shiny import ShinyGuard, active_account, background_blocked, resolve_guard_account
from src.tasks.onetime import super_queue_task
from src.tasks.queue_members import ReviewRequired
from src.tasks.trigger.auto_combat_task import FORCE_ON_KEY, AutoCombatTask


class TestShinyGuard(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "holds.json"
        self.guard = ShinyGuard(self.path)
        self.enterContext(patch.object(shiny, "ROUTE_DIR", self.root / "route"))
        self.enterContext(patch.object(shiny, "PATROL_DIR", self.root / "patrol"))
        self.enterContext(patch.object(shiny, "shiny_guard", self.guard))
        self.enterContext(patch.object(super_queue_task, "shiny_guard", self.guard))

    def host(self, *members, policy, account="a"):
        executor = Mock(current_task=None, paused=False, pause_start=None)
        host = super_queue_task.SuperQueueTask(executor, SimpleNamespace(tr=str))
        host._guard_account = account
        host.reset_route_state()
        host.active_time = Mock(return_value=1.0)
        host.sleep = Mock()
        host.log_info = Mock()
        host.info_set = Mock()
        host._queue = Scheduler(
            State(Plan(members, production=False, repeat=False, account=account, shiny_policy=policy))
        )
        return host

    def route(self, name, *areas, type_id="shiny"):
        folder = self.root / "route" / name
        folder.mkdir(parents=True)
        data = {"type": type_id, "version": 3}
        if len(areas) == 1:
            data["area"] = areas[0]
        else:
            data["subroutes"] = [{"area": x} for x in areas]
        (folder / "route.json").write_text(json.dumps(data), encoding="utf-8")
        return Member("route", name)

    def test_global_hold_freezes_safe_and_dangerous_actions_until_explicit_release(self):
        first = self.route("first", 100000)
        second = Member("daily_step", "mail")
        group = Member("group", "preset", children=(first, second))
        plan = Plan((group,), account="acc_a")
        self.assertEqual(plan.shiny_policy, "stop")
        self.assertFalse(self.guard.frozen("acc_a", plan.members))
        self.assertFalse(self.path.exists())
        hold = self.guard.protect("acc_a", plan.shiny_policy, 100000)
        self.assertTrue(self.guard.stopped("acc_a"))
        self.assertEqual(self.guard.frozen("acc_a", (group, PRODUCTION)), {first.id, second.id, PRODUCTION.id})
        restored = ShinyGuard(self.path)
        self.assertTrue(restored.stopped("acc_a"))
        self.assertFalse(restored.stopped("acc_b"))
        self.assertTrue(restored.stopped(""))
        self.assertFalse(restored.clear("acc_b"))
        self.assertTrue(restored.clear("acc_a", expected=hold))
        self.assertFalse(ShinyGuard(self.path).protected("acc_a"))

    def test_map_scope_handles_multi_map_routes_repeated_targets_and_new_sighting(self):
        here = self.route("here", 100000)
        other = self.route("other", 101000)
        mixed = self.route("mixed", 101000, 100000)
        repeated = here.copy_row()
        collect = self.route("collect", 100000, type_id="collect")
        first = Member("group", "first", children=(here, other))
        second = Member("group", "second", children=(repeated, mixed, collect))
        members = (first, second, PRODUCTION)
        initial = self.guard.protect("acc_a", "map", 100000)
        self.assertEqual(self.guard.frozen("acc_a", members), {here.id, mixed.id, repeated.id})
        self.assertFalse(self.guard.stopped("acc_a"))
        self.assertFalse(self.guard.frozen("acc_b", members))
        latest = self.guard.protect("acc_a", "map", 101000)
        self.assertFalse(self.guard.clear("acc_a", expected=initial))
        self.assertEqual(latest.areas, {100000, 101000})
        self.assertEqual(ShinyGuard(self.path).frozen("acc_a", members), {here.id, other.id, mixed.id, repeated.id})
        self.assertTrue(self.guard.clear("acc_a", expected=latest))

    def test_risky_allows_builtin_patrol_collect_and_home_tasks(self):
        self.guard.protect("acc_a", "risky", 100000)
        patrol = self.root / "patrol" / "safe"
        patrol.mkdir(parents=True)
        (patrol / "patrol.json").write_text('{"version": 1, "area": 100000}', encoding="utf-8")
        safe = (
            Member("patrol", "safe"),
            self.route("collect", 100000, type_id="collect"),
            Member("difficulty", "100000", options={"level": 3}),
            Member("task", "src.tasks.onetime.daily_task.DailyTask"),
            Member("daily_step", "commission"),
            Member("replenish", "plan"),
            Member("order", "350000"),
            PRODUCTION,
        )
        self.assertFalse(self.guard.frozen("acc_a", safe))
        self.assertFalse(list(self.root.rglob("meta.py")))
        self.assertTrue(self.guard.blocks("acc_a", self.route("different", 101000)))
        # A subsequent event under a narrower plan must not weaken earlier protection.
        self.assertEqual(self.guard.protect("acc_a", "map", 100000).policy, "risky")
        self.guard.protect("acc_b", "stop", 101000)
        self.assertTrue(self.guard.clear("acc_a"))
        self.assertTrue(self.guard.stopped("acc_b"))
        self.assertFalse(self.guard.protected("acc_a"))

    def test_unknown_code_cannot_claim_to_be_safe_or_execute_during_filtering(self):
        self.guard.protect("acc_a", "map", 100000)
        collect = self.route("copy", 101000, type_id="collect")
        self.assertFalse(self.guard.blocks("acc_a", collect))
        folder = self.root / "route" / "copy"
        (folder / "meta.py").write_text("raise AssertionError('never import')", encoding="utf-8")
        collect.options["may_kill_special_kibo"] = False
        self.assertTrue(self.guard.blocks("acc_a", collect))
        (folder / "meta.py").unlink()
        self.assertFalse(self.guard.blocks("acc_a", collect))
        self.assertFalse((folder / "meta.py").exists())
        self.assertTrue(self.guard.blocks("acc_a", self.route("broken", True)))
        self.assertTrue(self.guard.blocks("acc_a", Member("task", "custom.DailyTask")))
        self.assertTrue(self.guard.blocks("acc_a", Member("patrol", "missing")))

    def test_policy_uses_registered_risk_without_constructing_a_scheduler(self):
        self.guard.protect("a", "risky", 100000)
        collect = self.route("collect", 100000, type_id="collect")
        collect.options["may_kill_special_kibo"] = False
        load = Mock(side_effect=AssertionError("Selection must not load a scheduler"))
        policy = strategies.Strategy("收集", load, retry_safe=True, may_kill_special_kibo=True)
        with patch.object(strategies, "ROUTE_STRATEGIES", {"collect": policy}):
            self.assertTrue(self.guard.blocks("a", collect))
        self.assertFalse(self.guard.blocks("a", collect))
        load.assert_not_called()

    def test_scripted_patrol_and_workshop_stock_copy_are_not_builtin(self):
        self.guard.protect("a", "map", 100000)
        patrol = Member("patrol", "flight")
        folder = self.root / "patrol" / patrol.target
        folder.mkdir(parents=True)
        (folder / "patrol.json").write_text('{"version": 1, "area": 101000}', encoding="utf-8")
        self.assertFalse(self.guard.blocks("a", patrol))
        template = Path(strategies.__file__).parents[1] / "patrol" / "default_meta.py"
        (folder / "meta.py").write_bytes(template.read_bytes())
        self.assertFalse(self.guard.blocks("a", patrol))
        (folder / ".ok-ap-workshop").write_text("managed", encoding="ascii")
        self.assertTrue(self.guard.blocks("a", patrol))
        (folder / ".ok-ap-workshop").unlink()
        (folder / "meta.py").write_text("raise AssertionError('must not execute')", encoding="utf-8")
        self.assertTrue(self.guard.blocks("a", patrol))

    def test_invalid_data_and_unknown_types_have_no_safe_destination(self):
        self.guard.protect("a", "map", 100000)
        route = self.route("collect", 101000, type_id="collect")
        manifest = self.root / "route" / route.target / "route.json"
        for raw in (
            "invalid",
            '{"version":3, "area":101000, "type":"unknown"}',
            '{"version":3.0, "area":101000, "type":"collect"}',
            '{"version":3, "area":false, "type":"collect"}',
            '{"version":3, "subroutes":[], "type":"shiny"}',
            '{"version":3, "subroutes":[{"area":101000},{}], "type":"shiny"}',
            '{"version":3, "area":100000, "subroutes":[{"area":101000}], "type":"shiny"}',
        ):
            with self.subTest(raw=raw):
                manifest.write_text(raw, encoding="utf-8")
                self.assertTrue(self.guard.blocks("a", route))
        patrol = Member("patrol", "flight")
        folder = self.root / "patrol" / patrol.target
        folder.mkdir(parents=True)
        for raw in ("{}", "invalid", '{"version":true, "area":101000}'):
            with self.subTest(raw=raw):
                (folder / "patrol.json").write_text(raw, encoding="utf-8")
                self.assertTrue(self.guard.blocks("a", patrol))

    def test_actual_dispatch_cannot_reuse_an_earlier_safe_selection(self):
        task = SimpleNamespace(_guard_account="a", tr=str)
        self.guard.protect("a", "map", 100000)
        route = self.route("swapped", 101000, type_id="collect")
        self.assertFalse(self.guard.blocks("a", route))
        shiny.check_strategy(task, "route", False, type_id="shiny", areas=(101000,))
        shiny.check_strategy(task, "route", False, type_id="collect", areas=(100000,))
        shiny.check_strategy(task, "patrol", False)
        with self.assertRaises(ReviewRequired):
            shiny.check_strategy(task, "route", False, type_id="shiny", areas=(101000, 100000))
        for kind in ("route", "patrol"):
            with self.assertRaises(ReviewRequired):
                shiny.check_strategy(task, kind, True)
        self.guard.protect("a", "stop", 100000)
        with self.assertRaises(ReviewRequired):
            shiny.check_strategy(task, "route", False, type_id="collect", areas=(101000,))
        with self.assertRaises(ReviewRequired):
            shiny.check_strategy(task, "patrol", False)
        self.guard.clear("a")
        shiny.check_strategy(task, "route", True)
        shiny.check_strategy(task, "patrol", True)

    def recorded_route(self, type_id):
        routes = RouteStore(self.root / "route")
        area = map_catalog()[100000]
        waypoint = area.waypoint(1000003)
        route = routes.create("路线", area, waypoint, waypoint.spawn_xz, type_id=type_id)
        x, z = route.start(0)
        return routes.save_segment(route, 0, (RoutePose((x, z), False), RoutePose((x + 18, z), False)))

    def test_new_hold_during_hud_preparation_stops_an_already_prepared_route(self):
        route = self.recorded_route("shiny")
        member = Member("route", route.directory.name)
        host = self.host(member, policy="map")
        host.ensure_main = Mock(side_effect=lambda **kwargs: self.guard.protect("a", "map", 100000))
        run = host.queue.acquire(member.id, 1)
        with (
            patch.object(super_queue_task, "route_store", RouteStore(self.root / "route")),
            patch("src.route.shiny_scheduler.ShinyScheduler.execute") as execute,
            self.assertRaises(ReviewRequired),
        ):
            host._run_member(run)
        host.ensure_main.assert_called_once()
        execute.assert_not_called()
        self.assertEqual(run.attempts, 0)
        self.assertIsNone(host.scheduler)
        self.assertIsNone(host.queue_context)

    def test_new_script_between_queue_selection_and_actual_load_is_blocked_before_import(self):
        route = self.recorded_route("collect")
        patrols = PatrolStore(self.root / "patrol")
        patrol = patrols.create("巡游", 200000, 2000001)
        x, z = patrol.origin
        patrol = patrols.update(patrol, points=(PatrolPoint(x + 18, z),))
        first = Member("route", route.directory.name)
        second = Member("patrol", patrol.directory.name)
        host = self.host(first, second, policy="map")
        self.guard.protect("a", "map", 100000)
        self.assertFalse(self.guard.frozen("a", (first, second)))
        for folder in (route.directory, patrol.directory):
            (folder / "meta.py").write_text("raise AssertionError('unexpected custom code')", encoding="utf-8")
        with patch("src.core.local_meta._load", side_effect=AssertionError("script load attempted")) as load:
            with self.assertRaises(ReviewRequired):
                host.run_route(route)
            with self.assertRaises(ReviewRequired):
                host.run_patrol(patrol.directory)
            load.assert_not_called()
        self.assertEqual(self.guard.frozen("a", (first, second)), {first.id, second.id})

    def test_legacy_stock_route_is_map_scoped_until_custom_code_is_added(self):
        self.guard.protect("a", "map", 100000)
        route = self.route("old", 101000)
        meta = self.root / "route" / "old" / "meta.py"
        source = (
            '"""Legacy route"""\n'
            "from src.route.shiny_scheduler import ShinyScheduler\n"
            'META = {"shiny": {"name": "刷闪", "scheduler": ShinyScheduler}}  # original\n'
        )
        meta.write_text(source, encoding="utf-8")
        self.assertFalse(self.guard.blocks("a", route))
        meta.write_text(source + "raise AssertionError('never execute')", encoding="utf-8")
        self.assertTrue(self.guard.blocks("a", route))

    def test_frozen_step_keeps_its_progress_and_does_not_block_independent_work(self):
        hunt = self.route("first", 100000)
        dependent = Member("daily_step", "dependent", depends_on=(hunt.id,))
        independent = Member("daily_step", "independent")
        group = Member("group", "route", children=(hunt, dependent, independent))
        queue = Scheduler(State(Plan((group,), production=False, repeat=False)))
        run = queue.acquire(group.id, 1)
        run.checkpoint = {"next_subroute": 1}
        self.guard.protect("a", "risky", 100000)
        queue.freeze(run, 2)
        frozen = self.guard.frozen("a", queue.members.values())
        self.assertEqual(queue.select(3, frozen=frozen), group.id)
        safe = queue.acquire(group.id, 3, frozen=frozen)
        self.assertEqual(queue.action(safe), independent)
        queue.apply(safe, Done(), 4)
        self.assertIsNone(queue.select(4, frozen=frozen))
        self.assertFalse(queue.finished)
        self.assertIsNone(queue.next_at)
        self.assertNotIn(hunt.id, run.results)
        self.guard.clear("a")
        self.assertEqual(queue.select(5, frozen=self.guard.frozen("a", queue.members.values())), group.id)
        resumed = queue.acquire(group.id, 5)
        self.assertEqual(resumed.id, run.id)
        self.assertEqual(resumed.checkpoint, {"next_subroute": 1})
        self.assertEqual(resumed.attempts, 0)
        queue.apply(resumed, Done(), 6)
        final = queue.acquire(group.id, 7)
        self.assertEqual(queue.action(final), dependent)
        queue.apply(final, Done(), 8)
        self.assertTrue(queue.finished)

    def test_unverified_account_map_or_input_release_falls_back_to_global_stop(self):
        for account, area, released in (("", 100000, True), ("a", None, True), ("a", 100000, False)):
            with self.subTest(account=account, area=area, released=released):
                hold = self.guard.protect(account, "map", area, released=released)
                self.assertEqual(hold.policy, "stop")
                self.assertTrue(self.guard.stopped("a"))
                if not account:
                    self.assertTrue(self.guard.stopped("b"))
                self.assertTrue(self.guard.clear(account))

    def test_host_pauses_and_reports_only_once_even_when_watch_and_dispatch_handle_same_event(self):
        hunt = self.route("hunt", 100000)
        for account, policy in (("a", "stop"), ("", "risky")):
            with self.subTest(account=account, policy=policy):
                host = self.host(hunt, policy=policy, account=account)
                event = RoutePause("shiny", object(), notification_frame=object(), area_id=100000)

                def find_shiny(ctx):
                    with host._watch_frames(object(), None):
                        raise event

                host._execute = find_shiny
                run = host.queue.acquire(hunt.id, 1)
                with self.assertRaises(RoutePause):
                    host._run_member(run)
                self.assertTrue(self.guard.stopped(account))
                self.assertEqual(run.attempts, 0)
                host.executor.pause.assert_called_once_with()
                host.log_info.assert_called_once_with("shiny", notify=True, images=event.notification_frame)
                self.assertIsNone(host.queue_context)
                self.assertTrue(self.guard.clear(account))

    def test_host_preserves_shiny_when_key_release_failure_masks_it(self):
        hunt = self.route("hunt", 100000)
        host = self.host(hunt, policy="map")
        event = RoutePause("shiny", object(), area_id=100000)

        def cannot_release(ctx):
            with host._watch_frames(object(), None):
                try:
                    raise event
                finally:
                    raise RouteInputReleaseError("stuck", pending=("w",))

        host._execute = cannot_release
        run = host.queue.acquire(hunt.id, 1)
        with self.assertRaises(RouteInputReleaseError) as caught:
            host._run_member(run)
        self.assertIs(caught.exception.__context__, event)
        self.assertTrue(self.guard.stopped("a"))
        self.assertEqual(run.attempts, 0)
        host.executor.pause.assert_called_once_with()
        host.log_info.assert_called_once_with("shiny", notify=True, images=event.notification_frame)

    def test_host_continues_safe_group_then_waits_for_manual_release(self):
        hunt = self.route("hunt", 100000)
        collect = self.route("collect", 100000, type_id="collect")
        hunts = Member("group", "hunts", children=(hunt,))
        safe = Member("group", "safe", children=(collect,))
        host = self.host(hunts, safe, policy="map")
        event = RoutePause("shiny", object(), area_id=100000)
        self.guard.protect("b", "stop", 101000)
        order = []

        def execute(ctx):
            order.append(ctx.member.target)
            if len(order) == 1:
                with host._watch_frames(object(), None):
                    raise event
            return Done()

        def ticks(**kwargs):
            yield 1
            self.assertEqual(host.queue.state.runs[hunts.id].phase, "frozen")
            yield 2
            self.assertEqual(order, ["hunt", "collect"])
            yield 3
            self.assertFalse(host.queue.finished)
            self.assertIn("闪光保护", host.wait_message)
            self.assertTrue(self.guard.clear("a", expected=event.shiny_hold))
            yield 4

        host._execute = execute
        host.loop = ticks
        host._dispatch()
        self.assertTrue(host.queue.finished)
        self.assertTrue(self.guard.stopped("b"))
        self.assertEqual(order, ["hunt", "collect", "hunt"])
        host.executor.pause.assert_not_called()
        host.log_info.assert_called_once()
        self.assertNotIn("发现闪光奇波", host.log_info.call_args.args[0])
        self.assertIs(host.log_info.call_args.kwargs["images"], event.notification_frame)

    def test_late_release_error_upgrades_the_same_event_without_double_notifying(self):
        hunt = self.route("hunt", 100000)
        host = self.host(hunt, policy="risky")
        event = RoutePause("shiny", object(), area_id=100000)

        def outer_cleanup_failure(ctx):
            try:
                with host._watch_frames(object(), None):
                    raise event
            finally:
                raise RouteInputReleaseError("stuck", pending=("w",))

        host._execute = outer_cleanup_failure
        run = host.queue.acquire(hunt.id, 1)
        with self.assertRaises(RouteInputReleaseError):
            host._run_member(run)
        self.assertTrue(ShinyGuard(self.path).stopped("a"))
        self.assertEqual(run.attempts, 0)
        host.executor.pause.assert_called_once_with()
        host.log_info.assert_called_once()
        self.assertEqual(host.log_info.call_args.args[0].task_id, "SuperQueueTask")

    def test_unreadable_or_unwritable_storage_does_not_resume_inputs(self):
        self.path.write_text('{"version": 1, "accounts": {"a": {}}}', encoding="utf-8")
        with self.assertLogs(shiny.__name__, level="ERROR"):
            self.assertTrue(self.guard.stopped("a"))
        self.assertTrue(self.guard.clear(""))
        with patch.object(shiny, "atomic_write", side_effect=OSError), self.assertLogs(shiny.__name__, level="ERROR"):
            self.assertEqual(self.guard.protect("a", "risky", 100000).policy, "stop")
            with self.assertRaises(OSError):
                self.guard.clear("a")
        self.assertTrue(self.guard.stopped("a"))

    def test_background_uses_active_identity_and_never_reads_disk_per_frame(self):
        self.guard.protect("a", "map", 100000)
        task = SimpleNamespace(pending_plan=Plan(account="b"))
        self.assertEqual(active_account(task), "")
        self.assertTrue(background_blocked(task))
        task._queue = SimpleNamespace(state=SimpleNamespace(plan=Plan(account="a")))
        task._guard_account = "a"
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected disk read")):
            self.assertFalse(background_blocked(task))
            self.assertTrue(background_blocked(task, dangerous=True))
            task.current_account_id = "b"
            self.assertTrue(background_blocked(task, dangerous=True))
            task._guard_account = ""
            self.assertTrue(background_blocked(task))
            task._guard_account = None
            self.assertFalse(background_blocked(task, dangerous=True))

    def test_guard_identity_accepts_only_registered_plans_or_verified_launchers(self):
        registry = {
            "acc_a": {"username": "alice", "aliases": ["oldname", "shared"]},
            "acc_b": {"username": "bob", "aliases": ["shared"]},
        }
        with patch("src.account.store.load_overrides", return_value={"account_registry": registry}):
            self.assertEqual(resolve_guard_account("acc_a"), "acc_a")
            self.assertEqual(resolve_guard_account(" alice "), "acc_a")
            self.assertEqual(resolve_guard_account("oldname"), "acc_a")
            self.assertEqual(resolve_guard_account("shared"), "")
            self.assertEqual(resolve_guard_account("acc_spoofed"), "")
            self.assertEqual(resolve_guard_account(""), "")
            owner = SimpleNamespace(current_account_id="acc_a")
            self.assertEqual(resolve_guard_account("bob", owner), "")
            self.assertEqual(resolve_guard_account("oldname", owner), "acc_a")
            self.assertEqual(resolve_guard_account("acc_a", owner), "acc_a")
            self.assertEqual(resolve_guard_account("", owner), "acc_a")
            owner.current_account_id = "temporary"
            self.assertEqual(resolve_guard_account("temporary", owner), "temporary")
            self.assertEqual(resolve_guard_account("temporary"), "")
            registry["acc_b"]["username"] = "acc_a"
            self.assertEqual(resolve_guard_account("acc_a"), "")

    def test_unverified_label_cannot_bypass_another_accounts_protection(self):
        hunt = self.route("hunt", 100000)
        self.guard.protect("acc_a", "risky", 100000)
        with patch("src.account.store.load_overrides", return_value={"account_registry": {}}):
            host = self.host(hunt, policy="map", account="unverified-label")
            host._guard_account = resolve_guard_account(host.queue.state.plan.account)
            host._execute = Mock()
            run = host.queue.acquire(hunt.id, 1)
            host._run_member(run)
            host._execute.assert_not_called()
            self.assertEqual(run.phase, "frozen")
            host.on_shiny_found(RoutePause("shiny", object(), area_id=100000))
            self.assertTrue(self.guard.stopped("acc_a"))
            self.assertTrue(self.guard.stopped("acc_b"))
            self.assertNotIn("unverified-label", self.guard.holds())

    def test_loading_legacy_usernames_binds_the_same_protection_as_registered_ids(self):
        store = self.root / "accounts.json"
        store.write_text(json.dumps({"accounts": {"alice": {"DailyTask": {"old": True}}}}), encoding="utf-8")
        before = store.read_bytes()
        self.enterContext(patch.object(accounts, "_STORE_PATH", str(store)))
        self.enterContext(patch.object(accounts, "_LEGACY_STORE_PATH", str(self.root / "absent.json")))
        self.enterContext(patch.object(accounts, "_CACHE_MTIME", accounts._UNSET))
        self.enterContext(patch.object(accounts, "_CACHE_DATA", accounts._new_store()))
        registered_id = accounts.resolve_account_id("alice")
        self.assertTrue(registered_id)
        self.guard.protect(registered_id, "risky", 100000)
        hunt = self.route("hunt", 100000)
        host = self.host(hunt, policy="map")
        host.trial = True
        for label in ("alice", registered_id, "new local label", ""):
            host._load(Plan((hunt,), production=False, account=label))
            with self.subTest(label=label):
                known = label in ("alice", registered_id)
                self.assertEqual(active_account(host), registered_id if known else "")
                self.assertEqual(self.guard.stopped(active_account(host)), not known)
                self.assertTrue(self.guard.blocks(active_account(host), hunt))
        self.assertEqual(store.read_bytes(), before)

    def test_framework_gets_cancellation_and_one_remote_event_on_stop_even_if_release_fails(self):
        hunt = self.route("hunt", 100000)
        for failed_release in (False, True):
            with self.subTest(failed_release=failed_release):
                host = self.host(hunt, policy="stop")
                host.trial = True
                host.executor.current_task = host
                host.executor.onetime_tasks = [host]
                host.exit_after_task = True
                host.loop = lambda **kwargs: iter((1,))
                events = StopEvents(SimpleNamespace(executor=host.executor, app=SimpleNamespace(tr=str)))
                event = RoutePause(SHINY_MESSAGE, Image.new("RGB", (30, 30)), area_id=100000)

                def execute(ctx):
                    try:
                        raise event
                    finally:
                        if failed_release:
                            raise RouteInputReleaseError("stuck", pending=("w",))

                host._execute = execute
                with self.assertRaises(TaskDisabledException), patch.object(host.logger, "exception"):
                    host._run_plan(Plan((hunt,), production=False))
                host.log_info.assert_called_once()
                # The Qt callback can run after queue cleanup. Replay it with the original payload.
                host.executor.current_task = None
                message = host.log_info.call_args.args[0]
                events.notification(message, frames=[host.log_info.call_args.kwargs["images"]])
                self.assertEqual(events.seq, 1)
                self.assertEqual(events.latest()["kind"], "shiny")
                self.assertEqual(events.latest()["info"]["当前成员"], "hunt")
                self.assertTrue(events.latest()["has_image"])
                self.assertTrue(self.guard.clear(""))

    def test_held_combat_rejects_hotkeys_in_flight_and_parry_monitor(self):
        executor = SimpleNamespace(
            scene=None,
            exit_event=threading.Event(),
            current_task=SimpleNamespace(current_account_id="a"),
            device_manager=SimpleNamespace(hwnd_window=SimpleNamespace(hwnd=1001)),
            paused=False,
        )
        task = AutoCombatTask(executor, SimpleNamespace(tr=str))
        task.config = {FORCE_ON_KEY: True}
        task.enable = Mock()
        task.combat.request_combat = Mock()
        task.combat.combat_once = Mock()
        task.mark_skill_key()
        standalone = StandaloneFlashDefense(
            SimpleNamespace(executor=executor, enabled=True), FlashDefenseSettings(enabled=True)
        )
        self.guard.protect("a", "risky", 100000)
        self.assertFalse(task.can_force_combat())
        self.assertFalse(standalone._can_run_flash_monitor())
        task._consume_skill_key()
        task.run()
        self.guard.clear("a")
        task._consume_skill_key()
        task.enable.assert_not_called()
        task.combat.request_combat.assert_not_called()
        task.combat.combat_once.assert_not_called()
