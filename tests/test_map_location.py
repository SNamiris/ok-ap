"""Map recognition from shipped gameplay crops, including ambiguous player markers."""

import math
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np

from src.core.base_mixin.map_mixin import PAN_STARTS, MapMixin, MapUnavailableError
from src.core.base_mixin.runtime_mixin import FocusRecoveryFailed
from src.data.game_map import map_catalog
from src.image.map_location import locate_map_view, locate_player
from src.interaction.game_interaction import GameInteraction
from src.interaction.key import InputReleaseError
from src.interaction.mouse import InputFocusError

FIXTURES = Path(__file__).parent / "fixtures" / "map"


def map_frame(name):
    # Only the central crop of each live observation is shipped. The missing 81% is occluded.
    crop = cv2.imread(str(FIXTURES / f"{name}.webp"))
    frame = np.zeros((1080, 1920, 3), np.uint8)
    frame[298:782, 548:1372] = crop
    return frame


class TestMapLocation(unittest.TestCase):
    def test_known_spawns_require_an_unambiguous_player_marker(self):
        for name, area_id, point_id, heading in (
            ("valley", 100000, 1000001, 108),
            ("village", 200000, 2000001, 106),  # Clamped map, marker is 111 screen pixels off centre.
            ("ranch", 701001, 70103, 225),
        ):
            with self.subTest(map=name):
                position = locate_player(map_frame(name), recentered=True)
                if position is None:
                    self.fail(f"Could not identify the player on {name}")
                self.assertEqual(position.area_id, area_id)
                expected = map_catalog()[area_id].waypoint(point_id)
                assert expected.spawn_xz is not None
                self.assertLess(math.dist((position.x, position.z), expected.spawn_xz), 0.25)
                self.assertAlmostEqual(position.heading_deg, heading, delta=3)

        frame = map_frame("village")
        original = frame[514:566, 1045:1097].copy()
        frame[514:566, 1045:1097] = 0
        view = locate_map_view(frame)
        assert view is not None
        self.assertEqual(view.area.id, 200000)
        self.assertIsNone(locate_player(frame, view))
        frame[414:466, 845:897] = original
        frame[514:566, 934:986] = original
        self.assertIsNone(locate_player(frame, view))
        self.assertIsNone(locate_player(frame, view, recentered=True))


