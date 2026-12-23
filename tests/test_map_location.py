"""Map recognition from shipped gameplay crops, including ambiguous player markers."""

import math
import unittest
from pathlib import Path

import cv2
import numpy as np

from src.data.game_map import map_catalog
from src.image.map_location import locate_map_view, locate_player

FIXTURES = Path(__file__).parent / "fixtures" / "map"


def map_frame(name):
    # Only the central crop of each live observation is shipped. The missing 81% is occluded.
    crop = cv2.imread(str(FIXTURES / f"{name}.webp"))
    frame = np.zeros((1080, 1920, 3), np.uint8)
    frame[298:782, 548:1372] = crop
    return frame


class TestMapLocation(unittest.TestCase):
    def test_known_spawns_require_an_unambiguous_player_marker(self):
        for name, area_id, point_id, heading in (
            ("valley", 100000, 1000001, 108),
            ("village", 200000, 2000001, 106),  # Clamped map, marker is 111 screen pixels off centre.
            ("ranch", 701001, 70103, 225),
        ):
            with self.subTest(map=name):
                position = locate_player(map_frame(name), recentered=True)
                if position is None:
                    self.fail(f"Could not identify the player on {name}")
                self.assertEqual(position.area_id, area_id)
                expected = map_catalog()[area_id].waypoint(point_id)
                assert expected.spawn_xz is not None
                self.assertLess(math.dist((position.x, position.z), expected.spawn_xz), 0.25)
                self.assertAlmostEqual(position.heading_deg, heading, delta=3)

        frame = map_frame("village")
        original = frame[514:566, 1045:1097].copy()
        frame[514:566, 1045:1097] = 0
        view = locate_map_view(frame)
        assert view is not None
        self.assertEqual(view.area.id, 200000)
        self.assertIsNone(locate_player(frame, view))
        frame[414:466, 845:897] = original
        frame[514:566, 934:986] = original
        self.assertIsNone(locate_player(frame, view))
        self.assertIsNone(locate_player(frame, view, recentered=True))
