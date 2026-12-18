"""Player-released shiny protection shared by the queue and background inputs."""

import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import TypeGuard
from uuid import uuid4

from src.core.strategies import builtin_strategy, uses_builtin
from src.core.user_data import PATROL_DIR, ROUTE_DIR, SHINY_HOLDS_FILE
from src.super_queue.model import Member
from src.workshop.store import atomic_write

logger = logging.getLogger(__name__)
_POLICIES = ("map", "risky", "stop")  # Never narrow an existing hold on a second sighting.
_SAFE_TASKS = {
    f"src.tasks.onetime.{target}"
    for target in (
        "claim_daily_task.ClaimDailyTask",
        "commission_daily_task.CommissionDailyTask",
        "daily_task.DailyTask",
        "home_daily_task.HomeDailyTask",
        "home_hatch_task.HomeHatchTask",
        "home_incubate_task.HomeIncubateTask",
        "home_inventory_task.HomeInventoryTask",
        "home_inventory_task.HomeProductionTask",
        "home_order_task.HomeOrderTask",
        "home_production_queue_task.HomeProductionQueueTask",
        "seed_shop_task.SeedShopTask",
        "chiyo_task.ChiyoTask",
    )
}


def _identity(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def resolve_guard_account(plan_account: str, owner=None) -> str:
    """Resolve an explicit launch once, without creating accounts or trusting arbitrary labels."""
    from src.account.store import load_overrides

    requested = _identity(plan_account)
    current = _identity(getattr(owner, "current_account_id", ""))
    if not (requested or current):
        return ""
    try:
        registry = load_overrides()["account_registry"]
    except (OSError, RuntimeError, ValueError):
        logger.exception("Cannot resolve the shiny protection account")
        return ""

    def resolve(key, *, bound=False):
        matches = {
            uid
            for uid, record in registry.items()
            if key in (uid, record["username"]) or key in record.get("aliases", ())
        }
        if bound and not matches:
            return key
        return next(iter(matches)) if len(matches) == 1 else ""

    # A verified account bound by the launching task is also valid for a temporary,
    # unregistered session. An unbound plan cannot supply that identity itself.
    if not current:
        return resolve(requested)
    verified = resolve(current, bound=True)
    return verified if not requested or requested == current or resolve(requested) == verified else ""


def active_account(task) -> str:
    """An explicitly unresolved launch must not fall through to the plan's display label."""
    resolved = getattr(task, "_guard_account", None)
    if isinstance(resolved, str):
        return _identity(resolved)
    return _identity(getattr(task, "current_account_id", ""))


def _valid_area(area: object) -> TypeGuard[int]:
    return type(area) is int and area > 0


@dataclass(frozen=True)
class ShinyHold:
    policy: str
    areas: frozenset[int] = frozenset()
    # A dialog opened before another sighting cannot dismiss the newer protection.
    token: str = field(default_factory=lambda: uuid4().hex)
    # Older records have no discovery time. Loading them must not manufacture one.
    timestamp: str | None = None


@dataclass(frozen=True)
class ActionRisk:
    may_kill_special_kibo: bool
    areas: frozenset[int] = frozenset()


def builtin_risk(kind: str, type_id: str = "", areas: Iterable[int] = ()) -> ActionRisk:
    """Use the registered implementation's risk, never a flag from the plan or the script."""
    try:
        strategy = builtin_strategy(kind, type_id)
    except ValueError:
        return ActionRisk(True)
    if not strategy.may_kill_special_kibo:
        return ActionRisk(False)
    destinations = tuple(areas)
    if not all(_valid_area(area) for area in destinations):
        return ActionRisk(True)
    return ActionRisk(True, frozenset(destinations))


def action_risk(member: Member) -> ActionRisk:
    """Classify by trusted implementation. A copied script can reuse any type ID."""
    if member.kind == "task":
        return ActionRisk(member.target not in _SAFE_TASKS)
    if member.kind not in ("route", "patrol"):
        return ActionRisk(member.kind not in ("daily_step", "difficulty", "order", "production", "replenish"))

    # Read only the manifest. Selection must never import a script or load every recorded segment.
    folder = (ROUTE_DIR if member.kind == "route" else PATROL_DIR) / member.target
    try:
        if not uses_builtin(member.kind, folder):
            return ActionRisk(True)
        manifest = folder / f"{member.kind}.json"
        if manifest.is_symlink() or manifest.is_junction():
            return ActionRisk(True)
        data = json.loads(manifest.read_bytes())
        version = 3 if member.kind == "route" else 1
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != version:
            return ActionRisk(True)
        if "subroutes" in data and ("area" in data or not isinstance(data["subroutes"], list)):
            return ActionRisk(True)
        areas = [item["area"] for item in data.get("subroutes", (data,))]
        if not areas or not all(_valid_area(area) for area in areas):
            return ActionRisk(True)
        return builtin_risk(member.kind, data.get("type", ""), areas)
    except (OSError, KeyError, TypeError, ValueError, SyntaxError, RecursionError):
        return ActionRisk(True)


def _parse(data: dict) -> dict[str, ShinyHold]:
    if (
        not isinstance(data, dict)
        or type(data.get("version")) is not int
        or data["version"] != 1
        or not isinstance(data.get("accounts"), dict)
    ):
        raise ValueError("Invalid shiny hold file")
    result = {}
    for account, item in data["accounts"].items():
        if account != account.strip() or not isinstance(item, dict):
            raise ValueError("Invalid shiny hold owner")
        policy, areas, token = item["policy"], item["areas"], item["token"]
        if (
            policy not in _POLICIES
            or not isinstance(areas, list)
            or not all(_valid_area(area) for area in areas)
            or (policy != "stop" and (not account or not areas))
            or not isinstance(token, str)
            or not token
        ):
            raise ValueError("Invalid shiny hold")
        when = item.get("timestamp")
        if when is not None:
            when = datetime.fromisoformat(when).isoformat(timespec="seconds")
        result[account] = ShinyHold(policy, frozenset(areas), token, when)
    return result


class ShinyGuard:
    """One shared instance. Readers on keyboard and frame callbacks must never poll the disk."""

    def __init__(self, path: Path = SHINY_HOLDS_FILE):
        self.path = path
        self._lock = RLock()
        self._data: dict[str, ShinyHold] | None = None
        self._clear_listeners: set[Callable[[str, ShinyHold], None]] = set()

    def _read(self) -> dict[str, ShinyHold]:
        if self._data is None:
            try:
                self._data = _parse(json.loads(self.path.read_bytes()))
            except FileNotFoundError:
                self._data = {}
            except (OSError, KeyError, TypeError, ValueError, RecursionError):
                logger.exception("Cannot read shiny protection. Stopping automation until manual release")
                self._data = {"": ShinyHold("stop")}
        return self._data

    def _save(self, data: dict[str, ShinyHold]) -> None:
        accounts = {
            owner: {
                "policy": hold.policy,
                "areas": sorted(hold.areas),
                "token": hold.token,
                "timestamp": hold.timestamp,
            }
            for owner, hold in data.items()
        }
        atomic_write(self.path, json.dumps({"version": 1, "accounts": accounts}, ensure_ascii=False).encode())
        self._data = data

    def holds(self) -> dict[str, ShinyHold]:
        with self._lock:
            return self._read().copy()

    def on_clear(self, callback: Callable[[str, ShinyHold], None]) -> Callable[[], None]:
        """Subscribe to successful releases from either the desktop or the local bridge."""
        with self._lock:
            self._clear_listeners.add(callback)

        def disconnect():
            with self._lock:
                self._clear_listeners.discard(callback)

        return disconnect

    def protect(self, account: str, policy: str, area_id: int | None, *, released: bool = True) -> ShinyHold:
        account = _identity(account)
        areas = frozenset((area_id,)) if _valid_area(area_id) else frozenset()
        if not account or not areas or released is not True or policy not in _POLICIES:
            policy = "stop"
        with self._lock:
            data = self._read().copy()
            if previous := data.get(account):
                policy = max(previous.policy, policy, key=_POLICIES.index)
                areas |= previous.areas
            when = datetime.now().astimezone().isoformat(timespec="seconds")
            hold = ShinyHold(policy, areas, timestamp=when)
            data[account] = hold
            try:
                self._save(data)
            except OSError:
                # The player must still get control even on a read-only installation.
                logger.exception("Unable to persist shiny protection. Stopping automation")
                hold = data[account] = ShinyHold("stop", areas, timestamp=when)
                self._data = data
            return data.get("", hold)

    def clear(self, account: str, *, expected: ShinyHold | None = None) -> bool:
        """Clear exactly the account the player selected. The empty key is an explicit global hold."""
        if not isinstance(account, str) or account != account.strip():
            return False
        with self._lock:
            data = self._read().copy()
            if account not in data or (expected is not None and data[account] != expected):
                return False
            removed = data.pop(account)
            self._save(data)
            listeners = tuple(self._clear_listeners)
        for callback in listeners:
            try:
                callback(account, removed)
            except Exception:
                logger.exception("Could not report shiny protection release")
        return True

    def _hold(self, account: str) -> ShinyHold | None:
        with self._lock:
            data = self._read()
            if data and not _identity(account):
                # Do not assume an unbound task belongs to a safe account.
                return _UNKNOWN_ACCOUNT
            return data.get("") or data.get(_identity(account))

    def protected(self, account: str) -> bool:
        return self._hold(account) is not None

    def stopped(self, account: str) -> bool:
        hold = self._hold(account)
        return bool(hold and hold.policy == "stop")

    def blocks(self, account: str, member: Member) -> bool:
        hold = self._hold(account)
        if not hold:
            return False
        if hold.policy == "stop":
            return True
        if member.kind == "group":
            return all(self.blocks(account, action) for action in member.children)
        return self.blocks_risk(account, action_risk(member))

    def blocks_risk(self, account: str, risk: ActionRisk) -> bool:
        hold = self._hold(account)
        if not hold:
            return False
        if hold.policy == "stop":
            return True
        if not risk.may_kill_special_kibo:
            return False
        return hold.policy == "risky" or not risk.areas or not risk.areas.isdisjoint(hold.areas)

    def frozen(self, account: str, members: Iterable[Member]) -> frozenset[str]:
        if not self.protected(account):
            return frozenset()
        return frozenset(
            action.id
            for member in members
            for action in (member.children if member.kind == "group" else (member,))
            if self.blocks(account, action)
        )


_UNKNOWN_ACCOUNT = ShinyHold("stop")
shiny_guard = ShinyGuard()


def check_strategy(task, kind: str, scripted: bool, *, type_id: str = "", areas: Iterable[int] = ()) -> None:
    """Recheck the actual selection after startup and before executing any custom code."""
    account = active_account(task)
    if not shiny_guard.protected(account):
        return
    risk = ActionRisk(True) if scripted else builtin_risk(kind, type_id, areas)
    if shiny_guard.blocks_risk(account, risk):
        from src.tasks.queue_members import ReviewRequired

        raise ReviewRequired(task.tr("请先解除闪光保护。"))


def background_blocked(task, *, dangerous: bool = False) -> bool:
    """Background combat has no confirmed destination, so every local hold applies to it."""
    current = getattr(getattr(task, "executor", None), "current_task", None)
    account = active_account(current) or active_account(task)
    return shiny_guard.protected(account) if dangerous else shiny_guard.stopped(account)
