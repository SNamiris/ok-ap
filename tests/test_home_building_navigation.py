"""Terminal navigation with real building screens and controlled input feedback."""

import unittest
from unittest.mock import Mock

import cv2
import numpy as np
from ok import WaitFailedException
from ok.feature.Box import Box

from src.core.base_game_task import BaseGameTask
from src.data.home_buildings import HomeBuilding
from src.home.buildings import BuildingNavigator
from src.home.scheduler import Location, TerminalRunner
from src.image.stability import RegionSettle, changed_pixel_ratio, stability_sample
from tests.test_home_fixtures import TEMPLATES, screen_executor

BOOK = object()
UNKNOWN = object()
WORKSHOP = HomeBuilding.WORKSHOP


def navigator(*frames):
    task = Mock()
    task.loop.return_value = iter(frames)
    task.active_time.side_effect = (i * 0.4 for i in range(100))
    task.box_of_screen.return_value = Box(0, 0, 1920, 1080)
    nav = BuildingNavigator(task)
    nav.list_ready = lambda frame: isinstance(frame, np.ndarray)
    nav.on_building = lambda frame, building: frame is BOOK
    return nav


def label(number):
    return Box(227 + 347 * ((number - 1) % 4), 190, 60, 20, name=f"NO. {number}")


class BuildingNavigationTests(unittest.TestCase):
    def test_original_grids_stop_on_the_first_matching_sprite_and_number(self):
        reader = BaseGameTask(screen_executor(), Mock(tr=str))

        def screen(name):
            frame = cv2.imread(str(TEMPLATES / f"{name}.png"))
            assert frame is not None, name
            return cv2.resize(frame, (1920, 1080))

        top, middle, bottom = (
            screen("screenshot_20261127_221128"),
            screen("home_buildings_idle"),
            screen("screenshot_20261213_010652"),
        )
        # The top screen shows NO.11 but clips its sprite. The bottom screen
        # has a product covering NO.19, so other labels must locate the row.
        for views, building, number, ticks in (
            ([bottom], WORKSHOP, 19, []),
            ([bottom, middle], WORKSHOP, 7, [9]),
            ([middle, bottom], WORKSHOP, 19, [-9]),
            ([top, middle], HomeBuilding.COOKING_SHOP, 11, [-9]),
        ):
            with self.subTest(number=number, ticks=ticks):
                nav = navigator(views[0], *views[1:] * 2, BOOK)
                nav.task.ocr.side_effect = reader.ocr
                nav.open(building, Box(0, 0, 1, 1), number=number)
                self.assertEqual([c.args[2] for c in nav.task.scroll_relative.call_args_list], ticks)
                self.assertEqual(nav.task.ocr.call_count, len(views))
                nav.task.click_box.assert_called_once()
                self.assertEqual(nav.task.click_box.call_args.args[0].name, building.value)

    def test_reused_frames_missing_labels_and_lost_inputs(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        card = Box(935, 254, 124, 112)
        for labels, ticks in (
            ([None, 17], []),  # transient empty reading, already on the right row
            ([25, None, 17], [9]),  # first frame after moving loses its labels
            ([25, 25, 25, 17], [9, 9, 9]),  # two swallowed inputs
            ([None] * 5 + [17], [9, 9, 9, -9]),  # unknown offset, reverse at the top
        ):
            with self.subTest(labels=labels):
                nav = navigator(BOOK, None, UNKNOWN, *([frame] * (len(labels) + len(ticks))), UNKNOWN, BOOK)
                nav.task.ocr.side_effect = [[label(n)] if n else [] for n in labels]
                nav.cards = Mock(return_value={(0, 2): card})
                nav.open(WORKSHOP, card, number=19)
                self.assertEqual([c.args[2] for c in nav.task.scroll_relative.call_args_list], ticks)
                nav.task.click_box.assert_called_once_with(card, after_sleep=0)

        nav = navigator(frame, frame, frame, frame, UNKNOWN, BOOK)
        nav.task.ocr.return_value = [label(17)]
        nav.cards = Mock(return_value={(0, 2): card})
        nav.open(WORKSHOP, card, number=19)
        self.assertEqual(nav.task.click_box.call_count, 2)
        nav.task.scroll_relative.assert_not_called()

    def test_ambiguous_or_missing_source_never_uses_old_coordinates(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        card = Box(935, 254, 124, 112)
        nav = navigator(None, UNKNOWN, frame, frame, UNKNOWN)
        nav.cards = Mock(return_value={(0, 2): card})
        nav.task.ocr.side_effect = [[label(17), label(25)], [label(13)]]
        with self.assertRaises(WaitFailedException):
            nav.open(WORKSHOP, card, number=19)
        nav.task.click_box.assert_not_called()
        nav.task.scroll_relative.assert_not_called()

        nav.task.next_frame.return_value = None
        runner = TerminalRunner(nav.task, Mock())
        with self.assertRaises(WaitFailedException):
            runner._index([])
        nav.task.click_box.assert_not_called()
        nav.task.scroll_relative.assert_not_called()

    def test_unnumbered_station_requires_verified_page_after_a_directed_search(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        card = Box(935, 254, 124, 112)
        nav = navigator()
        runner = TerminalRunner(nav.task, Mock())
        runner.nav = nav
        nav.cards = Mock(return_value={(0, 2): card})
        nav.close = Mock()
        nav.task.loop.side_effect = [
            [frame, BOOK],  # numbered hit on an overlapping page
            [frame] * 3,  # back to top
            [frame] * 3,  # forward to the unnumbered station's indexed page
            [frame, BOOK],
        ]
        nav.task.ocr.side_effect = [[label(n)] for n in (17, 17, 1, 1, 9)]
        runner._open(WORKSHOP, location=Location(1, card, 19))
        self.assertIsNone(runner.page)
        runner._open(WORKSHOP, location=Location(1, card, None))
        self.assertEqual([c.args[2] for c in nav.task.scroll_relative.call_args_list], [18, -18])
        self.assertEqual(runner.page, 1)

        # An animated grid is not evidence of displacement. Three swallowed
        # upward inputs with NO.17 still at the top cannot establish page zero.
        animated = frame.copy()
        animated[200:450, 935:1100] = 255
        # An empty first read and then an animation on the same screen must
        # not count as the requested page. Wait for the new row after a retry.
        nav.task.loop.side_effect = [[frame, animated, frame, frame, animated, animated]]
        nav.task.ocr.side_effect = [[], [label(1)], [label(1)], [label(9)]]
        nav.task.scroll_relative.reset_mock()
        nav.seek(0, 1)
        self.assertEqual([c.args[2] for c in nav.task.scroll_relative.call_args_list], [-18, -18])

        for last in ([label(17)], [], [label(1), label(17)]):
            with self.subTest(last=last):
                nav.task.loop.side_effect = [[frame, animated, frame, animated, frame, animated, frame]]
                nav.task.ocr.side_effect = [[label(17)]] * 3 + [last]
                with self.assertRaises(WaitFailedException):
                    runner._open(WORKSHOP, location=Location(0, card, None))
                self.assertIsNone(runner.page)
                self.assertEqual(nav.task.click_box.call_count, 2)

    def test_numbered_scroll_cannot_infer_the_first_page_from_a_bounce(self):
        page = np.zeros((1080, 1920, 3), np.uint8)
        peak = page.copy()
        peak[200:650] = 180
        for down in (True, False):
            with self.subTest(down=down):
                nav = navigator(page, peak, page, page)
                nav.task.ocr.return_value = [label(17)]
                if down:
                    self.assertTrue(nav.scroll(down=True, numbered=True))
                else:
                    with self.assertRaisesRegex(WaitFailedException, "first building page"):
                        nav.scroll(down=False, numbered=True)
                nav.task.scroll_relative.assert_called_once()
                self.assertEqual(nav.task.ocr.call_count, 2)

        nav = navigator(page)
        nav.task.ocr.return_value = [label(1)]
        self.assertTrue(nav.scroll(down=False, numbered=True))
        nav.task.scroll_relative.assert_not_called()

    def test_directed_search_does_not_click_a_target_during_motion_or_after_losing_the_list(self):
        page = np.zeros((1080, 1920, 3), np.uint8)
        moving = page.copy()
        moving[200:650] = 180
        card = Box(935, 254, 124, 112)
        nav = navigator(page, moving, UNKNOWN, moving, None)
        nav.task.ocr.side_effect = [[label(25)], [label(17)]]
        nav.cards = Mock(return_value={(0, 2): card})
        with self.assertRaises(WaitFailedException):
            nav.open(WORKSHOP, card, number=19)
        nav.task.click_box.assert_not_called()
        nav.task.scroll_relative.assert_called_once_with(0.5, 0.5, 9, after_sleep=0)

    def test_scroll_waits_for_motion_and_ignores_animated_sprites_at_the_edge(self):
        page = cv2.imread(str(TEMPLATES / "home_buildings_idle.png"))
        assert page is not None
        page = cv2.resize(page, (1920, 1080))
        animated = page.copy()
        for row in range(2):
            for col in range(4):
                y, x = 210 + row * 310, 290 + col * 340
                animated[y : y + 60, x : x + 60] = 40
        peak = np.roll(page, 40, axis=0)
        destination = np.roll(page, 150, axis=0)
        still = [page, animated] * 4 + [page]
        for name, frames, at_edge, count in (
            ("bounce", [peak, None, *still[:5]], True, 1),
            ("jitter", still * 3, True, 3),
            ("delayed movement", [*still[:6], peak, *[destination] * 5], False, 1),
            ("dropped wheel", [*still, peak, *[destination] * 5], False, 2),
            ("unstable", [peak, page] * 4, None, 1),
        ):
            with self.subTest(name=name):
                nav = navigator(page, *frames)
                now = [0.0]
                nav.task.active_time = lambda: now[0]
                nav.task.sleep.side_effect = lambda dt: now.__setitem__(0, now[0] + dt)
                if at_edge is None:
                    with self.assertRaises(WaitFailedException):
                        nav.scroll(down=True)
                else:
                    self.assertIs(nav.scroll(down=True), at_edge)
                self.assertEqual(nav.task.scroll_relative.call_count, count)
                nav.task.ocr.assert_not_called()


class RegionSettleTests(unittest.TestCase):
    def test_samples_ignore_alpha_and_are_independent_of_reused_capture_buffers(self):
        frame = np.zeros((40, 40, 4), np.uint8)
        original = stability_sample(frame)
        frame[:, :, 3] = 255
        frame[:, :, :3] = 4
        self.assertEqual(original.shape, (40, 40, 3))
        self.assertEqual(changed_pixel_ratio(original, stability_sample(frame)), 0)
        frame[:10, :, :3] = 200
        self.assertEqual(changed_pixel_ratio(original, stability_sample(frame)), 0.25)
        empty = stability_sample(frame[:0])
        self.assertEqual(changed_pixel_ratio(empty, empty), 0)
        self.assertEqual(changed_pixel_ratio(empty, original), 1)

    def test_no_motion_waits_for_input_and_loss_of_view_resets_stable_time(self):
        page = np.full((40, 40, 3), 60, np.uint8)
        settle = RegionSettle(page, 0)
        self.assertFalse(settle.update(page, 0.05))
        self.assertFalse(settle.update(page, 0.25))
        self.assertTrue(settle.update(page, 0.36))
        self.assertFalse(settle.bounced(page))
        settle.reset_baseline()
        self.assertFalse(settle.update(page, 1.0))
        self.assertTrue(settle.update(page, 1.2))

    def test_bounce_requires_a_return_to_the_original_position(self):
        page = np.full((40, 40, 3), 60, np.uint8)
        peak = page + 12
        next_page = page.copy()
        next_page[:10] = 200
        for final, bounced in ((peak, False), (peak + 12, False), (next_page, False), (page + 2, True)):
            with self.subTest(bounced=bounced, final=final[0, 0, 0]):
                settle = RegionSettle(page, 0)
                self.assertFalse(settle.update(peak, 0.05))
                self.assertFalse(settle.update(final, 0.10))
                self.assertTrue(settle.update(final, 0.30))
                self.assertIs(settle.bounced(final), bounced)
