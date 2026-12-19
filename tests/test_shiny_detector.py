"""Replay field and minimap sightings through the live badge detector and confirmation gate."""

import math
import unittest
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from src.image.kibo_hunt import ShinyConfirmation, special_kibo_badges

FIXTURES = Path(__file__).parent / "fixtures" / "kibo"


class TestShinyDetector(unittest.TestCase):
    def test_minimap_and_field_each_require_two_fresh_sightings_beside_an_egg(self):
        frame = cv2.imread(str(FIXTURES / "shiny_flight.png"))
        assert frame is not None
        for size in ((960, 540), (1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
            with self.subTest(size=size):
                image = cv2.cvtColor(cv2.resize(frame, size), cv2.COLOR_BGR2BGRA)
                track = ShinyConfirmation()
                capture = SimpleNamespace(frame_timestamp=1.0)
                self.assertEqual(track.scan(image, capture), ())
                self.assertTrue(track.pending)
                self.assertEqual(track.scan(image.copy(), capture), ())
                capture.frame_timestamp = 1.1
                self.assertEqual(track.scan(image, capture), ())
                capture.frame_timestamp = 1.2
                minimap, field = track.scan(image.copy(), capture)
                self.assertTrue(minimap.minimap)
                self.assertFalse(field.minimap)
                self.assertLessEqual(math.dist(minimap.right_ear(), (80, 66)), 3)
                self.assertLessEqual(math.dist(field.right_ear(), (320, 416)), 4)
                capture.frame_timestamp = 2.0
                self.assertEqual(track.scan(image.copy(), capture), ())

    def test_old_false_alerts_do_not_match_at_their_original_screen_positions(self):
        # Interior crops exclude the green outlines of the original notifications.
        for name, x, y in (
            ("map_wing", 50, 160),
            ("blue_flower", 260, 550),
            ("team_hud", 1768, 114),
            ("gold_border", 694, 570),
            ("lilac_spike", 1574, 626),
            ("lilac_cluster", 1458, 782),
            ("enemy_status", 736, 336),
            ("light_column", 431, 422),
            ("combat_glow", 882, 572),
            ("edge_glow", 1880, 780),
            ("overlapping_flowers", 792, 848),
            ("costume_trim", 958, 872),
            ("purple_stem", 1062, 814),
            ("elite_label", 984, 270),
            ("fire_grass", 1214, 570),
            ("meadow", 750, 520),
        ):
            with self.subTest(name=name):
                crop = cv2.imread(str(FIXTURES / f"shiny_false_{name}.png"))
                assert crop is not None
                h, w = crop.shape[:2]
                scale = 1 if name == "light_column" else 2
                frame = np.zeros((540 * scale, 960 * scale, 3), np.uint8)
                frame[y : y + h, x : x + w] = crop
                self.assertEqual(list(special_kibo_badges(frame)), [])
