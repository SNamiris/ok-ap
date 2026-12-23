"""Cloud movement must respect stop and pause while the camera is recentered."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.interaction import cloud_game
from src.interaction.key_mapping import key_mapping


class CloudTests(unittest.TestCase):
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
