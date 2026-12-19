"""从真实剧情画面验证复选框反馈和弹窗确认。"""

from pathlib import Path
from unittest.mock import Mock

import cv2
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.tasks.trigger.skip_dialog_task import SkipDialogTask
from tests.test_super_queue_host import QueueFixture


def screenshot(stamp):
    path = Path(__file__).resolve().parents[1] / "ok_templates" / f"screenshot_{stamp}.png"
    image = cv2.imread(str(path))
    assert image is not None, path
    return image


class TestSkipDialogTask(QueueFixture):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
        cls.features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])

    def task_for(self, frame, frames):
        captures = iter(frames)
        now = 0.0

        def capture():
            nonlocal now
            now += 0.25
            return next(captures)

        executor = self.executor
        executor.frame = frame
        executor.feature_set = self.features
        executor.debug = False
        executor.method.height, executor.method.width = frame.shape[:2]
        executor.device_manager.supported_ratio = 16 / 9
        task = SkipDialogTask(executor, self.app)
        task.config = dict(task.default_config)
        task.click = Mock()
        task.active_time = lambda: now
        task.next_frame = capture
        return task

    def test_skip_retries_only_visible_story_controls_and_requires_a_checked_box(self):
        popup = screenshot("20261126_123546")
        confirmed = screenshot("20261126_123650")
        summary = screenshot("20261217_231321")
        unchecked = summary.copy()
        # 日服的复选框位置比国服靠左。
        unchecked[705:735, 1097:1127] = screenshot("20261217_230959")[705:735, 1164:1194]
        prompt = "是否确认跳过本段剧情？"
        popup_actions = [FeatureList.dialog_remember_uncheck, FeatureList.confirm_button_2]
        summary_actions = [FeatureList.story_remember_uncheck] * 3 + ["skip_story"]

        for page, text, response, expected in (
            (popup, prompt, [None, confirmed], popup_actions),
            (popup, "是否确认退出游戏？", [None, confirmed], []),
            (unchecked, "", [None, summary] + [confirmed] * 5, summary_actions),
            (unchecked, "", [None] + [unchecked] * 20, None),
        ):
            with self.subTest(prompt=text, timeout=expected is None):
                frames = [page] * (1 if text else 6) + response + [None] * 20
                task = self.task_for(page, frames)
                task.ocr = Mock(side_effect=lambda *, match, **kw: [p for p in match if p.search(text)])
                task.run()
                clicks = [c.args[0] for c in task.click.call_args_list]
                actions = [c.name for c in clicks]
                if not text:
                    task.ocr.assert_not_called()
                    self.assertEqual(clicks[0].center(), (1112, 720))
                if expected is None:
                    self.assertEqual(task.active_time(), 5)
                    self.assertGreater(len(actions), 3)
                    self.assertEqual(set(actions), {FeatureList.story_remember_uncheck})
                else:
                    self.assertEqual(actions, expected)
