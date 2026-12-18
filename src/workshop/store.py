"""Shared installation state, crash recovery and runtime snapshots of reviewed files."""

import hashlib
import json
import os
import re
import shutil
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import RLock
from uuid import UUID, uuid4

from PySide6.QtCore import QLockFile

from src.core.user_data import COMBAT_DIR, PATROL_DIR, ROUTE_DIR, WORKSHOP_DIR
from src.workshop.package import MARKER, folder_files, inspect_files, require_plain, write_files

ROOTS = {"combat": COMBAT_DIR, "route": ROUTE_DIR, "patrol": PATROL_DIR}
STATE = WORKSHOP_DIR / "installed.json"
JOURNAL = WORKSHOP_DIR / "transaction.json"
BACKUPS = WORKSHOP_DIR / "backups"
PACKAGES = WORKSHOP_DIR / "packages"
_LOCK = RLock()

UNTRUSTED = "请在「创意工坊」的已安装列表中查看源码并信任此版本。"
CHANGED = "作品文件已更改，请重新查看源码后再确认信任。"
REVOKED = "此版本已被撤销，请在「创意工坊」中更换版本。"
BUSY = "作品正在使用，请结束运行后重试。"
MODIFIED = "作品文件已更改，请刷新后重试。"
IMPORT = "请通过「创意工坊」导入此作品包后再使用。"
UNINSTALL = "请在「创意工坊」中卸载此路线。"


def error(message: str) -> ValueError:
    from ok import og

    return ValueError(og.app.tr(message) if og.app else message)


def digest(files: dict[str, bytes]) -> str:
    entries = [(name, hashlib.sha256(data).hexdigest()) for name, data in sorted(files.items())]
    return hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode()).hexdigest()


def destination(kind: str, key: str) -> Path:
    return ROOTS[kind] / f"workshop-{UUID(key)}"


def managed(folder: Path) -> bool:
    # A missing marker must not let a damaged installation bypass registration and revocation checks.
    if re.fullmatch(r"workshop-[0-9a-f-]{36}", folder.name, re.I) or (folder / MARKER).exists():
        return True
    try:
        with (folder / "manifest.json").open("rb") as stream:
            manifest = json.loads(stream.read(65537))
        return isinstance(manifest, dict) and "schema_version" in manifest and manifest.get("type") in ROOTS
    except (FileNotFoundError, ValueError):
        return False


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save(state: dict) -> None:
    atomic_write(STATE, json.dumps(state, ensure_ascii=False).encode())


def _read() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"items": {}, "revoked": {}}


def _lock(path: Path) -> QLockFile:
    lock = QLockFile(str(path.absolute()))
    # Long fights and suspended tasks can last hours. Only recover locks from dead processes.
    lock.setStaleLockTime(0)
    return lock


@contextmanager
def locked_state():
    with _LOCK:
        WORKSHOP_DIR.mkdir(parents=True, exist_ok=True)
        require_plain(WORKSHOP_DIR)
        lock = _lock(WORKSHOP_DIR / "state.lock")
        if not lock.tryLock(5000):
            raise error(BUSY)
        try:
            state = _read()
            if JOURNAL.exists():
                _recover(state)
            yield state
        finally:
            lock.unlock()


def ensure_idle(key: str) -> None:
    for path in WORKSHOP_DIR.glob(f"{UUID(key)}-*.lock"):
        lease = _lock(path)
        if not lease.tryLock(0):
            raise error(BUSY)
        lease.unlock()


def revoked(state: dict, version: dict) -> bool:
    if version["work_id"] is None:
        return any(version["sha256"] in records.values() for records in state["revoked"].values())
    records = state["revoked"].get(version.get("origin") or "", {})
    return version["sha256"] in records.values()


def snapshot(key: str, item: dict) -> dict[str, bytes]:
    return _read_folder(destination(item["type"], key), key)


