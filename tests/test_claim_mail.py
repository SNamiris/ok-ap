import unittest
from pathlib import Path
from unittest.mock import Mock, call

import cv2
import numpy as np
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.page import page_mail, page_shop
from src.tasks.onetime.claim_daily_task import ClaimDailyTask

ROOT = Path(__file__).resolve().parents[1]


def read_image(path: Path) -> np.ndarray:
    frame = cv2.imread(str(path))
    assert frame is not None, f"无法读取测试样本: {path}"
    return frame


class TestClaimMail(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 FeatureSet.__init__ 漏标 str | None
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        # Issue #148 的 1920x1080 截图只保留左侧邮件列表，按原位置回放。
        cls.empty = np.zeros((1080, 1920, 3), np.uint8)
        cls.empty[224:864, 256:832] = read_image(ROOT / "tests/fixtures/mail/empty_list.jpg")
        cls.full = read_image(ROOT / "ok_templates/screenshot_20260925_123443.png")
        cls.claimed = read_image(ROOT / "ok_templates/screenshot_20261129_173024.png")
        cls.confirm = read_image(ROOT / "ok_templates/screenshot_20260925_124000.png")

    def replay(self, *frames, delete=True):
        executor = Mock(feature_set=self.templates, exit_event=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        task = object.__new__(ClaimDailyTask)
        task._executor = executor
        task.config = {"删除已读邮件": delete}
        task.click = Mock()
        task.send_key = Mock()
        task.sleep = Mock()
        sequence = iter(frames)
        elapsed = 0.0

        def next_frame():
            nonlocal elapsed
            elapsed += 0.25
            executor.frame = next(sequence, frames[-1])
            return executor.frame

        task.next_frame = next_frame
        task.active_time = lambda: elapsed
        return task

    def test_empty_mail_skips_claim_and_delete(self):
        for delete in (True, False):
            with self.subTest(delete=delete):
                task = self.replay(self.empty, delete=delete)
                with self.assertNoLogs("src.tasks.onetime.claim_daily_task", level="WARNING"):
                    task.claim_mail()
                task.click.assert_not_called()
                self.assertTrue(task.ui_page_appear(page_mail))

    def test_navigate_from_empty_mail_to_shop(self):
        menu = read_image(ROOT / "ok_templates/screenshot_20261127_221520.png")
        main = read_image(ROOT / "ok_templates/screenshot_20261127_005435.png")
        shop = read_image(ROOT / "ok_templates/screenshot_20261127_171307.png")
        task = self.replay(self.empty, self.empty, menu, main, shop)
        self.assertTrue(task.ui_ensure(page_shop))
        self.assertEqual(task.send_key.call_args_list, [call("esc"), call("esc"), call("f6")])

    def test_deleting_last_mail_finishes_on_empty_list(self):
        task = self.replay(self.full, self.full, self.claimed, self.full, self.full, self.confirm, None, self.empty)
        task.claim_mail()
        claim, delete, confirm = (c.args[0] for c in task.click.call_args_list)
        self.assertEqual(claim.name, "mail_button_claim_all")
        self.assertEqual(delete.center(), (468, 826))
        self.assertEqual(confirm.name, "confirm_button_3")
        self.assertTrue(task.ui_page_appear(page_mail))

    def test_missing_frame_and_unloaded_list_do_not_skip_claim(self):
        loading = self.empty.copy()
        loading[470:570, 390:820] = 235
        task = self.replay(self.full, None, loading, self.full, self.claimed, self.full, delete=False)
        task.claim_mail()
        task.click.assert_called_once()
        self.assertEqual(task.click.call_args.args[0].name, "mail_button_claim_all")

    def test_timeout_continues_without_claim_confirmation(self):
        task = self.replay(self.full, delete=False)
        task.loop = Mock(wraps=task.loop)
        with self.assertLogs("src.tasks.onetime.claim_daily_task", level="WARNING"):
            task.claim_mail()
        task.loop.assert_called_once_with(time_out=5, raise_if_time_out=False)
        self.assertGreater(task.click.call_count, 1)


if __name__ == "__main__":
    unittest.main()
