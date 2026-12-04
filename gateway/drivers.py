"""Thread drivers: the one contract every Bot runs behind (docs/runtime-architecture.md).

A Bot is a profile (name, card, defaults, memory). What actually carries a conversation is a driver,
and the rest of the Gateway (Bots, groups, handoff, memory, notifier) only talks to the contract below:

    capabilities, list_items, detail, messages, options, create_thread, send, stop, approve,
    update, upload, git_changes, git_diff, queued_action, events

Which driver a thread uses is recorded with the thread (bot_threads.driver / native / device_id), so thread
ids are opaque. The Jobs and Hub drivers keep their historical id formats ("c_<conversation>",
"h_<device>_<session>") because finding conversations and sessions started elsewhere relies on them.

    JobsDriver  "c_"  The Gateway runs the turn itself through its Chat jobs: direct API Bots and the
                      server's own subscription chats (Antigravity over ACP, ChatGPT).
    HubDriver   "h_"  The turn runs on a paired machine through the HAPI Hub (Claude Code, Codex, ...).

A driver that cannot do something (a Jobs thread has no Git changes) raises the same HTTP error the
route used to, and says so in `capabilities`, so the UI greys the control out instead of failing.
"""
import asyncio
import base64
import binascii
import contextlib
import json
import logging
import re
import time
import uuid
from typing import NamedTuple

import httpx
from fastapi import HTTPException

import bot_events as ev
import hapi_bridge

log = logging.getLogger("fanxin.drivers")

SERVER = "server"
# Read-only permission mode used when a Harness Bot is set to "no tools".
NO_TOOLS_MODE = {"claude": "plan", "codex": "read-only", "agy": "plan"}
# Harnesses whose approvals carry an explicit decision, so "allow for this conversation" works
# (Codex natively; ACP Harnesses map it to their allow-always option).
SESSION_APPROVAL_HARNESSES = {"codex", "agy", "dsh"}
STEER_HARNESSES = {"claude", "codex"}
CHAT_TIMEOUT = 30 * 60
HARNESS_TIMEOUT = 2 * 60 * 60
POLL = 2.0          # seconds between checks on a Hub member's session
CHAT_POLL = 1.0     # seconds between checks on a job


class Ref(NamedTuple):
    """Where a thread lives: the driver kind, its native id, and (Hub threads) the device."""
    kind: str
    ident: str
    device_id: str | None


def now():
    return int(time.time())


class Driver:
    """Base contract. `b` is the Bots service that owns the database and the Hub access."""
    kind = ""
    window = 100

    def __init__(self, bots):
        self.b = bots

    # -- what the driver can do ------------------------------------------------------------
    def capabilities(self, bot, device=None):
        raise NotImplementedError

    # -- reading ---------------------------------------------------------------------------
    async def list_items(self, user, bot, bound_rows):
        raise NotImplementedError

    async def detail(self, user, tid, ref, bot, bound):
        raise NotImplementedError

    async def messages(self, user, ref, bot, before=None, limit=50):
        """(messages, next_cursor)."""
        raise NotImplementedError

    async def options(self, user, bot, ref=None):
        raise NotImplementedError

    # How the thread's events reach the unified log (thread_log.py):
    needs_pump = False      # True: the driver's events come from elsewhere and a pump copies them into the log
    replay_turn = False     # True: a fresh page replays the running turn from the log (its message is not stored yet)
    announce_state = False  # True: a fresh page gets the last known thread state first
    native_queue = False    # True: the backend queues messages sent while a turn runs (else the Gateway does)

    async def check(self, user, ref, bot):
        """Fail before a page subscribes when the thread cannot be watched at all."""

    async def active_turn(self, user, ref):
        """Key of the turn running now (the log's `turn` column), or None."""
        return None

    async def busy(self, user, ref):
        return await self.active_turn(user, ref) is not None

    async def source(self, user, tid, ref, bot, native, stopped):
        """Pumped drivers: yield (event, native cursor, turn key) from `native` on, until `stopped()` is true."""
        raise NotImplementedError

    # -- writing ---------------------------------------------------------------------------
    async def create_thread(self, user, bot, req, request):
        raise NotImplementedError

    async def send(self, user, tid, ref, bot, req, request):
        raise NotImplementedError

    async def stop(self, user, tid, ref, bot, request):
        raise NotImplementedError

    async def update(self, user, tid, ref, bot, req, request):
        raise NotImplementedError

    async def run_turn(self, user, bot, tid, text, title, request, report):
        """Send `text` into the Bot's thread (starting one titled `title` the first time), wait for the reply and
        return (reply text, thread id, messages). `report(thread=..., state=...)` tells the caller what is
        happening meanwhile. This is how a group, a handoff or any other caller makes a Bot take one turn,
        without knowing how the Bot runs."""
        raise NotImplementedError

    # -- optional features (default: the thread has none) ----------------------------------
    async def approve(self, user, tid, ref, bot, aid, req, request):
        raise HTTPException(404, "这个对话没有待确认的操作")

    async def upload(self, user, tid, ref, bot, req, request):
        """Keep a file on the server for the next message (Chat-style conversations); returns the attachment to send."""
        try:
            raw = base64.b64decode(req.content, validate=True)
        except (ValueError, TypeError):
            raise HTTPException(422, "文件内容无法读取") from None
        try:
            saved = await asyncio.to_thread(self.b.g.save_upload, user["id"], req.filename, req.mimeType, raw)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return {"attachment": {"id": str(uuid.uuid4()), "filename": saved["name"], "mimeType": req.mimeType[:255],
                               "size": saved["size"], "url": saved["url"], "kind": saved["kind"]}}

    @staticmethod
    def inline_uploads(user, req):
        """Chat-style drivers take files as links in the message text and images as image_urls (as before)."""
        mine = f"/api/uploads/{user['id']}/"
        uploads = [a for a in req.attachments or [] if isinstance(a, dict) and isinstance(a.get("url"), str) and a["url"].startswith(mine)]
        if not uploads:
            return req
        images, links = list(req.image_urls or []), []
        for item in uploads:
            if item.get("kind") == "image":
                images.append(item["url"])
                links.append(f"![图片]({item['url']})")
            else:
                name = str(item.get("filename") or "附件").replace("[", "").replace("]", "")
                links.append(f"[附件：{name}]({item['url']})")
        text = "\n\n".join(x for x in ((req.text or "").strip(), "\n".join(links)) if x)
        return req.model_copy(update={"text": text, "image_urls": images, "attachments": []})

    async def git_changes(self, user, tid, ref, bot):
        raise HTTPException(404, "Chat 对话没有文件改动")

    async def git_diff(self, user, tid, ref, bot, path, staged):
        raise HTTPException(404, "Chat 对话没有文件改动")

    async def read_file(self, user, tid, ref, bot, path):
        """(bytes, size) of a file in the thread's folder, for preview and download."""
        raise HTTPException(404, "这个对话没有可以读取的文件夹")

    async def queued_action(self, user, tid, ref, bot, local_id, action, request):
        raise HTTPException(404, "这条消息不在排队")


