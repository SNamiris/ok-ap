"""Observe shiny protection through real route dispatch with offline strategy feedback."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok import TaskDisabledException
from PIL import Image

from src.account import store as accounts
from src.account.session import bind_session
from src.data.game_map import map_catalog
from src.remote.events import SHINY_MESSAGE, StopEvents
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteInputReleaseError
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

    def test_map_hold_allows_collect_but_failed_input_release_requires_a_global_stop(self):
        plan = Plan(self.rows, production=False, repeat=False, shiny_policy="map")
        self.hunt.side_effect = RoutePause(SHINY_MESSAGE, object(), area_id=100000)

        def cancel_while_waiting(seconds):
            if self.host.wait_message:
                self.assertIn("闪光保护", self.host.wait_message)
                raise TaskDisabledException()

        prepare_start(self.host, plan)
        with (
            patch.object(self.host, "sleep", side_effect=cancel_while_waiting),
            self.assertRaises(TaskDisabledException),
        ):
            self.host.run()
        self.hunt.assert_called_once()
        self.collect.assert_called_once()
        self.executor.pause.assert_not_called()
        self.assertEqual(shiny_guard.frozen(self.owner, self.rows), {self.rows[0].id})
        hold = shiny_guard.holds()[self.owner]
        self.assertTrue(shiny_guard.clear(self.owner, expected=hold))

        def failed_release():
            try:
                raise RoutePause(SHINY_MESSAGE, object(), area_id=100000)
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
        self.assertFalse(shiny_guard.clear(self.owner, expected=hold))
        self.assertTrue(shiny_guard.stopped(self.owner))
