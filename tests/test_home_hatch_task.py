import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, call

import cv2
import numpy as np
from ok import Box, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.data.page import page_home, page_main
from src.home.hatch import HatchClaimFailed, HatchCollector
from src.tasks.onetime.home_hatch_task import HomeHatchTask

ROOT = Path(__file__).resolve().parents[1]


def _read(name):
    frame = cv2.imread(str(ROOT / name))
    assert frame is not None, name
    return frame


class HatchClaimTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 允许拆分模板不传 COCO。
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        cls.queue = cv2.resize(_read("ok_templates/home_hatch_claim.png"), (1280, 720))
        cls.result = cv2.resize(_read("ok_templates/home_hatch_result.png"), (1280, 720))
        cls.grid = cv2.resize(_read("ok_templates/home_hatch_list.png"), (1280, 720))
        cls.empty = cls.queue.copy()
        cls.empty[355:396, 273:312] = 0
        cls.transition = np.zeros_like(cls.queue)
        # #269 报告 14:56:12 的两个局部样本。通知可以遮住领取区，也可能只有倒计时仍可见。
        cls.notice = cls.queue.copy()
        cls.notice[336:442, :282] = _read("tests/fixtures/home_hatch/raid_notice.png")
        cls.raid = cls.transition.copy()
        cls.raid[544:616, 752:1088] = _read("tests/fixtures/home_hatch/raid_buttons.png")

    def setUp(self):
        executor = Mock(feature_set=self.templates, pause_start=None)
        executor.method.width, executor.method.height = 1280, 720
        executor.device_manager.supported_ratio = 16 / 9
        self.task = HomeHatchTask(executor, Mock(tr=str))
        self.collector = HatchCollector(self.task)
        self.actions = []
        self.tick = 0
        self.task.active_time = lambda: self.tick
        self.task.sleep = Mock()
        self.task.click_box = self.click_box = Mock(
            side_effect=lambda box, **kw: self.actions.append((self.tick, box.name))
        )
        self.task.click = Mock(side_effect=lambda x, y, **kw: self.actions.append((self.tick, (x, y))))
        self.task.send_key = Mock(side_effect=lambda key, **kw: self.actions.append((self.tick, key)))

    def replay(self, *frames):
        stream = iter(frames)

        def next_frame():
            self.tick += 1
            self.task.executor.frame = next(stream)
            return self.task.executor.frame

        self.task.next_frame = next_frame

    def test_visits_station_once_across_book_animation_and_returns_to_main(self):
        home = cv2.resize(_read("ok_templates/screenshot_20261127_220754.png"), (1280, 720))
        self.replay(
            home,
            home,
            self.grid,
            self.grid,
            self.grid,
            self.transition,
            self.queue,
            self.queue,
            self.grid,
            self.grid,
            home,
        )
        task = self.task
        self.collector.MAX_BUILDINGS = 1
        task.executor.exit_event.is_set.return_value = False
        task.ui_ensure = Mock(return_value=True)
        self.collector.process_building = Mock()
        self.collector.run()
        self.collector.process_building.assert_called_once_with()
        self.assertEqual(
            self.actions, [(2, FeatureList.home_building_manage), (5, "hatch_station"), (8, "esc"), (10, "esc")]
        )
        self.assertEqual(task.ui_ensure.call_args_list, [call(page_home), call(page_main)])

    def test_missing_grid_after_exit_does_not_repeat_escape_or_start_navigation(self):
        self.replay(None, *([self.transition] * 4))
        self.task.ui_ensure = Mock()
        with self.assertRaises(WaitFailedException):
            self.collector.nav.close()
        self.assertEqual(self.actions, [])
        self.task.ui_ensure.assert_not_called()

    def test_notice_and_both_challenge_buttons_scale_with_game(self):
        one_button = self.raid.copy()
        one_button[:, 920:] = 0
        for size in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
            with self.subTest(size=size):
                self.task.executor.method.width, self.task.executor.method.height = size
                self.assertTrue(self.collector._notice_visible(cv2.resize(self.notice, size)))
                self.assertFalse(self.collector._notice_visible(cv2.resize(self.queue, size)))
                self.assertTrue(self.collector._challenge_visible(cv2.resize(self.raid, size)))
                self.assertFalse(self.collector._challenge_visible(cv2.resize(one_button, size)))
                self.assertFalse(self.collector._challenge_visible(cv2.resize(self.result, size)))

    def test_waits_for_baskets_after_opening_and_after_returning_from_result(self):
        self.replay(
            self.empty,
            self.empty,
            self.queue,
            self.result,
            self.empty,
            self.empty,
            self.empty,
            self.queue,
            self.result,
            *([self.empty] * 4),
        )
        self.collector.process_building()
        self.assertEqual(
            self.actions,
            [(3, "home_hatch_collect"), (4, (0.5, 0.93)), (8, "home_hatch_collect"), (9, (0.5, 0.93))],
        )

    def test_frame_gap_cannot_confirm_empty_queue(self):
        self.replay(self.empty, self.empty, self.queue, self.result, *([self.empty] * 4))
        self.task.active_time = lambda: self.tick + (3 if self.tick >= 2 else 0)
        self.collector.process_building()
        self.assertEqual(self.actions, [(3, "home_hatch_collect"), (4, (0.5, 0.93))])

    def test_animated_basket_matches_without_clicking_cancel_icons(self):
        # 实机打开孵化桩 0.27 秒后，篮子还在摆动，1080p 彩色匹配仅约 0.70。
        queue = cv2.resize(_read("ok_templates/home_hatch_claim.png"), (1920, 1080))
        queue[540:594, 408:468] = _read("tests/fixtures/home_hatch/animated_basket.png")
        for size in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
            with self.subTest(size=size):
                self.task.executor.method.width, self.task.executor.method.height = size
                self.actions.clear()
                self.tick = 0
                empty = cv2.resize(self.empty, size)
                self.replay(cv2.resize(queue, size), cv2.resize(self.result, size), *([empty] * 4))
                self.collector.process_building()
                self.assertEqual(self.actions, [(1, "home_hatch_collect"), (2, (0.5, 0.93))])
                x, y = self.click_box.call_args.args[0].center()
                self.assertAlmostEqual(x * 1920 / size[0], 439, delta=3)
                self.assertAlmostEqual(y * 1080 / size[1], 566, delta=3)

    def test_third_claim_recovers_from_raid_and_waits_out_notice(self):
        self.replay(
            self.queue,
            self.result,
            self.queue,
            self.queue,
            self.result,
            self.queue,
            self.queue,
            self.raid,
            self.raid,
            None,
            self.transition,
            self.notice,
            self.notice,
            self.queue,
            self.result,
            self.empty,
            self.empty,
            self.empty,
            self.empty,
        )
        self.collector.process_building()
        self.assertEqual(
            self.actions,
            [
                (1, "home_hatch_collect"),
                (2, (0.5, 0.93)),
                (4, "home_hatch_collect"),
                (5, (0.5, 0.93)),
                (7, "home_hatch_collect"),
                (8, "esc"),
                (9, "esc"),
                (14, "home_hatch_collect"),
                (15, (0.5, 0.93)),
            ],
        )

    def test_notice_blocks_visible_basket_and_does_not_count_as_empty(self):
        notice = self.notice.copy()
        notice[:, 272:] = self.queue[:, 272:]
        self.replay(*([self.notice] * 15), notice, self.queue, self.result, *([self.empty] * 4))
        self.collector.process_building()
        self.assertEqual(self.actions, [(17, "home_hatch_collect"), (18, (0.5, 0.93))])

    def test_persistent_notice_cannot_extend_claim_indefinitely(self):
        self.replay(*([self.notice] * 45))
        with self.assertRaises(HatchClaimFailed):
            self.collector.process_building()
        self.assertEqual(self.actions, [])

    def test_no_result_limits_retries_to_same_slot_and_preserves_timeout(self):
        other_slot = self.empty.copy()
        other_slot[421:462, 273:312] = self.queue[355:396, 273:312]
        self.replay(self.queue, other_slot, *([self.queue] * 12))
        with self.assertRaises(HatchClaimFailed):
            self.collector.process_building()
        self.assertEqual(self.actions, [(i, "home_hatch_collect") for i in range(1, 12) if i != 2])
        self.assertLessEqual(self.tick, 12)

    def test_retry_only_on_queue_and_only_close_a_visible_result(self):
        self.replay(
            self.queue,
            None,
            self.transition,
            self.queue,
            self.result,
            self.transition,
            self.empty,
            self.empty,
            self.empty,
            self.empty,
        )
        self.collector.process_building()
        self.assertEqual(self.actions, [(1, "home_hatch_collect"), (4, "home_hatch_collect"), (5, (0.5, 0.93))])

    def test_claim_stops_after_four(self):
        self.replay(*([self.queue, self.result, self.queue] * 4))
        self.collector.process_building()
        self.assertEqual([action for _, action in self.actions], ["home_hatch_collect", (0.5, 0.93)] * 4)

    def test_unconfirmed_claim_only_retries_escape_while_raid_is_visible(self):
        self.replay(self.queue, *([self.empty] * 4), *([self.raid] * 45))
        with self.assertRaises(HatchClaimFailed):
            self.collector.process_building()
        self.assertEqual(self.actions, [(1, "home_hatch_collect"), *[(i, "esc") for i in range(6, 17)]])

    def test_exit_to_grid_discards_old_positions_and_rescans_only_once(self):
        self.task.ui_ensure = Mock(return_value=True)
        self.collector.nav.open = Mock()
        self.collector.nav.cards = Mock(return_value={(0, 0): Box(30, 30, 50, 50)})
        self.replay(*([self.grid, self.queue, self.raid, self.grid] * 2))
        with self.assertRaises(HatchClaimFailed):
            self.collector.run()
        self.assertEqual(self.collector.nav.cards.call_count, 2)
        self.task.ui_ensure.assert_not_called()
        self.assertEqual(self.actions, [(2, "home_hatch_collect"), (3, "esc"), (6, "home_hatch_collect"), (7, "esc")])


