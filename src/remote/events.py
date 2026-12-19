"""Bounded stop and protection events. Never request a fresh game frame."""

import hashlib
import io
import logging
import re
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from PIL import Image

from src.account.session import active_account
from src.account.store import read_account_snapshot
from src.super_queue import shiny

SHINY_MESSAGE = "发现闪光奇波！已停止操作，请前往捕捉。"
_PRIVATE_NAMES = (
    r"密码|凭据|密钥|令牌|用户名|账号|账户|登录名|口令|用户ID|登录ID|密碼|帳號|帳戶|使用者名稱|"
    r"アカウント|ユーザー名|パスワード|계정|비밀번호|usuario|cuenta|contraseña|"
    r"user(?:name|[_ -]?id)?|account|login|token|auth|passw(?:or)?d|pwd|secret|cookie|session|api[_ -]?key|uid"
)
_PRIVATE_KEY = re.compile(_PRIVATE_NAMES, re.IGNORECASE)
_PRIVATE_TEXT = re.compile(
    r"(?i)[a-z]:[\\/]|\\\\|(?<![\w.])/(?:[^/\s]+/|[a-z\d_.-]+(?:\s|$))|"
    r"(?<![\w.+-])[\w.+-]+@[\w.-]+|(?:\+?\d[- ]?){9,}|[a-z\d_-]{32,}|acc_[a-f\d]{12}\b|"
    rf"\bbearer\s+|(?:{_PRIVATE_NAMES})[\"']?\s*[:=：]"
)


def safe_text(value, limit=180, *, private=()) -> str:
    """Keep remote descriptions short, single-line and free of local identifiers."""
    text = " ".join(str(value).split())
    if private is None or _PRIVATE_TEXT.search(text):
        # File names and exception descriptions may contain spaces and delimiters.
        # Hiding the whole field avoids accidentally sending a path suffix.
        return "[已隐藏]"[:limit]
    for secret in private:
        if not isinstance(secret, str) or not (key := " ".join(secret.split())):
            continue
        if len(key) < 3 and key.isascii():
            # Keep short IDs out of English words, but redact them next to Chinese text.
            text = re.sub(rf"(?<!\w){re.escape(key)}(?!\w)", "[已隐藏]", text, flags=re.ASCII)
        else:
            text = text.replace(key, "[已隐藏]")
    return text[:limit]


def account_tag(account: str) -> str:
    """Pseudonymous account label shared by status, account blocks and notifications."""
    if not isinstance(account, str) or not account.strip():
        return "当前会话"
    digest = hashlib.sha256(("ok-ap/account-tag/" + account.strip()).encode()).hexdigest()
    return "账号 " + digest[:8].upper()


def _hold_id(hold: shiny.ShinyHold) -> str:
    return hashlib.sha256(("ok-ap/hold/" + hold.token).encode()).hexdigest()[:32]


def _hold_fields(account: str, hold: shiny.ShinyHold) -> dict:
    return {
        "hold_id": _hold_id(hold),
        "account": account_tag(account),
        "policy": hold.policy,
        "areas": sorted(hold.areas),
    }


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


def current_batch(host):
    """Use the frozen launch for pending requests and the host's immutable snapshot afterwards."""
    pending = getattr(host, "pending_batch", None)
    if pending is not None:
        from src.tasks.account_batch import batch_progress

        return batch_progress(pending, selected_block_id=getattr(host, "pending_block_id", "") or "")
    return getattr(host, "batch_progress", None)


def registry_names(accounts) -> tuple[str, ...]:
    registry = accounts["account_registry"]
    inactive = accounts["inactive_account_ids"]
    names = {entry["username"] for entry in registry.values()}
    names.update(inactive)
    private = names.union(registry, inactive.values())
    return tuple(sorted(private, key=len, reverse=True))


def batch_identities(path=None, *, expected=()) -> tuple[str, ...] | None:
    """Shared labels may mention another block's login."""
    try:
        accounts = read_account_snapshot(path)
        if any(uid and uid not in accounts["account_registry"] for uid in expected):
            return None
        return registry_names(accounts)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return None


def batch_fields(batch, *, private):
    """Only public IDs, pseudonyms and presentation fields cross the bridge."""
    if batch is None:
        return {}
    return {
        "batch_id": batch.batch_id,
        "batch_name": safe_text(batch.batch_name, private=private),
        "batch_revision": batch.revision,
        "selected_block_id": batch.selected_block_id,
        "block_id": batch.block_id,
        "block_index": batch.block_index,
        "block_count": batch.block_count,
        "phase": batch.phase,
        "plan_id": batch.plan_id,
        "plan_name": safe_text(batch.plan_name, private=private),
        "account": account_tag(batch.account_id),
    }


