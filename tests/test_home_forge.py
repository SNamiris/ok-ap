"""Data, single-frame vision, backpack equipment counting, and wave runner tests for HomeBuilding.FORGE."""

import json
import unittest
from collections import Counter
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from cv2.typing import MatLike
from ok import TaskDisabledException
from ok.feature.Box import Box
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.core.base_game_task import BaseGameTask
from src.data.home_buildings import ITEM_DIR, HomeBuilding
from src.data.home_forging import (
    EQUIPMENT_OPTION_GROUPS,
    EQUIPMENT_OPTION_LABELS,
    EQUIPMENT_SLOTS,
    EQUIPMENT_TARGETS,
    EQUIPMENT_TARGETS_BY_ID,
    FORGING_OPTION_GROUPS,
    FORGING_OPTION_LABELS,
    FORGING_OUTPUT_ITEMS,
    FORGING_RECIPE_IDS,
    FORGING_RECIPES,
    ROMAN_DIFFICULTY,
    UNSET_EQUIPMENT_GROUPS,
    EquipmentTarget,
    ForgingCandidate,
    difficulty_slot_index,
    forge_ui_slots,
)
from src.data.home_orders import BACKPACK_ITEMS
from src.data.home_recipes import FORGING_RECIPES_BY_ID, RECIPES_BY_BUILDING, ForgingRecipe
from src.data.lang import get_lang_accessor
from src.home.buildings import BuildingNavigator
from src.home.forge import (
    FORGE_MAX_POS,
    FORGE_PLUS_POS,
    FORGE_SCROLL_POS,
    FORGE_SCROLL_ROW_TICKS,
    FORGE_SCROLL_TOP_TICKS,
    FORGE_START_POS,
    ForgePanel,
    ForgeRecipeLockedError,
    ForgeRunner,
    ForgeRunResult,
    ForgeStatus,
)
from src.home.inventory import SCROLL_CHUNK_SLEEP, SCROLL_CHUNK_TICKS, HomeInventory
from src.home.planner import Order
from src.home.production import (
    PICKER_CLOSE_POS,
    PICKER_USE_POS,
    QUEUE_CAPACITY,
    BatchUnconfirmed,
    InsufficientMaterials,
)
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.home.terminal import (
    MAX_EQUIP_QUANTITY,
    MAX_EQUIP_TARGET,
    MIN_EQUIP_QUANTITY,
    MIN_EQUIP_TARGET,
    EquipRequest,
    Rule,
    TerminalState,
    TerminalStore,
)
from src.image.home_forge import (
    FORGE_IDLE_SLOT_BOX,
    FORGE_INGREDIENT_COUNTS,
    FORGE_QUEUE_CLAIM_BOX,
    active_difficulty_index,
    find_forge_set_cards,
    forge_quantity_controls_visible,
    forge_slot_has_red_count,
    forge_targeting_unset,
    has_forge_red_ingredient_count,
    matches_forge_recipe_detail,
    matches_forge_set_any_tier,
    picker_option_columns,
    picker_option_has_red_count,
    selected_forge_option,
)
from src.image.home_inventory import (
    COLUMNS,
    EQUIP_MATCH_THRESHOLD,
    EQUIP_TABS,
    TABS,
    active_equip_tab,
    active_tab,
    detect_overlap_rows,
    equip_cell_score,
    equip_rows,
    equip_scroll_ticks,
    grid,
    match_equip_cells,
)
from src.image.home_recipes import material_choice_info, material_slot_selected
from tests.test_home_fixtures import fixture_frame

ROOT = Path(__file__).resolve().parents[1]
FORGE_FIXTURES = ROOT / "tests" / "fixtures" / "home_forge"


def _paste_fixture(filename: str, x: int, y: int, *, bg: int = 0) -> MatLike:
    frame = np.full((1080, 1920, 3), bg, np.uint8)
    patch_img = cv2.imread(str(FORGE_FIXTURES / filename))
    assert patch_img is not None, filename
    h, w = patch_img.shape[:2]
    frame[y : y + h, x : x + w] = patch_img
    return frame


def _draw_red_ratio(frame: MatLike, cx_norm: float, cy_norm: float) -> None:
    h, w = frame.shape[:2]
    cx, cy = round(cx_norm * w), round(cy_norm * h)
    frame[cy - 10 : cy + 10, cx - 22 : cx + 22] = (230, 235, 240)
    cv2.putText(
        frame,
        "0/5",
        (cx - 18, cy + 6),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.5,
        (25, 25, 235),
        2,
        cv2.LINE_AA,
    )


class ForgingCatalogTests(unittest.TestCase):
    def test_semantic_keys_groups_labels_and_building_isolation(self) -> None:
        self.assertNotIn(HomeBuilding.FORGE, RECIPES_BY_BUILDING)
        self.assertEqual(len(FORGING_RECIPE_IDS), 22)
        self.assertEqual(FORGING_RECIPE_IDS["azure_thunder_guard_1"], 1)
        self.assertEqual(FORGING_RECIPE_IDS["hill_thicket_frontier_4"], 22)
        self.assertEqual(set(FORGING_RECIPE_IDS.values()), set(FORGING_RECIPES_BY_ID.keys()))
        self.assertEqual(len(FORGING_RECIPES), 22)
        self.assertEqual(ROMAN_DIFFICULTY, {1: "I", 2: "II", 3: "III", 4: "IV"})

        self.assertEqual(len(FORGING_OPTION_GROUPS), 10)
        flattened = [key for group in FORGING_OPTION_GROUPS.values() for key in group]
        self.assertEqual(flattened, list(FORGING_RECIPE_IDS.keys()))
        for set_name, keys in FORGING_OPTION_GROUPS.items():
            tiers = [FORGING_RECIPES[k].difficulty for k in keys]
            self.assertEqual(tiers, sorted(tiers), set_name)
            for key in keys:
                recipe = FORGING_RECIPES[key]
                self.assertEqual(recipe.name, set_name)
                self.assertEqual(FORGING_OPTION_LABELS[key], f"{set_name} {ROMAN_DIFFICULTY[recipe.difficulty]}")

        self.assertEqual(FORGING_OPTION_LABELS["azure_thunder_guard_1"], "苍雷之卫 I")
        self.assertEqual(FORGING_OPTION_LABELS["gale_guard_4"], "长风之护 IV")

    def test_left_aligned_difficulty_indices_ui_slot_reordering_and_132_unique_outputs(self) -> None:
        self.assertEqual(difficulty_slot_index(FORGING_RECIPES["blazing_flame_guard_1"]), (0, 4))
        self.assertEqual(difficulty_slot_index(FORGING_RECIPES["blazing_flame_guard_4"]), (3, 4))
        self.assertEqual(difficulty_slot_index(FORGING_RECIPES["hill_thicket_frontier_2"]), (0, 3))
        self.assertEqual(difficulty_slot_index(FORGING_RECIPES["hill_thicket_frontier_3"]), (1, 3))
        self.assertEqual(difficulty_slot_index(FORGING_RECIPES["hill_thicket_frontier_4"]), (2, 3))
        self.assertEqual(difficulty_slot_index(FORGING_RECIPES["gale_guard_4"]), (0, 1))

        for key, recipe in FORGING_RECIPES.items():
            slots = forge_ui_slots(recipe)
            self.assertEqual(len(slots), 4, key)
            multi_flags = [len(slot.options) > 1 for slot in slots]
            self.assertEqual(multi_flags, sorted(multi_flags, reverse=True), key)

        self.assertEqual(len(FORGING_OUTPUT_ITEMS), 132)
        icons = [item.icon for item in FORGING_OUTPUT_ITEMS]
        self.assertEqual(len(set(icons)), 132)
        for item in FORGING_OUTPUT_ITEMS:
            self.assertEqual(item.item_type, 33)
            assert item.icon is not None
            self.assertTrue((ITEM_DIR / item.icon).is_file(), item.icon)

    def test_equipment_targets_3_level_groups_and_candidate_priority_sorting(self) -> None:
        self.assertEqual(EQUIPMENT_SLOTS, {1: "武器", 2: "上装", 3: "下装", 4: "头饰", 5: "手饰"})
        self.assertEqual(UNSET_EQUIPMENT_GROUPS, {2: "蓝色装备", 3: "紫色武器", 4: "金色武器"})
        self.assertEqual(len(EQUIPMENT_TARGETS), 132)
        self.assertEqual(len(EQUIPMENT_TARGETS_BY_ID), 132)
        self.assertEqual(set(EQUIPMENT_TARGETS_BY_ID), set(range(50016, 50148)))
        self.assertTrue(set(EQUIPMENT_TARGETS_BY_ID).isdisjoint(BACKPACK_ITEMS))
        for target in EQUIPMENT_TARGETS.values():
            self.assertIs(EQUIPMENT_TARGETS_BY_ID[target.item.item_id], target)
        self.assertEqual([name for _, name in config["onetime_tasks"] if "Forge" in name], [])
        self.assertEqual(
            {target.item.item_id for target in EQUIPMENT_TARGETS.values()},
            set(range(50016, 50148)),
        )
        self.assertEqual(len(set(EQUIPMENT_OPTION_LABELS.values())), 132)

        self.assertEqual(list(EQUIPMENT_OPTION_GROUPS.keys()), ["武器", "上装", "下装", "头饰", "手饰"])
        self.assertEqual(
            list(EQUIPMENT_OPTION_GROUPS["武器"].keys()),
            ["蓝色装备", "紫色武器", "金色武器"],
        )
        flattened = [
            key
            for slot_groups in EQUIPMENT_OPTION_GROUPS.values()
            for leaf_keys in slot_groups.values()
            for key in leaf_keys
        ]
        self.assertEqual(flattened, list(EQUIPMENT_TARGETS.keys()))
        self.assertEqual(len(set(flattened)), 132)

        slot_counts = {
            slot: sum(len(keys) for keys in EQUIPMENT_OPTION_GROUPS[slot_name].values())
            for slot, slot_name in EQUIPMENT_SLOTS.items()
        }
        self.assertEqual(slot_counts, {1: 24, 2: 17, 3: 17, 4: 37, 5: 37})

        for key, target in EQUIPMENT_TARGETS.items():
            self.assertIsInstance(target, EquipmentTarget)
            self.assertEqual(key, f"equip_{target.item.item_id}")
            self.assertEqual(EQUIPMENT_OPTION_LABELS[key], target.item.name)
            self.assertTrue(target.candidates)
            sort_keys = [
                (-c.weight_bps, c.particle_cost, c.recipe.difficulty, c.recipe.recipe_id) for c in target.candidates
            ]
            self.assertEqual(sort_keys, sorted(sort_keys), key)
            for cand in target.candidates:
                self.assertIsInstance(cand, ForgingCandidate)
                self.assertIs(cand.recipe, FORGING_RECIPES[cand.recipe_key])

        # Purple equipment prefers pure-purple tier III (highest drop rate & 200 particles) over tier IV (400) & II (50)
        purple = EQUIPMENT_TARGETS["equip_50026"]
        self.assertEqual(purple.item.name, "流光之音")
        self.assertEqual(purple.slot, 2)
        self.assertEqual(purple.set_name, "长空协奏")
        self.assertEqual(
            [(c.recipe_key, c.weight_bps, c.particle_cost) for c in purple.candidates],
            [
                ("torrent_guard_3", 2500, 200),
                ("stone_shield_4", 2100, 400),
                ("torrent_guard_4", 2100, 400),
                ("torrent_guard_2", 1250, 50),
            ],
        )

        # Shared gold weapon across two tier-IV cards (different elemental particles)
        shared_gold = EQUIPMENT_TARGETS["equip_50132"]
        self.assertEqual(shared_gold.item.name, "旷野烈阳")
        self.assertEqual(
            [c.recipe_key for c in shared_gold.candidates],
            ["azure_thunder_guard_4", "torrent_guard_4"],
        )


