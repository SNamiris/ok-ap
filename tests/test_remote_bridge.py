import io
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from uuid import uuid4

import numpy as np
from ok.core import events
from ok.core.events import EventBus, EventSignal
from ok.ui.qt.events import QtEventDispatcher
from ok.util.handler import ExitEvent
from PIL import Image
from PySide6.QtWidgets import QApplication

from src.account.session import bind_session
from src.config import config
from src.remote.events import SHINY_MESSAGE, account_tag, jpeg, shiny_notice
from src.remote.local_bridge import LocalBridge
from src.super_queue.shiny import ShinyGuard


def manual(module, key):
    task: Any = type(key, (), {"__module__": module})()
    task.name = {"DailyTask": "一键日常", "RunRouteTask": "运行路线"}.get(key, key)
    task.config = {}
    task.visible = key != "LegacyIncubateShortcut"
    task.pause = Mock(side_effect=lambda: setattr(task, "paused", True))
    task.enabled = task.paused = task.running = False
    task.info = {}
    task.disable = Mock(side_effect=lambda: setattr(task, "enabled", False))
    task.unpause = Mock(side_effect=lambda: setattr(task, "paused", False))
    return task


class RemoteTests(unittest.TestCase):
    def setUp(self):
        root = self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("src.account.store._STORE_PATH", str(root / "accounts.json")))
        self.guard = ShinyGuard(root / "holds.json")
        self.tasks = [manual(*spec) for spec in config["onetime_tasks"]]
        self.route = next(t for t in self.tasks if type(t).__name__ == "RunRouteTask")
        self.trigger = Mock(enabled=True, running=True)
        self.executor = SimpleNamespace(
            onetime_tasks=self.tasks, trigger_tasks=[self.trigger], current_task=None, pause=Mock()
        )
        self.host = next(t for t in self.tasks if type(t).__name__ == "SuperQueueTask")
        for t in self.tasks:
            t.executor = self.executor
            t.tr = str
        self.executor.paused = False
        self.executor.exclusive_owner = self.executor.current_job = None
        self.host.pending_plan = self.host.preset_owner = None
        self.pending = set()
        self.controller = Mock()
        self.controller.is_task_pending.side_effect = self.pending.__contains__
        self.controller.start.side_effect = self.pending.add
        self.controller.cancel_task.side_effect = self.pending.discard
        app = SimpleNamespace(start_controller=self.controller, config=config)
        self.runtime = SimpleNamespace(executor=self.executor, app=app)
        self.bus: Any = EventBus()
        self.exit = ExitEvent()
        self.bridge = LocalBridge(
            self.runtime,
            self.bus,
            root,
            guard=self.guard,
            plans_path=root / "plans.json",
            batches_path=root / "batches.json",
            accounts_path=root / "accounts.json",
        ).start(self.exit)
        self.addCleanup(self.bridge.stop)

    def request(self, path, body=None, auth=True, *, versioned=True):
        if versioned:
            path = "/v2" + path
        if isinstance(body, dict):
            body = {"instance": self.bridge.instance, "request_id": uuid4().hex, **body}
        conn = HTTPConnection("127.0.0.1", self.bridge.server.server_port, timeout=7)
        try:
            headers = {} if auth is None else {"Authorization": f"Bearer {self.bridge.token}" if auth is True else auth}
            conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            raw = response.read()
            self.assertEqual(response.getheader("X-OK-AP-Instance"), self.bridge.instance)
            if response.getheader("Content-Type") == "image/jpeg":
                return response.status, raw
            payload = json.loads(raw)
            self.assertEqual((payload["protocol"], payload["instance"]), (2, self.bridge.instance))
            return response.status, payload
        finally:
            conn.close()

    def test_opt_in(self):
        from src import globals as hook

        with (
            patch.object(hook, "install_startup_patches"),
            patch.object(hook, "og", SimpleNamespace(app=None)),
            patch("src.remote.local_bridge.start_bridge") as start,
            patch.dict(os.environ, OK_AP_REMOTE_BRIDGE="0"),
        ):
            hook.Globals(self.exit)
            start.assert_not_called()
            os.environ["OK_AP_REMOTE_BRIDGE"] = "1"
            hook.Globals(self.exit)
            start.assert_called_once_with(hook.og, self.exit)

    def test_auth_and_cleanup(self):
        record = json.loads(self.bridge.path.read_text("utf-8"))
        self.assertEqual(record["protocol"], 2)
        self.assertEqual(record["url"], self.bridge.url)
        self.assertTrue(record["url"].startswith("http://127.0.0.1:"))
        self.assertEqual(record["pid"], os.getpid())
        self.assertGreater(record["process_start_time"], 0)
        self.assertEqual(record["project_directory"], str(self.bridge.path.parent.parent))
        for path in (
            "/health",
            "/tasks",
            "/status",
            "/events?since=0",
            "/events/1/image",
            "/batches",
            "/batches/start",
            "/tasks/start",
            "/queue/control",
            "/quit",
        ):
            for auth in (None, "Bearer wrong", record["token"]):
                body = {} if path in ("/tasks/start", "/batches/start", "/queue/control", "/quit") else None
                self.assertEqual(self.request(path, body, auth)[0], 401)
        self.assertTrue(self.request("/health")[1]["ready"])
        for method in ("HEAD", "OPTIONS", "DELETE"):
            connection = HTTPConnection("127.0.0.1", self.bridge.server.server_port, timeout=2)
            try:
                connection.request(method, "/health")
                with connection.getresponse() as response:
                    self.assertEqual(response.status, 401)
            finally:
                connection.close()
        self.assertEqual(self.request("/events?since=-1")[0], 400)
        self.assertEqual(self.request("/tasks/start", [1])[0], 400)
        self.exit.set()
        self.bridge.thread.join(1)
        self.assertFalse(self.bridge.thread.is_alive())
        self.assertFalse(self.bridge.path.exists())

    def test_quit_does_not_remove_successor_file(self):
        self.bridge.path.write_text('{"token":"successor"}', encoding="utf-8")
        self.assertEqual(self.request("/quit", {})[0], 200)
        self.assertTrue(self.bridge.path.exists())
        self.assertTrue(self.bridge.closed.is_set())

    def task_data(self, index=0):
        item = self.request("/tasks")[1]["tasks"][index]
        return {"task_id": item["id"], "revision": item["revision"]}

    def test_only_current_protocol_and_strict_command_payloads(self):
        for path in ("/tasks", "/status", "/health", "/events"):
            self.assertEqual(self.request(path, versioned=False)[0], 404)
        for path in ("/start", "/stop", "/quit"):
            self.assertEqual(self.request(path, {}, versioned=False)[0], 404)
        task = self.task_data()
        for extra, expected in (({"task": "daily"}, 400), ({"request_id": "bad"}, 400), ({"instance": "old"}, 409)):
            self.assertEqual(self.request("/tasks/start", {**task, **extra})[0], expected)
        self.assertEqual(self.request("/schedules?plan_id=invalid")[0], 400)
        self.assertEqual(self.request("/events?since=1&since=2")[0], 400)
        self.assertEqual(self.request("/queue/wake", {"token": "bad"})[0], 400)
        self.controller.start.assert_not_called()

    def test_catalog_starts_and_conflicts(self):
        self.tasks.append(manual("src.tasks.onetime.next", "FutureDailyTask"))
        items = self.request("/tasks")[1]["tasks"]
        self.assertEqual(len(items), 13)
        self.assertEqual(len({item["id"] for item in items}), 13)
        self.assertIn("HomeHatchTask", [i["name"] for i in items])
        for key in ("TestScreenshotTask", "SuperQueueTask", "HomeProductionTask", "LegacyIncubateShortcut"):
            self.assertNotIn(key, [i["name"] for i in items])
        for item in items:
            with self.subTest(task=item["name"]):
                self.assertNotIn("alias", item)
                data = {"task_id": item["id"], "revision": item["revision"]}
                code, reply = self.request("/tasks/start", data)
                self.assertEqual((code, reply["name"]), (200, item["name"]))
                self.assertEqual(self.request("/tasks/start", data)[0], 409)
                current = self.request("/status")[1]["current"]
                self.assertEqual((current["run_id"], current["state"]), (reply["run_id"], "pending"))
                self.assertEqual(self.request("/queue/control", {"op": "stop", "run_id": reply["run_id"]})[0], 200)
                self.assertFalse(self.pending)

    def test_route_configuration_not_exposed_and_rechecked(self):
        self.route.single_route_key = "editor"
        self.route.config = {
            "queue": ["A", "B"],
            "repeat": True,
            "difficulty": 3,
            "production": True,
            "备注": "private route",
        }
        before = self.route.config.copy()
        self.executor.current_task = self.trigger
        data = self.task_data(8)
        self.assertNotIn("private route", str(self.request("/tasks")))
        self.route.config["repeat"] = False
        self.assertEqual(self.request("/tasks/start", data)[0], 409)
        self.route.config.update(before)
        self.assertEqual(self.request("/tasks/start", data)[0], 200)
        self.controller.start.assert_called_once_with(self.route)
        self.assertIsNone(self.route.single_route_key)
        self.assertEqual(self.route.config, before)

    def test_remote_start_reports_denied_launch_and_exclusive_ownership(self):
        task = self.task_data()
        self.executor.exclusive_owner = "mcp:operation"
        self.assertEqual(self.request("/tasks/start", task)[0], 409)
        self.controller.start.assert_not_called()
        self.executor.exclusive_owner = None
        self.controller.start.side_effect = lambda task: False
        self.assertEqual(self.request("/tasks/start", task)[0], 409)
        self.assertIsNone(self.request("/status")[1]["current"])

    def test_receipt_replay_different_argument_and_retirement(self):
        request = {"request_id": uuid4().hex, **self.task_data()}
        code, response = self.request("/tasks/start", request)
        self.assertEqual(code, 200)
        self.assertEqual(self.request("/tasks/start", request), (code, response))
        self.assertEqual(self.request("/tasks/start", {**request, "revision": "old"})[0], 409)
        self.controller.start.assert_called_once()
        receipt = self.request("/requests/" + request["request_id"])[1]
        self.assertEqual(receipt["state"], "done")
        self.assertEqual(receipt["result"], response)
        with patch("src.remote.local_bridge._MAX_RECEIPTS", 1):
            self.assertEqual(self.request("/queue/control", {"op": "stop", "run_id": response["run_id"]})[0], 200)
            self.assertEqual(self.request("/tasks/start", request)[0], 409)
        self.controller.start.assert_called_once()

    def test_registered_names_are_hidden_in_the_catalog_status_and_control_receipts(self):
        account = "acc_00000000000a"
        registry = {account: {"username": "hidden-name"}, "acc_00000000000b": {"username": "other-player"}}
        (self.root / "accounts.json").write_text(json.dumps({"account_registry": registry}), encoding="utf-8")
        bind_session(self.executor, account)
        self.route.name = "路线 hidden-name other-player"
        self.route.info["步骤 hidden-name"] = "等待 other-player"
        rows = self.request("/tasks")[1]["tasks"]
        row = next(r for r in rows if r["name"].startswith("路线 "))
        start = self.request("/tasks/start", {"task_id": row["id"], "revision": row["revision"]})[1]
        current = self.request("/status")[1]["current"]
        self.assertEqual(current["account"], account_tag(account))
        self.assertIn("等待", str(current["info"]))
        stop = self.request("/queue/control", {"op": "stop", "run_id": current["run_id"]})[1]
        self.assertEqual(stop["state"], "stopped")
        for response in (row, start, current, stop):
            self.assertIn("[已隐藏]", response["name"])
            for private in ("hidden-name", "other-player", account):
                self.assertNotIn(private, str(response))

    def test_hold_requires_exact_confirmation_and_keeps_current_discovery(self):
        self.guard.protect("name-here", "stop", 100000)
        old = self.request("/holds")[1]["holds"][0]
        self.assertNotIn("name-here", str(old))
        self.assertEqual(self.request("/tasks/start", self.task_data())[0], 409)
        self.guard.protect("name-here", "stop", 101000)
        self.assertEqual(self.request("/holds/clear", {"hold_id": old["id"]})[0], 409)
        new = self.request("/holds")[1]["holds"][0]
        self.assertEqual(self.request("/holds/clear", {"hold_id": new["id"]})[1]["holds"], [])
        self.assertEqual(self.request("/events")[1]["events"][0]["kind"], "shiny_clear")
        self.assertIsNone(self.request("/status")[1]["last_stop"])

    def test_only_top_level_queue_is_visible_and_cancelled(self):
        host = self.host
        child = self.tasks[1]
        host.info = {"轮次": 3, "路线": "A"}
        host.queue_context = child.queue_context = SimpleNamespace(
            host=host, member=SimpleNamespace(target="HomeDailyTask", label="收菜")
        )
        for owner in (self.route, host):
            with self.subTest(owner=owner.name):
                host.preset_owner = self.route if owner is self.route else None
                self.executor.current_task = owner
                host.running = child.running = owner.running = True
                host.enabled = child.enabled = owner.enabled = True
                self.bus.task.emit(child)
                status = self.request("/status")[1]
                current = status["current"]
                self.assertEqual(current["name"], owner.name)
                self.assertEqual(current["info"]["当前成员"], "收菜")
                self.assertEqual(current["info"]["轮次"], "3")
                self.assertEqual(
                    self.request("/queue/control", {"op": "stop", "run_id": current["run_id"]})[1]["name"], owner.name
                )
                child.disable.assert_not_called()
                child.unpause.assert_not_called()
                owner.disable.assert_called_once_with()
                if owner is self.route:
                    host.disable.assert_not_called()
                owner.running = False

    def test_old_control_cannot_stop_next_run_or_skip_next_dispatch(self):
        host = self.host
        host.running = host.enabled = True
        host.execution_id = uuid4().hex
        host.current_action_token = Mock(return_value="A")
        host.request_skip = Mock(side_effect=lambda token: token == host.current_action_token())
        old = self.request("/status")[1]["current"]
        host.current_action_token.return_value = "B"
        self.assertEqual(
            self.request("/queue/control", {"op": "skip", "run_id": old["run_id"], "action_token": "A"})[0], 409
        )
        host.execution_id = uuid4().hex
        self.assertEqual(self.request("/queue/control", {"op": "stop", "run_id": old["run_id"]})[0], 409)
        host.disable.assert_not_called()

    def test_pause_resume_are_idempotent(self):
        owner = self.route
        owner.running = owner.enabled = True
        current = self.request("/status")[1]["current"]
        for op in ("pause", "pause", "resume", "resume"):
            status, response = self.request("/queue/control", {"op": op, "run_id": current["run_id"]})
            self.assertEqual(status, 200)
            self.assertEqual(response["state"], "paused" if op == "pause" else "running")
        owner.pause.assert_called_once()
        owner.unpause.assert_called_once()
        self.executor.pause.assert_not_called()

    def test_member_error_and_local_freeze_are_not_queue_stops(self):
        host = next(t for t in self.tasks if type(t).__name__ == "SuperQueueTask")
        host.running = True
        host.queue_context = SimpleNamespace(host=host, member=SimpleNamespace(target="shiny", label="闪光路线 A"))
        self.executor.current_task = host
        frame = np.zeros((120, 240, 3), np.uint8)
        self.bus.notification.emit("临时失败", "家园每日", True)
        self.bus.notification.emit("发现闪光，已冻结相关任务。", None, False, True, None, None, [frame])
        self.assertEqual(self.request("/events")[1]["events"], [])
        self.bus.notification.emit(SHINY_MESSAGE, None, False, True, None, None, [frame])
        (event,) = self.request("/events")[1]["events"]
        self.assertEqual((event["kind"], event["task"]), ("shiny", host.name))
        self.assertEqual(event["info"]["当前成员"], "闪光路线 A")
        self.assertTrue(event["has_image"])

    def test_late_shiny_notification_retains_the_preset_and_original_member(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        dispatcher = QtEventDispatcher()
        host = next(t for t in self.tasks if type(t).__name__ == "SuperQueueTask")
        host.preset_owner = self.route
        host.queue_context = SimpleNamespace(member=SimpleNamespace(target="shiny", label="路线 A"))
        host.info = {"轮次": 5, "路线": "A"}
        notice = shiny_notice(host, "Shiny found")
        frame = np.zeros((120, 240, 3), np.uint8)
        with patch.object(events, "_dispatcher", dispatcher.dispatch), ThreadPoolExecutor(1) as pool:
            pool.submit(self.bus.notification.emit, notice, None, False, True, None, None, [frame]).result(timeout=2)
            self.assertIsNone(self.bridge.events.latest())
            host.preset_owner = None
            host.queue_context = None
            host.info.clear()
            self.route.info = {"轮次": 1, "路线": "B"}
            app.processEvents()
        (event,) = self.request("/events")[1]["events"]
        self.assertEqual((event["kind"], event["task"], event["summary"]), ("shiny", self.route.name, notice))
        self.assertEqual(event["info"], {"轮次": "5", "路线": "A", "当前成员": "路线 A"})

    def test_status_and_stop_do_not_touch_triggers(self):
        owner = self.route
        owner.running = owner.enabled = True
        owner.info = {"轮次": 3, "路线": "A", "途径点": "2/6"}
        self.executor.current_task = owner
        current = self.request("/status")[1]["current"]
        self.assertEqual(current["info"]["轮次"], "3")
        self.assertEqual(self.request("/tasks/start", self.task_data())[0], 409)
        self.controller.start.assert_not_called()
        self.assertEqual(self.request("/queue/control", {"op": "stop", "run_id": current["run_id"]})[0], 200)
        owner.disable.assert_called_once()
        self.executor.pause.assert_not_called()
        self.assertTrue(self.trigger.enabled and self.trigger.running)
        self.assertEqual(self.trigger.mock_calls, [])

    def test_qt_dispatch_and_simultaneous_starts(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        dispatcher = QtEventDispatcher()
        signal = EventSignal("remote_control")
        signal.connect(lambda action: action())
        self.bridge.dispatch = signal.emit
        threads = []

        def start(task):
            threads.append(threading.get_ident())
            self.pending.add(task)

        self.controller.start.side_effect = start
        with patch.object(events, "_dispatcher", dispatcher.dispatch), ThreadPoolExecutor(2) as pool:
            calls = [pool.submit(self.request, "/tasks/start", self.task_data(index)) for index in (8, 0)]
            deadline = time.monotonic() + 6
            while not all(call.done() for call in calls) and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.005)
            self.assertEqual(sorted(call.result()[0] for call in calls), [200, 409])
        self.assertEqual(threads, [threading.get_ident()])

    def test_cancel_late_qt_action(self):
        queued = []
        data = {"request_id": uuid4().hex, **self.task_data()}
        self.bridge.dispatch = queued.append
        with patch("src.remote.local_bridge.Future.result", side_effect=TimeoutError()):
            self.assertEqual(self.request("/tasks/start", data)[0], 503)
        queued[0]()
        receipt = self.request("/requests/" + data["request_id"])[1]
        self.assertEqual((receipt["state"], receipt["status"]), ("failed", 503))
        self.controller.start.assert_not_called()

    def test_ready_only_after_framework_initializes_tasks(self):
        self.runtime.executor = None
        self.assertFalse(self.request("/health")[1]["ready"])
        self.assertEqual(self.request("/tasks")[0], 503)
        self.runtime.executor = self.executor
        self.assertTrue(self.request("/health")[1]["ready"])

    def test_notification_and_error_screenshot_order(self):
        self.bus.notification.emit("Stopped", "日常", False, False, None, None, None)
        self.bus.notification.emit("Stopped", "日常", True)
        self.bus.notification.emit("下一轮", None, False)
        self.bus.notification.emit(SHINY_MESSAGE, None, False)
        self.assertEqual(self.request("/events")[1]["events"], [])
        self.route.info = {"轮次": 4, "路线": "A"}
        frame = np.full((1080, 1920, 3), (0, 0, 255), np.uint8)
        self.bus.notification.emit(SHINY_MESSAGE, None, False, True, None, None, [frame])
        self.bus.notification.emit("异常", "一键日常", True, True, None, None, None)
        self.bus.screenshot.emit(frame, "error/error_RunRouteTask_ValueError", True, None)
        self.assertIsNone(self.bridge.events.image(2))
        self.bus.screenshot.emit(frame, "error/error_DailyTask_ValueError", True, None)
        alerts = self.request("/events?since=0")[1]["events"]
        self.assertEqual([x["kind"] for x in alerts], ["shiny", "error"])
        self.assertEqual(alerts[0]["info"]["轮次"], "4")
        self.assertEqual(self.request("/events?since=1")[1]["events"], alerts[1:])
        self.assertEqual(self.request("/status")[1]["last_stop"], alerts[-1])
        for index in (1, 2):
            image = Image.open(io.BytesIO(self.request(f"/events/{index}/image")[1]))
            self.assertGreater(np.asarray(image)[0, 0, 0], 240)
            self.assertEqual(image.size, (1920, 1080))
            if index == 2:
                self.assertLess(np.asarray(image)[1070, 180, 0], 10)
        self.assertEqual(frame[1070, 180, 2], 255)
        self.bus.notification.emit("无图故障", "任务", True)
        self.assertFalse(self.request("/events?since=2")[1]["events"][0]["has_image"])
        self.assertEqual(self.request("/events/3/image")[0], 404)

    def test_image_sizes(self):
        for size, expected in (
            ((3840, 2160), (1920, 1080)),
            ((1920, 1080), (1920, 1080)),
            ((1600, 1200), (1440, 1080)),
            ((640, 360), (640, 360)),
        ):
            frame = Image.new("RGB", size)
            data = jpeg(frame)
            self.assertLess(len(data), 9_000_000)
            self.assertEqual(frame.size, size)
            with Image.open(io.BytesIO(data)) as picture:
                self.assertEqual((picture.size, picture.format), (expected, "JPEG"))
