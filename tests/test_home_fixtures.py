"""Home screen fixtures shared by order, production and image tests."""

import logging
from functools import cache
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np

from src.config import config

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
