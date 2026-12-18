"""Offscreen account planning keeps selection, edits and timing scoped to the right block."""

import json
from dataclasses import replace
from threading import Event
from typing import Any
from unittest.mock import patch

from ok import og
from ok.core.start_controller import StartController
from ok.ui.qt.kit.dialogs import Dialog
from PySide6.QtCore import QEvent, QModelIndex, Qt
from PySide6.QtWidgets import QApplication, QCheckBox, QLabel

from src.account import store as accounts
from src.account.session import bind_session
from src.gui.super_queue_tab import MemberDialog, SuperQueueTab
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import History, State
from src.super_queue.store import TimingStore, load_plan, save_plan, select_plan, selected_plan
from src.tasks import account_batch_store as store
from src.tasks.account_batch import BatchResult, BlockResult, batch_progress
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from tests.test_super_queue_host import QueueFixture


class QueuePageFixture(QueueFixture):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication(["account-batches", "-platform", "offscreen"])

    def setUp(self):
        super().setUp()
        with patch("ok.core.start_controller.Handler"):
            self.controller: Any = StartController({}, Event())
        self.app.start_controller = self.controller
        self.enterContext(patch.object(og, "app", self.app))
        self.enterContext(patch.object(og, "executor", self.executor))
        self.plans = self.root / "plans.json"
        self.batches = self.root / "batches.json"

    def create_tab(self):
        tab = SuperQueueTab(self.plans, batches=self.batches, accounts=self.root / "accounts.json")
        tab.executor = self.executor
        tab.resize(920, 650)
        tab.show()
        self.addCleanup(self.close_tab, tab)
        return tab

    def close_tab(self, tab):
        tab.close()
        tab.deleteLater()
        self.qt.sendPostedEvents(tab, QEvent.Type.DeferredDelete)


class FirstOpenGuiTests(QueuePageFixture):
    def test_empty_install_can_run_a_single_plan_without_registering_or_creating_an_account(self):
        page = self.create_tab()
        self.assertFalse(page.in_batch)
        self.assertFalse(page.plan.members)
        self.assertFalse(any(self.root.iterdir()))
        page.mode.set_current("batch")
        self.assertFalse(page.batch_editor.accounts)
        self.assertFalse(page.batch_editor.batch.blocks)
        page.mode.set_current("single")
        page.set_plan(Plan((self.member,), production=False, repeat=False))
        with patch("src.tasks.account_batch.login_account") as login:
            page.start.click()
            self.assertEqual(self.host.pending_plan, page.plan)
            self.assertIsNone(self.host.pending_batch)
            self.controller._discard_pending(self.host)
            self.host.run()
            login.assert_not_called()
        self.child.run.assert_called_once_with()
        self.assertEqual(self.host.last_plan_account, "")
        self.assertFalse(any(self.root.iterdir()))


