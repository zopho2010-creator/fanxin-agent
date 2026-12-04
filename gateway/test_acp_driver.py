"""The ACP driver (acp_driver.py): Antigravity as a Harness, against a scripted ACP agent."""
import asyncio
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_env  # noqa: F401  (a temporary FANXIN_BASE before app is imported)
import app
import test_bots


class FakeClient:
    """Plays an ACP agent: each prompt runs the next script, which pushes session updates."""

    def __init__(self, scripts):
        self.alive = True
        self.sessions = {}
        self.permission_handlers = {}
        self.scripts = scripts
        self.calls = []
        self.cancelled = asyncio.Event()

    async def request(self, method, params, timeout=120):
        self.calls.append((method, params))
        if method == "session/new":
            return {"sessionId": f"S{len([c for c in self.calls if c[0] == 'session/new'])}", "models": {"currentModelId": "gemini-x"}}
        if method == "session/prompt":
            return await self.scripts.pop(0)(self, params["sessionId"])
        return {}

    async def notify(self, method, params):
        self.calls.append((method, params))
        if method == "session/cancel":
            self.cancelled.set()

    async def push(self, sid, update):
        self.sessions[sid].put_nowait(update)
        await asyncio.sleep(0.01)


class FakePool:
    def __init__(self, client):
        self.client = client
        self.slots = asyncio.Semaphore(2)
        self.active = 0
        self.last_used = 0

    async def get(self):
        return self.client


async def answer(client, sid):
    await client.push(sid, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "想一想"}})
    await client.push(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "你好，"}})
    await client.push(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "我在。"}})
    return {"stopReason": "end_turn"}


async def tool_with_approval(client, sid):
    await client.push(sid, {"sessionUpdate": "tool_call", "toolCallId": "T1", "title": "ls", "kind": "execute",
                            "status": "pending", "rawInput": {"command": "ls"}})
    outcome = await client.permission_handlers[sid]({"sessionId": sid, "toolCall": {"toolCallId": "T1", "kind": "execute", "title": "ls",
                                                                                   "rawInput": {"command": "ls"}},
                                                     "options": [{"optionId": "yes", "kind": "allow_once"},
                                                                 {"optionId": "always", "kind": "allow_always"},
                                                                 {"optionId": "no", "kind": "reject_once"}]})
    client.outcomes.append(outcome)
    if outcome.get("outcome") != "selected":
        return {"stopReason": "cancelled"}
    await client.push(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "T1", "status": "completed",
                            "content": [{"type": "content", "content": {"type": "text", "text": "a.txt"}}]})
    await client.push(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "有一个文件。"}})
    return {"stopReason": "end_turn"}


