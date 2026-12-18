import json
import unittest
from collections import Counter
from unittest.mock import ANY, Mock, patch

import cv2
import numpy as np

from src.config import config
from src.data.home_buildings import HOME_DIR, HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, ITEM_RECIPES, ORDER_DEMANDS, output_ids
from src.data.lang import get_lang_accessor
from src.home.buildings import BuildingNavigator
from src.home.inventory import COMPASS_NAMES, HomeInventory
from src.home.orders.board import BoardScan, OrderBoard
from src.home.planner import PARTICLES, Batch, Order, plan_orders
from src.home.production import BatchUnconfirmed, ProductionPanel
from src.home.reading import HomeReadError
from src.home.workshop import Running, Workshop
from src.image.home_inventory import TABS, active_tab, backpack_tab, grid
from src.image.home_items import reference_frame
from src.image.home_order_board import board_row
from src.image.home_recipes import (
    find_recipe_cards,
    ingredient_grade,
    matches_recipe_detail,
    material_choice_info,
    material_slot_selected,
    product_grade,
)
from src.tasks.onetime.home_order_task import HomeOrderTask
from tests.test_home_fixtures import fixture_frame, screen_executor


class OrderPlanningTests(unittest.TestCase):
    def test_catalog_covers_every_manufacturable_order_and_all_backpack_tabs(self):
        data = json.loads((HOME_DIR / "orders/orders.json").read_text(encoding="utf-8"))
        full = json.loads((HOME_DIR / "recipes/recipes.json").read_text(encoding="utf-8"))
        self.assertEqual((data["server"], data["version"]), (full["server"], full["version"]))
        self.assertTrue(any(tier == 1 and len(needs) == 2 for tier, needs in data["orders"].values()))
        self.assertEqual({backpack_tab(i) for i in BACKPACK_ITEMS}, set(TABS))
        self.assertTrue(all(v.icon.is_file() for v in BACKPACK_ITEMS.values()))
        for tier, needs in data["orders"].values():
            for item, count in needs:
                self.assertIn(item, BACKPACK_ITEMS)
                if tier > 1:
                    self.assertIn(item, ORDER_DEMANDS[tier, count])
                    self.assertIn(item, ITEM_RECIPES)
        for item, recipe in ITEM_RECIPES.items():
            self.assertIn(item, BACKPACK_ITEMS)
            self.assertTrue(recipe.buildings)
            self.assertGreater(recipe.seconds, 0)
            self.assertIn(item, {p.item.item_id for p in recipe.products})
            for slot in recipe.ingredients:
                if len(slot.options) > 1 and slot.options[0].item.item_type == 3:
                    self.assertTrue(slot.affects_quality or slot.material_group in (5, 6, 18))
                for opt in slot.options:
                    if opt.item.item_type == 3:
                        self.assertIn(opt.item.item_id, BACKPACK_ITEMS)
                    else:
                        self.assertEqual(opt.item.item_type, 10)
                        self.assertEqual(opt.count, 1)
        identities = Counter((v.tab, v.grade, v.rarity, v.icon) for v in BACKPACK_ITEMS.values())
        self.assertEqual(
            {i for i, v in BACKPACK_ITEMS.items() if identities[v.tab, v.grade, v.rarity, v.icon] > 1},
            set(COMPASS_NAMES),
        )

    def test_reserve_shared_intermediate_and_existing_finished_items_once(self):
        orders = [Order(1200007, 35), Order(313002, 73)]
        stock = {1200007: 2, 313002: 5, 302002: 501}
        accepted, jobs = plan_orders(orders, stock)
        self.assertEqual(accepted, orders)
        self.assertEqual({j.item: j.quantity for j in jobs.jobs}, {313002: 167, 1200007: 33})
        self.assertEqual(stock[313002], 5)

    def test_rollback_whole_orders_and_prefer_more_fulfillable_cards(self):
        large = Order(1200015, 29)
        smaller = [Order(1200001, 20), Order(1200015, 9)]
        accepted, jobs = plan_orders([large, *smaller], {350000: 145, 313001: 145})
        self.assertEqual(accepted, smaller)
        self.assertEqual(len(jobs.jobs), 2)
        self.assertEqual(plan_orders([large, *smaller], {350000: 145, 313001: 45})[0], smaller)
        self.assertEqual(plan_orders([large], {1200015: 29})[1].jobs, [])

    def test_wood_selection_reserves_mandatory_costs_before_alternative_slots(self):
        orders = [Order(350006, 4), Order(350000, 1), Order(350001, 1)]
        for sequence in [orders, orders[::-1]]:
            accepted, jobs = plan_orders(sequence, {300000: 4, 300001: 6})
            self.assertEqual(accepted, sequence)
            self.assertEqual(
                [(j.inputs, j.quantity) for j in jobs.jobs if j.item == 350006],
                [(((300000, 1),), 1), (((300001, 1),), 3)],
            )
        self.assertEqual(len(plan_orders(orders, {300000: 4, 300001: 5})[0]), 2)

    def test_kiln_requires_explicit_opt_in_and_all_resources(self):
        order = [Order(313002, 1)]
        self.assertFalse(plan_orders(order, {302001: 15, 302011: 3})[0])
        self.assertFalse(plan_orders(order, {302001: 15, 302011: 2}, kiln=True)[0])
        accepted, jobs = plan_orders(order, {302001: 15, 302011: 3}, kiln=True)
        self.assertEqual(accepted, order)
        self.assertEqual(jobs.jobs[0], Batch(302002, 3, ((302001, 5), (302011, 1))))
        self.assertEqual(jobs.jobs[0].seconds, ITEM_RECIPES[302002].seconds * 3)
        self.assertFalse(plan_orders(order, {302001: 15, 302011: 3}, kiln=True, buildings={HomeBuilding.TANNERY})[0])

    def test_three_ore_steps_share_currencies_without_circular_conversions(self):
        orders = [Order(353005, 1)]
        stock = {303000: 81, 350006: 1, PARTICLES: 39}
        self.assertFalse(plan_orders(orders, stock)[0])
        accepted, jobs = plan_orders(orders, stock, kiln=True)
        self.assertEqual(accepted, orders)
        self.assertEqual({j.item: j.quantity for j in jobs.jobs}, {303001: 27, 303004: 9, 303007: 3, 353005: 1})
        self.assertFalse(plan_orders(orders, {**stock, PARTICLES: 38}, kiln=True)[0])

    def test_material_and_production_counts_never_include_preexisting_queue(self):
        orders = [Order(351000, 70), Order(351000, 90)]
        self.assertEqual(plan_orders(orders, {351000: 120, 301000: 120})[1].jobs, [Batch(351000, 40, ((301000, 3),))])
        self.assertEqual(plan_orders(orders, {301000: 210})[0], [orders[0]])


