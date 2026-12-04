import importlib
import os
import sys
import tempfile
import unittest
import unittest.mock

from fastapi.testclient import TestClient



class SingleUserTests(unittest.TestCase):
    def load(self, password=None):
        self.base = getattr(self, "base", None) or tempfile.mkdtemp(prefix="fanxin-single-")
        os.environ["FANXIN_BASE"] = self.base
        if password is None:
            os.environ.pop("FANXIN_ADMIN_PASSWORD", None)
        else:
            os.environ["FANXIN_ADMIN_PASSWORD"] = password
        sys.modules.pop("app", None)
        return importlib.import_module("app")

    def setUp(self):
        # Re-importing app must not leak into the other test modules, which keep their own `app`.
        saved = sys.modules.get("app")
        self.addCleanup(lambda: sys.modules.__setitem__("app", saved) if saved is not None else sys.modules.pop("app", None))

    def tearDown(self):
        os.environ.pop("FANXIN_ADMIN_PASSWORD", None)

    def test_password_from_environment_logs_in_and_can_be_reset(self):
        app = self.load("first-pass")
        client = TestClient(app.app, base_url="https://testserver")
        self.assertEqual(client.post("/auth/login", json={"password": "wrong"}).status_code, 401)
        self.assertEqual(client.post("/auth/login", json={"password": "first-pass"}).status_code, 200)
        me = client.get("/api/me").json()
        self.assertTrue(me["is_admin"])
        app = self.load("second-pass")  # restart with a new password: it replaces the old one
        client = TestClient(app.app, base_url="https://testserver")
        self.assertEqual(client.post("/auth/login", json={"password": "first-pass"}).status_code, 401)
        self.assertEqual(client.post("/auth/login", json={"password": "second-pass"}).status_code, 200)
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)

    def test_generated_password_is_saved_and_user_management_is_gone(self):
        app = self.load()
        password = app.OWNER_PASSWORD_FILE.read_text(encoding="utf-8").strip()
        client = TestClient(app.app, base_url="https://testserver")
        self.assertEqual(client.post("/auth/login", json={"password": password}).status_code, 200)
        for method, path in [("get", "/api/admin/users"), ("post", "/api/admin/users"), ("get", "/admin"),
                             ("get", "/chat"), ("get", "/api/direct-chat"), ("get", "/learn/")]:
            self.assertIn(getattr(client, method)(path, follow_redirects=False).status_code, (404, 405), path)


class NetworkTests(SingleUserTests):
    def test_installer_is_stamped_with_the_address_it_was_fetched_from(self):
        app = self.load("first-pass")
        client = TestClient(app.app, base_url="https://box.tail1234.ts.net")
        text = client.get("/install.ps1").text
        self.assertIn("param([string]$FanxinUrl = 'https://box.tail1234.ts.net'", text)
        self.assertNotIn("__FANXIN_URL__", text)
        # The guard that refuses an unstamped installer must survive stamping, or the served installer always refuses.
        self.assertNotIn("-eq 'https://box.tail1234.ts.net'", text)
        self.assertIn("-eq ('__FANXIN' + '_URL__')", text)
        os.environ["FANXIN_PUBLIC_URL"] = "https://fixed.example/"
        try:
            self.assertIn("'https://fixed.example'", client.get("/install.ps1").text)
        finally:
            os.environ.pop("FANXIN_PUBLIC_URL", None)


if __name__ == "__main__":
    unittest.main()
