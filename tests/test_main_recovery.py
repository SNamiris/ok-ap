import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
from ok import TaskDisabledException, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.core.base_game_task import BaseGameTask

ROOT = Path(__file__).resolve().parents[1]


class TestUnknownPageEscape(unittest.TestCase):
    """回放真实画面，使用原有页面图、战斗检测和模板，只替换取帧、时钟与输入。"""

    @staticmethod
    def screen(name):
        frame = cv2.imread(str(ROOT / "ok_templates" / f"{name}.png"))
        assert frame is not None
        return frame

    @classmethod
    def setUpClass(cls):
        cls.templates = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        # 过场动画既不在页面图里，也没有可核实的关闭入口。
        cls.unknown = cls.screen("screenshot_20260917_105124")
        cls.main = cls.screen("screenshot_20260918_224930")

    def setUp(self):
        self.backs = []

    def task(self, host=None):
        executor = Mock(feature_set=self.templates, exit_event=None, pause_start=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        task = BaseGameTask(executor, Mock())
        if host is not None:
            vars(task)["queue_context"] = SimpleNamespace(host=host, check=Mock(), recover_page=Mock(return_value=None))
        task.check_resolution = task.info_set = task.sleep = Mock()
        task.active_time = lambda: self.now
        task.back = Mock(side_effect=lambda: self.backs.append(self.now))
        task.click = task.send_key = Mock(side_effect=AssertionError("不应点击或执行其他按键"))
        return task

    def replay(self, task, frames, **kwargs):
        self.now = 0
        sequence = iter(frames)

        def next_frame():
            self.now, frame = next(sequence)
            if isinstance(frame, Exception):
                raise frame
            task.executor.frame = frame
            return frame

        task.next_frame = next_frame
        task.ensure_main(**kwargs)
        self.assertTrue(task._logged_in)

    def main_frames(self, at):
        return [(at + delay, self.main) for delay in (0, 0.8, 1.6)]

    def test_protected_screens_restart_the_wait_and_never_receive_a_second_escape(self):
        dialog = self.screen("0")
        for name in (
            "loading_emblem",
            "screenshot_20260924_233956",  # 无血条，自动战斗未开启
            "screenshot_20260924_235313",  # 战斗托管中
            "login_duplicate",
            "0",  # 同时带确认勾和取消叉
            "screenshot_20260915_215005",
            "screenshot_20260925_124000",
        ):
            with self.subTest(name=name):
                protected = self.screen(name)
                self.backs.clear()
                self.replay(
                    self.task(),
                    [
                        (0, self.unknown),
                        (2.9, protected),
                        (6.2, protected),
                        (7, self.unknown),
                        (9.9, self.unknown),
                        (10.1, self.unknown),
                        (10.2, dialog),
                        (14, dialog),
                        (15, self.unknown),
                        (18.2, self.unknown),
                        *self.main_frames(19),
                    ],
                )
                self.assertEqual(self.backs, [10.1])
                self.assertGreaterEqual(self.now, 19)

    def test_retry_and_next_member_share_one_attempt_until_main_or_a_new_run(self):
        host = self.task()
        host.execution_id = "first"
        stalled = [(0, self.unknown), (3.1, self.unknown), (3.2, self.unknown), (5.1, self.unknown)]
        for _ in range(2):
            with self.assertRaises(WaitFailedException):
                self.replay(self.task(host), stalled, time_out=5)
        self.assertEqual(self.backs, [3.1])
        self.replay(self.task(host), [*stalled, *self.main_frames(6)])
        self.assertEqual(self.backs, [3.1])
        with self.assertRaises(TaskDisabledException):
            self.replay(self.task(host), [*stalled, (6, TaskDisabledException())])
        self.assertEqual(self.backs, [3.1, 3.1])
        host.execution_id = "next"
        self.replay(self.task(host), [*stalled, *self.main_frames(6)])
        self.assertEqual(self.backs, [3.1] * 3)
