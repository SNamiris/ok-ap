"""Browse patrols and restore display-only reports with isolated data and offscreen Qt."""

import json
import unittest
from concurrent.futures import Future
from contextlib import chdir
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QLineEdit

from src.data.game_map import map_catalog
from src.gui.patrol_tab import PatrolTab
from src.patrol import Discovery, PatrolPoint, PatrolStore, PatrolSubroute, Progress
from src.patrol.progress import latest_report, load_report, save_report
from src.patrol.store import departures


class PatrolReportsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.store = PatrolStore()
        plan = self.store.create("Test", 200000, 2000001)
        x, z = plan.origin
        self.plan = self.store.update(plan, points=(PatrolPoint(x + 18, z), PatrolPoint(x + 18, z + 12)))
        self.key = self.plan.directory.name
        self.forest = PatrolSubroute(100000, 1000003, (), "Forest", start_height=4)
        x, z = self.forest.origin
        self.other = replace(self.forest, points=(PatrolPoint(x + 10, z),))

    def _write_report(self, plan, name, **fields):
        folder = Path("user_data/reports/patrol") / name
        folder.mkdir(parents=True)
        doc = {"patrol": plan.document(), "status": "completed", **fields}
        (folder / "report.json").write_bytes(json.dumps(doc).encode())
        return folder

    def _show_patrol(self):
        self.app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        self.enterContext(patch("src.gui.patrol_map.PatrolMap.request_color"))
        tab = PatrolTab(self.store)
        self.addCleanup(tab.close)
        task = SimpleNamespace(enabled=False, running=False, progress=None)
        tab.executor = Mock(current_task=None, current_job=None, exclusive_owner=None, onetime_tasks=[])
        tab.executor.get_task_by_class.return_value = task
        tab.resize(980, 720)
        tab.show()
        tab.timer.stop()
        self.app.processEvents()
        return tab

    def _finish_report_load(self, tab):
        if tab._report_future is not None:
            tab._report_future.result(timeout=5)
        tab._sync()

    def _select_map(self, tab, area_id):
        self.assertTrue(tab.areas.isEnabled())
        index = tab.areas.findData(area_id)
        self.assertGreaterEqual(index, 0)
        tab.areas.setCurrentIndex(index)
        tab.areas.activated.emit(index)

    def test_latest_report_ranks_by_full_timestamps_and_rechecks_changed_files(self):
        start = "2026-12-20T12:00:00"
        self._write_report(self.plan, "20261220-120000-ffff", started=start + ".100+08:00")
        self._write_report(
            self.plan, "20261220-120000-aaaa", started=start + ".900+08:00", finished=start + ".901+08:00"
        )
        latest = self._write_report(
            self.plan, "20261220-120000-0000", started=start + ".900+08:00", finished=start + ".999+08:00"
        )
        self._write_report(self.plan, "20261220-130000-east", started="2026-12-20T13:00:00+10:00")
        self._write_report(replace(self.plan, options={"switch_interval": 2}), "20261221-130000-edited")
        self.assertEqual(latest_report(self.plan).report, latest)
        with patch("src.patrol.progress.load_report", wraps=load_report) as load:
            self.assertEqual(latest_report(self.plan).report, latest)
            load.assert_not_called()
        legacy = self._write_report(self.plan, "20261221-120000-legacy")
        self.assertEqual(latest_report(self.plan).report, legacy)
        (legacy / "report.json").write_bytes(b"{")
        self.assertEqual(latest_report(self.plan).report, latest)

    def test_invalid_newer_reports_are_skipped(self):
        latest = self._write_report(self.plan, "20261220-120000-valid")
        for i, invalid in enumerate(
            (
                {"position": [10**400, 0]},
                {"discoveries": [{"xz": [1, 2], "source": "minimap", "segment": 1, "seconds": 10**400}]},
                {"failed_subroutes": [{"subroute": 2, "error": "bad"}]},
                {"subroute": True},
                {"completed_segments": [0]},
                {"finished": "invalid"},
            )
        ):
            with self.subTest(invalid=invalid):
                bad = self._write_report(self.plan, f"20261220-12001{i}-bad", **invalid)
                with self.assertRaises(ValueError):
                    load_report(bad)
        self.assertEqual(latest_report(self.plan).report, latest)

    def test_custom_options_use_the_selected_strategy_without_loading_script(self):
        (self.plan.directory / "meta.py").write_text("raise AssertionError('must not run')", encoding="utf-8")
        plan = self.store.update(self.store.load(self.key), options={"cruise_speed": "auto"})
        self.assertFalse(plan.builtin)
        folder = self._write_report(plan, "20261220-120000-custom")
        self.assertEqual(latest_report(plan).report, folder)
        self.assertIsNone(latest_report(replace(plan, builtin=True)))

    def test_restart_restores_times_field_markers_and_failures_without_resuming(self):
        started = datetime.now().astimezone() - timedelta(minutes=1)
        finished = started + timedelta(seconds=40)
        field = Discovery(self.plan.points[0].xz, "field", 1, 4.5, self.plan.area_id, 1)
        current = Progress(
            plan=self.plan,
            state="failed",
            segment=1,
            completed=frozenset({0}),
            position=self.plan.origin,
            discoveries=(field,),
            remaining=None,
            error="cliff",
            subroute=0,
            failed_subroutes=((1, "cliff"),),
        )
        self._write_report(self.plan, "older", started=(started - timedelta(seconds=1)).isoformat())
        targets = [{"area_id": self.plan.area_id, "target_id": 1, "source": "field", "xz": list(field.xz)}]
        folder = save_report(current, started, 39.5, [self.plan.origin], session_targets=targets, finished=finished)
        doc = json.loads((folder / "report.json").read_bytes())
        self.assertEqual(doc["session_targets"], targets)
        self.assertEqual(doc["subroute"], 1)
        tab = self._show_patrol()
        self._finish_report_load(tab)
        self.assertIsNone(tab.task.progress)
        self.assertEqual(tab.report, replace(current, started=started, finished=finished, report=folder.absolute()))
        self.assertIs(tab.canvas.progress, tab.report)
        for part in ("失败", "1/2", f"开始 {started:%Y-%m-%d %H:%M:%S}", f"结束 {finished:%Y-%m-%d %H:%M:%S}"):
            self.assertIn(part, tab.status.text())
        self.assertIn("巡游报告", tab.hint.text())
        self.assertIn("青星", tab.hint.text())
        self.assertFalse(tab.canvas.grab().isNull())
        tab.task.running = True
        tab.task.progress = replace(current, failed_subroutes=None)
        tab._sync()
        self.assertIn("↻", tab.status.text())

    def test_legacy_reports_infer_subroute_from_current_then_completed_segments(self):
        plan = self.store.update(self.plan, subroutes=(*self.plan.subroutes, self.other))
        current = self._write_report(plan, "current", current_segment=3, completed_segments=[1, 2])
        completed = self._write_report(plan, "complete", completed_segments=[1, 2, 3])
        for folder in (current, completed):
            self.assertEqual(load_report(folder).subroute, 1)

    def test_restored_report_fits_discoveries_and_delete_stays_bound_to_confirmed_row(self):
        first = replace(self.other, name="Alpha")
        plan = self.store.update(self.plan, subroutes=(first, self.other))
        marker = first.area.projection.pixel_to_world(100, 100)
        self._write_report(
            plan,
            "20261220-120000-report",
            subroute=2,
            completed_segments=[1, 2],
            discoveries=[{"xz": marker, "source": "minimap", "segment": 1, "seconds": 1.5}],
        )
        tab = self._show_patrol()
        self._finish_report_load(tab)
        self.assertEqual(tab.subroute_index, 1)
        self.assertTrue(tab.canvas.rect().contains(tab.canvas.to_screen(marker).toPoint()))
        tab.subroutes.setCurrentIndex(0)
        tab.hide()
        tab.show()
        self._finish_report_load(tab)
        self.assertEqual(tab.subroute_index, 0)
        tab.canvas.zoom_by(1.5)
        zoom = tab.canvas.zoom

        def confirm(dialog):
            tab.timer.timeout.emit()
            self.assertIn("Alpha", dialog.message_label.text())
            self.assertEqual((tab.subroute_index, tab.canvas.zoom), (0, zoom))
            tab.subroutes.setCurrentIndex(1)
            return True

        with patch.object(Dialog, "exec", confirm):
            tab._remove_subroute()
        self.assertEqual(self.store.load(self.key).subroutes, (self.other,))
        tab._sync()
        self.assertIsNone(tab.canvas.progress)

    def test_late_report_respects_even_reselecting_the_same_map(self):
        plan = self.store.update(self.plan, subroutes=(*self.plan.subroutes, self.other))
        folder = self._write_report(plan, "legacy", completed_segments=[1, 2, 3], position=self.other.origin)
        pending = Future()
        with patch("src.gui.patrol_tab._REPORT_POOL.submit", return_value=pending):
            tab = self._show_patrol()
        self._select_map(tab, plan.area_id)
        pending.set_result(replace(load_report(folder), plan=plan))
        tab._sync()
        self.assertEqual(tab.subroute_index, 0)
        self.assertIsNone(tab.canvas.progress.position_on(plan.area_id))

    def test_late_report_during_map_click_preserves_the_point_and_destination(self):
        plan = self.store.update(self.plan, subroutes=(*self.plan.subroutes, self.other))
        folder = self._write_report(plan, "late", subroute=2, position=self.other.origin)
        pending = Future()
        with patch("src.gui.patrol_tab._REPORT_POOL.submit", return_value=pending):
            tab = self._show_patrol()
        canvas = tab.canvas
        point = canvas.rect().center() + QPoint(90, 0)
        pixel = canvas.native(point.toPointF())
        expected = canvas.area.projection.pixel_to_world(pixel.x(), pixel.y())
        left = Qt.MouseButton.LeftButton

        def mouse(kind, buttons):
            event = QMouseEvent(
                kind,
                point.toPointF(),
                canvas.mapToGlobal(point).toPointF(),
                left,
                buttons,
                Qt.KeyboardModifier.NoModifier,
            )
            self.app.sendEvent(canvas, event)

        mouse(QEvent.Type.MouseButtonPress, left)
        pending.set_result(replace(load_report(folder), plan=plan))
        tab.timer.timeout.emit()
        mouse(QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)
        saved = self.store.load(self.key)
        self.assertEqual(saved.subroutes[0].points, (*self.plan.points, PatrolPoint(*expected)))
        self.assertEqual(saved.subroutes[1], self.other)
        self.assertIsNone(tab.canvas.progress)

    def test_late_report_keeps_in_progress_height_edit_and_view(self):
        plan = self.store.update(self.plan, subroutes=(*self.plan.subroutes, self.other))
        folder = self._write_report(plan, "late", subroute=2, position=self.other.origin)
        pending = Future()
        with patch("src.gui.patrol_tab._REPORT_POOL.submit", return_value=pending):
            tab = self._show_patrol()
        tab.canvas.zoom_by(1.5)
        zoom = tab.canvas.zoom
        tab.start_height.setFocus()
        self.app.sendEvent(
            tab.start_height, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_2, Qt.KeyboardModifier.NoModifier, "2")
        )
        pending.set_result(replace(load_report(folder), plan=plan))
        tab.timer.timeout.emit()
        self.assertEqual(tab.canvas.progress.report, folder)
        self.assertEqual((tab.subroute_index, tab.start_height.text(), tab.canvas.zoom), (0, "2", zoom))

    def test_newer_flight_discards_late_result_and_early_cancel_keeps_saved_report(self):
        folder = self._write_report(self.plan, "old", status="stopped")
        pending = Future()
        pending.set_running_or_notify_cancel()
        with patch("src.gui.patrol_tab._REPORT_POOL.submit", return_value=pending):
            tab = self._show_patrol()
        new = self._write_report(self.plan, "new", completed_segments=[1, 2])
        task = tab.task
        task.progress = replace(load_report(new), plan=self.plan)
        tab._sync()
        pending.set_result(replace(load_report(folder), plan=self.plan))
        self.assertEqual(tab.canvas.progress.report, new)

        def start(task, *args, **kwargs):
            task.running = True

        with patch("src.gui.patrol_tab.start_single_route", side_effect=start):
            tab.run_button.click()
        self.assertIsNone(tab.canvas.progress)
        task.running = False
        tab._sync()
        self.assertEqual(tab.canvas.progress.report, new)
        with patch.object(tab, "_open") as opened:
            tab.reports.click()
            opened.assert_called_once_with(new)

    def test_report_lookup_runs_off_thread_and_discards_results_after_edit(self):
        self._write_report(self.plan, "20261220-120000-report")
        gui = get_ident()
        started, release = Event(), Event()

        def lookup(*args, **kwargs):
            self.assertNotEqual(get_ident(), gui)
            started.set()
            self.assertTrue(release.wait(5))
            return latest_report(*args, **kwargs)

        with patch("src.gui.patrol_tab.latest_report", side_effect=lookup):
            try:
                tab = self._show_patrol()
                self.assertTrue(started.wait(5))
                pending = tab._report_future
                tab._save(0, name="Edited")
            finally:
                release.set()
            self.assertIsNotNone(pending.result(timeout=5))
        tab._sync()
        self.assertIsNone(tab.report)
        self.assertIsNone(tab.canvas.progress)

    def test_creation_dialogs_use_all_departures_and_preserve_defaults_by_id(self):
        tab = self._show_patrol()
        available = {area.id for area in map_catalog().values() if departures(area)}

        def choose_forest(dialog):
            areas, starts = dialog.findChildren(ComboBox)
            self.assertEqual({areas.itemData(i) for i in range(areas.count())}, available)
            self.assertEqual((areas.currentData(), starts.currentData()), (200000, 2000001))
            dialog.findChild(QLineEdit).setText("Forest")
            areas.setCurrentIndex(areas.findData(100000))
            starts.setCurrentIndex(starts.findData(1000003))
            return True

        for create in (tab._new, tab._new_subroute):
            with self.subTest(create=create.__name__), patch.object(Dialog, "exec", choose_forest):
                tab._refresh(self.key)
                self.assertEqual(tab.areas.count(), 1)
                create()
                sub = tab._current_subroute()
                self.assertEqual((sub.area_id, sub.waypoint_id), (100000, 1000003))
                self.assertEqual(tab.starts.currentData(), sub.waypoint_id)
                self.assertEqual(tab.areas.currentData(), sub.area_id)

    def test_browsing_an_empty_subroute_does_not_change_its_origin(self):
        draft = self.store.update(self.plan, subroutes=(*self.plan.subroutes, self.forest, self.other))
        tab = self._show_patrol()
        with patch.object(self.store, "update", wraps=self.store.update) as update:
            self._select_map(tab, 100000)
            self.assertEqual(tab.subroute_index, 1)
            self._select_map(tab, 200000)
            self.assertEqual(tab.subroute_index, 0)
            self._select_map(tab, 100000)
            self.assertTrue(tab.edit_origin.isVisible())
            with patch.object(Dialog, "exec", side_effect=[False, True]) as dialog:
                tab.edit_origin.click()
                tab.edit_origin.click()
                self.assertEqual(dialog.call_count, 2)
            update.assert_not_called()
        self.assertEqual(self.store.load(self.key), draft)

        def change_origin(dialog):
            areas, starts = dialog.findChildren(ComboBox)
            self.assertEqual((areas.currentData(), starts.currentData()), (100000, 1000003))
            areas.setCurrentIndex(areas.findData(101000))
            return True

        with patch.object(Dialog, "exec", change_origin):
            tab._edit_origin()
        edited = replace(self.forest, area_id=101000, waypoint_id=departures(map_catalog()[101000])[0].id)
        self.assertEqual(self.store.load(self.key).subroutes, (draft.subroutes[0], edited, self.other))
        self.assertEqual(tab.areas.currentData(), edited.area_id)
        self.assertEqual(tab.starts.currentData(), edited.waypoint_id)
        self.assertEqual(tab.areas.count(), 3)
        tab.subroutes.setCurrentIndex(0)
        self.assertFalse(tab.edit_origin.isVisible())

    def test_single_map_selector_only_edits_empty_subroutes(self):
        tab = self._show_patrol()
        self.assertFalse(tab.areas.isEnabled())
        single_map = self.store.merge("Single map", [self.key] * 2)
        tab._refresh(single_map.directory.name)
        self.assertFalse(tab.areas.isEnabled())
        empty = self.store.update(single_map, subroutes=(*single_map.subroutes, PatrolSubroute(200000, 2000001)))
        tab._refresh(empty.directory.name, subroute=2)
        self.assertGreater(tab.areas.count(), 1)
        self._select_map(tab, 100000)
        saved = self.store.load(empty.directory.name)
        self.assertEqual(saved.subroutes[:2], empty.subroutes[:2])
        self.assertEqual(saved.subroutes[2].area_id, 100000)
        self.assertEqual(saved.subroutes[2].waypoint_id, departures(map_catalog()[100000])[0].id)

    def test_live_map_follows_player_but_completed_patrol_allows_browsing(self):
        plan = self.store.update(self.plan, subroutes=(*self.plan.subroutes, self.other, self.other))
        tab = self._show_patrol()
        self.assertEqual([tab.areas.itemData(i) for i in range(tab.areas.count())], list(plan.areas))
        progress = Progress(
            plan=plan,
            state="running",
            segment=None,
            completed=frozenset(range(len(plan.points) - 1)),
            position=self.other.origin,
            discoveries=(),
            remaining=30,
            subroute=2,
        )
        task = tab.task
        task.running = True
        task.progress = progress
        tab._sync()
        self.assertEqual(tab.subroute_index, 2)
        last_position = self.other.points[0].xz
        progress = replace(
            progress,
            state="completed",
            completed=frozenset(range(len(plan.points))),
            position=last_position,
            remaining=None,
        )
        task.running = False
        task.progress = progress
        tab._sync()
        self._select_map(tab, 100000)
        self.assertEqual(tab.subroute_index, 1)
        with patch.object(tab.canvas, "to_screen", wraps=tab.canvas.to_screen) as project:
            tab.canvas.grab()
            self.assertIn(call(last_position), project.call_args_list)
        self._select_map(tab, 200000)
        for state in ("stopped", "failed", "yielded", "completed"):
            with self.subTest(state=state):
                task.progress = replace(progress, state=state)
                tab._sync()
                self.assertEqual(tab.subroute_index, 0)
        with patch.object(tab.canvas, "to_screen", wraps=tab.canvas.to_screen) as project:
            tab.canvas.grab()
            self.assertNotIn(call(last_position), project.call_args_list)
        tab.canvas.fit()
        view = tab.canvas.center, tab.canvas.zoom
        tab.canvas.progress = replace(task.progress, position=None)
        tab.canvas.fit()
        self.assertEqual((tab.canvas.center, tab.canvas.zoom), view)
        self._select_map(tab, 100000)
        tab.subroutes.setCurrentIndex(2)
        tab._sync()
        self.assertEqual(tab.subroute_index, 2)
        self.assertEqual(tab.canvas.area.id, 100000)
