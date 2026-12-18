"""Authenticated, opt-in control of this OK-AP instance only."""

import atexit
import json
import os
import re
import secrets
import threading
from collections import OrderedDict
from concurrent.futures import CancelledError, Future
from contextlib import suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import psutil

from .control import BridgeError, RemoteControl
from .events import StopEvents, safe_text, timestamp
from .plans import PlanConflict, PlanInputError

PROTOCOL = 2
_ID = re.compile(r"[0-9a-f]{32}")
_MAX_RECEIPTS = 512


@dataclass
class _Request:
    signature: str
    future: Future = field(default_factory=Future)


class LocalBridge:
    def __init__(
        self,
        runtime,
        bus,
        root: Path,
        *,
        dispatch=None,
        guard=None,
        plans_path=None,
        batches_path=None,
        accounts_path=None,
    ):
        self.runtime = runtime
        self.bus = bus
        self.events = StopEvents(runtime, guard=guard, accounts_path=accounts_path)
        self.control = RemoteControl(
            runtime, guard=guard, plans_path=plans_path, batches_path=batches_path, accounts_path=accounts_path
        )
        self._requests: OrderedDict[str, _Request] = OrderedDict()
        self._retired: set[str] = set()
        self._request_lock = threading.Lock()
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
            "protocol": PROTOCOL,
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
        self.events.close()
        atexit.unregister(self.stop)
        for signal, callback in self.subscriptions:
            signal.disconnect(callback)
        with suppress(OSError, ValueError):
            record = json.loads(self.path.read_text("utf-8"))
            if isinstance(record, dict) and record.get("token") == self.token:
                self.path.unlink()
        self.server.shutdown()
        self.server.server_close()

    def _ready(self):
        return bool(getattr(self.runtime.executor, "onetime_tasks", None))

    def _receipt(self, request_id):
        with self._request_lock:
            entry = self._requests.get(request_id)
        state = "unknown" if entry is None else "pending"
        status, result, error = 0, None, ""
        if entry is not None and entry.future.done():
            if entry.future.cancelled():
                state, status, error = "failed", 503, "请求已取消"
            else:
                status, response = entry.future.result()
                if status == 200:
                    state, result = "done", response
                else:
                    state, error = "failed", response["error"]
        return {"request_id": request_id, "state": state, "status": status, "result": result, "error": error}

    def _read(self, path, query):
        if query and path not in ("/v2/events", "/v2/schedules"):
            raise BridgeError(400, "请求参数无效")
        if path == "/v2/health":
            return {"online": True, "ready": self._ready()}
        if match := re.fullmatch(r"/v2/requests/([0-9a-f]{32})", path):
            return self._receipt(match[1])
        if path == "/v2/events":
            if not re.fullmatch(r"(?:since=[0-9]{1,20})?", query):
                raise BridgeError(400, "无效游标")
            return {"events": self.events.since(int(query[6:] or "0"))}
        if match := re.fullmatch(r"/v2/events/([0-9]{1,20})/image", path):
            image = self.events.image(int(match[1]))
            if image is None:
                raise BridgeError(404, "没有对应图片")
            return image
        if path == "/v2/holds":
            return {"holds": self.events.holds()}
        if not self._ready():
            raise BridgeError(503, "OK-AP 任务尚未就绪")
        if path == "/v2/tasks":
            return {"tasks": self.control.tasks()}
        if path == "/v2/status":
            with self.control_lock:
                current = self.control.current()
            return {
                "online": True,
                "timestamp": timestamp(),
                "current": current,
                "last_stop": self.events.latest(),
                "holds": self.events.holds(),
            }
        if path == "/v2/queue/log":
            return {"events": self.control.log()}
        if path == "/v2/plans":
            return {"plans": self.control.plans.plans()}
        if match := re.fullmatch(r"/v2/plans/([0-9a-f]{32})", path):
            return {"plan": self.control.plans.detail(match[1])}
        if path == "/v2/batches":
            return {"batches": self.control.plans.batches()}
        if match := re.fullmatch(r"/v2/batches/([0-9a-f]{32})", path):
            return {"batch": self.control.plans.batch_detail(match[1])}
        if path == "/v2/schedules":
            if query and not re.fullmatch(r"plan_id=[0-9a-f]{32}", query):
                raise BridgeError(400, "无效方案编号")
            return {"schedules": self.control.plans.schedules(query[8:] or None)}
        raise BridgeError(404, "无此接口")

    def _write(self, path, data):
        if self.closed.is_set():
            raise BridgeError(503, "OK-AP 正在退出")
        if path == "/v2/quit":
            if data:
                raise BridgeError(400, "请求参数无效")
            self.bus.quit.emit()
            return {"quitting": True}
        if not self._ready():
            raise BridgeError(503, "OK-AP 任务尚未就绪")
        if path == "/v2/tasks/start":
            return self.control.start_task(data)
        if path == "/v2/queue/start":
            return self.control.start_plan(data)
        if path == "/v2/batches/start":
            return self.control.start_batch(data)
        if path == "/v2/queue/control":
            return self.control.control(data)
        if path == "/v2/queue/wake":
            return self.control.wake_due(data)
        if path == "/v2/schedules":
            return self.control.edit_schedule(data)
        if path == "/v2/holds/clear":
            if data.keys() != {"hold_id"} or not isinstance(data["hold_id"], str) or not data["hold_id"]:
                raise BridgeError(400, "请选择要解除的保护记录")
            if not self.events.clear_hold(data["hold_id"]):
                raise BridgeError(409, "保护记录已变化，请重新确认")
            return {"state": "cleared", "holds": self.events.holds()}
        raise BridgeError(404, "无此接口")

    def _response(self, action, request_id=None):
        try:
            payload = action()
            if isinstance(payload, bytes):
                return 200, payload
            status = 200
        except BridgeError as exc:
            status, payload = exc.status, {"error": str(exc)}
        except PlanConflict as exc:
            status, payload = 409, {"error": safe_text(str(exc))}
        except PlanInputError as exc:
            status, payload = 400, {"error": safe_text(str(exc))}
        except KeyError:
            status, payload = 404, {"error": "目标不存在，请刷新列表"}
        except (ValueError, TypeError, RecursionError):
            status, payload = 400, {"error": "参数或配置无效，请核对后重试"}
        except Exception:
            status, payload = 500, {"error": "OK-AP 操作失败"}
        if request_id is not None:
            payload["request_id"] = request_id
        return status, {**payload, "protocol": PROTOCOL, "instance": self.instance}

    def _submit(self, path, data):
        if data.pop("instance", None) != self.instance:
            raise BridgeError(409, "OK-AP 实例已变化，请刷新")
        request_id = data.pop("request_id", None)
        if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
            raise BridgeError(400, "需要有效的请求编号")
        signature = json.dumps([path, data], sort_keys=True, allow_nan=False)
        with self._request_lock:
            entry = self._requests.get(request_id)
            first = entry is None
            if entry is not None:
                if entry.signature != signature:
                    raise BridgeError(409, "请求编号已被其他操作使用")
            else:
                if request_id in self._retired:
                    raise BridgeError(409, "请求回执已过期，请核对状态")
                # Keep old IDs as tombstones so evicting a response can never replay a write.
                if len(self._requests) >= _MAX_RECEIPTS:
                    oldest = next((k for k, v in self._requests.items() if v.future.done()), None)
                    if oldest is None:
                        raise BridgeError(503, "请求过多，请稍后再试")
                    del self._requests[oldest]
                    self._retired.add(oldest)
                entry = self._requests[request_id] = _Request(signature)
        future = entry.future

        def invoke():
            if future.set_running_or_notify_cancel():
                with self.control_lock:
                    future.set_result(self._response(lambda: self._write(path, data), request_id))

        if first:
            if self.dispatch is None:
                invoke()
            else:
                try:
                    self.dispatch(invoke)
                except Exception:
                    if future.cancel():
                        raise BridgeError(503, "无法提交主线程请求") from None
        try:
            return future.result(timeout=4)
        except CancelledError:
            raise BridgeError(503, "请求已取消") from None
        except TimeoutError:
            if first and future.cancel():
                raise BridgeError(503, "主线程忙，未执行请求") from None
            # Already running. Its original Future will publish the actual result.
            raise BridgeError(504, "请求仍在处理，请查询回执") from None

    def _route(self, method, target, body):
        url = urlsplit(target)
        if url.scheme or url.netloc or url.fragment or not url.path.startswith("/v2/"):
            raise BridgeError(404, "无此接口")
        if method == "GET":
            return self._response(lambda: self._read(url.path, url.query))
        if url.query:
            raise BridgeError(400, "请求参数无效")
        return self._submit(url.path, body)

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
                    status, payload = bridge._route(self.command, self.path, body)
                except BridgeError as error:
                    status, payload = error.status, {"error": str(error)}
                except (ValueError, RecursionError):
                    status, payload = 400, {"error": "无效请求"}
                except Exception:
                    status, payload = 500, {"error": "OK-AP 操作失败"}
                self._reply(status, payload)

            def _reply(self, status, payload):
                if isinstance(payload, bytes):
                    data = payload
                    content_type = "image/jpeg"
                else:
                    data = json.dumps({**payload, "protocol": PROTOCOL, "instance": bridge.instance}).encode()
                    content_type = "application/json"
                with suppress(OSError):
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-OK-AP-Instance", bridge.instance)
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
