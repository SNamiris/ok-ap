"""Authenticated, opt-in control of this OK-AP instance only."""

import atexit
import json
import os
import re
import secrets
import threading
from concurrent.futures import Future
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import psutil

from .events import StopEvents, active_queue, progress, timestamp

TASKS = {
    "DailyTask": ("daily", "一键日常"),
    "HomeDailyTask": ("home_daily", "家园每日"),
    "HomeHatchTask": ("hatch", "自动孵化"),
    "CommissionDailyTask": ("commission", "委托每日"),
    "ClaimDailyTask": ("claim", "每日收菜"),
    "HomeOrderTask": ("order", "一键家园订单"),
    "HomeProductionQueueTask": ("production", "生产队列"),
    "SeedShopTask": ("seed", "自动买种子"),
    "RunRouteTask": ("route", "运行路线"),
    "RunPatrolTask": ("patrol", "运行巡游"),
}


def task_identity(task):
    key = type(task).__name__
    alias = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key.removesuffix("Task")).lower()
    alias, name = TASKS.get(key, (alias or key.lower(), task.name))
    return {"id": key, "alias": alias, "name": name}


class BridgeError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class LocalBridge:
    def __init__(self, runtime, bus, root: Path, *, dispatch=None):
        self.runtime = runtime
        self.bus = bus
        self.events = StopEvents(runtime)
        self.dispatch = dispatch
        self.control_lock = threading.Lock()
        self.path = root.resolve() / "logs" / "remote_bridge.json"
        self.token = secrets.token_urlsafe(32)
        self.instance = secrets.token_hex(16)
        self.closed = threading.Event()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.1,), name="OK-AP bridge", daemon=True)
        self.subscriptions = (
            (bus.notification, self.events.notification),
            (bus.screenshot, self.events.screenshot),
            (bus.task, self.events.track_task),
            (bus.quit, self.stop),
        )

    def start(self, exit_event=None):
        record = {
            "url": self.url,
            "token": self.token,
            "pid": os.getpid(),
            "process_start_time": psutil.Process().create_time(),
            "project_directory": str(self.path.parent.parent),
            "instance": self.instance,
        }
        self.thread.start()
        try:
            for signal, callback in self.subscriptions:
                signal.connect(callback)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(f".remote_bridge-{self.instance}.tmp")
            try:
                with temp.open("x", encoding="utf-8") as handle:
                    json.dump(record, handle)
                temp.replace(self.path)
            finally:
                temp.unlink(missing_ok=True)
            atexit.register(self.stop)
            if hasattr(exit_event, "bind_stop"):
                exit_event.bind_stop(self)
            elif exit_event is not None:
                threading.Thread(target=self._watch_exit, args=(exit_event,), daemon=True).start()
        except Exception:
            self.stop()
            raise
        return self

    def _watch_exit(self, exit_event):
        while not self.closed.is_set():
            if exit_event.wait(0.25):
                self.stop()
                return

    def stop(self):
        if self.closed.is_set():
            return
        self.closed.set()
        atexit.unregister(self.stop)
        for signal, callback in self.subscriptions:
            signal.disconnect(callback)
        with suppress(OSError, ValueError):
            record = json.loads(self.path.read_text("utf-8"))
            if isinstance(record, dict) and record.get("token") == self.token:
                self.path.unlink()
        self.server.shutdown()
        self.server.server_close()

    @property
    def controller(self):
        return self.runtime.app.start_controller

    def _state(self, task):
        if task.paused:
            return "paused"
        if task.running or self.runtime.executor.current_task is task:
            return "paused" if getattr(self.runtime.executor, "paused", False) is True else "running"
        if self.controller.is_task_pending(task):
            return "pending"
        return "queued" if task.enabled else "idle"

    def _business(self):
        return [
            t
            for t in self.runtime.executor.onetime_tasks
            if not type(t).__module__.startswith("src.tasks.test.")
            and type(t).__name__ not in ("SuperQueueTask", "HomeProductionTask")
            and (type(t).__name__ in TASKS or getattr(t, "visible", True))
        ]

    def _controlled_tasks(self):
        owner, host = active_queue(self.runtime.executor)
        if owner is not None:
            yield owner, host
            return
        for task in self.runtime.executor.onetime_tasks:
            if getattr(task, "queue_context", None) is None:
                yield task, None

    def _status(self):
        active = []
        for task, host in self._controlled_tasks():
            state = self._state(task)
            if state != "idle":
                active.append({**task_identity(task), "state": state, "info": progress(task, host)})
        current = next((item for item in active if item["state"] == "running"), None)
        if current is None:
            current = next((item for item in active if item["state"] == "paused"), None)
        last = self.events.last_task
        return {
            "online": True,
            "timestamp": timestamp(),
            "current_task": current,
            "tasks": active,
            "last_task": task_identity(last) if last else None,
            "last_stop": self.events.latest(),
        }

    def _start_task(self, key):
        if not isinstance(key, str) or not key.strip():
            raise BridgeError(400, "请指定任务")
        key = key.strip().casefold()
        tasks = self._business()
        target = next((t for t in tasks if key == type(t).__name__.casefold()), None)
        if target is None:
            matches = [t for t in tasks if key in {value.casefold() for value in (*task_identity(t).values(), t.name)}]
            if len(matches) != 1:
                raise BridgeError(400, "未找到唯一的主页任务，请使用 /start 选择")
            target = matches[0]
        for task in self.runtime.executor.onetime_tasks:
            if self._state(task) != "idle":
                raise BridgeError(409, f"{task.name} 正在运行、暂停或等待启动，请先 /stop")
        if getattr(self.runtime.executor, "exclusive_owner", None) or getattr(
            self.runtime.executor, "current_job", None
        ):
            raise BridgeError(409, "游戏正在被其他操作占用")
        if type(target).__name__ in ("RunRouteTask", "RunPatrolTask"):
            target.single_route_key = None
        if self.controller.start(target) is False:
            raise BridgeError(409, "启动请求被拒绝，请检查其他任务和闪光保护")
        return {"started": task_identity(target)}

    def _stop_tasks(self):
        stopped = []
        for task, _ in self._controlled_tasks():
            pending = self.controller.is_task_pending(task)
            if pending:
                self.controller.cancel_task(task)
            active = task.enabled or task.paused or task.running or self.runtime.executor.current_task is task
            if active:
                task.disable()
                task.unpause()
            if pending or active:
                stopped.append(task.name)
        return {"stopped": stopped}

    def _control(self, action):
        # One critical section for conflict check + enqueue, including in headless mode.
        with self.control_lock:
            if self.closed.is_set():
                raise BridgeError(503, "OK-AP 正在退出")
            if self.dispatch is None:
                return action()
            future = Future()

            def invoke():
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(action())
                    except Exception as error:
                        future.set_exception(error)

            self.dispatch(invoke)
            try:
                return future.result(timeout=4)
            except TimeoutError:
                future.cancel()  # A late Qt event must not enqueue a timed-out request.
                raise BridgeError(503, "OK-AP 主线程忙，请核对 /status") from None

    def _route(self, method, target, body):
        url = urlsplit(target)
        path = url.path
        if method == "GET":
            if path == "/health":
                return {
                    "online": True,
                    "instance": self.instance,
                    "ready": bool(getattr(self.runtime.executor, "onetime_tasks", None)),
                }
            if path == "/events":
                value = parse_qs(url.query).get("since", ["0"])[0]
                if not re.fullmatch(r"[0-9]{1,20}", value):
                    raise BridgeError(400, "无效游标")
                return {"instance": self.instance, "events": self.events.since(int(value))}
            if match := re.fullmatch(r"/events/([0-9]{1,20})/image", path):
                image = self.events.image(int(match[1]))
                if image is None:
                    raise BridgeError(404, "无停机图")
                return image
        if method == "POST" and path == "/quit":
            self.bus.quit.emit()
            return {"quitting": True}
        if not getattr(self.runtime.executor, "onetime_tasks", None):
            raise BridgeError(503, "OK-AP 任务尚未就绪")
        if method == "GET" and path == "/tasks":
            owner, _ = active_queue(self.runtime.executor)
            return {
                "tasks": [
                    {**task_identity(t), "state": self._state(t) if owner is None or owner is t else "idle"}
                    for t in self._business()
                ]
            }
        if method == "GET" and path == "/status":
            return self._status()
        if method == "POST" and path == "/start":
            return self._control(lambda: self._start_task(body.get("task")))
        if method == "POST" and path == "/stop":
            return self._control(self._stop_tasks)
        raise BridgeError(404, "无此接口")

    def _handler(self):
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(6)
                super().setup()

            def log_message(self, format, *args):
                pass  # Never log credentials or user-supplied request lines.

            def parse_request(self):
                if not super().parse_request():
                    return False
                auth = self.headers.get_all("Authorization", [])
                if len(auth) != 1 or not secrets.compare_digest(auth[0].encode(), f"Bearer {bridge.token}".encode()):
                    # Drain small request bodies so closing on 401 does not trigger a Windows TCP RST.
                    if "Transfer-Encoding" not in self.headers:
                        with suppress(OSError, ValueError):
                            size = int(self.headers.get("Content-Length", 0))
                            if 0 < size <= 4096:
                                self.rfile.read(size)
                    self._reply(401, {"error": "未授权"})
                    return False
                return True

            def _request(self):
                try:
                    body = {}
                    if self.command == "POST":
                        size = int(self.headers.get("Content-Length", 0))
                        if not 0 <= size <= 4096 or "Transfer-Encoding" in self.headers:
                            raise BridgeError(400, "无效请求长度")
                        body = json.loads(self.rfile.read(size)) if size else {}
                        if not isinstance(body, dict):
                            raise BridgeError(400, "无效 JSON")
                    payload = bridge._route(self.command, self.path, body)
                    status = 200
                except BridgeError as error:
                    status, payload = error.status, {"error": str(error)}
                except (ValueError, RecursionError):
                    status, payload = 400, {"error": "无效请求"}
                except Exception:
                    status, payload = 500, {"error": "OK-AP 操作失败"}
                self._reply(status, payload)

            def _reply(self, status, payload):
                picture = isinstance(payload, bytes)
                data = payload if picture else json.dumps(payload).encode()
                with suppress(OSError):
                    self.send_response(status)
                    self.send_header("Content-Type", "image/jpeg" if picture else "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(data)

            do_GET = do_POST = _request

        return Handler


def start_bridge(runtime, exit_event):
    from ok.core.events import EventSignal, communicate

    # ok-script installs its Qt main-thread dispatcher before constructing Globals.
    # EventSignal runs synchronously when that dispatcher is absent (headless).
    control = EventSignal("remote_control")
    control.connect(lambda action: action())
    return LocalBridge(runtime, communicate, Path(__file__).resolve().parents[2], dispatch=control.emit).start(
        exit_event
    )
