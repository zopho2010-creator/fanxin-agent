"""ACP driver: a Harness the Gateway drives itself over the Agent Client Protocol (stage 4).

Antigravity on the server used to answer through the Chat jobs as a text-only chat. Here it is a Harness like
Claude Code and Codex: each thread keeps one ACP session while the agent process lives, and everything the agent
reports — text, thoughts, tool calls, plans, permission requests — is written straight into the unified log
(thread_log.py) as it happens, so the page shows the same task cards and approval prompts as for Hub threads.

Whether it is used at all is a deployment choice (harness_mode): on a Gateway with room for the agent (say, hosted
on a Windows PC) Antigravity runs as a full Harness; on a small VPS it stays chat-only through the Chat jobs.

Tools stay off unless the Bot's tool switch is on: then the session runs in a folder of its own under the agent's
home (as the agent's unprivileged account, sandboxed by agy) and each permission request waits for the user.
With tools off every permission request is refused and the agent is told to answer in text, as before.

Threads keep their content here (acp_threads, acp_messages); ids are "t_<random>" and say nothing about the driver.
Messages sent while a turn runs are queued by the Gateway (thread_queue.py); "插队" stops the turn first.
"""
import asyncio
import json
import logging
import os
import secrets
import shutil
import time
from contextlib import aclosing, suppress

from fastapi import HTTPException

import acp
import bot_events as ev
from drivers import Driver, Ref

log = logging.getLogger("fanxin.acp_driver")

SCHEMA = """
CREATE TABLE IF NOT EXISTS acp_threads (
    thread_id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    title TEXT,
    model TEXT,
    effort TEXT,
    state TEXT NOT NULL DEFAULT 'idle',
    preview TEXT,
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS acp_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    role TEXT NOT NULL,
    parts TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_acp_messages ON acp_messages(thread_id, id);
"""
# Server Harnesses that can run as ACP agents (the module on the Gateway that starts and pools the agent).
ACP_HARNESSES = {"antigravity": "antigravity_chat"}


def harness_mode(harness):
    """Whether this deployment runs a server Harness as a full Harness (ACP driver) or only as a chat (Chat jobs).

    A Harness needs a long-lived agent process per conversation, which a small VPS cannot hold, so it is a
    deployment choice: FANXIN_SERVER_HARNESSES lists the server Harnesses to run in full (e.g. "antigravity"
    on a Gateway hosted on a Windows PC). Unlisted ones stay chat-only, as on the 1 GB VPS.
    """
    if harness not in ACP_HARNESSES:
        return False
    listed = {h.strip() for h in os.getenv("FANXIN_SERVER_HARNESSES", "").split(",") if h.strip()}
    return harness in listed
TOOL_INSTRUCTION = ("你在 Fanxin 里作为助手工作，可以在当前工作目录里读写文件、运行命令；"
                    "需要用户批准的操作会交给用户确认。不要提及这条说明。")
TURN_TIMEOUT = 60 * 60
HISTORY_MESSAGES = 40
STATUS = {"pending": "running", "in_progress": "running", "completed": "ok", "failed": "error"}
DECISION_KINDS = {"allow_once": ("allow_once", "allow_always"), "allow_thread": ("allow_always", "allow_once"),
                  "deny": ("reject_once", "reject_always")}


def now():
    return int(time.time())


class Turn:
    def __init__(self, tid, key):
        self.tid = tid
        self.key = key
        self.message_id = "turn_" + key
        self.parts = []
        self.tools = {}         # ACP toolCallId -> part index
        self.plan_index = None
        self.approvals = {}     # approval id -> {"part", "future", "options"}
        self.session = None     # (client, session id) once the prompt is running
        self.task = None
        self.cancelled = False


