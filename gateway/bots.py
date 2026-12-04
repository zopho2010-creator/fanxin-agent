"""Bots: one entry for Chat and Agent (docs/bot-design.md).

A Bot is either `direct` (Provider + model, served by the existing Chat jobs) or
`harness` (machine + Harness + credential + optional workspace). Harness Bots on
the special machine "server" are the Gateway's own subscription chats
(Antigravity, ChatGPT) and also run through Chat jobs; Harness Bots on a paired
machine run through the HAPI bridge.

How a Bot runs is a driver (drivers.py, docs/runtime-architecture.md): this class keeps the Bot rows,
users and grants, the Hub access helpers and the thread index, and hands every thread operation to the
driver the thread id selects.

Threads keep their content where it already lives:
  c_<conversation_id>         Chat conversation (SQLite conversations/jobs)
  h_<device_id>_<session_id>  HAPI session (Hub; bridge session_index)
`bot_threads` only records which Bot a thread belongs to, plus read/pin state.
"""
import asyncio
import contextlib
import json
import mimetypes
import ntpath
import posixpath
import re
import secrets
import time
import urllib.parse
import uuid

import logging

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

import acp_driver
import bot_events as ev
import hapi_bridge
import hapi_setup
import quota as quota_module
import thread_log
import thread_queue
from drivers import (  # noqa: F401  (re-exported: other modules and tests read these from bots)
    NO_TOOLS_MODE, SERVER, SESSION_APPROVAL_HARNESSES, STEER_HARNESSES, HubDriver, JobsDriver, Ref)

