import json
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import cv2
import polib
from ok import og
from ok.core.start_controller import StartController
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import NumberBox
from ok.ui.qt.kit.table import Table
from ok.ui.qt.tasks.tasks_page import task_status, visible_tasks
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication, QLineEdit, QMenu

from src.config import config
from src.data.home_buildings import HomeBuilding
from src.data.home_forging import (
    EQUIPMENT_OPTION_GROUPS,
    EQUIPMENT_OPTION_LABELS,
    EQUIPMENT_SLOTS,
    EQUIPMENT_TARGETS,
    EQUIPMENT_TARGETS_BY_ID,
    FORGING_OPTION_GROUPS,
    FORGING_OPTION_LABELS,
    UNSET_EQUIPMENT_GROUPS,
    EquipmentTarget,
)
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, ITEM_RECIPES, TERMINAL_RECIPES, output_ids
from src.gui.home_item_grid import KEY, item_icon, matches_item
from src.gui.home_terminal_tab import HomeTerminalTab
from src.home.forge import ForgeRunner, ForgeRunResult, ForgeStatus
from src.home.orders.board import BoardScan
from src.home.planner import Batch, Order, plan_items
from src.home.production import BatchUnconfirmed, InsufficientMaterials, RecipeNotFoundError
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.home.terminal import (
    MAX_EQUIP_QUANTITY,
    EquipRequest,
    Rule,
    Slot,
    TerminalState,
    TerminalStore,
    terminal_store,
)
from src.home.workshop import Running, Workshop
from src.image.home_recipes import product_grade
from src.patches.cascade_dropdown_patch import GroupedDropDownEditor
from src.super_queue.model import Member, Plan
from src.super_queue.scheduler import Defer, Done, Scheduler, State
from src.tasks.onetime.home_inventory_task import HomeInventoryTask, HomeProductionTask
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.queue_members import MemberSession

WOOD, BOARD, CARVING = 300000, 350000, 1200001
STONE, BRICK = 301000, 351000
MEATBALLS = 9004201
HIGH, LOW = (
    next(k for k, v in FOOD_PRIORITIES.items() if v == mode and MEATBALLS in output_ids(k)) for mode in ("high", "low")
)
SWORD, CLOUD_RING, GOLD_BLADE = 50016, 50045, 50144


class TerminalPlanningTests(unittest.TestCase):
    def test_only_graded_recipes_offer_two_priorities_without_creating_stacks(self):
        recipes = {r.recipe_id for r in ITEM_RECIPES.values() if len(r.products) > 1}
        self.assertEqual(len(FOOD_PRIORITIES), 2 * len(recipes))
        self.assertEqual(set(FOOD_PRIORITIES).intersection(BACKPACK_ITEMS), set())
        for mode in ("high", "low"):
            self.assertEqual({TERMINAL_RECIPES[k].recipe_id for k, v in FOOD_PRIORITIES.items() if v == mode}, recipes)
        for key in FOOD_PRIORITIES:
            self.assertTrue(all(ITEM_RECIPES[k] is TERMINAL_RECIPES[key] for k in output_ids(key)))

    def test_exact_weighted_average_prefers_matching_stacks_then_splits(self):
        same = {1400504: 2, 1400404: 4, 1400304: 2, 400604: 2}
        mixed = {1400505: 2, 1400403: 4, 1400304: 2, 400605: 2}
        stock = Counter(same) + Counter(mixed)
        self.assertEqual(plan_items([Order(9001404, 1)], stock).used, same)
        plan = plan_items([Order(9001404, 2)], stock)
        self.assertEqual(plan.jobs, [Batch(9001404, 1, tuple(row.items())) for row in (same, mixed)])
        self.assertEqual(plan.used, stock)
        self.assertFalse(plan.missing)
        # The panel shows three stars for 3.6, with a chance to promote.
        self.assertTrue(plan_items([Order(9001403, 1)], {1400502: 2, 1400404: 4, 1400305: 2, 400603: 2}).missing)

    def test_ungraded_sides_are_required_but_excluded_from_the_average(self):
        stock = {1400603: 4, 1400104: 6, 1400205: 4, 308000: 1}
        self.assertEqual(plan_items([Order(9002604, 1)], stock).used, stock)
        stock.pop(308000)
        self.assertEqual(plan_items([Order(9002604, 1)], stock).missing, {308000: 1})

    def test_two_complementary_mixtures_can_replace_a_stranded_same_grade_batch(self):
        stock = {400201: 1, 400202: 1, 400501: 1, 400502: 1, 400702: 1, 400703: 2}
        plan = plan_items([Order(9004202, 2)], stock)
        self.assertFalse(plan.missing)
        self.assertEqual(plan.used, Counter(stock) - Counter({400702: 1}))
        self.assertEqual(plan.production, {9004202: 2})

    def test_tight_four_slot_inventory_uses_all_twenty_exact_servings(self):
        # Each row is the count of full servings available per grade.
        stock = {}
        for base, cost, counts in (
            (1400500, 2, (3, 5, 5, 2, 5)),
            (1400400, 4, (1, 4, 10, 5, 0)),
            (1400300, 2, (3, 5, 9, 3, 0)),
            (400600, 2, (3, 3, 2, 6, 6)),
        ):
            stock.update({base + i: cost * n for i, n in enumerate(counts, 1) if n})
        plan = plan_items([Order(9001403, 20)], stock)
        self.assertFalse(plan.missing)
        self.assertEqual(plan.used, stock)
        self.assertEqual(plan.production, {9001403: 20})
        for batch in plan.jobs:
            self.assertEqual(sum(BACKPACK_ITEMS[k].grade * cost for k, cost in batch.inputs), 3 * 10)

    def test_game_priority_uses_ready_flour_before_requesting_more_from_the_mill(self):
        bread = next(k for k, v in FOOD_PRIORITIES.items() if v == "high" and 9000101 in output_ids(k))
        plan = plan_items([Order(bread, 2)], {1400105: 6, 1400102: 6, 400105: 18})
        self.assertEqual(plan.used, {1400105: 6, 1400102: 6})
        self.assertEqual(plan.production, {bread: 2})
        self.assertEqual(plan_items([Order(bread, 1)], {400103: 18}).production, {1400103: 6, bread: 1})

    def test_mixed_recipe_can_mill_and_must_reserve_raw_ingredients_once(self):
        stock = {400701: 6, 400204: 4}
        self.assertEqual(plan_items([Order(9001703, 1)], stock).production, {1400301: 2, 9001703: 1})
        self.assertFalse(plan_items([Order(9001703, 1)], stock).missing)
        stock = {400701: 6, 306000: 2, 360005: 1}
        self.assertEqual(plan_items([Order(9005801, 1)], stock).missing, {400701: 2})
        stock[400701] = 8
        self.assertFalse(plan_items([Order(9005801, 1)], stock).missing)

    def test_priority_consumes_ready_stacks_in_game_order(self):
        low = {400201: 1, 400501: 1, 400701: 1}
        high = {400205: 1, 400503: 1, 400704: 1}
        stock = low | high
        for key, first, second in [(HIGH, high, low), (LOW, low, high)]:
            plan = plan_items([Order(key, 2)], stock)
            self.assertEqual(plan.jobs, [Batch(key, 1, tuple(s.items())) for s in (first, second)])
            self.assertFalse(plan.missing)
            self.assertEqual(plan.used, stock)
        self.assertEqual(plan_items([Order(LOW, 1), Order(MEATBALLS, 1)], stock).jobs[-1].inputs, tuple(high.items()))
        state = TerminalState()
        state.snapshot(stock)
        for key in (LOW, CARVING, MEATBALLS):
            state.request(key, 1)
        self.assertEqual(state.schedule().production, {MEATBALLS: 1, LOW: 1})

    def test_mixed_grades_are_credited_only_once_to_the_active_priority(self):
        state = TerminalState()
        state.snapshot({MEATBALLS: 7})
        state.request(MEATBALLS, 1)
        state.request(HIGH, 3)
        state.request(LOW, 1)
        state.running[HIGH] = 3
        state.snapshot({MEATBALLS: 8, 9004204: 2})
        self.assertEqual([r.item for r in state.pending], [MEATBALLS, LOW])
        self.assertFalse(state.running)
        self.assertEqual(state.delta, {MEATBALLS: 1, 9004204: 2})
        state.snapshot({MEATBALLS: 9, 9004204: 3})
        self.assertEqual([r.item for r in state.pending], [LOW])
        state.uncertain[LOW] = 1
        state.snapshot({MEATBALLS: 9, 9004204: 4})
        self.assertFalse(state.pending or state.uncertain)

    def test_priority_threshold_uses_all_grades_but_resume_requires_exact_total(self):
        state = TerminalState()
        state.rules[HIGH] = Rule(5, 2)
        state.snapshot({MEATBALLS: 2, 9004205: 3})
        state.replenish(set())
        self.assertFalse(state.pending)
        state.snapshot({MEATBALLS: 1, 9004205: 3})
        state.replenish(set())
        self.assertEqual(state.pending[0].item, HIGH)
        state.running[HIGH] = 2
        state.snapshot({MEATBALLS: 2, 9004205: 5}, verified_only=True)
        self.assertEqual(state.running, {HIGH: 2})
        state.snapshot({MEATBALLS: 3, 9004205: 6}, verified_only=True)
        self.assertFalse(state.running or state.pending)

    def test_all_backpack_outputs_are_selectable_including_variants(self):
        self.assertEqual(len(ITEM_RECIPES), 324)
        for key, recipe in ITEM_RECIPES.items():
            with self.subTest(key=key):
                self.assertIn(key, BACKPACK_ITEMS)
                product = next(p for p in recipe.products if p.item.item_id == key)
                self.assertEqual(product.count, 1)
                plan = plan_items([Order(key, 3)], {})
                self.assertEqual(plan.production[key], 3)
                self.assertTrue(plan.missing)

    def test_exact_grade_does_not_spend_other_stacks(self):
        plan = plan_items([Order(9000102, 1)], {1400101: 100, 1400102: 4, 400102: 6})
        self.assertEqual(plan.used, {1400102: 4, 400102: 6})
        self.assertEqual(plan.production, {9000102: 1, 1400102: 2})
        self.assertFalse(plan.missing)
        frame = cv2.imread("ok_templates/home_recipes_cooking_shop_all_recipes_2_retake.png")
        assert frame is not None
        self.assertEqual(product_grade(frame), 1)
        self.assertEqual(product_grade(cv2.resize(frame, (1280, 720))), 1)

    def test_preview_is_extra_and_reserves_shared_materials(self):
        state = TerminalState()
        state.snapshot({CARVING: 50, BOARD: 3, WOOD: 6})
        self.assertEqual(state.preview(CARVING, 1).production, {CARVING: 1, BOARD: 2})
        self.assertEqual(state.preview(CARVING, 1).used, {WOOD: 6, BOARD: 3})
        self.assertFalse(state.requests)
        state.request(CARVING, 1)
        self.assertEqual(state.preview(BOARD, 1).missing, {WOOD: 3})
        self.assertEqual(state.stock, {CARVING: 50, BOARD: 3, WOOD: 6})

    def test_consume_each_gain_once_and_keep_negative_changes(self):
        state = TerminalState()
        state.snapshot({BOARD: 10, WOOD: 42})
        self.assertFalse(state.delta)
        state.request(BOARD, 3)
        state.request(BOARD, 4)
        state.running[BOARD] = 5
        state.snapshot({BOARD: 14})
        self.assertEqual(state.delta, {BOARD: 4, WOOD: -42})
        self.assertEqual(state.running, {BOARD: 1})
        self.assertEqual([(r.quantity, r.done) for r in state.requests], [(4, 1)])
        state.snapshot({BOARD: 11})
        self.assertEqual(state.delta, {BOARD: -3})
        self.assertEqual(state.running, {BOARD: 1})
        self.assertEqual([(r.quantity, r.done) for r in state.requests], [(4, 1)])
        state.snapshot({BOARD: 14})
        self.assertFalse(state.requests)
        self.assertFalse(state.running)

    def test_rules_use_strict_threshold_and_fixed_quantity_once_per_operation(self):
        state = TerminalState()
        state.rules = {BOARD: Rule(5, 2), BRICK: Rule(1, 3, False)}
        issued = set()
        state.replenish(issued)
        self.assertFalse(state.requests)
        state.snapshot({BOARD: 5})
        state.replenish(issued)
        self.assertFalse(state.requests)
        state.snapshot({BOARD: 1})
        state.replenish(issued)
        state.replenish(set())
        self.assertEqual([(r.item, r.quantity, r.source) for r in state.pending], [(BOARD, 2, "rule")])
        state.snapshot({BOARD: 3})
        state.replenish(issued)
        self.assertFalse(state.pending)
        state.replenish(set())
        self.assertEqual(len(state.pending), 1)

    def test_existing_requests_cover_order_deficit_and_keep_delivery_stock(self):
        state = TerminalState()
        state.snapshot({BOARD: 1, WOOD: 30})
        state.request(BOARD, 2)
        state.order({BOARD: 4}, kiln=False)
        self.assertEqual([(r.source, r.quantity) for r in state.pending], [("manual", 2), ("board", 1)])
        state.request(CARVING, 1)
        self.assertEqual(state.schedule().production, {BOARD: 8, CARVING: 1})
        state.snapshot({BOARD: 9, WOOD: 6})
        self.assertEqual(state.schedule().used, {BOARD: 5})
        self.assertEqual(state.stock[BOARD], 9)

    def test_board_recompute_preserves_only_current_deficit_and_other_owners(self):
        state = TerminalState()
        state.snapshot({BRICK: 3})
        state.request(BRICK, 2)
        state.request(BRICK, 1, "rule")
        state.queue_order("member", BRICK, 2)
        state.order({BRICK: 12}, kiln=True)
        self.assertEqual(state.pending[-1].remaining, 4)
        state.snapshot({BRICK: 4})
        state.order({BRICK: 9}, kiln=False)
        self.assertEqual(
            [(r.source, r.remaining) for r in state.pending], [("manual", 1), ("rule", 1), ("queue", 2), ("board", 1)]
        )
        self.assertFalse(state.pending[-1].kiln)
        state.order({}, kiln=False)
        self.assertEqual([r.source for r in state.pending], ["manual", "rule", "queue"])
        self.assertEqual(state.pending[-1].owner, "member")

    def test_cancel_clears_requests_and_reservations_preserving_rules(self):
        state = TerminalState()
        state.snapshot({})
        state.request(BOARD, 1)
        state.snapshot({BOARD: 1})
        state.rules[BRICK] = Rule(3, 5)
        state.order({BRICK: 3}, kiln=False)
        state.uncertain[BRICK] = 1
        state.running[BRICK] = 2
        state.cancel_pending()
        self.assertFalse(state.requests or state.uncertain or state.running or state.delivery)
        self.assertEqual(state.rules[BRICK].quantity, 5)
        self.assertTrue(state.stale)

    def test_chinese_only_phonetic_mixed_and_substring_search(self):
        for query in ("软木", "ruanmuban", "RMB", "ru木b", "rmuban", "mu b", "软m板"):
            self.assertTrue(matches_item("软木板", query, chinese=True), query)
        self.assertTrue(matches_item("軟木板", "rmb", chinese=True))
        self.assertTrue(matches_item("重建", "chongj", chinese=True))
        self.assertFalse(matches_item("软木板", "rmb", chinese=False))
        self.assertTrue(matches_item("Golden Wheat", "WHE", chinese=False))
        self.assertFalse(matches_item("软木板", "rmz", chinese=True))

    def test_equipment_requests_preserve_progress_decouple_snapshots_and_guard_rebind(self):
        state = TerminalState()
        state.equip_stock[CLOUD_RING] = 15
        state.request_equipment(CLOUD_RING, 2)
        self.assertEqual(len(state.equip_requests), 1)
        req = state.equip_requests[0]
        self.assertEqual(
            (req.item, req.quantity, req.done, req.baseline, req.current, req.checked),
            (CLOUD_RING, 2, 0, None, 15, True),
        )
        self.assertEqual(req.remaining, 2)

        # Regular backpack snapshot never clears or overwrites equip_stock / equip_requests
        state.snapshot({BOARD: 3})
        self.assertEqual(state.equip_stock[CLOUD_RING], 15)
        self.assertEqual(len(state.equip_requests), 1)

        # Updating quantity > done preserves baseline & done; quantity <= done starts a fresh +N cycle
        req.baseline = 15
        req.done = 1
        req.in_flight = 2
        req.status = "原材料不足"
        state.request_equipment(CLOUD_RING, 4)
        self.assertEqual((req.quantity, req.done, req.baseline, req.in_flight, req.status), (4, 1, 15, 0, ""))
        state.request_equipment(CLOUD_RING, 1)
        self.assertEqual((req.quantity, req.done, req.baseline), (1, 0, None))

        # Pending equipment requests block account rebind
        with self.assertRaisesRegex(ValueError, "Unsettled home requests"):
            state.rebind("account_b")

        # Cancel clears equip_requests while keeping observed equip_stock; rebind clears equip_stock
        state.cancel_pending()
        self.assertEqual(state.equip_requests, [])
        self.assertEqual(state.equip_stock, {CLOUD_RING: 15})
        state.rebind("account_b")
        self.assertEqual(state.equip_stock, {})
        self.assertEqual(state.account, "account_b")


