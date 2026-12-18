"""本机输入的前台检查。所有系统输入均替换为 mock。"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pywintypes
import win32con

from src.interaction import game_interaction, mouse


class GameInputTest(unittest.TestCase):
    def setUp(self):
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
        self.cursor = self.mock(mouse.win32api, "GetCursorPos", return_value=(960, 540))
        self.move = self.mock(mouse.win32api, "SetCursorPos")
        self.mock(mouse.user32, "SetCursorPos")
        self.mock(mouse.user32, "GetCursorPos")
        self.event = self.mock(mouse.user32, "mouse_event")
        self.sleep = self.mock(mouse.time, "sleep")
        self.mock(game_interaction, "Controller")
        window = SimpleNamespace(hwnd=42, top_hwnd=None, visible_monitors=[], get_top_window_cords=lambda x, y: (x, y))
        self.device = game_interaction.GameInteraction(Mock(), window)

    def mock(self, obj, name, **kwargs):
        return self.enterContext(patch.object(obj, name, **kwargs))

    def test_cursor_restore_ignores_win32_error(self):
        self.device._restore_position = (123, 456)
        self.move.side_effect = pywintypes.error(0, "SetCursorPos", "failed")
        with self.assertLogs(game_interaction.__name__, level="DEBUG"):
            self.device._restore_cursor()
        self.move.assert_called_once_with((123, 456))
        self.assertIsNone(self.device._restore_position)

    def test_delayed_activation_and_minimized_restore(self):
        self.fg.side_effect = [99, 99, 42, 42]
        self.mock(mouse.win32gui, "IsIconic", return_value=True)
        show = self.mock(mouse.win32gui, "ShowWindow")
        with patch("src.patches.window_capture_patch.reset_restored_wgc") as reset:
            self.assertTrue(mouse.ensure_foreground(42))
        reset.assert_called_once_with(42)
        show.assert_called_once_with(42, win32con.SW_RESTORE)
        self.activate.assert_called_once_with(42)

    def test_foreground_fast_path_and_loss_during_settle(self):
        self.assertTrue(mouse.ensure_foreground(42))
        self.activate.assert_not_called()
        self.sleep.assert_not_called()
        self.fg.side_effect = [99, 42, 99]
        with self.assertRaises(mouse.InputFocusError):
            self.device.send_key("w")
        self.device.keyboard.press.assert_not_called()

    def test_failed_activation_suppresses_every_new_input(self):
        self.fg.return_value = 99
        callback = Mock()
        for action in (
            lambda: self.device.send_key("w"),
            lambda: self.device.click(1, 2),
            lambda: self.device.right_click(1, 2),
            lambda: self.device.click(key="middle"),
            lambda: self.device.scroll(1, 2, 1),
            lambda: self.device.swipe(1, 2, 3, 4),
            lambda: self.device.input_text("abc"),
            lambda: mouse.click_down(42, 1, 2),
            lambda: mouse.run_at_window_pos(42, callback, 1, 2),
            lambda: mouse.run_in_window(42, callback),
        ):
            with self.assertRaises(mouse.InputFocusError):
                action()
        self.assertFalse(mouse.active_and_send_mouse_delta(42))
        self.device.keyboard.press.assert_not_called()
        self.post.assert_not_called()
        self.move.assert_not_called()
        self.event.assert_not_called()
        callback.assert_not_called()

    def test_passive_key_and_camera_never_steal_focus_but_release_still_works(self):
        self.assertTrue(self.device.send_key_down("w", activate=False))
        self.fg.return_value = 99
        self.assertFalse(self.device.send_key_down("a", activate=False))
        self.assertFalse(mouse.active_and_send_mouse_delta(42, activate=False))
        self.device.send_key_up("w")
        self.device.keyboard.press.assert_called_once()
        self.device.keyboard.release.assert_called_once()
        self.activate.assert_not_called()
        self.event.assert_not_called()

    def test_real_click_rechecks_focus_and_pointer_after_wait(self):
        callback = Mock()
        self.hit.return_value = 99
        with self.assertRaises(mouse.InputFocusError):
            mouse.run_at_window_pos(42, callback, 960, 540)
        self.hit.return_value = 42
        self.fg.side_effect = [42, 99, 99]
        with self.assertRaises(mouse.InputFocusError):
            mouse.run_at_window_pos(42, callback, 960, 540)
        callback.assert_not_called()

    def test_middle_accepts_locked_center_and_releases_after_focus_loss(self):
        self.cursor.return_value = (959, 539)
        self.device.mouse_down(key="middle")
        self.fg.return_value = 99
        self.device.mouse_up(key="middle")
        self.assertEqual([c.args[0] for c in self.event.call_args_list], [0x20, 0x40])

    def test_exit_releases_physical_inputs_once_and_does_not_target_new_window(self):
        self.device.send_key_down("w")
        self.device.send_key_down("w")
        self.device.mouse_down(key="left")
        self.device.mouse_down(key="middle")
        self.device.hwnd_window.hwnd = 73
        self.post.reset_mock()
        self.move.reset_mock()
        self.device.release_inputs()
        self.device.on_destroy()
        self.assertFalse(self.device.send_key_down("a"))
        self.assertFalse(self.device.mouse_down(key="right"))
        self.device.keyboard.release.assert_called_once()
        self.assertEqual([c.args[0] for c in self.event.call_args_list], [0x20, 0x40])
        self.assertFalse(self.device._pressed_keys)
        self.assertFalse(self.device._held_buttons)
        self.post.assert_not_called()
        self.move.assert_not_called()
        self.activate.assert_not_called()

    def test_cancelled_launch_releases_held_button_on_original_window(self):
        self.device.mouse_down(key="right")
        self.fg.return_value = 99
        self.device.on_destroy()
        self.assertEqual(
            [c.args[1] for c in self.post.call_args_list], [win32con.WM_RBUTTONDOWN, win32con.WM_RBUTTONUP]
        )
        self.activate.assert_not_called()

    def test_interrupted_drag_releases_original_left_button_without_refocusing(self):
        def lose_focus(hwnd, msg, flags, pos):
            if msg == win32con.WM_LBUTTONDOWN:
                self.fg.return_value = 99

        self.post.side_effect = lose_focus
        with self.assertRaises(mouse.InputFocusError):
            self.device.swipe(20, 30, 60, 70)
        self.move.assert_any_call((20, 30))
        self.assertEqual(
            [c.args[1] for c in self.post.call_args_list],
            [win32con.WM_MOUSEMOVE, win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP],
        )
        self.activate.assert_not_called()

    def test_focus_loss_interrupts_text_and_relative_movement(self):
        self.fg.side_effect = [42, 42, 99]
        with self.assertRaises(mouse.InputFocusError):
            self.device.input_text("ab")
        self.assertEqual(self.post.call_args_list, [call(42, win32con.WM_CHAR, ord("a"), 0)])
        self.fg.side_effect = [42, 42, 99]
        self.assertFalse(mouse.active_and_send_mouse_delta(42, dx=8, dy=0, steps=2))
        self.event.assert_called_once()
