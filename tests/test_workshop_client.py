"""Verify signed downloads through the normal client without contacting a workshop service."""

import base64
import hashlib
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.workshop.client import WorkshopClient, WorkshopError


class WorkshopClientTest(unittest.TestCase):
    def test_download_checks_identity_signature_size_and_contents(self):
        data = b"sample release"
        key = Ed25519PrivateKey.generate()
        digest = hashlib.sha256(data).hexdigest()
        payload = f"ok-ap-v1\n7\n3\ncombat\n1.0.0\n{digest}\n{len(data)}".encode()
        release = {
            "work_id": 7,
            "version_id": 3,
            "type": "combat",
            "version": "1.0.0",
            "sha256": digest,
            "file_size": len(data),
            "signature": base64.b64encode(key.sign(payload)).decode(),
        }
        public = base64.b64encode(key.public_key().public_bytes_raw()).decode()
        env = {**os.environ, "OK_AP_WORKSHOP_PUBLIC_KEY": public, "OK_AP_WORKSHOP_MIRROR": ""}
        self.enterContext(patch.object(os, "environ", env))
        origin = "https://workshop.invalid"
        client = WorkshopClient(origin, Path(self.enterContext(TemporaryDirectory())))
        response = MagicMock(status_code=200, is_redirect=False)
        send = self.enterContext(patch("src.workshop.client.requests.request"))
        send.return_value.__enter__.return_value = response
        response.headers = {"X-Workshop-Release": json.dumps(release)}
        response.iter_content.return_value = [data]
        self.assertEqual(client.download(7, 3), (data, {**release, "origin": origin}))
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["params"], {"version_id": 3, "format": "zip"})

        for change, body, error in (
            ({"work_id": 8}, data, "metadata"),
            ({"version_id": 4}, data, "metadata"),
            ({"version": "2.0.0"}, data, "signature"),
            ({}, b"wrong! release", "does not match"),
            ({}, data + b"more", "size limit"),
        ):
            with self.subTest(change=change, error=error), self.assertRaisesRegex(WorkshopError, error):
                response.headers = {"X-Workshop-Release": json.dumps({**release, **change})}
                response.iter_content.return_value = [body]
                client.download(7, 3)
