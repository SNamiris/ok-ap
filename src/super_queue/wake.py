"""Read-only wake discovery for the desktop bridge and its offline helper."""

import json
import math
import sys
import time
from collections import Counter
from pathlib import Path

from src.account.session import session_account
from src.core.user_data import QUEUE_PLANS_FILE, QUEUE_TIMING_FILE
from src.super_queue.model import Member, Plan, digest, number
from src.super_queue.scheduler import History
from src.super_queue.store import plan_revision, read_timing, saved_plans, timing_history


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


def _batches(now, *, path, timing_path, account_id=""):
    if not number(now):
        raise ValueError("Invalid time")
    plans = [p for _, p in saved_plans(path or QUEUE_PLANS_FILE)]
    ids = Counter(p.id for p in plans)
    records = read_timing(timing_path or QUEUE_TIMING_FILE)
    for plan in plans:
        if ids[plan.id] != 1:
            continue
        batches = {}
        for row in plan.members:
            rule = row.schedule
            if not row.enabled or rule is None or not rule.wake:
                continue
            history = timing_history(plan, row, records, account_id=account_id)
            for slot in scheduled_slots(row, history, now, plan.offset, wake=True):
                if slot is None:
                    continue
                # A newer occurrence supersedes this one even if its grace has not expired.
                _, following = rule.window(slot, plan.offset)
                expires = slot + rule.grace + 1
                if following is not None:
                    expires = min(expires, following)
                batches.setdefault(slot, {})[row.id] = expires
        if not batches:
            continue
        # Each saved plan emits one token per slot, independent of any batch that references it.
        revision = plan_revision(plan)
        for slot, expiry in batches.items():
            token = digest(["wake", revision, slot])
            yield plan, slot, token, expiry


def next_wakes(now: float, *, path: Path | None = None, timing_path: Path | None = None) -> list[dict]:
    """Only the opaque trigger and its half-open window may cross the offline boundary."""
    batches = _batches(now, path=path, timing_path=timing_path)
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
    owner=None,
) -> tuple[Plan, dict[str, float]] | None:
    """Recheck the saved occurrence against the current session before dispatch."""
    batches = _batches(now, path=path, timing_path=timing_path, account_id=session_account(owner))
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
