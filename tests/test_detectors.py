"""用实际的按钮识别和滚动流程检查输入丢失及来源页面消失。"""

import unittest
from unittest.mock import Mock

import cv2
import numpy as np
from ok import Box

from src.core.base_game_task import BaseGameTask
from src.core.detector import SOURCE_BUTTON, ButtonDetectorAdapter


class TestScrollDetection(unittest.TestCase):
    def test_only_scroll_a_visible_page_until_the_button_appears(self):
        # 同色底的空行和居中有文字的按钮。弹窗也有相同的按钮，但原列表已被遮挡。
        region = Box(53, 101, 435, 58)
        page = np.full((264, 589, 3), (53, 50, 50), np.uint8)
        target = page.copy()
        for x in range(221, 320, 26):
            cv2.rectangle(target, (x, 120), (x + 19, 139), (255, 255, 255), 2)
            cv2.line(target, (x, 130), (x + 19, 130), (255, 255, 255), 2)
        modal = target.copy()

        for reason, frames, scrolls, found in (
            ("already visible", [target], 0, True),
            ("lost input", [page, None, page.copy(), page.copy(), target], 3, True),
            ("obscured", [page, modal], 1, False),
            ("no displacement", [page] * 4, 3, False),
        ):
            with self.subTest(reason=reason):
                task = BaseGameTask(Mock(), Mock())
                task.active_time = Mock(return_value=0)
                task.next_frame = Mock(side_effect=frames)
                task.scroll = Mock()
                hit = task.detect_with_scroll(
                    ButtonDetectorAdapter(region),
                    region,
                    max_scrolls=1,
                    max_attempts=1,
                    visible=lambda frame: frame is not modal,
                    raise_if_not_found=False,
                )
                self.assertEqual(task.scroll.call_count, scrolls)
                self.assertEqual(task.next_frame.call_count, len(frames))
                if found:
                    self.assertIsNotNone(hit)
                    self.assertEqual((hit.source, hit.box.center()), (SOURCE_BUTTON, region.center()))
                else:
                    self.assertIsNone(hit)
