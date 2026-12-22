"""Verify priority recipes against the actual planned stacks, including the last pre-start check."""

import unittest
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.data.home_buildings import HomeBuilding
from src.home.production import PICKER_USE_POS, ProductionPanel, StartedBatch
from src.home.reading import HomeReadError
from src.home.replenishment import plan_batches
from src.home.terminal import Rule
from src.home.workshop import MATERIAL_CENTERS, Workshop
from tests.test_home_fixtures import fixture_frame
from tests.test_terminal_dispatch import TerminalQueueFixture

STEW_HIGH = -18202002
DUMPLING_LOW = -18206403


class CookingRoundTests(TerminalQueueFixture):
    def test_stew_corrects_two_exact_stock_slots_before_reserving_once(self):
        # The game can skip stacks containing exactly one serving of corn flour or cabbage.
        self.live.update({1400505: 2, 1400504: 10, 1400405: 23, 1400304: 4, 400602: 2, 400601: 10})
        with self.home.edit() as state:
            state.set_rules([Rule(STEW_HIGH, 1)])
        machine = self.buildings("cooking_shop")[HomeBuilding.COOKING_SHOP]
        submit = machine.enqueue
        prefill, first, final = (4, 5, 4, 1), (5, 5, 4, 1), (5, 5, 4, 2)
        task = Mock()
        task.active_time.side_effect = lambda: self.now
        task.sleep.side_effect = self.sleep
        task.verify_home_session.side_effect = self.host.verify_home_session
        # Dropped switch and picker clicks, a missing frame, a delayed selection and a stale preview.
        task.loop.side_effect = [
            [prefill, None, prefill, prefill],
            [prefill, prefill, None, "unknown", prefill, "picker"],
            ["picker", "picker", "selected", "selected", None, first],
            [first, "picker"],
            ["picker", "selected", final],
            [first, final, final],
            [final, final],
        ]
        panel = ProductionPanel(Mock(task=task), machine.building)
        panel.read_queue = Mock(return_value=(prefill, 4))
        panel.open_recipe = Mock(return_value=prefill)
        switch = (0.75, 0.65)
        panel._quality_control = Mock(side_effect=[("low", *switch), ("low", *switch), ("high", *switch)])
        panel.on_recipe = Mock(side_effect=lambda f, _: isinstance(f, tuple))
        panel.on_building = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel._quantity = Mock(return_value=1)
        panel.count_idle_slots = Mock(side_effect=lambda _: machine.free_slots())
        panel.slot_quantity = Mock(return_value=1)

        def enqueue(batch, before_start):
            def click(x, y, **kwargs):
                if (x, y) == (0.820, 0.839):
                    submit(batch, lambda *_: None)

            task.click.side_effect = click
            machine.idle_slot = 0
            return Workshop(panel).enqueue(batch, before_start)

        machine.enqueue = enqueue
        with (
            patch("src.home.workshop.ingredient_grade", side_effect=lambda f, i: f[i]),
            patch("src.home.workshop.product_grade", return_value=4),
            patch("src.home.workshop.detail_area"),
            patch("src.home.workshop.item_score", return_value=1),
            patch("src.home.production.material_choice_info", side_effect=lambda f: f in ("picker", "selected")),
            patch("src.home.production.reference_frame", side_effect=lambda f: f),
            patch("src.home.production.material_slot_selected", side_effect=lambda f, x: f == "selected"),
            patch("src.home.production.read_batch_duration", return_value=80),
        ):
            self.finish(self.round, production=False)
        self.assertEqual(self.starts, [(STEW_HIGH, 1)])
        self.assertEqual(self.home.read().running, {STEW_HIGH: 1})
        self.assertEqual([self.live[k] for k in (1400505, 1400504, 400602, 400601)], [0, 10, 0, 10])
        self.assertEqual(panel._quality_control.call_args_list, [call(prefill)] * 3)
        self.assertEqual(panel._quantity.call_args_list, [call(final), call(final)])
        corn, cabbage = [(x / 1920, y / 1080) for x, y in (MATERIAL_CENTERS[0], MATERIAL_CENTERS[3])]
        self.assertEqual(
            [c.args for c in task.click.call_args_list],
            [switch] * 2
            + [corn] * 3
            + [(1249 / 1920, 420 / 1080)] * 2
            + [PICKER_USE_POS] * 2
            + [cabbage, (805 / 1920, 420 / 1080), PICKER_USE_POS, (0.820, 0.839)],
        )


