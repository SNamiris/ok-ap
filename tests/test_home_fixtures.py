"""Home screenshot fixtures and full-batch duration checks for workshops and the forge."""

import logging
import unittest
from functools import cache
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np

from src.config import config
from src.home.reading import read_batch_duration
from src.image.production_queue import duration_strip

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


class ProductionTimingTests(unittest.TestCase):
    def test_selected_batch_duration_across_buildings_and_resolutions(self):
        recipes = (
            ("mill_default_0", 2),
            ("smeltery_default_0", 2),
            ("resonance_default_1", 1),
            ("alchemy_default_0", 60),
            ("cooking_shop_default_0", 72),
            ("cooking_shop_all_recipes_5_retake", 18),
            ("workshop_adventure_0", 54),
        )
        forge_previews = (
            ("detail_lieyan_1.webp", 965, 268, 60),
            ("detail_lieyan_4_max4.webp", 965, 268, 240),
            ("detail_qiusou_4_locked.webp", 965, 268, None),
            # Each discounted total is next to a struck-through base time.
            ("duration_gale_guard_4_x1.png", 1430, 948, 18),
            ("duration_gale_guard_4_x2.png", 1430, 948, 36),
            ("duration_gale_guard_4_x3.png", 1430, 948, 54),
            ("duration_gale_guard_4_x4.png", 1430, 948, 72),
        )
        task = Mock(executor=screen_executor())

        def check_preview(frame, seconds, *, forge):
            for height in (720, 900, 1080, 1440, 2160):
                with self.subTest(height=height):
                    scaled = cv2.resize(frame, (height * 16 // 9, height))
                    self.assertEqual(read_batch_duration(task, scaled, forge=forge), seconds)

        for name, seconds in recipes:
            with self.subTest(recipe=name):
                frame = cv2.imread(str(TEMPLATES / f"home_recipes_{name}.png"))
                assert frame is not None, name
                check_preview(cv2.resize(frame, (1920, 1080)), seconds, forge=False)
        for name, x, y, seconds in forge_previews:
            with self.subTest(forge=name):
                check_preview(fixture_frame(f"../home_forge/{name}", x, y), seconds, forge=True)

    def test_crossed_out_time_alone_is_not_a_duration(self):
        # Remove the active text while keeping the original gray time below or to the right.
        workshop = cv2.imread(str(TEMPLATES / "home_recipes_workshop_adventure_0.png"))
        assert workshop is not None
        workshop[879:908, 1310:1473] = 0
        self.assertIsNone(duration_strip(workshop))
        forge = fixture_frame("../home_forge/duration_gale_guard_4_x1.png", 1430, 948)
        forge[960:991, 1470:1516] = 0
        self.assertIsNone(duration_strip(forge, forge=True))
