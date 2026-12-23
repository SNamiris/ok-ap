"""Offline V3 recording, playback, travel and shiny protection at the task entry points."""

import json
from contextlib import chdir
from pathlib import Path
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import Box
from ok.device.interaction import BaseInteraction

from src.config import config
from src.core.base_mixin.map_mixin import MapArrivalTimeout
from src.data.game_map import map_catalog
from src.image.kibo_hunt import restore_shiny_badges, special_kibo_badges
from src.route.navigation import RoutePathBlocked
from src.route.shiny_alert import HISTORY, ShinyAlert
from src.route.store import RoutePose, RouteStore
from src.route.task import RecordingControl
from src.super_queue.shiny import shiny_guard
from tests.test_super_queue_host import QueueFixture

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "kibo"


class RouteTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.store = RouteStore()
        self.area = map_catalog()[100000]
        self.point = self.area.waypoint(1000003)
        self.host._can_drive = Mock(return_value=True)
        self.host._set_mounted = Mock(return_value=True)

    def route(self, kind="collect"):
        return self.store.create("北线", self.area, self.point, self.point.spawn_xz, type_id=kind)

    def test_v3_rerecord_uses_final_fix_and_keeps_following_segments_intact(self):
        route = self.route()
        x, z = route.origin
        start, old_end, new_end = route.origin, (x + 20, z), (x + 21, z)
        route = self.store.save_segment(route, 0, (RoutePose(start, False), RoutePose(old_end, False)))
        following = (RoutePose(old_end, False), RoutePose((x + 20, z + 12), False))
        route = self.store.save_segment(route, 1, following)
        control = RecordingControl()

        def recording(**kwargs):
            yield None
            yield None
            control.save.set()
            yield None

        self.host.loop = recording
        self.host._riding = Mock(return_value=False)
        self.host._recording_frame = Mock(return_value="moving")
        with (
            patch("src.route.navigation.capture_manual_frame", side_effect=["start", "save"]),
            patch("src.route.navigation.MinimapLocator") as locator,
            patch("src.route.navigation.win32api.GetAsyncKeyState", return_value=0),
        ):
            locator.return_value.locate.side_effect = [start, (x + 20.88, z), new_end]
            self.host.edit_segment(route, 0, control, Mock(), self.store)
        self.assertEqual([c.args[0] for c in self.host._riding.call_args_list], ["start", "moving", "save"])
        loaded = self.store.load(route.directory.name)
        self.assertEqual(json.loads((loaded.directory / "route.json").read_bytes())["version"], 3)
        self.assertFalse(loaded.meta_file.exists())
        self.assertEqual(loaded.start(1), new_end)
        self.assertEqual(loaded.segment(0), (RoutePose(start, False), RoutePose(new_end, False)))
        self.assertEqual(loaded.segment(1), following)
        with self.assertRaises(ValueError):
            self.store.save_segment(loaded, 0, (RoutePose(start, False), RoutePose((x + 100, z), False)))
        self.assertEqual(self.store.load(loaded.directory.name).start(1), new_end)
        self.assertEqual(loaded.segment(1), following)

    def test_preview_retries_dropped_movement_and_releases_forward_on_arrival_or_stall(self):
        route = self.route()
        x, z = route.origin
        end = (x, z + 2.8)
        route = self.store.save_segment(route, 0, (RoutePose(route.origin, False), RoutePose(end, False)))
        for blocked in (False, True):
            with (
                self.subTest(blocked=blocked),
                patch("src.route.navigation.capture_manual_frame", return_value="preview"),
                patch("src.route.navigation.MinimapLocator") as locator,
                patch("src.route.navigation.minimap_heading", return_value=0),
            ):
                device = self.executor.interaction = Mock(spec=BaseInteraction)
                held = set()

                def press(key, **kwargs):
                    if device.send_key_down.call_count <= 2:
                        return False
                    held.add(key)
                    return True

                device.send_key_down.side_effect = press
                device.send_key_up.side_effect = held.remove
                locator.return_value.area.projection.rotation_deg = 0
                locator.return_value.position = route.origin
                locator.return_value.locate.side_effect = lambda frame, **kw: frame
                now = 0.0
                here = route.origin

                def capture():
                    nonlocal now, here
                    now += 0.25
                    if "w" in held and not blocked:
                        here = end
                    return here

                self.host.active_time = lambda: now
                self.host.next_frame = Mock(side_effect=capture)
                if blocked:
                    with self.assertRaises(RoutePathBlocked):
                        self.host.preview_segment(route, 0)
                    self.assertGreater(now, 6)
                else:
                    self.host.preview_segment(route, 0)
                    self.assertEqual(device.send_key_down.call_count, 3)
                    self.assertGreaterEqual(now, 1.75)
                self.assertEqual(here, route.origin if blocked else end)
                self.assertFalse(held)
                device.send_key_up.assert_called_with("w")
                self.assertIsNone(self.host.scheduler)

    def test_teleport_retargets_until_loading_then_requires_a_stable_arrival(self):
        task = self.host
        task.open_region_map = Mock()
        task._select_waypoint = Mock(return_value="selected")
        task._map_hud = lambda frame: frame == "hud"
        task.is_loading_screen = lambda frame=None: frame == "loading"
        spawn = self.point.spawn_xz
        assert spawn is not None
        position = Mock(area_id=self.area.id, x=spawn[0], z=spawn[1])
        task.get_player_position = Mock(return_value=position)
        buttons = [Box(x, 984, 58, 33) for x in (1600, 1610, 1620)]
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                now = 0.0
                frames = iter(
                    [
                        (1, "panel"),
                        (2.5, "panel"),
                        (3, "loading"),
                        (4, "panel"),
                        (5, "hud"),
                        (5.3, None),
                        (6.2, "hud"),
                        (66, None) if timeout else (7.3, "hud"),
                    ]
                )

                def capture():
                    nonlocal now
                    now, frame = next(frames)
                    return frame

                task.active_time = lambda: now
                self.executor.next_frame.side_effect = capture
                task._travel_button = Mock(side_effect=buttons)
                task.click = Mock()
                task.get_player_position.reset_mock()
                if timeout:
                    with self.assertRaises(MapArrivalTimeout):
                        task.teleport_to(self.area.id, self.point.id)
                    task.get_player_position.assert_not_called()
                else:
                    self.assertIs(task.teleport_to(self.area.id, self.point.id), position)
                    self.assertEqual(now, 7.3)
                    task.get_player_position.assert_called_once_with(arriving_at=self.point)
                self.assertEqual(task.click.call_args_list, [call(button) for button in buttons])

    def test_shiny_protection_requires_consecutive_fresh_frames_before_stopping_the_route(self):
        route = self.route("shiny")
        x, z = route.origin
        route = self.store.save_segment(route, 0, (RoutePose(route.origin, False), RoutePose((x + 18, z), False)))
        frame = cv2.imread(str(FIXTURES / "shiny_field.jpg"))
        assert frame is not None
        original = frame.copy()
        self.host.single_route_key = route.directory.name
        self.executor.current_task = self.host
        self.host.loop = Mock(return_value=range(12))
        self.host.replay_segment = Mock()
        self.host.log_info = Mock()

        def teleport(*_):
            for stamp, image in (
                (1.0, frame),
                (1.0, frame.copy()),
                (1.1, np.zeros_like(frame)),
                (1.2, frame),
                (1.3, frame.copy()),
            ):
                self.executor.method.frame_timestamp = stamp
                self.executor.next_frame.return_value = image
                self.host.next_frame()
                self.executor.pause.assert_not_called()

        self.host.teleport_to = Mock(side_effect=teleport)
        with self.assertRaises(ShinyAlert) as raised:
            self.host.run()
        self.assertEqual(self.executor.next_frame.call_count, 5)
        self.executor.pause.assert_called_once()
        self.host.replay_segment.assert_not_called()
        self.assertTrue(shiny_guard.stopped(""))
        self.assertTrue(self.host.log_info.call_args.kwargs["notify"])
        annotated = self.host.log_info.call_args.kwargs["images"]
        saved = raised.exception.saved_path
        assert saved is not None
        self.assertEqual(list(HISTORY.iterdir()), [saved])
        np.testing.assert_array_equal(cv2.imdecode(np.frombuffer(saved.read_bytes(), np.uint8), 1), annotated)
        masked = config["screenshot_processor"](frame.copy())
        self.assertFalse(np.array_equal(annotated, masked))
        np.testing.assert_array_equal(restore_shiny_badges(annotated, special_kibo_badges(frame)), masked)
        np.testing.assert_array_equal(frame, original)
