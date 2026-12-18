"""Offline plan storage and editor tests with isolated temporary files."""

import json
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from ok import og
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QCheckBox

from src.core.user_data import QUEUE_PLANS_FILE
from src.data.home_products import MILL
from src.gui.super_queue_tab import MemberDialog, SuperQueueTab, _folders
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import History
from src.super_queue.shiny import ShinyGuard
from src.super_queue.store import (
    TimingStore,
    load_plan,
    plan_names,
    save_plan,
    saved_groups,
    snapshot_production,
)
from tests.test_super_queue_host import QueueFixture


def sample_group():
    level = Member("difficulty", "100000", options={"level": 3}, on_failure="end_group")
    route = Member("route", "A", depends_on=(level.id,))
    return Member("group", "A + B", children=(level, route, Member("route", "B")), min_cycle_ms=90_000)


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class PresetStoreCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.plans = self.root / QUEUE_PLANS_FILE.name

    def test_plans_are_read_and_written_only_in_the_selected_file(self):
        plan = Plan((Member("route", "A", schedule=Schedule()),), production=False)
        other = self.root / "super_queue_plans.json"
        write(other, {"unrelated": asdict(plan)})
        before = other.read_bytes()
        self.assertEqual(plan_names(self.plans), [])
        with self.assertRaises(KeyError):
            load_plan("unrelated", self.plans)
        self.assertTrue(save_plan("shared", plan, self.plans))
        self.assertFalse(save_plan("shared", Plan(), self.plans))
        group = sample_group()
        changed = replace(plan, members=(*plan.members, group), shiny_policy="map", repeat=False)
        self.assertTrue(save_plan("shared", changed, self.plans, overwrite=True))
        self.assertTrue(save_plan("new", Plan(), self.plans))
        self.assertEqual(plan_names(self.plans), ["new", "shared"])
        self.assertEqual(load_plan("shared", self.plans), changed)
        self.assertEqual(list(saved_groups(self.plans)), [("shared", 2, group)])
        self.assertEqual(before, other.read_bytes())
        self.assertTrue(self.plans.is_file())

    def test_group_rename_preserves_timing_only_for_its_owner(self):
        with patch("src.super_queue.store.QUEUE_TIMING_FILE", self.root / "times.json"):
            row = replace(sample_group(), schedule=Schedule())
            original = Plan((row,), production=False)
            TimingStore(original, account_id="first").save({row.id: History(last_slot=1234)})
            renamed = replace(original, members=(replace(row, target="Renamed"),))
            self.assertEqual(TimingStore(renamed, account_id="first").load()[row.id].last_slot, 1234)
            self.assertEqual(TimingStore(renamed, account_id="second").load(), {})
            self.assertEqual(TimingStore(renamed).load(), {})

    def test_preview_never_initializes_route_or_patrol_metadata(self):
        store = Mock()
        store.folders.return_value = ["a"]
        store.load.return_value = Mock(runnable=True)
        store.load.return_value.name = "Example"
        self.assertEqual(_folders(store), {"a": "Example"})
        store.load.assert_called_once_with("a", initialize_meta=False)

    def test_production_snapshot_resolves_each_reference_once_and_preserves_the_editor(self):
        group = replace(sample_group(), options={"replenish": {"plan": "mill", "interval": 120}})
        daily = Member("daily_step", "replenish", options={"name": "mill"})
        plan = Plan((group, daily, Member("replenish", "mill")), production=False)
        rows = [{"building": MILL, "product": "wheat_flour", "quantity": 3}]
        with patch("src.super_queue.store.queue_plans.read_plans", return_value={"mill": {"queue": rows}}) as read:
            launch = snapshot_production(plan)
        read.assert_called_once()
        rows[0]["quantity"] = 9
        self.assertNotIn("queue", plan.members[0].options["replenish"])
        self.assertEqual(launch.members[0].options["replenish"]["queue"][0]["quantity"], 3)
        for step in launch.members[1:]:
            self.assertEqual(step.options["queue"][0]["quantity"], 3)
        with patch("src.super_queue.store.queue_plans.read_plans", return_value={}) as read:
            self.assertEqual(snapshot_production(launch), launch)
            self.assertEqual(snapshot_production(Plan((group,)), trial=True).members, (group,))
            self.assertEqual(snapshot_production(Plan((replace(group, enabled=False),))).members[0].enabled, False)
            read.assert_not_called()
            with self.assertRaises(ValueError):
                snapshot_production(plan)


