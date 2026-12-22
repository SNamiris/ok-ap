"""Modular UI i18n catalog loader, validator, formatter, and pure-stdlib .mo compiler.

Source catalogs live under ``i18n_src/<module>.json`` (one JSON object per module):

    {
      "保存当前账号配置": {
        "zh_TW": "儲存目前帳號設定",
        "en_US": "Save Current Account Settings",
        "ja_JP": "現在のアカウント設定を保存",
        "ko_KR": "현재 계정 설정 저장"
      }
    }

``zh_CN`` defaults to the ``msgid`` key itself when omitted. Compiled GNU gettext
catalogs are emitted to ``i18n/<locale>/LC_MESSAGES/ok.mo`` for ok-script's runtime
``gettext.translation("ok", ...)``.
"""

from __future__ import annotations

import json
import os
import struct
import threading
from collections import Counter
from pathlib import Path
from string import Formatter

DEFAULT_LOCALE = "zh_CN"
NON_DEFAULT_LOCALES = ("zh_TW", "en_US", "ja_JP", "ko_KR")
SUPPORTED_LOCALES = (DEFAULT_LOCALE, *NON_DEFAULT_LOCALES)
_SUPPORTED_LOCALE_SET = frozenset(SUPPORTED_LOCALES)

REPO_ROOT = Path(__file__).resolve().parents[2]
I18N_SRC_DIR = REPO_ROOT / "i18n_src"
I18N_OUT_DIR = REPO_ROOT / "i18n"
GAME_TEXT_MODULE = "game_text"

type _Entries = dict[str, dict[str, str]]

_MO_MAGIC = 0x950412DE
_MO_HEADER = (
    "Project-Id-Version: 1.0\n"
    "MIME-Version: 1.0\n"
    "Content-Type: text/plain; charset=UTF-8\n"
    "Content-Transfer-Encoding: 8bit\n"
)
_COMPILE_LOCK = threading.Lock()


def iter_source_files(src_dir: Path = I18N_SRC_DIR) -> list[Path]:
    """Return sorted module JSON source files under ``src_dir``."""
    if not src_dir.is_dir():
        return []
    return sorted(p for p in src_dir.glob("*.json") if p.is_file())


def mo_path_for(locale: str, out_dir: Path = I18N_OUT_DIR) -> Path:
    return out_dir / locale / "LC_MESSAGES" / "ok.mo"


def _parse_json_no_duplicates(text: str, path: Path) -> tuple[object, list[str]]:
    errors: list[str] = []

    def hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                errors.append(f"{path.name}: duplicate JSON key {key!r}")
            result[key] = value
        return result

    return json.loads(text, object_pairs_hook=hook), errors


def placeholders(text: str) -> Counter[tuple[str, str | None, str | None]]:
    """Named fields may move, but their multiplicity, formatting and conversions must survive."""
    fields = Counter()
    position = 0
    automatic = None
    for _, name, spec, conversion in Formatter().parse(text):
        if name is None:
            continue
        root = name.partition(".")[0].partition("[")[0]
        if not root or root.isdecimal():
            if automatic is not None and automatic != (not root):
                raise ValueError("cannot mix automatic and manual field numbering")
            automatic = not root
        if not root:
            name = f"#{position}{name}"
            position += 1
        fields[name, spec, conversion] += 1
    return fields


def _entry_errors(msgid: str, translations: dict[str, str]) -> list[str]:
    if not msgid.strip():
        return ["msgid must be a non-empty string"]
    if not translations:
        return [f"entry {msgid!r} has no translations"]
    try:
        expected = placeholders(msgid)
    except ValueError as exc:
        return [f"invalid format in msgid {msgid!r}: {exc}"]
    errors = []
    for locale, value in translations.items():
        if locale not in _SUPPORTED_LOCALE_SET:
            errors.append(f"entry {msgid!r} has unknown locale {locale!r}")
        elif not isinstance(value, str) or not value.strip():
            errors.append(f"entry {msgid!r} [{locale}] must be a non-empty string")
        else:
            try:
                if placeholders(value) != expected:
                    errors.append(f"Placeholder mismatch for {msgid!r} [{locale}]: {value!r}")
            except ValueError as exc:
                errors.append(f"invalid format for {msgid!r} [{locale}]: {exc}")
    return errors


