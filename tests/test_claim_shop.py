"""Only the free card and the matching free detail permit a shop claim."""

import itertools
from unittest.mock import Mock

import cv2
import numpy as np
from ok.feature.Box import relative_box
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.super_queue.model import Member, Plan
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from tests.test_daily_queue_adapter import DailyQueueFixture

SHOP = {FeatureList.shop_check, FeatureList.shop_click_1_check}
CARD = (981, 366, 1182, 410)
CONFIRM = (1004, 652, 1385, 704)
YELLOW = (100, 211, 244)
BROWN = (28, 53, 77)
PAID = (49, 47, 47)


def draw_button(frame, rect, face, ink, glyphs):
    left, top, right, bottom = rect
    cv2.rectangle(frame, (left, top), (right, bottom), YELLOW, -1)
    cv2.rectangle(frame, (left + 2, top + 2), (right - 2, bottom - 2), face, -1)
    cx, cy = (left + right) // 2, (top + bottom) // 2
    for i in range(glyphs):
        x = cx - (19 * glyphs - 4) // 2 + 19 * i
        cv2.rectangle(frame, (x, cy - 8), (x + 14, cy + 8), ink, 2)
        cv2.line(frame, (x, cy), (x + 14, cy), ink, 2)


class TestClaimShop(DailyQueueFixture):
    def setUp(self):
        super().setUp()
        self.task = self.make(ClaimDailyTask)
        self.task.box_of_screen = lambda *coords: relative_box(1920, 1080, *coords)
        self.task.sleep = Mock()
        self.task.scroll = Mock()
        self.templates = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        self.empty = np.full((1080, 1920, 3), 240, np.uint8)
        self.shop = self.empty.copy()
        for feature, x, y in (
            (FeatureList.shop_limited_tab_icon, 1387, 131),
            (FeatureList.shop_click_2_check, 1459, 166),
        ):
            patch = self.templates.get_feature_by_name(self.shop, feature).mat
            height, width = patch.shape[:2]
            self.shop[y : y + height, x : x + width] = patch[:, :, :3]

    def replay(self, scenes):
        task = self.task
        task.click = Mock(return_value=True)
        frames = itertools.chain(scenes, itertools.repeat(scenes[-1]))
        features = set()
        now = 0.0

        def next_frame():
            nonlocal features, now
            now += 0.25
            features, frame = next(frames)
            return frame

        def find_one(feature, **kwargs):
            if feature in (FeatureList.shop_limited_tab_icon, FeatureList.shop_click_2_check):
                hits = self.templates.find_one_feature(kwargs.pop("frame"), feature, limit=1, **kwargs)
                return hits[0] if hits else None
            return True if feature in features else None

        def close_detail(_key):
            nonlocal frames
            frames = itertools.repeat((SHOP, self.shop))

        self.host.active_time = lambda: now
        task.next_frame = next_frame
        task.find_one = find_one
        task._main_button_visible = lambda frame: FeatureList.char_button in features
        task.is_loading_screen = lambda frame: FeatureList.loading_emblem in features
        task.send_key = Mock(side_effect=close_detail)
        self.host.pending_plan = Plan((Member("daily_step", "shop"),), repeat=False, production=False)
        self.assertEqual(self.host.run().status, "completed")
        return [action.args[0].center() for action in task.click.call_args_list]

    def test_only_a_free_card_and_free_detail_can_reach_the_reward(self):
        for card, detail, glyphs in ((PAID, YELLOW, 4), (YELLOW, YELLOW, 0), (YELLOW, PAID, 4), (YELLOW, YELLOW, 6)):
            with self.subTest(card=card, detail=detail, glyphs=glyphs):
                listing, popup = self.shop.copy(), self.empty.copy()
                draw_button(listing, CARD, card, BROWN, glyphs)
                draw_button(listing, CONFIRM, YELLOW, BROWN, 4)
                draw_button(popup, CONFIRM, detail, BROWN, 4)
                scenes = [(SHOP, listing)] * 2
                if card == YELLOW and glyphs:
                    scenes.append((set(), popup))
                    if detail == YELLOW:
                        scenes.extend(
                            [
                                ({FeatureList.loading_emblem}, self.empty),
                                ({FeatureList.claim_popup}, self.empty),
                                (SHOP, self.shop),
                            ]
                        )
                clicks = self.replay(scenes)
                if card != YELLOW or not glyphs:
                    self.assertEqual(clicks, [])
                elif detail != YELLOW:
                    self.assertEqual(len(clicks), 1)
                    self.task.send_key.assert_called_once_with("esc")
                else:
                    first, confirm, reward = clicks
                    for (x, y), (left, top, right, bottom) in ((first, CARD), (confirm, CONFIRM)):
                        self.assertTrue(left < x < right and top < y < bottom)
                    self.assertEqual(reward, self.task.safe_box.center())
                    self.task.send_key.assert_not_called()
