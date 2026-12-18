import unittest
from itertools import chain
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
from ok import TaskDisabledException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.core.base_mixin.map_mixin import MapLocalizationError, MapUnavailableError
from src.data.feature_list import FeatureList as F
from src.data.game_map import map_catalog
from src.route import map_difficulty as difficulty
from src.route.queue_adapter import execute_difficulty, execute_route, route_plan
from src.route.store import DIFFICULTIES
from src.super_queue.model import Member
from src.tasks.onetime.run_route_task import RunRouteTask
from src.tasks.queue_members import InvalidMember

SOURCE = Path(__file__).resolve().parents[1] / "ok_templates"
VALLEY = map_catalog()[100000]
CITY = map_catalog()[101000]


def make_task():
    task = RunRouteTask(Mock(), SimpleNamespace(tr=str))
    task.config = task.default_config.copy()
    task.log_error = Mock()
    task.click = Mock()
    task.send_key = Mock()
    task.sleep = Mock()
    return task


class TestDifficultyImages(unittest.TestCase):
    def test_real_frames_and_scaled_controls(self):
        task = make_task()
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 accepts None for split templates.
        task.executor.feature_set = FeatureSet(False, None, **config["template_matching"])
        for width in (3840, 2560, 1920, 1280):
            height = width * 9 // 16
            task.executor.method.width = width
            task.executor.method.height = height
            for level in range(8):
                with self.subTest(width=width, level=level):
                    file = f"map_difficulty_{level}.png" if level else "2.png"
                    image = cv2.imread(str(SOURCE / file))
                    assert image is not None, file
                    frame = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
                    entry = difficulty._find(task, frame, F.map_difficulty_entry)
                    panel = difficulty._panel(task, frame)
                    if not level:
                        self.assertIsNotNone(entry)
                        self.assertIsNone(panel)
                        continue
                    self.assertIsNone(entry)
                    self.assertIsNotNone(panel)
                    expected = F.map_difficulty_current if level == 1 else F.map_difficulty_enable
                    self.assertEqual(panel[:2], (level, F.map_difficulty_locked if level >= 4 else expected))
                    left = difficulty._find(task, frame, F.map_difficulty_previous)
                    right = difficulty._find(task, frame, F.map_difficulty_next)
                    self.assertEqual(bool(left), level > 1)
                    self.assertEqual(bool(right), level < 7)


