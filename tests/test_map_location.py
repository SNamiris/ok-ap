import math
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch, sentinel

import cv2
import numpy as np
from ok import Box

from src.core.base_mixin.map_mixin import (
    MapLocalizationError,
    MapLockedError,
    MapMixin,
    MapUnavailableError,
    WaypointLockedError,
    _named_box,
)
from src.data.game_map import map_catalog
from src.data.lang import LangAccessor
from src.image.map_location import MapView, locate_map_view, locate_player, player_arrow

FIXTURES = Path(__file__).parent / "fixtures" / "map"


def map_frame(name):
    # Only the central crop of each live observation is shipped. The missing 81% is occluded.
    crop = cv2.imread(str(FIXTURES / f"{name}.webp"))
    frame = np.zeros((1080, 1920, 3), np.uint8)
    frame[298:782, 548:1372] = crop
    return frame


class TestMapLocation(unittest.TestCase):
    def test_offscreen_arrow_recenters_before_measuring_terrain(self):
        centered = map_frame("valley")
        edge = np.zeros_like(centered)
        edge[50:150, 701:801] = cv2.imread(str(FIXTURES / "offscreen_player.png"))
        button = player_arrow(edge, offscreen=True)
        self.assertIsNotNone(button)
        assert button is not None
        view = locate_map_view(centered)
        self.assertIsNone(locate_player(edge, view))
        task = Mock()
        task.loop.return_value = [edge, centered, centered]
        with patch("src.core.base_mixin.map_mixin.locate_map_view", return_value=view):
            position = MapMixin._read_map_position(task)
        task.click_relative.assert_called_once_with(button[0] / 1920, button[1] / 1080, after_sleep=0.45)
        expected = map_catalog()[100000].waypoint(1000001).spawn_xz
        assert expected is not None
        self.assertLess(math.dist((position.x, position.z), expected), 0.25)

    def test_known_spawns_on_three_maps(self):
        for name, area_id, point_id, heading in (
            ("valley", 100000, 1000001, 108),
            ("village", 200000, 2000001, 106),  # Clamped map, marker is 111 screen pixels off centre.
            ("ranch", 701001, 70103, 225),
        ):
            with self.subTest(map=name):
                position = locate_player(map_frame(name), recentered=True)
                self.assertIsNotNone(position)
                assert position is not None
                self.assertEqual(position.area_id, area_id)
                expected = map_catalog()[area_id].waypoint(point_id)
                assert expected.spawn_xz is not None
                self.assertLess(math.dist((position.x, position.z), expected.spawn_xz), 0.25)
                self.assertAlmostEqual(position.heading_deg, heading, delta=3)

    def test_viewport_translation_and_resolution(self):
        frame = map_frame("village")
        shifted = cv2.warpAffine(frame, np.asarray([[1, 0, -244], [0, 1, 97]], dtype=np.float32), (1920, 1080))
        large = cv2.resize(shifted, (2560, 1440))
        pos = locate_player(large)
        point = map_catalog()[200000].waypoint(2000001)
        self.assertIsNotNone(pos)
        assert pos is not None and point.spawn_xz is not None
        self.assertLess(math.dist((pos.x, pos.z), point.spawn_xz), 0.30)
        self.assertAlmostEqual(pos.heading_deg, 106, delta=4)

    def test_missing_or_duplicate_marker_never_becomes_view_center(self):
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

    def test_no_terrain_or_wrong_region(self):
        self.assertIsNone(locate_map_view(np.zeros((1080, 1920, 3), np.uint8)))
        self.assertIsNone(locate_map_view(map_frame("ranch"), map_catalog()[100000]))


