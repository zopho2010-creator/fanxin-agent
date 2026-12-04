import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_env  # noqa: F401  (FANXIN_BASE must point at a temp folder before app code is imported)
import hapi_bridge


class ClientReleaseTests(unittest.TestCase):
    def test_operator_built_package_is_described_by_client_json(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"FANXIN_HAPI_CLIENT_DIRECTORY": folder}):
            self.assertEqual(hapi_bridge.client_release()[1]["sha256"], hapi_bridge.WINDOWS_CLIENT["sha256"])
            package = Path(folder) / "My-Client.zip"
            package.write_bytes(b"zip-bytes")
            digest = hashlib.sha256(b"zip-bytes").hexdigest()
            info = {"filename": "My-Client.zip", "bytes": 9, "sha256": digest, "version": "1.2.3"}
            (Path(folder) / "client.json").write_text(json.dumps(info), encoding="utf-8")
            path, release = hapi_bridge.client_package()
            self.assertEqual((path.name, release["available"], release["version"]), ("My-Client.zip", True, "1.2.3"))
            package.write_bytes(b"tampered!")
            self.assertFalse(hapi_bridge.client_package()[1]["available"])

    def test_client_json_cannot_point_outside_the_folder(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"FANXIN_HAPI_CLIENT_DIRECTORY": folder}):
            bad = {"filename": "../evil.zip", "bytes": 1, "sha256": "0" * 64}
            (Path(folder) / "client.json").write_text(json.dumps(bad), encoding="utf-8")
            self.assertEqual(hapi_bridge.client_release()[1]["filename"], hapi_bridge.WINDOWS_CLIENT["filename"])


if __name__ == "__main__":
    unittest.main()