class PresetEditorCase(QueueFixture):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication(["queue-presets", "-platform", "offscreen"])

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(og, "app", self.app))
        self.enterContext(patch.object(og, "executor", self.executor))
        self.enterContext(patch("src.gui.super_queue_tab._folders", return_value={"A": "A", "B": "B"}))
        self.guard = ShinyGuard(self.root / "shiny.json")
        self.enterContext(patch("src.gui.super_queue_tab.shiny_guard", self.guard))
        self.tab = SuperQueueTab(self.root / "plans.json")
        self.tab.executor = self.executor
        self.tab.resize(920, 650)
        self.tab.show()
        self.addCleanup(self.close, self.tab)

    def close(self, widget):
        widget.close()
        widget.deleteLater()
        self.qt.sendPostedEvents(widget, QEvent.Type.DeferredDelete)

    def dialog(self, row=None):
        dialog = MemberDialog(self.tab, row)
        self.addCleanup(self.close, dialog)
        dialog.open()
        return dialog

    def test_groups_can_be_saved_reused_copied_and_edited_independently(self):
        group = sample_group()
        self.tab.set_plan(Plan((group,), production=False))
        with patch("src.gui.super_queue_tab.choose_plan_name", return_value="Route"):
            self.tab.save_group.click()
        template = load_plan("Route", self.tab.plans)
        self.assertFalse(template.repeat)
        self.assertFalse(template.production)
        dialog = self.dialog()
        dialog.kind.setCurrentIndex(dialog.kind.findData("group"))
        dialog.target.setCurrentIndex(dialog.target.count() - 1)
        self.assertEqual(dialog.group.name.text(), "Route")
        self.assertEqual(dialog.min_cycle.value(), 90_000)
        dialog.min_cycle.setValue(600_000)
        self.assertTrue(dialog.validate(), dialog.error.text())
        copied = dialog.member
        self.assertEqual(copied.min_cycle_ms, 600_000)
        self.assertNotEqual(copied.children[0].id, template.members[0].children[0].id)
        self.assertEqual(copied.children[1].depends_on, (copied.children[0].id,))
        self.tab.set_plan(Plan((group, copied)))
        self.tab.copy.click()
        self.assertEqual(len(self.tab.plan.members), 3)
        self.assertEqual(load_plan("Route", self.tab.plans), template)
        edit = self.dialog(copied)
        self.assertTrue(edit.validate())
        self.assertEqual(edit.member, copied)

    def test_group_cannot_nest_or_schedule_individual_steps(self):
        dialog = self.dialog()
        dialog.kind.setCurrentIndex(dialog.kind.findData("group"))
        dialog.group.name.setText("Manual")
        self.assertFalse(dialog.validate())
        child = dialog.child_dialog(None)
        self.addCleanup(self.close, child)
        child.open()
        self.assertEqual(child.kind.findData("group"), -1)
        self.assertTrue(child.tabs.item("schedule").isHidden())
        child.kind.setCurrentIndex(child.kind.findData("difficulty"))
        child.target.setCurrentIndex(child.target.findData("101000"))
        self.assertEqual(child.level.findData(1), -1)
        child.level.setCurrentIndex(child.level.findData(4))
        self.assertTrue(child.validate(), child.error.text())
        self.assertEqual(child.member.options["level"], 4)
        self.assertEqual(child.member.on_failure, "end_group")
        dialog.group.steps = [child.member, Member("route", "A")]
        dialog.group.refresh(1)
        self.assertTrue(dialog.validate(), dialog.error.text())
        self.assertIsNone(dialog.member.children[0].schedule)
        self.assertEqual(dialog.member.children[1].depends_on, (child.member.id,))
        edit = self.dialog(dialog.member)
        edit.group.move_step(1)
        self.assertTrue(edit.validate(), edit.error.text())
        self.assertEqual(edit.member.children[0].kind, "route")
        self.assertEqual(edit.member.children[0].depends_on, ())

    def test_saving_as_a_new_plan_rekeys_rows_and_group_dependencies(self):
        group = sample_group()
        self.tab.set_plan(Plan((self.member, group), production=False))
        with patch("src.gui.super_queue_tab.choose_plan_name", side_effect=["First", "Second"]):
            self.tab._save()
            self.tab._save()
        first, second = [load_plan(key, self.tab.plans) for key in ("First", "Second")]
        self.assertNotEqual(first.id, second.id)
        self.assertNotEqual(first.members[0].id, second.members[0].id)
        self.assertNotEqual(first.members[1].children[0].id, second.members[1].children[0].id)
        children = second.members[1].children
        self.assertEqual(children[1].depends_on, (children[0].id,))

    def test_parameter_choices_and_task_specific_retry_options(self):
        dialog = self.dialog()
        dialog.kind.setCurrentIndex(dialog.kind.findData("daily_step"))
        dialog.target.setCurrentIndex(dialog.target.findData("activity"))
        dialog.auto_retry.setChecked(False)
        dialog.retry_interval.setValue(15)
        dialog.failure.setCurrentIndex(dialog.failure.findData("tail"))
        self.assertTrue(dialog.validate())
        self.assertEqual(dialog.member.target, "activity")
        self.assertEqual(dialog.member.retry_interval, 15)
        self.assertEqual(dialog.member.on_failure, "tail")
        production = self.root / "production.json"
        rows = [{"building": MILL, "product": "wheat_flour", "quantity": 8}]
        write(production, {"mill": {"queue": rows}})
        with patch("src.gui.super_queue_tab.PRODUCTION_PLANS_FILE", production):
            dlg = self.dialog()
            dlg.kind.setCurrentIndex(dlg.kind.findData("replenish"))
            self.assertTrue(dlg.validate(), dlg.error.text())
            self.assertEqual(dlg.member.options, {"queue": rows})

    def test_protection_changes_require_confirmation_and_preserve_new_events(self):
        def choose_settings(dialog):
            modes = next(box for box in dialog.findChildren(ComboBox) if box.findData("map") >= 0)
            modes.setCurrentIndex(modes.findData("map"))
            repeat = next(box for box in dialog.findChildren(QCheckBox) if box.text() == "循环运行")
            repeat.setChecked(False)
            return True

        with patch.object(Dialog, "exec", choose_settings):
            self.tab._settings()
        self.assertEqual(self.tab.plan.shiny_policy, "map")
        self.assertFalse(self.tab.plan.repeat)
        self.guard.protect("owner", "map", 100000)
        with patch.object(Dialog, "exec", return_value=False):
            self.tab.clear_protection.click()
        self.assertTrue(self.guard.protected("owner"))
        with patch.object(Dialog, "exec", side_effect=lambda: self.guard.protect("owner", "map", 101000)):
            self.tab.clear_protection.click()
        self.assertTrue(self.guard.protected("owner"))
        self.guard.protect("", "stop", None)
        with patch.object(Dialog, "exec", return_value=True):
            self.tab.clear_protection.click()
        self.assertEqual(set(self.guard.holds()), {"owner"})

    def test_stale_callbacks_do_not_reset_a_new_request_or_pause_the_wrong_task(self):
        self.tab._launching = "previous"
        self.host.queue_request_id = "new"
        self.host.pending_plan = self.tab.plan
        self.host.trial = True
        self.tab._tick()
        self.assertIs(self.host.pending_plan, self.tab.plan)
        self.assertTrue(self.host.trial)
        self.host.preset_owner = owner = Mock(paused=False)
        self.host.running = True
        self.tab._pause()
        owner.pause.assert_called_once()
        with patch("src.gui.super_queue_tab.stop_task") as stop:
            self.tab._stop()
        stop.assert_called_once_with(owner)
