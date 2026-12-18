"""Storage for named task queue configurations."""

import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


def read_plans(path):
    try:
        plans = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(plans, dict) or any(not name.strip() or name != name.strip() for name in plans):
        raise ValueError("Invalid plan names")
    return plans


def plan_names(path):
    return sorted(read_plans(path), key=str.casefold)


@contextmanager
def write_lock(path):
    """Keep read-only plan and timing queries independent of the Qt runtime."""
    from PySide6.QtCore import QLockFile

    path.parent.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(path) + ".lock")
    if not lock.tryLock(0):
        raise OSError(str(lock.error()))
    try:
        yield
    finally:
        lock.unlock()


def save_plan(path, name, plan, *, overwrite=False, matches=None):
    """Return False on a name collision or a stale version checked inside the writer lock."""
    name = name.strip()
    if not name:
        raise ValueError("Missing plan name")
    with write_lock(path):
        plans = read_plans(path)
        if name in plans and not overwrite:
            return False
        if matches is not None and not matches(plans.get(name)):
            return False
        plans[name] = plan
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(plans, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                stream.write("\n")
            os.replace(temporary, path)
            return True
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
