from __future__ import annotations

import copy
import json
import os
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from ok.util.file import ensure_dir_for_file, get_relative_path
from PySide6.QtCore import QLockFile

from src.core.user_data import ACCOUNT_OVERRIDES_FILE

if TYPE_CHECKING:
    from src.core.base_game_task import TaskConfigValue


class AccountRegistryEntry(TypedDict):
    username: str


type TaskOverrideMap = dict[str, TaskConfigValue]
type AccountTaskOverrides = dict[str, TaskOverrideMap]


class AccountOverridesStore(TypedDict):
    account_registry: dict[str, AccountRegistryEntry]
    inactive_account_ids: dict[str, str]
    accounts: dict[str, AccountTaskOverrides]


class UnregisteredAccountError(ValueError):
    """No current registration exists for this account."""


class AccountSyncSummary(TypedDict):
    total_valid: int
    invalid_count: int
    reused_count: int
    created_count: int


class _Unset:
    pass


_UNSET = _Unset()
_STORE_PATH = get_relative_path(ACCOUNT_OVERRIDES_FILE)
_LOCK = threading.Lock()
_CACHE_MTIME: float | _Unset | None = _UNSET
_EMPTY_STORE: AccountOverridesStore = {
    "account_registry": {},
    "inactive_account_ids": {},
    "accounts": {},
}
_CACHE_DATA: AccountOverridesStore = copy.deepcopy(_EMPTY_STORE)


def get_store_path() -> str:
    return _STORE_PATH


def _new_store() -> AccountOverridesStore:
    return copy.deepcopy(_EMPTY_STORE)


def _backup_corrupt_store() -> str:
    default_path = f"{_STORE_PATH}.corrupt"
    backup_path = Path(default_path)
    try:
        # Reserve the name without overwriting another recovery copy.
        while True:
            try:
                backup_path.touch(exist_ok=False)
                break
            except FileExistsError:
                backup_path = Path(f"{default_path}-{uuid.uuid4().hex}")
        try:
            os.replace(_STORE_PATH, backup_path)
        except OSError:
            with suppress(OSError):
                backup_path.unlink()
            raise
    except OSError as exc:
        return f"备份失败（原文件：{_STORE_PATH}，备份目标：{backup_path}）：{exc}"
    return f"已备份到 {backup_path}"


def _load_store_json() -> tuple[dict[str, object], float]:
    current_mtime = os.path.getmtime(_STORE_PATH)
    try:
        with open(_STORE_PATH, encoding="utf-8-sig") as fp:
            data = json.load(fp, object_pairs_hook=_snapshot_fields)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        backup_status = _backup_corrupt_store()
        raise RuntimeError(f"账号覆盖配置文件损坏，{backup_status}，请修复后重启: {exc}") from exc
    if not isinstance(data, dict):
        backup_status = _backup_corrupt_store()
        raise RuntimeError(f"账号覆盖配置文件格式异常（顶层不是对象），{backup_status}")
    return data, current_mtime


@contextmanager
def _write_lock():
    """Serialize registry ID allocation and read-modify-write across app instances."""
    with _LOCK:
        ensure_dir_for_file(_STORE_PATH)
        lock = QLockFile(f"{_STORE_PATH}.lock")
        if not lock.tryLock(1000):
            raise BlockingIOError(_STORE_PATH)
        try:
            yield
        finally:
            lock.unlock()


def _atomic_write_json(data: AccountOverridesStore) -> float:
    ensure_dir_for_file(_STORE_PATH)
    tmp_path = f"{_STORE_PATH}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp_path, _STORE_PATH)
    return os.path.getmtime(_STORE_PATH)


def is_account_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"acc_[0-9a-f]{12}", value) is not None


def _valid_username(name: object) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and name == name.strip()
        and name.splitlines() == [name]
        and "," not in name
        and "，" not in name
        and not is_account_id(name)
    )


def _parse_names(text: str) -> tuple[list[str], int]:
    names: dict[str, None] = {}
    invalid_count = 0
    for raw in text.splitlines():
        if name := raw.strip():
            if _valid_username(name):
                names[name] = None
            else:
                invalid_count += 1
    return list(names), invalid_count


