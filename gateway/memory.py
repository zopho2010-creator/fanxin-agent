"""Memory for a user's Bots (docs/bot-design.md section 16).

Two kinds of memory, told apart by scope:

  user       memory about the user, one copy shared by every Bot (preferences, habits,
             background, decisions): what one Bot learns about the user, all of them know
  bot        a Bot's own memory, which only that Bot reads
  workspace  notes about one project folder, read by every Harness Bot working in it

Harness agents (Claude Code, Codex, ...) also keep their own native memory on their
machine; fanxin does not replace it.

Entry points (the details of ranking and automatic injection come later):
  - REST: /api/memory (list, search, create, edit, delete)
  - "Remember this": /api/threads/{tid}/remember saves a message of a conversation
  - Agents: a reply containing a ```fanxin-memory block is saved when fanxin reads the
    conversation (opening it, a finished turn while it is open, a handoff)
  - Handoffs include the memory block, so the next Bot starts with it
"""
import hashlib
import json
import re
import secrets
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import bot_events as ev

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    scope TEXT NOT NULL CHECK (scope IN ('user','bot','workspace')),
    scope_ref TEXT,
    kind TEXT NOT NULL DEFAULT 'note',
    title TEXT,
    content TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '[]',
    pinned INTEGER NOT NULL DEFAULT 0,
    author_bot TEXT,
    source_thread TEXT,
    source_message TEXT,
    content_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_hash ON memories(owner_id, content_hash);
CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(owner_id, scope, scope_ref, updated_at DESC);
"""

SCOPES = ("user", "bot", "workspace")
KINDS = ("note", "fact", "preference", "decision", "handoff")
KIND_LABELS = {"note": "笔记", "fact": "事实", "preference": "偏好", "decision": "决定", "handoff": "转交"}
MAX_CONTENT = 8000
MAX_TITLE = 120
MAX_PER_USER = 5000
BLOCK_BUDGET = 4000
# ```fanxin-memory blocks an agent writes in a reply. The optional header lines set title, scope and kind.
MEMORY_BLOCK = re.compile(r"```fanxin-memory[^\n]*\n(.*?)```", re.S)
HEADER = re.compile(r"\s*(标题|title|范围|scope|类型|kind)\s*[:：]\s*(.*)", re.I)
SCOPE_LABELS = {"user": "关于用户（所有 Bot 共享）", "bot": "你自己的记忆", "workspace": "这个目录的记忆"}
SCOPE_WORDS = {"用户": "user", "关于用户": "user", "全部": "user", "所有": "user", "user": "user",
               "自己": "bot", "我": "bot", "本bot": "bot", "bot": "bot", "self": "bot",
               "本目录": "workspace", "目录": "workspace", "workspace": "workspace"}
KIND_WORDS = {**{k: k for k in KINDS}, **{v: k for k, v in KIND_LABELS.items()}}
TEMPLATE_CONTENT = "要记住的内容"   # The example in the instructions; an echo of it is not a memory.


class MemoryCreate(BaseModel):
    content: str
    title: str | None = None
    kind: str = "note"
    scope: str = "user"
    bot_id: str | None = None
    tags: list[str] = []
    pinned: bool = False


class MemoryUpdate(BaseModel):
    content: str | None = None
    title: str | None = None
    kind: str | None = None
    scope: str | None = None
    bot_id: str | None = None
    tags: list[str] | None = None
    pinned: bool | None = None


class RememberBody(BaseModel):
    message_id: str | None = None
    text: str | None = None
    title: str | None = None
    kind: str = "note"
    scope: str = "user"
    pinned: bool = False


def now():
    return int(time.time())


def content_hash(scope, scope_ref, content):
    normalized = re.sub(r"\s+", " ", content).strip()
    return hashlib.sha256(f"{scope}\x00{scope_ref or ''}\x00{normalized}".encode()).hexdigest()


def parse_blocks(text):
    """```fanxin-memory blocks in a reply: [{title, scope, kind, content}]."""
    found = []
    for raw in MEMORY_BLOCK.findall(text or "")[:20]:
        title, scope, kind, body = None, None, None, []
        for line in raw.splitlines():
            header = HEADER.fullmatch(line) if not body else None
            if header:
                key, value = header[1].lower(), header[2].strip()
                if key in {"标题", "title"}:
                    title = value[:MAX_TITLE] or None
                elif key in {"范围", "scope"}:
                    scope = SCOPE_WORDS.get(value.lower().replace(" ", ""))
                else:
                    kind = KIND_WORDS.get(value.lower())
                continue
            if body or line.strip():
                body.append(line)
        content = "\n".join(body).strip()
        if content and content != TEMPLATE_CONTENT:
            found.append({"title": title, "scope": scope or "user", "kind": kind or "note", "content": content[:MAX_CONTENT]})
    return found


class Memory:
    def __init__(self, bots):
        self.bots = bots
        self.db = bots.db
        with self.db() as conn:
            conn.executescript(SCHEMA)

    # ------------------------------------------------------------ scope

    def scope_ref(self, user, scope, bot_id):
        if scope not in SCOPES:
            raise HTTPException(422, "范围只能是 user、bot 或 workspace")
        if scope == "user":
            return None
        if not bot_id:
            raise HTTPException(422, "请选择 Bot")
        bot = self.bots.owned_bot(user, bot_id)
        if scope == "bot":
            return bot["id"]
        if bot["runtime"] != "harness" or not bot["device_id"] or not bot["workspace_id"]:
            raise HTTPException(422, "这个 Bot 没有工作目录，不能记到“本目录”")
        return f"{bot['device_id']}:{bot['workspace_id']}"

    @staticmethod
    def bot_refs(bot):
        """(scope, scope_ref) pairs a Bot reads, besides the user-wide ones."""
        refs = [("bot", bot["id"])]
        if bot["runtime"] == "harness" and bot["device_id"] and bot["workspace_id"]:
            refs.append(("workspace", f"{bot['device_id']}:{bot['workspace_id']}"))
        return refs

    # ------------------------------------------------------------ rows

    def bot_names(self, user):
        with self.db() as conn:
            return {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM bots WHERE owner_id=?", (user["id"],))}

    def public(self, row, names=None):
        names = names or {}
        item = {"id": row["id"], "scope": row["scope"], "kind": row["kind"], "title": row["title"],
                "content": row["content"], "tags": json.loads(row["tags"] or "[]"), "pinned": bool(row["pinned"]),
                "source_thread": row["source_thread"], "source_message": row["source_message"],
                "created_at": row["created_at"] * 1000, "updated_at": row["updated_at"] * 1000,
                "author": ({"type": "bot", "id": row["author_bot"], "name": names.get(row["author_bot"])}
                           if row["author_bot"] else {"type": "user"})}
        if row["scope"] == "bot":
            item["bot_id"] = row["scope_ref"]
            item["bot_name"] = names.get(row["scope_ref"])
        elif row["scope"] == "workspace":
            device_id, _, workspace_id = (row["scope_ref"] or "").partition(":")
            item["workspace"] = {"device_id": device_id, "workspace_id": workspace_id}
        return item

    def row(self, user, memory_id):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id=? AND owner_id=?", (memory_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(404, "Memory not found")
        return row

    @staticmethod
    def clean(content, title, kind, tags):
        content = (content or "").strip()
        if not content:
            raise HTTPException(422, "记忆内容不能为空")
        if len(content) > MAX_CONTENT:
            raise HTTPException(422, f"记忆内容不能超过 {MAX_CONTENT} 字")
        if kind not in KINDS:
            raise HTTPException(422, "未知的记忆类型")
        tags = [t.strip()[:32] for t in tags or [] if isinstance(t, str) and t.strip()]
        if len(tags) > 10:
            raise HTTPException(422, "标签最多 10 个")
        return content, ((title or "").strip()[:MAX_TITLE] or None), kind, tags

    def add(self, user, *, content, title=None, kind="note", scope="user", bot_id=None, tags=(), pinned=False,
            author_bot=None, source_thread=None, source_message=None, scope_ref=None):
        """Save a memory; an identical one in the same scope is returned instead of a copy."""
        content, title, kind, tags = self.clean(content, title, kind, tags)
        ref = scope_ref if scope_ref is not None or scope == "user" else self.scope_ref(user, scope, bot_id)
        digest = content_hash(scope, ref, content)
        stamp = now()
        with self.db() as conn:
            existing = conn.execute("SELECT * FROM memories WHERE owner_id=? AND content_hash=?", (user["id"], digest)).fetchone()
            if existing:
                return existing, False
            if conn.execute("SELECT COUNT(*) FROM memories WHERE owner_id=?", (user["id"],)).fetchone()[0] >= MAX_PER_USER:
                raise HTTPException(409, "记忆太多了，请先删掉一些")
            memory_id = "mem_" + secrets.token_urlsafe(9)
            conn.execute("""INSERT INTO memories(id,owner_id,scope,scope_ref,kind,title,content,tags,pinned,author_bot,
                source_thread,source_message,content_hash,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (memory_id, user["id"], scope, ref, kind, title, content, json.dumps(tags, ensure_ascii=False),
                          int(bool(pinned)), author_bot, source_thread, source_message, digest, stamp, stamp))
            return conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone(), True

    def update(self, user, memory_id, req):
        row = self.row(user, memory_id)
        fields = req.model_fields_set
        content = req.content if "content" in fields and req.content is not None else row["content"]
        title = req.title if "title" in fields else row["title"]
        kind = req.kind if "kind" in fields and req.kind is not None else row["kind"]
        tags = req.tags if "tags" in fields and req.tags is not None else json.loads(row["tags"] or "[]")
        content, title, kind, tags = self.clean(content, title, kind, tags)
        scope, ref = row["scope"], row["scope_ref"]
        if "scope" in fields and req.scope is not None:
            scope = req.scope
            ref = self.scope_ref(user, scope, req.bot_id)
        pinned = int(bool(req.pinned)) if "pinned" in fields and req.pinned is not None else row["pinned"]
        digest = content_hash(scope, ref, content)
        with self.db() as conn:
            clash = conn.execute("SELECT id FROM memories WHERE owner_id=? AND content_hash=? AND id<>?",
                                 (user["id"], digest, memory_id)).fetchone()
            if clash:
                raise HTTPException(409, "已经有一条相同的记忆")
            conn.execute("""UPDATE memories SET scope=?, scope_ref=?, kind=?, title=?, content=?, tags=?, pinned=?,
                content_hash=?, updated_at=? WHERE id=? AND owner_id=?""",
                         (scope, ref, kind, title, content, json.dumps(tags, ensure_ascii=False), pinned, digest, now(),
                          memory_id, user["id"]))
        return self.row(user, memory_id)

    def delete(self, user, memory_id):
        self.row(user, memory_id)
        with self.db() as conn:
            conn.execute("DELETE FROM memories WHERE id=? AND owner_id=?", (memory_id, user["id"]))
        return {"ok": True}

    def search(self, user, q=None, scope=None, bot_id=None, limit=100, offset=0):
        sql, args = "SELECT * FROM memories WHERE owner_id=?", [user["id"]]
        if scope:
            if scope not in SCOPES:
                raise HTTPException(422, "范围只能是 user、bot 或 workspace")
            sql += " AND scope=?"
            args.append(scope)
        if bot_id:
            bot = self.bots.owned_bot(user, bot_id)
            refs = self.bot_refs(bot)
            sql += " AND (scope='user' OR " + " OR ".join("(scope=? AND scope_ref=?)" for _ in refs) + ")"
            args += [v for pair in refs for v in pair]
        if q and q.strip():
            like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            sql += " AND (content LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')"
            args += [like, like, like]
        sql += " ORDER BY pinned DESC, updated_at DESC, id LIMIT ? OFFSET ?"
        args += [limit + 1, offset]
        with self.db() as conn:
            rows = conn.execute(sql, args).fetchall()
        names = self.bot_names(user)
        return {"items": [self.public(r, names) for r in rows[:limit]],
                "next_offset": offset + limit if len(rows) > limit else None}

    # ------------------------------------------------------------ context for a Bot

    def for_bot(self, user, bot, limit=200):
        refs = self.bot_refs(bot)
        clause = " OR ".join("(scope=? AND scope_ref=?)" for _ in refs)
        with self.db() as conn:
            return conn.execute(f"SELECT * FROM memories WHERE owner_id=? AND (scope='user' OR {clause}) "
                                "ORDER BY pinned DESC, updated_at DESC, id LIMIT ?",
                                (user["id"], *[v for pair in refs for v in pair], limit)).fetchall()

    def block(self, user, bot, budget=BLOCK_BUDGET):
        """The memory section a Bot receives, grouped as about-the-user / its own / this folder;
        pinned first, newest next, within `budget` chars."""
        rows = self.for_bot(user, bot)
        names = self.bot_names(user)
        lines, used, skipped, count = [], 0, 0, 0
        for scope in SCOPES:
            picked = self.block_lines([r for r in rows if r["scope"] == scope], names, budget - used)
            skipped += picked["skipped"]
            if picked["lines"]:
                section = [f"### {SCOPE_LABELS[scope]}", *picked["lines"]]
                lines += section
                used += sum(len(x) + 1 for x in section)
                count += len(picked["lines"])
        return {"text": "\n".join(lines), "count": count, "skipped": skipped}

    @staticmethod
    def block_lines(rows, names, budget):
        lines, used, skipped = [], 0, 0
        for r in rows:
            source = names.get(r["author_bot"]) or "某个 Bot" if r["author_bot"] else "用户"
            body = re.sub(r"\s*\n\s*", " / ", r["content"].strip())
            body = body if len(body) <= 600 else body[:600] + "…"
            line = (f"- [{KIND_LABELS.get(r['kind'], r['kind'])}{'·置顶' if r['pinned'] else ''}] "
                    f"{(r['title'] + '：') if r['title'] else ''}{body}（{source}记录）")
            if used + len(line) > budget:
                skipped += 1
                continue
            lines.append(line)
            used += len(line) + 1
        return {"lines": lines, "skipped": skipped}

    # ------------------------------------------------------------ writes from conversations

    def collect(self, user, tid, bot, messages):
        """Save ```fanxin-memory blocks from the assistant replies of a conversation."""
        created = []
        for message in messages or []:
            if message.get("role") != "assistant":
                continue
            for found in parse_blocks(ev.message_text(message)):
                scope = found["scope"]
                try:
                    ref = None if scope == "user" else self.scope_ref(user, scope, bot["id"])
                except HTTPException:
                    scope, ref = "bot", bot["id"]
                try:
                    row, new = self.add(user, content=found["content"], title=found["title"], kind=found["kind"],
                                        scope=scope, scope_ref=ref, author_bot=bot["id"], source_thread=tid,
                                        source_message=message.get("id"))
                except HTTPException:
                    continue
                if new:
                    created.append(row["id"])
        return created

    async def remember(self, user, tid, req):
        """Save a message of a conversation (or given text) as a memory written by the user."""
        bots = self.bots
        kind, ident, device_id, bot = bots.resolve(user, tid)
        text = (req.text or "").strip()
        if not text:
            if not req.message_id:
                raise HTTPException(422, "请选择一条消息")
            driver = bots.driver(kind)
            messages, _ = await driver.messages(user, bots.ref(kind, ident, device_id), bot, None, driver.window)
            message = next((m for m in messages if m["id"] == req.message_id), None)
            if message is None:
                raise HTTPException(404, "找不到这条消息")
            text = ev.message_text(message).strip()
        row, created = self.add(user, content=text[:MAX_CONTENT], title=req.title, kind=req.kind, scope=req.scope,
                                bot_id=bot["id"], pinned=req.pinned, source_thread=tid, source_message=req.message_id)
        return {"memory": self.public(row, self.bot_names(user)), "created": created}


def install(app, bots):
    memory = Memory(bots)
    router = APIRouter()
    current = bots.current

    @router.get("/api/memory")
    async def list_memory(request: Request, q: str | None = None, scope: str | None = None, bot_id: str | None = None,
                          limit: int = 100, offset: int = 0):
        return memory.search(current(request), q, scope, bot_id, max(1, min(limit, 500)), max(0, offset))

    @router.post("/api/memory")
    async def create_memory(req: MemoryCreate, request: Request):
        user = current(request, True)
        row, created = memory.add(user, content=req.content, title=req.title, kind=req.kind, scope=req.scope,
                                  bot_id=req.bot_id, tags=req.tags, pinned=req.pinned)
        return {"memory": memory.public(row, memory.bot_names(user)), "created": created}

    @router.get("/api/memory/{memory_id}")
    async def get_memory(memory_id: str, request: Request):
        user = current(request)
        return memory.public(memory.row(user, memory_id), memory.bot_names(user))

    @router.patch("/api/memory/{memory_id}")
    async def patch_memory(memory_id: str, req: MemoryUpdate, request: Request):
        user = current(request, True)
        return memory.public(memory.update(user, memory_id, req), memory.bot_names(user))

    @router.delete("/api/memory/{memory_id}")
    async def delete_memory(memory_id: str, request: Request):
        return memory.delete(current(request, True), memory_id)

    @router.post("/api/threads/{tid}/remember")
    async def remember(tid: str, req: RememberBody, request: Request):
        return await memory.remember(current(request, True), tid, req)

    app.include_router(router)

    async def observe(user, tid, bot, messages):
        memory.collect(user, tid, bot, messages)

    bots.observers.append(observe)
    bots.memory = memory
    return memory