class BoardAndInventoryTests(unittest.TestCase):
    def test_ingredient_rows_and_chance_are_independent_of_the_output_stars(self):
        task = HomeOrderTask(screen_executor(), Mock())
        task.lang = get_lang_accessor("zh_CN")
        panel = ProductionPanel(BuildingNavigator(task), HomeBuilding.COOKING_POT)
        for name, grades, product, exact in (
            ("stew5345", "5345", 4, True),
            ("stew2453", "2453", 3, False),
            ("stew3524", "3524", 3, False),
            ("stew4232", "4232", 2, False),
            ("stew5111", "5111", 1, False),
            ("stew1111", "1111", 1, True),
            ("granary5554", "5554", 4, False),
        ):
            frame = fixture_frame(name + ".png", 1250, 350)
            with self.subTest(name=name):
                self.assertEqual(panel.no_upgrade_chance(frame), exact)
            for height in (720, 900, 1080, 1440, 2160):
                with self.subTest(name=name, height=height):
                    scaled = cv2.resize(
                        frame,
                        (height * 16 // 9, height),
                        interpolation=cv2.INTER_AREA if height < 1080 else cv2.INTER_LINEAR,
                    )
                    self.assertEqual([ingredient_grade(scaled, i) for i in range(4)], list(map(int, grades)))
                    self.assertEqual(product_grade(scaled), product)

    def test_backpack_retries_missed_click_only_on_a_fresh_menu_frame(self):
        task = Mock()
        menu = object()
        inventory = fixture_frame("inventory.jpg", 167, 160)
        task.loop.return_value = [menu, menu, None, menu, inventory]
        task._ui_page_appear_in_frame.side_effect = lambda page, frame: frame is menu
        task.active_time.side_effect = [0, 0.25, 0.5, 1.2, 1.45]
        self.assertEqual(HomeInventory(task)._open(), 33)
        self.assertEqual([c.args for c in task.click.call_args_list], [(0.598, 0.902)] * 2)

    def test_backpack_does_not_click_through_an_unknown_page_or_report_zero_stock(self):
        task = Mock()
        task.loop.return_value = [object(), None, object(), object()]
        task._ui_page_appear_in_frame.side_effect = [True, False, False]
        task.active_time.return_value = 10
        with (
            patch("src.home.inventory.reference_frame"),
            patch("src.home.inventory.active_tab", return_value=None),
            self.assertRaises(HomeReadError),
        ):
            HomeInventory(task).scan([300000])
        task.click.assert_called_once()
        task.send_key.assert_not_called()

    def test_backpack_repeated_animation_frame_is_not_a_settled_grid(self):
        final = fixture_frame("inventory.jpg", 167, 160)
        sliding = final.copy()
        sliding[241:912] = final[235:906]
        task = Mock()
        task.loop.return_value = [sliding, sliding, final, final, final]
        task.active_time.side_effect = [0, 0.04, 0.10, 0.20, 0.30]
        image = HomeInventory(task)._tab_frame(33)
        self.assertEqual(cv2.norm(image, final), 0)
        self.assertEqual(task.active_time.call_count, 5)
        task.click.assert_not_called()

    def test_backpack_retries_a_dropped_tab_click_from_the_previous_category(self):
        frame = fixture_frame("inventory.jpg", 167, 160)
        task = Mock()
        task.loop.return_value = [frame] * 6
        task.active_time.side_effect = [0, 0.3, 0.8, 1, 1.3, 1.5]
        with patch("src.home.inventory.active_tab", side_effect=[31, 31, None, 31, 33, 33]):
            HomeInventory(task)._tab_frame(33, select=True)
        self.assertEqual([c.args for c in task.click.call_args_list], [(879 / 1920, 190 / 1080)] * 2)

    def test_food_preview_grades_across_gold_and_blue_backgrounds(self):
        for grade in range(1, 6):
            frame = fixture_frame(f"food_grade_{grade}.png", 1492, 348)
            for height in (720, 900, 1080, 1440, 2160):
                with self.subTest(grade=grade, height=height):
                    scaled = cv2.resize(frame, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
                    self.assertEqual(product_grade(scaled), grade)

    def test_incomplete_star_row_is_not_a_lower_grade(self):
        frame = fixture_frame("food_grade_3.png", 1492, 348)
        for left in (1538, 1558):
            with self.subTest(left=left):
                partial = frame.copy()
                partial[356:394, left : left + 19] = 0
                self.assertEqual(product_grade(partial), 0)
        plain = cv2.imread("ok_templates/home_recipes_cooking_shop_all_recipes_4_retake.png")
        self.assertEqual(product_grade(plain), 0)

    def test_card_colors_without_language_or_title_matching(self):
        frame = fixture_frame("tier_badges.png", 747, 307)
        self.assertEqual([c.tier for c in board_row(frame)], [2, 1, 3, 2])
        ready = board_row(fixture_frame("ready_cards.jpg", 625, 430))
        self.assertEqual([(c.tier, c.ready) for c in ready], [(1, True), (1, True)])

    def test_visual_scanner_handles_scaled_frames_grade_rarity_and_bottom(self):
        for height in (720, 900, 1080, 1440):
            with self.subTest(height=height):

                def read(name, tab):
                    raw = fixture_frame(name + ".jpg", 167, 160)
                    f = reference_frame(cv2.resize(raw, (height * 16 // 9, height), interpolation=cv2.INTER_AREA))
                    self.assertEqual(active_tab(f), tab)
                    cells, more = grid(f, tab)
                    return [c.items[0] for c in cells], more

                ids, more = read("inventory", 33)
                self.assertEqual(more, 19)
                self.assertEqual(len(ids), 45)
                self.assertEqual(ids[:5], [300001, 300000, 317001, 301001, 301000])
                self.assertEqual(ids[19:24], list(range(400101, 400106)))
                ids, more = read("materials_end", 33)
                self.assertFalse(more)
                self.assertEqual(len(ids), 33)
                self.assertEqual(ids[3], 313011)  # The clamped first row has no selection outline.
                self.assertEqual(ids[16:22], [351001, 353002, 353016, 350000, 350006, 351000])
                ids, more = read("ingredients", 203)
                self.assertFalse(more)
                self.assertEqual(len(ids), 21)
                self.assertIn(307005, ids)
                self.assertIn(307014, ids)

    def test_small_icon_offset_does_not_drop_materials(self):
        # A two-pixel gap between the detected row and the artwork used to
        # drop four real stacks while leaving their neighbours readable.
        frame = fixture_frame("materials_end.jpg", 167, 160)
        baseline, _ = grid(frame, 33)
        self.assertEqual(len(baseline), 33)
        with patch("src.image.home_inventory._rows", return_value=sorted({c.y - 2 for c in baseline})):
            shifted, _ = grid(frame, 33)
        self.assertEqual([c.items for c in shifted], [c.items for c in baseline])

    def test_kiln_recipe_card_and_detail_use_backpack_art_without_new_menu_entries(self):
        f = fixture_frame("kiln.jpg", 445, 166)
        mirror = ITEM_RECIPES[303004]
        kiln = HomeBuilding.ELEMENTAL_KILN
        self.assertTrue(find_recipe_cards(f, mirror, kiln))
        self.assertTrue(matches_recipe_detail(f, mirror, kiln))
        self.assertFalse(matches_recipe_detail(f, ITEM_RECIPES[303007], kiln))

    def test_gold_potato_art_is_not_a_selection_border(self):
        picker = fixture_frame("potato_picker.png", 595, 350)
        for h in (720, 900, 1080, 1440, 2160):
            frame = reference_frame(cv2.resize(picker, (h * 16 // 9, h)))
            self.assertEqual(
                [material_slot_selected(frame, x) for x in (657, 805, 953, 1101, 1249)],
                [True, False, False, False, False],
            )

    def test_wood_picker_uses_the_intended_item(self):
        frame = fixture_frame("wood.jpg", 300, 246)
        self.assertIsNotNone(material_choice_info(frame))
        worker = Mock()
        worker._wood_matches.return_value = False
        worker._picker.return_value = frame
        for wood, x in [(300000, 879), (300001, 1027)]:
            batch = Batch(350006, 3, ((wood, 1),))
            Workshop._choose_wood(worker, None, batch)
            worker._select.assert_called_with(x, batch.recipe, BACKPACK_ITEMS[wood].icon)

    def test_two_card_ordinary_toggle_and_submission_count(self):
        task = Mock()
        frame = fixture_frame("ready_cards.jpg", 625, 430)
        task.next_frame.return_value = frame
        board = OrderBoard(task)
        board._row = Mock(return_value=(frame, board_row(frame)))
        board._read_count = Mock(return_value=2)
        task.loop.return_value = [frame, frame]
        task.active_time.return_value = 0
        board._count = Mock(side_effect=[2, 1, 1, 0])
        self.assertEqual(board.scan(), BoardScan([], 0))
        task.click.assert_not_called()
        self.assertEqual(board.scan(ordinary=True), BoardScan([], 2))
        self.assertEqual(task.click.call_count, 2)

    def test_unconfirmed_submission_never_clicks_twice(self):
        task = Mock()
        frame = fixture_frame("ready_cards.jpg", 625, 430)
        task.next_frame.return_value = frame
        board = OrderBoard(task)
        board._row = Mock(return_value=(frame, board_row(frame)))
        board._read_count = Mock(return_value=2)
        task.loop.return_value = [frame, frame]
        task.active_time.return_value = 0
        board._count = Mock(side_effect=[2, None])
        report = Mock()
        with self.assertRaises(HomeReadError):
            board.scan(ordinary=True, on_submit=report)
        task.click.assert_called_once()
        report.assert_not_called()

    def test_one_row_per_scroll_and_no_production_for_ordinary(self):
        task = Mock()
        board = OrderBoard(task)
        first = fixture_frame("mixed_board.jpg", 618, 79)
        second = fixture_frame("second_row.jpg", 618, 79)
        # The second visit refreshes held quantities after the successful submission.
        rows = [(f, board_row(f)) for f in (first, second)]
        board._row = Mock(
            side_effect=[*rows, rows[0], (second, [c for c in board_row(second) if c.tier != 2 or not c.ready])]
        )
        board._read_count = Mock(side_effect=[8, 7])
        task.loop.return_value = [second, second]
        task.active_time.return_value = 0
        board._count = Mock(side_effect=[8, 7])
        task.next_frame.return_value = second
        quantities = [["0/35", "3/21", "4/28"], ["0/73", "3/60"]]
        with patch("src.home.orders.board.recognize", side_effect=quantities * 2) as read:
            scan = board.scan()
        self.assertEqual([o.item for o in scan.orders], [1200007, 1200016, 1200025, 313002, 1200019])
        self.assertEqual(scan.counts, {1200007: 0, 1200016: 3, 1200025: 4, 313002: 0, 1200019: 3})
        self.assertEqual(read.call_count, 4)
        self.assertEqual(board._row.call_count, 4)
        self.assertEqual(task.click.call_count, 1)
        self.assertEqual(scan.submitted, 1)

    def test_delivery_pass_stops_when_the_planned_count_is_reached(self):
        task = Mock()
        board = OrderBoard(task)
        image = fixture_frame("second_row.jpg", 618, 79)
        task.next_frame.return_value = image
        board._row = Mock(return_value=(image, board_row(image)))
        board._read_count = Mock(return_value=8)
        task.loop.return_value = [image, image]
        task.active_time.return_value = 0
        board._count = Mock(side_effect=[8, 7])
        confirmed = []
        with patch("src.home.orders.board.recognize", return_value=["280/280"]):
            scan = board.scan(planned=[Order(351000, 280)], on_delivery=confirmed.append)
        self.assertEqual(scan.submitted, 1)
        self.assertEqual(confirmed, [Order(351000, 280)])
        task.scroll_relative.assert_not_called()

    def test_delivery_does_not_spend_an_unrelated_or_unreadable_ready_card(self):
        image = fixture_frame("second_row.jpg", 618, 79)
        for order, text in (
            (Order(351000, 281), "280/280"),
            (Order(351000, 280), "?"),
            (Order(351000, 280), "0/280"),
            (Order(313002, 280), "280/280"),
        ):
            task = Mock()
            task.next_frame.return_value = image
            board = OrderBoard(task)
            board._row = Mock(return_value=(image, board_row(image)))
            board._read_count = Mock(return_value=4)
            task.loop.return_value = [image]
            task.active_time.return_value = 0
            board._count = Mock(return_value=4)
            confirmed = []
            with patch("src.home.orders.board.recognize", return_value=[text]):
                scan = board.scan(planned=[order], on_delivery=confirmed.append)
            self.assertFalse(scan.submitted)
            self.assertFalse(confirmed)
            task.click.assert_not_called()

    def test_delivery_requires_the_count_to_drop_before_acknowledgement(self):
        task = Mock()
        image = fixture_frame("second_row.jpg", 618, 79)
        task.next_frame.return_value = image
        board = OrderBoard(task)
        board._row = Mock(return_value=(image, board_row(image)))
        board._read_count = Mock(return_value=4)
        task.loop.return_value = [image, image]
        task.active_time.return_value = 0
        board._count = Mock(side_effect=[4, None])
        confirmed = []
        with patch("src.home.orders.board.recognize", return_value=["280/280"]), self.assertRaises(HomeReadError):
            board.scan(planned=[Order(351000, 280)], on_delivery=confirmed.append)
        task.click.assert_called_once()
        self.assertFalse(confirmed)

    def test_row_retries_wheel_before_returning_a_settled_new_row(self):
        task = Mock()
        first = fixture_frame("mixed_board.jpg", 618, 79)
        second = fixture_frame("second_row.jpg", 618, 79)
        task.loop.return_value = [first, None, first, first, second, second]
        _, row = OrderBoard(task)._row(1, 4, board_row(first)[0].y)
        self.assertEqual(row, board_row(second))
        self.assertEqual(task.scroll_relative.call_count, 3)

    def test_same_order_retries_until_the_count_drops_but_never_clicks_a_replacement(self):
        frame = fixture_frame("ready_cards.jpg", 625, 430)
        card = board_row(frame)[0]
        changed = frame.copy()
        x, y = card.x, card.y + 141
        changed[y - 24 : y + 24, x - 24 : x + 24] = 255 - changed[y - 24 : y + 24, x - 24 : x + 24]
        for second, expected in [(frame, 3), (changed, 1)]:
            task = Mock()
            task.loop.return_value = [frame, second, frame, frame]
            task.active_time.side_effect = range(10)
            board = OrderBoard(task)
            board._count = Mock(side_effect=[2, 2, 2, 1])
            self.assertEqual(board._submit(card, 2, None), (True, None, []))
            self.assertEqual(task.click.call_count, expected)

    def test_a_stuck_wheel_cannot_duplicate_four_orders(self):
        task = Mock()
        image = fixture_frame("mixed_board.jpg", 618, 79)
        task.loop.return_value = [image, image]
        with self.assertRaises(HomeReadError):
            OrderBoard(task)._row(1, 4, board_row(image)[0].y)

    def test_unknown_icon_or_unlisted_quantity_is_not_a_recipe(self):
        frame = fixture_frame("mixed_board.jpg", 618, 79)
        board = OrderBoard(Mock())
        with (
            patch("src.home.orders.board.recognize", return_value=["0/36", "3/21", "4/28"]),
            self.assertRaises(HomeReadError),
        ):
            list(board._orders(frame, board_row(frame)))


class ScheduleTests(unittest.TestCase):
    def test_dropped_ingredient_click_retries_only_on_the_open_picker(self):
        picker = fixture_frame("ja_material_choice.jpg", 300, 246)
        task = Mock()
        panel = ProductionPanel(BuildingNavigator(task), HomeBuilding.COOKING_SHOP)
        task.active_time.side_effect = [0, 0.6, 1.5]
        task.loop.side_effect = [[picker, picker, picker, picker, picker]]
        panel.on_recipe = Mock(return_value=True)
        with (
            patch("src.home.production.material_choice_info", side_effect=[None, True, True, True, None]),
            patch("src.home.production.material_slot_selected", side_effect=[False, False, True]),
        ):
            Workshop(panel)._select(805, ITEM_RECIPES[9004202])
        self.assertEqual([c.args for c in task.click.call_args_list], [(805 / 1920, 420 / 1080)] * 2 + [(0.729, 0.694)])

    def test_stew_starts_only_after_two_matching_one_star_previews(self):
        task = Mock()
        panel = ProductionPanel(BuildingNavigator(task), HomeBuilding.COOKING_SHOP)
        one = fixture_frame("stew1111.png", 1250, 350)
        three = fixture_frame("food_grade_3.png", 1492, 348)
        panel.read_queue = Mock(return_value=(one, 4))
        panel.open_recipe = Mock(return_value=one)
        panel.refresh_quality = Mock(return_value=one)
        panel.on_recipe = Mock(return_value=True)
        panel.no_upgrade_chance = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel.on_building = Mock(return_value=True)
        panel.count_idle_slots = Mock(side_effect=[4, 3, 3])
        panel.slot_quantity = Mock(return_value=1)
        task.active_time.return_value = 0
        panel._quantity = Mock(return_value=1)
        task.loop.side_effect = [[one, three, one], [one, one], [one, one]]
        job = Batch(9001401, 1, ((1400501, 2), (1400401, 4), (1400301, 2), (400601, 2)))
        reserve = Mock()
        worker = Workshop(panel)
        with self.assertRaises(HomeReadError):
            worker.enqueue(job, before_start=reserve)
        reserve.assert_not_called()
        task.click.assert_not_called()
        task.click.reset_mock()
        running = worker.enqueue(job, before_start=reserve)
        assert running is not None
        self.assertEqual(running.batch, job)
        reserve.assert_called_once_with(1)
        self.assertEqual([c.args for c in task.click.call_args_list], [(0.820, 0.839)])

    def test_fixed_batch_checks_every_slot_and_zero_chance_even_when_product_matches(self):
        frame = fixture_frame("stew1111.png", 1250, 350)
        changed = fixture_frame("stew5111.png", 1250, 350)
        panel = Mock()
        panel.read_queue.return_value = frame, 4
        panel.refresh_quality.return_value = frame
        job = Batch(9001401, 1, ((1400501, 2), (1400401, 4), (1400301, 2), (400601, 2)))
        Workshop(panel).enqueue(job)
        verify = panel.start_batch.call_args.kwargs["selection_ok"]
        panel.no_upgrade_chance.return_value = True
        self.assertFalse(verify(changed))
        self.assertTrue(verify(frame))
        panel.no_upgrade_chance.return_value = False
        self.assertFalse(verify(frame))

    def test_game_priority_resets_stale_manual_selection_and_accepts_promotion(self):
        frame = fixture_frame("stew5111.png", 1250, 350)
        panel = Mock()
        panel.read_queue.return_value = frame, 4
        high = next(k for k, v in FOOD_PRIORITIES.items() if v == "high" and 9001401 in output_ids(k))
        job = Batch(high, 1, ((1400505, 2), (1400401, 4), (1400301, 2), (400601, 2)))
        worker = Workshop(panel)
        with patch.object(worker, "_picker") as pick:
            worker.enqueue(job)
        pick.assert_not_called()
        panel.refresh_quality.assert_called_once_with(job.recipe, "high", force=True)
        verify = panel.start_batch.call_args.kwargs["selection_ok"]
        panel._quality_control.return_value = "high", 0, 0
        self.assertTrue(verify(frame))
        panel.no_upgrade_chance.assert_not_called()
        panel._quality_control.return_value = "low", 0, 0
        self.assertFalse(verify(frame))

    def test_full_queue_is_skipped_without_opening_recipes(self):
        panel = Mock()
        panel.read_queue.return_value = (None, 0)
        self.assertIsNone(Workshop(panel).enqueue(Batch(351000, 70, ((301000, 3),))))
        panel.open_recipe.assert_not_called()
        panel.start_batch.assert_not_called()
        panel.task.click.assert_not_called()

    def test_partial_batch_is_never_counted_as_full_output(self):
        panel = Mock()
        panel.task.loop.return_value = [object()]
        panel.slot_progress.return_value = ("2", 8)
        panel.task.active_time.return_value = 3
        job = Running(Batch(350006, 8, ((300000, 1),)), 0, 0.0)
        self.assertEqual(Workshop(panel).remaining(job), 6)
        panel.task.click.assert_not_called()

    def test_order_start_does_not_repeat_during_the_confirmation_interval(self):
        task = Mock()
        task.loop.return_value = range(4)
        task.active_time.return_value = 0
        job = Batch(351000, 3, ((301000, 3),))
        panel = ProductionPanel(BuildingNavigator(task), HomeBuilding.FURNACE)
        panel.read_queue = Mock(side_effect=[(object(), 3), HomeReadError("missing acknowledgement")])
        panel.open_recipe = Mock()
        panel._quantity_preview = Mock(return_value=(object(), 3))
        panel.on_building = Mock(return_value=True)
        panel.count_idle_slots = Mock(return_value=3)
        with self.assertRaises(BatchUnconfirmed):
            Workshop(panel).enqueue(job)
        self.assertEqual([c.args for c in task.click.call_args_list], [(0.820, 0.839)])

    def test_order_records_actual_batch_and_active_clock_after_slot_confirmation(self):
        task = Mock()
        task.active_time.side_effect = [0, 0, 0.1, 0.2, 81.5]
        task.loop.side_effect = [
            [object(), object()],  # empty slots before selection
            [object()] * 3,  # game visibly changes 1 to the capped quantity 3
            [object(), object()],  # new slot appeared
        ]
        panel = ProductionPanel(BuildingNavigator(task), HomeBuilding.FURNACE)
        panel.on_building = Mock(return_value=True)
        panel.open_recipe = Mock()
        panel.on_recipe = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel._quantity = Mock(side_effect=[1, 3, 3])
        panel.count_idle_slots = Mock(side_effect=[3, 3, 3, 2, 2])
        panel.slot_quantity = Mock(return_value=3)
        job = Batch(351000, 5, ((301000, 3),))
        result = Workshop(panel).enqueue(job)
        self.assertEqual(result, Running(Batch(351000, 3, job.inputs), 1, 81.5))
        panel.slot_quantity.assert_called_once_with(ANY, 1)
        self.assertEqual([c.args[0] for c in task.send_key.call_args_list], ["5", "enter"])

    def test_order_rechecks_empty_slot_count_before_start(self):
        task = Mock()
        panel = ProductionPanel(BuildingNavigator(task), HomeBuilding.FURNACE)
        panel.read_queue = Mock(return_value=(object(), 3))
        panel.open_recipe = Mock()
        panel._quantity_preview = Mock(return_value=(object(), 3))
        panel.on_building = Mock(return_value=True)
        task.loop.return_value = []
        panel.count_idle_slots = Mock(return_value=2)
        with self.assertRaisesRegex(HomeReadError, "queue changed"):
            Workshop(panel).enqueue(Batch(351000, 3, ((301000, 3),)))
        task.click.assert_not_called()

    def test_no_double_count_on_overlapping_backpack_pages(self):
        f = fixture_frame("inventory.jpg", 167, 160)
        other = f.copy()
        other[650:850] = 0
        task = Mock()
        task.loop.return_value = range(2)
        bag = HomeInventory(task)
        bag._tab_frame = Mock(return_value=other)
        stock = Counter()
        with patch("src.home.inventory.recognize", side_effect=[["121969"], []]):
            bag._read_tab(33, f, {300000, 351000}, stock)
        self.assertEqual(stock, {300000: 121969})
        task.scroll_relative.assert_called_once()

    def test_registered_as_independent_one_time_task(self):
        self.assertIn(["src.tasks.onetime.home_order_task", "HomeOrderTask"], config["onetime_tasks"])


class JapaneseOrderScreenTests(unittest.TestCase):
    def setUp(self):
        self.task = HomeOrderTask(screen_executor(), Mock())
        self.task.lang = get_lang_accessor("en_US")

    def test_board_counter_and_four_insufficient_orders(self):
        frame = fixture_frame("ja_board.jpg", 615, 77)
        self.assertEqual(OrderBoard(self.task)._count(frame), 4)
        self.assertEqual([(c.tier, c.ready) for c in board_row(frame)], [(1, False)] * 4)

    def test_material_picker_confirms_only_the_highlighted_slot(self):
        picker = fixture_frame("ja_material_choice.jpg", 300, 246)
        worker = Workshop(ProductionPanel(BuildingNavigator(self.task), HomeBuilding.FURNACE))
        self.task.click = Mock()
        self.task.sleep = Mock()
        worker.panel.on_recipe = Mock(return_value=True)
        recipe = ITEM_RECIPES[350006]
        for size in ((1920, 1080), (1280, 720)):
            with self.subTest(size=size):
                frame = cv2.resize(picker, size)
                self.task.loop = Mock(return_value=[frame])
                self.task.click.reset_mock()
                # The first slot stays highlighted even after clicking the second one.
                with self.assertRaises(HomeReadError):
                    worker._select(1027, recipe)
                self.task.click.assert_called_once_with(1027 / 1920, 420 / 1080, after_sleep=0.35)
                self.task.loop = Mock(return_value=[frame, np.zeros_like(frame)])
                worker._select(879, recipe)
                self.task.click.assert_called_with(0.729, 0.694, after_sleep=0.4)

    def test_two_material_ordinary_order_is_not_sent_to_text_recognition(self):
        frame = fixture_frame("mixed_board.jpg", 618, 79)
        board = OrderBoard(self.task)
        self.assertEqual(board._count(frame), 9)
        self.assertEqual(
            list(board._orders(frame, board_row(frame))),
            [Order(1200007, 35), Order(1200016, 21), Order(1200025, 28)],
        )

    def test_real_inventory_quantity_ocr_and_default_switches(self):
        self.assertEqual(self.task.default_config, {"提交普通订单": False, "使用元素石炉转换": False})
        bag = HomeInventory(self.task)
        frame = fixture_frame("inventory.jpg", 167, 160)
        self.task.loop = Mock(return_value=[None])
        stock = Counter()
        bag._read_tab(33, frame, {300000, 300001, 303004}, stock)
        self.assertEqual(stock, {300000: 121969, 300001: 20489, 303004: 10392})