def _snapshot_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate account configuration field")
    return fields


def _normalize(data: object) -> AccountOverridesStore:
    if not isinstance(data, Mapping):
        raise TypeError("Account overrides must be a mapping")
    registry = data.get("account_registry", {})
    inactive = data.get("inactive_account_ids", {})
    accounts = data.get("accounts", {})
    if not all(isinstance(field, Mapping) for field in (registry, inactive, accounts)):
        raise ValueError("Invalid account registry")

    normalized = _new_store()
    names = set()
    for uid, entry in registry.items():
        name = entry.get("username", "") if isinstance(entry, Mapping) else ""
        if not is_account_id(uid) or not _valid_username(name):
            raise ValueError("Invalid account registration")
        normalized["account_registry"][uid] = {"username": name}
        names.add(name)

    known = set(registry)
    for name, uid in inactive.items():
        if not _valid_username(name) or not is_account_id(uid) or name in names or uid in known:
            raise ValueError("Conflicting account registration")
        normalized["inactive_account_ids"][name] = uid
        known.add(uid)

    # Overrides never create registrations. Keep removed accounts' settings under
    # the original ID so registering the same username again restores its data.
    for uid, tasks in accounts.items():
        if uid not in known or not isinstance(tasks, Mapping):
            continue
        overrides = {
            task: dict(values)
            for task, values in tasks.items()
            if isinstance(task, str) and task and isinstance(values, Mapping)
        }
        if overrides:
            normalized["accounts"][uid] = overrides
    return normalized


def resolve_registered_account(account: str, data: AccountOverridesStore) -> str:
    """An ID or its unique current username can identify a registered account."""
    if not isinstance(account, str):
        raise ValueError("Invalid account identifier")
    key = account.strip()
    registry = data["account_registry"]
    if is_account_id(key):
        if key not in registry:
            raise UnregisteredAccountError("Account is not registered")
        name = registry[key]["username"]
    else:
        name = key
    matches = [uid for uid, entry in registry.items() if entry["username"] == name]
    if not matches:
        raise UnregisteredAccountError("Account is not registered")
    if len(matches) != 1 or not is_account_id(matches[0]) or not _valid_username(name):
        raise ValueError("Ambiguous or invalid account registration")
    return matches[0]


def read_account_snapshot(path: str | Path | None = None) -> AccountOverridesStore:
    """Read a fresh snapshot without writes, recovery, caching or allocating IDs."""
    with _LOCK:
        try:
            with open(_STORE_PATH if path is None else path, encoding="utf-8-sig") as fp:
                raw = json.load(fp, object_pairs_hook=_snapshot_fields)
        except FileNotFoundError:
            return _new_store()
    if not isinstance(raw, dict):
        raise ValueError("Invalid account registry")
    return _normalize(raw)


def account_names(data: AccountOverridesStore) -> dict[str, str]:
    """Return selectable IDs and names in the order saved on the account page."""
    names = {}
    for uid, entry in data["account_registry"].items():
        with suppress(ValueError):
            names[resolve_registered_account(uid, data)] = entry["username"]
    return names


def registered_accounts(path: str | Path | None = None) -> dict[str, str]:
    return account_names(read_account_snapshot(path))


def _register(data: AccountOverridesStore, name: str) -> str:
    uid = data["inactive_account_ids"].pop(name, None)
    if uid is None:
        used = set(data["account_registry"]).union(data["inactive_account_ids"].values())
        while (uid := f"acc_{uuid.uuid4().hex[:12]}") in used:
            pass
    data["account_registry"][uid] = {"username": name}
    return uid


def load_overrides(force: bool = False) -> AccountOverridesStore:
    global _CACHE_MTIME
    global _CACHE_DATA

    with _LOCK:
        if os.path.exists(_STORE_PATH):
            current_mtime: float | None = os.path.getmtime(_STORE_PATH)
        else:
            current_mtime = None

        if not force and current_mtime == _CACHE_MTIME:
            return copy.deepcopy(_CACHE_DATA)

        if current_mtime is None:
            normalized = _new_store()
        else:
            raw_data, current_mtime = _load_store_json()
            normalized = _normalize(raw_data)

        _CACHE_DATA = normalized
        _CACHE_MTIME = current_mtime
        return copy.deepcopy(normalized)