def _read_folder(folder: Path, key: str) -> dict[str, bytes]:
    require_plain(folder)
    marker = folder / MARKER
    require_plain(marker)
    if marker.read_text(encoding="ascii") != key:
        raise error(IMPORT)
    return folder_files(folder)


@contextmanager
def editing(folder: Path):
    """Keep a route edit and an installer directory swap from interleaving."""
    if managed(folder):
        with locked_state():
            yield
    else:
        yield


@contextmanager
def execution_path(path: Path):
    """Hold a reader lease and load all imports from the same reviewed snapshot."""
    folder = path.parent
    if not managed(folder):
        yield path
        return
    key = folder.name.lower().removeprefix("workshop-")
    with locked_state() as state:
        item = state["items"].get(key)
        if not item or destination(item["type"], key).absolute() != folder.absolute():
            raise error(IMPORT)
        if revoked(state, item):
            raise error(REVOKED)
        trusted = item.get("trusted_digest")
        if not trusted:
            raise error(UNTRUSTED)
        files = snapshot(key, item)
        if digest(files) != trusted:
            raise error(CHANGED)
        lease = _lock(WORKSHOP_DIR / f"{key}-{uuid4()}.lock")
        if not lease.tryLock(0):
            raise error(BUSY)
    try:
        # Local edits have not gone through the installer's package checks yet.
        if trusted != item["digest"]:
            inspect_files(files, expected_type=item["type"])
        with TemporaryDirectory(prefix="ok-ap-") as temp:
            copy = Path(temp) / folder.name
            write_files(copy, files)
            yield copy / "meta.py"
    finally:
        lease.unlock()


def _recover(state: dict) -> None:
    """The atomic state write is the commit point. All paths derive from our UUIDs."""
    tx = json.loads(JOURNAL.read_text(encoding="utf-8"))
    target = destination(tx["type"], tx["key"])
    staging = WORKSHOP_DIR / str(UUID(tx["id"]))
    old, new = staging / "old", staging / "new"
    require_plain(target.parent)
    if staging.exists():
        require_plain(staging)
    if state.get("committed") == tx["id"]:
        if tx["remove"] and tx["type"] == "combat":
            from src.combat.registry import select_plan, selected_plan

            if selected_plan().casefold() == target.name:
                select_plan("")
        if tx["preserve"] and old.exists():
            BACKUPS.mkdir(exist_ok=True)
            require_plain(BACKUPS)
            old.rename(BACKUPS / f"{target.name}-{tx['id']}")
    elif old.exists() or not tx["had_target"]:
        if target.exists():
            require_plain(target)
            target.rename(new)
        if old.exists():
            old.rename(target)
    if staging.exists():
        shutil.rmtree(staging)
    JOURNAL.unlink()


def replace(state: dict, key: str, kind: str, files: dict[str, bytes] | None, *, expected: str | None) -> None:
    """Commit the caller's new state and directory together. Called with locked_state held."""
    ensure_idle(key)
    target = destination(kind, key)
    target.parent.mkdir(parents=True, exist_ok=True)
    require_plain(target.parent)
    if target.exists():
        require_plain(target)
    tx = {
        "id": str(uuid4()),
        "key": key,
        "type": kind,
        "remove": files is None,
        "had_target": target.exists(),
        "preserve": expected is None,
    }
    staging = WORKSHOP_DIR / tx["id"]
    staging.mkdir()
    try:
        if files is not None:
            write_files(staging / "new", {**files, MARKER: key.encode("ascii")})
        atomic_write(JOURNAL, json.dumps(tx).encode())
    except BaseException:
        shutil.rmtree(staging)
        raise
    try:
        if tx["had_target"]:
            target.rename(staging / "old")
            # Recheck after the rename so an edit during staging cannot be discarded.
            if expected is not None and digest(_read_folder(staging / "old", key)) != expected:
                raise error(MODIFIED)
        if files is not None:
            (staging / "new").rename(target)
        state["committed"] = tx["id"]
        save(state)
    finally:
        _recover(_read())
