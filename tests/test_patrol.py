import json
import math
import unittest
from concurrent.futures import Future
from contextlib import chdir, nullcontext
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import TaskDisabledException, og
from ok.task.exceptions import FinishedException
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.tasks import config_form
from ok.util.config import Config
from PIL import Image
from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QLineEdit

from src.core.base_mixin.map_mixin import MapArrivalTimeout, MapLockedError, MapUnavailableError, WaypointLockedError
from src.core.config_migration import migrate_config_file_keys
from src.core.game_window import ManualCaptureError
from src.gui.patrol_tab import PatrolTab
from src.image.kibo_hunt import ShinyBadge, hunt_view, restore_shiny_badges, special_kibo_badges
from src.image.route_navigation import MinimapLocator
from src.patches import cascade_dropdown_patch
from src.patrol import PatrolPoint, PatrolScheduler, PatrolStore, PatrolSubroute
from src.patrol.progress import Discoveries, Progress, discovery_markers, marker_position, save_report
from src.patrol.queue_adapter import patrol_plan
from src.patrol.scheduler import PatrolCheckpoint
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteInputReleaseError, RouteNavigationError, RouteNavigationMixin, RoutePathBlocked
from src.route.recovery import RouteRetriesExhausted
from src.route.task import BaseRouteTask
from src.super_queue.model import PRODUCTION, Member, Plan
from src.super_queue.scheduler import Defer, Done, Scheduler, State
from src.super_queue.shiny import ShinyGuard
from src.tasks.onetime.run_patrol_task import RunPatrolTask
from src.tasks.onetime.super_queue_task import SuperQueueTask
from src.tasks.queue_members import MemberSession
from src.workshop import installer, package

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def patrol_host(*plans, calibration=False, executor=None):
    executor = executor or Mock()
    executor.current_task = executor.current_job = executor.pause_start = executor.exclusive_owner = None
    executor.paused = False
    executor.exit_event = Event()
    executor.device_manager.hwnd_window.exists = True
    executor.device_manager.config = {"preferred": "pc"}
    host = SuperQueueTask(executor, SimpleNamespace(tr=str))
    host._can_drive = Mock(return_value=True)
    host.logger = Mock()
    host.sleep = Mock()
    executor.onetime_tasks = [host]
    executor.get_task_by_class.return_value = host
    if plans:
        host.pending_plan = patrol_plan(
            {"巡游队列": [plan.directory.name for plan in plans], "超视距定位": calibration}
        )
    return host


class PatrolTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.guard = ShinyGuard(Path.cwd() / "holds.json")
        self.enterContext(patch("src.tasks.onetime.super_queue_task.shiny_guard", self.guard))
        self.enterContext(patch("src.super_queue.shiny.shiny_guard", self.guard))
        offline = Future()
        offline.set_result(None)
        self.enterContext(patch("src.gui.patrol_map.request_map", return_value=offline))
        self.enterContext(patch("src.patrol.scheduler.request_map", return_value=offline))
        self.store = PatrolStore()
        plan = self.store.create("Test", 200000, 2000001)
        self.x, self.z = plan.origin
        self.plan = self.store.update(
            plan,
            points=(
                PatrolPoint(self.x + 18, self.z, 6, {"wait": 1}),
                PatrolPoint(self.x + 18, self.z + 12, -3),
            ),
        )

    def test_edits_are_atomic_preserve_custom_code_and_reject_stale_or_invalid_data(self):
        meta = self.plan.directory / "meta.py"
        meta.write_text("raise AssertionError('must not execute')", encoding="utf-8")
        edited = self.store.update(self.plan, points=self.plan.points[::-1], options={"custom": [1]})
        self.assertEqual(edited.points[1].options, {"wait": 1})
        with self.assertRaises(ValueError):
            self.store.update(self.plan, name="stale")
        for point in (PatrolPoint(math.nan, 0), PatrolPoint(1e8, 0), PatrolPoint(0, 0, 1001)):
            with self.assertRaises(ValueError):
                self.store.update(edited, points=(point,))
        self.assertEqual(self.store.load(edited.directory.name), edited)
        self.assertIn("AssertionError", meta.read_text())
        for key in ("", "..", "../outside", "C:/windows"):
            with self.assertRaises(ValueError):
                self.store.folder(key)

    def test_workshop_preview_trust_relative_import_and_changed_plan(self):
        self.plan = self.store.update(self.plan, start_height=-4.5)
        folder = self.plan.directory
        (folder / "meta.py").write_text(
            "from .custom import Scheduler\nMETA = {'scheduler': Scheduler}\n", encoding="utf-8"
        )
        (folder / "custom.py").write_text(
            "from src.patrol import PatrolScheduler\n"
            "class Scheduler(PatrolScheduler):\n"
            "    def run(self):\n"
            "        self.task.record_options(self.plan.points[0].options)\n",
            encoding="utf-8",
        )
        manifest = package.suggest_manifest(folder, "patrol")
        data = package.build_package(folder, manifest)
        details = package.inspect_package(data)
        self.assertTrue(details["cover"])
        self.assertEqual(details["manifest"]["route"]["length_m"], 30)
        row = installer.install(data)
        task = Mock()
        task._watch_frames.return_value = nullcontext()
        task.active_time.return_value = 1.0
        with self.assertRaises(ValueError):
            SuperQueueTask.run_patrol(task, row["path"])
        task.record_options.assert_not_called()
        installer.set_trust(row["id"], installer.inspect_installed(row["id"])["digest"])
        SuperQueueTask.run_patrol(task, row["path"])
        task.record_options.assert_called_once_with({"wait": 1})
        installed = self.store.load(row["directory"])
        self.assertEqual(installed.start_height, -4.5)
        self.store.update(installed, points=installed.points[::-1])
        with self.assertRaises(ValueError):
            SuperQueueTask.run_patrol(task, row["path"])
        task.record_options.assert_called_once_with({"wait": 1})
        with self.assertRaises(ValueError):
            self.store.delete(installed)
        installer.uninstall(row["id"], preserve=True)

    def test_empty_plan_is_editable_but_cannot_be_published(self):
        plan = self.store.update(self.plan, points=())
        with self.assertRaises(ValueError):
            package.build_package(plan.directory, package.suggest_manifest(plan.directory, "patrol"))

    def test_read_only_preview_keeps_missing_meta_and_duplicate_folders(self):
        key = self.plan.directory.name
        meta = self.plan.directory / "meta.py"
        self.assertFalse(meta.exists())
        self.assertEqual(self.store.load(key, initialize_meta=False), self.plan)
        config = {"巡游队列": [key, key], "超视距定位": True}
        plan = patrol_plan(config)
        config["巡游队列"].clear()
        self.assertFalse(plan.repeat or plan.production)
        first, second = plan.members[0].children
        self.assertNotEqual(first.id, second.id)
        self.assertEqual([first.target, second.target], [key, key])
        self.assertTrue(first.options["超视距定位"])
        self.assertEqual(patrol_plan({"巡游路线": key}).members[0].children[0].target, key)
        with patch("src.patrol.store.workshop.managed", return_value=True):
            self.assertEqual(self.store.load(key, initialize_meta=False), self.plan)
            with self.assertRaises(ValueError):
                self.store.load_for_run(key)
        self.assertEqual(self.store.load(key, initialize_meta=True), self.plan)
        self.assertFalse(meta.exists())

    def test_data_and_unmodified_old_template_use_builtin_without_importing_or_writing(self):
        key = self.plan.directory.name
        merged = self.store.merge("Combined", [key, key])
        imported = self.store.import_subroutes(self.plan, [key])
        task = self.flight().task
        task._watch_frames.return_value = nullcontext()
        with (
            patch("src.core.local_meta._load", side_effect=AssertionError("unexpected Python import")),
            patch.object(PatrolScheduler, "execute", autospec=True) as run,
        ):
            for plan in (merged, imported):
                self.assertEqual({p.name for p in plan.directory.iterdir()}, {"patrol.json"})
                SuperQueueTask.run_patrol(task, plan.directory)
                scheduler = run.call_args.args[0]
                self.assertIs(type(scheduler), PatrolScheduler)
                self.assertTrue(scheduler.plan.builtin)
                self.assertEqual(scheduler.plan, plan)
                self.assertFalse((plan.directory / "meta.py").exists())
            template = (FIXTURES.parents[1] / "src/patrol/default_meta.py").read_bytes()
            path = imported.directory / "meta.py"
            path.write_bytes(template)
            SuperQueueTask.run_patrol(task, imported.directory)
            self.assertEqual(run.call_count, 3)
            self.assertTrue(run.call_args.args[0].plan.builtin)
            self.assertEqual(path.read_bytes(), template)

    def test_builtin_flight_values_follow_each_merged_leg_and_eta(self):
        overrides = {
            "launch_height": -4,
            "ascent_speed": 3,
            "descent_speed": 2,
            "cruise_speed": 15,
            "switch_interval": 0,
        }
        first = self.store.update(self.plan, options=overrides)
        second = self.store.create("Other", first.area_id, first.waypoint_id)
        second = self.store.update(second, start_height=0, points=first.points)
        options = {"launch_height": 20, "ascent_speed": 6, "descent_speed": 3, "cruise_speed": 10, "switch_interval": 2}
        plan = self.store.merge("Two", [first.directory.name, second.directory.name], options=options)
        task = self.flight().task
        self.enterContext(patch.object(PatrolScheduler, "detect", return_value=()))
        scheduler = PatrolScheduler(task, plan)
        scheduler.change_height = Mock()
        self.assertAlmostEqual(
            scheduler.remaining_seconds(), 4 / 2 + 30 / 15 + 6 / 3 + 3 / 2 + 0 + 30 / 10 + 6 / 6 + 3 / 3
        )
        scheduler.go_to_start(0)
        scheduler.change_height.assert_called_once_with(-4)
        self.assertEqual((scheduler._speed, scheduler.lift_seconds(6), scheduler.lift_seconds(-3)), (15, 2, 1.5))
        scheduler.segment = 0
        scheduler.on_frame(None)
        task.send_key.assert_not_called()
        scheduler.go_to_start(1)
        scheduler.change_height.assert_called_with(0)
        self.assertEqual((scheduler._speed, scheduler.lift_seconds(6), scheduler.lift_seconds(-3)), (10, 1, 1))
        scheduler.segment = 2
        scheduler.on_frame(None)
        task.send_key.assert_called_once()
        root = self.store.update(second, options=options, start_height=None)
        scheduler = PatrolScheduler(task, root)
        scheduler.change_height = Mock()
        scheduler.go_to_start()
        scheduler.change_height.assert_called_once_with(20)

    def test_data_flight_values_reject_bad_types_and_ranges_before_writing(self):
        invalid = [True, 0, -1, "8", None, math.nan, math.inf, 1e-320, 10**400]
        fields = {
            "launch_height": [True, None, -1001, 1001, "3", math.inf, math.nan],
            "switch_interval": [True, -1, 3601, "0", math.inf, math.nan],
            **dict.fromkeys(("ascent_speed", "descent_speed", "cruise_speed"), invalid),
        }
        path = self.plan.directory / "patrol.json"
        original = path.read_bytes()
        for field, values in fields.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    override = {field: value}
                    with self.assertRaises(ValueError):
                        self.store.update(self.plan, options=override)
                    with self.assertRaises(ValueError):
                        self.store.update(self.plan, subroutes=(replace(self.plan.subroutes[0], options=override),))
        self.assertEqual(path.read_bytes(), original)

    def test_script_calibration_keys_do_not_change_custom_flight_behavior(self):
        folder = self.plan.directory
        (folder / "meta.py").write_text(
            "from src.patrol import PatrolScheduler\n"
            "class Custom(PatrolScheduler):\n"
            "    launch_height = 18\n"
            "    ascent_speed = 6\n"
            "    cruise_speed = 13\n"
            "    def run(self):\n"
            "        self.task.observed(self.plan.options, self._speed, self.lift_seconds(self.launch_height))\n"
            "META = {'scheduler': Custom}\n",
            encoding="utf-8",
        )
        options = {"launch_height": "dynamic", "cruise_speed": [1, 2], "ascent_speed": 0}
        current = self.store.update(self.plan, options=options)
        self.assertFalse(current.builtin)
        task = self.flight().task
        task._watch_frames.return_value = nullcontext()
        with patch("src.patrol.scheduler.save_report", return_value=Path("written")):
            SuperQueueTask.run_patrol(task, folder)
        task.observed.assert_called_once_with(options, 13, 3)

    def test_script_import_factory_and_callback_failure_are_not_replayed_without_opt_in(self):
        folder = self.plan.directory
        body = (
            "from pathlib import Path\n"
            "from src.patrol import PatrolScheduler\n"
            "with Path('loads.txt').open('a') as f: f.write('1')\n"
        )
        scripts = (
            "raise RuntimeError('import failed')\n",
            "def factory(*args): raise RuntimeError('factory failed')\nMETA = {'scheduler': factory}\n",
            "META = {'scheduler': PatrolScheduler}\n",
            "class Custom(PatrolScheduler):\n    def on_frame(self, frame): pass\nMETA = {'scheduler': Custom}\n",
        )
        for grouped in (True, False):
            for script in scripts:
                with self.subTest(grouped=grouped, script=script):
                    Path("loads.txt").write_text("")
                    (folder / "meta.py").write_text(body + script, encoding="utf-8")
                    host = self.recovery_task(self.plan)
                    if not grouped:
                        member = Member("patrol", folder.name, retries=2, retry_interval=0)
                        host.pending_plan = Plan((member,), production=False, repeat=False)
                    with (
                        patch.object(PatrolScheduler, "run_subroute", side_effect=RuntimeError("flight failed")),
                        patch("src.patrol.scheduler.save_report", return_value=Path("partial")),
                    ):
                        host.run()
                    self.assertEqual(Path("loads.txt").read_text(), "1")
                    host.executor.sleep.assert_not_called()

    def test_builtin_retry_cannot_import_a_script_installed_after_the_first_flight(self):
        folder = self.plan.directory
        member = Member("patrol", folder.name, retries=1, retry_interval=0)
        host = self.recovery_task()
        host.pending_plan = Plan((member,), production=False, repeat=False)

        def switch_strategy(*args):
            (folder / "meta.py").write_text(
                "from pathlib import Path\n"
                "Path('unexpected.txt').touch()\n"
                "from src.patrol import PatrolScheduler\n"
                "META = {'scheduler': PatrolScheduler}\n",
                encoding="utf-8",
            )
            raise RuntimeError("retry")

        with (
            patch.object(PatrolScheduler, "run_subroute", side_effect=switch_strategy) as fly,
            patch("src.patrol.scheduler.save_report", return_value=Path("partial")),
        ):
            host.run()
        self.assertFalse(Path("unexpected.txt").exists())
        fly.assert_called_once()
        self.assertIn("执行策略已变化", host.snapshot.history[member.id].detail)

    def test_deferred_patrol_pins_relative_imports_until_a_fresh_run(self):
        other = self.store.create("Other", 200000, 2000001)
        other = self.store.update(other, points=self.plan.points)
        helper = self.plan.directory / "helper.py"
        helper.write_text("VALUE = 'old'\n", encoding="utf-8")
        source = (
            "from src.patrol import PatrolScheduler\n"
            "class Custom(PatrolScheduler):\n"
            "    queue_replay_safe = True\n"
            "    def run(self): self.task.visit(self.plan.name)\n"
            "META = {'scheduler': Custom}\n"
        )
        (self.plan.directory / "meta.py").write_text(
            "from pathlib import Path\n"
            "from .helper import VALUE\n"
            "with Path('loads.txt').open('a') as f: f.write(VALUE)\n" + source,
            encoding="utf-8",
        )
        (other.directory / "meta.py").write_text(source, encoding="utf-8")
        host = self.recovery_task(self.plan, other)

        def visit(name):
            if name == self.plan.name:
                raise RuntimeError("defer")
            helper.write_text("VALUE = 'updated'\n", encoding="utf-8")

        host.visit = Mock(side_effect=visit)
        with patch("src.patrol.scheduler.save_report", return_value=Path("partial")):
            host.run()
            self.assertEqual(host.visit.call_args_list, [call(self.plan.name)] * 3 + [call(other.name)])
            self.assertEqual(Path("loads.txt").read_text(), "old" * 3)
            self.assertIn("执行策略已变化", host.info["失败"])
            host.pending_plan = patrol_plan({"巡游队列": [self.plan.directory.name]})
            host.visit = Mock()
            host.run()
        host.visit.assert_called_once_with(self.plan.name)
        self.assertEqual(Path("loads.txt").read_text(), "old" * 3 + "updated")

    def test_invalid_data_prevents_hud_or_script_access_in_both_queue_modes(self):
        folder = self.plan.directory
        (folder / "patrol.json").write_text("{}", encoding="utf-8")
        for grouped in (True, False):
            with self.subTest(grouped=grouped):
                host = self.recovery_task(self.plan)
                if not grouped:
                    member = Member("patrol", folder.name, retries=2, retry_interval=0)
                    host.pending_plan = Plan((member,), production=False, repeat=False)
                with patch("src.patrol.queue_adapter.strategy_package") as package_load:
                    host.run()
                package_load.assert_not_called()
                self.hud.assert_not_called()
                host.executor.sleep.assert_not_called()

    def test_manual_editor_patrol_keeps_only_the_calibration_flag(self):
        host = patrol_host()
        owner = RunPatrolTask(host.executor, SimpleNamespace(tr=str))
        owner.config = {"巡游队列": ["unrelated"], "超视距定位": True}
        host.executor.onetime_tasks.append(owner)
        host.ensure_main = Mock()
        host.single_route_key = self.plan.directory.name
        host.single_kind = "patrol"
        sessions = []

        def run(folder):
            sessions.append((folder, host._target_session))

        host.run_patrol = run
        host.run()
        self.assertEqual([folder for folder, _ in sessions], [self.plan.directory])
        self.assertIsNotNone(sessions[0][1])
        self.assertIsNone(host._patrol_context)
        self.assertEqual(owner.config, {"巡游队列": ["unrelated"], "超视距定位": True})

    def test_custom_patrol_without_replay_opt_in_is_not_restarted(self):
        (self.plan.directory / "meta.py").write_text(
            "from src.patrol import PatrolScheduler\n"
            "class Custom(PatrolScheduler):\n"
            "    def run(self):\n"
            "        self.task.counter()\n"
            "        raise RuntimeError('do not replay')\n"
            "META = {'scheduler': Custom}\n",
            encoding="utf-8",
        )
        for grouped in (True, False):
            with self.subTest(grouped=grouped):
                host = self.recovery_task(self.plan)
                if not grouped:
                    member = Member("patrol", self.plan.directory.name, retries=2, retry_interval=0)
                    host.pending_plan = Plan((member,), production=False, repeat=False)
                host.counter = Mock()
                with patch("src.patrol.scheduler.save_report", return_value=Path("partial")):
                    host.run()
                host.counter.assert_called_once_with()
                self.assertEqual(host.progress.state, "failed")
                self.assertIsNone(host._patrol_context)

    def test_native_retries_reuse_only_incomplete_subroute(self):
        key = self.plan.directory.name
        plan = self.store.merge("merged", [key, key])
        m = Member("patrol", plan.directory.name, retries=1, retry_interval=0)
        task = patrol_host()
        task.pending_plan = Plan((m,), repeat=False, production=False)
        task.ensure_main = task._recover_bond_level_up = Mock()
        task.teleport_to = Mock(return_value=SimpleNamespace(area_id=200000, x=self.x, z=self.z))
        task._set_mounted = task._ensure_airborne = task._resting_position = task.next_frame = Mock(return_value=True)
        actions = []
        attempts = []

        def fly(scheduler, point):
            attempts.append(scheduler.segment)
            if scheduler.segment == 3 and len(attempts) == 4:
                raise RouteNavigationError("missed")

        with (
            patch.object(PatrolScheduler, "approach", fly),
            patch.object(PatrolScheduler, "change_height"),
            patch.object(PatrolScheduler, "on_point", lambda _, i, p: actions.append(i)),
            patch("src.patrol.scheduler.save_report", return_value=Path("written")),
            patch("src.patrol.scheduler._TrackingLocator", return_value=Mock(position=self.plan.origin)),
        ):
            task.run()
        self.assertEqual(attempts, [0, 1, 2, 3, 2, 3])
        self.assertEqual(actions, [0, 1, 2, 3])
        self.assertEqual(task.progress.state, "completed")
        self.assertEqual(task.snapshot.history[m.id].result, "done")
        self.assertIsNone(task._patrol_context)

    def test_custom_tail_policy_uses_queue_budget_and_explicit_delay(self):
        member = Member("patrol", self.plan.directory.name, retries=1, on_failure="tail", retry_interval=7)
        other = Member("patrol", self.plan.directory.name)
        task = patrol_host()
        task.ensure_main = Mock()
        task.run_patrol = Mock(side_effect=[RuntimeError("retry"), None, None])
        task._load(Plan((member, other), repeat=False, production=False))
        q = task.queue
        with patch("src.tasks.onetime.super_queue_task.time") as clock:
            clock.time.return_value = 1
            run = q.acquire(member.id, 1)
            task._run_member(run)
            self.assertEqual(run.attempts, 1)
            self.assertEqual(run.due, 8)
            self.assertEqual(q.select(2), other.id)
            task._run_member(q.acquire(other.id, 2))
            self.assertIsNone(q.select(7))
            self.assertEqual(q.select(8), member.id)
            clock.time.return_value = 8
            task._run_member(q.acquire(member.id, 8))
        self.assertTrue(q.finished)
        self.assertEqual(task.run_patrol.call_count, 3)
        task.executor.sleep.assert_not_called()

    def test_queue_migration_preserves_existing_order(self):
        path = Path.cwd() / "RunPatrolTask.json"
        key = self.plan.directory.name
        with patch.object(Config, "config_folder", str(path.parent)):
            task = RunPatrolTask(Mock(), Mock())
            path.write_text(json.dumps({"巡游路线": key}), encoding="utf-8")
            migrate_config_file_keys("RunPatrolTask", task.config_key_migrations)
            self.assertEqual(json.loads(path.read_bytes())["巡游队列"], key)
            task.load_config()
            self.assertEqual(task.config["巡游队列"], [key])
            task.config["巡游队列"] = [key, "other", key]
            task.load_config()
            self.assertEqual(task.config["巡游队列"], [key, "other", key])

    def test_framework_queue_refreshes_saves_reorders_and_runs_once(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        self.enterContext(patch.object(og, "app", SimpleNamespace(tr=str)))
        self.enterContext(patch.object(Config, "config_folder", str(Path.cwd() / "configs")))
        self.enterContext(patch.object(config_form, "config_editor", config_form.config_editor))
        self.enterContext(patch.object(cascade_dropdown_patch, "_PATCH_INSTALLED", False))
        cascade_dropdown_patch.install_cascade_dropdown_patch()
        task = RunPatrolTask(Mock(), og.app)
        task.load_config()
        form = config_form.ConfigForm(task, task.config, task.default_config, task.config_description, task.config_type)
        self.addCleanup(form.close)
        form.show()
        app.processEvents()
        self.assertNotIn("循环运行", task.default_config)
        editor = form.config_widget_by_key[task.route_config_key]
        first = editor.rows.itemAt(0).widget()
        other = self.store.create("New", 200000, 2000001)
        self.store.update(other, points=self.plan.points)
        menu = first.choice.show_menu()
        choices = {action.data(): action for action in menu.actions()}
        self.assertIn(other.directory.name, choices)
        choices[other.directory.name].trigger()
        menu.close()
        for key in (self.plan.directory.name, other.directory.name):
            editor.add_button.click()
            row = editor.rows.itemAt(editor.rows.count() - 1).widget()
            menu = row.choice.show_menu()
            next(action for action in menu.actions() if action.data() == key).trigger()
            menu.close()
        editor.rows.itemAt(1).widget().controls.buttons[0].click()
        editor._save_plan("常用")
        editor.rows.itemAt(0).widget().controls.buttons[2].click()
        editor._load_plan("常用")
        expected = [self.plan.directory.name, other.directory.name, other.directory.name]
        self.assertEqual(task.config[task.route_config_key], expected)
        self.assertFalse(Path("user_data/configs/route_plans.json").exists())
        host = patrol_host(executor=task.executor)
        with patch.object(host, "run_patrol") as run, patch.object(host, "ensure_main"):
            task.run()
            self.assertEqual(
                run.call_args_list, [call(self.plan.directory), call(other.directory), call(other.directory)]
            )
            run.reset_mock()
            task.single_route_key = other.directory.name
            task.run()
            run.assert_called_once_with(other.directory)
            self.assertIsNone(task.single_route_key)
            self.assertEqual(task.config[task.route_config_key], expected)
            run.reset_mock()
            run.side_effect = TaskDisabledException()
            with self.assertRaises(TaskDisabledException):
                task.run()
            run.assert_called_once_with(self.plan.directory)

    def recovery_task(self, *plans):
        task = patrol_host(*plans)
        self.hud = self.enterContext(patch.object(BaseRouteTask, "ensure_main"))
        return task

    def test_single_patrol_succeeds_on_sixth_attempt_after_startup_recovery(self):
        task = self.recovery_task(self.plan)
        self.hud.side_effect = [TimeoutError("login")] + [None] * 7
        owner = RunPatrolTask(task.executor, SimpleNamespace(tr=str))
        owner._can_drive = Mock(return_value=True)
        owner.ensure_main()
        task.run_patrol = Mock(
            side_effect=[
                MapUnavailableError("map"),
                RoutePathBlocked("stuck"),
                RouteNavigationError("no fix"),
                RuntimeError("callback"),
                TimeoutError("capture"),
                None,
            ]
        )
        task.run()
        self.assertEqual(task.executor.sleep.call_args_list, [call(1), call(1), call(2), call(4), call(8), call(16)])
        self.assertEqual(task.run_patrol.call_count, 6)
        self.assertEqual(self.hud.call_count, 8)
        self.assertEqual(self.hud.call_args_list[2], call(time_out=task.start_ensure_main_timeout))
        self.assertIsNone(task.running_route_key)
        self.assertIsNone(task.single_route_key)
        self.assertIsNone(task._checkpoint)

    def test_load_and_hud_failures_share_the_budget_but_trust_rejection_is_final(self):
        task = self.recovery_task(self.plan)
        task.run_patrol = Mock(side_effect=OSError("flight"))
        with patch(
            "src.tasks.onetime.run_patrol_task.patrol_store.load", side_effect=[OSError("load")] + [self.plan] * 5
        ):
            task.run()
        self.assertEqual(task.run_patrol.call_count, 5)
        self.assertEqual(task.executor.sleep.call_args_list, [call(1), call(2), call(4), call(8), call(16)])
        self.assertIn("flight", task.info["失败"])

        task = self.recovery_task(self.plan)
        with patch("src.patrol.store.workshop.check_execution", side_effect=ValueError("untrusted")) as load:
            task.run()
        load.assert_called_once()
        self.assertIn("untrusted", task.info["失败"])
        self.hud.assert_not_called()

        task = self.recovery_task(self.plan, self.plan)
        task.run_patrol = Mock(side_effect=MapLockedError("locked"))
        self.hud.side_effect = [None] + [TimeoutError("hud")] * 11
        task.run()
        task.run_patrol.assert_called_once()
        self.assertEqual(self.hud.call_count, 12)
        self.assertEqual(task.info["失败"].count("hud"), 2)

    def test_framework_startup_stops_after_six_hud_failures(self):
        task = RunPatrolTask(self.recovery_task(self.plan).executor, SimpleNamespace(tr=str))
        task._can_drive = Mock(return_value=True)
        self.hud.side_effect = TimeoutError("login")
        with self.assertRaisesRegex(TimeoutError, "login"):
            task.ensure_main()
        self.assertEqual(self.hud.call_count, 6)
        self.assertEqual(task.executor.sleep.call_args_list, [call(1), call(2), call(4), call(8), call(16)])

    def test_duplicate_slots_stop_after_six_failures_each_and_reset_backoff_when_switching(self):
        task = self.recovery_task(self.plan, self.plan)
        attempts = []

        def fail(folder):
            attempts.append(task._checkpoint)
            raise RoutePathBlocked("gap")

        task.run_patrol = fail
        task.run()
        first, second = attempts[0], attempts[3]
        self.assertIsNot(first, second)
        self.assertEqual([id(cp) for cp in attempts], ([id(first)] * 3 + [id(second)] * 3) * 2)
        self.assertEqual([cp.subroutes[0].failures for cp in (first, second)], [6, 6])
        self.assertEqual(task.executor.sleep.call_args_list, [call(1), call(2)] * 4)
        self.assertEqual(task.info["失败"].count("gap"), 2)

    def test_custom_run_is_an_atomic_package_and_restarts_after_deferral(self):
        other = self.store.create("Other", 200000, 2000001)
        other = self.store.update(other, points=self.plan.points)
        merged = self.store.merge("Custom", [self.plan.directory.name, other.directory.name])
        source = (
            "from src.patrol import PatrolScheduler\n"
            "class Workshop(PatrolScheduler):\n"
            "    queue_replay_safe = True\n"
            "    def run(self):\n"
            "        self.task.visit(self.plan.name, set(self.completed))\n"
            "        self.completed.add(0)\n"
            "        self.task.finish(self.plan.name)\n"
            "META = {'scheduler': Workshop}\n"
        )
        for plan in (merged, other):
            (plan.directory / "meta.py").write_text(source, encoding="utf-8")
        task = self.recovery_task(merged, other)
        task.visit = Mock()
        task.finish = Mock(side_effect=[RuntimeError("retry")] * 3 + [None] + [RuntimeError("retry")] * 3)
        with patch("src.patrol.scheduler.save_report", return_value=Path("partial")) as save:
            task.run()
        self.assertEqual(
            task.visit.call_args_list,
            [call("Custom", set())] * 3 + [call("Other", set())] + [call("Custom", set())] * 3,
        )
        self.assertEqual(task.progress.state, "failed")
        self.assertEqual(task.progress.failed_subroutes, ())
        self.assertEqual(save.call_count, 3)
        self.assertIn("retry", task.info["失败"])

    def test_deferred_patrol_rejoins_tail_without_repeating_success_or_merging_duplicates(self):
        other = self.store.create("Next", 200000, 2000001)
        other = self.store.update(other, points=self.plan.points)
        task = self.recovery_task(self.plan, other, self.plan)
        attempts = []

        def run(folder):
            attempts.append((folder, task._checkpoint))
            if len(attempts) <= 3:
                raise RoutePathBlocked("gap")
            self.assertLessEqual(len(attempts), 6)

        task.run_patrol = run
        task.run()
        self.assertEqual(
            [p for p, _ in attempts],
            [self.plan.directory] * 3 + [other.directory, self.plan.directory, self.plan.directory],
        )
        self.assertIs(attempts[0][1], attempts[-1][1])
        self.assertIsNot(attempts[4][1], attempts[-1][1])
        self.assertEqual(task.info["巡游"], "1/3 · Test")

    def test_package_first_round_defers_only_after_all_its_subroutes_have_run(self):
        key = self.plan.directory.name
        merged = self.store.merge("Both", [key, key])
        for error in (MapLockedError, WaypointLockedError, RouteRetriesExhausted, RoutePathBlocked):
            with self.subTest(error=error):
                task = self.recovery_task(merged, self.plan)
                attempts = []
                threshold = 3 if error is RoutePathBlocked else 1

                def fly(scheduler, index):
                    item = (scheduler.plan.name, index)
                    attempts.append(item)
                    if item[0] == "Both" and attempts.count(item) <= threshold:
                        raise error("defer")

                with (
                    patch.object(PatrolScheduler, "run_subroute", fly),
                    patch("src.patrol.scheduler.save_report", return_value=Path("partial")),
                ):
                    task.run()
                self.assertEqual(
                    attempts,
                    [("Both", 0)] * threshold + [("Both", 1)] * threshold + [("Test", 0), ("Both", 0), ("Both", 1)],
                )

    def test_abandonment_forces_final_report_and_continues_after_sixth_failure(self):
        key = self.plan.directory.name
        merged = self.store.merge("Both", [key, key])
        task = self.recovery_task(merged)
        attempts = []
        reports = []

        def fly(scheduler, index):
            attempts.append(index)
            if index == 0:
                scheduler.completed.add(0)
                raise RoutePathBlocked("cliff")
            scheduler.completed.update((2, 3))

        def write(*args, **kwargs):
            folder = save_report(*args, **kwargs)
            reports.append(folder)
            return folder

        with patch.object(PatrolScheduler, "run_subroute", fly), patch("src.patrol.scheduler.save_report", write):
            task.run()
        self.assertEqual(attempts, [0, 0, 0, 1, 0, 0, 0])
        self.assertEqual(len(reports), 3)
        self.assertEqual(task.progress.report, reports[-1])
        self.assertEqual(task.progress.state, "failed")
        self.assertEqual(task.progress.failed_subroutes, ((1, "cliff"),))
        self.assertEqual(task.progress.completed, {0, 2, 3})
        doc = json.loads((task.progress.report / "report.json").read_bytes())
        self.assertEqual(doc["completed_segments"], [1, 3, 4])
        self.assertEqual(doc["failed_subroutes"], [{"subroute": 1, "error": "cliff"}])
        self.assertNotIn("failed_subroutes", json.loads((reports[-2] / "report.json").read_bytes()))
        self.assertIn("#1", task.info["失败"])

    def test_last_release_error_is_resolved_before_advancing_or_propagating_a_stop(self):
        for stop in (None, TaskDisabledException(), FinishedException(), RoutePause("handoff", None)):
            with self.subTest(stop=type(stop)):
                task = self.recovery_task(self.plan, self.plan)
                task.log_info = Mock()
                up = task.executor.interaction.send_key_up
                up.side_effect = [False, True]
                release = RouteInputReleaseError("held", pending=["w"])
                release.__context__ = stop
                order = []
                held = []

                def run(folder):
                    order.append(task._checkpoint)
                    if len(order) == 9:
                        raise release
                    if len(order) > 9:
                        held.append(bool(release.pending))
                    raise RoutePathBlocked("cliff")

                task.run_patrol = run
                if stop is None:
                    task.run()
                    self.assertEqual(len(order), 12)
                    self.assertEqual(held, [False] * 3)
                elif isinstance(stop, RoutePause):
                    task.run()
                    self.assertEqual(len(order), 9)
                    self.assertEqual(order[0].subroutes[0].failures, 5)
                else:
                    with self.assertRaises(type(stop)) as raised:
                        task.run()
                    self.assertIs(raised.exception, stop)
                    self.assertEqual(len(order), 9)
                    self.assertEqual(order[0].subroutes[0].failures, 5)
                self.assertEqual(up.call_args_list, [call("w"), call("w")])
                self.assertFalse(release.pending)
                if isinstance(stop, RoutePause):
                    task.executor.pause.assert_called_once()

    def test_sixth_success_after_abandonment_keeps_the_package_failed_even_if_writing_fails(self):
        key = self.plan.directory.name
        plan = self.store.merge("Both", [key, key])
        task = self.recovery_task(plan)
        attempts = []

        def fly(scheduler, index):
            attempts.append(index)
            if index == 0 or attempts.count(1) < 6:
                raise MapLockedError("locked")
            scheduler.completed.update((2, 3))

        with (
            patch.object(PatrolScheduler, "run_subroute", fly),
            patch("src.patrol.scheduler.save_report", side_effect=OSError("full")),
        ):
            task.run()
        self.assertEqual(attempts, [0, 1] * 6)
        self.assertEqual(task.progress.completed, {2, 3})
        self.assertEqual(task.progress.state, "failed")
        self.assertEqual(task.progress.failed_subroutes, ((1, "locked"),))
        self.assertIn("full", task.progress.error)
        self.assertIn("locked", task.progress.error)
        self.assertIsNone(task.progress.report)

    def test_stop_during_backoff_saves_the_latest_partial_report(self):
        task = self.recovery_task(self.plan)
        task.executor.sleep.side_effect = TaskDisabledException("cancel")

        def fly(scheduler, index):
            scheduler.completed.add(0)
            raise RoutePathBlocked("cliff")

        with patch.object(PatrolScheduler, "run_subroute", fly), self.assertRaises(TaskDisabledException):
            task.run()
        self.assertEqual(task.progress.state, "stopped")
        doc = json.loads((task.progress.report / "report.json").read_bytes())
        self.assertEqual(doc["status"], "stopped")
        self.assertEqual(doc["completed_segments"], [1])
        self.assertNotIn("failed_subroutes", doc)

    def test_patrol_respects_stop_handoff_and_window_close(self):
        for stop in (TaskDisabledException(), FinishedException(), RoutePause("marker", None)):
            with self.subTest(stop=type(stop)):
                task = self.recovery_task(self.plan, self.plan)
                task.run_patrol = Mock(side_effect=stop)
                with nullcontext() if isinstance(stop, RoutePause) else self.assertRaises(type(stop)):
                    task.run()
                task.run_patrol.assert_called_once()
                task.executor.sleep.assert_not_called()
                if isinstance(stop, RoutePause):
                    self.assertTrue(self.guard.clear(""))
        task = self.recovery_task(self.plan)
        task.executor.sleep.side_effect = lambda _: setattr(task.hwnd, "exists", False)
        task.run_patrol = Mock(side_effect=TimeoutError("focus"))
        with self.assertRaises(TaskDisabledException):
            task.run()
        task.run_patrol.assert_called_once()
        self.assertIsNone(task.running_route_key)

    def test_patrol_waits_for_focus_and_stop_during_backoff_never_starts_another_entry(self):
        task = self.recovery_task(self.plan, self.plan)
        task._can_drive.side_effect = [False, True]
        task.executor.sleep.side_effect = [None, TaskDisabledException()]
        task.run_patrol = Mock(side_effect=RouteNavigationError("focus"))
        with self.assertRaises(TaskDisabledException):
            task.run()
        task._can_drive.assert_called_once()
        task.run_patrol.assert_called_once()
        self.hud.assert_called_once()
        self.assertIsNone(task._checkpoint)

    def test_manual_capture_uses_fresh_frames_and_matches_the_selected_map(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[298:782, 548:1372] = cv2.imread(str(FIXTURES / "map/village.webp"))
        task = object.__new__(SuperQueueTask)
        with (
            patch.object(SuperQueueTask, "executor", Mock()),
            patch.object(SuperQueueTask, "tr", staticmethod(str)),
            patch("src.tasks.onetime.super_queue_task.capture_manual_frame", return_value=frame) as capture,
        ):
            point = task.capture_point(200000)
            self.assertLess(math.dist(point.xz, self.plan.origin), 1)
            with self.assertRaises(ValueError):
                task.capture_point(100000)
            capture.side_effect = ManualCaptureError("window changed")
            with self.assertRaises(ManualCaptureError):
                task.capture_point(200000)
            self.assertFalse(task._capturing)

    def test_minimap_projection_and_refinement(self):
        area = self.plan.area
        locator = SimpleNamespace(area=area, position=self.plan.origin, ratio=0.25, scale=0.4)
        pos, source = marker_position(locator, 85, 60)
        self.assertEqual(source, "minimap")
        px, py = area.projection.world_to_pixel(*pos)
        x, y = area.projection.world_to_pixel(*self.plan.origin)
        self.assertAlmostEqual(px - x, (2 * (85 - 2.6) - 145) * 1.6)
        self.assertAlmostEqual(py - y, (2 * (60 + 1.3) - 123) * 1.6)
        items = Discoveries()
        items.add(*marker_position(locator, 400, 200), 1, 1)
        self.assertEqual(items.items[0].source, "sighting")
        items.add(pos, source, 1, 2)
        self.assertIsNone(items.add(pos, source, 2, 9))
        self.assertEqual([item.source for item in items.items], ["minimap"])
        items.add((pos[0] + 15, pos[1]), source, 2, 10)
        self.assertEqual(len(items.items), 2)

    def test_distant_pinned_badge_is_one_sighting_during_flight(self):
        locator = SimpleNamespace(area=self.plan.area, position=self.plan.origin, ratio=0.25, scale=0.4)
        items = Discoveries()
        # Consecutive observed directions on the same APAP flight.
        for i, ear in enumerate(((106, 46), (108, 61), (107, 72), (101, 81), (92, 88))):
            locator.position = self.plan.origin[0] + 14 * i, self.plan.origin[1]
            items.add(*marker_position(locator, *ear), 4, 2 * i)
        self.assertEqual([item.source for item in items.items], ["sighting"])
        self.assertEqual(items.items[0].xz, self.plan.origin)

    def test_two_pinned_badges_share_a_sighting_position_but_refine_separately(self):
        task = Mock(tr=str, paused=True)
        scheduler = PatrolScheduler(task, self.plan)
        scheduler._started = 0.0
        locator = MinimapLocator(self.plan.area, self.plan.origin)
        locator.scale = 1.6 * locator.ratio
        scheduler.locator = locator
        frame = np.zeros((540, 960, 3), np.uint8)

        def observe(seconds, *ears):
            task.active_time.return_value = seconds
            task.executor.method.frame_timestamp = seconds
            badges = [ShinyBadge(x - 8, y - 4, 12.5, 13.5, 0.9, True) for x, y in ears]
            # The same pair is also visible in the field.
            badges.extend(ShinyBadge(x, 411, 19, 21, 0.9, False) for x in (309, 353))
            with patch("src.image.kibo_hunt.special_kibo_badges", return_value=badges):
                scheduler.observe(frame.copy(), locator.position)
            return task.progress.discoveries

        # R1124, two different bearings at radii 63.95 and 67.81 pixels.
        self.assertEqual(observe(0.8, (96, 36), (108, 52)), ())
        task.screenshot.assert_not_called()
        first, second = observe(1, (96, 36), (108, 52))
        self.assertEqual(first.xz, second.xz)
        self.assertEqual(first.xz, self.plan.origin)
        self.assertNotEqual(first.bearing, second.bearing)
        self.assertEqual(discovery_markers((first, second), self.plan.area_id), {(first.xz, "sighting"): [1, 2]})
        with patch.object(scheduler, "mark", wraps=scheduler.mark) as mark:
            self.assertEqual(observe(1.2, (96, 36), (108, 52)), (first, second))
            self.assertEqual(mark.call_count, 4)  # Two map pins and two confirmed field boxes.
        locator.position = self.x + 14, self.z
        self.assertEqual(observe(1.4, (108, 52), (96, 36)), (first, second))
        left, right = observe(1.6, (94, 55), (96, 36))
        self.assertEqual(left, first)
        self.assertEqual(right.xz, marker_position(locator, 94, 55)[0])
        left, right = observe(1.8, (87, 46), (94, 55))
        self.assertEqual((left.source, right.source), ("minimap", "minimap"))
        self.assertEqual(left.xz, marker_position(locator, 87, 46)[0])
        self.assertEqual(right.xz, marker_position(locator, 94, 55)[0])
        task.screenshot.assert_called_once()
        self.assertIsNone(scheduler._shiny_evidence)

    def test_nearby_field_badges_moving_together_remain_two_discoveries(self):
        task = Mock(tr=str, paused=True)
        scheduler = PatrolScheduler(task, self.plan)
        scheduler._started = 0.0
        scheduler.locator = MinimapLocator(self.plan.area, self.plan.origin)
        frame = cv2.imread(str(FIXTURES / "kibo/shiny_separate_pair.png"))
        assert frame is not None
        # Both move 30 px per scan. The new left badge is closest to the old right badge.
        for index in range(5):
            task.active_time.return_value = task.executor.method.frame_timestamp = 1 + index * 0.2
            scheduler.observe(np.roll(frame, 30 * index, axis=1), self.plan.origin)
        self.assertEqual(len(scheduler.discoveries.items), 2)
        self.assertTrue(all(item.source == "sighting" for item in scheduler.discoveries.items))

    def test_only_confirmed_field_badges_are_registered_and_drawn(self):
        task = Mock(tr=str, paused=True)
        scheduler = PatrolScheduler(task, self.plan)
        scheduler._started = 0.0
        scheduler.locator = MinimapLocator(self.plan.area, self.plan.origin)
        frame = np.zeros((540, 960, 3), np.uint8)
        first, second = (ShinyBadge(x, 411, 19, 21, 0.99, False) for x in (309, 353))
        with (
            patch("src.image.kibo_hunt.special_kibo_badges", side_effect=[[first], [], [first, second]]),
            patch("src.patrol.scheduler.draw_shiny_badges", return_value=frame) as draw,
        ):
            for seconds in (1.0, 1.2):
                task.active_time.return_value = seconds
                task.executor.method.frame_timestamp = seconds
                scheduler.observe(frame.copy(), self.plan.origin)
                self.assertFalse(scheduler.discoveries.items)
                task.screenshot.assert_not_called()
            task.active_time.return_value = 1.4
            task.executor.method.frame_timestamp = 1.4
            scheduler.observe(frame, self.plan.origin)
            self.assertEqual(len(scheduler.discoveries.items), 1)
            task.screenshot.assert_called_once()
            draw.assert_called_once_with(frame, (first,))

    def test_actual_hud_terrain_and_badge_feed_the_same_discovery(self):
        plan = self.store.create("Forest", 100000, 1000003)
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[35:211, 56:233] = cv2.imread(str(FIXTURES / "map/forest_node_minimap.png"))
        badge = hunt_view(cv2.imread(str(FIXTURES / "kibo/shiny_field.jpg")))[268:325, 315:377]
        frame[56:122, 149:215] = cv2.resize(badge, (66, 66))
        task = Mock(tr=str)
        task.active_time.return_value = task.executor.method.frame_timestamp = 1.0
        scheduler = PatrolScheduler(task, plan)
        scheduler._started = 0.0
        scheduler.locator = MinimapLocator(plan.area, plan.origin)
        here = scheduler.locator.locate(frame)
        self.assertIsNotNone(here)
        scheduler.observe(frame, here)
        self.assertFalse(scheduler.discoveries.items)
        task.screenshot.assert_not_called()
        task.active_time.return_value = task.executor.method.frame_timestamp = 1.2
        scheduler.observe(frame.copy(), here)
        (item,) = scheduler.discoveries.items
        self.assertEqual(item.source, "minimap")
        self.assertGreater(math.dist(item.xz, here), 5)
        self.assertLess(math.dist(item.xz, here), 60)

        task.active_time.return_value = task.executor.method.frame_timestamp = 1.4
        scheduler.observe(frame.copy(), here)
        task.screenshot.assert_called_once()
        self.assertEqual(task.screenshot.call_args.args, ("shiny/patrol",))
        annotated = task.screenshot.call_args.kwargs["frame"]
        self.assertEqual(annotated.shape, frame.shape)
        self.assertFalse(np.array_equal(annotated, frame))
        np.testing.assert_array_equal(restore_shiny_badges(annotated, special_kibo_badges(frame)), frame)
        self.assertIsNone(scheduler._shiny_evidence)

    def test_editor_click_pan_zoom_reorder_height_and_reload(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        tab = PatrolTab(self.store)
        self.addCleanup(tab.close)
        tab.resize(980, 720)
        tab.show()
        app.processEvents()
        canvas = tab.canvas
        canvas.fit()
        assert tab.plan is not None and canvas.plan is not None
        pos = QPointF(123, 119)

        def mouse(kind, position):
            button = Qt.MouseButton.LeftButton
            event = QMouseEvent(kind, position, position, button, button, Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(canvas, event)

        anchor = canvas.native(pos)
        canvas.zoom_by(1.5, pos)
        self.assertLess((canvas.native(pos) - anchor).manhattanLength(), 1e-6)
        mouse(QEvent.Type.MouseButtonPress, pos)
        mouse(QEvent.Type.MouseMove, pos + QPointF(40, 20))
        mouse(QEvent.Type.MouseButtonRelease, pos + QPointF(40, 20))
        self.assertEqual(len(tab.plan.points), 2)
        self.assertNotEqual(canvas.native(pos), anchor)
        expected = tab.plan.area.projection.pixel_to_world(*canvas.native(pos).toTuple())
        mouse(QEvent.Type.MouseButtonPress, pos)
        mouse(QEvent.Type.MouseButtonRelease, pos)
        self.assertEqual(len(tab.plan.points), 3)
        self.assertLess(math.dist(tab.plan.points[-1].xz, expected), 1e-5)
        tab.coords[2].setValue(-9.5)
        self.assertEqual(canvas.plan.points[-1].height, -9.5)
        tab.up.click()
        self.assertEqual(canvas.plan.points[1].height, -9.5)
        self.assertEqual(canvas.plan.points[2], self.plan.points[1])
        tab.start_height.setText("-7.5")
        tab.start_height.editingFinished.emit()
        tab._refresh()
        self.assertEqual(tab.plan.start_height, -7.5)
        tab.start_height.clear()
        tab.start_height.editingFinished.emit()
        self.assertIsNone(tab.plan.start_height)
        self.assertEqual(tab.plan, self.store.load(self.plan.directory.name))
        progress = Progress(tab.plan, "running", 1, frozenset({0}), expected, (), 42)
        task = SimpleNamespace(enabled=True, running=False, progress=progress)
        tab.executor = Mock(current_task=task)
        tab.executor.get_task_by_class.return_value = task
        tab._sync()
        self.assertEqual(canvas.progress, progress)
        self.assertIn("1/3", tab.status.text())
        self.assertIn("预计完成", tab.status.text())
        self.assertEqual([tab.points.item(i).text()[0] for i in range(3)], ["✓", "▶", "·"])
        self.assertFalse(tab.remove.isEnabled())
        self.assertFalse(canvas.editable)
        self.assertFalse(canvas.grab().isNull())

    def test_rename_and_delete_use_themed_dialogs_and_clean_queue(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        tab = PatrolTab(self.store)
        self.addCleanup(tab.close)
        tab.show()
        app.processEvents()
        key = self.plan.directory.name
        saved = [key, "other", key]
        task = SimpleNamespace(config={"巡游队列": saved, "超视距定位": True})
        host = SimpleNamespace(enabled=False, running=False, progress=None, config={"巡游队列": ["host"]})
        tab.executor = Mock(current_task=None)
        tab.executor.get_task_by_class.side_effect = {SuperQueueTask: host, RunPatrolTask: task}.get
        seen = []

        def respond(accept, new_name=None):
            dialog = next(d for d in tab.findChildren(Dialog) if d.isVisible())
            seen.append(dialog.title_label.text())
            if new_name:
                field = dialog.findChild(QLineEdit)
                assert field is not None
                field.setText(new_name)
            (dialog.ok_button if accept else dialog.cancel_button).click()

        QTimer.singleShot(0, lambda: respond(True, "Renamed"))
        tab.rename.click()
        self.assertEqual(self.store.load(key).name, "Renamed")
        with patch.object(self.store, "delete") as delete:
            QTimer.singleShot(0, lambda: respond(False))
            tab.delete.click()
            delete.assert_not_called()
            self.assertEqual(task.config["巡游队列"], saved)
            delete.side_effect = [OSError("busy"), None]
            QTimer.singleShot(0, lambda: respond(True))
            tab.delete.click()
            self.assertEqual(task.config["巡游队列"], saved)
            QTimer.singleShot(0, lambda: respond(True))
            tab.delete.click()
            self.assertEqual(delete.call_count, 2)
        self.assertEqual(seen, ["重命名", "删除巡游", "删除巡游", "删除巡游"])
        self.assertEqual(task.config, {"巡游队列": ["other"], "超视距定位": True})
        self.assertEqual(saved, [key, "other", key])
        self.assertEqual(host.config, {"巡游队列": ["host"]})

    def flight(self):
        task = Mock(paused=False, tr=str)
        task._can_drive.return_value = True
        task._set_mounted.return_value = True
        task.teleport_to.return_value = SimpleNamespace(area_id=200000, x=self.x, z=self.z)
        task.active_time.side_effect = lambda: self.now
        self.now = 0.0
        self.frames = []
        self.held = set()
        self.presses = []

        def observed_team(_frame):
            slot = int(task.send_key.call_args.args[0]) if task.send_key.called else 3
            return True, slot - 1, 3

        self.enterContext(patch("src.patrol.scheduler.TeamManager.team_state", side_effect=observed_team))

        def down(key, **kwargs):
            self.presses.append(key)
            self.held.add(key)

        task.executor.interaction = SimpleNamespace(send_key_down=down, send_key_up=self.held.remove)
        self.position = self.plan.origin

        def locate(locator, frame, **kwargs):
            locator.position = self.position
            return self.position

        self.enterContext(patch("src.image.route_navigation.MinimapLocator.locate", locate))
        task._resting_position.side_effect = lambda locator: locator.locate(None)

        def loop(time_out, **kwargs):
            for _ in range(math.ceil(time_out * 10)):
                self.now += 0.1
                self.frames.append(task.progress)
                yield None

        task.loop = loop

        def follow(locator, poses, keys, flight, **kwargs):
            keys.set("w")
            locator.locate(None)
            self.now += 2
            self.position = poses[-1].xz
            locator.locate(None)

        task._follow_line.side_effect = follow
        scheduler = PatrolScheduler(task, self.plan)
        scheduler.detect = lambda frame: [(self.plan.points[0].xz, "minimap")]
        return scheduler

    def test_start_height_overrides_launch_before_the_first_leg_including_zero(self):
        for height in (9, -4, 0, None):
            with self.subTest(height=height):
                scheduler = self.flight()
                scheduler.launch_height = 17
                scheduler.plan = replace(self.plan, start_height=height)
                scheduler.detect = lambda frame: ()
                scheduler.change_height = Mock()
                scheduler.go_to_start()
                scheduler.change_height.assert_called_once_with(17 if height is None else height)
                scheduler.task._follow_line.assert_not_called()

    def test_flight_switches_lifts_releases_and_reports_even_after_last_point(self):
        scheduler = self.flight()
        task = scheduler.task
        scheduler.execute()
        task.teleport_to.assert_called_once_with(200000, 2000001)
        task._ensure_airborne.assert_called_once()
        self.assertEqual(self.presses, ["space", "w", "space", "w", "ctrl"])
        self.assertFalse(self.held)
        self.assertEqual([c.args[0] for c in task.send_key.call_args_list][:3], ["1", "2", "3"])
        self.assertTrue(any(p.segment == 1 and p.completed == {0} and p.remaining > 0 for p in self.frames))
        result = task.progress
        self.assertEqual(result.state, "completed")
        doc = json.loads((result.report / "report.json").read_bytes())
        self.assertEqual(doc["completed_segments"], [1, 2])
        self.assertEqual(len(doc["discoveries"]), 1)
        with Image.open(result.report / doc["map"]) as image:
            self.assertEqual(image.size, (1920, 1080))
            self.assertIn((255, 224, 77), {color for _, color in image.getcolors(1 << 20) or []})

    def test_retry_restores_height_without_repeating_completed_actions_or_maps(self):
        other = self.store.create("Other", 100000, 1000003)
        x, z = other.origin
        self.store.update(other, points=(PatrolPoint(x + 18, z, 2), PatrolPoint(x + 40, z, 5)))
        plan = self.store.merge("Both", [self.plan.directory.name, other.directory.name])
        task = self.recovery_task(plan)
        task.teleport_to = Mock(
            side_effect=[
                SimpleNamespace(area_id=200000, x=self.x, z=self.z),
                SimpleNamespace(area_id=100000, x=x, z=z),
                SimpleNamespace(area_id=100000, x=x, z=z),
            ]
        )
        task._set_mounted = Mock(return_value=True)
        task._ensure_airborne = Mock()
        task._resting_position = Mock()
        task.next_frame = Mock()
        visits = []
        lifts = []
        calls = []

        def approach(scheduler, point):
            calls.append(scheduler.segment)
            if scheduler.segment == 0:
                scheduler.mark(self.plan.origin)
            if scheduler.segment == 3 and len(calls) == 4:
                raise RoutePathBlocked("cliff")

        def lift(scheduler, height):
            lifts.append(height)

        task.executor.sleep.side_effect = [None, TaskDisabledException("unexpected retry")]
        with (
            patch.object(PatrolScheduler, "approach", approach),
            patch.object(PatrolScheduler, "on_point", lambda _, i, p: visits.append(i)),
            patch.object(PatrolScheduler, "change_height", lift),
            patch("src.patrol.scheduler._TrackingLocator", return_value=Mock(position=(x, z))),
        ):
            task.run()
        self.assertEqual(
            task.teleport_to.call_args_list, [call(200000, 2000001), call(100000, 1000003), call(100000, 1000003)]
        )
        self.assertEqual(visits, [0, 1, 2, 3])
        self.assertEqual(calls, [0, 1, 2, 3, 2, 3])
        self.assertEqual(lifts, [12, 6, -3, 12, 2, 12, 2, 5])
        self.assertEqual(task.progress.state, "completed")
        doc = json.loads((task.progress.report / "report.json").read_bytes())
        self.assertEqual(doc["completed_segments"], [1, 2, 3, 4])
        self.assertEqual([track["area"] for track in doc["tracks"]], [200000, 100000])
        self.assertEqual(len(doc["discoveries"]), 1)

    def test_deferred_first_map_replays_height_and_preserves_second_track_and_eta(self):
        other = self.store.create("Other", 100000, 1000003)
        x, z = other.origin
        other = self.store.update(other, points=(PatrolPoint(x + 18, z, 2),))
        plan = self.store.merge("Both", [self.plan.directory.name, other.directory.name])
        task = self.recovery_task(plan)
        task._set_mounted = Mock(return_value=True)
        task._ensure_airborne = task._resting_position = task.next_frame = Mock()
        task.teleport_to = Mock(
            side_effect=[
                SimpleNamespace(area_id=area, x=px, z=pz)
                for area, (px, pz) in [(200000, self.plan.origin), (100000, other.origin), (200000, self.plan.origin)]
            ]
        )
        visits, lifts, estimates = [], [], []

        def approach(scheduler, point):
            if scheduler.segment == 1 and len(visits) == 1:
                raise WaypointLockedError("defer")
            estimates.append((scheduler.segment, scheduler.remaining_seconds()))
            scheduler.track.append(point.xz)
            scheduler.position = point.xz

        with (
            patch.object(PatrolScheduler, "approach", approach),
            patch.object(PatrolScheduler, "on_point", lambda _, i, p: visits.append(i)),
            patch.object(PatrolScheduler, "change_height", lambda _, h: lifts.append(h)),
            patch("src.patrol.scheduler._TrackingLocator", return_value=Mock(position=(x, z))),
        ):
            task.run()
        self.assertEqual(visits, [0, 2, 1])
        self.assertEqual(lifts, [12, 6, 12, 2, 12, 6, -3])
        self.assertEqual([i for i, _ in estimates], [0, 2, 0, 1])
        replay = 30 / 12 + 9 / 8
        self.assertAlmostEqual(estimates[1][1], 18 / 12 + 2 / 8 + 12 / 8 + replay)
        self.assertAlmostEqual(estimates[2][1], replay)
        doc = json.loads((task.progress.report / "report.json").read_bytes())
        self.assertEqual(doc["status"], "completed")
        self.assertEqual(doc["completed_segments"], [1, 2, 3])
        self.assertEqual([track["area"] for track in doc["tracks"]], [200000, 100000])
        self.assertEqual(doc["tracks"][0]["points"], [list(xz) for xz in self.plan.subroutes[0].path])
        self.assertEqual(doc["tracks"][1]["points"], [list(xz) for xz in other.subroutes[0].path])
        self.assertEqual(doc["track"], doc["tracks"][0]["points"])
        self.assertEqual(set(doc["maps"]), {"100000", "200000"})

    def test_switch_clears_old_coordinates_and_eta_excludes_abandoned_flights(self):
        scheduler = self.flight()
        other = self.store.create("Other", 100000, 1000003)
        x, z = other.origin
        self.store.update(other, points=(PatrolPoint(x + 12, z, 4),))
        scheduler.plan = self.store.merge("Both", [self.plan.directory.name, other.directory.name])
        scheduler.checkpoint.bind(scheduler.plan, False)
        scheduler.checkpoint.subroutes[0].finished = True
        scheduler.checkpoint.subroutes[0].error = "failed"
        scheduler.position, scheduler.segment, scheduler.locator = self.plan.origin, 1, Mock()
        scheduler.task.teleport_to.side_effect = MapLockedError("locked")
        with self.assertRaises(MapLockedError):
            scheduler.go_to_start(1)
        self.assertIsNone(scheduler.position)
        self.assertIsNone(scheduler.segment)
        self.assertIsNone(scheduler.locator)
        self.assertIsNone(scheduler.task.progress.position)
        self.assertAlmostEqual(scheduler.remaining_seconds(), 12 / 8 + 12 / 12 + 4 / 8)

    def test_checkpoint_ignores_snapshot_path_but_discards_a_changed_plan(self):
        checkpoint = PatrolCheckpoint()
        checkpoint.bind(self.plan, False)
        checkpoint.subroutes[0].failures = 5
        checkpoint.subroutes[0].track.append(self.plan.origin)
        checkpoint.completed.add(0)
        checkpoint.discoveries.add(self.plan.origin, "sighting", 1, 0)
        checkpoint.bind(replace(self.plan, directory=Path("temp")), False)
        self.assertEqual(checkpoint.subroutes[0].failures, 5)
        self.assertEqual(checkpoint.completed, {0})
        edited = replace(self.plan, start_height=7)
        checkpoint.bind(edited, False)
        self.assertEqual(checkpoint.subroutes[0].failures, 0)
        self.assertFalse(checkpoint.subroutes[0].track)
        self.assertFalse(checkpoint.completed)
        self.assertFalse(checkpoint.discoveries.items)
        checkpoint.completed.add(0)
        checkpoint.bind(replace(edited, builtin=False), False)
        self.assertFalse(checkpoint.completed)

    def test_failed_flight_releases_keys_before_recovery_and_avoids_duplicate_reports(self):
        scheduler = self.flight()
        task = scheduler.task

        def fail(locator, poses, keys, *args, **kwargs):
            keys.set("w")
            raise RoutePathBlocked("cliff")

        task._follow_line.side_effect = fail
        with patch("src.patrol.scheduler.save_report", return_value=Path("partial")) as save:
            for _ in range(3):
                with self.assertRaises(RoutePathBlocked):
                    scheduler.execute()
                self.assertFalse(self.held)
                self.assertEqual(task.progress.report, Path("partial"))
                checkpoint = scheduler.checkpoint
                scheduler = PatrolScheduler(task, self.plan)
                scheduler.detect = lambda frame: [(self.plan.points[0].xz, "minimap")]
                scheduler.checkpoint = checkpoint
            save.assert_called_once()

    def test_report_error_never_replays_a_success_or_masks_the_original_stop(self):
        for original in (None, RoutePathBlocked("obstacle"), TaskDisabledException("cancel"), FinishedException()):
            with self.subTest(original=type(original)):
                scheduler = self.flight()
                scheduler.run = Mock(side_effect=original)
                with patch("src.patrol.scheduler.save_report", side_effect=OSError("full")):
                    if original is None:
                        scheduler.execute()
                        self.assertEqual(scheduler.task.progress.state, "completed")
                    else:
                        with self.assertRaises(type(original)) as raised:
                            scheduler.execute()
                        self.assertIs(raised.exception, original)
                scheduler.run.assert_called_once()
                self.assertIn("full", scheduler.task.progress.error)

    def test_temporary_write_error_retries_only_report(self):
        scheduler = self.flight()
        scheduler.run = Mock()
        with patch("src.patrol.scheduler.save_report", side_effect=[PermissionError("busy"), Path("saved")]) as save:
            scheduler.execute()
        self.assertEqual(save.call_count, 2)
        scheduler.run.assert_called_once()
        self.assertEqual(scheduler.task.progress.report, Path("saved"))
        self.assertEqual(scheduler.task.progress.state, "completed")

    def test_changed_plan_does_not_reuse_old_progress(self):
        scheduler = self.flight()
        prior = replace(self.plan, points=self.plan.points[::-1])
        scheduler.checkpoint.progress = Progress(prior, "failed", 1, frozenset({0}), None, (), None)
        scheduler.on_point = Mock()
        with patch("src.patrol.scheduler.save_report", return_value=Path("saved")):
            scheduler.execute()
        self.assertEqual(
            scheduler.on_point.call_args_list, [call(0, self.plan.points[0]), call(1, self.plan.points[1])]
        )

    def test_switch_retries_the_same_slot_until_the_hud_changes(self):
        scheduler = self.flight()
        scheduler.segment = 0
        scheduler.position = self.plan.origin
        scheduler._arrived = True
        with patch(
            "src.patrol.scheduler.TeamManager.team_state",
            side_effect=[(True, 2, 3), (False, -1, 0), (True, 2, 3), (True, 0, 3), (True, 0, 3)],
        ):
            for tick in (0, 3, 6, 9, 9.1):
                self.now = tick
                scheduler.on_frame(object())
        self.assertEqual([c.args[0] for c in scheduler.task.send_key.call_args_list], ["1", "1", "2"])

    def test_cancellation_releases_keys_and_preserves_partial_report(self):
        scheduler = self.flight()
        task = scheduler.task
        scheduler.plan = replace(self.plan, options={"switch_interval": 0})

        def stop(locator, poses, keys, *args, **kwargs):
            keys.set("w")
            raise TaskDisabledException()

        task._follow_line.side_effect = stop
        with self.assertRaises(TaskDisabledException):
            scheduler.execute()
        self.assertFalse(self.held)
        task.send_key.assert_not_called()
        self.assertEqual(task.progress.state, "stopped")
        self.assertEqual(task.progress.completed, set())
        self.assertTrue((task.progress.report / "report.json").is_file())

    def test_descent_defers_switching_and_arrival_does_not_count_the_lift_twice(self):
        scheduler = self.flight()
        scheduler.plan = replace(self.plan, points=(PatrolPoint(self.x, self.z, -24),))
        switches = []
        scheduler.task.send_key.side_effect = lambda *a, **kw: switches.append(set(self.held))

        def hover(index, point):
            self.assertEqual(scheduler.task.progress.remaining, 0)
            scheduler.wait(0.3)

        scheduler.on_point = hover
        scheduler.execute()
        self.assertTrue(switches)
        self.assertFalse(any("ctrl" in keys for keys in switches))
        self.assertEqual(switches[-1], set())

    def test_lost_lift_fix_releases_then_only_holds_for_the_remaining_time(self):
        scheduler = self.flight()
        scheduler.locator = Mock(position=self.position)
        scheduler.locator.locate.side_effect = [self.position, self.position, None, *([self.position] * 10)]

        def recover(locator):
            self.assertFalse(self.held)
            self.now += 2.0
            return self.position

        scheduler.task._resting_position.side_effect = recover
        scheduler.change_height(-8)
        self.assertEqual(self.presses, ["ctrl", "ctrl"])
        self.assertAlmostEqual(self.now, 3, delta=0.1)
        self.assertFalse(self.held)
        self.assertIsNone(scheduler._lifting_until)

    def test_lost_lift_fix_cannot_resume_if_displaced_or_lost_again(self):
        for drift in (4, 0):
            with self.subTest(drift=drift):
                scheduler = self.flight()
                scheduler.locator = Mock(position=self.position)
                scheduler.locator.locate.return_value = None
                scheduler.task._resting_position.side_effect = lambda locator: (self.x + drift, self.z)
                with self.assertRaises(RouteNavigationError):
                    scheduler.change_height(8)
                scheduler.task._resting_position.assert_called_once()
                self.assertEqual(len(self.presses), 1 if drift else 2)
                self.assertFalse(self.held)

    def test_navigation_rechecks_coasting_distance_and_corrects_from_rest(self):
        scheduler = self.flight()
        scheduler.arrival_radius = 2
        task = scheduler.task
        task._follow_line.side_effect = lambda *a, **kw: RouteNavigationMixin._follow_line(task, *a, **kw)
        stops = []

        def coast(locator):
            self.assertFalse(self.held)
            if len(stops) == 1:
                self.position = self.position[0] - 12, self.z
            stops.append(self.position)
            return locator.locate(None)

        task._resting_position.side_effect = coast

        def loop(time_out, **kwargs):
            for _ in range(math.ceil(time_out * 10)):
                self.now += 0.1
                if "w" in self.held:
                    self.position = (min(self.x + 18, self.position[0] + 0.8), self.z)
                yield None

        task.loop = loop
        scheduler.plan = replace(self.plan, points=self.plan.points[:1])
        heading = (90 + self.plan.area.projection.rotation_deg) % 360
        with (
            patch("src.route.navigation.minimap_heading", return_value=heading),
            patch("src.patrol.scheduler.minimap_heading", return_value=heading),
        ):
            scheduler.execute()
        self.assertGreaterEqual(len(stops), 3)
        self.assertGreater(math.dist(stops[1], self.plan.points[0].xz), 10)
        self.assertLessEqual(math.dist(self.position, self.plan.points[0].xz), 10)
        self.assertFalse(self.held)

    def test_arrival_at_ten_meters_only_rechecks_resting_position(self):
        scheduler = self.flight()
        scheduler.arrival_radius = 10
        scheduler.detect = lambda frame: ()
        scheduler.go_to_start()
        self.presses.clear()
        scheduler.task._resting_position.reset_mock()

        scheduler.approach(PatrolPoint(self.x + 10, self.z))

        scheduler.task._resting_position.assert_called_once_with(scheduler.locator)
        scheduler.task._follow_line.assert_not_called()
        self.assertEqual(self.presses, [])

    def test_correction_does_not_move_when_camera_alignment_fails_99_times(self):
        scheduler = self.flight()
        scheduler.detect = lambda frame: ()
        scheduler.go_to_start()
        self.presses.clear()
        task = scheduler.task
        task._follow_line.side_effect = None
        task._face_departure.return_value = False
        point = PatrolPoint(self.x + 12, self.z)

        with patch("src.patrol.scheduler.minimap_heading", return_value=None), self.assertRaises(RouteNavigationError):
            scheduler.approach(point)

        self.assertEqual(task._face_departure.call_args_list, [call(scheduler.locator, direction=90)] * 99)
        task._follow_line.assert_called_once()
        self.assertEqual(self.presses, [])

    def test_correction_releases_when_moving_away_then_realigns_from_rest(self):
        scheduler = self.flight()
        scheduler.arrival_radius = 10
        scheduler.detect = lambda frame: ()
        scheduler.go_to_start()
        task = scheduler.task
        task._face_departure.return_value = True
        point = PatrolPoint(self.x + 10, self.z)
        pulse_frames = []
        stops = []

        def loop(time_out, **kwargs):
            pulse_frames.append(0)
            for _ in range(math.ceil(time_out * 20)):
                self.now += 0.05
                if "w" in self.held:
                    dx = -0.65 if len(stops) == 1 else 0.60
                    self.position = (self.position[0] + dx, self.z)
                    pulse_frames[-1] += 1
                yield None

        def settle(locator):
            self.assertFalse(self.held)
            if not stops:
                self.position = (self.position[0] - 1, self.z)
            elif len(stops) == 1:
                self.position = (self.position[0] - 6.15, self.z)
            stops.append(self.position)
            return locator.locate(None)

        task.loop = loop
        task._resting_position.side_effect = settle
        heading = (90 + self.plan.area.projection.rotation_deg) % 360
        with patch("src.patrol.scheduler.minimap_heading", return_value=heading):
            scheduler.approach(point)

        self.assertEqual(pulse_frames[0], 1)
        self.assertAlmostEqual(math.dist(stops[1], point.xz), 17.8)
        task._face_departure.assert_called_once_with(scheduler.locator, direction=90)
        task._follow_line.assert_not_called()
        self.assertLessEqual(math.dist(self.position, point.xz), 10)
        self.assertFalse(self.held)

    def test_correction_adapts_to_slow_mount_after_the_cruise_brakes(self):
        scheduler = self.flight()
        scheduler.detect = lambda frame: ()
        scheduler.go_to_start()
        task = scheduler.task
        point = PatrolPoint(self.x + 20, self.z)
        durations = []

        def follow(locator, *args, **kwargs):
            self.position = (point.x - 17.8, point.z)
            locator.locate(None)

        def loop(time_out, **kwargs):
            durations.append(time_out)
            for start in range(math.ceil(time_out * 20)):
                dt = min(0.05, time_out - start / 20)
                self.now += dt
                if "w" in self.held:
                    self.position = (self.position[0] + 4 * dt, self.z)
                yield None

        task._follow_line.side_effect = follow
        task.loop = loop
        heading = (90 + self.plan.area.projection.rotation_deg) % 360
        with patch("src.patrol.scheduler.minimap_heading", return_value=heading):
            scheduler.approach(point)

        task._follow_line.assert_called_once()
        self.assertEqual(durations[0], 0.3)
        self.assertGreater(max(durations), durations[0])
        self.assertLessEqual(math.dist(self.position, point.xz), 10)
        self.assertFalse(self.held)

    def test_patrol_allows_coasting_but_still_settles_before_point_actions(self):
        scheduler = self.flight()
        task = scheduler.task
        scheduler.on_point = Mock()
        scheduler.plan = replace(self.plan, points=self.plan.points[:1])

        def stop_short(locator, poses, keys, flight, **kwargs):
            self.assertEqual(kwargs["arrival_radius"], 6)
            keys.set("w")
            self.position = (self.x + 12, self.z)

        def settle(locator):
            self.assertFalse(self.held)
            return locator.locate(None)

        task._follow_line.side_effect = stop_short
        task._resting_position.side_effect = settle
        scheduler.execute()
        task._follow_line.assert_called_once()
        self.assertEqual(task._resting_position.call_count, 2)
        scheduler.on_point.assert_called_once_with(0, self.plan.points[0])
        self.assertEqual(self.presses, ["space", "w", "space"])
        self.assertEqual(task.progress.position, (self.x + 12, self.z))

    def test_blocked_leg_realigns_from_fresh_fix_without_repeating_previous_points(self):
        scheduler = self.flight()
        task = scheduler.task
        follow = task._follow_line.side_effect
        scheduler.on_point = Mock()
        scheduler.change_height = Mock()
        stopped = self.x + 18, self.z + 2

        def block_once(locator, poses, keys, flight, **kwargs):
            if task._follow_line.call_count == 2:
                keys.set("w")
                self.position = stopped
                raise RoutePathBlocked("tree")
            if task._follow_line.call_count == 3:
                self.assertFalse(self.held)
                self.assertEqual(poses[0].xz, stopped)
                self.assertEqual(task.progress.completed, {0})
            follow(locator, poses, keys, flight, **kwargs)

        task._follow_line.side_effect = block_once
        scheduler.execute()
        task.teleport_to.assert_called_once()
        self.assertEqual(task._follow_line.call_count, 3)
        self.assertEqual(scheduler.change_height.call_args_list, [call(12), call(6), call(8), call(-3)])
        self.assertEqual(scheduler.on_point.call_args_list, [call(i, p) for i, p in enumerate(self.plan.points)])
        self.assertEqual(task.progress.completed, {0, 1})
        self.assertFalse(self.held)

    def test_early_exit_brakes_measured_glide_before_waiting_for_rest_and_retrying(self):
        scheduler = self.flight()
        task = scheduler.task
        scheduler.plan = replace(self.plan, points=self.plan.points[:1])
        task._resting_position.side_effect = lambda locator: RouteNavigationMixin._resting_position(task, locator)
        follow = task._follow_line.side_effect
        loop = task.loop
        gliding = False

        def block_once(locator, poses, keys, *args, **kwargs):
            nonlocal gliding
            if task._follow_line.call_count == 1:
                keys.set("w")
                gliding = True
                raise RoutePathBlocked("unexpected exit in flight")
            self.assertFalse(gliding)
            self.assertFalse(self.held)
            self.assertEqual(poses[0].xz, self.position)
            self.assertGreater(self.position[0], self.x)
            follow(locator, poses, keys, *args, **kwargs)

        def coast(*args, **kwargs):
            for frame in loop(*args, **kwargs):
                if gliding:
                    self.position = (self.position[0] + 0.6, self.z)
                yield frame

        def brake(seconds):
            nonlocal gliding
            self.assertEqual(self.held, {"s"})
            self.assertLessEqual(seconds, 0.2)
            gliding = False

        task.loop = coast
        task.sleep.side_effect = brake
        task._follow_line.side_effect = block_once
        heading = (90 + self.plan.area.projection.rotation_deg) % 360
        with patch("src.patrol.scheduler.minimap_heading", return_value=heading):
            scheduler.execute()
        self.assertEqual(self.presses, ["space", "w", "s", "space", "w", "space"])
        self.assertFalse(self.held)
        self.assertEqual(task.progress.completed, {0})

    def test_braking_needs_continuous_fixes_visible_camera_and_focus(self):
        scheduler = self.flight()
        locator = Mock(area=self.plan.area)
        locator.locate.side_effect = lambda frame: (self.x + 6 * self.now, self.z)
        with patch("src.patrol.scheduler.minimap_heading", return_value=None):
            scheduler._brake_glide(locator)
        with patch("src.patrol.scheduler.minimap_heading", return_value=0):
            locator.locate.side_effect = lambda frame: (
                None if round(self.now * 10) % 2 else (self.x + 6 * self.now, self.z)
            )
            scheduler._brake_glide(locator)
            locator.locate.side_effect = lambda frame: (self.x, self.z)
            scheduler._brake_glide(locator)
            scheduler.task._can_drive.return_value = False
            with self.assertRaises(RouteNavigationError):
                scheduler._brake_glide(locator)
        self.assertFalse(self.presses)

    def test_retry_budget_never_accepts_a_distant_fix_or_repeats_a_lift(self):
        scheduler = self.flight()
        task = scheduler.task
        scheduler.on_point = Mock()
        task._follow_line.side_effect = RoutePathBlocked("tree")
        with self.assertRaisesRegex(RoutePathBlocked, "tree"):
            scheduler.execute()
        self.assertEqual(task._follow_line.call_count, 3)
        self.assertEqual(self.presses, ["space", "space"])
        scheduler.on_point.assert_not_called()
        self.assertFalse(self.held)
        self.assertEqual(task.progress.state, "failed")
        self.assertEqual(task.progress.completed, set())
        self.assertEqual(task.progress.segment, 0)

    def test_no_navigation_retry_after_loss_of_control_or_failed_release(self):
        for error in (RouteInputReleaseError("release"), RoutePathBlocked("blocked")):
            with self.subTest(error=error):
                scheduler = self.flight()
                task = scheduler.task

                def fail(locator, poses, keys, *args, **kwargs):
                    keys.set("w")
                    if isinstance(error, RoutePathBlocked):
                        task._can_drive.return_value = False
                    raise error

                task._follow_line.side_effect = fail
                expected = RouteNavigationError if isinstance(error, RoutePathBlocked) else RouteInputReleaseError
                with self.assertRaises(expected):
                    scheduler.execute()
                task._follow_line.assert_called_once()
                self.assertFalse(self.held)

    def test_lost_minimap_does_not_restart_movement_until_the_position_is_confirmed(self):
        scheduler = self.flight()
        task = scheduler.task
        task._follow_line.side_effect = RouteNavigationError("lost fix")
        task._resting_position.side_effect = [
            self.position,
            RouteNavigationError("moving"),
            RouteNavigationError("lost"),
        ]
        with self.assertRaisesRegex(RouteNavigationError, "lost"):
            scheduler.execute()
        task._follow_line.assert_called_once()
        self.assertEqual(task.progress.completed, set())
        self.assertFalse(self.held)

    def test_teleport_rechecks_late_arrivals_with_the_strict_spawn_radius(self):
        for drift, expected in ((0.33, 1), (4, 2)):
            with self.subTest(drift=drift):
                scheduler = self.flight()
                task = scheduler.task
                self.position = self.x + drift, self.z
                task.teleport_to.side_effect = [MapArrivalTimeout("late"), task.teleport_to.return_value]
                scheduler.execute()
                self.assertEqual(task.teleport_to.call_count, expected)
                task._return_map_hud.assert_called_once()
                task._set_mounted.assert_called_once()

    def test_only_transient_teleport_errors_retry_and_only_once(self):
        for error, attempts in ((MapUnavailableError, 2), (MapLockedError, 1), (WaypointLockedError, 1)):
            with self.subTest(error=error):
                scheduler = self.flight()
                task = scheduler.task
                task.teleport_to.side_effect = error("unavailable")
                with self.assertRaises(error):
                    scheduler.execute()
                self.assertEqual(task.teleport_to.call_count, attempts)
                task._set_mounted.assert_not_called()
                self.assertFalse(self.held)

    def interrupted_task(self, plan, *, failure=TaskDisabledException):
        task = self.flight().task
        task.single_route_key = plan.directory.name
        task.single_kind = "patrol"
        task.run_patrol = SuperQueueTask.run_patrol.__get__(task)
        task._watch_frames.return_value = nullcontext()
        self.enterContext(patch.object(PatrolScheduler, "detect", return_value=()))
        self.enterContext(patch.object(PatrolScheduler, "on_point", task.arrived))
        follow = task._follow_line.side_effect

        def stop_on_last_leg(locator, poses, keys, flight, **kwargs):
            if task._follow_line.call_count >= len(plan.points):
                keys.set("w")
                raise failure("interrupted")
            follow(locator, poses, keys, flight, **kwargs)

        task._follow_line.side_effect = stop_on_last_leg
        with self.assertRaises(failure):
            task.run_patrol(plan.directory)
        self.assertFalse(self.held)
        self.assertEqual(task.progress.completed, set(range(len(plan.points) - 1)))
        self.assertEqual(task.progress.state, "stopped" if failure is TaskDisabledException else "failed")
        task._follow_line.side_effect = follow
        task.reset_mock()
        self.presses.clear()
        return task

    def test_due_promise_waits_for_entire_patrol_action(self):
        key = self.plan.directory.name
        plan = self.store.merge("Two", [key, key])
        scheduler = self.flight()
        scheduler.plan = plan
        task = scheduler.task
        task.skip_id = ""
        task.blocked = set()
        member = Member("patrol", plan.directory.name)
        queue = Scheduler(State(Plan((member,), production=True)))
        queue.apply(queue.acquire(PRODUCTION.id, 0), Defer(5, {}), 0)
        run = queue.acquire(member.id, 1)
        task.queue_context = session = MemberSession(task, queue, run)
        scheduler.execute()
        self.assertEqual(task.progress.completed, {0, 1, 2, 3})
        self.assertEqual(task.progress.state, "completed")
        self.assertIsNone(session.result)
        queue.apply(run, Done(), 6)
        self.assertEqual(queue.select(6), PRODUCTION.id)
        queue.apply(queue.acquire(PRODUCTION.id, 6), Done(), 7)
        self.assertEqual(queue.select(7), member.id)
        self.assertEqual(task.teleport_to.call_count, 2)
        self.assertEqual(task._follow_line.call_count, 4)

    def test_manual_skip_still_stops_after_a_patrol_point(self):
        scheduler = self.flight()
        task = scheduler.task
        member = Member("patrol", self.plan.directory.name)
        queue = Scheduler(State(Plan((member,))))
        run = queue.acquire(member.id, 1)
        task.queue_context = MemberSession(task, queue, run)
        task.skip_id = run.id
        scheduler.execute()
        self.assertEqual(task.progress.completed, {0})
        task._follow_line.assert_called_once()

    def test_stopped_or_failed_patrol_always_restarts_from_first_subroute(self):
        key = self.plan.directory.name
        plan = self.store.merge("Two", [key, key])
        for failure in (TaskDisabledException, RoutePathBlocked):
            with self.subTest(failure=failure):
                task = self.interrupted_task(plan, failure=failure)
                previous_report = task.progress.report
                self.position = plan.origin
                task.run_patrol(plan.directory)
                task.get_player_position.assert_not_called()
                self.assertEqual(task.teleport_to.call_count, 2)
                self.assertEqual(task.arrived.call_args_list, [call(i, p) for i, p in enumerate(plan.points)])
                self.assertNotEqual(previous_report, task.progress.report)
                doc = json.loads((task.progress.report / "report.json").read_bytes())
                self.assertNotIn("resumed_from", doc)
                self.assertEqual(doc["completed_segments"], [1, 2, 3, 4])

    def test_edited_patrol_cannot_reuse_an_old_interruption(self):
        task = self.interrupted_task(self.plan)
        edited = self.store.update(self.plan, start_height=3)
        self.position = self.plan.origin
        task.run_patrol(edited.directory)
        task.get_player_position.assert_not_called()
        task.teleport_to.assert_called_once()
        self.assertEqual(task.arrived.call_args_list, [call(i, p) for i, p in enumerate(edited.points)])

    def test_editor_runs_a_new_patrol_after_stop(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        task = self.interrupted_task(self.plan)
        task.enabled = False
        task.running = False
        tab = PatrolTab(self.store)
        self.addCleanup(tab.close)
        tab.executor = Mock(current_task=None, current_job=None, exclusive_owner=None, onetime_tasks=[])
        tab.executor.get_task_by_class.return_value = task
        tab.show()
        app.processEvents()
        self.assertEqual(tab.run_button.text(), "运行巡游")
        with patch("src.gui.patrol_tab.start_single_route") as start:
            tab.run_button.click()
            start.assert_called_once_with(task, tab, self.plan.directory.name, kind="patrol")
            self.assertIsNone(task.progress)

    def test_editor_waits_for_the_patrol_report_before_allowing_a_new_run(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        task = SimpleNamespace(enabled=False, running=True, single_kind="patrol", progress=None)
        tab = PatrolTab(self.store)
        self.addCleanup(tab.close)
        tab.executor = Mock(current_task=None, current_job=None, exclusive_owner=None, onetime_tasks=[task])
        tab.executor.get_task_by_class.return_value = task
        tab.show()
        app.processEvents()
        with patch("src.gui.patrol_tab.start_single_route") as start, patch("src.gui.patrol_tab.stop_task"):
            self.assertFalse(tab.remove.isEnabled())
            tab.run_button.click()
            start.assert_not_called()
            task.running = False
            task.single_kind = ""
            tab._sync()
            tab.run_button.click()
            start.assert_called_once_with(task, tab, self.plan.directory.name, kind="patrol")

    def test_subroutes_merge_import_cross_map_execution_and_reports(self):
        first = self.store.update(self.plan, start_height=8, options={"switch_interval": 2})
        second = self.store.create("Forest", 100000, 1000003)
        fx, fz = second.origin
        second = self.store.update(
            second,
            start_height=-3,
            options={"switch_interval": 0},
            points=(PatrolPoint(fx + 14, fz + 6, 4, {"wait": 2}),),
        )
        merged = self.store.merge("Combined", [first.directory.name, second.directory.name])
        self.assertTrue(merged.is_multi)
        self.assertEqual(len(merged.subroutes), 2)
        self.assertEqual(merged.areas, (200000, 100000))
        self.assertEqual([s.name for s in merged.subroutes], ["Test", "Forest"])
        self.assertEqual([s.start_height for s in merged.subroutes], [8, -3])
        self.assertEqual([s.options["switch_interval"] for s in merged.subroutes], [2, 0])
        self.assertAlmostEqual(merged.distance, first.distance + second.distance)
        self.assertEqual(self.store.load(merged.directory.name), merged)
        # Legacy single-subroute patrol still round-trips as flat v1 JSON.
        raw_legacy = json.loads((first.directory / "patrol.json").read_text(encoding="utf-8"))
        self.assertNotIn("subroutes", raw_legacy)
        self.assertEqual(raw_legacy["area"], 200000)

        # Importing appends subroutes without modifying source patrols.
        imported = self.store.import_subroutes(first, [second.directory.name])
        self.assertEqual(len(imported.subroutes), 2)
        self.assertEqual(self.store.load(second.directory.name), second)

        # Invalid mixed or empty subroutes are rejected on parse/publish.
        with self.assertRaises(ValueError):
            self.plan.parse(
                self.plan.directory,
                json.dumps(
                    {
                        "version": 1,
                        "name": "Bad",
                        "area": 200000,
                        "waypoint": 2000001,
                        "points": [],
                        "subroutes": [{"area": 200000, "waypoint": 2000001, "points": []}],
                    }
                ),
            )
        with_empty = self.store.update(
            merged, subroutes=(*merged.subroutes, PatrolSubroute(100000, 1000003, (), "Empty"))
        )
        self.assertFalse(with_empty.runnable)
        with self.assertRaises(ValueError):
            package.build_package(with_empty.directory, package.suggest_manifest(with_empty.directory, "patrol"))
        merged = self.store.update(with_empty, subroutes=merged.subroutes)

        # Multi-subroute cross-map execution teleports to each start, separates tracks and discoveries, and writes per-area maps.
        scheduler = self.flight()
        scheduler.plan = merged
        task = scheduler.task
        task.teleport_to.side_effect = [
            SimpleNamespace(area_id=200000, x=self.x, z=self.z),
            SimpleNamespace(area_id=100000, x=fx, z=fz),
        ]
        # Same world coordinates on different maps must NOT be deduplicated.
        scheduler.detect = lambda frame: [((100.0, 200.0), "minimap")]
        scheduler.execute()
        self.assertEqual(task.teleport_to.call_args_list, [call(200000, 2000001), call(100000, 1000003)])
        self.assertEqual(len(scheduler.tracks), 2)
        self.assertEqual([area_id for area_id, _ in scheduler.tracks], [200000, 100000])
        self.assertEqual(len(task.progress.discoveries), 2)
        self.assertEqual([d.area_id for d in task.progress.discoveries], [200000, 100000])
        report_dir = task.progress.report
        doc = json.loads((report_dir / "report.json").read_bytes())
        self.assertEqual(doc["completed_segments"], [1, 2, 3])
        self.assertEqual(set(doc["maps"]), {"200000", "100000"})
        for filename in ("map.png", "map_200000.png", "map_100000.png"):
            with Image.open(report_dir / filename) as img:
                self.assertEqual(img.size, (1920, 1080))

        # Workshop packaging preserves subroutes summary and generates a 960x540 composite cover.
        archive = package.build_package(merged.directory, package.suggest_manifest(merged.directory, "patrol"))
        details = package.inspect_package(archive)
        self.assertEqual(len(details["manifest"]["route"]["subroutes"]), 2)
        self.assertIn("、", details["manifest"]["route"]["area_name"])
        with Image.open(BytesIO(details["cover"])) as cover:
            self.assertEqual(cover.size, (960, 540))

    def test_patrol_tab_subroute_management_and_live_progress_switch(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        other = self.store.create("Other", 100000, 1000003)
        ox, oz = other.origin
        other = self.store.update(other, points=(PatrolPoint(ox + 15, oz + 5),))
        merged = self.store.merge("Multi", [self.plan.directory.name, other.directory.name])
        tab = PatrolTab(self.store)
        self.addCleanup(tab.close)
        tab.resize(980, 720)
        tab.show()
        tab._refresh(merged.directory.name)
        app.processEvents()
        self.assertEqual(tab.subroutes.count(), 2)
        self.assertEqual(tab.points.count(), 2)
        self.assertEqual(tab.areas.currentData(), 200000)
        tab.subroutes.setCurrentIndex(1)
        app.processEvents()
        self.assertEqual(tab.points.count(), 1)
        self.assertEqual(tab.areas.currentData(), 100000)
        tab.subroute_up.click()
        app.processEvents()
        self.assertEqual(tab.subroute_index, 0)
        self.assertEqual(self.store.load(merged.directory.name).subroutes[0].area_id, 100000)
        reloaded = self.store.load(merged.directory.name)
        progress = Progress(reloaded, "running", 1, frozenset({0}), self.plan.origin, (), 30, subroute=1)
        task = SimpleNamespace(enabled=True, running=False, progress=progress)
        tab.executor = Mock(current_task=task)
        tab.executor.get_task_by_class.return_value = task
        tab._sync()
        self.assertEqual(tab.subroute_index, 1)
        self.assertEqual(tab.areas.currentData(), 200000)
        self.assertIn("子路线 2/2", tab.status.text())
        self.assertFalse(tab.canvas.grab().isNull())
        task.progress = replace(progress, state="failed", error="lost fix", remaining=None)
        tab._sync()
        self.assertIn("↻", tab.status.text())
        self.assertIn("lost fix", tab.status.text())
        task.progress = replace(task.progress, failed_subroutes=((2, "lost fix"),))
        tab._sync()
        self.assertNotIn("↻", tab.status.text())
        self.assertIn("失败", tab.status.text())
        task.progress = replace(task.progress, failed_subroutes=None)
        task.enabled = False
        tab.executor.current_task = None
        with patch("src.gui.patrol_tab.start_pending", return_value=False):
            tab._sync()
        self.assertNotIn("↻", tab.status.text())
