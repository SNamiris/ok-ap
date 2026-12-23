"""Run queue plans with one registered offline task and isolated account data."""

import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from ok import TaskDisabledException

from src.account import store as accounts
from src.core.base_game_task import BaseGameTask
from src.home.account_ledger import ledger_for
from src.super_queue.control import prepare_start
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.shiny import shiny_guard
from src.super_queue.store import TimingStore
from src.tasks.onetime.home_inventory_task import HomeInventoryTask, HomeProductionTask
from src.tasks.onetime.super_queue_task import SuperQueueTask
from src.tasks.queue_members import ReviewRequired, registered


class Sample(BaseGameTask):
    def __init__(self, executor, app):
        super().__init__(executor, app)
        self.name = "sample"
        self.config = {"count": 2}
        self.default_config = {"count": 1}
        self.ensure_main = Mock()
        self.run = Mock()


class QueueFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.timing = self.root / "timing.json"
        self.enterContext(patch("src.super_queue.store.QUEUE_TIMING_FILE", self.timing))
        self.enterContext(patch.object(shiny_guard, "path", self.root / "holds.json"))
        self.enterContext(patch.object(shiny_guard, "_data", None))
        self.enterContext(patch.object(accounts, "_STORE_PATH", str(self.root / "accounts.json")))
        self.enterContext(patch.object(accounts, "_CACHE_MTIME", accounts._UNSET))
        self.enterContext(patch.object(accounts, "_CACHE_DATA", accounts._new_store()))
        self.enterContext(patch("src.home.account_ledger.HOME_LEDGER_DIR", self.root / "home"))
        self.home = ledger_for("")
        self.assertTrue(self.home.path.is_relative_to(self.root), "A queue test must use its own home ledger")
        self.executor = Mock(current_task=None, current_job=None, exclusive_owner=None, paused=False, pause_start=None)
        self.executor.device_manager.config = {"preferred": "pc"}
        self.executor.trigger_tasks = []
        self.app = SimpleNamespace(tr=str)
        self.host: Any = SuperQueueTask(self.executor, self.app)
        self.host.sleep = Mock()
        self.host.ensure_main = Mock()
        self.child: Any = Sample(self.executor, self.app)
        self.production = HomeProductionTask(self.executor, self.app)
        self.executor.onetime_tasks = [self.host, self.child, self.production]
        self.executor.get_task_by_class.side_effect = {type(t): t for t in self.executor.onetime_tasks}.__getitem__
        self.member = Member("task", next(iter(registered(self.executor))), options={"count": 4})


