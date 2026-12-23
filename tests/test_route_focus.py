"""Offline movement interruption and checkpoint tests using the normal queue task."""

from contextlib import chdir
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.interaction.game_interaction import GameInteraction
from src.interaction.key import InputReleaseError
from src.interaction.mouse import InputFocusError
from src.patrol import PatrolPoint, PatrolScheduler, PatrolStore
from src.patrol.queue_adapter import patrol_plan
from src.route.base_scheduler import RoutePause
from src.route.collect_scheduler import CollectScheduler
from src.route.map_difficulty import ensure_difficulty
from src.route.navigation import RouteFocusError, RouteInputReleaseError, RouteKeys, RouteNavigationError
from src.route.shiny_scheduler import ShinyScheduler
from src.route.task import RecordingControl
from src.super_queue.scheduler import Done
from tests.test_super_queue_host import QueueFixture


class RouteFocusTest(QueueFixture):
    def setUp(self):
        super().setUp()
        self.window = self.executor.device_manager.hwnd_window = SimpleNamespace(hwnd=42, exists=True)
        self.device = self.executor.interaction = Mock(spec=GameInteraction, hwnd_window=self.window)
        self.executor.exit_event.is_set.return_value = False
        self.host.active_and_send_mouse_delta = Mock(return_value=True)
        self.foreground = self.enterContext(patch("src.route.navigation.win32gui.GetForegroundWindow", return_value=42))

    def movement(self):
        return RouteKeys(self.device, self.host._can_drive, on_blocked=self.host._handle_drive_blocked)

    def test_focus_error_identifies_original_target_and_never_activates_during_movement(self):
        with self.movement() as keys:
            keys.set("w")
            self.foreground.return_value = 99
            with self.assertRaises(InputFocusError) as caught:
                keys.set("w")
            self.assertEqual(caught.exception.hwnd, 42)
            self.assertTrue(caught.exception.activate)
            self.assertFalse(keys.held)
        self.device.send_key_up.assert_called_once_with("w")
        self.device.send_key_down.assert_called_once_with("w", activate=False)
        self.executor.device_manager.hwnd_window = None
        with self.assertRaises(InputFocusError) as caught:
            self.host._route_turn(80, 0)
        self.assertIsNone(caught.exception.hwnd)
        self.host.active_and_send_mouse_delta.assert_not_called()

    def test_pause_releases_movement_and_cancel_wins_over_focus_loss(self):
        with self.movement() as keys:
            keys.set("w")
            self.host._paused = True
            self.foreground.return_value = 99
            keys.set("w")
            self.assertFalse(keys.held)
            self.assertFalse(self.host._route_turn(80, 0))
            self.executor.sleep.assert_called_with(0.1)

            def resume(_):
                self.host._paused = False
                self.foreground.return_value = 42

            self.executor.sleep.side_effect = resume
            CollectScheduler(self.host, None)._require_focus()
            keys.set("w")
            self.assertEqual(keys.held, {"w"})
            self.host._control = RecordingControl()
            self.host._control.cancel.set()
            self.foreground.return_value = 99
            with self.assertRaises(TaskDisabledException):
                keys.set("w")
            self.assertFalse(keys.held)
            self.host._control = None
            self.executor.current_task = self.host
            self.host._enabled = False
            with self.assertRaises(TaskDisabledException):
                self.host._route_turn(80, 0)
        self.host.active_and_send_mouse_delta.assert_not_called()

    def test_refusal_releases_partial_chord_sprint_and_pulse_before_returning_control(self):
        self.device.send_key_down.side_effect = [True, False] * 3
        self.host.next_frame = Mock()
        with self.movement() as keys:
            with self.assertRaises(RouteFocusError):
                keys.set("w", "d")
            self.assertFalse(keys.held)
            with patch("src.route.navigation.time.monotonic", return_value=10.0) as clock:
                keys.set("w")
                self.assertFalse(keys.tap("lshift", while_held="w"))
                self.assertEqual(keys.held, {"w"})
                clock.return_value += 0.03
                with self.assertRaises(RouteFocusError):
                    keys.tap("lshift", while_held="w")
                self.assertFalse(keys.held)
        with self.assertRaises(RouteFocusError):
            self.host._pulse(("s", "space"), 0.8)
        self.assertEqual(self.device.send_key_up.call_args_list, [call("w"), call("w"), call("s")])

    def test_long_pulse_releases_on_the_first_unfocused_frame(self):
        self.host.next_frame = Mock()

        def frames(**kwargs):
            yield None
            self.foreground.return_value = 99
            yield None
            self.fail("continued moving after focus loss")

        self.host.loop = frames
        with self.assertRaises(InputFocusError):
            self.host._pulse(("space",), 4.5)
        self.device.send_key_up.assert_called_once_with("space")
        self.host.sleep.assert_called_once()

    def test_cloud_renewal_deadline_does_not_activate_a_local_window(self):
        device = self.executor.interaction = Mock(background_route_hwnd=42)
        self.foreground.return_value = 99
        device.hold_route_key.side_effect = [True, True, False, True]
        with (
            patch("src.route.navigation.require_foreground") as check,
            RouteKeys(device, self.host._can_drive, on_blocked=self.host._handle_drive_blocked) as keys,
        ):
            keys.set("w")
            keys.set("w", "a")
            self.assertFalse(keys.held)
            device.send_key_up.assert_called_once_with("w")
            keys.set("w")
            self.assertEqual(keys.held, {"w"})
            self.assertEqual([c.args[0] for c in device.hold_route_key.call_args_list], ["w", "w", "a", "w"])
            check.assert_not_called()
        self.assertEqual(device.send_key_up.call_count, 2)

    def test_release_failure_keeps_pending_keys_and_propagates_original_interruption_after_retry(self):
        self.device.send_key_up.side_effect = [False, False, True]
        lost = InputFocusError("lost", hwnd=42)
        with self.assertRaises(RouteInputReleaseError) as caught, self.movement() as keys:
            keys.set("w")
            raise lost
        error = caught.exception
        self.assertEqual(error.pending, {"w"})
        self.host.loop = Mock(return_value=range(1))
        with self.assertRaises(InputFocusError) as resumed:
            self.host._wait_to_retry(error, 1)
        self.assertIs(resumed.exception, lost)
        self.assertFalse(error.pending)

    def test_repeated_cleanup_failure_keeps_shiny_alert_and_never_releases_on_another_device(self):
        self.device.send_key_up.return_value = False
        alert = RoutePause("shiny", None)
        with self.assertRaises(RouteInputReleaseError) as caught, self.movement() as keys:
            keys.set("w")
            try:
                raise alert
            finally:
                keys.set()
        error = caught.exception
        self.assertIs(error.__context__, alert)
        self.assertEqual(error.pending, {"w"})
        other = self.executor.interaction = Mock()
        self.host.loop = Mock(return_value=range(2))
        with self.assertRaises(RouteInputReleaseError):
            self.host._wait_to_retry(error, 1)
        other.send_key_up.assert_not_called()

    def test_input_errors_bypass_difficulty_and_shiny_retries(self):
        scheduler = ShinyScheduler(self.host, Mock(points=(1,)))
        scheduler._retry_route = Mock(return_value=False)
        self.host.loop = Mock(return_value=range(2))
        for error in (RouteFocusError(), InputFocusError(hwnd=42), InputReleaseError(), RouteInputReleaseError("up")):
            with self.subTest(error=error), patch("src.route.map_difficulty._wait_screen", side_effect=error) as read:
                with self.assertRaises(type(error)):
                    ensure_difficulty(self.host, SimpleNamespace(id=100000), 1)
                read.assert_called_once()
                scheduler.begin_subroute = Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    scheduler.run()
                scheduler._retry_route.assert_not_called()
                self.assertIsInstance(error, scheduler.combat.plan_interrupts)

    def test_empty_frames_are_tolerated_only_during_focus_recovery(self):
        with self.assertRaises(RouteNavigationError):
            self.host._inspect_frame(None)
        self.host._recovering_focus = True
        self.host._inspect_frame(None)
        self.host._control = RecordingControl()
        self.host._control.cancel.set()
        with self.assertRaises(TaskDisabledException):
            self.host._inspect_frame(None)


