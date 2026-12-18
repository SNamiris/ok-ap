"""Loopback transport tests. No external service or user login is needed."""

import base64
import hashlib
import json
import os
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import DEFAULT, patch
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.workshop.client import DEFAULT_ORIGIN, OFFICIAL_PUBLIC_KEY, WorkshopClient, WorkshopError


def encode(data):
    return base64.b64encode(data).decode()


class WorkshopClientTest(unittest.TestCase):
    def server(self, respond):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                status, data, *headers = respond(self.path, self.headers.get("Authorization"), body)
                self.send_response(status)
                for key, value in (headers[0] if headers else {}).items():
                    self.send_header(key, value)
                if status == 302:
                    self.send_header("Location", data)
                self.end_headers()
                self.wfile.write(data if isinstance(data, bytes) else json.dumps(data).encode())

            do_POST = do_GET

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}"

    def setUp(self):
        # Restoring the real Windows environment with patch.dict drops empty GIT_CONFIG_VALUE_* entries.
        self.env = os.environ.copy()
        self.env.update(OK_AP_WORKSHOP_PUBLIC_KEY="", OK_AP_WORKSHOP_MIRROR="", NO_PROXY="127.0.0.1,localhost")
        self.enterContext(patch.object(os, "environ", self.env))
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.requests = []
        self.file_requests = []
        self.data = b"sample release"
        self.key = Ed25519PrivateKey.generate()
        self.files = self.server(self.serve_file)
        self.primary = self.server(self.serve)
        self.client = WorkshopClient(self.primary, self.folder)
        self.release = self.sign()
        self.response_updates = []
        self.login_url = self.primary + "/device?code=TEST"
        self.me_status = 200

    def sign(self):
        digest = hashlib.sha256(self.data).hexdigest()
        payload = f"ok-ap-v1\n7\n3\ncombat\n1.0.0\n{digest}\n{len(self.data)}".encode()
        return {
            "work_id": 7,
            "version_id": 3,
            "type": "combat",
            "version": "1.0.0",
            "sha256": digest,
            "file_size": len(self.data),
            "signature": encode(self.key.sign(payload)),
            "url": self.primary + "/api/v1/versions/3/file",
        }

    def serve_file(self, path, auth, body):
        self.file_requests.append((path, auth))
        return 200, self.data

    def serve(self, path, auth, body):
        self.requests.append((path, auth, body))
        endpoint = urlsplit(path).path.removeprefix("/api/v1")
        if endpoint == "/config":
            return 200, {"api_version": 1, "public_key": encode(self.key.public_key().public_bytes_raw())}
        if endpoint == "/works/7/download":
            return 200, self.release
        if endpoint == "/versions/3/file":
            return 302, self.files + "/archive.zip"
        if endpoint == "/auth/device":
            return 200, {"verification_url": self.login_url, "user_code": "TEST", "device_code": "demo"}
        if endpoint == "/auth/device/poll":
            return 200, {"token": "test-only", "user": {"login": "demo"}}
        if endpoint == "/me":
            return self.me_status, {"login": "demo"} if self.me_status == 200 else {"error": "Expired"}
        if endpoint == "/updates":
            return 200, {"items": self.response_updates}
        if endpoint in ("/auth/logout", "/works"):
            return 200, {"ok": True}
        return 404, {"error": "Unknown endpoint"}

    def test_pin_verify_and_bounded_download(self):
        self.assertEqual(self.client.download(7, 3), (self.data, {**self.release, "origin": self.primary}))
        self.assertEqual(self.client.pin.read_bytes(), self.key.public_key().public_bytes_raw())
        self.data = b"wrong! release"
        with self.assertRaisesRegex(WorkshopError, "does not match"):
            self.client.download(7, 3)
        self.data += b"more"
        with self.assertRaisesRegex(WorkshopError, "size limit"):
            self.client.download(7, 3)
        self.key = Ed25519PrivateKey.generate()
        self.release = self.sign()
        with self.assertRaisesRegex(WorkshopError, "signature"):
            WorkshopClient(self.primary, self.folder).download(7, 3)
        self.assertEqual(sum(path.endswith("/config") for path, _, _ in self.requests), 1)

    def test_release_binds_identity_and_type_before_fetching_archive(self):
        for field, value in (
            ("work_id", 9),
            ("version_id", 4),
            ("type", "route"),
            ("version", "2.0.0"),
            ("file_size", 0),
            ("signature", "!"),
        ):
            self.release = {**self.sign(), field: value}
            with self.subTest(field=field), self.assertRaises(WorkshopError):
                self.client.download(7, 3)
        self.assertFalse(self.file_requests)
        official = WorkshopClient(DEFAULT_ORIGIN, self.folder)
        self.assertEqual(official._public_key(), base64.b64decode(OFFICIAL_PUBLIC_KEY))
        self.assertEqual(len(official._public_key()), 32)

    def test_device_pairing_encrypted_storage_logout_and_redirect(self):
        code = self.client.device()
        self.client.save_login(self.client.poll(code["device_code"])["token"])
        self.assertNotIn(b"test-only", self.client.session.read_bytes())
        self.assertEqual(WorkshopClient(self.primary, self.folder).get("/me")["login"], "demo")
        self.assertEqual(self.requests[-1][1], "Bearer test-only")
        self.assertEqual(self.client.source_archive(3), self.data)
        self.assertEqual(self.requests[-1][1], "Bearer test-only")
        self.assertEqual(self.file_requests[-1], ("/archive.zip", None))
        self.client.post("/works", self.data)
        self.assertEqual(self.requests[-1][2], self.data)
        self.client.logout()
        self.assertFalse(self.client.session.exists())
        self.login_url = self.files + "/device"
        with self.assertRaises(WorkshopError):
            self.client.device()

    def test_expired_login_and_origin_rules(self):
        self.client.save_login("expired")
        self.me_status = 401
        with self.assertRaisesRegex(WorkshopError, "Expired"):
            self.client.get("/me")
        self.assertFalse(self.client.session.exists())
        for address in ("http://example.org", "file:///tmp/archive", "https://name@example.org"):
            with self.assertRaises(WorkshopError):
                WorkshopClient(address, self.folder)

    def test_submission_reaches_server_once_after_two_connect_timeouts(self):
        self.client.save_login("demo")
        with patch(
            "src.workshop.client.requests.request",
            wraps=requests.request,
            side_effect=[requests.ConnectTimeout(), requests.ConnectTimeout(), DEFAULT],
        ) as send:
            self.assertEqual(self.client.post("/works", self.data), {"ok": True})
        self.assertEqual([call.kwargs["timeout"] for call in send.call_args_list], [(15, 45)] * 3)
        self.assertEqual(self.requests, [("/api/v1/works", "Bearer demo", self.data)])

    def test_submission_bounds_connect_retries_and_never_replays_uncertain_writes(self):
        for error, attempts in ((requests.ConnectTimeout, 3), (requests.ReadTimeout, 1), (requests.ConnectionError, 1)):
            with self.subTest(error=error), patch("src.workshop.client.requests.request", side_effect=error) as send:
                with self.assertRaises(error):
                    self.client.post("/works/7/versions", self.data)
                self.assertEqual(send.call_count, attempts)

    def test_updates_require_complete_identity_set(self):
        pair = {"work_id": 7, "version_id": 3}
        with self.assertRaises(WorkshopError):
            self.client.updates([pair])
        self.response_updates = [{**pair, "revoked": True, "latest": None}]
        self.assertEqual(self.client.updates([pair]), self.response_updates)
        self.assertEqual(json.loads(self.requests[-1][2])["items"], [pair])

    def test_combined_download_checks_pinned_signature_and_hash_in_one_request(self):
        calls = []

        def serve(path, auth, body):
            calls.append(path)
            return 200, self.data, {"X-Workshop-Release": json.dumps(self.release)}

        client = WorkshopClient(self.server(serve), self.folder)
        with patch.dict(self.env, OK_AP_WORKSHOP_PUBLIC_KEY=encode(self.key.public_key().public_bytes_raw())):
            self.assertEqual(client.download(7, 3)[0], self.data)
            self.assertEqual(calls, ["/api/v1/works/7/download?version_id=3&format=zip"])
            self.data = b"wrong! release"
            with self.assertRaisesRegex(WorkshopError, "does not match"):
                client.download(7, 3)
            self.key = Ed25519PrivateKey.generate()
            self.release = self.sign()
            self.release["public_key"] = encode(self.key.public_key().public_bytes_raw())
            with self.assertRaisesRegex(WorkshopError, "signature"):
                client.download(7, 3)

    def test_public_cover_batch_persists_but_private_cover_does_not(self):
        calls = []

        def serve(path, auth, body):
            calls.append(path)
            if "/covers?" in path:
                return 200, {"items": [{"id": n, "type": "image/png", "data": encode(b"image")} for n in (1, 2)]}
            policy = "private, no-store" if "/3/" in path else "public, max-age=31536000, immutable"
            return 200, b"single", {"cache-control": policy}

        origin = self.server(serve)
        client = WorkshopClient(origin, self.folder)
        urls = [f"/api/v1/versions/{i}/cover" for i in range(1, 5)]
        self.assertEqual(len(client.covers(urls[:2])), 2)
        self.assertEqual(len(calls), 1)
        for path in urls[2:]:
            self.assertEqual(client.cover(path), b"single")
        reopened = WorkshopClient(origin, self.folder)
        self.assertEqual(len(reopened.covers(urls)), 4)
        self.assertEqual(calls[1:], [urls[2], urls[3], urls[2]])
        os.utime(reopened.art / "1.img", (1, 1))
        self.assertEqual(reopened.cover(urls[0]), b"single")
        self.assertEqual(calls[-1], urls[0])

    def test_catalog_reuse_expiry_and_write_invalidation(self):
        calls = []

        def serve(path, auth, body):
            calls.append(path)
            return 200, {"items": [], "viewer": None}

        client = WorkshopClient(self.server(serve), self.folder)
        with patch("src.workshop.client.time.monotonic", return_value=100):
            client.catalog(scope="all")
            client.catalog(scope="all")
        self.assertEqual(len(calls), 1)
        self.assertIn("include=viewer", calls[0])
        with patch("src.workshop.client.time.monotonic", return_value=200):
            client.catalog(scope="all")
            client.post("/works/7/like", {"enabled": True})
            client.catalog(scope="all")
            client.catalog(scope="mine")
            client.catalog(scope="mine")
        self.assertEqual(len(calls), 6)

    def test_mirror_retries_public_reads_only_and_has_no_login(self):
        received = []

        def mirror(path, auth, body):
            received.append((path, auth))
            return 200, {"items": []}

        fallback = self.server(mirror)
        unavailable = self.server(lambda *_: (503, {"error": "offline"}))
        with patch.dict(self.env, OK_AP_WORKSHOP_MIRROR=fallback):
            client = WorkshopClient(unavailable, self.folder)
        client.save_login("demo")
        self.assertEqual(client.get("/works"), {"items": []})
        with self.assertRaises(WorkshopError):
            client.get("/works", scope="mine")
        with self.assertRaises(WorkshopError):
            client.post("/works", b"demo")
        self.assertEqual(received, [("/api/v1/works", None)])
