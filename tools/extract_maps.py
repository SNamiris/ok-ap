#!/usr/bin/env python3
"""从《蓝色星原：旅谣》游戏数据提取定位用灰度底图与传送点坐标。

支持国服（默认 ``D:\\AzurPromilia``）与日服（默认 ``D:\\YostarGames``），
按 ``world_area.id``（``area_id``）输出至 ``assets/map/<area_id>/``（含灰度 ``reference.jpg`` 与原图坐标系的 ``map.json``）。

用法示例::

    # 自动检测国服/日服游戏目录，一键提取到 assets/map/<area_id>/
    uv run python tools/extract_maps.py

    # 指定国服或日服目录
    uv run python tools/extract_maps.py --game-dir "D:\\AzurPromilia"
    uv run python tools/extract_maps.py --game-dir "D:\\YostarGames"
    uv run python tools/extract_maps.py --server jp
"""

from __future__ import annotations

import argparse
import json
import math
import re
import struct
import sys
import time
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, Protocol, TypedDict, cast

import numpy as np
from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image, ImageDraw, ImageFont

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.data.game_map import MapProjection

REFERENCE_MAX_SIDE = 1536

# ---------------------------------------------------------------------------
# Game format constants (verified on CN & JP builds)
# ---------------------------------------------------------------------------

UNITY_FALLBACK_VERSION = "2022.3.62f3"
UNITYCN_SIGNATURE = b"#$manjuuunity*!@"
UNITYCN_DECRYPT_KEY = b"z4l23bh5#35h&321"

MMAP_XOR_AES_KEY = bytes.fromhex("c622794f63860f3c6e18132e2f08892aff235ae89110595c1f1e3092c81cf297")
MMAP_XOR_AES_IV = bytes.fromhex("9774562a1898c9f71b4a3a0af29edfeb")

YOO_MANIFEST_MAGIC = 0x00594F4F
BASE38_ALPHABET = " 0123456789abcdefghijklmnopqrstuvwxyz."

LRGB_MAGIC = b"LRGB1001"
TABLE_DATA_ASSET_PATH = "Assets/ResourcesAssets/Config/NewTableMMap/table_data.bytes"
MINIMAP_ASSET_PREFIX = "Assets/ResourcesAssets/"
PLACEHOLDER_MINIMAP_BASENAME = "tex_miniMap_General.png"

# World city types representing playable overworld / home maps (EWorldType)
PLAYABLE_WORLD_CITY_TYPES = frozenset({1, 3})  # 1=World, 3=Home
HOME_WORLD_CITY_TYPE = 3
HOME_ROADSIGN_INTERACT_ID = 73

# MapManager._canTelePortNode + PageBigMap.ExecuteNodeFunction (markType == 201)
TELEPORT_POS_MARK_TYPES = frozenset({2, 10, 15, 19, 41, 44, 201})
TELEPORT_BOSS_MARK_TYPES = frozenset({11, 96})

CATEGORY_BY_MARK_TYPE: dict[int, str] = {
    2: "transfer_node",
    44: "sub_transfer_node",
    19: "commission",
    201: "abyss_tower",
    11: "boss",
    96: "mythical_boss",
    10: "dungeon",
    15: "boss_dungeon",
    41: "kibo_duel_center",
}

CATEGORY_SORT_ORDER: dict[str, int] = {
    "transfer_node": 0,
    "sub_transfer_node": 1,
    "cross_map_transfer": 2,
    "home_roadsign": 3,
    "commission": 4,
    "abyss_tower": 5,
    "boss": 6,
    "mythical_boss": 7,
    "dungeon": 8,
    "boss_dungeon": 9,
}

