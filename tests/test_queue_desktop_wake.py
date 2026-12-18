"""Desktop changes must not overwrite remote edits or act on stale execution snapshots."""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock, patch

from ok import og
from ok.ui.qt.tasks.config_form import ConfigForm
from ok.util.config import Config
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication

from src.gui.super_queue_tab import MemberDialog, SuperQueueTab
from src.home.hatch_config import COLLECT, FILTERED, HATCH_TASK, MODE, ORDERED, REFILL, SPECIAL, STRATEGY
from src.super_queue.control import cancel_start, prepare_start, set_paused
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import Run, State
from src.super_queue.shiny import ShinyGuard
from src.super_queue.store import load_plan, plan_revision, save_plan
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from tests.test_super_queue_host import QueueFixture


class DesktopWakeTests(QueueFixture):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication(["queue-wake", "-platform", "offscreen"])

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(og, "app", self.app))
        self.enterContext(patch.object(og, "executor", self.executor))
        self.enterContext(patch("src.gui.super_queue_tab._folders", return_value={"A": "A"}))
        self.choose = self.enterContext(patch("src.gui.super_queue_tab.choose_plan_name", return_value="Daily"))
        self.confirm = self.enterContext(patch("src.gui.super_queue_tab.confirm_overwrite", return_value=True))
        self.path = self.root / "plans.json"
        self.tab = SuperQueueTab(self.path)
        self.tab.executor = self.executor
        self.tab.resize(920, 650)
        self.tab.show()
        self.addCleanup(self.close, self.tab)
        self.timed = replace(self.member, schedule=Schedule(clock="04:05", wake=True))
        self.plan = Plan((self.timed,), production=False)

    def close(self, widget):
        widget.close()
        widget.deleteLater()
        self.qt.sendPostedEvents(widget, QEvent.Type.DeferredDelete)

    def dialog(self, row, **options):
        dlg = MemberDialog(self.tab, row, **options)
        self.addCleanup(self.close, dlg)
        dlg.open()
        dlg.tabs.set_current("schedule")
        self.qt.processEvents()
        return dlg

    def test_hatch_form_reveals_strategy_then_the_ordered_only_special_option(self):
        hatch = HomeHatchTask(self.executor, self.app)
        self.enterContext(patch.object(Config, "config_folder", str(self.root)))
        hatch.load_config()
        config = hatch.config
        form = ConfigForm(hatch, config, hatch.default_config, hatch.config_description, hatch.config_type)
        self.addCleanup(self.close, form)
        form.show()
        for mode, strategy, show_strategy, show_special in (
            (COLLECT, FILTERED, False, False),
            (REFILL, FILTERED, True, False),
            (REFILL, ORDERED, True, True),
            (COLLECT, ORDERED, False, False),
        ):
            config.update({MODE: mode, STRATEGY: strategy})
            form.update_config()
            self.qt.processEvents()
            self.assertEqual(form.config_widget_by_key[STRATEGY].isVisible(), show_strategy)
            self.assertEqual(form.config_widget_by_key[SPECIAL].isVisible(), show_special)

    def test_one_hatch_choice_with_optional_member_overrides(self):
        hatch = HomeHatchTask(self.executor, self.app)
        self.executor.onetime_tasks.append(hatch)
        self.assertNotIn(HATCH_TASK, self.tab.choices("task"))
        steps = self.tab.choices("daily_step")
        self.assertEqual(steps["hatch"], "自动孵化")
        self.assertNotIn("incubate", steps)
        dlg = self.dialog(Member("daily_step", "hatch", options={"settings": {}}))
        dlg.tabs.set_current("member")
        self.qt.processEvents()
        self.assertTrue(dlg.hatch_mode.isVisible())
        self.assertFalse(dlg.hatch_strategy.isVisible() or dlg.hatch_special.isVisible())
        dlg.hatch_mode.setCurrentIndex(dlg.hatch_mode.findData(REFILL))
        self.assertTrue(dlg.hatch_strategy.isVisible())
        dlg.hatch_strategy.setCurrentIndex(dlg.hatch_strategy.findData(ORDERED))
        self.assertTrue(dlg.hatch_special.isVisible())
        dlg.hatch_special.setCurrentIndex(dlg.hatch_special.findData("off"))
        self.assertTrue(dlg.validate())
        self.assertEqual(dlg.member.options["settings"], {MODE: REFILL, STRATEGY: ORDERED, SPECIAL: False})
        self.assertEqual(hatch.default_config[MODE], COLLECT)
        dlg.hatch_mode.setCurrentIndex(dlg.hatch_mode.findData(""))
        self.assertTrue(dlg.validate())
        self.assertEqual(dlg.member.options, {"settings": {}})

    def test_legacy_incubator_keeps_its_saved_identity_on_label_edit(self):
        old = Member("daily_step", "incubate", options={"selective": True}, schedule=Schedule(clock="04:05"))
        dlg = self.dialog(old)
        self.assertEqual(dlg.target.currentData(), "hatch")
        self.assertEqual(dlg.hatch_mode.currentData(), REFILL)
        self.assertEqual(dlg.hatch_strategy.currentData(), FILTERED)
        dlg.label.setText("筛选")
        self.assertTrue(dlg.validate())
        assert old.schedule and dlg.member.schedule
        self.assertEqual(dlg.member.schedule.timing_rule(None), old.schedule.timing_rule(None))
        self.assertEqual(dlg.member, replace(old, label="筛选", schedule=dlg.member.schedule))

    def test_legacy_home_preset_can_still_be_edited_and_armed(self):
        home = HomeDailyTask(self.executor, self.app)
        self.executor.onetime_tasks.append(home)
        row = Member(
            "task",
            f"{HomeDailyTask.__module__}.HomeDailyTask",
            options={"自动孵化桩": True, "孵蛋": True},
            schedule=Schedule(clock="04:05", wake=True),
        )
        dlg = self.dialog(row)
        dlg.label.setText("每日")
        self.assertTrue(dlg.validate())
        self.assertEqual(dlg.member.options, row.options)
        self.tab.set_plan(Plan((dlg.member,), production=False))
        self.tab._save()
        self.assertEqual(load_plan("Daily", self.path).members[0].options, row.options)

    def test_wake_is_opt_in_only_for_timed_root_members(self):
        dlg = self.dialog(self.member)
        self.assertFalse(dlg.wake.isVisible() or dlg.wake_help.isVisible() or dlg.wake.isChecked())
        for mode in ("once", "daily", "weekly", "interval"):
            dlg.mode.setCurrentIndex(dlg.mode.findData(mode))
            self.assertTrue(dlg.wake.isVisible() and dlg.wake_help.isVisible())
            self.assertFalse(dlg.wake.isChecked())
            self.assertTrue(dlg.validate())
            self.assertFalse(dlg.member.schedule.wake)
        dlg.enabled.setChecked(False)
        self.assertFalse(dlg.wake.isEnabled())
        dlg.enabled.setChecked(True)
        dlg.wake.setChecked(True)
        self.assertTrue(dlg.validate())
        self.assertTrue(dlg.member.schedule.wake)
        dlg.mode.setCurrentIndex(dlg.mode.findData("loop"))
        self.assertTrue(dlg.validate())
        self.assertIsNone(dlg.member.schedule)
        child = self.dialog(self.member, group_dialog=dlg)
        child.mode.setCurrentIndex(child.mode.findData("daily"))
        self.assertFalse(child.wake.isVisible())
        self.assertTrue(child.validate())
        self.assertIsNone(child.member.schedule)

    def test_wake_start_is_saved_once_and_preserved_across_label_edits(self):
        self.tab.set_plan(self.plan)
        self.tab.tabs.set_current("timed")
        with patch("src.super_queue.model.timestamp", return_value=100):
            self.tab._save()
        saved = load_plan("Daily", self.path)
        self.assertEqual(self.tab.plan, saved)
        self.assertEqual(saved.members[0].schedule.wake_since, 100)
        trigger = self.tab.table.item(0, 3)
        assert trigger is not None
        self.assertIn("定时拉起", trigger.text())
        self.tab._open()
        dlg = self.dialog(self.tab.plan.members[0])
        self.assertTrue(dlg.wake.isChecked())
        dlg.label.setText("Renamed")
        self.assertTrue(dlg.validate())
        self.tab.plan = replace(self.tab.plan, members=(dlg.member,))
        with patch("src.super_queue.model.timestamp", return_value=200):
            self.tab._save()
        self.assertEqual(load_plan("Daily", self.path).members[0].schedule.wake_since, 100)
        dlg.wake.setChecked(False)
        self.assertTrue(dlg.validate())
        self.tab.plan = replace(self.tab.plan, members=(dlg.member,))
        self.tab._save()
        self.assertFalse(load_plan("Daily", self.path).members[0].schedule.wake)

    def test_copy_and_save_as_do_not_arm_a_second_wakeup(self):
        self.tab.set_plan(self.plan)
        self.tab.tabs.set_current("timed")
        self.tab._save()
        self.tab._move("copy")
        first, copied = self.tab.plan.members
        assert first.schedule is not None and copied.schedule is not None
        self.assertTrue(first.schedule.wake)
        self.assertFalse(copied.schedule.wake)
        self.choose.return_value = "Other"
        self.tab._save()
        original = load_plan("Daily", self.path)
        clone = load_plan("Other", self.path)
        self.assertNotEqual(clone.id, original.id)
        self.assertTrue(original.members[0].schedule.wake)
        self.assertTrue(all(not m.schedule.wake and m.schedule.wake_since == 0 for m in clone.members))

    def test_idle_editor_uses_the_same_wake_cutoff_as_the_daemon(self):
        slot = datetime(2026, 12, 18, 4, 5, tzinfo=UTC).timestamp()
        self.tab.set_plan(replace(self.plan, offset=0))
        self.tab.tabs.set_current("timed")
        with patch("src.super_queue.model.timestamp", return_value=slot + 1), patch("time.time", return_value=slot + 2):
            self.tab._save()
            due = self.tab.table.item(0, 4)
            assert due is not None
            self.assertEqual(due.text(), datetime.fromtimestamp(slot + 86400).strftime("%m-%d %H:%M:%S"))
            self.host.running = True
            self.host.snapshot = State(self.tab.plan)
            self.tab._tick()
            active_due = self.tab.table.item(0, 4)
            assert active_due is not None
            self.assertEqual(active_due.text(), datetime.fromtimestamp(slot).strftime("%m-%d %H:%M:%S"))

    def test_finished_remote_wake_keeps_its_own_log_and_leaves_the_draft_alone(self):
        draft = Plan((self.member,), production=False)
        self.tab.set_plan(draft)
        self.tab.tabs.set_current("events")
        slot = datetime(2026, 12, 18, 4, 5, tzinfo=UTC).timestamp()
        plan = replace(self.plan, offset=0)
        prepare_start(self.host, plan, wake_token="token")
        with (
            patch("src.super_queue.wake.resolve_wake", return_value=(plan, {self.timed.id: slot})),
            patch("src.tasks.onetime.super_queue_task.shiny_guard", ShinyGuard(self.root / "guard.json")),
            patch("time.time", return_value=slot),
        ):
            self.host.run()
        self.tab._tick()
        self.assertEqual(self.tab.plan, draft)
        self.assertTrue(self.tab.start.isEnabled())
        self.assertFalse(self.tab.skip.isEnabled())
        latest = self.tab.table.item(0, 3)
        assert latest is not None
        self.assertEqual(latest.text(), "已完成")
        self.assertIs(self.tab.preview, self.host.snapshot)

    def test_loaded_draft_cannot_clobber_an_intervening_phone_edit(self):
        save_plan("Daily", self.plan, self.path)
        self.tab._open()
        self.tab.plan = replace(self.tab.plan, threshold=456)
        remote = replace(self.plan, threshold=234)
        self.assertTrue(
            save_plan("Daily", remote, self.path, overwrite=True, expected_revision=plan_revision(self.plan))
        )
        self.tab._save()
        self.assertIn("重新读取", self.tab.message.text())
        self.assertEqual(load_plan("Daily", self.path), remote)
        self.assertEqual(self.tab.plan.threshold, 456)
        self.choose.return_value = "Recovered"
        self.tab._save()
        self.assertEqual(load_plan("Recovered", self.path).threshold, 456)

    def test_overwrite_target_is_checked_again_after_confirmation(self):
        save_plan("Daily", self.plan, self.path)
        self.tab.set_plan(Plan((self.member,)))
        remote = replace(self.plan, repeat=False)
        self.confirm.side_effect = lambda *_: save_plan("Daily", remote, self.path, overwrite=True)
        self.tab._save()
        self.assertEqual(load_plan("Daily", self.path), remote)
        self.assertIn("另存", self.tab.message.text())

    def test_invalid_wake_account_cannot_arm_a_schedule(self):
        self.tab.set_plan(self.plan)
        with (
            patch("src.gui.super_queue_tab.wake_account", return_value=None),
            self.assertRaisesRegex(ValueError, "单一账号"),
        ):
            self.tab._save()
        self.assertFalse(self.path.exists())
        self.child.default_config["多账户模式"] = True
        self.child.config["多账户模式"] = True
        with self.assertRaisesRegex(ValueError, "多账户"):
            self.tab._save()
        self.assertFalse(self.path.exists())

    def test_skip_uses_the_token_shown_to_the_user(self):
        self.host.running = True
        self.tab.host = self.host
        self.tab.preview = State(self.plan, action_token="old")
        self.host.snapshot = State(self.plan, action_token="new")
        self.host.request_skip = Mock(return_value=False)
        self.tab._skip()
        self.host.request_skip.assert_called_once_with("old")
        self.assertIn("无法跳过", self.tab.message.text())

    def test_skip_button_waits_for_a_matching_live_dispatch(self):
        self.host.running = True
        self.host.snapshot = State(self.plan, runs={self.timed.id: Run(self.timed.id)}, action_token="shown")
        self.host.current_action_token = Mock(side_effect=["shown", "", "next"])
        for eligible in (True, False, False):
            self.tab._tick()
            self.assertEqual(self.tab.skip.isEnabled(), eligible)