def private_identities(task, host=None, *, account="", accounts_path=None) -> tuple[str, ...] | None:
    """Include the registered display name even when the queue stores only its ID."""
    values = [account, active_account(host or task)]
    for source in (task, host):
        if source is None:
            continue
        values.append(getattr(source, "current_user", None))
        scope = getattr(getattr(source, "environment", None), "scope", None)
        values.extend((getattr(scope, "account_id", None), getattr(scope, "username", None)))
    identities = {value.strip() for value in values if isinstance(value, str) and value.strip()}
    batch = current_batch(host or task)
    names = batch_identities(accounts_path, expected=batch.account_ids if batch else ())
    if names is None:
        return None
    if batch is not None:
        identities.update((batch.account_id, *batch.private_names))
    return tuple(sorted(identities.union(names), key=len, reverse=True))


def member_label(member):
    """Resolve static labels without loading route packages for the event log."""
    if member.label:
        return member.label
    if member.kind == "replenish" or (member.kind == "daily_step" and member.target == "replenish"):
        return "单轮制作"
    if member.kind == "production":
        return "随队制作"
    return member.target


def _member_name(member, host):
    if member.label or member.kind not in ("patrol", "route"):
        return member_label(member)
    # During a slot change the last progress snapshot may still belong to another patrol.
    if member.kind == "patrol":
        plan = getattr(getattr(host, "progress", None), "plan", None)
        if plan is not None and plan.directory.name == member.target:
            return plan.name

    from .plans import package_info

    return package_info(member.kind, member.target).name


def progress(task, host=None, *, private=()):
    batch = current_batch(host or task)
    if batch is not None and batch.phase != "running":
        # Login diagnostics and stale member fields from the preceding block stay local.
        return {}
    fields = getattr(task, "info", {}).copy()
    if host is not None:
        fields.update(getattr(host, "info", {}))
    if host is not None:
        session = getattr(host, "queue_context", None)
        member = getattr(session, "member", None)
        if member is not None:
            fields["当前成员"] = _member_name(member, host)
    if private == ():
        private = private_identities(task, host)
    return {
        safe_text(key, 48, private=private): safe_text(value, private=private)
        for key, value in fields.items()
        if key not in ("Log", "Warning", "Error")
        and not _PRIVATE_KEY.search(str(key))
        and isinstance(value, (str, int, float, bool))
    }


class _ShinyNotice(str):
    """The Qt dispatcher may deliver the notification after the host has unwound."""

    task_id: str
    task_name: str
    info: dict[str, str]
    fields: dict
    summary: str


