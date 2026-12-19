"""Use recorded shop, selection and receipt frames with the actual queue checkout."""

from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.super_queue.model import Member, Plan
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.queue_members import ReviewRequired
from tests.test_daily_queue_adapter import DailyQueueFixture

ROOT = Path(__file__).resolve().parents[1]


def read_image(path):
    frame = cv2.imread(str(ROOT / path))
    assert frame is not None, path
    return frame


def paste(frame, name, x, y):
    crop = read_image(f"tests/fixtures/seed_shop/{name}.jpg")
    height, width = crop.shape[:2]
    frame[y : y + height, x : x + width] = crop
    return frame


class SeedShopTests(DailyQueueFixture):
    def setUp(self):
        super().setUp()
        self.executor.config = config
        self.executor.locale = "en_US"
        self.executor.feature_set = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        self.executor.method.width, self.executor.method.height = 1920, 1080
        self.executor.device_manager.supported_ratio = 16 / 9
        self.seed = task = self.make(SeedShopTask)
        task.click = Mock(return_value=True)
        task.send_key = Mock()
        task.info_set = Mock()
        task.sleep = Mock()
        task._open_shop = Mock()
        task._map_hud = Mock(return_value=True)
        task.is_loading_screen = Mock(return_value=False)
        self.now = 0.0
        self.host.active_time = lambda: self.now

    def replay(self, *, confirmed):
        empty = read_image("ok_templates/seed_shop_list.png")
        batch = read_image("ok_templates/seed_shop_batch.png")
        first = batch.copy()
        first[715:950, 260:450] = empty[715:950, 260:450]
        one = paste(first.copy(), "quantity_one", 1640, 880)
        selection = [empty] * 3 + [one] * 2 + [first] * 2 + [batch] * 2
        if confirmed:
            receipt = paste(np.zeros_like(empty), "receipt", 880, 375)
            checkout = [batch] * 9 + [receipt, receipt, empty, np.zeros_like(empty)]
        else:
            # A changed cart disarms retries, even if the original frame returns.
            checkout = [batch, empty] + [batch] * 30
        frames = iter(selection + checkout)

        def next_frame():
            self.now += 0.5
            return next(frames)

        self.seed.next_frame = next_frame
        settings = {"红茄种子": True, "派派种子": True}
        buy = Member("daily_step", "seed", options={"settings": settings}, retries=2, retry_interval=0)
        self.host.pending_plan = Plan((buy, self.member), repeat=False, production=False)
        return self.host.run()

    def test_checkout_retries_only_an_unchanged_cart_and_needs_a_receipt_to_continue(self):
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed):
                self.child.run.reset_mock()
                self.seed.click.reset_mock()
                self.seed.info_set.reset_mock()
                if confirmed:
                    self.assertEqual(self.replay(confirmed=True).status, "completed")
                    self.seed.info_set.assert_called_once_with("已购买种子", "红茄种子, 派派种子")
                    self.child.run.assert_called_once()
                else:
                    with self.assertRaisesRegex(ReviewRequired, "未确认到账"):
                        self.replay(confirmed=False)
                    self.seed.info_set.assert_not_called()
                    self.child.run.assert_not_called()
                clicks = [c.args[0].center() for c in self.seed.click.call_args_list]
                self.assertEqual(clicks.count((1728, 916)), 2)
                self.assertEqual(clicks.count((1661, 1006)), 3 if confirmed else 1)
