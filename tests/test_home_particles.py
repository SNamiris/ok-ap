"""Elemental particle popup classification, OCR and full backpack scan replays."""

import unittest
from unittest.mock import Mock, call

import cv2
import numpy as np
from ok import TaskDisabledException

from src.core.base_game_task import BaseGameTask
from src.data.home_orders import BACKPACK_ITEMS, PARTICLE_IDS
from src.home.inventory import PARTICLE_DISMISS_POS, HomeInventory
from src.home.reading import HomeReadError
from src.image.home_inventory import TABS, particle_pill_pos, particle_popup_visible, particle_slots
from src.image.home_items import item_texture, reference_frame
from tests.test_home_fixtures import fixture_frame, screen_executor

VALUES = (17113, 19294, 9001, 3446, 19930, 18504, 18540, 9786, 3574)


def popup_at(x=1010):
    return fixture_frame("particles_popup.png", x, 100)


def bag_with_pill(x=1454):
    # The existing inventory fixture starts below the currency strip. Render the entry icon at its UI scale.
    image = fixture_frame("inventory.jpg", 167, 160)
    icon = cv2.resize(item_texture(BACKPACK_ITEMS[700].icon), (48, 48), interpolation=cv2.INTER_AREA)
    image[22:70, x : x + 48] = icon[:, :, :3] * (icon[:, :, 3:] / 255)
    return image


