import gzip
import hashlib
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import requests

from tools.game_assets import YOO_MANIFEST_MAGIC, xor_transform_mmap
from tools.game_cdn import RELEASES, GameResources, package_language


def _manifest(version="123", payload=b"abcde", offset=1, crc=None, package="default_package"):
    def string(value):
        return struct.pack("<H", len(value)) + value.encode("ascii")

    return b"".join(
        (
            struct.pack("<I", YOO_MANIFEST_MAGIC),
            string("2.3.1"),
            bytes(11),
            string(""),
            string(package),
            string(version),
            string(""),
            struct.pack("<i6i", 1, 0, 1, 0, 0, 0, 0),
            struct.pack("<ii", 0, 1),
            struct.pack(
                "<qIiiiiiIqIiBBBB",
                3,
                zlib.crc32(payload[1:4]) if crc is None else crc,
                0,
                0,
                0,
                0,
                1,
                0,
                offset,
                0,
                0,
                0,
                0,
                0,
                0,
            ),
            struct.pack("<iii", 0, 0, 1),
            # Base38 string "a.r"
            struct.pack("<QQQQqII", (11 * 38 + 37) * 38 + 28, 0, 0, 0, len(payload), 0, zlib.crc32(payload)),
        )
    )


def _response(body):
    context = MagicMock()
    context.__enter__.return_value.iter_content.return_value = [body[:2], body[2:]]
    return context


def _responses(manifest):
    return [_response(hashlib.md5(manifest).hexdigest().encode("ascii")), _response(gzip.compress(manifest))]


class GameCdnTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)

    @patch("tools.game_cdn.requests.get")
    def test_tw_uses_its_own_pc_manifests_and_cache(self, get):
        resources = GameResources("tw", cache=self.cache)
        root = "https://l1-prod-patch-all-p3-cht.jimi-global.com/project-3/cht/windows"
        for package in ("raw_base_package", "raw_streaming_package", "default_package"):
            with self.subTest(package=package):
                version = resources.texture_version if package == "default_package" else resources.version
                manifest = _manifest(version, package=package)
                get.side_effect = _responses(manifest)
                path = resources.manifest(package).path
                stem = f"0release_{package}_{version}"
                self.assertEqual(
                    [c.args[0] for c in get.call_args_list[-2:]], [f"{root}/{stem}.{ext}" for ext in ("hash", "bytes")]
                )
                self.assertEqual(path, self.cache / "tw" / version / package / f"{stem}.bytes")
                self.assertEqual(path.read_bytes(), manifest)

    def test_tw_requires_cht_even_if_en_is_first(self):
        archive = MagicMock(languages=["en", "cht"])
        self.assertEqual(package_language("tw", archive), "cht")
        self.assertEqual(package_language("tw", archive, "en"), "en")
        archive.languages = ["en"]
        with self.assertRaisesRegex(ValueError, "cht"):
            package_language("tw", archive)

    @patch("tools.game_cdn.requests.get")
    def test_verified_slices_offline_reuse_and_cache_repair(self, get):
        get.side_effect = [*_responses(_manifest()), _response(b"abcde")]
        resources = GameResources("cn", "123", self.cache)
        self.assertEqual(resources.read_bundle(resources.textures.assets[0]), b"bcd")
        self.assertEqual(
            [call.args[0].rsplit("/", 1)[-1] for call in get.call_args_list],
            ["00_default_package_123.hash", "00_default_package_123.bytes", "a.r"],
        )
        cached = GameResources("cn", "123", self.cache)
        self.assertEqual(cached.read_bundle(cached.textures.assets[0]), b"bcd")
        self.assertEqual(get.call_count, 3)
        (cached.directory / "default_package" / "a.r").write_bytes(b"abcdf")
        get.side_effect = [_response(b"ab"), _response(b"abcde")]
        repaired = GameResources("cn", "123", self.cache)
        self.assertEqual(repaired.read_bundle(repaired.textures.assets[0]), b"bcd")
        self.assertEqual(get.call_count, 5)

    def test_pinned_texture_version_only_applies_to_the_matching_table_version(self):
        for server, release in RELEASES.items():
            with self.subTest(server=server):
                self.assertEqual(GameResources(server).texture_version, release.texture_version)
                self.assertEqual(GameResources(server, release.version).texture_version, release.texture_version)
                self.assertEqual(GameResources(server, "123").texture_version, "123")
                self.assertEqual(GameResources(server, release.version, texture_version="456").texture_version, "456")

    @patch("tools.game_cdn.requests.get")
    def test_split_release_validates_and_caches_each_package_by_its_own_version(self, get):
        resources = GameResources("jp", "124", self.cache, texture_version="123")
        for package, version in (
            ("raw_base_package", "124"),
            ("raw_streaming_package", "124"),
            ("default_package", "123"),
        ):
            with self.subTest(package=package):
                get.side_effect = _responses(_manifest(version, package=package))
                manifest = resources.manifest(package)
                filename = f"0release_{package}_{version}.bytes"
                self.assertTrue(get.call_args.args[0].endswith("/" + filename))
                self.assertEqual(manifest.path, self.cache / "jp" / version / package / filename)

        # A correct digest cannot make a table-version manifest valid for the texture package.
        get.side_effect = _responses(_manifest("124"))
        other = GameResources("jp", "124", self.cache, texture_version="122")
        with self.assertRaisesRegex(ValueError, "版本"):
            other.manifest("default_package")

    @patch("tools.game_cdn.requests.get")
    def test_mixed_versions_and_bad_manifest_digest_are_rejected(self, get):
        get.side_effect = _responses(_manifest(version="124"))
        with self.assertRaisesRegex(ValueError, "版本"):
            GameResources("jp", "123", self.cache).manifest("default_package")
        self.assertIn("/0release_default_package_123.hash", get.call_args_list[0].args[0])
        get.side_effect = [_response(b"0" * 32)] + [_response(b"bad") for _ in range(3)]
        resources = GameResources("cn", "123", self.cache)
        with self.assertRaisesRegex(RuntimeError, "校验失败"):
            resources.manifest("default_package")
        self.assertFalse(list(resources.directory.rglob("*.bytes")))

    @patch("tools.game_cdn.requests.get")
    def test_slice_bounds_and_crc(self, get):
        get.side_effect = _responses(_manifest(offset=4))
        resources = GameResources("cn", "123", self.cache)
        with self.assertRaisesRegex(ValueError, "越界"):
            resources.read_bundle(resources.textures.assets[0])
        self.assertEqual(get.call_count, 2)
        get.side_effect = [*_responses(_manifest(crc=0)), _response(b"abcde")]
        resources = GameResources("jp", "123", self.cache)
        with self.assertRaisesRegex(ValueError, "切片校验失败"):
            resources.read_bundle(resources.textures.assets[0])

    @patch("tools.game_cdn.requests.get")
    def test_invalid_paths_and_missing_version_do_not_fall_back(self, get):
        with self.assertRaises(ValueError):
            GameResources("cn", "../123", self.cache)
        with self.assertRaises(ValueError):
            GameResources("cn", "123", self.cache, texture_version="../123")
        with self.assertRaises(ValueError):
            GameResources("cn", cache=self.cache, texture_version="123")
        resources = GameResources("cn", "123", self.cache)
        with self.assertRaises(ValueError):
            resources.manifest("../default_package")
        get.assert_not_called()
        response = requests.Response()
        response.status_code = 404
        get.side_effect = requests.HTTPError(response=response)
        with self.assertRaisesRegex(RuntimeError, "资源版本"):
            resources.manifest("default_package")
        self.assertEqual(get.call_count, 1)

    def test_xor_uses_absolute_page_position_across_pattern_boundary(self):
        key = np.random.default_rng(123).integers(0, 256, size=4096, dtype=np.uint8)
        start = 4096 * 255 + 3911
        length = 4096 * 257 + 153
        actual = xor_transform_mmap(bytes(length), start, key)
        for i in (0, 184, 185, 186, 4097, 4096 * 256 - 1, 4096 * 256, length - 1):
            pos = start + i
            self.assertEqual(actual[i], key[(pos + int(key[(pos // 4096) % 256])) % 4096])
