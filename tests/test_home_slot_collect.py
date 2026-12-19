"""Exercise workshop collection against recorded panels and interrupted frame sequences."""

import unittest
from typing import NamedTuple
from unittest.mock import Mock, patch

import cv2
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.core.base_game_task import BaseGameTask
from src.data.home_buildings import HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS
from src.home.buildings import BuildingNavigator
from src.home.planner import Batch
from src.home.production import QUEUE_SLOT_CENTERS, ProductionPanel
from src.home.reading import HomeReadError
from src.home.workshop import Running, Workshop
from tests.test_home_fixtures import fixture_frame, screen_executor

BOARD, CARVING = 350000, 1200001


def batch(slot, item=BOARD, count=3):
    return Running(Batch(item, count, ()), slot, 0.0)


class Row(NamedTuple):
    item: int = BOARD
    progress: tuple[str, int] | None = ("3", 3)
    basket: bool = True


READY = (Row(),)
EMPTY = ()
WRONG = object()


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.clock = 0.0
        self.task = Mock()
        self.panel = Mock(task=self.task, building=HomeBuilding.WORKBENCH)
        self.worker = Workshop(self.panel)
        self.task.active_time.side_effect = lambda: self.clock
        self.panel.has_collection_basket.side_effect = lambda frame, index: frame[index].basket
        self.panel.on_building.side_effect = lambda frame: frame is not WRONG
        self.panel.count_idle_slots.side_effect = lambda frame: 4 - len(frame)
        self.panel.slot_progress.side_effect = lambda frame, index: frame[index].progress
        self.enterContext(
            patch("src.home.workshop.detail_area", side_effect=lambda frame, pos: frame[(pos[0] - 250) // 3].item)
        )
        self.enterContext(
            patch(
                "src.home.workshop.item_score", side_effect=lambda item, path: float(BACKPACK_ITEMS[item].icon == path)
            )
        )
        self.enterContext(patch("src.home.workshop.perceptual_hash", side_effect=lambda item: item))

    def frames(self, *frames):
        def feed():
            for index, frame in enumerate(frames):
                self.clock = index * 0.40
                if isinstance(frame, BaseException):
                    raise frame
                yield frame

        self.task.loop.return_value = feed()

    def test_same_product_and_quantity_in_multiple_slots_credited_only_once(self):
        rows = (Row(), Row(), Row(CARVING, ("1", 1)))
        self.frames(None, WRONG, rows, rows, EMPTY, EMPTY)
        result = self.worker.collect_ready([batch(2, CARVING, 1), batch(0), batch(1)])
        self.assertEqual(result, {0: 3, 1: 3, 2: 1})
        self.task.click.assert_called_once_with(0.132, QUEUE_SLOT_CENTERS[0] + 0.012, down_time=0.08)
        self.frames(EMPTY, EMPTY)
        with self.assertRaises(HomeReadError):
            self.worker.collect_ready([batch(0)])
        self.task.click.assert_called_once()

    def test_swallowed_input_retries_are_throttled_and_still_match_the_original_slot(self):
        self.frames(*([READY] * 8), EMPTY, EMPTY)
        self.assertEqual(self.worker.collect_ready([batch(0)]), {0: 3})
        self.assertEqual(self.task.click.call_count, 3)
        self.assertEqual(len(set(map(str, self.task.click.call_args_list))), 1)

    def test_delayed_confirmation_does_not_resend_after_any_change(self):
        self.frames(READY, READY, EMPTY, None, READY, READY, READY, READY, EMPTY, EMPTY)
        self.assertEqual(self.worker.collect_ready([batch(0)]), {0: 3})
        self.task.click.assert_called_once()


class RecordedCollectionTests(unittest.TestCase):
    def test_swinging_baskets_and_active_mill_slot_are_distinguished(self):
        executor = screen_executor()
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 accepts split feature templates without a COCO file.
        executor.feature_set = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        task = BaseGameTask(executor, Mock())
        worker = Workshop(ProductionPanel(BuildingNavigator(task), HomeBuilding.MILL))
        raw = fixture_frame("../home_mill/ja_mill.jpg", 176, 144)
        rows = [batch(i, item, 1) for i, item in enumerate((353006, 1400101, 1400401))]
        with patch.object(task, "sleep"), patch.object(task, "click") as click:
            for width in (1280, 1920, 2560, 3840):
                with self.subTest(width=width):
                    height = width * 9 // 16
                    executor.method.width, executor.method.height = width, height
                    frame = cv2.resize(raw, (width, height))
                    with patch.object(task, "loop", return_value=[frame, frame]):
                        self.assertTrue(worker.matches_slots(rows))
                        self.assertEqual([worker.remaining(row) for row in rows], [0, 0, 1])
                        with self.assertRaises(HomeReadError):
                            worker.collect_ready(rows)
            click.assert_not_called()
