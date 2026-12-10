import unittest
from unittest.mock import Mock

import cv2
import numpy as np

from src.image.ruby_ammo import read_ruby_ammo

_ORIGIN_X = 1010
_ORIGIN_Y = 545
_GEAR_X = 160
_GEAR_Y = 180


def _draw_region_rect(frame: np.ndarray, x: int, y: int, w: int, h: int, value: int = 255) -> None:
    fx = _ORIGIN_X + x
    fy = _ORIGIN_Y + y
    frame[fy : fy + h, fx : fx + w] = value


def _draw_hud_anchor(
    frame: np.ndarray,
    *,
    gx: int = _GEAR_X,
    gy: int = _GEAR_Y,
    with_star: bool = True,
    with_arc: bool = True,
) -> None:
    # 24x21 空心齿轮框，面积 264，满足 21<=w<=28, 18<=h<=25, 160<=area<=270。
    _draw_region_rect(frame, gx, gy, 24, 21, 255)
    _draw_region_rect(frame, gx + 4, gy + 3, 16, 15, 0)
    if with_star:
        _draw_region_rect(frame, gx + 36, gy - 1, 6, 6, 255)
    if with_arc:
        _draw_region_rect(frame, gx + 8, gy - 22, 12, 3, 255)


def _draw_digit(frame: np.ndarray, kind: str, dx: int, dy: int = _GEAR_Y - 24) -> None:
    if kind == "0":
        _draw_region_rect(frame, dx, dy, 18, 28, 255)
        _draw_region_rect(frame, dx + 3, dy + 3, 12, 22, 0)
    elif kind == "6":
        _draw_region_rect(frame, dx, dy, 18, 4, 255)
        _draw_region_rect(frame, dx, dy, 4, 28, 255)
        _draw_region_rect(frame, dx, dy + 13, 18, 15, 255)
        _draw_region_rect(frame, dx + 4, dy + 17, 10, 7, 0)
    elif kind == "7":
        _draw_region_rect(frame, dx, dy, 18, 4, 255)
        _draw_region_rect(frame, dx + 14, dy, 4, 28, 255)
    elif kind == "1":
        _draw_region_rect(frame, dx, dy, 8, 28, 255)
    elif kind == "2":
        _draw_region_rect(frame, dx, dy, 18, 4, 255)
        _draw_region_rect(frame, dx + 14, dy, 4, 15, 255)
        _draw_region_rect(frame, dx, dy + 12, 18, 4, 255)
        _draw_region_rect(frame, dx, dy + 12, 4, 16, 255)
        _draw_region_rect(frame, dx, dy + 24, 18, 4, 255)
    else:
        raise ValueError(f"Unsupported synthetic digit: {kind}")


def _make_ammo_frame(
    digits: tuple[str, ...],
    *,
    with_star: bool = True,
    with_arc: bool = True,
) -> np.ndarray:
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    _draw_hud_anchor(frame, with_star=with_star, with_arc=with_arc)
    if len(digits) == 1:
        _draw_digit(frame, digits[0], _GEAR_X - 24)
    elif len(digits) == 2:
        _draw_digit(frame, digits[0], _GEAR_X - 34)
        _draw_digit(frame, digits[1], _GEAR_X - 22)
    return frame


class TestRubyAmmo(unittest.TestCase):
    def test_invalid_or_missing_anchor_returns_none_without_ocr(self) -> None:
        recognize = Mock(return_value=("7", 0.99))
        self.assertIsNone(read_ruby_ammo(None, recognize))
        self.assertIsNone(read_ruby_ammo(np.zeros((80, 80, 3), dtype=np.uint8), recognize))
        self.assertIsNone(read_ruby_ammo(np.zeros((1080, 1920, 3), dtype=np.uint8), recognize))
        self.assertIsNone(read_ruby_ammo(_make_ammo_frame(("7",), with_star=False), recognize))
        self.assertIsNone(read_ruby_ammo(_make_ammo_frame(("7",), with_arc=False), recognize))
        recognize.assert_not_called()

    def test_zero_ammo_detected_by_hole_geometry_without_ocr(self) -> None:
        recognize = Mock(return_value=("0", 0.99))
        frame = _make_ammo_frame(("0",))
        self.assertEqual(read_ruby_ammo(frame, recognize), 0)
        recognize.assert_not_called()

    def test_single_digit_six_and_seven_use_ocr(self) -> None:
        for digit, expected in (("6", 6), ("7", 7)):
            with self.subTest(digit=digit):
                recognize = Mock(return_value=(digit, 0.95))
                frame = _make_ammo_frame((digit,))
                self.assertEqual(read_ruby_ammo(frame, recognize), expected)
                recognize.assert_called_once()
                crop = recognize.call_args.args[0]
                self.assertEqual(crop.ndim, 3)
                self.assertEqual(crop.shape[2], 3)

    def test_two_digit_ammo_uses_ocr(self) -> None:
        recognize = Mock(return_value=("12", 0.92))
        frame = _make_ammo_frame(("1", "2"))
        self.assertEqual(read_ruby_ammo(frame, recognize), 12)
        recognize.assert_called_once()

    def test_rejects_low_confidence_mismatched_length_out_of_range_or_multiple_candidates(self) -> None:
        frame_single = _make_ammo_frame(("7",))
        for text, conf in (("7", 0.84), ("12", 0.99), ("0", 0.99), ("99", 0.99)):
            with self.subTest(text=text, conf=conf):
                recognize = Mock(return_value=(text, conf))
                self.assertIsNone(read_ruby_ammo(frame_single, recognize))

        frame_double = _make_ammo_frame(("1", "2"))
        for text in ("13", "00", "2"):
            with self.subTest(text=text):
                recognize = Mock(return_value=(text, 0.99))
                self.assertIsNone(read_ruby_ammo(frame_double, recognize))

        duplicate = _make_ammo_frame(("7",))
        _draw_hud_anchor(duplicate, gx=70, gy=80)
        _draw_digit(duplicate, "7", 70 - 24, dy=80 - 24)
        recognize = Mock(return_value=("7", 0.99))
        self.assertIsNone(read_ruby_ammo(duplicate, recognize))
        recognize.assert_not_called()

    def test_supports_multiple_resolutions_and_bgra(self) -> None:
        for digits, expected, ocr_value in ((("0",), 0, None), (("1", "2"), 12, ("12", 0.96))):
            base = _make_ammo_frame(digits)
            for size in ((1280, 720), (1920, 1080), (2560, 1440)):
                with self.subTest(digits=digits, size=size):
                    resized = cv2.cvtColor(cv2.resize(base, size), cv2.COLOR_BGR2BGRA)
                    recognize = Mock(return_value=ocr_value or ("", 0.0))
                    self.assertEqual(read_ruby_ammo(resized, recognize), expected)
                    if ocr_value is None:
                        recognize.assert_not_called()
                    else:
                        recognize.assert_called_once()