class TestMapDecisions(unittest.TestCase):
    def test_enter_home_scene_confirms_entry_or_dismisses_leave_prompt(self):
        for prompt in ("enter_home", "leave_home"):
            with self.subTest(prompt=prompt):
                task = Mock()
                task.loop.return_value = [None, sentinel.frame]
                task._map_text.side_effect = lambda frame, key, region: key == prompt
                task.ocr.return_value = [sentinel.confirm]

                MapMixin._enter_home_scene(task)

                task._return_map_hud.assert_called_once_with()
                task._open_player_map.assert_not_called()
                if prompt == "enter_home":
                    task._wait_arrival_hud.assert_called_once_with(in_home=None)
                    task.send_key.assert_called_once_with("h", down_time=0.09)
                    task.click.assert_called_once_with(sentinel.confirm, after_sleep=0.5)
                else:
                    task._wait_arrival_hud.assert_called_once_with()
                    self.assertEqual(
                        task.send_key.call_args_list,
                        [call("h", down_time=0.09), call("esc", down_time=0.08, after_sleep=0.45)],
                    )
                    task.click.assert_not_called()

    def test_reset_home_spawn_waits_for_world_before_entering_again(self):
        task = Mock()
        task.loop.side_effect = [[sentinel.leave], [sentinel.enter]]
        task._map_text.side_effect = lambda frame, key, region: (
            (frame, key) in {(sentinel.leave, "leave_home"), (sentinel.enter, "enter_home")}
        )
        task.ocr.side_effect = [[sentinel.leave_confirm], [sentinel.enter_confirm]]

        MapMixin._enter_home_scene(task, reset_spawn=True)

        actions = [action for action in task.mock_calls if action[0] in {"send_key", "click", "_wait_arrival_hud"}]
        self.assertEqual(
            actions,
            [
                call.send_key("h", down_time=0.09),
                call.click(sentinel.leave_confirm, after_sleep=0.5),
                call._wait_arrival_hud(in_home=False),
                call.send_key("h", down_time=0.09),
                call.click(sentinel.enter_confirm, after_sleep=0.5),
                call._wait_arrival_hud(in_home=True),
            ],
        )

    def test_reset_home_spawn_does_not_press_h_again_if_world_never_arrives(self):
        task = Mock()
        task.loop.return_value = [sentinel.leave]
        task._map_text.side_effect = lambda frame, key, region: key == "leave_home"
        task.ocr.return_value = [sentinel.confirm]
        task._wait_arrival_hud.side_effect = MapUnavailableError("world HUD unavailable")

        with self.assertRaises(MapUnavailableError):
            MapMixin._enter_home_scene(task, reset_spawn=True)

        task.send_key.assert_called_once_with("h", down_time=0.09)
        task.click.assert_called_once_with(sentinel.confirm, after_sleep=0.5)
        task._wait_arrival_hud.assert_called_once_with(in_home=False)

    def test_reset_home_spawn_rejects_a_second_leave_dialog(self):
        task = Mock()
        task.loop.side_effect = [[sentinel.leave], [sentinel.leave_again]]
        task._map_text.side_effect = lambda frame, key, region: key == "leave_home"
        task.ocr.return_value = [sentinel.confirm]

        with self.assertRaises(MapUnavailableError):
            MapMixin._enter_home_scene(task, reset_spawn=True)

        self.assertEqual(
            task.send_key.call_args_list,
            [call("h", down_time=0.09), call("h", down_time=0.09), call("esc", down_time=0.08, after_sleep=0.45)],
        )
        task.click.assert_called_once_with(sentinel.confirm, after_sleep=0.5)

    def test_wait_for_world_hud_discards_home_and_loading_frames(self):
        task = Mock(_HOME_HUD_HINT=MapMixin._HOME_HUD_HINT)
        task.loop.return_value = [sentinel.home, sentinel.world, sentinel.loading, sentinel.world, sentinel.world]
        task._map_hud.return_value = True
        task.is_loading_screen.side_effect = lambda frame: frame is sentinel.loading
        task._map_text.side_effect = lambda frame, key, region: frame is sentinel.home
        task.active_time.side_effect = [0.0, 2.0, 3.1]

        MapMixin._wait_arrival_hud(task, in_home=False)

        self.assertEqual(task.active_time.call_count, 3)
        self.assertEqual(task._map_text.call_count, 4)

    def test_capture_timeout_breaks_consecutive_position_observations(self):
        task = Mock()
        frame = np.zeros((36, 64, 3), np.uint8)
        task.loop.return_value = [frame, None, frame, frame]
        pose = SimpleNamespace(area_id=100000, x=2, z=3, heading_deg=359)
        with (
            patch("src.core.base_mixin.map_mixin.locate_map_view", return_value=True) as locate,
            patch("src.core.base_mixin.map_mixin.locate_player", return_value=pose),
        ):
            self.assertIs(MapMixin._read_map_position(task), pose)
        self.assertEqual(locate.call_count, 3)
        self.assertTrue(all(call.args[0] is frame for call in locate.call_args_list))

    @patch("src.core.base_mixin.map_mixin.locate_map_view")
    def test_blocked_pan_changes_origin_before_zoom_and_resets_after_motion(self, locate):
        task = Mock()
        frame = SimpleNamespace(shape=(1080, 1920, 3))
        task.loop.return_value = [None] + [frame] * 5
        area = map_catalog()[100000]
        point = area.waypoint(1000004)
        px, py = point.pixel
        # The first drag lands on an icon. A missing observation and subpixel jitter are not motion.
        locate.side_effect = [
            MapView(area, 1, px - 3286, py - 602, 50, 0.1),
            None,
            MapView(area, 1, px - 3285.8, py - 602, 50, 0.1),
            MapView(area, 1, px - 2300, py - 560, 50, 0.1),
            MapView(area, 1, px - 1300, py - 540, 50, 0.1),
        ]
        self.assertEqual(MapMixin._reveal_waypoint(task, area, point), (1300, 540))
        first, retry, moved = task._pan_map.call_args_list
        self.assertNotEqual(first.kwargs["origin"], retry.kwargs["origin"])
        self.assertEqual(first.args, retry.args)
        self.assertEqual(moved.kwargs["origin"], first.kwargs["origin"])
        task.click_relative.assert_not_called()

    @patch("src.core.base_mixin.map_mixin.locate_map_view")
    def test_clamped_map_tries_distinct_origins_then_checks_zoom(self, locate):
        area = map_catalog()[100000]
        point = area.waypoint(1000004)
        px, py = point.pixel
        blocked = MapView(area, 1, px - 1620, py - 540, 50, 0.1)
        visible = MapView(area, 1.03, px - 1600 * 1.03, py - 540 * 1.03, 50, 0.1)
        for zoom_works in (True, False):
            with self.subTest(zoom_works=zoom_works):
                task = Mock()
                task.loop.return_value = [SimpleNamespace(shape=(1080, 1920, 3))] * 20
                locate.side_effect = [blocked] * 4 + [visible if zoom_works else blocked]
                if zoom_works:
                    self.assertEqual(MapMixin._reveal_waypoint(task, area, point), (1600, 540))
                else:
                    with self.assertRaises(MapUnavailableError):
                        MapMixin._reveal_waypoint(task, area, point)
                origins = [call.kwargs["origin"] for call in task._pan_map.call_args_list]
                self.assertEqual(len(set(origins)), 3)
                task.click_relative.assert_called_once_with(0.393, 0.933, after_sleep=0.45)

    def test_position_retries_blocked_pan_even_without_terrain_registration(self):
        task = Mock()
        frame = np.zeros((36, 64, 3), np.uint8)
        task.loop.return_value = [frame] * 4
        task.active_time.side_effect = [0, 4, 8]
        task._map_text.return_value = [object()]
        pos = SimpleNamespace(area_id=100000, x=2, z=3, heading_deg=359)
        with (
            patch("src.core.base_mixin.map_mixin.locate_map_view", side_effect=[None, None, True, True]),
            patch("src.core.base_mixin.map_mixin.locate_player", return_value=pos),
        ):
            self.assertIs(MapMixin._read_map_position(task), pos)
        first, retry = task._pan_map.call_args_list
        self.assertNotEqual(first.kwargs["origin"], retry.kwargs["origin"])
        task.click_relative.assert_not_called()

    def test_remeasure_after_occlusion_needs_two_consistent_frames(self):
        task = Mock()
        frame = np.zeros((36, 64, 3), np.uint8)
        shifted = frame.copy()
        shifted[5:20, 10:35] = 255
        task.loop.return_value = iter([frame] + [shifted] * 4)
        task.active_time.side_effect = [0, 4, 8]
        task._map_text.return_value = [object()]
        pos = SimpleNamespace(area_id=100000, x=2, z=3, heading_deg=359)
        stale = SimpleNamespace(area_id=100000, x=20, z=30, heading_deg=4)
        with (
            patch("src.core.base_mixin.map_mixin.locate_map_view", side_effect=[None, None, True, True, True]),
            patch("src.core.base_mixin.map_mixin.locate_player", side_effect=[stale, pos, pos]) as read,
        ):
            self.assertIs(MapMixin._read_map_position(task), pos)
        task._pan_map.assert_called_once()
        task.click_relative.assert_called_once()
        self.assertEqual(read.call_count, 3)

    @patch("src.core.base_mixin.map_mixin.locate_map_view")
    def test_only_explicit_region_lock_is_classified_as_locked(self, locate):
        area = map_catalog()[101000]
        task = Mock()
        task.loop.side_effect = lambda **kwargs: iter([object()])
        lock = Box(700, 500, 80, 24, name="未解锁")
        task._map_text.return_value = [lock]
        locate.return_value = None
        with self.assertRaises(MapLockedError):
            MapMixin._await_view(task, area, switching=True)
        with self.assertRaises(MapLocalizationError):
            MapMixin._await_view(task, area, switching=True, prior_locks=[lock])
        task._map_text.return_value = []
        with self.assertRaises(MapLocalizationError):
            MapMixin._await_view(task, area, switching=True)
        locate.return_value = object()
        task._map_text.return_value = [lock]
        self.assertIs(MapMixin._await_view(task, area, switching=True), locate.return_value)

    def test_confirm_identity_before_travel_or_lock(self):
        point = map_catalog()[101000].waypoint(1010007)
        task = Mock()
        task._map_names.side_effect = lambda kind, entry: [entry.name]
        task._reveal_waypoint.return_value = (400, 400)
        task.loop.side_effect = lambda **kwargs: iter([object(), object()])
        task.ocr.return_value = [Mock()]
        task.ocr.return_value[0].name = point.name
        task._map_text.side_effect = lambda frame, key, region: [object()] if key == "track" else []
        with self.assertRaises(WaypointLockedError):
            MapMixin._select_waypoint(task, map_catalog()[101000], point)
        self.assertEqual(task.click.call_count, 1)
        task.ocr.return_value[0].name = "丰饶谷地·简易节点"
        with self.assertRaises(MapUnavailableError) as exc:
            MapMixin._select_waypoint(task, map_catalog()[101000], point)
        self.assertNotIsInstance(exc.exception, WaypointLockedError)

    def test_waypoint_titles_accept_traditional_and_mixed_ocr(self):
        area = map_catalog()[100000]
        for point_id, text in (
            (1000004, "緣岩山地·星脈節點"),
            (1000013, "沐風小徑·簡易節點"),
            (1000013, "沐风小徑・简易節點"),
        ):
            with self.subTest(text=text):
                point = area.waypoint(point_id)
                title = Box(0, 0, 200, 24, name=text)
                others = [p.name for p in area.waypoints if p.id != point_id]
                self.assertIs(_named_box([title], [point.name], others), title)

    def test_overlapping_rows_require_unique_target(self):
        labels = [Mock(), Mock()]
        labels[0].name, labels[1].name = "追踪目标", "缤纷巡游团·简易节点"
        self.assertIs(_named_box(labels, [labels[1].name]), labels[1])
        self.assertIsNone(_named_box([labels[1], labels[1]], [labels[1].name]))
        labels[0].name = "繽紛巡遊團·簡易節點"
        self.assertIsNone(_named_box(labels, [labels[1].name]))
        labels[0].name, labels[1].name = "委托·夏露露村", "夏露露村"
        self.assertIsNone(_named_box([labels[0]], ["夏露露村"], ["委托·夏露露村"]))
        self.assertIs(_named_box(labels, ["夏露露村"], ["委托·夏露露村"]), labels[1])

    def test_disabled_travel_label_does_not_trigger_travel(self):
        area = map_catalog()[101000]
        point = area.waypoint(1010007)
        task = Mock()
        task._map_names.side_effect = lambda kind, entry: [entry.name]
        task._reveal_waypoint.return_value = (400, 400)
        frame = np.zeros((1080, 1920, 3), np.uint8)
        task.loop.side_effect = lambda **kwargs: iter([frame, frame])
        task.ocr.return_value = [Box(1500, 60, 200, 24, name=point.name)]
        travel = Box(1600, 1000, 55, 22, name="传送")
        task._map_text.side_effect = lambda frame, key, region: [travel] if key == "travel" else []
        task.find_button.return_value = None
        with self.assertRaises(MapUnavailableError) as exc:
            MapMixin._select_waypoint(task, area, point)
        self.assertNotIsInstance(exc.exception, WaypointLockedError)
        self.assertGreater(task.find_button.call_count, 0)
        self.assertTrue(all(call.args == (400, 400) for call in task.click.call_args_list))

    def test_travel_requires_both_destination_scene_and_spawn(self):
        point = map_catalog()[100000].waypoint(1000100)  # Village entrance on the valley map.
        assert point.spawn_xz is not None
        for observed_area, dx in [(100000, 0), (200000, 5), (200000, 0)]:
            with self.subTest(observed_area=observed_area, displacement=dx):
                task = Mock()
                pos = SimpleNamespace(area_id=observed_area, x=point.spawn_xz[0] + dx, z=point.spawn_xz[1])
                task.get_player_position.return_value = pos
                if observed_area == 200000 and dx == 0:
                    self.assertIs(MapMixin.teleport_to(task, 100000, point.id), pos)
                else:
                    with self.assertRaises(MapUnavailableError):
                        MapMixin.teleport_to(task, 100000, point.id)
                    task._return_map_hud.assert_called_once()

    def test_region_lock_text_excludes_positive_unlock_messages(self):
        matches = LangAccessor().map_ui.matchers_for_all_locales("locked")
        for message in (
            "地图未解锁",
            "Map locked",
            "Not yet unlocked",
            "未解放",
            "解放されていません",
            "Zona bloqueada",
        ):
            self.assertTrue(
                any(pattern in message if isinstance(pattern, str) else pattern.search(message) for pattern in matches),
                message,
            )
        for message in ("地图已解锁", "Map unlocked", "解放されています", "Desbloqueado"):
            self.assertFalse(
                any(pattern in message if isinstance(pattern, str) else pattern.search(message) for pattern in matches),
                message,
            )
