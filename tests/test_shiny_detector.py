import math
import unittest
from itertools import product
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok import Box

from src.core.base_mixin.runtime_mixin import RuntimeMixin
from src.image.kibo_hunt import (
    ShinyBadge,
    ShinyConfirmation,
    confirmed_markers,
    draw_shiny_badges,
    restore_shiny_badges,
    special_kibo_badges,
    special_kibo_markers,
)
from src.image.shiny_appearance import VERIFIER, Candidate
from src.image.shiny_detector import MINIMAP_CONFIDENCE, ShinyDetector, shiny_detector
from src.image.shiny_views import PAD_COLOR, ShinyLayout
from src.yolo.loader import YoloModelLoader
from src.yolo.models import DEFAULT_MODEL_KEY, YOLO_MODELS

FIXTURES = Path(__file__).parent / "fixtures" / "kibo"


def insert(frame, name, x, y, scale=1):
    patch = cv2.imread(str(FIXTURES / (name + ".png")))
    if patch is None:
        raise FileNotFoundError(name)
    if scale != 1:
        patch = cv2.resize(patch, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
    h, w = patch.shape[:2]
    frame[y : y + h, x : x + w] = patch


class TestShinyConfirmation(unittest.TestCase):
    def setUp(self):
        self.confirmation = ShinyConfirmation()
        self.frame = np.zeros((1, 1, 3), np.uint8)
        self.pin = ShinyBadge(66, 45, 12.5, 13.5, 0.9, True)
        self.field = ShinyBadge(320, 200, 19, 21, 0.99, False)
        self.near = ShinyBadge(335, 200, 19, 21, 0.99, False)
        self.far = ShinyBadge(600, 200, 19, 21, 0.99, False)

    def test_each_view_can_confirm_after_one_missed_scan(self):
        self.assertEqual(self.confirmation.update(self.frame, [self.pin, self.field], 1), ())
        self.assertEqual(self.confirmation.update(self.frame.copy(), [self.far], 1.2), ())
        current = (self.pin, self.near)
        self.assertEqual(self.confirmation.update(self.frame.copy(), current, 1.4), current)

    def test_identical_coordinates_cannot_confirm_across_views(self):
        field = ShinyBadge(61, 44, 19, 21, 0.99, False)
        self.assertEqual(field.right_ear(), self.pin.right_ear())
        for first, second in ((field, self.pin), (self.pin, field)):
            with self.subTest(first=first):
                track = ShinyConfirmation()
                self.assertEqual(track.update(self.frame, [first], 1), ())
                self.assertEqual(track.update(self.frame.copy(), [second], 1.2), ())
                self.assertEqual(track.update(self.frame.copy(), [first, second], 1.4), (first, second))

    def test_minimap_matches_only_nearby_pins_and_emits_the_current_box(self):
        moved = ShinyBadge(82, 45, 12.5, 13.5, 0.91, True)
        far = ShinyBadge(49, 45, 12.5, 13.5, 0.95, True)
        self.assertEqual(self.confirmation.update(self.frame, [self.pin], 1), ())
        self.assertEqual(self.confirmation.update(self.frame.copy(), [far], 1.2), ())
        self.assertEqual(self.confirmation.update(self.frame.copy(), [moved], 1.4), (moved,))

    def test_same_frame_and_same_timestamp_cannot_supply_two_votes(self):
        both = (self.pin, self.field)
        self.assertEqual(self.confirmation.update(self.frame, both, 1), ())
        self.assertEqual(self.confirmation.update(self.frame, both, 1.1), ())
        self.assertEqual(self.confirmation.update(self.frame.copy(), both, 1), ())
        self.assertEqual(self.confirmation.update(self.frame.copy(), both, 1.2), both)

    def test_capture_without_timestamps_can_confirm_two_distinct_fast_frames(self):
        with (
            patch("src.image.kibo_hunt.special_kibo_badges", return_value=[self.field]),
            patch("src.image.kibo_hunt.time.perf_counter", side_effect=[1.0, 1.008]),
        ):
            self.assertEqual(self.confirmation.scan(self.frame, None), ())
            self.assertEqual(self.confirmation.scan(self.frame.copy(), None), (self.field,))

    def test_expired_or_twice_missed_sighting_cannot_confirm_a_new_one(self):
        both = (self.pin, self.field)
        self.assertEqual(self.confirmation.update(self.frame, both, 1), ())
        self.assertEqual(self.confirmation.update(self.frame.copy(), both, 2), ())
        for t in (2.2, 2.4):
            self.assertEqual(self.confirmation.update(self.frame.copy(), [], t), ())
        self.assertEqual(self.confirmation.update(self.frame.copy(), both, 2.6), ())

    def test_one_previous_hit_cannot_confirm_an_extra_box_in_the_same_scan(self):
        self.assertEqual(self.confirmation.update(self.frame, [self.field], 1), ())
        pair = (self.near, self.field)
        self.assertEqual(self.confirmation.update(self.frame.copy(), pair, 1.2), (self.field,))
        self.assertEqual(self.confirmation.update(self.frame.copy(), pair, 1.4), pair)

    def test_disappearing_neighbour_cannot_displace_a_stationary_match(self):
        left, centre, right = (ShinyBadge(x, 200, 19, 21, 0.99, False) for x in (300, 340, 380))
        for x in (340, 344):
            with self.subTest(x=x):
                track = ShinyConfirmation()
                stable = ShinyBadge(x, 200, 19, 21, 0.99, False)
                self.assertEqual(track.update(self.frame, [left, centre], 1), ())
                self.assertEqual(track.update(self.frame.copy(), [stable, right], 1.2), (stable,))
                self.assertEqual(track.update(self.frame.copy(), [centre], 1.4), (centre,))

    def test_moving_pair_respects_capture_time_and_displacement_limit(self):
        def badge(y):
            return ShinyBadge(300, y, 19, 21, 0.99, False)

        for shift, count in ((30, 2), (48, 2), (49, 1)):
            with self.subTest(shift=shift):
                track = ShinyConfirmation()
                pair = (badge(200 - shift), badge(222 - shift))
                track.update(self.frame, [badge(222), badge(200)], 1)
                self.assertEqual(len(track.update(self.frame.copy(), pair, 1.2)), count)

        # The same geometry spread over two scans is insufficient evidence of a common pan.
        for visible in (200, 222):
            with self.subTest(visible=visible):
                track = ShinyConfirmation()
                track.update(self.frame, [badge(200), badge(222)], 1)
                track.update(self.frame.copy(), [badge(visible)], 1.2)
                self.assertEqual(track.update(self.frame.copy(), [badge(170), badge(192)], 1.4), (badge(192),))

    def test_unrelated_motion_cannot_borrow_the_other_badges_history(self):
        left, right, moving, new = (
            ShinyBadge(x, y, 19, 21, 0.99, False) for x, y in [(300, 200), (340, 200), (330, 200), (340, 240)]
        )
        self.assertEqual(self.confirmation.update(self.frame, [left, right], 1), ())
        self.assertEqual(self.confirmation.update(self.frame.copy(), [moving, new], 1.2), (moving,))


class TestShinyBadgeBorders(unittest.TestCase):
    def test_flat_background_has_white_inner_and_black_outer_lines_even_at_intersections(self):
        frame = np.full((540, 960, 4), (12, 128, 255, 77), np.uint8)
        original = frame.copy()
        badges = (ShinyBadge(320, 200, 19, 21, 0.99, False), ShinyBadge(335, 200, 19, 21, 0.99, False))

        annotated = draw_shiny_badges(frame, iter(badges))
        expected = original[:, :, :3].copy()
        for x in (320, 335):
            cv2.rectangle(expected, (x - 1, 199), (x + 20, 222), (0, 0, 0))
        for x in (320, 335):
            cv2.rectangle(expected, (x, 200), (x + 19, 221), (255, 255, 255))
        np.testing.assert_array_equal(annotated, expected)
        np.testing.assert_array_equal(frame, original)
        np.testing.assert_array_equal(restore_shiny_badges(annotated, reversed(badges)), original[:, :, :3])

    def test_signed_differences_round_trip_at_the_image_edge(self):
        frame = np.full((540, 960, 3), 128, np.uint8)
        frame[0, 0] = (0, 127, 255)
        frame[11, 4] = (129, 126, 128)
        badge = ShinyBadge(0, 0, 10, 10, 0.95, True)
        with self.assertLogs("ok", level="INFO") as logs:
            annotated = draw_shiny_badges(frame, [badge])
        self.assertIn("Shiny badge borders 960x540 [(0, 0, 10, 10)]", logs.output[0])
        np.testing.assert_array_equal(annotated[0, 0], (0, 254, 1))
        np.testing.assert_array_equal(annotated[11, 4], (2, 3, 0))
        np.testing.assert_array_equal(restore_shiny_badges(annotated, [(0, 0, 10, 10)]), frame)

    def test_png_round_trip_with_scaled_overlapping_and_clipped_borders(self):
        frame = np.random.default_rng(30).integers(0, 256, (1080, 1920, 3), dtype=np.uint8)
        badges = (ShinyBadge(939, 520, 19, 21, 0.9, False), ShinyBadge(946, 519, 12.5, 13.5, 0.9, True))
        annotated = draw_shiny_badges(frame, badges)
        self.assertFalse(np.array_equal(annotated, frame))
        ok, png = cv2.imencode(".png", annotated)
        self.assertTrue(ok)
        saved = cv2.imdecode(png, cv2.IMREAD_COLOR)
        assert saved is not None
        np.testing.assert_array_equal(restore_shiny_badges(saved, badges), frame)
        np.testing.assert_array_equal(saved, annotated)

    def test_masking_uid_cannot_change_nearby_strokes_or_their_restoration(self):
        from src.config import config

        mask_uid = config["screenshot_processor"]
        frame = np.full((540, 960, 3), (30, 90, 180), np.uint8)
        masked = mask_uid(frame.copy())
        badges = [ShinyBadge(80, 510, 19, 21, 0.99, False)]
        saved = mask_uid(draw_shiny_badges(frame, badges))
        np.testing.assert_array_equal(saved, draw_shiny_badges(masked, badges))
        np.testing.assert_array_equal(restore_shiny_badges(saved, badges), masked)

    def test_no_badges_leave_a_clean_copy(self):
        frame = np.full((32, 48, 3), 55, np.uint8)
        annotated = draw_shiny_badges(frame, [])
        self.assertFalse(np.shares_memory(frame, annotated))
        np.testing.assert_array_equal(annotated, frame)


class TestShinyDetector(unittest.TestCase):
    def test_minimap_and_field_each_report_only_the_shiny_beside_an_egg(self):
        # Original held-out flight screenshot. Both views contain a badge and an ordinary egg.
        frame = cv2.imread(str(FIXTURES / "shiny_flight.png"))
        assert frame is not None
        for size in ((960, 540), (1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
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

    def test_wing_crossing_the_minimap_rim_does_not_trigger(self):
        # Only the pixels inside the notification box, without its green strokes.
        # Replay at the original position and move the same colours inside the map.
        detector = ShinyDetector()
        for x in (50, 82):
            with self.subTest(x=x):
                frame = np.zeros((1080, 1920, 3), np.uint8)
                insert(frame, "shiny_false_map_wing", x, 160)
                self.assertEqual(detector.detect(frame, threshold=0), [])

    def test_clear_minimap_badge_beside_egg_survives_light_jpeg_compression(self):
        # Original 960x540 crop from overlap_004_0. JPEG softens the outline
        # but the blue body and pink ear are still distinct.
        frame = np.zeros((540, 960, 3), np.uint8)
        insert(frame, "shiny_map_beside_egg", 32, 72)
        layout = ShinyLayout(960, 540)
        for quality in (80, 95):
            with self.subTest(quality=quality):
                ok, encoded = cv2.imencode(".jpg", layout.minimap_view(frame), [cv2.IMWRITE_JPEG_QUALITY, quality])
                self.assertTrue(ok)
                view = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
                (hit,) = shiny_detector()._scan(layout, view, True, MINIMAP_CONFIDENCE)
                self.assertLessEqual(math.dist(hit.right_ear(), (48, 81)), 2)

    def test_minimap_clear_badge_beside_player_arrow(self):
        frame = cv2.imread(str(FIXTURES / "shiny_flight.png"))
        (badge,) = (b for b in special_kibo_badges(frame) if b.minimap)
        self.assertTrue(badge.minimap)
        self.assertLessEqual(math.dist(badge.right_ear(), (80, 66)), 6)
        self.assertGreaterEqual(badge.width, 8)
        self.assertGreaterEqual(badge.height, 10)

    def test_field_background_and_team_hud_do_not_trigger(self):
        for name, x, y in (
            ("shiny_false_blue_flower", 260, 550),
            ("shiny_false_team_hud", 1768, 114),
            ("shiny_false_gold_border", 694, 570),
        ):
            with self.subTest(name=name):
                frame = np.zeros((1080, 1920, 3), np.uint8)
                insert(frame, name, x, y)
                self.assertEqual(list(special_kibo_badges(frame)), [])

    def test_lilacs_and_enemy_status_from_false_alerts_are_rejected_at_all_user_cutoffs(self):
        # Notification interiors, excluding the green annotation strokes.
        for name, x, y in (
            ("shiny_false_lilac_spike", 1574, 626),
            ("shiny_false_lilac_cluster", 1458, 782),
            ("shiny_false_enemy_status", 736, 336),
        ):
            with self.subTest(name=name):
                frame = np.zeros((1080, 1920, 3), np.uint8)
                insert(frame, name, x, y)
                self.assertEqual(shiny_detector().detect(frame, threshold=0), [])
                self.assertEqual(list(special_kibo_badges(frame)), [])

    def test_vertical_light_above_a_gold_ring_fails_field_contour_check(self):
        frame = np.zeros((540, 960, 3), np.uint8)
        insert(frame, "shiny_false_light_column", 431, 422)
        self.assertEqual(shiny_detector().detect(frame, threshold=0), [])
        self.assertEqual(list(special_kibo_badges(frame)), [])

    def test_field_rejects_prior_false_alerts_even_at_zero_cutoff(self):
        # Only the interiors of the notification boxes, without the green strokes.
        # Several of these passed the CNN even though the SVM rejected the shape.
        detector = ShinyDetector()
        for name, x, y in (
            ("combat_glow", 882, 572),
            ("edge_glow", 1880, 780),
            ("overlapping_flowers", 792, 848),
            ("costume_trim", 958, 872),
            ("purple_stem", 1062, 814),
            ("elite_label", 984, 270),
        ):
            with self.subTest(name=name):
                frame = np.zeros((1080, 1920, 3), np.uint8)
                insert(frame, f"shiny_false_{name}", x, y)
                self.assertEqual(detector.detect(frame, threshold=0), [])

    def test_fire_and_meadow_notifications_do_not_trigger_after_resizing(self):
        # The meadow is a losslessly restored crop. Only unmarked interior
        # pixels are available for the JPEG of the fire effect.
        detector = ShinyDetector()
        for name, x, y in (("fire_grass", 1214, 570), ("meadow", 750, 520)):
            frame = np.zeros((1080, 1920, 3), np.uint8)
            insert(frame, f"shiny_false_{name}", x, y)
            for size in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
                with self.subTest(name=name, size=size):
                    bgr = cv2.resize(frame, size)
                    bgra = cv2.cvtColor(bgr, cv2.COLOR_BGR2BGRA)
                    self.assertEqual(detector.detect(bgr, threshold=0), [])
                    self.assertEqual(list(detector.badges(bgra)), [])

    def test_false_alert_crops_remain_negative_with_scale_exposure_and_subpixel_shifts(self):
        detector = ShinyDetector()
        for path in sorted(FIXTURES.glob("shiny_false_*.png")):
            image = cv2.imread(str(path))
            assert image is not None
            h, w = image.shape[:2]
            minimap = path.stem.startswith("shiny_false_map_")
            # Most field crops are original 1080p pixels. The column is already at field resolution.
            native = minimap or path.stem == "shiny_false_light_column"
            for scale, dx, dy, offset in product((0.8, 0.9, 1.0, 1.1, 1.2), (0, 0.5), (0, 0.5), (-12, 0, 12)):
                with self.subTest(name=path.stem, scale=scale, dx=dx, dy=dy, offset=offset):
                    k = scale if native else scale / 2
                    affine = np.array([[k, 0, 64 + dx - w * k / 2], [0, k, 64 + dy - h * k / 2]], np.float32)
                    pixels = np.clip(image.astype(np.int16) + offset, 0, 255).astype(np.uint8)
                    view = cv2.warpAffine(pixels, affine, (128, 128))
                    self.assertEqual(detector.boxes(view, minimap), [])

    def test_only_a_complete_field_badge_triggers(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        insert(frame, "shiny_gold_ring", 732, 808)
        view = ShinyLayout(1920, 1080).field_view(frame)
        (hit,) = shiny_detector().boxes(view, False)
        self.assertEqual(hit[:4], (394, 431, 413, 452))
        # Neither a foot without ears nor ears without the base suffice.
        for rows in (slice(431, 439), slice(445, 452)):
            with self.subTest(rows=rows):
                partial = view.copy()
                partial[rows, 394:413] = (64, 105, 110)
                self.assertEqual(shiny_detector().boxes(partial, False), [])

    def test_overexposed_field_badges_and_covered_base_wait_for_a_clear_frame(self):
        for name in ("partial_base", "bright_1", "bright_2", "bright_3", "bright_4"):
            with self.subTest(name=name):
                frame = np.zeros((1080, 1920, 3), np.uint8)
                insert(frame, f"shiny_field_{name}", 850, 450)
                self.assertEqual(shiny_detector().detect(frame, threshold=0), [])

    def test_minimap_requires_visible_ears_beside_the_player_arrow(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        insert(frame, "shiny_arrow_overlap", 0, 0)
        self.assertEqual(list(special_kibo_badges(frame)), [])
        view = cv2.imread(str(FIXTURES / "shiny_map_near_arrow_47.png"))
        (hit,) = shiny_detector()._scan(ShinyLayout(1920, 1080), view, True, MINIMAP_CONFIDENCE)
        self.assertLessEqual(math.dist(hit.right_ear(), (67, 69)), 3)

    def test_colour_bands_cannot_be_a_badge_or_split_from_a_real_neighbour(self):
        with np.load(Path(__file__).resolve().parents[1] / "assets/data/shiny_profiles.npz") as profiles:
            for name in ("minimap", "field"):
                with self.subTest(view=name):
                    profile = profiles[name]
                    h, w = profile.shape[:2]
                    x, y = 24 - w // 2, 32 - h // 2
                    view = np.full((64, 64, 3), (190, 160, 165), np.uint8)
                    view[y : y + h, x : x + w] = profile
                    # Preserve every row's mean colour but remove the left/right contours.
                    view[y : y + h, x + 17 : x + 17 + w] = profile.mean(axis=1, keepdims=True)
                    (hit,) = shiny_detector().boxes(view, name == "minimap")
                    self.assertAlmostEqual((hit[0] + hit[2]) / 2, 24.5, delta=1)
                    view[y : y + h, x : x + w] = (190, 160, 165)
                    self.assertEqual(shiny_detector().boxes(view, name == "minimap"), [])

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

    def test_map_pulses_require_a_clear_icon(self):
        detector = ShinyDetector()
        view = cv2.imread(str(FIXTURES / "shiny_map_outer_pulse.png"))
        (hit,) = detector._scan(ShinyLayout(1920, 1080), view, True, MINIMAP_CONFIDENCE)
        self.assertLessEqual(math.dist(hit.right_ear(), (92, 30)), 3)
        for name in ("shiny_map_faint_core", "shiny_map_pulse_at_rim", "shiny_map_near_arrow_812"):
            with self.subTest(name=name):
                view = cv2.imread(str(FIXTURES / (name + ".png")))
                self.assertEqual(detector.boxes(view, True), [])

    def test_no_secondary_boxes_from_exposed_sides_or_touching_icons(self):
        for name, minimap in (
            ("map_pair", True),
            ("map_pair_pulse", True),
            ("map_obscured_pair", True),
            ("pair_outer_ear", False),
            ("pair_right_ear", False),
            ("overlapping_pair", False),
            ("offset_pair", False),
            ("adjacent", False),
        ):
            with self.subTest(name=name):
                view = cv2.imread(str(FIXTURES / f"shiny_{name}.png"))
                self.assertIsNotNone(view)
                self.assertLessEqual(len(shiny_detector().boxes(view, minimap)), 1)

    def test_field_and_minimap_use_separate_inclusive_thresholds(self):
        image = np.zeros((128, 128, 3), np.uint8)
        layout = ShinyLayout(1920, 1080)
        detector = ShinyDetector()
        with patch.object(detector, "boxes", return_value=[(30, 40, 48, 61, 0.9)]):
            for minimap in (True, False):
                with self.subTest(minimap=minimap):
                    (badge,) = detector._scan(layout, image, minimap, 0.9)
                    self.assertEqual(badge.minimap, minimap)
                    self.assertEqual(detector._scan(layout, image, minimap, 0.901), [])

    def test_a_clipped_or_duplicate_peak_does_not_produce_an_extra_box(self):
        image = np.zeros((128, 128, 3), np.uint8)
        peaks = [Candidate(8, 40, 0.99), Candidate(40, 40, 0.87), Candidate(43, 41, 0.92), Candidate(90, 40, 0.91)]
        with (
            patch("src.image.shiny_appearance.colour_peaks", return_value=peaks),
            patch("src.image.shiny_appearance._complete", return_value=np.ones(3, dtype=bool)),
        ):
            first, second = ShinyDetector().boxes(image, False)
        self.assertEqual((first[0], first[4]), (34, 0.92))
        self.assertEqual((second[0], second[4]), (81, 0.91))

    def test_live_hud_and_hair_match_neither_alone_nor_beside_a_distant_badge(self):
        for name in ("shiny_field_task_hud", "shiny_field_hair_sky"):
            with self.subTest(name=name):
                view = np.zeros((540, 960, 3), np.uint8)
                insert(view, name, 752, 196)
                self.assertEqual(shiny_detector().boxes(view, False), [])
                original = cv2.imread(str(FIXTURES / "shiny_flight.png"))
                assert original is not None
                field = ShinyLayout(1920, 1080).field_view(original)
                expected = shiny_detector().boxes(field, False)
                self.assertEqual(len(expected), 1)
                insert(field, name, 752, 196)
                self.assertEqual(shiny_detector().boxes(field, False), expected)

    def test_clear_field_and_map_use_no_network_and_preserve_source_pixels(self):
        source = cv2.imread(str(FIXTURES / "shiny_flight.png"))
        assert source is not None
        copy = source.copy()
        with patch("openvino.Core") as core:
            hits = list(ShinyDetector().badges(source))
        self.assertEqual([b.minimap for b in hits], [True, False])
        core.assert_not_called()
        np.testing.assert_array_equal(source, copy)

    def test_published_resources_and_legacy_target_do_not_use_shiny_yolo(self):
        root = Path(__file__).resolve().parents[1]
        self.assertTrue(VERIFIER.is_file())
        self.assertFalse((root / "assets/models/shiny/review.onnx").exists())
        self.assertEqual(list((root / "assets/models/yolo").glob("shiny*.onnx")), [])
        self.assertNotIn("shiny", YOLO_MODELS)
        frame = cv2.imread(str(FIXTURES / "shiny_flight.png"))
        loader = YoloModelLoader()
        self.addCleanup(loader.release)
        self.assertEqual(loader.target_names("shiny"), ["shiny"])
        self.assertEqual(loader.target_names(), ["battle_end"])
        self.assertEqual(loader.default_model_key, DEFAULT_MODEL_KEY)
        self.assertEqual(loader.get_model_info("shiny")["model_path"], str(VERIFIER))
        self.assertEqual(YoloModelLoader({"default_model": "shiny"}).target_names(), ["shiny"])
        with patch("src.yolo.openvino_detector.OpenVinoYolo8Detect") as network:
            key, detector = loader.get_detector_for_name("shiny")
            self.assertEqual(key, "shiny")
            self.assertIsInstance(detector, ShinyDetector)
            boxes = detector.detect(frame, label=0)
            self.assertEqual([box.name for box in boxes], ["shiny", "shiny"])
            self.assertEqual(detector.detect(frame, label=1), [])
            network.assert_not_called()
            loader.release()
            self.assertEqual(detector.detect(frame), [])
            self.assertEqual(len(list(special_kibo_badges(frame))), 2)
            loader.get_detector_for_name("battle_end")
            network.assert_called_once_with(weights="assets/models/yolo/best.onnx", labels={0: "battle_end"})

    def test_rescoring_replay_at_runtime_cutoffs_preserves_boxes_and_scores(self):
        detector = shiny_detector()
        layout = ShinyLayout(1920, 1080)
        for name, minimap in (
            ("shiny_map_outer_pulse", True),
            ("shiny_separate_pair", False),
        ):
            view = cv2.imread(str(FIXTURES / (name + ".png")))
            replay = detector._scan(layout, view, minimap, 0.005)
            self.assertTrue(replay)
            for cutoff in (0.01, 0.15, 0.20, 0.80, 0.92, 1):
                with self.subTest(name=name, cutoff=cutoff):
                    live = detector._scan(layout, view, minimap, cutoff)
                    self.assertEqual(live, [b for b in replay if b.confidence >= cutoff])

    def test_field_badge_on_pale_road(self):
        frame = cv2.imread(str(FIXTURES / "shiny_pale_road.png"))
        (badge,) = special_kibo_badges(frame)
        self.assertFalse(badge.minimap)
        self.assertLessEqual(math.dist(badge.right_ear(), (780, 300)), 5)

    def test_separate_clear_badges_are_scored_individually(self):
        frame = cv2.imread(str(FIXTURES / "shiny_separate_pair.png"))
        left, right = sorted(special_kibo_badges(frame), key=lambda b: b.x)
        self.assertFalse(left.minimap or right.minimap)
        self.assertLessEqual(math.dist(left.right_ear(), (346, 423)), 4)
        self.assertLessEqual(math.dist(right.right_ear(), (366, 428)), 4)
        self.assertLessEqual(left.x + left.width, right.x)
        strong, weak = sorted((left, right), key=lambda b: -b.confidence)
        self.assertLess(weak.confidence, strong.confidence)
        cutoff = (weak.confidence + strong.confidence) / 2
        self.assertEqual(list(shiny_detector().badges(frame, field_confidence=cutoff)), [strong])

    def test_minimap_transitions_and_obscured_flashes_do_not_trigger(self):
        for name in (
            "minimap_question",
            "minimap_empty_rings",
            "shiny_arrow_hidden",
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
        sx, sy, ox, oy = layout.to_reference(True)
        self.assertEqual((128 * sx + ox, 123 * sy + oy), (145 * 960 / 2560, 61.5))