class StoreTests(unittest.TestCase):
    def test_priority_is_a_request_only_never_inventory_or_a_board_item(self):
        with self.store.edit() as state:
            state.snapshot({MEATBALLS: 4})
            state.rules[LOW] = Rule(8, 1)
            state.issued = [LOW]
            state.request(LOW, 1)
            state.uncertain[LOW] = 1
        self.assertEqual(self.store.read(), state)
        with self.assertRaises(ValueError):
            state.snapshot({HIGH: 1})
        with self.assertRaises(ValueError):
            state.request(HIGH, 1, "board")
        data = json.loads(self.store.path.read_text(encoding="utf-8"))
        for key in ("stock", "delta", "delivery"):
            self.store.path.write_text(json.dumps(data | {key: {HIGH: 1}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                self.store.read()

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = TerminalStore(Path(folder.name) / "home/terminal.json")

    def test_legacy_completed_requests_disappear_without_changing_partial_progress(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 8})
            state.rules[BOARD] = Rule(5, 2)
            state.request(BOARD, 4)
            state.snapshot({BOARD: 9})
        data = json.loads(self.store.path.read_text(encoding="utf8"))
        data["requests"].insert(0, {"item": BRICK, "quantity": 2, "source": "rule", "done": 2})
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        self.assertEqual(self.store.read(), state)
        with self.store.edit() as update:
            update.snapshot({BOARD: 12})
        saved = json.loads(self.store.path.read_text(encoding="utf8"))
        self.assertEqual(saved["requests"], [])
        self.assertEqual(self.store.read().rules, state.rules)

    def test_legacy_delivery_count_is_not_permission_to_click_an_unknown_card(self):
        with self.store.edit() as state:
            state.order({BRICK: 70}, kiln=False, followup=[Order(BRICK, 70)])
        data = json.loads(self.store.path.read_text(encoding="utf8"))
        data.pop("delivery_orders")
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        self.assertEqual(self.store.read().deliver_after, 0)
        self.assertEqual(self.store.read().delivery, {BRICK: 70})
        data["delivery_orders"] = [{"item": BRICK, "quantity": 71}]
        self.store.path.write_text(json.dumps(data), encoding="utf8")
        with self.assertRaises(ValueError):
            self.store.read()

    def test_atomic_roundtrip_and_failed_edit(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 26})
            state.snapshot({WOOD: 20})
            state.rules[BOARD] = Rule(15, 10)
            state.request(BOARD, 3)
            state.uncertain[BOARD] = 3
        self.assertEqual(TerminalStore(self.store.path).read(), state)
        with self.assertRaises(ValueError), self.store.edit() as update:
            update.snapshot({WOOD: -1})
        self.assertEqual(self.store.read(), state)
        self.store.path.write_text("broken", encoding="utf8")
        with self.assertRaises(ValueError), self.store.edit():
            self.fail("Corrupt state must not be overwritten")
        self.assertEqual(self.store.path.read_text(encoding="utf8"), "broken")

    def test_reject_invalid_persisted_inputs_before_triggering_production(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 21})
            state.rules[BOARD] = Rule(5, 4)
        valid = json.loads(self.store.path.read_text(encoding="utf8"))
        for invalid in (
            {"delta": {BOARD: "5"}},
            {"rules": {BOARD: {"threshold": 5, "quantity": 4, "enabled": "false"}}},
            {"updated": -1},
            {"equip_stock": {str(BOARD): 1}},
            {"equip_stock": {str(CLOUD_RING): -1}},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": 0}]},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": MAX_EQUIP_QUANTITY + 1}]},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": 2, "done": 3}]},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": 2, "baseline": -1}]},
            {"equip_requests": [{"item": CLOUD_RING, "quantity": 2, "in_flight": 5}]},
            {
                "equip_requests": [
                    {"item": CLOUD_RING, "quantity": 1},
                    {"item": CLOUD_RING, "quantity": 2},
                ]
            },
        ):
            with self.subTest(invalid=invalid):
                self.store.path.write_text(json.dumps(valid | invalid), encoding="utf8")
                with self.assertRaises(ValueError):
                    self.store.read()

    def test_equipment_roundtrip_and_legacy_file_compatibility(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 10})
            state.equip_stock[SWORD] = 3
            state.request_equipment(CLOUD_RING, 2)
            state.equip_requests[0].baseline = 15
            state.equip_requests[0].done = 1
            state.equip_requests[0].current = 16
            state.equip_requests[0].checked = True
            state.equip_requests[0].recipe = "blazing_flame_guard_3"
        loaded = self.store.read()
        self.assertEqual(loaded.equip_stock, {SWORD: 3})
        self.assertEqual(len(loaded.equip_requests), 1)
        self.assertEqual(loaded.equip_requests[0].baseline, 15)
        self.assertEqual(loaded.equip_requests[0].done, 1)
        self.assertEqual(loaded.equip_requests[0].remaining, 1)

        # Legacy v2 file without equip_stock / equip_requests keys loads cleanly
        raw = json.loads(self.store.path.read_text(encoding="utf8"))
        raw.pop("equip_stock")
        raw.pop("equip_requests")
        self.store.path.write_text(json.dumps(raw), encoding="utf8")
        legacy = self.store.read()
        self.assertEqual(legacy.equip_stock, {})
        self.assertEqual(legacy.equip_requests, [])


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = TerminalStore(Path(temp.name) / "state.json")
        self.task = Mock(config={}, tr=str)
        self.task.loop.side_effect = lambda *a, **k: range(100)
        self.task.active_time.return_value = 1.0
        self.runner = TerminalRunner(self.task, self.store)
        self.claim = self.enterContext(patch("src.home.scheduler.claim_home"))
        self.enterContext(patch("src.tasks.onetime.home_order_task.pending_conflicts", return_value=(set(), set())))
        self.live = Counter()
        self.work = {}
        inventory = self.enterContext(patch("src.home.scheduler.HomeInventory")).return_value
        self.scan = inventory.scan
        self.read_counts = inventory.read_counts
        self.read_counts.side_effect = self._counts
        self.recipe_counts = self.enterContext(
            patch("src.home.scheduler.read_recipe_counts", side_effect=lambda panel, recipe, keys: self._counts(keys))
        )
        self.worker = Mock(idle_slot=0)
        self.worker.remaining.return_value = 0
        self.worker.enqueue.side_effect = self._enqueue
        self.worker.matches_slots.return_value = True
        self.worker.collect_ready.side_effect = self._collect
        self.runner._open = Mock(side_effect=self._open)
        self.nav = Mock(MAX_SCROLLS=1)
        self.nav.cards.return_value = {(1, 0): Mock()}
        self.runner.nav = self.nav
        self.started = []
        self.priority_outputs = iter(())

    def _counts(self, keys):
        self.assertTrue(set(keys) < BACKPACK_ITEMS.keys())
        self.assertTrue(keys)
        return Counter({key: self.live[key] for key in keys})

    def _open(self, building, *, location=None):
        self.worker.building = building
        return self.worker

    def _enqueue(self, job, before_start):
        queue = self.work.setdefault(self.worker.building, [])
        if len(queue) == 4:
            return None
        self.worker.idle_slot = len(queue)
        job = replace(job, quantity=min(3, job.quantity))
        before_start(job.quantity)
        starting = self.store.read().starting
        assert starting is not None
        self.assertEqual(starting.index, self.worker.idle_slot)
        self.assertEqual(starting.building, self.worker.building.value)
        for item, count in job.inputs:
            self.live[item] -= count * job.quantity
            self.assertGreaterEqual(self.live[item], 0)
        queue.append((job.item, job.quantity))
        self.started.append((job.item, job.quantity))
        return Running(job, self.worker.idle_slot, 0.0)

    def _collect(self, rows):
        queue = self.work.pop(self.worker.building)
        slots = [s for s in self.store.read().slots if s.building == self.worker.building.value]
        self.assertEqual([(s.item, s.quantity) for s in slots], queue)
        self.assertTrue(all(s.review for s in slots))
        self.assertEqual(
            [(r.slot, r.batch.item, r.batch.quantity) for r in rows], [(i, *v) for i, v in enumerate(queue)]
        )
        for item, quantity in queue:
            if item in FOOD_PRIORITIES:
                item = next(self.priority_outputs)
            self.live[item] += quantity
        return {row.slot: row.batch.quantity for row in rows}

    def test_dependent_waves_merge_parallel_outputs_and_capped_batches(self):
        self.live.update({WOOD: 15, STONE: 6})
        with self.store.edit() as state:
            state.snapshot(self.live)
            state.request(CARVING, 1)
            state.request(BRICK, 2)
        self.worker.remaining.side_effect = [1, 0, 0, 0, 0]
        self.runner.run()
        self.assertCountEqual(self.started[:3], [(BOARD, 3), (BOARD, 2), (BRICK, 2)])
        self.assertEqual(self.started[3:], [(CARVING, 1)])
        self.claim.assert_not_called()
        self.scan.assert_not_called()
        self.read_counts.assert_not_called()
        self.assertEqual(+self.live, {CARVING: 1, BRICK: 2})
        result = self.store.read()
        self.assertFalse(result.pending)
        self.assertFalse(result.running)
        self.assertEqual(result.stock, {WOOD: 15, STONE: 6})
        self.assertFalse(result.delta)
        self.assertTrue(result.stale)

    def test_finished_boards_unlock_carving_while_unrelated_bricks_are_still_running(self):
        self.live.update({WOOD: 9, BOARD: 2, STONE: 27})
        with self.store.edit() as state:
            state.request(CARVING, 1)
            state.request(BRICK, 9)
        first = self.runner.advance(threshold=0)
        self.assertGreater(first.check_at, 0)
        with self.store.edit() as state:
            state.next_check = 0
        self.worker.remaining.side_effect = lambda row: 1 if row.batch.item == BRICK else 0
        second = self.runner.advance(threshold=0, should_yield=lambda: False)
        self.assertGreater(second.check_at, 0)
        self.assertTrue(second.progressed)
        self.assertEqual(self.store.read().running, {CARVING: 1, BRICK: 9})
        self.assertEqual(self.started.count((CARVING, 1)), 1)
        self.assertEqual(self.started.count((BRICK, 3)), 3)
        self.scan.assert_not_called()

    def test_conflicting_group_does_not_hide_a_different_kiln_policy(self):
        self.live.update({WOOD: 3, STONE: 3})
        with self.store.edit() as state:
            state.request(BOARD, 1)
            state.request(BRICK, 1, kiln=True)
        self.assertTrue(self.runner.advance(conflicts=(set(), {BOARD})).progressed)
        self.assertEqual(self.started, [(BRICK, 1)])
        self.assertEqual([req.item for req in self.store.read().pending], [BOARD])

    def test_observe_working_slot_even_when_a_later_slot_has_not_started(self):
        self.live.update({WOOD: 12})
        with self.store.edit() as state:
            state.request(BOARD, 4)
        self.runner.advance(threshold=0)
        with self.store.edit() as state:
            state.next_check = 0
        self.worker.remaining.side_effect = lambda row: 1 if row.slot == 0 else row.batch.quantity
        self.runner.advance(threshold=0, should_yield=lambda: False)
        self.assertEqual([s.observed for s in self.store.read().slots], [2, 0])

    def test_one_and_two_waves_need_no_full_scan_with_any_snapshot_age(self):
        for waves in (1, 2):
            for age in ("missing", "valid", "stale"):
                with self.subTest(waves=waves, age=age):
                    self.live = Counter({WOOD: 15, STONE: 6})
                    self.started.clear()
                    self.store = TerminalStore(self.store.path.parent / f"{waves}-{age}.json")
                    self.runner = TerminalRunner(self.task, self.store)
                    self.runner.nav = self.nav
                    self.runner._open = Mock(side_effect=self._open)
                    with self.store.edit() as state:
                        if age != "missing":
                            state.snapshot({WOOD: 0, BOARD: 50} if age == "stale" else self.live)
                            state.stale = age == "stale"
                        state.queue_order("product", CARVING if waves == 2 else BOARD, 1 if waves == 2 else 5)
                        state.queue_order("brick", BRICK, 2)
                    saved = self.store.read()
                    self.assertTrue(self.runner.advance().progressed)
                    self.assertCountEqual(self.started, [(BOARD, 3), (BOARD, 2), (BRICK, 2)])
                    self.assertEqual(+self.live, {BOARD: 5, BRICK: 2})
                    if waves == 2:
                        self.assertEqual([(r.item, r.remaining) for r in self.store.read().pending], [(CARVING, 1)])
                        self.assertTrue(self.runner.advance().progressed)
                        self.assertEqual(self.started[3:], [(CARVING, 1)])
                        self.assertEqual(+self.live, {CARVING: 1, BRICK: 2})
                    final = self.store.read()
                    self.assertFalse(final.unsettled)
                    self.assertFalse(self.work)
                    self.assertEqual(
                        (final.updated, final.stock, final.delta), (saved.updated, saved.stock, saved.delta)
                    )
                    self.assertTrue(final.stale)
                    self.assertGreater(final.last_verified, 0)
                    self.scan.assert_not_called()
                    self.read_counts.assert_not_called()
                    self.claim.assert_not_called()

    def test_replan_native_selection_after_fixed_batch_and_each_grade_change(self):
        self.live.update({400201: 2, 400501: 2, 400701: 2, 400205: 2, 400503: 2, 400704: 2})
        with self.store.edit() as state:
            state.snapshot(self.live)
            state.request(HIGH, 3)
            state.request(MEATBALLS, 1)
        self.priority_outputs = iter((9004204, MEATBALLS))
        self.runner.run()
        self.assertEqual(self.started, [(MEATBALLS, 1), (HIGH, 2), (HIGH, 1)])
        self.assertEqual(self.worker.collect_ready.call_count, 3)
        self.assertEqual(+self.live, {MEATBALLS: 2, 9004204: 2})
        self.assertGreaterEqual(self.read_counts.call_count, 3)
        self.scan.assert_not_called()
        self.assertFalse(self.store.read().pending)

    def test_refresh_cannot_claim_items_while_an_equipment_start_is_unconfirmed(self):
        with self.store.edit() as state:
            state.request_equipment(SWORD, 1)
            state.equip_requests[0].in_flight = 1
            state.equip_requests[0].status = ForgeStatus.UNCONFIRMED.value
        with self.assertRaises(HomeReadError):
            self.runner.refresh()
        self.claim.assert_not_called()
        self.scan.assert_not_called()
        self.assertTrue(self.store.read().equip_requests[0].needs_review)

    def test_manual_refresh_collects_before_one_scan_and_applies_rules(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 51})
            state.rules[BOARD] = Rule(50, 1)
        events = []
        self.claim.side_effect = lambda task: events.append("claim")

        def scan():
            events.append("scan")
            return Counter({WOOD: 3}) if len(events) == 2 else Counter({BOARD: 1})

        self.scan.side_effect = scan
        task = HomeInventoryTask(Mock(), Mock(tr=str))
        with (
            patch("src.tasks.onetime.home_inventory_task.TerminalRunner", return_value=self.runner) as runner,
            patch("src.tasks.onetime.home_inventory_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_inventory_task.pending_conflicts", return_value=(set(), set())),
        ):
            task.run()
        runner.assert_called_once_with(task, self.store)
        self.assertEqual(events, ["claim", "scan"])
        self.assertFalse(self.started)
        self.assertEqual(self.store.read().pending[0].item, BOARD)
        self.assertEqual(self.store.read().rules[BOARD], Rule(50, 1))

    def test_unconfirmed_click_survives_restart_and_never_fakes_credit(self):
        self.live[WOOD] = 9
        with self.store.edit() as state:
            state.snapshot(self.live)
            state.request(BOARD, 3)

        def fail(job, before_start):
            self._enqueue(job, before_start)
            raise BatchUnconfirmed()

        self.worker.enqueue.side_effect = fail
        with self.assertRaises(BatchUnconfirmed):
            self.runner.run()
        state = self.store.read()
        self.assertEqual(state.stock, {WOOD: 9})
        self.assertEqual(state.uncertain, {BOARD: 3})
        self.assertIsNotNone(state.starting)
        self.runner = TerminalRunner(self.task, TerminalStore(self.store.path))
        self.runner.nav = self.nav
        self.runner._open = Mock(side_effect=self._open)
        self.scan.return_value = Counter({BOARD: 3})
        with self.assertRaises(HomeReadError):
            self.runner.run(refresh=True)
        self.scan.assert_not_called()
        self.worker.matches_slots.return_value = False
        with self.assertRaises(HomeReadError):
            self.runner.run()
        self.assertEqual(self.store.read(), state)
        self.worker.enqueue.assert_called_once()
        self.worker.matches_slots.return_value = True
        self.runner.run()
        self.assertFalse(self.store.read().unsettled)
        self.assertEqual(self.live[BOARD], 3)
        self.worker.collect_ready.assert_called_once()
        self.worker.enqueue.assert_called_once()

    def test_ready_slot_without_verified_collection_stays_uncredited(self):
        self.live[WOOD] = 9
        with self.store.edit() as state:
            state.snapshot(self.live)
            state.request(BOARD, 3)
        self.worker.collect_ready.side_effect = None
        self.worker.collect_ready.return_value = {}
        with self.assertRaises(HomeReadError):
            self.runner.run()
        state = self.store.read()
        self.assertEqual(state.running, {BOARD: 3})
        self.assertEqual(state.requests[0].done, 0)
        self.assertTrue(state.slots[0].review)
        self.assertEqual(state.slots[0].allocations, {state.requests[0].id: 3})
        self.scan.assert_not_called()
        self.worker.enqueue.assert_called_once()

    def _legacy_progress(self, version):
        data = {
            "version": version,
            "updated": 1,
            "stale": False,
            "rules": {},
            "stock": {WOOD: 9},
            "delta": {},
            "requests": [{"item": BOARD, "quantity": 3, "source": "manual"}],
            "running": {BOARD: 3} if version == 2 else {},
            "uncertain": {BOARD: 3} if version == 1 else {},
            "delivery": {},
        }
        if version == 2:
            data["slots"] = [
                {"building": "workbench", "index": 0, "item": BOARD, "quantity": 3, "started": 2, "baseline": 1}
            ]
        self.store.path.write_text(json.dumps(data), encoding="utf8")

    def test_legacy_v1_interrupted_start_and_v2_slots_require_manual_inventory_evidence(self):
        for version in (1, 2):
            with self.subTest(version=version):
                self.store = TerminalStore(self.store.path.parent / f"legacy-{version}.json")
                self.runner = TerminalRunner(self.task, self.store)
                self._legacy_progress(version)
                self.scan.reset_mock()
                self.scan.side_effect = [Counter({WOOD: 9}), Counter({BOARD: 3})]
                with self.assertRaises(HomeReadError):
                    self.runner.run()
                self.scan.assert_not_called()
                with self.assertRaises(HomeReadError):
                    self.runner.run(refresh=True)
                state = self.store.read()
                self.assertEqual(state.pending[0].done, 0)
                self.assertEqual(state.running + state.uncertain, {BOARD: 3})
                self.runner.run(refresh=True)
                self.assertFalse(self.store.read().unsettled)
                self.assertEqual(self.scan.call_args_list, [call(), call()])
                self.worker.enqueue.assert_not_called()

    def test_failed_scan_preserves_last_good_counts(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 18})
        self.scan.side_effect = HomeReadError()
        with self.assertRaises(HomeReadError):
            self.runner.run(refresh=True)
        self.assertEqual(self.store.read().stock, {WOOD: 18})
        self.assertTrue(self.store.read().stale)

    def test_order_issues_only_required_amount_and_reuses_the_board_count(self):
        board = Mock()
        board.scan.side_effect = [BoardScan([Order(BRICK, 70)], 0, {BRICK: 69}), BoardScan([], 1)]
        self.live.update({BRICK: 69, STONE: 3})
        with (
            patch("src.tasks.onetime.home_order_task.claim_home") as initial,
            patch("src.tasks.onetime.home_order_task.OrderBoard", return_value=board),
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
            patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner),
        ):
            HomeOrderTask.run(self.task)
        initial.assert_called_once_with(self.task)
        self.claim.assert_not_called()
        self.scan.assert_not_called()
        self.recipe_counts.assert_called_once_with(self.worker.panel, ITEM_RECIPES[BRICK], {STONE})
        self.read_counts.assert_not_called()
        self.assertFalse(self.started)
        self.assertEqual(self.store.read().pending[0].quantity, 1)
        board.scan.assert_called_once_with(ordinary=False, on_submit=ANY)
        self.assertFalse(self.store.read().updated)
        self.assertFalse(self.store.read().stock)
        self.assertEqual(self.store.read().delivery, {BRICK: 70})

    def _legacy_order_run(self):
        self.task.queue_context = SimpleNamespace(
            host=SimpleNamespace(home_store=self.store, preset_owner=self.task),
            checkpoint={},
            progress=Mock(),
            should_yield=lambda: False,
            retry_allowed=True,
        )
        self.enterContext(patch("src.tasks.onetime.home_order_task.claim_home"))
        self.enterContext(patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner))
        return self.enterContext(patch("src.tasks.onetime.home_order_task.OrderBoard")).return_value

    def test_manual_order_defers_then_only_delivers_its_own_reservation(self):
        board = self._legacy_order_run()
        needed = Order(BRICK, 70)
        with self.store.edit() as state:
            state.request(BOARD, 3)
            state.request(BRICK, 8)
        self.live.update({BRICK: 69, STONE: 30, WOOD: 9})
        board.scan.return_value = BoardScan([needed], 1, {BRICK: 69})
        result = HomeOrderTask.run(self.task)
        self.assertIsInstance(result, Defer)
        self.assertEqual(result.checkpoint["board_followup"], [needed])
        self.assertEqual(result.due, self.store.read().next_check)
        self.assertEqual(self.started, [(BRICK, 1)])
        self.task.sleep.assert_not_called()

        def deliver(*, planned, on_delivery, recheck):
            self.assertTrue(recheck)
            self.assertEqual(planned, [needed])
            self.assertEqual(self.live[BRICK], 70)
            on_delivery(needed)
            return BoardScan([], 1)

        board.scan.side_effect = deliver
        with self.store.edit() as state:
            state.next_check = 0
        self.assertEqual(HomeOrderTask.run(self.task), Done())
        self.assertEqual(board.scan.call_count, 2)
        self.assertEqual(self.started, [(BRICK, 1)])
        self.recipe_counts.assert_called_once_with(self.worker.panel, ITEM_RECIPES[BRICK], {STONE})
        self.scan.assert_not_called()
        final = self.store.read()
        self.assertFalse(final.delivery_orders or final.delivery or final.running)
        self.assertEqual([(r.item, r.remaining) for r in final.pending], [(BOARD, 3), (BRICK, 7)])
        self.task.info_set.assert_called_with("已提交订单", 2)

    def test_manual_order_partial_delivery_retries_remaining_cards_only(self):
        board = self._legacy_order_run()
        card = Order(BRICK, 70)
        self.task.queue_context.checkpoint.update(board_followup=[card, card], submitted=0, account="")
        with self.store.edit() as state:
            state.snapshot({BRICK: 140})
            state.order({BRICK: 140}, kiln=False, followup=[card, card])

        def partial(*, planned, on_delivery, recheck):
            self.assertTrue(recheck)
            self.assertEqual(planned, [card, card] if board.scan.call_count == 1 else [card])
            on_delivery(card)
            # The first scan's final counter disagrees with its confirmed card.
            return BoardScan([], 0 if board.scan.call_count == 1 else 1)

        board.scan.side_effect = partial
        with self.assertRaises(HomeReadError):
            HomeOrderTask.run(self.task)
        self.assertEqual(self.task.queue_context.checkpoint["board_followup"], [card])
        self.assertEqual(HomeOrderTask.run(self.task), Done())
        self.assertFalse(self.store.read().delivery)
        self.assertEqual(self.store.read().delivered, {BRICK: 140})
        self.scan.assert_not_called()
        self.assertFalse(self.started)

    def test_manual_order_rejects_changed_reservation_without_new_inputs(self):
        board = self._legacy_order_run()
        self.task.queue_context.checkpoint.update(board_followup=[Order(BRICK, 70)], submitted=0, account="")
        with self.assertRaises(HomeReadError):
            HomeOrderTask.run(self.task)
        board.scan.assert_not_called()
        self.assertFalse(self.task.queue_context.retry_allowed)

    def test_empty_manual_board_never_dispatches_independent_terminal_requests(self):
        board = self._legacy_order_run()
        with self.store.edit() as state:
            state.request(BOARD, 10)
        board.scan.return_value = BoardScan([], 1)
        HomeOrderTask.run(self.task)
        self.scan.assert_not_called()
        self.assertEqual(self.store.read().pending[0].remaining, 10)
        self.assertFalse(self.started)

    def test_manual_board_reports_unfulfillable_card_without_waiting(self):
        board = self._legacy_order_run()
        board.scan.return_value = BoardScan([Order(BRICK, 70)], 0, {BRICK: 0})
        self.assertEqual(HomeOrderTask.run(self.task).result, "materials")
        self.assertFalse(self.started)
        self.scan.assert_not_called()
        self.recipe_counts.assert_called_once_with(self.worker.panel, ITEM_RECIPES[BRICK], {STONE})
        self.task.sleep.assert_not_called()
        self.task.log_warning.assert_called_once()

    def test_manual_order_rejects_same_card_after_owner_changes(self):
        board = self._legacy_order_run()
        card = Order(BRICK, 70)
        self.task.queue_context.checkpoint.update(board_followup=[card], submitted=0, account="original")
        with self.store.edit() as state:
            state.bind_empty("other")
            state.snapshot({BRICK: 70})
            state.order({BRICK: 70}, kiln=False, followup=[card])
        with self.assertRaises(HomeReadError):
            HomeOrderTask.run(self.task)
        board.scan.assert_not_called()
        self.assertEqual(self.store.read().delivery_orders, [card])

    def test_empty_board_replaces_previous_production_request_before_start(self):
        self.live.update({BRICK: 69, STONE: 3})
        self.runner.fulfil_orders([Order(BRICK, 70)], kiln=False, followup=True)
        self.assertEqual(self.store.read().pending[0].remaining, 1)
        self.runner.fulfil_orders([], kiln=False, followup=True)
        self.runner.run()
        self.assertFalse(self.store.read().unsettled)
        self.assertFalse(self.started)

    def test_followup_reserves_full_accepted_cards_including_existing_stock(self):
        self.live.update({BRICK: 69, STONE: 3})
        accepted = Order(BRICK, 70)
        self.runner.fulfil_orders([accepted, Order(BRICK, 900)], kiln=False, followup=True)
        state = self.store.read()
        self.assertEqual(state.delivery_orders, [accepted])
        self.assertEqual(state.deliver_after, 1)
        self.assertEqual(state.delivery, {BRICK: 70})
        self.assertEqual(state.pending[0].quantity, 1)

    def test_two_identical_batches_in_one_building_keep_distinct_receipts_on_return(self):
        self.live[WOOD] = 18
        self.nav.cards.side_effect = lambda b, frame: {(0, 0): Mock()} if b.value == "workbench" else {}
        with self.store.edit() as state:
            state.request(BOARD, 6)
        self.assertGreater(self.runner.advance(threshold=0).check_at, 0)
        saved = self.store.read()
        self.assertEqual([(s.index, s.quantity) for s in saved.slots], [(0, 3), (1, 3)])
        self.assertEqual(len({s.id for s in saved.slots}), 2)
        self.assertEqual(saved.running, {BOARD: 6})
        self.assertEqual(saved.pending[0].done, 0)
        self.assertTrue(self.runner.advance().progressed)
        self.assertEqual(self.started, [(BOARD, 3), (BOARD, 3)])
        self.worker.collect_ready.assert_called_once()
        self.assertEqual(+self.live, {BOARD: 6})
        self.assertFalse(self.store.read().unsettled)
        self.scan.assert_not_called()

    def test_only_unresolved_ingredient_falls_back_to_targeted_read(self):
        self.live[WOOD] = 3
        self.recipe_counts.side_effect = None
        self.recipe_counts.return_value = {}
        with self.store.edit() as state:
            state.request(BOARD, 1)
        self.assertTrue(self.runner.advance().progressed)
        self.recipe_counts.assert_called_once_with(self.worker.panel, ITEM_RECIPES[BOARD], {WOOD})
        self.read_counts.assert_called_once_with({WOOD})
        self.scan.assert_not_called()
        self.assertEqual(+self.live, {BOARD: 1})
        self.assertFalse(self.store.read().unsettled)

    def test_reopen_confirmed_wave_does_not_reissue(self):
        self.live[WOOD] = 3
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        visit = self.runner.advance(threshold=0)
        self.assertGreater(visit.check_at, 0)
        self.assertEqual(len(self.store.read().slots), 1)
        self.worker.remaining.return_value = 1
        again = self.runner.advance(should_yield=lambda: False)
        self.assertGreater(again.check_at, 0)
        self.worker.remaining.return_value = 0
        self.runner.advance(should_yield=lambda: False)
        self.assertFalse(self.store.read().pending)
        self.assertFalse(self.store.read().slots)
        self.assertEqual(self.started, [(BOARD, 1)])
        self.worker.collect_ready.assert_called_once()
        self.scan.assert_not_called()

    def test_legacy_v2_ambiguous_delta_after_a_deferred_visit_needs_review(self):
        self._legacy_progress(2)
        self.scan.return_value = Counter({BOARD: 4})
        self.runner.refresh(verified_only=True)
        state = self.store.read()
        self.assertEqual(state.running, {BOARD: 3})
        self.assertFalse(state.slots)
        self.assertEqual(state.pending[0].remaining, 3)
        with self.assertRaises(HomeReadError):
            self.runner.advance()
        self.worker.enqueue.assert_not_called()
        self.scan.assert_called_once_with()

    def test_ambiguous_receipt_after_a_deferred_visit_needs_review(self):
        self.live[WOOD] = 3
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        self.worker.collect_ready.side_effect = None
        self.worker.collect_ready.return_value = {0: 2}
        with self.assertRaises(HomeReadError):
            self.runner.advance(should_yield=lambda: False)
        state = self.store.read()
        self.assertEqual(state.running, {BOARD: 1})
        self.assertTrue(state.slots[0].review)
        self.assertEqual(state.pending[0].remaining, 1)
        self.scan.assert_not_called()
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_revisit_identifies_the_second_workbench_without_reissuing(self):
        self.live[WOOD] = 3
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        first, second = Mock(), Mock()
        self.nav.cards.return_value = {(0, 0): first, (1, 1): second}
        self.worker.matches_slots.side_effect = [False, True]
        del self.runner._open
        with patch("src.home.scheduler.Workshop", return_value=self.worker):
            self.runner.advance()
        self.assertEqual([c.args[1] for c in self.nav.open.call_args_list], [first, second, second])
        self.assertFalse(self.store.read().pending)
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_ambiguous_workbenches_do_not_collect_or_clear_the_receipt(self):
        self.live[WOOD] = 3
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
            state.request(BOARD, 1)
        self.runner.advance(threshold=0)
        before = self.store.read()
        self.assertFalse(before.slots[0].review)
        before.slots[0].review = True
        self.nav.cards.return_value = {(0, 0): Mock(), (1, 1): Mock()}
        for match in (True, False):
            self.worker.matches_slots.return_value = match
            with self.subTest(match=match), self.assertRaises(HomeReadError):
                self.runner.advance()
            self.assertEqual(self.store.read(), before)
        self.claim.assert_not_called()
        self.scan.assert_not_called()
        self.worker.collect_ready.assert_not_called()
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_slot_match_requires_same_product_and_quantity_in_every_slot(self):
        panel = Mock()
        worker = Workshop(panel)
        rows = [Running(Batch(BOARD, 2, ()), 0, 0), Running(Batch(CARVING, 1, ()), 1, 0)]
        frame = object()
        panel.read_queue.return_value = frame, 3
        self.assertFalse(worker.matches_slots(rows))
        panel.slot_quantity.assert_not_called()
        panel.read_queue.return_value = frame, 2
        panel.slot_quantity.return_value = None
        with self.assertRaises(HomeReadError):
            worker.matches_slots(rows)
        with patch("src.home.workshop.detail_area"), patch("src.home.workshop.item_score") as score:
            panel.slot_quantity.side_effect = [2, 3, 2, 1, 2, 1]
            score.side_effect = [0.91, 0.91, 0.15, 0.91, 0.91]
            self.assertFalse(worker.matches_slots(rows))
            self.assertFalse(worker.matches_slots(rows))
            self.assertTrue(worker.matches_slots(rows))
            self.assertEqual(score.call_args.args[1], BACKPACK_ITEMS[CARVING].icon)

    def test_queue_order_waits_only_for_an_actual_outstanding_request(self):
        self.live.update({WOOD: 3, BOARD: 1})
        with self.store.edit() as state:
            state.snapshot({})
            self.assertTrue(state.queue_order("x", BOARD, 1))
            self.assertFalse(state.queue_order("x", BOARD, 1))
        # An unrelated gain recorded by explicit refresh cannot complete this request.
        self.scan.return_value = self.live.copy()
        self.runner.refresh()
        self.assertEqual(self.store.read().pending[0].remaining, 1)
        self.assertTrue(self.runner.advance().progressed)
        self.scan.assert_called_once_with()
        self.assertEqual(self.live[BOARD], 2)
        with self.store.edit() as state:
            self.assertFalse(state.pending)
            self.assertTrue(state.queue_order("x", BOARD, 1))

    def test_empty_board_never_opens_inventory(self):
        with (
            patch("src.tasks.onetime.home_order_task.claim_home"),
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
            patch("src.tasks.onetime.home_order_task.terminal_store", self.store),
        ):
            board.return_value.scan.return_value = BoardScan([], 0)
            HomeOrderTask.run(self.task)
        self.scan.assert_not_called()
        self.assertFalse(self.store.path.exists())

    def test_limited_stock_finishes_one_of_two_identical_reserved_cards_first(self):
        self.live.update({WOOD: 15, BOARD: 65})
        with self.store.edit() as state:
            state.order({BOARD: 140}, kiln=False, followup=[Order(BOARD, 70)] * 2, counts={BOARD: 65})
        result = self.runner.advance(delivery_kiln=False, counts={BOARD: 65})
        self.assertTrue(result.progressed)
        self.assertEqual(self.started, [(BOARD, 3), (BOARD, 2)])
        self.assertEqual(self.live[BOARD], 70)
        self.assertEqual(self.store.read().delivery, {BOARD: 140})
        self.scan.assert_not_called()

    def test_unavailable_furnace_keeps_unvisited_workbench_as_a_candidate(self):
        self.live.update({WOOD: 350})
        self.nav.cards.side_effect = lambda building, _: {(0, 0): Mock()} if building == HomeBuilding.WORKBENCH else {}
        board = Order(BOARD, 90)
        cards = [Order(350006, 350), board]
        self.assertEqual(self.runner.fulfil_orders(cards, kiln=False, followup=True), 1)
        self.assertEqual(self.store.read().delivery_orders, [board])
        self.scan.assert_not_called()

    def test_kiln_rechecks_actual_currency_before_consuming_anything(self):
        self.live.update({303004: 9, 350006: 1})
        self.worker.particle_stock.return_value = 2
        self.assertEqual(self.runner.fulfil_orders([Order(353005, 1)], kiln=True), 0)
        self.worker.particle_stock.assert_called_once_with(ITEM_RECIPES[303007], 3)
        self.worker.enqueue.assert_not_called()
        self.claim.assert_not_called()

    def test_second_dependency_in_flight_does_not_trigger_duplicate_charcoal(self):
        with self.store.edit() as state:
            state.request(1200005, 1)  # music box needs hard boards and iron ingots
            state.start_slot(Slot("smeltery", 0, 353005, 5, 1, 0))
        self.runner._start_wave(self.store.read(), None, conflicts=({"smeltery"}, {353005}), unlocked={350001})
        self.recipe_counts.assert_not_called()
        self.read_counts.assert_not_called()
        self.assertEqual(self.started, [])

    def test_uncertain_legacy_output_does_not_recreate_any_of_its_ingredients(self):
        with self.store.edit() as state:
            state.request(1200005, 1)
        visit = self.runner.advance(conflicts=({"smeltery"}, {353005}))
        self.assertTrue(visit.conflict)
        self.recipe_counts.assert_not_called()
        self.read_counts.assert_not_called()
        self.assertEqual(self.started, [])

    def test_full_station_tries_another_instance_on_the_next_page(self):
        self.live[WOOD] = 3
        with self.store.edit() as state:
            state.request(BOARD, 1)
        self.nav.MAX_SCROLLS = 2
        self.nav.scroll.return_value = False
        self.nav.cards.side_effect = lambda b, _: {(0, 0): Mock()} if b == HomeBuilding.WORKBENCH else {}
        pages = []

        def enqueue(job, before_start):
            page = self.runner.locations[self.worker.building][0][0]
            pages.append(page)
            if page:
                return self._enqueue(job, before_start)
            return None

        self.worker.enqueue.side_effect = enqueue
        self.assertTrue(self.runner.advance().progressed)
        self.assertEqual(pages[-1], 1)
        self.assertEqual(self.started, [(BOARD, 1)])

    def test_pre_click_recipe_failure_does_not_block_other_buildings(self):
        for error in (InsufficientMaterials, RecipeNotFoundError):
            with self.subTest(error=error):
                self.started.clear()
                self.live = Counter({WOOD: 9, STONE: 3})
                with self.store.edit() as state:
                    state.cancel_pending()
                    state.request(BOARD, 3)
                    state.request(BRICK, 1)

                def enqueue(job, before_start, exc=error):
                    if job.item == BOARD:
                        raise exc("Unavailable before Start")
                    return self._enqueue(job, before_start)

                self.worker.enqueue.side_effect = enqueue
                self.assertTrue(self.runner.advance().progressed)
                self.assertEqual(self.started, [(BRICK, 1)])
                self.assertEqual([r.item for r in self.store.read().pending], [BOARD])
                self.assertIsNone(self.store.read().starting)

    def test_no_available_slots_do_not_trigger_another_scan(self):
        self.live[STONE] = 3
        with self.store.edit() as state:
            state.snapshot({STONE: 3})
            state.request(BRICK, 1)
        self.worker.enqueue.side_effect = None
        self.worker.enqueue.return_value = None
        with self.assertRaises(HomeReadError):
            self.runner.run()
        self.scan.assert_not_called()
        self.assertEqual(self.store.read().pending[0].remaining, 1)

    def test_pure_equipment_run_skips_regular_scan_tracks_progress_and_removes_completed(self):
        with self.store.edit() as state:
            state.equip_requests.append(
                EquipRequest(item=CLOUD_RING, quantity=2, baseline=15, done=0, current=15, checked=True)
            )
            state.request_equipment(SWORD, 3)

        def fake_forge_run(
            _forge_self: ForgeRunner,
            target_equip: EquipmentTarget,
            _target_count: int = 0,
            *,
            additional: int | None = None,
            baseline: int | None = None,
            done: int = 0,
            previous_count: int | None = None,
            on_progress: object = None,
            single_wave: bool = False,
        ) -> ForgeRunResult:
            assert callable(on_progress)
            self.assertFalse(single_wave)
            cand = target_equip.candidates[0]
            if target_equip.item.item_id == CLOUD_RING:
                self.assertEqual((additional, baseline, done), (2, 15, 0))
                self.assertEqual(previous_count, 15)
                res = ForgeRunResult(
                    equipment=target_equip,
                    target=17,
                    current_count=17,
                    checked=True,
                    baseline=15,
                    done=2,
                    active_recipe_key=cand.recipe_key,
                    active_recipe=cand.recipe,
                    status=ForgeStatus.COMPLETED,
                )
                on_progress(res)
                return res
            self.assertEqual((target_equip.item.item_id, additional, baseline, done), (SWORD, 3, None, 0))
            mid = ForgeRunResult(
                equipment=target_equip,
                target=5,
                current_count=2,
                checked=True,
                baseline=2,
                done=0,
                started=4,
                in_flight=4,
                active_recipe_key=cand.recipe_key,
                active_recipe=cand.recipe,
                status=ForgeStatus.IN_PROGRESS,
            )
            on_progress(mid)
            mid_state = self.store.read()
            self.assertEqual(mid_state.equip_requests[0].in_flight, 4)
            self.assertEqual(mid_state.equip_requests[0].baseline, 2)
            out = ForgeRunResult(
                equipment=target_equip,
                target=5,
                current_count=3,
                checked=True,
                baseline=2,
                done=1,
                started=4,
                in_flight=0,
                active_recipe_key=cand.recipe_key,
                active_recipe=cand.recipe,
                status=ForgeStatus.OUT_OF_MATERIALS,
            )
            on_progress(out)
            return out

        with patch.object(ForgeRunner, "run", autospec=True, side_effect=fake_forge_run):
            self.runner.run()

        self.scan.assert_not_called()
        self.claim.assert_not_called()
        after = self.store.read()
        self.assertEqual(after.equip_stock, {CLOUD_RING: 17, SWORD: 3})
        self.assertEqual(len(after.equip_requests), 1)
        remaining_req = after.equip_requests[0]
        self.assertEqual(
            (
                remaining_req.item,
                remaining_req.quantity,
                remaining_req.done,
                remaining_req.baseline,
                remaining_req.in_flight,
                remaining_req.status,
            ),
            (SWORD, 3, 1, 2, 0, ForgeStatus.OUT_OF_MATERIALS.value),
        )

    def test_mixed_queue_runs_equipment_even_when_regular_item_is_blocked(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 0})
            state.request(BOARD, 2)
            state.request_equipment(GOLD_BLADE, 1)

        target_blade = EQUIPMENT_TARGETS_BY_ID[GOLD_BLADE]
        cand = target_blade.candidates[0]
        done_res = ForgeRunResult(
            equipment=target_blade,
            target=1,
            current_count=1,
            checked=True,
            baseline=0,
            done=1,
            started=2,
            active_recipe_key=cand.recipe_key,
            active_recipe=cand.recipe,
            status=ForgeStatus.COMPLETED,
        )
        with patch.object(ForgeRunner, "run", return_value=done_res) as forge_mock:
            self.runner.run()

        forge_mock.assert_called_once()
        after = self.store.read()
        self.assertEqual(len(after.pending), 1)
        self.assertEqual(after.equip_requests, [])
        self.assertEqual(after.equip_stock[GOLD_BLADE], 1)


class TerminalGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["terminal-test", "-platform", "offscreen"])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = TerminalStore(Path(temp.name) / "state.json")
        with self.store.edit() as state:
            state.snapshot({WOOD: 60})
        self.tab = HomeTerminalTab(self.store)
        self.tab.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.tab.resize(860, 630)
        self.tab.show()
        self.addCleanup(self.close_tab)
        self.app.processEvents()

    def close_tab(self):
        self.tab.close()
        self.tab.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def inventory_task(self):
        # Keep the real task-page launch and cancellation paths, without starting the game.
        with patch("ok.core.start_controller.Handler"):
            controller = StartController({}, Event())
        app = SimpleNamespace(tr=str, start_controller=controller)
        executor = Mock(current_task=None, current_job=None, exclusive_owner=None, pause_start=None, paused=False)
        executor.trigger_tasks = []
        executor.waiting_for_task.return_value = None
        task = HomeInventoryTask(executor, app)
        executor.onetime_tasks = [task, HomeProductionTask(executor, app)]
        executor.get_task_by_class.side_effect = {type(t): t for t in executor.onetime_tasks}.__getitem__
        self.executor = executor
        self.tab.executor = executor
        self.enterContext(patch.object(og, "app", app))
        self.enterContext(patch.object(og, "executor", executor))
        self.enterContext(patch.object(terminal_store, "path", self.store.path))
        return task, controller

    def queue_pending_task(self, controller):
        # A running trigger lets the controller enqueue without accessing a real device.
        self.executor.current_task = object()
        controller.handler.post.call_args.args[0]()

    def test_update_button_queues_registered_task_once_and_stops_pending_launch(self):
        task, controller = self.inventory_task()
        self.assertIn([HomeInventoryTask.__module__, HomeInventoryTask.__name__], config["onetime_tasks"])
        self.assertIn(task, visible_tasks(self.tab.executor)[0])
        self.assertEqual(task.name, self.tab.refresh.text())
        self.executor.device_manager.capture_method = None
        self.tab.refresh.click()
        self.tab._launch(True)
        self.tab._tick()
        self.assertTrue(controller.is_task_pending(task))
        self.assertEqual(self.tab.message.text(), task_status(task, self.tab.executor)[0])
        self.assertTrue(self.tab.stop.isVisible())
        self.assertFalse(self.tab.refresh.isVisible())
        controller.handler.post.assert_called_once()
        self.executor.submit.assert_not_called()
        self.tab.stop.click()
        self.assertFalse(controller.is_task_pending(task))
        self.tab._tick()
        self.assertTrue(self.tab.refresh.isVisible())
        self.assertFalse(self.tab.stop.isVisible())

    def test_task_page_update_is_visible_and_stoppable_in_terminal(self):
        task, controller = self.inventory_task()
        controller.start(task)
        self.queue_pending_task(controller)
        self.assertTrue(task.enabled)
        self.tab._tick()
        self.assertTrue(self.tab.stop.isVisible())
        self.assertEqual(self.tab.message.text(), task_status(task, self.tab.executor)[0])
        task.running = True
        self.tab._tick()
        self.assertEqual(self.tab.message.text(), "正在收集并扫描背包…")
        self.tab.stop.click()
        self.assertFalse(task.enabled)
        task.running = False
        self.tab._tick()
        self.assertTrue(self.tab.refresh.isVisible())

    def test_manual_production_arms_a_finite_preset_without_forcing_a_scan(self):
        from src.tasks.onetime.super_queue_task import SuperQueueTask

        _, controller = self.inventory_task()
        production = self.executor.onetime_tasks[1]
        host = SuperQueueTask(self.executor, self.tab)
        self.executor.onetime_tasks.append(host)
        self.executor.get_task_by_class.side_effect = {type(t): t for t in self.executor.onetime_tasks}.__getitem__
        with (
            patch("src.super_queue.store.QUEUE_TIMING_FILE", self.store.path.with_name("timing.json")),
            patch.object(production, "ensure_main") as ensure,
            patch("src.home.scheduler.claim_home") as collect,
            patch("src.home.scheduler.HomeInventory.scan") as scan,
        ):
            self.tab._launch(False)
            self.assertTrue(controller.is_task_pending(production))
            production.run()
            ensure.assert_called_once()
            collect.assert_not_called()
            scan.assert_not_called()
            assert host.snapshot is not None
            self.assertFalse(host.snapshot.plan.repeat)
            self.assertFalse(host.snapshot.plan.production)
            self.assertEqual(host.snapshot.plan.members[0].target, HomeProductionTask.target)
            self.assertIsNone(production.active_store)
            self.assertEqual(production.completed_runs, 1)
            with self.assertRaises(ValueError):
                production.run()
        self.tab.stop.click()
        self.assertFalse(controller.is_task_pending(production))
        self.executor.submit.assert_not_called()

    def test_registered_editor_grid_and_pinyin(self):
        self.assertIn(["src.gui.home_terminal_tab", "HomeTerminalTab"], config["custom_tabs"])
        self.assertIn("HomeProductionTask", [task[1] for task in config["onetime_tasks"]])
        self.assertEqual(self.tab.tabs.keys(), ["inventory", "equipment", "details", "rules"])
        self.assertEqual(
            [self.tab.tabs.item(k).text() for k in ("inventory", "equipment", "details", "rules")],
            ["道具", "装备", "制作详情", "请求管理"],
        )
        grid = self.tab.grid
        self.assertEqual(grid.count(), len(BACKPACK_ITEMS) + len(FOOD_PRIORITIES))
        self.assertGreaterEqual(grid.visualItemRect(grid.item(0)).height(), 100)
        self.tab.search.setText("ruanmub")
        found = {grid.item(i).data(KEY) for i in range(grid.count()) if not grid.item(i).isHidden()}
        self.assertIn(BOARD, found)
        self.assertNotIn(WOOD, found)

    def test_priority_entries_are_searchable_craftable_and_have_no_fake_stock(self):
        grid = self.tab.grid
        self.assertIn("优先高品质食材", self.tab.names[HIGH])
        self.assertIn("优先低品质食材", self.tab.names[LOW])
        self.assertEqual(grid.filter_items("星临者素肉丸", True, 1), 7)
        self.assertEqual(grid.filter_items("星临者素肉丸", True, 2), 0)
        item = next(grid.item(i) for i in range(grid.count()) if grid.item(i).data(KEY) == HIGH)
        self.assertNotIn("★", item.text())
        with patch.object(self.tab, "_choose_quantity") as choose:
            self.tab._choose(item)
        choose.assert_called_once_with(HIGH, 1, False)
        with self.store.edit() as state:
            state.snapshot({MEATBALLS: 1, 9004204: 2})
            state.request(HIGH, 1)
            state.rules[HIGH] = Rule(4, 1)
        self.tab.tabs.set_current("details")
        self.tab._tick()
        self.assertEqual(self.tab.details.item(0, 1).text(), "3")
        self.tab.tabs.set_current("rules")
        self.assertEqual(self.tab.rules.item(0, 1).text(), "3")

    def test_terminal_preserves_tab_and_text_cursors(self):
        for key in ("inventory", "equipment", "details", "rules"):
            self.assertEqual(self.tab.tabs.item(key).cursor().shape(), Qt.CursorShape.PointingHandCursor)
        for widget in (
            self.tab.grid,
            self.tab.grid.viewport(),
            self.tab.equip_grid,
            self.tab.equip_grid.viewport(),
            self.tab.mode,
            self.tab.equip_slot,
            self.tab.equip_group,
            self.tab.refresh,
        ):
            self.assertEqual(widget.cursor().shape(), Qt.CursorShape.ArrowCursor)
        self.assertEqual(self.tab.search.cursor().shape(), Qt.CursorShape.IBeamCursor)

    def test_only_unfinished_requests_remain_in_details(self):
        self.tab.tabs.set_current("details")
        with self.store.edit() as state:
            state.request(BOARD, 2)
            state.request(BOARD, 3)
            state.snapshot({BOARD: 3})
        self.tab._tick()
        self.assertEqual(self.tab.history.rowCount(), 1)
        self.assertEqual(self.tab.history.item(0, 2).text(), "1 / 3")
        with self.store.edit() as state:
            state.snapshot({BOARD: 5})
        self.tab._tick()
        self.assertEqual(self.tab.history.rowCount(), 0)
        self.assertEqual(self.tab.details.rowCount(), 0)
        self.assertFalse(self.tab.continue_button.isEnabled())

    def test_partial_delivery_shows_the_remaining_reservation_even_without_crafting_requests(self):
        card = Order(BOARD, 3)
        with self.store.edit() as state:
            state.snapshot({BOARD: 6})
            state.order({BOARD: 6}, kiln=False, followup=[card, card])
            state.confirm_delivery(card)
        self.tab.tabs.set_current("details")
        self.tab._tick()
        self.assertEqual(self.tab.history.rowCount(), 0)
        self.assertEqual(self.tab.details.rowCount(), 1)
        self.assertEqual(self.tab.details.item(0, 4).text(), "订单预留 3 · 已交付 3")
        self.assertIn("待交付 1 单", self.tab.caption.text())
        self.assertIn("上次核验", self.tab.caption.text())

    def test_two_step_confirmation_and_cancel(self):
        item = next(
            self.tab.grid.item(i) for i in range(self.tab.grid.count()) if self.tab.grid.item(i).data(KEY) == BOARD
        )
        opened = []

        def choose(dialog):
            opened.append(dialog.title_label.text())
            self.assertFalse(self.store.read().requests)
            if len(opened) == 1:
                next(button for button in dialog.findChildren(Button) if button.text() == "+10").click()
            return True

        with (
            patch.object(Dialog, "exec", autospec=True, side_effect=[True, False]),
            patch.object(self.tab, "_launch") as launch,
        ):
            self.tab._choose(item)
            launch.assert_not_called()
        with (
            patch.object(Dialog, "exec", autospec=True, side_effect=choose),
            patch.object(self.tab, "_ready", return_value=True),
            patch.object(self.tab, "_launch") as launch,
        ):
            self.tab._choose(item)
            self.assertEqual(len(opened), 2)
            self.assertEqual(self.store.read().pending[0].quantity, 11)
            launch.assert_not_called()
            self.assertEqual(self.tab.tabs.current_key(), "details")
            self.assertEqual(self.tab.history.rowCount(), 1)

    def test_shortage_preview_allows_registration_and_rechecks_ledger_before_submit(self):
        def accept(dialog):
            self.assertTrue(dialog.ok_button.isEnabled())
            self.assertEqual(dialog.ok_button.text(), "确认下单")
            table = dialog.findChild(Table)
            self.assertIsNotNone(table)
            self.assertEqual(table.item(0, 0).data(KEY), STONE)
            self.assertEqual(table.item(0, 3).text(), "3")
            return True

        with (
            patch.object(Dialog, "exec", autospec=True, side_effect=accept),
            patch.object(self.tab, "_launch") as launch,
        ):
            self.tab._plan_dialog(BRICK, 1)
            launch.assert_not_called()
        self.assertEqual([(r.item, r.quantity) for r in self.store.read().pending], [(BRICK, 1)])
        reviewed = self.tab.state
        with self.store.edit() as state:
            state.snapshot({WOOD: 3})
        with patch.object(self.tab, "_ready", return_value=True), patch.object(self.tab, "_launch") as launch:
            self.tab._submit(BOARD, 2, reviewed)
            launch.assert_not_called()
        self.assertEqual([(r.item, r.quantity) for r in self.store.read().pending], [(BRICK, 1)])
        self.assertIn("重新确认计划", self.tab.message.text())

    def test_stale_inventory_registers_without_launch_or_stale_preview(self):
        task, controller = self.inventory_task()
        with self.store.edit() as state:
            state.stale = True
        self.tab._tick()
        with (
            patch.object(Dialog, "exec", return_value=True),
            patch.object(TerminalState, "preview") as preview,
            patch.object(TerminalState, "schedule") as schedule,
        ):
            self.tab._plan_dialog(BOARD, 6, True)
        preview.assert_not_called()
        schedule.assert_not_called()
        self.assertFalse(controller.is_task_pending(task))
        self.assertEqual(self.tab.state.stock, {WOOD: 60})
        self.assertTrue(self.tab.state.stale)
        self.assertEqual([(r.item, r.quantity, r.kiln) for r in self.store.read().pending], [(BOARD, 6, True)])
        self.assertEqual(self.tab.history.item(0, 3).text(), "已登记")
        self.assertEqual(self.tab.details.item(0, 4).text(), "开工时检查")

    def test_failed_update_does_not_reopen_the_plan(self):
        task, controller = self.inventory_task()
        with self.store.edit() as state:
            state.stale = True
        self.tab._tick()
        self.tab.refresh.click()
        self.queue_pending_task(controller)
        with (
            patch("src.home.scheduler.claim_home", side_effect=HomeReadError("no inventory")),
            self.assertRaises(HomeReadError),
        ):
            task.run()
        task.disable()
        task.info_set("Error", "no inventory")
        with patch.object(self.tab, "_plan_dialog") as review:
            self.tab._tick()
            review.assert_not_called()
        self.assertEqual(self.tab.message.text(), "no inventory")
        self.assertTrue(self.tab.refresh.isVisible())
        self.assertFalse(self.store.read().requests)

    def test_blank_inventory_allows_orders_and_reports_only_confirmed_slot_progress(self):
        self.store.path.unlink()
        self.tab._tick(force=True)
        self.assertIn("开工时检查", self.tab.caption.text())
        self.tab.mode.setCurrentIndex(1)
        self.tab.search.setText("ruanmub")
        self.assertIn("开工时检查", self.tab.caption.text())
        with patch.object(Dialog, "exec", return_value=True), patch.object(self.tab, "_launch") as launch:
            self.tab._plan_dialog(BOARD, 5)
            launch.assert_not_called()
        self.assertFalse(self.tab.state.updated)
        self.assertEqual(self.tab.details.item(0, 1).text(), "—")
        self.assertEqual(self.tab.history.item(0, 3).text(), "已登记")
        with self.store.edit() as state:
            state.request(BOARD, 1)
            slot = state.reserve_start(BOARD, 4, building="workbench", index=0)
            state.start_slot(slot)
            state.credit_slots({slot.id: 2})
        self.tab._tick()
        self.assertIn("上次核验", self.tab.caption.text())
        self.assertEqual(self.tab.details.item(0, 1).text(), "—")
        self.assertEqual(self.tab.details.item(0, 2).text(), "2")
        self.assertEqual(self.tab.details.item(0, 3).text(), "2")
        self.assertEqual(self.tab.history.item(0, 3).text(), "已登记")
        self.assertEqual(self.tab.history.item(1, 2).text(), "2 / 5")
        self.assertEqual(self.tab.history.item(1, 3).text(), "已排产 4")

    def test_cancelled_slot_does_not_reduce_new_request_for_the_same_product(self):
        self.tab.tabs.set_current("details")
        with self.store.edit() as state:
            state.request(BOARD, 5)
            state.start_slot(state.reserve_start(BOARD, 3, building="workbench", index=0))
        self.tab._tick()
        with patch.object(Dialog, "exec", return_value=True):
            self.tab.cancel_button.click()
        self.assertFalse(self.tab.cancel_button.isVisible())
        self.assertEqual(self.tab.details.item(0, 2).text(), "3")
        self.assertTrue(self.tab.continue_button.isEnabled())
        with patch.object(Dialog, "exec", return_value=True):
            self.tab._plan_dialog(BOARD, 2)
        self.assertEqual(self.tab.details.item(0, 2).text(), "3")
        self.assertEqual(self.tab.details.item(0, 3).text(), "2")
        self.assertEqual(self.tab.history.item(0, 3).text(), "已登记")

    def test_unconfirmed_batch_or_busy_task_blocks_order_changes(self):
        task, controller = self.inventory_task()
        self.tab.refresh.click()
        with patch.object(Dialog, "exec") as show:
            self.tab._plan_dialog(BOARD, 2)
            show.assert_not_called()
        self.tab.stop.click()
        self.tab._tick()
        self.assertFalse(controller.is_task_pending(task))

        def lose_confirmation():
            with self.store.edit() as state:
                state.reserve_start(BOARD, 2, building="workbench", index=0)
            return True

        with patch.object(Dialog, "exec", side_effect=lose_confirmation):
            self.tab._plan_dialog(BOARD, 2)
        self.assertFalse(self.store.read().pending)
        self.tab._tick()
        self.assertTrue(self.tab.continue_button.isEnabled())
        self.assertFalse(self.tab.refresh.isEnabled())
        with patch.object(Dialog, "exec") as show:
            self.tab._plan_dialog(BOARD, 2)
            show.assert_not_called()
        self.assertIn("自动核对工位", self.tab.message.text())

    def test_manual_slot_review_requires_explicit_result_and_rechecks_changes(self):
        from ok.ui.qt.kit.inputs import ComboBox

        with self.store.edit() as state:
            state.request(BOARD, 3)
            state.reserve_start(BOARD, 2, building="workbench", index=0)
        self.tab.tabs.set_current("details")
        self.tab._tick()
        self.assertTrue(self.tab.review_button.isVisible())
        saved = self.store.read()

        def confirm(dialog):
            self.assertIn("软木板", dialog.message_label.text())
            self.assertIn("工位 1", dialog.message_label.text())
            self.assertFalse(dialog.ok_button.isEnabled())
            choices = dialog.findChild(ComboBox)
            self.assertIsNotNone(choices)
            choices.setCurrentIndex(1)
            self.assertTrue(dialog.ok_button.isEnabled())
            return True

        with patch.object(Dialog, "exec", return_value=True):
            self.tab.review_button.click()
        self.assertEqual(self.store.read(), saved)

        def change_while_open(dialog):
            with self.store.edit() as state:
                state.request(BRICK, 1)
            return confirm(dialog)

        with patch.object(Dialog, "exec", autospec=True, side_effect=change_while_open):
            self.tab.review_button.click()
        self.assertEqual(self.store.read().starting, saved.starting)
        self.assertIn("运行记录已变化", self.tab.message.text())
        self.tab._tick()
        with patch.object(Dialog, "exec", autospec=True, side_effect=confirm), patch.object(self.tab, "_launch") as run:
            self.tab.review_button.click()
            run.assert_not_called()
        self.assertFalse(self.tab.review_button.isVisible())
        self.assertTrue(self.tab.refresh.isEnabled())
        state = self.store.read()
        self.assertIsNone(state.starting)
        self.assertFalse(state.running)
        self.assertFalse(state.uncertain)
        self.assertEqual([(r.item, r.done, r.remaining) for r in state.pending], [(BOARD, 2, 1), (BRICK, 0, 1)])

    def test_discard_unconfirmed_slot_never_credits_or_restarts_a_request(self):
        from ok.ui.qt.kit.inputs import ComboBox

        self.tab.tabs.set_current("details")
        with self.store.edit() as state:
            state.request(BOARD, 2)

        def discard(dialog):
            choices = dialog.findChild(ComboBox)
            self.assertIsNotNone(choices)
            choices.setCurrentIndex(2)
            self.assertEqual(choices.currentData(), "discard")
            return True

        for confirmed in (False, True):
            with self.store.edit() as state:
                slot = state.reserve_start(BOARD, 2, building="workbench", index=0)
                if confirmed:
                    state.start_slot(slot)
                    state.mark_review({slot.id})
            self.tab._tick()
            self.assertTrue(self.tab.review_button.isVisible())
            with (
                patch.object(Dialog, "exec", autospec=True, side_effect=discard),
                patch.object(self.tab, "_launch") as run,
            ):
                self.tab.review_button.click()
                run.assert_not_called()
            state = self.store.read()
            self.assertFalse(state.slots or state.running or state.starting or state.uncertain)
            self.assertEqual(state.pending[0].remaining, 2)

    def test_legacy_unconfirmed_batch_requires_explicit_scan(self):
        with self.store.edit() as state:
            state.uncertain[BOARD] = 2
            state.request(BOARD, 2)
        self.tab.tabs.set_current("details")
        self.tab._tick()
        self.assertFalse(self.tab.continue_button.isEnabled())
        self.assertTrue(self.tab.refresh.isEnabled())
        self.assertFalse(self.tab.review_button.isVisible())
        self.assertIn("尚未核实", self.tab.caption.text())

    def test_rule_check_queues_once_and_cancel_cannot_change_next_full_scan(self):
        task, controller = self.inventory_task()
        self.assertFalse(self.tab.check_rules.isVisible())
        self.tab.tabs.set_current("rules")
        self.assertTrue(self.tab.check_rules.isVisible())
        self.assertFalse(self.tab.check_rules.isEnabled())
        with self.store.edit() as state:
            state.rules[BOARD] = Rule(8, 2)
        self.tab._tick()
        self.assertTrue(self.tab.check_rules.isEnabled())
        self.tab.check_rules.click()
        self.tab._launch(True)
        self.assertTrue(task.rules_only_requested)
        self.assertTrue(controller.is_task_pending(task))
        controller.handler.post.assert_called_once()
        self.assertTrue(self.tab.stop.isVisible())
        self.assertFalse(self.tab.check_rules.isVisible())
        self.tab.stop.click()
        self.assertIsNone(task.rules_only_requested)
        self.tab._tick()
        self.tab.refresh.click()
        self.assertIs(task.rules_only_requested, False)
        self.assertTrue(controller.is_task_pending(task))
        self.tab.stop.click()

    def test_rule_check_clears_rejected_launch_and_preserves_other_starts(self):
        task, controller = self.inventory_task()
        with self.store.edit() as state:
            state.rules[BOARD] = Rule(8, 2)
        self.tab.tabs.set_current("rules")
        self.tab._tick()
        for effect in (None, RuntimeError("launch failed")):
            with patch("src.gui.home_terminal_tab.start_task", side_effect=effect):
                self.tab.check_rules.click()
            self.assertIsNone(task.rules_only_requested)
            self.assertFalse(self.tab._busy)
        controller.start(task)
        self.tab.check_rules.click()
        self.assertIsNone(task.rules_only_requested)
        self.assertTrue(controller.is_task_pending(task))
        self.tab._tick()
        self.tab.stop.click()

    def test_rule_check_shows_distinct_status_and_retains_full_scan_timestamp(self):
        task, controller = self.inventory_task()
        with self.store.edit() as state:
            state.rules[BOARD] = Rule(8, 2)
        self.tab.tabs.set_current("rules")
        self.tab._tick()
        updated = self.tab.state.updated
        self.tab.check_rules.click()
        self.queue_pending_task(controller)
        task.running = True
        with (
            patch("src.home.scheduler.HomeInventory.read_counts", return_value=Counter({BOARD: 1})) as read,
            patch("src.home.scheduler.HomeInventory.scan") as full,
            patch("src.home.scheduler.claim_home") as claim,
        ):
            task.run()
            read.assert_called_once_with({BOARD})
            full.assert_not_called()
            claim.assert_not_called()
        self.assertIsNone(task.rules_only_requested)
        self.tab._tick()
        self.assertEqual(self.tab.message.text(), "正在检查补货规则…")
        task.running = False
        task.disable()
        self.tab._tick()
        self.assertEqual(self.tab.message.text(), "已完成")
        self.assertEqual(self.tab.state.stock, {WOOD: 60})
        self.assertEqual(self.tab.state.updated, updated)
        self.assertEqual(self.tab.state.pending[0].source, "rule")

    def test_explicit_inventory_button_overrides_rules_only_config_for_one_run(self):
        task, controller = self.inventory_task()
        task.config = {"仅检查补货规则": True}
        self.tab.refresh.click()
        self.queue_pending_task(controller)
        with (
            patch("src.home.scheduler.HomeInventory.scan", return_value=Counter({WOOD: 18})) as full,
            patch("src.home.scheduler.claim_home") as claim,
            patch.object(TerminalRunner, "check_rules") as rules,
        ):
            task.run()
            full.assert_called_once_with()
            claim.assert_called_once_with(task)
            rules.assert_not_called()
            task.disable()
            self.tab._tick()
            self.assertEqual(self.tab.state.stock, {WOOD: 18})
            self.assertIsNone(task.rules_only_requested)
            task.run()
            rules.assert_called_once_with()
            full.assert_called_once_with()

    def test_add_edit_disable_and_delete_rule(self):
        def create(dialog):
            dialog.findChild(QLineEdit).setText("ruanmub")
            fields = dialog.findChildren(NumberBox)
            fields[0].setValue(4)
            fields[1].setValue(32)
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=create):
            self.tab._rule_dialog()
        self.assertEqual(self.store.read().rules, {BOARD: Rule(4, 32)})

        def disable(dialog):
            from PySide6.QtWidgets import QCheckBox

            dialog.findChildren(QCheckBox)[0].setChecked(False)
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=disable):
            self.tab._rule_dialog(BOARD)
        self.assertFalse(self.store.read().rules[BOARD].enabled)

        def delete(dialog):
            dialog.choice = "delete"
            return False

        with patch.object(Dialog, "exec", autospec=True, side_effect=delete):
            self.tab._rule_dialog(BOARD)
        self.assertEqual(self.store.read().rules, {})

    def test_equipment_tab_filters_pinyin_and_hides_regular_refresh(self):
        self.tab.tabs.set_current("equipment")
        self.app.processEvents()
        self.assertFalse(self.tab.refresh.isVisible())
        self.assertFalse(self.tab.mode.isVisible())
        self.assertTrue(self.tab.search.isVisible())
        self.assertTrue(self.tab.equip_slot.isVisible())
        self.assertTrue(self.tab.equip_group.isVisible())
        self.assertIn("装备", self.tab.search.placeholderText())

        egrid = self.tab.equip_grid
        self.assertEqual(egrid.count(), 132)
        self.assertFalse(item_icon(CLOUD_RING).isNull())

        # Select set group "陷阵勇志", then switch slot to "手饰" (5) -> keeps "陷阵勇志"; switch to "武器" (1) -> resets to ""
        valor_idx = next(
            i for i in range(self.tab.equip_group.count()) if self.tab.equip_group.itemData(i) == "陷阵勇志"
        )
        self.tab.equip_group.setCurrentIndex(valor_idx)
        hand_idx = next(i for i in range(self.tab.equip_slot.count()) if self.tab.equip_slot.itemData(i) == 5)
        self.tab.equip_slot.setCurrentIndex(hand_idx)
        self.assertEqual(self.tab.equip_group.currentData(), "陷阵勇志")
        visible_hand = {egrid.item(i).data(KEY) for i in range(egrid.count()) if not egrid.item(i).isHidden()}
        self.assertIn(CLOUD_RING, visible_hand)
        self.assertTrue(
            all(
                EQUIPMENT_TARGETS_BY_ID[k].slot == 5 and EQUIPMENT_TARGETS_BY_ID[k].group_name == "陷阵勇志"
                for k in visible_hand
            )
        )

        weapon_idx = next(i for i in range(self.tab.equip_slot.count()) if self.tab.equip_slot.itemData(i) == 1)
        self.tab.equip_slot.setCurrentIndex(weapon_idx)
        self.assertEqual(self.tab.equip_group.currentData(), "")

        # Reset slot to All and test pinyin initials for both item name ("yxy" -> 云霞涌) and set name ("jswq" -> 金色武器)
        self.tab.equip_slot.setCurrentIndex(0)
        self.tab.search.setText("yxy")
        found_item = {egrid.item(i).data(KEY) for i in range(egrid.count()) if not egrid.item(i).isHidden()}
        self.assertIn(CLOUD_RING, found_item)
        self.tab.search.setText("jswq")
        found_group = {egrid.item(i).data(KEY) for i in range(egrid.count()) if not egrid.item(i).isHidden()}
        self.assertIn(GOLD_BLADE, found_group)
        self.assertTrue(all(EQUIPMENT_TARGETS_BY_ID[k].group_name == "金色武器" for k in found_group))

    def test_account_change_cancels_open_dialog_and_preserves_new_owners_requests(self):
        def change_owner():
            with self.store.edit() as ledger:
                ledger.rebind("other")
                ledger.snapshot({WOOD: 60})
                ledger.request(BOARD, 2)
            self.tab._tick(force=True)
            return True

        with patch.object(Dialog, "exec", side_effect=change_owner):
            self.tab._plan_dialog(BOARD, 1)
        self.assertEqual([req.quantity for req in self.store.read().pending], [2])
        self.assertEqual(self.store.read().account, "other")

    def test_equipment_edits_respect_active_production_and_recheck_after_dialog(self):
        self.inventory_task()
        with self.store.edit() as state:
            state.request_equipment(CLOUD_RING, 2)
        self.tab._tick(force=True)
        self.tab._track_update(self.executor.onetime_tasks[1])
        with patch.object(Dialog, "exec") as show:
            self.tab._equip_dialog(CLOUD_RING)
        show.assert_not_called()
        self.tab._updating = None

        def change_while_open():
            with self.store.edit() as state:
                state.request_equipment(CLOUD_RING, 20)
            return True

        with patch.object(Dialog, "exec", side_effect=change_while_open):
            self.tab._equip_dialog(CLOUD_RING)
        self.assertEqual(self.store.read().equip_requests[0].quantity, 20)
        self.assertIn("运行记录已变化", self.tab.message.text())
        self.tab._tick(force=True)

    def test_unknown_forge_click_requires_explicit_review_before_relaunch(self):
        _, controller = self.inventory_task()
        production = self.executor.onetime_tasks[1]
        with self.store.edit() as state:
            state.request_equipment(CLOUD_RING, 3)
            req = state.equip_requests[0]
            req.status = ForgeStatus.UNCONFIRMED.value
            req.baseline, req.current, req.checked, req.in_flight = 6, 7, True, 2
            req.done = 1
        self.tab._tick(force=True)
        self.assertEqual(self.tab._equip_status(req)[0], ForgeStatus.UNCONFIRMED.value)
        with patch.object(Dialog, "exec", return_value=False) as show:
            self.tab._equip_dialog(CLOUD_RING)
            show.assert_not_called()
            self.tab._launch(False)
            show.assert_called_once()
        self.assertFalse(controller.is_task_pending(production))
        self.assertEqual(self.store.read().equip_requests, [req])
        with patch.object(Dialog, "exec", return_value=True):
            self.tab._launch(False)
        self.assertTrue(controller.is_task_pending(production))
        saved = self.store.read().equip_requests[0]
        self.assertFalse(saved.needs_review)
        self.assertEqual((saved.in_flight, saved.baseline, saved.current, saved.done), (0, 6, 7, 1))
        self.tab._stop()

    def test_equipment_order_edit_delete_details_and_cancel(self):
        self.tab.tabs.set_current("equipment")
        card = next(
            self.tab.equip_grid.item(i)
            for i in range(self.tab.equip_grid.count())
            if self.tab.equip_grid.item(i).data(KEY) == CLOUD_RING
        )

        def place_order(dialog: Dialog) -> bool:
            box = dialog.findChild(NumberBox)
            assert box is not None
            self.assertEqual(box.value(), 1)
            next(btn for btn in dialog.findChildren(Button) if btn.text() == "+5").click()
            self.assertEqual(box.value(), 6)
            recipe_table = dialog.findChild(Table)
            assert recipe_table is not None
            self.assertEqual(recipe_table.rowCount(), len(EQUIPMENT_TARGETS_BY_ID[CLOUD_RING].candidates))
            rate_cell = recipe_table.item(0, 1)
            assert rate_cell is not None
            self.assertTrue(rate_cell.text().endswith("%"))
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=place_order):
            self.tab.equip_grid.itemClicked.emit(card)

        self.assertEqual(self.tab.tabs.current_key(), "details")
        self.assertEqual(self.tab.tabs.item("details").count_label.text(), "1")
        self.assertTrue(self.tab.continue_button.isEnabled())
        self.assertTrue(self.tab.cancel_button.isVisible())
        self.assertEqual(self.tab.details.rowCount(), 1)
        self.assertEqual(self.tab.details.item(0, 1).text(), "—")
        self.assertEqual(self.tab.details.item(0, 3).text(), "6")
        self.assertEqual(self.tab.history.rowCount(), 1)
        self.assertEqual(self.tab.history.item(0, 1).text(), "装备锻造")
        self.assertEqual(self.tab.history.item(0, 2).text(), "0 / 6")

        # Simulate mid-run progress persisted to store
        with self.store.edit() as state:
            req = state.equip_requests[0]
            req.baseline = 15
            req.current = 17
            req.checked = True
            req.done = 2
            req.in_flight = 3
            req.recipe = EQUIPMENT_TARGETS_BY_ID[CLOUD_RING].candidates[0].recipe_key
            req.status = ForgeStatus.IN_PROGRESS.value
            state.equip_stock[CLOUD_RING] = 17
        self.tab._tick()
        self.assertEqual(self.tab.details.item(0, 1).text(), "17")
        self.assertEqual(self.tab.details.item(0, 2).text(), "3")
        self.assertEqual(self.tab.details.item(0, 3).text(), "1")
        self.assertIn("制作中", self.tab.details.item(0, 4).text())
        self.assertEqual(self.tab.history.item(0, 2).text(), "2 / 6")

        # Double-click in details to edit quantity from 6 -> 4 (preserving done=2)
        def edit_order(dialog: Dialog) -> bool:
            box = dialog.findChild(NumberBox)
            assert box is not None
            self.assertEqual(box.value(), 6)
            box.setValue(4)
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=edit_order):
            self.tab.details.cellDoubleClicked.emit(0, 0)
        self.assertEqual(self.store.read().equip_requests[0].quantity, 4)
        self.assertEqual(self.store.read().equip_requests[0].done, 2)
        self.assertEqual(self.tab.history.item(0, 2).text(), "2 / 4")

        # Double-click in history to delete request -> card retains counted stock "17"
        def delete_order(dialog: Dialog) -> bool:
            dialog.choice = "delete"
            return False

        with patch.object(Dialog, "exec", autospec=True, side_effect=delete_order):
            self.tab.history.cellDoubleClicked.emit(0, 0)
        self.assertEqual(self.store.read().equip_requests, [])
        self.assertEqual(self.tab.details.rowCount(), 0)
        self.assertFalse(self.tab.continue_button.isEnabled())
        updated_card = next(
            self.tab.equip_grid.item(i)
            for i in range(self.tab.equip_grid.count())
            if self.tab.equip_grid.item(i).data(KEY) == CLOUD_RING
        )
        self.assertEqual(updated_card.data(KEY + 1)[0], 17)
        self.assertEqual(updated_card.data(KEY + 1)[4], "17")


class ForgeCascadeAndLocaleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["terminal-test", "-platform", "offscreen"])

    def test_cascading_dropdown_supports_two_three_and_four_levels(self):
        three_cfg: dict[str, object] = {"equip": "equip_50016"}
        three_editor = GroupedDropDownEditor(
            {"equip": "desc"},
            three_cfg,
            "equip",
            EQUIPMENT_OPTION_GROUPS,
            EQUIPMENT_OPTION_LABELS,
        )
        self.addCleanup(three_editor.deleteLater)
        self.assertEqual(three_editor.button.text(), "历战勇士之剑")
        root_menu = three_editor.button.menu()
        assert isinstance(root_menu, QMenu)
        slot_menus = {action.text(): action.menu() for action in root_menu.actions()}
        self.assertEqual(list(slot_menus), ["武器", "上装", "下装", "头饰", "手饰"])
        leaf_actions = []
        for slot_name, slot_menu in slot_menus.items():
            assert isinstance(slot_menu, QMenu)
            group_menus = {action.text(): action.menu() for action in slot_menu.actions()}
            self.assertEqual(list(group_menus), list(EQUIPMENT_OPTION_GROUPS[slot_name]))
            for group_menu in group_menus.values():
                assert isinstance(group_menu, QMenu)
                leaf_actions.extend(group_menu.actions())
        self.assertEqual(len(leaf_actions), 132)
        self.assertEqual([action.data() for action in leaf_actions], list(EQUIPMENT_TARGETS))

        handwear_menu = slot_menus["手饰"]
        assert isinstance(handwear_menu, QMenu)
        valor_menu = next(a.menu() for a in handwear_menu.actions() if a.text() == "陷阵勇志")
        assert isinstance(valor_menu, QMenu)
        cloud_action = next(a for a in valor_menu.actions() if a.text() == "云霞涌")
        cloud_action.trigger()
        self.assertEqual(three_cfg["equip"], "equip_50045")
        self.assertEqual(three_editor.button.text(), "云霞涌")

        two_cfg: dict[str, object] = {"recipe": "azure_thunder_guard_1"}
        two_editor = GroupedDropDownEditor(
            {"recipe": "desc"},
            two_cfg,
            "recipe",
            FORGING_OPTION_GROUPS,
            FORGING_OPTION_LABELS,
        )
        self.addCleanup(two_editor.deleteLater)
        two_menu = two_editor.button.menu()
        assert isinstance(two_menu, QMenu)
        gale_sub = next(a.menu() for a in two_menu.actions() if a.text() == "长风之护")
        assert isinstance(gale_sub, QMenu)
        gale_sub.actions()[0].trigger()
        self.assertEqual(two_cfg["recipe"], "gale_guard_4")
        self.assertEqual(two_editor.button.text(), "长风之护 IV")

        four_cfg: dict[str, object] = {"k": "v1"}
        four_editor = GroupedDropDownEditor(
            None,
            four_cfg,
            "k",
            {"L1": {"L2": {"L3": ["v1", "v2"]}}},
            {"v1": "选项一", "v2": "选项二"},
        )
        self.addCleanup(four_editor.deleteLater)
        four_menu = four_editor.button.menu()
        assert isinstance(four_menu, QMenu)
        l1 = four_menu.actions()[0].menu()
        assert isinstance(l1, QMenu)
        l2 = l1.actions()[0].menu()
        assert isinstance(l2, QMenu)
        l3 = l2.actions()[0].menu()
        assert isinstance(l3, QMenu)
        l3.actions()[1].trigger()
        self.assertEqual(four_cfg["k"], "v2")
        self.assertEqual(four_editor.button.text(), "选项二")

    def test_forge_runner_notifies_super_queue_session_progress(self):
        member = Member("task", "dummy", stall_timeout=900)
        queue = Scheduler(State(Plan((member,), production=False)))
        run = queue.acquire(member.id, 10.0)
        clock = 0.0
        host = Mock(active_time=lambda: clock)
        session = MemberSession(host, queue, run)
        clock = 500.0
        session.check()
        self.assertEqual(run.idle, 500.0)
        task = HomeInventoryTask(Mock(), SimpleNamespace(tr=str))
        task.__dict__["queue_context"] = session
        ForgeRunner(task)._notify_queue_progress()
        self.assertEqual(run.idle, 0.0)
        self.assertEqual(run.active, 500.0)

    def test_all_six_locales_translate_terminal_equipment_ui_slots_groups_statuses_and_132_items(self):
        second_level_groups = {group for sub in EQUIPMENT_OPTION_GROUPS.values() for group in sub}
        required_msgids = (
            {
                "道具",
                "装备",
                "全部部位",
                "全部套装",
                "搜索装备、套装、全拼或首字母",
                "搜索装备或套装",
                "共 {count} 件装备",
                "没有匹配的装备",
                "制作时按目标部位自动盘点",
                "上次盘点",
                "上次盘点 {count}",
                "首选配方",
                "装备制作",
                "编辑装备请求",
                "已入包 {done} / {quantity}",
                "在开工盘点的起始件数基础上新增制作，新入包满设定件数即停，不消耗织造图谱。",
                "配方",
                "掉率",
                "微粒消耗",
                "装备锻造",
                "正在盘点并锻造目标装备…",
                "正在锻造目标装备…",
                "已停止。未完成的装备请求已保留。",
                "{status}，已保留装备请求。",
                "部分装备未能完成，已保留请求。",
                "部分请求原料不足或未解锁，已保留请求。",
                "道具按背包净增量确认；装备在开工盘点的起始件数基础上按新增入包件数核销。",
                "装备在开工盘点的起始件数基础上按新增入包件数核销。双击装备行可修改数量或删除。",
                "还没有制作请求。请在道具或装备页选择目标。",
                "锻造铺",
            }
            | {status.value for status in ForgeStatus}
            | set(EQUIPMENT_SLOTS.values())
            | set(UNSET_EQUIPMENT_GROUPS.values())
            | second_level_groups
            | set(FORGING_OPTION_LABELS.values())
            | set(EQUIPMENT_OPTION_LABELS.values())
        )
        for locale in ("zh_CN", "zh_TW", "en_US", "es_ES", "ja_JP", "ko_KR"):
            with self.subTest(locale=locale):
                po = polib.pofile(f"i18n/{locale}/LC_MESSAGES/ok.po")
                catalog = {entry.msgid: entry.msgstr for entry in po if entry.msgid}
                missing = sorted(msgid for msgid in required_msgids if not catalog.get(msgid))
                self.assertEqual(missing, [], f"Missing or empty translations in {locale}: {missing[:5]}")

        ja_po = polib.pofile("i18n/ja_JP/LC_MESSAGES/ok.po")
        ja_catalog = {entry.msgid: entry.msgstr for entry in ja_po if entry.msgid}
        self.assertEqual(
            {slot: ja_catalog[slot] for slot in ("武器", "上装", "下装", "头饰", "手饰")},
            {
                "武器": "武器",
                "上装": "トップス",
                "下装": "ボトムス",
                "头饰": "ヘッドアクセサリー",
                "手饰": "腕飾り",
            },
        )
        self.assertEqual(
            {
                name: ja_catalog[name]
                for name in (
                    "长空协奏",
                    "星月齐音",
                    "藏锋破势",
                    "昂扬巡礼",
                    "行旅磨锋",
                    "陷阵勇志",
                    "摧锋",
                    "隙间锐影",
                    "愈伤的慈悲",
                    "复奏之章",
                )
            },
            {
                "长空协奏": "大空の調べ",
                "星月齐音": "星月の和音",
                "藏锋破势": "秘刃の破勢",
                "昂扬巡礼": "反復の楽章",
                "行旅磨锋": "旅路の錬磨",
                "陷阵勇志": "破陣の勇志",
                "摧锋": "鋒砕き",
                "隙间锐影": "隙をつく影",
                "愈伤的慈悲": "慈悲の光",
                "复奏之章": "反復の奏で",
            },
        )
