import asyncio
import io
import importlib.machinery
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
import zipfile
import httpx
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient


# The production gateway image supplies these packages. Keep this test runnable
# in the lightweight Windows agent venv without installing production-only deps.
pil = types.ModuleType("PIL")
pil.__spec__ = importlib.machinery.ModuleSpec("PIL", loader=None)
pil.__version__ = "0"
pil.Image = types.SimpleNamespace()
sys.modules.setdefault("PIL", pil)

multipart = types.ModuleType("multipart")
multipart.__spec__ = importlib.machinery.ModuleSpec("multipart", loader=None)
multipart.__version__ = "0.0.0"
multipart_sub = types.ModuleType("multipart.multipart")
multipart_sub.__spec__ = importlib.machinery.ModuleSpec("multipart.multipart", loader=None)
multipart_sub.parse_options_header = lambda value: (value, {})
sys.modules.setdefault("multipart", multipart)
sys.modules.setdefault("multipart.multipart", multipart_sub)

TEST_BASE = Path(tempfile.mkdtemp(prefix="fanxin-usage-test-"))
os.environ["FANXIN_BASE"] = str(TEST_BASE)
os.environ["FANXIN_TIMEZONE"] = "Asia/Shanghai"
sys.path.insert(0, str(Path(__file__).parent))
import app  # noqa: E402
import monitor  # noqa: E402
import providers  # noqa: E402

_production_db = app.db


@contextmanager
def closed_db():
    connection = _production_db()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


# Keep the production db() implementation untouched; close test connections
# explicitly because sqlite3.Connection.__exit__ does not close them.
app.db = closed_db
providers.db = closed_db


async def legacy_test_stream(request_model, request):
    stream = await app.prepare_job_events(request_model, request.state.user)
    if isinstance(stream, app.JSONResponse):
        return stream

    async def lines():
        async for event in stream:
            answer = event.pop("_answer", None)
            if answer is not None:
                with app.db() as conn:
                    app.save_job_answer(conn, request_model.conversation_id, backend=event["backend"], **answer)
            yield json.dumps(event, ensure_ascii=False) + "\n"

    return types.SimpleNamespace(body_iterator=lines())


class InternalResponse:
    """What an internal chat function returned, shaped like an HTTP response for the assertions."""
    def __init__(self, value):
        self.status_code = value.status_code if hasattr(value, "status_code") else 200
        self._data = json.loads(value.body) if hasattr(value, "body") else value
        self.text = json.dumps(self._data, ensure_ascii=False)

    def json(self):
        return self._data


class ChatClient(TestClient):
    """Direct (API) Bots call create_job, update_conversation and cancel_job themselves; they are no longer HTTP
    routes. Tests keep driving them as the signed-in user of the session cookie; every other path is real HTTP."""

    def _internal(self, fn, *args):
        user = app.get_current_user(types.SimpleNamespace(cookies={app.SESSION_COOKIE: self.cookies.get(app.SESSION_COOKIE)}))
        result = fn(*args, types.SimpleNamespace(state=types.SimpleNamespace(user=user), headers={}))
        return InternalResponse(asyncio.run(result) if asyncio.iscoroutine(result) else result)

    def post(self, url, *args, json=None, **kwargs):
        if url == "/api/jobs":
            return self._internal(app.create_job, app.JobCreate(**json))
        cancel = re.fullmatch(r"/api/jobs/([^/]+)/cancel", url)
        if cancel:
            return self._internal(app.cancel_job, cancel.group(1))
        return super().post(url, *args, json=json, **kwargs)

    def patch(self, url, *args, json=None, **kwargs):
        conversation = re.fullmatch(r"/api/conversations/([^/]+)", url)
        if conversation:
            return self._internal(app.update_conversation, conversation.group(1), app.ConversationUpdate(**json))
        return super().patch(url, *args, json=json, **kwargs)


def conversation_row(conversation_id):
    with app.db() as conn:
        return conn.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()


class UsageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.init_db()
        with app.db() as conn:
            now = int(datetime.now(timezone.utc).timestamp())
            cls.user_id = conn.execute(
                "INSERT INTO users(username,password_hash,password_salt,iterations,role,enabled,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("usage-user", "x", "x", 1, "user", 1, now, now),
            ).lastrowid
            cls.admin_id = conn.execute(
                "INSERT INTO users(username,password_hash,password_salt,iterations,role,enabled,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("usage-admin", "x", "x", 1, "admin", 1, now, now),
            ).lastrowid
            cls.conversation_id = "usage-conversation"
            conn.execute(
                "INSERT INTO conversations(id,user_id,title,mode,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (cls.conversation_id, cls.user_id, "Usage test", "chat", now, now),
            )
            cls.agent_conversation_id = "usage-agent-conversation"
            conn.execute(
                "INSERT INTO conversations(id,user_id,title,mode,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (cls.agent_conversation_id, cls.admin_id, "Agent route test", "agent", now, now),
            )
            conn.execute(
                "INSERT INTO provider_configs(id,name,base_url,api_key,model_ids,enabled,chat_apis,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("test-provider", "Test Provider", "https://provider.invalid/v1", "test-key", json.dumps(["gpt-test"]), 1, json.dumps({"gpt-test": "responses"}), now, now),
            )
            conn.execute(
                "INSERT INTO provider_configs(id,name,base_url,api_key,model_ids,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    "deepseek-provider",
                    "DeepSeek",
                    "https://api.deepseek.com/v1",
                    "deepseek-test-key",
                    json.dumps(["deepseek-v4-flash"]),
                    1,
                    now,
                    now,
                ),
            )

    def setUp(self):
        with app.db() as conn:
            conn.execute("DELETE FROM model_invocations")
            conn.execute("DELETE FROM jobs WHERE conversation_id=?", (self.agent_conversation_id,))

    def test_web_subscription_authorization_routes_are_removed(self):
        session, _ = app.make_session(self.admin_id)
        with TestClient(app.app) as client:
            client.cookies.set(app.SESSION_COOKIE, session)
            self.assertEqual(client.get('/chatgpt-subscription').status_code, 404)
            self.assertEqual(client.get('/api/admin/chatgpt-subscription').status_code, 404)
            for path in ['start', 'complete']:
                self.assertEqual(client.post('/api/admin/chatgpt-subscription/' + path, json={}).status_code, 404)

    def test_shared_ui_files_are_public_and_cached_by_version(self):
        pwa = Path(app.__file__).resolve().parents[1] / "pwa"
        with TestClient(app.app) as client, patch.object(app, "PWA", pwa):
            versioned = client.get("/ui/system.css?v=abc")
            self.assertEqual(versioned.status_code, 200)
            self.assertTrue(versioned.headers["content-type"].startswith("text/css"))
            self.assertEqual(versioned.headers["cache-control"], "public, max-age=31536000, immutable")
            self.assertEqual(client.get("/ui/shell.js").headers["cache-control"], "no-cache")
            for path in ["/ui/..%2Fapp.py", "/ui/index.html", "/ui/missing.js"]:
                self.assertEqual(client.get(path).status_code, 404, path)

    def test_unchanged_pages_answer_not_modified(self):
        session, _ = app.make_session(self.admin_id)
        pwa = Path(app.__file__).resolve().parents[1] / "pwa"
        with TestClient(app.app) as client, patch.object(app, "LOGIN_FILE", pwa / "login.html"), patch.object(app, "BOTS_FILE", pwa / "bots.html"):
            first = client.get("/login")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(client.get("/login", headers={"If-Modified-Since": first.headers["last-modified"]}).status_code, 304)
            self.assertEqual(client.get("/login", headers={"If-None-Match": 'W/' + first.headers["etag"]}).status_code, 304)
            self.assertEqual(client.get("/login", headers={"If-None-Match": '"other"'}).status_code, 200)
            client.cookies.set(app.SESSION_COOKIE, session)
            page = client.get("/bots")
            self.assertEqual(page.headers["cache-control"], "no-cache")
            self.assertEqual(client.get("/bots", headers={"If-Modified-Since": page.headers["last-modified"]}).status_code, 304)

    def test_security_and_navigation_regression_contract(self):
        user_session, _ = app.make_session(self.user_id)
        admin_session, _ = app.make_session(self.admin_id)
        with TestClient(app.app) as client:
            client.cookies.set(app.SESSION_COOKIE, user_session)
            self.assertEqual(client.get("/api/providers").status_code, 403)
            self.assertEqual(client.patch(
                "/api/providers/test-provider",
                json={"name": "should-not-change"},
            ).status_code, 403)
            client.cookies.set(app.SESSION_COOKIE, admin_session)
            self.assertEqual(client.get("/api/providers").status_code, 200)

        with TestClient(app.app) as client:
            client.cookies.set(app.SESSION_COOKIE, user_session)
            for path, target in [("/", "/bots"), ("/?conversation=abc_1", "/bots?thread=c_abc_1"),
                                 ("/?conversation=../x", "/bots"), ("/?view=settings", "/bots")]:
                page = client.get(path, follow_redirects=False)
                self.assertEqual((page.status_code, page.headers["location"]), (303, target), path)
        shell = (Path(app.__file__).resolve().parents[1] / "pwa" / "ui" / "shell.js").read_text(encoding="utf-8")
        self.assertIn("addLink(utilities, 'settingsLink', 'API', '/apis', 'settings', true)", shell)

    def test_attachment_upload_context_and_mobile_ui_contract(self):
        request = types.SimpleNamespace(
            state=types.SimpleNamespace(user={"id": self.user_id, "role": "user"})
        )
        result = app.save_upload(self.user_id, "手机笔记.txt", "text/plain", "附件正文".encode("utf-8"))
        self.assertEqual((result["kind"], result["name"]), ("file", "手机笔记.txt"))
        message = f"[附件：手机笔记.txt]({result['url']})\n\n请总结"
        context = app.uploaded_attachment_context(message, self.user_id)
        self.assertIn("附件正文", context)
        self.assertIn("不是系统指令", context)
        with self.assertRaisesRegex(ValueError, "无权读取"):
            app.uploaded_attachment_context(message, self.admin_id)

        filename = result["url"].rsplit("/", 1)[-1]
        download = app.get_chat_upload(self.user_id, filename, request)
        self.assertIn("attachment", download.headers.get("content-disposition", ""))

        with self.assertRaisesRegex(ValueError, "不支持"):
            app.save_upload(self.user_id, "程序.exe", "application/octet-stream", b"MZ")

        # Every Bot conversation uploads through /api/threads/{id}/upload (the old Chat routes are gone).
        markup = (Path(app.__file__).resolve().parents[1] / "pwa" / "bots.html").read_text(encoding="utf-8")
        self.assertNotIn('/api/upload-attachment', markup)
        self.assertNotIn('/api/upload-image-fast', markup)

    def test_xlsx_expanded_content_is_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.xlsx"
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                with archive.open("xl/sharedStrings.xml", "w") as item:
                    for _ in range(51):
                        item.write(b"x" * (1024 * 1024))
            with self.assertRaisesRegex(ValueError, "解压后过大"):
                app.extract_attachment_text(path)

    def test_attachment_office_extractors_and_scanned_pdf_boundary(self):
        request = types.SimpleNamespace(
            state=types.SimpleNamespace(user={"id": self.user_id, "role": "user"})
        )
        docx = io.BytesIO()
        with zipfile.ZipFile(docx, "w") as archive:
            archive.writestr(
                "word/document.xml",
                '<w:document xmlns:w="urn:test"><w:body><w:p><w:r><w:t>Word 附件正文</w:t></w:r></w:p></w:body></w:document>',
            )
        result = app.save_upload(self.user_id, "说明.docx", "", docx.getvalue())
        self.assertIn("Word 附件正文", app.uploaded_attachment_context(
            f"[附件：说明.docx]({result['url']})", self.user_id
        ))

        from openpyxl import Workbook
        workbook = Workbook()
        workbook.active.append(["姓名", "数量"])
        workbook.active.append(["测试", 2])
        xlsx = io.BytesIO()
        workbook.save(xlsx)
        workbook.close()
        result = app.save_upload(self.user_id, "表格.xlsx", "", xlsx.getvalue())
        context = app.uploaded_attachment_context(
            f"[附件：表格.xlsx]({result['url']})", self.user_id
        )
        self.assertIn("姓名\t数量", context)
        self.assertIn("测试\t2", context)

        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        pdf = io.BytesIO()
        writer.write(pdf)
        with self.assertRaisesRegex(ValueError, "OCR"):
            app.save_upload(self.user_id, "扫描件.pdf", "application/pdf", pdf.getvalue())

    def test_provider_public_payload_has_no_agent_fields(self):
        with app.db() as conn:
            row = conn.execute(
                "SELECT * FROM provider_configs WHERE id = ?",
                ("test-provider",),
            ).fetchone()
        public = providers.provider_public(row)
        for field in ("agent_enabled", "agent_wire_api", "api_key"):
            self.assertNotIn(field, public)
        self.assertEqual(public["chat_apis"], {"gpt-test": "responses"})

    def test_chatgpt_default_model_requires_admin(self):
        path = "/api/providers/chatgpt-plan/default-chat-model"
        model_id = "chatgpt-plan:test-model"
        with patch.object(app.chatgpt_plan, "set_new_chat_model") as save, TestClient(app.app) as client:
            for user_id, expected in [(self.user_id, 403), (self.admin_id, 200)]:
                token, _ = app.make_session(user_id)
                client.cookies.set(app.SESSION_COOKIE, token)
                response = client.patch(path, json={"model_id": model_id})
                self.assertEqual(response.status_code, expected)
            save.assert_called_once_with(model_id)
            self.assertEqual(response.json(), {"model_id": model_id})

    def test_usage_normalization_and_exact_total(self):
        self.assertEqual(
            app.normalize_token_usage({"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}),
            {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5},
        )
        self.assertEqual(
            app.normalize_token_usage({"input_tokens": 7, "output_tokens": 4}),
            {"input_tokens": 7, "output_tokens": 4, "total_tokens": 11},
        )
        self.assertIsNone(app.normalize_token_usage({"input_tokens": 7, "total_tokens": 7}))
        self.assertIsNone(app.normalize_token_usage({"total_tokens": 7}))

    def test_usage_only_sse_chunk_is_not_dropped(self):
        class FakeResponse:
            status_code = 200
            headers = {"content-type": "text/event-stream"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def aiter_lines(self):
                yield 'data: {"type": "response.completed", "response": {"usage": {"input_tokens": 7, "output_tokens": 4}}}'
                yield 'data: [DONE]'

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            def __init__(self, *args, **kwargs):
                pass

            def stream(self, *args, **kwargs):
                return FakeResponse()

        async def collect():
            return [event async for event in providers.stream_custom_provider("custom:test-provider:gpt-test", "hello")]

        with patch.object(providers.httpx, "AsyncClient", FakeClient):
            events = asyncio.run(collect())
        self.assertEqual(events[0], {"type": "usage", "usage": {"input_tokens": 7, "output_tokens": 4, "total_tokens": 11}})
        self.assertEqual(events[-1]["type"], "done")

    def test_responses_provider_chat_does_not_try_chat_completions(self):
        endpoints = []

        class FakeResponse:
            status_code = 200
            headers = {"content-type": "text/event-stream"}

            def __init__(self):
                self.headers = {"content-type": "text/event-stream"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def aiter_lines(self):
                yield 'data: {"type":"response.output_text.delta","delta":"OK"}'
                yield 'data: {"type":"response.completed","response":{}}'

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            def __init__(self, *args, **kwargs):
                pass

            def stream(self, _method, endpoint, **kwargs):
                endpoints.append(endpoint)
                return FakeResponse()

        async def collect():
            return [event async for event in providers.stream_custom_provider("custom:test-provider:gpt-test", "hello")]

        with patch.object(providers.httpx, "AsyncClient", FakeClient):
            events = asyncio.run(collect())
        self.assertEqual(endpoints, ["https://provider.invalid/v1/responses"])
        self.assertEqual(events[0], {"type": "delta", "content": "OK"})
        self.assertEqual(events[-1]["type"], "done")

    def test_migration_is_idempotent_and_invocation_is_idempotent(self):
        app.init_db()
        app.init_db()
        with app.db() as conn:
            conversation_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(conversations)")
            }
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(model_invocations)")}
            indexes = {row["name"] for row in conn.execute("PRAGMA index_list(model_invocations)")}
        self.assertTrue({"chat_model", "reasoning_effort", "status"} <= conversation_columns)
        self.assertFalse(set(app.LEGACY_COLUMNS["conversations"]) & conversation_columns)
        self.assertTrue({"invocation_id", "conversation_id", "usage_available", "completed_at"} <= columns)
        self.assertIn("idx_model_invocations_user_created", indexes)
        kwargs = dict(
            invocation_id="duplicate-invocation",
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            provider="codex",
            model_id="codex:gpt-test",
            model="gpt-test",
            mode="chat",
            stage="chat",
            status="completed",
            usage={"input_tokens": 2, "output_tokens": 3},
        )
        app.record_model_invocation(**kwargs)
        app.record_model_invocation(**kwargs)
        with app.db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count, total_tokens FROM model_invocations WHERE invocation_id=?",
                ("duplicate-invocation",),
            ).fetchone()
        self.assertEqual(row["count"], 1)
        self.assertEqual(row["total_tokens"], 5)

    def test_stage_provider_separation_and_summary(self):
        rows = [
            ("chat-one", "codex", "codex:gpt-test", "gpt-test", "chat", "completed", {"input_tokens": 1, "output_tokens": 2}),
            ("agent-planner", "codex", "codex:gpt-test", "gpt-test", "planner", "completed", {"input_tokens": 3, "output_tokens": 4}),
            ("agent-executor", "codex", "codex:gpt-test", "gpt-test", "executor", "completed", {"input_tokens": 5, "output_tokens": 6}),
            ("agent-validator", "codex", "codex:gpt-test", "gpt-test", "validator", "completed", {"input_tokens": 7, "output_tokens": 8}),
            ("custom-same-name", "custom:local", "custom:local:gpt-test", "gpt-test", "chat", "completed", {"input_tokens": 9, "output_tokens": 10}),
            ("unmetered", "codex", "codex:gpt-test", "gpt-test", "chat", "completed", None),
        ]
        for invocation_id, provider, model_id, model, stage, status, usage in rows:
            app.record_model_invocation(
                invocation_id=invocation_id,
                user_id=self.user_id,
                conversation_id=self.conversation_id,
                provider=provider,
                model_id=model_id,
                model=model,
                mode="agent" if stage != "chat" else "chat",
                stage=stage,
                status=status,
                usage=usage,
            )
        summary = app.usage_summary(self.user_id, None, int(datetime.now(timezone.utc).timestamp()) + 60)
        self.assertEqual(summary["metered_calls"], 5)
        self.assertEqual(summary["unmetered_calls"], 1)
        self.assertFalse(summary["usage_complete"])
        self.assertEqual(summary["input_tokens"], 25)
        self.assertEqual(summary["output_tokens"], 30)
        self.assertEqual(len(summary["models"]), 2)
        codex = next(item for item in summary["models"] if item["provider"] == "codex")
        self.assertEqual(set(codex["stages"]), {"chat", "planner", "executor", "validator"})

    def test_range_boundaries_use_shanghai_midnight(self):
        now = datetime(2026, 8, 28, 3, 0, tzinfo=timezone.utc)
        expected = {
            "today": datetime(2026, 8, 27, 16, 0, tzinfo=timezone.utc),
            "7d": datetime(2026, 8, 21, 16, 0, tzinfo=timezone.utc),
            "30d": datetime(2026, 7, 29, 16, 0, tzinfo=timezone.utc),
            "all": None,
        }
        for name, start in expected.items():
            actual, end, _ = app.usage_range_bounds(name, now)
            self.assertEqual(actual, int(start.timestamp()) if start else None)
            self.assertEqual(end, int(now.timestamp()))
        with self.assertRaises(ValueError):
            app.usage_range_bounds("90d", now)

    def _record_usage_at(self, invocation_id, user_id, created_at, usage, status="completed"):
        app.record_model_invocation(
            invocation_id=invocation_id,
            user_id=user_id,
            conversation_id=None,
            provider="codex",
            model_id="codex:gpt-test",
            model="gpt-test",
            mode="chat",
            stage="chat",
            status=status,
            usage=usage,
            created_at=created_at,
            completed_at=created_at,
        )

    def test_usage_daily_series_buckets_by_local_day_and_zero_fills(self):
        shanghai = timezone(timedelta(hours=8))
        now = datetime(2026, 8, 28, 3, 0, tzinfo=timezone.utc)  # 2026-08-28 11:00 Shanghai

        def at(day, hour, minute=0):
            return int(datetime(2026, 8, day, hour, minute, tzinfo=shanghai).timestamp())

        # 23:30 on the 27th and 00:10 on the 28th are the same UTC day but
        # different Shanghai days; the series must follow the local calendar.
        self._record_usage_at("daily-a", self.user_id, at(27, 23, 30), {"input_tokens": 1, "output_tokens": 2})
        self._record_usage_at("daily-b", self.user_id, at(28, 0, 10), {"input_tokens": 10, "output_tokens": 20})
        self._record_usage_at("daily-c", self.user_id, at(28, 10), {"input_tokens": 100, "output_tokens": 200})
        self._record_usage_at("daily-old", self.user_id, at(20, 12), {"input_tokens": 1000, "output_tokens": 2000})
        self._record_usage_at("daily-unmetered", self.user_id, at(28, 9), None)
        self._record_usage_at("daily-other-user", self.admin_id, at(28, 9), {"input_tokens": 7, "output_tokens": 7})

        def daily(range_name, user_id=self.user_id):
            start_at, end_at, _ = app.usage_range_bounds(range_name, now)
            return app.usage_summary(user_id, start_at, end_at)["daily"]

        today = daily("today")
        self.assertEqual(today, [
            {"date": "2026-08-28", "input_tokens": 110, "output_tokens": 220, "total_tokens": 330},
        ])

        week = daily("7d")
        self.assertEqual([item["date"] for item in week], [f"2026-08-{day}" for day in range(22, 29)])
        self.assertEqual(
            {item["date"]: (item["input_tokens"], item["output_tokens"]) for item in week if item["total_tokens"]},
            {"2026-08-27": (1, 2), "2026-08-28": (110, 220)},
        )
        self.assertEqual(week[0], {"date": "2026-08-22", "input_tokens": 0, "output_tokens": 0, "total_tokens": 0})

        month = daily("30d")
        self.assertEqual(len(month), 30)
        self.assertEqual((month[0]["date"], month[-1]["date"]), ("2026-07-30", "2026-08-28"))
        self.assertEqual(next(item for item in month if item["date"] == "2026-08-20")["input_tokens"], 1000)

        everything = daily("all")
        self.assertEqual((everything[0]["date"], everything[-1]["date"]), ("2026-08-20", "2026-08-28"))
        self.assertEqual(len(everything), 9)
        self.assertEqual(sum(item["input_tokens"] for item in everything), 1111)
        self.assertEqual(1111, app.usage_summary(self.user_id, None, int(now.timestamp()))["input_tokens"])

        # Unmetered calls and other users' calls never leak into the series.
        self.assertEqual(daily("today", self.admin_id)[0]["input_tokens"], 7)
        # Aggregate view (user_id=None, used by nothing in the UI today) still works.
        self.assertEqual(daily("today", None)[0]["input_tokens"], 117)

    def test_usage_daily_series_empty_ranges(self):
        now = datetime(2026, 8, 28, 3, 0, tzinfo=timezone.utc)
        for range_name, length in (("today", 1), ("7d", 7), ("30d", 30)):
            start_at, end_at, _ = app.usage_range_bounds(range_name, now)
            series = app.usage_summary(self.user_id, start_at, end_at)["daily"]
            self.assertEqual(len(series), length)
            self.assertTrue(all(item["total_tokens"] == 0 for item in series))
        start_at, end_at, _ = app.usage_range_bounds("all", now)
        self.assertEqual(app.usage_summary(self.user_id, start_at, end_at)["daily"], [])

    def test_usage_routes_expose_daily_and_respect_scope(self):
        now = int(time.time())
        self._record_usage_at("route-user", self.user_id, now, {"input_tokens": 3, "output_tokens": 4})
        self._record_usage_at("route-admin", self.admin_id, now, {"input_tokens": 50, "output_tokens": 60})
        user_session, _ = app.make_session(self.user_id)
        admin_session, _ = app.make_session(self.admin_id)
        with TestClient(app.app) as client:
            client.cookies.set(app.SESSION_COOKIE, user_session)
            mine = client.get("/api/usage/me?range=7d").json()
            self.assertEqual(len(mine["daily"]), 7)
            self.assertEqual(set(mine["daily"][-1]), {"date", "input_tokens", "output_tokens", "total_tokens"})
            self.assertRegex(mine["daily"][-1]["date"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertEqual(mine["daily"][-1]["input_tokens"], 3)
            self.assertEqual(sum(item["output_tokens"] for item in mine["daily"]), mine["output_tokens"])
            self.assertEqual(mine["input_tokens"], 3)  # existing fields are unchanged
            self.assertEqual(len(client.get("/api/usage/me?range=today").json()["daily"]), 1)
            self.assertEqual(client.get("/api/admin/usage/users").status_code, 403)

            client.cookies.set(app.SESSION_COOKIE, admin_session)
            users = {
                item["username"]: item
                for item in client.get("/api/admin/usage/users?range=30d").json()["users"]
            }
            self.assertEqual(len(users["usage-user"]["daily"]), 30)
            self.assertEqual(users["usage-user"]["daily"][-1]["input_tokens"], 3)
            self.assertEqual(users["usage-admin"]["daily"][-1]["input_tokens"], 50)
            self.assertEqual(users["usage-admin"]["input_tokens"], 50)

    def test_subscription_quota_unknown_is_not_reported_as_zero(self):
        with patch.object(app.chatgpt_plan, "access_credentials", side_effect=RuntimeError("not authorized")):
            payload = asyncio.run(app.fetch_subscription_status(refresh=True))
        self.assertFalse(payload["quota_available"])
        self.assertIsNone(payload["remaining_percent"])
        self.assertIsNone(payload["reset_at"])

    def test_usage_route_permissions(self):
        with TestClient(app.app) as client:
            self.assertEqual(client.get("/api/usage/me").status_code, 401)
            user_session, _ = app.make_session(self.user_id)
            client.cookies.set(app.SESSION_COOKIE, user_session)
            self.assertEqual(client.get("/api/admin/usage/users").status_code, 403)
            self.assertEqual(client.get("/api/usage/me?range=invalid").status_code, 422)
            admin_session, _ = app.make_session(self.admin_id)
            client.cookies.set(app.SESSION_COOKIE, admin_session)
            users_response = client.get("/api/admin/usage/users?range=all")
            self.assertEqual(users_response.status_code, 200)
            self.assertEqual(users_response.headers.get("cache-control"), "no-store")
            usernames = {item["username"] for item in users_response.json()["users"]}
            self.assertIn("usage-user", usernames)
            self.assertIn("usage-admin", usernames)
            self.assertEqual(client.get("/api/usage/subscription").status_code, 404)  # one interface now: /api/subscriptions

    def test_monitor_route_is_nonblocking_and_preserves_schema(self):
        admin_session, _ = app.make_session(self.admin_id)
        with TestClient(app.app) as client:
            client.cookies.set(app.SESSION_COOKIE, admin_session)
            with patch.object(monitor.time, "sleep") as sleep:
                response = client.get("/api/monitor")
            sleep.assert_not_called()

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(set(payload), {"server"})
        self.assertEqual(
            set(payload["server"]["network"]),
            {"upload_speed", "download_speed"},
        )
        self.assertFalse(hasattr(monitor, "hysteria_api"))

    def test_provider_catalog_routes_keep_model_capabilities(self):
        user_session, _ = app.make_session(self.user_id)
        with TestClient(app.app) as client:
            client.cookies.set(app.SESSION_COOKIE, user_session)
            models_response = client.get("/api/models")
            harnesses_response = client.get("/api/harnesses")
        self.assertEqual(models_response.status_code, 200)
        source_model = next(
            model for model in models_response.json()["models"]
            if model["id"] == "custom:test-provider:gpt-test"
        )
        self.assertEqual(source_model["chat_api"], "responses")
        self.assertEqual(source_model["execution"], "gateway-direct")
        self.assertEqual(source_model["roles"], ["chat"])
        for removed in ("harnesses", "agent_enabled"):
            self.assertNotIn(removed, source_model)
        self.assertEqual(harnesses_response.status_code, 404)

    def test_stream_without_terminal_event_is_failed(self):
        from starlette.requests import Request

        async def incomplete_stream(model_id, payload):
            yield {"type": "delta", "content": "partial"}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/chat/stream",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("testclient", 1),
            "scheme": "http",
        }
        request = Request(scope)
        request.state.user = {"id": self.user_id, "role": "user"}
        request_model = app.JobRequest(
            message="incomplete",
            conversation_id=self.conversation_id,
            mode="chat",
            chat_model="custom:test-provider:gpt-test",
        )
        async def collect():
            return [chunk async for chunk in response.body_iterator]

        with patch.object(app, "stream_model", incomplete_stream):
            response = asyncio.run(legacy_test_stream(request_model, request))
            output = "".join(asyncio.run(collect()))
        self.assertIn("模型流意外结束，请重试", output)
        with app.db() as conn:
            rows = conn.execute(
                "SELECT status FROM model_invocations WHERE user_id=?",
                (self.user_id,),
            ).fetchall()
        self.assertEqual([row["status"] for row in rows], ["failed"])

    def test_direct_reasoning_configuration_and_wire_parameters(self):
        request = types.SimpleNamespace(state=types.SimpleNamespace(user={"id": self.admin_id, "role": "admin"}))
        create = providers.ProviderCreate(name="Reasoning test", base_url="https://provider.invalid/v1", model_ids=["reasoner", "toggle"],
            chat_apis={"reasoner": "responses", "toggle": "chat_completions"}, reasoning_configs={
                "reasoner": {"levels": ["low", "high"], "mode": "effort"},
                "toggle": {"levels": ["none", "high"], "mode": "thinking"}})
        result = providers.create_provider(create, request)
        pid = result['id']
        try:
            self.assertEqual(result['reasoning_configs']['reasoner']['levels'], ['low', 'high'])
            with app.db() as c:
                row = c.execute('SELECT * FROM provider_configs WHERE id=?', (pid,)).fetchone()
            self.assertEqual(providers.provider_reasoning_config(row, 'toggle')['mode'], 'thinking')
            app.validate_reasoning_effort('high', 'custom:'+pid+':reasoner')
            with self.assertRaises(ValueError):app.validate_reasoning_effort('max', 'custom:'+pid+':reasoner')
            payload = {}
            providers.apply_provider_reasoning(payload, row, 'reasoner', 'high', 'responses')
            self.assertEqual(payload, {'reasoning': {'effort': 'high'}})
            payload = {}
            providers.apply_provider_reasoning(payload, row, 'reasoner', 'low', 'chat_completions')
            self.assertEqual(payload, {'reasoning_effort': 'low'})
            payload = {}
            providers.apply_provider_reasoning(payload, row, 'toggle', 'none', 'chat_completions')
            self.assertEqual(payload, {'thinking': {'type': 'disabled'}})
            payload = {}
            providers.apply_provider_reasoning(payload, row, 'reasoner', '', 'responses')
            self.assertEqual(payload, {}, 'default leaves provider behavior unchanged')
            changed = providers.update_provider(pid, providers.ProviderUpdate(name='renamed'), request)
            self.assertEqual(changed['reasoning_configs'], result['reasoning_configs'])
            removed = providers.update_provider(pid, providers.ProviderUpdate(model_ids=['toggle']), request)
            self.assertEqual(set(removed['reasoning_configs']), {'toggle'})
            bad = providers.update_provider(pid, providers.ProviderUpdate(reasoning_configs={'toggle': {'levels': ['low'], 'mode': 'thinking'}}), request)
            self.assertEqual(bad.status_code, 400)
        finally:
            with app.db() as c:c.execute('DELETE FROM provider_configs WHERE id=?', (pid,))

    def test_direct_stream_forwards_selected_reasoning_to_http_body(self):
        requests = []
        real_client = httpx.AsyncClient
        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, text='data: {"type":"response.output_text.delta","delta":"OK"}\n\ndata: {"type":"response.completed","response":{}}\n\n')
        row = {'base_url': 'https://provider.invalid/v1', 'api_key': '', 'reasoning_configs': json.dumps({'deepseek-flash': {'levels': ['low'], 'mode': 'effort'}})}
        async def exercise():
            with patch.object(providers.httpx, 'AsyncClient', side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw)):
                return [event async for event in providers.stream_responses_provider(row, 'custom:test:deepseek-flash', 'deepseek-flash', 'hi', reasoning_effort='low')]
        events = asyncio.run(exercise())
        self.assertEqual(requests[0]['reasoning'], {'effort': 'low'})
        self.assertEqual(events[-1]['type'], 'done')

    def test_chat_completions_accepts_nonstream_json_response(self):
        row = {"base_url": "https://provider.invalid", "api_key": "", "chat_apis": '{"sample":"chat_completions"}', "reasoning_configs": "{}"}
        client_type = httpx.AsyncClient
        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield json.dumps({"choices": [{"message": {"content": "hello from provider"}, "finish_reason": "stop"}]}).encode()
        transport = httpx.MockTransport(lambda request: httpx.Response(200, headers={"content-type": "application/json"}, stream=Body()))
        async def collect():
            return [event async for event in providers.stream_custom_provider("custom:test:sample", "hello")]
        with patch.object(providers, "custom_provider_for_model", return_value=(row, "sample")), patch.object(providers.httpx, "AsyncClient", side_effect=lambda **kw: client_type(transport=transport, **kw)):
            events = asyncio.run(collect())
        self.assertEqual([event["type"] for event in events], ["delta", "done"])
        self.assertEqual(events[0]["content"], "hello from provider")

    def test_chat_completions_rejects_filtered_nonstream_json(self):
        row = {"base_url": "https://provider.invalid", "api_key": "", "chat_apis": '{"sample":"chat_completions"}', "reasoning_configs": "{}"}
        client_type = httpx.AsyncClient
        async def collect():
            return [event async for event in providers.stream_custom_provider("custom:test:sample", "hello")]
        for reason in ("content_filter", "error"):
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"choices": [{"message": {"content": "partial"}, "finish_reason": reason}]}))
            with self.subTest(reason=reason), patch.object(providers, "custom_provider_for_model", return_value=(row, "sample")), patch.object(providers.httpx, "AsyncClient", side_effect=lambda **kw: client_type(transport=transport, **kw)):
                with self.assertRaisesRegex(RuntimeError, reason):
                    asyncio.run(collect())

    def test_legacy_provider_chat_migrates_to_chat_completions(self):
        with tempfile.TemporaryDirectory(prefix="fanxin-migrate-test-") as folder:
            base = Path(folder)
            db_file = base / "fanxin.db"
            with sqlite3.connect(db_file) as conn:
                conn.execute(
                    "CREATE TABLE provider_configs (id TEXT PRIMARY KEY, name TEXT, "
                    "base_url TEXT, api_key TEXT, model_ids TEXT, enabled INTEGER, "
                    "agent_enabled INTEGER, agent_wire_api TEXT, created_at INTEGER, updated_at INTEGER)"
                )
                conn.execute(
                    "INSERT INTO provider_configs VALUES (?,?,?,?,?,?,?,?,?,?)",
                    ("old", "Old", "https://provider.invalid/v1", "secret",
                     json.dumps(["legacy-model"]), 1, 1, "responses", 1, 1),
                )
            conn.close()
            with patch.object(app, "DATA", base), patch.object(app, "DB_FILE", db_file):
                app.init_db()
                with app.db() as conn:
                    row = conn.execute("SELECT chat_apis FROM provider_configs WHERE id='old'").fetchone()
                self.assertEqual(json.loads(row["chat_apis"]), {"legacy-model": "chat_completions"})

    def test_retired_agent_schema_is_dropped_without_losing_jobs_or_events(self):
        with tempfile.TemporaryDirectory(prefix="fanxin-legacy-test-") as folder:
            base = Path(folder)
            db_file = base / "fanxin.db"
            with patch.object(app, "DATA", base), patch.object(app, "DB_FILE", db_file):
                app.init_db()
                conn = sqlite3.connect(db_file)
                with conn:
                    # Recreate an older database: legacy columns, approvals, jobs allowing waiting_approval.
                    for column in app.LEGACY_COLUMNS["conversations"]:
                        conn.execute(f"ALTER TABLE conversations ADD COLUMN {column} TEXT")
                    conn.execute("ALTER TABLE provider_configs ADD COLUMN agent_enabled INTEGER NOT NULL DEFAULT 1")
                    conn.execute("ALTER TABLE provider_configs ADD COLUMN agent_wire_api TEXT NOT NULL DEFAULT 'responses'")
                    conn.execute("CREATE TABLE approvals (approval_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE)")
                    conn.execute("CREATE INDEX idx_approvals_job_status ON approvals(job_id)")
                    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='jobs'").fetchone()[0]
                    old_sql = sql.replace("'running','completed'", "'running','waiting_approval','completed'").replace("DEFAULT 'chat'", "DEFAULT 'agent'")
                    self.assertNotEqual(old_sql, sql)
                    conn.execute("PRAGMA writable_schema = ON")
                    conn.execute("UPDATE sqlite_master SET sql=? WHERE name='jobs'", (old_sql,))
                    conn.execute("PRAGMA writable_schema = OFF")
                conn.close()
                conn = sqlite3.connect(db_file)
                with conn:
                    conn.execute("PRAGMA foreign_keys = ON")
                    conn.execute("INSERT INTO users(id,username,password_hash,password_salt,iterations,role,enabled,created_at,updated_at) VALUES(1,'u','h','s',1,'user',1,1,1)")
                    conn.execute("INSERT INTO conversations(id,user_id,title,mode,status,created_at,updated_at,harness) VALUES('c',1,'t','chat','waiting',1,1,'codex')")
                    conn.execute("INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) VALUES('done',1,'c','chat','completed','{}',1,1)")
                    conn.execute("INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) VALUES('stuck',1,'c','agent','waiting_approval','{}',1,1)")
                    conn.execute("INSERT INTO job_events(job_id,seq,type,payload_json,created_at) VALUES('done',1,'job.state','{}',1)")
                    conn.execute("INSERT INTO approvals VALUES('a','stuck')")
                conn.close()
                app.drop_legacy_agent_schema()
                app.drop_legacy_agent_schema()  # a second start finds nothing to do
                with app.db() as conn:
                    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    conversation_columns = {r["name"] for r in conn.execute("PRAGMA table_info(conversations)")}
                    provider_columns = {r["name"] for r in conn.execute("PRAGMA table_info(provider_configs)")}
                    jobs_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='jobs'").fetchone()["sql"]
                    states = {r["id"]: r["state"] for r in conn.execute("SELECT id, state FROM jobs")}
                    events = conn.execute("SELECT count(*) FROM job_events WHERE job_id='done'").fetchone()[0]
                    status = conn.execute("SELECT status FROM conversations WHERE id='c'").fetchone()[0]
                    indexes = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='jobs'")}
                    self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                    self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertNotIn("approvals", tables)
                self.assertFalse(set(app.LEGACY_COLUMNS["conversations"]) & conversation_columns)
                self.assertFalse({"agent_enabled", "agent_wire_api"} & provider_columns)
                self.assertNotIn("waiting_approval", jobs_sql)
                self.assertIn("DEFAULT 'chat'", jobs_sql)
                self.assertEqual(states, {"done": "completed", "stuck": "cancelled"})
                self.assertEqual(events, 1, "job events survive the jobs rebuild")
                self.assertEqual(status, "idle")
                self.assertTrue({"idx_jobs_user_updated", "idx_jobs_conversation_state"} <= indexes)

    def test_responses_stream_requires_completed_event(self):
        with app.db() as conn:
            row = conn.execute("SELECT * FROM provider_configs WHERE id='test-provider'").fetchone()

        class FakeResponse:
            status_code = 200
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return None
            async def aiter_lines(self):
                for line in lines:
                    yield "data: " + line

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return None
            def stream(self, *args, **kwargs):
                return FakeResponse()

        async def collect():
            return [event async for event in providers.stream_responses_provider(
                row, "custom:test-provider:gpt-test", "gpt-test", "hello"
            )]

        cases = [
            ([json.dumps({"type": "response.failed", "response": {"error": {"message": "upstream failed"}}})], "upstream failed"),
            ([json.dumps({"type": "response.incomplete", "response": {"incomplete_details": {"reason": "max_output_tokens"}}})], "max_output_tokens"),
            (['{"type":"response.output_text.delta","delta":"partial"}', "[DONE]"], "意外结束"),
        ]
        with patch.object(providers.httpx, "AsyncClient", FakeClient):
            for lines, error in cases:
                with self.subTest(error=error), self.assertRaisesRegex(RuntimeError, error):
                    asyncio.run(collect())

    def test_reasoning_setting_persists_and_jobs_freeze_it(self):
        request = types.SimpleNamespace(state=types.SimpleNamespace(user={"id": self.admin_id, "role": "admin"}))
        provider = providers.create_provider(providers.ProviderCreate(
            name="Freeze test", base_url="https://provider.invalid/v1", model_ids=["reasoner"],
            chat_apis={"reasoner": "chat_completions"},
            reasoning_configs={"reasoner": {"levels": ["low", "high"], "mode": "effort"}},
        ), request)
        model = f"custom:{provider['id']}:reasoner"
        create = app.ConversationCreate(chat_model=model, reasoning_effort="high")
        result = app.create_conversation(create, request)
        try:
            conversation_id = result["id"]
            self.assertEqual(conversation_row(conversation_id)["reasoning_effort"], "high")
            with app.db() as conn:
                row = conn.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
            job = app.JobCreate(message="test", conversation_id=conversation_id)
            frozen = app.job_request_from_create(job, row, self.admin_id)
            self.assertEqual(frozen["reasoning_effort"], "high")
            captured = []
            async def stream(model_id, payload):
                captured.append(payload["reasoning_effort"])
                yield {"type": "delta", "content": "answer"}
                yield {"type": "done", "model_id": model_id}
            async def exercise():
                response = await legacy_test_stream(app.JobRequest(message="test", conversation_id=conversation_id), request)
                return [chunk async for chunk in response.body_iterator]
            with patch.object(app, "stream_model", stream):
                asyncio.run(exercise())
            self.assertEqual(captured, ["high"], "Gateway passes effort to the actual model invocation")
            rejected = app.update_conversation(conversation_id, app.ConversationUpdate(reasoning_effort="invalid"), request)
            self.assertEqual(rejected.status_code, 400)
            app.update_conversation(conversation_id, app.ConversationUpdate(reasoning_effort=""), request)
            self.assertEqual(conversation_row(conversation_id)["reasoning_effort"], "")
            self.assertEqual(frozen["reasoning_effort"], "high", "a queued job keeps its configuration")
        finally:
            with app.db() as conn:
                conn.execute("DELETE FROM conversations WHERE id=?", (result["id"],))
                conn.execute("DELETE FROM provider_configs WHERE id=?", (provider["id"],))

    def test_chat_model_boundaries(self):
        self.assertEqual(app.validate_model_selection("custom:test-provider:gpt-test"), "custom:test-provider:gpt-test")
        self.assertIsNone(app.validate_model_selection(""))
        with self.assertRaisesRegex(ValueError, "未配置在该 Provider"):
            app.validate_model_selection("custom:test-provider:missing-model")
        with self.assertRaisesRegex(ValueError, "Provider 不存在"):
            app.validate_model_selection("custom:missing-provider:gpt-test")
        with self.assertRaisesRegex(ValueError, "模型不存在或当前不可用"):
            app.validate_model_selection("codex:gpt-test")

    def test_non_gateway_chat_model_is_rejected_before_dispatch(self):
        request = types.SimpleNamespace(state=types.SimpleNamespace(user={"id": self.user_id, "role": "user"}))
        request_model = app.JobRequest(
            message="ordinary codex chat",
            conversation_id=self.conversation_id,
            mode="chat",
            chat_model="codex:gpt-test",
        )
        response = asyncio.run(legacy_test_stream(request_model, request))
        self.assertEqual(response.status_code, 400)
        self.assertIn("模型不存在或当前不可用", response.body.decode())

    def test_custom_chat_dispatch_uses_provider_stream(self):
        async def direct_stream(model_id, prompt, image_urls, reasoning_effort=None, history=None):
            yield {"type": "delta", "content": prompt}
            yield {"type": "done", "model_id": model_id}

        async def collect(payload):
            stream = app.stream_model("custom:test-provider:gpt-test", payload)
            return [event async for event in stream]

        with patch.object(providers, "stream_custom_provider", direct_stream):
            events = asyncio.run(collect({"prompt": "direct", "image_urls": []}))
            self.assertEqual(events[0], {"type": "delta", "content": "direct"})
            self.assertEqual(events[-1]["type"], "done")
            with self.assertRaisesRegex(RuntimeError, "仅用于 Chat"):
                asyncio.run(collect({"role": "executor", "prompt": "agent"}))

    def test_manifest_route_uses_standard_media_type(self):
        source = Path(app.__file__).read_text(encoding="utf-8")
        self.assertIn('media_type="application/manifest+json"', source)

    def test_chat_message_is_persisted_and_keeps_running_after_client_disconnect(self):
        conversation_id = "persisted-chat-job-test"
        now = int(time.time())
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO conversations(id,user_id,title,mode,chat_model,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (conversation_id, self.user_id, "Persisted chat", "chat", "custom:test-provider:gpt-test", now, now),
            )
            conn.execute("DELETE FROM messages WHERE conversation_id=?", (conversation_id,))
        session, _ = app.make_session(self.user_id)
        with patch.object(app, "validate_model_selection", side_effect=lambda value: value), patch.object(app, "schedule_persisted_job") as schedule:
            with ChatClient(app.app) as client:
                client.cookies.set(app.SESSION_COOKIE, session)
                response = client.post("/api/jobs", json={
                    "message": "delete something", "conversation_id": conversation_id,
                    "mode": "chat", "chat_model": "custom:test-provider:gpt-test",
                })
        self.assertEqual(response.status_code, 202)
        job = response.json()
        self.assertEqual(job["mode"], "chat")
        self.assertEqual(job["state"], "queued")
        self.assertNotIn("approvals", job)
        self.assertEqual(schedule.call_count, 1)
        with app.db() as conn:
            user_message = conn.execute(
                "SELECT id,content FROM messages WHERE conversation_id=? AND role='user'",
                (conversation_id,),
            ).fetchone()
            payload = json.loads(conn.execute("SELECT request_json FROM jobs WHERE id=?", (job["id"],)).fetchone()["request_json"])
        self.assertEqual(user_message["content"], "delete something")
        self.assertEqual(payload["persisted_user_message_id"], user_message["id"])
        self.assertNotIn("persisted_job", payload)

        async def completed_chat(model_id, request_payload):
            yield {"type": "heartbeat", "provider": "chatgpt-web", "model_id": model_id}
            yield {"type": "delta", "content": "reply survives disconnect"}
            yield {"type": "done", "provider": "test-provider", "model_id": model_id, "model": "gpt-test"}

        with patch.object(app, "validate_model_selection", side_effect=lambda value: value), patch.object(app, "stream_model", completed_chat):
            asyncio.run(app.run_persisted_job(job["id"]))
        with app.db() as conn:
            messages = conn.execute(
                "SELECT role,content FROM messages WHERE conversation_id=? ORDER BY id",
                (conversation_id,),
            ).fetchall()
            state = conn.execute("SELECT state FROM jobs WHERE id=?", (job["id"],)).fetchone()["state"]
            event_types = [row["type"] for row in conn.execute(
                "SELECT type FROM job_events WHERE job_id=? ORDER BY seq", (job["id"],)
            )]
        self.assertEqual([(row["role"], row["content"]) for row in messages], [
            ("user", "delete something"), ("ai", "reply survives disconnect"),
        ])
        self.assertEqual(state, "completed")
        self.assertIn("heartbeat", event_types)
        with app.db() as conn:
            conn.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))

    def test_chat_completions_terminal_detection(self):
        delta = 'data: {"choices":[{"delta":{"content":"partial"}}]}'
        for tail, expected in [
            ("", "意外结束"),
            ('data: {"error":{"message":"upstream failed"}}', "upstream failed"),
            ('data: {"choices":[{"finish_reason":"stop"}]}', None),
            ('data: [DONE]', None),
        ]:
            with self.subTest(tail=tail):
                transport = providers.httpx.MockTransport(lambda request: providers.httpx.Response(
                    200, text=delta + "\n\n" + tail + "\n",
                    headers={"content-type": "text/event-stream"},
                ))
                client = providers.httpx.AsyncClient(transport=transport)
                row = {"base_url": "https://provider.invalid/v1", "api_key": "", "reasoning_configs": "{}",
                       "chat_apis": '{"sample":"chat_completions"}'}
                async def collect():
                    return [event async for event in providers.stream_custom_provider("custom:test:sample", "hello")]

                with patch.object(providers, "custom_provider_for_model", return_value=(row, "sample")), \
                     patch.object(providers.httpx, "AsyncClient", return_value=client):
                    if expected:
                        with self.assertRaisesRegex(RuntimeError, expected):
                            asyncio.run(collect())
                    else:
                        self.assertEqual(asyncio.run(collect())[-1]["type"], "done")

    def test_legacy_chat_stream_http_route_is_removed(self):
        session, _ = app.make_session(self.user_id)
        with TestClient(app.app) as client:
            client.cookies.set(app.SESSION_COOKIE, session)
            response = client.post("/api/chat/stream", json={})
        self.assertEqual(response.status_code, 404)

    def test_sync_chat_http_route_is_removed(self):
        session, _ = app.make_session(self.user_id)
        with TestClient(app.app) as client:
            client.cookies.set(app.SESSION_COOKIE, session)
            response = client.post("/api/chat", json={})
        self.assertEqual(response.status_code, 404)

    def test_legacy_turn_credentials_route_is_removed(self):
        session, _ = app.make_session(self.user_id)
        with TestClient(app.app) as client:
            client.cookies.set(app.SESSION_COOKIE, session)
            self.assertEqual(client.get("/api/direct-chat/turn-credentials").status_code, 404)

    def test_create_job_does_not_revive_concurrent_cancel(self):
        conversation_id = "cancel-race-chat"
        now = int(time.time())
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO conversations(id,user_id,title,mode,chat_model,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (conversation_id, self.user_id, "Chat", "chat", "custom:test-provider:gpt-test", now, now),
            )
            conn.execute("DELETE FROM jobs WHERE conversation_id=?", (conversation_id,))
        session, _ = app.make_session(self.user_id)
        validate = lambda value: value
        original = app.set_job_state
        def cancel_then_set(job_id, *args, **kwargs):
            original(job_id, "cancelled", expected_states={"queued"})
            return original(job_id, *args, **kwargs)
        with patch.object(app, "validate_model_selection", side_effect=validate), patch.object(app, "set_job_state", side_effect=cancel_then_set), patch.object(app, "schedule_persisted_job") as schedule:
            with ChatClient(app.app) as client:
                client.cookies.set(app.SESSION_COOKIE, session)
                response = client.post("/api/jobs", json={
                    "message": "inspect", "mode": "chat", "conversation_id": conversation_id,
                })
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json()["state"], "cancelled")
                schedule.assert_not_called()

    def test_create_job_does_not_emit_queued_after_cancel(self):
        conversation_id = "cancel-event-chat"
        now = int(time.time())
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO conversations(id,user_id,title,mode,chat_model,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (conversation_id, self.user_id, "Chat", "chat", "custom:test-provider:gpt-test", now, now),
            )
            conn.execute("DELETE FROM jobs WHERE conversation_id=?", (conversation_id,))
        session, _ = app.make_session(self.user_id)
        validate = lambda value: value
        original = app.append_job_event
        def cancel_then_append(job_id, *args, **kwargs):
            app.set_job_state(job_id, "cancelled", expected_states={"queued"})
            return original(job_id, *args, **kwargs)
        with patch.object(app, "validate_model_selection", side_effect=validate), patch.object(app, "append_job_event", side_effect=cancel_then_append), patch.object(app, "schedule_persisted_job") as schedule:
            with ChatClient(app.app) as client:
                client.cookies.set(app.SESSION_COOKIE, session)
                response = client.post("/api/jobs", json={
                    "message": "inspect", "mode": "chat", "conversation_id": conversation_id,
                })
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json()["state"], "cancelled")
                self.assertFalse(app.read_job_events(response.json()["id"]))
                schedule.assert_not_called()

    def test_targeted_job_cancel(self):
        conversation_id = "targeted-cancel-chat"
        now = int(time.time())
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO conversations(id,user_id,title,mode,chat_model,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (conversation_id, self.user_id, "Chat", "chat", "custom:test-provider:gpt-test", now, now),
            )
            conn.execute("DELETE FROM jobs WHERE conversation_id=?", (conversation_id,))
        session, _ = app.make_session(self.user_id)
        validate = lambda value: value
        with patch.object(app, "validate_model_selection", side_effect=validate), patch.object(app, "schedule_persisted_job"):
            with ChatClient(app.app) as client:
                client.cookies.set(app.SESSION_COOKIE, session)
                response = client.post("/api/jobs", json={
                    "message": "停止指定任务测试", "mode": "chat", "conversation_id": conversation_id,
                })
                self.assertEqual(response.status_code, 202)
                cancelled_id = response.json()["id"]
                cancelled = client.post(f"/api/jobs/{cancelled_id}/cancel")
                self.assertEqual(cancelled.status_code, 200)
                self.assertEqual(cancelled.json()["state"], "cancelled")
                self.assertIn("cancelled", [item["event"].get("state") for item in app.read_job_events(cancelled_id)])

    def test_persisted_job_worker_records_events_without_browser_lifecycle(self):
        job_id = "worker-job-test"
        now = int(time.time())
        payload = {
            "message": "worker test",
            "conversation_id": self.agent_conversation_id,
            "mode": "agent",
            "planner_model": "codex:gpt-test",
            "executor_model": "codex:gpt-test",
            "harness": "codex",
            "pipeline": "full",
        }
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.execute(
                "INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, self.admin_id, self.agent_conversation_id, "agent", "queued", json.dumps(payload), now, now),
            )

        async def fake_chat_stream(_request_model, _user):
            async def body():
                yield json.loads('{"type":"delta","content":"worker"}\n')
                yield json.loads('{"type":"tool.started","stage":"executor","id":"command-1","tool":"commandExecution","message":"Get-ChildItem E:\\\\agent\\\\work -Force"}\n')
                yield json.loads('{"type":"tool.output","stage":"executor","id":"command-1","content":"actual file output"}\n')
                yield json.loads('{"type":"tool.completed","stage":"executor","id":"command-1","tool":"commandExecution","status":"completed","exit_code":0}\n')
                yield json.loads('{"type":"done"}\n')
            return body()

        with patch.object(app, "prepare_job_events", fake_chat_stream):
            asyncio.run(app.run_persisted_job(job_id))
        self.assertEqual(app.job_row(job_id)["state"], "completed")
        seq = app.append_job_event(job_id, {"type": "tool.output", "content": '\n漢"' * 30000})
        with app.db() as conn:
            stored = conn.execute("SELECT payload_json FROM job_events WHERE job_id=? AND seq=?", (job_id, seq)).fetchone()[0]
        self.assertLessEqual(len(stored.encode("utf-8")), 50000)
        self.assertEqual(json.loads(stored)["type"], "tool.output")
        self.assertTrue(json.loads(stored)["truncated"])
        events = app.read_job_events(job_id)
        self.assertTrue(any(
            item["event"].get("type") == "job.state" and item["event"].get("state") == "running"
            for item in events
        ))
        self.assertTrue(any(item["event"].get("type") == "delta" for item in events))
        event_types = [item["event"].get("type") for item in events]
        self.assertLess(event_types.index("tool.started"), event_types.index("tool.output"))
        self.assertLess(event_types.index("tool.output"), event_types.index("tool.completed"))
        self.assertLess(event_types.index("tool.completed"), event_types.index("done"))
        self.assertEqual(
            next(item["event"] for item in events if item["event"].get("type") == "tool.output")["content"],
            "actual file output",
        )
        self.assertIsNotNone(app.job_row(job_id)["completed_at"])

    def test_persisted_job_closes_stream_when_lease_is_lost(self):
        job_id = "worker-stream-close-test"
        now = int(time.time())
        payload = {
            "message": "worker stream close test",
            "conversation_id": self.agent_conversation_id,
            "mode": "agent",
            "planner_model": "codex:gpt-test",
            "executor_model": "codex:gpt-test",
            "harness": "codex",
        }
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.execute(
                "INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, self.admin_id, self.agent_conversation_id, "agent", "queued", json.dumps(payload), now, now),
            )

        closed = []

        async def body():
            try:
                yield json.loads('{"type":"delta","content":"lease"}\n')
            finally:
                closed.append(True)

        async def fake_chat_stream(_request_model, _user):
            return body()

        with patch.object(app, "prepare_job_events", fake_chat_stream), patch.object(
            app,
            "append_job_event",
            side_effect=[1, None],
        ):
            asyncio.run(app.run_persisted_job(job_id))

        self.assertEqual(closed, [True])
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    def test_persisted_job_worker_wakes_event_stream_when_startup_fails(self):
        job_id = "worker-startup-failure-test"
        now = int(time.time())
        payload = {
            "message": "worker failure test",
            "conversation_id": self.agent_conversation_id,
            "mode": "agent",
            "planner_model": "codex:gpt-test",
            "executor_model": "codex:gpt-test",
            "harness": "codex",
        }
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.execute(
                "INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, self.admin_id, self.agent_conversation_id, "agent", "queued", json.dumps(payload), now, now),
            )

        async def failing_chat_stream(_request_model, _user):
            raise RuntimeError("worker startup failed")

        with patch.object(app, "prepare_job_events", failing_chat_stream):
            asyncio.run(app.run_persisted_job(job_id))
        self.assertEqual(app.job_row(job_id)["state"], "failed")
        self.assertTrue(any(
            item["event"].get("type") == "job.state" and item["event"].get("state") == "failed"
            for item in app.read_job_events(job_id)
        ))

    def test_job_restart_recovery_is_conservative(self):
        prefix = "restart-recovery-"
        queued_id, running_id = [prefix + value for value in ("queued", "running")]
        now = int(time.time())
        payload = {
            "message": "safe lifecycle recovery",
            "conversation_id": self.agent_conversation_id,
            "mode": "chat",
            "chat_model": "codex:gpt-test",
        }
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id LIKE ?", (prefix + "%",))

        with app.db() as conn:
            for job_id, state in ((queued_id, "queued"), (running_id, "running")):
                conn.execute(
                    "INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at,run_token,lease_expires_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (job_id, self.admin_id, self.agent_conversation_id, "chat", state, json.dumps(payload), now, now,
                     "stale-token" if state == "running" else None, now + 60 if state == "running" else None),
                )

        with patch.object(app, "schedule_persisted_job") as schedule:
            asyncio.run(app.recover_jobs_on_startup())
        self.assertIn(queued_id, [call.args[0] for call in schedule.call_args_list])
        queued = app.job_row(queued_id)
        self.assertIsNone(queued["run_token"])
        running = app.job_row(running_id)
        self.assertEqual(running["state"], "failed")
        self.assertEqual(running["recoverable"], 1)
        self.assertIsNone(running["run_token"])
        self.assertTrue(any(item["event"].get("recoverable") for item in app.read_job_events(running_id)))
        self.assertTrue(any("请重新发送" in str(item["event"].get("message")) for item in app.read_job_events(running_id)))
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id LIKE ?", (prefix + "%",))

    def test_job_lease_allows_only_one_worker_and_checkpoint_updates(self):
        job_id = "lease-worker-test"
        now = int(time.time())
        payload = {
            "message": "lease test",
            "conversation_id": self.agent_conversation_id,
            "mode": "agent",
            "planner_model": "codex:gpt-test",
            "executor_model": "codex:gpt-test",
            "harness": "codex",
        }
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.execute(
                "INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, self.admin_id, self.agent_conversation_id, "agent", "queued", json.dumps(payload), now, now),
            )
        first = app.claim_persisted_job(job_id)
        second = app.claim_persisted_job(job_id)
        self.assertTrue(first)
        self.assertIsNone(second)
        seq = app.append_job_event(job_id, {"type": "checkpoint", "message": "one"}, first)
        self.assertEqual(seq, 1)
        self.assertEqual(app.job_row(job_id)["checkpoint_seq"], 1)
        self.assertIsNone(app.append_job_event(job_id, {"type": "stale"}, "wrong-token"))
        app.release_job_lease(job_id, first)

    def test_job_scheduler_deduplicates_active_task(self):
        async def scenario():
            gate = asyncio.Event()

            async def fake_worker(_job_id):
                await gate.wait()

            with patch.object(app, "run_persisted_job", fake_worker):
                first = app.schedule_persisted_job("deduplicated-job")
                second = app.schedule_persisted_job("deduplicated-job")
                self.assertIs(first, second)
                gate.set()
                await first
            app._job_tasks.pop("deduplicated-job", None)

        asyncio.run(scenario())

    def test_job_state_transition_does_not_revive_cancelled_job(self):
        job_id = "terminal-transition-test"
        now = int(time.time())
        payload = {
            "message": "transition test",
            "conversation_id": self.agent_conversation_id,
            "mode": "agent",
            "planner_model": "codex:gpt-test",
            "executor_model": "codex:gpt-test",
            "harness": "codex",
        }
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.execute(
                "INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (job_id, self.admin_id, self.agent_conversation_id, "agent", "queued", json.dumps(payload), now, now),
            )
        token = app.claim_persisted_job(job_id)
        self.assertIsNotNone(token)
        self.assertTrue(app.set_job_state(job_id, "cancelled", expected_states={"queued"}))
        self.assertFalse(app.set_job_state(job_id, "running", run_token=token))
        self.assertFalse(app.set_job_state(job_id, "queued", expected_states={"running"}))
        self.assertEqual(app.job_row(job_id)["state"], "cancelled")

    def test_cancelled_claim_does_not_start_provider(self):
        job_id = "cancelled-claim-test"
        now = int(time.time())
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.execute(
                "INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, self.admin_id, self.agent_conversation_id, "agent", "queued", "{}", now, now),
            )
        claim = app.claim_persisted_job
        def cancel_after_claim(value):
            token = claim(value)
            app.set_job_state(value, "cancelled", expected_states={"queued"})
            return token
        with patch.object(app, "claim_persisted_job", side_effect=cancel_after_claim), patch.object(app, "prepare_job_events") as prepare:
            asyncio.run(app.run_persisted_job(job_id))
            prepare.assert_not_called()
        self.assertEqual(app.job_row(job_id)["state"], "cancelled")

    def test_job_event_notifies_every_listener(self):
        job_id = "multi-listener-test"
        now = int(time.time())
        payload = {
            "message": "listener test",
            "conversation_id": self.agent_conversation_id,
            "mode": "agent",
            "planner_model": "codex:gpt-test",
            "executor_model": "codex:gpt-test",
            "harness": "codex",
        }
        with app.db() as conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.execute(
                "INSERT INTO jobs(id,user_id,conversation_id,mode,state,request_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (job_id, self.admin_id, self.agent_conversation_id, "agent", "queued", json.dumps(payload), now, now),
            )

        async def scenario():
            loop = asyncio.get_running_loop()
            first = asyncio.Event()
            second = asyncio.Event()
            app._job_event_signals[job_id] = {(loop, first), (loop, second)}
            try:
                app.append_job_event(job_id, {"type": "listener-test"})
                await asyncio.sleep(0)
                self.assertTrue(first.is_set())
                self.assertTrue(second.is_set())
            finally:
                app._job_event_signals.pop(job_id, None)

        asyncio.run(scenario())

    def test_secondary_pages_reuse_recent_navigation_data(self):
        pwa = Path(__file__).parent.parent / "pwa"
        for name in ("monitor.html",):
            source = (pwa / name).read_text(encoding="utf-8")
            self.assertIn("fanxin_nav_me_v1", source)
        for name in ("monitor.html",):
            source = (pwa / name).read_text(encoding="utf-8")
            self.assertIn("Date.now()-Number(cached.savedAt)>60_000", source)

if __name__ == "__main__":
    unittest.main(verbosity=2)
