import math
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok import Box

from src.core.base_mixin.runtime_mixin import RuntimeMixin
from src.image.kibo_hunt import confirmed_markers, special_kibo_badges, special_kibo_markers
from src.yolo.shiny_detector import MINIMAP_CONFIDENCE, _badge_boxes, shiny_detector
from src.yolo.shiny_views import PAD_COLOR, ShinyLayout, rect_size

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
        # Original held-out flight screenshot. Both views contain a badge and an ordinary egg.
        frame = cv2.imread(str(FIXTURES / "shiny_flight.png"))
        assert frame is not None
        for size in ((1280, 720), (1920, 1080), (2560, 1440)):
            with self.subTest(size=size):
                image = cv2.cvtColor(cv2.resize(frame, size), cv2.COLOR_BGR2BGRA)
                minimap, field = special_kibo_markers(image)
                self.assertLessEqual(math.dist(minimap, (80, 66)), 3)
                self.assertLessEqual(math.dist(field, (320, 416)), 4)

    def test_field_badge_and_pink_hair_without_ocr(self):
        frame = cv2.imread(str(FIXTURES / "shiny_field.jpg"))
        hud, ocr = Mock(), Mock()
        (marker,) = confirmed_markers(frame, hud, ocr)
        self.assertLessEqual(math.dist(marker, (347, 293)), 4)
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

    def test_minimap_clear_badge_beside_player_arrow(self):
        frame = cv2.imread(str(FIXTURES / "shiny_flight.png"))
        (badge,) = (b for b in special_kibo_badges(frame) if b.minimap)
        self.assertTrue(badge.minimap)
        self.assertLessEqual(math.dist(badge.right_ear(), (80, 66)), 6)
        self.assertGreaterEqual(badge.width, 8)
        self.assertGreaterEqual(badge.height, 10)

    def test_field_background_and_team_hud_do_not_trigger(self):
        for name, x, y in (("shiny_false_blue_flower", 260, 550), ("shiny_false_team_hud", 1768, 114)):
            with self.subTest(name=name):
                frame = np.zeros((1080, 1920, 3), np.uint8)
                insert(frame, name, x, y)
                self.assertEqual(list(special_kibo_badges(frame)), [])

    def test_crystal_and_flower_on_apap_flights_do_not_trigger(self):
        for name in (
            "shiny_cliff_crystal.png",
            "shiny_sunset_crystal.png",
            "shiny_cliff_flower.png",
            "shiny_lilac_plant.png",
            "shiny_blue_cliff.png",
            "shiny_blue_cliff_branch.png",
        ):
            with self.subTest(name=name):
                frame = cv2.imread(str(FIXTURES / name))
                assert frame is not None
                self.assertEqual(frame.shape, (540, 960, 3))
                self.assertEqual(list(special_kibo_badges(frame)), [])

    def test_minimap_button_portal_and_landmark_do_not_trigger(self):
        for name in ("shiny_map_esc.png", "shiny_map_portal.png", "shiny_map_vs.png"):
            with self.subTest(name=name):
                view = cv2.imread(str(FIXTURES / name))
                assert view is not None
                self.assertEqual(view.shape, (256, 256, 3))
                self.assertEqual(shiny_detector()._scan(ShinyLayout(1920, 1080), view, True, MINIMAP_CONFIDENCE), [])

    def test_two_pinned_minimap_badges(self):
        for name in ("shiny_map_pair.png", "shiny_map_pair_pulse.png"):
            with self.subTest(name=name):
                view = cv2.imread(str(FIXTURES / name))
                badges = shiny_detector()._scan(ShinyLayout(1920, 1080), view, True, MINIMAP_CONFIDENCE)
                left, right = sorted(badges, key=lambda b: b.x)
                self.assertLessEqual(math.dist(left.right_ear(), (67, 25)), 3)
                self.assertLessEqual(math.dist(right.right_ear(), (77, 25)), 3)

    def test_minimap_outer_pulse_keeps_visible_body_and_covered_neighbour_is_rejected(self):
        # Original 256px APAP views from the waterfall and two adjacent pinned markers.
        for name, ear in (("shiny_map_outer_pulse", (92, 30)), ("shiny_map_obscured_pair", (67, 26))):
            with self.subTest(name=name):
                view = cv2.imread(str(FIXTURES / (name + ".png")))
                (hit,) = shiny_detector()._scan(ShinyLayout(1920, 1080), view, True, MINIMAP_CONFIDENCE)
                self.assertLessEqual(math.dist(hit.right_ear(), ear), 3)

    def test_appearance_requires_a_proposal_and_deduplicates_the_same_centre(self):
        view = cv2.imread(str(FIXTURES / "shiny_map_outer_pulse.png"))
        self.assertEqual(_badge_boxes(view, [], True), [])
        boxes = [(150, 52, 176, 78, 0.55), (151, 51, 176, 79, 0.95)]
        self.assertEqual(_badge_boxes(view, boxes, True), [boxes[1]])

    def test_field_and_minimap_use_separate_inclusive_appearance_limits(self):
        view = np.zeros((96, 96, 3), np.uint8)
        boxes = [(38, 38, 58, 58, 0.9)]
        for error, field, minimap in ((40, True, True), (40.1, False, True), (45, False, True), (45.1, False, False)):
            with self.subTest(error=error), patch("cv2.minMaxLoc", return_value=(error**2, 0, (4, 4), (0, 0))):
                self.assertEqual(bool(_badge_boxes(view, boxes, False)), field)
                self.assertEqual(bool(_badge_boxes(view, boxes, True)), minimap)

    def test_high_iou_field_proposals_keep_independent_scores(self):
        frame = cv2.imread(str(FIXTURES / "shiny_adjacent.png"))
        boxes = [(343, 420, 363, 441, 0.84), (338, 419, 358, 439, 0.70)]
        hits = _badge_boxes(frame, boxes, False)
        self.assertEqual(sorted(box[4] for box in hits), [0.70, 0.84])

    def test_higher_cutoff_cannot_promote_a_neighbour_to_a_shared_score(self):
        frame = cv2.imread(str(FIXTURES / "shiny_adjacent.png"))
        detector = shiny_detector()
        strong, weak = sorted(detector.detect(frame), key=lambda box: -box.confidence)
        self.assertLess(weak.confidence, 0.80)
        self.assertGreater(strong.confidence, 0.80)
        (filtered,) = detector.detect(frame, threshold=0.80)
        self.assertEqual((filtered.x, filtered.y, filtered.confidence), (strong.x, strong.y, strong.confidence))

    def test_rescoring_replay_at_runtime_cutoffs_preserves_boxes_and_scores(self):
        detector = shiny_detector()
        layout = ShinyLayout(1920, 1080)
        for name, minimap in (
            ("shiny_map_pair_pulse", True),
            ("shiny_map_obscured_pair", True),
            ("shiny_adjacent", False),
            ("shiny_overlapping_pair", False),
        ):
            view = cv2.imread(str(FIXTURES / (name + ".png")))
            replay = detector._scan(layout, view, minimap, 0.005)
            for cutoff in (0.01, 0.15, 0.20, 0.80):
                with self.subTest(name=name, cutoff=cutoff):
                    live = detector._scan(layout, view, minimap, cutoff)
                    self.assertEqual(live, [b for b in replay if b.confidence >= cutoff])

    def test_two_touching_field_badges_remain_distinct(self):
        frame = cv2.imread(str(FIXTURES / "shiny_adjacent.png"))
        left, right = sorted(special_kibo_badges(frame), key=lambda b: b.x)
        self.assertFalse(left.minimap or right.minimap)
        self.assertLessEqual(math.dist(left.right_ear(), (349, 423)), 4)
        self.assertLessEqual(math.dist(right.right_ear(), (358, 426)), 4)
        self.assertGreaterEqual(right.x - left.x, 7)

    def test_field_badge_on_pale_road(self):
        frame = cv2.imread(str(FIXTURES / "shiny_pale_road.png"))
        (badge,) = special_kibo_badges(frame)
        self.assertFalse(badge.minimap)
        self.assertLessEqual(math.dist(badge.right_ear(), (780, 300)), 5)

    def test_field_pairs_with_distinct_bases_are_counted_once_each(self):
        for name, first, second in (
            ("shiny_separate_pair.png", (346, 423), (366, 428)),
            ("shiny_offset_pair.png", (355, 423), (369, 427)),
            ("shiny_overlapping_pair.png", (389, 432), (395, 433)),
        ):
            with self.subTest(name=name):
                frame = cv2.imread(str(FIXTURES / name))
                left, right = sorted(special_kibo_badges(frame), key=lambda b: b.x)
                self.assertFalse(left.minimap or right.minimap)
                self.assertLessEqual(math.dist(left.right_ear(), first), 4)
                self.assertLessEqual(math.dist(right.right_ear(), second), 4)
                self.assertGreaterEqual(right.x - left.x, 6)

    def test_field_badge_remains_visible_with_its_base_obscured(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        insert(frame, "shiny_field_partial_base", 632, 788)
        (badge,) = special_kibo_badges(frame)
        self.assertFalse(badge.minimap)
        self.assertLessEqual(math.dist(badge.right_ear(), (357, 427)), 4)

    def test_minimap_transitions_and_obscured_flashes_do_not_trigger(self):
        for name in (
            "minimap_question",
            "minimap_empty_rings",
            "shiny_arrow_hidden",
            "shiny_arrow_overlap",
            "shiny_halo",
        ):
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

    def test_task_roi_filters_specialist_boxes_in_original_frame_coordinates(self):
        frame = cv2.imread(str(FIXTURES / "shiny_flight.png"))
        task = Mock()
        task.set_yolo_model.return_value = shiny_detector()
        task._is_debug_overlay_enabled.return_value = False
        region = Box(550, 750, 180, 165)
        (hit,) = RuntimeMixin.yolo_detect(task, "shiny", frame=frame, box=region, model_key="shiny")
        self.assertAlmostEqual(hit.x + hit.width * 0.67, 640, delta=8)
        self.assertAlmostEqual(hit.y + hit.height * 0.25, 832, delta=8)
        self.assertEqual(RuntimeMixin.yolo_detect(task, "shiny", frame=frame, conf=1, model_key="shiny"), [])

    def test_native_minimap_crop_and_field_mask_share_exact_bounds(self):
        layout = ShinyLayout(1920, 1080)
        frame = np.full((1080, 1920, 3), 37, dtype=np.uint8)
        crop = layout.minimap_view(frame)
        self.assertTrue(np.shares_memory(frame, crop))
        self.assertEqual(layout.minimap_rect, (17, 0, 273, 256))
        self.assertEqual(crop.shape[:2], (256, 256))
        field = layout.field_view(frame)
        expected = np.full((540, 960, 3), 37, dtype=np.uint8)
        expected[:128, 8:136] = PAD_COLOR
        np.testing.assert_array_equal(field, expected)
        self.assertTrue((frame == 37).all())

    def test_ultrawide_bgra_preserves_aspect_and_source_coordinates(self):
        layout = ShinyLayout(2560, 1080)
        self.assertEqual(layout.minimap_rect, (17, 0, 273, 256))
        frame = np.zeros((1080, 2560, 4), np.uint8)
        self.assertEqual(layout.minimap_view(frame).shape, (256, 256, 3))
        field = layout.field_view(frame)
        self.assertEqual(field.shape, (405, 960, 3))
        self.assertEqual(rect_size(*layout.field_size), (960, 416))
        sx, sy, ox, oy = layout.to_reference(True)
        self.assertEqual((128 * sx + ox, 123 * sy + oy), (145 * 960 / 2560, 61.5))