DEFAULT_CN_SEARCH_ROOTS = (
    Path(r"D:\AzurPromilia"),
    Path(r"C:\AzurPromilia"),
    Path(r"C:\Program Files\AzurPromilia"),
)
DEFAULT_JP_SEARCH_ROOTS = (
    Path(r"D:\YostarGames"),
    Path(r"C:\YostarGames"),
    Path(r"C:\Program Files\YostarGames"),
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = REPO_ROOT / "assets" / "map"
_MANIFEST_VER_RE = re.compile(r"_(\d+)\.bytes$")


# ---------------------------------------------------------------------------
# Game data directory discovery
# ---------------------------------------------------------------------------


def _is_game_data_dir(path: Path) -> bool:
    """Return True if *path* looks like an Azur Promilia ``*_Data`` directory."""
    if not path.is_dir():
        return False
    return (path / ".res" / "raw_base_package").is_dir() or (
        path / "StreamingAssets" / ".res" / "raw_base_package"
    ).is_dir()


def _find_data_dir_under(root: Path, max_depth: int = 3) -> Path | None:
    """Locate ``*_Data`` containing YooAsset packages under *root*."""
    if not root.exists():
        return None
    if _is_game_data_dir(root):
        return root

    queue: list[tuple[Path, int]] = [(root, 0)]
    candidates: list[Path] = []
    while queue:
        cur, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        try:
            children = sorted(cur.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            if _is_game_data_dir(child):
                candidates.append(child)
            else:
                queue.append((child, depth + 1))

    if not candidates:
        return None
    # Prefer standard AzurPromilia*_Data directory names
    candidates.sort(key=lambda p: (0 if p.name.endswith("_Data") else 1, len(p.parts), p.name.lower()))
    return candidates[0]


def resolve_game_data_dir(game_dir: Path | str | None = None, server: str = "auto") -> Path:
    """Resolve the game ``*_Data`` directory from an explicit path or default roots.

    Accepts launcher roots (``D:\\AzurPromilia``, ``D:\\YostarGames``),
    game directories (``AzurPromilia_Game``, ``AZUPRO_JP``), or data directories
    (``AzurPromilia_Data``, ``AzurPromiliaJP_Data``).
    """
    if game_dir is not None:
        p = Path(game_dir).expanduser().resolve()
        found = _find_data_dir_under(p, max_depth=3)
        if found is None:
            raise FileNotFoundError(
                f"未在 {p} 下找到游戏数据目录（需要包含 .res/raw_base_package 或 StreamingAssets/.res/raw_base_package）"
            )
        return found

    if server == "cn":
        roots = DEFAULT_CN_SEARCH_ROOTS
    elif server == "jp":
        roots = DEFAULT_JP_SEARCH_ROOTS
    elif server == "auto":
        roots = (*DEFAULT_CN_SEARCH_ROOTS, *DEFAULT_JP_SEARCH_ROOTS)
    else:
        raise ValueError(f"不支持的 server 参数: {server!r}（可选: auto, cn, jp）")

    for root in roots:
        found = _find_data_dir_under(root, max_depth=3)
        if found is not None:
            return found

    searched = ", ".join(str(r) for r in roots)
    raise FileNotFoundError(f"未能自动找到游戏目录（已搜索: {searched}），请通过 --game-dir 指定路径")


# ---------------------------------------------------------------------------
# MMapXorWR decryption & VStringPool
# ---------------------------------------------------------------------------


def aes_cbc_decrypt_pkcs7(ciphertext: bytes, key: bytes = MMAP_XOR_AES_KEY, iv: bytes = MMAP_XOR_AES_IV) -> bytes:
    """Decrypt AES-256-CBC ciphertext with PKCS7 padding."""
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = crypto_padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def xor_transform_mmap(raw: bytes, file_pos: int, xor_key_table: np.ndarray) -> bytes:
    """Apply Azur.Core.MMap.MMapXorWR byte-wise XOR cipher at absolute offset *file_pos*."""
    arr = np.frombuffer(raw, dtype=np.uint8)
    if arr.size == 0:
        return b""
    positions = np.arange(file_pos, file_pos + arr.size, dtype=np.int64)
    pages = (positions >> 12) & 0xFF
    shifts = xor_key_table[pages].astype(np.int64)
    key_idx = (shifts + (positions & 0xFFF)) & 0xFFF
    return np.bitwise_xor(arr, xor_key_table[key_idx]).tobytes()


class MMapXorReader:
    """Random-access reader for MMapXorWR-encrypted game files (vstring/table_data)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fp = path.open("rb")
        header = self._fp.read(8)
        if len(header) != 8:
            self._fp.close()
            raise ValueError(f"MMapXor 文件头过短: {path}")
        version, key_enc_len = struct.unpack("<II", header)
        if version != 1:
            self._fp.close()
            raise ValueError(f"不支持的 MMapXor 版本 {version}: {path}")
        key_enc = self._fp.read(key_enc_len)
        xk_bytes = aes_cbc_decrypt_pkcs7(key_enc)
        if len(xk_bytes) != 4096:
            self._fp.close()
            raise ValueError(f"MMapXor 密钥表长度异常 ({len(xk_bytes)} != 4096): {path}")
        self.xk = np.frombuffer(xk_bytes, dtype=np.uint8)
        self.data_start = 8 + key_enc_len
        self.file_size = path.stat().st_size

    def read_at(self, file_pos: int, length: int) -> bytes:
        self._fp.seek(file_pos)
        raw = self._fp.read(length)
        return xor_transform_mmap(raw, file_pos, self.xk)

    def read_all_payload(self) -> bytes:
        return self.read_at(self.data_start, self.file_size - self.data_start)

    def close(self) -> None:
        self._fp.close()

    def __enter__(self) -> MMapXorReader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class VStringPool:
    """Reader for ``Assets/ResourcesAssets/Config/VString/vstring.bytes``."""

    def __init__(self, path: Path) -> None:
        with MMapXorReader(path) as reader:
            hdr1 = struct.unpack("<6I", reader.read_at(reader.data_start, 24))
            sec2_pos = reader.data_start + hdr1[0]
            hdr2 = struct.unpack("<5I", reader.read_at(sec2_pos, 20))
            self.total_bytes, self.start_pos, self.offset_start, self.strings_start, self.strings_count = hdr2
            raw_offsets = reader.read_at(self.offset_start, self.strings_count * 4)
            self._offsets = np.frombuffer(raw_offsets, dtype=np.uint32).copy()
            blob_len = self.start_pos + self.total_bytes - self.strings_start
            self._blob = reader.read_at(self.strings_start, blob_len)

    def get(self, idx: int) -> str:
        if idx <= 0 or idx >= self.strings_count:
            return ""
        rel = int(self._offsets[idx]) - self.strings_start
        if rel < 0 or rel + 4 > len(self._blob):
            return ""
        slen = struct.unpack_from("<i", self._blob, rel)[0]
        if slen <= 0:
            return ""
        return self._blob[rel + 4 : rel + 4 + slen].decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# YooAsset 2.3.1 Binary Manifest
# ---------------------------------------------------------------------------


def decode_base38_u64(value: int) -> str:
    """Decode one 64-bit half of YooAsset's Base38 ``Hash128Key`` string."""
    if value == 0:
        return ""
    chars: list[str] = []
    while value:
        chars.append(BASE38_ALPHABET[value % 38])
        value //= 38
    return "".join(reversed(chars))


def decode_hash128_str(lo: int, hi: int) -> str:
    """Decode a 128-bit ``Hash128Key`` (``lo``, ``hi``) to a filename/hash string."""
    return (decode_base38_u64(lo) + decode_base38_u64(hi)).strip()


@dataclass(frozen=True, slots=True)
class PackageAsset:
    bundle_id: int
    asset_path_vs: int
    depend_start: int
    depend_count: int
    asset_tags: int
    asset_index: int


@dataclass(frozen=True, slots=True)
class PackageBundle:
    file_size: int
    file_crc: int
    file_name_index: int
    depend_count: int
    ref_offset: int
    ref_count: int
    include_main_asset_num: int
    pack_res_id: int
    file_offset: int
    tags: int
    bundle_index: int
    encrypted: int
    asset_ref_count: int


@dataclass(frozen=True, slots=True)
class PackRes:
    pack_res_name: str
    file_hash: str
    file_size: int
    pack_res_uid: int
    file_crc: int


class YooManifest:
    """Parser for YooAsset 2.3.1 binary package manifests."""

    def __init__(self, path: Path) -> None:
        self.path = path
        data = path.read_bytes()
        pos = 0

        def read_u32() -> int:
            nonlocal pos
            v = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            return v

        def read_i32() -> int:
            nonlocal pos
            v = struct.unpack_from("<i", data, pos)[0]
            pos += 4
            return v

        def read_bool() -> bool:
            nonlocal pos
            v = data[pos] != 0
            pos += 1
            return v

        def read_utf8() -> str:
            nonlocal pos
            n = struct.unpack_from("<H", data, pos)[0]
            pos += 2
            s = data[pos : pos + n].decode("utf-8", errors="replace")
            pos += n
            return s

        magic = read_u32()
        if magic != YOO_MANIFEST_MAGIC:
            raise ValueError(f"无效的 YooAsset manifest 魔数 {magic:#x}: {path}")

        self.file_version = read_utf8()
        self.enable_addressable = read_bool()
        self.location_to_lower = read_bool()
        self.include_asset_guid = read_bool()
        self.output_name_style = read_i32()
        self.build_bundle_type = read_i32()
        self.build_pipeline = read_utf8()
        self.package_name = read_utf8()
        self.package_version = read_utf8()
        self.package_note = read_utf8()

        asset_count = read_i32()
        self.assets: list[PackageAsset] = []
        for _ in range(asset_count):
            bid, vs, ds, dc, tags, aidx = struct.unpack_from("<iiiiIi", data, pos)
            pos += 24
            self.assets.append(PackageAsset(bid, vs, ds, dc, tags, aidx))

        dep_count = read_i32()
        pos += dep_count * 4

        bundle_count = read_i32()
        self.bundles: list[PackageBundle] = []
        for _ in range(bundle_count):
            (
                fsz,
                fcrc,
                fnidx,
                dcnt,
                roff,
                rcnt,
                imn,
                prid,
                foff,
                tags,
                bidx,
                enc,
                arc,
                _r1,
                _r2,
            ) = struct.unpack_from("<qIiiiiiIqIiBBBB", data, pos)
            pos += 56
            self.bundles.append(
                PackageBundle(fsz, fcrc, fnidx, dcnt, roff, rcnt, imn, prid, foff, tags, bidx, enc, arc)
            )

        ref_count = read_i32()
        pos += ref_count * 4

        hash_count = read_i32()
        self.file_hashes: list[str] = []
        for _ in range(hash_count):
            lo, hi = struct.unpack_from("<QQ", data, pos)
            pos += 16
            self.file_hashes.append(decode_hash128_str(lo, hi))

        pr_count = read_i32()
        self.pack_res_list: list[PackRes] = []
        for _ in range(pr_count):
            n_lo, n_hi, h_lo, h_hi, fsz, uid, fcrc = struct.unpack_from("<QQQQqII", data, pos)
            pos += 48
            self.pack_res_list.append(
                PackRes(
                    pack_res_name=decode_hash128_str(n_lo, n_hi),
                    file_hash=decode_hash128_str(h_lo, h_hi),
                    file_size=fsz,
                    pack_res_uid=uid,
                    file_crc=fcrc,
                )
            )

        if pos != len(data):
            raise ValueError(f"YooAsset manifest 尾部存在未解析字节 ({pos} != {len(data)}): {path}")

    def bundle_pack_filename(self, bundle: PackageBundle) -> str:
        if 0 <= bundle.pack_res_id < len(self.pack_res_list):
            return self.pack_res_list[bundle.pack_res_id].pack_res_name
        return self.file_hashes[bundle.file_name_index]


def _manifest_sort_key(path: Path) -> tuple[int, str]:
    m = _MANIFEST_VER_RE.search(path.name)
    return (int(m.group(1)) if m else -1, path.name)


def find_latest_manifest(data_dir: Path, pkg_name: str) -> Path:
    """Find the newest YooAsset manifest for *pkg_name* (hotfix ``.res`` first, then ``StreamingAssets``)."""
    cache_dir = data_dir / ".res" / pkg_name / "ManifestFiles"
    if cache_dir.is_dir():
        cands = sorted(cache_dir.glob(f"*{pkg_name}_*.bytes"), key=_manifest_sort_key)
        if cands:
            return cands[-1]
    sa_dir = data_dir / "StreamingAssets" / ".res" / pkg_name
    if sa_dir.is_dir():
        cands = sorted(sa_dir.glob(f"*{pkg_name}_*.bytes"), key=_manifest_sort_key)
        if cands:
            return cands[-1]
    raise FileNotFoundError(f"找不到 YooAsset manifest: {pkg_name} (data_dir={data_dir})")


def resolve_pack_file(data_dir: Path, pkg_name: str, filename: str) -> Path:
    """Locate a ``.r`` bundle pack file (hotfix ``.res`` first, then ``StreamingAssets``)."""
    p1 = data_dir / ".res" / pkg_name / "BundleFiles" / filename
    if p1.is_file():
        return p1
    p2 = data_dir / "StreamingAssets" / ".res" / pkg_name / filename
    if p2.is_file():
        return p2
    raise FileNotFoundError(f"找不到资源包文件: {pkg_name}/{filename} (data_dir={data_dir})")


def read_bundle_bytes(data_dir: Path, pkg_name: str, manifest: YooManifest, asset: PackageAsset) -> bytes:
    """Read the exact slice of a ``.r`` file belonging to *asset*'s bundle."""
    bundle = manifest.bundles[asset.bundle_id]
    pack_path = resolve_pack_file(data_dir, pkg_name, manifest.bundle_pack_filename(bundle))
    with pack_path.open("rb") as fp:
        fp.seek(bundle.file_offset)
        raw = fp.read(bundle.file_size)
    if len(raw) != bundle.file_size:
        raise OSError(f"读取资源切片不完整: {pack_path} ({len(raw)} != {bundle.file_size})")
    return raw


# ---------------------------------------------------------------------------
# NewTableMMap & LRGB1001 table parser
# ---------------------------------------------------------------------------


def _read_lrgb_string_list(buf: bytes, start: int, length: int) -> list[str]:
    """Parse an LRGB tagged string list section (supports 0/1/2/4-byte length tags)."""
    out: list[str] = []
    pos = start
    end = start + length
    while pos < end:
        tag = buf[pos]
        pos += 1
        if (tag & 0x0F) != 0x06:
            raise ValueError(f"未知的 LRGB 字符串标签 {tag:#x} (offset={pos - 1})")
        len_bytes = tag >> 4
        if len_bytes == 0:
            slen = 0
        elif len_bytes == 1:
            slen = buf[pos]
            pos += 1
        elif len_bytes == 2:
            slen = struct.unpack_from(">H", buf, pos)[0]
            pos += 2
        elif len_bytes == 4:
            slen = struct.unpack_from(">I", buf, pos)[0]
            pos += 4
        else:
            raise ValueError(f"不支持的 LRGB 字符串长度字节数 {len_bytes} (tag={tag:#x})")
        out.append(buf[pos : pos + slen].decode("utf-8", errors="replace"))
        pos += slen
    return out


type LrgbCellValue = int | float | bool | str
type LrgbRow = dict[str, LrgbCellValue]


class StringPool(Protocol):
    def get(self, index: int, /) -> str: ...


class TeleportEntry(TypedDict):
    id: int
    name: str
    category: str
    mark_type: int
    mark_type_name: str
    worldmap_id: int
    pos_id: int
    pixel: list[float]
    pixel_int: list[int]
    world_pos: list[float]
    icon: str
    target_scene_id: NotRequired[int]
    spawn_pixel: NotRequired[list[float]]
    spawn_pixel_int: NotRequired[list[int]]
    spawn_world_pos: NotRequired[list[float]]


class MapSummary(TypedDict):
    folder: str
    area_id: int
    scene_id: int
    name: str
    art_scene: str
    width: int
    height: int
    reference_bytes: int
    teleport_count: int


class _UnityTextureObject(Protocol):
    @property
    def image(self) -> Image.Image: ...


class _UnityObjectType(Protocol):
    @property
    def name(self) -> str: ...


class _UnityEnvObject(Protocol):
    @property
    def type(self) -> _UnityObjectType: ...
    def read(self) -> _UnityTextureObject: ...


class _UnityEnvironment(Protocol):
    @property
    def objects(self) -> Sequence[_UnityEnvObject]: ...


class _UnityPyModule(Protocol):
    def load(self, *args: bytes) -> _UnityEnvironment: ...


class _UnityPyConfig(Protocol):
    FALLBACK_UNITY_VERSION: str


class _UnityAsmModule(Protocol):
    UNITY3D_SIGNATURE: bytes


@dataclass(slots=True)
class ParsedTable:
    names: list[str]
    types: list[str]
    comments: list[str]
    rows: list[LrgbRow]


def parse_lrgb_table(raw: bytes, vsp: StringPool) -> ParsedTable:
    """Parse one ``LRGB1001`` binary config table."""
    if raw[:8] != LRGB_MAGIC:
        raise ValueError(f"无效的 LRGB 表头: {raw[:8]!r}")
    col_cnt, _row_cnt_hdr, fp_len, cmt_len, typ_len, nam_len = struct.unpack_from(">6I", raw, 8)
    data_sec_len = struct.unpack_from("<I", raw, 32)[0]
    pos = 36 + fp_len

    comments = _read_lrgb_string_list(raw, pos, cmt_len)
    pos += cmt_len
    types = _read_lrgb_string_list(raw, pos, typ_len)
    pos += typ_len
    names = _read_lrgb_string_list(raw, pos, nam_len)
    pos += nam_len
    if len(names) != col_cnt or len(types) != col_cnt:
        raise ValueError(f"LRGB 列数不匹配: header={col_cnt}, names={len(names)}, types={len(types)}")

    row_width, keys_sec_len = struct.unpack_from("<II", raw, pos)
    pos += 8 + keys_sec_len
    rows_raw = raw[pos : pos + data_sec_len]
    actual_rows = data_sec_len // row_width if row_width else 0

    # Pre-resolve column decoders for speed
    col_specs = list(zip(names, types, strict=True))
    rows: list[LrgbRow] = []
    for ri in range(actual_rows):
        rp = ri * row_width
        row: LrgbRow = {}
        for nm, t in col_specs:
            val: LrgbCellValue
            if t in ("int", "int32"):
                val = struct.unpack_from("<i", rows_raw, rp)[0]
                rp += 4
            elif t in ("uint", "uint32"):
                val = struct.unpack_from("<I", rows_raw, rp)[0]
                rp += 4
            elif t == "float":
                val = struct.unpack_from("<f", rows_raw, rp)[0]
                rp += 4
            elif t == "bool":
                val = bool(struct.unpack_from("<I", rows_raw, rp)[0])
                rp += 4
            elif t in ("int64", "long"):
                val = struct.unpack_from("<q", rows_raw, rp)[0]
                rp += 8
            elif t in ("uint64", "ulong"):
                val = struct.unpack_from("<Q", rows_raw, rp)[0]
                rp += 8
            elif t == "double":
                val = struct.unpack_from("<d", rows_raw, rp)[0]
                rp += 8
            else:
                idx = struct.unpack_from("<I", rows_raw, rp)[0]
                val = vsp.get(idx) if idx else ""
                rp += 4
            row[nm] = val
        rows.append(row)
    return ParsedTable(names=names, types=types, comments=comments, rows=rows)


class TableArchive:
    """In-memory accessor for ``table_data.bytes`` (main tables + localization tables)."""

    def __init__(self, path: Path, vsp: VStringPool) -> None:
        self._vsp = vsp
        with MMapXorReader(path) as reader:
            self._data_start = reader.data_start
            self._data = reader.read_all_payload()

        pos = 0
        main_cnt = struct.unpack_from("<I", self._data, pos)[0]
        pos += 4
        self.main_index: dict[str, int] = {}
        for _ in range(main_cnt):
            nlen = struct.unpack_from("<I", self._data, pos)[0]
            pos += 4
            nm = self._data[pos : pos + nlen].decode("utf-8")
            pos += nlen
            off = struct.unpack_from("<I", self._data, pos)[0]
            pos += 4
            self.main_index[nm] = off

        lang_cnt = struct.unpack_from("<I", self._data, pos)[0]
        pos += 4
        self.lang_index: dict[str, dict[str, int]] = {}
        for _ in range(lang_cnt):
            llen = struct.unpack_from("<I", self._data, pos)[0]
            pos += 4
            lang = self._data[pos : pos + llen].decode("utf-8")
            pos += llen
            tcnt = struct.unpack_from("<I", self._data, pos)[0]
            pos += 4
            tmap: dict[str, int] = {}
            for _ in range(tcnt):
                nlen = struct.unpack_from("<I", self._data, pos)[0]
                pos += 4
                nm = self._data[pos : pos + nlen].decode("utf-8")
                pos += nlen
                off = struct.unpack_from("<I", self._data, pos)[0]
                pos += 4
                tmap[nm] = off
            self.lang_index[lang] = tmap

        self._table_cache: dict[tuple[str | None, str], ParsedTable] = {}
        self._lang_map_cache: dict[tuple[str, str], dict[int, dict[int, str]]] = {}

    @property
    def languages(self) -> list[str]:
        return list(self.lang_index.keys())

    def has_table(self, name: str) -> bool:
        return name in self.main_index

    def get_table(self, name: str, lang: str | None = None) -> ParsedTable:
        key = (lang, name)
        cached = self._table_cache.get(key)
        if cached is not None:
            return cached
        off = self.lang_index[lang][name] if lang is not None else self.main_index[name]
        rel = off - self._data_start
        sz = struct.unpack_from("<I", self._data, rel)[0]
        parsed = parse_lrgb_table(self._data[rel + 4 : rel + 4 + sz], self._vsp)
        self._table_cache[key] = parsed
        return parsed

    def get_lang_map(self, table_name: str, lang: str) -> dict[int, dict[int, str]]:
        """Return ``{row_id: {col_idx: localized_text}}`` for *table_name* in *lang*."""
        key = (lang, table_name)
        cached = self._lang_map_cache.get(key)
        if cached is not None:
            return cached
        if lang not in self.lang_index or table_name not in self.lang_index[lang]:
            self._lang_map_cache[key] = {}
            return {}
        tbl = self.get_table(table_name, lang=lang)
        out: dict[int, dict[int, str]] = {}
        id_col, val_col = tbl.names[0], tbl.names[1]
        for row in tbl.rows:
            packed = int(row[id_col])
            rid = (packed >> 32) & 0xFFFFFFFF
            col_idx = (packed & 0xFFFFFFFF) >> 8
            out.setdefault(rid, {})[col_idx] = str(row[val_col])
        self._lang_map_cache[key] = out
        return out

    def get_localized_field(
        self,
        table: ParsedTable,
        lang_map: dict[int, dict[int, str]],
        row: LrgbRow,
        field_name: str,
        id_field: str = "id",
    ) -> str:
        if field_name not in table.names:
            return ""
        col_idx = table.names.index(field_name)
        rid = int(row[id_field])
        localized = lang_map.get(rid, {}).get(col_idx)
        if localized is not None:
            return localized
        raw_val = str(row.get(field_name, ""))
        # Unresolved lang fields store a packed 64-bit integer string when absent from lang table
        if raw_val.isdigit() and len(raw_val) >= 10:
            return ""
        return raw_val


def parse_pipe_floats(value: str) -> list[float]:
    return [float(part.strip()) for part in value.split("|") if part.strip()]


def parse_pipe_ints(value: str) -> list[int]:
    return [int(part.strip()) for part in value.split("|") if part.strip()]


# ---------------------------------------------------------------------------
# Texture decoding & tile stitching
# ---------------------------------------------------------------------------


def _configure_unitypy() -> _UnityPyModule:
    import UnityPy
    import UnityPy.config
    import UnityPy.helpers.ArchiveStorageManager as asm

    cast(_UnityPyConfig, UnityPy.config).FALLBACK_UNITY_VERSION = UNITY_FALLBACK_VERSION
    cast(_UnityAsmModule, asm).UNITY3D_SIGNATURE = UNITYCN_SIGNATURE
    UnityPy.set_assetbundle_decrypt_key(UNITYCN_DECRYPT_KEY)
    return cast(_UnityPyModule, UnityPy)


def decode_texture2d(unitypy: _UnityPyModule, bundle_bytes: bytes, label: str) -> Image.Image:
    """Decode the Texture2D inside a decrypted UnityCN AssetBundle."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        env = unitypy.load(bundle_bytes)
        for obj in env.objects:
            if obj.type.name == "Texture2D":
                return obj.read().image
    raise RuntimeError(f"AssetBundle 中未找到 Texture2D: {label}")


def grayscale_reference(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Composite transparent terrain onto a neutral background before downsampling."""
    grey = image.convert("L")
    if "A" in image.getbands():
        background = Image.new("L", image.size, 55)
        background.paste(grey, mask=image.getchannel("A"))
        grey = background
    return grey.resize(size, Image.Resampling.LANCZOS)


def reference_size(width: int, height: int) -> tuple[int, int]:
    scale = min(1.0, REFERENCE_MAX_SIDE / max(width, height))
    return max(1, round(width * scale)), max(1, round(height * scale))


def extract_map_reference(
    unitypy: _UnityPyModule,
    data_dir: Path,
    default_mf: YooManifest,
    minimap_assets: dict[str, PackageAsset],
    area_id: int,
    area_map_rel: str,
    cell_info: str,
) -> tuple[Image.Image, tuple[int, int], list[int] | None]:
    """Decode a single tile at a time. Only the reduced luminance atlas is assembled."""

    def read_texture(path: str) -> Image.Image:
        asset = minimap_assets.get(path)
        if asset is None:
            raise FileNotFoundError(f"找不到地图纹理资源: {path}")
        raw = read_bundle_bytes(data_dir, "default_package", default_mf, asset)
        return decode_texture2d(unitypy, raw, path)

    if not cell_info.strip():
        path = f"{MINIMAP_ASSET_PREFIX}{area_map_rel.lstrip('/')}"
        with read_texture(path) as image:
            return grayscale_reference(image, reference_size(*image.size)), image.size, None

    rows, cols, tile_size = parse_pipe_ints(cell_info)
    original = (cols * tile_size, rows * tile_size)
    width, height = reference_size(*original)
    canvas = Image.new("L", (width, height))
    for row in range(rows):
        top, bottom = round(row * height / rows), round((row + 1) * height / rows)
        for col in range(cols):
            left, right = round(col * width / cols), round((col + 1) * width / cols)
            path = f"{MINIMAP_ASSET_PREFIX}UI/Texture/MiniMap/{area_id}/tex_miniMap_{area_id}_{row}_{col}.png"
            with read_texture(path) as tile:
                if tile.size != (tile_size, tile_size):
                    raise ValueError(f"瓦片尺寸异常: {path} {tile.size}")
                canvas.paste(grayscale_reference(tile, (right - left, bottom - top)), (left, top))
    return canvas, original, [rows, cols, tile_size]


# ---------------------------------------------------------------------------
# Teleport point extraction
# ---------------------------------------------------------------------------


def _extract_home_roadsigns(
    scene_id: int,
    wm_rows: list[LrgbRow],
    borth_by_id: dict[int, tuple[LrgbRow, str]],
    proj: MapProjection,
) -> list[TeleportEntry]:
    """Extract fast-travel roadsign teleports inside Home scenes (e.g. scene 701)."""
    roadsigns: list[tuple[LrgbRow, set[int]]] = []
    all_target_ids: set[int] = set()
    for row in wm_rows:
        opts = [x.strip() for x in str(row.get("interactOptions", "")).split("|") if x.strip()]
        if str(HOME_ROADSIGN_INTERACT_ID) not in opts:
            continue
        targets: set[int] = set()
        for part in str(row.get("interactOverrideParams", "")).split("|"):
            prefix = f"{HOME_ROADSIGN_INTERACT_ID}#"
            if part.startswith(prefix):
                val = part[len(prefix) :].strip()
                if val.isdigit():
                    targets.add(int(val))
        if targets:
            roadsigns.append((row, targets))
            all_target_ids |= targets

    if not roadsigns:
        return []

    results: list[TeleportEntry] = []
    for wm_row, targets in roadsigns:
        pos_vals = parse_pipe_floats(str(wm_row.get("position", "")))
        if len(pos_vals) < 3:
            continue
        wx, wy, wz = pos_vals[:3]

        # Identify which borthpos belongs to this roadsign:
        # prefer the missing ID in all_target_ids, validated/broken by nearest 3D distance.
        candidates = all_target_ids - targets
        best_bid: int | None = None
        best_dist = float("inf")
        search_pool = candidates if candidates else all_target_ids
        for bid in search_pool:
            bentry = borth_by_id.get(bid)
            if bentry is None:
                continue
            brow, _bnm = bentry
            if int(brow.get("cityId", -1)) != scene_id:
                continue
            bvals = parse_pipe_floats(str(brow.get("borthPoint", "")))
            if len(bvals) < 3:
                continue
            dist = math.hypot(bvals[0] - wx, bvals[2] - wz)
            if dist < best_dist:
                best_dist = dist
                best_bid = bid

        if best_bid is None:
            continue

        brow, bname = borth_by_id[best_bid]
        bvals = parse_pipe_floats(str(brow.get("borthPoint", "")))
        px, py = proj.world_to_pixel(wx, wz)
        spx, spy = proj.world_to_pixel(bvals[0], bvals[2])
        results.append(
            {
                "id": best_bid,
                "name": bname or f"home_roadsign_{best_bid}",
                "category": "home_roadsign",
                "mark_type": 100,
                "mark_type_name": "家园路牌传送",
                "worldmap_id": int(wm_row["id"]),
                "pos_id": best_bid,
                "pixel": [round(px, 2), round(py, 2)],
                "pixel_int": [round(px), round(py)],
                "world_pos": [round(wx, 4), round(wy, 4), round(wz, 4)],
                "spawn_pixel": [round(spx, 2), round(spy, 2)],
                "spawn_pixel_int": [round(spx), round(spy)],
                "spawn_world_pos": [round(bvals[0], 4), round(bvals[1], 4), round(bvals[2], 4)],
                "icon": "UI/Icon/MapNode/tex_icon_mapnode_homejump.png",
            }
        )
    return results


def extract_scene_teleports(
    archive: TableArchive,
    lang: str,
    scene_id: int,
    city_type: int,
    proj: MapProjection,
    *,
    include_hidden: bool = False,
) -> list[TeleportEntry]:
    """Extract all teleport waypoints and their pixel coordinates for *scene_id*."""
    filter_tbl = archive.get_table("world_filter")
    filter_lmap = archive.get_lang_map("world_filter", lang)
    filter_names = {
        int(r["id"]): archive.get_localized_field(filter_tbl, filter_lmap, r, "name") for r in filter_tbl.rows
    }

    borth_tbl = archive.get_table("world_borthpos")
    borth_lmap = archive.get_lang_map("world_borthpos", lang)
    borth_by_id: dict[int, tuple[LrgbRow, str]] = {
        int(r["id"]): (r, archive.get_localized_field(borth_tbl, borth_lmap, r, "name")) for r in borth_tbl.rows
    }

    wm_table_name = f"worldmap_{scene_id}"
    wm_rows = archive.get_table(wm_table_name).rows if archive.has_table(wm_table_name) else []
    wm_by_id = {int(r["id"]): r for r in wm_rows}

    mark_tbl = archive.get_table("world_filter_mark")
    mark_lmap = archive.get_lang_map("world_filter_mark", lang)

    teleports: list[TeleportEntry] = []
    for row in mark_tbl.rows:
        if int(row["worldId"]) != scene_id:
            continue
        if not include_hidden and int(row.get("showIf", 0)) != 0:
            continue

        mark_type = int(row["markType"])
        pos_id = int(row.get("posId", 0))
        boss_pos_id = int(row.get("bossPosId", 0))

        if mark_type in TELEPORT_POS_MARK_TYPES and pos_id > 0:
            effective_pos_id = pos_id
        elif mark_type in TELEPORT_BOSS_MARK_TYPES and boss_pos_id > 0:
            effective_pos_id = boss_pos_id
        else:
            continue

        wm_id = int(row.get("worldmapId", 0))
        wm_row = wm_by_id.get(wm_id)
        if wm_row is None:
            continue
        wpos = parse_pipe_floats(str(wm_row.get("position", "")))
        if len(wpos) < 3:
            continue
        wx, wy, wz = wpos[:3]
        px, py = proj.world_to_pixel(wx, wz)

        category = CATEGORY_BY_MARK_TYPE.get(mark_type, f"type_{mark_type}")
        entry: TeleportEntry = {
            "id": int(row["id"]),
            "name": archive.get_localized_field(mark_tbl, mark_lmap, row, "name"),
            "category": category,
            "mark_type": mark_type,
            "mark_type_name": filter_names.get(mark_type, ""),
            "worldmap_id": wm_id,
            "pos_id": effective_pos_id,
            "pixel": [round(px, 2), round(py, 2)],
            "pixel_int": [round(px), round(py)],
            "world_pos": [round(wx, 4), round(wy, 4), round(wz, 4)],
            "icon": str(row.get("icon", "")),
        }

        bentry = borth_by_id.get(effective_pos_id)
        if bentry is not None:
            brow, _ = bentry
            target_scene_id = int(brow.get("cityId", scene_id))
            bvals = parse_pipe_floats(str(brow.get("borthPoint", "")))
            if target_scene_id != scene_id:
                entry["category"] = "cross_map_transfer"
                entry["target_scene_id"] = target_scene_id
            if len(bvals) >= 3:
                entry["spawn_world_pos"] = [round(bvals[0], 4), round(bvals[1], 4), round(bvals[2], 4)]
                if target_scene_id == scene_id:
                    spx, spy = proj.world_to_pixel(bvals[0], bvals[2])
                    entry["spawn_pixel"] = [round(spx, 2), round(spy, 2)]
                    entry["spawn_pixel_int"] = [round(spx), round(spy)]

        teleports.append(entry)

    if city_type == HOME_WORLD_CITY_TYPE:
        teleports.extend(_extract_home_roadsigns(scene_id, wm_rows, borth_by_id, proj))

    teleports.sort(key=lambda t: (CATEGORY_SORT_ORDER.get(t["category"], 99), t["id"]))
    return teleports


# ---------------------------------------------------------------------------
# Candidate area selection & verification overlay
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class AreaCandidate:
    area_id: int
    scene_id: int
    city_type: int
    art_scene: str
    name: str
    area_map: str
    cell_info: str
    projection: MapProjection
    teleports: list[TeleportEntry]


def collect_target_areas(
    archive: TableArchive,
    lang: str,
    minimap_assets: dict[str, PackageAsset],
    *,
    include_all_areas: bool = False,
    include_hidden: bool = False,
    area_ids: set[int] | None = None,
) -> list[AreaCandidate]:
    """Select areas to extract from ``world_area`` joined with ``world_city``."""
    area_tbl = archive.get_table("world_area")
    area_lmap = archive.get_lang_map("world_area", lang)
    city_tbl = archive.get_table("world_city")
    city_by_id = {int(r["id"]): r for r in city_tbl.rows}

    raw_candidates: list[AreaCandidate] = []
    for row in area_tbl.rows:
        area_id = int(row["id"])
        if area_ids is not None and area_id not in area_ids:
            continue

        area_map = str(row.get("areaMap", "")).strip()
        if not area_map or area_map.endswith(PLACEHOLDER_MINIMAP_BASENAME):
            continue

        scene_id = int(row["sceneId"])
        city_row = city_by_id.get(scene_id, {})
        city_type = int(city_row.get("type", 0))
        art_scene = str(city_row.get("artScene", "")).strip()
        name = archive.get_localized_field(area_tbl, area_lmap, row, "name")
        cell_info = str(row.get("cellInfo", "")).strip()

        # Verify texture asset actually exists in default_package
        if cell_info:
            first_tile = f"{MINIMAP_ASSET_PREFIX}UI/Texture/MiniMap/{area_id}/tex_miniMap_{area_id}_0_0.png"
            if first_tile not in minimap_assets:
                continue
        else:
            tex_asset = f"{MINIMAP_ASSET_PREFIX}{area_map.lstrip('/')}"
            if tex_asset not in minimap_assets:
                continue

        map_size = parse_pipe_floats(str(row.get("mapSize", "")))
        scene_size = parse_pipe_floats(str(row.get("sceneSize", "")))
        map_offset = parse_pipe_floats(str(row.get("mapOffset", "")))
        if len(map_size) < 2 or len(scene_size) < 2 or len(map_offset) < 2:
            continue
        if scene_size[0] <= 0 or scene_size[1] <= 0:
            continue

        if not include_all_areas and area_ids is None:
            if int(row.get("mainArea", 0)) != 0:
                continue
            if not name:
                continue
            if city_type not in PLAYABLE_WORLD_CITY_TYPES:
                continue

        proj = MapProjection(
            width=round(map_size[0]),
            height=round(map_size[1]),
            scene_width=scene_size[0],
            scene_height=scene_size[1],
            offset_x=map_offset[0],
            offset_z=map_offset[1],
            rotation_deg=float(row.get("mapRotation", 0.0)),
        )
        teleports = extract_scene_teleports(archive, lang, scene_id, city_type, proj, include_hidden=include_hidden)

        # In default mode, keep overworld/city/home big maps (tiled or containing teleports)
        if not include_all_areas and area_ids is None and not cell_info and not teleports:
            continue

        raw_candidates.append(
            AreaCandidate(
                area_id=area_id,
                scene_id=scene_id,
                city_type=city_type,
                art_scene=art_scene,
                name=name or str(area_id),
                area_map=area_map,
                cell_info=cell_info,
                projection=proj,
                teleports=teleports,
            )
        )

    # Deduplicate mirror scenes sharing identical areaMap texture (e.g. 200000 vs 201000)
    if area_ids is None:
        best_by_tex: dict[str, AreaCandidate] = {}
        for cand in raw_candidates:
            key = f"tiled:{cand.area_id}" if cand.cell_info else cand.area_map
            prev = best_by_tex.get(key)
            if prev is None or (len(cand.teleports), -cand.scene_id) > (len(prev.teleports), -prev.scene_id):
                best_by_tex[key] = cand
        candidates = list(best_by_tex.values())
    else:
        candidates = raw_candidates

    candidates.sort(key=lambda c: c.area_id)
    return candidates


def render_verification_overlay(
    image: Image.Image, original_size: tuple[int, int], teleports: list[TeleportEntry], out_path: Path
) -> None:
    """Save a downsampled visual QA image with plotted teleport crosshairs."""
    preview = image.convert("RGB")
    sx, sy = image.width / original_size[0], image.height / original_size[1]
    draw = ImageDraw.Draw(preview)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 22)
    except OSError:
        font = ImageFont.load_default()

    palette = {
        "transfer_node": (255, 50, 50),
        "sub_transfer_node": (0, 225, 255),
        "cross_map_transfer": (255, 110, 180),
        "home_roadsign": (255, 60, 60),
        "commission": (255, 220, 0),
        "abyss_tower": (240, 80, 255),
        "boss": (255, 140, 0),
        "mythical_boss": (185, 80, 255),
    }

    for idx, tp in enumerate(teleports):
        px, py = tp["pixel"]
        x, y = px * sx, py * sy
        color = palette.get(tp["category"], (255, 255, 255))
        draw.ellipse((x - 14, y - 14, x + 14, y + 14), outline=color, width=4)
        draw.line((x - 22, y, x + 22, y), fill=color, width=3)
        draw.line((x, y - 22, x, y + 22), fill=color, width=3)
        label = f"{idx}:{tp['name']}"
        bbox = draw.textbbox((x + 18, y - 14), label, font=font)
        draw.rectangle((bbox[0] - 2, bbox[1] - 2, bbox[2] + 4, bbox[3] + 2), fill=(0, 0, 0))
        draw.text((x + 18, y - 14), label, fill=color, font=font)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    preview.save(out_path, format="PNG")


# ---------------------------------------------------------------------------
# End-to-end extraction pipeline
# ---------------------------------------------------------------------------


def extract_maps(
    data_dir: Path,
    output_dir: Path,
    *,
    lang: str | None = None,
    include_all_areas: bool = False,
    include_hidden: bool = False,
    area_ids: set[int] | None = None,
    verify_overlay_dir: Path | None = None,
) -> list[MapSummary]:
    """Extract compact grayscale references and native teleport coordinates from *data_dir* into *output_dir*."""
    t0 = time.perf_counter()
    unitypy = _configure_unitypy()

    # 1. Load VStringPool from raw_base_package (asset_path_vs == 1)
    rb_mf = YooManifest(find_latest_manifest(data_dir, "raw_base_package"))
    vstr_assets = [a for a in rb_mf.assets if a.asset_path_vs == 1]
    if not vstr_assets:
        raise RuntimeError("未在 raw_base_package 中找到 vstring.bytes (asset_path_vs == 1)")
    vstr_bundle = rb_mf.bundles[vstr_assets[0].bundle_id]
    vstr_path = resolve_pack_file(data_dir, "raw_base_package", rb_mf.bundle_pack_filename(vstr_bundle))
    vsp = VStringPool(vstr_path)

    # 2. Load table_data.bytes from raw_streaming_package
    rs_mf = YooManifest(find_latest_manifest(data_dir, "raw_streaming_package"))
    td_asset = next((a for a in rs_mf.assets if vsp.get(a.asset_path_vs) == TABLE_DATA_ASSET_PATH), None)
    if td_asset is None:
        raise RuntimeError(f"未在 raw_streaming_package 中找到 {TABLE_DATA_ASSET_PATH}")
    td_bundle = rs_mf.bundles[td_asset.bundle_id]
    td_path = resolve_pack_file(data_dir, "raw_streaming_package", rs_mf.bundle_pack_filename(td_bundle))
    archive = TableArchive(td_path, vsp)

    if not archive.languages:
        raise RuntimeError("table_data.bytes 中未找到任何本地化语言表")
    chosen_lang = lang if lang is not None else archive.languages[0]
    if chosen_lang not in archive.lang_index:
        raise ValueError(f"语言 {chosen_lang!r} 不存在（可用: {', '.join(archive.languages)}）")

    # 3. Index MiniMap texture assets from default_package
    def_mf = YooManifest(find_latest_manifest(data_dir, "default_package"))
    minimap_assets: dict[str, PackageAsset] = {}
    for asset in def_mf.assets:
        ap = vsp.get(asset.asset_path_vs)
        if ap.startswith(f"{MINIMAP_ASSET_PREFIX}UI/Texture/MiniMap/"):
            minimap_assets[ap] = asset

    # 4. Discover areas and extract grayscale reference + teleport JSON
    candidates = collect_target_areas(
        archive,
        chosen_lang,
        minimap_assets,
        include_all_areas=include_all_areas,
        include_hidden=include_hidden,
        area_ids=area_ids,
    )
    if not candidates:
        raise RuntimeError("未找到符合条件的地图区域")

    output_dir.mkdir(parents=True, exist_ok=True)
    summaries: list[MapSummary] = []

    print(f"数据源: {data_dir} (lang={chosen_lang}, default_package v{def_mf.package_version})")
    print(f"目标目录: {output_dir}")
    print(f"待提取地图数: {len(candidates)}")

    for cand in candidates:
        t_map = time.perf_counter()
        folder_name = str(cand.area_id)
        map_dir = output_dir / folder_name
        map_dir.mkdir(parents=True, exist_ok=True)

        image, original, tile_grid = extract_map_reference(
            unitypy,
            data_dir,
            def_mf,
            minimap_assets,
            cand.area_id,
            cand.area_map,
            cand.cell_info,
        )

        # All stored geometry uses native texture dimensions, independently of the reference size.
        if original != (cand.projection.width, cand.projection.height):
            proj = MapProjection(
                width=original[0],
                height=original[1],
                scene_width=cand.projection.scene_width,
                scene_height=cand.projection.scene_height,
                offset_x=cand.projection.offset_x,
                offset_z=cand.projection.offset_z,
                rotation_deg=cand.projection.rotation_deg,
            )
            teleports = extract_scene_teleports(
                archive, chosen_lang, cand.scene_id, cand.city_type, proj, include_hidden=include_hidden
            )
        else:
            proj = cand.projection
            teleports = cand.teleports

        reference_path = map_dir / "reference.jpg"
        image.save(reference_path, format="JPEG", quality=82, optimize=True)

        meta = {
            "area_id": cand.area_id,
            "scene_id": cand.scene_id,
            "name": cand.name,
            "art_scene": cand.art_scene,
            "width": original[0],
            "height": original[1],
            "reference_size": list(image.size),
            "is_home": cand.city_type == HOME_WORLD_CITY_TYPE,
            "tiled": tile_grid is not None,
            "tile_grid": tile_grid,
            "map_offset": [proj.offset_x, proj.offset_z],
            "map_rotation": proj.rotation_deg,
            "scene_size": [proj.scene_width, proj.scene_height],
            "coordinate_origin": "top_left",
            "teleports": teleports,
        }
        json_path = map_dir / "map.json"
        json_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if verify_overlay_dir is not None:
            render_verification_overlay(image, original, teleports, verify_overlay_dir / f"verify_{cand.area_id}.png")

        reference_mb = reference_path.stat().st_size / (1024 * 1024)
        elapsed_map = time.perf_counter() - t_map
        print(
            f"  [OK] {folder_name} ({cand.name}, scene={cand.scene_id}): "
            f"{image.width}x{image.height} {image.mode} ({reference_mb:.2f} MB), "
            f"{len(teleports)} 个传送点 ({elapsed_map:.1f}s)"
        )
        summaries.append(
            {
                "folder": str(map_dir),
                "area_id": cand.area_id,
                "scene_id": cand.scene_id,
                "name": cand.name,
                "art_scene": cand.art_scene,
                "width": original[0],
                "height": original[1],
                "reference_bytes": reference_path.stat().st_size,
                "teleport_count": len(teleports),
            }
        )

    print(f"全部完成，共提取 {len(summaries)} 张地图，耗时 {time.perf_counter() - t0:.1f}s。")
    return summaries


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="从《蓝色星原：旅谣》游戏文件提取定位用灰度底图与传送点坐标。")
    parser.add_argument(
        "--game-dir",
        type=Path,
        default=None,
        help="游戏根目录、游戏本体目录或 *_Data 目录（如 D:\\AzurPromilia 或 D:\\YostarGames）；省略时自动检测",
    )
    parser.add_argument(
        "--server",
        choices=("auto", "cn", "jp"),
        default="auto",
        help="未指定 --game-dir 时自动检测的服务器（默认 auto：优先国服，其次日服）",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"输出根目录，每张地图保存至 <output>/<area_id>/（默认: {DEFAULT_OUTPUT_DIR}）",
    )
    parser.add_argument(
        "--lang",
        default=None,
        help="覆盖表数据本地化语言代码（如 chs / jp），默认自动使用客户端内置语言",
    )
    parser.add_argument(
        "--include-all-areas",
        action="store_true",
        help="同时提取室内小地图、序章地图与未命名地下子区域",
    )
    parser.add_argument(
        "--include-hidden",
        action="store_true",
        help="包含 showIf != 0 的隐藏/特殊任务传送标记",
    )
    parser.add_argument(
        "--area-ids",
        type=int,
        nargs="+",
        default=None,
        help="仅提取指定的 world_area ID 列表（如 --area-ids 100000 101000）",
    )
    parser.add_argument(
        "--verify-overlay",
        type=Path,
        default=None,
        help="可选：将带传送点十字标注的缩放检查图输出到此目录，用于人工核对坐标",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    data_dir = resolve_game_data_dir(args.game_dir, server=args.server)
    extract_maps(
        data_dir,
        args.output,
        lang=args.lang,
        include_all_areas=args.include_all_areas,
        include_hidden=args.include_hidden,
        area_ids=set(args.area_ids) if args.area_ids else None,
        verify_overlay_dir=args.verify_overlay,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
