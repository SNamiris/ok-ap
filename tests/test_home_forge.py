"""Verify forging quantities and stop after the requested equipment is collected."""

import unittest
from unittest.mock import Mock, patch

from cv2.typing import MatLike
from ok import TaskDisabledException

from src.config import config
from src.core.base_game_task import BaseGameTask
from src.data.home_forging import (
    EQUIPMENT_TARGETS,
    FORGING_RECIPES,
)
from src.data.lang import get_lang_accessor
from src.home.buildings import BuildingNavigator
from src.home.forge import (
    FORGE_MAX_POS,
    FORGE_PLUS_POS,
    FORGE_START_POS,
    ForgePanel,
    ForgeRunner,
    ForgeRunResult,
    ForgeStatus,
)
from src.home.inventory import HomeInventory
from src.home.production import (
    BatchUnconfirmed,
)
from src.home.reading import HomeReadError
from tests.test_home_fixtures import fixture_frame


class ForgeAutomationTests(unittest.TestCase):
    def setUp(self) -> None:
        executor = Mock(config=config, locale="zh_CN", pause_start=None, text_fix={}, ocr_po_translation=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        self.task = BaseGameTask(executor, Mock(tr=str))
        self.task.lang = get_lang_accessor("zh_CN")
        self.task.tr = lambda message: message
        self.tick = 0.0
        self.task.active_time = lambda: self.tick
        self.task.sleep = Mock(side_effect=self._advance)
        self.clicks: list[tuple[float, float]] = []
        self.task.click = Mock(side_effect=self._record_click)
        self.nav = BuildingNavigator(self.task)
        self.panel = ForgePanel(self.nav)

    def _advance(self, seconds: float) -> bool:
        self.tick += max(seconds, 0.01)
        return True

    def _record_click(self, x: float, y: float, **_kwargs: object) -> bool:
        self.clicks.append((round(x, 4), round(y, 4)))
        return True

    def _replay_frames(self, frames: list[MatLike]) -> None:
        iterator = iter(frames)
        last = frames[-1]

        def next_frame() -> MatLike:
            self.tick += 0.05
            try:
                current = next(iterator)
            except StopIteration:
                current = last
            self.task.executor.frame = current
            return current

        self.task.next_frame = next_frame

    def test_start_batch_corrects_quantity_and_retries_only_on_intact_preview(self) -> None:
        recipe = FORGING_RECIPES["blazing_flame_guard_4"]
        detail = fixture_frame("../home_forge/detail_lieyan_4_max4.webp", 965, 268)
        self.panel.on_building = Mock(return_value=True)

        self.panel.read_quantity = Mock(side_effect=[1, 2, 2])
        self.panel.count_idle_slots = Mock(side_effect=[4, 4, 2, 2, 2])
        self.panel.count_claim_baskets = Mock(return_value=0)
        self._replay_frames([detail] * 8)

        actual = self.panel.start_batch(detail, recipe, requested=2, free_slots=4)
        self.assertEqual(actual, 2)
        self.assertEqual(
            self.clicks,
            [
                (round(FORGE_PLUS_POS[0], 4), round(FORGE_PLUS_POS[1], 4)),
                (round(FORGE_START_POS[0], 4), round(FORGE_START_POS[1], 4)),
            ],
        )

        self.clicks.clear()
        self.panel.read_quantity = Mock(side_effect=[1] + [4] * 100)
        self.panel.count_idle_slots = Mock(return_value=4)
        self._replay_frames([detail] * 80)

        with self.assertRaises(BatchUnconfirmed):
            self.panel.start_batch(detail, recipe, requested=4, free_slots=4)

        start_coord = (round(FORGE_START_POS[0], 4), round(FORGE_START_POS[1], 4))
        max_coord = (round(FORGE_MAX_POS[0], 4), round(FORGE_MAX_POS[1], 4))
        self.assertEqual(self.clicks[0], max_coord)
        self.assertGreater(self.clicks.count(start_coord), 1)

    def test_runner_initial_claim_home_and_count_completes_without_entering_forge(self) -> None:
        target_equip = EQUIPMENT_TARGETS["equip_50144"]  # 无瑕重刃
        runner = ForgeRunner(self.task)
        runner._enter_forge = Mock()
        events: list[str] = []

        with (
            patch("src.home.forge.claim_home", side_effect=lambda _t: events.append("claim_home")) as claim_mock,
            patch.object(
                HomeInventory,
                "count_equipment",
                side_effect=lambda _eq: (events.append("count_equipment"), 6)[1],
            ) as count_mock,
        ):
            result = runner.run(target_equip, 6)

        self.assertEqual(events, ["claim_home", "count_equipment"])
        claim_mock.assert_called_once_with(self.task)
        count_mock.assert_called_once_with(target_equip)
        runner._enter_forge.assert_not_called()
        self.assertIsInstance(result, ForgeRunResult)
        self.assertEqual(result.status, ForgeStatus.COMPLETED)
        self.assertEqual(result.current_count, 6)
        self.assertTrue(result.checked)
        self.assertEqual(result.started, 0)
        self.assertEqual(result.claimed_batches, 0)

        checked_states: list[tuple[int, bool, ForgeStatus]] = []
        with (
            patch("src.home.forge.claim_home", side_effect=HomeReadError("claim failed")),
        ):
            failed_before_count = runner.run(
                target_equip,
                2,
                on_progress=lambda r: checked_states.append((r.current_count, r.checked, r.status)),
            )
        self.assertFalse(failed_before_count.checked)
        self.assertEqual(
            checked_states,
            [
                (0, False, ForgeStatus.IN_PROGRESS),
                (0, False, ForgeStatus.READ_FAILED),
            ],
        )

        with (
            patch("src.home.forge.claim_home", side_effect=TaskDisabledException()),
            self.assertRaises(TaskDisabledException),
        ):
            runner.run(target_equip, 6)
