"""Handoffs between Bots and the context they carry (docs/bot-design.md section 16).

A handoff sends a conversation's context to another Bot, either as the first message
of a new conversation with it or as a message in one of its existing conversations
(which is also how work is handed back). The context package is plain text, so every
kind of Bot can take it: API Bots, and Harness Bots on any machine.

  context package = who hands over and why
                  + the source Bot, conversation and folder
                  + the latest messages (text, plus which tools were used), within a budget
                  + uncommitted changes in the folder (Harness Bots with a Git folder)
                  + shared memory for the target Bot (memory.py)
                  + how to write memory and propose a handoff

Agents propose a handoff by writing a ```fanxin-handoff block in a reply; the proposal
waits for the user to accept it (no automatic relay yet: see the group chat plan in
section 14 for relay limits).
"""
import hashlib
import re
import secrets
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import bot_events as ev

SCHEMA = """
CREATE TABLE IF NOT EXISTS handoffs (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK (state IN ('proposed','running','done','dismissed')),
    from_thread TEXT NOT NULL,
    from_bot TEXT,
    to_bot TEXT,
    to_thread TEXT,
    target_name TEXT,
    note TEXT,
    proposed_by TEXT,
    source_message TEXT,
    content_hash TEXT,
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_handoffs_hash ON handoffs(owner_id, content_hash);
CREATE INDEX IF NOT EXISTS idx_handoffs_from ON handoffs(owner_id, from_thread);
CREATE INDEX IF NOT EXISTS idx_handoffs_to ON handoffs(owner_id, to_thread);
CREATE INDEX IF NOT EXISTS idx_handoffs_state ON handoffs(owner_id, state, created_at DESC);
"""

HEADER = "【繁星转交】"
DEFAULT_BUDGET = 20_000
MIN_BUDGET, MAX_BUDGET = 2_000, 90_000   # HAPI takes messages up to 100 000 characters.
MESSAGE_LIMIT = 4_000
MAX_NOTE = 4_000
HANDOFF_BLOCK = re.compile(r"```fanxin-handoff[^\n]*\n(.*?)```", re.S)
TARGET_LINE = re.compile(r"\s*(目标|target|bot)\s*[:：]\s*(.*)", re.I)
TEMPLATE_TASK = "要它做的事"
PROTOCOL = """## 繁星约定
- 了解到关于用户的事（偏好、习惯、背景、做过的决定），在回复里单独写一个代码块，记到用户的那份记忆里，所有 Bot 共享：
```fanxin-memory
标题：一句话标题
要记住的内容
```
  只有你自己以后用得上的，加一行“范围：自己”（别的 Bot 看不到）；属于这个目录的项目约定，加一行“范围：本目录”。你自己的工作笔记照常用你原有的记忆方式。
- 想把工作交给另一个 Bot，在回复里单独写（用户确认后转交，并附上这次对话）：
```fanxin-handoff
目标：Bot 名称
要它做的事
```"""


class HandoffCreate(BaseModel):
    bot_id: str | None = None
    thread_id: str | None = None
    note: str = ""
    title: str | None = None
    include_memory: bool = True
    include_changes: bool = True
    max_chars: int = DEFAULT_BUDGET


class HandoffAccept(BaseModel):
    bot_id: str | None = None
    thread_id: str | None = None
    note: str | None = None
    include_memory: bool = True
    include_changes: bool = True
    max_chars: int = DEFAULT_BUDGET


def now():
    return int(time.time())


def parse_blocks(text):
    """```fanxin-handoff blocks in a reply: [{target, task}]."""
    found = []
    for raw in HANDOFF_BLOCK.findall(text or "")[:5]:
        target, body = None, []
        for line in raw.splitlines():
            header = TARGET_LINE.fullmatch(line) if not body and target is None else None
            if header:
                target = header[2].strip()[:100] or None
                continue
            if body or line.strip():
                body.append(line)
        task = "\n".join(body).strip()[:MAX_NOTE]
        if task and task != TEMPLATE_TASK:
            found.append({"target": target, "task": task})
    return found


def shorten(text, limit=MESSAGE_LIMIT):
    if len(text) <= limit:
        return text
    head = limit * 3 // 4
    return text[:head] + "\n…（中间省略）…\n" + text[-(limit - head):]