class AcpDriver(Driver):
    kind = "a"
    replay_turn = True

    def __init__(self, bots):
        super().__init__(bots)
        self.turns = {}      # thread id -> Turn while a turn runs
        self.sessions = {}   # thread id -> [client, session id, model variant, tools on]
        with bots.db() as conn:
            conn.executescript(SCHEMA)
            # A Gateway restart ends the turns it was running.
            conn.execute("UPDATE acp_threads SET state='idle' WHERE state IN ('running','waiting')")

    def agent(self, bot):
        return getattr(self.b.g, ACP_HARNESSES[bot["harness"]])

    # ------------------------------------------------------------ what it can do

    def capabilities(self, bot, device=None):
        tools = bool(bot["tools"])
        return {"attachments": True, "host_uploads": False, "citations": False, "stop": True, "steer": False, "queue": True,
                "approvals": tools, "approval_scopes": ["once", "thread"] if tools else [], "git_changes": False, "files": False,
                "change_model": True, "change_effort": True, "change_permission": False, "import_history": False,
                "api_credentials": False}

    async def active_turn(self, user, ref):
        turn = self.turns.get(ref.ident)
        return turn.key if turn else None

    # ------------------------------------------------------------ rows

    def row(self, user, tid):
        with self.b.db() as conn:
            row = conn.execute("SELECT * FROM acp_threads WHERE thread_id=? AND owner_id=?", (tid, user["id"])).fetchone()
        if row is None:
            raise HTTPException(404, "Thread not found")
        return row

    def thread_public(self, row, bound):
        updated = int(row["updated_at"] or 0)
        turn = self.turns.get(row["thread_id"])
        return {"id": bound["thread_id"], "bot_id": bound["bot_id"], "title": row["title"] or "新对话",
                "state": row["state"], "preview": ev.plain_preview(row["preview"]) if row["preview"] else None,
                "updated_at": updated * 1000, "pinned": bool(bound["pinned"]),
                "unread": bool(updated and (bound["last_read_at"] or 0) < updated),
                "readonly": False, "model": row["model"], "effort": row["effort"], "active_job_id": None,
                "pending_approvals": len(turn.approvals) if turn else 0}

    @staticmethod
    def message(row):
        return {"id": f"a{row['id']}", "role": row["role"], "created_at": row["created_at"] * 1000, "parts": json.loads(row["parts"])}

    def page(self, tid, before=None, limit=50):
        before_id = None
        if before:
            if not (before.startswith("a") and before[1:].isdigit()):
                raise HTTPException(400, "Invalid cursor")
            before_id = int(before[1:])
        with self.b.db() as conn:
            rows = conn.execute("SELECT * FROM acp_messages WHERE thread_id=? " + ("AND id<? " if before_id else "")
                                + "ORDER BY id DESC LIMIT ?", (tid, *((before_id,) if before_id else ()), limit + 1)).fetchall()
        more = len(rows) > limit
        messages = [self.message(r) for r in reversed(rows[:limit])]
        return messages, (messages[0]["id"] if more and messages else None)

    async def list_items(self, user, bot, bound_rows):
        mine = {r["native"]: r for r in bound_rows if r["driver"] == self.kind}
        if not mine:
            return []
        with self.b.db() as conn:
            rows = conn.execute(f"SELECT * FROM acp_threads WHERE owner_id=? AND thread_id IN ({','.join('?' * len(mine))})",
                                (user["id"], *mine)).fetchall()
        return [self.thread_public(r, mine[r["thread_id"]]) for r in rows]

    async def messages(self, user, ref, bot, before=None, limit=50):
        self.row(user, ref.ident)
        return await asyncio.to_thread(self.page, ref.ident, before, limit)

    async def detail(self, user, tid, ref, bot, bound):
        row = self.row(user, ref.ident)
        messages, cursor = await asyncio.to_thread(self.page, ref.ident)
        await self.b.observe(user, tid, bot, messages)
        turn = self.turns.get(ref.ident)
        approvals = [a["part"] for a in turn.approvals.values()] if turn else []
        return {"thread": self.thread_public(row, bound), "bot": self.b.bot_public(bot), "messages": messages,
                "next_cursor": cursor, "approvals": approvals}

    async def options(self, user, bot, ref=None):
        jobs = self.b.driver("c")
        data = await jobs.options(user, bot, None)
        if ref is not None:
            row = self.row(user, ref.ident)
            data["current"].update(model=row["model"] or data["current"]["model"], effort=row["effort"] or "")
        return data

    # ------------------------------------------------------------ writing

    async def create_thread(self, user, bot, req, request):
        b = self.b
        model = b.chat_model(bot, req.model)
        if not model:
            raise HTTPException(422, "请先为这个 Bot 选择模型")
        effort = req.effort if req.effort is not None else bot["default_effort"]
        tid = "t_" + secrets.token_urlsafe(12)
        stamp = now()
        with b.db() as conn:
            conn.execute("INSERT INTO acp_threads(thread_id,owner_id,title,model,effort,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                         (tid, user["id"], (req.title or "").strip()[:100] or None, model, effort or "", "idle", stamp, stamp))
        b.bind(user, bot, tid, ref=Ref(self.kind, tid, None))
        result = {"thread_id": tid, "job": None}
        if (req.text or "").strip() or req.image_urls or req.attachments:
            result["message"] = await self.send(user, tid, Ref(self.kind, tid, None), bot, req, request)
        return result

    async def send(self, user, tid, ref, bot, req, request):
        b = self.b
        req = self.inline_uploads(user, req)
        if ref.ident in self.turns:
            raise HTTPException(409, "这个对话还在回复")
        row = self.row(user, ref.ident)
        text = (req.text or "").strip()
        try:
            images = await asyncio.to_thread(b.g.uploaded_image_data_urls, text, req.image_urls, user["id"])
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        if not text and not images:
            raise HTTPException(422, "消息不能为空")
        stamp = now()
        with b.db() as conn:
            message_id = conn.execute("INSERT INTO acp_messages(thread_id,role,parts,created_at) VALUES(?,?,?,?)",
                                      (ref.ident, "user", json.dumps(ev.chat_text_parts(text), ensure_ascii=False), stamp)).lastrowid
            conn.execute("UPDATE acp_threads SET state='running', error=NULL, updated_at=?, title=COALESCE(title, ?) WHERE thread_id=?",
                         (stamp, (text.splitlines() or [""])[0][:40] or None, ref.ident))
        b.touch(tid)
        turn = Turn(ref.ident, secrets.token_hex(6))
        self.turns[ref.ident] = turn
        turn.task = asyncio.create_task(self.run(user, tid, bot, row, turn, text, images, message_id))
        return {"message": {"id": f"a{message_id}"}, "turn": turn.key}

    async def stop(self, user, tid, ref, bot, request):
        turn = self.turns.get(ref.ident)
        if turn is None:
            return {"stopped": False}
        turn.cancelled = True
        for entry in turn.approvals.values():
            if not entry["future"].done():
                entry["future"].set_result("cancel")
        if turn.session:
            client, session_id = turn.session
            await client.notify("session/cancel", {"sessionId": session_id})
        elif turn.task and not turn.task.done():
            turn.task.cancel()   # still waiting for a free agent slot
        return {"stopped": True}

    async def update(self, user, tid, ref, bot, req, request):
        b = self.b
        fields = req.model_fields_set
        self.row(user, ref.ident)
        changes = {}
        if "title" in fields:
            changes["title"] = (req.title or "").strip()[:100] or None
        if "model" in fields and req.model:
            if req.model not in b.server_models(bot["harness"]) or not b.model_allowed(user, req.model):
                raise HTTPException(422, "这个模型不可用")
            changes["model"] = req.model
        if "effort" in fields:
            changes["effort"] = req.effort or ""
        if "permission" in fields and req.permission:
            raise HTTPException(422, "这个对话没有权限模式")
        if changes:
            with b.db() as conn:
                conn.execute(f"UPDATE acp_threads SET {', '.join(k + '=?' for k in changes)} WHERE thread_id=?",
                             (*changes.values(), ref.ident))
        return {"ok": True}

    async def approve(self, user, tid, ref, bot, aid, req, request):
        if req.decision not in DECISION_KINDS:
            raise HTTPException(422, "decision must be allow_once, allow_thread or deny")
        turn = self.turns.get(ref.ident)
        entry = turn.approvals.get(aid) if turn else None
        if entry is None or entry["future"].done():
            raise HTTPException(409, "这个请求已处理或已过期")
        entry["future"].set_result(req.decision)
        return {"ok": True}

    async def run_turn(self, user, bot, tid, text, title, request, report):
        b = self.b
        if tid:
            with b.db() as conn:
                before = conn.execute("SELECT COALESCE(MAX(id),0) FROM acp_messages WHERE thread_id=?", (tid,)).fetchone()[0]
            await b.send(user, tid, b.message_body(text), request)
        else:
            before = 0
            tid = (await b.create_thread(user, bot, b.thread_body(text, title), request))["thread_id"]
        report(thread=tid)
        deadline = time.monotonic() + TURN_TIMEOUT
        shown = "running"
        while tid in self.turns or await asyncio.to_thread(b.queue.items, tid):
            turn = self.turns.get(tid)
            state = "waiting" if turn and turn.approvals else "running"
            if state != shown:
                shown = state
                report(state=state)
            if time.monotonic() > deadline:
                raise HTTPException(504, "等了太久没有回复")
            await asyncio.sleep(0.5)
        with b.db() as conn:
            rows = conn.execute("SELECT * FROM acp_messages WHERE thread_id=? AND id>? AND role='assistant' ORDER BY id",
                                (tid, before)).fetchall()
            error = conn.execute("SELECT error FROM acp_threads WHERE thread_id=?", (tid,)).fetchone()[0]
        reply = "\n\n".join(t for t in (ev.message_text(self.message(r)) for r in rows) if t)
        if error and not reply:
            raise HTTPException(502, error[:300])
        messages, _ = await asyncio.to_thread(self.page, tid)
        return reply, tid, messages

    # ------------------------------------------------------------ the turn

    async def emit(self, turn, *events):
        await self.b.log.add(turn.tid, [(event, None, turn.key) for event in events])

    async def run(self, user, tid, bot, row, turn, text, images, user_message_id):
        agent = self.agent(bot)
        await self.emit(turn, {"type": "thread.state", "state": "running", "detail": "正在连接 Antigravity"},
                        {"type": "message.start", "message_id": turn.message_id, "role": "assistant"})
        error, reraise = None, False
        try:
            async with asyncio.timeout(TURN_TIMEOUT):
                async with agent.POOL.slots:
                    agent.POOL.active += 1
                    client = session_id = None
                    try:
                        client, session_id, fresh = await self.session(tid, bot, row, agent)
                        if bot["tools"]:
                            client.permission_handlers[session_id] = lambda params: self.ask(turn, params)
                        turn.session = (client, session_id)
                        blocks = await asyncio.to_thread(self.blocks, turn.tid, bot, text, images, fresh, user_message_id)
                        result = None
                        async with aclosing(acp.prompt_updates(client, session_id, blocks, TURN_TIMEOUT)) as stream:
                            async for kind, value in stream:
                                if kind == "update":
                                    events = self.apply(turn, value)
                                    if events:
                                        await self.emit(turn, *events)
                                else:
                                    result = value
                        stop = (result or {}).get("stopReason")
                        if stop == "refusal":
                            error = "Antigravity 拒绝回答这条消息"
                        elif stop != "cancelled" and not turn.parts:
                            error = "Antigravity 没有返回内容，请换个说法重试"
                    finally:
                        if client is not None and session_id:
                            client.permission_handlers.pop(session_id, None)
                        agent.POOL.active -= 1
                        agent.POOL.last_used = time.monotonic()
        except acp.AcpError as failure:
            self.sessions.pop(turn.tid, None)
            text_ = str(failure).lower()
            error = ("服务器上的 Antigravity 登录已失效，请联系管理员重新登录" if "auth" in text_ or "log in" in text_ or "logged in" in text_
                     else "Antigravity 订阅额度不足或请求过于频繁" if any(w in text_ for w in ("quota", "rate", "exhausted", "429"))
                     else "Antigravity 请求未完成，请重试")
        except TimeoutError:
            self.sessions.pop(turn.tid, None)
            error = "Antigravity 响应超时，请重试"
        except asyncio.CancelledError:
            reraise = not turn.cancelled
        except RuntimeError as failure:   # the pool's own messages (process exited, model gone, …)
            self.sessions.pop(turn.tid, None)
            error = str(failure) or "Antigravity 请求未完成，请重试"
        except Exception:
            log.exception("ACP turn failed for %s", turn.tid)
            self.sessions.pop(turn.tid, None)
            error = "Antigravity 请求未完成，请重试"
        finally:
            await self.finish(user, tid, bot, turn, error)
        if reraise:
            raise asyncio.CancelledError

    async def finish(self, user, tid, bot, turn, error):
        for entry in turn.approvals.values():
            if not entry["future"].done():
                entry["future"].set_result("cancel")
        parts = [p for p in turn.parts if p.get("type") != "text" or (p.get("text") or "").strip()]
        stamp = now()
        final_id = None
        preview = ev.message_text({"parts": parts})[:400] or None
        state = "error" if error else "idle"
        with self.b.db() as conn:
            if parts:
                final_id = "a%d" % conn.execute("INSERT INTO acp_messages(thread_id,role,parts,created_at) VALUES(?,?,?,?)",
                                                (turn.tid, "assistant", json.dumps(parts, ensure_ascii=False), stamp)).lastrowid
            conn.execute("UPDATE acp_threads SET state=?, error=?, preview=COALESCE(?, preview), updated_at=? WHERE thread_id=?",
                         (state, error, preview, stamp, turn.tid))
        events = []
        if error:
            events.append({"type": "error", "message_id": turn.message_id, "message": error})
        events += [{"type": "message.done", "message_id": turn.message_id, "final_id": final_id},
                   {"type": "thread.state", "state": state, "detail": error or ""}]
        with suppress(Exception):
            await self.emit(turn, *events)
        if self.turns.get(turn.tid) is turn:
            del self.turns[turn.tid]
        with suppress(Exception):
            messages, _ = await asyncio.to_thread(self.page, turn.tid)
            await self.b.observe(user, tid, bot, messages)

    async def session(self, tid, bot, row, agent):
        """The thread's ACP session on the live agent process; a new one (fresh=True) when there is none."""
        client = await agent.POOL.get()
        variant = agent.selected_variant(row["model"], row["effort"] or None)
        tools = bool(bot["tools"])
        held = self.sessions.get(tid)
        fresh = False
        if not held or held[0] is not client or not client.alive or held[3] != tools:
            cwd = await asyncio.to_thread(self.workdir, tid, tools, agent)
            session = await client.request("session/new", {"cwd": cwd, "mcpServers": []}, timeout=60)
            session_id = (session or {}).get("sessionId")
            if not isinstance(session_id, str):
                raise RuntimeError("Antigravity 未能创建会话")
            models = (session or {}).get("models") or {}
            if models.get("availableModels"):
                with suppress(OSError):
                    await asyncio.to_thread(agent.update_models, models["availableModels"])
            held = [client, session_id, models.get("currentModelId"), tools]
            self.sessions[tid] = held
            fresh = True
        if variant != held[2]:
            await client.request("session/set_model", {"sessionId": held[1], "modelId": variant}, timeout=30)
            held[2] = variant
        return client, held[1], fresh

    @staticmethod
    def workdir(tid, tools, agent):
        """No tools: the shared chat folder, as before. Tools: a folder of the thread's own, owned by the agent's account."""
        if not tools:
            return agent.agy_workdir()
        path = os.path.join(agent.agy_home(), "threads", tid)
        os.makedirs(path, mode=0o700, exist_ok=True)
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            account = os.getenv("FANXIN_AGY_USER", "agy")
            with suppress(LookupError, OSError):
                shutil.chown(os.path.dirname(path), account, account)
                shutil.chown(path, account, account)
        return path

    def blocks(self, tid, bot, text, images, fresh, user_message_id):
        """A new session gets the instruction and the conversation so far; a running one only the new message."""
        if not fresh:
            return acp.prompt_blocks(None, text, images, None)
        with self.b.db() as conn:
            rows = conn.execute("SELECT * FROM acp_messages WHERE thread_id=? AND id<? ORDER BY id DESC LIMIT ?",
                                (tid, user_message_id, HISTORY_MESSAGES)).fetchall()
        history = [{"role": r["role"], "content": ev.message_text(self.message(r))} for r in reversed(rows)]
        return acp.prompt_blocks(history, text, images, TOOL_INSTRUCTION if bot["tools"] else acp.CHAT_INSTRUCTION)

    # ------------------------------------------------------------ ACP updates -> unified events

    @staticmethod
    def tool_output(update):
        pieces = []
        for item in update.get("content") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "content" and isinstance(item.get("content"), dict) and item["content"].get("type") == "text":
                pieces.append(str(item["content"].get("text") or ""))
            elif item.get("type") == "diff":
                pieces.append(f"{item.get('path') or '文件'}\n{item.get('newText') or ''}")
            elif item.get("type") == "terminal":
                pieces.append("终端 " + str(item.get("terminalId") or ""))
        if not pieces and update.get("rawOutput") is not None:
            pieces.append(ev.clip(update["rawOutput"]))
        text = "\n".join(p for p in pieces if p).strip()
        return ev.clip(text) if text else None

    def apply(self, turn, update):
        if not isinstance(update, dict):
            return []
        kind = update.get("sessionUpdate")
        mid = turn.message_id
        if kind in {"agent_message_chunk", "agent_thought_chunk"}:
            text = (update.get("content") or {}).get("text") if isinstance(update.get("content"), dict) else None
            if not isinstance(text, str) or not text:
                return []
            part_type = "text" if kind == "agent_message_chunk" else "reasoning"
            last = turn.parts[-1] if turn.parts else None
            if last is not None and last.get("type") == part_type:
                last["text"] += text
            else:
                turn.parts.append({"type": part_type, "text": text})
            return [{"type": "part.delta", "message_id": mid, "index": len(turn.parts) - 1, "part_type": part_type, "text": text}]
        if kind in {"tool_call", "tool_call_update"}:
            call = str(update.get("toolCallId") or f"tool-{len(turn.parts)}")
            index = turn.tools.get(call)
            if index is None:
                part = {"type": "tool", "id": call, "name": str(update.get("title") or update.get("kind") or "工具"),
                        "acp_kind": update.get("kind"), "input": update.get("rawInput"), "output": self.tool_output(update),
                        "status": STATUS.get(update.get("status"), "running")}
                turn.parts.append(part)
                turn.tools[call] = len(turn.parts) - 1
                return [{"type": "part.add", "message_id": mid, "index": len(turn.parts) - 1, "part": dict(part)}]
            part = turn.parts[index]
            if update.get("title") and part.get("name") in {None, "", "工具", part.get("acp_kind")}:
                part["name"] = str(update["title"])
            if update.get("kind"):
                part["acp_kind"] = update["kind"]
            if update.get("rawInput") is not None:
                part["input"] = update["rawInput"]
            output = self.tool_output(update)
            if output:
                part["output"] = output
            if update.get("status"):
                part["status"] = STATUS.get(update["status"], part["status"])
            return [{"type": "part.update", "message_id": mid, "index": index, "part": dict(part)}]
        if kind == "plan":
            entries = [e for e in update.get("entries") or [] if isinstance(e, dict)]
            text = "\n".join(("✓ " if e.get("status") == "completed" else "· ") + str(e.get("content") or "") for e in entries)
            part = {"type": "notice", "kind": "plan", "text": text}
            if turn.plan_index is None:
                turn.parts.append(part)
                turn.plan_index = len(turn.parts) - 1
                return [{"type": "part.add", "message_id": mid, "index": turn.plan_index, "part": part}]
            turn.parts[turn.plan_index] = part
            return [{"type": "part.update", "message_id": mid, "index": turn.plan_index, "part": part}]
        return []

    # ------------------------------------------------------------ permission requests

    @staticmethod
    def describe(call):
        raw = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
        kind = call.get("kind")
        command = raw.get("command") or raw.get("cmd")
        if isinstance(command, list):
            command = " ".join(str(c) for c in command)
        locations = [l.get("path") for l in call.get("locations") or [] if isinstance(l, dict) and l.get("path")]
        target = raw.get("file_path") or raw.get("path") or (locations[0] if locations else None)
        if kind == "execute" or command:
            return "想运行命令", str(command or call.get("title") or ""), "command"
        if kind in {"edit", "delete", "move"} and target:
            return "想修改文件", str(target), "file"
        return f"想使用 {call.get('title') or kind or '工具'}", ev.clip(raw, 4000) if raw else "", "tool"

    async def ask(self, turn, params):
        call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        options = [o for o in params.get("options") or [] if isinstance(o, dict) and o.get("optionId")]
        aid = secrets.token_hex(6)
        title, detail, kind = self.describe(call)
        part = {"type": "approval", "id": aid, "title": title, "detail": detail, "kind": kind,
                "tool": call.get("title") or call.get("kind"), "state": "pending", "fingerprint": None,
                "created_at": int(time.time() * 1000)}
        future = asyncio.get_running_loop().create_future()
        turn.approvals[aid] = {"part": part, "future": future, "options": options}
        await self.emit(turn, {"type": "part.add", "message_id": "approvals", "index": None, "part": part},
                        {"type": "thread.state", "state": "waiting", "detail": title})
        await self.mark(turn.tid, "waiting")
        try:
            decision = await future
        finally:
            turn.approvals.pop(aid, None)
            await self.emit(turn, {"type": "part.update", "message_id": "approvals", "index": None, "part": {**part, "state": "resolved"}})
            if not turn.cancelled and not turn.approvals:
                await self.emit(turn, {"type": "thread.state", "state": "running", "detail": ""})
                await self.mark(turn.tid, "running")
        for wanted in DECISION_KINDS.get(decision, ()):
            option = next((o for o in options if o.get("kind") == wanted), None)
            if option:
                return {"outcome": "selected", "optionId": option["optionId"]}
        return {"outcome": "cancelled"}

    async def mark(self, tid, state):
        def write():
            with self.b.db() as conn:
                conn.execute("UPDATE acp_threads SET state=? WHERE thread_id=?", (state, tid))
        await asyncio.to_thread(write)

    async def shutdown(self):
        for turn in list(self.turns.values()):
            turn.cancelled = True
            if turn.task:
                turn.task.cancel()
        await asyncio.gather(*(t.task for t in self.turns.values() if t.task), return_exceptions=True)