@cache
def _templates() -> FeatureSet:
    # ty: ignore[invalid-argument-type]  ok-script 3.0.23 supports split templates without COCO.
    return FeatureSet(debug=False, coco_json=None, **config["template_matching"])


class ForgeImageRecognitionTests(unittest.TestCase):
    templates: FeatureSet

    @classmethod
    def setUpClass(cls) -> None:
        cls.templates = _templates()

    def _make_task(self, width: int = 1920, height: int = 1080) -> BaseGameTask:
        executor = Mock(config=config, feature_set=self.templates, locale="zh_CN", pause_start=None)
        executor.method.width, executor.method.height = width, height
        executor.device_manager.supported_ratio = 16 / 9
        task = BaseGameTask(executor, Mock(tr=str))
        task.lang = get_lang_accessor("zh_CN")
        return task

    def test_forge_tilted_queue_read_only_idle_slots_and_basket_observation(self) -> None:
        task = self._make_task()
        panel = ForgePanel(BuildingNavigator(task))

        two_finished = _paste_fixture("queue_two_finished.webp", 64, 620)
        four_idle = _paste_fixture("queue_four_idle.webp", 64, 620)

        self.assertTrue(panel.nav.queue_visible(two_finished))
        self.assertTrue(panel.nav.queue_visible(four_idle))
        self.assertEqual(panel.count_idle_slots(two_finished), 2)
        self.assertEqual(panel.count_claim_baskets(two_finished), 2)
        self.assertEqual(panel.count_idle_slots(four_idle), 4)
        self.assertEqual(panel.count_claim_baskets(four_idle), 0)

        baskets = panel.find_claim_baskets(two_finished)
        self.assertEqual(len(baskets), 2)
        self.assertTrue(FORGE_IDLE_SLOT_BOX[0] < 0.08 < FORGE_IDLE_SLOT_BOX[2])
        self.assertTrue(FORGE_QUEUE_CLAIM_BOX[0] < baskets[0].center()[0] / 1920 < FORGE_QUEUE_CLAIM_BOX[2])
        self.assertFalse(hasattr(panel, "claim_completed"))

    def test_set_card_grid_separates_unlocked_locked_and_absent_sets_across_resolutions(self) -> None:
        base_frame = _paste_fixture("card_grid.webp", 394, 167)
        expected_unlocked = {
            "blazing_flame_guard_1": (508, 295),
            "gale_guard_4": (724, 297),
            "stone_shield_4": (508, 559),
            "hill_thicket_frontier_2": (724, 558),
        }
        expected_locked = {
            "azure_thunder_guard_1": (509, 854),
            "evergreen_shelter_2": (722, 852),
        }
        absent_keys = ("torrent_guard_2", "frost_barrier_4", "sun_moon_guard_4", "searing_guard_4")

        for height in (720, 1080, 1440, 2160):
            scale = height / 1080
            screen = cv2.resize(base_frame, (height * 16 // 9, height))
            with self.subTest(height=height):
                for key, (cx, cy) in expected_unlocked.items():
                    hits = find_forge_set_cards(screen, FORGING_RECIPES[key], include_locked=False)
                    self.assertEqual(len(hits), 1, key)
                    self.assertAlmostEqual(hits[0].center()[0], cx * scale, delta=10 * scale)
                    self.assertAlmostEqual(hits[0].center()[1], cy * scale, delta=10 * scale)

                for key, (cx, cy) in expected_locked.items():
                    self.assertEqual(find_forge_set_cards(screen, FORGING_RECIPES[key], include_locked=False), [])
                    locked_hits = find_forge_set_cards(screen, FORGING_RECIPES[key], include_locked=True)
                    self.assertEqual(len(locked_hits), 1, key)
                    self.assertAlmostEqual(locked_hits[0].center()[0], cx * scale, delta=12 * scale)
                    self.assertAlmostEqual(locked_hits[0].center()[1], cy * scale, delta=12 * scale)

                for key in absent_keys:
                    self.assertEqual(find_forge_set_cards(screen, FORGING_RECIPES[key], include_locked=True), [])

    def test_detail_pane_difficulty_ingredients_and_locked_commission_guard(self) -> None:
        cases = (
            ("detail_lieyan_1.webp", "blazing_flame_guard_1", 0, 4, True),
            ("detail_lieyan_4_max4.webp", "blazing_flame_guard_4", 3, 4, True),
            ("detail_changfeng_4.webp", "gale_guard_4", 0, 1, True),
            ("detail_qiusou_2.webp", "hill_thicket_frontier_2", 0, 3, True),
            ("detail_qiusou_4_locked.webp", "hill_thicket_frontier_4", 2, 3, False),
        )
        for filename, expected_key, exp_k, tier_count, unlocked in cases:
            frame = _paste_fixture(filename, 965, 268)
            expected_recipe = FORGING_RECIPES[expected_key]
            for height in (720, 1080, 1440):
                screen = cv2.resize(frame, (height * 16 // 9, height))
                with self.subTest(fixture=filename, height=height):
                    self.assertEqual(active_difficulty_index(screen, tier_count), exp_k)
                    self.assertEqual(forge_quantity_controls_visible(screen), unlocked)
                    self.assertEqual(forge_targeting_unset(screen), unlocked)
                    self.assertEqual(
                        forge_quantity_controls_visible(screen, require_untargeted=True),
                        unlocked,
                    )
                    matched = [
                        key
                        for key, candidate in FORGING_RECIPES.items()
                        if matches_forge_recipe_detail(screen, candidate)
                    ]
                    self.assertEqual(matched, [expected_key])
                    self.assertTrue(matches_forge_set_any_tier(screen, expected_recipe))
                    for key, candidate in FORGING_RECIPES.items():
                        if candidate.name != expected_recipe.name:
                            self.assertFalse(matches_forge_set_any_tier(screen, candidate), key)

        for blank in (None, np.zeros((1080, 1920, 3), np.uint8), np.full((1080, 1920, 3), 235, np.uint8)):
            self.assertIsNone(active_difficulty_index(blank, 1))
            self.assertFalse(forge_quantity_controls_visible(blank))
            self.assertFalse(forge_targeting_unset(blank))
            self.assertFalse(matches_forge_recipe_detail(blank, FORGING_RECIPES["gale_guard_4"]))

    def test_matches_forge_set_any_tier_checks_single_active_tier_and_targeting_skips_template(self) -> None:
        lieyan4 = _paste_fixture("detail_lieyan_4_max4.webp", 965, 268)
        locked = _paste_fixture("detail_qiusou_4_locked.webp", 965, 268)
        blank = np.zeros((1080, 1920, 3), np.uint8)

        with patch(
            "src.image.home_forge.matches_forge_recipe_detail",
            wraps=matches_forge_recipe_detail,
        ) as detail_spy:
            self.assertTrue(matches_forge_set_any_tier(lieyan4, FORGING_RECIPES["blazing_flame_guard_1"]))
            self.assertEqual(detail_spy.call_count, 1)
            self.assertIs(detail_spy.call_args.args[1], FORGING_RECIPES["blazing_flame_guard_4"])

            detail_spy.reset_mock()
            self.assertFalse(matches_forge_set_any_tier(blank, FORGING_RECIPES["blazing_flame_guard_1"]))
            detail_spy.assert_not_called()

        with patch(
            "src.image.home_forge.item_score",
            side_effect=AssertionError("forge_targeting_unset must not call item_score"),
        ):
            self.assertTrue(forge_targeting_unset(lieyan4))
            self.assertFalse(forge_targeting_unset(locked))

    def test_red_ingredient_counts_and_material_picker_columns(self) -> None:
        self.assertEqual(picker_option_columns(2), (879, 1027))
        self.assertEqual(picker_option_columns(3), (805, 953, 1101))

        detail = _paste_fixture("detail_lieyan_4_max4.webp", 965, 268)
        self.assertFalse(has_forge_red_ingredient_count(detail))
        for idx in range(4):
            self.assertFalse(forge_slot_has_red_count(detail, idx))

        _draw_red_ratio(detail, *FORGE_INGREDIENT_COUNTS[0])
        self.assertTrue(forge_slot_has_red_count(detail, 0))
        self.assertFalse(forge_slot_has_red_count(detail, 1))
        self.assertTrue(has_forge_red_ingredient_count(detail))

        picker = _paste_fixture("material_picker.webp", 370, 250)
        self.assertIsNotNone(material_choice_info(picker))
        self.assertTrue(material_slot_selected(picker, 805))
        self.assertFalse(material_slot_selected(picker, 953))
        self.assertFalse(material_slot_selected(picker, 1101))
        for x in (805, 953, 1101):
            self.assertFalse(picker_option_has_red_count(picker, x))

        _draw_red_ratio(picker, 805 / 1920, 489 / 1080)
        self.assertTrue(picker_option_has_red_count(picker, 805))
        self.assertFalse(picker_option_has_red_count(picker, 953))

    def test_backpack_equip_5_subtabs_dual_mask_badge_occlusion_and_overlap_dedup(self) -> None:
        ordinary_mat = fixture_frame("inventory.jpg", 167, 160)
        self.assertEqual(active_tab(ordinary_mat), 33)
        self.assertIsNone(active_equip_tab(ordinary_mat))
        self.assertIsNone(active_equip_tab(None))

        page1 = _paste_fixture("equip_slot1_p1.webp", 167, 160)
        page2 = _paste_fixture("equip_slot1_p2_clamped.webp", 167, 160)

        # Verify all 5 equipment slot subtabs (1..5) activate exclusively without overlapping ordinary TABS.
        active_top_badge = page1[174:204, 437 - 16 : 437 + 16].copy()
        inactive_top_badge = page1[174:204, 613 - 16 : 613 + 16].copy()
        for slot, (sx, _) in EQUIP_TABS.items():
            tab_frame = page1.copy()
            for _, (ox, _) in EQUIP_TABS.items():
                tab_frame[174:204, ox - 16 : ox + 16] = inactive_top_badge
            tab_frame[174:204, sx - 16 : sx + 16] = active_top_badge
            for height in (720, 1080, 1440):
                scaled = cv2.resize(tab_frame, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
                with self.subTest(slot=slot, height=height):
                    self.assertEqual(active_equip_tab(scaled), slot)
                    self.assertIsNone(active_tab(cv2.resize(scaled, (1920, 1080), interpolation=cv2.INTER_AREA)))

        # Bottom toolbar at y=865 causes ordinary grid() `more` check to return 0 ticks on page 1,
        # whereas equip_scroll_ticks targets y=250 (19..20 ticks), recovers 4-row clipped-top pages,
        # and stops (0) on short <=4-row tabs or partial tail page 2.
        _, ordinary_ticks = grid(page1, 33)
        self.assertEqual(ordinary_ticks, 0)
        r1 = equip_rows(page1)
        r2 = equip_rows(page2)
        self.assertEqual(r1, [237, 370, 503, 635, 768])
        self.assertEqual(r2, [236, 369, 502, 634, 767])
        self.assertEqual(equip_scroll_ticks(page1, r1), 19)
        self.assertIn(equip_scroll_ticks(page1, r1), (19, 20))
        self.assertEqual(equip_scroll_ticks(page2, r2), 0)

        # Short 4-row tab with empty room above y=865 stops immediately, whereas a 4-row page
        # whose first row was clipped above y=230 keeps scrolling so the 5th row is never skipped.
        short_tab = page1.copy()
        short_tab[760:865, 260:1320] = page1[220:221, 260:1320]
        self.assertEqual(equip_rows(short_tab), r1[:4])
        self.assertEqual(equip_scroll_ticks(short_tab), 0)
        clipped_top = page1.copy()
        clipped_top[220:780, 260:1320] = page1[256:816, 260:1320]
        clipped_top[780:865, 260:1320] = page1[780:865, 260:1320]
        clipped_rows = equip_rows(clipped_top)
        self.assertEqual(len(clipped_rows), 4)
        self.assertGreater(clipped_rows[-1] + 133 + 64, 865)
        self.assertEqual(equip_scroll_ticks(clipped_top, clipped_rows), 18)

        # Cumulative upward drift (rows[-1] <= 764) adapts to 19 ticks, and y + 64 <= 865 keeps row 5 at y=796.
        shifted_up = page1.copy()
        shifted_up[221:871, 260:1320] = page1[225:875, 260:1320]
        self.assertEqual(equip_rows(shifted_up), [233, 366, 499, 631, 764])
        self.assertEqual(equip_scroll_ticks(shifted_up), 19)

        shifted_down = page1.copy()
        shifted_down[248:865, 260:1320] = page1[220:837, 260:1320]
        shifted_down[220:248, 260:1320] = page1[220:221, 260:1320]
        self.assertEqual(equip_rows(shifted_down), [265, 398, 531, 663, 796])
        self.assertEqual(equip_scroll_ticks(shifted_down), 20)
        dagger_icon = EQUIPMENT_TARGETS["equip_50021"].item.icon
        assert dagger_icon is not None
        self.assertEqual(
            len(match_equip_cells(shifted_down, dagger_icon, rows=[796])),
            len(match_equip_cells(page1, dagger_icon, rows=[768])),
        )
        # Full 9-column last row clamped at y=722 leaves an empty grey margin above y=865 -> stop immediately.
        clamped_full = page1.copy()
        clamped_full[220:844, 260:1320] = page1[266:890, 260:1320]
        clamped_full[844:865, 260:1320] = page1[220:221, 260:1320]
        self.assertEqual(equip_scroll_ticks(clamped_full, [324, 456, 589, 722]), 0)

        # Verify dual-mask rescue when badges/portraits drop full-mask score into [0.22, 0.43).
        spear = EQUIPMENT_TARGETS["equip_50131"]  # 暗华缭乱 (diagonal spear extending into top-right badge)
        assert spear.item.icon is not None
        heavy_occluded = page1.copy()
        # Paint stronger top-right lock/tier badge, top-left element badge, and bottom-right avatar inside badge zones
        card_face = heavy_occluded[237 : 237 + 94, 313 - 47 : 313 + 47]
        card_face[:20, :20] = (20, 40, 210)
        card_face[:18, 56:] = (210, 30, 190)
        card_face[64:, 58:] = (30, 80, 30)
        self.assertGreaterEqual(equip_cell_score(heavy_occluded, 313, 237, spear.item.icon), EQUIP_MATCH_THRESHOLD)

        # Verify multi-page overlap deduplication across resolutions (including full 9-item identical-ID rows!).
        expected_counts = {
            "equip_50131": 4,  # 暗华缭乱 (+12 & equipped portrait cards across p1 and p2)
            "equip_50144": 6,  # 无瑕重刃
            "equip_50021": 35,  # 卓行先锋之匕 (3 full 9-card rows + partial rows, 2 rows overlapped)
            "equip_50016": 6,  # 历战勇士之剑
            "equip_50132": 0,  # 旷野烈阳 (absent rival weapon)
            "equip_50147": 0,  # Similar silhouette to 50131, absent from both pages.
        }
        for height in (720, 1080, 1089, 1143, 1323, 1440):
            s1 = cv2.resize(page1, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
            s2 = cv2.resize(page2, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
            sr1 = equip_rows(s1)
            sr2 = equip_rows(s2)
            overlap_k = detect_overlap_rows(s1, sr1, s2, sr2)
            with self.subTest(height=height):
                self.assertEqual(overlap_k, 3)
                for key, expected in expected_counts.items():
                    icon = EQUIPMENT_TARGETS[key].item.icon
                    assert icon is not None
                    total = len(match_equip_cells(s1, icon, rows=sr1)) + len(
                        match_equip_cells(s2, icon, rows=sr2[overlap_k:])
                    )
                    self.assertEqual(total, expected, key)

        # Verify 9-item identical-icon row with different right-cap quality hues of equal mean brightness
        # (精良 BGR=(189, 165, 132) mean=162 vs 史诗 BGR=(199, 133, 151) mean=161) is NEVER misclassified as overlap!
        prev_page = page1.copy()
        next_diff_quality = page1.copy()
        # Copy row 4 (all 9 equip_50021 daggers, y=768) onto row 0 (y=237) so icon art is 100% identical across 9 cols.
        src_y, dst_y = r1[4], r1[0]
        next_diff_quality[dst_y - 2 : dst_y + 96, 260:1320] = prev_page[src_y - 2 : src_y + 96, 260:1320]
        for x in COLUMNS:
            prev_page[src_y + 6 : src_y + 18, x + 40 : x + 47] = (189, 165, 132)  # 精良
            next_diff_quality[dst_y + 6 : dst_y + 18, x + 40 : x + 47] = (189, 165, 132)

        next_same_quality = next_diff_quality.copy()
        # Flip columns 3..8 on next_diff_quality row 0 from 精良 to 史诗 (same mean brightness ~161, distinct BGR)
        for x in COLUMNS[3:]:
            next_diff_quality[dst_y + 6 : dst_y + 18, x + 40 : x + 47] = (199, 133, 151)  # 史诗

        for height in (720, 1080, 1440):
            sp = cv2.resize(prev_page, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
            sn_diff = cv2.resize(next_diff_quality, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
            sn_same = cv2.resize(next_same_quality, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
            with self.subTest(quality_overlap_height=height):
                self.assertEqual(detect_overlap_rows(sp, equip_rows(sp), sn_diff, equip_rows(sn_diff)), 0)
                self.assertEqual(detect_overlap_rows(sp, equip_rows(sp), sn_same, equip_rows(sn_same)), 1)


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
        self.box_clicks: list[Box] = []
        self.scrolls: list[tuple[float, float, int]] = []
        self.task.click = Mock(side_effect=self._record_click)
        self.task.click_box = Mock(side_effect=self._record_box_click)
        self.scroll_relative_mock = Mock(side_effect=self._record_scroll)
        self.task.scroll_relative = self.scroll_relative_mock
        self.send_key_mock = Mock()
        self.task.send_key = self.send_key_mock
        self.nav = BuildingNavigator(self.task)
        self.panel = ForgePanel(self.nav)

    def _advance(self, seconds: float) -> bool:
        self.tick += max(seconds, 0.01)
        return True

    def _record_click(self, x: float, y: float, **_kwargs: object) -> bool:
        self.clicks.append((round(x, 4), round(y, 4)))
        return True

    def _record_box_click(self, box: Box, **_kwargs: object) -> bool:
        self.box_clicks.append(box)
        return True

    def _record_scroll(self, x: float, y: float, count: int, **_kwargs: object) -> None:
        self.scrolls.append((round(x, 3), round(y, 3), count))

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

    def test_home_inventory_count_equipment_and_scan_isolation(self) -> None:
        # 1) HomeInventory.scan() visits ONLY ordinary TABS and switches back from equipment tab if left open!
        equip_open = _paste_fixture("equip_slot1_p1.webp", 167, 160)
        ordinary_mat = fixture_frame("inventory.jpg", 167, 160)
        self.task.ui_ensure = Mock(return_value=True)
        self.task._ui_page_appear_in_frame = Mock(return_value=False)

        # Starts on equipment slot 1 -> _wait(33, select=True) clicks (187, 258) to leave equip tab -> settles on tab 33
        self._replay_frames([equip_open, equip_open, ordinary_mat, ordinary_mat, ordinary_mat, ordinary_mat])
        bag = HomeInventory(self.task)
        with patch.object(bag, "_read_tab") as read_tab_mock, patch.object(bag, "_close_backpack"):
            bag.scan(items=[300000])
        read_tab_mock.assert_called_once()
        self.assertEqual(read_tab_mock.call_args.args[0], 33)
        # Clicked (187/1920, 258/1080) to exit equipment category back to ordinary items, never clicked y=463!
        self.assertIn((round(187 / 1920, 4), round(258 / 1080, 4)), self.clicks)
        for _, (ex, ey) in EQUIP_TABS.items():
            self.assertNotIn((round(187 / 1920, 4), round(ey / 1080, 4)), self.clicks)
            self.assertNotIn((round(ex / 1920, 4), round(190 / 1080, 4)), self.clicks)
        self.assertTrue(set(TABS).isdisjoint(set(EQUIP_TABS)))

        # 2) HomeInventory.count_equipment() opens ONLY the single target slot subtab, deduplicates pages, and exits.
        self.clicks.clear()
        self.scrolls.clear()
        self.send_key_mock.reset_mock()
        page1 = _paste_fixture("equip_slot1_p1.webp", 167, 160)
        page2 = _paste_fixture("equip_slot1_p2_clamped.webp", 167, 160)
        menu_settled = np.zeros((1080, 1920, 3), np.uint8)

        # Opens on ordinary tab 33 -> clicks (187, 463) -> lands on equip slot 1 -> settles -> scrolls -> page2 settles -> esc -> menu
        self.task._ui_page_appear_in_frame = Mock(side_effect=lambda _page, frame: frame is menu_settled)
        self._replay_frames(
            [
                ordinary_mat,  # _open() sees active_tab==33
                ordinary_mat,  # _equipment_frame(1, select=True) clicks (187, 463)
                page1,
                page1,
                page1,
                page1,
                page1,  # settled >= 0.18s on slot 1 page 1
                page2,
                page2,
                page2,
                page2,
                page2,  # settled >= 0.18s on slot 1 page 2 after scroll
                page2,
                menu_settled,  # _close_backpack() sees page_menu settled
            ]
        )
        dagger = EQUIPMENT_TARGETS["equip_50021"]  # 卓行先锋之匕 (slot=1, 35 pieces across overlapping pages)
        counted = bag.count_equipment(dagger)
        self.assertEqual(counted, 35)
        self.assertEqual(self.clicks, [(round(187 / 1920, 4), round(463 / 1080, 4))])
        self.assertEqual(len(self.scrolls), 1)
        self.assertIn(self.scrolls[0][2], (-19, -20))
        self.scroll_relative_mock.assert_called_once_with(
            0.42, 0.65, -19, after_sleep=0.19, step=SCROLL_CHUNK_TICKS, step_sleep=SCROLL_CHUNK_SLEEP
        )
        # Two unchanged backpack frames simulate missed Esc presses before the menu appears.
        self.assertEqual(self.send_key_mock.call_args_list, [call("esc", after_sleep=0.4)] * 3)

    def test_building_navigator_ensure_list_closes_forge_detail_when_queue_occluded(self) -> None:
        forge_sprite = cv2.imread(str(ROOT / "tests/fixtures/home_buildings/forge.png"))
        assert forge_sprite is not None
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[420 : 420 + forge_sprite.shape[0], 88 : 88 + forge_sprite.shape[1]] = forge_sprite

        self._replay_frames([frame])
        self.nav.list_visible = Mock(return_value=False)
        self.nav.queue_visible = Mock(return_value=False)
        self.nav.close = Mock()
        self.nav.ensure_list()
        self.nav.close.assert_called_once_with()

    def test_read_queue_ignores_slide_in_and_delayed_basket_fade_in(self) -> None:
        f0, f1, f2 = (np.zeros((10, 10, 3), np.uint8) for _ in range(3))
        states = {id(f0): (1, 0), id(f1): (2, 1), id(f2): (2, 2)}
        self._replay_frames([f0, f1, f2, f2, f2])
        self.panel.on_building = Mock(return_value=True)
        self.panel.count_idle_slots = Mock(side_effect=lambda f: states[id(f)][0])
        self.panel.count_claim_baskets = Mock(side_effect=lambda f: states[id(f)][1])

        settled, idle, baskets = self.panel.read_queue()
        self.assertIs(settled, f2)
        self.assertEqual((idle, baskets), (2, 2))

    def test_read_quantity_uses_detector_free_recognize_without_task_ocr(self) -> None:
        detail = _paste_fixture("detail_lieyan_4_max4.webp", 965, 268)
        self.task.ocr = Mock(side_effect=AssertionError("ForgePanel.read_quantity must not call task.ocr"))

        engine = Mock()
        self.task.executor.ocr_lib = Mock(return_value=engine)

        engine.text_recognizer = Mock(return_value=[("3", 0.96)])
        self.assertEqual(self.panel.read_quantity(detail), 3)

        engine.text_recognizer = Mock(return_value=[("3", 0.50)])
        self.assertIsNone(self.panel.read_quantity(detail))

        engine.text_recognizer = Mock(return_value=[("5", 0.96)])
        self.assertIsNone(self.panel.read_quantity(detail))

        self.task.ocr.assert_not_called()

    def test_open_recipe_scrolls_switches_difficulty_and_blocks_locked_commission_button(self) -> None:
        unlocked = _paste_fixture("detail_qiusou_2.webp", 965, 268)
        locked = _paste_fixture("detail_qiusou_4_locked.webp", 965, 268)
        grid_top = _paste_fixture("card_grid.webp", 394, 167)

        self.panel.on_building = Mock(return_value=True)
        target_locked: ForgingRecipe = FORGING_RECIPES["hill_thicket_frontier_4"]

        self._replay_frames([unlocked, locked, locked])
        with self.assertRaises(ForgeRecipeLockedError):
            self.panel.open_recipe(unlocked, target_locked)

        self.assertEqual(self.clicks, [(round((1032 + 96 * 2) / 1920, 4), round(308 / 1080, 4))])
        self.assertNotIn((round(FORGE_START_POS[0], 4), round(FORGE_START_POS[1], 4)), self.clicks)

        self.clicks.clear()
        self.box_clicks.clear()
        self.scrolls.clear()
        blank_grid = np.full((1080, 1920, 3), 220, np.uint8)
        changfeng = _paste_fixture("detail_changfeng_4.webp", 965, 268)
        diff_blank = np.full((1080, 1920, 3), 220, np.uint8)
        diff_blank[200:320, 420:540] = 90
        self._replay_frames([blank_grid] * 4 + [diff_blank, grid_top, grid_top, changfeng])
        selected = self.panel.open_recipe(blank_grid, FORGING_RECIPES["gale_guard_4"])
        self.assertIs(selected, changfeng)
        self.assertIn((FORGE_SCROLL_POS[0], FORGE_SCROLL_POS[1], FORGE_SCROLL_TOP_TICKS), self.scrolls)
        self.assertIn((FORGE_SCROLL_POS[0], FORGE_SCROLL_POS[1], FORGE_SCROLL_ROW_TICKS), self.scrolls)
        self.assertEqual(len(self.box_clicks), 1)
        self.assertNotIn((round(FORGE_START_POS[0], 4), round(FORGE_START_POS[1], 4)), self.clicks)

    def test_enter_forge_checks_current_page_and_scrolls_down_without_rewinding_top_first(self) -> None:
        dummy = np.zeros((10, 10, 3), np.uint8)
        target_box = Box(400, 300, 120, 120, name="forge")
        self.panel.on_building = Mock(return_value=False)

        runner = ForgeRunner(self.task)
        self._replay_frames([dummy] * 4)
        runner.nav.list_visible = Mock(return_value=False)
        runner.nav.queue_visible = Mock(return_value=False)
        runner.nav.ensure_list = Mock()
        runner.nav.cards = Mock(side_effect=[{}, {(1, 0): target_box}])
        runner.nav.scroll = Mock(return_value=False)
        runner.nav.open = Mock()

        self.assertTrue(runner._enter_forge(self.panel))
        runner.nav.scroll.assert_called_once_with(down=True)
        runner.nav.open.assert_called_once_with(HomeBuilding.FORGE, target_box)

        # Reused mid-list view: scans down to boundary first, then rewinds to top and finds FORGE on page 0.
        runner.nav.list_visible = Mock(return_value=True)
        runner.nav.cards = Mock(side_effect=[{}, {(0, 0): target_box}])
        runner.nav.scroll = Mock(side_effect=lambda *, down: True)
        runner.nav.open.reset_mock()

        self.assertTrue(runner._enter_forge(self.panel))
        self.assertEqual(runner.nav.scroll.call_args_list, [call(down=True), call(down=False)])
        runner.nav.open.assert_called_once_with(HomeBuilding.FORGE, target_box)

    def test_ensure_materials_substitutes_alternative_and_closes_picker_when_all_depleted(self) -> None:
        recipe = FORGING_RECIPES["blazing_flame_guard_4"]
        red_detail = _paste_fixture("detail_lieyan_4_max4.webp", 965, 268)
        _draw_red_ratio(red_detail, *FORGE_INGREDIENT_COUNTS[0])
        clean_detail = _paste_fixture("detail_lieyan_4_max4.webp", 965, 268)

        picker_initial = _paste_fixture("material_picker.webp", 370, 250)
        _draw_red_ratio(picker_initial, 805 / 1920, 489 / 1080)
        picker_switched = picker_initial.copy()
        picker_switched[354:397, 953 - 36 : 953 + 36] = picker_initial[354:397, 805 - 36 : 805 + 36]

        self.panel.on_building = Mock(return_value=True)
        self.panel.read_quantity = Mock(return_value=1)
        self._replay_frames([red_detail, picker_initial, picker_initial, picker_switched, clean_detail])

        updated = self.panel.ensure_materials(red_detail, recipe)
        self.assertIs(updated, clean_detail)
        self.assertEqual(
            self.clicks,
            [
                (round(1021 / 1920, 4), round(786 / 1080, 4)),
                (round(953 / 1920, 4), round(420 / 1080, 4)),
                (round(PICKER_USE_POS[0], 4), round(PICKER_USE_POS[1], 4)),
            ],
        )

        self.clicks.clear()
        picker_all_red = picker_initial.copy()
        _draw_red_ratio(picker_all_red, 953 / 1920, 489 / 1080)
        _draw_red_ratio(picker_all_red, 1101 / 1920, 489 / 1080)
        self._replay_frames([red_detail, picker_all_red, picker_all_red, red_detail])
        with self.assertRaises(InsufficientMaterials):
            self.panel.ensure_materials(red_detail, recipe)
        self.assertIn((round(PICKER_CLOSE_POS[0], 4), round(PICKER_CLOSE_POS[1], 4)), self.clicks)

    def test_start_batch_corrects_quantity_and_retries_only_on_intact_preview(self) -> None:
        recipe = FORGING_RECIPES["blazing_flame_guard_4"]
        detail = _paste_fixture("detail_lieyan_4_max4.webp", 965, 268)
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

    def test_runner_busy_queue_observes_read_only_claims_on_home_and_caps_consecutive_busy_rounds(self) -> None:
        target_equip = EQUIPMENT_TARGETS["equip_50026"]  # 流光之音
        primary_seconds = target_equip.candidates[0].recipe.seconds
        dummy = np.zeros((10, 10, 3), np.uint8)
        self._replay_frames([dummy] * 80)

        runner = ForgeRunner(self.task)
        runner._enter_forge = Mock(return_value=True)
        runner._leave_forge = Mock()
        start_tick = self.tick

        # 1) Forge initially has 0 free slots and 0 baskets (all 4 busy); runner sleeps half of 1 slot,
        #    observes baskets >= 1 read-only WITHOUT clicking baskets, leaves to page_home, calls claim_home,
        #    and recounts backpack -> reaches 3 -> COMPLETED!
        with (
            patch("src.home.forge.claim_home") as claim_mock,
            patch.object(HomeInventory, "count_equipment", side_effect=[2, 3]) as count_mock,
            patch.object(ForgePanel, "on_building", return_value=True),
            patch.object(ForgePanel, "count_idle_slots", return_value=0),
            patch.object(ForgePanel, "count_claim_baskets", side_effect=[0, 0, 0, 0, 1, 1, 1, 1]),
            patch.object(ForgePanel, "start_batch") as start_mock,
        ):
            result = runner.run(target_equip, 3)

        self.assertEqual(result.status, ForgeStatus.COMPLETED)
        self.assertEqual(result.current_count, 3)
        self.assertEqual(result.started, 0)
        self.assertGreaterEqual(self.tick - start_tick, primary_seconds * 0.5)
        self.assertEqual(claim_mock.call_count, 2)
        self.assertEqual(count_mock.call_count, 2)
        self.assertEqual(self.box_clicks, [])  # Never clicked any basket inside the forge!
        runner._leave_forge.assert_called_once()
        start_mock.assert_not_called()

        # 2) Consecutive free_slots == 0 exceeding QUEUE_CAPACITY rounds returns ForgeStatus.BUSY.
        runner._enter_forge.reset_mock()
        runner._leave_forge.reset_mock()
        with (
            patch("src.home.forge.claim_home") as claim_busy_mock,
            patch.object(HomeInventory, "count_equipment", return_value=0),
            patch.object(ForgePanel, "read_queue", return_value=(dummy, 0, 1)),
            patch.object(ForgePanel, "start_batch") as start_busy_mock,
        ):
            busy_res = runner.run(target_equip, 1)

        self.assertEqual(busy_res.status, ForgeStatus.BUSY)
        self.assertEqual(runner._enter_forge.call_count, QUEUE_CAPACITY + 1)
        self.assertEqual(runner._leave_forge.call_count, QUEUE_CAPACITY)
        self.assertEqual(claim_busy_mock.call_count, 1 + QUEUE_CAPACITY)
        self.assertEqual(self.box_clicks, [])
        start_busy_mock.assert_not_called()

    def test_runner_multi_wave_observes_kibo_accelerated_slots_read_only_then_claims_home_and_recounts(self) -> None:
        # Shared gold weapon 旷野烈阳 has 2 candidates: azure_thunder_guard_4 (thunder) -> torrent_guard_4 (water)
        shared_gold = EQUIPMENT_TARGETS["equip_50132"]
        cand0, cand1 = shared_gold.candidates
        dummy = np.zeros((10, 10, 3), np.uint8)
        self._replay_frames([dummy] * 120)

        runner = ForgeRunner(self.task)
        runner._enter_forge = Mock(return_value=True)
        runner._leave_forge = Mock()
        snapshots: list[tuple[int, int, int, str | None, ForgeStatus]] = []

        # Initial: claim_home -> have=0 (<2).
        # Wave 1: 1 prior busy slot (free_slots=3, baskets=0); cand0 queues actual=2 (say 1 idle left) ->
        #         sleeps half of (1 + 2) * seconds -> observes (idle=1, baskets=2) still crafting 1 slot ->
        #         then observes (idle=1, baskets=3) -> idle + baskets == 4 -> NEVER credits current_count from baskets
        #         and NEVER clicks baskets -> leaves forge -> claim_home -> recounts have=1!
        # Wave 2: 0 prior busy slots (free_slots=4, baskets=0); cand0 out of thunder particles -> falls back to cand1,
        #         queues actual=4 -> sleeps half of 4 * seconds -> Kibo acceleration already finished all 4 baskets
        #         (idle=0, baskets=4) -> leaves forge -> claim_home -> recounts have=2 -> COMPLETED!
        wave1_done = False

        def ensure_side_effect(frame: MatLike, recipe: ForgingRecipe) -> MatLike:
            if wave1_done and recipe.recipe_id == cand0.recipe.recipe_id:
                raise InsufficientMaterials("Thunder particles exhausted")
            return frame

        def start_side_effect(_frame: MatLike, recipe: ForgingRecipe, requested: int, free: int) -> int:
            nonlocal wave1_done
            if recipe.recipe_id == cand0.recipe.recipe_id:
                self.assertEqual((requested, free), (3, 3))
                wave1_done = True
                return 2
            self.assertEqual((requested, free), (4, 4))
            return 4

        # Queue readings across Wave 1 & Wave 2:
        # Wave 1 enter: read_queue -> (3, 0) [3 frames]
        # Wave 1 observe after half sleep: first poll (1, 2) [not all done: 1+2=3<4], next poll (1, 3) + settle [4 frames]
        # Wave 2 enter: read_queue -> (4, 0) [3 frames]
        # Wave 2 observe after half sleep: Kibo accelerated, immediately (0, 4) + settle [4 frames]
        queue_pairs = iter([(3, 0)] * 3 + [(1, 2)] + [(1, 3)] * 4 + [(4, 0)] * 3 + [(0, 4)] * 4)
        current_pair = (0, 4)

        def next_idle(_frame: MatLike | None) -> int:
            nonlocal current_pair
            current_pair = next(queue_pairs, (0, 4))
            return current_pair[0]

        def same_baskets(_frame: MatLike | None) -> int:
            return current_pair[1]

        t0 = self.tick
        with (
            patch("src.home.forge.claim_home") as claim_mock,
            patch.object(HomeInventory, "count_equipment", side_effect=[0, 1, 2]) as count_mock,
            patch.object(ForgePanel, "on_building", return_value=True),
            patch.object(ForgePanel, "count_idle_slots", side_effect=next_idle),
            patch.object(ForgePanel, "count_claim_baskets", side_effect=same_baskets),
            patch.object(ForgePanel, "open_recipe", return_value=dummy),
            patch.object(ForgePanel, "ensure_materials", side_effect=ensure_side_effect),
            patch.object(ForgePanel, "start_batch", side_effect=start_side_effect) as start_mock,
        ):
            result = runner.run(
                shared_gold,
                2,
                on_progress=lambda r: snapshots.append(
                    (r.current_count, r.started, r.in_flight, r.active_recipe_key, r.status)
                ),
            )

        expected_half_sleeps = (1 + 2) * cand0.recipe.seconds * 0.5 + 4 * cand1.recipe.seconds * 0.5
        full_unaccelerated = (1 + 2) * cand0.recipe.seconds + 4 * cand1.recipe.seconds
        elapsed = self.tick - t0
        self.assertGreaterEqual(elapsed, expected_half_sleeps)
        self.assertLess(elapsed, full_unaccelerated)  # Kibo acceleration finishes right after half-duration sleep!
        self.assertEqual(self.box_clicks, [])  # Zero basket clicks inside the forge!
        self.assertEqual(result.status, ForgeStatus.COMPLETED)
        self.assertEqual(result.current_count, 2)
        self.assertEqual(result.started, 6)
        self.assertEqual(result.in_flight, 0)
        self.assertEqual(result.claimed_batches, 2)
        self.assertEqual(result.active_recipe_key, "torrent_guard_4")
        self.assertEqual(claim_mock.call_count, 3)  # 1 initial + 2 post-wave claims on page_home
        self.assertEqual(count_mock.call_count, 3)
        self.assertEqual(runner._leave_forge.call_count, 2)
        self.assertEqual(
            [c.args[1].recipe_id for c in start_mock.call_args_list],
            [cand0.recipe.recipe_id, cand1.recipe.recipe_id],
        )
        # While wave 1 was in flight, current_count stayed 0 until claim_home + count_equipment updated it to 1
        self.assertIn((0, 2, 2, "azure_thunder_guard_4", ForgeStatus.IN_PROGRESS), snapshots)
        self.assertEqual(snapshots[-1], (2, 6, 0, "torrent_guard_4", ForgeStatus.COMPLETED))

        # Now test tier downgrade when tier III & IV are locked -> falls back to tier II (torrent_guard_2)!
        purple = EQUIPMENT_TARGETS[
            "equip_50026"
        ]  # candidates: torrent_guard_3, stone_shield_4, torrent_guard_4, torrent_guard_2
        runner._leave_forge.reset_mock()

        def open_tier2_only(frame: MatLike, recipe: ForgingRecipe) -> MatLike:
            if recipe.difficulty > 2:
                raise ForgeRecipeLockedError(f"Tier {recipe.difficulty} locked")
            return frame

        with (
            patch("src.home.forge.claim_home"),
            patch.object(HomeInventory, "count_equipment", side_effect=[0, 1]),
            patch.object(ForgePanel, "read_queue", side_effect=[(dummy, 4, 0), (dummy, 0, 4)]),
            patch.object(ForgePanel, "on_building", return_value=True),
            patch.object(ForgePanel, "count_idle_slots", return_value=0),
            patch.object(ForgePanel, "count_claim_baskets", return_value=4),
            patch.object(ForgePanel, "open_recipe", side_effect=open_tier2_only),
            patch.object(ForgePanel, "ensure_materials", return_value=dummy),
            patch.object(ForgePanel, "start_batch", return_value=4) as tier2_start,
        ):
            res_downgrade = runner.run(purple, 1)

        self.assertEqual(res_downgrade.status, ForgeStatus.COMPLETED)
        self.assertEqual(res_downgrade.active_recipe_key, "torrent_guard_2")
        tier2_start.assert_called_once_with(dummy, FORGING_RECIPES["torrent_guard_2"], 4, 4)

    def test_reserved_alternatives_follow_the_selected_icon_and_recheck_at_start(self) -> None:
        recipe = FORGING_RECIPES["gale_guard_4"]
        frame = _paste_fixture("detail_changfeng_4.webp", 965, 268)
        slot = forge_ui_slots(recipe)[1]
        self.assertEqual(selected_forge_option(frame, 1, slot), 0)
        self.panel.surplus = {353002: 39, 353005: 20}
        self.assertEqual(self.panel.protect_reservations(frame, recipe, 4)[1], 1)
        with self.assertRaises(InsufficientMaterials):
            self.panel.protect_reservations(np.zeros_like(frame), recipe, 4)

        self.panel.surplus[353002] = 0
        with (
            patch.object(self.panel, "_reset_to_min_quantity", return_value=frame),
            patch.object(self.panel, "_switch_slot_material", return_value=frame) as switch,
            patch("src.home.forge.selected_forge_option", side_effect=[0, 1]),
        ):
            self.assertEqual(self.panel.protect_reservations(frame, recipe, 4)[1], 2)
            switch.assert_called_once_with(recipe, 1, 2)
        # A delayed UI change back to the reserved stack must prevent the click.
        with (
            patch.object(self.panel, "_quantity_preview", return_value=(frame, 2)),
            patch.object(self.panel, "count_idle_slots", return_value=4),
            self.assertRaises(InsufficientMaterials),
        ):
            self.panel.start_batch(frame, recipe, 2, 4)
        self.assertNotIn(FORGE_START_POS, self.clicks)

    def test_runner_all_candidates_unavailable_prioritizes_out_of_materials_over_locked(self) -> None:
        purple = EQUIPMENT_TARGETS["equip_50026"]
        dummy = np.zeros((10, 10, 3), np.uint8)
        self._replay_frames([dummy] * 20)
        runner = ForgeRunner(self.task)
        runner._enter_forge = Mock(return_value=True)
        runner._leave_forge = Mock()

        # Case 1: Tier III/IV locked, Tier II unlocked but out of materials -> OUT_OF_MATERIALS
        def open_only_tier2(frame: MatLike, recipe: ForgingRecipe) -> MatLike:
            if recipe.difficulty > 2:
                raise ForgeRecipeLockedError("Locked")
            return frame

        with (
            patch("src.home.forge.claim_home"),
            patch.object(HomeInventory, "count_equipment", return_value=0),
            patch.object(ForgePanel, "read_queue", return_value=(dummy, 4, 0)),
            patch.object(ForgePanel, "open_recipe", side_effect=open_only_tier2),
            patch.object(ForgePanel, "ensure_materials", side_effect=InsufficientMaterials("No topaz")),
            patch.object(ForgePanel, "start_batch") as start_mock,
        ):
            shortage_res = runner.run(purple, 2)

        start_mock.assert_not_called()
        runner._leave_forge.assert_called_once()
        self.assertEqual(shortage_res.status, ForgeStatus.OUT_OF_MATERIALS)
        self.assertEqual(shortage_res.in_flight, 0)

        # Case 2: Every candidate is locked -> RECIPE_LOCKED
        with (
            patch("src.home.forge.claim_home"),
            patch.object(HomeInventory, "count_equipment", return_value=0),
            patch.object(ForgePanel, "read_queue", return_value=(dummy, 4, 0)),
            patch.object(ForgePanel, "open_recipe", side_effect=ForgeRecipeLockedError("Locked")),
            patch.object(ForgePanel, "start_batch") as start_mock_2,
        ):
            locked_res = runner.run(purple, 2)

        start_mock_2.assert_not_called()
        self.assertEqual(runner._leave_forge.call_count, 2)
        self.assertEqual(locked_res.status, ForgeStatus.RECIPE_LOCKED)
        self.assertEqual(locked_res.started, 0)

    def test_runner_leave_forge_closes_detail_exits_management_and_ensures_home(self) -> None:
        self.task.executor.feature_set = _templates()
        forge_sprite = cv2.imread(str(ROOT / "tests/fixtures/home_buildings/forge.png"))
        assert forge_sprite is not None
        detail_frame = np.zeros((1080, 1920, 3), np.uint8)
        detail_frame[420 : 420 + forge_sprite.shape[0], 88 : 88 + forge_sprite.shape[1]] = forge_sprite
        self._replay_frames([detail_frame])

        runner = ForgeRunner(self.task)
        runner.nav.close = Mock()
        runner.nav.leave_list = Mock()
        ui_ensure_mock = Mock(return_value=True)
        self.task.ui_ensure = ui_ensure_mock

        runner._leave_forge(self.panel)
        runner.nav.close.assert_called_once_with()
        ui_ensure_mock.assert_called_once()
        runner.nav.leave_list.assert_called_once_with()


class TerminalEquipmentBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = TerminalStore(Path(temp.name) / "home" / "terminal.json")
        self.task = Mock(config={}, tr=str)
        self.task.loop.side_effect = lambda *_a, **_k: range(20)
        self.task.active_time.return_value = 1.0

    def _forge_ui(self, counts: list[int]) -> None:
        """Replay the game boundaries while keeping the runner, progress writes and ledger real."""
        self.claim = self.enterContext(patch("src.home.forge.claim_home"))
        self.scan = self.enterContext(patch.object(HomeInventory, "scan"))
        self.read_counts = self.enterContext(patch.object(HomeInventory, "read_counts"))
        self.count = self.enterContext(patch.object(HomeInventory, "count_equipment", side_effect=counts))
        self.enter = self.enterContext(patch.object(ForgeRunner, "_enter_forge", return_value=True))
        self.leave = self.enterContext(patch.object(ForgeRunner, "_leave_forge"))
        self.observe = self.enterContext(patch.object(ForgeRunner, "_observe_wave_on_forge"))
        self.queue = self.enterContext(patch.object(ForgePanel, "read_queue", return_value=(None, 4, 0)))
        self.enterContext(patch.object(ForgePanel, "open_recipe"))
        self.materials = self.enterContext(patch.object(ForgePanel, "ensure_materials"))
        self.runner = TerminalRunner(self.task, self.store)

    def test_forge_rescans_shared_stock_each_wave_and_preserves_board_delivery(self) -> None:
        bronze = 353016
        with self.store.edit() as state:
            state.snapshot({bronze: 65})
            state.order(Counter({bronze: 35}), kiln=False, followup=[Order(bronze, 35)])
            state.request_equipment(50016, 2)
        self._forge_ui([0, 1])
        self.read_counts.side_effect = [Counter({bronze: 45}), Counter({bronze: 35})]
        self.claim.side_effect = lambda _task: self.assertTrue(self.store.read().stale)
        with patch.object(ForgePanel, "start_batch", return_value=1) as start:
            self.runner.run()
        self.assertEqual(self.read_counts.call_args_list, [call({bronze}), call({bronze})])
        self.scan.assert_not_called()
        start.assert_called_once()
        self.assertEqual(start.call_args.args[1:], (FORGING_RECIPES["azure_thunder_guard_1"], 1, 4))
        state = self.store.read()
        self.assertTrue(state.stale)
        self.assertEqual(state.delivery, {bronze: 35})
        self.assertEqual(state.equip_requests[0].status, ForgeStatus.OUT_OF_MATERIALS.value)
        self.assertEqual(state.equip_requests[0].done, 1)
        with patch("src.home.scheduler.claim_home") as claim:
            self.runner.advance()
            claim.assert_not_called()
            self.scan.assert_not_called()
            self.assertTrue(self.store.read().stale)
            self.assertEqual(self.store.read().stock[bronze], 65)
            self.scan.return_value = Counter({bronze: 35})
            self.runner.refresh()
            claim.assert_called_once_with(self.task)
        self.scan.assert_called_once_with()
        self.assertFalse(self.store.read().stale)
        self.assertEqual(self.store.read().stock[bronze], 35)
        self.assertEqual(self.store.read().delivery, {bronze: 35})

    def test_manual_visit_reopens_forge_one_wave_at_a_time_and_preserves_the_order(self) -> None:
        bronze, sword = 353016, 50016
        card = Order(bronze, 35)
        with self.store.edit() as state:
            state.snapshot({bronze: 100})
            state.order(Counter({bronze: card.quantity}), kiln=False, followup=[card])
            state.request_equipment(sword, 2)
        self._forge_ui([0, 1, 1, 2])
        self.read_counts.side_effect = [Counter({bronze: 55}), Counter({bronze: 45})]
        checkpoint = {}
        with patch.object(ForgePanel, "start_batch", return_value=1) as start:
            first = self.runner.manual_visit(checkpoint)
            self.assertTrue(first.progressed)
            self.assertGreater(first.check_at, 0)
            start.assert_called_once()
            self.read_counts.assert_called_once_with({bronze})
            state = self.store.read()
            request = state.equip_requests[0]
            self.assertEqual((request.baseline, request.current, request.done), (0, 1, 1))
            self.assertEqual((request.started, request.in_flight, request.remaining), (1, 0, 1))
            self.assertEqual(state.delivery_orders, [card])
            final = TerminalRunner(self.task, self.store).manual_visit(checkpoint)
        self.assertFalse(final.check_at)
        self.assertFalse(final.blocked)
        self.assertEqual(start.call_count, 2)
        self.assertEqual(self.read_counts.call_args_list, [call({bronze}), call({bronze})])
        self.scan.assert_not_called()
        state = self.store.read()
        self.assertFalse(state.equip_requests)
        self.assertEqual(state.equip_stock[sword], 2)
        self.assertEqual(state.delivery, {bronze: 35})
        self.assertEqual(state.delivery_orders, [card])
        self.assertTrue(state.stale)
        self.assertEqual(state.stock[bronze], 100)

    def test_missing_protected_ingredient_count_cannot_start_a_forge_wave(self) -> None:
        self._forge_ui([0])
        self.read_counts.return_value = Counter()
        runner = ForgeRunner(self.task, reserved={353016: 35, 300000: 10})
        result = runner.run(EQUIPMENT_TARGETS_BY_ID[50016], additional=1)
        self.assertEqual(result.status, ForgeStatus.READ_FAILED)
        self.assertEqual((result.started, result.in_flight), (0, 0))
        self.read_counts.assert_called_once_with({353016})
        self.enter.assert_not_called()
        self.scan.assert_not_called()

    def test_single_wave_recounts_before_yield_and_keeps_the_baseline_on_resume(self) -> None:
        self._forge_ui([0, 1, 1, 2])
        target = EQUIPMENT_TARGETS_BY_ID[50016]
        runner = ForgeRunner(self.task)
        progress = []
        with patch.object(ForgePanel, "start_batch", return_value=1) as start:
            first = runner.run(
                target,
                additional=2,
                single_wave=True,
                on_progress=lambda r: progress.append((r.status, r.done, r.in_flight)),
            )
            self.assertEqual(first.status, ForgeStatus.IN_PROGRESS)
            self.assertEqual((first.baseline, first.done, first.current_count), (0, 1, 1))
            self.assertEqual((first.claimed_batches, first.started, first.in_flight), (1, 1, 0))
            self.assertEqual(progress[-1], (ForgeStatus.IN_PROGRESS, 1, 0))
            start.assert_called_once()
            resumed = runner.run(
                target,
                additional=2,
                single_wave=True,
                baseline=first.baseline,
                previous_count=first.current_count,
                done=first.done,
            )
        self.assertEqual(resumed.status, ForgeStatus.COMPLETED)
        self.assertEqual((resumed.done, resumed.started, resumed.in_flight), (2, 1, 0))
        self.assertEqual(start.call_count, 2)
        self.read_counts.assert_not_called()
        self.scan.assert_not_called()

    def test_single_wave_without_a_target_drop_never_starts_another_wave(self) -> None:
        self._forge_ui([3, 3])
        with patch.object(ForgePanel, "start_batch", return_value=2) as start:
            result = ForgeRunner(self.task).run(EQUIPMENT_TARGETS_BY_ID[50016], additional=1, single_wave=True)
        self.assertEqual(result.status, ForgeStatus.IN_PROGRESS)
        self.assertEqual((result.current_count, result.done, result.in_flight, result.claimed_batches), (3, 0, 0, 1))
        start.assert_called_once()

    def test_single_wave_on_resume_collects_existing_slots_before_starting_another_wave(self) -> None:
        self._forge_ui([0, 1])
        self.queue.return_value = (None, 3, 0)
        with patch.object(ForgePanel, "start_batch") as start:
            result = ForgeRunner(self.task).run(
                EQUIPMENT_TARGETS_BY_ID[50016], additional=2, baseline=0, single_wave=True
            )
        self.assertEqual(result.status, ForgeStatus.IN_PROGRESS)
        self.assertEqual((result.done, result.started, result.in_flight), (1, 0, 0))
        self.observe.assert_called_once()
        start.assert_not_called()

    def test_single_wave_stale_baskets_still_reach_the_busy_limit(self) -> None:
        self._forge_ui([0] * (QUEUE_CAPACITY + 1))
        self.queue.return_value = (None, 0, QUEUE_CAPACITY)
        with patch.object(ForgePanel, "start_batch") as start:
            result = ForgeRunner(self.task).run(EQUIPMENT_TARGETS_BY_ID[50016], additional=1, single_wave=True)
        self.assertEqual(result.status, ForgeStatus.BUSY)
        self.assertEqual(self.enter.call_count, QUEUE_CAPACITY + 1)
        start.assert_not_called()

    def test_interrupted_first_claim_invalidates_ordinary_inventory_without_scanning(self) -> None:
        with self.store.edit() as state:
            state.snapshot({353016: 40})
            state.request_equipment(50016, 1)
        self._forge_ui([])
        self.claim.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.runner.run()
        self.assertTrue(self.store.read().stale)
        self.scan.assert_not_called()

    def test_smelt_below_credited_count_then_relaunch_credits_next_piece(self) -> None:
        with self.store.edit() as state:
            state.equip_requests.append(EquipRequest(50016, 3, done=2, baseline=0, current=2, checked=True))
        self._forge_ui([0, 1])
        self.enter.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.runner.run()
        req = self.store.read().equip_requests[0]
        self.assertEqual((req.done, req.current, req.baseline), (2, 0, 0))
        TerminalRunner(self.task, self.store).run()
        self.assertFalse(self.store.read().equip_requests)
        self.enter.assert_called_once()
        self.scan.assert_not_called()

    def test_interrupted_start_is_saved_before_click_and_blocks_retries(self) -> None:
        with self.store.edit() as state:
            state.request_equipment(50016, 3)
        self._forge_ui([0])

        def click(x: float, y: float, **_kwargs: object) -> None:
            if (x, y) == FORGE_START_POS:
                pending = self.store.read().equip_requests[0]
                self.assertTrue(pending.needs_review)
                self.assertEqual((pending.in_flight, pending.recipe), (2, "azure_thunder_guard_1"))
                raise TaskDisabledException()

        self.task.click.side_effect = click
        with (
            patch("src.home.forge.forge_quantity_controls_visible", return_value=True),
            patch("src.home.forge.forge_targeting_unset", return_value=True),
            patch.object(ForgePanel, "_quantity_preview", return_value=(None, 2)),
            patch.object(ForgePanel, "count_idle_slots", return_value=4),
            self.assertRaises(TaskDisabledException),
        ):
            self.runner.run()
        for idle in (2, 4):
            self.queue.return_value = (None, idle, 0)
            with self.assertRaisesRegex(HomeReadError, ForgeStatus.UNCONFIRMED.value):
                TerminalRunner(self.task, self.store).run()
        self.claim.assert_called_once()
        self.assertEqual(self.store.read().equip_requests[0].in_flight, 2)

    def test_resume_drains_occupied_slots_and_recounts_before_new_start(self) -> None:
        with self.store.edit() as state:
            state.equip_requests.append(EquipRequest(50016, 1, baseline=0, checked=True, started=2))
        self._forge_ui([0, 1])
        self.queue.return_value = (None, 2, 0)
        with patch.object(ForgePanel, "start_batch") as start:
            self.runner.run()
        start.assert_not_called()
        self.assertEqual(self.observe.call_args.kwargs["active_slots"], 2)
        self.assertTrue(self.observe.call_args.kwargs["drain_all"])
        self.assertEqual(self.claim.call_count, 2)
        self.assertFalse(self.store.read().equip_requests)

    def test_deleted_or_replaced_request_does_not_restart_or_get_cleared(self) -> None:
        self._forge_ui([0, 0])
        for change in ("delete", "increase"):
            with self.subTest(change=change), self.store.edit() as state:
                state.request_equipment(50016, 2)

            def replace_request(*_args: object) -> int:
                with self.store.edit() as state:
                    state.remove_equipment_request(50016)
                    if change == "increase":
                        state.request_equipment(50016, 20)
                return 1

            with patch.object(ForgePanel, "start_batch", side_effect=replace_request) as start:
                with self.assertRaisesRegex(HomeReadError, "运行记录已变化"):
                    self.runner.run()
                start.assert_called_once()
            remaining = self.store.read().equip_requests
            self.assertEqual([r.quantity for r in remaining], [] if change == "delete" else [20])

    def test_shortage_leaves_forge_before_next_request_collects(self) -> None:
        with self.store.edit() as state:
            state.request_equipment(50016, 1)
            state.request_equipment(50144, 1)
        self._forge_ui([0, 5])
        self.materials.side_effect = InsufficientMaterials()
        visits = Mock()
        visits.attach_mock(self.claim, "claim")
        visits.attach_mock(self.leave, "leave")
        self.runner.run()
        self.assertEqual([c[0] for c in visits.mock_calls], ["claim", "leave", "claim", "leave"])
        self.assertEqual(self.store.read().equip_stock, {50016: 0, 50144: 5})

    def test_terminal_state_equipment_requests_plus_n_semantics_rebind_and_cancel(self) -> None:
        self.assertEqual(MIN_EQUIP_QUANTITY, 1)
        self.assertEqual(MAX_EQUIP_QUANTITY, 999)
        self.assertEqual(MIN_EQUIP_TARGET, MIN_EQUIP_QUANTITY)
        self.assertEqual(MAX_EQUIP_TARGET, MAX_EQUIP_QUANTITY)

        wood, board = 300000, 350000
        bracelet = 50045  # 云霞涌
        sword = 50144  # 无瑕重刃
        state = TerminalState(account="acc_1")
        state.rules[board] = Rule(5, 2)

        for bad_item, bad_qty in (
            (wood, 1),
            (99999, 1),
            (50045.0, 1),
            (True, 1),
            (bracelet, 0),
            (bracelet, MAX_EQUIP_QUANTITY + 1),
            (bracelet, True),
            (bracelet, 2.0),
        ):
            with self.assertRaises(ValueError):
                state.request_equipment(bad_item, bad_qty)  # ty: ignore[invalid-argument-type]

        state.request_equipment(bracelet, 5)
        self.assertEqual(
            state.equip_requests,
            [EquipRequest(item=bracelet, quantity=5, done=0, baseline=None, current=0, checked=False)],
        )
        self.assertEqual(state.equip_requests[0].remaining, 5)

        # Updating when 0 < done < new quantity preserves existing baseline & done progress!
        state.equip_requests[0].baseline = 12
        state.equip_requests[0].done = 3
        state.equip_requests[0].started = 4
        state.equip_requests[0].in_flight = 2
        state.equip_requests[0].status = ForgeStatus.OUT_OF_MATERIALS.value
        state.equip_stock[bracelet] = 15
        state.request_equipment(bracelet, 8)
        self.assertEqual(len(state.equip_requests), 1)
        self.assertEqual(
            state.equip_requests[0],
            EquipRequest(
                item=bracelet,
                quantity=8,
                done=3,
                baseline=12,
                current=15,
                checked=True,
                started=4,
                in_flight=0,
                status="",
            ),
        )
        self.assertEqual(state.equip_requests[0].remaining, 5)

        # Updating with quantity <= done resets done=0 and baseline=None for a fresh +quantity round!
        state.request_equipment(bracelet, 2)
        self.assertEqual(state.equip_requests[0].quantity, 2)
        self.assertEqual(state.equip_requests[0].done, 0)
        self.assertIsNone(state.equip_requests[0].baseline)
        self.assertEqual(state.equip_requests[0].remaining, 2)

        # New request for an item already in equip_stock pre-fills current & checked=True, but keeps baseline=None!
        state.equip_stock[sword] = 6
        state.request_equipment(sword, 4)
        self.assertEqual(
            state.equip_requests[1],
            EquipRequest(item=sword, quantity=4, done=0, baseline=None, current=6, checked=True),
        )

        # Ordinary snapshot never clears or overwrites equip_stock or equip_requests
        state.snapshot({wood: 20})
        self.assertEqual(state.equip_stock, {bracelet: 15, sword: 6})
        self.assertEqual([r.item for r in state.equip_requests], [bracelet, sword])

        # Account rebind is blocked while equip_requests is non-empty
        with self.assertRaises(ValueError):
            state.rebind("acc_2")

        state.remove_equipment_request(bracelet)
        self.assertEqual([r.item for r in state.equip_requests], [sword])

        # cancel_pending clears equip_requests while preserving observed equip_stock and rules
        state.cancel_pending()
        self.assertEqual(state.equip_requests, [])
        self.assertEqual(state.equip_stock, {bracelet: 15, sword: 6})
        self.assertIn(board, state.rules)
        self.assertTrue(state.stale)

        # Once requests are cleared, rebind clears both equip_stock and equip_requests
        state.rebind("acc_2")
        self.assertEqual(state.account, "acc_2")
        self.assertEqual(state.equip_stock, {})
        self.assertEqual(state.equip_requests, [])

    def test_terminal_store_backward_compatibility_and_strict_equipment_validation(self) -> None:
        bracelet = 50045
        sword = 50144
        with self.store.edit() as state:
            state.snapshot({300000: 12})
            state.equip_stock[bracelet] = 15
            state.request_equipment(bracelet, 3)
            state.equip_requests[0].baseline = 15
            state.equip_requests[0].done = 1
            state.request_equipment(sword, MAX_EQUIP_QUANTITY)

        reloaded = TerminalStore(self.store.path).read()
        self.assertEqual(reloaded.equip_stock, {bracelet: 15})
        self.assertEqual(
            reloaded.equip_requests,
            [
                EquipRequest(item=bracelet, quantity=3, done=1, baseline=15, current=15, checked=True),
                EquipRequest(item=sword, quantity=MAX_EQUIP_QUANTITY, done=0, baseline=None, current=0, checked=False),
            ],
        )
        self.assertEqual(reloaded.equip_requests[0].remaining, 2)

        # Legacy v2 file without equip_stock / equip_requests loads seamlessly
        raw = json.loads(self.store.path.read_text(encoding="utf-8"))
        legacy = {k: v for k, v in raw.items() if k not in ("equip_stock", "equip_requests")}
        self.store.path.write_text(json.dumps(legacy), encoding="utf-8")
        legacy_state = self.store.read()
        self.assertEqual(legacy_state.equip_stock, {})
        self.assertEqual(legacy_state.equip_requests, [])

        invalid_payloads = (
            {"equip_stock": []},
            {"equip_stock": {"300000": 1}},
            {"equip_stock": {"50045": -1}},
            {"equip_stock": {"50045": True}},
            {"equip_stock": {"050045": 1, "50045": 2}},
            {"equip_stock": {"bad": 1}},
            {"equip_requests": {}},
            {"equip_requests": ["not_a_dict"]},
            {"equip_requests": [{"item": 300000, "quantity": 1}]},
            {"equip_requests": [{"item": bracelet, "quantity": 0}]},
            {"equip_requests": [{"item": bracelet, "quantity": MAX_EQUIP_QUANTITY + 1}]},
            {"equip_requests": [{"item": bracelet, "quantity": 3, "done": -1}]},
            {"equip_requests": [{"item": bracelet, "quantity": 3, "done": 4}]},
            {"equip_requests": [{"item": bracelet, "quantity": 3, "done": True}]},
            {"equip_requests": [{"item": bracelet, "quantity": 3, "baseline": -1}]},
            {"equip_requests": [{"item": bracelet, "quantity": 3, "baseline": True}]},
            {"equip_requests": [{"item": bracelet, "quantity": 3, "baseline": "15"}]},
            {"equip_requests": [{"item": bracelet, "quantity": 2, "in_flight": 5}]},
            {"equip_requests": [{"item": bracelet, "quantity": 2, "in_flight": -1}]},
            {"equip_requests": [{"item": bracelet, "quantity": 2, "checked": 1}]},
            {"equip_requests": [{"item": bracelet, "quantity": 2, "current": -1}]},
            {"equip_requests": [{"item": bracelet, "quantity": 2, "started": -1}]},
            {"equip_requests": [{"item": bracelet, "quantity": 2, "recipe": 123}]},
            {"equip_requests": [{"item": bracelet, "quantity": 2, "status": None}]},
            {"equip_requests": [{"item": bracelet, "quantity": 2}, {"item": bracelet, "quantity": 5}]},
        )
        for invalid in invalid_payloads:
            with self.subTest(invalid=invalid):
                self.store.path.write_text(json.dumps(raw | invalid), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.store.read()

    def test_forge_runner_plus_n_baseline_locking_smelt_adjustment_and_terminal_resume(self) -> None:
        bracelet = 50045
        target_obj = EQUIPMENT_TARGETS_BY_ID[bracelet]
        dummy = np.zeros((10, 10, 3), np.uint8)

        # 1) Fresh +3 request when player already has 15 in backpack:
        #    locks baseline=15, target=18; wave 1 drops +2 -> have=17 (done=2, remaining=1); then user stops!
        with self.store.edit() as state:
            state.equip_stock[bracelet] = 10  # stale historical cache, must NOT become baseline!
            state.request_equipment(bracelet, 3)

        observed_before_count: list[tuple[dict[int, int], EquipRequest]] = []
        stop_after_wave1 = False

        def count_side_effect_run1(_eq: EquipmentTarget) -> int:
            nonlocal stop_after_wave1
            if not stop_after_wave1:
                stop_after_wave1 = True
                return 15
            return 17

        enter_calls = 0

        def enter_then_stop(_panel: ForgePanel) -> bool:
            nonlocal enter_calls
            enter_calls += 1
            if enter_calls == 2:
                raise TaskDisabledException()
            return True

        self.task.next_frame = Mock(return_value=dummy)
        runner = TerminalRunner(self.task, self.store)
        with (
            patch("src.home.scheduler.HomeInventory") as ordinary_inv_cls,
            patch("src.home.scheduler.claim_home") as ordinary_claim,
            patch("src.home.forge.claim_home"),
            patch.object(HomeInventory, "count_equipment", side_effect=count_side_effect_run1),
            patch.object(ForgeRunner, "_enter_forge", side_effect=enter_then_stop),
            patch.object(ForgeRunner, "_leave_forge"),
            patch.object(ForgeRunner, "_observe_wave_on_forge", return_value=(dummy, 0, 4)),
            patch.object(ForgePanel, "read_queue", return_value=(dummy, 4, 0)),
            patch.object(ForgePanel, "open_recipe", return_value=dummy),
            patch.object(ForgePanel, "ensure_materials", return_value=dummy),
            patch.object(ForgePanel, "start_batch", return_value=4),
        ):
            # advance() ignores equipment requests completely
            self.assertFalse(runner.advance().progressed)
            with self.store.edit() as s:
                s.updated = 0
                s.stale = True
            ordinary_inv_cls.reset_mock()
            ordinary_claim.reset_mock()

            # Intercept first store edit to verify checked=False preserves cached stock=10 and baseline=None
            orig_edit = self.store.edit

            def spy_edit():
                cm = orig_edit()
                if len(observed_before_count) == 1:
                    snap = self.store.read()
                    observed_before_count.append((dict(snap.equip_stock), snap.equip_requests[0]))
                elif not observed_before_count:
                    observed_before_count.append(({}, EquipRequest(item=bracelet, quantity=3)))
                return cm

            with patch.object(self.store, "edit", side_effect=spy_edit), self.assertRaises(TaskDisabledException):
                runner.run()

        ordinary_inv_cls.return_value.scan.assert_not_called()
        ordinary_claim.assert_not_called()
        self.assertEqual(observed_before_count[1][0], {bracelet: 10})
        self.assertIsNone(observed_before_count[1][1].baseline)

        paused = self.store.read()
        self.assertEqual(paused.equip_stock, {bracelet: 17})
        self.assertEqual(len(paused.equip_requests), 1)
        paused_req = paused.equip_requests[0]
        self.assertEqual((paused_req.baseline, paused_req.done, paused_req.remaining), (15, 2, 1))
        self.assertEqual(
            (paused_req.current, paused_req.started, paused_req.in_flight, paused_req.status), (17, 4, 0, "")
        )

        # 2) Player smelts 4 old duplicates while paused (have drops 17 -> 13 < 15 + 2), then resumes!
        #    Runner adjusts baseline = 13 - 2 = 11, keeps done=2 (still only 1 remaining, target=14),
        #    forges 1 wave (+2 started -> cumulative started=6), recounts have=14 -> done=3 -> COMPLETED & removed!
        with (
            patch("src.home.forge.claim_home"),
            patch.object(HomeInventory, "count_equipment", side_effect=[13, 14]),
            patch.object(ForgeRunner, "_enter_forge", return_value=True),
            patch.object(ForgeRunner, "_leave_forge"),
            patch.object(ForgeRunner, "_observe_wave_on_forge", return_value=(dummy, 2, 2)),
            patch.object(ForgePanel, "read_queue", return_value=(dummy, 4, 0)),
            patch.object(ForgePanel, "open_recipe", return_value=dummy),
            patch.object(ForgePanel, "ensure_materials", return_value=dummy),
            patch.object(ForgePanel, "start_batch", return_value=2) as resume_start,
        ):
            runner.run()

        resume_start.assert_called_once()
        resumed_done = self.store.read()
        self.assertEqual(resumed_done.equip_stock, {bracelet: 14})
        self.assertEqual(resumed_done.equip_requests, [])

        # 3) Resumed request where prior wave finished offline (baseline=15, quantity=2, done=0, observed have=17):
        #    completes immediately after claim_home + count_equipment without entering forge!
        with self.store.edit() as s:
            s.equip_requests.append(EquipRequest(item=bracelet, quantity=2, baseline=15, done=0))

        with (
            patch("src.home.forge.claim_home") as claim_zero_start,
            patch.object(HomeInventory, "count_equipment", return_value=17) as count_zero_start,
            patch.object(ForgeRunner, "_enter_forge") as enter_zero_start,
        ):
            runner.run()

        claim_zero_start.assert_called_once()
        count_zero_start.assert_called_once_with(target_obj)
        enter_zero_start.assert_not_called()
        self.assertEqual(self.store.read().equip_stock[bracelet], 17)
        self.assertEqual(self.store.read().equip_requests, [])

    def test_terminal_runner_mixed_blocked_items_multi_equip_continuation_errors_and_stop_cleanup(self) -> None:
        board = 350000
        wood = 300000
        purple = 50026  # 流光之音
        locked_gold = 50132  # 旷野烈阳
        sword = 50144  # 无瑕重刃

        with self.store.edit() as state:
            state.snapshot({wood: 6})  # Only the current recipe read can confirm a shortage.
            state.request(board, 2)
            state.request_equipment(purple, 3)
            state.request_equipment(locked_gold, 1)
            state.request_equipment(sword, 2)

        def multi_forge_side_effect(
            equip: EquipmentTarget,
            target_count: int = 0,
            *,
            additional: int | None = None,
            baseline: int | None = None,
            done: int = 0,
            previous_count: int | None = None,
            on_progress: object = None,
            single_wave: bool = False,
        ) -> ForgeRunResult:
            self.assertFalse(single_wave)
            self.assertIsNotNone(additional)
            self.assertIsNone(baseline)
            self.assertEqual(done, 0)
            assert additional is not None and callable(on_progress)
            if equip.item.item_id == purple:
                res = ForgeRunResult(
                    equipment=equip,
                    target=additional,
                    current_count=0,
                    checked=True,
                    baseline=0,
                    done=0,
                    active_recipe_key="torrent_guard_3",
                    status=ForgeStatus.OUT_OF_MATERIALS,
                )
                on_progress(res)
                return res
            if equip.item.item_id == locked_gold:
                res = ForgeRunResult(
                    equipment=equip,
                    target=5 + additional,
                    current_count=5,
                    checked=True,
                    baseline=5,
                    done=0,
                    active_recipe_key="azure_thunder_guard_4",
                    status=ForgeStatus.RECIPE_LOCKED,
                )
                on_progress(res)
                return res
            res = ForgeRunResult(
                equipment=equip,
                target=6 + additional,
                current_count=6 + additional,
                checked=True,
                baseline=6,
                done=additional,
                active_recipe_key=equip.candidates[0].recipe_key,
                status=ForgeStatus.COMPLETED,
            )
            on_progress(res)
            return res

        runner = TerminalRunner(self.task, self.store)
        with (
            patch("src.home.scheduler.HomeInventory") as inv_cls,
            patch.object(runner, "_read_inputs", return_value={wood: 0}) as read_inputs,
            patch("src.home.scheduler.ForgeRunner") as forge_cls,
        ):
            forge_cls.return_value.run.side_effect = multi_forge_side_effect
            runner.run()
        read_inputs.assert_called_once_with({board}, {wood})
        inv_cls.assert_not_called()

        after_mixed = self.store.read()
        # Ordinary blocked request preserved, completed sword removed, shortage & locked requests kept!
        self.assertEqual(len(after_mixed.pending), 1)
        self.assertEqual(after_mixed.equip_stock, {purple: 0, locked_gold: 5, sword: 8})
        self.assertEqual([r.item for r in after_mixed.equip_requests], [purple, locked_gold])
        self.assertEqual(after_mixed.equip_requests[0].status, ForgeStatus.OUT_OF_MATERIALS.value)
        self.assertEqual(after_mixed.equip_requests[0].baseline, 0)
        self.assertTrue(after_mixed.equip_requests[0].checked)
        self.assertEqual(after_mixed.equip_requests[1].status, ForgeStatus.RECIPE_LOCKED.value)
        self.assertEqual(after_mixed.equip_requests[1].baseline, 5)

        # User Stop (TaskDisabledException) mid-wave resets in_flight=0 and IN_PROGRESS status=""
        with self.store.edit() as s:
            s.requests.clear()
            s.equip_requests.clear()
            s.request_equipment(sword, 10)

        def stop_mid_wave(
            equip: EquipmentTarget,
            target_count: int = 0,
            *,
            additional: int | None = None,
            baseline: int | None = None,
            done: int = 0,
            previous_count: int | None = None,
            on_progress: object = None,
            single_wave: bool = False,
        ) -> ForgeRunResult:
            self.assertFalse(single_wave)
            assert additional is not None and callable(on_progress)
            on_progress(
                ForgeRunResult(
                    equipment=equip,
                    target=6 + additional,
                    current_count=8,
                    checked=True,
                    baseline=6,
                    done=2,
                    started=4,
                    in_flight=4,
                    active_recipe_key=equip.candidates[0].recipe_key,
                    status=ForgeStatus.IN_PROGRESS,
                )
            )
            raise TaskDisabledException()

        with patch("src.home.scheduler.ForgeRunner") as forge_cls:
            forge_cls.return_value.run.side_effect = stop_mid_wave
            with self.assertRaises(TaskDisabledException):
                runner.run()

        stopped = self.store.read().equip_requests[0]
        self.assertEqual((stopped.baseline, stopped.done, stopped.remaining), (6, 2, 8))
        self.assertEqual(stopped.current, 8)
        self.assertTrue(stopped.checked)
        self.assertEqual(stopped.started, 4)
        self.assertEqual(stopped.in_flight, 0)
        self.assertEqual(stopped.status, "")

        # Retain the quantity when the click outcome is unknown.
        for err_status in (
            ForgeStatus.BUSY,
            ForgeStatus.READ_FAILED,
            ForgeStatus.BUILDING_NOT_FOUND,
            ForgeStatus.UNCONFIRMED,
        ):
            with (
                self.subTest(err_status=err_status),
                patch("src.home.scheduler.ForgeRunner") as forge_cls,
            ):
                forge_cls.return_value.run.return_value = ForgeRunResult(
                    equipment=EQUIPMENT_TARGETS_BY_ID[sword],
                    target=16,
                    current_count=8,
                    checked=True,
                    baseline=6,
                    done=2,
                    started=2,
                    in_flight=2,
                    status=err_status,
                )
                with self.assertRaises(HomeReadError) as ctx:
                    runner.run()
                self.assertEqual(str(ctx.exception), err_status.value)
                saved_req = self.store.read().equip_requests[0]
                self.assertEqual(saved_req.in_flight, 2 if err_status is ForgeStatus.UNCONFIRMED else 0)
                self.assertEqual(saved_req.status, err_status.value)


if __name__ == "__main__":
    unittest.main()
