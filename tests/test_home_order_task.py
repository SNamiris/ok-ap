import logging
import unittest
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np
from onnxocr.onnx_paddleocr import ONNXPaddleOcr

from src.config import config
from src.data.lang import get_lang_accessor
from src.tasks.home_orders.interface import (
    Detail,
    Hop,
    Ingredient,
    OrderReadError,
    QueueSlot,
    Route,
    SlotState,
    item_name,
    material_choice_info,
    parse_stock,
    ratio,
    source_rows,
)
from src.tasks.home_orders.planner import Batch, Recipe, allocate_buildings, plan_orders
from src.tasks.onetime.home_order_task import ExistingQueue, HomeOrderTask, MaterialLocation, WorkshopCatalog

FIXTURES = Path(__file__).parent / "fixtures" / "home_orders"


def fixture_frame(filename, x, y):
    frame = np.zeros((1080, 1920, 3), np.uint8)
    section = cv2.imread(str(FIXTURES / filename))
    assert section is not None
    h, w = section.shape[:2]
    frame[y : y + h, x : x + w] = section
    return frame


class OrderPlanningTests(unittest.TestCase):
    def setUp(self):
        self.recipes = {
            "drum": Recipe((("board", 5), ("leather", 5)), ("bench", "studio")),
            "leather": Recipe((("hide", 3),), ("tannery",)),
        }
        self.orders = [("drum card", "drum", 29), ("leather card", "leather", 160)]

    def test_shared_intermediate_is_reserved_once_across_orders(self):
        stock = {"board": 145, "hide": 855, "leather": 20}
        accepted, jobs = plan_orders(self.orders, stock, self.recipes)
        self.assertEqual(accepted, ["drum card", "leather card"])
        self.assertEqual(jobs, {"drum": 29, "leather": 285})
        self.assertEqual(stock["leather"], 20)

    def test_one_missing_raw_item_rolls_back_every_branch_of_that_order(self):
        accepted, jobs = plan_orders(self.orders, {"board": 145, "hide": 479, "leather": 1}, self.recipes)
        self.assertEqual(accepted, ["drum card"])
        self.assertEqual(jobs, {"leather": 144, "drum": 29})
        orders = [("too large", "drum", 30), ("smaller", "leather", 160)]
        accepted, jobs = plan_orders(orders, {"board": 150, "hide": 449, "leather": 11}, self.recipes)
        # Both orders separately fit. Only the first can reserve the shared hides.
        self.assertEqual(accepted, ["too large"])
        orders = [("infeasible", "drum", 30), ("later", "leather", 140)]
        accepted, jobs = plan_orders(orders, {"board": 150, "hide": 422}, self.recipes)
        self.assertEqual((accepted, jobs), (["later"], {"leather": 140}))

    def test_diamond_recipe_reuses_existing_intermediates_and_exact_raw_stock(self):
        recipes = {
            "top": Recipe((("left", 1), ("right", 1)), ("workshop",)),
            "left": Recipe((("alloy", 2),), ("press",)),
            "right": Recipe((("alloy", 3),), ("lathe",)),
            "alloy": Recipe((("ore", 3),), ("furnace",)),
        }
        orders = [(1, "top", 2)]
        self.assertEqual(plan_orders(orders, {"left": 1, "alloy": 2, "ore": 17}, recipes), ([], {}))
        self.assertEqual(
            plan_orders(orders, {"left": 1, "alloy": 2, "ore": 18}, recipes),
            ([1], {"top": 2, "left": 1, "right": 2, "alloy": 6}),
        )

    def test_conflicting_orders_choose_two_working_buildings(self):
        recipes = {
            "large": Recipe((("ore", 5),), ("mill",)),
            "small": Recipe((("ore", 2),), ("mill",)),
            "bolt": Recipe((("ore", 3),), ("press",)),
        }
        self.assertEqual(
            plan_orders([("A", "large", 1), ("B", "small", 1), ("C", "bolt", 1)], {"ore": 5}, recipes),
            (["B", "C"], {"small": 1, "bolt": 1}),
        )

    def test_only_shortfalls_require_recipes_and_cycles_terminate(self):
        missing = set()
        accepted, jobs = plan_orders([(1, "ore", 10), (2, "ore", 1)], {"ore": 10}, {}, missing_recipes=missing)
        self.assertEqual((accepted, jobs, missing), ([1], {}, {"ore"}))
        cycle = {"a": Recipe((("b", 1),), ("press",)), "b": Recipe((("a", 1),), ("mill",))}
        self.assertEqual(plan_orders([(1, "a", 1)], {}, cycle), ([], {}))

    def test_producers_share_a_batch_and_release_intermediates_before_direct_orders(self):
        jobs = {"drum": 29, "leather": 285}
        batches = allocate_buildings(
            jobs, {"hide": 855, "board": 145, "leather": 20}, self.recipes, {"bench", "studio", "tannery"}
        )
        self.assertCountEqual(
            batches, [Batch("bench", "drum", 2), Batch("studio", "drum", 2), Batch("tannery", "leather", 20)]
        )
        self.assertEqual(
            allocate_buildings({"leather": 160}, {"hide": 480}, self.recipes, {"tannery"}),
            [Batch("tannery", "leather", 160)],
        )

    def test_idle_buildings_never_double_spend_shared_inputs(self):
        recipes = {"a": Recipe((("ore", 2),), ("A", "B")), "b": Recipe((("ore", 3),), ("B",))}
        batches = allocate_buildings({"a": 3, "b": 3}, {"ore": 5}, recipes, {"A", "B"})
        self.assertCountEqual(batches, [Batch("A", "a", 1), Batch("B", "b", 1)])
        self.assertEqual(allocate_buildings({"a": 2}, {"ore": 3}, recipes, {"A"}), [Batch("A", "a", 1)])
        self.assertFalse(allocate_buildings({"a": 2}, {"ore": 10}, recipes, {"other"}))
        repeated = {"a": Recipe((("ore", 2), ("ore", 3)), ("A",))}
        self.assertFalse(allocate_buildings({"a": 1}, {"ore": 4}, repeated, {"A"}))


class OrderInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.task = HomeOrderTask(Mock(), Mock())
        self.task.lang = get_lang_accessor("en_US")

    def test_stock_retains_units_and_distinguishes_a_missing_cost_from_zero(self):
        for text, expected in (
            ("１．２Ｋ ／ ３", ("1.2K", 3)),
            ("4.6万∕1", ("4.6万", 1)),
            ("２萬⁄１０", ("2萬", 10)),
            ("1,234 / 1,200", ("1234", 1200)),
            ("4/6", ("4", 6)),
            ("0/3", ("0", 3)),
            ("3M", ("3M", None)),
            ("0", ("0", None)),
            ("1213", ("1213", None)),
            ("?", None),
            ("10/0", None),
            ("1.2/3", None),
            ("1,2/3", None),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_stock(text), expected)
                self.assertEqual(ratio(text), expected if expected and expected[1] is not None else None)

    def test_normal_order_switch_controls_only_ready_normal_orders(self):
        normal = Mock(tier="normal", ready=True)
        short = Mock(tier="normal", ready=False)
        intermediate = Mock(tier="intermediate", ready=True)
        advanced = Mock(tier="advanced", ready=True)
        board = [normal, short, intermediate, advanced]
        self.assertIs(self.task.default_config["提交普通订单"], False)
        self.task._board = Mock()
        self.task.loop = Mock(return_value=range(3))
        self.task._open_item = Mock(side_effect=AssertionError("ordinary orders do not open recipes"))
        for settings, expected in (
            ({}, [intermediate, advanced]),
            ({"提交普通订单": False}, [intermediate, advanced]),
            ({"提交普通订单": True}, [normal, intermediate, advanced]),
        ):
            with self.subTest(settings=settings):
                self.task.config = dict(settings)
                self.task._scan_board = Mock(side_effect=[board, [card for card in board if card not in expected]])
                self.task._submit = Mock(return_value=True)
                self.task.run()
                self.assertEqual([call.args[0] for call in self.task._submit.call_args_list], expected)
                self.assertEqual(self.task.submitted, len(expected))

    def test_sources_distinguish_lock_and_external_drop(self):
        frame = fixture_frame("furnace_sources.png", 790, 550)
        rows = source_rows(frame)
        self.assertEqual([bool(enabled) for _, enabled in rows], [True, False])
        self.task._wait_view = Mock(return_value=frame)
        self.task.next_frame = Mock(return_value=frame)
        self.task.wait_ui_stable = Mock(return_value=True)
        self.task.box_of_screen = Mock()
        self.task._text = Mock(side_effect=["风铜锭", "500"])
        self.task._source_views = Mock(
            return_value=[
                [(label, y, enabled) for label, (y, enabled) in zip(("家园-熔炉", "家园-熔炼铺"), rows, strict=True)]
            ]
        )
        self.assertEqual(self.task._detail(), Detail("风铜锭", 500, ("熔炉",)))
        rows = source_rows(fixture_frame("hide_sources.png", 790, 520))
        for label in ("奇波掉落", "铁羽鹰掉落", "区域采集", "キャベッコのドロップ", "エリア採集"):
            with self.subTest(label=label):
                self.task._text = Mock(side_effect=["材料", "3729"])
                self.task._source_views = Mock(
                    return_value=[[(s, y, e) for s, (y, e) in zip(("家园-投食点", label), rows, strict=True)]]
                )
                self.assertEqual(self.task._detail(), Detail("材料", 3729, ()))

    def test_card_uses_its_own_quantity_and_gold_button(self):
        frame = fixture_frame("ready_cards.jpg", 625, 430)
        self.task._words = Mock(
            return_value=[
                ("普通", 0.410, 0.548),
                ("本质之砂大批收购", 0.407, 0.581),
                ("MOYT", 0.409, 0.598),
                ("40/40", 0.414, 0.714),
                ("普通", 0.566, 0.548),
                ("遗落旧蜕大批收购", 0.565, 0.581),
                ("1/40", 0.570, 0.714),
            ]
        )
        cards = self.task._cards(frame, 3)
        self.assertEqual(
            [(card.title, card.ready) for card in cards], [("本质之砂大批收购", True), ("遗落旧蜕大批收购", False)]
        )
        self.task._words.return_value[3] = ("1.2K/40", 0.414, 0.714)
        self.assertFalse(self.task._cards(frame, 3)[0].ready)
        self.task._words.return_value[3] = ("1,200/40", 0.414, 0.714)
        self.assertTrue(self.task._cards(frame, 3)[0].ready)
        self.task._open_item = Mock(side_effect=AssertionError("ordinary orders do not open recipes"))
        _, orders, errors = self.task._read_catalog(cards)
        self.assertFalse(orders)
        self.assertFalse(errors)

    def test_badges_identify_all_tiers_when_the_japanese_ocr_misses_or_splits_text(self):
        # Move the recorded second-row badge strip to the position of a fully visible row.
        frame = fixture_frame("tier_badges.png", 747, 307)
        words = []
        for x in (0.414, 0.570, 0.727, 0.885):
            words.extend([("５／３０", x, 0.463), ("納品", x + 0.022, 0.333), ("素材の", x - 0.017, 0.331)])
        self.task._words = Mock(return_value=words)
        cards = self.task._cards(frame, 0)
        self.assertEqual([c.tier for c in cards], ["intermediate", "normal", "advanced", "intermediate"])
        self.assertTrue(all(c.title == item_name("素材の納品") and c.total == 30 and not c.ready for c in cards))
        words.append(("上級", 0.565, 0.299))  # recognizer contradicts the ordinary badge
        self.assertEqual([c.column for c in self.task._cards(frame, 0)], [0, 2, 3])

    def test_busy_or_unreadable_queue_cannot_start_production(self):
        self.task._unit_ingredients = Mock(return_value=[])
        self.task.next_frame = Mock()
        self.task.click = Mock()
        self.task._queue = Mock(return_value=[QueueSlot(0.54, 0, 5)])
        with self.assertRaises(OrderReadError):
            self.task._start_batch(5, ())
        self.task.click.assert_not_called()
        self.task.executor.ocr_lib.return_value.ocr.return_value = [
            [("?", 0.1), ("空闲中", 1.0), ("空闲中", 1.0), ("空闲中", 1.0)]
        ]
        with self.assertRaises(OrderReadError):
            HomeOrderTask._queue(self.task, np.zeros((1080, 1920, 3), np.uint8))

    def test_an_unconfirmed_submission_is_never_clicked_twice(self):
        card = Mock(ready=True, x=0.4, button_y=0.6)
        self.task._locate = Mock(return_value=card)
        self.task._board_count = Mock(return_value=4)
        self.task.next_frame = Mock()
        self.task.click = Mock()
        self.task._wait_view = Mock(side_effect=OrderReadError("unchanged counter"))
        with self.assertRaises(OrderReadError):
            self.task._submit(card)
        self.task.click.assert_called_once_with(0.4, 0.6)

    def test_abbreviated_inventory_is_checked_before_spending(self):
        ingredient = Ingredient(0.675, 0.334, 2005, "2K")
        self.task._unit_ingredients = Mock(return_value=[ingredient])
        self.task._ingredients = Mock(return_value=[ingredient])
        self.task._quantity = Mock(return_value=1)
        self.task._queue = Mock(return_value=[])
        self.task.next_frame = Mock()
        self.task.click = Mock()
        self.task._detail = Mock(return_value=Detail("ore", 2004, ()))
        self.task._close_detail = Mock()
        with self.assertRaises(OrderReadError):
            self.task._start_batch(1, (("ore", 2005),))
        self.task.click.assert_called_once_with(ingredient.x, ingredient.y)

    def test_recipe_recovers_missing_slash_from_exact_stock_in_socket_order(self):
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        location = MaterialLocation(Mock(), (), None, Detail("硬木板", 0, ("工作室",)))
        self.task._open_item = Mock(return_value=location.detail)
        self.task._enter_building = Mock(return_value=frame)
        self.task._queue = Mock(return_value=[])
        self.task.next_frame = Mock(return_value=frame)
        self.task._quantity = Mock(return_value=1)
        self.task.click = Mock()
        self.task._close_detail = Mock()
        self.task._back_to_parent = Mock()
        self.task._board = Mock()
        # Replay the OCR box reported in #130, then the same digits in separate boxes.
        for words, owned, cost in (
            ([("678213", 1297.5 / 1920, 401.5 / 1080)], 678, 213),
            ([("１３", 0.688, 0.372), ("6,782", 0.665, 0.372)], 6782, 13),
            ([("03", 0.676, 0.372)], 0, 3),
            ([("1.2K", 0.665, 0.372), ("／", 0.676, 0.372), ("3", 0.688, 0.372)], 1234, 3),
        ):
            with self.subTest(words=words):
                catalog = WorkshopCatalog()
                self.task._words = Mock(return_value=[("3.4K/1", 0.703, 0.469), *words, ("99", 0.84, 0.49)])
                self.task._detail = Mock(side_effect=[Detail("木材", owned, ()), Detail("辅料", 3400, ())])
                self.task._read_recipe(catalog, location)
                self.assertEqual(catalog.recipes["硬木板"].ingredients, (("木材", cost), ("辅料", 1)))
                self.assertEqual(catalog.locations["木材"].slot, 0)
                self.assertEqual(catalog.locations["辅料"].slot, 1)

    def test_missing_slash_requires_exact_stock_and_a_positive_unambiguous_unit_cost(self):
        for digits in ("679213", "678", "6780", "67803", "6781000"):
            with self.subTest(digits=digits), self.assertRaises(OrderReadError):
                Ingredient(0.676, 0.334, None, merged=digits).unit_cost(678)
        self.assertEqual(Ingredient(0.676, 0.334, None, merged="678999").unit_cost(678), 999)

    def test_occupied_socket_cannot_borrow_digits_from_another_position(self):
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        self.task._words = Mock(return_value=[("3.4K/1", 0.703, 0.469), ("678213", 0.676, 0.480)])
        with self.assertRaisesRegex(OrderReadError, "Unreadable ingredient at 0.676, 0.334"):
            self.task._ingredients(frame)

    def test_capped_batch_checks_merged_totals_larger_than_three_digits(self):
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        single = [("2000213", 0.676, 0.373), ("3.4K/1", 0.703, 0.469)]
        batch = [("20001278", 0.676, 0.373), ("3.4K/6", 0.703, 0.469)]
        self.task._words = Mock(side_effect=[single, single, batch, batch])
        self.task._quantity = Mock(side_effect=[1, 6, 6, 6, 6])
        self.task._queue = Mock(side_effect=[[], [], [QueueSlot(0.54, 0, 6)]])
        self.task.next_frame = Mock(return_value=frame)
        self.task.loop = Mock(side_effect=[(frame, frame, frame), (frame,), (frame,)])
        self.task.sleep = Mock()
        self.task.click = Mock()
        self.task.send_key = Mock()
        self.task._detail = Mock(side_effect=[Detail("wood", 2000, ()), Detail("ore", 3400, ())])
        self.task._close_detail = Mock()
        self.assertEqual(self.task._start_batch(7, (("wood", 213), ("ore", 1))), 6)
        self.assertEqual(self.task.click.call_args.args, (0.820, 0.839))

    def test_matching_suffix_alone_cannot_authorize_production(self):
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        self.task.next_frame = Mock(return_value=frame)
        self.task._quantity = Mock(return_value=2)
        self.task._queue = Mock(return_value=[])
        self.task.loop = Mock(return_value=(frame,))
        self.task.send_key = Mock()
        self.task._detail = Mock(return_value=Detail("wood", 678, ()))
        self.task._close_detail = Mock()
        for unit, preview, final in (
            ("67813", "6786", "6786"),
            ("6783", "67816", "6786"),
            ("6783", "6786", "6796"),
        ):
            with self.subTest(unit=unit, preview=preview, final=final):
                parts = [[Ingredient(0.676, 0.334, None, merged=value)] for value in (unit, preview, final)]
                self.task._unit_ingredients = Mock(return_value=parts[0])
                self.task._ingredients = Mock(side_effect=parts[1:])
                self.task.click = Mock()
                with self.assertRaises(OrderReadError):
                    self.task._start_batch(2, (("wood", 3),))
                self.assertNotIn((0.820, 0.839), [call.args for call in self.task.click.call_args_list])

    def test_an_equal_cost_substitute_does_not_spend_the_wrong_material(self):
        wood = Ingredient(0.675, 0.334, 1, "3")
        self.task._unit_ingredients = Mock(return_value=[wood])
        self.task._ingredients = Mock(return_value=[wood])
        self.task._quantity = Mock(return_value=1)
        self.task._queue = Mock(return_value=[])
        self.task.next_frame = Mock()
        self.task.click = Mock()
        self.task._detail = Mock(return_value=Detail("別の木", 3, ()))
        self.task._close_detail = Mock()
        with self.assertRaisesRegex(OrderReadError, "ingredient changed"):
            self.task._start_batch(1, (("軟らかい木", 1),))
        self.task.click.assert_called_once_with(wood.x, wood.y)
        self.task._close_detail.assert_called_once()

    def test_an_unavailable_source_does_not_discard_a_working_building(self):
        for buildings in (("locked", "open"), ("open", "locked")):
            with self.subTest(buildings=buildings):
                catalog = WorkshopCatalog()
                location = MaterialLocation(Mock(), (), None, Detail("bell", 0, buildings))

                def read_recipe(_catalog, _location, route):
                    if route.hops[-1].building == "locked":
                        raise OrderReadError("Unavailable source")
                    return (("copper", 3),)

                self.task._inspect_workshop_recipe = Mock(side_effect=read_recipe)
                self.task._board = Mock()
                self.task._back_to_parent = Mock()
                self.task.log_warning = Mock()
                self.task._read_recipe(catalog, location)
                self.assertEqual(catalog.recipes["bell"], Recipe((("copper", 3),), ("open",)))

    def test_partial_collection_uses_change_in_denominator(self):
        self.task.next_frame = Mock()
        self.task.loop = Mock(return_value=[object(), object(), object()])
        self.task.sleep = Mock()
        self.task.click = Mock()
        row = QueueSlot(0.54, 10, 50)
        left = [QueueSlot(0.542, 0, 38)]
        self.task._queue = Mock(side_effect=[[QueueSlot(0.541, 11, 50)], [row], left, left])
        self.assertEqual(self.task._collect(row), (12, 38))
        self.task.click.assert_called_once()

    def test_partial_collection_waits_through_unknown_and_occupied_rows_without_counts(self):
        task = self.task
        task.next_frame = Mock()
        task.loop = Mock(return_value=[object()] * 4)
        task.sleep = Mock()
        task.click = Mock()
        before, after = QueueSlot(0.54, 10, 50), QueueSlot(0.54, 0, 38)
        task._queue_rows = Mock(
            side_effect=[
                {0: first, 1: SlotState.IDLE, 2: SlotState.IDLE, 3: SlotState.IDLE}
                for first in (before, SlotState.UNKNOWN, SlotState.OCCUPIED, after, after)
            ]
        )
        self.assertEqual(task._collect(before), (12, 38))
        task.click.assert_called_once()

    def test_resuming_proves_the_item_from_stock_and_accounts_for_remaining_units(self):
        catalog = WorkshopCatalog()
        route = Route(Mock(), (Hop("leather", "tannery", None),))
        self.task._queue = Mock(return_value=[QueueSlot(0.54, 12, 50)])
        self.task._collect = Mock(return_value=(13, 37))
        self.task.next_frame = Mock()
        self.task._workshop_stock = Mock(return_value=15)
        self.task.log_info = Mock()
        self.task._inspect_existing(catalog, route, 2, object())
        state = catalog.queues["tannery"]
        self.assertEqual((catalog.stock["leather"], state.item, state.slots[0].total), (15, "leather", 37))

    def test_excess_existing_production_keeps_running_after_an_order_has_its_goods(self):
        catalog = WorkshopCatalog()
        route = Route(Mock(), (Hop("leather", "tannery", None),))
        catalog.queues["tannery"] = ExistingQueue(route, [QueueSlot(0.54, 0, 50)], "leather")
        self.task.loop = Mock(return_value=range(3))
        self.task.next_frame = Mock()
        self.task._workshop_names = Mock(return_value=("tannery", "leather"))
        self.task._queue = Mock(return_value=[QueueSlot(0.54, 10, 50)])
        self.task._collect = Mock(return_value=(10, 40))
        self.task._start_batch = Mock()
        self.task.log_info = Mock()
        self.task._produce(catalog, {}, {"leather": 10})
        self.task._start_batch.assert_not_called()
        self.task._collect.assert_called_once()

    def test_registered_as_independent_one_time_task(self):
        self.assertIn(["src.tasks.onetime.home_order_task", "HomeOrderTask"], config["onetime_tasks"])


class JapaneseOrderScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ocr = ONNXPaddleOcr(
            logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True
        )

    def setUp(self):
        executor = Mock(config=config, locale="en_US", pause_start=None, text_fix={}, ocr_po_translation=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        executor.blocked_by_pause.return_value = False
        executor.ocr_lib.return_value = self.ocr
        self.task = HomeOrderTask(executor, Mock())
        self.task.lang = get_lang_accessor("en_US")

    def test_board_counter_and_four_insufficient_orders(self):
        frame = fixture_frame("ja_board.jpg", 615, 77)
        self.assertEqual(self.task._board_count(frame), 4)
        cards = self.task._cards(frame, 0)
        expected_titles = ["ユースベリーの調達"] * 2 + ["ムーンベリーの買取"] * 2
        self.assertEqual([c.title for c in cards], [item_name(title) for title in expected_titles])
        self.assertEqual([c.total for c in cards], [200, 200, 300, 300])
        self.assertTrue(all(c.tier == "normal" and not c.ready for c in cards))

    def test_detail_names_inventory_locked_buildings_and_final_sources(self):
        for filename, expected in (
            ("ja_ingot_detail.jpg", Detail(item_name("風銅インゴット"), 455, ("溶鉱炉",))),
            ("ja_hide_detail.jpg", Detail("ぼろぼろの獣の皮", 2829, ())),
            ("ja_berry_detail.jpg", Detail("ユースベリー", 176, ())),
        ):
            with self.subTest(filename=filename):
                frame = fixture_frame(filename, 365, 321)
                self.task.loop = Mock(return_value=(frame, frame))
                self.task.wait_ui_stable = Mock(return_value=True)
                self.task.next_frame = Mock(return_value=frame)
                self.task.sleep = Mock()
                self.task.scroll_relative = Mock()
                self.assertEqual(self.task._detail(), expected)

    def test_furnace_item_matches_popup_and_reads_both_costs_and_idle_queue(self):
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        popup = fixture_frame("ja_ingot_detail.jpg", 365, 321)
        self.assertEqual(self.task._workshop_names(frame), ("溶鉱炉", self.task._detail_name(popup)))
        self.assertEqual(self.task._workshop_stock(frame), 455)
        self.assertEqual(self.task._quantity(frame), 1)
        self.assertEqual(
            [(p.cost, p.displayed_stock) for p in self.task._ingredients(frame)], [(3, "10.1K"), (1, "3.4K")]
        )
        self.assertEqual(self.task._queue(frame), [])

    def test_order_queue_and_quantity_read_the_same_game_controls_as_production(self):
        cooking = cv2.imread(str(FIXTURES.parents[2] / "ok_templates/料理菜单.png"))
        assert cooking is not None
        idle = fixture_frame("ja_furnace.jpg", 60, 149)
        quantity = fixture_frame("../home/cooking_quantity_17.png", 1380, 784)
        for width in (1280, 1920, 2560, 3840):
            with self.subTest(width=width):
                size = width, width * 9 // 16
                self.task.executor.method.width, self.task.executor.method.height = size
                slots = self.task._queue(cv2.resize(cooking, size))
                self.assertEqual([(s.done, s.total) for s in slots], [(2, 14), (0, 6), (0, 19), (0, 19)])
                self.assertEqual(self.task._queue(cv2.resize(idle, size)), [])
                self.assertEqual(self.task._quantity(cv2.resize(quantity, size)), 17)

    def test_idle_labels_exclude_the_badge_on_lower_queue_rows(self):
        for filename in ("screenshot_20260920_131041.png", "screenshot_20261127_222930.png"):
            source = cv2.imread(str(FIXTURES.parents[2] / "ok_templates" / filename))
            assert source is not None
            for width in (1280, 1920, 2560, 3840):
                with self.subTest(filename=filename, width=width):
                    size = width, width * 9 // 16
                    self.task.executor.method.width, self.task.executor.method.height = size
                    self.assertEqual(self.task._queue(cv2.resize(source, size)), [])

    def test_order_requires_counts_even_when_another_row_is_idle(self):
        mill = fixture_frame("../home_mill/ja_mill.jpg", 176, 144)
        mill[565:602, 296:418] = 0
        banner = fixture_frame("../home_mill/ja_just_finished.jpg", 280, 535)
        rows = self.task._queue_rows(mill)
        self.assertIs(rows[0], SlotState.OCCUPIED)
        self.assertIs(rows[3], SlotState.IDLE)
        self.assertIs(self.task._queue_rows(banner)[0], SlotState.UNKNOWN)
        for frame in (mill, banner):
            with self.assertRaises(OrderReadError):
                self.task._queue(frame)

    def test_selectable_wood_opens_its_details_then_returns_without_changing_selection(self):
        selector = fixture_frame("ja_material_choice.jpg", 300, 246)
        wood = fixture_frame("ja_wood_detail.jpg", 365, 321)
        workshop = fixture_frame("ja_furnace.jpg", 60, 149)
        info = material_choice_info(selector)
        self.assertIsNotNone(info)
        self.assertAlmostEqual(info[0], 0.414, delta=0.003)
        self.assertAlmostEqual(info[1], 0.494, delta=0.003)
        self.task.loop = Mock(side_effect=[(selector,), (wood,), (wood,), (selector,), (workshop,)])
        self.task.wait_ui_stable = Mock(return_value=True)
        self.task.next_frame = Mock(return_value=wood)
        self.task.click = Mock()
        self.assertEqual(self.task._detail(), Detail(item_name("軟らかい木"), 25449, ()))
        self.task._close_detail()
        self.assertEqual([call.args for call in self.task.click.call_args_list], [info, (0.823, 0.326), (0.822, 0.264)])

    def test_batch_waits_for_the_japanese_quantity_field_and_both_updated_costs(self):
        single = fixture_frame("ja_furnace.jpg", 60, 149)
        double = single.copy()
        double[352:860, 1225:1715] = cv2.imread(str(FIXTURES / "ja_double_preview.jpg"))
        updating = double.copy()
        updating[365:555, 1230:1700] = single[365:555, 1230:1700]
        self.task.sleep = Mock()
        for requested, frames in ((2, (np.zeros_like(single), single, updating, double)), (3, (double, double))):
            with self.subTest(requested=requested):
                self.task.loop = Mock(return_value=frames)
                actual, parts = self.task._batch_preview(requested, (3, 1))
                self.assertEqual(actual, 2)
                self.assertEqual([p.cost for p in parts], [6, 2])


if __name__ == "__main__":
    unittest.main()
