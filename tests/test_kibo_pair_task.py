"""用截图读数序列验证奇波配对、重排和重开的输入条件。"""

import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import cv2
import numpy as np

from src.image.kibo_pair_detector import KiboBoard
from src.tasks.trigger.auto_minigame_task import AutoMinigameTask


def board(*rows, selected=None):
    cells = {(x, y): label for y, row in enumerate(rows) for x, label in enumerate(row) if label is not None}
    return KiboBoard(
        cells=cells,
        boxes={pos: (100 + pos[0] * 100, 200 + pos[1] * 100, 80, 80) for pos in cells},
        selected=selected,
        cols=10,
        rows=8,
        size=(1920, 1080),
        panel=(50, 100, 1200, 900),
    )


PAIR = board([1, 1])
SELECTED = replace(PAIR, selected=(0, 0))
CLEARED = board()
DEAD = board([1, 2], [2, 1])
RESET = (1574, 540)
LEFT = call(140, 240)
RIGHT = call(240, 240)


class TestKiboPairTask(unittest.TestCase):
    def setUp(self):
        executor = MagicMock(paused=False, exclusive_owner=None, exit_event=threading.Event(), pause_start=None)
        executor.device_manager.hwnd_window = SimpleNamespace(hwnd=42)
        executor.method.width, executor.method.height = 1920, 1080
        self.task = task = AutoMinigameTask(executor, SimpleNamespace(tr=str, locale="zh_CN"))
        task._enabled = True
        task.config = dict(task.default_config, 奇波好伙伴=True, 画调试框=False)
        task._active_game = "奇波好伙伴"
        self.clock = 0.0
        task.active_time = lambda: self.clock
        self.click = task.click = Mock(return_value=True)
        self.archive = task._kibo_archive = Mock(return_value=True)
        self.ocr = task.ocr = Mock(
            side_effect=lambda frame, **options: (
                [SimpleNamespace(name=f"{frame.count:02d}")] if options.get("det") is False else True
            )
        )
        self.detector = Mock()
        self.detector.read.side_effect = lambda frame, **_: frame
        self.detector.reset_button.side_effect = lambda frame: RESET if isinstance(frame, KiboBoard) else None
        task._kibo_detector = self.detector
        task.is_loading_screen = Mock(side_effect=lambda frame: frame == "loading")
        self.foreground = self.enterContext(patch("win32gui.GetForegroundWindow", return_value=42))
        self.shiny_stop = self.enterContext(patch("src.super_queue.shiny.shiny_guard.stopped", return_value=False))

    def play(self, *frames, step=0.25):
        sequence = iter(frames)

        def next_frame():
            self.clock += step
            return next(sequence, "world")

        self.task.next_frame = next_frame
        self.task._play_kibo_pair(42)

    def test_dispatch_checks_config_and_both_text_regions_in_the_same_frame(self):
        frame = cv2.imdecode(
            np.fromfile(Path(__file__).parent / "fixtures/kibo/kibo_full.jpg", np.uint8), cv2.IMREAD_COLOR
        )
        task = self.task
        task.executor.nullable_frame.return_value = frame
        task._active_game = None
        task._kibo_detector = None
        task._play_kibo_pair = Mock()
        task.config["奇波好伙伴"] = False
        task.run()
        self.ocr.assert_not_called()
        task.config["奇波好伙伴"] = True
        self.ocr.side_effect = [False, False, False, True]
        task.run()
        task._play_kibo_pair.assert_not_called()
        task.run()
        task._play_kibo_pair.assert_called_once_with(42)
        title, remaining = self.ocr.call_args_list[-2:]
        self.assertIs(title.kwargs["frame"], frame)
        self.assertIs(remaining.kwargs["frame"], frame)
        self.assertTrue(any(pattern.search("キボの相棒") for pattern in title.kwargs["match"]))
        self.assertTrue(any(pattern.search("剩余数量") for pattern in remaining.kwargs["match"]))

    def test_missing_anchors_do_not_enable_unfiltered_ocr(self):
        self.task.lang = MagicMock()
        self.task.lang.kibo_pair.matchers_for_all_locales.return_value = []
        self.assertFalse(self.task._kibo_text_confirm(object()))
        self.ocr.assert_not_called()

    def test_retries_dropped_inputs_and_honors_late_selection(self):
        self.play(*([PAIR] * 4), SELECTED, SELECTED, SELECTED, SELECTED, CLEARED, CLEARED, CLEARED)
        self.assertEqual(self.click.call_args_list, [LEFT, LEFT, LEFT, RIGHT, RIGHT])
        self.assertIsNone(self.task._kibo_round)
        self.archive.assert_not_called()

    def test_already_selected_or_cleared(self):
        self.play(SELECTED, SELECTED, CLEARED, CLEARED, CLEARED)
        self.click.assert_called_once_with(240, 240)
        self.click.reset_mock()
        self.play(CLEARED, CLEARED, CLEARED)
        self.click.assert_not_called()

    def test_empty_loading_and_unknown_frames_discard_the_old_target(self):
        moved = board([None, None, 2, 2])
        self.play(PAIR, PAIR, None, SELECTED, "loading", SELECTED, "world", moved, moved)
        self.assertEqual(self.click.call_args_list, [LEFT, call(340, 240)])

    def test_input_refusal_does_not_advance_or_authorize_reset(self):
        self.click.return_value = False
        self.play(*([PAIR] * 20))
        self.assertGreater(self.click.call_count, 1)
        self.assertTrue(all(item == LEFT for item in self.click.call_args_list))
        self.assertTrue(self.task._kibo_round and self.task._kibo_round.halted)
        self.archive.assert_not_called()

    def test_interruption_during_detection_aborts_click(self):
        for interruption in ("focus", "device", "disable", "standby", "shiny"):
            with self.subTest(interruption=interruption):

                def read(frame, interruption=interruption):
                    if self.clock >= start + 0.5:
                        if interruption == "focus":
                            self.foreground.return_value = 99
                        elif interruption == "device":
                            self.task.executor.interaction = Mock()
                        elif interruption == "standby":
                            self.task.executor.device_manager.native_background_paused = True
                        elif interruption == "shiny":
                            self.shiny_stop.return_value = True
                        else:
                            self.task.config["奇波好伙伴"] = False
                    return frame

                start = self.clock
                self.foreground.return_value = 42
                self.task.config["奇波好伙伴"] = True
                self.task.executor.device_manager.native_background_paused = False
                self.detector.read.side_effect = read
                self.play(PAIR, PAIR)
                self.assertEqual(self.clock, start + 0.5)
                self.click.assert_not_called()

    def test_unreadable_and_odd_counts_cannot_reset(self):
        for cells in ([1, 2, 3, -1], [1, 2, 3, 4], [1, -1], [-1, -1]):
            with self.subTest(cells=cells):
                self.task._session_generation += 1
                self.play(*([board(cells)] * 20))
                self.assertTrue(self.task._kibo_round and self.task._kibo_round.halted)
        self.click.assert_not_called()
        self.archive.assert_not_called()

    def test_interrupted_stability_and_reshuffle_after_archive(self):
        self.play(*([DEAD] * 9), None, *([DEAD] * 9), PAIR, PAIR)
        self.archive.assert_not_called()
        self.assertEqual(self.click.call_args_list, [LEFT])
        self.click.reset_mock()
        self.play(*([DEAD] * 11), PAIR, PAIR)
        self.archive.assert_called_once()
        self.assertEqual(self.click.call_args_list, [LEFT])

    def test_counter_disagrees_with_even_but_incomplete_board(self):
        self.ocr.side_effect = lambda **_: [SimpleNamespace(name="06")]
        self.play(*([DEAD] * 12))
        self.click.assert_not_called()
        self.archive.assert_not_called()

    def test_rejected_reset_does_not_wait_for_a_new_game(self):
        self.click.return_value = False
        self.play(*([DEAD] * 12), *([board([1, 1, 2, 2, 3, 3])] * 5))
        self.click.assert_called_once_with(*RESET)
        state = self.task._kibo_round
        assert state is not None
        self.assertTrue(state.halted)
        self.assertIsNone(state.reset_from)
        self.assertEqual(state.resets, 0)

    def test_reset_requires_a_saved_board_and_fresh_observation(self):
        self.archive.return_value = False
        self.play(*([DEAD] * 12))
        self.click.assert_not_called()
        self.assertTrue(self.task._kibo_round and self.task._kibo_round.halted)

    def test_ambiguous_reset_is_not_replayed_and_changed_labels_are_not_a_new_game(self):
        self.task.config["_重开等待(秒)"] = 2
        self.play(*([DEAD] * 13), "loading", *([board([2, 2, 1, 1])] * 10))
        self.click.assert_called_once_with(*RESET)
        self.assertTrue(self.task._kibo_round and self.task._kibo_round.halted)

    def test_confirmed_restart_replans_only_after_stable_larger_board(self):
        fresh = board([1, 1, 2, 2, 3, 3])
        self.play(*([DEAD] * 12), "loading", fresh, None, fresh, fresh, fresh)
        self.assertEqual(self.click.call_args_list, [call(*RESET), LEFT])

    def test_timeout_survives_reentry_until_reenabled(self):
        self.task.config["_奇波时长上限(秒)"] = 0.5
        self.play(PAIR, PAIR)
        self.task.config["_奇波时长上限(秒)"] = 10
        self.play(board([1, 1, 2, 2]), board([1, 1, 2, 2]))
        self.click.assert_not_called()
        self.task._session_generation += 1
        self.play(PAIR, PAIR)
        self.click.assert_called_once_with(140, 240)
