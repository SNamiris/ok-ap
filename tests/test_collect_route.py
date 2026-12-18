"""Collection at recorded stops, including delayed tool and egg interactions."""

import logging
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
from ok import Box, TaskDisabledException
from ok.feature.FeatureSet import FeatureSet
from onnxocr.onnx_paddleocr import ONNXPaddleOcr

from src.config import config
from src.route.collect_scheduler import CollectScheduler
from src.route.default_scheduler import PointResult
from src.route.navigation import RouteNavigationError
from src.tasks.onetime.super_queue_task import SuperQueueTask

FIXTURES = Path(__file__).parent / "fixtures" / "gathering"


def prompt(name):
    crop = cv2.imread(str(FIXTURES / name))
    if crop is None:
        raise FileNotFoundError(FIXTURES / name)
    frame = np.zeros((1080, 1920, 3), np.uint8)
    h, w = crop.shape[:2]
    frame[541 : 541 + h, 1064 : 1064 + w] = crop
    return frame


class TestCollectRoute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 accepts None for split templates.
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        cls.flowers = prompt("two_flowers_ja.png")
        cls.empty = np.zeros_like(cls.flowers)
        cls.ore = prompt("two_dust_ore.png")
        cls.tree = prompt("red_fruit.png")
        cls.ocr = ONNXPaddleOcr(
            logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True
        )

    def task(self, *timeline):
        executor = Mock(config=config, locale="zh_CN", text_fix={}, ocr_po_translation=None, debug=False)
        executor.blocked_by_pause.return_value = False
        executor.feature_set = self.templates
        executor.method.width, executor.method.height = 1920, 1080
        task = SuperQueueTask(executor, SimpleNamespace(tr=str))
        frames = iter(timeline)
        now = 0.0

        def capture():
            nonlocal now
            now, frame = next(frames)
            return frame

        task.active_time = lambda: now
        task.next_frame = Mock(side_effect=capture)
        task.sleep = Mock()
        task._map_hud = Mock(return_value=True)
        task._can_drive = Mock(return_value=True)
        task._set_mounted = Mock(return_value=True)
        task.send_key = Mock(return_value=True)
        task.click = Mock()
        return task

    def test_delayed_prompt_multiple_rows_and_tools_at_one_stop(self):
        shrub = prompt("shrub_backlit_ja.png")  # F over a bright object scores 0.74 at 1080p.
        task = self.task(
            (0, self.empty),
            (0.3, self.empty),
            (0.5, self.flowers),
            (0.7, self.flowers),
            (0.9, self.empty),
            (1.2, shrub),
            (1.5, self.tree),
            (1.8, self.empty),
            (2.1, self.empty),
            (3.2, self.empty),
            (6.7, self.ore),
            (7.0, self.empty),
            (7.3, self.empty),
            (8.1, self.empty),
            (12.8, self.empty),
        )
        task.ocr = Mock(return_value=[Box(0, 0, 1, 1, name="低木", confidence=0.98)])
        with task.watching("collect") as scheduler:
            self.assertIsInstance(scheduler, CollectScheduler)
            self.assertIs(scheduler.on_point(0, 1), PointResult.NEXT)
        task._set_mounted.assert_called_once_with(False)
        self.assertEqual(task.active_time(), 12.8)
        self.assertEqual([c.args for c in task.send_key.call_args_list], [("f",)] * 5)
        self.assertEqual(task.ocr.call_count, 3)
        task.click.assert_not_called()

    def test_faint_f_crossed_by_ore_outline_requires_correct_column_and_matching_icon(self):
        ore = prompt("ore_outline_zh.png")
        no_icon = ore.copy()
        no_icon[:, 1139:] = 0
        wrong_column = ore.copy()
        wrong_column[:, 1075:1110] = 0
        wrong_column[:, 1096:1108] = ore[:, 1087:1099]
        for label, frame, count in (("ore", ore, 1), ("no icon", no_icon, 0), ("wrong column", wrong_column, 0)):
            with self.subTest(label=label):
                task = self.task((0, frame), (0.2, self.empty), (0.5, self.empty), (1, self.empty), (6.2, self.empty))
                self.assertIs(CollectScheduler(task, None).on_point(0, 1), PointResult.NEXT)
                self.assertEqual(task.send_key.call_count, count)
                self.assertEqual(task.active_time(), 6.2 if count else 1)

    def test_egg_reward_appears_after_field_looks_empty_and_another_row_follows(self):
        self.check_egg_reward("ja", self.flowers)
        self.check_egg_reward("zh", prompt("two_yams_zh.png"))

    def check_egg_reward(self, language, next_row):
        egg = prompt(f"egg_{language}.png")
        result = self.empty.copy()
        result[195:350, 768:1152] = cv2.imread(str(FIXTURES / f"egg_result_{language}.png"))
        for size in ((1920, 1080), (2560, 1440), (3840, 2160)):
            with self.subTest(language=language, size=size):
                row, popup, field, item = (cv2.resize(f, size) for f in (egg, result, self.empty, next_row))
                task = self.task(
                    (0, row),
                    (0.3, field),
                    (1, field),
                    (1.5, field),
                    (2.5, field),
                    (3.6, popup),
                    (4.3, field),
                    (4.5, item),
                    (4.8, field),
                    (5, field),
                    (5.7, field),
                )
                task.executor.method.width, task.executor.method.height = size
                task.executor.ocr_lib.return_value = self.ocr
                task._map_hud.side_effect = lambda frame: frame is not popup
                actions = Mock()
                actions.attach_mock(task.send_key, "key")
                actions.attach_mock(task.click, "click")
                CollectScheduler(task, None).on_point(0, 1)
                self.assertEqual([a[0] for a in actions.mock_calls], ["key", "click", "key"])
                self.assertEqual(task.click.call_args.args, (0.5, 0.94))
                self.assertEqual(task.active_time(), 5.7)

    def test_real_seed_shop_uses_the_pickup_icon_but_must_not_receive_f(self):
        shop = cv2.imread(str(FIXTURES.parents[2] / "ok_templates" / "seed_shop_interact.png"))
        assert shop is not None
        task = self.task((0, shop), (0.5, shop), (1, shop), (46, shop))
        task.executor.ocr_lib.return_value = self.ocr
        with self.assertRaisesRegex(RouteNavigationError, "收集超时"):
            CollectScheduler(task, None).on_point(0, 1)
        task.send_key.assert_not_called()
        task.click.assert_not_called()

    def test_only_stable_field_without_f_completes_an_empty_stop(self):
        task = self.task(*[(t, self.empty) for t in (0, 0.3, 0.6, 0.9, 1.1, 1.4, 1.9)])
        task._map_hud.side_effect = [True, True, False, False, True, True, True]
        task.ocr = Mock()
        self.assertIs(CollectScheduler(task, None).on_point(0, 1), PointResult.NEXT)
        self.assertEqual(task.active_time(), 1.9)
        task.send_key.assert_not_called()
        task.click.assert_not_called()
        task.ocr.assert_not_called()

    def test_unrelated_ambiguous_or_persistent_f_never_counts_as_finished(self):
        wrong_row = self.flowers.copy()
        wrong_row[541:595, 1140:1495] = 0
        ambiguous = self.flowers.copy()
        ambiguous[595:649, 1064:1120] = ambiguous[541:595, 1064:1120]
        for frame, allowed in ((self.flowers, False), (ambiguous, False), (wrong_row, False), (self.ore, True)):
            with self.subTest(allowed=allowed):
                task = self.task(*[(t, frame) for t in (0, 0.4, 1.2, 46)])
                task.ocr = Mock(return_value=[Box(0, 0, 1, 1, name="营地商店", confidence=0.99)])
                with self.assertRaisesRegex(RouteNavigationError, "收集超时"):
                    CollectScheduler(task, None).on_point(0, 1)
                self.assertEqual(task.send_key.called, allowed)
                task.click.assert_not_called()

    def test_lost_focus_cancel_and_failed_dismount_stop_input(self):
        task = self.task((0, self.tree))
        task._can_drive.side_effect = [True, True, False]
        with self.assertRaises(RouteNavigationError):
            CollectScheduler(task, None).on_point(0, 1)
        task.send_key.assert_not_called()
        task._can_drive.side_effect = None
        task._set_mounted.return_value = False
        with self.assertRaises(RouteNavigationError):
            CollectScheduler(task, None).on_point(0, 1)
        task.send_key.assert_not_called()

        task = self.task()
        task.next_frame.side_effect = [self.ore, TaskDisabledException()]
        with self.assertRaises(TaskDisabledException), task.watching("collect") as scheduler:
            scheduler.on_point(0, 1)
        self.assertIsNone(task.scheduler)
        self.assertEqual([c.args for c in task.send_key.call_args_list], [("f",)])

    def test_unknown_dialog_after_gather_does_not_get_clicked_or_count_as_empty(self):
        task = self.task((0, self.ore), (0.2, self.empty), (7, self.empty), (15, self.empty), (46, self.empty))
        task._map_hud.side_effect = lambda frame: frame is self.ore
        task.ocr = Mock(return_value=[])
        with self.assertRaisesRegex(RouteNavigationError, "收集超时"):
            CollectScheduler(task, None).on_point(0, 1)
        task.send_key.assert_called_once()
        task.click.assert_not_called()

    def test_missing_f_template_is_not_an_empty_point(self):
        task = self.task()
        task.feature_exists = Mock(return_value=False)
        with self.assertRaisesRegex(RouteNavigationError, "F 键提示模板"):
            CollectScheduler(task, None).on_point(0, 1)
        task.send_key.assert_not_called()
