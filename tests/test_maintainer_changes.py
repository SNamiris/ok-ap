"""维护者 CHANGES_REQUESTED 要求的回归测试。

覆盖：星结关闭 E 键 / 监听失败时任务列表可直接启用。
（强制窗口脱战宽限一条针对 PR 分支的上游逻辑，在 PR 分支上补测试。）
"""

import unittest
from unittest.mock import MagicMock

from src.tasks.trigger.star_link_assist_task import E_TOGGLE_KEY, StarLinkAssistTask


class StarLinkFallbackTest(unittest.TestCase):
    """关闭 E 快捷键 / 监听失败时，任务列表可直接控制。"""

    def _task(self, toggle_enabled):
        task = StarLinkAssistTask.__new__(StarLinkAssistTask)
        task.config = {E_TOGGLE_KEY: toggle_enabled}
        task.default_config = {E_TOGGLE_KEY: True}
        task._armed = False
        task._streak = 0
        task._e_input = None
        return task

    def test_e_key_disabled_allows_task_list_start(self):
        task = self._task(False)
        self.assertTrue(task.is_armed(), "关闭 E 键后应视为已武装，任务列表启用即工作")

    def test_listener_failed_allows_task_list_start(self):
        task = self._task(True)  # 快捷键开着
        task._e_input = None  # 但监听启动失败
        self.assertTrue(task.is_armed(), "监听失败时应退回任务列表直接控制")

    def test_normal_shortcut_requires_e(self):
        task = self._task(True)
        listener = MagicMock()
        listener.is_alive.return_value = True
        task._e_input = listener
        self.assertFalse(task.is_armed(), "快捷键正常时仍应先待机等 E")
        task.arm()
        self.assertTrue(task.is_armed())


if __name__ == "__main__":
    unittest.main()
