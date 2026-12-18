"""Install verified releases or local ZIPs. Only an explicit review grants execution trust."""

import hashlib
import re
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from src.workshop import store
from src.workshop.package import MAX_ARCHIVE, inspect_files, read_package, require_plain


def _archive(sha256: str) -> Path:
    if not re.fullmatch("[a-f0-9]{64}", sha256):
        raise ValueError("Invalid stored package hash")
    return store.PACKAGES / (sha256 + ".zip")


def _versions(state):
    for item in state["items"].values():
        yield item
        yield from item["history"]


def _cleanup(state):
    if not store.PACKAGES.exists():
        return
    require_plain(store.PACKAGES)
    keep = {version["sha256"] for version in _versions(state)}
    for path in store.PACKAGES.glob("*.zip"):
        if re.fullmatch("[a-f0-9]{64}", path.stem) and path.stem not in keep:
            # A reader may still have an archive open on Windows. Retry on the next change.
            with suppress(OSError):
                path.unlink(missing_ok=True)


def _previous(state, item):
    return next(
        (i for i in reversed(range(len(item["history"]))) if not store.revoked(state, item["history"][i])), None
    )


def _version_row(state, item):
    return {
        "origin": item.get("origin"),
        "work_id": item["work_id"],
        "version_id": item["version_id"],
        "version": item["manifest"]["version"],
        "revoked": store.revoked(state, item),
    }


def _row(state, key, item):
    path = store.destination(item["type"], key)
    _, digest, scripted = store.read_current(state, key, allow_damaged=True)
    version = _version_row(state, item)
    return {
        **version,
        "id": key,
        "type": item["type"],
        "name": item["manifest"]["name"],
        "manifest": item["manifest"],
        "directory": path.name,
        "path": path,
        "sha256": item["sha256"],
        "modified": digest != item["digest"],
        "scripted": scripted,
        "trusted": bool(scripted and digest and digest == item.get("trusted_digest") and not version["revoked"]),
        "can_rollback": _previous(state, item) is not None,
    }


def installed() -> list[dict]:
    with store.locked_state() as state:
        return [_row(state, key, item) for key, item in state["items"].items()]


def installed_versions(origin: str) -> list[dict]:
    """Read currently installed online versions without scanning package files or rollback history."""
    with store.locked_state() as state:
        return [
            _version_row(state, item)
            for item in state["items"].values()
            if item.get("origin") == origin and item["work_id"] is not None
        ]


def inspect_installed(key: str) -> dict:
    with store.locked_state() as state:
        item = state["items"][key]
        files, digest, _ = store.read_current(state, key)
        path = store.destination(item["type"], key)
    details = inspect_files(files, expected_type=item["type"])
    return {**details, "digest": digest, "sha256": item["sha256"], "path": path}


def set_trust(key: str, digest: str | None) -> None:
    """Approve only the snapshot shown in the source viewer, or withdraw approval."""
    with store.locked_state() as state:
        item = state["items"][key]
        if digest is None:
            item.pop("trusted_digest", None)
        else:
            if store.revoked(state, item):
                raise store.error(store.REVOKED)
            files, current, scripted = store.read_current(state, key)
            if current != digest:
                raise store.error(store.CHANGED)
            if not scripted:
                raise ValueError("Only packages containing Python code require approval")
            if digest != item["digest"]:
                inspect_files(files, expected_type=item["type"])
            item["trusted_digest"] = digest
        store.save(state)


def _release_ids(release, details, size):
    if release is None:
        return None, None
    # The network client verifies Ed25519. Bind the signed fields to the actual ZIP here too.
    manifest = details["manifest"]
    expected = {
        "sha256": details["sha256"],
        "file_size": size,
        "type": manifest["type"],
        "version": manifest["version"],
    }
    if any(release.get(key) != value for key, value in expected.items()):
        raise ValueError("Release does not match the package")
    ids = release.get("work_id"), release.get("version_id")
    if not all(type(number) is int and number > 0 for number in ids):
        raise ValueError("Invalid release identity")
    return ids


def _expected(state, key, preserve):
    item = state["items"][key]
    _, current, _ = store.read_current(state, key, allow_damaged=True)
    if current == item["digest"]:
        return item["digest"]
    if preserve:
        return None
    raise store.error(store.MODIFIED)


