"""Home screen fixtures shared by order, production and image tests."""

import logging
import unittest
from functools import cache
from pathlib import Path
from unittest.mock import Mock, call, patch

import cv2
import numpy as np

from src.config import config
from src.home.inventory import HomeInventory
from src.home.reading import HomeReadError

TEMPLATES = Path(__file__).resolve().parents[1] / "ok_templates"
FIXTURES = Path(__file__).parent / "fixtures" / "home_orders"


def fixture_frame(filename, x, y):
    frame = np.zeros((1080, 1920, 3), np.uint8)
    section = cv2.imread(str(FIXTURES / filename))
    assert section is not None
    h, w = section.shape[:2]
    frame[y : y + h, x : x + w] = section
    return frame


@cache
def _recognizer():
    from onnxocr.onnx_paddleocr import ONNXPaddleOcr

    return ONNXPaddleOcr(logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True)


def screen_executor():
    executor = Mock(config=config, locale="en_US", pause_start=None, text_fix={}, ocr_po_translation=None)
    executor.method.width, executor.method.height = 1920, 1080
    executor.device_manager.supported_ratio = 16 / 9
    executor.blocked_by_pause.return_value = False
    executor.ocr_lib.return_value = _recognizer()
    return executor


class TargetedInventoryTests(unittest.TestCase):
    def setUp(self):
        self.task = Mock()
        self.task.loop.return_value = range(12)
        self.bag = HomeInventory(self.task)
        self.open = self.enterContext(patch.object(self.bag, "_open"))
        self.close = self.enterContext(patch.object(self.bag, "_close_backpack"))
        self.frame = self.enterContext(patch.object(self.bag, "_tab_frame"))
        self.first = fixture_frame("inventory.jpg", 167, 160)
        self.last = fixture_frame("materials_end.jpg", 167, 160)
        self.food = fixture_frame("ingredients.jpg", 167, 160)

    def test_real_digit_recognition_stops_on_first_page_without_looking_up_other_stacks(self):
        self.task.executor = screen_executor()
        self.frame.return_value = self.first
        with patch.object(self.bag, "_inspect", side_effect=AssertionError("unexpected detail read")):
            counts = self.bag.read_counts([300000, 300001, 303004])
        self.assertEqual(dict(counts), {300000: 121969, 300001: 20489, 303004: 10392})
        self.task.scroll_relative.assert_not_called()

    def test_switch_and_close_retry_from_recognized_pages_only(self):
        menu = object()
        self.task._ui_page_appear_in_frame.side_effect = lambda page, frame: frame is menu
        self.task.loop.side_effect = [
            [menu, None, self.first],
            [self.first, self.first, self.first, None, self.food, self.food],
            [None],
            [self.food, None, self.food, menu],
        ]
        self.task.active_time.side_effect = [0, 0, 0.3, 0.5, 1.1, 1.4, 1.6]
        with patch("src.home.inventory.recognize", return_value=["42"]):
            self.assertEqual(dict(HomeInventory(self.task).read_counts([306000])), {306000: 42})
        self.assertEqual(
            self.task.click.call_args_list,
            [call(0.598, 0.902, after_sleep=0.25)] + [call(187 / 1920, 363 / 1080, after_sleep=0.23)] * 2,
        )
        self.assertEqual(self.task.send_key.call_args_list, [call("esc", after_sleep=0.4)] * 2)

    def test_dropped_scroll_then_overlapping_final_page_confirms_absence(self):
        # Simulate the last visible row being retained across a clamped scroll.
        tail = self.last.copy()
        tail[220:926, 252:1328] = self.last[218:219, 252:1328]
        tail[233:363, 252:1328] = self.first[764:894, 252:1328]
        tail[363:898, 252:1328] = self.last[231:766, 252:1328]
        self.frame.side_effect = [self.first, self.first, tail]
        with patch("src.home.inventory.recognize", side_effect=[["6"], ["9"]]) as ocr:
            counts = self.bag.read_counts([400603, 350000, 308000])
        self.assertEqual(dict(counts), {400603: 6, 350000: 9, 308000: 0})
        self.assertEqual([len(c.args[1]) for c in ocr.call_args_list], [1, 1])
        self.assertEqual([c.args[2] for c in self.task.scroll_relative.call_args_list], [-15, -15])
        self.close.assert_called_once()

    def test_stalled_scroll_never_confirms_absence_or_falls_back_to_a_full_scan(self):
        self.frame.return_value = self.first
        with patch.object(self.bag, "scan", side_effect=AssertionError("full scan")), self.assertRaises(HomeReadError):
            self.bag.read_counts([350000])
        self.assertEqual(self.task.scroll_relative.call_count, 3)
        self.close.assert_called_once()