class HostCase(QueueFixture):
    def test_pending_payment_wins_over_skip_and_normal_or_failed_return(self):
        self.child.queue_replay_safe = True
        plan = Plan((self.member, self.member.copy_row()), repeat=False, production=False)

        def interrupted():
            self.child.queue_context.pending_review = "payment not confirmed"
            skips.append(self.host.request_skip(self.host.current_action_token()))
            if fail:
                raise TimeoutError()

        self.child.run.side_effect = interrupted
        for fail in (False, True):
            with self.subTest(fail=fail):
                skips = []
                self.child.run.reset_mock()
                prepare_start(self.host, plan)
                with self.assertRaisesRegex(ReviewRequired, "payment not confirmed"):
                    self.host.run()
                self.assertEqual(skips, [True])
                self.child.run.assert_called_once()
                self.assertFalse(self.host.snapshot.runs)

    def test_group_retries_only_safe_steps_and_pauses_after_independent_work(self):
        first = Member("task", self.member.target, options={"count": 1}, retries=1, retry_interval=0)
        dependent = Member("task", self.member.target, options={"count": 2}, depends_on=(first.id,))
        last = Member("task", self.member.target, options={"count": 3})
        group = Member("group", "routine", children=(first, dependent, last), pause_on_failure=True)
        plan = Plan((group, self.member), repeat=False, production=False)

        for safe, failures, expected in (
            (True, 1, [1, 1, 2, 3, 4]),
            (True, 2, [1, 1, 3, "pause", 4]),
            (False, 1, [1, 3, "pause", 4]),
        ):
            with self.subTest(safe=safe, failures=failures):
                seen = []

                def work():
                    step = self.child.config["count"]
                    seen.append(step)
                    return step != 1 or seen.count(1) > failures

                self.child.queue_replay_safe = safe
                self.child.run.side_effect = work
                self.host.pause = Mock(side_effect=lambda: seen.append("pause"))
                prepare_start(self.host, plan)
                result = self.host.run()
                self.assertEqual(seen, expected)
                self.assertEqual(result.status, "partial" if "pause" in expected else "completed")
                self.assertFalse(self.host.snapshot.runs)

    def test_stopped_member_restores_configuration_and_relaunch_starts_at_the_first_row(self):
        other = Member("task", self.member.target, options={"count": 7})
        plan = Plan((self.member, other), repeat=False, production=False)
        original = self.child.config
        seen = []

        def work():
            seen.append(self.child.config["count"])
            if len(seen) == 2:
                raise TaskDisabledException()

        self.child.run.side_effect = work
        prepare_start(self.host, plan)
        with self.assertRaises(TaskDisabledException):
            self.host.run()
        self.assertEqual(self.host.snapshot.history[other.id].result, "stopped")
        self.assertFalse(self.host.snapshot.runs)
        self.assertIs(self.child.config, original)
        self.assertEqual(original, {"count": 2})
        self.assertNotIn("queue_context", vars(self.child))
        prepare_start(self.host, plan)
        self.assertEqual(self.host.run().status, "completed")
        self.assertEqual(seen, [4, 7, 4, 7])
        self.assertFalse(self.timing.exists())

    def queue_page(self):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtWidgets import QApplication

        from src.gui.super_queue_tab import SuperQueueTab

        app = QApplication.instance() or QApplication(["queue", "-platform", "offscreen"])
        self.enterContext(
            patch(
                "src.gui.super_queue_tab.start_pending",
                side_effect=lambda task: task is self.host and task.pending_plan is not None,
            )
        )
        start = self.enterContext(patch("src.gui.super_queue_tab.start_task"))
        page = SuperQueueTab(
            self.root / "plans.json", batches=self.root / "batches.json", accounts=self.root / "accounts.json"
        )

        def close():
            page.close()
            page.deleteLater()
            app.sendPostedEvents(page, QEvent.Type.DeferredDelete)

        self.addCleanup(close)
        page.executor = self.executor
        page.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        page.show()
        return page, start

    def test_old_inventory_rows_remain_editable_but_are_not_new_task_choices(self):
        from src.gui.super_queue_tab import MemberDialog
        from src.remote.control import RemoteControl

        inventory = HomeInventoryTask(self.executor, self.app)
        self.executor.onetime_tasks.append(inventory)
        target = f"{HomeInventoryTask.__module__}.HomeInventoryTask"
        page, _ = self.queue_page()
        self.assertNotIn(target, page.choices("task"))
        remote = RemoteControl(SimpleNamespace(executor=self.executor), accounts_path=self.root / "accounts.json")
        self.assertNotIn(inventory.name, [item["name"] for item in remote.tasks()])
        old = Member("task", target, options={"仅检查补货规则": True})
        self.assertEqual(page._name(old), inventory.name)
        dialog = MemberDialog(page, old)
        self.assertEqual(dialog.target.currentData(), target)
        self.assertTrue(dialog.validate())
        assert dialog.member is not None
        self.assertEqual(dialog.member.options, old.options)

    def test_order_labels_show_grades_but_saved_targets_are_still_string_ids(self):
        from src.data.home_orders import FOOD_PRIORITIES
        from src.gui.super_queue_tab import MemberDialog
        from src.super_queue.store import load_plan, save_plan

        page, _ = self.queue_page()
        choices = page.choices("order")
        self.assertEqual(choices["1400601"], "普通派派粉  1★")
        self.assertEqual(choices["1400605"], "臻品派派粉  5★")
        self.assertEqual(choices["350000"], "软木板")
        priority = str(next(iter(FOOD_PRIORITIES)))
        self.assertNotIn("★", choices[priority])
        targets = ["1400601", "1400605", priority]
        rows = []
        for key in targets:
            dialog = MemberDialog(page, Member("order", key, options={"quantity": 3}))
            self.assertEqual(dialog.target.currentText(), choices[key])
            self.assertEqual(dialog.target.currentData(), key)
            self.assertTrue(dialog.validate())
            assert dialog.member is not None
            rows.append(dialog.member)
        save_plan("orders", Plan(tuple(rows)), page.plans)
        loaded = load_plan("orders", page.plans)
        self.assertEqual([row.target for row in loaded.members], targets)
        self.assertEqual([page._name(row) for row in loaded.members], [choices[key] for key in targets])

    def test_trial_runs_once_without_consuming_or_waiting_for_formal_cooldown(self):
        page, start = self.queue_page()
        self.assertFalse(page.in_batch or page.plan.members)
        self.assertFalse(any(self.root.iterdir()))

        def launch(draft, *, trial=False):
            page.set_plan(draft)
            start.reset_mock()
            (page.trial if trial else page.start).click()
            start.assert_called_once_with(self.host, page)
            self.assertEqual(self.host.pending_plan, draft)
            self.assertEqual(self.host.trial, trial)
            self.assertEqual(self.host.run().status, "completed")
            page.timer.timeout.emit()
            self.assertTrue(page.start.isEnabled() and page.trial.isEnabled())

        row = replace(self.member, cooldown=3)
        plan = Plan((row,), production=False, repeat=False)
        clock = self.enterContext(patch("src.tasks.onetime.super_queue_task.time"))
        clock.time.return_value = 100
        seen = []

        def advance(seconds):
            clock.time.return_value += seconds

        self.host.sleep.side_effect = advance
        self.host.loop = Mock(return_value=range(10))
        self.child.run.side_effect = lambda: seen.append(clock.time())
        launch(plan)
        before = self.timing.read_bytes()
        advance(1)
        timer = replace(row.copy_row(), schedule=Schedule())
        launch(Plan((row, timer), id=plan.id), trial=True)
        self.assertEqual(self.timing.read_bytes(), before)
        self.assertEqual(self.host.snapshot.plan.members, (row,))
        page.tabs.set_current("active")
        status = page.table.item(0, 5)
        assert status is not None
        self.assertEqual(status.text(), "已完成")
        launch(plan)
        self.assertEqual(seen, [100, 101, 103])
        self.assertEqual(TimingStore(plan).load()[row.id].end, 103)
        self.assertFalse((self.root / "accounts.json").exists())
