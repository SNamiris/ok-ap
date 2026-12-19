"""Exercise the loopback API against a queue host with temporary account and plan stores."""

import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from http.client import HTTPConnection
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from uuid import uuid4

from ok.core.events import EventBus

from src.account import store as accounts
from src.account.session import bind_session
from src.remote.events import account_tag
from src.remote.local_bridge import LocalBridge
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.store import TimingStore, save_plan
from src.tasks.account_batch_store import AccountBatch, AccountBlock, save_batch
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from tests.test_super_queue_host import QueueFixture


class RemoteTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.executor._job_queue = []
        self.pending = set()
        self.controller = Mock()
        self.controller.is_task_pending.side_effect = self.pending.__contains__
        self.controller.start.side_effect = self.pending.add
        runtime = SimpleNamespace(executor=self.executor, app=SimpleNamespace(start_controller=self.controller))
        self.plans = self.root / "plans.json"
        self.batches = self.root / "batches.json"
        self.accounts = self.root / "accounts.json"
        self.bridge = LocalBridge(
            runtime,
            EventBus(),
            self.root,
            plans_path=self.plans,
            batches_path=self.batches,
            accounts_path=self.accounts,
        ).start()
        self.addCleanup(self.bridge.stop)

    def request(self, path, body=None, *, auth=True):
        headers = {} if auth is None else {"Authorization": f"Bearer {self.bridge.token}" if auth is True else auth}
        if body is not None:
            body = json.dumps({"instance": self.bridge.instance, "request_id": uuid4().hex, **body})
        conn = HTTPConnection("127.0.0.1", self.bridge.server.server_port, timeout=7)
        try:
            conn.request("GET" if body is None else "POST", "/v2" + path, body, headers)
            response = conn.getresponse()
            payload = json.loads(response.read())
            self.assertEqual((payload["protocol"], payload["instance"]), (2, self.bridge.instance))
            return response.status, payload
        finally:
            conn.close()

    def dispatch(self):
        self.controller.start.assert_called_once_with(self.host)
        self.pending.remove(self.host)
        with patch.object(self.host, "running", True), patch.object(self.executor, "current_task", self.host):
            return self.host.run()

    def test_loopback_requires_authorization_for_reads_and_launches(self):
        record = json.loads(self.bridge.path.read_bytes())
        self.assertEqual(record["url"], f"http://127.0.0.1:{self.bridge.server.server_port}")
        for path, body in (("/status", None), ("/plans", None), ("/queue/start", {}), ("/batches/start", {})):
            for auth in (None, "Bearer wrong"):
                with self.subTest(path=path, auth=auth):
                    self.assertEqual(self.request(path, body, auth=auth)[0], 401)
        self.controller.start.assert_not_called()
        self.assertTrue(self.request("/health")[1]["ready"])
        self.bridge.stop()
        self.assertFalse(self.bridge.path.exists() or self.bridge.thread.is_alive())

    def test_daily_preview_lists_hatching_orders_and_shopping_separately(self):
        for cls in (DailyTask, HomeDailyTask, HomeHatchTask, HomeOrderTask, SeedShopTask):
            task = cls(self.executor, self.app)
            task.config = dict(task.default_config)
            self.executor.onetime_tasks.append(task)
        home = Member(
            "task",
            f"{HomeDailyTask.__module__}.HomeDailyTask",
            options={"自动添加种子": True},
        )
        daily = Member(
            "task",
            f"{DailyTask.__module__}.DailyTask",
            options={"家园每日": False, "自动孵化": True, "自动生产": True, "一键家园订单": True, "自动买种子": True},
        )
        plan = Plan((home, daily), production=False, repeat=False)
        self.assertTrue(save_plan("daily", plan, self.plans))
        original = self.plans.read_bytes()
        code, response = self.request("/plans/" + plan.id)
        self.assertEqual(code, 200)
        garden, routine = response["plan"]["members"]
        self.assertEqual([step["name"] for step in garden["children"]], ["家园收菜", "自动添加种子"])
        self.assertFalse(garden["risks"])
        self.assertEqual(
            [step["name"] for step in routine["children"]], ["自动孵化", "单轮制作", "一键家园订单", "自动买种子"]
        )
        self.assertIn("提交订单", routine["risks"])
        self.assertIn("购买种子", routine["risks"])
        self.assertEqual(self.plans.read_bytes(), original)
        self.controller.start.assert_not_called()

    def test_task_versions_follow_the_verified_account_and_daily_subtasks(self):
        accounts.sync_account_list_text("alpha\nbravo")
        a, b = accounts.registered_accounts()
        changes = {
            DailyTask: {"自动买种子": True},
            HomeDailyTask: {"自动添加种子": True},
            HomeHatchTask: {"孵化模式": "领取并补蛋"},
            HomeOrderTask: {"提交普通订单": True},
            CommissionDailyTask: {"使用游戏内自动战斗": True},
            ClaimDailyTask: {"删除已读邮件": False},
            SeedShopTask: {"金麦种子": True},
        }
        tasks = {}
        for cls in changes:
            task = tasks[cls] = cls(self.executor, self.app)
            task.config = dict(task.default_config)
            self.executor.onetime_tasks.append(task)

        def catalog():
            status, response = self.request("/tasks")
            self.assertEqual(status, 200)
            return {item["name"]: item for item in response["tasks"]}

        local = catalog()
        bind_session(self.executor, a)
        with patch("src.remote.control.read_account_snapshot", wraps=accounts.read_account_snapshot) as read:
            initial = catalog()
        read.assert_called_once_with(self.accounts)
        self.assertEqual(initial[self.child.name], local[self.child.name])
        for cls, values in changes.items():
            tasks[cls].config.update(values)
        accounts.set_account_task_overrides(b, "SeedShopTask", changes[SeedShopTask])
        self.assertEqual(catalog(), initial)

        before = initial
        for cls, values in changes.items():
            with self.subTest(task=cls.__name__):
                accounts.set_account_task_overrides(a, cls.__name__, values)
                after = catalog()
                changed = {name for name in before if before[name] != after[name]}
                self.assertEqual(changed, {tasks[cls].name, tasks[DailyTask].name})
                stale = before[tasks[DailyTask].name]
                command = {"task_id": stale["id"], "revision": stale["revision"]}
                self.assertEqual(self.request("/tasks/start", command)[0], 409)
                before = after
        self.controller.start.assert_not_called()
        accounts.sync_account_list_text("bravo")
        self.assertEqual(self.request("/tasks")[0], 409)
        self.assertEqual(self.request("/tasks/start", command)[0], 409)
        bind_session(self.executor, "")
        self.assertNotEqual(catalog()[tasks[SeedShopTask].name], local[tasks[SeedShopTask].name])

    def test_saved_plan_rejects_stale_revision_and_replays_only_the_receipt(self):
        plan = Plan((self.member,), production=False, repeat=False)
        self.assertTrue(save_plan("daily", plan, self.plans))
        (original,) = self.request("/plans")[1]["plans"]
        updated = replace(plan, members=(replace(self.member, options={"count": 9}),))
        self.assertTrue(save_plan("daily", updated, self.plans, overwrite=True))
        stale = {"plan_id": plan.id, "revision": original["revision"]}
        self.assertEqual(self.request("/queue/start", stale)[0], 409)
        self.controller.start.assert_not_called()

        preview = self.request("/plans/" + plan.id)[1]["plan"]
        self.assertNotIn("options", preview["members"][0])
        request = {"request_id": uuid4().hex, "plan_id": plan.id, "revision": preview["revision"]}
        code, accepted = self.request("/queue/start", request)
        self.assertEqual(code, 200, accepted)
        self.assertEqual(self.request("/status")[1]["current"]["run_id"], accepted["run_id"])
        seen = []
        self.child.run.side_effect = lambda: seen.append(self.child.config["count"])
        self.assertEqual(self.dispatch().status, "completed")
        self.assertEqual(seen, [9])
        self.assertEqual(self.request("/queue/start", request), (code, accepted))
        self.assertEqual(self.request("/queue/start", request | stale)[0], 409)
        receipt = self.request("/requests/" + request["request_id"])[1]
        self.assertEqual((receipt["state"], receipt["result"]), ("done", accepted))
        self.controller.start.assert_called_once()
        self.assertFalse(self.pending)

    def test_shared_batch_redacts_accounts_and_claims_a_timer_once_per_owner(self):
        accounts.sync_account_list_text("alpha\nbravo")
        a, b = accounts.registered_accounts()
        timer = Member("task", self.member.target, options={"count": 9}, schedule=Schedule(clock="08:00"))
        plan = Plan((timer, self.member), production=False, repeat=False, offset=0)
        self.assertTrue(save_plan("daily alpha", plan, self.plans))
        batch = AccountBatch("run bravo", tuple(AccountBlock(uid, plan.id) for uid in (a, b, a)))
        self.assertTrue(save_batch(batch, path=self.batches, plans_path=self.plans, accounts_path=self.accounts))
        preview = self.request("/batches/" + batch.id)[1]["batch"]
        self.assertEqual([row["account"] for row in preview["blocks"]], list(map(account_tag, (a, b, a))))
        for name in (a, b, "alpha", "bravo"):
            self.assertNotIn(name, str(preview))
        command = {"batch_id": batch.id, "revision": preview["revision"]}
        code, accepted = self.request("/batches/start", command)
        self.assertEqual(code, 200, accepted)

        seen = []
        self.child.run.side_effect = lambda: seen.append((self.child.current_account_id, self.child.config["count"]))
        slot = datetime(2026, 12, 15, 8, tzinfo=UTC).timestamp()
        with (
            patch("src.tasks.onetime.super_queue_task.time", wraps=time) as clock,
            patch("src.tasks.account_batch.login_account", return_value=True) as login,
        ):

            def advance(seconds):
                clock.time.return_value += seconds
                self.assertLess(clock.time.return_value - slot, 60, "A finite batch must not wait for tomorrow")

            clock.time.return_value = slot + 1
            self.host.sleep.side_effect = advance
            self.assertEqual(self.dispatch().status, "completed")
        self.assertEqual(login.call_args_list, [call(self.host, name) for name in ("alpha", "bravo", "alpha")])
        self.assertEqual(seen, [(a, 9), (a, 4), (b, 9), (b, 4), (a, 4)])
        for owner in (a, b):
            self.assertEqual(TimingStore(plan, account_id=owner).load()[timer.id].last_slot, slot)