class PatrolFocusTest(QueueFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.enterContext(patch("src.patrol.scheduler.request_map", return_value=None))
        self.enterContext(patch("src.patrol.scheduler.save_report", return_value=self.root))
        self.host.logger = Mock()
        self.host.loop = Mock(return_value=range(12))
        self.host._can_drive = Mock(return_value=True)
        self.host._wait_to_retry = Mock(side_effect=AssertionError("unexpected local retry"))
        self.executor.exit_event.is_set.return_value = False
        store = PatrolStore()
        plan = store.create("Test", 200000, 2000001)
        x, z = plan.origin
        self.plan = store.update(plan, points=(PatrolPoint(x + 18, z), PatrolPoint(x + 40, z)))
        self.host.pending_plan = patrol_plan({"巡游队列": [self.plan.directory.name]})

    def test_focus_interruption_preserves_preset_checkpoint_without_charging_a_flight_failure(self):
        task = self.host
        task.teleport_to = Mock(
            return_value=SimpleNamespace(area_id=200000, x=self.plan.origin[0], z=self.plan.origin[1])
        )
        task._set_mounted = Mock(return_value=True)
        task._ensure_airborne = Mock()
        task._resting_position = Mock(
            side_effect=[self.plan.origin, self.plan.points[0].xz] * 2 + [self.plan.points[1].xz]
        )
        task.next_frame = Mock()
        task._follow_line = Mock(side_effect=[None, RouteFocusError("lost"), None, None])
        window = self.executor.device_manager.hwnd_window = SimpleNamespace(hwnd=42, exists=True)
        self.executor.interaction = Mock(spec=GameInteraction, hwnd_window=window, has_held_inputs=False)
        task.is_loading_screen = Mock(return_value=False)
        checkpoints = []

        def verify(_frame):
            ctx = task.queue_context
            run_id, checkpoint = task._patrol_context.checkpoints[task.execution_id, ctx.member.id]
            checkpoints.append(
                (
                    ctx.resume_flight and not ctx.retry_allowed,
                    run_id == ctx.run.id,
                    set(checkpoint.completed),
                    checkpoint.subroutes[0].failures,
                    list(checkpoint.pending_subroutes),
                )
            )
            return True

        visits = []
        with (
            patch("src.core.base_mixin.runtime_mixin.ensure_foreground", return_value=True),
            patch.object(task, "_known_screen", verify),
            patch.object(PatrolScheduler, "change_height"),
            patch.object(PatrolScheduler, "on_point", lambda _, i, point: visits.append(i)),
            patch("src.patrol.scheduler._TrackingLocator", return_value=Mock(position=self.plan.origin)),
        ):
            self.assertEqual(task.run().status, "completed")
        self.assertEqual(visits, [0, 1])
        self.assertEqual(checkpoints, [(True, True, {0}, 0, [0])])
        self.assertEqual(task.dispatch_seq, 1)
        self.assertEqual(task.teleport_to.call_count, 2)
        task._wait_to_retry.assert_not_called()

    def test_repeated_loss_in_a_patrol_preset_cannot_trigger_whole_package_retries(self):
        window = self.executor.device_manager.hwnd_window = SimpleNamespace(hwnd=42, exists=True)
        self.executor.interaction = Mock(spec=GameInteraction, hwnd_window=window, has_held_inputs=False)
        self.host.next_frame = Mock(return_value="hud")
        self.host.is_loading_screen = Mock(return_value=False)
        self.host._known_screen = Mock(return_value=True)
        self.host._handle_bond_level_up = Mock(return_value=False)
        with (
            patch("src.core.base_mixin.runtime_mixin.ensure_foreground", return_value=True),
            patch.object(PatrolScheduler, "run_subroute", side_effect=RouteFocusError("lost")) as flight,
        ):
            self.assertEqual(self.host.run().status, "partial")
        self.assertEqual(flight.call_count, 2)
        self.assertEqual(self.host.dispatch_seq, 1)
        self.host._wait_to_retry.assert_not_called()

    def test_custom_strategy_needs_opt_in_and_cannot_replay_a_completed_or_vetoed_action(self):
        task = self.host
        execute = task._execute
        task.custom_action = Mock(side_effect=InputFocusError("lost", hwnd=42))

        def interrupt(ctx):
            with self.assertRaises(InputFocusError):
                execute(ctx)
            self.assertFalse(ctx.retry_allowed)
            return Done()

        task._execute = interrupt
        plan = task.pending_plan
        for opt_in, action in (
            (False, "pass"),
            (True, "ctx.retry_allowed = False"),
            (True, "ctx.result = Done()"),
        ):
            with self.subTest(opt_in=opt_in, action=action):
                (self.plan.directory / "meta.py").write_text(
                    "from src.patrol import PatrolScheduler\n"
                    "from src.super_queue.scheduler import Done\n"
                    "class Custom(PatrolScheduler):\n"
                    f"    queue_replay_safe = {opt_in}\n"
                    "    def run(self):\n"
                    "        ctx = self.task.queue_context\n"
                    f"        {action}\n"
                    "        self.task.custom_action()\n"
                    "META = {'name': 'Custom', 'scheduler': Custom}\n",
                    encoding="utf-8",
                )
                task.pending_plan = plan
                self.assertEqual(task.run().status, "completed")
                task.custom_action.assert_called_once()
                task.custom_action.reset_mock()
        task._wait_to_retry.assert_not_called()