class TestDifficultySelection(unittest.TestCase):
    def setUp(self):
        self.task = make_task()
        self.task._map_hud = Mock(return_value=False)
        self.task._map_text = Mock(return_value=[])
        self.task.find_one = self.find

    @staticmethod
    def find(feature, *, frame, **kwargs):
        for name in feature if isinstance(feature, list) else [feature]:
            if name in frame:
                return SimpleNamespace(name=name)
        return None

    def frames(self, *states):
        def features(value):
            if value == "map":
                return [F.map_difficulty_entry]
            if value == "unknown":
                return []
            level, status = value
            return [difficulty._TITLES[level - 1], status, F.map_difficulty_previous, F.map_difficulty_next]

        frames = iter(chain.from_iterable([features(value)] * 2 for value in states))
        self.task.loop = lambda **kwargs: frames if kwargs.get("yield_frame", True) else iter([None])

    def clicks(self):
        return [c.args[0].name for c in self.task.click.call_args_list]

    def test_unchanged_level_exits_without_enabling(self):
        self.frames("map", (2, F.map_difficulty_current), "map")
        difficulty.ensure_difficulty(self.task, CITY, 2)
        self.assertEqual(self.clicks(), [F.map_difficulty_entry])
        self.task.send_key.assert_called_once_with("esc", after_sleep=0.4)

    def test_stale_frames_do_not_advance_and_newly_available_high_level_works(self):
        self.frames(
            "map",
            (5, F.map_difficulty_current),
            (5, F.map_difficulty_current),
            (6, F.map_difficulty_enable),
            (7, F.map_difficulty_enable),
            "map",
            (7, F.map_difficulty_current),
            "map",
        )
        difficulty.ensure_difficulty(self.task, CITY, 7)
        self.assertEqual(
            self.clicks(),
            [
                F.map_difficulty_entry,
                F.map_difficulty_next,
                F.map_difficulty_next,
                F.map_difficulty_enable,
                F.map_difficulty_entry,
            ],
        )

    def test_lower_level_with_confirmation_and_direct_verification(self):
        self.frames(
            "map",
            (2, F.map_difficulty_current),
            (1, F.map_difficulty_enable),
            "unknown",
            (1, F.map_difficulty_current),
            "map",
        )
        self.task._map_text.return_value = [True]
        self.task.ocr = Mock(return_value=[SimpleNamespace(name="confirm")])
        difficulty.ensure_difficulty(self.task, VALLEY, 1)
        self.assertEqual(
            self.clicks(), [F.map_difficulty_entry, F.map_difficulty_previous, F.map_difficulty_enable, "confirm"]
        )

    def test_locked_stops_immediately_even_in_recovery(self):
        self.frames("map", (3, F.map_difficulty_current), (4, F.map_difficulty_locked))
        self.task._wait_to_retry = Mock()
        with self.assertRaisesRegex(TaskDisabledException, "尚未解锁"):
            self.task._run_with_recovery(lambda: difficulty.ensure_difficulty(self.task, VALLEY, 4), can_defer=True)
        self.assertEqual(self.clicks(), [F.map_difficulty_entry, F.map_difficulty_next])
        self.task._wait_to_retry.assert_not_called()
        self.task.log_error.assert_called_once()

    def test_cleanup_rechecks_the_selector_after_a_missed_escape(self):
        self.task.is_loading_screen = Mock(return_value=False)
        self.task._return_map_hud = Mock()
        self.frames("unknown", (4, F.map_difficulty_locked), "map")
        difficulty.leave_difficulty(self.task)
        self.assertEqual(self.task.send_key.call_count, 2)
        self.task._return_map_hud.assert_called_once_with()

    def test_cleanup_never_escapes_an_unrecognized_page(self):
        self.task.is_loading_screen = Mock(return_value=False)
        self.frames("unknown")
        with self.assertRaises(MapUnavailableError):
            difficulty.leave_difficulty(self.task)
        self.task.send_key.assert_not_called()

    def test_no_success_from_enable_click_or_unrelated_dialog(self):
        self.frames("map", (2, F.map_difficulty_enable), "unknown")
        self.task.ocr = Mock()
        with self.assertRaisesRegex(TaskDisabledException, "无法确认"):
            difficulty.ensure_difficulty(self.task, VALLEY, 2)
        self.assertEqual(self.clicks(), [F.map_difficulty_entry, F.map_difficulty_enable])
        self.task.ocr.assert_not_called()
        self.task.log_error.assert_called_once()
        self.assertTrue(self.task.log_error.call_args.kwargs["screenshot"])

    def test_timeout_retries_three_times_and_does_not_click(self):
        self.task.loop = Mock(side_effect=lambda **kw: iter([[], []]))
        with self.assertRaises(TaskDisabledException):
            difficulty.ensure_difficulty(self.task, VALLEY, 2)
        self.assertEqual(self.task.loop.call_count, 4)
        self.task.click.assert_not_called()

    def test_capture_errors_are_bounded_and_stop_is_immediate(self):
        self.task.loop = Mock(side_effect=RuntimeError("capture lost"))
        with self.assertRaisesRegex(TaskDisabledException, "无法确认"):
            difficulty.ensure_difficulty(self.task, VALLEY, 2)
        self.assertEqual(self.task.loop.call_count, 4)
        self.task.loop = Mock(side_effect=TaskDisabledException("cancelled"))
        with self.assertRaisesRegex(TaskDisabledException, "cancelled"):
            difficulty.ensure_difficulty(self.task, VALLEY, 2)
        self.task.loop.assert_called_once()

    def test_missing_arrow_cannot_fall_through_to_enable(self):
        self.task.loop = Mock(side_effect=lambda **kw: iter([[F.map_difficulty_2, F.map_difficulty_enable]] * 2))
        with self.assertRaisesRegex(TaskDisabledException, "无法确认"):
            difficulty.ensure_difficulty(self.task, VALLEY, 3)
        self.task.click.assert_not_called()