class ParticleImageTests(unittest.TestCase):
    def test_popup_real_ocr_resolutions_shift_and_compression(self):
        popup = popup_at()
        bag = HomeInventory(Mock(executor=screen_executor()))
        for frame in (None, bag_with_pill(), np.zeros_like(popup), np.full_like(popup, 255)):
            self.assertFalse(particle_popup_visible(frame))
        for height in (720, 900, 1080, 1440, 2160):
            with self.subTest(height=height):
                scaled = cv2.resize(popup, (height * 16 // 9, height))
                self.assertEqual(bag._particle_counts(reference_frame(scaled)), dict(enumerate(VALUES, 700)))
        for x in (940, 1017, 1080, 1200):
            with self.subTest(x=x):
                _, encoded = cv2.imencode(".jpg", popup_at(x), [cv2.IMWRITE_JPEG_QUALITY, 55])
                compressed = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
                assert compressed is not None
                slots = particle_slots(compressed)
                assert slots is not None
                self.assertEqual([slot.item for slot in slots], list(range(700, 709)))

    def test_color_separates_similar_icons_and_rejects_duplicates_and_occlusion(self):
        popup = popup_at()
        slots = particle_slots(popup)
        assert slots is not None

        def icon(index):
            slot = slots[index]
            return np.s_[slot.y : slot.y + 80, slot.x : slot.x + 80]

        swapped = popup.copy()
        for a, b in ((0, 7), (5, 8)):
            swapped[icon(a)], swapped[icon(b)] = popup[icon(b)], popup[icon(a)]
        reordered = particle_slots(swapped)
        assert reordered is not None
        self.assertEqual([s.item for s in reordered], [707, 701, 702, 703, 704, 708, 706, 700, 705])
        for index, fill in ((7, popup[icon(0)]), (2, 0), (2, 245), (0, popup[icon(0)] * 0.45 + 125)):
            damaged = popup.copy()
            damaged[icon(index)] = fill
            self.assertIsNone(particle_slots(damaged))
        # Hiding the last icon and its number still leaves the card title and progress bar.
        covered = popup.copy()
        covered[icon(8)] = 245
        slots[8].number(covered)[:] = 245
        self.assertIsNone(particle_slots(covered))

    def test_only_a_verified_blank_tail_and_read_zero_values_become_explicit_zeros(self):
        popup = popup_at()
        slots = particle_slots(popup)
        assert slots is not None
        blank = popup[574:654, 1332:1567]
        partial = popup.copy()
        for i in (7, 8):
            slot = slots[i]
            partial[slot.y : slot.y + 80, slot.x : slot.x + 235] = blank
            if i == 7:
                self.assertIsNone(particle_slots(partial))  # hole before the last visible card
        task = Mock()
        ocr = task.executor.ocr_lib.return_value.text_recognizer
        ocr.return_value = [("0/23000", 1)] + [("10/23000", 1)] * 6
        bag = HomeInventory(task)
        counts = bag._particle_counts(partial)
        assert counts is not None
        self.assertEqual(set(counts), PARTICLE_IDS)
        self.assertEqual([counts[i] for i in range(700, 709)], [0, 10, 10, 10, 10, 10, 10, 0, 0])
        for slot in slots[:7]:
            partial[slot.y : slot.y + 80, slot.x : slot.x + 235] = blank
        self.assertIsNone(bag._particle_counts(partial))
        ocr.assert_called_once()


class ParticleScanTests(unittest.TestCase):
    def test_keep_cursor_dispatched_only_for_popup_click(self):
        executor = screen_executor()
        task = BaseGameTask(executor, Mock(tr=str))
        task.click_relative(0.75, 0.1, keep_cursor=True)
        self.assertTrue(executor.interaction.click.call_args.kwargs["keep_cursor"])
        task.click_relative(0.75, 0.1)
        self.assertNotIn("keep_cursor", executor.interaction.click.call_args.kwargs)

    def setUp(self):
        self.bag_frame = bag_with_pill()
        self.popup = popup_at()
        self.menu = np.zeros_like(self.popup)
        self.unknown = np.zeros_like(self.popup)
        self.task = Mock()
        self.task._ui_page_appear_in_frame.side_effect = lambda page, frame: frame is self.menu
        self.ocr = self.task.executor.ocr_lib.return_value.text_recognizer
        self.good = [(f"{n}/23000", 1) for n in VALUES]
        self.ocr.return_value = self.good
        self.bag = HomeInventory(self.task)
        self.bag._tab_frame = self.tab_frame = Mock(return_value=self.unknown)

    def replay(self, *sequences):
        frames = iter(([self.bag_frame], *sequences))
        self.task.active_time.return_value = 0.0

        def stream():
            for frame in next(frames):
                self.task.active_time.return_value += 0.25
                yield frame

        self.task.loop.side_effect = lambda timeout, *, yield_frame=True, **kwargs: (
            stream() if yield_frame else range(2)
        )

    def test_scan_relocates_entry_retries_dropped_inputs_and_confirms_closure_before_tabs(self):
        shifted = bag_with_pill(1370)
        self.assertEqual(particle_pill_pos(shifted), (1426, 46))
        animated = self.popup.copy()
        animated[210:590, 1100:1540] = 205
        self.replay(
            [
                self.bag_frame,
                None,
                self.unknown,
                shifted,
                shifted,
                shifted,
                shifted,
                shifted,
                animated,
                *[self.popup] * 3,
            ],
            [self.popup, self.unknown, self.popup, None, self.popup, self.bag_frame],
            [self.bag_frame, self.menu],
        )
        stock = self.bag.scan()
        self.assertEqual(dict(stock), dict(enumerate(VALUES, 700)))
        self.assertEqual(self.ocr.call_count, 2)
        self.assertEqual(
            self.task.click_relative.call_args_list,
            [call(x / 1920, 46 / 1080, after_sleep=0, keep_cursor=True) for x in (1510, 1426, 1426)],
        )
        self.assertEqual(self.task.move_relative.call_args_list, [call(*PARTICLE_DISMISS_POS)] * 3)
        self.assertEqual(self.tab_frame.call_args_list, [call(tab, select=True) for tab in TABS])
        self.task.send_key.assert_called_once_with("esc", after_sleep=0.4)

    def test_popup_already_open_retries_incomplete_and_disagreeing_ocr_without_reclicking(self):
        self.replay([self.popup] * 9, [self.popup, self.bag_frame], [self.menu])
        self.ocr.side_effect = [
            self.good[:-1],
            [*self.good[:-1], ("", 0)],
            [*self.good[:-1], ("5/23000", 1)],
            self.good,
            self.good,
        ]
        self.assertEqual(dict(self.bag.scan()), dict(enumerate(VALUES, 700)))
        self.task.click_relative.assert_not_called()

    def test_neither_a_missing_entry_nor_a_pill_without_a_backpack_authorizes_a_click(self):
        no_pill = fixture_frame("inventory.jpg", 167, 160)
        no_bag = self.bag_frame.copy()
        no_bag[100:] = 0
        self.replay([no_pill, no_bag, self.unknown, None] * 3, [self.menu])
        with self.assertRaises(HomeReadError):
            self.bag.scan()
        self.task.click_relative.assert_not_called()
        self.task.move_relative.assert_not_called()
        self.tab_frame.assert_not_called()

    def test_unreadable_popup_is_dismissed_and_closure_timeout_never_publishes_stock(self):
        self.ocr.return_value = [*self.good[:-1], ("1K/23000", 1)]
        self.replay([self.popup] * 4, [self.unknown, self.popup, self.bag_frame, self.menu])
        with self.assertRaises(HomeReadError):
            self.bag.scan()
        self.task.move_relative.assert_called_once_with(*PARTICLE_DISMISS_POS)
        self.task.send_key.assert_called_once_with("esc", after_sleep=0.4)
        self.ocr.return_value = self.good
        self.replay([self.popup] * 3, [self.popup, None, self.unknown], [self.popup, self.unknown])
        with self.assertRaisesRegex(HomeReadError, "popup did not close"):
            self.bag.scan()
        self.tab_frame.assert_not_called()
        self.task.send_key.assert_called_once()

    def test_cancellation_during_dismissal_stops_even_cleanup_inputs(self):
        self.replay([self.popup] * 3, [self.popup, self.unknown, self.popup])
        self.task.executor.check_enabled.side_effect = [None, TaskDisabledException]
        with self.assertRaises(TaskDisabledException):
            self.bag.scan()
        self.task.move_relative.assert_called_once_with(*PARTICLE_DISMISS_POS)
        self.tab_frame.assert_not_called()
        self.task.send_key.assert_not_called()
