"""Demand planning with local readings, never a game session or saved account."""

import unittest
from collections import Counter
from dataclasses import replace
from unittest.mock import Mock, patch

from src.data.home_buildings import HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids
from src.home.demand import plan_demand
from src.home.planner import PARTICLES, Batch, Order, Plan, plan_items, plan_orders
from src.home.reading import HomeReadError

WOOD, HARDWOOD, BOARD, CHARCOAL, CARVING = 300000, 300001, 350000, 350006, 1200001
STONE, BRICK = 301000, 351000


class DemandTests(unittest.TestCase):
    def plan(self, orders, counts, **kwargs):
        self.reads = []
        known = set(kwargs.get("stock", {}))

        def read(keys):
            self.assertTrue(keys)
            self.assertLess(keys, BACKPACK_ITEMS.keys())
            self.assertTrue(keys.isdisjoint(known), f"Repeated read: {keys & known}")
            self.reads.append(set(keys))
            known.update(keys)
            return Counter({key: counts.get(key, 0) for key in keys})

        return plan_demand(orders, read, **kwargs)

    def test_extra_quantity_ignores_finished_stock_and_stops_at_available_intermediate(self):
        order = Order(CARVING, 1)
        accepted, plan, counts = self.plan([order], {BOARD: 5}, stock={CARVING: 7})
        self.assertEqual(self.reads, [{BOARD}])
        self.assertEqual(accepted, [order])
        self.assertEqual(plan.jobs, [Batch(CARVING, 1, ((BOARD, 5),))])
        self.assertEqual(counts, {CARVING: 7, BOARD: 5})
        self.assertNotIn(WOOD, counts)

    def test_gathers_a_whole_layer_and_expands_only_the_short_branches(self):
        orders = [Order(CARVING, 10), Order(BRICK, 2)]
        stock = {BOARD: 20, WOOD: 90, STONE: 6}
        accepted, plan, seen = self.plan(iter(orders), stock)
        self.assertEqual(self.reads, [{BOARD, STONE}, {WOOD}])
        self.assertEqual(accepted, orders)
        self.assertEqual(plan.production, {BOARD: 30, CARVING: 10, BRICK: 2})
        self.assertEqual(plan, plan_items(orders, stock))
        self.assertEqual(seen, stock)
        # Building discovery may require a replan in the same visit.
        allowed = {HomeBuilding.WORKBENCH, HomeBuilding.SMELTERY}
        self.assertEqual(self.plan(orders, {}, stock=seen, buildings=allowed)[1], plan)
        self.assertEqual(self.reads, [])

    def test_new_card_stock_is_not_added_twice_and_zero_stays_known(self):
        orders = [Order(BOARD, 5), Order(BOARD, 5)]
        for initial in (0, 3, 6, 10):
            with self.subTest(initial=initial):
                accepted, plan, seen = self.plan(orders, {WOOD: 30}, stock={BOARD: initial}, board=True)
                self.assertEqual(accepted, orders)
                self.assertEqual(plan.production[BOARD], 10 - initial)
                self.assertEqual(plan.kept[BOARD], initial)
                self.assertEqual(plan.targets[BOARD], 10 - initial)
                self.assertEqual(self.reads, [] if initial == 10 else [{WOOD}])
                self.assertIn(BOARD, seen)
                self.assertEqual(seen[BOARD], initial)
        self.plan(orders, {BOARD: 3, WOOD: 21}, board=True)
        self.assertEqual(self.reads, [{BOARD}, {WOOD}])

    def test_preserves_delivery_and_material_reservations_without_changing_observations(self):
        stock = {BOARD: 4, WOOD: 9}
        reserved = {BOARD: 2, WOOD: 3}
        orders = [Order(BOARD, 3), Order(BOARD, 2)]
        accepted, plan, seen = self.plan(orders, {}, stock=stock, reserved=reserved, board=True)
        self.assertEqual(self.reads, [])
        self.assertEqual(accepted, orders[:1])
        self.assertEqual(plan.kept, {BOARD: 2})
        self.assertEqual(plan.used, {WOOD: 3})
        self.assertEqual(stock, {BOARD: 4, WOOD: 9})
        self.assertEqual(seen, stock)
        self.assertEqual(reserved, {BOARD: 2, WOOD: 3})
        self.assertIsNot(seen, stock)

    def test_rejected_requests_do_not_consume_inputs_for_independent_work(self):
        blocked, doable = Order(CARVING, 2), Order(BOARD, 1)
        accepted, plan, _ = self.plan([blocked, doable], {BOARD: 6, WOOD: 3})
        self.assertEqual(accepted, [doable])
        self.assertEqual(plan.production, {BOARD: 1})
        self.assertEqual(plan.used, {WOOD: 3})
        self.assertEqual(plan.missing, {WOOD: 12})
        self.assertEqual(self.reads, [{BOARD, WOOD}])

    def test_board_chooses_more_complete_cards_and_keeps_duplicate_positions(self):
        a = Order(BOARD, 6)
        b = Order(BOARD, 3)
        c = Order(BOARD, 3)
        orders = [a, b, c]
        accepted, plan, _ = self.plan(orders, {BOARD: 1, WOOD: 15}, board=True)
        self.assertEqual(accepted, [b, c])
        self.assertIs(accepted[0], b)
        self.assertIs(accepted[1], c)
        self.assertEqual(plan.production, {BOARD: 5})
        self.assertEqual(self.reads, [{BOARD}, {WOOD}])

    def test_fixed_materials_precede_alternatives_even_with_a_blocked_order(self):
        orders = [Order(CHARCOAL, 4), Order(BOARD, 1), Order(350001, 1)]
        stock = {WOOD: 4, HARDWOOD: 6}
        for board in (False, True):
            with self.subTest(board=board):
                accepted, plan, _ = self.plan([*orders, Order(BRICK, 1)], stock, board=board)
                self.assertEqual(accepted, orders)
                self.assertEqual(plan.used, stock)
                self.assertEqual([j.inputs for j in plan.jobs if j.item == CHARCOAL], [((WOOD, 1),), ((HARDWOOD, 1),)])
                self.assertEqual(plan.missing, {} if board else {STONE: 3})

    def test_only_checks_alternatives_when_mandatory_materials_leave_a_shortage(self):
        orders = [Order(CHARCOAL, 4)]
        _, plan, _ = self.plan(orders, {}, stock={WOOD: 4})
        self.assertEqual(self.reads, [])
        self.assertEqual(plan.used, {WOOD: 4})
        _, plan, _ = self.plan([*orders, Order(BOARD, 1)], {HARDWOOD: 3}, stock={WOOD: 4})
        self.assertEqual(self.reads, [{HARDWOOD}])
        self.assertEqual(plan.used, {WOOD: 4, HARDWOOD: 3})

    def test_known_preferred_mixture_needs_no_other_grade_or_raw_material(self):
        ready = {1400504: 2, 1400404: 4, 1400304: 2, 400604: 2}
        _, plan, seen = self.plan([Order(9001404, 1)], {}, stock=ready)
        self.assertEqual(self.reads, [])
        self.assertEqual(plan.used, ready)
        self.assertEqual(seen, ready)

    def test_kiln_requires_permission_and_currency_never_goes_to_the_backpack(self):
        orders = [Order(353005, 1)]
        stock = {303000: 81, CHARCOAL: 1}
        accepted, _, _ = self.plan(orders, stock, board=True)
        self.assertEqual(accepted, [])
        self.assertNotIn(303000, set.union(*self.reads))
        _, plan, seen = self.plan(orders, stock, board=True, kiln=True)
        self.assertEqual(plan.used[PARTICLES], 39)
        self.assertNotIn(PARTICLES, seen)
        for amount in (0, 38, 39):
            available = {**seen, PARTICLES: amount}
            accepted, plan, _ = self.plan(orders, {}, board=True, kiln=True, stock=available)
            self.assertEqual((accepted, plan), plan_orders(orders, available, kiln=True))
            self.assertEqual(self.reads, [])

    def test_inaccessible_buildings_do_not_trigger_raw_ingredient_queries(self):
        accepted, plan, seen = self.plan([Order(CARVING, 1)], {}, buildings={HomeBuilding.MILL})
        self.assertEqual((accepted, plan.missing), ([], {CARVING: 1}))
        self.assertEqual((self.reads, seen), ([], {}))
        accepted, _, _ = self.plan([Order(CARVING, 1)], {}, buildings=set(), stock={CARVING: 1}, board=True)
        self.assertEqual(accepted, [Order(CARVING, 1)])
        self.assertEqual(self.reads, [])

    def test_exact_grade_bread_only_queries_one_flour_and_its_wheat_if_needed(self):
        orders = [Order(9000102, 1)]
        _, plan, _ = self.plan(orders, {1400102: 6})
        self.assertEqual(self.reads, [{1400102}])
        self.assertEqual(plan.production, {9000102: 1})
        _, plan, _ = self.plan(orders, {1400102: 4, 400102: 6})
        self.assertEqual(self.reads, [{1400102}, {400102}])
        self.assertEqual(plan.production, {1400102: 2, 9000102: 1})
        self.plan(orders, {}, buildings={HomeBuilding.COOKING_SHOP})
        self.assertEqual(self.reads, [{1400102}])

    def test_priority_prefers_existing_flour_and_never_scans_synthetic_ids(self):
        key = next(k for k, mode in FOOD_PRIORITIES.items() if mode == "high" and 9000101 in output_ids(k))
        _, plan, _ = self.plan([Order(key, 2)], {1400105: 6, 1400102: 6, 400105: 18})
        self.assertEqual(self.reads, [set(range(1400101, 1400106))])
        self.assertEqual(plan.used, {1400105: 6, 1400102: 6})
        with self.assertRaises(ValueError):
            self.plan([Order(key, 1)], {}, board=True)

    def test_mixed_grades_and_mill_follow_the_existing_recipe_constraints(self):
        for key, qty, stock in (
            (9001703, 1, {400701: 6, 400204: 4}),
            (9004202, 2, {400201: 1, 400202: 1, 400501: 1, 400502: 1, 400702: 1, 400703: 2}),
            (9002604, 1, {1400603: 4, 1400104: 6, 1400205: 4, 308000: 1}),
        ):
            with self.subTest(key=key):
                orders = [Order(key, qty)]
                accepted, plan, _ = self.plan(orders, stock)
                self.assertEqual(accepted, orders)
                self.assertEqual(plan, plan_items(orders, stock))

    def test_read_must_return_explicit_nonnegative_quantities(self):
        for result in (None, Counter(), {WOOD: -1}, {WOOD: "3"}, {WOOD: True}, {WOOD: None}):
            with self.subTest(result=result), self.assertRaises(HomeReadError):
                plan_demand([Order(BOARD, 1)], Mock(return_value=result))
        bad_read = Mock(side_effect=HomeReadError("failed to read"))
        with self.assertRaisesRegex(HomeReadError, "failed to read"):
            plan_demand([Order(BOARD, 1)], bad_read)
        bad_read.assert_called_once_with({WOOD})
        self.assertEqual(plan_demand([], bad_read), ([], Plan(), Counter()))

    def test_rejects_invalid_inputs_before_any_game_access(self):
        reader = Mock()
        for stock in ({WOOD: -1}, {WOOD: True}, {99999999: 1}):
            with self.subTest(stock=stock), self.assertRaises(HomeReadError):
                plan_demand([Order(BOARD, 1)], reader, stock=stock)
        for order in (Order(BOARD, 0), Order(BOARD, -2), Order(PARTICLES, 1)):
            with self.subTest(order=order), self.assertRaises(ValueError):
                plan_demand([order], reader)
        reader.assert_not_called()

    def test_catalog_agrees_with_full_planner_for_empty_and_supplied_inventories(self):
        for source in ({}, dict.fromkeys(BACKPACK_ITEMS, 100)):
            for item in TERMINAL_RECIPES:
                with self.subTest(item=item, supplied=bool(source)):
                    orders = [Order(item, 1)]
                    expected = plan_items(orders, source, kiln=True)
                    accepted, partial, seen = self.plan(orders, source, kiln=True)
                    self.assertEqual(partial.missing, expected.missing)
                    if expected.missing:
                        self.assertEqual((accepted, partial.jobs), ([], []))
                    else:
                        self.assertEqual(accepted, orders)
                        self.assertEqual(partial, expected)
                    self.assertLess(seen.keys(), BACKPACK_ITEMS.keys())

    def test_dependency_cycle_is_blocked_and_never_requeried(self):
        recipe = TERMINAL_RECIPES[CARVING]
        slot = recipe.ingredients[0]
        cyclic = replace(slot, options=(replace(slot.options[0], item=recipe.products[0].item),))
        with patch.dict(TERMINAL_RECIPES, {CARVING: replace(recipe, ingredients=(cyclic,))}):
            accepted, plan, _ = self.plan([Order(CARVING, 1)], {})
        self.assertEqual(accepted, [])
        self.assertEqual(plan.missing, {CARVING: 5})
        self.assertEqual(self.reads, [{CARVING}])