class AccountBatchGuiTests(QueuePageFixture):
    def setUp(self):
        super().setUp()
        accounts.sync_account_list_text("first\nsecond")
        self.first = accounts.resolve_account_id("first")
        self.second = accounts.resolve_account_id("second")
        self.plan = Plan((replace(self.member, options={}),), production=False, repeat=False)
        save_plan("Daily", self.plan, self.plans)
        select_plan("Daily", self.plans)
        self.page = self.create_tab()
        self.page.mode.set_current("batch")
        self.editor = self.page.batch_editor

    def make_blocks(self):
        e = self.editor
        e.name.setText("Night")
        e.add_button.click()
        e.copy_button.click()
        e.account.setCurrentIndex(e.account.findData(self.second))
        e.copy_button.click()
        e.account.setCurrentIndex(e.account.findData(self.first))
        a, b, c = e.batch.blocks
        self.assertEqual([a.account_id, b.account_id, c.account_id], [self.first, self.second, self.first])
        self.assertEqual(len({a.id, b.id, c.id}), 3)
        self.assertEqual({a.plan_id, b.plan_id, c.plan_id}, {self.plan.id})
        return a, b, c

    def test_edit_blocks_drag_disable_fold_and_restore_each_selection_without_start(self):
        e = self.editor
        a, b, c = self.make_blocks()
        e.fold.click()
        self.assertIn("sample", e.rows.item(2).text())
        e.fold.click()
        self.assertNotIn("sample", e.rows.item(2).text())
        e.up.click()
        self.assertEqual(e.batch.blocks, (a, c, b))
        self.assertTrue(e.rows.model().moveRow(QModelIndex(), 1, QModelIndex(), 3))
        self.assertEqual(e.batch.blocks, (a, b, c))
        e.rows.setCurrentRow(1)
        e.overrides.click()
        e.rows.item(1).setCheckState(Qt.CheckState.Unchecked)
        self.assertFalse(self.page.start_selected.isEnabled())
        self.assertEqual(e.current, replace(b, enabled=False, use_overrides=False))
        self.assertFalse(self.batches.exists())
        e.save()
        self.assertEqual(store.selected_batch(self.batches), e.batch.id)
        self.assertEqual(store.selected_block(self.batches), b.id)
        self.assertEqual(selected_plan(self.plans), "Daily")
        reopened = self.create_tab()
        self.assertEqual(reopened.plan, self.plan)
        reopened.mode.set_current("batch")
        self.assertEqual(reopened.batch_editor.current, e.current)
        self.assertEqual(reopened.batch_editor.name.text(), "Night")
        reopened.batch_editor.rows.setCurrentRow(0)
        self.assertEqual(store.selected_block(self.batches), a.id)
        e.remove.click()
        e.save()
        self.assertEqual(store.load_batch(e.batch.id, self.batches).blocks, (a, c))
        with patch.object(e, "_ask", return_value=True):
            e.delete()
        self.assertEqual(list(store.saved_batches(self.batches)), [])
        self.assertEqual(load_plan("Daily", self.plans), self.plan)
        self.assertEqual(set(e.accounts), {self.first, self.second})
        self.controller.handler.post.assert_not_called()

    def test_batch_and_shared_edits_keep_the_opened_revision(self):
        e = self.editor
        self.make_blocks()
        e.save()
        self.page.copy.click()
        self.page.mode.set_current("single")
        self.assertEqual(self.page.plan, self.plan)
        self.page.mode.set_current("batch")
        self.assertEqual(len(self.page.plan.members), 2)
        with patch.object(e, "_ask", return_value=False) as ask:
            e.save()
        self.assertEqual(len(ask.call_args.kwargs["lines"]), 3)
        self.assertEqual(load_plan("Daily", self.plans), self.plan)
        remote = replace(self.plan, threshold=900)
        save_plan("Daily", remote, self.plans, overwrite=True)
        with patch.object(e, "_ask", return_value=True):
            self.page.shared.click()
        self.assertIn("重新读取", self.page.message.text())
        self.assertEqual(load_plan("Daily", self.plans), remote)
        self.assertEqual(len(self.page.plan.members), 2)
        competing = replace(e.batch, name="Remote")
        self.assertTrue(
            store.save_batch(
                competing, expected_revision=store.batch_revision(e.batch), path=self.batches, plans_path=self.plans
            )
        )
        with self.assertRaisesRegex(ValueError, "重新读取"):
            e.save()
        self.assertEqual(store.load_batch(competing.id, self.batches), competing)

    def test_independent_fork_rekeys_group_and_protects_single_account_overwrite(self):
        e = self.editor
        first = self.member
        second = replace(first.copy_row(), depends_on=(first.id,))
        group = Member("group", "Group", children=(first, second), schedule=Schedule(wake=True, wake_since=50))
        original = replace(self.plan, repeat=True, members=(group,))
        save_plan("Daily", original, self.plans, overwrite=True)
        a, b, c = self.make_blocks()
        self.page.plan = replace(original, threshold=310)

        def choose(*args, widget, **kwargs):
            widget.setText("Private")
            return True

        with patch.object(e, "_ask", side_effect=choose):
            self.page.fork.click()
        copied = load_plan("Private", self.plans)
        self.assertEqual(copied.threshold, 310)
        self.assertNotIn("account", json.loads(self.plans.read_text(encoding="utf-8"))["Private"])
        self.assertEqual(load_plan("Daily", self.plans), original)
        self.assertNotEqual(original.id, copied.id)
        self.assertEqual(e.batch.blocks, (a, b, replace(c, plan_id=copied.id)))
        self.assertEqual(e.drafts[original.id].plan, original)
        self.assert_copied_group(group, copied.members[0])
        e.save()
        self.page.mode.set_current("single")
        self.page.set_plan(Plan((self.member,), production=False))
        with (
            patch("src.gui.super_queue_tab.choose_plan_name", return_value="Daily"),
            self.assertRaisesRegex(ValueError, "已被引用"),
        ):
            self.page._save()
        self.assertEqual(load_plan("Daily", self.plans), original)

    def _daily(self):
        daily = DailyTask(self.executor, self.app)
        home = HomeDailyTask(self.executor, self.app)
        hatch = HomeHatchTask(self.executor, self.app)
        for task in (daily, home, hatch):
            self.executor.onetime_tasks.append(task)
            task.config = dict(task.default_config)
        home.config.update({"自动孵化": True, "自动添加种子": False, "自动买种子": False})
        return Member("task", f"{DailyTask.__module__}.DailyTask")

    def test_preview_compiles_daily_for_each_account_and_labels_sources_without_writes(self):
        e = self.editor
        daily = self._daily()
        accounts.set_account_task_overrides(self.second, "HomeDailyTask", {"自动孵化": False})
        accounts.set_account_task_overrides(self.second, "Sample", {"count": 9})
        plan = replace(self.plan, members=(daily, self.plan.members[0], self.member.copy_row()))
        save_plan("Daily", plan, self.plans, overwrite=True)
        self.make_blocks()
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with patch.object(e, "_ask", return_value=True) as ask:
            e.preview()
        text = "\n".join(ask.call_args.kwargs["lines"])
        self.assertNotIn("账号列表", text)
        self.assertIn("#2 · second · Daily", text)
        first, second, third = text.split("#")[1:]
        self.assertIn("自动孵化 ·", first)
        self.assertNotIn("自动孵化 ·", second)
        self.assertIn("自动孵化 ·", third)
        self.assertIn("count = 2  [任务设置]", first)
        self.assertIn("count = 9  [账号配置]", second)
        self.assertIn("count = 4  [成员参数]", second)
        e.rows.setCurrentRow(1)
        e.overrides.click()
        second = "\n".join(e._lines(e._preview().blocks)).split("#")[2]
        self.assertIn("未应用账号配置。", second)
        self.assertIn("自动孵化 ·", second)
        self.assertIn("count = 2  [任务设置]", second)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.assertEqual(self.child.config, {"count": 2})
        self.child.run.assert_not_called()
        self.controller.handler.post.assert_not_called()

    def test_missing_reference_cannot_retarget_a_same_named_replacement(self):
        e = self.editor
        self.make_blocks()
        e.save()
        save_plan("Daily", Plan((self.member,), production=False), self.plans, overwrite=True)
        old = e.batch
        e.load(old)
        self.assertIn("#1", self.page.message.text())
        self.assertIn("#3", self.page.message.text())
        self.assertFalse(self.page.add.isEnabled())
        self.assertEqual(e.plan.currentData(), self.plan.id)
        self.page.start.click()
        self.assertIn("#2", self.page.message.text())
        self.assertIsNone(self.host.pending_batch)
        self.controller.handler.post.assert_not_called()

    def test_new_single_plan_and_block_share_settings_without_an_account_field(self):
        self.make_blocks()
        self.assertEqual(self.editor.overrides.text(), "应用账号配置")
        self.assertTrue(self.editor.overrides.isChecked())

        def settings(dialog):
            labels = {label.text() for label in dialog.findChildren(QLabel)}
            self.assertNotIn("账号标识", labels)
            repeat = next(box for box in dialog.findChildren(QCheckBox) if box.text() == "循环运行")
            repeat.toggle()
            return True

        with patch.object(Dialog, "exec", settings):
            self.page._settings()
            self.assertTrue(self.page.plan.repeat)
            self.page.mode.set_current("single")
            self.assertEqual([b.text() for b in self.page.single_actions], ["新建", "读取方案", "保存方案"])
            self.page.single_actions[0].click()
            self.assertFalse(self.page.plan.members)
            self.page._settings()
            self.assertFalse(self.page.plan.repeat)
            self.assertNotIn("account", vars(self.page.plan))

    def test_daily_member_uses_only_task_options_in_both_editors(self):
        daily = self._daily()
        self.make_blocks()
        for mode in ("batch", "single"):
            self.page.mode.set_current(mode)
            dialog = MemberDialog(self.page, daily)
            self.addCleanup(dialog.deleteLater)
            defaults = json.loads(dialog.options.placeholderText())
            self.assertIn("每日收菜", defaults)
            self.assertTrue({"多账户模式", "账号列表", "多账户独立配置"}.isdisjoint(defaults))
            dialog.options.setPlainText('{"账号列表":"second"}')
            self.assertFalse(dialog.validate())
            dialog.options.setPlainText('{"每日收菜":true}')
            self.assertTrue(dialog.validate(), dialog.error.text())
            assert dialog.member is not None
            self.assertEqual(dialog.member.options, {"每日收菜": True})

    def test_registered_accounts_do_not_change_a_mixed_plan_or_start_a_batch(self):
        rows = (
            Member("route", "R"),
            self._daily(),
            Member("patrol", "P"),
            Member("group", "Group", children=(self.member.copy_row(),)),
            self.member,
        )
        plan = Plan(rows, repeat=True, production=False)
        with patch("src.gui.super_queue_tab._folders", return_value={"R": "R", "P": "P"}):
            self.page.mode.set_current("single")
            self.page.set_plan(plan)
            with patch("src.gui.super_queue_tab.choose_plan_name", return_value="Mixed"):
                self.page._save()
            self.page.start.click()
            self.assertEqual(self.host.pending_plan, plan)
            self.assertIsNone(self.host.pending_batch)
            self.page.stop.click()

            self.page.mode.set_current("batch")
            self.editor.add()
            self.editor.duplicate()
            self.editor.account.setCurrentIndex(self.editor.account.findData(self.second))
            preview = self.editor._preview()
            self.assertFalse(preview.issues)
            self.assertEqual([item.scope.account_id for item in preview.blocks], [self.first, self.second])
            self.assertEqual([item.plan for item in preview.blocks], [plan, plan])
            for item in preview.blocks:
                lines = list(self.editor._steps(item))
                roots = [line for line in lines if line.startswith("  • ")]
                self.assertEqual(len(roots), len(rows))
                self.assertIn("R", roots[0])
                self.assertIn("一键日常", roots[1])
                self.assertIn("P", roots[2])
                self.assertIn("Group", roots[3])
                self.assertIn("sample", roots[4])
        self.child.run.assert_not_called()

    def test_shared_save_refreshes_the_single_plan_before_launch(self):
        self.make_blocks()
        self.page.copy.click()
        with patch.object(self.editor, "_ask", return_value=True):
            self.page.shared.click()
        saved = load_plan("Daily", self.plans)
        self.assertEqual(len(saved.members), 2)
        self.page.mode.set_current("single")
        self.assertEqual(self.page.plan, saved)
        self.assertFalse(self.page.draft.changed)
        self.page.start.click()
        self.assertEqual(self.host.pending_plan, saved)
        self.assertIsNone(self.host.pending_batch)
        self.page.stop.click()
        self.child.run.assert_not_called()

    def test_batch_save_keeps_unsaved_edits_in_single_plan(self):
        self.make_blocks()
        self.page.mode.set_current("single")
        edited = replace(self.page.plan, threshold=451)
        self.page.plan = edited
        self.page.mode.set_current("batch")
        self.page.copy.click()
        with patch.object(self.editor, "_ask", return_value=True):
            self.editor.save()
        self.assertEqual(len(load_plan("Daily", self.plans).members), 2)
        self.page.mode.set_current("single")
        self.assertEqual(self.page.plan, edited)
        self.assertEqual(self.page.draft.original, self.plan)
        self.assertTrue(self.page.draft.changed)

    def test_returning_from_account_registration_refreshes_choices_without_losing_edits(self):
        e = self.editor
        _, selected, _ = self.make_blocks()
        e.rows.setCurrentRow(1)
        e.overrides.click()
        e.name.setText("Unsaved")
        self.page.copy.click()
        draft = self.page.plan
        self.page.hide()
        accounts.sync_account_list_text("first\nsecond\nthird")
        third = accounts.resolve_account_id("third")
        self.page.show()
        self.assertEqual(e.current, replace(selected, use_overrides=False))
        self.assertEqual(e.name.text(), "Unsaved")
        self.assertEqual(self.page.plan, draft)
        self.assertTrue(self.page.draft.changed)
        self.assertEqual(e.account.currentData(), self.second)
        self.assertGreaterEqual(e.account.findData(third), 0)
        e.account.setCurrentIndex(e.account.findData(third))
        self.assertEqual(e.current.account_id, third)
        self.assertEqual(self.page.plan, draft)
        self.assertEqual(load_plan("Daily", self.plans), self.plan)

    def test_timing_follows_selected_block_or_current_session_without_changing_the_plan(self):
        member = replace(self.member, cooldown=30)
        plan = replace(self.plan, members=(member,))
        save_plan("Daily", plan, self.plans, overwrite=True)
        self.page.set_plan(plan, "Daily")
        TimingStore(plan, account_id=self.second).save({member.id: History(start=100, end=101)})
        bind_session(self.executor, self.second)
        self.make_blocks()
        self.assertEqual(self.page.table.item(0, 5).text(), "—")
        self.editor.rows.setCurrentRow(1)
        status = self.page.table.item(0, 5).text()
        self.assertIn("上次开始", status)
        self.editor.rows.setCurrentRow(0)
        self.page.mode.set_current("single")
        self.assertEqual(self.page.table.item(0, 5).text(), status)
        self.assertEqual(self.page.plan, plan)
        self.assertFalse(self.page.draft.changed)

    def test_all_selected_and_trial_share_one_request_and_cancel_pending(self):
        e = self.editor
        a, b, c = self.make_blocks()
        e.rows.setCurrentRow(1)
        for button, blocks, trial in (
            (self.page.start, [a, b, c], False),
            (self.page.start_selected, [b], False),
            (self.page.trial, [a, b, c], True),
        ):
            with self.subTest(button=button.text()), patch.object(e, "_ask", return_value=True) as ask:
                button.click()
                self.assertTrue(self.controller.is_task_pending(self.host), self.page.message.text())
                self.assertEqual([row.block for row in self.host.pending_batch.blocks], blocks)
                self.assertEqual(self.host.trial, trial)
                if trial:
                    self.assertIn("真实登录", ask.call_args.args[1])
                pending = self.host.queue_request_id
                self.page.start.click()
                self.assertEqual(self.host.queue_request_id, pending)
                self.page.stop.click()
                self.assertIsNone(self.host.pending_batch)
                self.assertFalse(self.controller.is_task_pending(self.host))
        self.assertFalse(self.batches.exists())
        self.assertFalse(self.timing.exists())
        self.child.run.assert_not_called()

    def test_confirmation_rechecks_external_changes_before_launch(self):
        e = self.editor
        self.make_blocks()
        with patch.object(e, "_ask", return_value=False):
            self.page.start.click()
        self.assertIsNone(self.host.pending_batch)

        def change(*args, **kwargs):
            accounts.set_account_task_overrides(self.second, "Sample", {"count": 8})
            return True

        with patch.object(e, "_ask", side_effect=change):
            self.page.start.click()
        self.assertIn("重新核对", self.page.message.text())
        self.assertIsNone(self.host.pending_batch)
        self.controller.handler.post.assert_not_called()

    def test_external_reorder_during_confirmation_stops_the_launch(self):
        self.make_blocks()
        self.editor.save()
        saved = self.editor.batch
        changed = replace(saved, blocks=tuple(reversed(saved.blocks)))

        def reorder(*args, **kwargs):
            return store.save_batch(
                changed, expected_revision=store.batch_revision(saved), path=self.batches, plans_path=self.plans
            )

        with patch.object(self.editor, "_ask", side_effect=reorder):
            self.page.start.click()
        self.assertEqual(store.load_batch(saved.id, self.batches), changed)
        self.assertIn("重新读取", self.page.message.text())
        self.assertIsNone(self.host.pending_batch)
        self.controller.handler.post.assert_not_called()

    def test_single_status_shows_the_session_label_instead_of_the_internal_id(self):
        self.page.mode.set_current("single")
        self.host.running = True
        for uid, label in (("", "本机会话"), (self.second, "second")):
            with self.subTest(uid=uid):
                bind_session(self.host, uid)
                self.host._load(self.plan)
                self.page._tick()
                self.assertIn(label, self.page.status.text())
                self.assertNotIn(self.second, self.page.status.text())

    def test_progress_tracks_live_block_while_viewing_another_account(self):
        _, b, c = self.make_blocks()
        self.host.running = True
        self.host.snapshot = State(self.plan)
        prepared = store.prepare_batch(self.editor._candidate(), plans_path=self.plans)
        self.host.batch_progress = batch_progress(prepared, index=2, phase="login")
        self.assertEqual(self.host.batch_progress.block_id, b.id)
        self.page._tick()
        self.assertEqual(self.editor.current, c)
        self.assertIn("#2/3 · second · Daily · 正在登录", self.page.status.text())
        self.assertFalse(self.page.skip.isEnabled())
        self.host.batch_progress = replace(self.host.batch_progress, phase="running")
        self.host.wait_message = "Waiting"
        self.page._tick()
        self.assertIn("Waiting", self.page.status.text())
        with patch.object(self.host, "pause") as pause:
            self.page.pause.click()
            pause.assert_called_once()
        self.host.running = False
        self.host.batch_progress = replace(self.host.batch_progress, phase="completed")
        self.page._tick()
        self.assertIn("已完成", self.page.status.text())
        self.assertNotIn("已停止", self.page.status.text())

    def test_result_keeps_the_executed_order_and_marks_unstarted_blocks(self):
        a, b, c = self.make_blocks()
        prepared = store.prepare_batch(self.editor._candidate(), plans_path=self.plans)
        self.host.batch_progress = batch_progress(prepared, index=2, phase="failed")
        self.host.batch_result = BatchResult(
            "failed",
            (
                BlockResult(a.id, a.account_id, a.plan_id, "partial"),
                BlockResult(b.id, b.account_id, b.plan_id, "failed", phase="login"),
                BlockResult(c.id, c.account_id, c.plan_id),
            ),
        )
        self.editor.move_block(-1)
        self.editor.accounts.clear()
        self.page._tick()
        with patch.object(self.editor, "_ask", return_value=True) as ask:
            self.page.results.click()
        lines = ask.call_args.kwargs["lines"]
        self.assertEqual(lines[0], "#1 · first · Daily · 部分失败")
        self.assertEqual(lines[1], "#2 · second · Daily · 失败 · 正在登录")
        self.assertEqual(lines[2], "#3 · first · Daily · 未执行")

    def assert_copied_group(self, source, copied):
        self.assertNotEqual(copied.id, source.id)
        self.assertNotEqual(copied.children[0].id, source.children[0].id)
        self.assertEqual(copied.children[1].depends_on, (copied.children[0].id,))
        self.assertFalse(copied.schedule.wake)
        self.assertEqual(copied.schedule.wake_since, 0)

    def test_cross_block_copy_copies_only_explicit_options_and_resets_wake(self):
        e = self.editor
        other = Plan((self.member,), production=False)
        save_plan("Other", other, self.plans)
        first = replace(self.member, options={})
        second = replace(self.member.copy_row(), depends_on=(first.id,))
        group = Member("group", "Group", children=(first, second), schedule=Schedule(wake=True, wake_since=50))
        original = replace(self.plan, repeat=True, members=(group,))
        save_plan("Daily", original, self.plans, overwrite=True)
        accounts.set_account_task_overrides(self.first, "Sample", {"count": 8})
        accounts.set_account_task_overrides(self.second, "Sample", {"count": 9})
        _, b, _ = self.make_blocks()
        e.rows.setCurrentRow(1)
        e.plan.setCurrentIndex(e.plan.findData(other.id))
        e.rows.setCurrentRow(0)
        self.page.tabs.set_current("timed")
        with patch.object(e, "_ask", return_value=True):
            self.page.copy_between.click()
        self.assertEqual(e.current.id, b.id)
        copied = self.page.plan.members[-1]
        self.assert_copied_group(group, copied)
        self.assertEqual(copied.children[0].options, {})
        self.assertEqual(copied.children[1].options, {"count": 4})
        self.assertEqual(load_plan("Other", self.plans), other)
        with patch.object(e, "_ask", return_value=True):
            e.save()
        self.assertEqual(load_plan("Other", self.plans).members[-1], copied)
        self.assertEqual(load_plan("Daily", self.plans), original)