class TestMapFocus(unittest.TestCase):
    def setUp(self):
        self.task = Mock(is_loading_screen=lambda frame: frame is self.loading)
        self.task.executor.interaction = Mock(spec=GameInteraction)
        self.task.hwnd = SimpleNamespace(hwnd=42)
        self.task.active_time.return_value = 0
        self.loading = object()
        self.lost = InputFocusError("lost", hwnd=42)
        self.point = SimpleNamespace(id=1, pixel=(0, 0))
        self.locate = self.enterContext(patch("src.core.base_mixin.map_mixin.locate_map_view"))

    @staticmethod
    def view(x, y):
        return SimpleNamespace(shape=(1080, 1920, 3), map_to_screen=lambda *_: (x, y), scale=1)

    def test_partial_drag_releases_before_recovery_then_reprojects_on_another_fresh_frame(self):
        events = []
        self.task._pan_map = MapMixin._pan_map.__get__(self.task)
        outside = self.view(2200, 540)
        target = self.view(1000, 540)
        unknown = object()
        self.locate.side_effect = lambda frame, area: None if frame is unknown else frame

        def recover(error, recognize, *, time_out):
            self.assertIs(error, self.lost)
            self.assertFalse(recognize(unknown))
            self.assertTrue(recognize(outside))
            events.append("verified")

        self.task.recover_input_focus.side_effect = recover
        self.enterContext(patch("src.core.base_mixin.map_mixin.require_foreground"))
        self.enterContext(
            patch("src.core.base_mixin.map_mixin.click_down", side_effect=lambda *_: events.append("down"))
        )
        self.enterContext(patch("src.core.base_mixin.map_mixin.click_up", side_effect=lambda *_: events.append("up")))
        drag = self.enterContext(patch("src.core.base_mixin.map_mixin.smooth_drag"))
        for current in (target, self.view(970, 1080)):
            with self.subTest(visible=current is target):
                events.clear()
                drag.reset_mock()
                drag.side_effect = [self.lost, None]
                self.task.loop.return_value = [outside, None, self.loading, unknown, current, target]
                self.assertEqual(MapMixin._reveal_waypoint(self.task, object(), self.point), (1000, 540))
                self.assertEqual(events[:3], ["down", "up", "verified"])
                if current is target:
                    self.assertEqual(drag.call_count, 1)
                else:
                    self.assertEqual(events[3:], ["down", "up"])
                    _, (x, y), end = drag.call_args.args
                    self.assertEqual(end, (x - 10, y - 324))

    def test_failed_drag_release_cannot_start_recovery(self):
        self.task._pan_map = MapMixin._pan_map.__get__(self.task)
        self.task.loop.return_value = [self.view(2000, 540)]
        self.locate.side_effect = lambda frame, area: frame
        with (
            patch("src.core.base_mixin.map_mixin.require_foreground"),
            patch("src.core.base_mixin.map_mixin.click_down"),
            patch("src.core.base_mixin.map_mixin.smooth_drag", side_effect=self.lost),
            patch("src.core.base_mixin.map_mixin.click_up", side_effect=[False, OSError("release")]),
        ):
            for _ in range(2):
                with self.assertRaises(InputReleaseError):
                    MapMixin._reveal_waypoint(self.task, object(), self.point)
        self.task.recover_input_focus.assert_not_called()

    def test_position_forgets_pan_origin_and_requires_two_consistent_observations(self):
        frame = np.zeros((36, 64, 3), np.uint8)
        pose = SimpleNamespace(area_id=100000, x=2, z=3, heading_deg=359)
        self.task.loop.return_value = [frame] * 4 + [self.loading, frame, frame]
        self.task.active_time.side_effect = [0, 4, 8, 9, 10]
        self.task._pan_map.side_effect = [None, self.lost, None]
        with (
            patch("src.core.base_mixin.map_mixin.player_arrow", return_value=None),
            patch("src.core.base_mixin.map_mixin.locate_player", side_effect=[None] * 3 + [pose] * 3) as read,
        ):
            self.assertIs(MapMixin._read_map_position(self.task), pose)
        self.assertEqual(
            [c.kwargs["origin"] for c in self.task._pan_map.call_args_list], [*PAN_STARTS[:2], PAN_STARTS[0]]
        )
        self.assertEqual([c.kwargs["recentered"] for c in read.call_args_list], [True] + [False] * 5)
        self.assertEqual(self.task.recover_input_focus.call_args.kwargs["time_out"], 3)

    def test_zoom_interruption_restarts_pan_from_new_map_and_keeps_idle_limit(self):
        self.task.loop.return_value = [self.view(2000, 540)] * 6
        self.locate.side_effect = lambda frame, area: frame
        self.task.active_time.side_effect = [0, 0, 2, 4, 6, 6, 8, 18]
        self.task.click_relative.side_effect = self.lost
        with self.assertRaisesRegex(MapUnavailableError, "no progress"):
            MapMixin._reveal_waypoint(self.task, object(), self.point)
        self.assertEqual([c.kwargs["origin"] for c in self.task._pan_map.call_args_list], [*PAN_STARTS, PAN_STARTS[0]])
        self.task.click_relative.assert_called_once()
        self.task.recover_input_focus.assert_called_once()

    def test_repeated_focus_loss_is_bounded_and_device_replacement_stops_recovery(self):
        self.task.loop.return_value = [self.view(2000, 540)] * 4
        self.locate.side_effect = lambda frame, area: frame
        self.task._pan_map.side_effect = self.lost
        with self.assertRaises(InputFocusError):
            MapMixin._reveal_waypoint(self.task, object(), self.point)
        self.assertEqual(self.task.recover_input_focus.call_count, 2)

        def replace_device(*args, **kwargs):
            self.task.executor.interaction = Mock(spec=GameInteraction)
            raise self.lost

        self.task._pan_map.side_effect = replace_device
        with self.assertRaises(FocusRecoveryFailed):
            MapMixin._reveal_waypoint(self.task, object(), self.point)
        self.assertEqual(self.task.recover_input_focus.call_count, 2)
