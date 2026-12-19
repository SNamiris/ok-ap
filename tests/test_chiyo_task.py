"""Replay a delayed activity menu transition without sending input to unknown screens."""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np

from src.config import config
from src.tasks.onetime.chiyo_task import ChiyoTask


class TestChiyoActions(unittest.TestCase):
    def setUp(self):
        executor = Mock(config=config, locale="ja_JP", pause_start=None, current_task=None)
        executor.method.width, executor.method.height = 800, 450
        executor.device_manager.supported_ratio = 16 / 9
        self.task = task = ChiyoTask(executor, Mock())
        task.tr = lambda message: message
        task.log_info = Mock()
        task.find_one = Mock(return_value=None)
        task.is_loading_screen = Mock(return_value=False)
        self.menu = cv2.imread(str(Path(__file__).parent / "fixtures/chiyo/activity.webp"))
        assert self.menu is not None
        self.main = np.full_like(self.menu, 38)
        task._ui_page_appear_in_frame = lambda page, frame=None: frame is self.main
        row = Mock()
        row.center.return_value = (125, 285)
        task._read = lambda frame, rect, key=None: [row] if frame is self.menu else []

    @patch("src.tasks.onetime.chiyo_task.Combat")
    def test_retries_only_while_the_source_is_visible_and_stops_on_unrecognized_frames(self, combat):
        task = self.task
        other = np.full_like(self.menu, 6)
        actions = []
        self.now = 0.0

        def frames():
            for now, frame in (
                (0, self.main),
                (0.1, self.main),
                (1.3, self.main),
                (2.6, self.main),
                (3.9, None),
                (4.0, other),
                (4.1, self.menu),
                (4.3, self.menu),
                (5.0, self.menu),
                (6.0, other),
                (31.0, other),
            ):
                self.now = now
                yield frame

        task.active_time = lambda: self.now
        task.next_frame = Mock(side_effect=frames())
        task.send_key = Mock(side_effect=lambda key: actions.append((self.now, key)))
        task.click_relative = lambda x, y: actions.append((self.now, (x, y)))
        with self.assertRaisesRegex(TimeoutError, "活动画面未能确认"):
            task.run()
        enter = (653 / 800, 350 / 450)
        self.assertEqual(actions, [(0, "f1"), (1.3, "f1"), (2.6, "f1"), (4.1, enter), (5.0, enter)])
        combat.return_value.combat_once.assert_not_called()