def save_overrides(data: AccountOverridesStore | Mapping[str, object]) -> AccountOverridesStore:
    global _CACHE_MTIME
    global _CACHE_DATA

    normalized = _normalize(data)

    with _write_lock():
        _CACHE_MTIME = _atomic_write_json(normalized)
        _CACHE_DATA = normalized

    return copy.deepcopy(normalized)


def update_overrides(updater: Callable[[AccountOverridesStore], AccountOverridesStore]) -> AccountOverridesStore:
    global _CACHE_MTIME
    global _CACHE_DATA

    with _write_lock():
        if os.path.exists(_STORE_PATH):
            raw_current, current_mtime = _load_store_json()
            current = _normalize(raw_current)
        else:
            current_mtime = None
            current = _new_store()

        updated = _normalize(updater(copy.deepcopy(current)))
        if updated != current or list(updated["account_registry"]) != list(current["account_registry"]):
            current_mtime = _atomic_write_json(updated)

        _CACHE_DATA = updated
        _CACHE_MTIME = current_mtime
        return copy.deepcopy(updated)


def sync_account_list_text(text: str) -> AccountSyncSummary:
    """Replace the ordered roster in one write, keeping IDs for exact re-registration."""
    names, invalid_count = _parse_names(text)
    summary: AccountSyncSummary = {
        "total_valid": len(names),
        "invalid_count": invalid_count,
        "reused_count": 0,
        "created_count": 0,
    }

    def apply(data: AccountOverridesStore) -> AccountOverridesStore:
        inactive = data["inactive_account_ids"]
        for uid, entry in data["account_registry"].items():
            if entry["username"] in inactive:
                raise ValueError("Ambiguous account registration")
            inactive[entry["username"]] = uid
        data["account_registry"].clear()
        for name in names:
            if name in inactive:
                summary["reused_count"] += 1
            else:
                summary["created_count"] += 1
            _register(data, name)
        return data

    update_overrides(apply)
    return summary


def resolve_account_id(username: str, create_if_missing: bool = False) -> str:
    """Lookup by current username. Only an explicit registration request can allocate an ID."""
    name = username.strip()
    if not _valid_username(name):
        return ""
    if not create_if_missing:
        try:
            return resolve_registered_account(name, read_account_snapshot())
        except UnregisteredAccountError:
            return ""

    def apply(data: AccountOverridesStore) -> AccountOverridesStore:
        try:
            resolve_registered_account(name, data)
        except UnregisteredAccountError:
            _register(data, name)
        return data

    return resolve_registered_account(name, update_overrides(apply))


def account_label(key: str) -> str:
    """Display the current username without storing it in a queue snapshot."""
    entry = load_overrides()["account_registry"].get(key) if key else None
    return entry["username"] if entry else key


def get_account_task_overrides(account: str, task_name: str) -> TaskOverrideMap:
    if not account or not task_name:
        return {}
    data = load_overrides()
    try:
        uid = resolve_registered_account(account, data)
    except UnregisteredAccountError:
        return {}
    return data["accounts"].get(uid, {}).get(task_name, {})


def set_account_task_overrides(account: str, task_name: str, values: Mapping[str, TaskConfigValue]) -> None:
    if not account or not task_name:
        return

    def apply(data: AccountOverridesStore) -> AccountOverridesStore:
        uid = resolve_registered_account(account, data)
        accounts = data["accounts"]
        task_map = accounts.setdefault(uid, {})
        if values:
            task_map[task_name] = dict(values)
        else:
            task_map.pop(task_name, None)
        if not task_map:
            accounts.pop(uid, None)
        return data

    update_overrides(apply)


def remove_account_task_overrides(account: str, task_name: str) -> None:
    set_account_task_overrides(account, task_name, {})
