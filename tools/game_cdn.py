"""从游戏热更新 CDN 按锁定的表和纹理版本获取 YooAsset 清单及资源包。"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import re
import tempfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import requests

from tools.game_assets import TABLE_DATA_ASSET_PATH, PackageAsset, TableArchive, VStringPool, YooManifest

CACHE = Path(__file__).resolve().parents[1] / "cache" / "game_cdn"


@dataclass(frozen=True)
class Release:
    root: str
    prefix: str
    version: str
    texture_version: str
    language: str


# 固定已经验证过的 PC 资源版本，避免一次导出跨越更新。--version 可验证新版本。
RELEASES = {
    # 国服本次纹理号待确认。3403586 中项目引用的 619 个资源与日服 3510739 逐项校验一致。
    "cn": Release("https://prod-patch-all-p3-cn.manjuu.com/project-3/chs/windows", "00", "35102511", "3403586", "chs"),
    "jp": Release("https://pjs-static.azurpromilia.jp/project-3/jp/windows", "0release", "35107086", "3510739", "jp"),
    "tw": Release(
        "https://l1-prod-patch-all-p3-cht.jimi-global.com/project-3/cht/windows",
        "0release",
        "3384957",
        "3384957",
        "cht",
    ),
}


def package_language(server: str, archive: TableArchive, override: str | None = None) -> str:
    # 台服还包含 en 表，语言在清单中的排列顺序不代表客户端默认语言。
    lang = RELEASES[server].language if override is None else override
    if lang not in archive.languages:
        raise ValueError(f"{server} 资源表缺少语言 {lang!r}（可用: {', '.join(archive.languages)}）")
    return lang


def add_cdn_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--server", choices=RELEASES, default="cn", help="更新 CDN（默认国服）")
    parser.add_argument("--version", help="试用指定的 PC 资源版本号（字符串池和配置表）")
    parser.add_argument("--texture-version", help="同次更新的 default_package 单独编号时，与 --version 一起指定")
    parser.add_argument("--cache", type=Path, default=CACHE, help="已校验的 CDN 缓存目录")


def _crc(path: Path) -> int:
    crc = 0
    with path.open("rb") as fp:
        for part in iter(lambda: fp.read(1024 * 1024), b""):
            crc = zlib.crc32(part, crc)
    return crc


class GameResources:
    """Only the developer tools use the network. Runtime assets are self-contained."""

    def __init__(
        self, server: str, version: str | None = None, cache: Path = CACHE, *, texture_version: str | None = None
    ):
        self.release = RELEASES[server]
        self.server = server
        if texture_version is not None and version is None:
            raise ValueError("--texture-version 需要同时指定 --version")
        self.version = self.release.version if version is None else version
        # 仅锁定的表版本使用配套纹理号，试用其他版本时默认各包同号。
        if texture_version is None and self.version == self.release.version:
            texture_version = self.release.texture_version
        self.texture_version = self.version if texture_version is None else texture_version
        for number in (self.version, self.texture_version):
            if not re.fullmatch(r"[0-9]+", number):
                raise ValueError(f"无效的资源版本号 {number!r}")
        self._server_cache = cache / server
        self.directory = self._server_cache / self.version
        self._packs: dict[tuple[str, str], Path] = {}

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> GameResources:
        return cls(args.server, args.version, args.cache, texture_version=args.texture_version)

    @property
    def source(self) -> str:
        return f"{self.release.root} 表 v{self.version}，纹理 v{self.texture_version}"

    def _package_version(self, package: str) -> str:
        return self.texture_version if package == "default_package" else self.version

    def _download(self, package: str, name: str, valid: Callable[[Path], bool], *, compressed: bool = False) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9_]+\.[a-z]+", name):
            raise ValueError(f"资源文件名无效 {name!r}")
        dest = self._server_cache / self._package_version(package) / package / name
        if dest.is_file() and valid(dest):
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"{self.release.root}/{name}"
        for attempt in range(3):
            with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
                part = Path(tmp) / name
                try:
                    with requests.get(url, timeout=(10, 60), stream=True) as response:
                        response.raise_for_status()
                        with part.open("wb") as out:
                            for block in response.iter_content(1024 * 1024):
                                out.write(block)
                    if compressed:
                        # Some CDN edges already decode Content-Encoding: gzip.
                        with part.open("rb") as fp:
                            zipped = fp.read(2) == b"\x1f\x8b"
                        if zipped:
                            part.write_bytes(gzip.decompress(part.read_bytes()))
                    if not valid(part):
                        raise ValueError(f"CDN 文件校验失败 {url}")
                    part.replace(dest)
                    return dest
                except (requests.RequestException, ValueError, gzip.BadGzipFile, EOFError, zlib.error) as exc:
                    if attempt == 2 or (
                        isinstance(exc, requests.HTTPError)
                        and exc.response is not None
                        and exc.response.status_code == 404
                    ):
                        raise RuntimeError(f"下载或校验失败 {url}，请检查区服和资源版本") from exc
        raise AssertionError("unreachable")

    def manifest(self, package: str) -> YooManifest:
        version = self._package_version(package)
        stem = f"{self.release.prefix}_{package}_{version}"
        digest = (
            self._download(
                package, f"{stem}.hash", lambda path: bool(re.fullmatch(rb"[0-9a-fA-F]{32}", path.read_bytes().strip()))
            )
            .read_text(encoding="ascii")
            .strip()
            .lower()
        )

        def valid(path: Path) -> bool:
            with path.open("rb") as fp:
                return hashlib.file_digest(fp, "md5").hexdigest() == digest

        manifest = YooManifest(self._download(package, f"{stem}.bytes", valid, compressed=True))
        if manifest.package_name != package or manifest.package_version != version:
            raise ValueError(f"清单与请求的包或版本不符 {stem}")
        return manifest

    def _pack(self, manifest: YooManifest, asset: PackageAsset) -> Path:
        if not 0 <= asset.bundle_id < len(manifest.bundles):
            raise ValueError(f"清单中的资源索引越界 {asset.bundle_id}")
        bundle = manifest.bundles[asset.bundle_id]
        if not 0 <= bundle.pack_res_id < len(manifest.pack_res_list):
            raise ValueError(f"清单中的包索引越界 {bundle.pack_res_id}")
        pack = manifest.pack_res_list[bundle.pack_res_id]
        if bundle.file_offset < 0 or bundle.file_size <= 0 or bundle.file_offset + bundle.file_size > pack.file_size:
            raise ValueError(f"清单中的资源切片越界 {pack.pack_res_name}")
        key = manifest.package_name, pack.pack_res_name
        if key not in self._packs:
            self._packs[key] = self._download(
                *key, lambda path: path.stat().st_size == pack.file_size and _crc(path) == pack.file_crc
            )
        return self._packs[key]

    def _table_file(self, manifest: YooManifest, asset: PackageAsset) -> Path:
        path = self._pack(manifest, asset)
        bundle = manifest.bundles[asset.bundle_id]
        pack = manifest.pack_res_list[bundle.pack_res_id]
        if bundle.file_offset or bundle.file_size != pack.file_size or bundle.file_crc != pack.file_crc:
            raise ValueError(f"预期独立的 MMap 表文件 {path.name}")
        return path

    @cached_property
    def strings(self) -> VStringPool:
        manifest = self.manifest("raw_base_package")
        # The pool's own path is entry 1. Check it before resolving the other asset IDs.
        asset = next((a for a in manifest.assets if a.asset_path_vs == 1), None)
        if asset is None:
            raise ValueError("清单缺少字符串池")
        strings = VStringPool(self._table_file(manifest, asset))
        if strings.get(1) != "Assets/ResourcesAssets/Config/VString/vstring.bytes":
            raise ValueError("字符串池路径不符")
        return strings

    @cached_property
    def archive(self) -> TableArchive:
        strings = self.strings
        manifest = self.manifest("raw_streaming_package")
        asset = next((a for a in manifest.assets if strings.get(a.asset_path_vs) == TABLE_DATA_ASSET_PATH), None)
        if asset is None:
            raise ValueError(f"清单缺少 {TABLE_DATA_ASSET_PATH}")
        return TableArchive(self._table_file(manifest, asset), strings)

    @cached_property
    def textures(self) -> YooManifest:
        return self.manifest("default_package")

    def assets_by_prefix(self, prefix: str) -> dict[str, PackageAsset]:
        strings = self.strings
        return {
            path: asset
            for asset in self.textures.assets
            if (path := strings.get(asset.asset_path_vs)).startswith(prefix)
        }

    def read_bundle(self, asset: PackageAsset) -> bytes:
        path = self._pack(self.textures, asset)
        bundle = self.textures.bundles[asset.bundle_id]
        with path.open("rb") as fp:
            fp.seek(bundle.file_offset)
            raw = fp.read(bundle.file_size)
        if len(raw) != bundle.file_size or zlib.crc32(raw) != bundle.file_crc:
            raise ValueError(f"资源切片校验失败 {path.name} @ {bundle.file_offset}")
        return raw
