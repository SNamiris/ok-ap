"""Use recorded shop, selection and receipt frames with the actual queue checkout."""

from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np
from ok import TaskDisabledException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.super_queue.model import Member, Plan
from src.tasks.onetime.seed_shop_task import SeedShopTask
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
    @classmethod
    def setUpClass(cls):
        cls.empty = read_image("ok_templates/seed_shop_list.png")
        cls.batch = read_image("ok_templates/seed_shop_batch.png")
        cls.notice = cv2.resize(read_image("tests/fixtures/home_hatch/raid_notice.png"), (423, 159))
        cls.hud = np.zeros_like(cls.empty)
        cls.first = cls.batch.copy()
        cls.first[715:950, 260:450] = cls.empty[715:950, 260:450]
        cls.one = paste(cls.first.copy(), "quantity_one", 1640, 880)

    def covered(self, frame):
        result = frame.copy()
        result[504:663, :423] = self.notice
        return result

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
        task._map_hud = Mock(return_value=True)
        task.is_loading_screen = lambda frame: isinstance(frame, str) and frame == "loading"
        self.host._recover_bond_level_up = Mock()
        self.now = 0.0
        self.host.active_time = lambda: self.now

    def replay(self, *visits):
        attempts = iter(visits)

        def open_shop():
            frames = iter(next(attempts))

            def next_frame():
                self.now += 0.5
                frame = next(frames)
                if isinstance(frame, Exception):
                    raise frame
                return frame

            self.seed.next_frame = next_frame

        self.seed._open_shop = Mock(side_effect=open_shop)
        settings = {"红茄种子": True, "派派种子": True}
        buy = Member("daily_step", "seed", options={"settings": settings}, retries=len(visits) - 1, retry_interval=0)
        self.host.pending_plan = Plan((buy, self.member), repeat=False, production=False)
        return self.host.run()

    def selection(self):
        return [self.empty] * 3 + [self.one] * 2 + [self.first] * 2 + [self.batch] * 2

    def test_unchanged_cart_retries_dropped_payment_until_receipt(self):
        receipt = paste(self.hud.copy(), "receipt", 880, 375)
        frames = self.selection() + [self.batch] * 9 + [receipt, receipt, self.empty, self.hud]
        self.assertEqual(self.replay(frames).status, "completed")
        self.seed.info_set.assert_called_once_with("已购买种子", "红茄种子, 派派种子")
        self.child.run.assert_called_once()
        clicks = [c.args[0].center() for c in self.seed.click.call_args_list]
        self.assertEqual(clicks.count((1728, 916)), 2)
        self.assertEqual(clicks.count((1661, 1006)), 3)

    def test_notice_blocks_stock_selection_and_payment_but_not_receipt(self):
        # The notice covers two daily limits. Wait for two fresh stock frames,
        # even if the last clear frame before the notice looked identical.
        stock = [self.empty] + [self.covered(self.empty)] * 40 + [self.empty] * 2
        select = [self.empty] * 5 + [None, "loading"] + [self.covered(self.one)] * 24 + self.selection()[3:]
        blocked = self.covered(self.batch)
        receipt = paste(blocked.copy(), "receipt", 880, 375)
        checkout = [blocked] * 34 + [self.batch, blocked] + [self.batch] * 6 + [receipt, self.empty, self.hud]
        clicks = []
        self.seed.click.side_effect = lambda box: clicks.append((self.now, box.center()))
        self.assertEqual(self.replay(stock + select + checkout).status, "completed")
        self.seed.info_set.assert_called_once_with("已购买种子", "红茄种子, 派派种子")
        self.assertEqual(clicks[:3], [(t, clicks[0][1]) for t in (22, 23, 24)])
        self.assertEqual(clicks[3], (37.5, (1728, 916)))
        self.assertEqual([time for time, point in clicks if point == (1661, 1006)], [57.5])

    def test_missing_receipt_retries_member_against_current_stock(self):
        # A changed cart disarms resubmission in the same visit. The queue can
        # still reopen the shop and find both requested seeds already sold out.
        unconfirmed = self.selection() + [self.batch, self.empty] + [self.batch] * 30
        sold_out = paste(self.empty.copy(), "reordered", 90, 250)
        sold_out[980:1020] = self.empty[980:1020]
        outcome = self.replay(unconfirmed, [sold_out, sold_out, sold_out, self.hud])
        self.assertEqual(outcome.status, "completed")
        self.assertFalse(outcome.review)
        self.assertEqual(self.seed._open_shop.call_count, 2)
        self.seed.info_set.assert_called_once_with("未找到可购买的种子", "红茄种子, 派派种子")
        self.child.run.assert_called_once()
        self.assertEqual(sum(c.args[0].center() == (1661, 1006) for c in self.seed.click.call_args_list), 1)

    def test_notice_timeout_only_extends_in_shop_and_never_toggles_batch(self):
        off = paste(self.empty.copy(), "reordered", 90, 250)
        for frame, limit in ((off, 15 + self.seed.NOTICE_GRACE_SECONDS), (self.hud, 15)):
            with self.subTest(limit=limit):
                self.now = 0.0
                result = self.replay([self.covered(frame)] * (2 * limit + 1))
                self.assertEqual(self.now, limit)
                self.assertEqual(result.status, "partial")
                self.assertFalse(result.review)
                self.seed.click.assert_not_called()
                self.seed.send_key.assert_not_called()

    def test_notice_before_payment_rechecks_cart_and_propagates_cancellation(self):
        waiting = self.selection() + [self.covered(self.batch)] * 3
        result = self.replay([*waiting, self.empty, self.batch])
        self.assertEqual(result.status, "partial")
        self.assertFalse(result.review)
        with self.assertRaises(TaskDisabledException):
            self.replay([*waiting, TaskDisabledException()])
        self.seed.info_set.assert_not_called()
        self.assertNotIn((1661, 1006), [c.args[0].center() for c in self.seed.click.call_args_list])
