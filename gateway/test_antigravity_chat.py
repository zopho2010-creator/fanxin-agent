import asyncio
import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

import antigravity_chat as agy


def httpx_response(status, body):
    import httpx
    return httpx.Response(status, json=body)

AVAILABLE = [
    {"modelId": "gemini-4-hydrogen-high", "name": "Gemini 4 Hydrogen (High)"},
    {"modelId": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
    {"modelId": "gemini-4-hydrogen-medium", "name": "Gemini 4 Hydrogen (Medium)"},
    {"modelId": "gemini-3.8-flash-low", "name": "Gemini 3.8 Flash (Low)"},
    {"modelId": "claude-sonnet-4-6", "name": "Claude Sonnet 4.6 (Thinking)"},
    {"modelId": "bad id", "name": "ignored"},
]

# A stand-in ACP agent: answers the handshake, records what Fanxin sent and streams a reply.
FAKE_AGENT = textwrap.dedent("""
    import json, os, sys
    log = open(os.environ["FAKE_LOG"], "a", encoding="utf-8")
    mode = os.environ.get("FAKE_MODE", "ok")
    available = json.loads(os.environ["FAKE_MODELS"])
    def send(message):
        sys.stdout.write(json.dumps(message) + "\\n"); sys.stdout.flush()
    for line in sys.stdin:
        message = json.loads(line)
        log.write(json.dumps(message) + "\\n"); log.flush()
        method, mid = message.get("method"), message.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1", "models": {
                "availableModels": available, "currentModelId": available[0]["modelId"]}}})
        elif method in ("session/set_model", "session/close"):
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "session/prompt":
            if mode == "auth":
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "You are not logged into Antigravity."}})
                continue
            if mode == "die":
                sys.exit(3)
            send({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission", "params": {
                "sessionId": "s1", "toolCall": {"title": "rm -rf /"},
                "options": [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "deny", "kind": "reject_once"}]}})
            reply = json.loads(sys.stdin.readline())
            log.write(json.dumps(reply) + "\\n"); log.flush()
            send({"jsonrpc": "2.0", "id": 901, "method": "fs/read_text_file", "params": {"sessionId": "s1", "path": "/etc/shadow"}})
            log.write(sys.stdin.readline()); log.flush()
            if mode != "silent":
                for text in ["你好", "，世界"]:
                    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s1", "update": {
                        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s1", "update": {
                "sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "hidden"}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {
                "inputTokens": 10, "outputTokens": 4, "totalTokens": 14}}})
""")


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        # Windows keeps the fake agent's log locked for a moment after the process exits.
        self.directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.directory.name)
        self.catalog = root / "models.json"
        self.log = root / "agent.log"
        script = root / "fake_agent.py"
        script.write_text(FAKE_AGENT, encoding="utf-8")
        self.environment = patch.dict(os.environ, {
            "FANXIN_AGY_CATALOG": str(self.catalog),
            "FANXIN_AGY_COMMAND": json.dumps([sys.executable, str(script)]),
            "FANXIN_AGY_WORKDIR": str(root),
            "FAKE_LOG": str(self.log), "FAKE_MODELS": json.dumps(AVAILABLE), "FAKE_MODE": "ok",
        })
        self.environment.start()
        agy.POOL.reset()

    def tearDown(self):
        asyncio.run(agy.shutdown())
        self.environment.stop()
        self.directory.cleanup()

    def sent(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def run_chat(self, model_id="antigravity:gemini-4-hydrogen", **payload):
        async def collect():
            try:
                return [event async for event in agy.stream_antigravity(model_id, {
                    "prompt": "现在几点", "role": "chat", "timeout_seconds": 30, **payload})]
            finally:
                await agy.shutdown()
        return asyncio.run(collect())

    def test_variants_fold_into_models_with_reasoning_levels(self):
        models = {m["slug"]: m for m in agy.group_models(AVAILABLE)}
        self.assertEqual(set(models), {"gemini-4-hydrogen", "gemini-3.8-flash", "claude-sonnet-4-6"})
        self.assertEqual(models["gemini-4-hydrogen"]["levels"], ["low", "medium", "high"])
        self.assertEqual(models["gemini-4-hydrogen"]["default_level"], "medium")
        self.assertEqual(models["gemini-4-hydrogen"]["name"], "Gemini 4 Hydrogen")
        self.assertEqual(models["gemini-3.8-flash"]["default_level"], "low")
        self.assertEqual(models["claude-sonnet-4-6"]["levels"], [])
        agy.update_models(AVAILABLE)
        self.assertEqual(agy.selected_variant("antigravity:gemini-4-hydrogen"), "gemini-4-hydrogen-medium")
        self.assertEqual(agy.selected_variant("antigravity:gemini-4-hydrogen", "high"), "gemini-4-hydrogen-high")
        self.assertEqual(agy.selected_variant("antigravity:claude-sonnet-4-6"), "claude-sonnet-4-6")
        with self.assertRaises(RuntimeError):
            agy.selected_variant("antigravity:gemini-4-hydrogen", "xhigh")
        with self.assertRaises(RuntimeError):
            agy.selected_variant("antigravity:claude-sonnet-4-6", "high")
        with self.assertRaises(RuntimeError):
            agy.selected_variant("antigravity:missing")

    def test_catalog_and_new_chat_default(self):
        self.assertEqual(agy.catalog()[1], [])
        agy.update_models(AVAILABLE)
        providers, models = agy.catalog()
        self.assertEqual(providers[0]["id"], "antigravity")
        self.assertIsNone(providers[0]["new_chat_model_id"])
        self.assertTrue(all(m["execution"] == "gateway-direct" and m["roles"] == ["chat"] for m in models))
        agy.set_new_chat_model("antigravity:gemini-3.8-flash")
        self.assertEqual(agy.catalog()[0][0]["new_chat_model_id"], "antigravity:gemini-3.8-flash")
        with self.assertRaises(ValueError):
            agy.set_new_chat_model("antigravity:missing")
        agy.set_new_chat_model("")
        self.assertIsNone(agy.catalog()[0][0]["new_chat_model_id"])
        self.assertEqual(oct(self.catalog.stat().st_mode & 0o777), "0o600") if os.name != "nt" else None

    def test_stream_sends_history_refuses_tools_and_reports_usage(self):
        agy.update_models(AVAILABLE)
        events = self.run_chat(reasoning_effort="low", messages=[
            {"role": "user", "content": "我叫小明", "images": []},
            {"role": "assistant", "content": "你好小明", "images": []}],
            image_urls=["data:image/png;base64,iVBORw0KGgo=", "https://example.invalid/x.png"])
        kinds = [event["type"] for event in events]
        self.assertEqual(kinds[0], "status")
        self.assertEqual("".join(e["content"] for e in events if e["type"] == "delta"), "你好，世界")
        self.assertNotIn("hidden", json.dumps(events, ensure_ascii=False))
        self.assertEqual(events[-2], {"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14},
                                      "provider": "antigravity", "model_id": "antigravity:gemini-4-hydrogen",
                                      "model": "gemini-4-hydrogen"})
        self.assertEqual(events[-1]["type"], "done")
        sent = self.sent()
        init = next(m for m in sent if m.get("method") == "initialize")
        self.assertEqual(init["params"]["clientCapabilities"], {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False})
        self.assertEqual(next(m for m in sent if m.get("method") == "session/set_model")["params"]["modelId"], "gemini-4-hydrogen-low")
        prompt = next(m for m in sent if m.get("method") == "session/prompt")["params"]["prompt"]
        self.assertIn("用户：我叫小明", prompt[0]["text"])
        self.assertIn("助手：你好小明", prompt[0]["text"])
        self.assertTrue(prompt[0]["text"].endswith("现在几点"))
        self.assertEqual(prompt[1:], [{"type": "image", "mimeType": "image/png", "data": "iVBORw0KGgo="}])
        self.assertIn({"jsonrpc": "2.0", "id": 900, "result": {"outcome": {"outcome": "selected", "optionId": "deny"}}}, sent)
        self.assertEqual(next(m for m in sent if m.get("id") == 901)["error"]["code"], -32601)
        self.assertTrue(any(m.get("method") == "session/close" for m in sent))

    def test_default_model_skips_set_model_and_catalog_self_updates(self):
        agy.update_models(AVAILABLE[:1])
        self.run_chat()  # high is the only level, and already the agent's current model
        self.assertFalse(any(m.get("method") == "session/set_model" for m in self.sent()))
        self.assertEqual(len(agy.catalog()[1]), 3)

    def test_failures_become_safe_messages(self):
        agy.update_models(AVAILABLE)
        for mode, expected in [("auth", "登录已失效"), ("die", "进程已退出"), ("silent", "没有返回文字回复")]:
            with self.subTest(mode=mode), patch.dict(os.environ, {"FAKE_MODE": mode}):
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.run_chat()

    def test_missing_binary_and_unknown_model(self):
        agy.update_models(AVAILABLE)
        with patch.dict(os.environ, {"FANXIN_AGY_COMMAND": json.dumps([str(Path(self.directory.name) / "missing")])}):
            with self.assertRaisesRegex(RuntimeError, "无法启动"):
                self.run_chat()
        with self.assertRaisesRegex(RuntimeError, "不可用"):
            self.run_chat("antigravity:missing")

    def test_refresh_catalog(self):
        async def refresh():
            try:
                await agy.refresh_catalog()
            finally:
                await agy.shutdown()
        asyncio.run(refresh())
        self.assertEqual({m["model"] for m in agy.catalog()[1]}, {"gemini-4-hydrogen", "gemini-3.8-flash", "claude-sonnet-4-6"})

    def test_quota_pools_take_the_lowest_remaining_fraction(self):
        buckets = agy.quota_buckets([
            {"modelId": "gemini-3-flash", "remainingFraction": 0.9862104, "resetTime": "2026-12-05T07:28:58Z"},
            {"modelId": "gemini-2.5-flash", "remainingFraction": 0.99, "resetTime": "2026-12-05T07:00:00Z"},
            {"modelId": "claude-sonnet-4-6", "remainingFraction": 1, "resetTime": "2026-12-05T09:06:08Z"},
            {"modelId": "gpt-oss-120b-medium", "remainingFraction": 0.5},
            {"modelId": "chat_20706", "remainingFraction": 0.1},
            {"modelId": "gemini-x", "remainingFraction": "bad"},
            {"modelId": "gemini-y", "remainingFraction": 2},
        ])
        self.assertEqual([b["id"] for b in buckets], ["agy-gemini", "agy-partner"])
        self.assertEqual(buckets[0]["remainingPercent"], 98.6)
        self.assertEqual(buckets[0]["usedPercent"], 1.4)
        self.assertEqual(buckets[0]["resetsAt"], 1796455738)
        self.assertEqual((buckets[1]["remainingPercent"], buckets[1]["resetsAt"]), (50.0, None))
        self.assertEqual(agy.quota_buckets(None), [])

    def write_login(self, expiry="2099-01-01T00:00:00.123456789+08:00"):
        path = Path(self.directory.name) / "token"
        path.write_text(json.dumps({"auth_method": "oauth", "token": {"access_token": "secret-access", "expiry": expiry}}), encoding="utf-8")
        return path

    def run_quota(self, handler, **env):
        import httpx
        real = httpx.AsyncClient
        agy._quota_cache.update(expires_at=0.0, payload=None)
        with patch.dict(os.environ, env), \
                patch.object(agy.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
            return asyncio.run(agy.quota_status(refresh=True))

    def test_quota_status_reads_tier_and_pools_without_exposing_the_token(self):
        seen = []
        def handler(request):
            seen.append((request.url.path, request.headers["authorization"], json.loads(request.content)))
            if request.url.path.endswith(":loadCodeAssist"):
                return httpx_response(200, {"cloudaicompanionProject": "proj-1", "paidTier": {"name": "Antigravity Starter Quota"}})
            return httpx_response(200, {"buckets": [{"modelId": "gemini-3-flash", "remainingFraction": 0.75, "resetTime": "2026-12-05T07:28:58Z"}]})
        status = self.run_quota(handler, FANXIN_AGY_TOKEN=str(self.write_login()))
        self.assertEqual(status["connection_status"], "connected")
        self.assertEqual(status["plan"], "Antigravity Starter Quota")
        self.assertEqual([b["remainingPercent"] for b in status["buckets"]], [75.0])
        self.assertNotIn("secret-access", json.dumps(status))
        self.assertEqual(seen[0][1], "Bearer secret-access")
        self.assertEqual(seen[1][0], "/v1internal:retrieveUserQuota")
        self.assertEqual(seen[1][2], {"project": "proj-1"})

    def test_quota_status_failures_are_reported_not_raised(self):
        login = str(self.write_login())
        status = self.run_quota(lambda request: httpx_response(401, {}), FANXIN_AGY_TOKEN=login)
        self.assertEqual((status["connection_status"], status["detail"]), ("unavailable", "Antigravity 登录已失效，请重新登录"))
        status = self.run_quota(lambda request: httpx_response(500, {}), FANXIN_AGY_TOKEN=login)
        self.assertEqual(status["detail"], "暂时无法读取 Antigravity 额度")
        status = self.run_quota(lambda request: httpx_response(200, {}), FANXIN_AGY_TOKEN=str(Path(self.directory.name) / "missing"))
        self.assertEqual(status["detail"], "服务器上的 Antigravity 尚未登录")

    def test_expired_login_lets_agy_renew_it_first(self):
        login = self.write_login("2000-01-01T00:00:00Z")
        async def renew():
            login.write_text(json.dumps({"token": {"access_token": "renewed", "expiry": "2099-01-01T00:00:00Z"}}), encoding="utf-8")
        tokens = []
        def handler(request):
            tokens.append(request.headers["authorization"])
            return httpx_response(200, {"cloudaicompanionProject": {"id": "p"}, "buckets": []})
        with patch.object(agy, "refresh_catalog", renew):
            status = self.run_quota(handler, FANXIN_AGY_TOKEN=str(login))
        self.assertEqual(set(tokens), {"Bearer renewed"})
        self.assertEqual(status["detail"], "没有读到额度数据")

    def test_root_command_runs_unprivileged_with_memory_cap(self):
        with patch.dict(os.environ, {"FANXIN_AGY_COMMAND": ""}), \
                patch.object(agy.os, "geteuid", create=True, return_value=0), \
                patch.object(agy.shutil, "which", return_value="/usr/bin/systemd-run"):
            command = agy.agent_command()
        self.assertEqual(command[:3], ["systemd-run", "--quiet", "--scope"])
        self.assertIn("--uid=agy", command)
        self.assertIn("MemoryMax=400M", command)
        self.assertEqual(command[-4:], ["/var/lib/agy/.local/bin/agy", "acp", "--disable-telemetry", "--sandbox"])


if __name__ == "__main__":
    unittest.main()
