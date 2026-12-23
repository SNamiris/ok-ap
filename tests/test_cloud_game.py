"""Cloud combat, movement and scrolling must respect cancellation and input deadlines."""

import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from ok import TaskDisabledException

from cloud.browser import BrowserSession
from cloud.browser_input import BrowserInput
from src.interaction import cloud_game
from src.interaction.cloud_game import CLOUD_SCROLL_CHUNK_TICKS, CLOUD_WHEEL_TICK_BUDGET, cloud_scroll_budget
from src.interaction.key_mapping import key_mapping


class CloudTests(unittest.TestCase):
    def test_click_can_preserve_hover_and_repeat_dismiss_even_at_cached_position(self):
        session = Mock()
        device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        with patch.object(cloud_game.time, "sleep"):
            device.click(1510, 46, keep_cursor=True)
            self.assertEqual(device.position, (1510, 46))
            session.call.reset_mock()
            device.move(1912, 1072)
            device.move(1912, 1072)
            self.assertEqual([c.kwargs["type"] for c in session.call.call_args_list], ["mouseMoved"] * 2)
            device.click(200, 80)
            self.assertEqual(device.position, (1912, 1072))

    def test_flash_tap_releases_after_stop_and_keeps_confirmed_down_on_missing_up_receipt(self):
        session = Mock()
        device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        clock = self.enterContext(patch.object(cloud_game, "time"))
        clock.monotonic.return_value = 1.0
        wait = Mock(return_value=True)
        session.call.side_effect = [False, False, True, TimeoutError()]
        for _ in range(2):
            self.assertFalse(device.tap_flash_control("mouse_right", "right", 0.08, 0.25, wait))
        wait.assert_not_called()
        with self.assertLogs(cloud_game.__name__, level="WARNING"):
            self.assertTrue(device.tap_flash_control("mouse_right", "right", 0.08, 0.25, wait))
        fields = {"x": 960, "y": 540, "button": "right", "clickCount": 1}
        down = call("mouse", type="mousePressed", key_deadline=1.25, timeout=0.25, **fields)
        up = call("mouse", type="mouseReleased", timeout=0.25, **fields)
        self.assertEqual(session.call.call_args_list, [down, down, down, up])
        wait.assert_called_once_with(0.08)
        self.assertFalse(device.buttons)

    def test_flash_keeps_held_route_keys_and_pairs_remapped_key_on_interruption(self):
        self.enterContext(patch.object(key_mapping, "_bindings", {"shift": "s", "w": "s"}))
        session = Mock()
        session.call.return_value = True
        device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        device.send_key_down("w")
        wait = Mock(side_effect=InterruptedError)
        self.assertFalse(device.tap_flash_control("lshift", None, 0.08, 0.25, wait))
        device.send_key_up("w")
        self.assertFalse(device.tap_flash_control("lshift", None, 0.08, 0, wait))
        self.assertFalse(device.tap_flash_control("lshift", None, 0.08, 0.25, wait, cancelled=lambda: True))
        self.assertEqual(session.call.call_count, 2)
        with self.assertRaises(InterruptedError):
            device.tap_flash_control("lshift", None, 0.08, 0.25, wait)
        self.assertEqual(
            [(c.kwargs["code"], c.kwargs["type"]) for c in session.call.call_args_list],
            [("KeyS", "keyDown"), ("KeyS", "keyUp")] * 2,
        )
        self.assertFalse(device.keys)

    def test_confirmed_parry_stays_confirmed_if_browser_disconnects_during_release(self):
        session = Mock()
        session.call.side_effect = [True, ConnectionError("closed")]
        device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        with self.assertLogs(cloud_game.__name__, level="WARNING"):
            self.assertTrue(device.tap_flash_control("mouse_right", "right", 0.08, 0.25, Mock()))
        self.assertEqual([c.kwargs["type"] for c in session.call.call_args_list], ["mousePressed", "mouseReleased"])

    def test_browser_rechecks_cancellation_after_arming_without_blocking_normal_input(self):
        stopped = threading.Event()
        page = AsyncMock()
        cdp = AsyncMock()
        session = object.__new__(BrowserSession)
        session.page = page
        session.inputs = BrowserInput(page, cdp)
        run = self.enterContext(patch.object(session, "_run", side_effect=lambda coro, timeout: asyncio.run(coro)))
        device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)

        async def arm(*_args):
            stopped.set()
            return {"stamp": 1, "token": 2, "modifiers": 0}

        page.evaluate.side_effect = arm
        wait = Mock()
        self.assertFalse(device.tap_flash_control("mouse_right", "right", 0.08, 0.25, wait, cancelled=stopped.is_set))
        self.assertTrue(stopped.is_set())
        self.assertLessEqual(run.call_args.kwargs["timeout"], 0.25)
        wait.assert_not_called()
        cdp.send.assert_not_awaited()
        self.assertFalse(session.inputs.held)

        page.evaluate.side_effect = [
            {"stamp": 1, "token": 3, "modifiers": 0},
            True,
            {"token": 4, "modifiers": 0},
            True,
        ]
        self.assertTrue(session.call("key", type="keyDown", code="KeyW"))
        self.assertTrue(session.call("key", type="keyUp", code="KeyW"))
        self.assertEqual(run.call_args.kwargs["timeout"], 12)
        self.assertEqual([c.args[1]["type"] for c in cdp.send.await_args_list], ["keyDown", "keyUp"])
        self.assertFalse(session.inputs.held)

    def test_camera_wrap_resumes_only_an_active_unexpired_route_key(self):
        self.enterContext(patch.object(key_mapping, "_bindings", {}))
        clock = self.enterContext(patch.object(cloud_game, "time"))
        for action in ("continue", "pause", "stop", "expire"):
            with self.subTest(action=action):
                session = Mock()
                session.call.return_value = True
                device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
                can_move, paused, resume = threading.Event(), threading.Event(), threading.Event()
                can_move.set()
                clock.monotonic.return_value = 0.0
                device.hold_route_key("w", 5.0, can_move=can_move.is_set)
                device.position = (1890, 540)

                def pause_during_wrap(duration):
                    if not paused.is_set():
                        paused.set()
                        resume.wait(5)

                clock.sleep.side_effect = pause_during_wrap
                worker = threading.Thread(target=device.delta, args=(100, 0, 1, 0))
                worker.start()
                try:
                    self.assertTrue(paused.wait(5))
                    if action == "stop":
                        device.send_key_up("w")
                    elif action == "pause":
                        can_move.clear()
                    elif action == "expire":
                        clock.monotonic.return_value = 5.0
                finally:
                    resume.set()
                    worker.join(5)
                self.assertFalse(worker.is_alive())
                events = [c.kwargs for c in session.call.call_args_list if c.args[0] == "key"]
                expected = [("KeyW", "keyDown"), ("KeyW", "keyUp"), ("AltLeft", "keyDown"), ("AltLeft", "keyUp")]
                if action == "continue":
                    expected.append(("KeyW", "keyDown"))
                    self.assertEqual(events[-1]["key_deadline"], 5.0)
                self.assertEqual([(event["code"], event["type"]) for event in events], expected)
                self.assertEqual(device.position, (1060, 540))
                self.assertEqual(device.keys, {"KeyW": "w"} if action == "continue" else {})

    def test_on_destroy_clears_inputs_when_browser_closes_concurrently(self):
        self.enterContext(patch.object(key_mapping, "_bindings", {}))
        session = Mock()
        session.connected.return_value = True
        device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        device.send_key_down("w", max_hold=5)
        device.mouse_down(500, 400)
        session.call.side_effect = ConnectionError("云游戏浏览器已关闭")
        device.on_destroy()
        session.call.assert_called_with("release")
        self.assertFalse(device.keys)
        self.assertFalse(device.buttons)
        self.assertFalse(device.key_deadlines)
        self.assertFalse(device._targets)
        self.assertFalse(device._position_synced)


class CloudScrollTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock(hwnd=77)
        self.session.call.return_value = True
        capture = SimpleNamespace(session=self.session, connected=lambda: True)
        self.device = cloud_game.CloudInteraction(capture, SimpleNamespace(hwnd=77))

    def events(self):
        return [
            (c.kwargs["type"], c.kwargs["x"], c.kwargs["y"], c.kwargs.get("deltaY"))
            for c in self.session.call.call_args_list
            if c.args[0] == "mouse"
        ]

    def scroll_task(self):
        from cloud import launcher
        from src.core.base_game_task import BaseGameTask

        task = object.__new__(BaseGameTask)
        manager = SimpleNamespace(interaction=self.device)
        task._executor = SimpleNamespace(
            device_manager=manager, interaction=self.device, nullable_frame=lambda: None, reset_scene=Mock()
        )
        task.sleep = Mock()
        self.enterContext(patch.object(launcher, "og", SimpleNamespace(device_manager=manager)))
        self.enterContext(patch.object(cloud_game, "time"))
        self.addCleanup(launcher._bind_task_input(self.session))
        return task

    def test_cloud_scroll_splits_ticks_ignores_zero_and_syncs_initial_position(self):
        self.device.scroll(960, 540, 0)
        self.session.call.assert_not_called()
        self.device.scroll(960, 540, -1)
        self.device.scroll(960, 540, 3)
        self.device.scroll(500, 400, -2)
        self.device.scroll(-1, -1, 1)
        self.assertEqual(
            self.events(),
            [("mouseMoved", 960, 540, None), ("mouseWheel", 960, 540, 120)]
            + [("mouseWheel", 960, 540, -120)] * 3
            + [("mouseMoved", 500, 400, None)]
            + [("mouseWheel", 500, 400, 120)] * 2
            + [("mouseWheel", 500, 400, -120)],
        )

    def test_cloud_browser_dispatches_one_wheel_event_per_notch(self):
        session = object.__new__(BrowserSession)
        page, cdp = AsyncMock(), AsyncMock()
        session.page = page
        session.inputs = BrowserInput(page, cdp)
        self.enterContext(patch.object(session, "_run", side_effect=lambda coro, **kwargs: asyncio.run(coro)))
        page.evaluate.side_effect = [
            result
            for token in range(1, 9)
            for result in ({"stamp": 1, "token": token, "modifiers": 0, "x": 450, "y": 550, "buttons": 0}, True)
        ]
        device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        device.scroll(450, 550, 0)
        device.scroll(450, 550, -4)
        device.scroll(450, 550, 3)
        self.assertEqual(
            [(c.args[0], c.args[1]["type"], c.args[1].get("deltaY")) for c in cdp.send.await_args_list],
            [("Input.dispatchMouseEvent", "mouseMoved", None)]
            + [("Input.dispatchMouseEvent", "mouseWheel", 120)] * 4
            + [("Input.dispatchMouseEvent", "mouseWheel", -120)] * 3,
        )

    def test_explicit_chunks_wait_between_batches_and_only_park_once(self):
        task = self.scroll_task()
        task.scroll(800, 600, -9, step=4, step_sleep=0.06, after_sleep=0.4)
        self.assertEqual(task.sleep.call_args_list, [call(0.06), call(0.06), call(0.4)])
        self.assertEqual(
            self.events(),
            [("mouseMoved", 800, 600, None)] + [("mouseWheel", 800, 600, 120)] * 9 + [("mouseMoved", 1912, 1072, None)],
        )

    def test_explicit_chunks_cancel_during_sleep(self):
        task = self.scroll_task()
        task.sleep.side_effect = TaskDisabledException
        with self.assertRaises(TaskDisabledException):
            task.scroll(800, 600, -9, step=4, step_sleep=0.06)
        self.assertEqual(self.events()[1:-1], [("mouseWheel", 800, 600, 120)] * 4)
        self.assertEqual(self.events()[-1], ("mouseMoved", 1912, 1072, None))

    def test_cloud_large_unchunked_scroll_interrupts_between_slices_and_parks(self):
        task = self.scroll_task()
        for queued in (False, True):
            with self.subTest(queued=queued):
                self.session.call.reset_mock()
                task.executor.reset_scene.side_effect = None if queued else [None, TaskDisabledException]
                if queued:
                    task.queue_context = Mock()
                    task.queue_context.check.side_effect = [None, TaskDisabledException]
                with self.assertRaises(TaskDisabledException):
                    task.scroll(600, 500, CLOUD_SCROLL_CHUNK_TICKS * 3)
                self.assertEqual(
                    self.events(),
                    [("mouseMoved", 600, 500, None)]
                    + [("mouseWheel", 600, 500, -120)] * (CLOUD_SCROLL_CHUNK_TICKS * 2)
                    + [("mouseMoved", 1912, 1072, None)],
                )
                task.sleep.assert_not_called()

    def test_native_scroll_only_chunks_when_explicitly_requested(self):
        from src.core.base_game_task import BaseGameTask
        from src.core.base_mixin import framework_override_mixin
        from src.interaction import mouse

        task = object.__new__(BaseGameTask)
        task._executor = Mock()
        task.get_game_hwnd = Mock(return_value=77)
        task.sleep = Mock()

        def at_position(hwnd, func, x, y, delay, *args):
            return func(*args)

        with (
            patch.object(mouse, "window_input_handlers", None),
            patch.object(framework_override_mixin, "run_at_window_pos", side_effect=at_position) as move,
        ):
            task.scroll(800, 600, -19)
            task.scroll(800, 600, -19, step=4, step_sleep=0.06)
        self.assertEqual(move.call_count, 2)
        self.assertEqual(
            [c.args[2] for c in task.executor.interaction.scroll.call_args_list], [-19, -4, -4, -4, -4, -3]
        )
        self.assertEqual(task.sleep.call_args_list, [call(0.06)] * 4)

    def test_lost_wheel_receipt_aborts_remaining_ticks_and_parks(self):
        task = self.scroll_task()
        self.session.call.side_effect = [True, True, False, True]
        with self.assertRaises(RuntimeError):
            task.scroll(600, 500, 20)
        self.assertEqual(self.events()[1:-1], [("mouseWheel", 600, 500, -120)] * 2)
        self.assertEqual(self.events()[-1], ("mouseMoved", 1912, 1072, None))

    def test_cloud_scroll_budget_only_expands_cloud_loops(self):
        from src.home.production import scroll_views
        from src.home.reading import HomeReadError

        self.assertEqual(cloud_scroll_budget(self.device, -4), 4 * CLOUD_WHEEL_TICK_BUDGET)
        self.assertEqual(cloud_scroll_budget(self.device, 20, -1), 0.0)
        for interaction, extra in ((Mock(), 0.0), (self.device, 200 * 7 * CLOUD_WHEEL_TICK_BUDGET)):
            task = SimpleNamespace(executor=SimpleNamespace(interaction=interaction), loop=Mock(return_value=[]))
            self.assertAlmostEqual(cloud_scroll_budget(task, -200, 7), extra)
            panel = SimpleNamespace(task=task, on_building=lambda _: True)
            with self.assertRaises(HomeReadError):
                next(scroll_views(panel, (0, 0, 1, 1), lambda: None, 4, ticks=200))
            self.assertAlmostEqual(task.loop.call_args.args[0], 13.0 + extra)

    def test_cloud_egg_scroll_retries_only_on_known_unchanged_frames(self):
        from src.home import incubate

        task = Mock()
        task.executor.interaction = self.device
        task.loop.return_value = [None, "unknown", "first", "unchanged", "moved"]
        panel = incubate.HatchIncubator(task)
        panel.nav.on_building = lambda frame, building: frame != "unknown"
        panel._notice_visible = Mock(return_value=False)
        with (
            patch.object(incubate, "count_idle_slots", return_value=1),
            patch.object(incubate, "scroll_position", side_effect=[80, 80, 1]),
        ):
            self.assertEqual(panel._scroll_eggs(80, 1, top=True), "moved")
        task.loop.assert_called_once_with(5 + 300 * CLOUD_WHEEL_TICK_BUDGET, raise_if_time_out=False)
        self.assertEqual(task.scroll_relative.call_args_list, [call(0.44, 0.49, 100, after_sleep=0.4)] * 2)

    def test_cloud_order_timeout_without_source_does_not_scroll(self):
        from src.home.orders.board import OrderBoard
        from src.home.reading import HomeReadError

        task = Mock()
        task.executor.interaction = self.device
        task.loop.return_value = [None, "unknown"]
        task._ui_page_appear_in_frame.return_value = False
        with self.assertRaises(HomeReadError):
            OrderBoard(task)._row(1, 4, previous_y=300)
        task.scroll_relative.assert_not_called()
        task.loop.assert_called_once_with(5 + 45 * CLOUD_WHEEL_TICK_BUDGET, raise_if_time_out=False)