# ============================================================================================
# Jobs: the Gateway runs the turn (direct API, Antigravity over ACP, ChatGPT subscription)
# ============================================================================================

class JobsDriver(Driver):
    kind = "c"
    window = 200   # messages read when a message is looked up by id

    def capabilities(self, bot, device=None):
        return {"attachments": True, "host_uploads": False, "citations": False, "stop": True, "steer": False, "queue": True,
                "approvals": False, "approval_scopes": [], "git_changes": False, "files": False, "change_model": True,
                "change_effort": True, "change_permission": False, "import_history": False,
                "api_credentials": False}

    # -- reading ---------------------------------------------------------------------------
    def thread_public(self, row, bound, active_job=None):
        updated = int(row["updated_at"] or 0)
        return {"id": bound["thread_id"], "bot_id": bound["bot_id"], "title": row["title"],
                "state": ev.chat_state(row["status"], active_job["state"] if active_job else None),
                "preview": ev.plain_preview(row["preview"]) if "preview" in row.keys() else None,
                "updated_at": updated * 1000, "pinned": bool(bound["pinned"]),
                "unread": bool(updated and (bound["last_read_at"] or 0) < updated),
                "readonly": False, "model": row["chat_model"], "effort": row["reasoning_effort"],
                "active_job_id": active_job["id"] if active_job else None, "pending_approvals": 0}

    async def list_items(self, user, bot, bound_rows):
        b = self.b
        mine = [r for r in bound_rows if r["driver"] == self.kind]
        chat_ids = [r["native"] for r in mine]
        if not chat_ids:
            return []
        by_native = {r["native"]: r for r in mine}
        with b.db() as conn:
            marks = ",".join("?" * len(chat_ids))
            rows = conn.execute(f"""SELECT c.id, c.title, c.chat_model, c.reasoning_effort, COALESCE(c.status,'idle') AS status,
                    c.updated_at, (SELECT content FROM messages WHERE conversation_id=c.id ORDER BY id DESC LIMIT 1) AS preview
                    FROM conversations c WHERE c.user_id=? AND c.id IN ({marks})""", (user["id"], *chat_ids)).fetchall()
            jobs = {j["conversation_id"]: j for j in conn.execute(
                f"SELECT id, conversation_id, state FROM jobs WHERE user_id=? AND state IN ('queued','running') AND conversation_id IN ({marks})",
                (user["id"], *chat_ids))}
        return [self.thread_public(r, by_native[r["id"]], jobs.get(r["id"])) for r in rows]

    def chat_messages(self, user, conversation_id, before=None, limit=50):
        b = self.b
        before_id = None
        if before:
            if not re.fullmatch(r"m\d+", before):
                raise HTTPException(400, "Invalid cursor")
            before_id = int(before[1:])
        with b.db() as conn:
            if not b.g.owned_conversation(conn, conversation_id, user["id"]):
                raise HTTPException(404, "Thread not found")
            rows = conn.execute(
                "SELECT id, role, content, created_at FROM messages WHERE conversation_id=? "
                + ("AND id<? " if before_id else "") + "ORDER BY id DESC LIMIT ?",
                (conversation_id, *((before_id,) if before_id else ()), limit + 1)).fetchall()
        more = len(rows) > limit
        rows = list(reversed(rows[:limit]))
        messages = [ev.chat_message(r) for r in rows]
        return messages, (messages[0]["id"] if more and messages else None)

    async def messages(self, user, ref, bot, before=None, limit=50):
        return self.chat_messages(user, ref.ident, before, limit)

    async def detail(self, user, tid, ref, bot, bound):
        b = self.b
        with b.db() as conn:
            row = conn.execute("""SELECT id, title, chat_model, reasoning_effort, COALESCE(status,'idle') AS status, updated_at
                FROM conversations WHERE id=? AND user_id=?""", (ref.ident, user["id"])).fetchone()
            job = conn.execute("SELECT id, state FROM jobs WHERE conversation_id=? AND user_id=? AND state IN ('queued','running') "
                               "ORDER BY created_at DESC LIMIT 1", (ref.ident, user["id"])).fetchone()
        if not row:
            raise HTTPException(404, "Thread not found")
        messages, cursor = self.chat_messages(user, ref.ident)
        await b.observe(user, tid, bot, messages)
        return {"thread": self.thread_public(row, bound, job), "bot": b.bot_public(bot),
                "messages": messages, "next_cursor": cursor, "approvals": []}

    def levels(self, model_id):
        """Reasoning levels a Chat model accepts (same sources as the Chat page's validation)."""
        g = self.b.g
        try:
            if g.chatgpt_plan.is_plan_model(model_id):
                return list(g.chatgpt_plan.model_reasoning_levels(g.chatgpt_plan.selected_model(model_id)))
            if g.antigravity_chat.is_agy_model(model_id):
                return list(g.antigravity_chat.model_reasoning_levels(model_id))
            if str(model_id or "").startswith("custom:"):
                row, name = g.custom_provider_for_model(model_id)
                return list(g.providers.provider_reasoning_config(row, name)["levels"]) if row else []
        except Exception:  # A model that has gone away simply offers no levels.
            return []
        return []

    async def options(self, user, bot, ref=None):
        b = self.b
        if bot["runtime"] == "direct":
            ids = [f"{bot['provider_id']}:{m}" for m in b.provider_models(bot["provider_id"])]
        else:
            ids = b.server_models(bot["harness"])
        names = {m["id"]: m.get("name") or m.get("label") for m in b.catalog()["models"]}
        models = [{"id": m, "label": names.get(m) or m.split(":")[-1], "efforts": self.levels(m)}
                  for m in ids if b.model_allowed(user, m)]
        current = {"model": b.chat_model(bot), "effort": bot["default_effort"] or "", "permission": None}
        if ref is not None:
            with b.db() as conn:
                row = conn.execute("SELECT chat_model, reasoning_effort FROM conversations WHERE id=? AND user_id=?",
                                   (ref.ident, user["id"])).fetchone()
            if row:
                current.update(model=b.g.chatgpt_plan.normalize_model_id(row["chat_model"]) or current["model"],
                               effort=row["reasoning_effort"] or "")
        return {"models": models, "permissions": [], "current": current}

    needs_pump = True
    replay_turn = True

    async def active_turn(self, user, ref):
        def read():
            with self.b.db() as conn:
                row = conn.execute("SELECT id FROM jobs WHERE conversation_id=? AND user_id=? AND state IN ('queued','running') "
                                   "ORDER BY created_at DESC LIMIT 1", (ref.ident, user["id"])).fetchone()
            return row["id"] if row else None
        return await asyncio.to_thread(read)

    async def source(self, user, tid, ref, bot, native, stopped):
        """The conversation's jobs, one after another. Native cursor "<job id>:<seq>"; the turn is the job.

        Without a cursor it starts at the running job (from its first event) or after the latest one.
        """
        b = self.b
        g = b.g
        conversation_id = ref.ident
        job_id, seq = None, 0
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}:\d{1,12}", native or ""):
            job_id, seq = native.split(":")[0], int(native.split(":")[1])

        def latest_job():
            with b.db() as conn:
                return conn.execute("SELECT id, state FROM jobs WHERE conversation_id=? AND user_id=? "
                                    "ORDER BY created_at DESC, rowid DESC LIMIT 1", (conversation_id, user["id"])).fetchone()

        def final_answer_id():
            with b.db() as conn:
                row = conn.execute("SELECT id FROM messages WHERE conversation_id=? AND role='ai' ORDER BY id DESC LIMIT 1",
                                   (conversation_id,)).fetchone()
            return f"m{row['id']}" if row else None

        def own_job(candidate):
            with b.db() as conn:
                return conn.execute("SELECT 1 FROM jobs WHERE id=? AND conversation_id=? AND user_id=?",
                                    (candidate, conversation_id, user["id"])).fetchone() is not None

        if job_id is not None and not await asyncio.to_thread(own_job, job_id):
            job_id, seq = None, 0  # The cursor must name a job of this thread.
        if job_id is None:
            job = await asyncio.to_thread(latest_job)
            if job:
                job_id, seq = job["id"], (0 if job["state"] in {"queued", "running"} else 1 << 40)
        while not await stopped():
            if job_id:
                events = await asyncio.to_thread(g.read_job_events, job_id, seq)
                for item in events:
                    seq = item["id"]
                    for out in ev.chat_job_event(job_id, item["event"]):
                        if out["type"] == "message.done":
                            out["final_id"] = await asyncio.to_thread(final_answer_id)
                            if bot is not None:
                                messages, _ = await asyncio.to_thread(self.chat_messages, user, conversation_id)
                                await b.observe(user, tid, bot, messages)
                        out["event_at"] = int(item["created_at"]) * 1000
                        yield out, f"{job_id}:{seq}", job_id
                if events:
                    continue
            job = await asyncio.to_thread(latest_job)
            if job and job["id"] != job_id:
                job_id, seq = job["id"], 0
                continue
            signal = asyncio.Event()
            listener = (asyncio.get_running_loop(), signal)
            watched = job_id
            if watched:
                g._job_event_signals.setdefault(watched, set()).add(listener)
            try:
                await asyncio.wait_for(signal.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass
            finally:
                listeners = g._job_event_signals.get(watched) if watched else None
                if listeners:
                    listeners.discard(listener)
                    if not listeners:
                        g._job_event_signals.pop(watched, None)

    # -- writing ---------------------------------------------------------------------------
    async def create_thread(self, user, bot, req, request):
        b = self.b
        req = self.inline_uploads(user, req)
        text = (req.text or "").strip()
        model = b.chat_model(bot, req.model)
        if not model:
            raise HTTPException(422, "请先为这个 Bot 选择模型")
        effort = req.effort if req.effort is not None else bot["default_effort"]
        if text or req.image_urls:
            response = await b.g.create_job(b.g.JobCreate(
                message=text, conversation_id=None, chat_model=model, reasoning_effort=effort,
                image_urls=req.image_urls), request)
            data = b.decode(response)
            conversation_id = data["conversation_id"]
        else:
            response = b.g.create_conversation(b.g.ConversationCreate(
                title=(req.title or "新对话"), chat_model=model, reasoning_effort=effort), request)
            data = b.decode(response)
            conversation_id = data["id"]
        tid = "c_" + conversation_id
        ref = Ref(self.kind, conversation_id, None)
        if req.title and (text or req.image_urls):
            with b.db() as conn:
                conn.execute("UPDATE conversations SET title=? WHERE id=? AND user_id=?",
                             (req.title.strip()[:100], conversation_id, user["id"]))
        b.bind(user, bot, tid, ref=ref)
        return {"thread_id": tid, "job": data if "conversation_id" in data else None}

    async def send(self, user, tid, ref, bot, req, request):
        b = self.b
        req = self.inline_uploads(user, req)
        text = (req.text or "").strip()
        response = await b.g.create_job(b.g.JobCreate(
            message=text, conversation_id=ref.ident, image_urls=req.image_urls), request)
        return {"job": b.decode(response)}

    async def stop(self, user, tid, ref, bot, request):
        b = self.b
        with b.db() as conn:
            job = conn.execute("SELECT id FROM jobs WHERE conversation_id=? AND user_id=? AND state IN ('queued','running') "
                               "ORDER BY created_at DESC LIMIT 1", (ref.ident, user["id"])).fetchone()
        if not job:
            return {"stopped": False}
        return {"stopped": True, "job": b.decode(await b.g.cancel_job(job["id"], request))}

    async def run_turn(self, user, bot, tid, text, title, request, report):
        b = self.b
        if tid:
            conversation = b.thread_ref(user, tid).ident
            with b.db() as conn:
                before = conn.execute("SELECT COALESCE(MAX(id),0) FROM messages WHERE conversation_id=?", (conversation,)).fetchone()[0]
            job = (await b.send(user, tid, b.message_body(text), request))["job"]
        else:
            before = 0
            created = await b.create_thread(user, bot, b.thread_body(text, title), request)
            tid, job = created["thread_id"], created["job"]
            conversation = b.thread_ref(user, tid).ident
        report(thread=tid)
        reply = await self.wait_job(user, conversation, job["id"], before)
        messages, _ = self.chat_messages(user, conversation)
        return reply, tid, messages

    async def wait_job(self, user, conversation_id, job_id, before):
        b = self.b
        deadline = time.monotonic() + CHAT_TIMEOUT
        while True:
            with b.db() as conn:
                job = conn.execute("SELECT state, error FROM jobs WHERE id=? AND user_id=?", (job_id, user["id"])).fetchone()
            if job is None:
                raise HTTPException(404, "任务不见了")
            if job["state"] in {"completed", "failed", "cancelled"}:
                break
            if time.monotonic() > deadline:
                raise HTTPException(504, "等了太久没有回复")
            await asyncio.sleep(CHAT_POLL)
        with b.db() as conn:
            rows = conn.execute("SELECT content FROM messages WHERE conversation_id=? AND id>? AND role='ai' ORDER BY id",
                                (conversation_id, before)).fetchall()
        text = "\n\n".join(r["content"] for r in rows if r["content"])
        if job["state"] == "cancelled":
            raise HTTPException(409, "任务已停止")
        if job["state"] == "failed":
            # The job runner also saves its failure as a reply ("任务失败：…"); callers show it as an error.
            raise HTTPException(502, re.sub(r"^任务失败[:：]\s*", "", job["error"] or text or "任务失败")[:300])
        return text

    async def update(self, user, tid, ref, bot, req, request):
        b = self.b
        fields = req.model_fields_set
        changes = {}
        if "title" in fields and req.title is not None:
            changes["title"] = req.title
        if "model" in fields and req.model:
            changes["chat_model"] = req.model
        if "effort" in fields:
            changes["reasoning_effort"] = req.effort or ""
        if changes:
            b.decode(b.g.update_conversation(ref.ident, b.g.ConversationUpdate(**changes), request))
        if "permission" in fields:
            raise HTTPException(422, "这个对话没有权限模式")
        return {"ok": True}


# ============================================================================================
# Hub: the turn runs on a paired machine through HAPI
# ============================================================================================

class HubDriver(Driver):
    kind = "h"
    window = 100

    def capabilities(self, bot, device=None):
        b = self.b
        harness = bot["harness"]
        execute = device is not None and device["access"] == "execute"
        return {
            "attachments": execute, "host_uploads": True, "citations": False, "stop": True,
            "steer": harness in STEER_HARNESSES, "queue": True,
            "approvals": bool(bot["tools"]),
            "approval_scopes": ["once", "thread"] if harness in SESSION_APPROVAL_HARNESSES else ["once"],
            "git_changes": bool(bot["workspace_id"]) and execute,
            "files": bool(bot["workspace_id"]) and execute,
            "change_model": harness in hapi_bridge.AGENTS,
            "change_effort": harness in {"claude", "codex"},
            "change_permission": harness in hapi_bridge.PERMISSION_MODES and bool(bot["tools"]),
            "import_history": harness == "codex" or harness in hapi_bridge.HISTORY_AGENTS,
            "api_credentials": device is not None and b.supports_spawn_env(device),
        }

    # -- reading ---------------------------------------------------------------------------
    def thread_public(self, tid, bound, session=None):
        meta = (session or {}).get("metadata") or {}
        summary = meta.get("summary") if isinstance(meta.get("summary"), dict) else {}
        updated = ev.ms((session or {}).get("updatedAt")) or (bound["updated_at"] or 0) * 1000
        pending = len(((session or {}).get("agentState") or {}).get("requests") or {})
        return {"id": tid, "bot_id": bound["bot_id"],
                "title": bound["title"] or summary.get("text") or meta.get("name") or "未命名会话",
                "state": ev.hapi_state(session) if session else "idle",
                "preview": None, "updated_at": updated, "pinned": bool(bound["pinned"]),
                "unread": bool(updated and (bound["last_read_at"] or 0) * 1000 < updated),
                # A hint for the list; the thread detail reports the bridge's authoritative value.
                "readonly": bool(session) and not session.get("active") and meta.get("startedBy") != "runner",
                "online": session is not None, "model": meta.get("model"), "effort": None,
                "active_job_id": None, "pending_approvals": pending}

    async def list_items(self, user, bot, bound_rows):
        b = self.b
        mine = [r for r in bound_rows if r["driver"] == self.kind]
        if not mine:
            return []
        device = b.device_or_none(bot["device_id"])
        sessions = {s.get("id"): s for s in (await b.device_sessions(user, device) or [])} if device else {}
        return [self.thread_public(r["thread_id"], r, sessions.get(r["native"])) for r in mine]

    async def harness_messages(self, user, device, sid, before=None, limit=100):
        params = {"limit": str(limit)}
        if before:
            match = re.fullmatch(r"(\d+):(\d+)", before)
            if not match:
                raise HTTPException(400, "Invalid cursor")
            params.update(beforeSeq=match[1], beforeAt=match[2])
        data = await self.b.hapi(user, device, "GET", f"sessions/{sid}/messages", params)
        page = data.get("page") or {}
        messages = ev.hapi_messages(data.get("messages") or [])
        cursor = (f"{page['nextBeforeSeq']}:{page.get('nextBeforeAt') or 0}"
                  if page.get("hasMore") and page.get("nextBeforeSeq") is not None else None)
        return messages, cursor, data

    async def messages(self, user, ref, bot, before=None, limit=100):
        device = self.b.device_for(user, ref.device_id, bot["harness"])
        messages, cursor, _ = await self.harness_messages(user, device, ref.ident, before, limit)
        return messages, cursor

    async def detail(self, user, tid, ref, bot, bound):
        b = self.b
        device = b.device_for(user, ref.device_id, bot["harness"])
        detail = await b.hapi(user, device, "GET", f"sessions/{ref.ident}")
        session = detail.get("session") or {}
        messages, cursor, _ = await self.harness_messages(user, device, ref.ident)
        await b.observe(user, tid, bot, messages)
        thread = self.thread_public(tid, bound, session)
        fanxin = detail.get("fanxin") or {}
        thread["readonly"] = not fanxin.get("writable") and not fanxin.get("resumable")
        thread["resumable"] = bool(fanxin.get("resumable"))
        return {"thread": thread, "bot": b.bot_public(bot), "messages": messages, "next_cursor": cursor,
                "approvals": ev.approval_parts(session.get("agentState"), fanxin.get("requests"))}

    async def models(self, user, device, harness):
        """The machine's native model catalog for a Harness, as {id, label, efforts}."""
        if harness not in hapi_bridge.AGENTS or not device or not device["machine_id"]:
            return []
        try:
            data = await asyncio.wait_for(self.b.hapi(user, device, "GET", f"machines/{device['machine_id']}/{harness}-models"), 10)
        except (HTTPException, asyncio.TimeoutError, httpx.HTTPError):
            return []
        if not isinstance(data, dict) or data.get("success") is False:
            return []
        raw = ([{"id": m.get("modelId"), "displayName": m.get("name")} for m in data.get("availableModels") or [] if isinstance(m, dict)]
               if harness in {"dsh", "agy"} else data.get("models") or [])
        models = []
        for m in raw:
            if not isinstance(m, dict) or not isinstance(m.get("id"), str):
                continue
            efforts = ([e for e in m.get("supportedReasoningEfforts") or [] if isinstance(e, str)] if harness == "codex"
                       else list(hapi_bridge.CLAUDE_EFFORTS) if harness == "claude" else [])
            models.append({"id": m["id"], "label": m.get("displayName") or m["id"], "efforts": efforts})
        return models

    async def options(self, user, bot, ref=None):
        b = self.b
        device = b.device_or_none((ref.device_id if ref else None) or bot["device_id"])
        if bot["auth_type"] == "api":
            # An API Bot runs that API's models, not what the machine's own sign-in offers.
            efforts = list(hapi_bridge.CLAUDE_EFFORTS) if bot["harness"] == "claude" else []
            models = [{"id": m, "label": m, "efforts": efforts} for m in b.provider_models(bot["auth_provider_id"])]
        else:
            models = await self.models(user, device, bot["harness"])
        current = {"model": b.api_model(bot) if bot["auth_type"] == "api" else bot["default_model"] or bot["model"], "effort": bot["default_effort"] or "",
                   "permission": bot["default_permission"] if bot["tools"] else NO_TOOLS_MODE.get(bot["harness"])}
        if ref is not None and device:
            detail = await b.hapi(user, device, "GET", f"sessions/{ref.ident}")
            session = detail.get("session") or {}
            current.update(model=session.get("model") or (session.get("metadata") or {}).get("model") or current["model"],
                           effort=session.get("modelReasoningEffort") or session.get("effort") or "",
                           permission=session.get("permissionMode"))
        if current["model"] and not any(m["id"] == current["model"] for m in models):
            models.insert(0, {"id": current["model"], "label": current["model"],
                              "efforts": list(hapi_bridge.CLAUDE_EFFORTS) if bot["harness"] == "claude" else []})
        permissions = list(hapi_bridge.PERMISSION_MODES.get(bot["harness"], ())) if bot["tools"] else []
        return {"models": models, "permissions": permissions, "current": current}

    needs_pump = True
    announce_state = True
    native_queue = True

    async def check(self, user, ref, bot):
        device = self.b.device_for(user, ref.device_id, bot["harness"])
        await self.b.hapi(user, device, "GET", f"sessions/{ref.ident}")

    async def busy(self, user, ref):
        return False   # the Hub queues messages itself

    async def source(self, user, tid, ref, bot, native, stopped):
        """A HAPI session as unified events. Native cursor: the newest record seq.

        The Hub's stream only says "this session changed"; on each change the latest page is re-read and
        diffed against what was already written. Without a cursor the current history is the baseline (the
        page has it); with one, what came after it is written.
        """
        b = self.b
        sid = ref.ident
        device = b.device_for(user, ref.device_id, bot["harness"])
        cursor = int(native) if (native or "").isdigit() else None

        async def snapshot():
            detail = await b.hapi(user, device, "GET", f"sessions/{sid}")
            data = await b.hapi(user, device, "GET", f"sessions/{sid}/messages", {"limit": "100"})
            return detail, data.get("messages") or []

        dirty = asyncio.Event()
        dirty.set()
        upstream_task = asyncio.create_task(self.watch_hub(device, sid, dirty))
        sent_messages, sent_approvals, sent_state = None, [], None
        try:
            while not await stopped():
                try:
                    await asyncio.wait_for(dirty.wait(), timeout=15)
                except asyncio.TimeoutError:
                    dirty.set()  # Periodic re-read in case the upstream signal was lost.
                    continue
                dirty.clear()
                await asyncio.sleep(0.12)  # Coalesce bursts of Hub events.
                try:
                    detail, records = await snapshot()
                except HTTPException as error:
                    yield {"type": "error", "message": str(error.detail), "status": error.status_code}, None, None
                    await asyncio.sleep(3)
                    dirty.set()
                    continue
                session = detail.get("session") or {}
                messages = ev.hapi_messages(records)
                if sent_messages is None:
                    known = [r for r in records if cursor is not None and isinstance(r.get("seq"), int) and r["seq"] <= cursor]
                    sent_messages = ev.hapi_messages(known) if cursor is not None else messages
                events = ev.diff_messages(sent_messages, messages)
                approvals = ev.approval_parts(session.get("agentState"), (detail.get("fanxin") or {}).get("requests"))
                events += ev.diff_approvals(sent_approvals, approvals)
                state = ev.hapi_state(session)
                if state != sent_state:
                    if sent_state == "running" and state != "running" and messages and messages[-1]["role"] == "assistant":
                        events.append({"type": "message.done", "message_id": messages[-1]["id"]})
                        if bot is not None:
                            await b.observe(user, tid, bot, messages)
                    events.insert(0, {"type": "thread.state", "state": state, "active": bool(session.get("active"))})
                sent_messages, sent_approvals, sent_state = messages, approvals, state
                seqs = [r["seq"] for r in records if isinstance(r.get("seq"), int)]
                if seqs:
                    cursor = max(seqs + [cursor or 0])
                for out in events:
                    yield out, (str(cursor) if cursor is not None else None), None
        finally:
            upstream_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await upstream_task

    async def watch_hub(self, device, sid, dirty):
        """Set `dirty` whenever the Hub reports a change to this session; reconnect with backoff."""
        b = self.b
        delay = 1
        while True:
            try:
                b.bridge.ready()
                async with httpx.AsyncClient(timeout=httpx.Timeout(95, connect=10), trust_env=False) as client:
                    token = await b.bridge.jwt(device, client)
                    async with client.stream("GET", b.bridge.url + "/api/events", params={"sessionId": sid},
                                             headers={"Authorization": "Bearer " + token}) as upstream:
                        if upstream.status_code != 200:
                            raise httpx.HTTPError("events unavailable")
                        delay = 1
                        async for line in upstream.aiter_lines():
                            if line.startswith("data:") and '"heartbeat"' not in line:
                                dirty.set()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)
            dirty.set()

    # -- writing ---------------------------------------------------------------------------
    async def ensure_active(self, user, device, sid, request, bot=None):
        """Resume an inactive session that fanxin may continue; read-only history is refused.

        A Bot that runs on an API resumes with that API again (the Hub never stores the key).
        """
        b = self.b
        detail = await b.hapi(user, device, "GET", f"sessions/{sid}")
        if (detail.get("session") or {}).get("active"):
            return False
        if not (detail.get("fanxin") or {}).get("resumable"):
            raise HTTPException(409, "这是只读的历史会话，不能继续发送")
        body = {"env": b.spawn_env(user, bot, device)} if bot and bot["auth_type"] == "api" else {}
        await b.hapi_write(user, device, f"sessions/{sid}/resume", body, b.request_id(request, "resume"))
        return True

    async def create_thread(self, user, bot, req, request):
        b = self.b
        text = (req.text or "").strip()
        device = b.device_for(user, bot["device_id"], bot["harness"], bot["workspace_id"])
        workspace = b.workspace_row(device, bot["workspace_id"])
        if not workspace:
            raise HTTPException(422, "请先为这个 Bot 选择工作目录")
        if not device["machine_id"]:
            raise HTTPException(409, "这台机器还没有连上繁星")
        directory = b.bot_directory(workspace, bot["workspace_subdir"])
        body = {"directory": directory, "agent": bot["harness"]}
        api = bot["auth_type"] == "api"
        model = b.api_model(bot, req.model) if api else req.model or bot["default_model"] or bot["model"]
        if model:
            body["model"] = model
        effort = req.effort if req.effort is not None else bot["default_effort"]
        if effort and bot["harness"] == "codex":
            body["modelReasoningEffort"] = effort
        if api:
            body["env"] = b.spawn_env(user, bot, device, model)
        started = int(time.time() * 1000)
        spawning = (device["id"], bot["harness"], workspace["id"])
        b.pending_spawns[spawning] = bot["id"]
        try:
            try:
                data = await b.hapi_write(user, device, f"machines/{device['machine_id']}/spawn", body,
                                          b.request_id(request))
            except HTTPException as error:
                # A slow machine (or HAPI running from source) can report in after the Runner or the Hub stopped
                # waiting; the session is then confirmed late. Wait for it instead of failing the new conversation.
                # A Runner's own startup failure ("Session webhook timeout", "exited before webhook") is final.
                if error.status_code == 409 and str(error.detail).startswith("Session "):
                    raise HTTPException(409, "这台机器没能启动会话，可以再试一次；一直失败的话，在“管理 → 机器”里看看这个程序能不能用") from None
                if error.status_code != 409 or not self.late_start(str(error.detail)):
                    raise
                late = await self.late_session(user, device, directory, bot["harness"], started, bot["id"],
                                               wait=max(15, 90 - (time.time() * 1000 - started) / 1000))  # under the proxy's 100 s limit
                if not late:
                    raise HTTPException(504, "这台机器启动会话太慢，稍后在对话列表里刷新看看") from None
                data = {"result": {"sessionId": late}}
            sid = (data.get("result") or {}).get("sessionId")
            if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid):
                raise HTTPException(502, "主机没有返回新会话")
            tid = f"h_{device['id']}_{sid}"
            b.bind(user, bot, tid, title=(req.title or "").strip()[:100] or None, ref=Ref(self.kind, sid, device["id"]))
        except HTTPException as error:
            # The Hub keeps the record of a session whose start failed, and listing the Bots files it under this Bot as
            # an empty, unnamed conversation. A failure that says the session may still come up (504) keeps it.
            if error.status_code != 504:
                await self.discard_failed_start(user, device, directory, bot, started)
            raise
        finally:
            if b.pending_spawns.get(spawning) == bot["id"]:
                del b.pending_spawns[spawning]
        b.sessions_cache.pop(device["id"], None)
        await self.apply_session_defaults(user, device, bot, sid, request, effort)
        sent = None
        if text or req.attachments:
            sent = await b.hapi_write(user, device, f"sessions/{sid}/messages",
                                      {"text": text, **({"attachments": req.attachments} if req.attachments else {})},
                                      b.request_id(request, "message"))
        return {"thread_id": tid, "message": sent}

    async def discard_failed_start(self, user, device, directory, bot, since_ms):
        """Hide the sessions this failed start left behind: same machine, folder and Harness, created since the start,
        not running, and not another Bot's. They keep no messages, so nothing of the person's is lost."""
        b = self.b
        key = hapi_bridge.normalized_path(directory)
        try:
            b.sessions_cache.pop(device["id"], None)
            sessions = await b.device_sessions(user, device) or []
            with b.db() as conn:
                for s in sessions:
                    meta = s.get("metadata") or {}
                    tid = f"h_{device['id']}_{s['id']}"
                    owner = conn.execute("SELECT bot_id FROM bot_threads WHERE thread_id=?", (tid,)).fetchone()
                    if (meta.get("machineId") == device["machine_id"] and meta.get("flavor") == bot["harness"]
                            and isinstance(meta.get("path"), str) and hapi_bridge.normalized_path(meta["path"]) == key
                            and int(s.get("createdAt") or 0) >= since_ms - 5000 and not s.get("active")
                            and (not owner or owner["bot_id"] == bot["id"])):
                        conn.execute("DELETE FROM bot_threads WHERE thread_id=? AND bot_id=?", (tid, bot["id"]))
                        with b.bridge.db() as bridge_db:
                            bridge_db.execute("INSERT OR IGNORE INTO deleted_sessions VALUES(?,?)", (device["id"], s["id"]))
            b.sessions_cache.pop(device["id"], None)
        except Exception:  # Cleaning up must not hide the reason the start failed.
            logging.getLogger("uvicorn.error").exception("could not discard the sessions of a failed start")

    @staticmethod
    def late_start(detail):
        """Whether a failed spawn may still come up: the Runner kept a slow child, or the Hub's call timed out."""
        if "still unconfirmed" in detail:
            return True
        return bool(re.search(r"timed? ?out", detail, re.I)) and not detail.startswith("Session ")

    async def late_session(self, user, device, directory, harness, since_ms, bot_id, wait=55):
        """The session a spawn started after the Runner gave up waiting: same machine, folder and Harness,
        created since the spawn, and not part of another Bot (listing the Bots may already have filed it
        under this one)."""
        b = self.b
        key = hapi_bridge.normalized_path(directory)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            await asyncio.sleep(3)
            b.sessions_cache.pop(device["id"], None)
            sessions = sorted(await b.device_sessions(user, device) or [], key=lambda s: -int(s.get("createdAt") or 0))
            for s in sessions:
                meta = s.get("metadata") or {}
                if (meta.get("machineId") == device["machine_id"] and meta.get("flavor") == harness
                        and isinstance(meta.get("path"), str) and hapi_bridge.normalized_path(meta["path"]) == key
                        and int(s.get("createdAt") or 0) >= since_ms - 5000):
                    tid = f"h_{device['id']}_{s['id']}"
                    with b.db() as conn:
                        owner = conn.execute("SELECT bot_id FROM bot_threads WHERE thread_id=?", (tid,)).fetchone()
                    if not owner or owner["bot_id"] == bot_id:
                        return s["id"]
        return None

    async def apply_session_defaults(self, user, device, bot, sid, request, effort):
        """Bot defaults that HAPI takes after spawn: permission mode (or read-only for no tools), Claude effort."""
        b = self.b
        mode = NO_TOOLS_MODE.get(bot["harness"]) if not bot["tools"] else bot["default_permission"]
        if mode:
            await b.hapi_write(user, device, f"sessions/{sid}/permission-mode", {"mode": mode},
                               b.request_id(request, "permission"))
        if effort and bot["harness"] == "claude":
            await b.hapi_write(user, device, f"sessions/{sid}/effort", {"effort": effort},
                               b.request_id(request, "effort"))

    async def send(self, user, tid, ref, bot, req, request):
        b = self.b
        device = b.device_for(user, ref.device_id, bot["harness"])
        resumed = await self.ensure_active(user, device, ref.ident, request, bot)
        body = {"text": (req.text or "").strip(), **({"attachments": req.attachments} if req.attachments else {})}
        local_id = b.request_id(request)
        data = await b.hapi_write(user, device, f"sessions/{ref.ident}/messages", body, local_id)
        b.touch(tid)
        steered = None
        if req.mode == "steer" and not resumed:
            steered = await self.steer_queued(user, device, ref.ident, local_id, request)
        return {"message": data, "resumed": resumed, "local_id": local_id, "steered": steered}

    async def run_turn(self, user, bot, tid, text, title, request, report):
        b = self.b
        before = 0
        if tid:
            ref = b.thread_ref(user, tid)
            sid, device = ref.ident, b.device_for(user, ref.device_id, bot["harness"])
            data = await b.hapi(user, device, "GET", f"sessions/{sid}/messages", {"limit": "50"})
            before = max([r.get("seq") for r in data.get("messages") or [] if isinstance(r.get("seq"), int)] + [0])
            await b.send(user, tid, b.message_body(text), request)
        else:
            created = await b.create_thread(user, bot, b.thread_body(text, title), request)
            tid = created["thread_id"]
            ref = b.thread_ref(user, tid)
            sid, device = ref.ident, b.device_for(user, ref.device_id, bot["harness"])
        report(thread=tid)
        reply, messages = await self.wait_session(user, device, sid, before, report)
        return reply, tid, messages

    async def wait_session(self, user, device, sid, before, report):
        b = self.b
        deadline = time.monotonic() + HARNESS_TIMEOUT
        started = time.monotonic()
        seen_running, shown = False, "running"
        while True:
            await asyncio.sleep(POLL)
            detail = await b.hapi(user, device, "GET", f"sessions/{sid}")
            session = detail.get("session") or {}
            state = ev.hapi_state(session)
            if state in {"running", "waiting"}:
                seen_running = True
                if state != shown:
                    shown = state
                    report(state=state)
                if time.monotonic() > deadline:
                    raise HTTPException(504, "等了太久没有回复")
                continue
            data = await b.hapi(user, device, "GET", f"sessions/{sid}/messages", {"limit": "100"})
            records = [r for r in data.get("messages") or [] if isinstance(r.get("seq"), int) and r["seq"] > before]
            messages = ev.hapi_messages(records)
            # The reply is what the agent wrote after our message; a quick turn may finish between two checks.
            sent = next((i for i, m in enumerate(messages) if m["role"] == "user"), None)
            replies = [m for m in messages[sent + 1:] if m["role"] == "assistant"] if sent is not None else []
            if replies:
                return "\n\n".join(t for t in (ev.message_text(m) for m in replies) if t), messages
            if not session.get("active") and time.monotonic() - started > 30:
                raise HTTPException(409, "会话已经结束，没有回复")
            if time.monotonic() - started > 120 and not seen_running:
                raise HTTPException(504, "成员一直没有开始处理")

    async def steer_queued(self, user, device, ident, local_id, request):
        """Put a queued message into the running turn; if the agent cannot, stop the turn so the message runs next."""
        b = self.b
        try:
            data = await b.hapi_write(user, device, f"sessions/{ident}/messages/{local_id}/steer", {},
                                      b.request_id(request, "steer"), control=True)
            result = data.get("result") if isinstance(data, dict) else None
            if isinstance(result, dict) and result.get("status") in {"invoked", "steered"}:
                return "steered"
        except HTTPException:
            pass
        await b.hapi_write(user, device, f"sessions/{ident}/abort", {}, b.request_id(request, "abort"), control=True)
        return "interrupted"

    async def queued_action(self, user, tid, ref, bot, local_id, action, request):
        """Take back (cancel) or push forward (steer) a message still waiting in the Hub's queue."""
        b = self.b
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", local_id or ""):
            raise HTTPException(404, "这条消息不在排队")
        device = b.device_for(user, ref.device_id, bot["harness"])
        if action == "cancel":
            data = await b.hapi(user, device, "DELETE", f"sessions/{ref.ident}/messages/{local_id}")
            return {"status": (data or {}).get("status") if isinstance(data, dict) else None}
        return {"status": await self.steer_queued(user, device, ref.ident, local_id, request)}

    async def stop(self, user, tid, ref, bot, request):
        b = self.b
        device = b.device_for(user, ref.device_id, bot["harness"])
        data = await b.hapi_write(user, device, f"sessions/{ref.ident}/abort", {}, b.request_id(request), control=True)
        return {"stopped": True, "result": data}

    async def approve(self, user, tid, ref, bot, aid, req, request):
        b = self.b
        if req.decision not in {"allow_once", "allow_thread", "deny"}:
            raise HTTPException(422, "decision must be allow_once, allow_thread or deny")
        device = b.device_for(user, ref.device_id, bot["harness"])
        detail = await b.hapi(user, device, "GET", f"sessions/{ref.ident}")
        fingerprint = (detail.get("fanxin") or {}).get("requests", {}).get(aid)
        if fingerprint is None:
            raise HTTPException(409, "这个请求已处理或已过期")
        engine = (detail.get("fanxin") or {}).get("engine")
        body = {"expected_fingerprint": fingerprint}
        explicit = engine in SESSION_APPROVAL_HARNESSES
        if req.decision == "deny":
            path = f"sessions/{ref.ident}/permissions/{aid}/deny"
            if explicit:
                body["decision"] = "denied"
        else:
            path = f"sessions/{ref.ident}/permissions/{aid}/approve"
            if req.decision == "allow_thread":
                if not explicit:
                    raise HTTPException(422, "这个 Harness 只支持单次允许")
                body["decision"] = "approved_for_session"
            elif explicit:
                body["decision"] = "approved"
            if req.answers is not None:
                if not ev.valid_answers(req.answers):
                    raise HTTPException(422, "回答的格式不对")
                body["answers"] = req.answers
        data = await b.hapi_write(user, device, path, body, b.request_id(request), control=True)
        return {"ok": True, "result": data}

    async def upload(self, user, tid, ref, bot, req, request):
        """Put a file on the Harness host for the next message; returns the attachment to send with it."""
        b = self.b
        device = b.device_for(user, ref.device_id, bot["harness"])
        await self.ensure_active(user, device, ref.ident, request, bot)
        name = req.filename.replace("\\", "_").replace("/", "_")[:255]
        data = await b.hapi_write(user, device, f"sessions/{ref.ident}/upload",
                                  {"filename": name, "content": req.content, "mimeType": req.mimeType[:255]},
                                  b.request_id(request))
        path = (data.get("result") or {}).get("path")
        if not isinstance(path, str) or not path:
            raise HTTPException(502, "主机没有返回文件位置")
        size = len(req.content) * 3 // 4 - req.content[-2:].count("=")
        return {"attachment": {"id": str(uuid.uuid4()), "filename": name, "mimeType": req.mimeType[:255], "size": size, "path": path}}

    async def update(self, user, tid, ref, bot, req, request):
        b = self.b
        fields = req.model_fields_set
        device = b.device_for(user, ref.device_id, bot["harness"])
        if "title" in fields:
            with b.db() as conn:
                conn.execute("UPDATE bot_threads SET title=? WHERE thread_id=?", ((req.title or "").strip()[:100] or None, tid))
        if "model" in fields and req.model:
            await b.hapi_write(user, device, f"sessions/{ref.ident}/model", {"model": req.model}, b.request_id(request, "model"))
        if "effort" in fields:
            if bot["harness"] == "claude":
                await b.hapi_write(user, device, f"sessions/{ref.ident}/effort", {"effort": req.effort}, b.request_id(request, "effort"))
            elif bot["harness"] == "codex":
                await b.hapi_write(user, device, f"sessions/{ref.ident}/model-reasoning-effort",
                                   {"modelReasoningEffort": req.effort}, b.request_id(request, "effort"))
            else:
                raise HTTPException(422, "这个 Harness 不支持修改推理强度")
        if "permission" in fields and req.permission:
            if not bot["tools"]:
                raise HTTPException(409, "这个 Bot 设为不使用工具，权限固定为只读")
            await b.hapi_write(user, device, f"sessions/{ref.ident}/permission-mode", {"mode": req.permission},
                               b.request_id(request, "permission"))
        return {"ok": True}

    # -- Git changes -----------------------------------------------------------------------
    STATUS_NAMES = {"M": "modified", "A": "added", "D": "deleted", "R": "renamed", "C": "copied", "T": "modified", "U": "conflict"}

    @classmethod
    def parse_git_status(cls, text):
        """`git status --porcelain=v2 --branch` to {branch, files}; one entry per path and side (staged / working)."""
        branch, files = {}, []
        for line in (text or "").splitlines():
            if line.startswith("# branch.head "):
                branch["head"] = line[14:].strip()
            elif line.startswith("# branch.ab "):
                parts = line[12:].split()
                if len(parts) == 2:
                    branch["ahead"], branch["behind"] = abs(int(parts[0])), abs(int(parts[1]))
            elif line.startswith(("1 ", "2 ")):
                fields = line.split(" ", 8 if line[0] == "1" else 9)
                xy = fields[1]
                target = fields[-1]
                origin = None
                if line[0] == "2" and "\t" in target:
                    target, origin = target.split("\t", 1)
                for side, code in (("staged", xy[0]), ("working", xy[1])):
                    if code != ".":
                        files.append({"path": target, "from": origin, "status": cls.STATUS_NAMES.get(code, "modified"),
                                      "staged": side == "staged"})
            elif line.startswith("u "):
                files.append({"path": line.split(" ", 10)[-1], "from": None, "status": "conflict", "staged": False})
            elif line.startswith("? "):
                files.append({"path": line[2:], "from": None, "status": "untracked", "staged": False})
        return branch, files

    @staticmethod
    def parse_numstat(text):
        stats = {}
        for line in (text or "").splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            path = parts[-1]
            if " => " in path:  # renames: "dir/{old => new}" or "old => new"
                path = re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", path) if "{" in path else path.split(" => ", 1)[1]
            binary = parts[0] == "-"
            stats[path.replace("//", "/")] = {"insertions": 0 if binary else int(parts[0]), "deletions": 0 if binary else int(parts[1]),
                                              "binary": binary}
        return stats

    async def git_read(self, user, device, sid, name, params=None):
        data = await self.b.hapi(user, device, "GET", f"sessions/{sid}/{name}", params or {})
        if not isinstance(data, dict) or data.get("success") is False:
            error = str((data or {}).get("stderr") or (data or {}).get("error") or "读取 Git 状态失败").strip()
            if "not a git repository" in error.lower():
                error = "这个目录还不是 Git 仓库，没有可显示的改动"
            raise HTTPException(409, error[:300] or "读取 Git 状态失败")
        return data.get("stdout") or ""

    async def git_changes(self, user, tid, ref, bot):
        b = self.b
        device = b.device_for(user, ref.device_id, bot["harness"])
        if not b.device_online(device):
            raise HTTPException(409, "这台机器现在不在线，读不到文件改动")
        status, working, staged = await asyncio.gather(
            self.git_read(user, device, ref.ident, "git-status"),
            self.git_read(user, device, ref.ident, "git-diff-numstat"),
            self.git_read(user, device, ref.ident, "git-diff-numstat", {"staged": "true"}))
        branch, files = self.parse_git_status(status)
        counts = {"working": self.parse_numstat(working), "staged": self.parse_numstat(staged)}
        for f in files:
            stat = counts["staged" if f["staged"] else "working"].get(f["path"]) or {}
            f.update({"insertions": stat.get("insertions"), "deletions": stat.get("deletions"), "binary": stat.get("binary", False)})
        return {"branch": branch, "files": files[:500], "truncated": len(files) > 500,
                "insertions": sum(f["insertions"] or 0 for f in files), "deletions": sum(f["deletions"] or 0 for f in files)}

    @staticmethod
    def file_error(detail):
        """What the Hub or the client said about a refused file read, in the page's words."""
        error = str(detail or "读取文件失败")
        low = error.lower()
        if "outside the working directory" in low or "outside workspace" in low or "access denied" in low:
            return "只能打开这个对话工作目录里的文件"
        if "enoent" in low or "no such file" in low or "not found" in low:
            return "找不到这个文件（可能已被移动或删除）"
        if "too large" in low or "exceeds" in low or "maxbytes" in low:
            return "文件超过 10 MB，不能在这里打开"
        if "eisdir" in low or "directory" in low:
            return "这是一个文件夹"
        return error[:300]

    async def read_file(self, user, tid, ref, bot, path):
        b = self.b
        if not isinstance(path, str) or not 1 <= len(path) <= 4096 or "\x00" in path:
            raise HTTPException(422, "请选择一个文件")
        device = b.device_for(user, ref.device_id, bot["harness"])
        if not b.device_online(device):
            raise HTTPException(409, "这台机器现在不在线，读不到文件")
        try:
            data = await b.hapi(user, device, "GET", f"sessions/{ref.ident}/file", {"path": path, "maxBytes": str(hapi_bridge.FILE_READ_MAX)})
        except HTTPException as error:
            # The Hub refuses some paths itself (outside the session's roots) as an HTTP error.
            raise HTTPException(error.status_code if error.status_code < 500 else 409, self.file_error(error.detail)) from None
        if not isinstance(data, dict) or not data.get("success") or not isinstance(data.get("content"), str):
            raise HTTPException(409, self.file_error((data or {}).get("error")))
        try:
            content = base64.b64decode(data["content"], validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(502, "读取文件失败") from None
        return content, int(data.get("size") or len(content))

    async def git_diff(self, user, tid, ref, bot, path, staged):
        b = self.b
        if not isinstance(path, str) or not 1 <= len(path) <= 1000 or "\x00" in path:
            raise HTTPException(422, "请选择一个文件")
        device = b.device_for(user, ref.device_id, bot["harness"])
        text = await self.git_read(user, device, ref.ident, "git-diff-file", {"path": path, "staged": "true" if staged else "false"})
        limit = 400_000
        return {"path": path, "staged": staged, "diff": text[:limit], "truncated": len(text) > limit}