class QueueControlTests(QueueFixture):
    def test_preparation_is_exclusive_and_late_cancellation_is_ignored(self):
        plan = Plan((self.member,), production=False)
        first = prepare_start(self.host, plan)
        plan.members[0].options["count"] = 100
        self.assertEqual(self.host.pending_plan.members[0].options["count"], 4)
        with self.assertRaises(ValueError):
            prepare_start(self.host, plan)
        self.assertTrue(cancel_start(self.host, first))
        second = prepare_start(self.host, plan, trial=True)
        self.assertFalse(cancel_start(self.host, first))
        self.assertTrue(self.host.trial)
        self.assertEqual(self.host.queue_request_id, second)
        self.assertTrue(cancel_start(self.host, second))
        self.assertIsNone(self.host.pending_plan)

    def test_due_mode_is_distinct_from_trial_and_finite_regular_launch(self):
        finite = Plan((replace(self.member, schedule=Schedule(wake=True)),), production=False, repeat=False)
        for kwargs in ({}, {"trial": True}, {"trial": True, "wake_token": "token"}):
            with self.assertRaises(ValueError):
                prepare_start(self.host, finite, **kwargs)
        request = prepare_start(self.host, finite, wake_token="token")
        self.assertEqual(self.host.pending_wake_token, "token")
        self.assertFalse(self.host.trial)
        self.assertTrue(cancel_start(self.host, request))
        self.assertIsNone(self.host.pending_wake_token)

    def test_conflicting_pending_or_exclusive_actions_cannot_rearm_host(self):
        plan = Plan((self.member,))
        with self.assertRaises(ValueError):
            prepare_start(self.host, plan, pending=lambda task: task is self.child)
        self.executor.exclusive_owner = "operation"
        with self.assertRaises(ValueError):
            prepare_start(self.host, plan)
        self.assertIsNone(self.host.pending_plan)

    def test_pause_resume_targets_owner_and_respects_global_shiny_hold(self):
        guard = ShinyGuard(self.root / "guard.json")
        self.enterContext(patch("src.super_queue.control.shiny_guard", guard))
        owner = self.host.preset_owner = Mock(paused=False)
        owner.pause.side_effect = lambda: setattr(owner, "paused", True)
        owner.unpause.side_effect = lambda: setattr(owner, "paused", False)
        self.assertFalse(set_paused(self.host, False))
        self.host.running = True
        self.assertTrue(set_paused(self.host, True))
        self.assertTrue(set_paused(self.host, True))
        owner.pause.assert_called_once()
        guard.protect("", "stop", None)
        with self.assertRaisesRegex(ValueError, "闪光"):
            set_paused(self.host, False)
        owner.unpause.assert_not_called()
        self.assertTrue(guard.clear(""))
        self.assertTrue(set_paused(self.host, False))
        self.assertTrue(set_paused(self.host, False))
        owner.unpause.assert_called_once()
