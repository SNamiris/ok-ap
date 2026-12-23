"""Run offline patrols with their normal queue, key-release and reporting paths."""

import json
from contextlib import chdir
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.patrol import PatrolPoint, PatrolScheduler, PatrolStore
from src.patrol.progress import load_report
from src.patrol.queue_adapter import patrol_plan
from src.route.navigation import RoutePathBlocked
from tests.test_super_queue_host import QueueFixture


class PatrolTest(QueueFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.enterContext(patch("src.patrol.scheduler.request_map", return_value=None))
        self.host._can_drive = Mock(return_value=True)
        self.host._set_mounted = Mock(return_value=True)
        self.host._ensure_airborne = Mock()
        self.host.loop = Mock(return_value=range(12))
        self.host.logger = Mock()
        self.executor.exit_event.is_set.return_value = False
        self.executor.device_manager.hwnd_window.exists = True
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

    def test_retry_restores_height_without_repeating_completed_actions_or_maps(self):
        other = self.store.create("Other", 100000, 1000003)
        x, z = other.origin
        self.store.update(other, points=(PatrolPoint(x + 18, z, 2), PatrolPoint(x + 40, z, 5)))
        plan = self.store.merge("Both", [self.plan.directory.name, other.directory.name])
        self.assertEqual(self.store.load(plan.directory.name), plan)
        task = self.host
        task.pending_plan = patrol_plan({"巡游队列": [plan.directory.name]})
        task.teleport_to = Mock(
            side_effect=[
                SimpleNamespace(area_id=200000, x=self.x, z=self.z),
                SimpleNamespace(area_id=100000, x=x, z=z),
                SimpleNamespace(area_id=100000, x=x, z=z),
            ]
        )
        task._resting_position = Mock()
        task.next_frame = Mock()
        visits = []
        lifts = []
        calls = []

        def approach(scheduler, point):
            self.assertIsNotNone(task.progress.started)
            self.assertIsNone(task.progress.finished)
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
            self.assertEqual(task.run().status, "completed")
        self.assertEqual(
            task.teleport_to.call_args_list, [call(200000, 2000001), call(100000, 1000003), call(100000, 1000003)]
        )
        self.assertEqual(visits, [0, 1, 2, 3])
        self.assertEqual(calls, [0, 1, 2, 3, 2, 3])
        self.assertEqual(lifts, [12, 6, -3, 12, 2, 12, 2, 5])
        self.assertEqual(task.progress.state, "completed")
        doc = json.loads((task.progress.report / "report.json").read_bytes())
        self.assertEqual(doc["started"], task.progress.started.isoformat())
        self.assertEqual(doc["finished"], task.progress.finished.isoformat())
        self.assertEqual(doc["subroute"], 2)
        self.assertEqual(load_report(task.progress.report).subroute, 1)
        self.assertEqual(doc["completed_segments"], [1, 2, 3, 4])
        self.assertEqual([track["area"] for track in doc["tracks"]], [200000, 100000])
        self.assertEqual(len(doc["discoveries"]), 1)
        self.assertEqual(set(doc["maps"]), {"200000", "100000"})
        for name in doc["maps"].values():
            self.assertTrue((task.progress.report / name).is_file())

    def test_report_write_retry_reuses_end_time_and_never_restarts_flight(self):
        task = self.host
        task.pending_plan = patrol_plan({"巡游队列": [self.plan.directory.name]})
        starts = []

        def flight(scheduler, index):
            starts.append(index)
            scheduler.completed.update(range(len(self.plan.points)))

        with (
            patch.object(PatrolScheduler, "run_subroute", flight),
            patch("src.patrol.scheduler.save_report", side_effect=PermissionError("locked")) as save,
        ):
            self.assertEqual(task.run().status, "completed")
        self.assertEqual(starts, [0])
        self.assertEqual(save.call_count, 2)
        self.assertEqual([args.kwargs["finished"] for args in save.call_args_list], [task.progress.finished] * 2)
        self.assertIsNotNone(task.progress.finished)
        self.assertIn("locked", task.progress.error)
        self.assertIsNone(task.progress.report)

    def test_cancelled_flight_releases_held_keys_and_saves_a_partial_report(self):
        self.plan = self.store.update(self.plan, options={"switch_interval": 0})
        task = self.host
        task.pending_plan = patrol_plan({"巡游队列": [self.plan.directory.name]})
        task.teleport_to = Mock(return_value=SimpleNamespace(area_id=200000, x=self.x, z=self.z))
        task.send_key = Mock()
        task._resting_position = Mock(return_value=self.plan.origin)
        held = set()

        def down(key, **kwargs):
            held.add(key)

        task.executor.interaction = SimpleNamespace(send_key_down=down, send_key_up=held.remove)

        def interrupt(locator, poses, keys, *args, **kwargs):
            keys.set("w")
            self.assertIn("w", held)
            raise TaskDisabledException()

        task._follow_line = Mock(side_effect=interrupt)
        with (
            patch.object(PatrolScheduler, "change_height"),
            self.assertRaises(TaskDisabledException),
        ):
            task.run()
        self.assertFalse(held)
        task._follow_line.assert_called_once()
        task.send_key.assert_not_called()
        self.assertEqual(task.progress.state, "stopped")
        self.assertEqual(task.progress.completed, set())
        report = json.loads((task.progress.report / "report.json").read_bytes())
        self.assertEqual(report["completed_segments"], [])
        saved = load_report(task.progress.report)
        self.assertEqual(saved.state, "stopped")
        self.assertEqual(saved.started, task.progress.started)
        self.assertEqual(saved.finished, task.progress.finished)
        self.assertEqual(saved.failed_subroutes, task.progress.failed_subroutes)