def _canonical_entry(msgid: str, translations: dict[str, str]) -> dict[str, str]:
    if errors := _entry_errors(msgid, translations):
        raise ValueError("\n".join(errors))
    ordered: dict[str, str] = {}
    has_other = any(locale in translations for locale in NON_DEFAULT_LOCALES)
    for locale in SUPPORTED_LOCALES:
        if locale not in translations:
            continue
        value = translations[locale]
        if locale == DEFAULT_LOCALE and has_other and value == msgid:
            continue
        ordered[locale] = value
    return ordered


def format_source_json(entries: dict[str, dict[str, str]]) -> str:
    """Serialize a module mapping with sorted keys, canonical locale order, and LF."""
    normalized = {msgid: _canonical_entry(msgid, entries[msgid]) for msgid in sorted(entries)}
    return json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"


def _read_modules(
    src_dir: Path,
    *,
    check_format: bool = False,
    allow_empty: bool = False,
) -> tuple[dict[Path, _Entries], dict[str, Path], list[str]]:
    files = iter_source_files(src_dir)
    if not files and not allow_empty:
        return {}, {}, [f"no i18n source files found in {src_dir}"]

    modules: dict[Path, _Entries] = {}
    owners: dict[str, Path] = {}
    errors: list[str] = []

    for path in files:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            errors.append(f"{path.name}: cannot read file ({exc})")
            continue
        if check_format and b"\r\n" in raw:
            errors.append(f"{path.name}: contains CRLF line endings (expected LF)")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            errors.append(f"{path.name}: invalid UTF-8 ({exc})")
            continue
        try:
            data, dup_errors = _parse_json_no_duplicates(text, path)
        except json.JSONDecodeError as exc:
            errors.append(f"{path.name}: invalid JSON ({exc})")
            continue
        errors.extend(dup_errors)
        if not isinstance(data, dict):
            errors.append(f"{path.name}: top-level JSON value must be an object")
            continue

        file_entries: _Entries = {}
        modules[path] = file_entries
        file_valid = not dup_errors
        for msgid, node in data.items():
            if not isinstance(node, dict):
                errors.append(f"{path.name}: entry {msgid!r} must be a locale object")
                file_valid = False
                continue
            if entry_errors := _entry_errors(msgid, node):
                errors.extend(f"{path.name}: {error}" for error in entry_errors)
                file_valid = False
                continue
            if msgid in owners:
                errors.append(f"duplicate msgid {msgid!r} in {owners[msgid].name} and {path.name}")
                continue
            owners[msgid] = path
            file_entries[msgid] = node

        if check_format and file_valid:
            expected = format_source_json(file_entries)
            if text != expected:
                errors.append(f"{path.name}: not canonically formatted (uv run --locked python tools/i18n.py format)")

    return modules, owners, errors


def load_sources(
    src_dir: Path = I18N_SRC_DIR,
    *,
    check_format: bool = False,
) -> tuple[_Entries, dict[str, Path], list[str]]:
    """Return merged entries, their source files and all validation errors."""
    modules, owners, errors = _read_modules(src_dir, check_format=check_format)
    entries = {msgid: modules[path][msgid] for msgid, path in owners.items()}
    return entries, owners, errors


def _validated_modules(src_dir: Path, *, allow_empty: bool = False) -> tuple[dict[Path, _Entries], dict[str, Path]]:
    """Validate the whole source tree before compiling or changing any module."""
    modules, owners, errors = _read_modules(src_dir, allow_empty=allow_empty)
    if errors:
        preview = "\n".join(f"  - {err}" for err in errors[:20])
        suffix = f"\n  ... and {len(errors) - 20} more" if len(errors) > 20 else ""
        raise ValueError(f"Invalid i18n sources in {src_dir}:\n{preview}{suffix}")
    return modules, owners


