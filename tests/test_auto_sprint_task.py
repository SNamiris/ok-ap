"""模拟物理 Shift 和定时回调，不安装系统钩子。"""

from types import SimpleNamespace
from unittest.mock import call, patch

import win32con
from ok import ExitEvent
from pynput.keyboard import Key, KeyCode

from src.tasks.trigger import auto_sprint_task as sprint
from tests.test_super_queue_host import QueueFixture


class TestAutoSprintTask(QueueFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("ok.task.task.communicate"))
        self.enterContext(patch.object(sprint.key_mapping, "_bindings", {}))
        self.enterContext(patch.object(sprint, "KEY_DOWN_SECONDS", 0))
        self.clock = self.enterContext(patch.object(sprint, "monotonic", return_value=0.0))
        self.post = self.enterContext(patch.object(sprint, "Handler")).return_value.post
        self.foreground = self.enterContext(patch.object(sprint.win32gui, "GetForegroundWindow", return_value=42))
        self.keys = self.enterContext(patch.object(sprint, "Controller")).return_value
        listener = self.enterContext(patch.object(sprint.keyboard, "Listener"))
        listener.return_value.is_alive.return_value = True
        self.executor.exit_event = ExitEvent()
        self.executor.device_manager.hwnd_window.hwnd = 42
        task = sprint.AutoSprintTask(self.executor, self.app)
        task.config = dict(task.default_config)
        self.addCleanup(task.on_destroy)
        task.enable()
        self.key = listener.call_args.kwargs["win32_event_filter"]

    def advance(self):
        self.post.assert_called_once()
        pending = self.post.call_args
        self.post.reset_mock()
        self.clock.return_value += pending.kwargs["delay"]
        pending.args[0]()

    def test_focus_loss_cancels_sprints_until_a_new_physical_hold(self):
        shift = SimpleNamespace(vkCode=win32con.VK_LSHIFT, flags=0, scanCode=0)
        self.key(win32con.WM_KEYDOWN, shift)
        self.keys.press.assert_not_called()
        self.advance()
        self.assertEqual(self.clock.return_value, 0.5)
        self.advance()
        one = KeyCode.from_vk(ord("1"))
        self.assertEqual(
            self.keys.mock_calls,
            [
                call.release(Key.shift_l),
                call.press(one),
                call.release(one),
                call.press(Key.shift_l),
                call.release(Key.shift_l),
            ],
        )
        self.foreground.return_value = 99
        self.advance()
        self.foreground.return_value = 42
        self.key(win32con.WM_KEYDOWN, shift)
        self.post.assert_not_called()
        self.assertEqual(self.keys.press.call_count, 2)
        self.key(win32con.WM_KEYUP, shift)
        self.key(win32con.WM_KEYDOWN, shift)
        self.advance()
        self.keys.release.assert_called_with(one)
        self.assertEqual(self.keys.press.call_count, 3)
        self.key(win32con.WM_KEYUP, shift)
        self.advance()
        self.post.assert_not_called()
        self.assertEqual(self.keys.press.call_count, 3)