class HomeHatchTaskTest(unittest.TestCase):
    def test_one_frame_finds_repeated_stations_and_preserves_empty_cells(self):
        task = HomeHatchTask(Mock(), Mock(tr=str))
        task.find_one = Mock(return_value=Box(0, 0, 10, 10))
        frame = _read("ok_templates/home_hatch_list.png")
        # Repeat the actual occupied hatchery cell at whole grid offsets.
        frame[280:720, 240:700] = frame[690:1130, 1166:1626]
        frame[690:1130, 240:700] = frame[690:1130, 1166:1626]
        task.loop = Mock(return_value=[frame])
        collector = HatchCollector(task)
        result = collector.nav.cards(collector.building)
        self.assertEqual(set(result), {(0, 0), (1, 0), (1, 2)})
        self.assertAlmostEqual(result[1, 2].center()[0], 1330, delta=6)

    def test_stops_mid_batch_at_building_limit(self):
        collector = HatchCollector(Mock())
        collector.nav = MagicMock(MAX_SCROLLS=5)
        collector.nav.cards.side_effect = [
            {(0, 0): "first"},
            {(0, 0): "skip", (1, 0): "third", (1, 2): "second"},
        ]
        collector.nav.scroll.return_value = False
        collector.process_building = Mock()

        collector.run()

        self.assertEqual(
            collector.nav.open.call_args_list,
            [call(collector.building, spot) for spot in ("first", "second", "third")],
        )
        self.assertEqual(collector.process_building.call_count, 3)
        collector.nav.scroll.assert_called_once_with(down=True)

    def test_does_not_rescan_when_scroll_stops(self):
        collector = HatchCollector(Mock())
        collector.nav = MagicMock(MAX_SCROLLS=5)
        collector.nav.cards.return_value = {}
        collector.nav.scroll.return_value = True

        collector.run()

        collector.nav.cards.assert_called_once_with(collector.building)
        collector.nav.open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
