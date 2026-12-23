"""本机输入的前台检查。所有系统输入均替换为 mock。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import win32con

from src.interaction import game_interaction, mouse
from src.interaction.key import InputReleaseError
from src.interaction.key_mapping import KeyMapping


class GameInputTest(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "mapping.json"
        KeyMapping(path).save({"w": "s"})
        self.enterContext(patch.object(game_interaction, "key_mapping", KeyMapping(path)))
        self.fg = self.mock(mouse.win32gui, "GetForegroundWindow", return_value=42)
        self.activate = self.mock(mouse.win32gui, "SetForegroundWindow")
        self.mock(mouse.win32gui, "IsWindow", return_value=True)
        self.mock(mouse.win32gui, "IsIconic", return_value=False)
        self.mock(mouse.win32gui, "IsWindowVisible", return_value=True)
        self.mock(mouse.win32gui, "GetClientRect", return_value=(0, 0, 1920, 1080))
        self.mock(mouse.win32gui, "ClientToScreen", side_effect=lambda _, p: p)
        self.mock(mouse.win32gui, "ScreenToClient", side_effect=lambda _, p: p)
        self.hit = self.mock(mouse.win32gui, "WindowFromPoint", return_value=42)
        self.mock(mouse.win32gui, "IsChild", return_value=False)
        self.post = self.mock(mouse.win32gui, "PostMessage")
        self.mock(mouse.win32api, "GetCursorPos", return_value=(960, 540))
        self.move = self.mock(mouse.win32api, "SetCursorPos")
        self.mock(mouse.user32, "SetCursorPos")
        self.mock(mouse.user32, "GetCursorPos")
        self.event = self.mock(mouse.user32, "mouse_event")
        self.mock(mouse.time, "sleep")
        self.mock(game_interaction, "Controller")
        window = SimpleNamespace(hwnd=42, top_hwnd=None, visible_monitors=[], get_top_window_cords=lambda x, y: (x, y))
        self.device = game_interaction.GameInteraction(Mock(), window)

    def mock(self, obj, name, **kwargs):
        return self.enterContext(patch.object(obj, name, **kwargs))

    def test_hover_click_keeps_cursor_without_changing_later_clicks(self):
        self.device.click(1510, 46, keep_cursor=True)
        self.move.assert_called_once_with((1510, 46))
        self.device.click(200, 80)
        self.move.assert_called_with((960, 540))

    def test_failed_activation_suppresses_every_new_input(self):
        self.fg.return_value = 99
        callback = Mock()
        for name, action in (
            ("key", lambda: self.device.send_key("w")),
            ("left", lambda: self.device.click(1, 2)),
            ("right", lambda: self.device.right_click(1, 2)),
            ("middle", lambda: self.device.click(key="middle")),
            ("scroll", lambda: self.device.scroll(1, 2, 1)),
            ("swipe", lambda: self.device.swipe(1, 2, 3, 4)),
            ("text", lambda: self.device.input_text("abc")),
            ("down", lambda: mouse.click_down(42, 1, 2)),
            ("position", lambda: mouse.run_at_window_pos(42, callback, 1, 2)),
            ("window", lambda: mouse.run_in_window(42, callback)),
        ):
            with self.subTest(action=name):
                with self.assertRaises(mouse.InputFocusError) as caught:
                    action()
                self.assertEqual(caught.exception.hwnd, 42)
                self.assertTrue(caught.exception.activate)
        self.assertFalse(mouse.active_and_send_mouse_delta(42))
        self.device.keyboard.press.assert_not_called()
        self.post.assert_not_called()
        self.move.assert_not_called()
        self.event.assert_not_called()
        callback.assert_not_called()

    def test_obstructed_pointer_allows_only_passive_recheck(self):
        self.hit.return_value = 99
        callback = Mock()
        with self.assertRaises(mouse.InputFocusError) as caught:
            mouse.run_at_window_pos(42, callback, 960, 540)
        self.assertEqual(caught.exception.hwnd, 42)
        self.assertFalse(caught.exception.activate)
        callback.assert_not_called()

    def test_strict_cleanup_balances_shared_outputs_without_reactivation(self):
        for key in ("w", "w", "s"):
            self.device.send_key_down(key)
        self.device.mouse_down(20, 30)
        self.assertTrue(self.device.has_held_inputs)
        self.fg.return_value = 99
        self.device.release_held_inputs()
        self.device.release_held_inputs()
        self.assertFalse(self.device.has_held_inputs)
        self.device.keyboard.release.assert_called_once_with(self.device.keyboard.press.call_args_list[0].args[0])
        self.assertEqual([c.args[1] for c in self.post.call_args_list].count(win32con.WM_LBUTTONUP), 1)
        self.activate.assert_not_called()

    def test_strict_cleanup_retains_only_failed_releases_and_disconnect_remains_best_effort(self):
        for key in ("w", "a"):
            self.device.send_key_down(key)
        self.device.mouse_down(key="right")
        self.device.keyboard.release.side_effect = [OSError("stuck a"), None, OSError("still stuck a")]
        self.post.side_effect = OSError("stuck mouse")
        with self.assertRaises(InputReleaseError):
            self.device.release_held_inputs()
        self.assertTrue(self.device.has_held_inputs)
        self.assertEqual(list(self.device._pressed_keys), ["a"])
        self.assertEqual(list(self.device._held_buttons), ["right"])
        with self.assertLogs(game_interaction.logger, level="ERROR") as logged:
            self.device.release_inputs()
        self.assertEqual(len(logged.records), 2)
        self.assertFalse(self.device.has_held_inputs)
        self.activate.assert_not_called()

    def test_strict_cleanup_does_not_send_button_up_to_a_replacement_window(self):
        self.device.mouse_down(key="right")
        self.device.hwnd_window.hwnd = 99
        with self.assertRaises(InputReleaseError):
            self.device.release_held_inputs()
        self.assertTrue(self.device.has_held_inputs)
        self.assertEqual(self.post.call_count, 1)
        self.device.release_inputs()
        self.assertFalse(self.device.has_held_inputs)
        self.assertEqual(self.post.call_count, 1)

    def test_flash_mouse_releases_after_focus_loss_without_reactivating(self):
        self.assertTrue(self.device.mouse_down(key="right", activate=False))
        self.assertFalse(self.device.mouse_down(key="right", activate=False))
        self.fg.return_value = 99
        self.device.mouse_up(key="right")
        with self.assertRaises(mouse.InputFocusError):
            self.device.mouse_down(key="right", activate=False)
        self.assertEqual(
            [(c.args[0], c.args[1]) for c in self.post.call_args_list],
            [(42, win32con.WM_RBUTTONDOWN), (42, win32con.WM_RBUTTONUP)],
        )
        self.activate.assert_not_called()
        self.move.assert_not_called()

    def test_interrupted_drag_and_held_key_release_without_refocusing(self):
        self.assertTrue(self.device.send_key_down("w", activate=False))
        output = self.device.keyboard.press.call_args.args[0]
        self.assertEqual(output.vk, ord("S"))

        def lose_focus(hwnd, msg, flags, pos):
            if msg == win32con.WM_LBUTTONDOWN:
                self.fg.return_value = 99

        self.post.side_effect = lose_focus
        with self.assertRaises(mouse.InputFocusError):
            self.device.swipe(20, 30, 60, 70)
        self.move.assert_any_call((20, 30))
        self.assertEqual(
            [(c.args[0], c.args[1]) for c in self.post.call_args_list],
            [(42, win32con.WM_MOUSEMOVE), (42, win32con.WM_LBUTTONDOWN), (42, win32con.WM_LBUTTONUP)],
        )
        self.assertFalse(self.device.send_key_down("a", activate=False))
        self.assertFalse(mouse.active_and_send_mouse_delta(42, activate=False))
        self.device.release_inputs()
        self.device.on_destroy()
        self.device.keyboard.press.assert_called_once()
        self.device.keyboard.release.assert_called_once_with(output)
        self.assertFalse(self.device.send_key_down("a"))
        self.assertFalse(self.device.mouse_down(key="right"))
        self.event.assert_not_called()
        self.activate.assert_not_called()