class CookingSelectionTests(unittest.TestCase):
    def setUp(self):
        self.panel = Mock(building=HomeBuilding.COOKING_SHOP)
        self.panel._quality_control.return_value = None
        self.panel.start_batch.return_value = StartedBatch(0, 1, 0)
        self.workshop = Workshop(self.panel)

    def test_low_priority_dumpling_corrects_only_the_graded_slot(self):
        job = plan_batches(DUMPLING_LOW, {400101: 4, 400105: 8, 308010: 1}, slots=1)[0]
        # Reuse the first slot's star strip and the shared wheat picker.
        prefill = fixture_frame("stew5111.png", 1250, 350)
        final = fixture_frame("stew1111.png", 1250, 350)
        picker = fixture_frame("../home_mill/ja_picker.jpg", 300, 240)
        task = Mock()
        panel = ProductionPanel(Mock(task=task), HomeBuilding.COOKING_POT)
        workshop = Workshop(panel)
        panel.read_queue = Mock(return_value=(prefill, 4))
        panel.open_recipe = Mock(return_value=prefill)
        panel.on_recipe = Mock(return_value=True)
        panel._quality_control = Mock(return_value=None)
        panel.start_batch = Mock(return_value=StartedBatch(0, 1, 0))
        task.loop.side_effect = [[None, prefill], [prefill], [prefill, picker], [picker, final]]
        with self.assertRaises(HomeReadError):
            workshop.enqueue(job)
        panel.start_batch.assert_not_called()
        task.click.assert_not_called()
        panel._quality_control.return_value = ("low", 0, 0)
        workshop.enqueue(job)
        x, y = MATERIAL_CENTERS[0]
        self.assertEqual([c.args for c in task.click.call_args_list], [(x / 1920, y / 1080), PICKER_USE_POS])
        verify = panel.start_batch.call_args.kwargs["selection_ok"]
        self.assertFalse(verify(prefill))
        self.assertTrue(verify(final))

    def test_matching_prefill_allows_promotion_but_requires_readable_product(self):
        frame = fixture_frame("stew5111.png", 1250, 350)
        job = plan_batches(STEW_HIGH, {1400505: 2, 1400401: 4, 1400301: 2, 400601: 2}, slots=1)[0]
        self.panel.read_queue.return_value = (frame, 4)
        self.panel.refresh_quality.return_value = frame
        with patch.object(self.workshop, "_picker") as picker:
            self.workshop.enqueue(job)
        picker.assert_not_called()
        verify = self.panel.start_batch.call_args.kwargs["selection_ok"]
        self.assertTrue(verify(frame))
        self.assertFalse(verify(fixture_frame("stew1111.png", 1250, 350)))
        with patch("src.home.workshop.product_grade", return_value=0):
            self.assertFalse(verify(frame))
        self.panel.no_upgrade_chance.assert_not_called()

    def test_unverified_or_interrupted_selection_never_starts(self):
        frame = fixture_frame("stew1111.png", 1250, 350)
        job = plan_batches(STEW_HIGH, {1400505: 2, 1400401: 4, 1400301: 2, 400601: 2}, slots=1)[0]
        self.panel.read_queue.return_value = (frame, 4)
        self.panel.refresh_quality.return_value = frame
        with (
            patch.object(self.workshop, "_picker", return_value=frame) as picker,
            patch.object(self.workshop, "_select", return_value=frame) as select,
            patch("src.home.workshop.item_score", return_value=0) as score,
        ):
            with self.assertRaises(HomeReadError):
                self.workshop.enqueue(job)
            select.assert_not_called()
            score.return_value = 1
            with self.assertRaises(HomeReadError):
                self.workshop.enqueue(job)
            picker.side_effect = TaskDisabledException()
            with self.assertRaises(TaskDisabledException):
                self.workshop.enqueue(job)
        self.panel.start_batch.assert_not_called()

    def test_exact_star_still_requires_matching_product_without_promotion(self):
        frame = fixture_frame("stew1111.png", 1250, 350)
        job = plan_batches(9001401, {1400501: 2, 1400401: 4, 1400301: 2, 400601: 2}, slots=1)[0]
        self.panel.read_queue.return_value = (frame, 4)
        self.panel.refresh_quality.return_value = frame
        self.workshop.enqueue(job)
        verify = self.panel.start_batch.call_args.kwargs["selection_ok"]
        self.panel.no_upgrade_chance.return_value = False
        self.assertFalse(verify(frame))
        self.panel.no_upgrade_chance.return_value = True
        self.assertTrue(verify(frame))
        with patch("src.home.workshop.product_grade", return_value=2):
            self.assertFalse(verify(frame))

    def test_mill_still_checks_priority_or_matches_manual_product_grade(self):
        job = plan_batches(-801002, {400301: 3}, slots=1)[0]
        self.panel.building = HomeBuilding.MILL
        mill = Workshop(self.panel)
        self.panel.read_queue.return_value = ("frame", 4)
        with (
            patch("src.home.workshop.ingredient_grade", return_value=1),
            patch("src.home.workshop.product_grade", return_value=1) as product,
        ):
            self.panel._quality_control.return_value = ("high", 0, 0)
            mill.enqueue(job)
            self.panel.refresh_quality.assert_called_once_with(job.recipe, "high", force=True)
            verify = self.panel.start_batch.call_args.kwargs["selection_ok"]
            self.assertTrue(verify("frame"))
            self.panel._quality_control.return_value = ("low", 0, 0)
            self.assertFalse(verify("frame"))

            self.panel._quality_control.return_value = None
            self.panel.has_red_ingredient_count.return_value = False
            self.panel.task.loop.return_value = ["frame"]
            mill.enqueue(job)
            self.panel.refresh_quality.assert_called_once()
            verify = self.panel.start_batch.call_args.kwargs["selection_ok"]
            self.assertTrue(verify("frame"))
            product.return_value = 2
            self.assertFalse(verify("frame"))
