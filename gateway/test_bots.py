import asyncio
import base64
import importlib.machinery
import json
import os
import sys
import tempfile
import time
import types
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

multipart = types.ModuleType("multipart")
multipart.__spec__ = importlib.machinery.ModuleSpec("multipart", loader=None)
multipart.__version__ = "0.0.0"
multipart_sub = types.ModuleType("multipart.multipart")
multipart_sub.parse_options_header = lambda value: (value, {})
sys.modules.setdefault("multipart", multipart)
sys.modules.setdefault("multipart.multipart", multipart_sub)
import test_env  # noqa: F401  (a temporary FANXIN_BASE before app is imported)
os.environ.setdefault("FANXIN_BASE", tempfile.mkdtemp(prefix="fanxin-bots-"))
sys.path.insert(0, str(Path(__file__).parent))
import app  # noqa: E402
import bot_events as ev  # noqa: E402
import bots as bots_module  # noqa: E402
import hapi_bridge  # noqa: E402
import quota as quota_module  # noqa: E402

DEVICE = "11111111-2222-4333-8444-555555555555"
WORKSPACE = "ws-one"


class EventConversionTests(unittest.TestCase):
    def test_chat_message_splits_attachments(self):
        row = {"id": 7, "role": "user", "content": "看这个 ![a](/api/uploads/1/x.png) 和 [报告](/api/uploads/1/r.pdf)", "created_at": 10}
        message = ev.chat_message(row)
        self.assertEqual(message["id"], "m7")
        self.assertEqual(message["created_at"], 10_000)
        self.assertEqual([p["type"] for p in message["parts"]], ["text", "attachment", "attachment"])
        self.assertEqual(message["parts"][0]["text"], "看这个  和")
        self.assertEqual(message["parts"][1]["kind"], "image")
        self.assertEqual(ev.chat_message({"id": 8, "role": "ai", "content": "![x](/api/uploads/1/y.png)", "created_at": 1})["parts"][0]["type"], "text")

    def test_queued_hub_messages_are_marked(self):
        records = [{"id": "u1", "seq": 1, "createdAt": 1, "localId": "L1", "invokedAt": 5, "content": {"role": "user", "content": {"type": "text", "text": "已读"}}},
                   {"id": "u2", "seq": 2, "createdAt": 2, "localId": "L2", "invokedAt": None, "content": {"role": "user", "content": {"type": "text", "text": "排队"}}}]
        messages = ev.hapi_messages(records)
        self.assertNotIn("queued", messages[0])
        self.assertEqual((messages[1]["queued"], messages[1]["local_id"]), (True, "L2"))

    def test_plain_preview_strips_markdown(self):
        text = "可以：\n\n1. **莫干山**：民宿\n```text\nx\n```\n![a](/api/uploads/1/a.png) [报告](/api/uploads/1/r.pdf)"
        self.assertEqual(ev.plain_preview(text), "可以： 莫干山：民宿 [图片] 报告")

    def test_chat_job_events(self):
        self.assertEqual([e["type"] for e in ev.chat_job_event("j", {"type": "job.state", "state": "queued"})],
                         ["thread.state", "message.start"])
        self.assertEqual(ev.chat_job_event("j", {"type": "job.state", "state": "failed"})[0]["state"], "error")
        self.assertEqual(ev.chat_job_event("j", {"type": "job.state", "state": "completed"})[0]["state"], "idle")
        self.assertEqual(ev.chat_job_event("j", {"type": "delta", "content": "hi"}),
                         [{"type": "part.delta", "message_id": "job_j", "index": 0, "part_type": "text", "text": "hi"}])
        self.assertEqual(ev.chat_job_event("j", {"type": "replace", "content": "x"})[0]["part"], {"type": "text", "text": "x"})
        self.assertEqual(ev.chat_job_event("j", {"type": "status", "message": "等待批准"})[0]["state"], "waiting")
        self.assertEqual(ev.chat_job_event("j", {"type": "status", "message": "排队等待中"})[0]["state"], "running")
        self.assertEqual([e["type"] for e in ev.chat_job_event("j", {"type": "done"})], ["message.done", "thread.state"])
        self.assertEqual(ev.chat_job_event("j", {"type": "error", "message": "x"})[1]["state"], "error")
        self.assertEqual(ev.chat_job_event("j", {"type": "heartbeat"}), [])

    def test_claude_turn_groups_tool_call_and_result(self):
        records = [
            {"id": "u1", "seq": 1, "createdAt": 1000, "content": {"role": "user", "content": {"type": "text", "text": "跑测试"}}},
            {"id": "a1", "seq": 2, "createdAt": 1001, "content": {"role": "agent", "content": {"type": "output", "data": {
                "type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "先看看"},
                                                             {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "npm test"}}]}}}}},
            {"id": "a2", "seq": 3, "createdAt": 1002, "content": {"role": "agent", "content": {"type": "output", "data": {
                "type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok 3 tests"}]}}}}},
            {"id": "a3", "seq": 4, "createdAt": 1003, "content": {"role": "agent", "content": {"type": "output", "data": {
                "type": "assistant", "message": {"content": [{"type": "text", "text": "全部通过"}]}}}}},
            {"id": "a4", "seq": 5, "createdAt": 1004, "content": {"role": "agent", "content": {"type": "output", "data": {
                "type": "system", "subtype": "turn_duration"}}}},
        ]
        messages = ev.hapi_messages(records)
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        self.assertEqual(messages[1]["id"], "ra1")
        parts = messages[1]["parts"]
        self.assertEqual([p["type"] for p in parts], ["reasoning", "tool", "text"])
        self.assertEqual(parts[1]["status"], "ok")
        self.assertEqual(parts[1]["output"], "ok 3 tests")

    def test_codex_records_and_failed_tool(self):
        records = [
            {"id": "c1", "seq": 1, "createdAt": 1, "content": {"role": "agent", "content": {"type": "codex", "data": {"type": "reasoning", "message": "想想"}}}},
            {"id": "c2", "seq": 2, "createdAt": 2, "content": {"role": "agent", "content": {"type": "codex", "data": {
                "type": "tool-call", "callId": "k", "name": "shell", "input": {"command": ["ls"]}}}}},
            {"id": "c3", "seq": 3, "createdAt": 3, "content": {"role": "agent", "content": {"type": "codex", "data": {
                "type": "tool-call-result", "callId": "k", "output": {"exit_code": 2, "stdout": "nope"}}}}},
            {"id": "c4", "seq": 4, "createdAt": 4, "content": {"role": "agent", "content": {"type": "codex", "data": {"type": "token_count"}}}},
            {"id": "c5", "seq": 5, "createdAt": 5, "content": {"role": "agent", "content": {"type": "codex", "data": {"type": "message", "message": "完成"}}}},
        ]
        [message] = ev.hapi_messages(records)
        self.assertEqual([p["type"] for p in message["parts"]], ["reasoning", "tool", "text"])
        self.assertEqual(message["parts"][1]["status"], "error")
        self.assertEqual(message["parts"][1]["output"], "nope")

    def test_acp_agent_messages(self):
        records = [
            {"id": "u", "seq": 1, "createdAt": 1, "content": {"role": "user", "content": {"type": "text", "text": "看看测试"}}},
            {"id": "a1", "seq": 2, "createdAt": 2, "content": {"role": "agent", "content": {"type": "codex", "data": {"type": "reasoning", "text": "先跑测试"}}}},
            {"id": "a2", "seq": 3, "createdAt": 3, "content": {"role": "agent", "content": {"type": "codex", "data": {
                "type": "tool_call", "id": "t1", "name": "run", "title": "运行 npm test", "input": {"command": "npm test"}, "status": "pending"}}}},
            {"id": "a3", "seq": 4, "createdAt": 4, "content": {"role": "agent", "content": {"type": "codex", "data": {
                "type": "tool_call", "id": "t1", "name": "run", "input": {"command": "npm test"}, "status": "in_progress"}}}},
            {"id": "a4", "seq": 5, "createdAt": 5, "content": {"role": "agent", "content": {"type": "codex", "data": {
                "type": "tool_result", "id": "t1", "output": "3 passed", "status": "completed"}}}},
            {"id": "a5", "seq": 6, "createdAt": 6, "content": {"role": "agent", "content": {"type": "codex", "data": {"type": "text", "text": "都通过了"}}}},
            {"id": "a6", "seq": 7, "createdAt": 7, "content": {"role": "agent", "content": {"type": "codex", "data": {"type": "usage", "inputTokens": 1, "outputTokens": 2}}}},
        ]
        user, assistant = ev.hapi_messages(records)
        self.assertEqual(user["parts"], [{"type": "text", "text": "看看测试"}])
        kinds = [(p["type"], p.get("text") or p.get("name"), p.get("status")) for p in assistant["parts"]]
        self.assertEqual(kinds, [("reasoning", "先跑测试", None), ("tool", "运行 npm test", "ok"), ("text", "都通过了", None)])
        self.assertEqual(assistant["parts"][1]["output"], "3 passed")

    def test_approvals_state_and_diffs(self):
        state = {"requests": {"r1": {"tool": "Bash", "arguments": {"command": "rm -rf build"}, "createdAt": 5}}}
        [part] = ev.approval_parts(state, {"r1": "fp"})
        self.assertEqual((part["title"], part["detail"], part["fingerprint"], part["state"]), ("想运行命令", "rm -rf build", "fp", "pending"))
        self.assertEqual(ev.hapi_state({"active": True, "thinking": True, "agentState": state}), "waiting")
        self.assertEqual(ev.hapi_state({"active": True, "thinking": True}), "running")
        self.assertEqual(ev.hapi_state({"active": False}), "idle")
        self.assertEqual([e["type"] for e in ev.diff_approvals([], [part])], ["part.add"])
        self.assertEqual(ev.diff_approvals([part], [])[0]["part"]["state"], "resolved")
        before = [{"id": "a", "role": "assistant", "created_at": 1, "parts": [{"type": "tool", "id": "t", "status": "running"}]}]
        after = [{"id": "a", "role": "assistant", "created_at": 1, "parts": [{"type": "tool", "id": "t", "status": "ok"},
                                                                            {"type": "text", "text": "好"}]},
                 {"id": "b", "role": "user", "created_at": 2, "parts": [{"type": "text", "text": "继续"}]}]
        self.assertEqual([e["type"] for e in ev.diff_messages(before, after)],
                         ["part.update", "part.add", "message.start", "part.add"])


