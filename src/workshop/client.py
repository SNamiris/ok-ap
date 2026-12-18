"""Desktop workshop transport. Only the primary API receives the user's login."""

import base64
import hashlib
import json
import os
import re
import time
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from urllib.parse import urljoin, urlsplit

import requests
import win32crypt
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from src.core.user_data import WORKSHOP_DIR
from src.workshop.package import MAX_ARCHIVE

DEFAULT_ORIGIN = "https://ok-ap-workshop.longersausage.com"
OFFICIAL_PUBLIC_KEY = "iOeumtr5T/46Q6AHwfSSNdrDB5a1e+9ZZ4bm7fgtslw="
_LOCK = RLock()


class WorkshopError(ValueError):
    """A protocol error safe to display in the workshop."""


class WorkshopUnavailable(WorkshopError):
    """A transient service failure that permits public reads from a mirror."""


_TRANSIENT = (requests.RequestException, WorkshopUnavailable)


def _send(method, url, *, params, body, headers) -> requests.Response:
    retries_left = 2
    while True:
        try:
            return requests.request(
                method,
                url,
                params=params,
                data=body,
                headers=headers,
                stream=True,
                timeout=(15, 45),
                allow_redirects=False,
            )
        except requests.ConnectTimeout:
            # Only retry before sending the request. A lost response can mean a POST already succeeded.
            if not retries_left:
                raise
            retries_left -= 1


def _origin(url: str, *, local: bool) -> str:
    parts = urlsplit(url)
    loopback = local and parts.hostname in {"127.0.0.1", "localhost", "::1"}
    if (
        not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or (parts.scheme != "https" and not (parts.scheme == "http" and loopback))
    ):
        raise WorkshopError("Expected HTTPS or a local development server")
    return f"{parts.scheme}://{parts.netloc.lower()}"


def _write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temp = Path(output.name)
            output.write(data)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def verify_release(release: dict, key: bytes, work_id: int, version_id: int) -> None:
    if (
        release.get("work_id") != work_id
        or release.get("version_id") != version_id
        or release.get("type") not in ("route", "combat", "patrol")
        or not re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", str(release.get("version")))
        or not re.fullmatch(r"[a-f0-9]{64}", str(release.get("sha256")))
        or type(release.get("file_size")) is not int
        or not 0 < release["file_size"] <= MAX_ARCHIVE
    ):
        raise WorkshopError("Unexpected workshop release metadata")
    fields = ("work_id", "version_id", "type", "version", "sha256", "file_size")
    message = "\n".join(["ok-ap-v1", *(str(release[field]) for field in fields)])
    try:
        signature = base64.b64decode(release["signature"], validate=True)
        Ed25519PublicKey.from_public_bytes(key).verify(signature, message.encode())
    except (InvalidSignature, ValueError, KeyError, TypeError) as exc:
        raise WorkshopError("Invalid workshop release signature") from exc


