"""Built-in actions shared by the editors, workshop, queue and execution hosts."""

import ast
import hashlib
import stat
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType


@dataclass(frozen=True)
class Strategy:
    name: str
    load: Callable[[], type]
    retry_safe: bool
    may_kill_special_kibo: bool

    @property
    def scheduler(self) -> type:
        # Looking up labels or risk never imports game or user code.
        return self.load()


def _shiny():
    from src.route.shiny_scheduler import ShinyScheduler

    return ShinyScheduler


def _collect():
    from src.route.collect_scheduler import CollectScheduler

    return CollectScheduler


def _patrol():
    from src.patrol.scheduler import PatrolScheduler

    return PatrolScheduler


ROUTE_STRATEGIES = MappingProxyType(
    {
        "shiny": Strategy("刷闪", _shiny, retry_safe=True, may_kill_special_kibo=True),
        "collect": Strategy("收集", _collect, retry_safe=True, may_kill_special_kibo=False),
    }
)
PATROL_STRATEGY = Strategy("巡游", _patrol, retry_safe=True, may_kill_special_kibo=False)


def builtin_strategy(kind: str, type_id: str = "") -> Strategy:
    if kind == "patrol" and type_id == "":
        return PATROL_STRATEGY
    if kind == "route" and isinstance(type_id, str) and type_id in ROUTE_STRATEGIES:
        return ROUTE_STRATEGIES[type_id]
    raise ValueError("Unknown built-in route or patrol strategy")


def strategy_identity(kind: str, source: Path, scripted: bool, *, type_id: str = "") -> str:
    """Identify the behavior a retry was granted for, independent of temporary install paths."""
    if not scripted:
        builtin_strategy(kind, type_id)
        return f"builtin/{kind}/{type_id}"
    # A relative import may happen only after moving to the next waypoint. Cover all
    # source files, without hashing recordings, importing the package or following links.
    digest = hashlib.sha256()
    pending = [source]
    while pending:
        for path in sorted(pending.pop().iterdir()):
            if path.is_symlink() or path.is_junction():
                continue
            if path.is_dir():
                if path.name != "__pycache__":
                    pending.append(path)
            elif path.suffix.lower() == ".py" and path.is_file():
                digest.update(path.relative_to(source).as_posix().encode("utf-8") + b"\0")
                with path.open("rb") as stream:
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
    return f"script/{kind}/{type_id}/{digest.hexdigest()}"


def _body(source: str) -> str:
    tree = ast.parse(source)
    if ast.get_docstring(tree) is not None:
        del tree.body[0]
    return ast.dump(tree)


# Keep these historical definitions independent of future changes to built-in defaults.
# A user-defined subclass, additional statement or changed calibration is a custom script.
_SHINY_ONLY = """from src.route.shiny_scheduler import ShinyScheduler
META = {"shiny": {"name": "刷闪", "scheduler": ShinyScheduler}}
"""
_HISTORICAL = {
    "route": {
        _body(_SHINY_ONLY),
        _body("from src.route import DefaultScheduler\n" + _SHINY_ONLY),
        _body("""from src.route.collect_scheduler import CollectScheduler
from src.route.shiny_scheduler import ShinyScheduler
META = {
    "shiny": {"name": "刷闪", "scheduler": ShinyScheduler},
    "collect": {"name": "收集", "scheduler": CollectScheduler},
}
"""),
    },
    "patrol": {
        _body("""from src.patrol import PatrolScheduler
class MyPatrol(PatrolScheduler):
    launch_height = 12
    ascent_speed = 8
    descent_speed = 8
    cruise_speed = 12
    switch_interval = 1.5
META = {"name": "巡游", "scheduler": MyPatrol}
"""),
    },
}


def legacy_template(kind: str, source: bytes) -> bool:
    """Recognize only shipped template bodies, without importing packages or running code."""
    if kind not in _HISTORICAL or len(source) > 8192:
        return False
    return _known_body(kind, source)


@lru_cache(maxsize=32)
def _known_body(kind: str, source: bytes) -> bool:
    try:
        return _body(source.decode("utf-8-sig")) in _HISTORICAL[kind]
    except (UnicodeError, ValueError, SyntaxError, RecursionError):
        return False


def uses_builtin(kind: str, folder: Path, *, managed: bool | None = None) -> bool:
    """Read-only classification. Installed Python files always require workshop approval."""
    if kind not in _HISTORICAL:
        raise ValueError("Expected route or patrol")
    if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
        raise ValueError("Invalid strategy directory")
    path = folder / "meta.py"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise ValueError("Invalid strategy file")
    if managed is None:
        from src.workshop import store

        managed = store.managed(folder)
    return not managed and info.st_size <= 8192 and legacy_template(kind, path.read_bytes())
