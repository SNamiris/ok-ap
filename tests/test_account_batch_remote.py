"""Loopback requests use only temporary stores and the desktop's fake start controller."""

import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from PIL import Image

from src.account.session import bind_session, session_account
from src.remote.events import account_tag, shiny_notice
from src.super_queue import wake
from src.super_queue.control import cancel_start
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import History
from src.super_queue.store import TimingStore, load_plan, plan_revision, save_plan
from src.tasks.account_batch_store import AccountBatch, AccountBlock, batch_revision, save_batch

A = "acc_00000000000a"
B = "acc_00000000000b"
NOW = datetime(2026, 12, 19, 4, 5, tzinfo=UTC).timestamp()


class BatchRemoteTests(unittest.TestCase):
    def setUp(self):
        from tests.test_remote_bridge import RemoteTests

        case = self.case = RemoteTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.request = case.request
        self.accounts = case.root / "accounts.json"
        self.batches = case.root / "batches.json"
        self.plans = case.root / "plans.json"
        self.paths = {"path": self.batches, "plans_path": self.plans, "accounts_path": self.accounts}
        self.registry = {A: {"username": "FirstLogin"}, B: {"username": "SecondUser"}}
        self.accounts.write_text(json.dumps({"account_registry": self.registry}), encoding="utf-8")
        self.host = case.host
        self.host.pending_batch = self.host.batch_progress = self.host.queue_request_id = None
        self.host.pending_block_id = ""
        for task in case.tasks:
            task.default_config = {}
        self.member = Member("task", "src.tasks.onetime.chiyo_task.ChiyoTask", label="FirstLogin")
        self.plan = Plan((self.member,), repeat=False, production=False)
        self.save_plan(self.plan)
        self.first = AccountBlock(A, self.plan.id)
        self.second = AccountBlock(B, self.plan.id, use_overrides=False)
        self.disabled = replace(self.second.copy_row(), enabled=False)
        self.batch = AccountBatch("晚间 FirstLogin", (self.first, self.disabled, self.second, self.first.copy_row()))
        self.assertTrue(save_batch(self.batch, expected_revision=None, **self.paths))

    def save_plan(self, plan):
        self.assertTrue(save_plan("日常 FirstLogin SecondUser", plan, self.plans, overwrite=True))

    def command(self, **extra):
        code, reply = self.request("/batches")
        self.assertEqual(code, 200, reply)
        (summary,) = reply["batches"]
        return {"batch_id": summary["id"], "revision": summary["revision"], **extra}

    def current(self):
        code, reply = self.request("/status")
        self.assertEqual(code, 200, reply)
        return reply["current"]

    def control(self, op, run, **extra):
        return self.request("/queue/control", {"op": op, "run_id": run, **extra})[0]

    def assert_private(self, *responses):
        output = json.dumps(responses, ensure_ascii=False)
        for text in (
            A,
            B,
            "FirstLogin",
            "SecondUser",
            "(ogin)",
            "(User)",
            "account_id",
            "options",
            "members",
            "secret",
        ):
            self.assertNotIn(text, output)

    def test_preview_is_read_only_and_only_lists_masked_references(self):
        before = {path: path.read_bytes() for path in self.paths.values()}
        (summary,) = self.request("/batches")[1]["batches"]
        detail = self.request("/batches/" + self.batch.id)[1]["batch"]
        self.assertEqual(summary, {k: v for k, v in detail.items() if k != "blocks"})
        self.assertEqual((summary["count"], summary["runnable"]), (3, True))
        rows = detail["blocks"]
        self.assertEqual([r["id"] for r in rows], [b.id for b in self.batch.blocks])
        self.assertEqual([r["account"] for r in rows], list(map(account_tag, (A, B, B, A))))
        self.assertEqual([r["runnable"] for r in rows], [True, False, True, True])
        self.assertIn("日常", rows[0]["plan_name"])
        self.assertFalse(rows[2]["use_overrides"])
        self.assert_private(detail)
        (plan,) = self.request("/plans")[1]["plans"]
        self.assert_private(plan)
        self.assertNotIn("account", plan)
        member = self.request("/plans/" + self.plan.id)[1]["plan"]["members"][0]
        self.assertEqual(member["name"], "[已隐藏]")
        self.assertEqual(before, {path: path.read_bytes() for path in self.paths.values()})
        self.case.controller.start.assert_not_called()

    def test_remote_cannot_send_task_tree_account_path_or_wake_permissions(self):
        body = self.command()
        for extra in (
            {"account_id": A},
            {"username": "FirstLogin"},
            {"plan_id": self.plan.id},
            {"path": "local"},
            {"members": []},
            {"wake": True},
            {"trial": True},
            {"batch_id": "name"},
            {"block_id": None},
            {"block_id": ""},
            {"revision": ""},
        ):
            with self.subTest(extra=extra):
                self.assertEqual(self.request("/batches/start", {**body, **extra})[0], 400)
        for block in (self.disabled.id, uuid4().hex):
            self.assertEqual(self.request("/batches/start", {**body, "block_id": block})[0], 409)
        self.assertEqual(self.request("/batches/start", {**body, "batch_id": uuid4().hex})[0], 404)
        self.assertEqual(self.request("/queue/start", body)[0], 400)
        self.assertEqual(self.request("/queue/wake", body)[0], 400)
        self.case.controller.start.assert_not_called()

    def test_batch_and_all_enabled_references_are_versioned(self):
        old = self.command(block_id=self.first.id)
        self.registry[B]["username"] = "Changed"
        self.accounts.write_text(json.dumps({"account_registry": self.registry}), encoding="utf-8")
        self.assertEqual(self.request("/batches/start", old)[0], 409)
        old = self.command()
        self.save_plan(replace(self.plan, threshold=234))
        self.assertEqual(self.request("/batches/start", old)[0], 409)
        old = self.command()
        changed = replace(self.batch, blocks=tuple(reversed(self.batch.blocks)))
        self.assertTrue(save_batch(changed, expected_revision=batch_revision(self.batch), **self.paths))
        self.assertEqual(self.request("/batches/start", old)[0], 409)
        self.case.controller.start.assert_not_called()

    def test_missing_reference_only_blocks_the_affected_selection(self):
        del self.registry[B]
        self.accounts.write_text(json.dumps({"account_registry": self.registry}), encoding="utf-8")
        detail = self.request("/batches/" + self.batch.id)[1]["batch"]
        self.assertFalse(detail["runnable"])
        self.assertFalse(detail["blocks"][2]["runnable"])
        self.assertTrue(detail["blocks"][0]["runnable"])
        self.assert_private(detail)
        self.assertEqual(self.request("/batches/start", self.command())[0], 409)
        self.assertEqual(self.request("/batches/start", self.command(block_id=self.second.id))[0], 409)
        self.assertEqual(self.request("/batches/start", self.command(block_id=self.first.id))[0], 200)
        self.case.controller.start.assert_called_once_with(self.host)

    def test_pending_selected_block_cancel_duplicate_and_late_receipts(self):
        request = self.command(block_id=self.second.id, request_id=uuid4().hex)
        code, accepted = self.request("/batches/start", request)
        self.assertEqual(code, 200, accepted)
        ticket = self.host.queue_request_id
        current = self.current()
        self.assertEqual((current["state"], current["phase"]), ("pending", "pending"))
        self.assertEqual((current["block_id"], current["block_count"]), (self.second.id, 1))
        self.assertEqual(current["account"], account_tag(B))
        self.assertEqual(current["run_id"], accepted["run_id"])
        self.assert_private(accepted, current)
        self.assertEqual(self.request("/batches/start", request), (code, accepted))
        self.assertEqual(self.request("/batches/start", {**request, "block_id": self.first.id})[0], 409)
        duplicate = self.request("/batches/start", self.command(block_id=self.second.id))[1]
        self.assertEqual((duplicate["run_id"], duplicate["state"]), (current["run_id"], "pending"))
        self.assertEqual(self.request("/batches/start", self.command())[0], 409)
        self.case.controller.start.assert_called_once_with(self.host)
        self.assertEqual(self.control("stop", current["run_id"]), 200)
        self.assertIsNone(self.host.pending_batch)
        self.assertIsNone(self.current())
        self.assertEqual(self.request("/batches/start", request), (code, accepted))
        self.case.controller.start.assert_called_once()
        self.assertEqual(self.request("/batches/start", self.command())[0], 200)
        self.assertFalse(cancel_start(self.host, ticket))
        self.assertEqual(self.control("stop", current["run_id"]), 409)
        self.assertEqual(self.current()["block_count"], 3)

    def start_running(self):
        from src.tasks.account_batch import batch_progress

        code, accepted = self.request("/batches/start", self.command())
        self.assertEqual(code, 200, accepted)
        prepared = self.host.pending_batch
        self.case.pending.remove(self.host)
        self.host.pending_batch = None
        self.host.running = self.host.enabled = True
        self.case.executor.current_task = self.host
        self.host.current_action_token = Mock(return_value="first")
        self.host.request_skip = Mock(side_effect=lambda token: token == self.host.current_action_token())

        def phase(index, name):
            self.host.batch_progress = batch_progress(prepared, index=index, phase=name)
            return self.current()

        return accepted["run_id"], phase

    def test_reused_plan_rotates_control_ids_and_handoff_has_no_skip(self):
        run, phase = self.start_running()
        login = phase(1, "login")
        self.assertEqual(run, login["run_id"])
        self.assertNotIn("skip", login["actions"])
        self.assertEqual(self.control("skip", run, action_token="first"), 409)
        self.host.request_skip.assert_not_called()
        self.host.info.update({"进度": "FirstLogin SecondUser 2/3", "登录名": "secret"})
        active = phase(1, "running")
        self.assertEqual((active["run_id"], active["action_token"]), (run, "first"))
        self.assertIn("2/3", active["info"]["进度"])
        self.assert_private(active)
        self.assertEqual(self.control("pause", run), 200)
        duplicate = self.request("/batches/start", self.command())[1]
        self.assertEqual((duplicate["state"], duplicate["run_id"]), ("paused", run))
        self.host.unpause.assert_not_called()
        self.assertEqual(self.control("resume", run), 200)
        self.host.current_action_token.return_value = "later"
        self.assertEqual(self.control("skip", run, action_token="first"), 409)
        self.assertEqual(self.control("skip", run, action_token="later"), 200)
        self.assertNotIn("skip", phase(1, "finishing")["actions"])
        second = phase(2, "login")
        self.assertEqual((second["block_index"], second["account"], second["info"]), (2, account_tag(B), {}))
        self.assertNotEqual(second["run_id"], run)
        self.assertEqual(self.control("stop", run), 409)
        self.assertEqual(self.control("pause", run), 409)
        third = phase(3, "running")
        self.assertEqual(third["account"], active["account"])
        self.assertNotIn(third["run_id"], (run, second["run_id"]))
        self.assertEqual(self.control("skip", run, action_token="later"), 409)
        self.assertEqual(self.control("stop", third["run_id"]), 200)
        self.host.disable.assert_called_once()

    def test_execution_change_or_mid_read_handoff_invalidates_old_controls(self):
        _, phase = self.start_running()
        self.host.execution_id = uuid4().hex
        first = phase(1, "running")
        self.host.execution_id = uuid4().hex
        self.assertEqual(self.control("stop", first["run_id"]), 409)
        current = self.host.batch_progress

        def switch():
            self.host.batch_progress = replace(current, block_id=self.second.id, block_index=2, account_id=B)
            return "new-dispatch"

        self.host.current_action_token.side_effect = switch
        stale = self.current()
        self.assertEqual((stale["action_token"], stale["info"]), ("", {}))
        self.assertNotIn("skip", stale["actions"])
        self.assertEqual(self.control("stop", stale["run_id"]), 409)
        self.host.disable.assert_not_called()

    def real_queue(self):
        from tests.test_super_queue_host import QueueFixture

        queue = QueueFixture()
        self.addCleanup(queue.doCleanups)
        queue.setUp()
        self.enterContext(patch("src.account.store._STORE_PATH", str(self.accounts)))
        self.case.runtime.executor = queue.executor
        queue.executor._job_queue = []
        return queue

    def test_real_host_dispatch_rejects_previous_block_controls_across_the_bridge(self):
        queue = self.real_queue()
        self.save_plan(replace(self.plan, members=(replace(queue.member, label="FirstLogin"),)))
        command = self.command()
        code, accepted = self.request("/batches/start", command)
        self.assertEqual(code, 200, accepted)
        self.case.pending.remove(queue.host)
        queue.host.running = True
        queue.executor.current_task = queue.host
        snapshots, logins, rejections = [], [], []

        def login(host, name):
            logins.append(self.current())
            return True

        def work():
            self.assertIn("轮次", queue.host.info)
            self.assertNotIn("上一块", queue.host.info)
            current = self.current()
            queue.host.info_set("上一块", "已运行")
            if snapshots:
                old = snapshots[0]
                rejections.append(self.control("stop", old["run_id"]))
                rejections.append(self.control("skip", current["run_id"], action_token=old["action_token"]))
            snapshots.append(current)

        queue.child.run.side_effect = work
        with patch("src.tasks.account_batch.login_account", side_effect=login):
            queue.host.run()
        self.assertEqual(queue.host.batch_result.status, "completed")
        self.assertEqual([row["account"] for row in snapshots], list(map(account_tag, (A, B, A))))
        self.assertEqual(snapshots[0]["run_id"], accepted["run_id"])
        self.assertTrue(all(row["phase"] == "login" and not row["action_token"] for row in logins))
        self.assertEqual([row["run_id"] for row in logins], [row["run_id"] for row in snapshots])
        self.assertTrue(all("skip" in row["actions"] and row["action_token"] for row in snapshots))
        self.assertEqual(len({row["run_id"] for row in snapshots}), 3)
        self.assertEqual(rejections, [409] * 4)
        self.assert_private(snapshots, logins)
        self.case.controller.start.assert_called_once_with(queue.host)

    def test_daily_and_plan_follow_the_session_at_dispatch_without_login(self):
        from src.tasks.onetime.daily_task import DailyTask
        from src.tasks.onetime.seed_shop_task import SeedShopTask

        queue = self.real_queue()
        daily = DailyTask(queue.executor, queue.app)
        daily.config = {**daily.default_config, "家园每日": False, "自动买种子": True, "生成汇总文件": False}
        seed = SeedShopTask(queue.executor, queue.app)
        seed.config = dict(seed.default_config)
        seed.ensure_main = Mock()
        observed = []
        seed.run = Mock(side_effect=lambda: observed.append(self.current()))
        queue.executor.onetime_tasks.extend((seed, daily))
        row = Member("task", "src.tasks.onetime.daily_task.DailyTask")
        plan = replace(self.plan, members=(row,))
        self.save_plan(plan)
        task = self.request("/tasks")[1]["tasks"][-1]
        with patch("src.tasks.account_batch.login_account") as login:
            for endpoint, owner, uid, body in (
                ("/tasks/start", daily, A, {"task_id": task["id"], "revision": task["revision"]}),
                ("/queue/start", queue.host, B, {"plan_id": plan.id, "revision": plan_revision(plan)}),
            ):
                code, reply = self.request(endpoint, body)
                self.assertEqual(code, 200, reply)
                self.case.pending.remove(owner)
                queue.executor.current_task = owner
                bind_session(queue.executor, uid)
                owner.run()
                self.assertEqual(session_account(queue.executor), uid)
                self.assertIsNone(queue.host.pending_batch)
                self.assertIsNone(queue.host.batch_progress)
                queue.executor.current_task = None
            login.assert_not_called()
        self.assertEqual([row["account"] for row in observed], [account_tag(A), account_tag(B)])
        self.assertTrue(all(row["info"]["轮次"] == "1" and "batch_id" not in row for row in observed))
        self.assert_private(observed)

    def test_delayed_shiny_keeps_its_block_and_login_errors_never_publish_a_frame(self):
        single = shiny_notice(self.host, "原单账号通知")
        _, phase = self.start_running()
        phase(1, "running")
        notice = shiny_notice(self.host, "FirstLogin SecondUser", account=A)
        events = self.case.bridge.events
        events.notification("earlier", error=True)
        phase(2, "login")
        frame = Image.new("RGB", (320, 180), "red")
        events.notification(single, frames=[frame])
        events.notification(notice, frames=[frame])
        events.notification("secret SecondUser", error=True, frames=[frame])
        events.screenshot(frame, "error/error_SuperQueueTask_ValueError")
        self.assertIsNone(events.image(1))
        original, first, second = events.since(1)
        self.assertNotIn("batch_id", original)
        self.assertEqual((first["block_id"], first["phase"]), (self.first.id, "running"))
        self.assertEqual((second["block_id"], second["phase"]), (self.second.id, "login"))
        self.assertFalse(second["has_image"])
        self.assertIsNone(events.image(second["seq"]))
        self.assert_private(first, second)

    def test_shared_plan_uses_block_identity_and_stopped_log_hides_other_block_names(self):
        _, phase = self.start_running()
        snapshot = SimpleNamespace(plan=self.plan, events=[(100, self.member.id, "done", "FirstLogin SecondUser")])
        self.host.snapshot = snapshot
        self.host._queue = SimpleNamespace(state=snapshot)
        self.host.environment = SimpleNamespace(scope=SimpleNamespace(account_id=A, username="FirstLogin"))
        self.host.plan_revision = plan_revision(self.plan)
        current = phase(1, "running")
        self.assertEqual(current["revision"], self.host.plan_revision)
        self.assertEqual(current["plan_id"], self.plan.id)
        self.assertEqual(current["account"], account_tag(A))
        self.host.environment = self.host._queue = None
        phase(1, "stopped")
        (event,) = self.request("/queue/log")[1]["events"]
        self.assertEqual(event["block_id"], self.first.id)
        self.assert_private(current, event)
        phase(2, "login")
        self.assertEqual(self.request("/queue/log")[1]["events"], [])

    def test_refused_and_protected_starts_do_not_leave_a_pending_batch(self):
        body = self.command()
        self.case.guard.protect(A, "stop", 100000)
        self.assertEqual(self.request("/batches/start", body)[0], 409)
        self.case.controller.start.assert_not_called()
        self.case.guard.clear(A)
        for failure, status in ((lambda task: False, 409), (RuntimeError("secret"), 500)):
            self.case.controller.start.side_effect = failure
            code, response = self.request("/batches/start", body)
            self.assertEqual(code, status)
            self.assert_private(response)
            self.assertIsNone(self.host.pending_batch)
            self.assertIsNone(self.host.queue_request_id)

    def test_single_task_plan_and_wake_cannot_select_an_account_or_block(self):
        wake_body = self.arm_wake(self.member)
        (plan,) = self.request("/plans")[1]["plans"]
        for endpoint, body in (
            ("/tasks/start", self.case.task_data()),
            ("/queue/start", {"plan_id": plan["id"], "revision": plan["revision"]}),
            ("/queue/wake", wake_body),
        ):
            for extra in ({"account_id": A}, {"batch_id": self.batch.id}, {"block_id": self.first.id}):
                with self.subTest(endpoint=endpoint, extra=extra):
                    self.assertEqual(self.request(endpoint, {**body, **extra})[0], 400)
        self.case.controller.start.assert_not_called()
        self.assertIsNone(self.host.pending_batch)
        self.assertIsNone(self.host.pending_plan)

    def arm_wake(self, *members):
        self.timing = self.case.root / "timing.json"
        self.enterContext(patch.object(wake, "QUEUE_TIMING_FILE", self.timing))
        self.enterContext(patch("src.remote.control.time", SimpleNamespace(time=lambda: NOW)))
        row = replace(members[0], schedule=Schedule(clock="04:05", wake=True))
        self.save_plan(replace(self.plan, members=(row, *members[1:]), offset=0, repeat=True))
        upcoming = wake.next_wakes(NOW, path=self.plans)
        (scheduled,) = [slot for slot in upcoming if slot["due"] == NOW]
        return {"token": scheduled["token"]}

    def test_shared_plan_wake_never_matches_or_starts_an_account_batch(self):
        body = self.arm_wake(self.member)
        self.assertEqual(self.request("/batches/start", self.command())[0], 200)
        self.assertEqual(self.request("/queue/wake", body)[0], 409)
        self.assertEqual(self.control("stop", self.current()["run_id"]), 200)
        self.assertEqual(self.request("/queue/wake", body)[0], 200)
        self.assertEqual(self.host.pending_wake_token, body["token"])
        self.assertIsNone(self.host.pending_batch)
        self.assertFalse(self.timing.exists())

    def test_daily_wake_uses_the_current_sessions_timing_without_starting_a_batch(self):
        daily = Member("task", "src.tasks.onetime.daily_task.DailyTask")
        body = self.arm_wake(daily, self.member)
        plan = load_plan("日常 FirstLogin SecondUser", self.plans)
        with patch("src.super_queue.store.QUEUE_TIMING_FILE", self.timing):
            TimingStore(plan, account_id=A).save({daily.id: History(last_slot=NOW, start=NOW)})
        original = self.timing.read_bytes()
        bind_session(self.case.executor, A)
        self.assertEqual(self.request("/queue/wake", body)[1]["state"], "expired")
        self.case.controller.start.assert_not_called()
        bind_session(self.case.executor, B)
        self.assertEqual(self.request("/queue/wake", body)[0], 200)
        self.assertEqual(self.current()["account"], account_tag(B))
        self.assertEqual(self.host.pending_wake_token, body["token"])
        self.assertIsNone(self.host.pending_batch)
        self.assertEqual(self.timing.read_bytes(), original)