class WorkshopClient:
    def __init__(self, origin: str | None = None, directory: Path = WORKSHOP_DIR):
        self.origin = _origin(origin or os.getenv("OK_AP_WORKSHOP_URL") or DEFAULT_ORIGIN, local=True)
        self.local = urlsplit(self.origin).hostname in {"127.0.0.1", "localhost", "::1"}
        mirror = os.getenv("OK_AP_WORKSHOP_MIRROR")
        self.mirror = _origin(mirror, local=self.local) if mirror else None
        identity = hashlib.sha256(self.origin.encode()).hexdigest()
        self.account = directory / "accounts" / identity
        self.session = self.account / "login.dpapi"
        self.pin = self.account / "ed25519.pub"
        self.art = directory / "cache" / "covers" / identity
        self._art_lock = RLock()
        self._pages = {}
        self._epoch = 0

    def invalidate(self):
        with _LOCK:
            self._epoch += 1
            self._pages.clear()

    def catalog(self, **params):
        """Keep only short-lived listing pages in memory. Never cache permission decisions."""
        try:
            session = self.session.stat().st_mtime_ns
        except FileNotFoundError:
            session = None
        key = session, tuple(sorted(params.items()))
        public = params.get("scope", "all") == "all"
        with _LOCK:
            epoch = self._epoch
            hit = self._pages.get(key)
            if public and hit and time.monotonic() < hit[0]:
                return hit[1]
        result = self.get("/works", include="viewer", **params)
        if "viewer" not in result:  # Older self-hosted servers.
            viewer = self.get("/me") if session else None
            result["viewer"] = viewer if viewer and viewer.get("login") else None
        with _LOCK:
            if public and epoch == self._epoch:
                if len(self._pages) >= 16:
                    self._pages.pop(next(iter(self._pages)))
                self._pages[key] = time.monotonic() + 90, result
        return result

    def _token(self) -> str | None:
        try:
            encrypted = self.session.read_bytes()
        except FileNotFoundError:
            return None
        return win32crypt.CryptUnprotectData(encrypted, self.origin.encode(), None, None, 1)[1].decode()

    def save_login(self, token: str):
        if not token or not token.isascii() or any(char.isspace() for char in token):
            raise WorkshopError("Invalid workshop login response")
        encrypted = win32crypt.CryptProtectData(token.encode(), "OK-AP", self.origin.encode(), None, None, 1)
        _write(self.session, encrypted)
        self.invalidate()

    def logout(self):
        try:
            self.post("/auth/logout")
        finally:
            self.session.unlink(missing_ok=True)
            self.invalidate()

    def _request(
        self,
        method,
        url,
        *,
        auth=False,
        params=None,
        body=None,
        binary=False,
        limit=2 * 1024 * 1024,
        response_headers=None,
        signed_ids=None,
    ):
        headers = {}
        if auth and (token := self._token()):
            headers["Authorization"] = f"Bearer {token}"
        if isinstance(body, bytes):
            headers["Content-Type"] = "application/zip"
        elif body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        for _ in range(4):
            origin = _origin(url, local=self.local)
            if origin != self.origin:
                headers.pop("Authorization", None)
            with _send(method, url, params=params, body=body, headers=headers) as response:
                if response.is_redirect and method == "GET" and binary:
                    url = urljoin(url, response.headers["Location"])
                    params = None
                    continue
                if not 200 <= response.status_code < 300:
                    detail = next(response.iter_content(4096), b"")
                    try:
                        message = json.loads(detail)["error"]
                    except (ValueError, TypeError, KeyError):
                        message = response.reason
                    if response.status_code == 401 and "Authorization" in headers:
                        self.session.unlink(missing_ok=True)
                        self.invalidate()
                    error = WorkshopUnavailable if response.status_code >= 500 else WorkshopError
                    raise error(f"HTTP {response.status_code} {message}")
                if response_headers is not None:
                    response_headers["Cache-Control"] = response.headers.get("Cache-Control", "")
                release = None
                if signed_ids and response.headers.get("X-Workshop-Release"):
                    release = json.loads(response.headers["X-Workshop-Release"])
                    verify_release(release, self._public_key(), *signed_ids)
                    limit = release["file_size"]
                content = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    if len(content) + len(chunk) > limit:
                        raise WorkshopError("Workshop response exceeds the size limit")
                    content.extend(chunk)
                if release is not None:
                    return bytes(content), release
                if binary:
                    return bytes(content)
                result = json.loads(content)
                if not isinstance(result, dict):
                    raise WorkshopError("Expected a JSON object from the workshop")
                return result
        raise WorkshopError("Too many workshop redirects")

    def get(self, path, **params):
        try:
            return self._request("GET", self.origin + "/api/v1" + path, auth=True, params=params)
        except _TRANSIENT:
            if not self.mirror or path == "/me" or params.get("scope", "all") != "all":
                raise
            result = self._request("GET", self.mirror + "/api/v1" + path, params=params)
            if "viewer" in params.get("include", ""):
                result["viewer"] = None
            return result

    def post(self, path, body=None):
        result = self._request("POST", self.origin + "/api/v1" + path, auth=True, body=body or {})
        self.invalidate()
        return result

    def delete_comment(self, comment_id: int):
        return self._request("DELETE", self.origin + f"/api/v1/comments/{comment_id}", auth=True)

    def device(self) -> dict:
        result = self._request("POST", self.origin + "/api/v1/auth/device", body={})
        if _origin(result["verification_url"], local=self.local) != self.origin:
            raise WorkshopError("Unexpected workshop sign-in address")
        return result

    def poll(self, device_code: str) -> dict:
        return self._request("POST", self.origin + "/api/v1/auth/device/poll", body={"device_code": device_code})

    def _public_key(self) -> bytes:
        configured = os.getenv("OK_AP_WORKSHOP_PUBLIC_KEY") or (
            OFFICIAL_PUBLIC_KEY if self.origin == DEFAULT_ORIGIN else ""
        )
        with _LOCK:
            if configured:
                return base64.b64decode(configured, validate=True)
            if self.pin.exists():
                return self.pin.read_bytes()
            config = self._request("GET", self.origin + "/api/v1/config")
            if config.get("api_version") != 1:
                raise WorkshopError("Unsupported workshop API version")
            key = base64.b64decode(config["public_key"], validate=True)
            Ed25519PublicKey.from_public_bytes(key)
            _write(self.pin, key)
            return key

    def _cached_cover(self, path):
        with suppress(OSError):
            stat = path.stat()
            if stat.st_size <= 2 * 1024 * 1024 and time.time() - stat.st_mtime < 365 * 86400:
                return path.read_bytes()
            path.unlink(missing_ok=True)
        return None

    def _trim_covers(self):
        with suppress(OSError):
            files = sorted(self.art.glob("*.img"), key=lambda p: p.stat().st_mtime, reverse=True)
            total = 0
            for index, path in enumerate(files):
                total += path.stat().st_size
                if index >= 512 or total > 64 * 1024 * 1024:
                    path.unlink(missing_ok=True)

    def covers(self, urls):
        """Batch visible public cache misses. Private previews stay in memory only."""
        with self._art_lock:
            images, missing = {}, {}
            for url in urls:
                match = re.fullmatch(r"/api/v1/versions/([1-9][0-9]*)/cover", url)
                if not match:
                    continue
                key = int(match[1])
                cached = self._cached_cover(self.art / f"{key}.img")
                if cached:
                    images[url] = cached
                else:
                    missing[key] = url
            keys = list(missing)
            for start in range(0, len(keys), 6):
                group = keys[start : start + 6]
                if len(group) < 2:
                    continue
                try:
                    result = self._request(
                        "GET", self.origin + "/api/v1/covers", params={"ids": ",".join(map(str, group))}
                    )
                    for item in result["items"]:
                        key = item["id"]
                        if key not in group or item["type"] not in ("image/png", "image/webp"):
                            continue
                        data = base64.b64decode(item["data"], validate=True)
                        images[missing[key]] = data
                        with suppress(OSError):
                            _write(self.art / f"{key}.img", data)
                except (*_TRANSIENT, ValueError, KeyError, TypeError):
                    pass  # Oversized images and older services use individual requests.
            for key, url in missing.items():
                if url in images:
                    continue
                headers = {}
                try:
                    data = self._file(url, limit=2 * 1024 * 1024, response_headers=headers)
                except (*_TRANSIENT, ValueError):
                    continue
                images[url] = data
                policy = headers.get("Cache-Control", "").lower()
                if "public" in policy and "immutable" in policy:
                    with suppress(OSError):
                        _write(self.art / f"{key}.img", data)
            if missing:
                self._trim_covers()
            return images

    def cover(self, url: str) -> bytes:
        return self.covers([url]).get(url, b"")

    def source_archive(self, version_id: int) -> bytes:
        return self._file(f"/api/v1/versions/{version_id}/file", limit=MAX_ARCHIVE)

    def _file(self, path: str, *, limit: int, response_headers=None) -> bytes:
        try:
            return self._request(
                "GET",
                urljoin(self.origin, path),
                auth=True,
                binary=True,
                limit=limit,
                response_headers=response_headers,
            )
        except _TRANSIENT:
            if not self.mirror or not path.startswith("/api/v1/versions/"):
                raise
            return self._request("GET", self.mirror + path, binary=True, limit=limit)

    def download(self, work_id: int, version_id: int) -> tuple[bytes, dict]:
        endpoint = f"/works/{work_id}/download"
        try:
            result = self._request(
                "GET",
                self.origin + "/api/v1" + endpoint,
                auth=True,
                params={"version_id": version_id, "format": "zip"},
                signed_ids=(work_id, version_id),
            )
        except _TRANSIENT:
            if not self.mirror:
                raise
            result = self._request("GET", self.mirror + "/api/v1" + endpoint, params={"version_id": version_id})
        if isinstance(result, tuple):
            package, release = result
        else:
            release = result
            package = self._legacy_download(release, work_id, version_id)
        if len(package) != release["file_size"] or hashlib.sha256(package).hexdigest() != release["sha256"]:
            raise WorkshopError("Downloaded file does not match the signed release")
        self.invalidate()
        return package, {**release, "origin": self.origin}

    def _legacy_download(self, release, work_id, version_id):
        verify_release(release, self._public_key(), work_id, version_id)
        path = f"/api/v1/versions/{version_id}/file"
        if release["url"] == self.origin + path:
            package = self._file(path, limit=release["file_size"])
        else:
            try:
                package = self._request("GET", release["url"], binary=True, limit=release["file_size"])
            except _TRANSIENT:
                package = self._file(path, limit=release["file_size"])
        return package

    def updates(self, versions: list[dict]) -> list[dict]:
        result = []
        for start in range(0, len(versions), 100):
            batch = versions[start : start + 100]
            response = self._request("POST", self.origin + "/api/v1/updates", body={"items": batch})
            items = response["items"]
            keys = {(v["work_id"], v["version_id"]) for v in batch}
            if {(v["work_id"], v["version_id"]) for v in items} != keys:
                raise WorkshopError("Incomplete workshop update response")
            result.extend(items)
        return result
