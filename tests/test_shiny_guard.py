"""Observe shiny protection through real route dispatch with offline strategy feedback."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from ok import TaskDisabledException
from PIL import Image

from src.account import store as accounts
from src.account.session import bind_session
from src.data.game_map import map_catalog
from src.interaction.game_interaction import GameInteraction
from src.remote.events import SHINY_MESSAGE, StopEvents
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteInputReleaseError, RouteKeys
from src.route.shiny_alert import ShinyAlert
from src.route.store import RoutePose, RouteStore
from src.super_queue import shiny
from src.super_queue.control import prepare_start
from src.super_queue.model import Member, Plan
from src.super_queue.shiny import ShinyGuard, shiny_guard
from tests.test_super_queue_host import QueueFixture


class TestShinyGuard(QueueFixture):
    def setUp(self):
        super().setUp()
        self.owner = accounts.resolve_account_id("player", create_if_missing=True)
        bind_session(self.executor, self.owner)
        self.executor.current_task = self.host
        self.host.loop = Mock(return_value=range(10))
        self.host.log_info = Mock()
        self.history = self.root / "shiny"
        self.enterContext(patch("src.route.shiny_alert.HISTORY", self.history))
        self.enterContext(patch.object(shiny, "ROUTE_DIR", self.root / "route"))
        routes = RouteStore(shiny.ROUTE_DIR)
        self.enterContext(patch("src.tasks.onetime.super_queue_task.route_store", routes))
        self.enterContext(patch("src.route.task.communicate"))
        self.hunt = self.enterContext(patch("src.route.shiny_scheduler.ShinyScheduler.execute"))
        self.collect = self.enterContext(patch("src.route.collect_scheduler.CollectScheduler.execute"))
        area = map_catalog()[100000]
        waypoint = area.waypoint(1000003)
        rows = []
        for name, kind in (("hunt", "shiny"), ("gather", "collect")):
            route = routes.create(name, area, waypoint, waypoint.spawn_xz, type_id=kind)
            x, z = route.start(0)
            routes.save_segment(route, 0, (RoutePose((x, z), False), RoutePose((x + 18, z), False)))
            rows.append(Member("route", route.directory.name, label=route.name))
        self.rows = tuple(rows)

    def test_global_stop_cancels_further_input_and_reports_the_sighting_once(self):
        events = StopEvents(SimpleNamespace(executor=self.executor, app=self.app))
        self.addCleanup(events.close)
        sighting = RoutePause(SHINY_MESSAGE, Image.new("RGB", (30, 30)), area_id=100000)
        self.hunt.side_effect = sighting
        prepare_start(self.host, Plan(self.rows, production=False, repeat=False))
        with self.assertRaises(TaskDisabledException):
            self.host.run()
        self.hunt.assert_called_once()
        self.collect.assert_not_called()
        self.executor.pause.assert_called_once()
        self.host.log_info.assert_called_once()
        self.assertTrue(ShinyGuard(shiny_guard.path).stopped(self.owner))
        notification = self.host.log_info.call_args
        events.notification(notification.args[0], frames=[notification.kwargs["images"]])
        self.assertEqual(events.seq, 1)
        self.assertEqual(events.latest()["kind"], "shiny")
        self.assertTrue(events.latest()["has_image"])
        self.assertEqual(events.latest()["info"]["当前成员"], "hunt")
        self.assertFalse(self.history.exists())

    def test_shiny_stop_survives_route_and_device_release_errors(self):
        sighting = RoutePause(SHINY_MESSAGE, Image.new("RGB", (30, 30)), area_id=100000)
        window = SimpleNamespace(hwnd=42, visible_monitors=[])
        self.executor.device_manager.hwnd_window = window
        with patch("src.interaction.game_interaction.Controller"):
            device = GameInteraction(Mock(), window)
        self.executor.interaction = device
        self.enterContext(patch("src.interaction.game_interaction.win32gui.GetForegroundWindow", return_value=42))
        self.enterContext(patch.object(device.keyboard, "release", side_effect=OSError("keyboard unavailable")))

        def interrupt():
            with RouteKeys(device, lambda: True) as keys:
                keys.set("w")
                raise sighting

        self.hunt.side_effect = interrupt
        prepare_start(self.host, Plan(self.rows, production=False, repeat=False, shiny_policy="map"))
        with patch.object(self.host.logger, "exception"), self.assertRaises(TaskDisabledException):
            self.host.run()
        self.assertTrue(device.has_held_inputs)
        self.collect.assert_not_called()
        self.executor.pause.assert_called_once()
        self.host.log_info.assert_called_once()
        self.assertTrue(ShinyGuard(shiny_guard.path).stopped(self.owner))

    def cancel_while_waiting(self, seconds):
        if self.host.wait_message:
            self.assertIn("闪光保护", self.host.wait_message)
            raise TaskDisabledException()

    def test_history_write_failure_preserves_remote_freeze_and_safe_work(self):
        events = StopEvents(SimpleNamespace(executor=self.executor, app=self.app))
        self.addCleanup(events.close)
        frame = np.ones((90, 160, 3), np.uint8)
        sighting = ShinyAlert(SHINY_MESSAGE, frame, notification_frame=np.zeros_like(frame), area_id=100000)
        self.hunt.side_effect = sighting
        prepare_start(self.host, Plan(self.rows, production=False, repeat=False, shiny_policy="risky"))

        with (
            patch.object(self.host, "sleep", side_effect=self.cancel_while_waiting),
            patch.object(self.host.logger, "exception"),
            patch("src.route.shiny_alert.atomic_write", side_effect=OSError("disk full")) as write,
            self.assertRaises(TaskDisabledException),
        ):
            self.host.run()
        write.assert_called_once()
        self.assertIsNone(sighting.saved_path)
        self.collect.assert_called_once()
        self.executor.pause.assert_not_called()
        self.host.log_info.assert_called_once()
        notice = self.host.log_info.call_args
        events.notification(notice.args[0], frames=[notice.kwargs["images"]])
        [event] = events.since(0)
        self.assertEqual(event["kind"], "shiny_freeze")
        self.assertEqual(event["policy"], "risky")
        self.assertEqual(event["areas"], [100000])
        self.assertTrue(event["has_image"])

    def test_map_hold_allows_collect_but_failed_input_release_requires_a_global_stop(self):
        plan = Plan(self.rows, production=False, repeat=False, shiny_policy="map")
        frame = np.ones((90, 160, 3), np.uint8)
        first = ShinyAlert(SHINY_MESSAGE, frame, notification_frame=np.zeros_like(frame), area_id=100000)
        self.hunt.side_effect = first

        prepare_start(self.host, plan)
        with (
            patch.object(self.host, "sleep", side_effect=self.cancel_while_waiting),
            self.assertRaises(TaskDisabledException),
        ):
            self.host.run()
        self.hunt.assert_called_once()
        self.collect.assert_called_once()
        self.executor.pause.assert_not_called()
        self.assertEqual(list(self.history.iterdir()), [first.saved_path])
        self.assertEqual(self.host.log_info.call_args.args[0].fields["kind"], "shiny_freeze")
        self.assertEqual(shiny_guard.frozen(self.owner, self.rows), {self.rows[0].id})
        hold = shiny_guard.holds()[self.owner]
        self.assertTrue(shiny_guard.clear(self.owner, expected=hold))

        second = ShinyAlert(SHINY_MESSAGE, frame, notification_frame=np.zeros_like(frame), area_id=100000)

        def failed_release():
            try:
                raise second
            finally:
                raise RouteInputReleaseError("stuck", pending=("w",))

        self.hunt.side_effect = failed_release
        prepare_start(self.host, plan)
        with patch.object(self.host.logger, "exception"), self.assertRaises(TaskDisabledException):
            self.host.run()
        self.assertEqual(self.hunt.call_count, 2)
        self.collect.assert_called_once()
        self.executor.pause.assert_called_once()
        self.assertEqual(self.host.log_info.call_count, 2)
        self.assertCountEqual(self.history.iterdir(), [first.saved_path, second.saved_path])
        self.assertEqual(self.host.log_info.call_args.args[0].fields["kind"], "shiny")
        self.assertFalse(shiny_guard.clear(self.owner, expected=hold))
        self.assertTrue(shiny_guard.stopped(self.owner))
