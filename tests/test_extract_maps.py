from __future__ import annotations

import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

from tools import extract_maps as em
from tools import game_assets as formats

ROOT = Path(__file__).resolve().parents[1]
MAP_DIR = ROOT / "assets" / "map"


def _encode_base38_u64(text: str) -> int:
    val = 0
    for ch in text:
        val = val * 38 + formats.BASE38_ALPHABET.index(ch)
    return val


def _encrypt_mmap_xor(payload: bytes, xk: bytes) -> bytes:
    assert len(xk) == 4096
    padder = crypto_padding.PKCS7(128).padder()
    padded = padder.update(xk) + padder.finalize()
    encryptor = Cipher(algorithms.AES(formats.MMAP_XOR_AES_KEY), modes.CBC(formats.MMAP_XOR_AES_IV)).encryptor()
    key_enc = encryptor.update(padded) + encryptor.finalize()
    data_start = 8 + len(key_enc)
    xk_arr = np.frombuffer(xk, dtype=np.uint8)
    enc_payload = formats.xor_transform_mmap(payload, data_start, xk_arr)
    return struct.pack("<II", 1, len(key_enc)) + key_enc + enc_payload


def _pack_lrgb_str(text: str, force_len_bytes: int | None = None) -> bytes:
    raw = text.encode("utf-8")
    if force_len_bytes is None:
        if len(raw) == 0:
            force_len_bytes = 0
        elif len(raw) <= 0xFF:
            force_len_bytes = 1
        elif len(raw) <= 0xFFFF:
            force_len_bytes = 2
        else:
            force_len_bytes = 4
    tag = (force_len_bytes << 4) | 0x06
    if force_len_bytes == 0:
        return bytes([tag])
    if force_len_bytes == 1:
        return bytes([tag, len(raw)]) + raw
    if force_len_bytes == 2:
        return struct.pack(">BH", tag, len(raw)) + raw
    if force_len_bytes == 4:
        return struct.pack(">BI", tag, len(raw)) + raw
    raise ValueError(force_len_bytes)


class _StubVStringPool:
    def __init__(self, strings: dict[int, str]) -> None:
        self._strings = strings

    def get(self, idx: int) -> str:
        return self._strings.get(idx, "")


