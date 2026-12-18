"""YooAsset 清单、资源表和纹理解码。仅供离线生成项目数据的工具使用。"""

from __future__ import annotations

import struct
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

import numpy as np
from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

UNITY_FALLBACK_VERSION = "2022.3.62f3"
UNITYCN_SIGNATURE = b"#$manjuuunity*!@"
UNITYCN_DECRYPT_KEY = b"z4l23bh5#35h&321"

MMAP_XOR_AES_KEY = bytes.fromhex("c622794f63860f3c6e18132e2f08892aff235ae89110595c1f1e3092c81cf297")
MMAP_XOR_AES_IV = bytes.fromhex("9774562a1898c9f71b4a3a0af29edfeb")

YOO_MANIFEST_MAGIC = 0x00594F4F
BASE38_ALPHABET = " 0123456789abcdefghijklmnopqrstuvwxyz."

LRGB_MAGIC = b"LRGB1001"
TABLE_DATA_ASSET_PATH = "Assets/ResourcesAssets/Config/NewTableMMap/table_data.bytes"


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
    # The XOR pattern repeats every 256 pages. Avoid allocating several int64
    # arrays the size of the entire string pool (over 120 MB on PC).
    page_size = 4096
    first_page, offset = divmod(file_pos, page_size)
    pages = min(256, (offset + arr.size + page_size - 1) // page_size)
    shifts = xor_key_table[(np.arange(pages) + first_page) % 256]
    pattern = xor_key_table[(shifts[:, None] + np.arange(page_size, dtype=np.uint16)) % page_size].ravel()
    if offset:
        pattern = np.roll(pattern, -offset)
    output = np.empty_like(arr)
    for start in range(0, arr.size, pattern.size):
        block = arr[start : start + pattern.size]
        np.bitwise_xor(block, pattern[: block.size], out=output[start : start + block.size])
    return output.tobytes()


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

        # CDN downloads use pack resource names, not individual bundle hashes.
        hash_count = read_i32()
        pos += hash_count * 16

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


class UnityPyModule(Protocol):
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


def configure_unitypy() -> UnityPyModule:
    import UnityPy
    import UnityPy.config
    import UnityPy.helpers.ArchiveStorageManager as asm

    cast(_UnityPyConfig, UnityPy.config).FALLBACK_UNITY_VERSION = UNITY_FALLBACK_VERSION
    cast(_UnityAsmModule, asm).UNITY3D_SIGNATURE = UNITYCN_SIGNATURE
    UnityPy.set_assetbundle_decrypt_key(UNITYCN_DECRYPT_KEY)
    return cast(UnityPyModule, UnityPy)


def decode_texture2d(unitypy: UnityPyModule, bundle_bytes: bytes, label: str) -> Image.Image:
    """Decode the Texture2D inside a decrypted UnityCN AssetBundle."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        env = unitypy.load(bundle_bytes)
        for obj in env.objects:
            if obj.type.name == "Texture2D":
                return obj.read().image
    raise RuntimeError(f"AssetBundle 中未找到 Texture2D: {label}")
