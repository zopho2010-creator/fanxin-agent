"""Group chats: several Bots working on one thing together (docs/bot-design.md section 14).

A group has members (the user's Bots, API and Harness alike), an optional coordinator and a
default Bot. The group record lives in `group_messages`; each member also has its own
conversation with the group (a normal Bot thread, `group_members.thread_id`) where it
receives what was said in the group and does its work. That thread keeps the member's
history, so each turn only sends the messages it has not seen yet; tool steps and
approvals stay in the member's thread, which the group links to.

Who speaks (section 14.2):
  - a user message @-mentioning members goes to them (several at once run in parallel);
    without a mention it goes to the coordinator, else the default Bot, else the first member;
  - a reply that @-mentions other members hands over to them;
  - after the coordinator's assignees have all replied, the coordinator gets a turn to sum up;
  - a round (one user message) allows `relay_limit` Bot-triggered turns, then pauses
    until the user continues or moves on.

Not yet: worktree isolation for Harness members in the same folder, and summarising long
histories with a model (older messages are left out by length instead).
"""
import asyncio
import contextlib
import json
import logging
import re
import secrets
import time
import types

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import bot_events as ev

log = logging.getLogger("fanxin.groups")

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    avatar_color TEXT,
    coordinator_bot TEXT,
    default_bot TEXT,
    relay_limit INTEGER NOT NULL DEFAULT 10,
    context_chars INTEGER NOT NULL DEFAULT 30000,
    pinned INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    last_read_id INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_groups_owner ON groups(owner_id, archived, updated_at DESC);
