"""Per-recipe guards for standalone and embedded production."""

import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from src.data.home_orders import FOOD_PRIORITIES, TERMINAL_RECIPES
from src.data.home_products import HOME_PRODUCTS
from src.home.reading import HomeReadError
from src.home.terminal import EquipRequest, Slot, TerminalState
from src.tasks.home_production.conflicts import apply_terminal_limits, pending_conflicts, recipe_for
from src.tasks.home_production.models import ProductionEntry
from src.tasks.home_production.navigator import ObservedQueue, ProductionStation
from src.tasks.home_production.progress import PendingStart, ProductionProgress, StartGuard, pending_starts
from src.tasks.home_production.reading import QueueSlot
from src.tasks.home_production.scheduler import ProductionScheduler

BOARD = 350000
WOOD = 300000
SALT = 353006
A = "acc_00000000000a"
B = "acc_00000000000b"


class ProductionConflictTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("src.tasks.home_production.progress.PRODUCTION_PROGRESS_DIR", directory))

    def test_unconfirmed_click_is_scoped_by_account_and_exact_slot(self):
        row = ProductionEntry("mill", "wheat_flour", None, quality="low")
        station = ProductionStation("mill", 3)
        guard = StartGuard(A)
        guard.reserve(station, row, 2, None)
        record = pending_starts(A)[0]
        self.assertEqual((record.quality, record.index, record.quantity), ("low", 2, None))
        self.assertEqual(pending_conflicts(A), ({"mill"}, set(range(1400101, 1400106))))
        self.assertEqual(pending_conflicts(B), (set(), set()))
        with self.assertRaises(HomeReadError):
            guard.confirm(station, row, 1)
        self.assertEqual(pending_starts(A), [record])
        guard.confirm(station, row, 2)
        self.assertFalse(pending_starts())
        guard.reserve(station, row, 2, None)
        record.clear()
        self.assertEqual(pending_starts(A), [guard.pending])

    def test_reset_of_the_same_fixed_target_on_another_account_keeps_the_first_start(self):
        row = ProductionEntry("mill", "salt", 5)
        first = ProductionProgress([row], A, str)
        second = ProductionProgress([row], B, str)
        first.save(start=PendingStart(A, "mill", 2, row.product, row.quality, 1, 5))
        second.save()
        second.restore()
        second.clear()
        with self.assertRaisesRegex(HomeReadError, "待核对"):
            first.restore()
        self.assertEqual(pending_conflicts(A), ({"mill"}, {SALT}))
        self.assertEqual(pending_conflicts(B), (set(), set()))
        self.assertEqual(pending_conflicts(""), (set(), set()))
        first.clear()
        self.assertEqual(pending_conflicts(A), (set(), set()))

    def test_product_keys_resolve_by_recipe_and_building_including_exceptions(self):
        missing = set()
        mapped = set()
        for key, product in HOME_PRODUCTS.items():
            for building in product.buildings:
                row = ProductionEntry(building, key, None)
                recipe = recipe_for(row)
                if recipe is None:
                    missing.add((key, building))
                else:
                    self.assertEqual(recipe.name, product.name)
                    self.assertIn(building, recipe.buildings)
                    mapped.add((key, building))
        self.assertEqual(len(mapped), 175)
        self.assertEqual(
            missing,
            {
                ("medium_popo_cake", "cooking_pot"),
                ("medium_popo_cake", "cooking_shop"),
                ("large_popo_cake", "cooking_shop"),
            },
        )
        self.assertIsNone(recipe_for(ProductionEntry("mill", "softwood_board", 1)))
        row = ProductionEntry("elemental_kiln", "hard_stone", 1)
        self.assertEqual(recipe_for(row), TERMINAL_RECIPES[301001])

    def test_pending_request_protects_same_product_but_does_not_reserve_its_inputs(self):
        state = TerminalState()
        state.request(BOARD, 1)
        salt = ProductionEntry("mill", "salt", 5)
        charcoal = ProductionEntry("furnace", "charcoal", None)
        board = ProductionEntry("workshop", "softwood_board", None)
        entries = [salt, charcoal, board]
        self.assertTrue(apply_terminal_limits(state, entries, str))
        self.assertEqual([e.needs_batch for e in entries], [True, True, False])
        self.assertEqual(state.pending[0].remaining, 1)
        state.cancel_pending()
        self.assertTrue(apply_terminal_limits(state, entries, str))
        self.assertTrue(all(row.needs_batch for row in entries))

    def test_same_building_and_its_outputs_are_protected_without_blocking_other_buildings(self):
        state = TerminalState(running=Counter({BOARD: 3}), slots=[Slot("workbench", 1, BOARD, 3, 100, 0)])
        entries = [
            ProductionEntry("workbench", "mini_wolf_god_figurine", 2),
            ProductionEntry("workshop", "softwood_board", 2),
            ProductionEntry("workshop", "chick_woodcarving", 2),
            ProductionEntry("mill", "salt", None),
        ]
        self.assertFalse(apply_terminal_limits(state, entries, str))
        self.assertEqual([e.needs_batch for e in entries], [False, False, False, True])
        self.assertEqual(state.running, {BOARD: 3})

    def test_unlocated_batches_protect_each_possible_building_and_unknown_recipe(self):
        for status in ("uncertain", "running"):
            with self.subTest(status=status):
                state = TerminalState()
                getattr(state, status)[BOARD] = 2
                rows = [
                    ProductionEntry("workshop", "hardwood_board", 1),
                    ProductionEntry("workbench", "mini_wolf_god_figurine", None),
                    ProductionEntry("cooking_pot", "medium_popo_cake", 1),
                    ProductionEntry("mill", "salt", 1),
                ]
                self.assertFalse(apply_terminal_limits(state, rows, str))
                self.assertEqual([e.needs_batch for e in rows], [False, False, False, True])

    def test_confirmed_building_on_pending_click_leaves_other_compatible_buildings_available(self):
        state = TerminalState()
        state.reserve_start(BOARD, 2, building="workbench", index=1)
        rows = [
            ProductionEntry("workbench", "mini_wolf_god_figurine", None),
            ProductionEntry("workshop", "hardwood_board", 1),
        ]
        self.assertFalse(apply_terminal_limits(state, rows, str))
        self.assertEqual([e.needs_batch for e in rows], [False, True])

    def test_unmapped_recipe_remains_available_when_nothing_is_reserved(self):
        row = ProductionEntry("cooking_shop", "large_popo_cake", None)
        state = TerminalState()
        self.assertTrue(apply_terminal_limits(state, [row], str))
        self.assertTrue(row.needs_batch)
        state.delivery[BOARD] = 3
        apply_terminal_limits(state, [row], str)
        self.assertFalse(row.needs_batch)

    def test_order_reservations_protect_each_selectable_ingredient_and_non_default_recipes(self):
        cases = (
            (WOOD, "furnace", "charcoal"),
            (300001, "smeltery", "charcoal"),
            (1400105, "cooking_pot", "golden_wheat_bread"),
            (SALT, "cooking_shop", "tomato_baked_eggs"),
            (303004, "elemental_kiln", "void_iron_ore"),
        )
        for ingredient, building, product in cases:
            with self.subTest(product=product, ingredient=ingredient):
                state = TerminalState(delivery=Counter({ingredient: 1}))
                entries = [ProductionEntry(building, product, n, quality="low") for n in (None, 10)]
                apply_terminal_limits(state, entries, str)
                for entry in entries:
                    self.assertFalse(entry.needs_batch)
                    self.assertIn("预留", entry.conflict)
                    self.assertFalse(entry.out_of_materials)
        # Recipe ID 302001 is also a backpack item ID, with a different meaning.
        state = TerminalState(delivery=Counter({302001: 1}))
        row = ProductionEntry("workbench", "softwood_board", 1)
        apply_terminal_limits(state, [row], str)
        self.assertTrue(row.needs_batch)

    def test_priority_request_blocks_all_possible_output_grades_only(self):
        state = TerminalState()
        high = next(k for k, v in FOOD_PRIORITIES.items() if v == "high" and TERMINAL_RECIPES[k].name == "金麦面粉")
        state.request(high, 2)
        entries = [ProductionEntry("mill", product, None, quality="low") for product in ("wheat_flour", "salt")]
        self.assertTrue(apply_terminal_limits(state, entries, str))
        self.assertEqual([e.needs_batch for e in entries], [False, True])

    def test_equipment_backlog_does_not_block_and_in_flight_protects_collection(self):
        req = EquipRequest(50016, 1)
        state = TerminalState(equip_requests=[req])
        salt = ProductionEntry("mill", "salt", None)
        self.assertTrue(apply_terminal_limits(state, [salt], str))
        req.in_flight = 1
        self.assertFalse(apply_terminal_limits(state, [salt], str))
        self.assertTrue(salt.needs_batch)

    def test_safe_visit_never_clicks_collect_even_if_a_stack_is_ready(self):
        ui = Mock()
        frame = ui._open_station.return_value
        station = ProductionStation("mill", 2)
        scheduler = ProductionScheduler(ui, collect=False)
        for idle in (1, None):
            with self.subTest(idle=idle):
                ui._observed_queue.return_value = ObservedQueue([QueueSlot(0.54, 2, 2)], idle)
                self.assertIs(scheduler._make_room(station), frame if idle else None)
        ui.click.assert_not_called()
        ui._collection_point.assert_not_called()


if __name__ == "__main__":
    unittest.main()
