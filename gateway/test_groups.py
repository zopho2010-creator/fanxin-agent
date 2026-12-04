import asyncio
import json
import time
import unittest
from unittest.mock import patch

import test_env  # noqa: F401  (a temporary FANXIN_BASE before app is imported)
import app
import groups as groups_module
import memory as memory_module
import drivers as drivers_module
import test_bots
from test_bots import DEVICE


class GroupTests(unittest.TestCase):
    setUp_bots = test_bots.BotsApiTests.setUp
    bot_by = test_bots.BotsApiTests.bot_by

    def fake_hub(self, *args, **kwargs):
        return test_bots.BotsApiTests.fake_hub(self, *args, **kwargs)

    def setUp(self):
        self.setUp_bots()
        for name, value in (("POLL", 0.02), ("CHAT_POLL", 0.02)):
            original = getattr(drivers_module, name)
            setattr(drivers_module, name, value)
            self.addCleanup(setattr, drivers_module, name, original)
        memory_module.install(self.client.app, self.bots)
        self.groups = groups_module.install(self.client.app, self.bots)
        self.client.__enter__()   # one event loop for the whole test, so rounds keep running between requests
        self.addCleanup(self.client.__exit__, None, None, None)
        items = self.client.get("/api/bots").json()["items"]
        self.deepseek = self.bot_by(items, name="DeepSeek")
        # The setup already gives this user an "Other" Bot (direct, custom:p2, m1); names are unique, so use it.
        self.other = self.bot_by(items, name="Other")
        self.assertEqual((self.other["provider_id"], self.other["model"]), ("custom:p2", "m1"))
        self.codex = self.bot_by(items, harness="codex")
        # API members answer from a script keyed by model; None fails the job.
        self.script = {"custom:p1:m1": [], "custom:p2:m1": []}
        self.prompts = {"custom:p1:m1": [], "custom:p2:m1": []}
        jobs = patch.object(app, "schedule_persisted_job", self.answer_job)
        jobs.start()
        self.addCleanup(jobs.stop)

    def answer_job(self, job_id):
        with app.db() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            request = json.loads(job["request_json"])
            self.prompts[request["chat_model"]].append(request["message"])
            reply = self.script[request["chat_model"]].pop(0) if self.script[request["chat_model"]] else "好的"
            if reply is None:
                conn.execute("UPDATE jobs SET state='failed', error='上游出错' WHERE id=?", (job_id,))
                return
            conn.execute("INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,'ai',?,?)",
                         (job["conversation_id"], reply, int(time.time())))
            conn.execute("UPDATE jobs SET state='completed' WHERE id=?", (job_id,))

    def make_group(self, **extra):
        body = {"name": "写作组", "members": [{"bot_id": self.deepseek["id"], "role": "审稿"},
                                             {"bot_id": self.other["id"], "role": "写初稿"}], **extra}
        response = self.client.post("/api/groups", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def settle(self, group_id, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            detail = self.client.get(f"/api/groups/{group_id}").json()
            if detail["group"]["state"] == "idle" and group_id not in self.groups.tasks:
                return detail
            time.sleep(0.05)
        self.fail("group did not settle: " + json.dumps(self.said(detail), ensure_ascii=False) + str(self.hub_calls[-6:]))

    def said(self, detail):
        return [((m.get("speaker") or {}).get("name") or m["role"], m["state"], m["parts"][0]["text"] if m["parts"] else "")
                for m in detail["messages"]]

    # ------------------------------------------------------------ setup

    def test_create_validates_members_and_roles(self):
        bad = lambda **body: self.client.post("/api/groups", json={"name": "x", **body}).status_code  # noqa: E731
        self.assertEqual(bad(members=[]), 422)
        self.assertEqual(bad(members=[{"bot_id": self.other["id"]}, {"bot_id": self.other["id"]}]), 422)
        self.assertEqual(bad(members=[{"bot_id": self.other["id"]}], coordinator_bot=self.deepseek["id"]), 422)
        self.assertEqual(bad(members=[{"bot_id": "bot_nope"}]), 404)
        group = self.client.post("/api/groups", json={"name": "同名", "members": [
            {"bot_id": self.other["id"], "display_name": "@小助手"}, {"bot_id": self.deepseek["id"], "display_name": "小助手"}]}).json()
        self.assertEqual([m["display_name"] for m in group["members"]], ["小助手", "小助手2"])
        self.client.cookies.set("who", "user")
        self.assertEqual(self.client.get(f"/api/groups/{group['id']}").status_code, 404)
        self.assertEqual(self.client.get("/api/groups").json()["items"], [])
        self.client.cookies.set("who", "admin")
        self.assertEqual([g["id"] for g in self.client.get("/api/groups").json()["items"]], [group["id"]])
        added = self.client.patch(f"/api/groups/{group['id']}/members/{self.other['id']}", json={"display_name": "小助手2"})
        self.assertEqual(added.status_code, 422)
        self.assertEqual(self.client.delete(f"/api/groups/{group['id']}/members/{self.other['id']}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/groups/{group['id']}/members/{self.deepseek['id']}").status_code, 409)

    def test_mentions(self):
        members = [{"bot_id": "a", "display_name": "Codex"}, {"bot_id": "b", "display_name": "Codex 审查"},
                   {"bot_id": "c", "display_name": "写手"}]
        self.assertEqual(groups_module.find_mentions("@写手 先写，然后 @Codex 审查 看看，@Codex 再改", members), ["c", "b", "a"])
        self.assertEqual(groups_module.find_mentions("＠所有人 注意", members, speaker="c"), ["a", "b"])
        self.assertEqual(groups_module.find_mentions("邮件 a@b.com", members), [])

    # ------------------------------------------------------------ rounds

    def test_mentions_hand_over_between_members(self):
        group = self.make_group(default_bot=self.deepseek["id"])
        self.script["custom:p2:m1"] = ["初稿写好了，@DeepSeek 你看看"]
        self.script["custom:p1:m1"] = ["不错，可以发了"]
        posted = self.client.post(f"/api/groups/{group['id']}/messages", json={"text": "@Other 写一首关于秋天的诗"})
        self.assertEqual(posted.json()["speakers"], [self.other["id"]])
        detail = self.settle(group["id"])
        self.assertEqual(self.said(detail), [("user", "done", "@Other 写一首关于秋天的诗"),
                                             ("Other", "done", "初稿写好了，@DeepSeek 你看看"),
                                             ("DeepSeek", "done", "不错，可以发了")])
        self.assertEqual(detail["messages"][1]["mentions"], [self.deepseek["id"]])
        self.assertEqual(detail["group"]["round"]["state"], "done")
        self.assertEqual(detail["group"]["round"]["relays"], 1)
        [first] = self.prompts["custom:p1:m1"]
        for expected in ("【繁星群聊】你在群「写作组」里，名字是「DeepSeek」", "你在群里负责：审稿", "@Other（直接调用 m1）：写初稿",
                         "**用户**：@Other 写一首关于秋天的诗", "**Other**：初稿写好了", "Other @ 了你"):
            self.assertIn(expected, first)
        # Each member's work happens in its own Bot conversation, linked from the group.
        threads = {m["bot_id"]: m["thread_id"] for m in detail["group"]["members"]}
        self.assertEqual(detail["messages"][2]["member_thread"], threads[self.deepseek["id"]])
        self.assertEqual(self.client.get(f"/api/threads/{threads[self.deepseek['id']]}").status_code, 200)

        # Next round: a message without @ goes to the default Bot, which only receives what it has not seen.
        self.script["custom:p1:m1"] = ["收到"]
        self.client.post(f"/api/groups/{group['id']}/messages", json={"text": "标题改成《秋》"})
        self.settle(group["id"])
        second = self.prompts["custom:p1:m1"][1]
        self.assertTrue(second.startswith("【繁星群聊·写作组】你上次发言后的新消息"))
        self.assertIn("**用户**：标题改成《秋》", second)
        self.assertNotIn("初稿写好了", second)
        self.assertNotIn("群成员", second)

    def test_coordinator_assigns_and_sums_up(self):
        group = self.make_group(coordinator_bot=self.deepseek["id"])
        self.script["custom:p1:m1"] = ["@Other 先查一下资料", "汇总：资料齐了"]
        self.script["custom:p2:m1"] = ["资料在这里"]
        self.client.post(f"/api/groups/{group['id']}/messages", json={"text": "做一份旅行计划"})
        detail = self.settle(group["id"])
        self.assertEqual([s[0] for s in self.said(detail)], ["user", "DeepSeek", "Other", "DeepSeek"])
        self.assertIn("你是协调者", self.prompts["custom:p1:m1"][0])
        self.assertIn("成员都回复了，请汇总结果", self.prompts["custom:p1:m1"][1])
        self.assertIn("**Other**：资料在这里", self.prompts["custom:p1:m1"][1])
        self.assertEqual(detail["group"]["round"]["relays"], 2)

    def test_relay_limit_pauses_and_continue_resumes(self):
        group = self.make_group(relay_limit=2)
        self.script["custom:p1:m1"] = ["@Other 你说", "@Other 再说", "@Other 继续"]
        self.script["custom:p2:m1"] = ["@DeepSeek 你说", "@DeepSeek 再说", "好了不说了"]
        self.client.post(f"/api/groups/{group['id']}/messages", json={"text": "@DeepSeek 开始"})
        detail = self.settle(group["id"])
        self.assertEqual(len([m for m in detail["messages"] if m["role"] == "assistant"]), 3)
        self.assertEqual(detail["group"]["round"]["state"], "paused")
        self.assertIn("先暂停", self.said(detail)[-1][2])
        self.assertEqual(self.client.post(f"/api/groups/{group['id']}/messages", json={"text": ""}).status_code, 422)
        resumed = self.client.post(f"/api/groups/{group['id']}/continue")
        self.assertEqual(resumed.json()["speakers"], [self.other["id"]])
        detail = self.settle(group["id"])
        self.assertEqual(self.said(detail)[-1], ("Other", "done", "好了不说了"))
        self.assertEqual(self.client.post(f"/api/groups/{group['id']}/continue").status_code, 409)

    def test_a_failed_member_is_reported_in_the_group(self):
        group = self.make_group()
        self.script["custom:p2:m1"] = [None]
        self.client.post(f"/api/groups/{group['id']}/messages", json={"text": "@Other 写点什么"})
        detail = self.settle(group["id"])
        self.assertEqual(self.said(detail)[-1], ("Other", "error", "Other 没能回复：上游出错"))
        self.assertEqual(detail["group"]["round"]["state"], "done")

    def test_harness_member_replies_through_its_session(self):
        group = self.client.post("/api/groups", json={"name": "代码组", "members": [{"bot_id": self.codex["id"]}]}).json()
        polls = {"n": 0}
        base = self.bridge.hub.side_effect

        def hub(device, method, path, body=None, params=None):
            if method == "GET" and path == "/api/sessions/s2":
                polls["n"] += 1
                thinking = polls["n"] < 3
                requests = {"r9": {"tool": "Bash", "arguments": {"command": "npm test"}}} if polls["n"] == 2 else {}
                return 200, {"session": {**self.session, "id": "s2", "active": True, "thinking": thinking,
                                         "agentState": {"requests": requests}}}
            if method == "GET" and path == "/api/sessions/s2/messages":
                return 200, {"messages": [
                    {"id": "u1", "seq": 1, "createdAt": 1, "content": {"role": "user", "content": {"type": "text", "text": "群消息"}}},
                    {"id": "a1", "seq": 2, "createdAt": 2, "content": {"role": "agent", "content": {"type": "codex", "data": {
                        "type": "message", "message": "测试都过了\n```fanxin-memory\n测试命令是 npm test\n```"}}}}]}
            return base(device, method, path, body, params)

        self.bridge.hub.side_effect = hub
        self.client.post(f"/api/groups/{group['id']}/messages", json={"text": "跑一下测试"})
        detail = self.settle(group["id"])
        reply = detail["messages"][-1]
        self.assertEqual((reply["state"], reply["member_thread"]), ("done", f"h_{DEVICE}_s2"))
        self.assertTrue(reply["parts"][0]["text"].startswith("测试都过了"))
        spawn = [b for m, p, b, _ in self.hub_calls if p.endswith("/spawn")]
        self.assertEqual(len(spawn), 1)
        sent = [b["text"] for m, p, b, _ in self.hub_calls if m == "POST" and p == "/api/sessions/s2/messages"]
        self.assertIn("**用户**：跑一下测试", sent[0])
        # What the agent wrote to shared memory in the group is kept.
        self.assertEqual([m["content"] for m in self.client.get("/api/memory").json()["items"]], ["测试命令是 npm test"])

    def test_stop_ends_the_round(self):
        group = self.make_group()
        gate = {}

        def slow(job_id):  # leave the job running until stopped
            gate["job"] = job_id

        with patch.object(app, "schedule_persisted_job", slow):
            self.client.post(f"/api/groups/{group['id']}/messages", json={"text": "@Other 慢慢写"})
            deadline = time.time() + 5
            while "job" not in gate and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(self.client.get(f"/api/groups/{group['id']}").json()["group"]["state"], "running")
            self.assertEqual(self.client.post(f"/api/groups/{group['id']}/messages", json={"text": "再来"}).status_code, 409)
            self.assertTrue(self.client.post(f"/api/groups/{group['id']}/stop").json()["stopped"])
        detail = self.settle(group["id"])
        self.assertEqual(detail["group"]["round"]["state"], "stopped")
        self.assertEqual([s[1:] for s in self.said(detail)[1:]], [("error", "（已停止）"), ("done", "已停止")])
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT state FROM jobs WHERE id=?", (gate["job"],)).fetchone()["state"], "cancelled")

    def test_events_stream_reports_messages_and_state(self):
        group = self.make_group()
        user = self.bots.user_row(1)

        class Req:
            headers, query_params = {}, {}

            async def is_disconnected(self):
                return False

        async def run():
            stream = await self.groups.events(user, group["id"], Req())
            it = stream.__aiter__()
            first = [await it.__anext__(), await it.__anext__()]
            self.groups.system(group["id"], None, "你好")
            following = await it.__anext__()
            await it.aclose()
            return first, following

        first, following = asyncio.run(run())
        self.assertEqual(first[0], "retry: 3000\n\n")
        self.assertEqual(json.loads(first[1].split("data: ", 1)[1])["type"], "group.state")
        event = json.loads(following.split("data: ", 1)[1])
        self.assertEqual((event["type"], event["message"]["role"], event["message"]["parts"][0]["text"]),
                         ("message.upsert", "system", "你好"))


if __name__ == "__main__":
    unittest.main()