CREATE TABLE IF NOT EXISTS group_members (
    group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    bot_id TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
    display_name TEXT NOT NULL,
    role TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    thread_id TEXT,
    seen_id INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, bot_id)
);
CREATE TABLE IF NOT EXISTS group_rounds (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK (state IN ('running','paused','done','stopped','interrupted')),
    relays INTEGER NOT NULL DEFAULT 0,
    relay_limit INTEGER NOT NULL,
    queue TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_rounds_group ON group_rounds(group_id, created_at DESC);
CREATE TABLE IF NOT EXISTS group_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    round_id TEXT,
    speaker TEXT NOT NULL CHECK (speaker IN ('user','bot','system')),
    bot_id TEXT,
    content TEXT NOT NULL DEFAULT '',
    mentions TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'done' CHECK (state IN ('done','running','waiting','error')),
    member_thread TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_messages ON group_messages(group_id, id);
"""

MAX_MEMBERS = 12
MAX_TEXT = 20_000
MESSAGE_LIMIT = 6_000
EVERYONE = ("所有人", "全体成员", "all")
GROUP_ID = re.compile(r"grp_[A-Za-z0-9_-]{6,32}")


class MemberSpec(BaseModel):
    bot_id: str
    display_name: str | None = None
    role: str | None = None


class GroupCreate(BaseModel):
    name: str
    members: list[MemberSpec]
    coordinator_bot: str | None = None
    default_bot: str | None = None
    relay_limit: int = 10
    avatar_color: str | None = None


class GroupUpdate(BaseModel):
    name: str | None = None
    coordinator_bot: str | None = None
    default_bot: str | None = None
    relay_limit: int | None = None
    avatar_color: str | None = None
    pinned: bool | None = None
    archived: bool | None = None
    read: bool | None = None


class MemberUpdate(BaseModel):
    display_name: str | None = None
    role: str | None = None


class GroupPost(BaseModel):
    text: str


def now():
    return int(time.time())


def shorten(text, limit=MESSAGE_LIMIT):
    if len(text) <= limit:
        return text
    head = limit * 3 // 4
    return text[:head] + "\n…（中间省略）…\n" + text[-(limit - head):]


def find_mentions(text, members, speaker=None):
    """Members @-mentioned in `text`, in order of first mention. `members`: rows with bot_id and display_name."""
    names = sorted(((m["display_name"], m["bot_id"]) for m in members), key=lambda x: -len(x[0]))
    found = []
    for match in re.finditer(r"[@＠]", text or ""):
        rest = text[match.end():]
        if rest.startswith(EVERYONE):
            for m in members:
                if m["bot_id"] != speaker and m["bot_id"] not in found:
                    found.append(m["bot_id"])
            continue
        for name, bot_id in names:
            if rest.startswith(name) and bot_id != speaker and bot_id not in found:
                found.append(bot_id)
                break
    return found


def background_request(user):
    """What bots.create_thread / send / stop need from a request when the scheduler calls them."""
    return types.SimpleNamespace(headers={}, state=types.SimpleNamespace(user=user), query_params={})


class Groups:
    def __init__(self, bots):
        self.bots = bots
        self.db = bots.db
        self.tasks = {}        # group_id -> asyncio.Task running its current round
        self.listeners = {}    # group_id -> set of asyncio.Event
        with self.db() as conn:
            conn.executescript(SCHEMA)
            # A Gateway restart ends the rounds it was running.
            stamp = now()
            for row in conn.execute("SELECT id, group_id FROM group_rounds WHERE state='running'").fetchall():
                conn.execute("UPDATE group_rounds SET state='interrupted', updated_at=? WHERE id=?", (stamp, row["id"]))
            conn.execute("UPDATE group_messages SET state='error', content=CASE WHEN content='' THEN 'Gateway 重启，这一步被中断了' "
                         "ELSE content END, updated_at=? WHERE state IN ('running','waiting')", (stamp,))

    # ------------------------------------------------------------ change signals

    def changed(self, group_id):
        with self.db() as conn:
            conn.execute("UPDATE groups SET updated_at=? WHERE id=?", (now(), group_id))
        for event in list(self.listeners.get(group_id, ())):
            event.set()

    # ------------------------------------------------------------ rows

    def group_row(self, user, group_id):
        if not GROUP_ID.fullmatch(group_id or ""):
            raise HTTPException(404, "Group not found")
        with self.db() as conn:
            row = conn.execute("SELECT * FROM groups WHERE id=? AND owner_id=?", (group_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(404, "Group not found")
        return row

    def members(self, group_id):
        with self.db() as conn:
            return conn.execute("""SELECT m.*, b.name AS bot_name, b.avatar_color, b.runtime, b.harness, b.archived AS bot_archived
                FROM group_members m JOIN bots b ON b.id=m.bot_id WHERE m.group_id=? ORDER BY m.sort_order, m.display_name""",
                                (group_id,)).fetchall()

    def active_round(self, group_id):
        with self.db() as conn:
            return conn.execute("SELECT * FROM group_rounds WHERE group_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                                (group_id,)).fetchone()

    def message_public(self, row, members_by_bot):
        member = members_by_bot.get(row["bot_id"]) if row["bot_id"] else None
        role = {"user": "user", "bot": "assistant", "system": "system"}[row["speaker"]]
        parts = [{"type": "text", "text": row["content"]}] if row["content"] else []
        if row["speaker"] == "system" and parts:
            parts = [{"type": "notice", "kind": "group", "text": row["content"]}]
        item = {"id": f"g{row['id']}", "role": role, "created_at": row["created_at"] * 1000, "parts": parts,
                "state": row["state"], "mentions": json.loads(row["mentions"] or "[]"), "member_thread": row["member_thread"]}
        if member is not None or row["bot_id"]:
            item["speaker"] = {"bot_id": row["bot_id"], "name": member["display_name"] if member else "已移出的成员",
                               "avatar_color": member["avatar_color"] if member else None}
        return item

    def member_public(self, m, group):
        return {"bot_id": m["bot_id"], "display_name": m["display_name"], "role": m["role"], "bot_name": m["bot_name"],
                "avatar_color": m["avatar_color"], "runtime": m["runtime"], "harness": m["harness"],
                "thread_id": m["thread_id"], "archived": bool(m["bot_archived"]),
                "coordinator": m["bot_id"] == group["coordinator_bot"], "default": m["bot_id"] == group["default_bot"]}

    def round_public(self, row):
        if not row:
            return None
        return {"id": row["id"], "state": row["state"], "relays": row["relays"], "relay_limit": row["relay_limit"],
                "pending": json.loads(row["queue"] or "[]")}

    def group_state(self, group_id):
        with self.db() as conn:
            states = {r["state"] for r in conn.execute(
                "SELECT state FROM group_messages WHERE group_id=? AND state IN ('running','waiting')", (group_id,))}
        if "waiting" in states:
            return "waiting"
        if "running" in states or group_id in self.tasks:
            return "running"
        return "idle"

    def group_public(self, row, members=None, with_summary=True):
        members = self.members(row["id"]) if members is None else members
        item = {"id": row["id"], "thread_id": "g_" + row["id"], "name": row["name"], "avatar_color": row["avatar_color"],
                "coordinator_bot": row["coordinator_bot"], "default_bot": row["default_bot"], "relay_limit": row["relay_limit"],
                "pinned": bool(row["pinned"]), "archived": bool(row["archived"]), "created_at": row["created_at"] * 1000,
                "updated_at": row["updated_at"] * 1000, "members": [self.member_public(m, row) for m in members]}
        if with_summary:
            with self.db() as conn:
                last = conn.execute("SELECT * FROM group_messages WHERE group_id=? AND content<>'' ORDER BY id DESC LIMIT 1",
                                    (row["id"],)).fetchone()
            item["state"] = self.group_state(row["id"])
            item["unread"] = bool(last and last["id"] > row["last_read_id"] and last["speaker"] != "user")
            item["preview"] = ev.plain_preview(last["content"]) if last else None
            item["round"] = self.round_public(self.active_round(row["id"]))
        return item

    # ------------------------------------------------------------ create & edit

    def clean_members(self, user, specs):
        if not 1 <= len(specs) <= MAX_MEMBERS:
            raise HTTPException(422, f"群成员需要 1 到 {MAX_MEMBERS} 个")
        seen, names, cleaned = set(), set(), []
        for spec in specs:
            if spec.bot_id in seen:
                raise HTTPException(422, "同一个 Bot 只能加入一次")
            bot = self.bots.owned_bot(user, spec.bot_id)
            if bot["archived"]:
                raise HTTPException(409, f"「{bot['name']}」已归档")
            seen.add(bot["id"])
            base = (spec.display_name or bot["name"]).strip().lstrip("@＠")[:40] or bot["name"]
            name, n = base, 2
            while name.lower() in names:
                name, n = f"{base}{n}", n + 1
            names.add(name.lower())
            cleaned.append((bot["id"], name, (spec.role or "").strip()[:500] or None))
        return cleaned

    def check_roles(self, member_ids, coordinator, default):
        for value, label in ((coordinator, "协调者"), (default, "默认 Bot")):
            if value and value not in member_ids:
                raise HTTPException(422, f"{label}必须是群成员")

    def create(self, user, req):
        name = req.name.strip()[:60]
        if not name:
            raise HTTPException(422, "请给群起个名字")
        members = self.clean_members(user, req.members)
        self.check_roles({m[0] for m in members}, req.coordinator_bot, req.default_bot)
        limit = max(1, min(int(req.relay_limit), 50))
        group_id = "grp_" + secrets.token_urlsafe(9)
        stamp = now()
        with self.db() as conn:
            conn.execute("""INSERT INTO groups(id,owner_id,name,avatar_color,coordinator_bot,default_bot,relay_limit,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)""", (group_id, user["id"], name, req.avatar_color, req.coordinator_bot or None,
                                               req.default_bot or None, limit, stamp, stamp))
            conn.executemany("INSERT INTO group_members(group_id,bot_id,display_name,role,sort_order) VALUES(?,?,?,?,?)",
                             [(group_id, bot_id, display, role, i) for i, (bot_id, display, role) in enumerate(members)])
        return self.group_row(user, group_id)

    def update(self, user, group_id, req):
        row = self.group_row(user, group_id)
        fields = req.model_fields_set
        member_ids = {m["bot_id"] for m in self.members(group_id)}
        values = {}
        if "name" in fields and req.name is not None:
            if not req.name.strip():
                raise HTTPException(422, "请给群起个名字")
            values["name"] = req.name.strip()[:60]
        for key in ("coordinator_bot", "default_bot"):
            if key in fields:
                values[key] = getattr(req, key) or None
        self.check_roles(member_ids, values.get("coordinator_bot", row["coordinator_bot"]), values.get("default_bot", row["default_bot"]))
        if "relay_limit" in fields and req.relay_limit is not None:
            values["relay_limit"] = max(1, min(int(req.relay_limit), 50))
        for key in ("avatar_color",):
            if key in fields:
                values[key] = getattr(req, key)
        for key in ("pinned", "archived"):
            if key in fields and getattr(req, key) is not None:
                values[key] = int(bool(getattr(req, key)))
        if req.read:
            with self.db() as conn:
                last = conn.execute("SELECT COALESCE(MAX(id),0) FROM group_messages WHERE group_id=?", (group_id,)).fetchone()[0]
            values["last_read_id"] = last
        if values:
            with self.db() as conn:
                conn.execute(f"UPDATE groups SET {', '.join(k + '=?' for k in values)} WHERE id=? AND owner_id=?",
                             (*values.values(), group_id, user["id"]))
        return self.group_row(user, group_id)

    def delete(self, user, group_id):
        self.group_row(user, group_id)
        if group_id in self.tasks:
            raise HTTPException(409, "群里还有成员在处理，先停止再删除")
        with self.db() as conn:
            conn.execute("DELETE FROM groups WHERE id=? AND owner_id=?", (group_id, user["id"]))
        return {"ok": True}

    def add_member(self, user, group_id, spec):
        group = self.group_row(user, group_id)
        existing = self.members(group_id)
        specs = [MemberSpec(bot_id=m["bot_id"], display_name=m["display_name"]) for m in existing] + [spec]
        cleaned = self.clean_members(user, specs)
        bot_id, display, role = cleaned[-1]
        with self.db() as conn:
            conn.execute("INSERT INTO group_members(group_id,bot_id,display_name,role,sort_order) VALUES(?,?,?,?,?)",
                         (group_id, bot_id, display, role, len(existing)))
        self.system(group_id, None, f"{display} 加入了群")
        return self.group_public(group)

    def update_member(self, user, group_id, bot_id, req):
        group = self.group_row(user, group_id)
        members = self.members(group_id)
        member = next((m for m in members if m["bot_id"] == bot_id), None)
        if not member:
            raise HTTPException(404, "不是群成员")
        values = {}
        if "display_name" in req.model_fields_set and req.display_name:
            name = req.display_name.strip().lstrip("@＠")[:40]
            if not name or any(m["display_name"].lower() == name.lower() and m["bot_id"] != bot_id for m in members):
                raise HTTPException(422, "这个名字不能用或已被占用")
            values["display_name"] = name
        if "role" in req.model_fields_set:
            values["role"] = (req.role or "").strip()[:500] or None
        if values:
            with self.db() as conn:
                conn.execute(f"UPDATE group_members SET {', '.join(k + '=?' for k in values)} WHERE group_id=? AND bot_id=?",
                             (*values.values(), group_id, bot_id))
        return self.group_public(group)

    def remove_member(self, user, group_id, bot_id):
        group = self.group_row(user, group_id)
        members = self.members(group_id)
        member = next((m for m in members if m["bot_id"] == bot_id), None)
        if not member:
            raise HTTPException(404, "不是群成员")
        if len(members) == 1:
            raise HTTPException(409, "群里至少要有一个成员")
        with self.db() as conn:
            conn.execute("DELETE FROM group_members WHERE group_id=? AND bot_id=?", (group_id, bot_id))
            conn.execute("UPDATE groups SET coordinator_bot=CASE WHEN coordinator_bot=? THEN NULL ELSE coordinator_bot END, "
                         "default_bot=CASE WHEN default_bot=? THEN NULL ELSE default_bot END WHERE id=?", (bot_id, bot_id, group_id))
        self.system(group_id, None, f"{member['display_name']} 离开了群")
        return self.group_public(self.group_row(user, group["id"]))

    # ------------------------------------------------------------ messages

    def insert(self, group_id, round_id, speaker, bot_id=None, content="", state="done", mentions=(), member_thread=None):
        stamp = now()
        with self.db() as conn:
            message_id = conn.execute("""INSERT INTO group_messages(group_id,round_id,speaker,bot_id,content,mentions,state,member_thread,
                created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)""", (group_id, round_id, speaker, bot_id, content,
                                                                         json.dumps(list(mentions)), state, member_thread,
                                                                         stamp, stamp)).lastrowid
        self.changed(group_id)
        return message_id

    def set_message(self, group_id, message_id, **values):
        values["updated_at"] = now()
        if "mentions" in values:
            values["mentions"] = json.dumps(list(values["mentions"]))
        with self.db() as conn:
            conn.execute(f"UPDATE group_messages SET {', '.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), message_id))
        self.changed(group_id)

    def system(self, group_id, round_id, text):
        return self.insert(group_id, round_id, "system", content=text)

    def messages(self, user, group_id, before=None, limit=50):
        self.group_row(user, group_id)
        before_id = None
        if before:
            if not re.fullmatch(r"g\d+", before):
                raise HTTPException(400, "Invalid cursor")
            before_id = int(before[1:])
        with self.db() as conn:
            rows = conn.execute("SELECT * FROM group_messages WHERE group_id=? " + ("AND id<? " if before_id else "")
                                + "ORDER BY id DESC LIMIT ?", (group_id, *((before_id,) if before_id else ()), limit + 1)).fetchall()
        members = {m["bot_id"]: m for m in self.members(group_id)}
        more = len(rows) > limit
        items = [self.message_public(r, members) for r in reversed(rows[:limit])]
        return items, (items[0]["id"] if more and items else None)

    def detail(self, user, group_id):
        group = self.group_row(user, group_id)
        members = self.members(group_id)
        items, cursor = self.messages(user, group_id)
        return {"group": self.group_public(group, members), "messages": items, "next_cursor": cursor}

    def listing(self, user, include_archived=False):
        with self.db() as conn:
            rows = conn.execute("SELECT * FROM groups WHERE owner_id=? " + ("" if include_archived else "AND archived=0 ")
                                + "ORDER BY pinned DESC, updated_at DESC", (user["id"],)).fetchall()
        return [self.group_public(r) for r in rows]

    # ------------------------------------------------------------ rounds

    def first_speakers(self, group, members, text):
        mentioned = find_mentions(text, members)
        if mentioned:
            return mentioned
        ids = [m["bot_id"] for m in members]
        for choice in (group["coordinator_bot"], group["default_bot"]):
            if choice in ids:
                return [choice]
        return ids[:1]

    async def post(self, user, group_id, req):
        group = self.group_row(user, group_id)
        if group["archived"]:
            raise HTTPException(409, "群已归档")
        text = (req.text or "").strip()
        if not text:
            raise HTTPException(422, "消息不能为空")
        if len(text) > MAX_TEXT:
            raise HTTPException(422, f"消息不能超过 {MAX_TEXT} 字")
        if group_id in self.tasks:
            raise HTTPException(409, "群里还有成员在处理，等他们说完或先停止")
        members = self.members(group_id)
        paused = self.active_round(group_id)
        if paused and paused["state"] == "paused":
            with self.db() as conn:
                conn.execute("UPDATE group_rounds SET state='done', queue='[]', updated_at=? WHERE id=?", (now(), paused["id"]))
        round_id = "rnd_" + secrets.token_urlsafe(9)
        speakers = self.first_speakers(group, members, text)
        stamp = now()
        with self.db() as conn:
            conn.execute("INSERT INTO group_rounds(id,group_id,state,relays,relay_limit,queue,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                         (round_id, group_id, "running", 0, group["relay_limit"], "[]", stamp, stamp))
        mentioned = find_mentions(text, members)
        message_id = self.insert(group_id, round_id, "user", content=text, mentions=mentioned)
        with self.db() as conn:
            conn.execute("UPDATE groups SET last_read_id=? WHERE id=?", (message_id, group_id))
        wave = [{"bot_id": b, "reason": "用户 @ 了你" if b in mentioned else "用户在群里发了消息，由你来接"} for b in speakers]
        self.start(user, group_id, round_id, wave)
        return {"message_id": f"g{message_id}", "round_id": round_id, "speakers": speakers}

    def start(self, user, group_id, round_id, wave):
        task = asyncio.create_task(self.run_round(user, group_id, round_id, wave))
        self.tasks[group_id] = task
        task.add_done_callback(lambda t, gid=group_id: self.finished(gid, t))

    def finished(self, group_id, task):
        if self.tasks.get(group_id) is task:
            del self.tasks[group_id]
        if not task.cancelled() and task.exception():
            log.error("Group round failed", exc_info=task.exception())
        self.changed(group_id)

    def set_round(self, round_id, **values):
        values["updated_at"] = now()
        if "queue" in values:
            values["queue"] = json.dumps(values["queue"], ensure_ascii=False)
        with self.db() as conn:
            conn.execute(f"UPDATE group_rounds SET {', '.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), round_id))

    async def run_round(self, user, group_id, round_id, wave):
        """Run waves of members until nobody is handed over to, the relay limit is reached, or the round is stopped."""
        try:
            while wave:
                with self.db() as conn:
                    current = conn.execute("SELECT * FROM group_rounds WHERE id=?", (round_id,)).fetchone()
                    group = conn.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
                if not current or current["state"] != "running" or not group:
                    return
                members = {m["bot_id"]: m for m in self.members(group_id)}
                wave = [w for w in wave if w["bot_id"] in members]
                results = await asyncio.gather(*(self.turn(user, group, members, members[w["bot_id"]], round_id, w["reason"])
                                                 for w in wave))
                spoke = {w["bot_id"] for w in wave}
                following = []
                for w, mentions in zip(wave, results):
                    name = members[w["bot_id"]]["display_name"]
                    for bot_id in mentions or ():
                        if bot_id not in [f["bot_id"] for f in following]:
                            following.append({"bot_id": bot_id, "reason": f"{name} @ 了你"})
                coordinator = group["coordinator_bot"]
                if (not following and coordinator in members and coordinator not in spoke
                        and any(r is not None for r in results)):
                    following = [{"bot_id": coordinator, "reason": "成员都回复了，请汇总结果；如果还需要谁继续，@ 他"}]
                if not following:
                    break
                relays = current["relays"] + len(following)
                if relays > current["relay_limit"]:
                    self.set_round(round_id, state="paused", queue=following)
                    names = "、".join(members[f["bot_id"]]["display_name"] for f in following if f["bot_id"] in members)
                    self.system(group_id, round_id, f"这一轮已经接力 {current['relays']} 次（上限 {current['relay_limit']}），先暂停。"
                                                    f"继续的话会交给 {names}；也可以直接发新消息。")
                    return
                self.set_round(round_id, relays=relays)
                wave = following
            self.set_round(round_id, state="done", queue=[])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Group round %s failed", round_id)
            self.set_round(round_id, state="interrupted")
            self.system(group_id, round_id, "调度出错，这一轮中断了，可以重新发消息")

    # ------------------------------------------------------------ one member's turn

    def unseen(self, group_id, member, upto):
        with self.db() as conn:
            return conn.execute("""SELECT * FROM group_messages WHERE group_id=? AND id>? AND id<? AND content<>''
                AND state='done' AND NOT (speaker='bot' AND bot_id=?) ORDER BY id""",
                                (group_id, member["seen_id"], upto, member["bot_id"])).fetchall()

    def render_history(self, rows, members, budget):
        lines, used, omitted = [], 0, 0
        for row in reversed(rows):
            who = ("用户" if row["speaker"] == "user" else "繁星" if row["speaker"] == "system"
                   else (members.get(row["bot_id"]) or {"display_name": "已移出的成员"})["display_name"])
            line = f"**{who}**：{shorten(row['content'])}"
            if used + len(line) + 2 > budget:
                omitted += 1
                continue
            lines.append(line)
            used += len(line) + 2
        lines.reverse()
        if omitted:
            lines.insert(0, f"（更早的 {omitted} 条消息太长，没有带上）")
        return "\n\n".join(lines)

    def intro(self, user, group, members, member):
        bots = self.bots
        rows = []
        for m in members.values():
            bot = bots.owned_bot(user, m["bot_id"])
            label = (f"直接调用 {bot['model'] or 'API'}" if bot["runtime"] == "direct"
                     else f"{bot['harness']}，{bots.machine_name(bot)}")
            tags = "，协调者" if m["bot_id"] == group["coordinator_bot"] else ""
            rows.append(f"- @{m['display_name']}（{label}{tags}）{'：' + m['role'] if m['role'] else ''}"
                        + ("  ← 你" if m["bot_id"] == member["bot_id"] else ""))
        text = [f"【繁星群聊】你在群「{group['name']}」里，名字是「{member['display_name']}」。"]
        if member["role"]:
            text.append(f"你在群里负责：{member['role']}")
        text += ["", "## 群成员（用 @名字 叫他们）", *rows, "用户也在群里，消息以「用户」出现。", "", "## 规则",
                 "- 只做属于你的那部分，做完直接在回复里给出结果。",
                 "- 需要别的成员接手或回答时，在回复里 @ 他的名字；不需要别人时不要 @ 任何人。",
                 f"- 每一轮接力有上限（最多 {group['relay_limit']} 次），到了会暂停等用户。",
                 "- 你只能看到发给你的群消息；别的成员的工具操作和文件你看不到，除非他们在回复里写出来。"]
        if member["bot_id"] == group["coordinator_bot"]:
            text += ["- 你是协调者：用户没有 @ 具体成员时由你接话。把任务拆成子任务，每个子任务一行，用 @成员 分派；"
                     "互不依赖的子任务可以同时分派。成员都回复后你会再收到消息，请汇总结果，需要的话继续分派。"]
        memory = getattr(bots, "memory", None)
        if memory is not None:
            block = memory.block(user, bots.owned_bot(user, member["bot_id"]))
            if block["text"]:
                text += ["", "## 共享记忆", block["text"]]
        return "\n".join(text)

    async def turn(self, user, group, members, member, round_id, reason):
        """Give `member` the messages it has not seen and wait for its reply. Returns the members it @-mentions
        (None when the turn failed)."""
        group_id = group["id"]
        placeholder = self.insert(group_id, round_id, "bot", member["bot_id"], state="running", member_thread=member["thread_id"])
        try:
            if member["bot_archived"]:
                raise HTTPException(409, "这个 Bot 已归档")
            history = self.unseen(group_id, member, placeholder)
            seen = max([r["id"] for r in history] + [member["seen_id"]])
            budget = max(2000, int(group["context_chars"] or 30000))
            if member["thread_id"]:
                body = (f"【繁星群聊·{group['name']}】你上次发言后的新消息：\n\n" + self.render_history(history, members, budget)
                        if history else f"【繁星群聊·{group['name']}】")
            else:
                intro = self.intro(user, group, members, member)
                body = intro + "\n\n## 群里到目前为止的消息\n" + self.render_history(history, members, max(1000, budget - len(intro)))
            body += f"\n\n## 轮到你了\n{reason}。"
            text, thread_id = await self.deliver(user, group, member, body, placeholder)
            with self.db() as conn:
                conn.execute("UPDATE group_members SET thread_id=?, seen_id=? WHERE group_id=? AND bot_id=?",
                             (thread_id, seen, group_id, member["bot_id"]))
            text = text.strip() or "（没有文字回复，详情见它的对话）"
            mentions = find_mentions(text, list(members.values()), speaker=member["bot_id"])
            self.set_message(group_id, placeholder, content=text[:MAX_TEXT * 2], state="done", mentions=mentions,
                             member_thread=thread_id)
            return mentions
        except asyncio.CancelledError:
            self.set_message(group_id, placeholder, content="（已停止）", state="error")
            raise
        except Exception as error:
            detail = error.detail if isinstance(error, HTTPException) else "出错了"
            if not isinstance(error, HTTPException):
                log.exception("Group member turn failed")
            self.set_message(group_id, placeholder, content=f"{member['display_name']} 没能回复：{detail}", state="error")
            return None

    async def deliver(self, user, group, member, body, placeholder):
        """Send `body` to the member's thread in this group (creating it the first time); return (reply text, thread id)."""
        bots = self.bots
        bot = bots.owned_bot(user, member["bot_id"])
        request = background_request(user)
        tid = member["thread_id"]
        driver = bots.driver_for_bot(bot)
        if tid:
            try:
                # The member's thread keeps the driver it was started on (an older thread may predate the Bot's current one).
                driver = bots.driver(bots.resolve(user, tid)[0])
            except HTTPException:
                tid = None   # the member's thread is gone: start a new one

        def report(thread=None, state=None):
            values = {}
            if thread:
                values["member_thread"] = thread
            if state:
                values["state"] = state
            self.set_message(group["id"], placeholder, **values)

        text, tid, messages = await driver.run_turn(
            user, bot, tid, body, f"群聊：{group['name']}", request, report)
        await bots.observe(user, tid, bot, messages)
        return text, tid

    # ------------------------------------------------------------ stop & continue

    async def stop(self, user, group_id):
        self.group_row(user, group_id)
        current = self.active_round(group_id)
        task = self.tasks.get(group_id)
        with self.db() as conn:
            running = conn.execute("SELECT member_thread FROM group_messages WHERE group_id=? AND state IN ('running','waiting') "
                                   "AND member_thread IS NOT NULL", (group_id,)).fetchall()
        if current and current["state"] in {"running", "paused"}:
            self.set_round(current["id"], state="stopped", queue=[])
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        request = background_request(user)
        for row in running:
            with contextlib.suppress(Exception):
                await self.bots.stop(user, row["member_thread"], request)
        if current and current["state"] in {"running", "paused"}:
            self.system(group_id, current["id"], "已停止")
        return {"stopped": bool(task or running)}

    def resume(self, user, group_id):
        self.group_row(user, group_id)
        if group_id in self.tasks:
            raise HTTPException(409, "群里还有成员在处理")
        current = self.active_round(group_id)
        if not current or current["state"] != "paused":
            raise HTTPException(409, "没有暂停中的接力")
        wave = json.loads(current["queue"] or "[]")
        self.set_round(current["id"], state="running", relays=0, queue=[])
        self.start(user, group_id, current["id"], wave)
        return {"round_id": current["id"], "speakers": [w["bot_id"] for w in wave]}

    # ------------------------------------------------------------ events

    async def events(self, user, group_id, request):
        """SSE for a group: each new or changed message as `message.upsert`, and `group.state`."""
        self.group_row(user, group_id)
        header = request.headers.get("last-event-id") or request.query_params.get("last_event_id") or ""

        def snapshot():
            members = {m["bot_id"]: m for m in self.members(group_id)}
            with self.db() as conn:
                rows = conn.execute("SELECT * FROM group_messages WHERE group_id=? ORDER BY id DESC LIMIT 100", (group_id,)).fetchall()
            return {r["id"]: (r["updated_at"], r["state"], len(r["content"]), self.message_public(r, members)) for r in rows}

        async def stream():
            signal = asyncio.Event()
            self.listeners.setdefault(group_id, set()).add(signal)
            sent = None
            if header.isdigit():
                sent = {k: v for k, v in (await asyncio.to_thread(snapshot)).items() if k <= int(header)}
            state = None
            yield "retry: 3000\n\n"
            try:
                signal.set()
                while not await request.is_disconnected():
                    try:
                        await asyncio.wait_for(signal.wait(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    signal.clear()
                    current = await asyncio.to_thread(snapshot)
                    if sent is None:
                        sent = current
                    for key in sorted(current):
                        if key not in sent or sent[key][:3] != current[key][:3]:
                            yield f"id: {key}\ndata: {json.dumps({'type': 'message.upsert', 'message': current[key][3]}, ensure_ascii=False)}\n\n"
                    sent = current
                    now_state = (self.group_state(group_id), json.dumps(self.round_public(self.active_round(group_id))))
                    if now_state != state:
                        state = now_state
                        yield f"data: {json.dumps({'type': 'group.state', 'state': state[0], 'round': json.loads(state[1])}, ensure_ascii=False)}\n\n"
            finally:
                self.listeners.get(group_id, set()).discard(signal)

        return stream()


def install(app, bots):
    groups = Groups(bots)
    router = APIRouter()
    current = bots.current

    @router.get("/api/groups")
    async def list_groups(request: Request, archived: bool = False):
        return {"items": groups.listing(current(request), archived)}

    @router.post("/api/groups")
    async def create_group(req: GroupCreate, request: Request):
        user = current(request, True)
        return groups.group_public(groups.create(user, req))

    @router.get("/api/groups/{group_id}")
    async def get_group(group_id: str, request: Request):
        return groups.detail(current(request), group_id)

    @router.patch("/api/groups/{group_id}")
    async def patch_group(group_id: str, req: GroupUpdate, request: Request):
        user = current(request, True)
        return groups.group_public(groups.update(user, group_id, req))

    @router.delete("/api/groups/{group_id}")
    async def delete_group(group_id: str, request: Request):
        return groups.delete(current(request, True), group_id)

    @router.post("/api/groups/{group_id}/members")
    async def add_member(group_id: str, req: MemberSpec, request: Request):
        return groups.add_member(current(request, True), group_id, req)

    @router.patch("/api/groups/{group_id}/members/{bot_id}")
    async def patch_member(group_id: str, bot_id: str, req: MemberUpdate, request: Request):
        return groups.update_member(current(request, True), group_id, bot_id, req)

    @router.delete("/api/groups/{group_id}/members/{bot_id}")
    async def remove_member(group_id: str, bot_id: str, request: Request):
        return groups.remove_member(current(request, True), group_id, bot_id)

    @router.get("/api/groups/{group_id}/messages")
    async def group_messages(group_id: str, request: Request, before: str | None = None, limit: int = 50):
        items, cursor = groups.messages(current(request), group_id, before, max(1, min(limit, 200)))
        return {"items": items, "next_cursor": cursor}

    @router.post("/api/groups/{group_id}/messages")
    async def post_message(group_id: str, req: GroupPost, request: Request):
        return await groups.post(current(request, True), group_id, req)

    @router.post("/api/groups/{group_id}/stop")
    async def stop_group(group_id: str, request: Request):
        return await groups.stop(current(request, True), group_id)

    @router.post("/api/groups/{group_id}/continue")
    async def continue_group(group_id: str, request: Request):
        return groups.resume(current(request, True), group_id)

    @router.get("/api/groups/{group_id}/events")
    async def group_events(group_id: str, request: Request):
        return StreamingResponse(await groups.events(current(request), group_id, request), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    app.include_router(router)
    bots.groups = groups
    return groups
