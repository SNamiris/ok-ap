"""Seed storage OCR and input verification through the daily queue."""

import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import TaskDisabledException, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.page import page_home
from src.image.seed_shop import has_bag_seeds, storage_counts
from src.super_queue.model import Member, Plan
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from tests.test_daily_queue_adapter import DailyQueueFixture
from tests.test_home_fixtures import TEMPLATES, screen_executor


def storage_frame(name="home_seed_storage"):
    image = cv2.imread(str(TEMPLATES / f"{name}.png"))
    assert image is not None
    return image


def empty_slot():
    # 真实空格的「待添加」下沿会落入上方几行数量读数区域。
    image = cv2.imread(str(Path(__file__).parent / "fixtures/home/seed_storage_empty_slot.png"))
    assert image is not None
    return image


class SeedStorageImageTests(unittest.TestCase):
    def test_number_order_and_bag_across_resolutions(self):
        reader = screen_executor().ocr_lib()
        for name, expected in (
            ("home_seed_storage", (130, 558, 487, 438, 450, 91, 37, 22, 7, 312, 2, 15)),
            ("home_seed_storage_4k", (28, 102, 520, 1, 85, 14, 27, 6, 183, 290, 270, 2)),
        ):
            source = storage_frame(name)
            for height in (720, 900, 1080, 1440, 2160):
                with self.subTest(name=name, height=height):
                    frame = cv2.resize(source, (height * 16 // 9, height))
                    self.assertEqual(storage_counts(frame, reader), expected)
                    self.assertTrue(has_bag_seeds(frame))

    def test_empty_slot_caption_overlaps_count_region_at_every_resolution(self):
        reader = screen_executor().ocr_lib()
        source = storage_frame()
        source[479:529, 686:762] = empty_slot()
        source[640:690, 1310:1386] = empty_slot()
        for height in (720, 900, 1080, 1440, 2160):
            with self.subTest(height=height):
                frame = cv2.resize(source, (height * 16 // 9, height))
                self.assertEqual(storage_counts(frame, reader), (130, 0, 487, 438, 450, 91, 37, 22, 7, 312, 2, 0))

    def test_partly_covered_count_is_not_an_empty_slot(self):
        # 一行下缘遮挡和两行上缘遮挡分别触发下半框、全框的保护条件。
        for top, bottom in ((679, 680), (671, 673)):
            with self.subTest(top=top):
                frame = storage_frame()
                frame[640:690, 1310:1386] = empty_slot()
                frame[top:bottom, 1323:1373] = (120, 145, 160)
                self.assertIsNone(storage_counts(frame, screen_executor().ocr_lib()))

    def test_empty_slot_preserves_its_index_but_bad_readings_reject_frame(self):
        frame = storage_frame()
        frame[479:529, 686:762] = empty_slot()
        self.assertEqual(
            storage_counts(frame, screen_executor().ocr_lib()), (130, 0, 487, 438, 450, 91, 37, 22, 7, 312, 2, 15)
        )
        frame[900:1032] = 70
        self.assertFalse(has_bag_seeds(frame))
        reader = Mock()
        for bad in (("1", 0.99), ("130", 0.6), ("1O0", 0.99), ("0", 1.0)):
            reader.ocr.return_value = [[bad] * 11]
            self.assertIsNone(storage_counts(frame, reader))
        reader.ocr.return_value = [[("130", 1.0)]]
        self.assertIsNone(storage_counts(frame, reader))


class SeedStorageTests(DailyQueueFixture):
    @classmethod
    def setUpClass(cls):
        cls.full = storage_frame()
        cls.partial = cls.full.copy()
        cls.partial[640:690, 1310:1386] = empty_slot()
        cls.unknown = np.zeros_like(cls.full)

    def setUp(self):
        super().setUp()
        self.executor.config = config
        self.executor.locale = "zh_CN"
        self.executor.feature_set = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        self.executor.method.width, self.executor.method.height = 1920, 1080
        self.executor.device_manager.supported_ratio = 16 / 9
        self.executor.ocr_lib.return_value = screen_executor().ocr_lib()
        self.now = 0.0
        self.garden = task = self.make(HomeDailyTask)
        task.active_time = self.host.active_time = lambda: self.now
        task.sleep = Mock()
        task.claim = Mock()
        task.config["自动添加种子"] = True
        task.click = Mock()
        task.click_box = Mock()
        task.is_loading_screen = lambda frame: frame is self.unknown
        self.reserve = self.enterContext(patch("src.tasks.onetime.home_daily_task.has_bag_seeds", wraps=has_bag_seeds))

    def replay(self, *frames):
        sequence = iter(frames)

        def next_frame():
            self.now += 0.7
            frame = next(sequence)
            if isinstance(frame, Exception):
                raise frame
            return frame

        self.garden.next_frame = next_frame

    def test_delayed_fill_and_missing_pages_do_not_cause_extra_clicks(self):
        partial = self.partial
        self.replay(
            partial,
            None,
            self.unknown,
            partial,
            partial,
            partial,
            storage_frame("home_seed_manage"),
            self.full,
            self.full,
        )
        self.garden.add_seeds()
        self.garden.click.assert_called_once_with(0.884, 0.896, name="home_seed_add_all")
        self.garden.click_box.assert_not_called()

    def test_growth_on_another_slot_is_not_offset_by_sowing_first_slot(self):
        after = self.full.copy()
        after[504:523, 543:593] = self.full[665:684, 543:593]  # 130 -> 37
        after[665:684, 1167:1217] = self.full[665:684, 855:905]  # 2 -> 7
        self.replay(self.full, self.full, after, after)
        self.garden.add_seeds()
        self.garden.click.assert_called_once()
        self.reserve.assert_not_called()

    def test_full_without_growth_retries_twice_then_accepts(self):
        fewer = self.full.copy()
        fewer[504:523, 543:593] = self.full[665:684, 543:593]
        self.replay(self.full, self.full, *([fewer] * 6))
        self.garden.add_seeds()
        self.assertEqual(self.garden.click.call_count, 3)
        self.reserve.assert_not_called()

    def test_growth_before_filling_all_slots_passes_without_checking_the_bag(self):
        after = self.partial.copy()
        after[665:684, 1167:1217] = self.partial[665:684, 855:905]  # 2 -> 7
        self.replay(self.partial, self.partial, after, after)
        self.garden.add_seeds()
        self.garden.click.assert_called_once()
        self.reserve.assert_not_called()

    def test_partial_with_empty_bag_still_attempts_once(self):
        empty_bag = self.partial.copy()
        empty_bag[900:1032] = 200
        self.replay(*([empty_bag] * 4))
        self.garden.add_seeds()
        self.garden.click.assert_called_once()
        self.assertEqual(self.reserve.call_count, 2)

    def test_two_dropped_clicks_then_fill(self):
        self.garden.click.side_effect = [False, False, True]
        self.replay(*([self.partial] * 6), self.full, self.full)
        self.garden.add_seeds()
        self.assertEqual(self.garden.click.call_count, 3)

    def test_unreadable_counts_never_trigger_click_and_cancellation_propagates(self):
        with patch("src.tasks.onetime.home_daily_task.storage_counts", return_value=None):
            self.replay(*([self.full] * 40))
            with self.assertRaises(WaitFailedException):
                self.garden.add_seeds()
        self.garden.click.assert_not_called()
        self.replay(self.full, self.full, TaskDisabledException())
        with self.assertRaises(TaskDisabledException):
            self.garden.add_seeds()
        self.garden.click.assert_called_once()

    def test_last_daily_step_records_failure_then_pauses_visible_owner_in_storage(self):
        daily = self.make(DailyTask)
        daily.config["自动孵化"] = False
        daily.active_time = lambda: self.now
        daily.write_summary = Mock()
        daily.log_error = Mock()
        daily.pause = Mock(side_effect=TaskDisabledException())
        self.executor.current_task = daily
        self.replay(*([self.partial] * 8))
        with self.assertRaises(TaskDisabledException):
            daily.run()
        self.assertEqual(self.garden.click.call_count, 3)
        self.garden.ui_ensure.assert_called_once_with(page_home)
        self.garden.screenshot.assert_called_once_with("DailyTask_FailTask_add_seeds")
        daily.write_summary.assert_called_once()
        report = daily.write_summary.call_args.args[0]
        self.assertEqual(report["failed"], ["家园每日"])
        daily.log_error.assert_called_once_with(report["failure_details"]["家园每日"], notify=True)
        daily.pause.assert_called_once()

    def test_queue_resume_does_not_add_retries_or_duplicate_pause(self):
        events = Mock()
        self.host.pause = events.pause
        self.host.log_error = Mock()
        self.child.run = events.next_member
        garden = Member(
            "task", f"{HomeDailyTask.__module__}.HomeDailyTask", retries=3, retry_interval=0, pause_on_failure=True
        )
        self.host.pending_plan = Plan((garden, self.member), repeat=False, production=False)
        self.replay(*([self.partial] * 8))
        self.assertEqual(self.host.run().status, "partial")
        self.assertEqual(self.garden.click.call_count, 3)
        self.assertEqual(events.mock_calls, [call.pause(), call.next_member()])
        self.host.log_error.assert_called_once()

    def test_post_click_read_timeout_does_not_restart_the_budget(self):
        self.host._recover_bond_level_up = Mock()
        step = Member("daily_step", "add_seeds", retries=2, retry_interval=0)
        self.host.pending_plan = Plan((step,), repeat=False, production=False)
        self.replay(self.partial, self.partial, *([self.unknown] * 34), *([self.full] * 8))
        self.assertEqual(self.host.run().status, "partial")
        self.garden.click.assert_called_once()
        self.garden.screenshot.assert_called_once_with("DailyTask_FailTask_add_seeds")
