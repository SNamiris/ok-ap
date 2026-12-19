"""Compare targeted counts and known inventory across all terminal recipes."""

import unittest
from collections import Counter

from src.data.home_orders import BACKPACK_ITEMS, TERMINAL_RECIPES
from src.home.demand import plan_demand
from src.home.planner import Order, plan_items


class DemandTests(unittest.TestCase):
    def test_catalog_agrees_with_full_planner_for_empty_and_supplied_inventories(self):
        for stock in ({}, dict.fromkeys(BACKPACK_ITEMS, 100)):
            for item in TERMINAL_RECIPES:
                with self.subTest(item=item, supplied=bool(stock)):
                    requested = set()

                    def read(keys):
                        self.assertTrue(keys)
                        self.assertLess(keys, BACKPACK_ITEMS.keys())
                        self.assertFalse(requested.intersection(keys))
                        requested.update(keys)
                        return Counter({key: stock.get(key, 0) for key in keys})

                    orders = [Order(item, 1)]
                    expected = plan_items(orders, stock, kiln=True)
                    full = dict.fromkeys(BACKPACK_ITEMS, 0) | stock
                    accepted_full, planned, _ = plan_demand(orders, read, stock=full, kiln=True)
                    self.assertFalse(requested)
                    accepted, partial, seen = plan_demand(orders, read, kiln=True)
                    self.assertEqual((accepted_full, planned), (accepted, partial))
                    self.assertEqual(partial.missing, expected.missing)
                    if expected.missing:
                        self.assertEqual((accepted, partial.jobs), ([], []))
                    else:
                        self.assertEqual(accepted, orders)
                        self.assertEqual(partial, expected)
                    self.assertLess(seen.keys(), BACKPACK_ITEMS.keys())