class AcpDriverTests(unittest.TestCase):
    setUp_bots = test_bots.BotsApiTests.setUp
    bot_by = test_bots.BotsApiTests.bot_by

    def fake_hub(self, *args, **kwargs):
        return test_bots.BotsApiTests.fake_hub(self, *args, **kwargs)

    def setUp(self):
        self.setUp_bots()
        env = patch.dict("os.environ", {"FANXIN_SERVER_HARNESSES": "antigravity"})
        env.start()
        self.addCleanup(env.stop)
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.scripts = []
        self.agent_client = FakeClient(self.scripts)
        self.agent_client.outcomes = []
        agent = SimpleNamespace(POOL=FakePool(self.agent_client), selected_variant=lambda model, effort=None: "gemini-x",
                                update_models=lambda models: False, agy_workdir=lambda: str(Path(self.home.name) / "chat"),
                                agy_home=lambda: self.home.name)
        patcher = patch.object(app, "antigravity_chat", agent)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.agy = self.bot_by(self.client.get("/api/bots").json()["items"], harness="antigravity")

    def wait_idle(self, tid, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            detail = self.client.get(f"/api/threads/{tid}").json()
            dispatching = any(not t.done() for t in self.bots.queue.tasks.values())
            if detail["thread"]["state"] in {"idle", "error"} and not dispatching and not any(m.get("queued") for m in detail["messages"]):
                return detail
            time.sleep(0.05)
        self.fail("the turn did not finish")

    def wait_for(self, check, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.05)
        self.fail("timed out")

    def test_a_text_turn_streams_into_the_log_and_is_kept(self):
        self.assertFalse(self.agy["capabilities"]["approvals"])   # tools are off by default
        self.scripts.append(answer)
        created = self.client.post(f"/api/bots/{self.agy['id']}/threads", json={"text": "你好"})
        self.assertEqual(created.status_code, 200, created.text)
        tid = created.json()["thread_id"]
        self.assertTrue(tid.startswith("t_"))
        detail = self.wait_idle(tid)
        user, reply = detail["messages"]
        self.assertEqual(user["parts"][0]["text"], "你好")
        self.assertEqual([p["type"] for p in reply["parts"]], ["reasoning", "text"])
        self.assertEqual(reply["parts"][1]["text"], "你好，我在。")
        self.assertEqual(detail["thread"]["title"], "你好")
        self.assertFalse(self.agent_client.permission_handlers)
        # The first prompt of a session carries the text-only instruction.
        prompt = next(p for m, p in self.agent_client.calls if m == "session/prompt")
        self.assertIn("不要调用任何工具", prompt["prompt"][0]["text"])
        with app.db() as conn:
            kinds = [r[0] for r in conn.execute("SELECT kind FROM thread_events WHERE thread_id=? ORDER BY id", (tid,))]
            driver = conn.execute("SELECT driver FROM bot_threads WHERE thread_id=?", (tid,)).fetchone()[0]
        self.assertEqual(driver, "a")
        self.assertEqual(kinds[:2], ["thread.state", "message.start"])
        self.assertEqual(kinds[-2:], ["message.done", "thread.state"])
        self.assertEqual(kinds.count("part.delta"), 3)
        # The next message reuses the session and sends only the new text.
        self.scripts.append(answer)
        self.assertEqual(self.client.post(f"/api/threads/{tid}/messages", json={"text": "再说一次"}).status_code, 200)
        self.wait_idle(tid)
        prompts = [p for m, p in self.agent_client.calls if m == "session/prompt"]
        self.assertEqual(prompts[1]["prompt"][0]["text"], "用户的新消息：\n再说一次")
        self.assertEqual(len([c for c in self.agent_client.calls if c[0] == "session/new"]), 1)

    def test_tools_on_shows_tool_cards_and_waits_for_approval(self):
        self.assertEqual(self.client.patch(f"/api/bots/{self.agy['id']}", json={"tools": True}).status_code, 200)
        bot = self.client.get(f"/api/bots/{self.agy['id']}").json()
        bot = bot.get("bot", bot)
        self.assertTrue(bot["capabilities"]["approvals"])
        self.scripts.append(tool_with_approval)
        tid = self.client.post(f"/api/bots/{self.agy['id']}/threads", json={"text": "看看目录"}).json()["thread_id"]
        detail = self.wait_for(lambda: (d := self.client.get(f"/api/threads/{tid}").json())["approvals"] and d)
        self.assertEqual(detail["thread"]["state"], "waiting")
        approval = detail["approvals"][0]
        self.assertEqual((approval["title"], approval["detail"], approval["kind"]), ("想运行命令", "ls", "command"))
        decided = self.client.post(f"/api/threads/{tid}/approvals/{approval['id']}", json={"decision": "allow_once"})
        self.assertEqual(decided.status_code, 200, decided.text)
        self.assertEqual(self.client.post(f"/api/threads/{tid}/approvals/{approval['id']}", json={"decision": "deny"}).status_code, 409)
        detail = self.wait_idle(tid)
        self.assertEqual(self.agent_client.outcomes, [{"outcome": "selected", "optionId": "yes"}])
        tool, text = detail["messages"][-1]["parts"]
        self.assertEqual((tool["type"], tool["status"], tool["output"], tool["acp_kind"]), ("tool", "ok", "a.txt", "execute"))
        self.assertEqual(text["text"], "有一个文件。")
        # With tools on the session works in a folder of the thread's own.
        new = next(p for m, p in self.agent_client.calls if m == "session/new")
        self.assertEqual(Path(new["cwd"]), Path(self.home.name) / "threads" / tid)
        self.assertTrue((Path(self.home.name) / "threads" / tid).is_dir())

    def test_messages_during_a_turn_queue_and_stop_cancels(self):
        self.client.patch(f"/api/bots/{self.agy['id']}", json={"tools": True})
        self.scripts += [tool_with_approval, answer]
        tid = self.client.post(f"/api/bots/{self.agy['id']}/threads", json={"text": "第一条"}).json()["thread_id"]
        self.wait_for(lambda: self.client.get(f"/api/threads/{tid}").json()["approvals"])
        queued = self.client.post(f"/api/threads/{tid}/messages", json={"text": "第二条"}, headers={"X-Request-ID": str(uuid.uuid4())})
        self.assertTrue(queued.json()["queued"])
        self.assertEqual(self.client.post(f"/api/threads/{tid}/stop").json()["stopped"], True)
        detail = self.wait_idle(tid)
        self.assertEqual(self.agent_client.outcomes, [{"outcome": "cancelled"}])
        texts = [m["parts"][0]["text"] for m in detail["messages"] if m["role"] == "user"]
        self.assertEqual(texts, ["第一条", "第二条"])
        self.assertEqual(detail["messages"][-1]["parts"][-1]["text"], "你好，我在。")

    def test_run_turn_gives_groups_the_reply(self):
        import thread_queue
        self.scripts.append(answer)
        user = self.bots.user_row(1)
        bot = self.bots.owned_bot(user, self.agy["id"])
        reports = []

        async def turn():
            return await self.bots.driver_for_bot(bot).run_turn(user, bot, None, "群里问一句", "群聊：测试",
                                                                thread_queue.background_request(user), lambda **kw: reports.append(kw))
        reply, tid, messages = self.client.portal.call(turn)
        self.assertEqual(reply, "你好，我在。")
        self.assertEqual(reports[0], {"thread": tid})
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])


class ChatOnlyDeploymentTests(unittest.TestCase):
    setUp_bots = test_bots.BotsApiTests.setUp
    bot_by = test_bots.BotsApiTests.bot_by

    def fake_hub(self, *args, **kwargs):
        return test_bots.BotsApiTests.fake_hub(self, *args, **kwargs)

    def setUp(self):
        self.setUp_bots()

    def test_without_the_setting_antigravity_stays_a_chat(self):
        with patch.dict("os.environ", {"FANXIN_SERVER_HARNESSES": ""}):
            agy = self.bot_by(self.client.get("/api/bots").json()["items"], harness="antigravity")
            self.assertFalse(agy["tool_switch"])
            self.assertFalse(agy["capabilities"]["approvals"])
            self.assertEqual(self.client.patch(f"/api/bots/{agy['id']}", json={"tools": True}).status_code, 422)
            bot = self.bots.owned_bot(self.bots.user_row(1), agy["id"])
            self.assertEqual(self.bots.driver_for_bot(bot).kind, "c")   # new threads use the Chat jobs, as before


if __name__ == "__main__":
    unittest.main()
