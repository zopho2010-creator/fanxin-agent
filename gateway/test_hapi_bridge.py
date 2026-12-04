import asyncio
import hashlib
import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import hapi_bridge as hapi


class HapiBridgeTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(hapi, "PROTECTED", ["E:/work/protected-area", "/opt/protected-area", "/var/lib/protected-area", "/etc/protected-area"])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.users = {"admin": {"id": 1, "role": "admin"}, "user": {"id": 2, "role": "user"},
                      "other-admin": {"id": 3, "role": "admin"}}
        app = FastAPI()
        with patch.dict("os.environ", {"FANXIN_HAPI_URL": "http://127.0.0.1:3006", "FANXIN_HAPI_TOKEN": "private-hub-master"}):
            self.bridge = hapi.install(app, self.root / "bridge.sqlite3", lambda r: self.users.get(r.cookies.get("who")),
                lambda uid: any(u["id"] == uid and u["role"] == "admin" for u in self.users.values()), self.root)
        self.client = TestClient(app)
        self.client.cookies.set("who", "admin")
        response = self.client.post("/api/hapi/devices", headers={"X-Request-ID": str(uuid.uuid4())}, json={"name": "personal", "access": "execute"})
        self.assertEqual(response.status_code, 200)
        self.device_id = response.json()["id"]
        config = json.loads((self.root / "hapi-enrollments" / (self.device_id + ".json")).read_text())
        self.token = config["credential"]
        self.assertNotIn(self.token, response.text)
        self.workspace_id = str(uuid.uuid4())
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET machine_id='machine-one',last_seen=1,workspace_protocol=1 WHERE id=?", (self.device_id,))
            c.execute("INSERT INTO workspaces(id,device,name,path,path_key,state,created_at) VALUES(?,?,?,?,?,'active',1)",
                      (self.workspace_id, self.device_id, "One", "E:/projects/one", "e:/projects/one"))
        self.device = self.bridge.device(self.device_id)
        self.detail = {"session": {"id": "session-one", "active": True, "agentState": {}, "metadata": {
            "path": "E:/projects/one", "machineId": "machine-one", "flavor": "codex", "codexSessionId": "native-one"}}}

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def rest(self, path):
        return f"/api/hapi/devices/{self.device_id}/rest/{path}"

    def writable(self):
        asyncio.run(self.bridge.session(self.device, "session-one"))
        with self.bridge.db() as c:
            c.execute("UPDATE session_index SET writable=1")

    def test_anonymous_and_user_cannot_read_or_write_or_subscribe(self):
        for who, status in [("anonymous", 401), ("user", 403)]:
            self.client.cookies.set("who", who)
            for method, path in [("GET", "/api/hapi/status"), ("GET", "/api/hapi/source"), ("GET", "/api/hapi/devices"),
                                 ("GET", self.rest("sessions")), ("GET", f"/api/hapi/devices/{self.device_id}/events"),
                                 ("POST", self.rest("sessions/session-one/messages"))]:
                self.assertEqual(self.client.request(method, path).status_code, status, (who, path))
            with self.assertRaises(WebSocketDisconnect) as caught:
                with self.client.websocket_connect("/api/hapi/terminal"):
                    pass
            self.assertEqual(caught.exception.code, 4401 if who == "anonymous" else 4403)

    def test_old_agents_page_redirects_and_api_stays_forbidden(self):
        for who in ["anonymous", "user"]:
            self.client.cookies.set("who", who)
            self.assertEqual(self.client.get("/api/hapi/status").status_code, 401 if who == "anonymous" else 403, who)
        self.client.cookies.set("who", "admin")
        device = "11111111-2222-4333-8444-555555555555"
        for path, target in [("/agents", "/machines"), ("/agents?tab=hosts", "/machines"),
                             ("/agents?pair=ABCD-2345", "/machines?pair=ABCD-2345"),
                             (f"/agents?tab=hosts&device={device}", f"/machines?device={device}"),
                             (f"/agents?view=workspace&device={device}&session=s1", f"/bots?thread=h_{device}_s1"),
                             ("/agents?view=workspace&device=bad&session=s1", "/bots")]:
            page = self.client.get(path, follow_redirects=False)
            self.assertEqual((page.status_code, page.headers["location"]), (303, target), path)

    def test_browser_cookies_are_not_device_authorization(self):
        self.assertEqual(self.client.post("/cli/machines", json={"id": "forged"}).status_code, 401)
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/socket.io/?EIO=4&transport=websocket"):
                pass
        self.assertEqual(self.client.get(self.rest("auth")).status_code, 404)

    def test_actual_cli_session_registration_reaches_hub(self):
        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def request(inner, method, url, **kwargs):
                self.assertEqual(url, self.bridge.url + "/cli/sessions")
                self.assertEqual(kwargs["headers"]["Authorization"], "Bearer private-hub-master:" + self.device["namespace"])
                return SimpleNamespace(json=lambda: {"session": {"id": "session-one"}}, status_code=200)

        with patch.object(hapi.httpx, "AsyncClient", return_value=Client()):
            r = self.client.post("/cli/sessions", headers={"Authorization": "Bearer " + self.token}, json={
                "tag": "native-tag", "metadata": {"machineId": "machine-one", "path": "E:/projects/one"}})
        self.assertEqual(r.status_code, 200)

    def test_cross_admin_id_and_operation_id_are_hidden(self):
        self.client.cookies.set("who", "other-admin")
        self.assertEqual(self.client.get(self.rest("sessions")).status_code, 404)
        self.assertEqual(self.client.get("/api/hapi/devices").json()["devices"], [])

    def test_no_secret_or_plain_device_token_in_database(self):
        with self.bridge.db() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM devices")]
        self.assertNotIn(self.token, json.dumps(rows))
        self.assertNotIn("private-hub-master", json.dumps(rows))
        self.assertEqual(self.bridge.clean({"token": "secret", "nested": "private-hub-master"}), {"nested": "[REDACTED]"})

    def test_protected_roots_and_path_traversal_are_denied(self):
        for root in ["E:/work", "E:/work/protected-area", "/opt", "/var/lib", "/etc", "/opt/protected-area", "E:/", "/", "relative", "//server/share"]:
            with self.assertRaises(HTTPException, msg=root):
                hapi.validate_roots([root])
        for path in ["E:/projects/one/../two", "E:/projects/one-sibling", "E:/work/protected-area/a"]:
            with self.assertRaises(HTTPException):
                self.bridge.project(self.device, path)
        self.assertEqual(self.bridge.project(self.device, "E:\\projects\\ONE\\child"), "E:\\projects\\ONE\\child")

    def test_machine_and_project_cannot_be_overridden(self):
        for path, body, code in [("machines/other/spawn", {"directory": "E:/projects/one", "agent": "codex"}, 404),
                                 ("machines/machine-one/spawn", {"directory": "E:/projects/two", "agent": "codex"}, 403),
                                 ("machines/machine-one/spawn", {"directory": "E:/projects/one", "agent": "codex", "owner": 3}, 422)]:
            r = self.client.post(self.rest(path), json=body, headers={"X-Request-ID": str(uuid.uuid4())})
            self.assertEqual(r.status_code, code)
        self.assertEqual(self.client.post("/api/hapi/devices", json={"name": "x", "roots": ["E:/projects/one"], "role": "admin"}).status_code, 422)

    def test_cli_handshake_replaces_token_and_rejects_other_namespaces(self):
        packet = '40/cli,' + json.dumps({"token": self.token, "clientType": "machine-scoped", "machineId": "machine-one"})
        result, connected = self.bridge.cli_packet(packet, self.device, self.token, False)
        auth = json.loads(result[7:])
        self.assertTrue(connected)
        self.assertEqual(auth["token"], "private-hub-master:" + self.device["namespace"])
        for packet in ['40/terminal,{"token":"x"}', '40,{"token":"x"}', '42/terminal,["run"]', b"binary", '40/cli,{"token":"forged"}']:
            with self.assertRaises((ValueError, TypeError)):
                self.bridge.cli_packet(packet, self.device, self.token, False)
        with self.assertRaises(ValueError):
            self.bridge.cli_packet('40/cli,' + json.dumps({"token": self.token, "clientType": "machine-scoped", "machineId": "other"}), self.device, self.token, False)

    def test_new_session_waits_for_a_host_that_is_reconnecting_then_sends_it_once(self):
        attempts = []

        def hub(device, method, path, body=None, params=None):
            if method == "POST":
                attempts.append(path)
                if len(attempts) < 3:
                    # The socket was down: the command never reached the client.
                    return 200, {"type": "error", "message": "RPC handler not registered: m:spawn-happy-session"}
                return 200, {"type": "success", "sessionId": "new-session"}
            return 200, {"session": {**self.detail["session"], "id": "new-session"}}

        rid = str(uuid.uuid4())
        with patch.object(self.bridge, "hub", new=AsyncMock(side_effect=hub)), patch("asyncio.sleep", new=AsyncMock()):
            r = self.client.post(self.rest("machines/machine-one/spawn"),
                                 json={"directory": "E:/projects/one", "agent": "codex"}, headers={"X-Request-ID": rid})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["result"]["sessionId"], "new-session")
        self.assertEqual(len(attempts), 3)
        with self.bridge.db() as c:
            operation = c.execute("SELECT state FROM operations WHERE id=?", (rid,)).fetchone()
        self.assertEqual(operation["state"], "hub_acknowledged")

    def test_new_session_is_not_retried_for_other_errors(self):
        attempts = []

        def hub(device, method, path, body=None, params=None):
            if method == "POST":
                attempts.append(path)
                return 200, {"type": "error", "message": "Directory is not allowed"}
            return 200, self.detail

        with patch.object(self.bridge, "hub", new=AsyncMock(side_effect=hub)), patch("asyncio.sleep", new=AsyncMock()):
            r = self.client.post(self.rest("machines/machine-one/spawn"),
                                 json={"directory": "E:/projects/one", "agent": "codex"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(len(attempts), 1)
        self.assertNotEqual(r.status_code, 500)

    def test_created_session_stays_abortable_when_the_follow_up_read_fails(self):
        created = {"session": {**self.detail["session"], "id": "new-session"}}

        def hub(device, method, path, body=None, params=None):
            if method == "POST":
                return 200, {"type": "success", "sessionId": "new-session"}
            if path.endswith("/new-session") and getattr(hub, "read_fails", True):
                raise HTTPException(503, "Hub read unavailable")
            return 200, created

        rid = str(uuid.uuid4())
        with patch.object(self.bridge, "hub", new=AsyncMock(side_effect=hub)):
            r = self.client.post(self.rest("machines/machine-one/spawn"),
                                 json={"directory": "E:/projects/one", "agent": "codex"}, headers={"X-Request-ID": rid})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["result"]["sessionId"], "new-session")
            with self.bridge.db() as c:
                index = c.execute("SELECT engine,project,writable FROM session_index WHERE device=? AND session='new-session'",
                                  (self.device_id,)).fetchone()
                operation = c.execute("SELECT state,status FROM operations WHERE id=?", (rid,)).fetchone()
            self.assertEqual((index["engine"], index["project"], index["writable"]), ("codex", "E:/projects/one", 1))
            self.assertEqual((operation["state"], operation["status"]), ("hub_acknowledged", 200))
            hub.read_fails = False
            abort = self.client.post(self.rest("sessions/new-session/abort"), json={}, headers={"X-Request-ID": str(uuid.uuid4())})
            self.assertEqual(abort.status_code, 200, abort.text)

    def test_reads_aborts_and_approval_decisions_do_not_wait_for_the_device_lock(self):
        hub = AsyncMock(side_effect=lambda d, method, path, body=None, params=None: (200, self.detail if method == "GET" else {"ok": True}))
        with patch.object(self.bridge, "hub", new=hub):
            self.writable()
            with patch.object(self.bridge, "lock", side_effect=AssertionError("control path took the device lock")):
                self.assertEqual(self.client.get(self.rest("sessions/session-one")).status_code, 200)
                abort = self.client.post(self.rest("sessions/session-one/abort"), json={}, headers={"X-Request-ID": str(uuid.uuid4())})
                self.assertEqual(abort.status_code, 200, abort.text)
            locked = []
            real_lock = self.bridge.lock
            with patch.object(self.bridge, "lock", side_effect=lambda device_id: (locked.append(device_id), real_lock(device_id))[1]):
                r = self.client.post(self.rest("sessions/session-one/messages"), json={"text": "hi"}, headers={"X-Request-ID": str(uuid.uuid4())})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(locked, [self.device_id])
        self.assertTrue(hapi.Bridge.is_control_path("sessions/s-1/abort"))
        self.assertTrue(hapi.Bridge.is_control_path("sessions/s-1/permissions/runtime:thread:1:0/approve"))
        self.assertTrue(hapi.Bridge.is_control_path("sessions/s-1/permissions/request-2/deny"))
        self.assertFalse(hapi.Bridge.is_control_path("sessions/s-1/messages"))
        self.assertFalse(hapi.Bridge.is_control_path("machines/machine-one/spawn"))
        self.assertFalse(hapi.Bridge.is_control_path("sessions/s-1/abort/extra"))

    def test_socket_lifecycle_is_logged_without_packets_or_credentials(self):
        url = "/socket.io/?EIO=4&transport=websocket"
        with self.assertLogs("uvicorn.error", level="INFO") as captured:
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect(url, headers={"x-fanxin-device": "wrong-credential"}) as socket:
                    socket.receive_text()
            with patch.object(self.bridge, "ready"), patch.object(hapi, "connect", side_effect=OSError("hub down")):
                with self.assertRaises(WebSocketDisconnect):
                    with self.client.websocket_connect(url, headers={"x-fanxin-device": self.token}) as socket:
                        socket.receive_text()
        text = "\n".join(captured.output)
        self.assertIn("rejected before accept", text)
        self.assertIn("hapi socket accepted device=" + self.device_id[:8], text)
        self.assertRegex(text, r"hapi socket closed device=\w{8} after=\d+\.\d+s reason=OSError")
        self.assertNotIn(self.token, text)
        self.assertNotIn("wrong-credential", text)

    def test_cli_proxy_failure_is_logged_with_a_route_that_has_no_ids(self):
        self.assertEqual(hapi.safe_route("sessions/abc-123/messages"), "sessions/<id>/messages")
        self.assertEqual(hapi.safe_route("machines"), "machines")
        with patch.object(self.bridge, "ready"), patch.object(hapi.httpx.AsyncClient, "request", side_effect=hapi.httpx.ConnectError("refused")), \
                self.assertLogs("uvicorn.error", level="WARNING") as captured:
            r = self.client.get("/cli/sessions/resumable", headers={"Authorization": "Bearer " + self.token})
        self.assertEqual(r.status_code, 503)
        text = "\n".join(captured.output)
        self.assertIn("hapi cli proxy failed", text)
        self.assertIn("route=sessions/resumable", text)
        self.assertIn("error=ConnectError", text)
        self.assertNotIn(self.token, text)

    def test_workspace_discovery_skips_candidates_the_server_refuses_instead_of_failing(self):
        now = int(time.time())
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=3,manager_seen=? WHERE id=?", (now, self.device_id))
            c.execute("INSERT INTO agent_scans VALUES(?,?,?)", (self.device_id, json.dumps([
                {"agent": "claude", "found": True, "path": "C:/claude.exe", "version": "2.1.0", "version_status": "ok"}]), now))
        created = self.client.post(f"/api/hapi/devices/{self.device_id}/agent-actions", json={"action": "find-workspaces", "agent": "claude"},
                                   headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(created.status_code, 200, created.text)
        action_id = created.json()["id"]
        host = {"Authorization": "Bearer " + self.token}
        candidates = ["E:/projects/one", "E:\\work", "E:/projects/two"]
        done = self.client.post("/cli/fanxin/manager", headers=host, json={"id": action_id, "state": "completed", "result": candidates})
        self.assertEqual(done.status_code, 200, done.text)
        with self.bridge.db() as c:
            row = c.execute("SELECT state,detail FROM agent_actions WHERE id=?", (action_id,)).fetchone()
        self.assertEqual(row["state"], "completed")
        self.assertEqual([p.lower().replace("\\", "/") for p in json.loads(row["detail"])], ["e:/projects/one", "e:/projects/two"])
        malformed = self.client.post("/cli/fanxin/manager", headers=host, json={"id": action_id, "state": "completed", "result": [123]})
        self.assertIn(malformed.status_code, {404, 422})

    def history_host(self, protocol=4):
        now = int(time.time())
        found = [{"agent": a, "found": True, "path": "C:/x/" + a + ".exe", "version": "1.0.0", "version_status": "ok"} for a in ("claude", "agy", "codex")]
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=?,manager_seen=? WHERE id=?", (protocol, now, self.device_id))
            c.execute("INSERT OR REPLACE INTO agent_scans VALUES(?,?,?)", (self.device_id, json.dumps(found), now))
        return {"Authorization": "Bearer " + self.token, "X-Fanxin-Manager-Protocol": str(protocol)}

    def history_action(self, body):
        return self.client.post(f"/api/hapi/devices/{self.device_id}/agent-actions", json=body, headers={"X-Request-ID": str(uuid.uuid4())})

    def test_history_actions_are_authorized_validated_and_versioned(self):
        host = self.history_host(protocol=3)
        listing = {"action": "list-history", "agent": "claude", "project": "E:/projects/one"}
        self.assertEqual(self.history_action(listing).status_code, 409, "an older client cannot run history actions")
        host = self.history_host()
        for bad in [
            {**listing, "agent": "nope"},
            {**listing, "extra": 1},
            {"action": "list-history", "agent": "claude"},
            {"action": "import-history", "agent": "claude", "project": "E:/projects/one"},
            {"action": "import-history", "agent": "claude", "project": "E:/projects/one", "session": "../etc"},
        ]:
            self.assertEqual(self.history_action(bad).status_code, 422, bad)
        self.assertEqual(self.history_action({**listing, "project": "E:/outside"}).status_code, 403)
        self.assertEqual(self.history_action({**listing, "agent": "kimi"}).status_code, 409, "the agent must have been found on the host")
        # Pi and older Codex rollouts are read from files by protocol 8 clients only.
        for agent in ("pi", "codex"):
            self.assertEqual(self.history_action({**listing, "agent": agent}).status_code, 409, agent)
        created = self.history_action(listing)
        self.assertEqual(created.status_code, 200, created.text)
        with patch.object(self.bridge, "hub", new=AsyncMock(return_value=(200, {"sessions": []}))):
            pending = self.client.get("/cli/fanxin/manager", headers=host)
            older = self.client.get("/cli/fanxin/manager", headers={**host, "X-Fanxin-Manager-Protocol": "3"})
        self.assertEqual(pending.status_code, 200, pending.text)
        action = pending.json()["actions"][0]
        self.assertEqual((action["action"], action["agent"], action["project"].lower()), ("list-history", "claude", "e:/projects/one"))
        self.assertNotIn("params", action)
        self.assertEqual(older.json()["actions"], [], "protocol 3 clients are never offered history actions")

    def test_history_list_result_is_validated_stored_and_mapped_to_imported_sessions(self):
        host = self.history_host()
        action_id = self.history_action({"action": "list-history", "agent": "claude", "project": "E:/projects/one"}).json()["id"]
        post = lambda result: self.client.post("/cli/fanxin/manager", headers=host, json={"id": action_id, "state": "completed", "result": result})
        for bad in [[{"id": "../x", "title": "t"}], [{"id": "a", "title": "x" * 201}], [{"id": "a", "title": "t", "updated_at": -1}],
                    [{"id": "a", "title": "t"}, {"id": "a", "title": "dup"}], [{"id": "a", "title": "t", "path": "C:/secret"}],
                    [{"id": f"s{i}", "title": "t"} for i in range(65)], {"id": "a"}, "text"]:
            self.assertEqual(post(bad).status_code, 422, bad)
        sessions = [{"id": "native-1", "title": "First", "updated_at": 1700000000000, "records": 12}, {"id": "native-2", "title": "Second"}]
        self.assertEqual(post(sessions).status_code, 200)
        with self.bridge.db() as c:
            c.execute("INSERT INTO session_index(device,session,machine,native,engine,project,writable) VALUES(?,?,?,?,?,?,0)",
                      (self.device_id, "hub-session-9", "machine-one", "native-1", "claude", "E:/projects/one"))
        got = self.client.get(f"/api/hapi/devices/{self.device_id}/agent-history/{action_id}")
        self.assertEqual(got.status_code, 200, got.text)
        body = got.json()
        self.assertEqual((body["state"], body["action"], body["agent"]), ("completed", "list-history", "claude"))
        self.assertEqual([(e["id"], e["fanxin_session_id"]) for e in body["sessions"]], [("native-1", "hub-session-9"), ("native-2", None)])
        self.client.cookies.set("who", "other-admin")
        other = self.client.get(f"/api/hapi/devices/{self.device_id}/agent-history/{action_id}")
        self.client.cookies.set("who", "admin")
        self.assertIn(other.status_code, {403, 404}, "another administrator cannot read this host's history")

    def test_history_import_result_is_validated_and_other_actions_cannot_return_history(self):
        host = self.history_host()
        action_id = self.history_action({"action": "import-history", "agent": "agy", "project": "E:/projects/one", "session": "native-1"}).json()["id"]
        post = lambda result, state="completed": self.client.post("/cli/fanxin/manager", headers=host, json={"id": action_id, "state": state, "result": result})
        for bad in [{"session_id": "x"}, {"session_id": "../x", "records": 1, "mode": "m"}, {"session_id": "x", "records": -1, "mode": "m"},
                    {"session_id": "x", "records": 1, "mode": "m", "extra": 1}, [{"session_id": "x"}]]:
            self.assertEqual(post(bad).status_code, 422, bad)
        self.assertEqual(post({"session_id": "hub-1", "records": 3, "mode": "read-only persisted snapshot"}).status_code, 200)
        got = self.client.get(f"/api/hapi/devices/{self.device_id}/agent-history/{action_id}").json()
        self.assertEqual(got["imported"], {"session_id": "hub-1", "records": 3, "mode": "read-only persisted snapshot"})
        self.assertEqual(got["params"]["session"], "native-1")

    def test_import_title_becomes_the_session_name_and_is_validated(self):
        host = self.history_host()
        base = {"action": "import-history", "agent": "claude", "project": "E:/projects/one", "session": "native-1"}
        for bad in [{**base, "title": 5}, {**base, "title": "x" * 201}, {**base, "title": "line\nbreak"}]:
            self.assertEqual(self.history_action(bad).status_code, 422, bad)
        self.assertEqual(self.history_action({"action": "list-history", "agent": "claude", "project": "E:/projects/one", "title": "no"}).status_code, 422,
                         "a title only belongs to an import")
        self.assertEqual(self.history_action({**base, "title": "  A readable title  "}).status_code, 200)
        with patch.object(self.bridge, "hub", new=AsyncMock(return_value=(200, {"sessions": []}))):
            action = self.client.get("/cli/fanxin/manager", headers=host).json()["actions"][0]
        self.assertEqual((action["action"], action["session"], action["title"]), ("import-history", "native-1", "A readable title"))

    def test_history_failure_reason_is_stored_for_history_actions_only(self):
        host = self.history_host()
        action_id = self.history_action({"action": "list-history", "agent": "claude", "project": "E:/projects/one"}).json()["id"]
        post = lambda body: self.client.post("/cli/fanxin/manager", headers=host, json={"id": action_id, **body})
        self.assertEqual(post({"state": "completed", "error": "no"}).status_code, 422)
        self.assertEqual(post({"state": "failed", "error": "x" * 201}).status_code, 422)
        self.assertEqual(post({"state": "failed", "error": 5}).status_code, 422)
        self.assertEqual(post({"state": "failed", "error": "The Agent exited (1)\nstderr"}).status_code, 200)
        got = self.client.get(f"/api/hapi/devices/{self.device_id}/agent-history/{action_id}").json()
        self.assertEqual((got["state"], got["error"]), ("failed", "The Agent exited (1) stderr"))
        scan_id = self.client.post(f"/api/hapi/devices/{self.device_id}/agent-actions", json={"action": "scan"}, headers={"X-Request-ID": str(uuid.uuid4())}).json()["id"]
        self.assertEqual(self.client.post("/cli/fanxin/manager", headers=host, json={"id": scan_id, "state": "failed", "error": "scan"}).status_code, 422)

    def test_imported_history_engine_is_visible_but_never_writable_abortable_or_resumable(self):
        detail = {"session": {"id": "agy-history", "active": False, "agentState": {}, "metadata": {
            "path": "E:/projects/one", "machineId": "machine-one", "flavor": "agy", "agySessionId": "native-agy", "startedBy": "terminal"}}}
        with patch.object(self.bridge, "hub", new=AsyncMock(return_value=(200, detail))):
            r = self.client.get(self.rest("sessions/agy-history"))
            self.assertEqual(r.status_code, 200, r.text)
            fanxin = r.json()["fanxin"]
            self.assertEqual((fanxin["engine"], fanxin["native_id"], fanxin["writable"], fanxin["abortable"], fanxin["resumable"]),
                             ("agy", "native-agy", False, False, False))
            for action in ("messages", "abort", "resume"):
                response = self.client.post(self.rest(f"sessions/agy-history/{action}"), json={"text": "x"} if action == "messages" else {},
                                            headers={"X-Request-ID": str(uuid.uuid4())})
                self.assertIn(response.status_code, {403, 409}, action)

    def test_device_revocation_and_owner_demotion_reject_credential(self):
        self.assertEqual(self.bridge.credential(self.token)["id"], self.device_id)
        self.users["admin"]["role"] = "user"
        with self.assertRaises(HTTPException):
            self.bridge.credential(self.token)
        self.users["admin"]["role"] = "admin"
        with patch.object(self.bridge, "hub", new=AsyncMock(return_value=(200, {"sessions": []}))):
            self.assertEqual(self.client.delete(f"/api/hapi/devices/{self.device_id}").status_code, 200)
        with self.assertRaises(HTTPException):
            self.bridge.credential(self.token)

    def test_cross_origin_enrollment_is_denied(self):
        r = self.client.post("/api/hapi/devices", json={"name": "x", "roots": ["E:/projects/one"]}, headers={"Origin": "https://foreign.invalid"})
        self.assertEqual(r.status_code, 403)

    def test_external_session_is_read_only_and_wrong_machine_rejected(self):
        with patch.object(self.bridge, "hub", new=AsyncMock(return_value=(200, self.detail))):
            r = self.client.post(self.rest("sessions/session-one/messages"), json={"text": "do not run"}, headers={"X-Request-ID": str(uuid.uuid4())})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(self.client.post(self.rest("sessions/session-one/abort"), json={}).status_code, 403)
            self.detail["session"]["metadata"]["machineId"] = "other"
            self.assertEqual(self.client.get(self.rest("sessions/session-one")).status_code, 403)

    def test_stable_request_is_dispatched_once_and_conflicting_payload_rejected(self):
        hub = AsyncMock(side_effect=lambda d, method, path, body=None, params=None: (200, self.detail if method == "GET" else {"ok": True}))
        with patch.object(self.bridge, "hub", new=hub):
            self.writable()
            rid = str(uuid.uuid4())
            for _ in range(2):
                r = self.client.post(self.rest("sessions/session-one/messages"), json={"text": "hello"}, headers={"X-Request-ID": rid})
                self.assertEqual(r.status_code, 200, r.text)
            posts = [call for call in hub.call_args_list if call.args[1] == "POST"]
            self.assertEqual(len(posts), 1)
            self.assertEqual(posts[0].args[3]["localId"], rid)
            self.assertEqual(r.json()["execution"], "not_confirmed")
            self.assertEqual(self.client.post(self.rest("sessions/session-one/messages"), json={"text": "different"}, headers={"X-Request-ID": rid}).status_code, 409)

    def test_running_session_settings_are_limited_to_what_each_agent_accepts(self):
        hub = AsyncMock(side_effect=lambda d, method, path, body=None, params=None: (200, self.detail if method == "GET" else {"ok": True}))
        post = lambda action, body: self.client.post(self.rest("sessions/session-one/" + action), json=body, headers={"X-Request-ID": str(uuid.uuid4())})
        with patch.object(self.bridge, "hub", new=hub):
            self.writable()
            # Codex: reasoning effort by level name, its own permission modes, and no Claude-style effort.
            self.assertEqual(post("model-reasoning-effort", {"modelReasoningEffort": "high"}).status_code, 200)
            self.assertEqual(post("model-reasoning-effort", {"modelReasoningEffort": "high; rm"}).status_code, 422)
            self.assertEqual(post("effort", {"effort": "high"}).status_code, 400)
            for mode in hapi.PERMISSION_MODES["codex"]:
                self.assertEqual(post("permission-mode", {"mode": mode}).status_code, 200, mode)
            self.assertEqual(post("permission-mode", {"mode": "bypassPermissions"}).status_code, 422)
            self.assertEqual(post("permission-mode", {"mode": "yolo", "extra": 1}).status_code, 422)
            # Claude: the five effort levels and its permission modes.
            self.detail["session"]["metadata"].update(flavor="claude", claudeSessionId="native-claude")
            self.assertEqual(post("effort", {"effort": "max"}).status_code, 200)
            self.assertEqual(post("effort", {"effort": "ultra"}).status_code, 422)
            self.assertEqual(post("model-reasoning-effort", {"modelReasoningEffort": "high"}).status_code, 400)
            self.assertEqual(post("permission-mode", {"mode": "bypassPermissions"}).status_code, 200)
            self.assertEqual(post("permission-mode", {"mode": "yolo"}).status_code, 422)
            sent = [(c.args[2], c.args[3]) for c in hub.call_args_list if c.args[1] == "POST"]
            self.assertIn(("/api/sessions/session-one/effort", {"effort": "max"}), sent)
            self.assertIn(("/api/sessions/session-one/permission-mode", {"mode": "read-only"}), sent)
            # DeepSeek Harness has no permission modes.
            self.detail["session"]["metadata"].update(flavor="dsh", dshSessionId="native-dsh")
            self.assertEqual(post("permission-mode", {"mode": "default"}).status_code, 422)

    def test_uploads_and_attachments_are_checked_before_reaching_the_host(self):
        hub = AsyncMock(side_effect=lambda d, method, path, body=None, params=None: (200, self.detail if method == "GET" else {"success": True, "path": "/tmp/up/a.png"}))
        post = lambda action, body: self.client.post(self.rest("sessions/session-one/" + action), json=body, headers={"X-Request-ID": str(uuid.uuid4())})
        with patch.object(self.bridge, "hub", new=hub):
            self.writable()
            self.assertEqual(post("upload", {"filename": "a.png", "content": "aGk=", "mimeType": "image/png"}).status_code, 200)
            for bad in ({"filename": "../a.png", "content": "aGk=", "mimeType": "image/png"},
                        {"filename": "a\\b.png", "content": "aGk=", "mimeType": "image/png"},
                        {"filename": "a.png", "content": "not base64!", "mimeType": "image/png"},
                        {"filename": "a.png", "content": "aGk=", "mimeType": "image/png", "path": "/etc"}):
                self.assertEqual(post("upload", bad).status_code, 422, bad)
            attachment = {"id": "a1", "filename": "a.png", "mimeType": "image/png", "size": 2, "path": "/tmp/up/a.png"}
            self.assertEqual(post("messages", {"text": "", "attachments": [attachment]}).status_code, 200)
            self.assertEqual(post("messages", {"text": ""}).status_code, 422)
            self.assertEqual(post("messages", {"text": "x", "attachments": [{**attachment, "previewUrl": "javascript:x"}]}).status_code, 422)
            self.assertEqual(post("messages", {"text": "x", "attachments": [{**attachment, "size": True}]}).status_code, 422)
            self.assertEqual(post("messages", {"text": "x", "attachments": [attachment] * 11}).status_code, 422)
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET access='history'")
        self.assertEqual(post("upload", {"filename": "a.png", "content": "aGk=", "mimeType": "image/png"}).status_code, 403)

    def test_git_reads_need_execution_access_and_a_relative_path(self):
        hub = AsyncMock(side_effect=lambda d, method, path, body=None, params=None: (200, self.detail if path == "/api/sessions/session-one" else {"success": True, "stdout": ""}))
        with patch.object(self.bridge, "hub", new=hub):
            self.assertEqual(self.client.get(self.rest("sessions/session-one/git-status")).status_code, 200)
            self.assertEqual(self.client.get(self.rest("sessions/session-one/git-diff-numstat?staged=true")).status_code, 200)
            self.assertEqual(self.client.get(self.rest("sessions/session-one/git-diff-file?path=src/a.js")).status_code, 200)
            self.assertEqual(hub.call_args_list[-1].kwargs.get("params") or hub.call_args_list[-1].args[4], {"path": "src/a.js"})
            for path in ("../secret", "src/../../x", "/etc/passwd", "C:/x", "\\\\server\\x", "a%00b"):
                self.assertEqual(self.client.get(self.rest("sessions/session-one/git-diff-file"), params={"path": path if path != "a%00b" else "a\x00b"}).status_code, 422, path)
            self.assertEqual(self.client.get(self.rest("sessions/session-one/git-status?path=x")).status_code, 422)
            self.assertEqual(self.client.get(self.rest("sessions/session-one/git-diff-numstat?staged=maybe")).status_code, 422)
            self.assertEqual(self.client.get(self.rest("sessions/session-one/messages?path=x")).status_code, 422)
            self.assertEqual(self.client.get(self.rest("sessions?staged=true")).status_code, 422)
            # A file read passes through (the client confines it to the session folder) with a bounded size.
            self.assertEqual(self.client.get(self.rest("sessions/session-one/file?path=a")).status_code, 200)
            self.assertEqual(hub.call_args_list[-1].kwargs.get("params") or hub.call_args_list[-1].args[4], {"path": "a", "maxBytes": str(10 * 1024 * 1024)})
            self.assertEqual(self.client.get(self.rest("sessions/session-one/file?path=a&maxBytes=999999999")).status_code, 422)
            self.assertEqual(self.client.get(self.rest("sessions/session-one/file?path=a&staged=true")).status_code, 422)
            self.assertEqual(self.client.get(self.rest("sessions/session-one/messages?maxBytes=1")).status_code, 422)
            with self.bridge.db() as c:
                c.execute("UPDATE devices SET access='history'")
            self.assertEqual(self.client.get(self.rest("sessions/session-one/git-status")).status_code, 403)
            self.assertEqual(self.client.get(self.rest("sessions/session-one/file?path=a")).status_code, 403)
            self.detail["session"]["metadata"]["machineId"] = "other"
            with self.bridge.db() as c:
                c.execute("UPDATE devices SET access='execute'")
            self.assertEqual(self.client.get(self.rest("sessions/session-one/git-status")).status_code, 403)

    def test_unknown_delivery_survives_restart_and_is_never_automatically_replayed(self):
        async def hub(d, method, path, body=None, params=None):
            if method == "GET":
                return 200, self.detail
            raise HTTPException(503, "Connection lost after dispatch")
        with patch.object(self.bridge, "hub", side_effect=hub):
            self.writable()
            rid = str(uuid.uuid4())
            self.assertEqual(self.client.post(self.rest("sessions/session-one/messages"), json={"text": "hello"}, headers={"X-Request-ID": rid}).status_code, 503)
            r = self.client.post(self.rest("sessions/session-one/messages"), json={"text": "hello"}, headers={"X-Request-ID": rid})
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["state"], "unknown")
            restarted = hapi.Bridge(self.bridge.database, self.bridge.get_user, self.bridge.url, self.bridge.secret)
            replay = restarted.reserve(rid, self.users["admin"], self.device, "sessions/session-one/messages", {"text": "hello"})
            self.assertEqual(replay.status_code, 409)

    def test_approval_fingerprint_binds_current_native_request(self):
        native_request = "runtime:thread:number:0"
        self.detail["session"]["agentState"] = {"requests": {native_request: {"tool": "shell", "turnId": "turn-one"}}}
        with patch.object(self.bridge, "hub", new=AsyncMock(return_value=(200, self.detail))):
            self.writable()
            r = self.client.post(self.rest(f"sessions/session-one/permissions/{native_request}/approve"), json={"expected_fingerprint": "stale"}, headers={"X-Request-ID": str(uuid.uuid4())})
            self.assertEqual(r.status_code, 409)
            good = self.client.post(self.rest(f"sessions/session-one/permissions/{native_request}/approve"), json={"expected_fingerprint": hapi.fingerprint(self.detail["session"]["agentState"]["requests"][native_request])}, headers={"X-Request-ID": str(uuid.uuid4())})
            self.assertEqual(good.status_code, 200)

    def test_loopback_configuration_cannot_be_changed_by_request(self):
        with self.assertRaises(ValueError):
            hapi.Bridge(self.root / "bad.sqlite", lambda _: None, "https://attacker.invalid", "x")
        self.assertEqual(self.client.get(self.rest("sessions?token=forged")).status_code, 422)

    def test_read_only_and_status_scopes_are_enforced_on_server(self):
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET access='history'")
        r = self.client.post(self.rest("machines/machine-one/spawn"), json={"directory": "E:/projects/one", "agent": "codex"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(r.status_code, 403)
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET access='status'")
        self.assertEqual(self.client.get(self.rest("sessions/session-one/messages")).status_code, 403)
        self.assertEqual(self.client.get(f"/api/hapi/devices/{self.device_id}/events?sessionId=session-one").status_code, 403)
        r = self.client.post("/cli/sessions", json={"tag": "tag", "metadata": {}}, headers={"Authorization": "Bearer " + self.token})
        self.assertEqual(r.status_code, 403)

    def test_device_enrollment_itself_is_idempotent(self):
        rid = str(uuid.uuid4())
        body = {"name": "company", "access": "status"}
        a = self.client.post("/api/hapi/devices", json=body, headers={"X-Request-ID": rid})
        b = self.client.post("/api/hapi/devices", json=body, headers={"X-Request-ID": rid})
        self.assertEqual(a.status_code, 200)
        self.assertEqual(a.json()["id"], b.json()["id"])

    def test_unidentified_hub_build_is_rejected_before_authentication(self):
        async def check():
            client = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: {"protocolVersion": 1})),
                                     post=AsyncMock())
            with self.assertRaises(HTTPException) as caught:
                await self.bridge.jwt(self.device, client)
            self.assertEqual(caught.exception.status_code, 503)
            client.post.assert_not_awaited()
        asyncio.run(check())

    def test_engine_context_cannot_silently_retarget_a_device(self):
        request = SimpleNamespace(headers={"x-fanxin-codex-home": "E:/private/codex"})
        row = self.bridge.bind_contexts(self.device, request)
        self.assertEqual(json.loads(row["contexts"])["codex"], "E:/private/codex")
        with self.assertRaises(HTTPException) as caught:
            self.bridge.bind_contexts(row, SimpleNamespace(headers={"x-fanxin-codex-home": "E:/other/codex"}))
        self.assertEqual(caught.exception.status_code, 409)
        with self.assertRaises(HTTPException):
            self.bridge.bind_contexts(row, SimpleNamespace(headers={"x-fanxin-claude-home": "/opt/protected-area"}))

    def test_native_discovery_does_not_mix_separately_authorized_projects(self):
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET roots=?", (json.dumps(["E:/projects/one", "E:/projects/two"]),))
            c.execute("INSERT INTO workspaces(id,device,name,path,path_key,state,created_at) VALUES(?,?,?,?,?,'active',1)",
                      (str(uuid.uuid4()), self.device_id, "Two", "E:/projects/two", "e:/projects/two"))
        items = [{"id": "one", "cwd": "E:/projects/one/child"}, {"id": "two", "cwd": "E:/projects/two"}]
        result = self.bridge.project_histories(self.bridge.device(self.device_id), items, "E:/projects/one")
        self.assertEqual([row["id"] for row in result], ["one"])

    def test_admin_can_download_only_the_installed_fixed_source_offer(self):
        source = self.root / "source-offer.tar.gz"
        source.write_bytes(b"isolated-source-package")
        with patch.dict("os.environ", {"FANXIN_HAPI_SOURCE_ARCHIVE": str(source)}):
            response = self.client.get("/api/hapi/source")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"isolated-source-package")

    def test_old_manual_onboarding_routes_are_gone(self):
        # Machines join through install.ps1 and a pairing code; the manual download / enrollment / prompt flow was removed.
        for method, path in [("GET", "/api/hapi/clients"), ("GET", "/api/hapi/client/windows-x64"),
                             ("GET", f"/api/hapi/devices/{self.device_id}/onboarding"),
                             ("POST", f"/api/hapi/devices/{self.device_id}/enrollment-download"),
                             ("GET", "/api/hapi/operations/x")]:
            self.assertIn(self.client.request(method, path).status_code, {404, 405}, path)

    def new_host(self, name="empty-host"):
        r = self.client.post("/api/hapi/devices", json={"name": name, "access": "execute"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(r.status_code, 200)
        did = r.json()["id"]
        token = json.loads((self.root / "hapi-enrollments" / (did + ".json")).read_text())["credential"]
        return did, token

    def machine_registration(self, token, roots):
        class Client:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def request(self, *args, **kwargs):
                return SimpleNamespace(status_code=200, json=lambda: {"machine": {"id": "workspace-host"}})
        with patch.object(hapi.httpx, "AsyncClient", return_value=Client()):
            return self.client.post("/cli/machines", headers={"Authorization": "Bearer " + token},
                                    json={"id": "workspace-host", "metadata": {"workspaceRoots": roots}})

    def validate_host(self, token, valid=True):
        headers = {"Authorization": "Bearer " + token}
        manifest = self.client.get("/cli/fanxin/workspaces", headers=headers).json()
        return self.client.post("/cli/fanxin/workspaces", headers=headers, json={"revision": manifest["revision"],
            "results": [{"id": w["id"], "valid": valid} for w in manifest["workspaces"]]})

    def add_workspace(self, did, path="D:/work/project", name="Project", rid=None):
        return self.client.post(f"/api/hapi/devices/{did}/workspaces", json={"name": name, "path": path},
                                headers={"X-Request-ID": rid or str(uuid.uuid4())})

    def test_empty_host_enrollment_and_scoped_runner_then_workspace_activation(self):
        did, token = self.new_host()
        row = self.bridge.device(did)
        self.assertEqual(json.loads(row["roots"]), [])
        self.assertEqual(self.bridge.workspaces(row), [])
        self.assertEqual(self.add_workspace(did).status_code, 409)
        self.assertEqual(self.machine_registration(token, []).status_code, 409, "empty must not mean unrestricted")
        self.assertEqual(self.validate_host(token).status_code, 200)
        self.assertEqual(self.machine_registration(token, ["D:/runner/private/.fanxin-empty-workspaces"]).status_code, 200)
        for path in ["D:/work/project", "D:/runner/private/.fanxin-empty-workspaces"]:
            with self.assertRaises(HTTPException): self.bridge.project(self.bridge.device(did), path)
        result = self.add_workspace(did)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["state"], "pending")
        with self.assertRaises(HTTPException): self.bridge.project(self.bridge.device(did), "D:/work/project")
        self.assertEqual(self.validate_host(token).status_code, 200)
        self.assertEqual(self.bridge.workspaces(self.bridge.device(did))[0]["state"], "validated")
        self.assertEqual(self.machine_registration(token, ["D:/wrong-project"]).status_code, 409)
        with self.assertRaises(HTTPException): self.bridge.project(self.bridge.device(did), "D:/work/project")
        self.assertEqual(self.machine_registration(token, ["D:/work/project"]).status_code, 200)
        self.assertEqual(self.bridge.project(self.bridge.device(did), "D:/work/project/child"), "D:/work/project/child")
        self.assertEqual(self.bridge.workspaces(self.bridge.device(did))[0]["state"], "active")

    def test_session_process_registration_needs_no_runner_whitelist_but_a_runner_still_does(self):
        did, token = self.new_host()
        self.assertEqual(self.validate_host(token).status_code, 200)
        self.assertEqual(self.machine_registration(token, ["D:/runner/private/.fanxin-empty-workspaces"]).status_code, 200)

        class Client:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def request(self, *args, **kwargs):
                return SimpleNamespace(status_code=200, json=lambda: {"machine": {"id": "workspace-host"}})

        def register(metadata):
            with patch.object(hapi.httpx, "AsyncClient", return_value=Client()):
                return self.client.post("/cli/machines", headers={"Authorization": "Bearer " + token},
                                        json={"id": "workspace-host", "metadata": metadata})

        session_side = {"host": "pc", "platform": "win32", "happyCliVersion": "0.35.0"}
        self.assertEqual(register(session_side).status_code, 200, "a Runner-spawned session must be able to register")
        self.assertEqual(register({**session_side, "capabilities": ["spawn"]}).status_code, 409, "a Runner without roots is refused")
        self.assertEqual(register({**session_side, "workspaceRoots": []}).status_code, 409)
        self.assertEqual(register({**session_side, "workspaceRoots": ["D:/not-validated"]}).status_code, 409)

    def test_validation_revision_and_negative_result_do_not_grant_access(self):
        r = self.add_workspace(self.device_id)
        self.assertEqual(r.status_code, 200)
        headers = {"Authorization": "Bearer " + self.token}
        old = self.client.get("/cli/fanxin/workspaces", headers=headers).json()
        self.assertEqual(self.add_workspace(self.device_id, "D:/work/second").status_code, 200)
        reply = self.client.post("/cli/fanxin/workspaces", headers=headers, json={"revision": old["revision"], "results": []})
        self.assertEqual(reply.status_code, 409)
        self.assertEqual(self.validate_host(self.token, valid=False).status_code, 200)
        self.assertTrue(all(w["state"] == "error" for w in self.bridge.workspaces(self.device)))
        with self.assertRaises(HTTPException): self.bridge.project(self.device, "D:/work/project")

    def test_workspace_paths_owner_scopes_and_idempotency(self):
        for root in ["D:/", "relative", "//server/share", "E:/work", "/opt/protected-area"]:
            self.assertEqual(self.add_workspace(self.device_id, root).status_code, 422)
        rid = str(uuid.uuid4())
        a = self.add_workspace(self.device_id, rid=rid)
        b = self.add_workspace(self.device_id, rid=rid)
        self.assertEqual(a.json()["id"], b.json()["id"])
        self.assertEqual(self.add_workspace(self.device_id, "d:\\WORK\\project").status_code, 409)
        self.client.cookies.set("who", "other-admin")
        self.assertEqual(self.add_workspace(self.device_id).status_code, 404)
        self.assertEqual(self.client.get(f"/api/hapi/devices/{self.device_id}/workspaces").status_code, 404)
        self.assertEqual(self.client.delete(f"/api/hapi/devices/{self.device_id}/workspaces/{a.json()['id']}").status_code, 404)
        self.client.cookies.set("who", "admin")
        with self.bridge.db() as c:c.execute("UPDATE devices SET access='status' WHERE id=?", (self.device_id,))
        self.assertEqual(self.add_workspace(self.device_id, "D:/third").status_code, 403)
        response = self.client.post(f"/api/hapi/devices/{self.device_id}/workspaces", headers={"Origin": "https://foreign.invalid"})
        self.assertEqual(response.status_code, 403)

    def test_workspace_delete_clears_history_and_prevents_rediscovery(self):
        async def hub(d, method, path, body=None, params=None):
            return 200, {"sessions": [self.detail["session"]]} if path == "/api/sessions" else self.detail
        with patch.object(self.bridge, "hub", new=hub):
            self.writable()
            response = self.client.delete(f"/api/hapi/devices/{self.device_id}/workspaces/{self.workspace_id}")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["deleted"])
            self.assertEqual(self.bridge.workspaces(self.device), [])
            self.assertFalse(self.bridge.visible_session(self.device, self.detail["session"]))
            self.assertEqual(self.client.get(self.rest("sessions/session-one")).status_code, 404)
            self.assertEqual(self.client.get(self.rest("sessions")).json()["sessions"], [])
            with self.bridge.db() as c:
                self.assertEqual(c.execute("SELECT count(*) FROM session_index").fetchone()[0], 0)
            readded = self.add_workspace(self.device_id, "E:/projects/one").json()["id"]
            self.assertNotEqual(readded, self.workspace_id)
            self.assertEqual(self.client.get(self.rest("sessions/session-one")).status_code, 404)

    def test_migration_is_idempotent_and_preserves_legacy_host_and_native_associations(self):
        path = self.root / "legacy.sqlite3"
        import sqlite3
        with sqlite3.connect(path) as c:
            c.executescript("""CREATE TABLE devices(id TEXT PRIMARY KEY,owner INTEGER,name TEXT,credential_hash TEXT,namespace TEXT,roots TEXT,machine_id TEXT,revoked INTEGER DEFAULT 0,created_at INTEGER,last_seen INTEGER);
                CREATE TABLE session_index(device TEXT,session TEXT,machine TEXT,native TEXT,engine TEXT,project TEXT,writable INTEGER DEFAULT 0,PRIMARY KEY(device,session));""")
            for did in ["home", "company"]:
                c.execute("INSERT INTO devices VALUES(?,1,?,?,?,?,?,0,1,1)", (did,did,'hash-'+did,'ns-'+did,json.dumps(['D:/repo','D:/repo/nested']),did))
                c.execute("INSERT INTO session_index VALUES(?,?,'machine','native-original','codex','D:/repo/nested/child',1)", (did,'session-'+did))
        c.close()
        with patch.object(hapi, "normalized_path", side_effect=RuntimeError("interrupted migration")):
            with self.assertRaises(RuntimeError):
                hapi.Bridge(path, self.bridge.get_user, self.bridge.url, self.bridge.secret)
        with sqlite3.connect(path) as c:
            self.assertNotIn("workspace_protocol", {r[1] for r in c.execute("PRAGMA table_info(devices)")})
            self.assertEqual(c.execute("SELECT count(*) FROM session_index WHERE native='native-original'").fetchone()[0], 2)
        c.close()
        first = hapi.Bridge(path, self.bridge.get_user, self.bridge.url, self.bridge.secret)
        home = first.workspaces(first.device("home"))
        company = first.workspaces(first.device("company"))
        self.assertEqual(len(home), 2)
        self.assertNotEqual(home[0]["id"], company[0]["id"])
        second = hapi.Bridge(path, self.bridge.get_user, self.bridge.url, self.bridge.secret)
        self.assertEqual(home, second.workspaces(second.device("home")))
        with second.db() as c:
            native, wid = c.execute("SELECT native,workspace FROM session_index WHERE device='home'").fetchone()
        self.assertEqual(native, "native-original")
        self.assertEqual(next(w for w in home if w["id"]==wid)["path"], "D:/repo/nested")

    def test_pending_nested_workspace_cannot_inherit_parent_execution_or_forge_validation(self):
        response = self.add_workspace(self.device_id, "E:/projects/one/nested")
        self.assertEqual(response.status_code, 200)
        with self.assertRaises(HTTPException):
            self.bridge.project(self.device, "E:/projects/one/nested/file")
        headers = {"Authorization": "Bearer " + self.token}
        manifest = self.client.get("/cli/fanxin/workspaces", headers=headers).json()
        item = {"id": manifest["workspaces"][0]["id"], "valid": True}
        result = self.client.post("/cli/fanxin/workspaces", headers=headers,
                                  json={"revision": manifest["revision"], "results": [item, item]})
        self.assertEqual(result.status_code, 422)
        self.assertEqual(self.client.post("/cli/fanxin/workspaces", json={}).status_code, 401)
        self.assertEqual(self.client.get("/cli/fanxin/workspaces", headers={"Authorization": "Bearer forged"}).status_code, 401)

    def test_missing_client_rpc_becomes_a_readable_503_instead_of_a_raw_500(self):
        raw = "RPC handler not registered: d1c5a975-3aa5-4fab-ac14-987b989d7196:agent-availability"
        status, data = self.bridge.host_unreachable(500, {"error": raw})
        self.assertEqual(status, 503)
        self.assertEqual(data["code"], "host_rpc_unavailable")
        self.assertNotIn("d1c5a975", data["error"])
        self.assertEqual(data["hub_error"], raw)
        self.assertNotIn("版本过旧", data["error"], "a runner that is not connected is not necessarily an old client")
        self.assertEqual(self.bridge.host_unreachable(503, {"error": "RPC socket disconnected: m:x"})[0], 503)
        self.assertEqual(self.bridge.host_unreachable(500, {"error": "boom"}), (500, {"error": "boom"}))
        self.assertEqual(self.bridge.host_unreachable(200, {"machines": []}), (200, {"machines": []}))
        self.assertEqual(self.bridge.host_unreachable(500, ["x"]), (500, ["x"]))


if __name__ == "__main__":
    unittest.main()
