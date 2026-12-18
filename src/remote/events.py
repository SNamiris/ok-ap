"""Stop notifications from ok-script. Never request a fresh game frame."""

import io
import logging
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from PIL import Image

SHINY_MESSAGE = "发现闪光奇波！已停止操作，请前往捕捉。"


def timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def jpeg(frame) -> bytes:
    if isinstance(frame, Image.Image):
        image = frame.convert("RGB")
    else:
        # The framework supplies OpenCV BGR/BGRA, including the annotated shiny frame.
        height, width = frame.shape[:2]
        mode = {3: "BGR", 4: "BGRX"}[frame.shape[2]]
        image = Image.frombytes("RGB", (width, height), frame.tobytes(), "raw", mode)
    image.thumbnail((1920, 1080), Image.Resampling.LANCZOS)
    while True:
        output = io.BytesIO()
        image.save(output, "JPEG", quality=88)
        if output.tell() < 9_000_000:
            return output.getvalue()
        image.thumbnail((image.width // 2, image.height // 2), Image.Resampling.LANCZOS)


def active_queue(executor):
    """The preset owner remains the only task controlled by the executor."""
    for host in getattr(executor, "onetime_tasks", ()):
        if type(host).__name__ != "SuperQueueTask":
            continue
        owner = getattr(host, "preset_owner", None)
        if owner is not None:
            return owner, host
        if host is executor.current_task or host.running or host.enabled:
            return host, host
    return None, None


def progress(task, host=None):
    fields = getattr(task, "info", {}).copy()
    if host is not None:
        fields.update(getattr(host, "info", {}))
        session = getattr(host, "queue_context", None)
        member = getattr(session, "member", None)
        if member is not None:
            fields["当前成员"] = member.label or member.target
    return {
        str(key)[:48]: str(value)[:180]
        for key, value in fields.items()
        if key not in ("Log", "Warning", "Error") and isinstance(value, (str, int, float, bool))
    }


class _ShinyNotice(str):
    """The Qt dispatcher may deliver the notification after the host has unwound."""

    task_id: str
    task_name: str
    info: dict[str, str]


def shiny_notice(host, message: str) -> str:
    owner = getattr(host, "preset_owner", None) or host
    notice = _ShinyNotice(message)
    notice.task_id = type(owner).__name__
    notice.task_name = owner.name
    notice.info = progress(owner, host)
    return notice


@dataclass
class Stop:
    data: dict[str, Any]
    task_id: str
    image: bytes | None = None
    deadline: float = field(default_factory=lambda: time.monotonic() + 1)
    ready: threading.Event = field(default_factory=threading.Event)

    def metadata(self):
        return {**self.data, "has_image": self.image is not None}


class StopEvents:
    def __init__(self, runtime):
        self.runtime = runtime
        self.lock = threading.Lock()
        self.history: deque[Stop] = deque(maxlen=32)
        self.seq = 0
        self.last_task = None

    def track_task(self, task):
        executor = self.runtime.executor
        if task is not None and task in getattr(executor, "onetime_tasks", ()) and (task.running or task.enabled):
            owner, _ = active_queue(executor)
            self.last_task = owner or task

    def notification(self, message, title=None, error=False, tray=False, show_tab=None, params=None, frames=None):
        if str(message).strip().casefold() == "stopped":
            return
        frame = (
            next((item for item in frames if item is not None), None) if isinstance(frames, (list, tuple)) else frames
        )
        task_list = getattr(self.runtime.executor, "onetime_tasks", ())
        owner, host = active_queue(self.runtime.executor)
        if not error:
            if frame is None:
                return
            translate = getattr(self.runtime.app, "tr", str)
            if (
                not isinstance(message, _ShinyNotice)
                and "发现闪光奇波" not in str(message)
                and str(message) != translate(SHINY_MESSAGE)
                and "RoutePause" not in str(message)
                and type(message).__name__ != "RoutePause"
            ):
                return
            task = owner or next((t for t in task_list if type(t).__name__ == "RunRouteTask"), None)
        else:
            # A member may report an error and then be retried. Only the
            # executor's terminal notification is a stop for remote clients.
            if host is not None and getattr(host, "queue_context", None) is not None:
                return
            task = (
                next((t for t in task_list if t.name == title), None)
                if title
                else getattr(self.runtime.executor, "current_task", None)
            )
        if task is None and not title:
            task = self.last_task
        if owner is not None and task is host:
            task = owner
        summary = str(message)
        if params:
            with suppress(KeyError, IndexError, ValueError, TypeError, AttributeError):
                summary = summary.format(**params)
        data = {
            "kind": "error" if error else "shiny",
            "task": (owner.name if owner is not None and task is owner else title)
            or getattr(task, "name", None)
            or ("未知任务" if error else "运行路线"),
            "summary": summary[:500],
            "timestamp": timestamp(),
            "info": progress(task, host if owner is task else None),
        }
        task_id = type(task).__name__ if task else ""
        if isinstance(message, _ShinyNotice):
            data.update(task=message.task_name, info=message.info)
            task_id = message.task_id
        with self.lock:
            self.seq += 1
            stop = Stop({"seq": self.seq, **data}, task_id)
            self.history.append(stop)
        if frame is not None:
            self._attach(stop, frame)

    def screenshot(self, frame, name, *_args):
        # TaskExecutor emits error/error_<class>_<exception> AFTER the text notification.
        if frame is None or not str(name).startswith("error/error_"):
            return
        with self.lock:
            for stop in reversed(self.history):
                if time.monotonic() > stop.deadline:
                    return
                if (
                    stop.data["kind"] == "error"
                    and not stop.ready.is_set()
                    and (not stop.task_id or name.startswith(f"error/error_{stop.task_id}_"))
                ):
                    break
            else:
                return
        self._attach(stop, frame)

    def _attach(self, stop, frame):
        try:
            processor = getattr(self.runtime.app, "config", {}).get("screenshot_processor")
            if stop.data["kind"] == "error" and processor is not None:
                frame = processor(frame.copy())
            stop.image = jpeg(frame)
        except Exception:
            logging.getLogger(__name__).warning("Stop frame unavailable")
        finally:
            stop.ready.set()

    def latest(self):
        with self.lock:
            return self.history[-1].metadata() if self.history else None

    def since(self, seq):
        with self.lock:
            events = [stop for stop in self.history if stop.data["seq"] > seq]
        # Only the HTTP reader waits for an optional error image, never the UI thread.
        for stop in events:
            stop.ready.wait(max(0, stop.deadline - time.monotonic()))
        return [stop.metadata() for stop in events]

    def image(self, seq):
        with self.lock:
            return next((s.image for s in self.history if s.data["seq"] == seq), None)
