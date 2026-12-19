import unittest
from typing import TYPE_CHECKING, assert_type
from unittest.mock import Mock

import numpy as np
from ok import WaitFailedException

from src.core.base_game_task import BaseGameTask

if TYPE_CHECKING:
    from src.core.base_mixin._typing import TaskMixinBase

    def check_mixin_loop(task: TaskMixinBase) -> None:
        assert_type(next(task.loop()), np.ndarray | None)
        assert_type(next(task.loop(yield_frame=True)), np.ndarray | None)
        assert_type(next(task.loop(yield_frame=False)), None)
        assert_type(next(task.loop(1, False)), None)


class TestLoop(unittest.TestCase):
    def test_only_active_time_uses_the_frame_budget(self):
        first = np.zeros((1, 1, 3), dtype=np.uint8)
        second = np.ones_like(first)
        for policy, error in (
            (True, TimeoutError),
            (False, StopIteration),
            (RuntimeError, RuntimeError),
            (WaitFailedException("expired"), WaitFailedException),
        ):
            with self.subTest(timeout=policy):
                task = BaseGameTask(Mock(), Mock())
                # 起点、首帧、暂停后恢复、下一帧、截止时刻。
                task.active_time = Mock(side_effect=[10, 10, 10, 11, 12])
                task.next_frame = Mock(side_effect=[None, first, second])
                frames = task.loop(time_out=2, raise_if_time_out=policy)
                self.assertIsNone(next(frames))
                self.assertIs(next(frames), first)
                self.assertIs(next(frames), second)
                with self.assertRaises(error) as caught:
                    next(frames)
                if isinstance(policy, Exception):
                    self.assertIs(caught.exception, policy)
                self.assertEqual(task.next_frame.call_count, 3)
