"""Read-only wake discovery for the desktop bridge and its offline helper."""

import json
import math
import sys
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

from src.core.user_data import ACCOUNT_OVERRIDES_FILE, QUEUE_PLANS_V2_FILE, QUEUE_TIMING_FILE
from src.super_queue.model import Member, Plan, digest, number
from src.super_queue.scheduler import History
from src.super_queue.store import plan_revision, read_timing, saved_plans, timing_history


def _account_id(account: str, path: Path) -> str | None:
    """Match an unambiguous registered ID or current username without loading the desktop account store."""
    key = account.strip()
    if not key:
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    registry = data.get("account_registry") if isinstance(data, dict) else None
    if not isinstance(registry, dict):
        return None
    matched = None
    for uid, entry in registry.items():
        if isinstance(entry, str):
            entry = {"username": entry}
        if not isinstance(entry, dict) or not uid.strip():
            continue
        name = entry.get("username")
        aliases = entry.get("aliases", [])
        if not isinstance(name, str) or not name.strip() or not isinstance(aliases, list):
            continue
        if key in (uid.strip(), name.strip()):
            if matched is not None:
                return None
            matched = uid.strip()
        elif key in aliases:
            return None  # An old alias is not a trusted binding for unattended login.
    return matched


def _single_account(member: Member) -> bool:
    for row in (member, *member.children):
        if row is not member and not row.enabled:
            continue
        settings = row.options.get("settings", {})
        if not isinstance(settings, dict) or row.options.get("多账户模式") or settings.get("多账户模式"):
            return False
    return True


def wake_account(plan: Plan, member: Member, *, accounts_path: Path | None = None) -> str | None:
    """The empty string means the current session. None means unattended execution is unsafe."""
    return _account_id(plan.account, accounts_path or ACCOUNT_OVERRIDES_FILE) if _single_account(member) else None


def scheduled_slots(
    member: Member, history: History, now: float, offset: int | None = None, *, wake: bool = False
) -> tuple[float | None, float | None]:
    """Latest eligible occurrence and the next future one. Ignore any earlier backlog."""
    rule = member.schedule
    if not member.enabled or rule is None or (wake and not rule.wake):
        return None, None
    after = max(history.last_slot, rule.wake_since if wake and rule.wake_since else -1)
    ready = history.eligible_at(member)
    due, upcoming = rule.window(now, offset)
    if due is not None and (due <= after or rule.is_late(now, due) or now < ready):
        due = None
    # Calendar occurrences are whole seconds. Jump over clock rollback and
    # long cooldowns without iterating through minute- or second-scale slots.
    threshold = max(after, math.ceil(ready) - 1)
    if upcoming is not None and upcoming <= threshold:
        _, upcoming = rule.window(threshold, offset)
    return due, upcoming


def _batches(now, *, path, timing_path, accounts_path):
    if not number(now):
        raise ValueError("Invalid time")
    plans = [p for _, p in saved_plans(path or QUEUE_PLANS_V2_FILE)]
    ids = Counter(p.id for p in plans)
    records = read_timing(timing_path or QUEUE_TIMING_FILE)
    for plan in plans:
        if ids[plan.id] != 1:
            continue
        rows = [m for m in plan.members if m.enabled and m.schedule and m.schedule.wake and _single_account(m)]
        if not rows:
            continue
        account = _account_id(plan.account, accounts_path or ACCOUNT_OVERRIDES_FILE)
        if account is None:
            continue
        keyed = replace(plan, account=account)
        revision = plan_revision(plan)
        batches = {}
        for row in rows:
            rule = row.schedule
            if rule is None:
                continue
            history = timing_history(keyed, row, records)
            for slot in scheduled_slots(row, history, now, plan.offset, wake=True):
                if slot is None:
                    continue
                # A newer occurrence supersedes this one even if its grace has not expired.
                _, following = rule.window(slot, plan.offset)
                expires = slot + rule.grace + 1
                if following is not None:
                    expires = min(expires, following)
                batches.setdefault(slot, {})[row.id] = expires
        for slot, expiry in batches.items():
            token = digest(["wake", revision, account, slot])
            yield plan, slot, token, expiry


def next_wakes(
    now: float, *, path: Path | None = None, timing_path: Path | None = None, accounts_path: Path | None = None
) -> list[dict]:
    """Only the opaque trigger and its half-open window may cross the offline boundary."""
    batches = _batches(now, path=path, timing_path=timing_path, accounts_path=accounts_path)
    return sorted(
        ({"token": token, "due": slot, "expires": max(expiry.values())} for _, slot, token, expiry in batches),
        key=lambda row: row["due"],  # Preserve saved plan order for simultaneous triggers.
    )


def resolve_wake(
    token: str,
    now: float,
    *,
    path: Path | None = None,
    timing_path: Path | None = None,
    accounts_path: Path | None = None,
) -> tuple[Plan, dict[str, float]] | None:
    """Re-read the saved plan and timing records. Never accept a task or timestamp from the caller."""
    batches = _batches(now, path=path, timing_path=timing_path, accounts_path=accounts_path)
    for plan, slot, current, expiry in batches:
        if current == token and slot <= now:
            return plan, dict.fromkeys(expiry, slot)
    return None


def main() -> int:
    if sys.argv[1:] != ["--next"]:
        print("Usage: python -m src.super_queue.wake --next", file=sys.stderr)
        return 2
    try:
        wakes = next_wakes(time.time())
        print(json.dumps({"protocol": 2, "wakes": wakes}, separators=(",", ":"), allow_nan=False))
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        print("Unable to read wake schedules", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