def render_message(message, bot_name):
    """One message of the transcript as markdown, or None when it has nothing to pass on."""
    text = ev.message_text(message)
    tools, files = {}, []
    for part in message.get("parts") or []:
        if part.get("type") == "tool":
            tools[part.get("name") or "工具"] = tools.get(part.get("name") or "工具", 0) + 1
        elif part.get("type") == "attachment":
            files.append(part.get("name") or part.get("filename") or "附件")
    extra = []
    if tools:
        extra.append("用了工具：" + "、".join(f"{name}×{count}" if count > 1 else name for name, count in tools.items()))
    if files:
        extra.append("附件：" + "、".join(files[:10]))
    if not text and not extra:
        return None
    who = "用户" if message.get("role") == "user" else bot_name
    body = shorten(text) if text else ""
    note = f"（{'；'.join(extra)}）" if extra else ""
    return f"### {who}\n{body}{chr(10) if body and note else ''}{note}".rstrip()


class Handoff:
    def __init__(self, bots, memory):
        self.bots = bots
        self.memory = memory
        self.db = bots.db
        with self.db() as conn:
            conn.executescript(SCHEMA)

    # ------------------------------------------------------------ rows

    def bot_names(self, user):
        with self.db() as conn:
            return {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM bots WHERE owner_id=?", (user["id"],))}

    def public(self, row, names):
        def bot(bot_id):
            return {"id": bot_id, "name": names.get(bot_id)} if bot_id else None
        return {"id": row["id"], "state": row["state"], "from_thread": row["from_thread"], "from_bot": bot(row["from_bot"]),
                "to_bot": bot(row["to_bot"]), "to_thread": row["to_thread"], "target_name": row["target_name"],
                "note": row["note"], "source_message": row["source_message"], "error": row["error"],
                "proposed_by": ({"type": "bot", **bot(row["proposed_by"])} if row["proposed_by"] else {"type": "user"}),
                "created_at": row["created_at"] * 1000, "updated_at": row["updated_at"] * 1000}

    def row(self, user, handoff_id):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM handoffs WHERE id=? AND owner_id=?", (handoff_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(404, "Handoff not found")
        return row

    def for_thread(self, user, tid):
        self.bots.resolve(user, tid)
        names = self.bot_names(user)
        with self.db() as conn:
            incoming = conn.execute("SELECT * FROM handoffs WHERE owner_id=? AND to_thread=? ORDER BY created_at DESC",
                                    (user["id"], tid)).fetchall()
            outgoing = conn.execute("SELECT * FROM handoffs WHERE owner_id=? AND from_thread=? ORDER BY created_at DESC",
                                    (user["id"], tid)).fetchall()
        return {"incoming": [self.public(r, names) for r in incoming], "outgoing": [self.public(r, names) for r in outgoing]}

    def listing(self, user, state=None, limit=50):
        if state and state not in {"proposed", "running", "done", "dismissed"}:
            raise HTTPException(422, "未知的状态")
        with self.db() as conn:
            rows = conn.execute("SELECT * FROM handoffs WHERE owner_id=? " + ("AND state=? " if state else "")
                                + "ORDER BY created_at DESC LIMIT ?", (user["id"], *((state,) if state else ()), limit)).fetchall()
        names = self.bot_names(user)
        return {"items": [self.public(r, names) for r in rows]}

    # ------------------------------------------------------------ context package

    def bot_label(self, bot):
        if bot["runtime"] == "direct":
            return f"{bot['name']}（直接调用 {bot['model'] or 'API'}）"
        machine = self.bots.machine_name(bot)
        return f"{bot['name']}（{bot['harness']}，{machine}）"

    def folder(self, bot):
        device = self.bots.device_or_none(bot["device_id"])
        if bot["runtime"] != "harness" or not device or not bot["workspace_id"]:
            return None
        row = self.bots.workspace_row(device, bot["workspace_id"])
        return {"path": row["path"], "machine": device["name"], "key": f"{device['id']}:{row['id']}"} if row else None

    async def changes(self, user, tid, bot):
        """Uncommitted changes as markdown lines, or None when there is nothing to read."""
        kind = tid[:1]
        device = self.bots.device_or_none(bot["device_id"])
        if kind != "h" or not self.bots.capabilities(bot, device).get("git_changes"):
            return None
        try:
            data = await self.bots.git_changes(user, tid)
        except HTTPException:
            return None
        if not data["files"]:
            return None
        lines = [f"## 未提交的改动（{'分支 ' + data['branch'] + '，' if data.get('branch') else ''}"
                 f"+{data['insertions']} −{data['deletions']}）"]
        for f in data["files"][:60]:
            stat = "二进制" if f.get("binary") else f"+{f.get('insertions') or 0} −{f.get('deletions') or 0}"
            lines.append(f"- {f.get('status') or '?'} {f['path']}（{stat}{'，已暂存' if f.get('staged') else ''}）")
        if len(data["files"]) > 60 or data.get("truncated"):
            lines.append(f"- ……另有 {len(data['files']) - 60} 个文件")
        return "\n".join(lines)

    async def package(self, user, tid, *, target_bot=None, note="", include_memory=True, include_changes=True,
                      max_chars=DEFAULT_BUDGET):
        """The context package for handing thread `tid` to `target_bot` (or a preview without one)."""
        budget = max(MIN_BUDGET, min(int(max_chars or DEFAULT_BUDGET), MAX_BUDGET))
        detail = await self.bots.thread_detail(user, tid)   # also collects memory and proposals from it
        source_bot = self.bots.owned_bot(user, detail["bot"]["id"])
        thread = detail["thread"]
        note = (note or "").strip()[:MAX_NOTE]
        head = [f"{HEADER}{source_bot['name']} → {target_bot['name'] if target_bot else '下一个 Bot'}",
                note or "请接着处理下面这件事。", "", "## 来源", f"- Bot：{self.bot_label(source_bot)}",
                f"- 对话：{thread.get('title') or '未命名对话'}（{tid}）"]
        source_folder = self.folder(source_bot)
        if source_folder:
            head.append(f"- 工作目录：{source_folder['path']}（{source_folder['machine']}）")
            target_folder = self.folder(target_bot) if target_bot else None
            if target_bot and target_folder and target_folder["key"] == source_folder["key"]:
                head.append("- 你和它在同一台机器的同一个目录里，可以直接查看这些文件。")
            elif target_bot:
                head.append("- 你看不到这个目录里的文件，需要的内容都在下面。")
        sections = ["\n".join(head)]
        tail = []
        if include_changes:
            changes = await self.changes(user, tid, source_bot)
            if changes:
                tail.append(changes)
        memory_count = 0
        if include_memory and target_bot is not None:
            block = self.memory.block(user, target_bot)
            if block["text"]:
                tail.append("## 共享记忆\n" + block["text"])
                memory_count = block["count"]
        if target_bot is not None:
            with self.db() as conn:
                names = [r["name"] for r in conn.execute(
                    "SELECT name FROM bots WHERE owner_id=? AND archived=0 AND id<>? AND migration_key IS NOT 'unsorted' "
                    "ORDER BY pinned DESC, sort_order, created_at", (user["id"], target_bot["id"]))]
            tail.append(PROTOCOL + (f"\n可以转交的 Bot：{'、'.join(names[:30])}" if names else ""))
        fixed = sum(len(s) + 2 for s in sections + tail)
        room = max(budget - fixed - 40, 500)
        rendered, used, omitted = [], 0, 0
        messages = detail.get("messages") or []
        for message in reversed(messages):
            text = render_message(message, source_bot["name"])
            if text is None:
                continue
            if used + len(text) + 2 > room:
                omitted += 1
                continue
            rendered.append(text)
            used += len(text) + 2
        rendered.reverse()
        older = bool(detail.get("next_cursor"))
        title = f"## 之前的对话（最近 {len(rendered)} 条" + (f"，省略了更早的 {omitted} 条" if omitted else "") \
            + ("，更早的消息没有带上" if older and not omitted else "") + "）"
        sections.append(title + "\n" + ("\n\n".join(rendered) if rendered else "（没有可带上的消息）"))
        text = "\n\n".join(sections + tail)
        return {"text": text[:MAX_BUDGET], "source_bot": source_bot, "source_title": thread.get("title"),
                "stats": {"messages": len(rendered), "omitted": omitted, "older": older, "memory": memory_count,
                          "chars": len(text)}}

    # ------------------------------------------------------------ handing over

    def target(self, user, bot_id, thread_id, source_tid):
        """(bot, thread_id or None) a handoff goes to."""
        if thread_id:
            if thread_id == source_tid:
                raise HTTPException(422, "不能转交给同一个对话")
            _, _, _, bot = self.bots.resolve(user, thread_id)
            if bot_id and bot_id != bot["id"]:
                raise HTTPException(422, "这个对话不属于所选的 Bot")
            return bot, thread_id
        if not bot_id:
            raise HTTPException(422, "请选择要转交的 Bot")
        bot = self.bots.owned_bot(user, bot_id)
        if bot["archived"]:
            raise HTTPException(409, "Bot 已归档")
        return bot, None

    async def deliver(self, user, source_tid, bot, thread_id, request, *, note, title, include_memory, include_changes,
                      max_chars):
        package = await self.package(user, source_tid, target_bot=bot, note=note, include_memory=include_memory,
                                     include_changes=include_changes, max_chars=max_chars)
        bots = self.bots
        if thread_id:
            await bots.send(user, thread_id, bots.message_body(package["text"]), request)
        else:
            label = (title or "").strip() or f"转自 {package['source_bot']['name']}：{package['source_title'] or '对话'}"
            created = await bots.create_thread(user, bot, bots.thread_body(package["text"], label[:100]), request)
            thread_id = created["thread_id"]
        return thread_id, package

    async def handoff(self, user, tid, req, request):
        """The user hands thread `tid` to another Bot."""
        _, _, _, source_bot = self.bots.resolve(user, tid)
        bot, thread_id = self.target(user, req.bot_id, req.thread_id, tid)
        thread_id, package = await self.deliver(user, tid, bot, thread_id, request, note=req.note, title=req.title,
                                                include_memory=req.include_memory, include_changes=req.include_changes,
                                                max_chars=req.max_chars)
        handoff_id = "ho_" + secrets.token_urlsafe(9)
        stamp = now()
        with self.db() as conn:
            conn.execute("""INSERT INTO handoffs(id,owner_id,state,from_thread,from_bot,to_bot,to_thread,note,created_at,updated_at)
                VALUES(?,?,'done',?,?,?,?,?,?,?)""", (handoff_id, user["id"], tid, source_bot["id"], bot["id"], thread_id,
                                                      (req.note or "").strip()[:MAX_NOTE] or None, stamp, stamp))
        return {"handoff": self.public(self.row(user, handoff_id), self.bot_names(user)), "thread_id": thread_id,
                "context": package["stats"]}

    async def accept(self, user, handoff_id, req, request):
        """Carry out a handoff an agent proposed."""
        row = self.row(user, handoff_id)
        if row["state"] != "proposed":
            raise HTTPException(409, "这个转交已经处理过了")
        bot, thread_id = self.target(user, req.bot_id or (None if req.thread_id else row["to_bot"]), req.thread_id,
                                     row["from_thread"])
        note = req.note if req.note is not None else row["note"]
        with self.db() as conn:
            claimed = conn.execute("UPDATE handoffs SET state='running', updated_at=? WHERE id=? AND owner_id=? AND state='proposed'",
                                   (now(), handoff_id, user["id"])).rowcount
        if not claimed:
            raise HTTPException(409, "这个转交已经处理过了")
        try:
            thread_id, package = await self.deliver(user, row["from_thread"], bot, thread_id, request, note=note, title=None,
                                                    include_memory=req.include_memory, include_changes=req.include_changes,
                                                    max_chars=req.max_chars)
        except Exception as error:
            message = str(error.detail) if isinstance(error, HTTPException) else "转交失败"
            with self.db() as conn:
                conn.execute("UPDATE handoffs SET state='proposed', error=?, updated_at=? WHERE id=?",
                             (message[:300], now(), handoff_id))
            raise
        with self.db() as conn:
            conn.execute("UPDATE handoffs SET state='done', to_bot=?, to_thread=?, note=?, error=NULL, updated_at=? WHERE id=?",
                         (bot["id"], thread_id, (note or "").strip()[:MAX_NOTE] or None, now(), handoff_id))
        return {"handoff": self.public(self.row(user, handoff_id), self.bot_names(user)), "thread_id": thread_id,
                "context": package["stats"]}

    def dismiss(self, user, handoff_id):
        row = self.row(user, handoff_id)
        if row["state"] != "proposed":
            raise HTTPException(409, "这个转交已经处理过了")
        with self.db() as conn:
            conn.execute("UPDATE handoffs SET state='dismissed', updated_at=? WHERE id=? AND state='proposed'",
                         (now(), handoff_id))
        return self.public(self.row(user, handoff_id), self.bot_names(user))

    # ------------------------------------------------------------ proposals written by agents

    def collect(self, user, tid, bot, messages):
        """Record ```fanxin-handoff blocks in the assistant replies of a conversation as proposals."""
        created = []
        with self.db() as conn:
            bots = conn.execute("SELECT id, name FROM bots WHERE owner_id=? AND archived=0", (user["id"],)).fetchall()
        by_name = {}
        for b in bots:
            by_name.setdefault(b["name"].strip().lower(), b["id"])
        for message in messages or []:
            if message.get("role") != "assistant":
                continue
            for found in parse_blocks(ev.message_text(message)):
                digest = hashlib.sha256(f"{tid}\x00{message.get('id')}\x00{found['target']}\x00{found['task']}".encode()).hexdigest()
                to_bot = by_name.get((found["target"] or "").strip().lower())
                stamp = now()
                handoff_id = "ho_" + secrets.token_urlsafe(9)
                with self.db() as conn:
                    inserted = conn.execute("""INSERT OR IGNORE INTO handoffs(id,owner_id,state,from_thread,from_bot,to_bot,target_name,
                        note,proposed_by,source_message,content_hash,created_at,updated_at) VALUES(?,?,'proposed',?,?,?,?,?,?,?,?,?,?)""",
                                            (handoff_id, user["id"], tid, bot["id"], to_bot, found["target"], found["task"],
                                             bot["id"], message.get("id"), digest, stamp, stamp)).rowcount
                if inserted:
                    created.append(handoff_id)
        return created


def install(app, bots, memory):
    handoffs = Handoff(bots, memory)
    router = APIRouter()
    current = bots.current

    @router.get("/api/threads/{tid}/context")
    async def thread_context(tid: str, request: Request, bot_id: str | None = None, note: str = "",
                             include_memory: bool = True, include_changes: bool = True, max_chars: int = DEFAULT_BUDGET):
        """Preview the context package a handoff of this conversation would send."""
        user = current(request)
        target = bots.owned_bot(user, bot_id) if bot_id else None
        package = await handoffs.package(user, tid, target_bot=target, note=note, include_memory=include_memory,
                                         include_changes=include_changes, max_chars=max_chars)
        return {"text": package["text"], "stats": package["stats"]}

    @router.post("/api/threads/{tid}/handoff")
    async def thread_handoff(tid: str, req: HandoffCreate, request: Request):
        return await handoffs.handoff(current(request, True), tid, req, request)

    @router.get("/api/threads/{tid}/handoffs")
    async def thread_handoffs(tid: str, request: Request):
        return handoffs.for_thread(current(request), tid)

    @router.get("/api/handoffs")
    async def list_handoffs(request: Request, state: str | None = None, limit: int = 50):
        return handoffs.listing(current(request), state, max(1, min(limit, 200)))

    @router.post("/api/handoffs/{handoff_id}/accept")
    async def accept_handoff(handoff_id: str, req: HandoffAccept, request: Request):
        return await handoffs.accept(current(request, True), handoff_id, req, request)

    @router.post("/api/handoffs/{handoff_id}/dismiss")
    async def dismiss_handoff(handoff_id: str, request: Request):
        return handoffs.dismiss(current(request, True), handoff_id)

    app.include_router(router)

    async def observe(user, tid, bot, messages):
        handoffs.collect(user, tid, bot, messages)

    bots.observers.append(observe)
    bots.handoff = handoffs
    return handoffs
