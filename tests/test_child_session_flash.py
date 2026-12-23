"""Offline tests for deadline-bound child-session defense inputs."""

import json
import threading
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

from ok.child_session import agent_input, agent_server, host

from src.interaction import child_session, child_session_agent
from src.interaction.key_mapping import key_mapping


class ChildSessionFlashTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(key_mapping, "_bindings", {"shift": "ctrl", "w": "ctrl"}))
        self.clock = self.enterContext(patch.object(child_session, "time"))
        self.clock.monotonic.return_value = 1.0
        self.sock = Mock()
        self.connect = self.enterContext(
            patch.object(child_session.socket, "create_connection", return_value=nullcontext(self.sock))
        )
        client = Mock()
        client.agent_info.return_value = {"port": 1234, "token": "test"}
        self.device = child_session.GameChildSessionInteraction(Mock(), client=client)

    def test_cursor_stays_only_for_the_requested_click(self):
        with patch.object(self.device, "_call_ok", return_value=True) as send:
            self.device.click(1510, 46, keep_cursor=True)
            self.assertNotIn("park", send.call_args.kwargs)
            self.device.click(200, 80)
            self.assertTrue(send.call_args.kwargs["park"])

    def test_settlement_click_distinguishes_connection_failure_from_unconfirmed_dispatch(self):
        client = self.device.client
        client._lock = nullcontext()
        client._connect.side_effect = [ConnectionError(), None, None, None]
        with (
            patch.object(child_session.protocol, "send_message") as send,
            patch.object(child_session.protocol, "read_message") as read,
        ):
            self.assertFalse(self.device.click(200, 80, settlement=True))
            send.assert_not_called()
            read.return_value = ({"error": "game window not found in the child session"}, None)
            self.assertFalse(self.device.click(200, 80, settlement=True))
            read.return_value = ({"error": "click failed: cursor parking"}, None)
            with self.assertRaises(child_session.protocol.AgentError):
                self.device.click(200, 80, settlement=True)
            send.side_effect = ConnectionError("partial write")
            with self.assertRaises(ConnectionError):
                self.device.click(200, 80, settlement=True)
            self.assertEqual(send.call_count, 3)
            self.assertEqual(client.close.call_count, 2)
            client.call.assert_not_called()
            self.assertTrue(self.device.click(200, 80))
            client.call.assert_called_once()

    def test_cancelled_or_expired_handshake_never_dispatches_input(self):
        for action in ("cancel", "partial", "expired", "denied"):
            with self.subTest(action=action):
                cancelled = threading.Event()
                self.clock.monotonic.return_value = 1.0
                self.sock.reset_mock()

                def receive(_size):
                    if action == "cancel":
                        cancelled.set()
                    elif action == "denied":
                        return b'{"ok":false}\n'
                    else:
                        self.clock.monotonic.return_value = 1.25
                    return b'{"ok":' if action == "partial" else b'{"ok":true}\n'

                self.sock.recv.side_effect = receive
                self.assertFalse(self.device.tap_flash_control("lshift", None, 0.08, 0.25, cancelled=cancelled.is_set))
                self.sock.sendall.assert_called_once()
                self.assertEqual(json.loads(self.sock.sendall.call_args.args[0])["cmd"], "hello")

    def test_held_controls_are_preserved_and_lost_reply_does_not_replay(self):
        self.assertTrue(self.device.send_key_down("w"))
        self.assertTrue(self.device.mouse_down(key="right"))
        self.assertFalse(self.device.tap_flash_control("lshift", None, 0.08, 0.25))
        self.assertFalse(self.device.tap_flash_control("mouse_right", "right", 0.08, 0.25))
        self.connect.assert_not_called()
        self.device.send_key_up("w")
        self.device.mouse_up(key="right")
        self.sock.recv.side_effect = [b'{"ok":true}\n', TimeoutError()]
        self.assertFalse(self.device.tap_flash_control("lshift", None, 0.08, 0.25))
        self.connect.assert_called_once()
        hello, tap = [json.loads(c.args[0]) for c in self.sock.sendall.call_args_list]
        self.assertEqual(hello["cmd"], "hello")
        self.assertEqual(
            tap, {"cmd": "flash_tap", "control": "lctrl", "mouse": False, "duration": 0.08, "deadline": 1.25}
        )
        self.sock.recv.side_effect = [b'{"ok":', b"true}\n", b'{"ok":true}\n']
        self.assertTrue(self.device.tap_flash_control("mouse_right", "right", 0.08, 0.25))
        self.assertEqual(
            json.loads(self.sock.sendall.call_args.args[0]),
            {"cmd": "flash_tap", "control": "right", "mouse": True, "duration": 0.08, "deadline": 1.25},
        )

    def test_agent_rejects_busy_unfocused_or_expired_taps_and_always_releases(self):
        # Patch only isolated subclasses so installing the agent never affects other tests.
        self.enterContext(patch.object(agent_server, "Agent", type("Agent", (agent_server.Agent,), {})))
        self.enterContext(patch.object(agent_input, "Input", type("Input", (agent_input.Input,), {})))
        self.enterContext(patch.object(host, "agent_script"))
        self.enterContext(patch.object(agent_server, "_relaunch_elevated"))
        self.enterContext(patch("src.patches.capture_timestamp_patch.install_capture_timestamp_patch"))
        child_session_agent.install_agent_enhancements()
        agent = cast(Any, object.__new__(agent_server.Agent))
        agent.window = SimpleNamespace(hwnd=42)
        agent.input = Mock()
        agent.input._button.return_value = "right"
        agent.input._key.return_value = "lctrl"
        agent._input_lock = threading.Lock()
        clock = self.enterContext(patch.object(child_session_agent, "time"))
        clock.monotonic.side_effect = [1.25, 1.1875, 1.21875, 1.0, 1.0]
        request = {"control": "right", "mouse": True, "duration": 0.08, "deadline": 1.25}
        with agent._input_lock:
            self.assertFalse(agent.handle("flash_tap", request)[0]["ok"])
        agent.input._blocker.return_value = 0
        self.assertFalse(agent.handle("flash_tap", request)[0]["ok"])
        agent.input._blocker.return_value = None
        self.assertFalse(agent.handle("flash_tap", request)[0]["ok"])
        agent.input.mouse.press.assert_not_called()
        self.assertTrue(agent.handle("flash_tap", request)[0]["ok"])
        clock.sleep.assert_called_once_with(0.03125)
        agent.input.mouse.press.assert_called_once_with("right")
        agent.input.mouse.release.assert_called_once_with("right")

        clock.sleep.side_effect = InterruptedError
        with self.assertRaises(InterruptedError):
            agent.handle("flash_tap", {**request, "mouse": False, "control": "lctrl"})
        agent.input.keyboard.press.assert_called_once_with("lctrl")
        agent.input.keyboard.release.assert_called_once_with("lctrl")
        self.assertFalse(agent._input_lock.locked())
