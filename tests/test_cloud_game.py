import threading
import time
import unittest
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok.task.exceptions import TaskDisabledException

from cloud.route import RunRouteTask
from cloud.route_recovery import CloudRouteStalled, ShinyProgress
from cloud.stream_recovery import CloudStreamInterrupted, recover_stream
from src.combat import CombatTeamError
from src.interaction.cloud_game import CloudInteraction, key_fields
from src.interaction.key_mapping import key_mapping
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteKeys, RouteNavigationError, RouteNavigationMixin, RoutePathBlocked
from src.route.store import RoutePose


class CloudTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(key_mapping, "_bindings", {}))

    def test_repeat_queue_recovers_from_failures_at_each_stage(self):
        from src.tasks.onetime import run_route_task as native

        for stage in ("queue", "load", "status", "setup", "route", "cleanup", "release"):
            with self.subTest(stage=stage):
                task = RunRouteTask(Mock(), SimpleNamespace(tr=str))
                task.config = {"路线队列": ["a", "b"], "循环运行": True}
                task.executor.exit_event = threading.Event()
                task.executor.exit_event.wait = Mock(return_value=False)
                task.logger = Mock()
                attempted, completed = [], []
                failure = ArithmeticError(stage)

                def fail_once(name):
                    if name == stage and len(attempted) == 1:
                        raise failure

                def queue():
                    attempted.append(len(attempted) + 1)
                    fail_once("queue")
                    return ("a", "b")

                def load(key):
                    fail_once("load")
                    return SimpleNamespace(name=key, type_id="walk", directory=SimpleNamespace(name=key))

                @contextmanager
                def watching(type_id, route=None, *, control=None, scheduler=None):
                    assert route is not None
                    fail_once("setup")

                    def execute():
                        if stage == "release" and len(attempted) == 1:
                            raise failure
                        fail_once("route")

                    yield SimpleNamespace(execute=execute)
                    fail_once("cleanup")
                    completed.append(route.name)
                    if route.name == "b":
                        task.executor.exit_event.set()

                task._configured_queue = queue
                task.watching = watching
                task.executor.check_enabled.side_effect = [None] * 16 + [TaskDisabledException()]
                task.info_set = Mock(side_effect=lambda *args: fail_once("status"))
                release = task.executor.interaction.release_inputs
                if stage == "release":
                    release.side_effect = [OSError("device busy"), None]
                with patch.object(native.route_store, "load", side_effect=load):
                    task.run()
                self.assertEqual(completed, ["a", "b"])
                self.assertEqual(attempted, [1, 2])
                self.assertEqual(task.info_set.call_args_list[-2], call("轮次", 3 if stage == "release" else 2))
                self.assertEqual(release.call_count, 2 if stage == "release" else 1)
                self.assertFalse(task._repeat_queue)

    def test_repeat_queue_propagates_player_control_at_the_outer_boundary(self):
        for exc in (RoutePause("shiny", None), TaskDisabledException()):
            task = RunRouteTask(Mock(), SimpleNamespace(tr=str))
            task.executor.exit_event = threading.Event()
            task.config = {"路线队列": ["a"], "循环运行": True}
            task._run_cycle = Mock(side_effect=exc)
            with nullcontext() if isinstance(exc, RoutePause) else self.assertRaises(TaskDisabledException):
                task.run()
            task._run_cycle.assert_called_once_with(("a",), 1)
            task.executor.interaction.release_inputs.assert_not_called()

    def test_minimum_cycle_wait_follows_only_a_completed_cloud_pass(self):
        task = RunRouteTask(Mock(), SimpleNamespace(tr=str))
        task.executor.exit_event = threading.Event()
        task.executor.exit_event.wait = Mock(return_value=False)
        task.config = {"路线队列": ["a"], "循环运行": True, task.cycle_time_config_key: 20_000}
        task.logger = Mock()
        task._run_cycle = Mock(side_effect=[ArithmeticError(), 100.0, RoutePause("shiny", None)])
        task._wait_for_next_cycle = Mock()

        task.run()

        self.assertEqual(task._run_cycle.call_args_list, [call(("a",), cycle) for cycle in (1, 2, 3)])
        task._wait_for_next_cycle.assert_called_once_with(120.0)
        task.executor.interaction.release_inputs.assert_called_once_with()
        task.executor.exit_event.wait.assert_called_once_with(3)

    def test_internal_disable_signal_only_ends_the_current_pass(self):
        task = RunRouteTask(Mock(), SimpleNamespace(tr=str))
        task._enabled = True
        task.executor.current_task = task
        task.executor.exit_event = threading.Event()
        task.executor.exit_event.wait = Mock(return_value=False)
        task.config = {"路线队列": ["a"], "循环运行": True}
        task.logger = Mock()
        task._run_cycle = Mock(side_effect=[TaskDisabledException(), RoutePause("shiny", None)])
        task.run()
        self.assertEqual(task._run_cycle.call_args_list, [call(("a",), 1), call(("a",), 2)])
        task.executor.interaction.release_inputs.assert_called_once_with()

    def test_unexpected_reconnect_error_ends_the_pass_and_restarts_at_the_first_route(self):
        from src.tasks.onetime import run_route_task as native

        task = RunRouteTask(Mock(), SimpleNamespace(tr=str))
        task.config = {"路线队列": ["a", "b", "c"], "循环运行": True}
        task.executor.exit_event = threading.Event()
        task.executor.exit_event.wait = Mock(return_value=False)
        task.executor.check_enabled.side_effect = [None] * 25 + [TaskDisabledException()]
        task.logger = Mock()
        task.watching = Mock(return_value=nullcontext())
        task.reconnect_cloud_stream = Mock(side_effect=KeyError("unexpected recovery error"))
        visits = []

        def dispatch(route, **kwargs):
            visits.append((task.info["轮次"], route.name))
            if visits == [("1", "a"), ("1", "b")]:
                raise CloudStreamInterrupted("ended")
            if route.name == "c":
                task.executor.exit_event.set()

        with (
            patch.object(
                native.route_store, "load", side_effect=lambda key: SimpleNamespace(name=key, type_id="shiny")
            ),
            patch.object(native.RunRouteTask, "run_route", side_effect=dispatch),
        ):
            task.run()
        self.assertEqual(visits, [("1", "a"), ("1", "b"), ("2", "a"), ("2", "b"), ("2", "c")])
        task.reconnect_cloud_stream.assert_called_once_with(task)
        task.executor.interaction.release_inputs.assert_called_once_with()

    def test_confirmed_error_exhausts_refresh_budget_without_waiting_out_the_login_timeout(self):
        task = Mock()
        task._repeat_queue = True
        now = [0]
        task.active_time.side_effect = lambda: now[0]

        def ticks(**kwargs):
            for now[0] in range(301):
                yield

        task.loop = ticks

        def page(session, action="read", phase=None):
            return "reloading" if action == "reload" else "error"

        with patch("cloud.stream_recovery._page", side_effect=page) as read, self.assertRaises(TimeoutError):
            recover_stream(task)
        self.assertEqual(sum(args.args[1:2] == ("reload",) for args in read.call_args_list), 2)
        self.assertEqual(now[0], 30)

    def test_repeating_cloud_route_skips_team_error_but_replays_an_interrupted_lap(self):
        from src.tasks.onetime.run_route_task import RunRouteTask as NativeRoute

        for phase, field, failure, expected_runs in (
            ("play", True, CombatTeamError("missing Metsa"), 1),
            ("play", False, CombatTeamError("loading screen"), 2),
            ("ended", False, CombatTeamError("missing Metsa"), 2),
            ("start", False, CloudStreamInterrupted("start"), 2),
        ):
            with self.subTest(phase=phase):
                task = RunRouteTask(Mock(), SimpleNamespace(tr=str))
                task._repeat_queue = True
                task.logger = Mock()
                task.executor.check_enabled.side_effect = [None] * 4 + [AssertionError("unexpected retry")]
                task.watching = Mock(return_value=nullcontext())
                task.reconnect_cloud_stream = Mock(side_effect=[TimeoutError(), None])
                with (
                    patch.object(NativeRoute, "run_route", side_effect=[failure, None]) as run,
                    patch("cloud.route_recovery._page", return_value=phase),
                    patch("cloud.route_recovery.party_and_minimap_visible", return_value=field),
                    patch("cloud.route_recovery.battle_visible", return_value=False),
                    self.assertRaises(CombatTeamError) if expected_runs == 1 else nullcontext(),
                ):
                    task.run_route(SimpleNamespace(type_id="shiny"))
                self.assertEqual(run.call_count, expected_runs)
                self.assertEqual(task.reconnect_cloud_stream.call_count, 2 if expected_runs == 2 else 0)
                self.assertFalse(task._watch_stream)

    def test_player_pause_is_never_converted_to_a_repeat(self):
        from src.tasks.onetime.run_route_task import RunRouteTask as NativeRoute

        task = RunRouteTask(Mock(), SimpleNamespace(tr=str))
        task._repeat_queue = True
        task.executor.check_enabled.side_effect = [None, None, AssertionError("unexpected retry after stop")]
        task.reconnect_cloud_stream = Mock()
        for stop in (RoutePause("shiny", None), TaskDisabledException()):
            with patch.object(NativeRoute, "run_route", side_effect=stop), self.assertRaises(type(stop)):
                task.run_route(SimpleNamespace(type_id="shiny"))
        task.reconnect_cloud_stream.assert_not_called()

    def test_route_reconnect_budget_resets_only_after_a_completed_point(self):
        task, scheduler = Mock(), Mock()
        scheduler._retry_route.return_value = True
        ShinyProgress(task, scheduler).attach()
        error = RouteNavigationError("lost position")
        retried = set()
        self.assertTrue(scheduler._retry_route(error, 1, retried))
        task.reconnect_cloud_stream.assert_not_called()
        self.assertTrue(scheduler._retry_route(error, 1, retried))
        task.reconnect_cloud_stream.assert_called_once_with(task)
        self.assertTrue(scheduler._retry_route(error, 1, retried))
        with self.assertRaises(CloudRouteStalled):
            scheduler._retry_route(error, 1, retried)
        scheduler.on_point(1, 1)
        self.assertTrue(scheduler._retry_route(error, 2, retried))
        self.assertTrue(scheduler._retry_route(error, 2, retried))
        self.assertEqual(task.reconnect_cloud_stream.call_args_list, [call(task), call(task)])

    def test_preloaded_route_and_map_send_mouse_only_to_the_bound_browser(self):
        import pyautogui

        from cloud import launcher
        from src.core.base_mixin import framework_override_mixin, map_mixin
        from src.interaction import mouse

        session = Mock(hwnd=101)
        session.connected.return_value = True
        window = SimpleNamespace(hwnd=session.hwnd)
        device = CloudInteraction(SimpleNamespace(session=session, connected=session.connected), window)
        manager = SimpleNamespace(hwnd_window=window, interaction=device)
        task = object.__new__(RunRouteTask)
        task._executor = SimpleNamespace(
            device_manager=manager, interaction=device, nullable_frame=lambda: None, reset_scene=Mock()
        )
        task._can_drive = lambda: True
        task.move, task.sleep = device.move, Mock()
        with (
            patch.object(mouse, "window_input_handlers"),
            patch.object(launcher, "og", SimpleNamespace(device_manager=manager)),
            patch.object(mouse, "user32") as native,
            patch.object(mouse, "win32gui") as windows,
            patch("src.core.base_game_task.find_game_hwnd", return_value=202) as find_edge,
            patch("time.sleep"),
        ):
            launcher._bind_task_input(session)
            self.assertTrue(task._route_turn(84, 0))
            self.assertEqual(
                [(c.kwargs["x"], c.kwargs["y"]) for c in session.call.call_args_list],
                [(988, 540), (1016, 540), (1044, 540)],
            )
            task._pan_map(1920, 1080, 60, 25)
            self.assertEqual(session.call.call_args.kwargs["type"], "mouseReleased")
            self.assertEqual(device.position, (838, 479))
            task.click_at(800, 700)
            task.scroll(650, 500, -2)
            wheel = session.call.call_args.kwargs
            self.assertEqual((wheel["type"], wheel["x"], wheel["y"], wheel["deltaY"]), ("mouseWheel", 650, 500, 240))
            session.call.reset_mock()
            self.assertFalse(map_mixin.active_and_send_mouse_delta(202))
            with self.assertRaises(ConnectionError):
                map_mixin.click_down(202, 10, 15)
            with self.assertRaises(ValueError):
                framework_override_mixin.run_at_window_pos(101, pyautogui.scroll, 10, 15)
            with self.assertRaises(ValueError):
                mouse.run_in_window(101, pyautogui.click)
            with patch.object(device.capture, "session", Mock(hwnd=101)), self.assertRaises(ConnectionError):
                task._route_turn(84, 0)
            with patch.object(manager, "interaction", None), self.assertRaises(ConnectionError):
                task._route_turn(84, 0)
            session.connected.return_value = False
            self.assertFalse(task._route_turn(84, 0))
            find_edge.assert_not_called()
            session.call.assert_not_called()
            self.assertEqual(native.mock_calls, [])
            self.assertEqual(windows.mock_calls, [])

    def test_native_turn_keeps_its_existing_mouse_path(self):
        from src.core.base_mixin.runtime_mixin import send_mouse_delta
        from src.interaction import mouse

        with (
            patch.object(mouse, "window_input_handlers", None),
            patch.object(mouse.win32gui, "GetForegroundWindow", return_value=101),
            patch.object(mouse, "user32") as native,
        ):
            self.assertTrue(send_mouse_delta(101, 84, 0, activate=False, steps=3, delay=0))
            self.assertEqual(native.mouse_event.call_args_list, [call(mouse.MOUSEEVENTF_MOVE, 28, 0, 0, 0)] * 3)

    def test_check_only_resumes_and_preserves_a_lost_reply(self):
        from cloud.launcher import check

        session = Mock()
        with patch("cloud.launcher.CloudCapture") as capture, patch("cloud.launcher.time.sleep"):
            capture.return_value.get_frame.side_effect = [None, TimeoutError("frame timeout")]
            with self.assertRaisesRegex(TimeoutError, "frame timeout"):
                check(session, 5, enter=True)
        self.assertEqual(session.call.call_args_list, [call("resume")])

    def test_takeoff_requires_the_ground_prompt_and_confirms_altitude_controls(self):
        task = Mock()
        task.lang.cloud_route.matchers_for_all_locales.side_effect = lambda key: [key]
        task.loop.side_effect = [["ground"], ["transition", "air"], ["air"]]
        task.ocr.side_effect = lambda *_, frame, match: (
            (frame == "ground" and match == ["takeoff"]) or (frame == "air" and match == ["altitude"])
        )
        RunRouteTask._ensure_airborne(task)
        self.assertEqual([call.args for call in task.send_key.call_args_list], [("space",), ("space",)])
        task.send_key.reset_mock()
        RunRouteTask._ensure_airborne(task)
        task.send_key.assert_not_called()
        task.loop.side_effect = [["unknown"], ["unknown"]]
        task.tr.side_effect = str
        with self.assertRaises(RouteNavigationError):
            RunRouteTask._ensure_airborne(task)
        task.send_key.assert_not_called()

    def test_mount_entries_confirm_takeoff_without_a_lift_waypoint(self):
        task = object.__new__(RunRouteTask)
        task._ensure_airborne = Mock()
        with patch.object(RouteNavigationMixin, "_set_mounted", return_value=True):
            self.assertTrue(task._set_mounted(False))
            task._ensure_airborne.assert_not_called()
            self.assertTrue(task._set_mounted(True))
        with patch.object(RouteNavigationMixin, "_take_off_near_point", return_value=True):
            self.assertTrue(task._take_off_near_point())
        self.assertEqual(task._ensure_airborne.call_count, 2)

    def test_airborne_confirmation_precedes_first_height_check_on_a_level_route(self):
        task = object.__new__(RunRouteTask)
        task._can_drive = lambda: True
        checks = Mock()
        task._ensure_airborne, task._settle_flight = checks.airborne, checks.height
        task._follow_line = Mock()
        start, end = RoutePose((0.0, 0.0), True), RoutePose((5.0, 0.0), True)
        task._resting_position = Mock(return_value=end.xz)
        with (
            patch.object(RunRouteTask, "executor", Mock()),
            patch.object(RouteNavigationMixin, "_set_mounted", return_value=True),
        ):
            task.replay_segment(Mock(), 0, [start, end], locator=SimpleNamespace(position=start.xz))
        self.assertEqual([c[0] for c in checks.mock_calls], ["airborne", "height", "height"])

    def test_departure_requires_an_observed_camera_heading(self):
        task, locator = Mock(), Mock()
        locator.area.projection.rotation_deg = 0
        locator.locate.return_value = (0.0, 0.0)
        for camera in (None, 90.0):
            task.loop.return_value = ["frame"]
            with patch("src.route.navigation.minimap_heading", side_effect=[camera, 90.0]):
                self.assertEqual(
                    RouteNavigationMixin._face_departure(task, locator, direction=90.0), camera is not None
                )

    def test_predicted_turn_waits_for_camera_without_turning_again(self):
        task, locator = Mock(), Mock()
        locator.area.projection.rotation_deg = 0
        locator.locate.return_value = (0.0, 0.0)
        for headings, confirmed in [([0.0, 1.0, None, 10.0], True), ([0.0, 1.0, None], False)]:
            task.loop.return_value = range(len(headings))
            with patch("src.route.navigation.minimap_heading", side_effect=headings):
                self.assertEqual(RouteNavigationMixin._face_departure(task, locator, direction=10.0), confirmed)
            task._route_turn.assert_called_once_with(85, 0)
            task._route_turn.reset_mock()

    def test_departure_corrects_a_turn_that_settles_outside_tolerance(self):
        task, locator = Mock(), Mock()
        locator.area.projection.rotation_deg = 0
        locator.locate.return_value = (0.0, 0.0)
        # The delayed turn becomes visible, moves over several frames, then stops 5° short.
        task.loop.return_value = [
            (0.0, 0.0),
            (0.4, 0.0),
            (0.51, 2.0),
            (0.60, 3.0),
            (0.70, 5.0),
            (0.84, 5.0),
            (0.91, 5.0),
            (1.1, 10.0),
        ]
        now = 0.0
        turns = []

        def heading(frame, *, camera):
            nonlocal now
            now, angle = frame
            return angle

        task._route_turn.side_effect = lambda dx, dy: turns.append((now, dx)) or True
        with (
            patch("src.route.navigation.time.monotonic", side_effect=lambda: now),
            patch("src.route.navigation.minimap_heading", side_effect=heading),
        ):
            self.assertTrue(RouteNavigationMixin._face_departure(task, locator, direction=10.0))
        self.assertEqual(turns, [(0.0, 85), (0.91, 42)])

    def test_departure_waits_for_delayed_feedback_even_on_a_large_turn(self):
        # The camera can stay on the original heading beyond 300 ms, with a degree of jitter.
        now = 0.0

        def frames(**kwargs):
            nonlocal now
            for observed_at, heading in [(0.0, 0.0), (0.1, 0.0), (0.4, None), (0.8, 1.0), (1.2, 359.0), (2.3, 0.0)]:
                now = observed_at
                yield heading

        for bearing, first_dx in [(10.0, 85), (70.0, 460), (290.0, -460)]:
            with self.subTest(bearing=bearing):
                task, locator = Mock(), Mock()
                locator.area.projection.rotation_deg = 0
                locator.locate.return_value = (0.0, 0.0)
                task.loop.side_effect = frames
                with (
                    patch("src.route.navigation.time.monotonic", side_effect=lambda: now),
                    patch("src.route.navigation.minimap_heading", side_effect=lambda frame, **_: frame),
                ):
                    self.assertFalse(RouteNavigationMixin._face_departure(task, locator, direction=bearing))
                task._route_turn.assert_called_once_with(first_dx, 0)

    def test_cloud_recovery_rejoins_the_blocked_fix_before_resuming(self):
        task = object.__new__(RunRouteTask)
        task.logger = Mock()
        task._can_drive = lambda: True
        task._resting_position = Mock(return_value=(4.0, 0.0))
        task._nudge_to_fix = Mock(return_value=True)
        task._join_ground_path = Mock()
        poses = [RoutePose((x, 0.0), True) for x in (0.0, 5.0, 10.0)]
        keys, locator, flight = Mock(), Mock(), Mock()
        stalled = RoutePathBlocked("blocked", next_index=1)
        with patch.object(RouteNavigationMixin, "_follow_line", side_effect=[stalled, False]) as native:
            self.assertFalse(task._follow_line(locator, poses, keys, flight, stop_at_end=True))
        keys.set.assert_called_once_with()
        task._nudge_to_fix.assert_called_once_with(locator, poses[1], flight)
        task._join_ground_path.assert_not_called()
        self.assertEqual(native.call_args.args[1], poses[1:])
        task._nudge_to_fix.return_value = False
        with patch.object(RouteNavigationMixin, "_follow_line", side_effect=stalled) as native:
            with self.assertRaises(RoutePathBlocked):
                task._follow_line(locator, poses, keys, flight, stop_at_end=True)
            native.assert_called_once()

    def test_hover_nudge_checks_stop_position_and_releases_each_pulse(self):
        task, locator = Mock(), Mock()
        locator.area.projection.rotation_deg = 0
        task._resting_position.side_effect = [(0.0, 0.0), (4.5, 0.0), (3.2, 0.0)]
        target = RoutePose((3.0, 0.0), True)
        with patch("cloud.route.minimap_heading", return_value=90):
            self.assertTrue(RunRouteTask._nudge_to_fix(task, locator, target, True))
        self.assertEqual([call.args[0] for call in task._pulse.call_args_list], [("w",), ("s",)])
        self.assertEqual(task._resting_position.call_count, 3)
        task.reset_mock()
        task._resting_position.side_effect = None
        task._resting_position.return_value = (0.0, 0.0)
        task._can_drive.return_value = False
        self.assertFalse(RunRouteTask._nudge_to_fix(task, locator, target, True))
        task._pulse.assert_not_called()
        task._can_drive.return_value = True
        task._face_departure.return_value = False
        with patch("cloud.route.minimap_heading", return_value=None):
            self.assertFalse(RunRouteTask._nudge_to_fix(task, locator, target, True))
        task._pulse.assert_not_called()

    def test_combat_click_keeps_the_view_after_turning(self):
        events = []

        def dispatch(op, **fields):
            events.append((fields["type"], fields["x"], fields["y"]))
            return True

        capture = SimpleNamespace(session=SimpleNamespace(call=dispatch), connected=lambda: True)
        interaction = CloudInteraction(capture, None)
        interaction.move(1350, 510)
        interaction.click(key="middle", down_time=0)
        interaction.mouse_down()
        interaction.mouse_up()
        self.assertEqual(
            events,
            [
                (kind, 1350, 510)
                for kind in (
                    "mouseMoved",
                    "mousePressed",
                    "mouseReleased",
                    "mousePressed",
                    "mouseReleased",
                )
            ],
        )
        events.clear()
        interaction.click(800, 700, down_time=0)
        self.assertEqual(events, [(kind, 800, 700) for kind in ("mouseMoved", "mousePressed", "mouseReleased")])

    def test_camera_wrap_rearms_held_movement(self):
        events = []

        def dispatch(op, **fields):
            events.append((op, fields))
            return True

        capture = SimpleNamespace(session=SimpleNamespace(call=dispatch), connected=lambda: True)
        interaction = CloudInteraction(capture, None)
        interaction.position = (1890, 540)
        with patch("src.interaction.cloud_game.time.sleep"):
            interaction.send_key_down("w")
            interaction.delta(100, 0, 1, 0)
        self.assertEqual(
            [(f["code"], f["type"]) for op, f in events if op == "key"],
            [
                ("KeyW", "keyDown"),
                ("KeyW", "keyUp"),
                ("AltLeft", "keyDown"),
                ("AltLeft", "keyUp"),
                ("KeyW", "keyDown"),
            ],
        )
        self.assertEqual(interaction.position, (1060, 540))
        self.assertEqual(interaction.keys, {"KeyW": "w"})

    def test_route_tap_sends_shift_with_the_normal_cloud_key_lifetime(self):
        session = Mock()
        interaction = CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        keys = RouteKeys(interaction, lambda: True)
        with patch("src.route.navigation.time") as clock:
            clock.monotonic.return_value = 1.0
            keys.set("w")
            self.assertFalse(keys.tap("lshift", while_held="w"))
            clock.monotonic.return_value = 1.02
            self.assertTrue(keys.tap("lshift", while_held="w"))
            clock.sleep.assert_called_once_with(0.02)
        events = [event.kwargs for event in session.call.call_args_list]
        self.assertEqual(
            [(event["type"], event["code"], event["modifiers"]) for event in events],
            [("keyDown", "KeyW", 0), ("keyDown", "KeyW", 0), ("keyDown", "ShiftLeft", 8), ("keyUp", "ShiftLeft", 0)],
        )
        self.assertTrue(events[1]["keepHeld"])
        self.assertEqual(events[1]["key_deadline"], events[2]["key_deadline"])
        self.assertEqual(interaction.keys, {"KeyW": "w"})
        keys.set()

    def test_route_tap_skips_shift_if_cloud_refuses_to_renew_forward(self):
        session = Mock()
        session.call.side_effect = [True, None]
        interaction = CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        keys = RouteKeys(interaction, lambda: True)
        with patch("src.route.navigation.time") as clock:
            clock.monotonic.return_value = 1.0
            keys.set("w")
            clock.monotonic.return_value = 1.02
            self.assertFalse(keys.tap("lshift", while_held="w"))
        self.assertEqual([event.kwargs["code"] for event in session.call.call_args_list], ["KeyW", "KeyW"])

    def test_refused_mouse_up_is_reconciled_before_another_press(self):
        session = Mock()
        interaction = CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        interaction.mouse_down(key="right")
        interaction.mouse_down(key="left")
        session.call.return_value = False
        with self.assertRaises(RuntimeError):
            interaction.mouse_up(key="left")
        session.call.return_value = True
        session.call.reset_mock()
        interaction.move(400, 300)
        interaction.mouse_down(key="left")
        events = [c.kwargs for c in session.call.call_args_list]
        self.assertEqual(
            [(e["type"], e["button"], e["buttons"]) for e in events],
            [
                ("mouseMoved", "right", 2),
                ("mouseReleased", "left", 2),
                ("mousePressed", "left", 3),
            ],
        )

    def test_camera_wrap_does_not_rearm_movement_pending_release(self):
        session = Mock()
        capture = SimpleNamespace(session=session, connected=lambda: True)
        interaction = CloudInteraction(capture, None)
        interaction.send_key_down("w")
        session.call.return_value = False
        with self.assertRaises(RuntimeError):
            interaction.send_key_up("w")
        self.assertIn("KeyW", interaction.keys)
        session.call.return_value = True
        session.call.reset_mock()
        with patch("src.interaction.cloud_game.time.sleep"):
            interaction._recenter_camera()
        self.assertFalse(
            any(c.kwargs.get("code") == "KeyW" and c.kwargs["type"] == "keyDown" for c in session.call.call_args_list)
        )
        interaction.send_key_down("w")
        self.assertFalse(session.call.call_args.kwargs["autoRepeat"])

    def test_camera_wrap_rearms_only_the_remaining_key_duration(self):
        session = Mock()
        capture = SimpleNamespace(session=session, connected=lambda: True)
        interaction = CloudInteraction(capture, None)
        clock = [0.0]

        def sleep(duration):
            clock[0] += duration

        with patch("time.monotonic", side_effect=lambda: clock[0]), patch("time.sleep", side_effect=sleep):
            interaction.send_key_down("w", max_hold=0.2)
            interaction.send_key_down("d", max_hold=1.0)
            interaction._recenter_camera()
            downs = [c.kwargs for c in session.call.call_args_list if c.kwargs["type"] == "keyDown"]
            self.assertEqual([d["code"] for d in downs], ["KeyW", "KeyD", "AltLeft", "KeyD"])
            self.assertAlmostEqual(downs[-1]["key_deadline"] - clock[0], 0.55)
            self.assertEqual(interaction.key_deadlines, {"KeyD": 1.0})

    def test_click_and_swipe_accept_framework_arguments(self):
        session = Mock()
        device = CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        with patch("src.interaction.cloud_game.time.sleep") as sleep:
            device.click(800, 700, False, None, True, 0.15, "right")
            sleep.assert_called_once_with(0.15)
            device.swipe(from_x=800, from_y=700, to_x=600, to_y=500, duration=0)
        release = session.call.call_args.kwargs
        self.assertEqual((release["type"], release["x"], release["y"]), ("mouseReleased", 600, 500))
        self.assertFalse(device.buttons)

    def test_background_route_keeps_stop_and_target_checks(self):
        executor = SimpleNamespace(
            interaction=SimpleNamespace(background_route_hwnd=101),
            current_job=None,
            exit_event=threading.Event(),
            paused=False,
        )
        task = Mock(executor=executor, hwnd=SimpleNamespace(hwnd=101), _control=None)
        with patch("win32gui.GetForegroundWindow", return_value=22):
            self.assertTrue(RouteNavigationMixin._can_drive(task))
            executor.paused = True
            self.assertFalse(RouteNavigationMixin._can_drive(task))
            executor.paused = False
            task.hwnd.hwnd = 102
            self.assertFalse(RouteNavigationMixin._can_drive(task))
            task.hwnd.hwnd = 101
            executor.exit_event.set()
            self.assertFalse(RouteNavigationMixin._can_drive(task))

    def test_camera_wrap_observes_route_cancel_and_an_explicit_stop_during_recenter(self):
        session = Mock()
        device = CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        for explicit_stop in (False, True):
            with self.subTest(explicit_stop=explicit_stop):
                can_move = threading.Event()
                can_move.set()
                device.hold_route_key("w", time.monotonic() + 5, can_move=can_move.is_set)
                device.position = (1890, 540)
                session.call.reset_mock()
                paused, resume = threading.Event(), threading.Event()

                def pause(duration, paused=paused, resume=resume):
                    if duration == 0.18:
                        paused.set()
                        resume.wait(2)

                with patch("src.interaction.cloud_game.time.sleep", side_effect=pause):
                    worker = threading.Thread(target=device.delta, args=(100, 0, 1, 0))
                    worker.start()
                    try:
                        self.assertTrue(paused.wait(1))
                        if explicit_stop:
                            device.send_key_up("w")
                            self.assertTrue(worker.is_alive())
                        else:
                            can_move.clear()
                    finally:
                        resume.set()
                        worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertFalse(
                    any(
                        c.kwargs.get("code") == "KeyW" and c.kwargs["type"] == "keyDown"
                        for c in session.call.call_args_list
                    )
                )

    def test_keyboard_layout(self):
        self.assertEqual(key_fields("w"), ("w", "KeyW", 87))
        self.assertEqual(key_fields("2"), ("2", "Digit2", 50))
        self.assertEqual(key_fields("ESCAPE"), key_fields("esc"))
        self.assertEqual(key_fields("rshift")[1], "ShiftRight")
        self.assertEqual(key_fields("F10")[2], 121)