def install(data: bytes, release: dict | None = None, *, preserve=False) -> dict:
    details, files = read_package(data)
    manifest = details["manifest"]
    kind = manifest["type"]
    work_id, version_id = _release_ids(release, details, len(data))
    origin = release.get("origin") if release else None
    item = {
        "origin": origin,
        "work_id": work_id,
        "version_id": version_id,
        "manifest": manifest,
        "type": kind,
        "scripted": details["scripted"],
        "digest": store.digest(files),
        "sha256": details["sha256"],
        "history": [],
    }
    with store.locked_state() as state:
        if store.revoked(state, item):
            raise store.error(store.REVOKED)
        key = next(
            (
                key
                for key, old in state["items"].items()
                if work_id is not None and old["work_id"] == work_id and old.get("origin") == origin
            ),
            None,
        )
        expected = None
        if key is None:
            key = str(uuid4())
            if store.destination(kind, key).exists():
                raise FileExistsError(store.destination(kind, key))
        else:
            old = state["items"][key]
            if old["type"] != kind:
                raise ValueError("Work type cannot change")
            expected = _expected(state, key, preserve)
            item["history"] = old.pop("history")
            old.pop("trusted_digest", None)
            if old["sha256"] != item["sha256"]:
                item["history"].append(old)
        store.PACKAGES.mkdir(exist_ok=True)
        require_plain(store.PACKAGES)
        store.atomic_write(_archive(item["sha256"]), data)
        state["items"][key] = item
        store.replace(state, key, kind, files, expected=expected)
        _cleanup(state)
        return _row(state, key, item)


def rollback(key: str, *, preserve=False) -> dict:
    with store.locked_state() as state:
        current = state["items"][key]
        index = _previous(state, current)
        if index is None:
            raise ValueError("No available earlier version")
        item = current["history"][index]
        expected = _expected(state, key, preserve)
        archive = _archive(item["sha256"])
        require_plain(store.PACKAGES)
        require_plain(archive)
        with archive.open("rb") as stream:
            data = stream.read(MAX_ARCHIVE + 1)
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError("Stored package hash mismatch")
        details, files = read_package(data)
        if details["manifest"]["type"] != current["type"] or item["type"] != current["type"]:
            raise ValueError("Work type cannot change")
        item["scripted"] = details["scripted"]
        item["digest"] = store.digest(files)
        # History from an older installation may still include an approval.
        item.pop("trusted_digest", None)
        item["history"] = current["history"][:index]
        state["items"][key] = item
        store.replace(state, key, item["type"], files, expected=expected)
        _cleanup(state)
        return _row(state, key, item)


def uninstall(key: str, *, preserve=False) -> None:
    with store.locked_state() as state:
        expected = _expected(state, key, preserve)
        item = state["items"].pop(key)
        store.replace(state, key, item["type"], None, expected=expected)
        _cleanup(state)


def _online_versions(state, origin):
    return {
        (v["work_id"], v["version_id"]): v["sha256"]
        for v in _versions(state)
        if v["work_id"] is not None and v.get("origin") == origin
    }


def tracked_versions(origin: str | None = None) -> list[dict]:
    with store.locked_state() as state:
        pairs = set(_online_versions(state, origin))
        # Keep checking disabled works so a moderator can restore them even after uninstall.
        pairs.update(tuple(map(int, key.split("/"))) for key in state["revoked"].get(origin or "", {}))
        return [{"work_id": work, "version_id": version} for work, version in sorted(pairs)]


def apply_updates(items: list[dict], origin: str | None = None) -> None:
    """A revoked archive stays blocked offline, including re-imported copies and rollback history."""
    with store.locked_state() as state:
        known = _online_versions(state, origin)
        revoked = state["revoked"].setdefault(origin or "", {})
        for row in items:
            pair = row["work_id"], row["version_id"]
            key = f"{pair[0]}/{pair[1]}"
            if row["revoked"] is True and pair in known:
                revoked[key] = known[pair]
            elif row["revoked"] is False:
                revoked.pop(key, None)
        for item in state["items"].values():
            if store.revoked(state, item):
                item.pop("trusted_digest", None)
        store.save(state)