log = logging.getLogger("fanxin.bots")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bots (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    avatar_color TEXT NOT NULL,
    runtime TEXT NOT NULL CHECK (runtime IN ('direct','harness')),
    provider_id TEXT, model TEXT,
    device_id TEXT, harness TEXT, workspace_id TEXT,
    auth_type TEXT CHECK (auth_type IN ('subscription','api')),
    auth_provider_id TEXT,
    tools INTEGER NOT NULL DEFAULT 1,
    default_model TEXT, default_effort TEXT, default_permission TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    migration_key TEXT,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_bots_migration ON bots(owner_id, migration_key);
CREATE INDEX IF NOT EXISTS idx_bots_owner ON bots(owner_id, archived, sort_order);
CREATE TABLE IF NOT EXISTS bot_threads (
    thread_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    last_read_at INTEGER,
    pinned INTEGER NOT NULL DEFAULT 0,
    title TEXT,
    updated_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_bot_threads_bot ON bot_threads(bot_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS bot_migrations (
    owner_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    migrated_at INTEGER NOT NULL
);
"""

AVATAR_COLORS = ("snow", "coral", "amber", "lime", "mint", "sky", "blue", "lavender", "pink", "sand")
# Subscription chats the Gateway runs itself, by model-id prefix.
SERVER_HARNESSES = {
    "antigravity": {"name": "Antigravity", "prefixes": ("antigravity:",)},
    "chatgpt": {"name": "ChatGPT", "prefixes": ("chatgpt-plan:", "chatgpt-web:")},
}
# Keys a Harness may receive at spawn when the Bot uses an API from fanxin (section 7.2).
SPAWN_ENV = hapi_bridge.SPAWN_ENV
SUBDIR = re.compile(r'[^\\/:*?"<>|\x00-\x1f]{1,60}')
# Any thread id the registry may hold (opaque); THREAD_ID below is only the historical Jobs / Hub format.
THREAD_KEY = re.compile(r"[A-Za-z0-9_-]{1,200}")
THREAD_ID = re.compile(r"(?:c_([A-Za-z0-9_-]{1,64})|h_([0-9a-f-]{36})_([A-Za-z0-9_-]{1,128}))")
MIGRATION_VERSION = 1
UNSORTED = "unsorted"


class BotCreate(BaseModel):
    name: str = ""
    avatar_color: str | None = None
    runtime: str
    provider_id: str | None = None
    model: str | None = None
    device_id: str | None = None
    harness: str | None = None
    workspace_id: str | None = None
    workspace_subdir: str | None = None
    auth_type: str | None = None
    auth_provider_id: str | None = None
    tools: bool = True
    default_model: str | None = None
    default_effort: str | None = None
    default_permission: str | None = None


class BotUpdate(BaseModel):
    name: str | None = None
    avatar_color: str | None = None
    model: str | None = None
    workspace_id: str | None = None
    workspace_subdir: str | None = None
    tools: bool | None = None
    default_model: str | None = None
    default_effort: str | None = None
    default_permission: str | None = None
    sort_order: int | None = None
    pinned: bool | None = None
    archived: bool | None = None


class ThreadCreate(BaseModel):
    text: str = ""
    title: str | None = None
    model: str | None = None
    effort: str | None = None
    image_urls: list[str] = []
    attachments: list[dict] = []


class MessageCreate(BaseModel):
    text: str = ""
    image_urls: list[str] = []
    attachments: list[dict] = []
    # While a turn is running: "queue" waits for it to finish (the Hub's default), "steer" puts the message
    # into the running turn (native steer), or stops the turn first when the agent cannot take it mid-turn.
    mode: str | None = None


class ThreadUpdate(BaseModel):
    title: str | None = None
    pinned: bool | None = None
    archived: bool | None = None
    read: bool | None = None
    model: str | None = None
    effort: str | None = None
    permission: str | None = None


class ApprovalDecision(BaseModel):
    decision: str
    answers: dict | None = None


class UploadBody(BaseModel):
    filename: str
    content: str
    mimeType: str


class HistoryImport(BaseModel):
    session_ids: list[str]
    project: str | None = None
    harness: str | None = None


class HistoryScan(BaseModel):
    harness: str | None = None


def now():
    return int(time.time())


def color_for(seed):
    return AVATAR_COLORS[sum(ord(c) for c in str(seed)) % len(AVATAR_COLORS)]


def init_schema(db):
    with db() as conn:
        conn.executescript(SCHEMA)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        if "allowed_machines" not in columns:
            # Machine grants (section 9.1). Empty = no Harness access, matching "Agent is admin-only".
            conn.execute("ALTER TABLE users ADD COLUMN allowed_machines TEXT NOT NULL DEFAULT '{}'")
        # The thread registry (docs/runtime-architecture.md, stage 2): which driver carries a thread and its id there.
        thread_columns = {r["name"] for r in conn.execute("PRAGMA table_info(bot_threads)")}
        for name in ("driver", "native", "device_id"):
            if name not in thread_columns:
                conn.execute(f"ALTER TABLE bot_threads ADD COLUMN {name} TEXT")
        # Archived conversations are only hidden in fanxin; the backend session (Claude Code, Codex, …) is untouched.
        if "archived" not in thread_columns:
            conn.execute("ALTER TABLE bot_threads ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        # A Bot in the machine's Fanxin folder works in a subfolder of its own (created when its first session starts).
        if "workspace_subdir" not in {r["name"] for r in conn.execute("PRAGMA table_info(bots)")}:
            conn.execute("ALTER TABLE bots ADD COLUMN workspace_subdir TEXT")
        # Which of Fanxin's APIs a Harness on a machine may be started with; no row = every API the user may use.
        conn.execute("""CREATE TABLE IF NOT EXISTS machine_apis (device_id TEXT NOT NULL, harness TEXT NOT NULL,
            providers TEXT NOT NULL, PRIMARY KEY(device_id, harness))""")
        fill_registry(conn)


def fill_registry(conn):
    """Registry fields for threads bound before the registry existed (their id still says where they live)."""
    for row in conn.execute("SELECT thread_id FROM bot_threads WHERE driver IS NULL").fetchall():
        match = THREAD_ID.fullmatch(row["thread_id"])
        if not match:
            continue
        driver, native, device = ("c", match[1], None) if match[1] else ("h", match[3], match[2])
        conn.execute("UPDATE bot_threads SET driver=?, native=?, device_id=? WHERE thread_id=?",
                     (driver, native, device, row["thread_id"]))


class Bots:
    def __init__(self, g, bridge):
        self.g = g
        self.bridge = bridge
        self.db = g.db
        self.sessions_cache = {}   # device_id -> (expires, sessions | None)
        # (device_id, harness, workspace_id) -> bot_id while a Bot is starting a session there, so listing the
        # Bots files the new session under that Bot instead of grouping it into an automatic one.
        self.pending_spawns = {}
        self.sync_locks = {}
        # async callables (user, tid, bot, messages) run whenever fanxin reads a conversation's latest messages:
        # shared memory and handoff proposals pick up what the agents wrote (memory.py, handoff.py).
        self.observers = []
        self.memory = None
        self.handoff = None
        self.drivers = {"c": JobsDriver(self), "h": HubDriver(self), "a": acp_driver.AcpDriver(self)}
        self.log = thread_log.EventLog(self.db)
        self.pumps = thread_log.Pumps(self.log)
        self.queue = thread_queue.ThreadQueue(self)

    # ------------------------------------------------------------ users & grants

    def user_row(self, user_id):
        with self.db() as conn:
            return conn.execute("SELECT id, username, role, enabled, allowed_model_ids, allowed_machines FROM users "
                                "WHERE id=? AND enabled=1", (user_id,)).fetchone()

    @staticmethod
    def machine_grants(user):
        if user is None:
            return {}
        try:
            value = json.loads(user["allowed_machines"] or "{}")
        except (KeyError, IndexError, TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def can_use_machine(self, user, device_id, harness=None, workspace_id=None):
        if user["role"] == "admin":
            return True
        grant = self.machine_grants(user).get(device_id)
        if not isinstance(grant, dict):
            return False
        harnesses, workspaces = grant.get("harnesses"), grant.get("workspaces")
        if harness and isinstance(harnesses, list) and harness not in harnesses:
            return False
        if workspace_id and isinstance(workspaces, list) and workspace_id not in workspaces:
            return False
        return True

    def model_allowed(self, user, model_id):
        return not self.g.providers.model_access_denied(user, model_id)

    def provider_allowed(self, user, provider_id):
        allowed = self.g.providers.allowed_model_ids(user)
        return allowed is None or any(str(m).startswith(provider_id + ":") for m in allowed)

    # ------------------------------------------------------------ catalog helpers

    def catalog(self):
        try:
            return self.g.providers.merged_model_catalog()
        except Exception:  # A broken provider must not take the Bot list down.
            return {"providers": [], "models": []}

    def provider_models(self, provider_id):
        """Configured chat model names of a custom Provider ("custom:<id>")."""
        row = self.provider_row(provider_id)
        return list(self.g.providers.effective_chat_apis(row)) if row else []

    def provider_row(self, provider_id):
        if not str(provider_id or "").startswith("custom:"):
            return None
        with self.db() as conn:
            return conn.execute("SELECT * FROM provider_configs WHERE id=? AND enabled=1",
                                (provider_id.split(":", 1)[1],)).fetchone()

    def server_models(self, harness):
        prefixes = SERVER_HARNESSES[harness]["prefixes"]
        return [m["id"] for m in self.catalog()["models"] if str(m.get("id", "")).startswith(prefixes)]

    @staticmethod
    def server_harness_of(model_id):
        value = str(model_id or "")
        if value == "chatgpt" or value.startswith("chatgpt"):
            return "chatgpt"
        return next((k for k, v in SERVER_HARNESSES.items() if value.startswith(v["prefixes"])), None)

    # ------------------------------------------------------------ bot rows

    def uses_jobs(self, bot):
        return bot["runtime"] == "direct" or bot["device_id"] == SERVER

    def chat_model(self, bot, override=None):
        """The Chat model id a jobs-backed Bot sends with."""
        if override:
            return override
        if bot["runtime"] == "direct":
            model = bot["default_model"] or bot["model"]
            if model and not model.startswith("custom:") and bot["provider_id"]:
                model = f"{bot['provider_id']}:{model}"
            return model
        return bot["default_model"] or bot["model"]

    def capabilities(self, bot, device=None):
        return self.driver_for_bot(bot).capabilities(bot, device)

    # ------------------------------------------------------------ drivers (drivers.py)

    def driver(self, kind):
        return self.drivers[kind]

    def driver_for_bot(self, bot):
        """The driver a Bot's new threads use (a thread keeps the driver it was started on)."""
        if bot["device_id"] == SERVER and acp_driver.harness_mode(bot["harness"]):
            return self.drivers["a"]
        return self.drivers["c" if self.uses_jobs(bot) else "h"]

    def ref(self, kind, ident, device_id=None):
        return Ref(kind, ident, device_id)

    @staticmethod
    def bridge_module():
        return hapi_bridge

    def supports_spawn_env(self, device):
        # The host client announces spawn-env support with its manager protocol, and the Hub
        # with its build (HAPI patch, section 7.2). An unknown Hub build is checked again at spawn.
        hub = getattr(self.bridge, "hub_build", None)
        if hub is not None and hub not in hapi_bridge.SPAWN_ENV_HUB_BUILDS:
            return False
        try:
            return int(device["manager_protocol"] or 0) >= hapi_bridge.SPAWN_ENV_PROTOCOL
        except (KeyError, IndexError, TypeError, ValueError):
            return False

    def device_or_none(self, device_id):
        if not device_id or device_id == SERVER:
            return None
        try:
            return self.bridge.device(device_id)
        except HTTPException:
            return None

    def bot_public(self, bot, summary=None):
        device = self.device_or_none(bot["device_id"])
        item = {k: bot[k] for k in bot.keys() if k not in {"owner_id", "migration_key"}}
        item.update(tools=bool(bot["tools"]), pinned=bool(bot["pinned"]), archived=bool(bot["archived"]))
        item["capabilities"] = self.capabilities(bot, device)
        # Server Harnesses that run over ACP can be given tools (each thread then works in a folder of its own).
        item["tool_switch"] = bot["device_id"] == SERVER and acp_driver.harness_mode(bot["harness"])
        item["machine"] = ({"id": SERVER, "name": self.bridge.server_name(), "online": True} if bot["device_id"] == SERVER else
                           {"id": device["id"], "name": device["name"], "online": self.device_online(device)} if device else
                           None)
        item["available"], item["unavailable_reason"] = self.availability(bot, device)
        workspace = self.workspace_row(device, bot["workspace_id"]) if device and bot["workspace_id"] else None
        item["workspace"] = ({"id": workspace["id"], "name": workspace["name"], "kind": workspace["kind"],
                              "subdir": bot["workspace_subdir"], "path": self.bot_directory(workspace, bot["workspace_subdir"])}
                             if workspace else None)
        if summary is not None:
            item.update(summary)
        return item

    def machine_name(self, bot):
        if bot["device_id"] == SERVER:
            return self.bridge.server_name()
        device = self.device_or_none(bot["device_id"])
        return device["name"] if device else "未知机器"

    @staticmethod
    def message_body(text):
        return MessageCreate(text=text)

    @staticmethod
    def thread_body(text, title=None):
        return ThreadCreate(text=text, title=title)

    def device_online(self, device):
        last = device["last_seen"] or 0
        return bool(device["machine_id"]) and last > now() - 120

    def availability(self, bot, device):
        user = self.user_row(bot["owner_id"])
        if user is None:
            return False, "账号已停用"
        if bot["runtime"] == "direct":
            if not self.provider_row(bot["provider_id"]):
                return False, "Provider 已删除或停用"
            if not self.provider_allowed(user, bot["provider_id"]):
                return False, "没有使用这个 API 的权限"
            return True, None
        if bot["device_id"] == SERVER:
            model = self.chat_model(bot)
            if model and not self.model_allowed(user, model):
                return False, "没有使用这个订阅的权限"
            return True, None
        if device is None:
            return False, "机器已移除"
        if not self.can_use_machine(user, device["id"], bot["harness"], bot["workspace_id"]):
            return False, "没有使用这台机器的权限"
        if bot["auth_type"] == "api" and not self.supports_spawn_env(device):
            return False, "这台机器的客户端还不支持用 API Key 启动，请更新客户端或改用订阅登录"
        return True, None

    def owned_bot(self, user, bot_id, conn=None):
        with (self.db() if conn is None else contextlib.nullcontext(conn)) as c:
            bot = c.execute("SELECT * FROM bots WHERE id=? AND owner_id=?", (bot_id, user["id"])).fetchone()
        if not bot:
            raise HTTPException(404, "Bot not found")
        return bot

    def insert_bot(self, conn, owner_id, *, name, runtime, migration_key=None, avatar_color=None, **fields):
        bot_id = "bot_" + secrets.token_urlsafe(9)
        t = now()
        columns = {"id": bot_id, "owner_id": owner_id, "name": name[:40], "runtime": runtime,
                   "avatar_color": avatar_color or color_for(migration_key or bot_id),
                   "migration_key": migration_key, "created_at": t, "updated_at": t, **fields}
        conn.execute(f"INSERT OR IGNORE INTO bots({','.join(columns)}) VALUES({','.join('?' * len(columns))})",
                     tuple(columns.values()))
        if migration_key:
            return conn.execute("SELECT * FROM bots WHERE owner_id=? AND migration_key=?",
                                (owner_id, migration_key)).fetchone()
        return conn.execute("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()

    # ------------------------------------------------------------ migration / attribution

    def bot_for_model(self, conn, user, model_id, catalog_names):
        """The Bot an old Chat conversation belongs to, created when missing (section 3.1)."""
        model_id = self.g.chatgpt_plan.normalize_model_id(model_id)
        if str(model_id or "").startswith("custom:") and model_id.count(":") >= 2:
            _, pid, model = model_id.split(":", 2)
            provider_id = "custom:" + pid
            return self.insert_bot(conn, user["id"], name=catalog_names.get(provider_id) or "API",
                                   runtime="direct", migration_key="provider:" + pid,
                                   provider_id=provider_id, model=model)
        harness = self.server_harness_of(model_id)
        if harness:
            return self.insert_bot(conn, user["id"], name=SERVER_HARNESSES[harness]["name"], runtime="harness",
                                   migration_key="server:" + harness, device_id=SERVER, harness=harness,
                                   auth_type="subscription", tools=0, model=model_id)
        return self.unsorted(conn, user)

    def unsorted(self, conn, user):
        return self.insert_bot(conn, user["id"], name="未分类", runtime="direct", migration_key=UNSORTED,
                               avatar_color="snow")

    def starter_bots(self, conn, user, catalog):
        """First visit: one Bot per usable Provider and subscription, so the list is not empty."""
        names = {p["id"]: p.get("name") for p in catalog["providers"]}
        for provider in catalog["providers"]:
            pid = str(provider.get("id") or "")
            models = [m["id"] for m in catalog["models"] if m.get("provider") == pid and self.model_allowed(user, m["id"])]
            if not models:
                continue
            if pid.startswith("custom:"):
                self.insert_bot(conn, user["id"], name=names.get(pid) or "API", runtime="direct",
                                migration_key="provider:" + pid.split(":", 1)[1], provider_id=pid,
                                model=models[0].split(":", 2)[2])
            else:
                harness = self.server_harness_of(models[0])
                if harness:
                    self.insert_bot(conn, user["id"], name=SERVER_HARNESSES[harness]["name"], runtime="harness",
                                    migration_key="server:" + harness, device_id=SERVER, harness=harness,
                                    auth_type="subscription", tools=0, model=models[0])

    def harness_bot(self, conn, user, device, engine, workspace_id, workspace_name=None):
        key = f"harness:{device['id']}:{engine}:{workspace_id or ''}"
        hapi = self.bridge_module()
        engine_name = (hapi.AGENTS.get(engine) or hapi.HISTORY_AGENTS.get(engine) or {}).get("name") or engine
        name = f"{engine_name} · {workspace_name}" if workspace_name else f"{engine_name} · {device['name']}"
        return self.insert_bot(conn, user["id"], name=name, runtime="harness", migration_key=key,
                               device_id=device["id"], harness=engine, workspace_id=workspace_id,
                               auth_type="subscription", tools=1)

    def sync(self, user, hub_sessions=None):
        """Attribute every thread the user owns to a Bot. Re-entrant: bound threads are skipped.

        hub_sessions: {device_id: [hub session, …]} already read by the caller, so sessions
        started outside fanxin (and not yet in session_index) are attributed too.
        """
        catalog = self.catalog()
        names = {p["id"]: p.get("name") for p in catalog["providers"]}
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM bot_migrations WHERE owner_id=?", (user["id"],)).fetchone():
                self.starter_bots(conn, user, catalog)
                conn.execute("INSERT INTO bot_migrations(owner_id,version,migrated_at) VALUES(?,?,?)",
                             (user["id"], MIGRATION_VERSION, now()))
            for row in conn.execute("""SELECT c.id, c.chat_model, c.updated_at FROM conversations c
                    LEFT JOIN bot_threads t ON t.thread_id = 'c_' || c.id
                    WHERE c.user_id=? AND t.thread_id IS NULL""", (user["id"],)).fetchall():
                bot = self.bot_for_model(conn, user, row["chat_model"], names)
                conn.execute("INSERT OR IGNORE INTO bot_threads(thread_id,bot_id,owner_id,updated_at) VALUES(?,?,?,?)",
                             ("c_" + row["id"], bot["id"], user["id"], row["updated_at"]))
            bound = {r["thread_id"] for r in conn.execute(
                "SELECT thread_id FROM bot_threads WHERE thread_id LIKE 'h\\_%' ESCAPE '\\'")}
            for device, sid, engine, workspace_id, updated in self.owned_sessions(user, hub_sessions):
                tid = f"h_{device['id']}_{sid}"
                if tid in bound:
                    continue
                pending = self.pending_spawns.get((device["id"], engine, workspace_id))
                if pending and conn.execute("SELECT 1 FROM bots WHERE id=? AND owner_id=?", (pending, user["id"])).fetchone():
                    bot = {"id": pending}
                else:
                    workspace = self.workspace_row(device, workspace_id)
                    bot = self.harness_bot(conn, user, device, engine, workspace_id,
                                           workspace["name"] if workspace else None)
                conn.execute("INSERT OR IGNORE INTO bot_threads(thread_id,bot_id,owner_id,updated_at) VALUES(?,?,?,?)",
                             (tid, bot["id"], user["id"], updated))
                bound.add(tid)
            fill_registry(conn)

    def owned_sessions(self, user, hub_sessions):
        """(device, session id, engine, workspace id, updated_at) for sessions on the user's own machines."""
        with self.bridge.db() as c:
            devices = {d["id"]: d for d in c.execute("SELECT * FROM devices WHERE owner=? AND revoked=0", (user["id"],))}
            rows = c.execute("SELECT * FROM session_index WHERE device IN (%s)" % ",".join("?" * len(devices)),
                             tuple(devices)).fetchall() if devices else []
            deleted = {(r["device"], r["session"]) for r in c.execute("SELECT device, session FROM deleted_sessions")}
        seen = set()
        for row in rows:
            if (row["device"], row["session"]) in deleted or not row["engine"]:
                continue
            seen.add((row["device"], row["session"]))
            keys = row.keys()
            yield devices[row["device"]], row["session"], row["engine"], row["workspace"] if "workspace" in keys else None, None
        for device_id, sessions in (hub_sessions or {}).items():
            device = devices.get(device_id)
            for s in sessions or []:
                if device is None or (device_id, s.get("id")) in seen or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(s.get("id"))):
                    continue
                meta = s.get("metadata") or {}
                yield device, s["id"], meta.get("flavor", "claude"), s.get("fanxin_workspace_id"), ev.ms(s.get("updatedAt")) // 1000 or None

    def machine_apis(self, device_id, harness):
        """The APIs a Harness on this machine may be started with, or None when the machine does not limit them."""
        with self.db() as conn:
            row = conn.execute("SELECT providers FROM machine_apis WHERE device_id=? AND harness=?", (device_id, harness)).fetchone()
        return json.loads(row["providers"]) if row else None

    def taken_subdirs(self, device_id):
        """Folder names in this machine's Fanxin folder that Bots already work in (the wizard avoids them)."""
        with self.db() as conn:
            return [r[0] for r in conn.execute("SELECT workspace_subdir FROM bots WHERE device_id=? AND workspace_subdir IS NOT NULL AND archived=0",
                                               (device_id,))]

    def set_machine_apis(self, user, device_id, harness, providers):
        """Limit (a list) or open (None) the APIs a Harness on a machine may be started with. Removing one that Bots
        use is refused, naming them, so no Bot silently stops working."""
        device = self.device_for(user, device_id)
        if harness not in SPAWN_ENV:
            raise HTTPException(422, "这个 Harness 不支持使用 fanxin 的 API")
        if providers is not None:
            if not isinstance(providers, list) or len(providers) > 64 or len(set(providers)) != len(providers) or \
                    any(not isinstance(p, str) or not self.provider_row(p) for p in providers):
                raise HTTPException(422, "请选择繁星里已有的 API")
            with self.db() as conn:
                users = conn.execute("""SELECT name, auth_provider_id FROM bots WHERE device_id=? AND harness=? AND auth_type='api'
                    AND archived=0""", (device["id"], harness)).fetchall()
            blocked = [r["name"] for r in users if r["auth_provider_id"] not in providers]
            if blocked:
                raise HTTPException(409, "这些 Bot 还在用要去掉的 API，先给它们换一个：" + "、".join(blocked[:6]))
        with self.db() as conn:
            if providers is None:
                conn.execute("DELETE FROM machine_apis WHERE device_id=? AND harness=?", (device["id"], harness))
            else:
                conn.execute("INSERT INTO machine_apis VALUES(?,?,?) ON CONFLICT(device_id,harness) DO UPDATE SET providers=excluded.providers",
                             (device["id"], harness, json.dumps(providers)))
        return {"device_id": device["id"], "harness": harness, "apis": providers}

    def check_subdir(self, device, workspace, subdir, bot_id=None):
        """A folder inside the chosen directory, as a relative path ("a/b"). In the machine's Fanxin folder every Bot
        needs one of its own, used by no other Bot there; in a project directory it is optional."""
        if workspace is None:
            if subdir:
                raise HTTPException(422, "先选择目录，再选里面的文件夹")
            return None
        fanxin = workspace["kind"] == "fanxin"
        parts = [p for p in re.split(r"[\\/]", (subdir or "").strip()) if p]
        if not parts:
            if fanxin:
                raise HTTPException(422, "在繁星工作区里工作的 Bot 需要一个自己的文件夹")
            return None
        if len(parts) > 8 or any(not SUBDIR.fullmatch(p) or p.strip() != p or p.endswith(".") or p in {".", ".."} for p in parts):
            raise HTTPException(422, '文件夹名称不能包含 \\ / : * ? " < > | 这些字符')
        subdir = "/".join(parts)
        if fanxin:
            with self.db() as conn:
                other = conn.execute("""SELECT name FROM bots WHERE device_id=? AND workspace_id=? AND lower(workspace_subdir)=lower(?)
                    AND id IS NOT ? AND archived=0""", (device["id"], workspace["id"], subdir, bot_id)).fetchone()
            if other:
                raise HTTPException(409, f"这个文件夹已经给「{other['name']}」用了，换一个")
        return subdir

    @staticmethod
    def bot_directory(workspace, subdir):
        if not subdir:
            return workspace["path"]
        windows = re.match(r"^[A-Za-z]:[\\/]", workspace["path"]) is not None
        return (ntpath if windows else posixpath).join(workspace["path"], *subdir.split("/"))

    def workspace_row(self, device, workspace_id):
        if not workspace_id:
            return None
        with self.bridge.db() as c:
            return c.execute("SELECT * FROM workspaces WHERE id=? AND device=?", (workspace_id, device["id"])).fetchone()

    # ------------------------------------------------------------ HAPI access

    async def hapi(self, user, device, method, path, params=None, body=None, rid=""):
        """bridge.call with the response decoded; HTTP errors from the bridge propagate."""
        response = await self.bridge.call(user, device, method, path, params or {}, body, rid)
        if isinstance(response, JSONResponse):
            data = json.loads(response.body or b"{}")
            if response.status_code >= 400:
                raise HTTPException(response.status_code, data.get("detail") if isinstance(data, dict) else "HAPI error")
            return data
        return response

    async def hapi_write(self, user, device, path, body, rid, control=False):
        """A HAPI write; the result must be acknowledged by the Hub (not rejected)."""
        if control:
            data = await self.hapi(user, device, "POST", path, body=body, rid=rid)
        else:
            async with self.bridge.lock(device["id"]):
                data = await self.hapi(user, device, "POST", path, body=body, rid=rid)
        result = data.get("result") if isinstance(data, dict) else None
        if isinstance(result, dict) and (result.get("type") == "error" or result.get("success") is False):
            raise HTTPException(409, str(result.get("message") or result.get("error") or "主机拒绝了这个操作")[:300])
        return data

    async def device_sessions(self, user, device):
        """The Hub's session list for one machine, cached a few seconds; None when unreachable."""
        cached = self.sessions_cache.get(device["id"])
        if cached and cached[0] > time.monotonic():
            return cached[1]
        sessions = None
        if device["machine_id"] and device["access"] != "status":
            try:
                data = await asyncio.wait_for(self.hapi(user, device, "GET", "sessions"), 8)
                sessions = data.get("sessions") if isinstance(data, dict) else None
            except (HTTPException, asyncio.TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError):
                sessions = None
        self.sessions_cache[device["id"]] = (time.monotonic() + 4, sessions)
        return sessions

    def device_for(self, user, device_id, harness=None, workspace_id=None):
        device = self.device_or_none(device_id)
        if device is None:
            raise HTTPException(404, "Machine not found")
        if not self.can_use_machine(user, device_id, harness, workspace_id):
            raise HTTPException(403, "没有使用这台机器的权限")
        return device

    @staticmethod
    def request_id(request, suffix=None):
        rid = request.headers.get("x-request-id", "")
        try:
            base = uuid.UUID(rid)
        except (ValueError, TypeError, AttributeError):
            base = uuid.uuid4()
        return str(uuid.uuid5(base, suffix) if suffix else base)

    # ------------------------------------------------------------ threads

    def parse_thread(self, tid):
        match = THREAD_ID.fullmatch(tid or "")
        if not match:
            raise HTTPException(404, "Thread not found")
        return ("c", match[1], None) if match[1] else ("h", match[3], match[2])

    def thread_row(self, user, tid, conn=None):
        with (self.db() if conn is None else contextlib.nullcontext(conn)) as c:
            row = c.execute("""SELECT t.*, b.id AS bot_id FROM bot_threads t JOIN bots b ON b.id=t.bot_id
                WHERE t.thread_id=? AND t.owner_id=?""", (tid, user["id"])).fetchone()
        return row

    def resolve(self, user, tid):
        """(driver kind, native id, device_id, bot) for a thread the user owns, from the thread registry."""
        if not THREAD_KEY.fullmatch(tid or ""):
            raise HTTPException(404, "Thread not found")
        row = self.thread_row(user, tid)
        if row is None:
            self.sync(user)
            row = self.thread_row(user, tid)
        if row is None or row["driver"] not in self.drivers:
            raise HTTPException(404, "Thread not found")
        return row["driver"], row["native"], row["device_id"], self.owned_bot(user, row["bot_id"])

    def thread_ref(self, user, tid):
        kind, ident, device_id, _ = self.resolve(user, tid)
        return Ref(kind, ident, device_id)

    async def list_threads(self, user, bot, limit=50, cursor=None, archived=None):
        """A Bot's threads, pinned first. archived: None = every thread (for the Bot's summary), False = the list
        without archived ones (the page's default), True = only the archived ones."""
        with self.db() as conn:
            bound = conn.execute("SELECT * FROM bot_threads WHERE bot_id=? AND owner_id=?", (bot["id"], user["id"])).fetchall()
        hidden = {row["thread_id"] for row in bound if row["archived"]}
        items = []
        for driver in self.drivers.values():
            items += await driver.list_items(user, bot, bound)
        for item in items:
            item["archived"] = item["id"] in hidden
        archived_count = sum(1 for item in items if item["archived"])
        if archived is not None:
            items = [item for item in items if item["archived"] == archived]
        items.sort(key=lambda t: (not t["pinned"], -(t["updated_at"] or 0), t["id"]))
        if cursor:
            try:
                at, tid = cursor.split(":", 1)
                at = int(at)
            except ValueError:
                raise HTTPException(400, "Invalid cursor") from None
            items = [t for t in items if not t["pinned"] and ((t["updated_at"] or 0) < at or ((t["updated_at"] or 0) == at and t["id"] > tid))]
        page = items[:limit]
        next_cursor = f"{page[-1]['updated_at'] or 0}:{page[-1]['id']}" if len(items) > limit and page else None
        return {"items": page, "next_cursor": next_cursor, "archived_count": archived_count}

    def summary(self, threads):
        order = {"waiting": 3, "running": 2, "error": 1, "idle": 0}
        state = max((t["state"] for t in threads), key=lambda s: order.get(s, 0), default="idle")
        latest = max(threads, key=lambda t: t["updated_at"] or 0, default=None)
        return {"state": state, "thread_count": len(threads),
                "unread": sum(1 for t in threads if t["unread"]),
                "pending_approvals": sum(t["pending_approvals"] for t in threads),
                "last_thread": {k: latest[k] for k in ("id", "title", "preview", "updated_at")} if latest else None}

    async def bots_payload(self, user, include_archived=False):
        hub_sessions = {}
        with self.bridge.db() as c:
            own = c.execute("SELECT * FROM devices WHERE owner=? AND revoked=0", (user["id"],)).fetchall()
        for device in own:
            sessions = await self.device_sessions(user, device)
            if sessions is not None:
                hub_sessions[device["id"]] = sessions
        await asyncio.to_thread(self.sync, user, hub_sessions)
        with self.db() as conn:
            bots = conn.execute(f"SELECT * FROM bots WHERE owner_id=? {'' if include_archived else 'AND archived=0'} "
                                "ORDER BY pinned DESC, sort_order, created_at", (user["id"],)).fetchall()
        result = []
        for bot in bots:
            threads = (await self.list_threads(user, bot, limit=10_000))["items"]
            if bot["migration_key"] == UNSORTED and not threads:
                continue
            result.append(self.bot_public(bot, self.summary(threads)))
        return result

    # ------------------------------------------------------------ messages

    def chat_messages(self, user, conversation_id, before=None, limit=50):
        return self.drivers["c"].chat_messages(user, conversation_id, before, limit)

    async def harness_messages(self, user, device, sid, before=None, limit=100):
        return await self.drivers["h"].harness_messages(user, device, sid, before, limit)

    async def thread_detail(self, user, tid):
        kind, ident, device_id, bot = self.resolve(user, tid)
        with self.db() as conn:
            bound = self.thread_row(user, tid, conn)
        driver = self.driver(kind)
        data = await driver.detail(user, tid, Ref(kind, ident, device_id), bot, bound)
        data["thread"]["capabilities"] = driver.capabilities(bot, self.device_or_none(device_id or bot["device_id"]))
        if not driver.native_queue:
            data["messages"] = data["messages"] + await asyncio.to_thread(self.queue.queued_messages, tid)
        return data

    # ------------------------------------------------------------ model, effort and permission choices

    async def model_options(self, user, bot, thread_kind=None, ident=None, device_id=None):
        """Choices for the composer: models (each with its reasoning levels), permission modes, current values."""
        ref = Ref(thread_kind, ident, device_id) if thread_kind else None
        return await self.driver_for_bot(bot).options(user, bot, ref)

    async def upload(self, user, tid, req, request):
        """Put a file on the Harness host for the next message; returns the attachment to send with it."""
        kind, ident, device_id, bot = self.resolve(user, tid)
        return await self.driver(kind).upload(user, tid, Ref(kind, ident, device_id), bot, req, request)

    # ------------------------------------------------------------ writes

    async def create_thread(self, user, bot, req, request):
        if bot["archived"]:
            raise HTTPException(409, "Bot 已归档")
        available, reason = self.availability(bot, self.device_or_none(bot["device_id"]))
        if not available:
            raise HTTPException(403, reason)
        return await self.driver_for_bot(bot).create_thread(user, bot, req, request)

    # Providers that serve the Anthropic protocol under their own path (Claude Code speaks only that one).
    ANTHROPIC_PATHS = {"api.deepseek.com": "/anthropic"}

    def anthropic_address(self, row):
        """Where Claude Code reaches this API: the address set on the API, else the known one for the provider,
        else its base address (Anthropic clients add /v1 themselves)."""
        configured = (row["anthropic_base_url"] if "anthropic_base_url" in row.keys() else "") or ""
        if configured.strip():
            return configured.strip().rstrip("/")
        base = row["base_url"].rstrip("/")
        parsed = urllib.parse.urlsplit(base)
        known = self.ANTHROPIC_PATHS.get((parsed.hostname or "").lower())
        if known and parsed.path.rstrip("/") in {"", "/v1"}:
            return f"{parsed.scheme}://{parsed.netloc}{known}"
        return base[:-3] if base.endswith("/v1") else base

    def api_model(self, bot, wanted=None):
        """The model an API Bot runs: the one asked for, else its default, else the API's first model; always one
        of that API's own models (the machine's subscription catalog does not apply to an API)."""
        allowed = self.provider_models(bot["auth_provider_id"])
        for model in (wanted, bot["default_model"], bot["model"]):
            if model and model in allowed:
                return model
        return allowed[0] if allowed else None

    def spawn_env(self, user, bot, device, model=None):
        if not self.supports_spawn_env(device):
            raise HTTPException(409, "这台机器的客户端还不支持用 API Key 启动，请更新客户端或改用订阅登录")
        names = SPAWN_ENV.get(bot["harness"])
        row = self.provider_row(bot["auth_provider_id"])
        if not names or not row:
            raise HTTPException(422, "这个 Harness 不支持使用 fanxin 的 API")
        if not self.provider_allowed(user, bot["auth_provider_id"]):
            raise HTTPException(403, "没有使用这个 API 的权限")
        base_url = row["base_url"].rstrip("/")
        if bot["harness"] == "claude":
            base_url = self.anthropic_address(row)
        env = {names["key"]: row["api_key"], names["base_url"]: base_url}
        model = model or self.api_model(bot)
        if model and "model" in names:
            env[names["model"]] = model
        return env

    def bind(self, user, bot, tid, title=None, ref=None):
        if ref is None:
            kind, ident, device_id = self.parse_thread(tid)
            ref = Ref(kind, ident, device_id)
        with self.db() as conn:
            conn.execute("""INSERT INTO bot_threads(thread_id,bot_id,owner_id,title,updated_at,last_read_at,driver,native,device_id)
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(thread_id) DO UPDATE SET bot_id=excluded.bot_id, driver=excluded.driver, native=excluded.native,
                device_id=excluded.device_id""",
                         (tid, bot["id"], user["id"], title, now(), now(), ref.kind, ref.ident, ref.device_id))

    @staticmethod
    def decode(response):
        if isinstance(response, JSONResponse):
            data = json.loads(response.body or b"{}")
            if response.status_code >= 400:
                raise HTTPException(response.status_code, data.get("detail") if isinstance(data, dict) else "Request failed")
            return data
        return response

    async def send(self, user, tid, req, request):
        """Send now, or queue it while a turn runs: in the backend when it has a queue, else in the Gateway."""
        kind, ident, device_id, bot = self.resolve(user, tid)
        driver, ref = self.driver(kind), Ref(kind, ident, device_id)
        if req.mode not in (None, "queue", "steer"):
            raise HTTPException(422, "mode must be queue or steer")
        # Writing in an archived conversation brings it back to the list.
        with self.db() as conn:
            conn.execute("UPDATE bot_threads SET archived=0 WHERE thread_id=? AND archived=1", (tid,))
        if not driver.native_queue and (await asyncio.to_thread(self.queue.items, tid) or await driver.busy(user, ref)):
            local_id = self.request_id(request)
            body = {"text": (req.text or "").strip(), "image_urls": req.image_urls, "attachments": req.attachments}
            await asyncio.to_thread(self.queue.add, user, tid, local_id, body, req.mode == "steer")
            steered = None
            if req.mode == "steer":
                await driver.stop(user, tid, ref, bot, request)
                steered = "interrupted"
            self.queue.dispatch(user, tid)
            return {"queued": True, "local_id": local_id, "steered": steered}
        return await driver.send(user, tid, ref, bot, req, request)

    async def queued_action(self, user, tid, local_id, action, request):
        """Take back (cancel) or push forward (steer) a message still waiting in a queue (the Hub's or the Gateway's)."""
        kind, ident, device_id, bot = self.resolve(user, tid)
        driver, ref = self.driver(kind), Ref(kind, ident, device_id)
        if driver.native_queue:
            return await driver.queued_action(user, tid, ref, bot, local_id, action, request)
        if action == "cancel":
            if not await asyncio.to_thread(self.queue.remove, tid, local_id):
                raise HTTPException(404, "这条消息不在排队")
            return {"status": "cancelled"}
        if not await asyncio.to_thread(self.queue.to_front, tid, local_id):
            raise HTTPException(404, "这条消息不在排队")
        if await driver.busy(user, ref):
            await driver.stop(user, tid, ref, bot, request)
        self.queue.dispatch(user, tid)
        return {"status": "interrupted"}

    async def observe(self, user, tid, bot, messages):
        for observer in self.observers:
            try:
                await observer(user, tid, bot, messages)
            except Exception:  # An observer never breaks reading a conversation.
                log.exception("Observer failed for %s", tid)

    def touch(self, tid):
        with self.db() as conn:
            conn.execute("UPDATE bot_threads SET updated_at=?, last_read_at=? WHERE thread_id=?", (now(), now(), tid))

    async def stop(self, user, tid, request):
        kind, ident, device_id, bot = self.resolve(user, tid)
        return await self.driver(kind).stop(user, tid, Ref(kind, ident, device_id), bot, request)

    async def approve(self, user, tid, aid, req, request):
        kind, ident, device_id, bot = self.resolve(user, tid)
        return await self.driver(kind).approve(user, tid, Ref(kind, ident, device_id), bot, aid, req, request)

    # ------------------------------------------------------------ Git changes (Harness threads)

    STATUS_NAMES = {"M": "modified", "A": "added", "D": "deleted", "R": "renamed", "C": "copied", "T": "modified", "U": "conflict"}

    async def git_changes(self, user, tid):
        kind, ident, device_id, bot = self.resolve(user, tid)
        return await self.driver(kind).git_changes(user, tid, Ref(kind, ident, device_id), bot)

    async def read_file(self, user, tid, path):
        kind, ident, device_id, bot = self.resolve(user, tid)
        return await self.driver(kind).read_file(user, tid, Ref(kind, ident, device_id), bot, path)

    async def git_diff(self, user, tid, path, staged):
        kind, ident, device_id, bot = self.resolve(user, tid)
        return await self.driver(kind).git_diff(user, tid, Ref(kind, ident, device_id), bot, path, staged)

    async def update_thread(self, user, tid, req, request):
        kind, ident, device_id, bot = self.resolve(user, tid)
        fields = req.model_fields_set
        with self.db() as conn:
            if "pinned" in fields and req.pinned is not None:
                conn.execute("UPDATE bot_threads SET pinned=? WHERE thread_id=?", (int(req.pinned), tid))
            if "archived" in fields and req.archived is not None:
                # Archiving also unpins; a pinned conversation that is hidden would make no sense.
                conn.execute("UPDATE bot_threads SET archived=?, pinned=CASE WHEN ? THEN 0 ELSE pinned END WHERE thread_id=?",
                             (int(req.archived), int(req.archived), tid))
            if "read" in fields and req.read:
                conn.execute("UPDATE bot_threads SET last_read_at=? WHERE thread_id=?", (now(), tid))
        if fields <= {"pinned", "archived", "read"}:
            # fanxin's own marks; the backend needs no call (and its machine may be offline).
            return {"ok": True}
        return await self.driver(kind).update(user, tid, Ref(kind, ident, device_id), bot, req, request)

    # ------------------------------------------------------------ events (thread_log.py)

    async def events(self, user, tid, request):
        """The page's SSE for a thread: always read from the unified log; pumped drivers are pumped meanwhile."""
        kind, ident, device_id, bot = self.resolve(user, tid)
        driver, ref = self.driver(kind), Ref(kind, ident, device_id)
        await driver.check(user, ref, bot)
        header = request.headers.get("last-event-id") or request.query_params.get("last_event_id") or ""
        after = await asyncio.to_thread(self.log.start_after, tid, header)
        initial = []
        if after is None:
            turn = await driver.active_turn(user, ref) if driver.replay_turn else None
            start = await asyncio.to_thread(self.log.turn_start, tid, turn) if turn else None
            after = start if start is not None else await asyncio.to_thread(self.log.tail, tid)
            if driver.announce_state:
                state = await asyncio.to_thread(self.log.last_state, tid)
                if state:
                    initial.append(state)
        return self.watch(user, tid, driver, ref, bot, request, after, initial)

    async def watch(self, user, tid, driver, ref, bot, request, after, initial):
        if driver.needs_pump:
            self.pumps.acquire(tid, lambda: self.pump_source(user, tid, driver, ref, bot))
        try:
            async for chunk in self.log.stream(tid, request, after, initial):
                yield chunk
        finally:
            if driver.needs_pump:
                self.pumps.release(tid)

    def pump_source(self, user, tid, driver, ref, bot):
        native = self.log.native(tid)

        async def running():
            return False
        return driver.source(user, tid, ref, bot, native, running)

    # ------------------------------------------------------------ bot CRUD

    def validate_bot(self, user, req):
        name = (req.name or "").strip()
        color = req.avatar_color or None
        if color is not None and color not in AVATAR_COLORS:
            raise HTTPException(422, "Unsupported avatar color")
        if req.runtime == "direct":
            row = self.provider_row(req.provider_id)
            if not row:
                raise HTTPException(422, "请选择已启用的 Provider")
            model = (req.model or "").strip()
            if model not in self.provider_models(req.provider_id):
                raise HTTPException(422, "这个模型没有配置在该 Provider 中")
            if not self.model_allowed(user, f"{req.provider_id}:{model}"):
                raise HTTPException(403, "没有使用这个 API 的权限")
            return {"name": name or row["name"], "runtime": "direct", "provider_id": req.provider_id, "model": model,
                    "avatar_color": color, "tools": 0, "default_effort": req.default_effort}
        if req.runtime != "harness":
            raise HTTPException(422, "runtime must be direct or harness")
        if req.device_id == SERVER:
            if req.harness not in SERVER_HARNESSES:
                raise HTTPException(422, "本服务器只提供 Antigravity 和 ChatGPT 订阅")
            models = self.server_models(req.harness)
            model = req.model or (models[0] if models else None)
            if not model or model not in models:
                raise HTTPException(422, "这个订阅当前没有可用模型")
            if not self.model_allowed(user, model):
                raise HTTPException(403, "没有使用这个订阅的权限")
            return {"name": name or SERVER_HARNESSES[req.harness]["name"], "runtime": "harness", "device_id": SERVER,
                    "harness": req.harness, "auth_type": "subscription", "tools": 0, "model": model,
                    "avatar_color": color, "default_effort": req.default_effort}
        hapi = self.bridge_module()
        if req.harness not in hapi.AGENTS:
            raise HTTPException(422, "请选择支持的 Harness")
        device = self.device_for(user, req.device_id, req.harness, req.workspace_id)
        workspace = self.workspace_row(device, req.workspace_id) if req.workspace_id else None
        if req.workspace_id and not workspace:
            raise HTTPException(422, "工作目录不属于这台机器")
        subdir = self.check_subdir(device, workspace, req.workspace_subdir)
        if req.auth_type not in {"subscription", "api"}:
            raise HTTPException(422, "auth_type must be subscription or api")
        if req.auth_type == "api":
            if req.harness not in SPAWN_ENV:
                raise HTTPException(422, "这个 Harness 暂不支持使用 fanxin 的 API")
            if not self.provider_row(req.auth_provider_id) or not self.provider_allowed(user, req.auth_provider_id):
                raise HTTPException(422, "请选择可用的 API")
            offered = self.machine_apis(device["id"], req.harness)
            if offered is not None and req.auth_provider_id not in offered:
                raise HTTPException(422, "这台机器上的这个 Harness 没有开放这个 API，请在机器页把它加进候选")
        if not req.tools and req.harness not in NO_TOOLS_MODE:
            raise HTTPException(422, "这个 Harness 不能关闭工具")
        if req.default_permission and req.default_permission not in hapi.PERMISSION_MODES.get(req.harness, ()):
            raise HTTPException(422, "Unsupported permission mode")
        return {"name": name or hapi.AGENTS[req.harness]["name"], "runtime": "harness", "device_id": device["id"],
                "harness": req.harness, "workspace_id": req.workspace_id or None, "workspace_subdir": subdir, "auth_type": req.auth_type,
                "auth_provider_id": req.auth_provider_id if req.auth_type == "api" else None, "tools": int(req.tools),
                "avatar_color": color, "model": req.model, "default_effort": req.default_effort,
                "default_permission": req.default_permission}

    def name_owner(self, name, bot_id=None):
        """The Bot (not archived) that already has this name, ignoring case: names are unique across Fanxin, as a
        Bot's own folder is named after it and groups address Bots by name."""
        with self.db() as conn:
            return conn.execute("SELECT id, name FROM bots WHERE archived=0 AND lower(name)=lower(?) AND id IS NOT ?",
                                (name.strip(), bot_id)).fetchone()

    def check_name(self, name, bot_id=None):
        if self.name_owner(name, bot_id):
            raise HTTPException(409, f"已经有一个叫「{name.strip()}」的 Bot，换个名字")

    def create_bot(self, user, req):
        fields = self.validate_bot(user, req)
        fields = {k: v for k, v in fields.items() if v is not None or k in {"avatar_color"}}
        name = fields.pop("name")
        if (req.name or "").strip():
            self.check_name(name)
        else:  # no name given: the default name, numbered past the Bots that have it
            base, i = name, 2
            while self.name_owner(name):
                name, i = f"{base} {i}", i + 1
        runtime = fields.pop("runtime")
        color = fields.pop("avatar_color", None)
        if req.default_model:
            fields["default_model"] = req.default_model
        with self.db() as conn:
            order = conn.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM bots WHERE owner_id=?", (user["id"],)).fetchone()[0]
            bot = self.insert_bot(conn, user["id"], name=name, runtime=runtime, avatar_color=color, sort_order=order, **fields)
        return bot

    def update_bot(self, user, bot, req):
        fields = req.model_fields_set
        changes = {}
        if "name" in fields and req.name is not None:
            name = req.name.strip()
            if not 1 <= len(name) <= 40:
                raise HTTPException(422, "名称需要 1 到 40 个字符")
            if name.lower() != bot["name"].lower():
                self.check_name(name, bot["id"])
            changes["name"] = name
        if "avatar_color" in fields:
            if req.avatar_color not in AVATAR_COLORS:
                raise HTTPException(422, "Unsupported avatar color")
            changes["avatar_color"] = req.avatar_color
        for key in ("sort_order", "pinned", "archived"):
            if key in fields and getattr(req, key) is not None:
                changes[key] = int(getattr(req, key))
        for key in ("default_model", "default_effort", "default_permission"):
            if key in fields:
                changes[key] = getattr(req, key) or None
        if "tools" in fields and req.tools is not None:
            # Server Harnesses that run over ACP have a tool switch too (off by default); the other server chats do not.
            acp_bot = bot["device_id"] == SERVER and acp_driver.harness_mode(bot["harness"])
            if bot["runtime"] != "harness" or (bot["device_id"] == SERVER and not acp_bot) or (
                    not req.tools and not acp_bot and bot["harness"] not in NO_TOOLS_MODE):
                raise HTTPException(422, "这个 Bot 不能修改工具开关")
            changes["tools"] = int(req.tools)
        if "model" in fields and req.model:
            if bot["runtime"] == "direct":
                if req.model not in self.provider_models(bot["provider_id"]) or not self.model_allowed(user, f"{bot['provider_id']}:{req.model}"):
                    raise HTTPException(422, "这个模型不可用")
            elif bot["device_id"] == SERVER:
                if req.model not in self.server_models(bot["harness"]) or not self.model_allowed(user, req.model):
                    raise HTTPException(422, "这个模型不可用")
            changes["model"] = req.model
        if "workspace_id" in fields:
            if bot["runtime"] != "harness" or bot["device_id"] == SERVER:
                raise HTTPException(422, "这个 Bot 没有工作目录")
            device = self.device_for(user, bot["device_id"], bot["harness"], req.workspace_id)
            workspace = self.workspace_row(device, req.workspace_id) if req.workspace_id else None
            if req.workspace_id and not workspace:
                raise HTTPException(422, "工作目录不属于这台机器")
            changes["workspace_id"] = req.workspace_id or None
            changes["workspace_subdir"] = self.check_subdir(device, workspace, req.workspace_subdir, bot["id"])
        if "default_permission" in fields and changes.get("default_permission"):
            if changes["default_permission"] not in self.bridge_module().PERMISSION_MODES.get(bot["harness"], ()):
                raise HTTPException(422, "Unsupported permission mode")
        if changes:
            changes["updated_at"] = now()
            with self.db() as conn:
                conn.execute(f"UPDATE bots SET {', '.join(k + '=?' for k in changes)} WHERE id=?", (*changes.values(), bot["id"]))
        return self.owned_bot(user, bot["id"])

    def delete_bot(self, user, bot):
        """Delete a Bot that has no threads; Bots with threads are archived instead, so nothing is lost."""
        with self.db() as conn:
            count = conn.execute("SELECT COUNT(*) FROM bot_threads WHERE bot_id=?", (bot["id"],)).fetchone()[0]
            if count:
                conn.execute("UPDATE bots SET archived=1, updated_at=? WHERE id=?", (now(), bot["id"]))
                return {"deleted": False, "archived": True, "threads": count}
            conn.execute("DELETE FROM bots WHERE id=?", (bot["id"],))
        return {"deleted": True, "archived": False}

    # ------------------------------------------------------------ history import (section 8)

    def history_harnesses(self, user, bot, device):
        """Harnesses whose history this Bot's folder can import: its own first, then others the machine has.

        Imported sessions are read-only snapshots, so a Bot may hold history from another Harness
        on the same machine and folder (for example Pi, which cannot run as a Bot yet).
        """
        hapi = self.bridge_module()
        with self.bridge.db() as c:
            scan = c.execute("SELECT payload FROM agent_scans WHERE device=?", (device["id"],)).fetchone()
        found = {e["agent"] for e in json.loads(scan["payload"]) if e.get("found")} if scan else set()
        found = {e for e in found if e in hapi.HISTORY_AGENTS}
        protocol = int(device["manager_protocol"] or 0)
        ids = [bot["harness"]] + sorted(found - {bot["harness"]})
        result = []
        for h in ids:
            if h not in hapi.HISTORY_AGENTS or not self.can_use_machine(user, device["id"], h):
                continue
            if h in hapi.FILE_HISTORY_AGENTS and h != "codex" and protocol < hapi.FILE_HISTORY_PROTOCOL:
                continue
            result.append({"id": h, "name": hapi.HISTORY_AGENTS[h]["name"]})
        return result

    async def history_scan(self, user, bot, request, harness=None):
        device, workspace = self.history_target(user, bot)
        hapi = self.bridge_module()
        choices = self.history_harnesses(user, bot, device)
        harness = harness or bot["harness"]
        if harness not in {c["id"] for c in choices}:
            raise HTTPException(422, "这个 Harness 暂不支持导入历史")
        base = {"project": workspace["path"], "harness": harness, "harnesses": choices}
        if harness == "codex":
            data = await self.hapi(user, device, "GET", "codex/sessions", {"cwd": workspace["path"]})
            if data.get("success") is False:
                raise HTTPException(409, str(data.get("error") or "历史发现失败")[:300])
            sessions = [self.history_item(s) for s in data.get("sessions") or []]
            # Compressed and early-format rollouts are read by the host client; the Hub list shows meanwhile.
            action = None
            if int(device["manager_protocol"] or 0) >= hapi.FILE_HISTORY_PROTOCOL:
                try:
                    action = self.bridge.start_agent_action(device, {"action": "list-history", "agent": "codex",
                                                                     "project": workspace["path"]})
                except HTTPException:
                    action = None
            return {**base, "state": action["state"] if action else "completed", "action_id": action["id"] if action else None,
                    "sessions": sessions}
        started = self.bridge.start_agent_action(device, {"action": "list-history", "agent": harness,
                                                          "project": workspace["path"]})
        return {**base, "state": started["state"], "action_id": started["id"], "sessions": None}

    @staticmethod
    def history_item(entry):
        return {"id": entry.get("id"), "title": entry.get("title") or entry.get("name") or entry.get("summary"),
                "updated_at": ev.ms(entry.get("updatedAt") or entry.get("updated_at") or entry.get("mtime")),
                "imported_thread": None, **({"fanxin_session_id": entry["fanxin_session_id"]} if entry.get("fanxin_session_id") else {})}

    def history_target(self, user, bot):
        if bot["runtime"] != "harness" or bot["device_id"] == SERVER:
            raise HTTPException(422, "只有在机器上运行的 Harness Bot 能导入历史")
        device = self.device_for(user, bot["device_id"], bot["harness"], bot["workspace_id"])
        workspace = self.workspace_row(device, bot["workspace_id"])
        if not workspace:
            raise HTTPException(422, "请先为这个 Bot 选择工作目录")
        return device, workspace

    def history_status(self, user, bot, action_id):
        device, _ = self.history_target(user, bot)
        data = self.bridge.history_result(device, action_id)
        if data.get("action") == "list-history" and isinstance(data.get("sessions"), list):
            # Codex rollouts read by the host are marked so an import goes back to the host, not the Hub.
            prefix = "file:" if data.get("agent") == "codex" else ""
            data["sessions"] = [{**self.history_item(s), "id": prefix + str(s.get("id")), "imported_thread":
                                 f"h_{device['id']}_{s['fanxin_session_id']}" if s.get("fanxin_session_id") else None}
                                for s in data["sessions"]]
        if data.get("action") == "import-history" and data.get("state") == "completed":
            self.attribute_imported(user, bot, device, data.get("imported"))
        return data

    def attribute_imported(self, user, bot, device, imported):
        sessions = []
        for entry in imported if isinstance(imported, list) else [imported]:
            sid = entry.get("sessionId") or entry.get("fanxin_session_id") or entry.get("id") if isinstance(entry, dict) else entry
            if isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid):
                sessions.append(sid)
        for sid in sessions:
            self.bind(user, bot, f"h_{device['id']}_{sid}")
        return [f"h_{device['id']}_{sid}" for sid in sessions]

    async def history_import(self, user, bot, req, request):
        device, workspace = self.history_target(user, bot)
        ids = [s for s in req.session_ids if isinstance(s, str)]
        if not 1 <= len(ids) <= 100:
            raise HTTPException(422, "请选择 1 到 100 个会话")
        harness = req.harness or bot["harness"]
        if harness not in {c["id"] for c in self.history_harnesses(user, bot, device)}:
            raise HTTPException(422, "这个 Harness 暂不支持导入历史")
        if harness == "codex":
            files = [s[5:] for s in ids if s.startswith("file:")]
            ids = [s for s in ids if not s.startswith("file:")]
            if len(files) > 1:
                raise HTTPException(422, "较早的 Codex 会话一次导入一个")
            threads, result = [], {}
            if ids:
                threads, result = await self.codex_hub_import(user, bot, device, workspace, ids, request)
            if files:
                started = self.bridge.start_agent_action(device, {"action": "import-history", "agent": "codex",
                                                                  "project": workspace["path"], "session": files[0]})
                return {"state": started["state"], "action_id": started["id"], "threads": threads}
            return {"state": "completed", "threads": threads, "result": result}
        if len(ids) != 1:
            raise HTTPException(422, "这个 Harness 一次导入一个会话")
        started = self.bridge.start_agent_action(device, {"action": "import-history", "agent": harness,
                                                          "project": workspace["path"], "session": ids[0]})
        return {"state": started["state"], "action_id": started["id"], "threads": []}

    async def codex_hub_import(self, user, bot, device, workspace, ids, request):
        """Codex sessions the Hub importer lists (plain rollouts), imported in one request."""
        async with self.bridge.lock(device["id"]):
            data = await self.hapi(user, device, "POST", "codex/sync-session",
                                   body={"cwd": workspace["path"], "machineId": device["machine_id"], "sessionIds": ids},
                                   rid=self.request_id(request))
        result = data.get("result") or {}
        if result.get("success") is False:
            raise HTTPException(409, str(result.get("error") or "历史读取失败")[:300])
        threads = self.attribute_imported(user, bot, device, [s for s in result.get("hapiSessionIds") or [] if isinstance(s, str)])
        self.sessions_cache.pop(device["id"], None)
        # Sessions the Hub reports later are attributed by sync() through session_index.
        return threads, result

    # ------------------------------------------------------------ resources (section 9.1)

    def resource_usage(self):
        """How many Bots (all users, not archived) use each API and each machine Harness (admin pages)."""
        providers, machines = {}, {}
        with self.db() as conn:
            rows = conn.execute("""SELECT id, name, avatar_color, owner_id, runtime, provider_id, device_id, harness, workspace_id,
                workspace_subdir, auth_type, auth_provider_id FROM bots WHERE archived=0""").fetchall()
            limits = conn.execute("SELECT device_id, harness, providers FROM machine_apis").fetchall()
        workspaces = {}
        def count(table, key, owner, auth=None, bot=None):
            entry = table.setdefault(key, {"bots": 0, "users": set(), "subscription": 0, "api": 0, "list": []})
            entry["bots"] += 1
            if bot is not None:
                entry["list"].append({"id": bot["id"], "name": bot["name"], "avatar_color": bot["avatar_color"], "auth_type": bot["auth_type"]})
            entry["users"].add(owner)
            if auth in {"subscription", "api"}:
                entry[auth] += 1
        for r in rows:
            if r["runtime"] == "direct" and r["provider_id"]:
                count(providers, r["provider_id"], r["owner_id"])
            if r["runtime"] == "harness":
                count(machines.setdefault(r["device_id"], {}), r["harness"], r["owner_id"], r["auth_type"], r)
                if r["auth_type"] == "api" and r["auth_provider_id"]:
                    count(providers, r["auth_provider_id"], r["owner_id"])
                if r["workspace_id"]:
                    workspaces.setdefault(r["device_id"], {}).setdefault(r["workspace_id"], []).append(
                        {"id": r["id"], "name": r["name"], "avatar_color": r["avatar_color"], "harness": r["harness"],
                         "auth_type": r["auth_type"], "subdir": r["workspace_subdir"]})
        plain = lambda table: {k: {"bots": v["bots"], "users": len(v["users"]), "subscription": v["subscription"], "api": v["api"],
                                   **({"list": v["list"]} if v["list"] else {})} for k, v in table.items()}
        apis = {}
        for r in limits:
            apis.setdefault(r["device_id"], {})[r["harness"]] = json.loads(r["providers"])
        return {"providers": plain(providers), "machines": {d: plain(h) for d, h in machines.items()},
                "workspaces": workspaces, "machine_apis": apis}

    def machines_for(self, user):
        """Machines (and their workspaces / Harnesses) the user may build Harness Bots on."""
        hapi = self.bridge_module()
        with self.bridge.db() as c:
            devices = c.execute("SELECT * FROM devices WHERE revoked=0 ORDER BY created_at").fetchall()
        # With the server's own Agents enabled (local_machine.py) that device is "本服务器"; this entry is its subscriptions.
        has_local = any(d["local"] for d in devices)
        result = [{"id": SERVER, "name": self.bridge.server_name() + (" · 订阅" if has_local else ""), "online": True,
                   "harnesses": [{"id": k, "name": v["name"], "models": self.server_models(k)}
                                 for k, v in SERVER_HARNESSES.items()
                                 if any(self.model_allowed(user, m) for m in self.server_models(k))],
                   "workspaces": [], "api_credentials": False}]
        for device in devices:
            if not self.can_use_machine(user, device["id"]):
                continue
            grant = self.machine_grants(user).get(device["id"]) if user["role"] != "admin" else None
            allowed_h = grant.get("harnesses") if isinstance(grant, dict) else None
            allowed_w = grant.get("workspaces") if isinstance(grant, dict) else None
            workspaces = [w for w in self.bridge.workspaces(device) if w["state"] == "active"
                          and (allowed_w is None or w["id"] in allowed_w)]
            result.append({"id": device["id"], "name": device["name"], "online": self.device_online(device),
                           "access": device["access"], "api_credentials": self.supports_spawn_env(device),
                           # Browsing the machine's folders (and adding one found there) is the machine owner's, like on the machines page.
                           "browse": user["role"] == "admin" and device["access"] == "execute"
                                     and int(device["manager_protocol"] or 0) >= hapi_setup.FOLDER_PROTOCOL,
                           "harnesses": [{"id": k, "name": v["name"], "api": k in SPAWN_ENV, "no_tools": k in NO_TOOLS_MODE,
                                          "apis": self.machine_apis(device["id"], k),
                                          "permissions": list(hapi.PERMISSION_MODES.get(k, ()))}
                                         for k, v in hapi.AGENTS.items() if allowed_h is None or k in allowed_h],
                           "workspaces": [{"id": w["id"], "name": w["name"], "path": w["path"], "kind": w.get("kind", "project")}
                                          for w in sorted(workspaces, key=lambda w: w.get("kind") != "fanxin")],
                           "taken": self.taken_subdirs(device["id"])})
        return result

    # ------------------------------------------------------------ event streams

    async def global_events(self, user, request):
        async def stream():
            previous = {}
            yield "retry: 5000\n\n"
            quiet = 0
            while not await request.is_disconnected():
                try:
                    bots = await self.bots_payload(user)
                except Exception:
                    bots = None
                if bots is not None:
                    current = {b["id"]: {k: b.get(k) for k in ("state", "unread", "pending_approvals", "thread_count", "available")}
                               | {"last_activity": (b.get("last_thread") or {}).get("updated_at")} for b in bots}
                    # Groups ride the same stream (keys prefixed "g:") so the sidebar and pop-ups follow them too.
                    try:
                        groups = self.groups.listing(user) if getattr(self, "groups", None) else []
                    except Exception:
                        groups = []
                    for x in groups:
                        current["g:" + x["id"]] = {"state": x.get("state"), "unread": x.get("unread"), "preview": x.get("preview"),
                                                   "round": (x.get("round") or {}).get("state"), "name": x["name"]}
                    changed = [({"type": "group.state", "group_id": k[2:]} if k.startswith("g:") else {"type": "bot.state", "bot_id": k}) | v
                               for k, v in current.items() if previous.get(k) != v]
                    removed = [({"type": "group.removed", "group_id": k[2:]} if k.startswith("g:") else {"type": "bot.removed", "bot_id": k})
                               for k in previous if k not in current]
                    previous = current
                    for out in changed + removed:
                        yield f"data: {json.dumps(out, ensure_ascii=False)}\n\n"
                    quiet = 0 if changed or removed else quiet
                await asyncio.sleep(4)
                quiet += 4
                if quiet >= 16:
                    quiet = 0
                    yield ": keepalive\n\n"
        return stream()


Bots.parse_git_status = HubDriver.parse_git_status
Bots.parse_numstat = staticmethod(HubDriver.parse_numstat)


SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def install(app, g, bridge):
    init_schema(g.db)
    bots = Bots(g, bridge)
    router = APIRouter()

    async def prune_log():
        with contextlib.suppress(Exception):
            await asyncio.to_thread(bots.log.prune)

    app.router.on_startup.append(prune_log)
    app.router.on_startup.append(bots.queue.resume)
    app.router.on_shutdown.append(bots.pumps.shutdown)
    app.router.on_shutdown.append(bots.queue.shutdown)
    app.router.on_shutdown.append(bots.drivers["a"].shutdown)
    quota = quota_module.Quota(g, bridge, bots)

    def current(request, write=False):
        user = getattr(request.state, "user", None)
        if not user:
            raise HTTPException(401, "Unauthorized")
        if write:
            origin = request.headers.get("origin")
            if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
                raise HTTPException(403, "Cross-origin write denied")
        row = bots.user_row(user["id"])
        if row is None:
            raise HTTPException(401, "Unauthorized")
        return row

    def admin(request, write=False):
        user = current(request, write)
        if user["role"] != "admin":
            raise HTTPException(403, "Administrator required")
        return user

    @router.get("/api/bots")
    async def list_bots(request: Request, archived: bool = False):
        user = current(request)
        return {"items": await bots.bots_payload(user, archived)}

    @router.post("/api/bots")
    async def create_bot(req: BotCreate, request: Request):
        user = current(request, True)
        return bots.bot_public(bots.create_bot(user, req))

    @router.get("/api/bots/options")
    async def bot_options(request: Request):
        """What the creation wizard may offer this user: APIs, machines, Harnesses, workspaces, colors."""
        user = current(request)
        catalog = bots.catalog()
        apis = [{"id": p["id"], "name": p.get("name"),
                 "models": [m["id"].split(":", 2)[2] for m in catalog["models"]
                            if m.get("provider") == p["id"] and bots.model_allowed(user, m["id"])]}
                for p in catalog["providers"] if str(p.get("id", "")).startswith("custom:")]
        return {"apis": [a for a in apis if a["models"]], "machines": bots.machines_for(user),
                "avatar_colors": list(AVATAR_COLORS)}

    @router.get("/api/bots/name-check")
    async def bot_name_check(request: Request, name: str = "", bot_id: str = ""):
        """Whether a Bot name is free (the wizard checks while typing; creating and renaming check again)."""
        current(request)
        name = name.strip()
        if not 1 <= len(name) <= 40:
            return {"ok": False, "error": "名称需要 1 到 40 个字符"}
        if bots.name_owner(name, bot_id or None):
            return {"ok": False, "error": f"已经有一个叫「{name}」的 Bot，换个名字"}
        return {"ok": True}

    @router.get("/api/bots/{bot_id}/options")
    async def bot_model_options(bot_id: str, request: Request):
        user = current(request)
        return await bots.model_options(user, bots.owned_bot(user, bot_id))

    @router.get("/api/bots/{bot_id}")
    async def get_bot(bot_id: str, request: Request):
        user = current(request)
        bot = bots.owned_bot(user, bot_id)
        threads = (await bots.list_threads(user, bot, limit=10_000))["items"]
        return bots.bot_public(bot, bots.summary(threads))

    @router.patch("/api/bots/{bot_id}")
    async def patch_bot(bot_id: str, req: BotUpdate, request: Request):
        user = current(request, True)
        return bots.bot_public(bots.update_bot(user, bots.owned_bot(user, bot_id), req))

    @router.delete("/api/bots/{bot_id}")
    async def delete_bot(bot_id: str, request: Request):
        user = current(request, True)
        return bots.delete_bot(user, bots.owned_bot(user, bot_id))

    @router.get("/api/bots/{bot_id}/threads")
    async def bot_threads(bot_id: str, request: Request, limit: int = 50, cursor: str | None = None, archived: bool = False):
        user = current(request)
        bot = bots.owned_bot(user, bot_id)
        await asyncio.to_thread(bots.sync, user)
        return await bots.list_threads(user, bot, max(1, min(limit, 200)), cursor, archived)

    @router.post("/api/bots/{bot_id}/threads")
    async def new_thread(bot_id: str, req: ThreadCreate, request: Request):
        user = current(request, True)
        return await bots.create_thread(user, bots.owned_bot(user, bot_id), req, request)

    @router.post("/api/bots/{bot_id}/history/scan")
    async def history_scan(bot_id: str, request: Request, req: HistoryScan | None = None):
        user = current(request, True)
        return await bots.history_scan(user, bots.owned_bot(user, bot_id), request, (req.harness if req else None))

    @router.get("/api/bots/{bot_id}/history/{action_id}")
    async def history_status(bot_id: str, action_id: str, request: Request):
        user = current(request)
        return bots.history_status(user, bots.owned_bot(user, bot_id), action_id)

    @router.post("/api/bots/{bot_id}/history/import")
    async def history_import(bot_id: str, req: HistoryImport, request: Request):
        user = current(request, True)
        return await bots.history_import(user, bots.owned_bot(user, bot_id), req, request)

    @router.get("/api/threads/{tid}")
    async def thread(tid: str, request: Request):
        return await bots.thread_detail(current(request), tid)

    @router.get("/api/threads/{tid}/messages")
    async def thread_messages(tid: str, request: Request, before: str | None = None, limit: int = 50):
        user = current(request)
        kind, ident, device_id, bot = bots.resolve(user, tid)
        limit = max(1, min(limit, 200))
        if kind == "c":
            messages, cursor = bots.chat_messages(user, ident, before, limit)
        else:
            messages, cursor, _ = await bots.harness_messages(user, bots.device_for(user, device_id, bot["harness"]),
                                                              ident, before, limit)
        return {"items": messages, "next_cursor": cursor}

    @router.post("/api/threads/{tid}/messages")
    async def thread_send(tid: str, req: MessageCreate, request: Request):
        return await bots.send(current(request, True), tid, req, request)

    @router.delete("/api/threads/{tid}/queued/{local_id}")
    async def thread_queued_cancel(tid: str, local_id: str, request: Request):
        return await bots.queued_action(current(request, True), tid, local_id, "cancel", request)

    @router.post("/api/threads/{tid}/queued/{local_id}/steer")
    async def thread_queued_steer(tid: str, local_id: str, request: Request):
        return await bots.queued_action(current(request, True), tid, local_id, "steer", request)

    @router.get("/api/threads/{tid}/options")
    async def thread_options(tid: str, request: Request):
        user = current(request)
        kind, ident, device_id, bot = bots.resolve(user, tid)
        return await bots.model_options(user, bot, kind, ident, device_id)

    @router.post("/api/threads/{tid}/upload")
    async def thread_upload(tid: str, req: UploadBody, request: Request):
        return await bots.upload(current(request, True), tid, req, request)

    @router.get("/api/threads/{tid}/changes")
    async def thread_changes(tid: str, request: Request):
        return JSONResponse(await bots.git_changes(current(request), tid), headers={"Cache-Control": "private, no-store"})

    @router.get("/api/threads/{tid}/changes/diff")
    async def thread_diff(tid: str, request: Request, path: str, staged: bool = False):
        return JSONResponse(await bots.git_diff(current(request), tid, path, staged), headers={"Cache-Control": "private, no-store"})

    # A file from the thread's folder. Served so that it can never run as a page of this site: images (not SVG)
    # and plain text inline, everything else as a download; never sniffed, sandboxed, not cached.
    INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "text/plain"}

    @router.get("/api/threads/{tid}/file")
    async def thread_file(tid: str, request: Request, path: str, download: bool = False):
        content, _ = await bots.read_file(current(request), tid, path)
        name = re.split(r"[\\/]", path.rstrip("\\/"))[-1] or "file"
        guessed = mimetypes.guess_type(name)[0] or ""
        if guessed.startswith("text/") or guessed in {"application/json", "application/xml", "application/javascript"} or not guessed:
            try:
                content.decode("utf-8")
                kind = "text/plain"
            except UnicodeDecodeError:
                kind = guessed if guessed and not guessed.startswith("text/") else "application/octet-stream"
        else:
            kind = guessed
        inline = not download and kind in INLINE_TYPES
        if kind not in INLINE_TYPES:
            kind = "application/octet-stream" if kind in {"image/svg+xml", "text/html", "application/xhtml+xml"} else kind
        headers = {
            "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{urllib.parse.quote(name)}",
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'",
            "Cache-Control": "private, no-store",
        }
        return Response(content, media_type=kind + ("; charset=utf-8" if kind == "text/plain" else ""), headers=headers)

    @router.post("/api/threads/{tid}/stop")
    async def thread_stop(tid: str, request: Request):
        return await bots.stop(current(request, True), tid, request)

    @router.post("/api/threads/{tid}/approvals/{aid}")
    async def thread_approval(tid: str, aid: str, req: ApprovalDecision, request: Request):
        if not re.fullmatch(r"[A-Za-z0-9_:.-]{1,512}", aid):
            raise HTTPException(422, "Invalid approval id")
        return await bots.approve(current(request, True), tid, aid, req, request)

    @router.patch("/api/threads/{tid}")
    async def thread_patch(tid: str, req: ThreadUpdate, request: Request):
        return await bots.update_thread(current(request, True), tid, req, request)

    @router.get("/api/threads/{tid}/events")
    async def thread_events(tid: str, request: Request):
        stream = await bots.events(current(request), tid, request)
        return StreamingResponse(stream, media_type="text/event-stream", headers=SSE_HEADERS)

    @router.get("/api/events")
    async def events(request: Request):
        return StreamingResponse(await bots.global_events(current(request), request),
                                 media_type="text/event-stream", headers=SSE_HEADERS)

    @router.get("/api/admin/resource-usage")
    async def resource_usage(request: Request):
        admin(request)
        return bots.resource_usage()

    @router.put("/api/admin/machines/{device_id}/apis/{harness}")
    async def put_machine_apis(device_id: str, harness: str, request: Request):
        user = admin(request, True)
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(422, "Invalid JSON") from None
        if not isinstance(body, dict) or set(body) != {"apis"}:
            raise HTTPException(422, "apis is required (a list, or null for every API)")
        return bots.set_machine_apis(user, device_id, harness, body["apis"])

    # One interface for every subscription (ChatGPT, Antigravity, each computer's Claude Code, Codex...).
    @router.get("/api/subscriptions")
    async def get_subscriptions(request: Request, refresh: bool = False, machine: str | None = None):
        return JSONResponse(await quota.subscriptions(current(request), refresh, machine), headers={"Cache-Control": "private, no-store"})

    @router.get("/api/balances")
    async def get_balances(request: Request, refresh: bool = False):
        user = current(request)
        return JSONResponse(await quota.balances_payload(user, refresh and user["role"] == "admin"), headers={"Cache-Control": "private, no-store"})

    app.include_router(router)
    bots.quota = quota
    bots.current = current
    return bots