def shiny_notice(host, message: str, *, hold: shiny.ShinyHold | None = None, account: str = "") -> str:
    owner = getattr(host, "preset_owner", None) or host
    notice = _ShinyNotice(message)
    notice.task_id = type(owner).__name__
    private = private_identities(owner, host, account=account)
    notice.task_name = safe_text(owner.name, private=private)
    notice.info = progress(owner, host, private=private)
    notice.summary = safe_text(message, 500, private=private)
    notice.fields = {
        "kind": "shiny",
        "timestamp": timestamp(),
        "account": account_tag(account or active_account(host)),
        "hold_id": None,
        "policy": "stop",
        "areas": [],
        **batch_fields(current_batch(host), private=private),
    }
    if hold is not None:
        notice.fields = {
            **notice.fields,
            **_hold_fields(account, hold),
            "timestamp": hold.timestamp or timestamp(),
            "kind": "shiny" if hold.policy == "stop" else "shiny_freeze",
        }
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
    def __init__(self, runtime, *, guard: shiny.ShinyGuard | None = None, accounts_path=None):
        self.runtime = runtime
        self.accounts_path = accounts_path
        self.guard = guard if guard is not None else shiny.shiny_guard
        self.lock = threading.Lock()
        self.history: deque[Stop] = deque(maxlen=32)
        self.seq = 0
        self.last_task = None
        self._last_stop: Stop | None = None
        self._disconnect = self.guard.on_clear(self._cleared)

    def close(self):
        self._disconnect()

    def holds(self) -> list[dict]:
        """Match by discovery, never by account or most recent screenshot."""
        current = self.guard.holds()
        with self.lock:
            images = {
                event.data["hold_id"]: event.data["seq"]
                for event in self.history
                if event.data.get("hold_id") and event.image is not None
            }
        result = []
        for account, hold in current.items():
            fields = _hold_fields(account, hold)
            key = fields.pop("hold_id")
            result.append({"id": key, **fields, "timestamp": hold.timestamp, "seq": images.get(key)})
        return result

    def clear_hold(self, hold_id: str) -> bool:
        matches = [(key, hold) for key, hold in self.guard.holds().items() if _hold_id(hold) == hold_id]
        if len(matches) != 1:
            return False
        account, expected = matches[0]
        return self.guard.clear(account, expected=expected)

    def _cleared(self, account: str, hold: shiny.ShinyHold):
        self._record(
            {
                "kind": "shiny_clear",
                "task": "闪光保护",
                "summary": "已解除闪光保护",
                "timestamp": timestamp(),
                "info": {},
                **_hold_fields(account, hold),
            }
        )

    def _record(self, data, task_id="", frame=None):
        with self.lock:
            self.seq += 1
            event = Stop({"seq": self.seq, **data}, task_id)
            self.history.append(event)
            if data["kind"] in ("shiny", "error"):
                self._last_stop = event
        if data.get("phase", "running") != "running":
            # A login failure frame can contain the entire account picker. Also
            # reject the framework's separate late error screenshot for this event.
            event.ready.set()
        elif frame is not None:
            self._attach(event, frame)
        elif data["kind"] != "error":
            event.ready.set()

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
        if isinstance(message, _ShinyNotice):
            # Qt may deliver this after the next login. Never merge two blocks' fields.
            self._record(
                {"task": message.task_name, "info": message.info, "summary": message.summary, **message.fields},
                message.task_id,
                frame,
            )
            return
        task_list = getattr(self.runtime.executor, "onetime_tasks", ())
        owner, host = active_queue(self.runtime.executor)
        if not error:
            if frame is None:
                return
            translate = getattr(self.runtime.app, "tr", str)
            if (
                "发现闪光奇波" not in str(message)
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
        if host is None and type(task).__name__ == "SuperQueueTask":
            host = task
        batch = current_batch(host)
        private = private_identities(task, host, accounts_path=self.accounts_path)
        if params:
            if isinstance(params, dict) and private is not None:
                private += tuple(str(value) for key, value in params.items() if _PRIVATE_KEY.search(str(key)))
            with suppress(KeyError, IndexError, ValueError, TypeError, AttributeError):
                summary = summary.format(**params)
        name = (owner.name if owner is not None and task is owner else title) or getattr(task, "name", None)
        data = {
            "kind": "error" if error else "shiny",
            "task": safe_text(name or ("未知任务" if error else "运行路线"), private=private),
            "summary": safe_text(summary, 500, private=private),
            "timestamp": timestamp(),
            "info": progress(task, host if owner is task else None, private=private),
            **batch_fields(batch, private=private),
        }
        if error and batch is not None and batch.phase != "running":
            data["summary"] = "账号编排已中止，请在桌面核对"
        if not error:
            data.update(hold_id=None, account=account_tag(active_account(host or task)), policy="stop", areas=[])
        task_id = type(task).__name__ if task else ""
        self._record(data, task_id, frame)

    def screenshot(self, frame, name, *_args):
        # TaskExecutor emits error/error_<class>_<exception> AFTER the text notification.
        if frame is None or not str(name).startswith("error/error_"):
            return
        with self.lock:
            for stop in reversed(self.history):
                if time.monotonic() > stop.deadline:
                    return
                if stop.data.get("phase", "running") != "running":
                    # Do not pair a login screenshot with a previous block's still-open error.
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
            if processor is None:
                from src.config import make_bottom_left_black

                processor = make_bottom_left_black
            if isinstance(frame, Image.Image):
                import numpy as np

                frame = np.asarray(frame.convert("RGB"))[:, :, ::-1]
            stop.image = jpeg(processor(frame.copy()))
        except Exception:
            logging.getLogger(__name__).warning("Stop frame unavailable")
        finally:
            stop.ready.set()

    def latest(self):
        with self.lock:
            return self._last_stop.metadata() if self._last_stop is not None else None

    def since(self, seq):
        with self.lock:
            events = [stop for stop in self.history if stop.data["seq"] > seq]
        # Only the HTTP reader waits for an optional error image, never the UI thread.
        for stop in events:
            stop.ready.wait(max(0, stop.deadline - time.monotonic()))
        return [stop.metadata() for stop in events]

    def image(self, seq):
        with self.lock:
            if self._last_stop is not None and self._last_stop.data["seq"] == seq:
                return self._last_stop.image
            return next((s.image for s in self.history if s.data["seq"] == seq), None)
