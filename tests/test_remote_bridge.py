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

import numpy as np
from ok.core import events
from ok.core.events import EventBus, EventSignal
from ok.ui.qt.events import QtEventDispatcher
from ok.util.handler import ExitEvent
from PIL import Image
from PySide6.QtWidgets import QApplication

from src.config import config
from src.remote.events import SHINY_MESSAGE, jpeg, shiny_notice
from src.remote.local_bridge import TASKS, LocalBridge


def manual(module, key):
    task: Any = type(key, (), {"__module__": module})()
    task.name = TASKS.get(key, ("", key))[1]
    task.enabled = task.paused = task.running = False
    task.info = {}
    task.disable = Mock(side_effect=lambda: setattr(task, "enabled", False))
    task.unpause = Mock(side_effect=lambda: setattr(task, "paused", False))
    return task


class RemoteTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.tasks = [manual(*spec) for spec in config["onetime_tasks"]]
        self.route = next(t for t in self.tasks if type(t).__name__ == "RunRouteTask")
        self.trigger = Mock(enabled=True, running=True)
        self.executor = SimpleNamespace(
            onetime_tasks=self.tasks, trigger_tasks=[self.trigger], current_task=None, pause=Mock()
        )
        self.pending = set()
        self.controller = Mock()
        self.controller.is_task_pending.side_effect = self.pending.__contains__
        self.controller.start.side_effect = self.pending.add
        self.controller.cancel_task.side_effect = self.pending.discard
        app = SimpleNamespace(start_controller=self.controller, config=config)
        self.runtime = SimpleNamespace(executor=self.executor, app=app)
        self.bus: Any = EventBus()
        self.exit = ExitEvent()
        self.bridge = LocalBridge(self.runtime, self.bus, root).start(self.exit)
        self.addCleanup(self.bridge.stop)

    def request(self, path, body=None, auth=True):
        conn = HTTPConnection("127.0.0.1", self.bridge.server.server_port, timeout=7)
        try:
            headers = {} if auth is None else {"Authorization": f"Bearer {self.bridge.token}" if auth is True else auth}
            conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, raw if response.getheader("Content-Type") == "image/jpeg" else json.loads(raw)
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
        self.assertEqual(record["url"], self.bridge.url)
        self.assertTrue(record["url"].startswith("http://127.0.0.1:"))
        self.assertEqual(record["pid"], os.getpid())
        self.assertGreater(record["process_start_time"], 0)
        self.assertEqual(record["project_directory"], str(self.bridge.path.parent.parent))
        for path in ("/health", "/tasks", "/status", "/events?since=0", "/events/1/image", "/start", "/stop", "/quit"):
            for auth in (None, "Bearer wrong", record["token"]):
                body = {} if path in ("/start", "/stop", "/quit") else None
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
        self.assertEqual(self.request("/start", [1])[0], 400)
        self.exit.set()
        self.bridge.thread.join(1)
        self.assertFalse(self.bridge.thread.is_alive())
        self.assertFalse(self.bridge.path.exists())

    def test_quit_does_not_remove_successor_file(self):
        self.bridge.path.write_text('{"token":"successor"}', encoding="utf-8")
        self.assertEqual(self.request("/quit", {})[0], 200)
        self.assertTrue(self.bridge.path.exists())
        self.assertTrue(self.bridge.closed.is_set())

    def test_catalog_starts_and_conflicts(self):
        self.tasks.append(manual("src.tasks.onetime.next", "FutureDailyTask"))
        items = self.request("/tasks")[1]["tasks"]
        self.assertEqual(
            [t["alias"] for t in items],
            [
                "daily",
                "home_daily",
                "hatch",
                "commission",
                "claim",
                "order",
                "production",
                "seed",
                "route",
                "patrol",
                "home_incubate",
                "home_inventory",
                "chiyo",
                "future_daily",
            ],
        )
        for key in ("TestScreenshotTask", "SuperQueueTask", "HomeProductionTask"):
            self.assertEqual(self.request("/start", {"task": key})[0], 400)
        for item in items:
            for selector in ("alias", "id", "name"):
                with self.subTest(key=item[selector]):
                    code, reply = self.request("/start", {"task": item[selector]})
                    self.assertEqual((code, reply["started"]["id"]), (200, item["id"]))
                    code, conflict = self.request("/start", {"task": "route"})
                    self.assertEqual(code, 409)
                    self.assertIn(item["name"], conflict["error"])
                    self.assertEqual(self.request("/stop", {})[1]["stopped"], [item["name"]])

    def test_route_preserves_config_and_needs_no_confirmation(self):
        self.route.single_route_key = "editor"
        self.route.config = {"queue": ["A", "B"], "repeat": True, "difficulty": 3, "production": True}
        before = self.route.config.copy()
        self.executor.current_task = self.trigger
        self.bus.notification.emit(SHINY_MESSAGE, None, False, True, None, None, [np.zeros((80, 120, 3), np.uint8)])
        self.assertEqual(self.request("/start", {"task": "route"})[0], 200)
        self.controller.start.assert_called_once_with(self.route)
        self.assertIsNone(self.route.single_route_key)
        self.assertEqual(self.route.config, before)

    def test_remote_start_reports_denied_launch_and_exclusive_ownership(self):
        self.executor.exclusive_owner = "mcp:operation"
        self.assertEqual(self.request("/start", {"task": "daily"})[0], 409)
        self.controller.start.assert_not_called()
        self.executor.exclusive_owner = None
        self.controller.start.side_effect = lambda task: False
        self.assertEqual(self.request("/start", {"task": "daily"})[0], 409)
        self.assertEqual(self.request("/status")[1]["tasks"], [])

    def test_only_top_level_queue_is_visible_and_cancelled(self):
        host = next(t for t in self.tasks if type(t).__name__ == "SuperQueueTask")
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
                self.assertEqual([row["id"] for row in status["tasks"]], [type(owner).__name__])
                self.assertEqual(status["last_task"]["name"], owner.name)
                self.assertEqual(status["current_task"]["info"]["当前成员"], "收菜")
                self.assertEqual(status["current_task"]["info"]["轮次"], "3")
                self.assertEqual(self.request("/stop", {})[1]["stopped"], [owner.name])
                child.disable.assert_not_called()
                child.unpause.assert_not_called()
                owner.disable.assert_called_once_with()
                if owner is self.route:
                    host.disable.assert_not_called()
                owner.running = False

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
        running, paused, queued, pending = self.tasks[:4]
        running.running = True
        running.info = {"轮次": 3, "路线": "A", "途径点": "2/6"}
        self.executor.current_task = running
        paused.paused = True
        queued.enabled = True
        self.pending.add(pending)
        self.tasks[-1].enabled = True
        self.bus.task.emit(running)
        status = self.request("/status")[1]
        self.assertEqual(status["current_task"]["info"]["轮次"], "3")
        self.assertEqual([t["state"] for t in status["tasks"]], ["running", "paused", "queued", "pending", "queued"])
        self.assertEqual(self.request("/start", {"task": "route"})[0], 409)
        self.controller.start.assert_not_called()
        self.controller.cancel_task.assert_not_called()
        self.assertEqual(len(self.request("/stop", {})[1]["stopped"]), 5)
        self.controller.cancel_task.assert_called_once_with(pending)
        for task in (running, paused, queued, self.tasks[-1]):
            task.disable.assert_called_once()
            task.unpause.assert_called_once()
        self.executor.current_task = self.trigger
        running.running = False
        self.assertEqual(self.request("/stop", {})[1]["stopped"], [])
        self.assertEqual(self.request("/status")[1]["last_task"]["name"], running.name)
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
            calls = [pool.submit(self.request, "/start", {"task": key}) for key in ("route", "daily")]
            deadline = time.monotonic() + 6
            while not all(call.done() for call in calls) and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.005)
            self.assertEqual(sorted(call.result()[0] for call in calls), [200, 409])
        self.assertEqual(threads, [threading.get_ident()])

    def test_cancel_late_qt_action(self):
        queued = []
        self.bridge.dispatch = queued.append
        with patch("src.remote.local_bridge.Future.result", side_effect=TimeoutError()):
            self.assertEqual(self.request("/start", {"task": "daily"})[0], 503)
        queued[0]()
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
