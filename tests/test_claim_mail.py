"""Mailbox claim and optional delete against real UI frames."""

from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.super_queue.model import Member, Plan
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from tests.test_daily_queue_adapter import DailyQueueFixture

ROOT = Path(__file__).resolve().parents[1]


def read_image(path: Path) -> np.ndarray:
    frame = cv2.imread(str(path))
    assert frame is not None, f"无法读取测试样本: {path}"
    return frame


class TestClaimMail(DailyQueueFixture):
    def test_delete_only_after_claim_confirmation_and_stop_on_the_empty_list(self):
        self.executor.feature_set = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        self.executor.method.width, self.executor.method.height = 1920, 1080
        self.executor.device_manager.supported_ratio = 16 / 9
        task = self.make(ClaimDailyTask)
        task.sleep = Mock()
        empty = np.zeros((1080, 1920, 3), np.uint8)
        empty[224:864, 256:832] = read_image(ROOT / "tests/fixtures/mail/empty_list.jpg")
        full = read_image(ROOT / "ok_templates/screenshot_20260925_123443.png")
        claimed = read_image(ROOT / "ok_templates/screenshot_20261129_173024.png")
        confirm = read_image(ROOT / "ok_templates/screenshot_20260925_124000.png")
        for delete in (True, False):
            with self.subTest(delete=delete):
                task.click = Mock()
                task.next_frame = Mock(side_effect=[None, full, claimed, full, full, confirm, None, empty])
                row = Member("daily_step", "mail", options={"settings": {"删除已读邮件": delete}})
                self.host.pending_plan = Plan((row,), repeat=False, production=False)
                self.assertEqual(self.host.run().status, "completed")
                claim, *other = (c.args[0] for c in task.click.call_args_list)
                self.assertEqual(claim.name, "mail_button_claim_all")
                if delete:
                    remove, submit = other
                    self.assertEqual(remove.center(), (468, 826))
                    self.assertEqual(submit.name, "confirm_button_3")
                else:
                    self.assertEqual(other, [])