class TestExtractMapsAlgorithms(unittest.TestCase):
    @patch("tools.extract_maps.extract_maps")
    def test_tw_map_export_keeps_the_chinese_source_names(self, extract):
        with tempfile.TemporaryDirectory() as tmp:
            em.main(["--server", "tw", "--cache", tmp])
            resources, output = extract.call_args.args
            self.assertEqual(output, Path(tmp) / "tw" / resources.version / "map")
            em.main(["--server", "tw", "--output", tmp])
            self.assertEqual(extract.call_args.args[1], Path(tmp))
            em.main([])
            self.assertEqual(extract.call_args.args[1], MAP_DIR)
            em.main(["--server", "jp"])
            self.assertEqual(extract.call_args.args[1], MAP_DIR)

    def test_base38_and_hash128_decoding(self) -> None:
        self.assertEqual(formats.decode_base38_u64(0), "")
        part1 = "l6id5lhgpsn"
        part2 = "ucovamff5a.r"
        lo = _encode_base38_u64(part1)
        hi = _encode_base38_u64(part2)
        self.assertEqual(formats.decode_hash128_str(lo, hi), part1 + part2)

    def test_mmap_xor_reader_roundtrip_across_pages(self) -> None:
        rng = np.random.default_rng(42)
        xk = rng.integers(0, 256, size=4096, dtype=np.uint8).tobytes()
        # Span more than two 4096-byte pages to exercise page-dependent shift indexing
        payload = bytes((i * 31 + 7) & 0xFF for i in range(10000))
        encrypted = _encrypt_mmap_xor(payload, xk)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.bytes"
            path.write_bytes(encrypted)
            with formats.MMapXorReader(path) as reader:
                self.assertEqual(reader.read_all_payload(), payload)
                # Cross-page random-access slice
                offset = 3900
                length = 500
                self.assertEqual(
                    reader.read_at(reader.data_start + offset, length),
                    payload[offset : offset + length],
                )

    def test_lrgb_table_parser_and_string_tag_widths(self) -> None:
        long_cmt_2 = "注" * 120  # 360 UTF-8 bytes (> 255 -> 0x26 tag)
        long_cmt_4 = "长注释" * 20
        comments_blob = (
            _pack_lrgb_str("", 0)
            + _pack_lrgb_str("名称", 1)
            + _pack_lrgb_str(long_cmt_2, 2)
            + _pack_lrgb_str(long_cmt_4, 4)
            + _pack_lrgb_str("标志", 1)
        )
        types = ["int", "string", "float", "int64", "bool"]
        names = ["id", "name", "ratio", "big_id", "enabled"]
        types_blob = b"".join(_pack_lrgb_str(t) for t in types)
        names_blob = b"".join(_pack_lrgb_str(n) for n in names)

        row_fmt = "<iIfqI"
        row_width = struct.calcsize(row_fmt)
        rows_raw = struct.pack(row_fmt, 100, 1, 1.5, 1 << 40, 1) + struct.pack(row_fmt, 200, 0, -2.25, -5, 0)
        header = (
            formats.LRGB_MAGIC
            + struct.pack(">6I", len(names), 2, 0, len(comments_blob), len(types_blob), len(names_blob))
            + struct.pack("<I", len(rows_raw))
        )
        raw_table = header + comments_blob + types_blob + names_blob + struct.pack("<II", row_width, 0) + rows_raw

        vsp = _StubVStringPool({1: "新芽山谷"})
        parsed = formats.parse_lrgb_table(raw_table, vsp)
        self.assertEqual(parsed.names, names)
        self.assertEqual(parsed.types, types)
        self.assertEqual(parsed.comments, ["", "名称", long_cmt_2, long_cmt_4, "标志"])
        self.assertEqual(len(parsed.rows), 2)
        self.assertEqual(parsed.rows[0]["id"], 100)
        self.assertEqual(parsed.rows[0]["name"], "新芽山谷")
        ratio0 = parsed.rows[0]["ratio"]
        assert isinstance(ratio0, float)
        self.assertAlmostEqual(ratio0, 1.5, places=6)
        self.assertEqual(parsed.rows[0]["big_id"], 1 << 40)
        self.assertTrue(parsed.rows[0]["enabled"])
        self.assertEqual(parsed.rows[1]["name"], "")
        ratio1 = parsed.rows[1]["ratio"]
        assert isinstance(ratio1, float)
        self.assertAlmostEqual(ratio1, -2.25, places=6)
        self.assertFalse(parsed.rows[1]["enabled"])

    def test_map_projection_orientations_and_roundtrip(self) -> None:
        cases = [
            (0.0, (10.0, 0.0), (50.0, 0.0)),  # +x -> +px
            (0.0, (0.0, 10.0), (0.0, -50.0)),  # +z -> -py (north is up)
            (90.0, (0.0, 10.0), (50.0, 0.0)),  # Home rot=90: +z -> +px
            (90.0, (10.0, 0.0), (0.0, 50.0)),  # Home rot=90: +x -> +py
            (180.0, (10.0, 0.0), (-50.0, 0.0)),  # Village rot=180: +x -> -px
            (180.0, (0.0, 10.0), (0.0, 50.0)),  # Village rot=180: +z -> +py
        ]
        for rot, (dx, dz), (exp_dpx, exp_dpy) in cases:
            with self.subTest(rot=rot, dx=dx, dz=dz):
                proj = em.MapProjection(
                    width=1000,
                    height=1000,
                    scene_width=200.0,
                    scene_height=200.0,
                    offset_x=100.0,
                    offset_z=-50.0,
                    rotation_deg=rot,
                )
                # Map center maps to (width/2, height/2) for any rotation
                cx, cy = proj.world_to_pixel(100.0, -50.0)
                self.assertAlmostEqual(cx, 500.0, places=9)
                self.assertAlmostEqual(cy, 500.0, places=9)

                px, py = proj.world_to_pixel(100.0 + dx, -50.0 + dz)
                self.assertAlmostEqual(px - 500.0, exp_dpx, places=9)
                self.assertAlmostEqual(py - 500.0, exp_dpy, places=9)

                wx, wz = proj.pixel_to_world(px, py)
                self.assertAlmostEqual(wx, 100.0 + dx, places=9)
                self.assertAlmostEqual(wz, -50.0 + dz, places=9)

        # Arbitrary angle roundtrip (e.g. Fulis City-State -78.847 deg)
        proj_rot = em.MapProjection(
            width=8192,
            height=8192,
            scene_width=4000.0,
            scene_height=4000.0,
            offset_x=175.0,
            offset_z=-200.0,
            rotation_deg=-78.847,
        )
        px, py = proj_rot.world_to_pixel(512.34, -876.54)
        wx, wz = proj_rot.pixel_to_world(px, py)
        self.assertAlmostEqual(wx, 512.34, places=9)
        self.assertAlmostEqual(wz, -876.54, places=9)

    def test_reference_composites_before_resizing(self) -> None:
        image = Image.new("RGBA", (64, 32), (255, 255, 255, 0))
        image.paste((0, 0, 0, 255), (32, 0, 64, 32))
        reference = em.grayscale_reference(image, (16, 8))
        self.assertEqual(reference.mode, "L")
        self.assertEqual(reference.size, (16, 8))
        self.assertEqual(reference.getpixel((2, 4)), 55)
        self.assertEqual(reference.getpixel((13, 4)), 0)
        self.assertEqual(em.reference_size(8192, 4096), (1536, 768))


