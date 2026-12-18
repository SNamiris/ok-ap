"""Building identity must be available from one frame, even during a work cycle."""

import unittest
from functools import cache
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from src.data.home_buildings import HomeBuilding
from src.data.home_recipes import RECIPES_BY_BUILDING
from src.image.home_buildings import building_grid_clear, find_building_cards, matches_building_detail
from tools.game_cdn import GameResources
from tools.home.buildings import BuildingCatalog
from tools.home.tables import HomeTables
from tools.home.textures import HomeTextures

ROOT = Path(__file__).resolve().parents[1]
GRIDS = {
    "home_buildings_idle": (
        "hatch_station cooking_pot resonance elemental_kiln",
        "mill forge workshop tannery",
        "weavery smeltery cooking_shop alchemy",
    ),
    "home_hatch_list": (
        "cooking_pot furnace wind_copper_mine elemental_altar",
        "alchemy feeding_point hatch_station elemental_kiln",
    ),
    "screenshot_20261127_221128": (
        "workbench starlight_mine orchard resonance",
        "cooking_pot furnace alchemy wind_copper_mine",
    ),
    "screenshot_20261213_010652": (
        "tanning_table mill wind_copper_mine spinning_wheel",
        "forge furnace workshop smeltery",
    ),
}


def read(path):
    return cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_UNCHANGED)


@cache
def _original_frames():
    # Never download game packs during unit tests. A normal extraction populates this cache.
    resources = GameResources("cn")
    missing = unittest.SkipTest("Source frames require the local CN cache from tools/extract_home.py")
    with patch("tools.game_cdn.requests.get", side_effect=missing):
        catalog = BuildingCatalog(HomeTables(resources.archive, resources.archive.languages[0]))
        source = HomeTextures(resources)
        frames = {}
        for building in HomeBuilding:
            if building.template and building.template not in frames:
                row = catalog.records[building.game_id]
                frames[building.template] = source.sprites(row["icon"], row.get("animation"))
        return frames


def sprites(building):
    return _original_frames()[building.template]


def render(frame, sprite):
    rgba = cv2.resize(sprite, (124, 112))
    alpha = rgba[:, :, 3:] / 255
    patch = frame[356:468, 242:366]
    patch[:] = rgba[:, :, :3] * alpha + (95, 193, 145) * (1 - alpha)
    return patch


class BuildingRecognitionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Some IDs reference exactly the same art. Count each distinct appearance once.
        cls.appearances = {}
        for building in HomeBuilding:
            if building.template:
                cls.appearances.setdefault(building.template, building)
        cls.addClassCleanup(_original_frames.cache_clear)
        cls.worker = read(ROOT / "tests/fixtures/home_orders/assigned_smeltery.png")[26:113, 188:234, :3]
        cls.harvest = read(ROOT / "ok_templates/screenshot_20261127_221128.png")[198:252, 573:639, :3]

    def test_real_grids_include_obstructed_cells_and_no_extra_matches(self):
        for name, rows in GRIDS.items():
            frame = read(ROOT / f"ok_templates/{name}.png")
            expected = [((i, j), key) for i, row in enumerate(rows) for j, key in enumerate(row.split())]
            for height in (720, 1080, 1440, 2160):
                with self.subTest(name=name, height=height):
                    screen = cv2.resize(frame, (height * 16 // 9, height))
                    self.assertTrue(building_grid_clear(screen))
                    found = []
                    for building in self.appearances.values():
                        for cell, box in find_building_cards(screen, building).items():
                            found.append((cell, building.value))
                            self.assertAlmostEqual(box.center()[0] * 1080 / height, 303 + 347 * cell[1], delta=4)
                    self.assertCountEqual(found, expected)

    def test_real_book_screens_match_only_the_expected_production_building(self):
        for path in (ROOT / "ok_templates").glob("home_recipes_*.png"):
            with self.subTest(path=path.name):
                frame = read(path)
                found = [b for b in RECIPES_BY_BUILDING if matches_building_detail(frame, b)]
                self.assertEqual(len(found), 1)
                self.assertTrue(path.name.startswith(f"home_recipes_{found[0].value}_"), found)

    def test_equipment_and_collection_books_distinguish_shared_mine_sprites(self):
        for expected in [HomeBuilding.FORGE, *(b for b in HomeBuilding if b.collection_layout)]:
            sample = read(ROOT / "tests/fixtures/home_buildings" / f"{expected.value}.png")
            frame = np.zeros((1080, 1920, 3), np.uint8)
            x, y = (88, 420) if expected == HomeBuilding.FORGE else (288, 264)
            frame[y : y + sample.shape[0], x : x + sample.shape[1]] = sample
            for height in (720, 1080, 1440, 2160):
                with self.subTest(expected=expected, height=height):
                    screen = cv2.resize(frame, (height * 16 // 9, height))
                    found = [b for b in HomeBuilding if matches_building_detail(screen, b)]
                    self.assertEqual(found, [expected])
            if expected.preview_icon:
                # An ambiguous mineral pile alone is not enough to identify its ore.
                frame[540:650, 290:408] = 0
                self.assertFalse(matches_building_detail(frame, expected))

    def test_all_static_icons_and_every_animation_phase(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        for building in HomeBuilding:
            if not building.template:
                self.assertEqual(find_building_cards(frame, building), {})
                self.assertFalse(matches_building_detail(frame, building))
                continue
            for index, sprite in enumerate(sprites(building)):
                with self.subTest(building=building, phase=index):
                    patch = render(frame, sprite)
                    self.assertTrue(find_building_cards(frame, building))
                    clean = patch.copy()
                    patch[25:, 78:] = self.worker
                    self.assertTrue(find_building_cards(frame, building), "worker")
                    patch[:] = clean
                    patch[:54, :66] = self.harvest
                    self.assertTrue(find_building_cards(frame, building), "harvest")

    def test_small_occluded_sprites_survive_downscaling(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        for building, phase in (
            (HomeBuilding.ARMOR_SHOP, 0),
            (HomeBuilding.FORGE, 7),
            (HomeBuilding.HATCH_STATION, 29),
            (HomeBuilding.WIND_COPPER_MINE, 2),
            (HomeBuilding.ORCHARD, 3),
        ):
            sprite = sprites(building)[phase]
            with self.subTest(building=building):
                patch = render(frame, sprite)
                if building == HomeBuilding.ORCHARD:
                    patch[:54, :66] = self.harvest
                else:
                    patch[25:, 78:] = self.worker
                self.assertTrue(find_building_cards(cv2.resize(frame, (1280, 720)), building))

    def test_shared_effects_and_similar_roofs_do_not_identify_other_buildings(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        for group in (
            (HomeBuilding.STARLIGHT_MINE, HomeBuilding.WIND_COPPER_MINE),
            (HomeBuilding.WORKSHOP, HomeBuilding.ARMOR_SHOP, HomeBuilding.FORGE),
            (HomeBuilding.FURNACE, HomeBuilding.SMELTERY),
        ):
            for source in group:
                for index, sprite in enumerate(sprites(source)):
                    render(frame, sprite)
                    for other in group:
                        if source != other:
                            with self.subTest(source=source, other=other, phase=index):
                                self.assertFalse(find_building_cards(frame, other))

    def test_occluders_alone_and_missing_frames_are_not_buildings(self):
        frame = np.full((1080, 1920, 3), (95, 193, 145), np.uint8)
        frame[381:468, 320:366] = self.worker
        frame[356:410, 242:308] = self.harvest
        for building in self.appearances.values():
            with self.subTest(building=building):
                self.assertFalse(find_building_cards(frame, building))
                self.assertFalse(matches_building_detail(None, building))
                self.assertFalse(find_building_cards(None, building))