class TestDifficultyLifetime(unittest.TestCase):
    def setUp(self):
        self.task = make_task()
        self.task.config.update({"新芽山谷难度": DIFFICULTIES[1], "弗利斯城邦难度": DIFFICULTIES[2]})
        self.task.open_region_map = Mock()
        self.task._select_waypoint = Mock()
        self.task._arrival_hud = Mock()
        self.task._open_player_map = Mock()
        self.task._return_map_hud = Mock()
        self.task.ensure_main = Mock()
        self.task.config["路线队列"] = ["a", "a"]
        self.store = Mock()
        self.store.load.return_value = SimpleNamespace(name="a", runnable=True)
        self.check = self.enterContext(patch("src.route.queue_adapter.ensure_difficulty"))

    @staticmethod
    def context(parent, member):
        return SimpleNamespace(
            member=member,
            queue=SimpleNamespace(members={parent.id: parent}),
            run=SimpleNamespace(member_id=parent.id),
            result=None,
        )

    def arrive(self, area, point_id):
        point = area.waypoint(point_id)
        target = next(a for a in map_catalog().values() if a.scene_id == point.target_scene_id)
        x, z = point.spawn_xz
        self.task._read_map_position = Mock(return_value=SimpleNamespace(area_id=target.id, x=x, z=z))
        self.task.teleport_to(area.id, point_id)
        self.task._arrival_hud.assert_called_with(
            first_frame=self.task._select_waypoint.return_value, area=area, point=point
        )

    def test_shared_across_retries_returns_cycles_and_reset_on_next_run(self):
        task = self.task
        task.config["循环运行"] = True

        def cycle(*args, **kwargs):
            self.arrive(VALLEY, 1000003)
            self.arrive(VALLEY, 1000003)
            self.arrive(VALLEY, 1000100)  # Arrives in the village.
            self.arrive(CITY, 1010002)
            self.arrive(VALLEY, 1000003)

        def run_group():
            group = route_plan(task.config).members[0]
            for member in group.children:
                ctx = self.context(group, member)
                if member.kind == "difficulty":
                    execute_difficulty(task, ctx)
                else:
                    execute_route(task, ctx, store=self.store)

        task.run_route = Mock(side_effect=cycle)
        expected = [call(task, VALLEY, 1, reopen=False), call(task, CITY, 2, reopen=False)]
        run_group()
        self.assertEqual(self.check.call_args_list, expected)
        self.assertEqual(task._open_player_map.call_count, 10)  # Arrival checks alone.
        task.reset_route_state()
        run_group()
        self.assertEqual(self.check.call_args_list, expected * 2)
        editor = Member("route", "editor")
        execute_route(task, self.context(editor, editor), store=self.store)
        task.config.update({"新芽山谷难度": "保持当前", "弗利斯城邦难度": "保持当前"})
        run_group()
        self.assertEqual(self.check.call_args_list, expected * 2)

    def test_interrupting_a_group_does_not_change_its_requested_difficulty(self):
        task = self.task
        a, b = Member("route", "a"), Member("route", "b")
        requested = Member("difficulty", str(VALLEY.id), options={"level": 3})
        group = Member("group", "valley", children=(requested, a, b))
        other = Member("difficulty", str(VALLEY.id), options={"level": 7})
        task.run_route = Mock(side_effect=lambda _: self.arrive(VALLEY, 1000003))
        task.get_player_position = Mock(wraps=task.get_player_position)
        execute_difficulty(task, self.context(group, requested))
        task.get_player_position.assert_not_called()
        execute_route(task, self.context(group, a), store=self.store)
        execute_difficulty(task, self.context(other, other))
        execute_route(task, self.context(group, b), store=self.store)
        self.assertEqual(
            self.check.call_args_list,
            [
                call(task, VALLEY, 3, reopen=False),
                call(task, VALLEY, 7, reopen=True),
                call(task, VALLEY, 3, reopen=False),
            ],
        )
        task.invalidate_difficulties()
        execute_route(task, self.context(group, b), store=self.store)
        self.assertEqual(self.check.call_count, 4)

    def test_standalone_setting_rejects_the_wrong_map_before_clicking(self):
        self.task.get_player_position = Mock(return_value=SimpleNamespace(area_id=CITY.id))
        setting = Member("difficulty", str(VALLEY.id), options={"level": 3})
        with self.assertRaises(InvalidMember):
            execute_difficulty(self.task, self.context(setting, setting))
        self.check.assert_not_called()

    def test_standalone_setting_is_reused_until_the_source_changes(self):
        self.task.get_player_position = Mock(return_value=SimpleNamespace(area_id=VALLEY.id))
        setting = Member("difficulty", str(VALLEY.id), options={"level": 3})
        for _ in range(2):
            execute_difficulty(self.task, self.context(setting, setting))
        self.check.assert_called_once_with(self.task, VALLEY, 3, reopen=True)
        self.task.executor.method = object()
        execute_difficulty(self.task, self.context(setting, setting))
        self.assertEqual(self.check.call_count, 2)

    def test_failed_cleanup_keeps_the_queue_stopped_and_preserves_user_cancel(self):
        self.task.mark_task_failure = Mock()
        self.task.get_player_position = Mock(return_value=SimpleNamespace(area_id=VALLEY.id))
        setting = Member("difficulty", str(VALLEY.id), options={"level": 3})
        self.check.side_effect = difficulty.DifficultyUnavailable("locked", VALLEY.id, 3)
        for error, expected in (
            (MapUnavailableError("unknown page"), "locked"),
            (TaskDisabledException("stop"), "stop"),
        ):
            with (
                self.subTest(error=error),
                patch("src.route.queue_adapter.leave_difficulty", side_effect=error),
                self.assertRaisesRegex(TaskDisabledException, expected),
            ):
                execute_difficulty(self.task, self.context(setting, setting))
        self.assertEqual(self.task._failed_difficulties, {})

    def test_reconnect_rearms_current_route_but_keeps_the_next_group_independent(self):
        task = self.task
        requested = Member("difficulty", str(VALLEY.id), options={"level": 4})
        route = Member("route", "a")
        group = Member("group", "valley", children=(requested, route))

        def visit(_):
            self.arrive(VALLEY, 1000003)
            task.invalidate_difficulties()
            self.arrive(VALLEY, 1000003)

        task.run_route = Mock(side_effect=visit)
        execute_route(task, self.context(group, route), store=self.store)
        self.assertEqual(self.check.call_args_list, [call(task, VALLEY, 4, reopen=False)] * 2)
        task.invalidate_difficulties()
        execute_route(task, self.context(route, route), store=self.store)
        self.assertEqual(self.check.call_count, 2)

    def test_fallback_cannot_silently_bypass_pending_difficulty(self):
        self.task._pending_difficulties = {VALLEY.id: 2}
        self.task._read_map_position = Mock(side_effect=MapLocalizationError("covered arrow"))
        with self.assertRaises(MapLocalizationError):
            self.task.teleport_to(VALLEY.id, 1000003)
        self.check.assert_called_once_with(self.task, VALLEY, 2, reopen=True)
        self.assertEqual(self.task._pending_difficulties, {})

    def test_failed_check_is_never_cached(self):
        self.task._pending_difficulties = {VALLEY.id: 1}
        self.check.side_effect = TaskDisabledException("failed")
        with self.assertRaises(TaskDisabledException):
            self.arrive(VALLEY, 1000003)
        self.assertEqual(self.task._pending_difficulties, {VALLEY.id: 1})
