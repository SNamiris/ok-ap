"""Offline migration and editor tests. No game instance or real plan directory is needed."""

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

from src.core.user_data import QUEUE_PLANS_FILE, QUEUE_PLANS_V2_FILE
from src.data.home_products import MILL
from src.gui.super_queue_tab import MemberDialog, SuperQueueTab, _folders, _unused_difficulties
from src.route.store import DIFFICULTIES
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import History
from src.super_queue.shiny import ShinyGuard
from src.super_queue.store import (
    TimingStore,
    legacy_presets,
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
        self.paths = [self.root / f"{kind}.json" for kind in ("route", "patrol", "production")]
        self.plans = self.root / QUEUE_PLANS_FILE.name

    def test_v1_names_and_timers_survive_a_v2_save(self):
        plan = Plan((Member("route", "A", schedule=Schedule()),), production=False)
        source = asdict(plan)
        source.pop("repeat")
        source.pop("shiny_policy")
        source["version"] = 1
        write(self.plans, {"old": source})
        before = self.plans.read_bytes()
        self.assertEqual(load_plan("old", self.plans), plan)
        self.assertFalse(save_plan("old", Plan(), self.plans))
        group = sample_group()
        changed = replace(plan, members=(*plan.members, group), shiny_policy="map", repeat=False)
        self.assertTrue(save_plan("old", changed, self.plans, overwrite=True))
        self.assertTrue(save_plan("new", Plan(), self.plans))
        self.assertEqual(plan_names(self.plans), ["new", "old"])
        self.assertEqual(load_plan("old", self.plans), changed)
        self.assertEqual(list(saved_groups(self.plans)), [("old", 2, group)])
        self.assertEqual(before, self.plans.read_bytes())
        self.assertTrue((self.root / QUEUE_PLANS_V2_FILE.name).is_file())
        with patch("src.super_queue.store.QUEUE_TIMING_FILE", self.root / "times.json"):
            row = replace(group, schedule=Schedule())
            original = Plan((row,), production=False)
            TimingStore(original).save({row.id: History(last_slot=1234)})
            renamed = replace(original, members=(replace(row, target="Renamed"),))
            self.assertEqual(TimingStore(renamed).load()[row.id].last_slot, 1234)

    def test_import_is_read_only_and_retains_duplicate_routes_difficulty_and_legacy_flags(self):
        route, patrol, production = self.paths
        write(
            route,
            {
                "example": {
                    "queue": ["A", "A", "B"],
                    "repeat": True,
                    "min_cycle_ms": 90_001,
                    "map_difficulties": {"101000": 6},
                }
            },
        )
        write(patrol, {"example": {"queue": ["P", "P"]}})
        rows = [{"building": MILL, "product": "wheat_flour", "quantity": None, "quality": "low"}]
        write(production, {"mill": {"queue": rows}})
        write(
            self.root / "RunRouteTask.json",
            {
                "路线": "C",
                "新芽山谷难度": DIFFICULTIES[3],
                "循环运行": False,
                "自动生产": True,
                "补产间隔(分钟)": 12,
                "生产方案": "mill",
            },
        )
        write(self.root / "RunPatrolTask.json", {"巡游路线": "single", "超视距定位": True})
        write(
            self.root / "HomeProductionQueueTask.json",
            {"家园生产队列": rows, "执行模式": "循环生产", "补产间隔(分钟)": 25, "进度标识": "left"},
        )
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        skipped = []
        plans = dict(legacy_presets(self.root, *self.paths, skipped=skipped))
        self.assertEqual(skipped, [])
        self.assertEqual(len(plans), 6)
        self.assertFalse(any(plan.production for plan in plans.values()))
        self.assertEqual(plans, dict(legacy_presets(self.root, *self.paths)))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir()})
        plan = plans["路线队列 · example"]
        (group,) = plan.members
        self.assertTrue(plan.repeat)
        self.assertEqual(group.min_cycle_ms, 90_001)
        self.assertEqual([step.target for step in group.children], ["101000", "A", "A", "B"])
        self.assertEqual(len({step.id for step in group.children}), 4)
        self.assertEqual(group.children[0].options["level"], 6)
        self.assertEqual(group.children[1].depends_on, (group.children[0].id,))
        route_config = plans["路线队列 · RunRouteTask.json"]
        self.assertFalse(route_config.repeat)
        self.assertEqual(route_config.members[0].options["replenish"], {"plan": "mill", "interval": 720})
        self.assertEqual(route_config.members[0].children[0].options["level"], 3)
        for name in ("example", "RunPatrolTask.json"):
            patrol_plan = plans["巡游队列 · " + name]
            self.assertFalse(patrol_plan.repeat)
            self.assertTrue(patrol_plan.members[0].children[0].options["超视距定位"])
        self.assertEqual(plans["家园生产队列 · mill"].members[0].options["queue"], rows)
        current = plans["家园生产队列 · HomeProductionQueueTask.json"].members[0].options
        self.assertEqual((current["minutes"], current["scope"]), (25, "left"))

    def test_invalid_source_cannot_execute_as_a_partially_imported_group(self):
        route, patrol, production = self.paths
        write(route, {"bad": {"queue": ["A", "../B"]}, "ok": {"queue": ["A"]}})
        write(patrol, {"bad": {"queue": ["P", ""]}})
        write(production, {"bad": {"queue": [{"building": MILL, "product": "wheat_flour", "quantity": 0}]}})
        skipped = []
        drafts = dict(legacy_presets(self.root, *self.paths, skipped=skipped))
        self.assertEqual(list(drafts), ["路线队列 · ok"])
        self.assertEqual(len(skipped), 3, skipped)

    def test_daily_preset_is_an_account_scoped_reference_and_contains_no_account_list(self):
        path = self.root / "DailyTask.json"
        write(path, {"账号列表": "first\nsecond", "每日收菜": True})
        original = path.read_bytes()
        plan = dict(legacy_presets(self.root, *self.paths))["一键日常 · DailyTask.json"]
        self.assertFalse(plan.production or plan.repeat)
        self.assertEqual(plan.members[0].target, "src.tasks.onetime.daily_task.DailyTask")
        self.assertEqual(plan.members[0].options, {})
        self.assertEqual(path.read_bytes(), original)

    def test_preview_never_initializes_route_or_patrol_metadata(self):
        store = Mock()
        store.folders.return_value = ["a"]
        store.load.return_value = Mock(runnable=True)
        store.load.return_value.name = "Example"
        self.assertEqual(_folders(store), {"a": "Example"})
        store.load.assert_called_once_with("a", initialize_meta=False)

    def test_preview_distinguishes_unreachable_and_replaced_declarations(self):
        valley = Member("difficulty", "100000", options={"level": 3})
        city = Member("difficulty", "101000", options={"level": 6})
        later = valley.copy_row()
        route = Member("route", "test")
        with patch("src.gui.super_queue_tab.route_store.load") as load:
            load.return_value.areas = (100000,)
            self.assertEqual(_unused_difficulties((valley, city, later, route)), {valley.id, city.id})
            load.assert_called_once_with("test", initialize_meta=False)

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

    def test_missing_referenced_preset_and_old_pending_do_not_change_user_files(self):
        from src.tasks.home_production.models import production_entries
        from src.tasks.home_production.progress import ProductionProgress

        rows = [{"building": MILL, "product": "wheat_flour", "quantity": 9}]
        write(self.root / "RunRouteTask.json", {"路线": "A", "自动生产": True, "生产方案": "missing"})
        write(
            self.root / "HomeProductionQueueTask.json",
            {"家园生产队列": rows, "执行模式": "定量生产", "进度标识": "X"},
        )
        with patch("src.tasks.home_production.progress.PRODUCTION_PROGRESS_DIR", self.root / "progress"):
            record = ProductionProgress(production_entries(rows), "X", str)
            record.save(pending={"slot": 1})
            before = record.path.read_bytes()
            skipped = []
            self.assertFalse(list(legacy_presets(self.root, *self.paths, skipped=skipped)))
            self.assertEqual(len(skipped), 2, skipped)
            self.assertEqual(record.path.read_bytes(), before)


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

    def test_import_preview_cancel_append_repeat_and_copy(self):
        group = sample_group()
        draft = Plan((group,), repeat=False, production=False)
        self.tab.set_plan(Plan((self.member,), production=False))
        original = self.tab.plan
        with (
            patch("src.gui.super_queue_tab.legacy_presets", return_value=[("Sample", draft)]),
            patch("src.gui.super_queue_tab.choose_plan_name", return_value="Sample"),
            patch.object(Dialog, "exec", return_value=False) as confirm,
        ):
            self.tab._import()
            self.assertEqual(self.tab.plan, original)
            confirm.return_value = True
            self.tab._import()
            self.tab._import()
            self.assertEqual(len(self.tab.plan.members), 2)
            self.assertEqual(self.tab.plan.members[-1].target, "Sample")
            self.assertEqual(self.tab.plan.members[-1].id, group.id)
            self.assertFalse(self.tab.plans.exists())
            self.tab.copy.click()
            self.assertEqual(len(self.tab.plan.members), 3)
            self.assertNotEqual(self.tab.plan.members[-1].id, group.id)
        with patch("src.gui.super_queue_tab.choose_plan_name", side_effect=["First", "Second"]):
            self.tab._save()
            self.tab._save()
        first, second = [load_plan(key, self.tab.plans) for key in ("First", "Second")]
        self.assertNotEqual(first.id, second.id)
        self.assertNotEqual(first.members[1].children[0].id, second.members[1].children[0].id)

    def test_standalone_production_import_cannot_start_an_infinite_group_child(self):
        rows = [{"building": MILL, "product": "wheat_flour", "quantity": 1}]
        options = {"standalone": True, "mode": "循环生产", "minutes": 10, "queue": rows}
        preset = Plan((Member("replenish", "production", options=options),), repeat=False, production=False)
        self.tab.set_plan(Plan((self.member,), production=False))
        with (
            patch("src.gui.super_queue_tab.legacy_presets", return_value=[("Mill", preset)]),
            patch("src.gui.super_queue_tab.choose_plan_name", return_value="Mill"),
            patch.object(Dialog, "exec", return_value=True),
        ):
            self.tab._import()
        row = self.tab.plan.members[-1]
        self.assertEqual(row.cooldown, 600)
        self.assertFalse(row.from_start)
        self.assertEqual(row.options, {"queue": rows})
        self.assertEqual(preset.members[0].options, options)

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

    def test_editing_a_v1_daily_row_keeps_its_original_order_until_the_target_changes(self):
        from src.tasks.onetime.daily_task import DailyTask

        daily = DailyTask(self.executor, self.app)
        daily.config = dict(daily.default_config)
        self.executor.onetime_tasks.append(daily)
        source = Plan((Member("task", f"{DailyTask.__module__}.DailyTask"),))
        old = Plan.parse({**asdict(source), "version": 1})
        self.assertTrue(old.members[0].legacy_home_order)
        dialog = self.dialog(old.members[0])
        dialog.label.setText("Renamed")
        self.assertTrue(dialog.validate(), dialog.error.text())
        self.assertTrue(dialog.member.legacy_home_order)
        dialog.target.setCurrentIndex(dialog.target.findData(self.member.target))
        self.assertTrue(dialog.validate(), dialog.error.text())
        self.assertFalse(dialog.member.legacy_home_order)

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
