"""Production-page stock reads with game fixtures and no connected device."""

import unittest
from itertools import count
from unittest.mock import Mock, call, patch

import cv2
import numpy as np

from src.data.home_buildings import HomeBuilding
from src.data.home_orders import ITEM_RECIPES
from src.home.materials import _exact, read_recipe_counts
from src.home.production import PICKER_CLOSE_POS, ProductionPanel, RecipeNotFoundError
from src.home.reading import HomeReadError
from src.home.workshop import MATERIAL_CENTERS
from src.image.home_materials import matches_material_detail, material_detail_open
from tests.test_home_fixtures import fixture_frame, screen_executor

WOOD, BOARD = 300000, 350000
INGOT, MIRROR_INGOT = 353000, 353002
SOCKET = call(MATERIAL_CENTERS[0][0] / 1920, MATERIAL_CENTERS[0][1] / 1080)
CLOSE = call(0.823, 0.326)


class MaterialCountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.boards = cv2.imread("ok_templates/home_recipes_workshop_merchandise_0.png")
        cls.ornament = cv2.imread("ok_templates/home_workshop_goods_bottom.png")
        cls.popup = fixture_frame("ja_wood_detail.jpg", 365, 321)
        cls.unknown = np.zeros_like(cls.boards)

    def setUp(self):
        self.task = Mock(executor=screen_executor())
        self.task.active_time.side_effect = count(step=0.25)
        self.nav = Mock(task=self.task)
        self.panel = ProductionPanel(self.nav, HomeBuilding.WORKSHOP)

    def test_exact_requires_unsuffixed_well_grouped_digits(self):
        for label in ("3.7K", "1万", "6萬", "10,00", "0.5", "12/3", "", "-3", "00"):
            self.assertIsNone(_exact(label))
        self.assertEqual(_exact("0"), 0)
        self.assertEqual(_exact("1,265,003"), 1265003)

    def test_read_two_materials_and_zero_product_from_live_recipe_without_clicks(self):
        assert self.ornament is not None
        for h in (720, 1080, 2160):
            with self.subTest(height=h):
                frame = cv2.resize(self.ornament, (h * 16 // 9, h), interpolation=cv2.INTER_AREA)
                self.task.loop.side_effect = [(None, frame), (frame,)]
                counts = read_recipe_counts(self.panel, ITEM_RECIPES[1200021], {1200021, 351001, 353005, WOOD})
                self.assertEqual(counts, {1200021: 0, 351001: 4015, 353005: 1940})
        self.task.click.assert_not_called()

    def test_product_only_does_not_open_abbreviated_ingredient_or_change_quantity(self):
        self.task.loop.side_effect = [(self.boards,), (self.boards,)]
        result = read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {BOARD})
        self.assertEqual(result, {BOARD: 2513})
        self.task.click.assert_not_called()

    def test_other_building_unknown_stacks_and_alternative_ingredients_need_no_ui(self):
        self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], set()), {})
        self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {301000}), {})
        self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[INGOT], {INGOT}), {})
        furnace = ProductionPanel(Mock(task=self.task), HomeBuilding.FURNACE)
        self.assertEqual(read_recipe_counts(furnace, ITEM_RECIPES[350006], {300000, 300001}), {})
        self.task.loop.assert_not_called()

    def test_select_recipe_in_verified_building_and_skip_unavailable_recipe(self):
        self.task.loop.side_effect = [(self.unknown, self.ornament), (self.boards,)]
        self.nav.on_building.side_effect = lambda f, b: f is not self.unknown
        with patch.object(self.panel, "open_recipe", return_value=self.boards) as select:
            self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {BOARD}), {BOARD: 2513})
            select.assert_called_once_with(self.ornament, ITEM_RECIPES[BOARD])
        self.task.loop.side_effect = [(self.ornament,)]
        with patch.object(self.panel, "open_recipe", side_effect=RecipeNotFoundError):
            self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {BOARD}), {})

    def test_abbreviation_opens_matching_popup_and_returns_to_recipe(self):
        f, p = self.boards, self.popup
        self.task.loop.side_effect = [(f,), (f,), (f, p, p, f)]
        result = read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {WOOD, BOARD})
        self.assertEqual(result, {WOOD: 25449, BOARD: 2513})
        self.assertEqual(self.task.click.call_args_list, [SOCKET, CLOSE])

    def test_dropped_input_and_delayed_close_never_click_an_unknown_frame(self):
        f, p, gap = self.boards, self.popup, self.unknown
        self.task.loop.side_effect = [(f,), (f,), (gap, f, f, None, f, gap, f, p, p, p, p, gap, f)]
        self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {WOOD}), {WOOD: 25449})
        self.assertEqual(self.task.click.call_args_list, [SOCKET, SOCKET, SOCKET, CLOSE, CLOSE])

    def test_popup_for_the_wrong_item_is_closed_without_crediting_stock(self):
        f, other = self.boards, fixture_frame("ja_ingot_detail.jpg", 365, 321)
        self.assertTrue(material_detail_open(other))
        self.assertTrue(matches_material_detail(other, INGOT))
        self.assertFalse(matches_material_detail(other, MIRROR_INGOT))
        self.task.loop.side_effect = [(f,), (f,), (f, *([other] * 5), f)]
        self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {WOOD}), {})
        self.assertEqual(self.task.click.call_args_list, [SOCKET, CLOSE])

    def test_picker_is_closed_without_changing_a_selection(self):
        f = self.boards
        picker = fixture_frame("ja_material_choice.jpg", 300, 246)
        self.task.loop.side_effect = [(f,), (f,), (f, picker, picker, f)]
        self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {WOOD}), {})
        self.assertEqual(self.task.click.call_args_list, [SOCKET, call(*PICKER_CLOSE_POS)])

    def test_unreadable_count_or_wrong_denominator_requires_popup_verification(self):
        f, p = self.boards, self.popup
        for label in ("76/1", "761", "?", "1.3K/3"):
            with self.subTest(label=label):
                self.task.loop.side_effect = [(f,), (f,), (f, p, p, f)]
                with patch("src.home.materials.recognize", side_effect=[["1", label]] * 2 + [["7,659"]] * 2):
                    self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {WOOD}), {WOOD: 7659})
                self.assertEqual(self.task.click.call_args_list, [SOCKET, CLOSE])
                self.task.click.reset_mock()

    def test_source_disappears_before_click_or_recipe_changes_after_close(self):
        f, p = self.boards, self.popup
        self.task.loop.side_effect = [(f,), (f,), (None, self.unknown, self.ornament)]
        with self.assertRaises(HomeReadError):
            read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {WOOD})
        self.task.click.assert_not_called()
        self.task.loop.side_effect = [(f,), (f,), (f, p, p, None, self.ornament)]
        with self.assertRaises(HomeReadError):
            read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {WOOD})
        self.assertEqual(self.task.click.call_args_list, [SOCKET, CLOSE])

    def test_cancel_before_popup_propagates_without_more_input(self):
        def frames():
            yield self.boards
            raise InterruptedError

        self.task.loop.side_effect = [(self.boards,), (self.boards,), frames()]
        with self.assertRaises(InterruptedError):
            read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {WOOD})
        self.assertEqual(self.task.click.call_args_list, [SOCKET])

    def test_dropped_socket_clicks_leave_count_unknown_after_three_attempts(self):
        f = self.boards
        self.task.loop.side_effect = [(f,), (f,), (f,) * 7]
        self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {WOOD}), {})
        self.assertEqual(self.task.click.call_args_list, [SOCKET] * 3)

    def test_changed_quantity_needs_two_matching_frames(self):
        f = self.boards
        self.task.loop.side_effect = [(f,), (f, f)]
        with patch("src.home.materials.recognize", side_effect=[["Count:2"], ["Count:21"], ["Count:21"]]):
            self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {BOARD}), {BOARD: 21})
        self.task.loop.side_effect = [(f,), (f, f)]
        with patch("src.home.materials.recognize", side_effect=[["2"], ["21"], ["23"]]):
            self.assertEqual(read_recipe_counts(self.panel, ITEM_RECIPES[BOARD], {BOARD}), {})
        self.task.click.assert_not_called()
