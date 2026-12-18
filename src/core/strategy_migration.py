"""Back up and retire unmodified local route/patrol templates. Never import user packages."""

import argparse
import hashlib
import json
import os
import stat
import sys
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from src.core.queue_plans import write_lock
from src.core.strategies import builtin_strategy, legacy_template
from src.core.user_data import USER_DATA
from src.workshop.store import managed

BACKUPS = "strategy_backups"


@dataclass
class MigrationReport:
    eligible: int = 0
    migrated: int = 0
    restored: int = 0
    skipped: int = 0
    errors: int = 0


def _plain(path: Path, *, directory=False) -> bool:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _directories(path: Path) -> bool:
    # Check each existing component before creating a backup or restoring an executable.
    return all(not os.path.lexists(p) or _plain(p, directory=True) for p in (*reversed(path.parents), path))


def _local(folder: Path) -> bool:
    if not _directories(folder) or os.path.lexists(folder / "manifest.json") or managed(folder):
        return False
    pending = [folder]
    while pending:
        for path in pending.pop().iterdir():
            if path.is_dir():
                if not _plain(path, directory=True):
                    return False
                pending.append(path)
            elif not _plain(path) or (path.suffix.lower() in (".py", ".pyw", ".pyd") and path != folder / "meta.py"):
                return False
    return True


def _manifest(folder: Path) -> bytes:
    """Reuse the normal data readers. They neither load the script nor create a missing one."""
    kind = folder.parent.name
    data = (folder / f"{kind}.json").read_bytes()
    if kind == "route":
        from src.route.store import RouteStore

        route = RouteStore(folder.parent).load(folder.name, initialize_meta=False)
        builtin_strategy(kind, route.type_id)
    else:
        from src.patrol.store import Patrol

        Patrol.parse(folder, data)
    return data


def _publish(source: Path, destination: Path) -> None:
    """Publish a complete file without ever replacing an editor's concurrent save."""
    if os.name == "nt":
        source.rename(destination)  # Files on Windows cannot be renamed over existing files.
    else:
        os.link(source, destination)
        source.unlink()


def _write_new(destination: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except OSError:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        _publish(temp, destination)
    finally:
        temp.unlink(missing_ok=True)


def _backup_name(manifest: bytes, source: bytes) -> str:
    # Never restore a script onto a different recording that reused the same directory name.
    return hashlib.sha256(hashlib.sha256(manifest).digest() + source).hexdigest() + ".bak"


def _check(folder: Path, backup: Path, manifest: bytes, source: bytes) -> None:
    if not _directories(backup.parent) or not _plain(backup) or backup.read_bytes() != source:
        raise OSError("Template backup changed")
    if not _local(folder) or _manifest(folder) != manifest:
        raise OSError("Strategy data changed")


def _retire(folder: Path, backup: Path, manifest: bytes, source: bytes) -> None:
    meta = folder / "meta.py"
    if not os.path.lexists(backup):
        _write_new(backup, source)
    _check(folder, backup, manifest, source)
    if meta.read_bytes() != source:
        raise OSError("Template changed during backup")

    # Check the actual file moved, not just the name we inspected. An editor can have
    # replaced it in between. On conflict the moved file remains beside the backup.
    moved = backup.with_suffix(".pending")
    _publish(meta, moved)
    try:
        if not _plain(moved) or moved.read_bytes() != source:
            raise OSError("Template changed during migration")
    except OSError:
        _publish(moved, meta)
        raise
    moved.unlink()


def _restore(folder: Path, backup: Path, manifest: bytes, source: bytes) -> None:
    _check(folder, backup, manifest, source)
    meta = folder / "meta.py"
    moved = backup.with_suffix(".pending")
    if os.path.lexists(moved):
        # A power loss after moving the file may have left an unsaved edit here.
        if not _plain(moved) or moved.read_bytes() != source:
            raise OSError("Interrupted migration contains a different script")
        _publish(moved, meta)
    else:
        _write_new(meta, source)


def _process(folder: Path, mode: str, report: MigrationReport) -> None:
    kind = folder.parent.name
    meta = folder / "meta.py"
    archive = folder.parents[1] / BACKUPS / kind / folder.name
    restoring = mode == "restore"
    if restoring:
        if not _directories(archive) or not archive.is_dir():
            return
    elif not os.path.lexists(meta):
        return
    if not _local(folder) or not _directories(archive):
        report.skipped += 1
        return
    saved = list(archive.glob("*.bak"))
    if restoring:
        if os.path.lexists(meta) or len(saved) != 1 or not _plain(saved[0]):
            report.skipped += 1
            return
        path = saved[0]
    else:
        # The existence of a backup also records that a restored script should be left alone.
        if saved and mode == "startup":
            report.skipped += 1
            return
        path = meta

    if not _plain(path) or path.stat().st_size > 8192 or not legacy_template(kind, source := path.read_bytes()):
        report.skipped += 1
        return
    manifest = _manifest(folder)
    backup = archive / _backup_name(manifest, source)
    if saved and (saved != [backup] or not _plain(backup) or backup.read_bytes() != source):
        report.skipped += 1
        return
    report.eligible += 1
    if mode == "preview":
        return
    with write_lock(archive / "migration"):
        if not _directories(archive) or not _directories(folder):
            raise OSError("Strategy directory changed")
        if restoring:
            _restore(folder, backup, manifest, source)
            report.restored += 1
        else:
            _retire(folder, backup, manifest, source)
            report.migrated += 1


def _run(user_data: Path, mode: str) -> MigrationReport:
    report = MigrationReport()
    for kind in ("route", "patrol"):
        parent = Path(user_data).absolute() / kind
        try:
            if not _directories(parent) or not parent.is_dir():
                continue
            entries = list(parent.iterdir())
        except OSError:
            report.errors += 1
            continue
        for folder in entries:
            try:
                if _plain(folder, directory=True):
                    _process(folder, mode, report)
            except (ValueError, TypeError, KeyError, OverflowError, RecursionError, FileNotFoundError):
                report.skipped += 1
            except OSError:
                report.errors += 1
    return report


def migrate_defaults(user_data: Path = USER_DATA, *, reapply: bool = False) -> MigrationReport:
    """On startup leave previously restored templates in place until explicitly reapplied."""
    return _run(user_data, "apply" if reapply else "startup")


def preview_defaults(user_data: Path = USER_DATA) -> MigrationReport:
    return _run(user_data, "preview")


def restore_defaults(user_data: Path = USER_DATA) -> MigrationReport:
    return _run(user_data, "restore")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-data", type=Path, default=USER_DATA)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--apply", action="store_true", help="Migrate matching templates, including restored ones")
    actions.add_argument("--restore", action="store_true", help="Restore verified backups without overwriting files")
    args = parser.parse_args(argv)
    # The desktop data readers may initialize framework logging on first import.
    with redirect_stdout(sys.stderr):
        if args.apply:
            report = migrate_defaults(args.user_data, reapply=True)
        elif args.restore:
            report = restore_defaults(args.user_data)
        else:
            report = preview_defaults(args.user_data)
    print(json.dumps(asdict(report)))
    return int(bool(report.errors))


if __name__ == "__main__":
    raise SystemExit(main())