def build_locale_catalogs(entries: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """Expand merged source entries into per-locale ``{msgid: msgstr}`` catalogs."""
    catalogs: dict[str, dict[str, str]] = {locale: {} for locale in SUPPORTED_LOCALES}
    for msgid, translations in entries.items():
        catalogs[DEFAULT_LOCALE][msgid] = translations.get(DEFAULT_LOCALE, msgid)
        for locale in NON_DEFAULT_LOCALES:
            if locale in translations:
                catalogs[locale][msgid] = translations[locale]
    return catalogs


def load_catalogs(src_dir: Path = I18N_SRC_DIR, *, exclude_modules: tuple[str, ...] = ()) -> dict[str, dict[str, str]]:
    """Validate every module and expand the selected entries into per-locale mappings."""
    modules, _ = _validated_modules(src_dir)
    entries: _Entries = {}
    for path, data in modules.items():
        if path.stem not in exclude_modules:
            entries.update(data)
    return build_locale_catalogs(entries)


def encode_mo(messages: dict[str, str]) -> bytes:
    """Encode ``{msgid: msgstr}`` into GNU gettext binary ``.mo`` format (UTF-8)."""
    pairs: list[tuple[bytes, bytes]] = [(b"", _MO_HEADER.encode("utf-8"))]
    for msgid, msgstr in messages.items():
        if not msgid:
            continue
        pairs.append((msgid.encode("utf-8"), msgstr.encode("utf-8")))
    pairs.sort(key=lambda item: item[0])

    count = len(pairs)
    orig_table_offset = 28
    trans_table_offset = orig_table_offset + count * 8
    orig_data_offset = trans_table_offset + count * 8

    orig_chunks: list[bytes] = []
    trans_chunks: list[bytes] = []
    orig_offsets: list[tuple[int, int]] = []
    trans_lengths: list[int] = []

    cursor = orig_data_offset
    for orig, trans in pairs:
        orig_offsets.append((len(orig), cursor))
        orig_chunks.append(orig + b"\x00")
        cursor += len(orig) + 1
        trans_lengths.append(len(trans))
        trans_chunks.append(trans + b"\x00")

    trans_offsets: list[tuple[int, int]] = []
    for length in trans_lengths:
        trans_offsets.append((length, cursor))
        cursor += length + 1

    header = struct.pack(
        "<7I",
        _MO_MAGIC,
        0,
        count,
        orig_table_offset,
        trans_table_offset,
        0,
        0,
    )
    orig_table = b"".join(struct.pack("<2I", length, offset) for length, offset in orig_offsets)
    trans_table = b"".join(struct.pack("<2I", length, offset) for length, offset in trans_offsets)
    return header + orig_table + trans_table + b"".join(orig_chunks) + b"".join(trans_chunks)


def decode_mo(data: bytes) -> dict[str, str]:
    """Decode a GNU gettext binary ``.mo`` payload into ``{msgid: msgstr}`` (excluding header)."""
    if len(data) < 28:
        raise ValueError("Invalid .mo data: shorter than 28-byte header")
    magic_le = struct.unpack_from("<I", data, 0)[0]
    if magic_le == _MO_MAGIC:
        endian = "<"
    elif struct.unpack_from(">I", data, 0)[0] == _MO_MAGIC:
        endian = ">"
    else:
        raise ValueError(f"Invalid .mo magic: {magic_le:#x}")
    _magic, _version, count, orig_off, trans_off, _hsize, _hoff = struct.unpack_from(f"{endian}7I", data, 0)
    messages: dict[str, str] = {}
    for index in range(count):
        klen, koff = struct.unpack_from(f"{endian}2I", data, orig_off + index * 8)
        vlen, voff = struct.unpack_from(f"{endian}2I", data, trans_off + index * 8)
        msgid = data[koff : koff + klen].decode("utf-8")
        msgstr = data[voff : voff + vlen].decode("utf-8")
        if msgid:
            messages[msgid] = msgstr
    return messages


def read_mo(path: Path) -> dict[str, str]:
    """Read a compiled ``.mo`` file into ``{msgid: msgstr}`` (excluding header)."""
    return decode_mo(path.read_bytes())


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def compile_all(
    src_dir: Path = I18N_SRC_DIR,
    out_dir: Path = I18N_OUT_DIR,
) -> list[Path]:
    """Compile all ``i18n_src/*.json`` modules into ``i18n/<locale>/LC_MESSAGES/ok.mo``."""
    catalogs = load_catalogs(src_dir)
    written: list[Path] = []
    for locale in SUPPORTED_LOCALES:
        target = mo_path_for(locale, out_dir)
        _atomic_write_bytes(target, encode_mo(catalogs[locale]))
        written.append(target)
    return written


def is_mo_stale(
    src_dir: Path = I18N_SRC_DIR,
    out_dir: Path = I18N_OUT_DIR,
) -> bool:
    """Check timestamps and detect catalogs emptied by the old PO converter."""
    files = iter_source_files(src_dir)
    if not files:
        return False
    latest_src = max(src_dir.stat().st_mtime_ns, *(path.stat().st_mtime_ns for path in files))
    empty_locales = []
    for locale in SUPPORTED_LOCALES:
        target = mo_path_for(locale, out_dir)
        if not target.is_file() or target.stat().st_mtime_ns < latest_src:
            return True
        # 正常启动只读 MO 头的前三个字段。旧工具生成的空翻译文件也有一条 gettext 元数据。
        with target.open("rb") as stream:
            header = stream.read(12)
        if len(header) < 12:
            return True
        magic, _, count = struct.unpack("<3I", header)
        if magic != _MO_MAGIC or not count:
            return True
        if count == 1:
            empty_locales.append(locale)
    if empty_locales:
        catalogs = load_catalogs(src_dir)
        return any(catalogs[locale] for locale in empty_locales)
    return False


def ensure_mo_compiled(
    src_dir: Path = I18N_SRC_DIR,
    out_dir: Path = I18N_OUT_DIR,
) -> bool:
    """Compile ``.mo`` catalogs when source JSONs exist and any ``.mo`` is missing or stale.

    Returns True if recompilation occurred, False if skipped (release install or up to date).
    """
    if not src_dir.is_dir():
        return False
    with _COMPILE_LOCK:
        if not is_mo_stale(src_dir, out_dir):
            return False
        compile_all(src_dir, out_dir)
        return True


def format_sources(src_dir: Path = I18N_SRC_DIR) -> list[Path]:
    """Canonically sort and format every module file under ``src_dir``."""
    modules, _ = _validated_modules(src_dir)
    changed: list[Path] = []
    for path, data in modules.items():
        formatted = format_source_json(data).encode("utf-8")
        if path.read_bytes() != formatted:
            _atomic_write_bytes(path, formatted)
            changed.append(path)
    return changed


def update_source_entries(
    updates: dict[str, dict[str, str]],
    *,
    default_module: str = GAME_TEXT_MODULE,
    create_missing: bool = True,
    src_dir: Path = I18N_SRC_DIR,
    locales: tuple[str, ...] | None = None,
) -> tuple[dict[str, int], list[tuple[str, str, str, str]]]:
    """Update translations in place across owning modules, creating new entries in ``default_module``.

    Returns ``(counts_by_locale, touched_records)`` where each record is
    ``(msgid, locale, old_value, new_value)``.
    """
    allowed_locales = set(locales) if locales is not None else set(SUPPORTED_LOCALES)
    invalid = allowed_locales - _SUPPORTED_LOCALE_SET
    if invalid:
        raise ValueError(f"Unsupported locales: {sorted(invalid)}")

    file_data, owners = _validated_modules(src_dir, allow_empty=True)

    default_path = src_dir / f"{default_module}.json"
    dirty_files: set[Path] = set()
    counts: dict[str, int] = dict.fromkeys(locales or SUPPORTED_LOCALES, 0)
    touched: list[tuple[str, str, str, str]] = []

    for raw_msgid, vals in updates.items():
        msgid = raw_msgid.rstrip("\n")
        if not msgid:
            continue
        owner = owners.get(msgid)
        created = False
        if owner is None:
            if not create_missing:
                continue
            pending = {
                loc: (val or "").strip() for loc, val in vals.items() if loc in allowed_locales and (val or "").strip()
            }
            if not pending:
                continue
            owner = default_path
            file_data.setdefault(owner, {})
            file_data[owner][msgid] = {}
            owners[msgid] = owner
            created = True
            dirty_files.add(owner)
        entry = file_data[owner][msgid]
        for loc, raw_val in vals.items():
            if loc not in allowed_locales:
                continue
            new_val = (raw_val or "").strip()
            if not new_val:
                continue
            if loc == DEFAULT_LOCALE:
                old_val = "" if created else entry.get(DEFAULT_LOCALE, msgid)
                has_other = any(other in entry for other in NON_DEFAULT_LOCALES)
                if new_val == msgid and has_other:
                    if DEFAULT_LOCALE in entry:
                        del entry[DEFAULT_LOCALE]
                        dirty_files.add(owner)
                    if old_val != new_val:
                        counts[loc] = counts.get(loc, 0) + 1
                        touched.append((msgid, loc, old_val, new_val))
                elif entry.get(DEFAULT_LOCALE) != new_val:
                    entry[DEFAULT_LOCALE] = new_val
                    dirty_files.add(owner)
                    if old_val != new_val:
                        counts[loc] = counts.get(loc, 0) + 1
                        touched.append((msgid, loc, old_val, new_val))
            else:
                old_val = entry.get(loc, "")
                if old_val != new_val:
                    entry[loc] = new_val
                    dirty_files.add(owner)
                    counts[loc] = counts.get(loc, 0) + 1
                    touched.append((msgid, loc, old_val, new_val))

    # A bad update in a later module must not leave an earlier module partially synchronized.
    prepared = {path: format_source_json(file_data[path]).encode("utf-8") for path in sorted(dirty_files)}
    for path, contents in prepared.items():
        _atomic_write_bytes(path, contents)

    return counts, touched
