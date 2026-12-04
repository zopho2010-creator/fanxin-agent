import time
import unittest

import test_env  # noqa: F401  (a temporary FANXIN_BASE before app is imported)
import app
import handoff as handoff_module
import memory as memory_module
import test_bots
from test_bots import DEVICE

MEMORY_REPLY = """记下了。
```fanxin-memory
标题：部署习惯
范围：全部
类型：偏好
用户只在 Windows 上跑 Agent
```
```fanxin-memory
要记住的内容
```"""

HANDOFF_REPLY = """前端我不熟，交给别人吧。
```fanxin-handoff
目标：DeepSeek
帮我写登录页的文案
```"""


class HandoffMemoryTests(unittest.TestCase):
    setUp_bots = test_bots.BotsApiTests.setUp
    bot_by = test_bots.BotsApiTests.bot_by

    def setUp(self):
        self.setUp_bots()
        self.s1_reply = "好的"
        self.base_hub = self.bridge.hub.side_effect
        self.bridge.hub.side_effect = self.hub
        self.memory = memory_module.install(self.client.app, self.bots)
        self.handoffs = handoff_module.install(self.client.app, self.bots, self.memory)
        items = self.client.get("/api/bots").json()["items"]
        self.deepseek = self.bot_by(items, name="DeepSeek")
        self.codex = self.bot_by(items, harness="codex")

    def fake_hub(self, *args, **kwargs):  # test_bots.BotsApiTests.setUp installs this before setUp swaps in self.hub
        return test_bots.BotsApiTests.fake_hub(self, *args, **kwargs)

    def hub(self, device, method, path, body=None, params=None):
        if method == "GET" and path == "/api/sessions/s1/messages":
            self.hub_calls.append((method, path, body, params))
            return 200, {"messages": [
                {"id": "u1", "seq": 1, "createdAt": 1, "content": {"role": "user", "content": {"type": "text", "text": "修一下"}}},
                {"id": "a1", "seq": 2, "createdAt": 2, "content": {"role": "agent", "content": {"type": "codex", "data": {
                    "type": "message", "message": self.s1_reply}}}}], "page": {"hasMore": False}}
        return self.base_hub(device, method, path, body, params)

    def add_chat_reply(self, text):
        with app.db() as conn:
            return conn.execute("INSERT INTO messages(conversation_id,role,content,created_at) VALUES('conv-a','ai',?,?)",
                                (text, int(time.time()))).lastrowid

    def sent_texts(self):
        return [body["text"] for method, path, body, _ in self.hub_calls if method == "POST" and path.endswith("/messages")]

    # ------------------------------------------------------------ memory

    def test_memory_scopes_search_and_isolation(self):
        post = lambda **body: self.client.post("/api/memory", json=body)  # noqa: E731
        everyone = post(content="回复用中文", kind="preference", pinned=True)
        self.assertEqual(everyone.status_code, 200, everyone.text)
        self.assertTrue(everyone.json()["created"])
        self.assertFalse(post(content="回复用中文 ", kind="preference").json()["created"])  # same text, same scope
        self.assertEqual(post(content="只给 DeepSeek", scope="bot", bot_id=self.deepseek["id"]).status_code, 200)
        folder = post(content="测试用 pytest -q", scope="workspace", bot_id=self.codex["id"])
        self.assertEqual(folder.json()["memory"]["workspace"]["device_id"], DEVICE)
        self.assertEqual(post(content="x", scope="workspace", bot_id=self.deepseek["id"]).status_code, 422)
        self.assertEqual(post(content="  ").status_code, 422)
        self.assertEqual(post(content="x", kind="secret").status_code, 422)

        for_codex = self.client.get("/api/memory", params={"bot_id": self.codex["id"]}).json()["items"]
        self.assertEqual(sorted(m["content"] for m in for_codex), ["回复用中文", "测试用 pytest -q"])
        self.assertEqual([m["content"] for m in self.client.get("/api/memory", params={"q": "pytest"}).json()["items"]],
                         ["测试用 pytest -q"])
        self.assertEqual(self.client.get("/api/memory", params={"q": "%"}).json()["items"], [])
        admin = self.bots.user_row(1)
        block = self.memory.block(admin, self.bots.owned_bot(admin, self.deepseek["id"]))
        self.assertEqual(block["count"], 2)
        self.assertTrue(block["text"].startswith("### 关于用户（所有 Bot 共享）\n- [偏好·置顶] 回复用中文"))
        self.assertIn("### 你自己的记忆\n- [笔记] 只给 DeepSeek", block["text"])

        memory_id = everyone.json()["memory"]["id"]
        patched = self.client.patch(f"/api/memory/{memory_id}", json={"content": "回复用简体中文", "pinned": False})
        self.assertEqual((patched.json()["content"], patched.json()["pinned"]), ("回复用简体中文", False))
        self.client.cookies.set("who", "user")
        self.assertEqual(self.client.get("/api/memory").json()["items"], [])
        self.assertEqual(self.client.get(f"/api/memory/{memory_id}").status_code, 404)
        self.assertEqual(self.client.delete(f"/api/memory/{memory_id}").status_code, 404)
        self.client.cookies.set("who", "admin")
        self.assertEqual(self.client.delete(f"/api/memory/{memory_id}").json(), {"ok": True})
        self.assertEqual(self.client.get(f"/api/memory/{memory_id}").status_code, 404)

    def test_agents_write_memory_in_replies(self):
        message_id = self.add_chat_reply(MEMORY_REPLY)
        self.assertEqual(self.client.get("/api/threads/c_conv-a").status_code, 200)
        self.client.get("/api/threads/c_conv-a")  # reading again saves nothing twice
        [saved] = self.client.get("/api/memory").json()["items"]
        self.assertEqual((saved["title"], saved["kind"], saved["scope"], saved["content"]),
                         ("部署习惯", "preference", "user", "用户只在 Windows 上跑 Agent"))
        self.assertEqual(saved["author"], {"type": "bot", "id": self.deepseek["id"], "name": "DeepSeek"})
        self.assertEqual((saved["source_thread"], saved["source_message"]), ("c_conv-a", f"m{message_id}"))
        # A Harness Bot's reply is read the same way; "本目录" lands on its folder.
        self.s1_reply = "```fanxin-memory\n范围：本目录\n构建命令是 npm run build\n```"
        self.client.get(f"/api/threads/h_{DEVICE}_s1")
        folder = [m for m in self.client.get("/api/memory").json()["items"] if m["scope"] == "workspace"]
        self.assertEqual([m["content"] for m in folder], ["构建命令是 npm run build"])

    def test_remember_a_message(self):
        saved = self.client.post("/api/threads/c_conv-a/remember", json={"message_id": "m2", "title": "招呼"})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual((saved.json()["memory"]["content"], saved.json()["memory"]["author"]), ("你好呀", {"type": "user"}))
        self.assertEqual(self.client.post("/api/threads/c_conv-a/remember", json={"message_id": "m999"}).status_code, 404)
        harness = self.client.post(f"/api/threads/h_{DEVICE}_s1/remember", json={"message_id": "ra1", "scope": "bot"})
        self.assertEqual(harness.json()["memory"]["bot_id"], self.codex["id"])

    # ------------------------------------------------------------ handoffs

    def test_hand_a_chat_to_a_harness_bot_with_context_and_memory(self):
        self.client.post("/api/memory", json={"content": "提交前先跑测试", "scope": "workspace", "bot_id": self.codex["id"]})
        self.client.post("/api/memory", json={"content": "只给 DeepSeek 看", "scope": "bot", "bot_id": self.deepseek["id"]})
        preview = self.client.get("/api/threads/c_conv-a/context").json()
        self.assertIn("你好呀", preview["text"])
        self.assertNotIn("共享记忆", preview["text"])  # no target, no memory section
        done = self.client.post("/api/threads/c_conv-a/handoff", json={"bot_id": self.codex["id"], "note": "照这个思路实现"})
        self.assertEqual(done.status_code, 200, done.text)
        body = done.json()
        self.assertEqual(body["thread_id"], f"h_{DEVICE}_s2")
        self.assertEqual(body["context"]["messages"], 2)
        [text] = self.sent_texts()
        self.assertTrue(text.startswith("【繁星转交】DeepSeek → "))
        for expected in ("照这个思路实现", "### 用户\n你好", "### DeepSeek\n你好呀", "提交前先跑测试", "```fanxin-handoff"):
            self.assertIn(expected, text)
        self.assertNotIn("只给 DeepSeek 看", text)
        incoming = self.client.get(f"/api/threads/h_{DEVICE}_s2/handoffs").json()["incoming"]
        self.assertEqual([(h["state"], h["from_thread"], h["proposed_by"]["type"]) for h in incoming],
                         [("done", "c_conv-a", "user")])
        threads = self.client.get(f"/api/bots/{self.codex['id']}/threads").json()["items"]
        self.assertIn(f"h_{DEVICE}_s2", [t["id"] for t in threads])

    def test_hand_back_into_an_existing_conversation(self):
        self.assertEqual(self.client.post(f"/api/threads/h_{DEVICE}_s1/handoff", json={"thread_id": f"h_{DEVICE}_s1"}).status_code, 422)
        self.assertEqual(self.client.post(f"/api/threads/h_{DEVICE}_s1/handoff",
                                          json={"thread_id": "c_conv-a", "bot_id": self.codex["id"]}).status_code, 422)
        self.assertEqual(self.client.post(f"/api/threads/h_{DEVICE}_s1/handoff", json={}).status_code, 422)
        done = self.client.post(f"/api/threads/h_{DEVICE}_s1/handoff", json={"thread_id": "c_conv-a", "note": "改好了，你看看"})
        self.assertEqual(done.status_code, 200, done.text)
        with app.db() as conn:
            last = conn.execute("SELECT content FROM messages WHERE conversation_id='conv-a' AND role='user' ORDER BY id DESC").fetchone()
        self.assertTrue(last["content"].startswith("【繁星转交】"))
        self.assertIn("### 用户\n修一下", last["content"])
        self.assertIn("E:/projects/fanxin（书房电脑）", last["content"])
        self.assertIn("你看不到这个目录里的文件", last["content"])
        outgoing = self.client.get(f"/api/threads/h_{DEVICE}_s1/handoffs").json()["outgoing"]
        self.assertEqual(outgoing[0]["to_thread"], "c_conv-a")

    def test_agents_propose_handoffs_and_the_user_accepts(self):
        self.s1_reply = HANDOFF_REPLY
        self.client.get(f"/api/threads/h_{DEVICE}_s1")
        self.client.get(f"/api/threads/h_{DEVICE}_s1")
        [proposal] = self.client.get("/api/handoffs", params={"state": "proposed"}).json()["items"]
        self.assertEqual((proposal["to_bot"]["id"], proposal["note"], proposal["proposed_by"]["id"]),
                         (self.deepseek["id"], "帮我写登录页的文案", self.codex["id"]))
        accepted = self.client.post(f"/api/handoffs/{proposal['id']}/accept", json={})
        self.assertEqual(accepted.status_code, 200, accepted.text)
        thread_id = accepted.json()["thread_id"]
        self.assertTrue(thread_id.startswith("c_"))
        self.assertEqual(accepted.json()["handoff"]["state"], "done")
        with app.db() as conn:
            first = conn.execute("SELECT content FROM messages WHERE conversation_id=? AND role='user'", (thread_id[2:],)).fetchone()
        self.assertIn("帮我写登录页的文案", first["content"])
        self.assertEqual(self.client.post(f"/api/handoffs/{proposal['id']}/accept", json={}).status_code, 409)
        self.assertEqual(self.client.post(f"/api/handoffs/{proposal['id']}/dismiss").status_code, 409)
        # An unknown target waits for the user to pick a Bot; it can be dismissed.
        self.s1_reply = "```fanxin-handoff\n目标：不存在的 Bot\n做点别的\n```"
        self.client.get(f"/api/threads/h_{DEVICE}_s1")
        [other] = self.client.get("/api/handoffs", params={"state": "proposed"}).json()["items"]
        self.assertIsNone(other["to_bot"])
        self.assertEqual(self.client.post(f"/api/handoffs/{other['id']}/accept", json={}).status_code, 422)
        self.assertEqual(self.client.get("/api/handoffs", params={"state": "proposed"}).json()["items"][0]["state"], "proposed")
        self.assertEqual(self.client.post(f"/api/handoffs/{other['id']}/dismiss").json()["state"], "dismissed")
        self.client.cookies.set("who", "user")
        self.assertEqual(self.client.post(f"/api/handoffs/{proposal['id']}/dismiss").status_code, 404)

    def test_budget_keeps_the_latest_messages(self):
        for i in range(30):
            self.add_chat_reply(f"第 {i} 条 " + "很长的回答" * 100)
        package = self.client.get("/api/threads/c_conv-a/context", params={"max_chars": 3000}).json()
        self.assertLessEqual(package["stats"]["chars"], 3200)
        self.assertGreater(package["stats"]["omitted"], 0)
        self.assertIn("第 29 条", package["text"])
        self.assertNotIn("第 0 条", package["text"])


class ParserTests(unittest.TestCase):
    def test_memory_and_handoff_blocks(self):
        [memory] = memory_module.parse_blocks(MEMORY_REPLY)
        self.assertEqual(memory, {"title": "部署习惯", "scope": "user", "kind": "preference", "content": "用户只在 Windows 上跑 Agent"})
        self.assertEqual(memory_module.parse_blocks("```fanxin-memory\n范围：本 Bot\n第一行\n标题：不是标题\n```")[0],
                         {"title": None, "scope": "bot", "kind": "note", "content": "第一行\n标题：不是标题"})
        self.assertEqual(handoff_module.parse_blocks(HANDOFF_REPLY), [{"target": "DeepSeek", "task": "帮我写登录页的文案"}])
        self.assertEqual(handoff_module.parse_blocks("```fanxin-handoff\n目标：X\n要它做的事\n```"), [])
        self.assertEqual(handoff_module.parse_blocks("```fanxin-handoff\n只有任务\n```"), [{"target": None, "task": "只有任务"}])


if __name__ == "__main__":
    unittest.main()
