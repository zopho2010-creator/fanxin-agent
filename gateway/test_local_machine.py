"""The server's own Agents (local_machine.py, docs/bot-design.md section 15)."""
import json
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch


import hapi_bridge as hapi
import local_machine
import test_hapi_bridge


class LocalMachineTests(unittest.TestCase):
    setUp_bridge = test_hapi_bridge.HapiBridgeTests.setUp
    tearDown = test_hapi_bridge.HapiBridgeTests.tearDown

    def setUp(self):
        self.setUp_bridge()
        app = self.client.app
        self.hapi_program = self.root / ("hapi.exe" if os.name == "nt" else "hapi")
        self.hapi_program.write_bytes(b"")
        self.env = patch.dict(os.environ, {"FANXIN_LOCAL_HAPI": str(self.hapi_program), "FANXIN_LOCAL_URL": "http://127.0.0.1:8080"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.local = local_machine.install(app, self.bridge, self.root / "data")
        # The supervisor thread is exercised separately; here enabling only records that it was started.
        self.started = patch.object(local_machine.LocalMachine, "start")
        self.start_mock = self.started.start()
        self.addCleanup(self.started.stop)

    def headers(self):
        return {"X-Request-ID": str(uuid.uuid4())}

    def test_admin_only(self):
        for who, status in [("anonymous", 401), ("user", 403)]:
            self.client.cookies.set("who", who)
            self.assertEqual(self.client.get("/api/admin/local-machine").status_code, status)
            self.assertEqual(self.client.post("/api/admin/local-machine", json={"mode": "same-user"}).status_code, status)
            self.assertEqual(self.client.delete("/api/admin/local-machine").status_code, status)

    def test_enable_creates_this_servers_device_and_a_private_enrollment(self):
        before = self.client.get("/api/admin/local-machine").json()
        self.assertFalse(before["enabled"])
        self.assertTrue(before["runtime"]["ready"])
        response = self.client.post("/api/admin/local-machine", headers=self.headers(), json={"mode": "same-user"})
        self.assertEqual(response.status_code, 200, response.text)
        status = response.json()
        self.assertTrue(status["enabled"])
        self.assertEqual(status["mode"], "same-user")
        self.start_mock.assert_called_once()
        enrollment = json.loads((self.root / "data" / "local-agent" / "enrollment.json").read_text())
        self.assertEqual(enrollment["device_id"], status["device_id"])
        self.assertEqual(enrollment["access"], "execute")
        self.assertEqual(enrollment["config_mode"], "existing")
        self.assertNotIn(enrollment["credential"], response.text, "the credential never reaches the page")
        device = self.bridge.device(status["device_id"])
        self.assertEqual((device["local"], device["name"], device["access"], device["owner"]), (1, "主服务器", "execute", 1))
        self.assertEqual(device["credential_hash"], hapi.digest(enrollment["credential"]))
        # The client authenticates with that credential like any paired machine.
        self.assertEqual(self.bridge.credential(enrollment["credential"])["id"], status["device_id"])
        listed = next(d for d in self.client.get("/api/hapi/devices").json()["devices"] if d["id"] == status["device_id"])
        self.assertEqual(listed["local"], 1)
        # Only one.
        again = self.client.post("/api/admin/local-machine", headers=self.headers(), json={"mode": "same-user"})
        self.assertEqual(again.status_code, 409)

    def test_server_and_machines_can_be_renamed(self):
        self.assertEqual(self.client.get("/api/admin/local-machine").json()["server_name"], "主服务器")
        renamed = self.client.put("/api/admin/server-name", headers=self.headers(), json={"name": "  家里的台式机 "})
        self.assertEqual((renamed.status_code, renamed.json()["name"]), (200, "家里的台式机"), renamed.text)
        self.assertEqual(self.client.get("/api/admin/local-machine").json()["server_name"], "家里的台式机")
        self.assertEqual(self.client.put("/api/admin/server-name", headers=self.headers(), json={"name": " "}).status_code, 422)
        status = self.client.post("/api/admin/local-machine", headers=self.headers(), json={"mode": "same-user"}).json()
        self.assertEqual(self.bridge.device(status["device_id"])["name"], "家里的台式机", "the server's Agent device takes the chosen name")
        # Renaming through the device endpoint keeps the two in step.
        done = self.client.patch(f"/api/hapi/devices/{status['device_id']}", headers=self.headers(), json={"name": "书房"})
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(self.client.get("/api/admin/local-machine").json()["server_name"], "书房")
        self.assertEqual(self.client.patch(f"/api/hapi/devices/{status['device_id']}", headers=self.headers(), json={"name": "x" * 65}).status_code, 422)
        self.assertEqual(self.client.patch("/api/hapi/devices/missing", headers=self.headers(), json={"name": "a"}).status_code, 404)

    def test_this_server_is_removed_from_its_own_card_not_like_a_paired_machine(self):
        status = self.client.post("/api/admin/local-machine", headers=self.headers(), json={"mode": "same-user"}).json()
        refused = self.client.delete(f"/api/hapi/devices/{status['device_id']}", headers=self.headers())
        self.assertEqual(refused.status_code, 409)
        with patch.object(local_machine.LocalMachine, "stop") as stop:
            off = self.client.delete("/api/admin/local-machine", headers=self.headers())
        self.assertEqual(off.status_code, 200, off.text)
        stop.assert_called_once()
        self.assertFalse(off.json()["enabled"])
        with self.bridge.db() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM devices WHERE id=?", (status["device_id"],)).fetchone())
        self.assertFalse((self.root / "data" / "local-agent" / "enrollment.json").exists())

    def test_runtime_problems_are_explained_before_enabling(self):
        with patch.dict(os.environ, {"FANXIN_LOCAL_HAPI": ""}):
            status = self.client.get("/api/admin/local-machine").json()
            self.assertFalse(status["runtime"]["ready"])
            self.assertIn("FANXIN_LOCAL_HAPI", status["runtime"]["problem"])
            refused = self.client.post("/api/admin/local-machine", headers=self.headers(), json={"mode": "same-user"})
            self.assertEqual(refused.status_code, 409)
        with patch.dict(os.environ, {"FANXIN_LOCAL_URL": "http://fanxin.example:8080"}):
            self.assertIn("回环", self.client.get("/api/admin/local-machine").json()["runtime"]["problem"])
        self.assertEqual(self.client.post("/api/admin/local-machine", headers=self.headers(), json={"mode": "root"}).status_code, 422)

    def test_dedicated_user_is_linux_and_prepares_the_service_without_starting_anything(self):
        with patch.object(sys, "platform", "win32"):
            refused = self.client.post("/api/admin/local-machine", headers=self.headers(), json={"mode": "dedicated"})
            self.assertEqual(refused.status_code, 422)
        with patch.object(sys, "platform", "linux"):
            status = self.client.post("/api/admin/local-machine", headers=self.headers(), json={"mode": "dedicated"}).json()
        self.start_mock.assert_not_called()
        self.assertEqual(status["mode"], "dedicated")
        setup = status["setup"]
        self.assertEqual(setup["user"], "fanxin-agent")
        unit = next(command for command in setup["commands"] if "systemd/system" in command)
        self.assertIn("User=fanxin-agent", unit)
        self.assertIn("NoNewPrivileges=true", unit)
        self.assertIn(str(self.root / "data"), unit, "the Agent user cannot read Fanxin's data")
        self.assertIn("--url http://127.0.0.1:8080", unit)
        self.assertNotIn(json.loads((self.root / "data" / "local-agent" / "enrollment.json").read_text())["credential"], json.dumps(status))

    def test_the_client_never_inherits_fanxin_secrets(self):
        with patch.dict(os.environ, {"FANXIN_HAPI_TOKEN": "hub-secret", "OPENAI_API_KEY": "sk-x", "FANXIN_SESSION_SECRET": "s",
                                     "MY_PASSWORD": "p", "PATH": os.environ.get("PATH", ""), "HTTPS_PROXY": "http://proxy:1"}):
            env = local_machine.LocalMachine.child_environment()
        for name in ("FANXIN_HAPI_TOKEN", "OPENAI_API_KEY", "FANXIN_SESSION_SECRET", "MY_PASSWORD"):
            self.assertNotIn(name, env)
        self.assertEqual(env["HTTPS_PROXY"], "http://proxy:1")
        self.assertEqual(env["BUN_BE_BUN"], "1")
        runtime = self.local.runtime()
        command = self.local.command(runtime, Path("e.json"), Path("p"))
        self.assertEqual(command[:3], [str(self.hapi_program), "--no-env-file", str(local_machine.CLIENT)])
        self.assertIn("--url", command)
        self.assertNotIn("--hapi-source", command)
        source = self.root / "src"
        (source / "cli" / "src").mkdir(parents=True)
        (source / "cli" / "src" / "index.ts").write_text("")
        with patch.dict(os.environ, {"FANXIN_LOCAL_HAPI_SOURCE": str(source)}):
            self.assertEqual(self.local.command(self.local.runtime(), Path("e.json"), Path("p"))[-2:], ["--hapi-source", str(source)])

    def test_resume_restarts_only_an_enabled_same_user_client(self):
        self.local.resume()
        self.start_mock.assert_not_called()
        self.client.post("/api/admin/local-machine", headers=self.headers(), json={"mode": "same-user"})
        self.start_mock.reset_mock()
        self.local.resume()
        self.start_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