class TestExtractedMapAssets(unittest.TestCase):
    def test_core_maps_extracted_and_consistent(self) -> None:
        self.assertTrue(MAP_DIR.is_dir(), f"缺少地图资源目录 {MAP_DIR}")

        expected_maps = {
            "100000": (8192, 8192, 20),
            "101000": (8192, 8192, 18),
            "200000": (2048, 2048, 2),
            "701001": (8192, 8192, 4),
        }
        found_dirs = {p.name: p for p in MAP_DIR.iterdir() if p.is_dir()}
        for area_key, (exp_w, exp_h, exp_tp_cnt) in expected_maps.items():
            with self.subTest(area_id=area_key):
                self.assertIn(area_key, found_dirs)
                meta = json.loads((found_dirs[area_key] / "map.json").read_text(encoding="utf-8"))
                self.assertEqual(str(meta["area_id"]), area_key)
                self.assertEqual((meta["width"], meta["height"]), (exp_w, exp_h))
                self.assertEqual(len(meta["teleports"]), exp_tp_cnt)

        for area_key, folder in sorted(found_dirs.items()):
            with self.subTest(map_folder=area_key):
                self.assertTrue(area_key.isascii() and area_key.isdigit(), f"地图目录名应为数字 area_id: {area_key}")
                for child in folder.rglob("*"):
                    self.assertTrue(child.name.isascii(), f"路径名包含非 ASCII 字符: {child}")
                reference = folder / "reference.jpg"
                json_path = folder / "map.json"
                self.assertTrue(reference.is_file(), f"缺少 {reference}")
                self.assertTrue(json_path.is_file(), f"缺少 {json_path}")

                meta = json.loads(json_path.read_text(encoding="utf-8"))
                self.assertEqual(str(meta["area_id"]), area_key)
                self.assertEqual(meta["coordinate_origin"], "top_left")

                with Image.open(reference) as img:
                    self.assertEqual(img.format, "JPEG")
                    self.assertEqual(img.size, tuple(meta["reference_size"]))
                    self.assertEqual(img.size, em.reference_size(meta["width"], meta["height"]))
                    self.assertEqual(img.mode, "L")

                proj = em.MapProjection(
                    width=meta["width"],
                    height=meta["height"],
                    scene_width=meta["scene_size"][0],
                    scene_height=meta["scene_size"][1],
                    offset_x=meta["map_offset"][0],
                    offset_z=meta["map_offset"][1],
                    rotation_deg=meta["map_rotation"],
                )

                seen_keys: set[tuple[str, int]] = set()
                for tp in meta["teleports"]:
                    self.assertTrue(tp["name"], f"空传送点名称: {tp}")
                    key = (tp["category"], tp["id"])
                    self.assertNotIn(key, seen_keys)
                    seen_keys.add(key)

                    px, py = tp["pixel"]
                    self.assertTrue(0 <= px <= meta["width"], f"{tp['name']} px 越界: {px}")
                    self.assertTrue(0 <= py <= meta["height"], f"{tp['name']} py 越界: {py}")
                    self.assertEqual(tp["pixel_int"], [round(px), round(py)])

                    wx, _wy, wz = tp["world_pos"]
                    calc_px, calc_py = proj.world_to_pixel(wx, wz)
                    self.assertAlmostEqual(px, calc_px, delta=0.02)
                    self.assertAlmostEqual(py, calc_py, delta=0.02)

                    if "spawn_pixel" in tp:
                        spx, spy = tp["spawn_pixel"]
                        self.assertEqual(tp["spawn_pixel_int"], [round(spx), round(spy)])
                        swx, _swy, swz = tp["spawn_world_pos"]
                        calc_spx, calc_spy = proj.world_to_pixel(swx, swz)
                        self.assertAlmostEqual(spx, calc_spx, delta=0.02)
                        self.assertAlmostEqual(spy, calc_spy, delta=0.02)


if __name__ == "__main__":
    unittest.main()