class FormAndGitTests(unittest.TestCase):
    def test_question_forms(self):
        ask = {"tool": "AskUserQuestion", "arguments": {"questions": [
            {"header": "范围", "question": "改哪些文件？", "multiSelect": True,
             "options": [{"label": "只改测试", "description": "不碰源码"}, {"label": "都改"}]},
            {"question": "要提交吗？", "options": [{"label": "要"}, {"label": "不要"}], "allowFreeText": False}]}}
        [part] = ev.approval_parts({"requests": {"q1": ask}})
        self.assertIsNone(part["detail"])
        form = part["form"]
        self.assertEqual(form["style"], "ask")
        self.assertEqual([(q["key"], q["multiple"], q["other"]) for q in form["questions"]], [("0", True, True), ("1", False, False)])
        self.assertEqual(form["questions"][0]["options"][0], {"label": "只改测试", "description": "不碰源码"})
        codex = {"tool": "request_user_input", "arguments": {"questions": [
            {"id": "lang", "question": "用什么语言？", "options": [{"label": "Python"}], "isOther": True},
            {"id": "name", "question": "叫什么？", "required": False}, {"question": "no id is skipped"}]}}
        [part] = ev.approval_parts({"requests": {"q2": codex}})
        self.assertEqual(part["form"]["style"], "input")
        self.assertEqual(part["form"]["other_value"], "None of the above")
        self.assertEqual([(q["key"], q["other"], q["required"]) for q in part["form"]["questions"]], [("lang", True, True), ("name", True, False)])
        [plain] = ev.approval_parts({"requests": {"r": {"tool": "Bash", "arguments": {"command": "ls"}}}})
        self.assertNotIn("form", plain)

    def test_answer_shapes(self):
        self.assertTrue(ev.valid_answers({"0": ["都改"], "1": ["要"]}))
        self.assertTrue(ev.valid_answers({"lang": {"answers": ["None of the above", "user_note: Rust"]}}))
        for bad in [{}, {"0": "x"}, {"0": ["a"], "lang": {"answers": ["b"]}}, {"lang": {"answers": ["a"], "x": 1}}, {"": ["a"]}, ["a"]]:
            self.assertFalse(ev.valid_answers(bad), bad)

    def test_git_status_and_numstat_parsing(self):
        status = "\n".join([
            "# branch.oid abc", "# branch.head main", "# branch.ab +2 -1",
            "1 .M N... 100644 100644 100644 aaa bbb src/app.py",
            "1 M. N... 100644 100644 100644 aaa bbb docs/read me.md",
            "2 R. N... 100644 100644 100644 aaa bbb R100 new name.py\told.py",
            "u UU N... 100644 100644 100644 100644 a b c conflict.txt",
            "? notes.txt"])
        branch, files = bots_module.Bots.parse_git_status(status)
        self.assertEqual(branch, {"head": "main", "ahead": 2, "behind": 1})
        self.assertEqual([(f["path"], f["status"], f["staged"], f["from"]) for f in files], [
            ("src/app.py", "modified", False, None), ("docs/read me.md", "modified", True, None),
            ("new name.py", "renamed", True, "old.py"), ("conflict.txt", "conflict", False, None), ("notes.txt", "untracked", False, None)])
        stats = bots_module.Bots.parse_numstat("3\t1\tsrc/app.py\n-\t-\tlogo.png\n2\t0\tsrc/{old => new}.py\n")
        self.assertEqual(stats["src/app.py"], {"insertions": 3, "deletions": 1, "binary": False})
        self.assertTrue(stats["logo.png"]["binary"])
        self.assertIn("src/new.py", stats)


class BotsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.db_patch = patch.object(app, "DB_FILE", root / "fanxin.db")
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.temp.cleanup)
        app.init_db()
        now = int(time.time())
        with app.db() as conn:
            for uid, name, role, allowed in [(1, "admin", "admin", None), (2, "user", "user", json.dumps(["custom:p1:m1"])),
                                             (3, "other", "user", None)]:
                conn.execute("INSERT INTO users(id,username,password_hash,password_salt,iterations,role,enabled,allowed_model_ids,created_at,updated_at) "
                             "VALUES(?,?,?,?,?,?,1,?,?,?)", (uid, name, "x", "y", 1, role, allowed, now, now))
            for pid, name in [("p1", "DeepSeek"), ("p2", "Other")]:
                conn.execute("INSERT INTO provider_configs(id,name,base_url,api_key,model_ids,enabled,chat_apis,created_at,updated_at) "
                             "VALUES(?,?,?,?,?,1,'{}',?,?)", (pid, name, "https://api.example.test/v1", "sk-secret-" + pid,
                                                              json.dumps(["m1"]), now, now))
            conn.executemany("INSERT INTO conversations(id,user_id,title,mode,chat_model,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                             [("conv-a", 1, "A", "chat", "custom:p1:m1", "idle", now, now),
                              ("conv-b", 1, "B", "chat", "antigravity:gemini", "idle", now, now),
                              ("conv-c", 1, "C", "chat", None, "idle", now, now),
                              ("conv-u", 2, "U", "chat", "custom:p1:m1", "idle", now, now)])
            conn.execute("INSERT INTO messages(conversation_id,role,content,created_at) VALUES('conv-a','user','你好',?)", (now,))
            conn.execute("INSERT INTO messages(conversation_id,role,content,created_at) VALUES('conv-a','ai','你好呀',?)", (now,))
        with patch.dict("os.environ", {"FANXIN_HAPI_URL": "http://127.0.0.1:3006", "FANXIN_HAPI_TOKEN": "hub-master"}):
            self.bridge = hapi_bridge.install(FastAPI(), root / "bridge.sqlite3", lambda r: None, lambda uid: uid == 1, root)
        with self.bridge.db() as c:
            c.execute("INSERT INTO devices(id,owner,name,credential_hash,namespace,roots,machine_id,created_at,last_seen,workspace_protocol) "
                      "VALUES(?,1,'书房电脑','h','ns','[]','machine-one',1,?,1)", (DEVICE, now))
            c.execute("INSERT INTO workspaces(id,device,name,path,path_key,state,created_at) VALUES(?,?,?,?,?,'active',1)",
                      (WORKSPACE, DEVICE, "fanxin", "E:/projects/fanxin", "e:/projects/fanxin"))
        self.hub_calls = []
        self.session = {"id": "s1", "active": True, "thinking": True, "createdAt": int(time.time() * 1000), "updatedAt": int(time.time() * 1000),
                        "agentState": {"requests": {"r1": {"tool": "Bash", "arguments": {"command": "npm test"}}}},
                        "metadata": {"path": "E:/projects/fanxin", "machineId": "machine-one", "flavor": "codex",
                                     "codexSessionId": "native-1", "summary": {"text": "修复登录"}}}
        self.bridge.hub = AsyncMock(side_effect=self.fake_hub)

        test_app = FastAPI()

        @test_app.middleware("http")
        async def auth(request: Request, call_next):
            who = request.cookies.get("who")
            with app.db() as conn:
                request.state.user = conn.execute("SELECT id, username, role, enabled, allowed_model_ids FROM users WHERE username=?",
                                                  (who,)).fetchone()
            if request.state.user is None:
                from fastapi.responses import JSONResponse
                return JSONResponse({"detail": "Unauthorized"}, status_code=401)
            return await call_next(request)

        self.schedule = patch.object(app, "schedule_persisted_job", lambda job_id: None)
        self.schedule.start()
        self.addCleanup(self.schedule.stop)
        catalog = {"providers": [{"id": "custom:p1", "name": "DeepSeek"}, {"id": "custom:p2", "name": "Other"},
                                 {"id": "antigravity", "name": "Antigravity"}],
                   "models": [{"id": "custom:p1:m1", "provider": "custom:p1"}, {"id": "custom:p2:m1", "provider": "custom:p2"},
                              {"id": "antigravity:gemini", "provider": "antigravity"}]}
        self.catalog = patch.object(app.providers, "merged_model_catalog", lambda: catalog)
        self.catalog.start()
        self.addCleanup(self.catalog.stop)
        self.bots = bots_module.install(test_app, app, self.bridge)
        self.client = TestClient(test_app)
        self.client.cookies.set("who", "admin")

    def fake_hub(self, device, method, path, body=None, params=None):
        self.hub_calls.append((method, path, body, params))
        if method == "GET" and path == "/api/sessions":
            return 200, {"sessions": [self.session]}
        if method == "GET" and path == "/api/sessions/s1":
            return 200, {"session": self.session}
        if method == "GET" and path == "/api/sessions/s1/messages":
            return 200, {"messages": [
                {"id": "u1", "seq": 1, "createdAt": 1, "content": {"role": "user", "content": {"type": "text", "text": "修一下"}}},
                {"id": "a1", "seq": 2, "createdAt": 2, "content": {"role": "agent", "content": {"type": "codex", "data": {"type": "message", "message": "好的"}}}}],
                "page": {"hasMore": True, "nextBeforeSeq": 1, "nextBeforeAt": 1}}
        if method == "GET" and path == "/api/codex/sessions":
            return 200, {"success": True, "sessions": [{"id": "native-9", "title": "旧会话", "cwd": "E:/projects/fanxin/app"},
                                                       {"id": "native-x", "title": "别处", "cwd": "E:/elsewhere"}]}
        if method == "POST" and path == "/api/codex/sync-session":
            return 200, {"success": True, "hapiSessionIds": ["s9"]}
        if method == "GET" and path == "/api/machines/machine-one/codex-models":
            return 200, {"models": [{"id": "gpt-5", "displayName": "GPT-5", "supportedReasoningEfforts": ["low", "high"]}]}
        if method == "POST" and path == "/api/sessions/s1/upload":
            return 200, {"path": "E:/projects/fanxin/.fanxin-uploads/notes.txt"}
        if method == "POST" and path.startswith("/api/sessions/s1/messages/") and path.endswith("/steer"):
            return 200, getattr(self, "steer_reply", {"status": "failed"})
        if method == "DELETE" and path.startswith("/api/sessions/s1/messages/"):
            return 200, {"status": "cancelled", "localId": path.rsplit("/", 1)[-1]}
        if method == "POST" and path.endswith("/spawn"):
            return 200, {"type": "success", "sessionId": "s2"}
        if method == "GET" and path == "/api/sessions/s2":
            return 200, {"session": {**self.session, "id": "s2", "agentState": {}}}
        if method == "POST":
            return 200, {"ok": True}
        return 404, {"error": "not found"}

    def bot_by(self, items, **match):
        return next(b for b in items if all(b.get(k) == v for k, v in match.items()))

    def test_migration_groups_by_provider_and_is_reentrant(self):
        first = self.client.get("/api/bots").json()["items"]
        names = sorted(b["name"] for b in first)
        self.assertIn("DeepSeek", names)
        self.assertIn("Antigravity", names)
        self.assertIn("未分类", names)
        deepseek = self.bot_by(first, name="DeepSeek")
        self.assertEqual(deepseek["runtime"], "direct")
        self.assertEqual(deepseek["thread_count"], 1)
        harness = self.bot_by(first, harness="codex")
        self.assertEqual(harness["device_id"], DEVICE)
        self.assertEqual(harness["workspace_id"], WORKSPACE)
        self.assertEqual(harness["state"], "waiting")
        self.assertEqual(harness["pending_approvals"], 1)
        self.assertTrue(harness["capabilities"]["approvals"])
        self.assertFalse(deepseek["capabilities"]["approvals"])
        with app.db() as conn:
            counts = (conn.execute("SELECT COUNT(*) FROM bots").fetchone()[0], conn.execute("SELECT COUNT(*) FROM bot_threads").fetchone()[0])
        second = self.client.get("/api/bots").json()["items"]
        with app.db() as conn:
            self.assertEqual(counts, (conn.execute("SELECT COUNT(*) FROM bots").fetchone()[0],
                                      conn.execute("SELECT COUNT(*) FROM bot_threads").fetchone()[0]))
        self.assertEqual(sorted(b["id"] for b in first), sorted(b["id"] for b in second))
        # Keys never appear in any Bot payload.
        self.assertNotIn("sk-secret", json.dumps(second))

    def test_api_bot_files_go_through_the_same_thread_upload(self):
        import base64
        bad = self.client.post("/api/threads/c_conv-a/upload", json={"filename": "x.exe", "content": base64.b64encode(b"MZ").decode(), "mimeType": ""})
        self.assertEqual(bad.status_code, 422)
        up = self.client.post("/api/threads/c_conv-a/upload", json={"filename": "笔记.txt", "content": base64.b64encode("正文".encode()).decode(),
                                                                       "mimeType": "text/plain"})
        self.assertEqual(up.status_code, 200, up.text)
        attachment = up.json()["attachment"]
        self.assertEqual((attachment["kind"], attachment["filename"]), ("file", "笔记.txt"))
        self.assertTrue(attachment["url"].startswith("/api/uploads/"))
        sent = self.client.post("/api/threads/c_conv-a/messages", json={"text": "看看", "attachments": [attachment]})
        self.assertEqual(sent.status_code, 200, sent.text)
        with app.db() as conn:
            job = conn.execute("SELECT request_json FROM jobs WHERE conversation_id='conv-a' ORDER BY created_at DESC LIMIT 1").fetchone()
        self.assertEqual(json.loads(job[0])["message"], f"看看\n\n[附件：笔记.txt]({attachment['url']})")
        # Someone else's upload is not turned into a link.
        other = {**attachment, "url": "/api/uploads/999/x.txt"}
        self.assertEqual(self.bots.driver("c").inline_uploads({"id": 1}, bots_module.MessageCreate(text="t", attachments=[other])).text, "t")

    def test_chat_thread_detail_and_new_thread_go_through_jobs(self):
        bots = self.client.get("/api/bots").json()["items"]
        deepseek = self.bot_by(bots, name="DeepSeek")
        detail = self.client.get("/api/threads/c_conv-a").json()
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "assistant"])
        self.assertEqual(detail["thread"]["state"], "idle")
        created = self.client.post(f"/api/bots/{deepseek['id']}/threads", json={"text": "新问题"})
        self.assertEqual(created.status_code, 200, created.text)
        tid = created.json()["thread_id"]
        self.assertTrue(tid.startswith("c_"))
        with app.db() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE conversation_id=?", (tid[2:],)).fetchone()
        self.assertEqual(json.loads(job["request_json"])["chat_model"], "custom:p1:m1")
        threads = self.client.get(f"/api/bots/{deepseek['id']}/threads").json()["items"]
        self.assertEqual({t["id"] for t in threads}, {"c_conv-a", tid})
        self.assertEqual(next(t for t in threads if t["id"] == tid)["state"], "running")
        with patch.object(self.bots.queue, "dispatch", lambda *a: None):
            again = self.client.post(f"/api/threads/{tid}/messages", json={"text": "再来"})
        self.assertTrue(again.json()["queued"])   # a running job: the Gateway queues it instead of refusing
        stopped = self.client.post(f"/api/threads/{tid}/stop").json()
        self.assertTrue(stopped["stopped"])
        self.assertEqual(self.client.patch("/api/threads/c_conv-a", json={"title": "改名", "pinned": True, "read": True}).status_code, 200)
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT title FROM conversations WHERE id='conv-a'").fetchone()[0], "改名")
            self.assertEqual(conn.execute("SELECT pinned FROM bot_threads WHERE thread_id='c_conv-a'").fetchone()[0], 1)
        # Archiving hides a thread from the default list (and unpins it); the archived list and the count still see it.
        self.assertEqual(self.client.patch("/api/threads/c_conv-a", json={"archived": True}).status_code, 200)
        listed = self.client.get(f"/api/bots/{deepseek['id']}/threads").json()
        self.assertEqual({t["id"] for t in listed["items"]}, {tid})
        self.assertEqual(listed["archived_count"], 1)
        hidden = self.client.get(f"/api/bots/{deepseek['id']}/threads?archived=true").json()["items"]
        self.assertEqual([(t["id"], t["archived"], t["pinned"]) for t in hidden], [("c_conv-a", True, False)])
        # Writing in it brings it back.
        with patch.object(self.bots.queue, "dispatch", lambda *a: None):
            self.client.post("/api/threads/c_conv-a/messages", json={"text": "回来"})
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT archived FROM bot_threads WHERE thread_id='c_conv-a'").fetchone()[0], 0)
        self.assertEqual(self.client.post("/api/threads/c_conv-a/approvals/x", json={"decision": "allow_once"}).status_code, 404)

    def test_harness_thread_detail_approval_and_spawn(self):
        bots = self.client.get("/api/bots").json()["items"]
        tid = f"h_{DEVICE}_s1"
        detail = self.client.get(f"/api/threads/{tid}")
        self.assertEqual(detail.status_code, 200, detail.text)
        detail = detail.json()
        self.assertEqual(detail["thread"]["title"], "修复登录")
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "assistant"])
        self.assertEqual(detail["next_cursor"], "1:1")
        [approval] = detail["approvals"]
        self.assertEqual(approval["detail"], "npm test")
        older = self.client.get(f"/api/threads/{tid}/messages", params={"before": "1:1"})
        self.assertEqual(older.status_code, 200)
        self.assertEqual(self.hub_calls[-1][3], {"limit": "50", "beforeSeq": "1", "beforeAt": "1"})
        self.assertEqual(self.client.post(f"/api/threads/{tid}/approvals/r1", json={"decision": "nope"}).status_code, 422)
        self.assertEqual(self.client.post(f"/api/threads/{tid}/approvals/r1", json={"decision": "allow_once"}).status_code, 409)
        with self.bridge.db() as c:  # Only sessions fanxin started (or resumed) take decisions.
            c.execute("UPDATE session_index SET writable=1")
        ok = self.client.post(f"/api/threads/{tid}/approvals/r1", json={"decision": "allow_thread"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(ok.status_code, 200, ok.text)
        method, path, body, _ = self.hub_calls[-1]
        self.assertEqual((method, path), ("POST", "/api/sessions/s1/permissions/r1/approve"))
        self.assertEqual(body, {"decision": "approved_for_session"})
        self.assertEqual(self.client.post(f"/api/threads/{tid}/approvals/gone", json={"decision": "deny"}).status_code, 409)

        harness = self.bot_by(bots, harness="codex")
        self.client.patch(f"/api/bots/{harness['id']}", json={"tools": False})
        self.hub_calls.clear()
        spawned = self.client.post(f"/api/bots/{harness['id']}/threads", json={"text": "开始"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(spawned.status_code, 200, spawned.text)
        self.assertEqual(spawned.json()["thread_id"], f"h_{DEVICE}_s2")
        posts = [(p, b) for m, p, b, _ in self.hub_calls if m == "POST"]
        self.assertEqual(posts[0], ("/api/machines/machine-one/spawn",
                                    {"directory": "E:/projects/fanxin", "agent": "codex", "permissionMode": "default"}))
        self.assertEqual(posts[1], ("/api/sessions/s2/permission-mode", {"mode": "read-only"}))
        self.assertEqual(posts[2][0], "/api/sessions/s2/messages")
        self.assertEqual(posts[2][1]["text"], "开始")
        threads = self.client.get(f"/api/bots/{harness['id']}/threads").json()["items"]
        self.assertIn(f"h_{DEVICE}_s2", {t["id"] for t in threads})

    @staticmethod
    def fake_request(polls, last_event_id=""):
        class FakeRequest:
            headers = {"last-event-id": last_event_id} if last_event_id else {}
            query_params = {}
            calls = 0

            async def is_disconnected(self):
                FakeRequest.calls += 1
                return FakeRequest.calls > polls
        return FakeRequest()

    @staticmethod
    def collect(stream):
        async def run():
            out = []
            async for chunk in stream:
                out.append(chunk)
            return out
        chunks = asyncio.run(run())
        events = []
        for chunk in chunks:
            ident = None
            for line in chunk.splitlines():
                if line.startswith("id: "):
                    ident = line[4:]
                if line.startswith("data: "):
                    events.append((ident, json.loads(line[6:])))
        return events

    @staticmethod
    def drain(source):
        async def run():
            return [item async for item in source]
        return asyncio.run(run())

    @staticmethod
    def stops_after(polls):
        state = {"calls": 0}

        async def stopped():
            state["calls"] += 1
            return state["calls"] > polls
        return stopped

    def test_chat_source_follows_the_active_job(self):
        bots = self.client.get("/api/bots").json()["items"]
        deepseek = self.bot_by(bots, name="DeepSeek")
        tid = self.client.post(f"/api/bots/{deepseek['id']}/threads", json={"text": "问"}).json()["thread_id"]
        user = self.bots.user_row(1)
        ref = self.bots.thread_ref(user, tid)
        with app.db() as conn:
            job_id = conn.execute("SELECT id FROM jobs WHERE conversation_id=?", (ref.ident,)).fetchone()[0]
        app.append_job_event(job_id, {"type": "delta", "content": "答"})
        app.append_job_event(job_id, {"type": "done"})
        jobs = self.bots.driver("c")
        items = self.drain(jobs.source(user, tid, ref, None, None, self.stops_after(2)))
        self.assertEqual([e["type"] for e, _, _ in items], ["thread.state", "message.start", "part.delta", "message.done", "thread.state"])
        self.assertEqual(items[2][0]["text"], "答")
        self.assertTrue(all(native.startswith(job_id + ":") and turn == job_id for _, native, turn in items))
        # Carrying on from the delta's cursor writes only what came later.
        resumed = self.drain(jobs.source(user, tid, ref, None, items[2][1], self.stops_after(2)))
        self.assertEqual([e["type"] for e, _, _ in resumed], ["message.done", "thread.state"])
        # A cursor naming another thread's job is ignored, not followed.
        with app.db() as conn:
            conn.execute("INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) "
                         "VALUES('foreign',2,'conv-u','chat','completed','{}',1,1)")
        app.append_job_event("foreign", {"type": "delta", "content": "秘密"})
        leaked = self.drain(jobs.source(user, tid, ref, None, "foreign:0", self.stops_after(1)))
        self.assertNotIn("秘密", json.dumps([e for e, _, _ in leaked], ensure_ascii=False))
        # With no cursor after the job finished nothing is written (it is in the message list).
        with app.db() as conn:
            conn.execute("UPDATE jobs SET state='completed' WHERE id=?", (job_id,))
        self.assertEqual(self.drain(jobs.source(user, tid, ref, None, None, self.stops_after(1))), [])

    def test_harness_source_diffs_snapshots(self):
        self.client.get("/api/bots")
        user = self.bots.user_row(1)
        tid = f"h_{DEVICE}_s1"
        ref = self.bots.thread_ref(user, tid)
        bot = self.bots.resolve(user, tid)[3]
        hub = self.bots.driver("h")
        with patch.object(hub, "watch_hub", AsyncMock()):
            items = self.drain(hub.source(user, tid, ref, bot, None, self.stops_after(1)))
            self.assertEqual([e["type"] for e, _, _ in items], ["thread.state", "part.add"])  # State and the pending approval; history is not resent.
            self.assertEqual(items[0][0]["state"], "waiting")
            self.assertEqual(items[0][1], "2")
            resumed = self.drain(hub.source(user, tid, ref, bot, "1", self.stops_after(1)))
            self.assertEqual([e["type"] for e, _, _ in resumed], ["thread.state", "message.start", "part.add", "part.add"])

    def test_thread_events_are_read_from_the_log(self):
        bots = self.client.get("/api/bots").json()["items"]
        deepseek = self.bot_by(bots, name="DeepSeek")
        tid = self.client.post(f"/api/bots/{deepseek['id']}/threads", json={"text": "问"}).json()["thread_id"]
        user = self.bots.user_row(1)
        conversation = self.bots.thread_ref(user, tid).ident
        with app.db() as conn:
            job_id = conn.execute("SELECT id FROM jobs WHERE conversation_id=?", (conversation,)).fetchone()[0]
        app.append_job_event(job_id, {"type": "delta", "content": "答"})
        app.append_job_event(job_id, {"type": "done"})
        events = self.collect(asyncio.run(self.bots.events(user, tid, self.fake_request(6))))
        self.assertEqual([e["type"] for _, e in events], ["thread.state", "message.start", "part.delta", "message.done", "thread.state"])
        self.assertTrue(all(ident.startswith("L") for ident, _ in events))
        # The pump wrote the turn into the log once; a reconnect continues after the row it names.
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM thread_events WHERE thread_id=?", (tid,)).fetchone()[0], 5)
        resumed = self.collect(asyncio.run(self.bots.events(user, tid, self.fake_request(1, events[2][0]))))
        self.assertEqual([e["type"] for _, e in resumed], ["message.done", "thread.state"])
        # A fresh page while the job still runs gets the running turn again; an old-style cursor counts as fresh.
        fresh = self.collect(asyncio.run(self.bots.events(user, tid, self.fake_request(1, job_id + ":1"))))
        self.assertEqual(len(fresh), 5)
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM thread_events WHERE thread_id=?", (tid,)).fetchone()[0], 5)
            conn.execute("UPDATE jobs SET state='completed' WHERE id=?", (job_id,))
        # Once the job is done a fresh page starts at the end of the log.
        self.assertEqual(self.collect(asyncio.run(self.bots.events(user, tid, self.fake_request(1)))), [])
        # The registry, not the id text, says where a thread lives.
        with app.db() as conn:
            row = conn.execute("SELECT driver, native FROM bot_threads WHERE thread_id=?", (tid,)).fetchone()
        self.assertEqual((row["driver"], row["native"]), ("c", conversation))

    def test_history_scan_and_import_attribute_to_the_bot(self):
        bots = self.client.get("/api/bots").json()["items"]
        harness = self.bot_by(bots, harness="codex")
        scan = self.client.post(f"/api/bots/{harness['id']}/history/scan")
        self.assertEqual(scan.status_code, 200, scan.text)
        self.assertEqual([s["id"] for s in scan.json()["sessions"]], ["native-9"])  # Outside the workspace is not offered.
        self.assertEqual(self.client.post(f"/api/bots/{harness['id']}/history/import", json={"session_ids": ["native-x"]}).status_code, 403)
        imported = self.client.post(f"/api/bots/{harness['id']}/history/import", json={"session_ids": ["native-9"]},
                                    headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["threads"], [f"h_{DEVICE}_s9"])
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT bot_id FROM bot_threads WHERE thread_id=?", (f"h_{DEVICE}_s9",)).fetchone()[0], harness["id"])
        # Claude history goes through the host client, which must be new enough and running.
        claude = self.client.post("/api/bots", json={"runtime": "harness", "device_id": DEVICE, "harness": "claude",
                                                     "workspace_id": WORKSPACE, "auth_type": "subscription"}).json()
        self.assertEqual(self.client.post(f"/api/bots/{claude['id']}/history/scan").status_code, 409)
        deepseek = self.bot_by(bots, name="DeepSeek")
        self.assertEqual(self.client.post(f"/api/bots/{deepseek['id']}/history/scan").status_code, 422)

    def test_history_from_other_harnesses_and_older_codex_rollouts(self):
        bots = self.client.get("/api/bots").json()["items"]
        codex = self.bot_by(bots, harness="codex")
        now_s = int(time.time())
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=8, manager_seen=?, access='execute'", (now_s,))
            c.execute("INSERT OR REPLACE INTO agent_scans(device,payload,scanned_at) VALUES(?,?,?)", (DEVICE, json.dumps([
                {"agent": "codex", "found": True}, {"agent": "pi", "found": True}, {"agent": "kimi", "found": False}]), now_s))
        scan = self.client.post(f"/api/bots/{codex['id']}/history/scan", json={})
        self.assertEqual(scan.status_code, 200, scan.text)
        data = scan.json()
        self.assertEqual([h["id"] for h in data["harnesses"]], ["codex", "pi"])  # kimi was not found
        self.assertEqual([s["id"] for s in data["sessions"]], ["native-9"])  # the Hub's list shows at once
        self.assertEqual(data["state"], "pending")
        # The host reports compressed / flat rollouts; they come back marked as files.
        with self.bridge.db() as c:
            c.execute("UPDATE agent_actions SET state='completed', detail=? WHERE id=?",
                      (json.dumps([{"id": "cx-old", "title": "早期会话", "updated_at": 1}]), data["action_id"]))
        listed = self.client.get(f"/api/bots/{codex['id']}/history/{data['action_id']}").json()
        self.assertEqual([s["id"] for s in listed["sessions"]], ["file:cx-old"])
        self.assertEqual(self.client.post(f"/api/bots/{codex['id']}/history/import",
                                          json={"session_ids": ["file:a", "file:b"]}).status_code, 422)
        imported = self.client.post(f"/api/bots/{codex['id']}/history/import", json={"session_ids": ["file:cx-old"]},
                                    headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(imported.status_code, 200, imported.text)
        with self.bridge.db() as c:
            row = c.execute("SELECT agent, action, params FROM agent_actions WHERE id=?", (imported.json()["action_id"],)).fetchone()
            self.assertEqual((row["agent"], row["action"], json.loads(row["params"])["session"]), ("codex", "import-history", "cx-old"))
            c.execute("UPDATE agent_actions SET state='completed'")
        # Pi history from the same machine and folder can be read into this Bot.
        pi = self.client.post(f"/api/bots/{codex['id']}/history/scan", json={"harness": "pi"})
        self.assertEqual(pi.status_code, 200, pi.text)
        with self.bridge.db() as c:
            self.assertEqual(c.execute("SELECT agent FROM agent_actions WHERE id=?", (pi.json()["action_id"],)).fetchone()[0], "pi")
        self.assertEqual(self.client.post(f"/api/bots/{codex['id']}/history/scan", json={"harness": "copilot"}).status_code, 422)
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=7")
        self.assertNotIn("pi", [h["id"] for h in self.client.post(f"/api/bots/{codex['id']}/history/scan", json={}).json()["harnesses"]])

    def test_form_answers_and_git_changes_on_a_harness_thread(self):
        tid = f"h_{DEVICE}_s1"
        self.client.get("/api/bots")
        self.session["agentState"] = {"requests": {"q1": {"tool": "AskUserQuestion", "arguments": {"questions": [
            {"question": "改哪些？", "options": [{"label": "都改"}]}]}}}}
        detail = self.client.get(f"/api/threads/{tid}").json()
        with self.bridge.db() as c:
            c.execute("UPDATE session_index SET writable=1")
        self.assertEqual(len(detail.get("approvals", [])), 1, detail)
        approval = detail["approvals"][0]
        self.assertEqual(approval["form"]["questions"][0]["key"], "0")
        bad = self.client.post(f"/api/threads/{tid}/approvals/q1", json={"decision": "allow_once", "answers": {"0": "都改"}},
                               headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(bad.status_code, 422)
        ok = self.client.post(f"/api/threads/{tid}/approvals/q1", json={"decision": "allow_once", "answers": {"0": ["都改"]}},
                              headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(ok.status_code, 200, ok.text)
        body = next(b for m, p, b, _ in reversed(self.hub_calls) if p == "/api/sessions/s1/permissions/q1/approve")
        self.assertEqual(body["answers"], {"0": ["都改"]})

        original = self.fake_hub
        def hub(device, method, path, body=None, params=None):
            if path == "/api/sessions/s1/git-status":
                return 200, {"success": True, "stdout": "# branch.head main\n1 .M N... 100644 100644 100644 a b app.py\n? new.txt\n"}
            if path == "/api/sessions/s1/git-diff-numstat":
                return 200, {"success": True, "stdout": "" if (params or {}).get("staged") == "true" else "4\t2\tapp.py\n"}
            if path == "/api/sessions/s1/git-diff-file":
                self.hub_calls.append((method, path, body, params))
                return 200, {"success": True, "stdout": "diff --git a/app.py b/app.py\n@@ -1 +1 @@\n-old\n+new\n"}
            if path == "/api/sessions/s1/file":
                self.hub_calls.append((method, path, body, params))
                files = {"notes.md": b"# hi\n", "page.html": b"<script>alert(1)</script>", "pic.png": b"\x89PNG\r\n",
                         "logo.svg": b"<svg onload=alert(1)/>"}
                name = (params or {}).get("path")
                if name in files:
                    return 200, {"success": True, "content": base64.b64encode(files[name]).decode(), "size": len(files[name])}
                return 200, {"success": False, "error": "Access denied: resolved path is outside the working directory"}
            return original(device, method, path, body, params)
        self.bridge.hub = AsyncMock(side_effect=hub)
        changes = self.client.get(f"/api/threads/{tid}/changes")
        self.assertEqual(changes.status_code, 200, changes.text)
        data = changes.json()
        self.assertEqual(data["branch"], {"head": "main"})
        self.assertEqual([(f["path"], f["status"], f["insertions"]) for f in data["files"]], [("app.py", "modified", 4), ("new.txt", "untracked", None)])
        self.assertEqual((data["insertions"], data["deletions"]), (4, 2))
        diff = self.client.get(f"/api/threads/{tid}/changes/diff", params={"path": "app.py"}).json()
        self.assertIn("+new", diff["diff"])
        call = next(c for c in reversed(self.hub_calls) if c[1] == "/api/sessions/s1/git-diff-file")
        self.assertEqual(call[3], {"path": "app.py", "staged": "false"})
        # Files from the thread's folder: text and images inline, anything that could run as a page only as a download.
        text = self.client.get(f"/api/threads/{tid}/file", params={"path": "notes.md"})
        self.assertEqual((text.status_code, text.headers["content-type"], text.text), (200, "text/plain; charset=utf-8", "# hi\n"))
        self.assertTrue(text.headers["content-disposition"].startswith("inline"))
        self.assertEqual(text.headers["x-content-type-options"], "nosniff")
        page = self.client.get(f"/api/threads/{tid}/file", params={"path": "page.html"})   # its source, as plain text
        self.assertEqual(page.headers["content-type"], "text/plain; charset=utf-8")
        self.assertIn("sandbox", page.headers["content-security-policy"])
        svg = self.client.get(f"/api/threads/{tid}/file", params={"path": "logo.svg"})
        self.assertEqual(svg.headers["content-type"], "application/octet-stream")
        self.assertTrue(svg.headers["content-disposition"].startswith("attachment"))
        pic = self.client.get(f"/api/threads/{tid}/file", params={"path": "pic.png", "download": "true"})
        self.assertEqual(pic.headers["content-type"], "image/png")
        self.assertTrue(pic.headers["content-disposition"].startswith("attachment"))
        call = next(c for c in reversed(self.hub_calls) if c[1] == "/api/sessions/s1/file")
        self.assertEqual(call[3], {"path": "pic.png", "maxBytes": str(10 * 1024 * 1024)})
        outside = self.client.get(f"/api/threads/{tid}/file", params={"path": "../../secret.txt"})
        self.assertEqual(outside.status_code, 409)
        self.assertIn("工作目录", outside.json()["detail"])
        self.assertEqual(self.client.get("/api/threads/c_conv-a/file", params={"path": "a.txt"}).status_code, 404)
        self.assertEqual(self.client.get("/api/threads/c_conv-a/changes").status_code, 404)
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET last_seen=1")
        self.assertEqual(self.client.get(f"/api/threads/{tid}/changes").status_code, 409)

    def test_a_session_confirmed_after_the_runner_stopped_waiting_still_opens_the_thread(self):
        bots = self.client.get("/api/bots").json()["items"]
        harness = self.bot_by(bots, harness="codex")
        self.session["createdAt"] = 1  # an older session in the same folder is not the new one
        late = {"id": "s3", "active": True, "createdAt": int(time.time() * 1000), "agentState": {},
                "metadata": {"path": "E:/projects/fanxin", "machineId": "machine-one", "flavor": "codex"}}
        reported = []
        original = self.fake_hub
        def hub(device, method, path, body=None, params=None):
            if method == "POST" and path.endswith("/spawn"):
                self.hub_calls.append((method, path, body, params))
                return 200, {"type": "error", "message": "Codex startup is still unconfirmed for PID 9; the process remains tracked."}
            if method == "GET" and path == "/api/sessions":
                reported.append(1)
                return 200, {"sessions": [self.session] + ([late] if len(reported) > 1 else [])}
            if method == "GET" and path == "/api/sessions/s3":
                return 200, {"session": {**late}}
            return original(device, method, path, body, params)
        self.bridge.hub = AsyncMock(side_effect=hub)
        with patch.object(bots_module.asyncio, "sleep", AsyncMock()):
            spawned = self.client.post(f"/api/bots/{harness['id']}/threads", json={}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(spawned.status_code, 200, spawned.text)
        self.assertEqual(spawned.json()["thread_id"], f"h_{DEVICE}_s3")
        # Nothing reports in: the person is told, rather than left with a bare 409.
        reported.clear()
        late["id"] = "s4"
        ticks = iter(range(0, 10_000, 30))
        with patch.object(bots_module.asyncio, "sleep", AsyncMock()), patch.object(bots_module.time, "monotonic", lambda: next(ticks)),                 patch.object(bots_module.Bots, "device_sessions", AsyncMock(return_value=[self.session])):
            slow = self.client.post(f"/api/bots/{harness['id']}/threads", json={}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(slow.status_code, 504, slow.text)

    def test_a_session_still_starting_when_the_hub_stops_waiting_opens_the_thread(self):
        bots = self.client.get("/api/bots").json()["items"]
        harness = self.bot_by(bots, harness="codex")
        late = {"id": "s5", "active": True, "createdAt": int(time.time() * 1000), "agentState": {},
                "metadata": {"path": "E:/projects/fanxin", "machineId": "machine-one", "flavor": "codex"}}
        answer = {"message": "operation has timed out"}
        original = self.fake_hub
        def hub(device, method, path, body=None, params=None):
            if method == "POST" and path.endswith("/spawn"):
                return 200, {"type": "error", **answer}
            if method == "GET" and path == "/api/sessions":
                return 200, {"sessions": [self.session, late]}
            if method == "GET" and path == "/api/sessions/s5":
                return 200, {"session": {**late}}
            return original(device, method, path, body, params)
        self.bridge.hub = AsyncMock(side_effect=hub)
        with patch.object(bots_module.asyncio, "sleep", AsyncMock()):
            spawned = self.client.post(f"/api/bots/{harness['id']}/threads", json={}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(spawned.json().get("thread_id"), f"h_{DEVICE}_s5", spawned.text)
        # The Runner's own startup failure is final, and said in plain words.
        answer["message"] = "Session webhook timeout for PID 9 after 15000ms (exit code 1)"
        with patch.object(bots_module.asyncio, "sleep", AsyncMock()):
            failed = self.client.post(f"/api/bots/{harness['id']}/threads", json={}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(failed.status_code, 409)
        self.assertIn("没能启动会话", failed.json()["detail"])

    def test_a_failed_start_leaves_no_empty_conversation_behind(self):
        bots = self.client.get("/api/bots").json()["items"]
        harness = self.bot_by(bots, harness="codex")
        stub = {"id": "s9", "active": False, "createdAt": int(time.time() * 1000), "agentState": {},
                "metadata": {"path": "E:/projects/fanxin", "machineId": "machine-one", "flavor": "codex"}}
        answer = {"message": "Session webhook timeout for PID 9 after 15000ms (exit code 1)"}
        original = self.fake_hub
        def hub(device, method, path, body=None, params=None):
            if method == "POST" and path.endswith("/spawn"):
                return 200, {"type": "error", **answer}
            if method == "GET" and path == "/api/sessions":
                return 200, {"sessions": [self.session, stub]}
            return original(device, method, path, body, params)
        self.bridge.hub = AsyncMock(side_effect=hub)
        tid = f"h_{DEVICE}_s9"
        def threads():
            self.bots.sessions_cache.clear()
            return [t["id"] for t in self.client.get(f"/api/bots/{harness['id']}/threads").json()["items"]]
        # The failed start's record is hidden, and nothing is filed under the Bot for it.
        with patch.object(bots_module.asyncio, "sleep", AsyncMock()):
            failed = self.client.post(f"/api/bots/{harness['id']}/threads", json={}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(failed.status_code, 409)
        self.assertNotIn(tid, threads())
        with self.bridge.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM deleted_sessions WHERE session='s9'").fetchone()[0], 1)
        self.assertEqual(self.client.get(f"/api/threads/{tid}").status_code, 404)

    def test_bot_names_are_unique(self):
        base = {"runtime": "harness", "device_id": DEVICE, "harness": "codex", "workspace_id": WORKSPACE, "auth_type": "subscription"}
        first = self.client.post("/api/bots", json={**base, "name": "翻译助手"}).json()
        for same in ("翻译助手", " 翻译助手 "):
            clash = self.client.post("/api/bots", json={**base, "name": same})
            self.assertEqual(clash.status_code, 409, same)
            self.assertIn("翻译助手", clash.json()["detail"])
        self.assertEqual(self.client.get("/api/bots/name-check", params={"name": "翻译助手"}).json()["ok"], False)
        self.assertEqual(self.client.get("/api/bots/name-check", params={"name": "翻译助手", "bot_id": first["id"]}).json(), {"ok": True})
        self.assertEqual(self.client.get("/api/bots/name-check", params={"name": "新名字"}).json(), {"ok": True})
        other = self.client.post("/api/bots", json={**base, "name": "Writer"}).json()
        self.assertEqual(self.client.patch(f"/api/bots/{other['id']}", json={"name": "翻译助手"}).status_code, 409)
        self.assertEqual(self.client.patch(f"/api/bots/{other['id']}", json={"name": "writer"}).status_code, 200, "its own name, recased")
        self.assertEqual(self.client.post("/api/bots", json={**base, "name": "WRITER"}).status_code, 409, "ignoring case")
        # Without a name the default name is numbered past the Bots that have it.
        names = {self.client.post("/api/bots", json=base).json()["name"] for _ in range(2)}
        self.assertEqual(len(names), 2)

    def test_claude_code_gets_the_anthropic_address_of_an_api(self):
        address = self.bots.anthropic_address
        row = lambda base, own="": {"base_url": base, "anthropic_base_url": own}
        class Row(dict):
            def keys(self): return list(super().keys())
        self.assertEqual(address(Row(row("https://api.deepseek.com"))), "https://api.deepseek.com/anthropic", "a known provider")
        self.assertEqual(address(Row(row("https://api.deepseek.com/v1"))), "https://api.deepseek.com/anthropic")
        self.assertEqual(address(Row(row("https://api.deepseek.com", "https://x.test/claude/"))), "https://x.test/claude", "the one set on the API wins")
        self.assertEqual(address(Row(row("https://api.example.test/v1"))), "https://api.example.test", "others: the base address")
        # It is a field of the API, saved and returned, and must be an http(s) address.
        with patch.object(app.providers, "admin_or_403", lambda request: True):
            from fastapi import FastAPI as _F
            api = _F()
            api.include_router(app.providers.router)
            @api.middleware("http")
            async def who(request, call_next):
                request.state.user = {"id": 1, "role": "admin"}
                return await call_next(request)
            client = TestClient(api)
            made = client.post("/api/providers", json={"name": "P3", "base_url": "https://p3.test/v1", "api_key": "k",
                                                       "anthropic_base_url": "https://p3.test/anthropic/"})
            self.assertEqual(made.json()["anthropic_base_url"], "https://p3.test/anthropic")
            self.assertEqual(client.patch(f"/api/providers/{made.json()['id']}", json={"anthropic_base_url": "ftp://x"}).status_code, 400)
            self.assertEqual(client.patch(f"/api/providers/{made.json()['id']}", json={"anthropic_base_url": ""}).json()["anthropic_base_url"], "")
            self.assertEqual(client.patch(f"/api/providers/{made.json()['id']}", json={"name": "P3b"}).json()["anthropic_base_url"], "", "untouched when not sent")
            self.assertEqual(client.post("/api/providers", json={"name": "P4", "base_url": "https://p4.test", "anthropic_base_url": "x"}).status_code, 400)

    def test_an_api_bot_offers_and_runs_that_apis_models(self):
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=8")
        payload = {"runtime": "harness", "device_id": DEVICE, "harness": "claude", "workspace_id": WORKSPACE,
                   "auth_type": "api", "auth_provider_id": "custom:p1", "name": "家里的 cc"}
        bot = self.client.post("/api/bots", json=payload).json()
        options = self.client.get(f"/api/bots/{bot['id']}/options").json()
        self.assertEqual([m["id"] for m in options["models"]], ["m1"], "not the machine's own sign-in catalog")
        self.assertEqual(options["current"]["model"], "m1")
        # A model the API does not have (left over from the composer) is not sent; the API's first model is.
        self.hub_calls.clear()
        started = self.client.post(f"/api/bots/{bot['id']}/threads", json={"model": "antigravity:gemini"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(started.status_code, 200, started.text)
        spawn = next(b for m, p, b, _ in self.hub_calls if p.endswith("/spawn"))
        self.assertEqual((spawn["model"], spawn["env"]["ANTHROPIC_MODEL"]), ("m1", "m1"))

    def test_listing_bots_files_a_session_being_started_under_its_bot(self):
        bots = self.client.get("/api/bots").json()["items"]
        harness = self.bot_by(bots, harness="codex")
        before = {b["id"] for b in bots}
        new = {**self.session, "id": "s7", "createdAt": int(time.time() * 1000)}
        original = self.fake_hub
        self.bridge.hub = AsyncMock(side_effect=lambda d, m, p, body=None, params=None:
                                    (200, {"sessions": [self.session, new]}) if (m, p) == ("GET", "/api/sessions") else original(d, m, p, body, params))
        workspace = harness["workspace_id"]
        self.bots.pending_spawns[(DEVICE, "codex", workspace)] = harness["id"]
        self.bots.sessions_cache.clear()
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET last_seen=? WHERE id=?", (int(time.time()), DEVICE))
        try:
            listed = self.client.get("/api/bots").json()["items"]
        finally:
            self.bots.pending_spawns.clear()
        self.assertEqual({b["id"] for b in listed}, before, "no automatic Bot appears for it")
        threads = self.client.get(f"/api/bots/{harness['id']}/threads").json()["items"]
        self.assertIn(f"h_{DEVICE}_s7", [t["id"] for t in threads])

    def test_global_events_report_bot_states(self):
        user = self.bots.user_row(1)
        with patch.object(bots_module.asyncio, "sleep", AsyncMock()):
            events = self.collect(asyncio.run(self.bots.global_events(user, self.fake_request(1))))
        states = {e["bot_id"]: e for _, e in events if e["type"] == "bot.state"}
        harness = next(b for b in self.client.get("/api/bots").json()["items"] if b.get("harness") == "codex")
        self.assertEqual(states[harness["id"]]["state"], "waiting")
        self.assertEqual(states[harness["id"]]["pending_approvals"], 1)

    def test_model_options_and_harness_upload(self):
        bots = self.client.get("/api/bots").json()["items"]
        deepseek = self.bot_by(bots, name="DeepSeek")
        options = self.client.get(f"/api/bots/{deepseek['id']}/options").json()
        self.assertEqual([m["id"] for m in options["models"]], ["custom:p1:m1"])
        self.assertEqual(options["current"]["model"], "custom:p1:m1")
        self.assertEqual(options["permissions"], [])
        self.assertEqual(self.client.get("/api/threads/c_conv-a/options").json()["current"]["model"], "custom:p1:m1")
        tid = f"h_{DEVICE}_s1"
        self.session["model"] = "gpt-5"
        self.session["permissionMode"] = "default"
        options = self.client.get(f"/api/threads/{tid}/options").json()
        self.assertEqual(options["models"], [{"id": "gpt-5", "label": "GPT-5", "efforts": ["low", "high"]}])
        self.assertEqual(options["current"], {"model": "gpt-5", "effort": "", "permission": "default"})
        self.assertIn("read-only", options["permissions"])
        # API Bot conversations take files on the same route (kept on the server, see test_api_bot_files_go_through_the_same_thread_upload).
        self.assertEqual(self.client.post("/api/threads/c_conv-a/upload", json={"filename": "a.txt", "content": "aGk=", "mimeType": "text/plain"}).json()["attachment"]["kind"], "file")
        with self.bridge.db() as c:
            c.execute("UPDATE session_index SET writable=1")
        uploaded = self.client.post(f"/api/threads/{tid}/upload", json={"filename": "notes.txt", "content": "aGVsbG8=", "mimeType": "text/plain"},
                                    headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        attachment = uploaded.json()["attachment"]
        self.assertEqual((attachment["path"], attachment["size"]), ("E:/projects/fanxin/.fanxin-uploads/notes.txt", 5))
        sent = self.client.post(f"/api/threads/{tid}/messages", json={"text": "看看", "attachments": [attachment]},
                                headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(sent.status_code, 200, sent.text)
        body = next(b for m, p, b, _ in reversed(self.hub_calls) if p == "/api/sessions/s1/messages")
        self.assertEqual(body["attachments"], [attachment])

    def test_gateway_queues_for_threads_whose_backend_cannot(self):
        bots = self.client.get("/api/bots").json()["items"]
        deepseek = self.bot_by(bots, name="DeepSeek")
        tid = self.client.post(f"/api/bots/{deepseek['id']}/threads", json={"text": "第一条"}).json()["thread_id"]
        user = self.bots.user_row(1)
        conversation = self.bots.thread_ref(user, tid).ident
        with patch.object(self.bots.queue, "dispatch", lambda *a: None):
            rid = str(uuid.uuid4())
            queued = self.client.post(f"/api/threads/{tid}/messages", json={"text": "第二条", "mode": "queue"}, headers={"X-Request-ID": rid})
            self.assertEqual(queued.status_code, 200, queued.text)
            self.assertEqual((queued.json()["queued"], queued.json()["local_id"], queued.json()["steered"]), (True, rid, None))
            later = self.client.post(f"/api/threads/{tid}/messages", json={"text": "第三条"}, headers={"X-Request-ID": str(uuid.uuid4())})
            self.assertTrue(later.json()["queued"])   # still running: plain sends queue too
            detail = self.client.get(f"/api/threads/{tid}").json()
            waiting = [m for m in detail["messages"] if m.get("queued")]
            self.assertEqual([m["parts"][0]["text"] for m in waiting], ["第二条", "第三条"])
            self.assertTrue(detail["thread"]["capabilities"]["queue"])
            # Steering a queued message moves it first and stops the running job.
            steered = self.client.post(f"/api/threads/{tid}/queued/{later.json()['local_id']}/steer")
            self.assertEqual(steered.json()["status"], "interrupted")
            with app.db() as conn:
                self.assertEqual(conn.execute("SELECT state FROM jobs WHERE conversation_id=?", (conversation,)).fetchone()[0], "cancelled")
            self.assertEqual(self.client.delete(f"/api/threads/{tid}/queued/{rid}").json()["status"], "cancelled")
            self.assertEqual(self.client.delete(f"/api/threads/{tid}/queued/{rid}").status_code, 404)
        # Once the thread is idle the dispatcher sends what is left, in order.
        asyncio.run(self.bots.queue._dispatch(user, tid))
        with app.db() as conn:
            texts = [r[0] for r in conn.execute("SELECT content FROM messages WHERE conversation_id=? AND role='user' ORDER BY id", (conversation,))]
        self.assertEqual(texts, ["第一条", "第三条"])
        self.assertEqual(self.bots.queue.items(tid), [])

    def test_send_while_running_queues_or_steers(self):
        tid = f"h_{DEVICE}_s1"
        self.client.get("/api/bots")
        self.client.get(f"/api/threads/{tid}/options")
        with self.bridge.db() as c:
            c.execute("UPDATE session_index SET writable=1")
        self.steer_reply = {"status": "invoked", "message": {"id": "m9"}}
        rid = str(uuid.uuid4())
        queued = self.client.post(f"/api/threads/{tid}/messages", json={"text": "等这轮完了再看", "mode": "queue"}, headers={"X-Request-ID": rid})
        self.assertEqual(queued.status_code, 200, queued.text)
        self.assertEqual(queued.json()["local_id"], rid)
        self.assertIsNone(queued.json()["steered"])
        self.assertFalse(any(p.endswith("/steer") for _, p, _, _ in self.hub_calls))
        steered = self.client.post(f"/api/threads/{tid}/messages", json={"text": "先看这个", "mode": "steer"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(steered.json()["steered"], "steered")
        self.assertFalse(any(p.endswith("/abort") for _, p, _, _ in self.hub_calls))
        # An agent that cannot take a message mid-turn: the turn is stopped so the message runs next.
        self.steer_reply = {"status": "failed", "error": "not supported"}
        fallback = self.client.post(f"/api/threads/{tid}/messages", json={"text": "停一下", "mode": "steer"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(fallback.status_code, 200, fallback.text)
        self.assertEqual(fallback.json()["steered"], "interrupted")
        self.assertTrue(any(p == "/api/sessions/s1/abort" for _, p, _, _ in self.hub_calls))
        self.assertEqual(self.client.post(f"/api/threads/{tid}/messages", json={"text": "x", "mode": "later"}).status_code, 422)
        cancelled = self.client.delete(f"/api/threads/{tid}/queued/{rid}")
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertEqual(cancelled.json()["status"], "cancelled")
        self.assertEqual(self.client.delete("/api/threads/c_conv-a/queued/abc").status_code, 404)

    def test_api_credentials_need_a_host_that_supports_them(self):
        payload = {"runtime": "harness", "device_id": DEVICE, "harness": "codex", "workspace_id": WORKSPACE,
                   "auth_type": "api", "auth_provider_id": "custom:p1"}
        created = self.client.post("/api/bots", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        bot = created.json()
        self.assertFalse(bot["available"])
        self.assertEqual(self.client.post(f"/api/bots/{bot['id']}/threads", json={}).status_code, 403)
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=8")
        self.hub_calls.clear()
        self.assertEqual(self.client.post(f"/api/bots/{bot['id']}/threads", json={}, headers={"X-Request-ID": str(uuid.uuid4())}).status_code, 200)
        spawn = next(b for m, p, b, _ in self.hub_calls if p.endswith("/spawn"))
        self.assertEqual(spawn["env"], {"OPENAI_API_KEY": "sk-secret-p1", "OPENAI_BASE_URL": "https://api.example.test/v1"})
        # The Hub never stores the key, so resuming the session sends it again.
        self.session["active"] = False
        self.hub_calls.clear()
        sent = self.client.post(f"/api/threads/h_{DEVICE}_s2/messages", json={"text": "继续"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(sent.status_code, 200, sent.text)
        resume = next(b for m, p, b, _ in self.hub_calls if p == "/api/sessions/s2/resume")
        self.assertEqual(resume["env"]["OPENAI_API_KEY"], "sk-secret-p1")
        with self.bridge.db() as c:
            stored = json.dumps([dict(r) for r in c.execute("SELECT * FROM operations")])
        self.assertNotIn("sk-secret", stored)
        # A Hub without the patch refuses keys rather than silently using the host login.
        self.bridge.hub_build = "0.35.0+fanxin.1"
        self.assertFalse(self.client.get(f"/api/bots/{bot['id']}").json()["available"])
        self.assertEqual(self.client.post(f"/api/bots/{bot['id']}/threads", json={}, headers={"X-Request-ID": str(uuid.uuid4())}).status_code, 403)
        self.bridge.hub_build = None

    def test_claude_api_base_url_drops_v1(self):
        payload = {"runtime": "harness", "device_id": DEVICE, "harness": "claude", "workspace_id": WORKSPACE,
                   "auth_type": "api", "auth_provider_id": "custom:p1", "model": "m1"}
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=8")
        bot = self.client.post("/api/bots", json=payload).json()
        self.assertEqual(self.client.post(f"/api/bots/{bot['id']}/threads", json={}, headers={"X-Request-ID": str(uuid.uuid4())}).status_code, 200)
        spawn = next(b for m, p, b, _ in self.hub_calls if p.endswith("/spawn"))
        self.assertEqual(spawn["env"], {"ANTHROPIC_API_KEY": "sk-secret-p1", "ANTHROPIC_BASE_URL": "https://api.example.test", "ANTHROPIC_MODEL": "m1"})

    def test_a_bot_works_in_its_own_folder_inside_the_machine_fanxin_folder(self):
        fanxin = "ws-fanxin"
        with self.bridge.db() as c:
            c.execute("INSERT INTO workspaces(id,device,name,path,path_key,state,created_at,kind) VALUES(?,?,?,?,?,'active',2,'fanxin')",
                      (fanxin, DEVICE, "Fanxin", r"C:\Users\me\Fanxin", "c:/users/me/fanxin"))
        machine = next(m for m in self.client.get("/api/bots/options").json()["machines"] if m["id"] == DEVICE)
        self.assertEqual([w["kind"] for w in machine["workspaces"]], ["fanxin", "project"], "the Fanxin folder is offered first")
        base = {"runtime": "harness", "device_id": DEVICE, "harness": "codex", "workspace_id": fanxin, "auth_type": "subscription"}
        # In the Fanxin folder a Bot needs a folder of its own; in a project directory a folder inside is optional.
        self.assertEqual(self.client.post("/api/bots", json=base).status_code, 422)
        for bad in ("..", "x:y", "a/../b", "a/b."):
            self.assertEqual(self.client.post("/api/bots", json={**base, "workspace_subdir": bad}).status_code, 422, bad)
        self.assertEqual(self.client.post("/api/bots", json={**base, "workspace_id": None, "workspace_subdir": "x"}).status_code, 422)
        inner = self.client.post("/api/bots", json={**base, "name": "里面", "workspace_id": WORKSPACE, "workspace_subdir": r"docs\notes"}).json()
        self.assertEqual((inner["workspace"]["subdir"], inner["workspace"]["path"]), ("docs/notes", r"E:/projects/fanxin\docs\notes"))
        bot = self.client.post("/api/bots", json={**base, "name": "调研助手", "workspace_subdir": "调研助手"}).json()
        self.assertEqual(bot["workspace"], {"id": fanxin, "name": "Fanxin", "kind": "fanxin", "subdir": "调研助手",
                                            "path": r"C:\Users\me\Fanxin\调研助手"})
        clash = self.client.post("/api/bots", json={**base, "workspace_subdir": "调研助手"})
        self.assertEqual(clash.status_code, 409)
        self.assertIn("调研助手", clash.json()["detail"])
        self.assertIn("调研助手", next(m for m in self.client.get("/api/bots/options").json()["machines"] if m["id"] == DEVICE)["taken"])
        # Its sessions start in that folder (the machine creates it).
        self.hub_calls.clear()
        started = self.client.post(f"/api/bots/{bot['id']}/threads", json={"text": "开始"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(started.status_code, 200, started.text)
        spawn = next(b for m, p, b, _ in self.hub_calls if p.endswith("/spawn"))
        self.assertEqual(spawn["directory"], r"C:\Users\me\Fanxin\调研助手")
        # Moving it to a project drops the folder name; the card can move it back.
        moved = self.client.patch(f"/api/bots/{bot['id']}", json={"workspace_id": WORKSPACE, "workspace_subdir": None}).json()
        self.assertEqual((moved["workspace"]["path"], moved["workspace"]["subdir"]), ("E:/projects/fanxin", None))
        back = self.client.patch(f"/api/bots/{bot['id']}", json={"workspace_id": fanxin, "workspace_subdir": "调研助手"})
        self.assertEqual(back.json()["workspace"]["subdir"], "调研助手")

    def test_a_machine_can_limit_which_apis_its_harness_starts_with(self):
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=8")
        apis = f"/api/admin/machines/{DEVICE}/apis/codex"
        payload = {"runtime": "harness", "device_id": DEVICE, "harness": "codex", "workspace_id": WORKSPACE,
                   "auth_type": "api", "auth_provider_id": "custom:p1"}
        machine = lambda: next(m for m in self.client.get("/api/bots/options").json()["machines"] if m["id"] == DEVICE)
        self.assertIsNone(next(h for h in machine()["harnesses"] if h["id"] == "codex")["apis"], "no limit: every API")
        bot = self.client.post("/api/bots", json=payload).json()
        # Only APIs that exist; a limit that leaves a Bot without its API is refused, naming the Bot.
        self.assertEqual(self.client.put(apis, json={"apis": ["custom:nope"]}).status_code, 422)
        self.assertEqual(self.client.put(f"/api/admin/machines/{DEVICE}/apis/agy", json={"apis": []}).status_code, 422)
        refused = self.client.put(apis, json={"apis": ["custom:p2"]})
        self.assertEqual(refused.status_code, 409)
        self.assertIn(bot["name"], refused.json()["detail"])
        self.assertEqual(self.client.put(apis, json={"apis": ["custom:p1"]}).json()["apis"], ["custom:p1"])
        self.assertEqual(next(h for h in machine()["harnesses"] if h["id"] == "codex")["apis"], ["custom:p1"])
        self.assertEqual(self.client.post("/api/bots", json={**payload, "auth_provider_id": "custom:p2"}).status_code, 422)
        self.assertEqual(self.client.post("/api/bots", json=payload).status_code, 200)
        usage = self.client.get("/api/admin/resource-usage").json()
        self.assertEqual(usage["machine_apis"][DEVICE]["codex"], ["custom:p1"])
        self.assertEqual((usage["machines"][DEVICE]["codex"]["api"], usage["machines"][DEVICE]["codex"]["subscription"]), (2, 0))
        self.assertEqual(self.client.put(apis, json={"apis": None}).json()["apis"], None)
        self.client.cookies.set("who", "user")
        self.assertEqual(self.client.put(apis, json={"apis": None}).status_code, 403)
        self.client.cookies.set("who", "admin")

    def test_antigravity_bot_runs_on_a_machine(self):
        options = self.client.get("/api/bots/options").json()
        machine = next(m for m in options["machines"] if m["id"] == DEVICE)
        agy = next(h for h in machine["harnesses"] if h["id"] == "agy")
        self.assertEqual((agy["name"], agy["api"], agy["no_tools"]), ("Antigravity", False, True))
        self.assertIn("always-proceed", agy["permissions"])
        bot = self.client.post("/api/bots", json={"runtime": "harness", "device_id": DEVICE, "harness": "agy",
                                                  "workspace_id": WORKSPACE, "auth_type": "subscription"})
        self.assertEqual(bot.status_code, 200, bot.text)
        bot = bot.json()
        self.assertEqual(bot["capabilities"]["approval_scopes"], ["once", "thread"])
        self.assertEqual(self.client.post("/api/bots", json={"runtime": "harness", "device_id": DEVICE, "harness": "agy", "workspace_id": WORKSPACE,
                                                             "auth_type": "api", "auth_provider_id": "custom:p1"}).status_code, 422)
        self.hub_calls.clear()
        created = self.client.post(f"/api/bots/{bot['id']}/threads", json={}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertEqual(created.status_code, 200, created.text)
        spawn = next(b for m, p, b, _ in self.hub_calls if p.endswith("/spawn"))
        self.assertEqual((spawn["agent"], spawn["permissionMode"]), ("agy", "request-review"))
        self.assertNotIn("env", spawn)

    def test_bridge_rejects_unknown_spawn_env(self):
        user = {"id": 1, "role": "admin"}
        device = self.bridge.device(DEVICE)
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=8")
        device = self.bridge.device(DEVICE)
        body = {"directory": "E:/projects/fanxin", "agent": "codex", "env": {"PATH": "x"}}
        with self.assertRaises(Exception) as caught:
            asyncio.run(self.bridge.call(user, device, "POST", "machines/machine-one/spawn", {}, body, str(uuid.uuid4())))
        self.assertEqual(caught.exception.status_code, 422)

    def test_delete_archives_bots_with_threads(self):
        bots = self.client.get("/api/bots").json()["items"]
        deepseek = self.bot_by(bots, name="DeepSeek")
        self.assertEqual(self.client.delete(f"/api/bots/{deepseek['id']}").json(), {"deleted": False, "archived": True, "threads": 1})
        self.assertNotIn(deepseek["id"], [b["id"] for b in self.client.get("/api/bots").json()["items"]])
        empty = self.client.post("/api/bots", json={"runtime": "direct", "provider_id": "custom:p2", "model": "m1", "name": "空"}).json()
        self.assertEqual(self.client.delete(f"/api/bots/{empty['id']}").json()["deleted"], True)

    def test_admin_resource_usage_logins_and_balance_method(self):
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET manager_protocol=8")
        self.client.post("/api/bots", json={"runtime": "harness", "device_id": DEVICE, "harness": "codex", "workspace_id": WORKSPACE,
                                            "auth_type": "api", "auth_provider_id": "custom:p1"})
        self.client.get("/api/bots")  # migrates the old Chat conversations into Bots
        usage = self.client.get("/api/admin/resource-usage").json()
        self.assertGreaterEqual(usage["providers"]["custom:p1"]["bots"], 2)  # the migrated chat Bot and the Harness Bot
        self.assertEqual(usage["machines"][DEVICE]["codex"]["bots"], 2)  # the migrated session Bot and the new one
        self.assertEqual(len(usage["machines"][DEVICE]["codex"]["list"]), 2)  # with their names, for the machine page
        self.client.cookies.set("who", "user")
        self.assertEqual(self.client.get("/api/admin/resource-usage").status_code, 403)
        self.client.cookies.set("who", "admin")

        with self.bridge.db() as c:
            c.execute("UPDATE devices SET last_seen=1")
        offline = self.client.get(f"/api/subscriptions?machine={DEVICE}").json()
        self.assertEqual((offline["items"], offline["machines"][DEVICE]["online"]), ([], False))
        with self.bridge.db() as c:
            c.execute("UPDATE devices SET last_seen=?", (int(time.time()),))
        original = self.fake_hub
        def hub(device, method, path, body=None, params=None):
            if path == "/api/machines/machine-one/agent-quotas":
                return 200, {"fetchedAt": 5, "accounts": [
                    {"agent": "claude", "available": True, "status": "ok", "accountLabel": "a@example.test", "planLabel": "Max", "buckets": [
                        {"id": "5h", "label": "5 小时", "usedPercent": 40, "remainingPercent": 60, "resetsAt": 9}], "updatedAt": 5},
                    {"agent": "codex", "available": True, "status": "unauthenticated", "buckets": [], "updatedAt": 5}]}
            return original(device, method, path, body, params)
        self.bridge.hub = AsyncMock(side_effect=hub)
        data = self.client.get(f"/api/subscriptions?machine={DEVICE}").json()
        self.assertEqual([(i["harness"], i["login"], i["plan"], i["machine"]["id"]) for i in data["items"]],
                         [("claude", "signed_in", "Max", DEVICE), ("codex", "signed_out", None, DEVICE)])
        self.assertEqual(data["items"][0]["windows"][0]["used_percent"], 40)
        self.assertEqual(data["items"][0]["account"], "a@example.test")  # administrators only
        self.assertEqual(len(data["items"][1]["bots"]), 2)  # the Codex Bots on this machine
        # The reading is kept: a second request does not ask the computer again; ?refresh=1 does.
        asked = lambda: sum(1 for call in self.bridge.hub.await_args_list if call.args[2].endswith("/agent-quotas"))
        before = asked()
        self.client.get(f"/api/subscriptions?machine={DEVICE}")
        self.assertEqual(asked(), before)
        with patch.object(quota_module, "CLIENT_WAIT", 0):
            self.client.get(f"/api/subscriptions?machine={DEVICE}&refresh=1")
        self.assertEqual(asked(), before + 1)
        self.assertIn(DEVICE, self.bridge.subscriptions_wanted)  # the client is asked to read its own subscriptions now
        # Claude Code comes from the client's own usage report when there is a recent one (plan and limits).
        usage = {"five_hour": {"utilization": 12, "resets_at": 1795429800}, "seven_day": {"utilization": 98, "resets_at": 1795525200},
                 "seven_day_opus": None, "seven_day_sonnet": None, "subscription_type": "pro"}
        with self.bridge.db() as c:
            c.execute("INSERT INTO subscription_readings VALUES(?,?,?,?)", (DEVICE, "claude", json.dumps({"reading": usage}), int(time.time())))
        claude = next(i for i in self.client.get(f"/api/subscriptions?machine={DEVICE}").json()["items"] if i["harness"] == "claude")
        self.assertEqual((claude["login"], claude["plan"], [(w["label"], w["used_percent"]) for w in claude["windows"]]),
                         ("signed_in", "Pro", [("5 小时", 12), ("每周", 98)]))
        with self.bridge.db() as c:
            c.execute("UPDATE subscription_readings SET read_at=1")  # too old: back to what HAPI says
        claude = next(i for i in self.client.get(f"/api/subscriptions?machine={DEVICE}").json()["items"] if i["harness"] == "claude")
        self.assertEqual(claude["plan"], "Max")
        with self.bridge.db() as c:  # Claude Code itself says the login has no subscription
            c.execute("UPDATE subscription_readings SET payload=?, read_at=?", (json.dumps({"error": "This Claude login has no plan usage limits"}), int(time.time())))
        claude = next(i for i in self.client.get(f"/api/subscriptions?machine={DEVICE}").json()["items"] if i["harness"] == "claude")
        self.assertEqual((claude["login"], claude["note"]), ("signed_out", "这台电脑上的 Claude Code 没有登录订阅"))
        self.client.cookies.set("who", "user")
        self.assertEqual(self.client.get(f"/api/subscriptions?machine={DEVICE}").json()["items"], [])  # no grant for this machine
        self.client.cookies.set("who", "admin")

        with patch.object(app.providers, "admin_or_403", lambda request: True):
            from fastapi import FastAPI as _F
            api = _F()
            api.include_router(app.providers.router)
            @api.middleware("http")
            async def who(request, call_next):
                request.state.user = {"id": 1, "role": "admin"}
                return await call_next(request)
            client = TestClient(api)
            bad = client.patch("/api/providers/p1", json={"balance_method": "custom", "balance_config": {"url": "ftp://x", "path": "a"}})
            self.assertEqual(bad.status_code, 400)
            ok = client.patch("/api/providers/p1", json={"balance_method": "custom", "balance_config": {"url": "/account/info", "path": "data.left", "currency": "CNY"}})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual((ok.json()["balance_method"], ok.json()["balance_config"]["path"]), ("custom", "data.left"))
            self.assertEqual(client.patch("/api/providers/p1", json={"name": "DeepSeek 2"}).json()["balance_method"], "custom")

    def test_subscriptions_and_balances_visibility_and_cache(self):
        probe = AsyncMock(return_value={"status": "ok", "method": "deepseek", "balance": 12.5, "currency": "CNY"})
        with patch.object(quota_module, "probe_balance", probe),                 patch.object(app, "fetch_subscription_status", AsyncMock(return_value={"connection_status": "connected", "checked_at": 1})),                 patch.object(app.antigravity_chat, "quota_status", AsyncMock(return_value={"connection_status": "disconnected", "detail": "没有登录"})):
            data = self.client.get("/api/balances").json()
            self.assertEqual({a["id"] for a in data["apis"]}, {"custom:p1", "custom:p2"})
            self.client.get("/api/balances")
            self.assertEqual(probe.await_count, 2)  # Cached for the second request.
            subs = self.client.get("/api/subscriptions?machine=server").json()["items"]
            self.assertEqual([(i["name"], i["login"], i["machine"]["id"]) for i in subs],
                             [("ChatGPT", "signed_in", "server"), ("Antigravity", "unknown", "server")])
            self.assertEqual(subs[1]["note"], "没有登录")
            self.client.cookies.set("who", "user")
            data = self.client.get("/api/balances").json()
            self.assertEqual([a["id"] for a in data["apis"]], ["custom:p1"])
            self.assertEqual(self.client.get("/api/subscriptions").json()["items"], [])
            self.assertNotIn("sk-secret", json.dumps(data))


class BotsPageTests(unittest.TestCase):
    def test_page_requires_login(self):
        with TestClient(app.app) as client:
            response = client.get("/bots", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/login"))
        self.assertTrue(app.BOTS_FILE.name == "bots.html")


class BalanceProbeTests(unittest.TestCase):
    def test_unsupported_without_key_or_origin(self):
        self.assertEqual(asyncio.run(quota_module.probe_balance({"base_url": "", "api_key": "k"}))["status"], "unsupported")
        self.assertEqual(asyncio.run(quota_module.probe_balance({"base_url": "https://x.test", "api_key": ""}))["status"], "unsupported")

    def test_deepseek_and_openai_billing(self):
        import httpx

        def handler(request):
            if request.url.path == "/user/balance":
                return httpx.Response(200, json={"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "8.50"}]})
            if request.url.path == "/v1/dashboard/billing/subscription":
                return httpx.Response(200, json={"hard_limit_usd": 20})
            if request.url.path == "/v1/dashboard/billing/usage":
                return httpx.Response(200, json={"total_usage": 550})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)

        async def run(origin):
            async with httpx.AsyncClient(transport=transport) as client:
                return (await quota_module.probe_deepseek(client, origin, "k"),
                        await quota_module.probe_openai_billing(client, origin, "k"))

        deepseek, billing = asyncio.run(run("https://api.deepseek.com"))
        self.assertEqual((deepseek["balance"], deepseek["currency"]), (8.5, "CNY"))
        self.assertEqual((billing["balance"], billing["currency"]), (14.5, "USD"))


    def test_sub2api_crs_and_custom(self):
        import httpx

        def handler(request):
            if request.url.path == "/v1/usage":
                return httpx.Response(200, json={"mode": "unrestricted", "isValid": True, "planName": "钱包余额", "remaining": 3.25, "unit": "USD"})
            if request.url.path == "/apiStats/api/user-stats":
                assert json.loads(request.content) == {"apiKey": "k"}
                return httpx.Response(200, json={"success": True, "data": {"limits": {"totalCostLimit": 50, "currentTotalCost": 12.5}}})
            if request.url.path == "/account/info":
                return httpx.Response(200, json={"data": {"wallet": {"left": "7.5"}}})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)

        async def run():
            async with httpx.AsyncClient(transport=transport) as client:
                origin = "https://relay.test"
                return (await quota_module.probe_sub2api(client, origin, "k"),
                        await quota_module.probe_crs(client, origin, "k"),
                        await quota_module.custom_probe({"url": "/account/info", "path": "data.wallet.left", "currency": "CNY"})(client, origin, "k"),
                        await quota_module.custom_probe({"url": "https://elsewhere.test/x", "path": "a"})(client, origin, "k"),
                        await quota_module.probe_openai_billing(client, origin, "k"))

        sub2api, crs, custom, foreign, billing = asyncio.run(run())
        self.assertEqual((sub2api["balance"], sub2api["plan"]), (3.25, "钱包余额"))
        self.assertEqual((crs["balance"], crs["limit"]), (37.5, 50))
        self.assertEqual((custom["balance"], custom["currency"]), (7.5, "CNY"))
        self.assertEqual(foreign["status"], "error")  # the Key never goes to another host
        self.assertIsNone(billing)
        self.assertEqual(asyncio.run(quota_module.probe_balance({"base_url": "https://x.test", "api_key": "k", "balance_method": "none", "balance_config": "{}"}))["status"], "off")

if __name__ == "__main__":
    unittest.main()
