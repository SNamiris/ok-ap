import math
import unittest
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np

from src.image.kibo_hunt import confirmed_markers, special_kibo_markers

FIXTURES = Path(__file__).parent / "fixtures" / "kibo"


def insert(frame, name, x, y, scale=1):
    patch = cv2.imread(str(FIXTURES / (name + ".png")))
    if patch is None:
        raise FileNotFoundError(name)
    if scale != 1:
        patch = cv2.resize(patch, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
    h, w = patch.shape[:2]
    frame[y : y + h, x : x + w] = patch


class TestShinyDetector(unittest.TestCase):
    def test_minimap_and_field_each_report_only_the_shiny_beside_an_egg(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        insert(frame, "shiny_minimap_pair", 66, 140)
        # Keep the ordinary field egg from shiny_flash_pair alongside a clearly visible shiny badge.
        insert(frame, "shiny_flash_pair", 600, 400)
        insert(frame, "shiny_gold_ring", 600, 400)
        for size in ((1280, 720), (1920, 1080), (2560, 1440)):
            with self.subTest(size=size):
                image = cv2.cvtColor(cv2.resize(frame, size), cv2.COLOR_BGR2BGRA)
                minimap, field = special_kibo_markers(image)
                self.assertLessEqual(math.dist(minimap, (52, 86)), 3)
                self.assertLessEqual(math.dist(field, (339, 234)), 4)

    def test_badge_over_pink_hair_without_distance_or_hud(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        insert(frame, "shiny_purple_composite", 600, 400)
        hud, ocr = Mock(), Mock()
        (marker,) = confirmed_markers(frame, hud, ocr)
        self.assertLessEqual(math.dist(marker, (345, 250)), 4)
        hud.assert_not_called()
        ocr.assert_not_called()

    def test_hair_and_purple_creature_do_not_trigger(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        insert(frame, "portal_hair", 600, 400)
        insert(frame, "purple_kibo_body", 1100, 640, scale=2)
        for size in ((1280, 720), (1920, 1080), (2560, 1440)):
            with self.subTest(size=size):
                self.assertEqual(list(special_kibo_markers(cv2.resize(frame, size))), [])

    def test_minimap_badge_near_neighboring_hud_button(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        insert(frame, "shiny_near_hud", 0, 0)
        (marker,) = special_kibo_markers(frame)
        self.assertLessEqual(math.dist(marker, (51, 86)), 4)

    def test_minimap_transitions_and_obscured_flashes_do_not_trigger(self):
        for name in ("minimap_question", "minimap_empty_rings", "shiny_arrow_overlap", "shiny_halo"):
            with self.subTest(name=name):
                frame = np.zeros((1080, 1920, 3), np.uint8)
                insert(frame, name, 0, 0)
                self.assertEqual(list(special_kibo_markers(frame)), [])
        with self.subTest(name="shiny_flash_pair_blown_out"):
            frame = np.zeros((1080, 1920, 3), np.uint8)
            insert(frame, "shiny_flash_pair", 600, 400)
            self.assertEqual(list(special_kibo_markers(frame)), [])

    def test_no_frame(self):
        for frame in (None, np.empty((0, 0, 3), np.uint8)):
            self.assertEqual(list(special_kibo_markers(frame)), [])
