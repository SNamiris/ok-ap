"""Exercise the same start/receipt boundary through legacy and terminal entry points."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.data.home_buildings import HomeBuilding
from src.data.home_products import WORKSHOP
from src.data.home_recipes import HOME_RECIPES
from src.home.production import BatchUnconfirmed, ProductionPanel
from src.home.reading import HomeReadError
from src.tasks.home_production.interface import ProductionInterface
from src.tasks.home_production.models import ProductionEntry
from src.tasks.home_production.navigator import ProductionStation
from src.tasks.home_production.progress import StartGuard, pending_starts
from src.tasks.home_production.reading import QueueSlot
from src.tasks.home_production.scheduler import ProductionScheduler

PRODUCT = "spirit_horn_ornament"
STATION = ProductionStation(WORKSHOP, 19)
START = call(0.820, 0.839)


class _Station:
    # Exercise the real selection-to-confirmation path without a task executor.
    _enqueue_batch = ProductionInterface._enqueue_batch
    _wait_view = ProductionInterface._wait_view

    def __init__(self):
        self.now = 0
        self._active_station = STATION
        self._wait_quantity_preview = Mock(return_value=("preview", 3))
        self._quantity = Mock(side_effect=lambda f: 2 if f == "changed" else 3)
        self._has_red_ingredient_count = Mock(side_effect=lambda f: f == "short")
        self._on_building = Mock(side_effect=lambda f, _: f != "other")
        self._free_slot = Mock(side_effect=lambda f: 2 if f == "unreadable" else 1)
        self._slot_occupied = Mock(side_effect=lambda frame, index: frame == "occupied" and index == 1)
        self._observed_slot = Mock(
            side_effect=lambda f, _: (
                QueueSlot(0.632, 0, 3 if f == "started" else 4) if f in ("started", "wrong") else None
            )
        )
        self.click = Mock()
        self.sleep = Mock()
        self.log_info = Mock()
        self.log_warning = Mock()
        self.tr = str

    def active_time(self):
        return self.now

    def replay(self, frames):
        def loop(*args, **kwargs):
            for self.now, frame in frames:
                yield frame

        self.loop = loop


class SharedStartTests(unittest.TestCase):
    def setUp(self):
        progress = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("src.tasks.home_production.progress.PRODUCTION_PROGRESS_DIR", progress))
        self.task = _Station()
        self.guard = Mock(wraps=StartGuard("test"))
        self.scheduler = ProductionScheduler(self.task, start_guard=self.guard)
        self.scheduler._handlers[WORKSHOP] = Mock()
        self.scheduler._handlers[WORKSHOP].verify.side_effect = lambda station, entry, frame: frame != "recipe"
        self.entry = ProductionEntry(WORKSHOP, PRODUCT, 3)

    def test_dropped_clicks_share_one_pending_record_and_credit_only_one_batch(self):
        events = []
        self.guard.reserve.side_effect = lambda *args: events.append("reserve")
        self.guard.confirm.side_effect = lambda *args: events.append("confirm")
        self.task.click.side_effect = lambda x, y, **kw: events.append("start") if x == 0.820 else None
        self.task.replay([(0.2, "idle"), (2.1, "idle"), (2.2, "idle"), (4.2, "idle"), (4.5, "started")])
        self.assertTrue(self.scheduler._enqueue_on_station(self.entry, STATION))
        self.assertEqual(events, ["reserve", "start", "start", "start", "confirm"])
        self.guard.reserve.assert_called_once_with(STATION, self.entry, 1, 3)
        self.guard.confirm.assert_called_once_with(STATION, self.entry, 1)
        self.assertEqual(self.entry.scheduled, 3)

    def test_changed_selection_or_slot_disarms_retries_even_if_the_old_preview_returns(self):
        for change in ("changed", "recipe", "short", "other", "wrong", "unreadable"):
            with self.subTest(change=change):
                entry = ProductionEntry(WORKSHOP, PRODUCT, 3)
                self.task.click.reset_mock()
                self.task.replay([(1, "idle"), (2.1, change), (3, "idle"), (4, "idle"), (5, "started")])
                self.assertTrue(self.scheduler._enqueue_on_station(entry, STATION))
                self.assertEqual(self.task.click.call_args_list.count(START), 1)
                self.assertEqual(entry.scheduled, 3)

    def test_no_confirmation_leaves_record_for_later_review(self):
        self.task.replay([(0.5, "unreadable"), (1, "wrong"), (3, "idle"), (4, "idle")])
        self.assertFalse(self.scheduler._enqueue_on_station(self.entry, STATION))
        self.assertEqual(self.task.click.call_args_list.count(START), 1)
        self.guard.reserve.assert_called_once()
        self.guard.confirm.assert_not_called()
        self.assertTrue(self.entry.uncertain)
        self.assertEqual(self.entry.scheduled, 0)

    def test_max_commits_only_an_occupied_slot_even_if_the_count_cannot_be_read(self):
        self.entry.quantity = None
        self.task._quantity.side_effect = AssertionError("MAX must not read quantity preview")
        self.task.replay([(0.1, "preview"), (0.3, "idle"), (2.6, "idle"), (3, "occupied")])
        self.assertTrue(self.scheduler._enqueue_on_station(self.entry, STATION))
        self.assertEqual(self.task.click.call_args_list.count(START), 1)
        self.guard.reserve.assert_called_once_with(STATION, self.entry, 1, None)
        self.guard.confirm.assert_called_once_with(STATION, self.entry, 1)
        self.assertFalse(pending_starts("test"))
        self.assertTrue(self.entry.count_incomplete)
        self.assertEqual(self.entry.scheduled, 0)
        self.assertFalse(self.entry.uncertain)

    def test_max_without_occupation_keeps_the_original_pending_record(self):
        self.entry.quantity = None
        self.task.replay([(0.1, "preview"), (0.3, "idle"), (2.6, "idle"), (3, "idle")])
        self.assertFalse(self.scheduler._enqueue_on_station(self.entry, STATION))
        self.assertEqual(self.task.click.call_args_list.count(START), 1)
        self.guard.reserve.assert_called_once_with(STATION, self.entry, 1, None)
        self.guard.confirm.assert_not_called()
        (pending,) = pending_starts("test")
        self.assertEqual((pending.product, pending.number, pending.index, pending.quantity), (PRODUCT, 19, 1, None))
        self.assertTrue(self.entry.uncertain)

    def test_failed_persistence_prevents_click_in_both_entry_points(self):
        self.guard.reserve.side_effect = HomeReadError("cannot save")
        with self.assertRaisesRegex(HomeReadError, "cannot save"):
            self.scheduler._enqueue_on_station(self.entry, STATION)
        panel = self._panel()
        with self.assertRaisesRegex(HomeReadError, "cannot save"):
            panel.start_batch(HOME_RECIPES[PRODUCT], 3, before_start=self.guard.reserve)
        self.assertNotIn(START, self.task.click.call_args_list)
        self.guard.confirm.assert_not_called()

    def _panel(self):
        panel = ProductionPanel(Mock(task=self.task), HomeBuilding.WORKSHOP)
        panel._quantity_preview = self.task._wait_quantity_preview
        panel._quantity = self.task._quantity
        panel.on_recipe = Mock(return_value=True)
        panel.has_red_ingredient_count = self.task._has_red_ingredient_count
        panel.on_building = Mock(side_effect=lambda f: f != "other")
        panel.count_idle_slots = Mock(side_effect=lambda f: 2 if f == "started" else 3)
        panel.slot_quantity = Mock(return_value=3)
        return panel

    def test_terminal_disappearing_building_cannot_rearm_or_confirm_an_unknown_frame(self):
        panel = self._panel()
        reserve = Mock()
        self.task.replay([(0.2, "other"), (1, "idle"), (3, "idle"), (4, "started"), (5, None)])
        with self.assertRaises(BatchUnconfirmed):
            panel.start_batch(HOME_RECIPES[PRODUCT], 3, before_start=reserve)
        reserve.assert_called_once_with(3)
        self.task.click.assert_called_once_with(0.820, 0.839)
        panel.slot_quantity.assert_not_called()

    def test_cancelled_observation_never_consumes_another_input(self):
        self.task.replay([(0.2, "idle"), (3, "started")])
        self.task._observed_slot.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.scheduler._enqueue_on_station(self.entry, STATION)
        self.assertEqual(self.task.click.call_args_list.count(START), 1)
        self.guard.confirm.assert_not_called()
