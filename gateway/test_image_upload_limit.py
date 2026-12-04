import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_env  # noqa: F401  (a temporary FANXIN_BASE before app is imported)
import app


class ImageUploadLimitTests(unittest.TestCase):
    def test_oversize_image_is_rejected_and_nothing_is_kept(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(app, "UPLOAD_DIR", Path(directory)):
            with self.assertRaisesRegex(ValueError, "10 MB"):
                app.save_upload(1, "a.png", "image/png", b"x" * (10 * 1024 * 1024 + 1))
            self.assertEqual(list(Path(directory).rglob("*")), [])
            saved = app.save_upload(1, "a.png", "image/png", b"x" * 10)
            self.assertEqual((saved["kind"], saved["url"].endswith(".png")), ("image", True))
