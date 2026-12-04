"""Admin REST/SSE integration and revocable CLI ingress for pinned HAPI 0.35.0."""
import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import ntpath
import os
import re
import secrets
import sqlite3
import time
import uuid
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

log = logging.getLogger("uvicorn.error")

RELEASE = "0.35.0"
COMMIT = "06d9e51f5c6a3812ddf84bfdb4782596b392fbf1"
# Hub builds this Gateway works with. fanxin.2 adds per-session provider variables (spawn `env`).
HUB_BUILD = "0.35.0+fanxin.2"
HUB_BUILDS = {"0.35.0+fanxin.1", HUB_BUILD}
SPAWN_ENV_HUB_BUILDS = {HUB_BUILD}
SPAWN_RECONNECT_WAIT = 20  # seconds a new session waits for a host whose socket is reconnecting
ID = r"[A-Za-z0-9_-]{1,128}"
PERMISSION_ID = r"[A-Za-z0-9_:.-]{1,512}"
# Folders no Agent may use, from FANXIN_PROTECTED_PATHS (separated like PATH); none by default.
PROTECTED = [p for p in os.getenv("FANXIN_PROTECTED_PATHS", "").split(os.pathsep) if p.strip()]
MAX_BODY = 8 * 1024 * 1024
AGENTS = {
    "codex": {"name": "Codex", "native": "codexSessionId", "permission": "default"},
    "claude": {"name": "Claude Code", "native": "claudeSessionId", "permission": "default"},
    "dsh": {"name": "DeepSeek Harness", "native": "dshSessionId", "permission": None},
    # Antigravity starts asking before it acts; the Bot's own permission choice is applied after spawn.
    "agy": {"name": "Antigravity", "native": "agySessionId", "permission": "request-review"},
}
# Settings a running session accepts from the phone, per engine (HAPI 0.35 shared/src/modes.ts and effort.ts).
# Codex reasoning levels come from its model catalog, so only their shape is checked here.
PERMISSION_MODES = {
    "claude": ("default", "acceptEdits", "auto", "bypassPermissions", "plan"),
    "codex": ("default", "read-only", "autoReview", "yolo"),
    "agy": ("request-review", "acceptEdits", "plan", "always-proceed"),
}
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Variables a Harness may receive at spawn when its Bot uses an API from fanxin (docs/bot-design.md 7.2).
# Hosts announce support with manager protocol 8; older hosts would silently ignore them.
SPAWN_ENV = {
    "claude": {"key": "ANTHROPIC_API_KEY", "base_url": "ANTHROPIC_BASE_URL", "model": "ANTHROPIC_MODEL"},
    "codex": {"key": "OPENAI_API_KEY", "base_url": "OPENAI_BASE_URL"},
}
SPAWN_ENV_PROTOCOL = 8
FILE_READ_MAX = 10 * 1024 * 1024   # the client's own cap on one file read
GIT_READS = {"git-status": set(), "git-diff-numstat": {"staged"}, "git-diff-file": {"path", "staged"}}
ATTACHMENT_FIELDS = {"id": str, "filename": str, "mimeType": str, "size": int, "path": str}
SCAN_AGENTS = {
    **{key: {"name": value["name"], "command": key, "protocol": "原生适配"} for key, value in AGENTS.items()},
    "agy": {"name": "Antigravity", "command": "agy", "protocol": "ACP"},
    "dsh": {"name": "DeepSeek Harness", "command": "dsh", "protocol": "ACP"},
    "cursor": {"name": "Cursor", "command": "agent", "protocol": "ACP"},
    "opencode": {"name": "OpenCode", "command": "opencode", "protocol": "ACP"},
    "copilot": {"name": "GitHub Copilot", "command": "copilot", "protocol": "ACP"},
    "kimi": {"name": "Kimi", "command": "kimi", "protocol": "ACP"},
    "grok": {"name": "Grok Build", "command": "grok", "protocol": "ACP"},
    "pi": {"name": "Pi", "command": "pi", "protocol": "RPC"},
}
# Agents whose native sessions can be listed and imported as read-only history. Their sessions are
# never executable through Fanxin: only AGENTS can be spawned, resumed or aborted.
HISTORY_AGENTS = {key: {"name": SCAN_AGENTS[key]["name"], "native": key + "SessionId"}
                  for key in ("claude", "agy", "dsh", "cursor", "opencode", "copilot", "kimi", "grok", "pi", "codex")}
# Read from files by the host client (Agent-History.cjs); clients announce these readers with
# manager protocol 8. "codex" here means the rollouts the Hub importer skips (compressed or flat).
FILE_HISTORY_AGENTS = {"pi", "codex"}
FILE_HISTORY_PROTOCOL = 8
HISTORY_ID = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"
WINDOWS_CLIENT = {
    "platform": "windows-x64", "label": "Windows x64", "version": "0.35.0+fanxin.1",
    "filename": "Fanxin-HAPI-Windows-0.35.0-fanxin1-open1.zip",
    "bytes": 184333400,
    "sha256": "66850c21c42617afc05a6faea94109d3abb9adc00082b0a697cc8335004100e4",
}


@lru_cache(maxsize=4)
def client_hash(path, size, modified):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def client_release():
    """The Windows package this server serves: the pinned official release, or the one an operator built or
    downloaded and described in `client.json` next to it ({filename, bytes, sha256, version})."""
    directory = Path(os.getenv("FANXIN_HAPI_CLIENT_DIRECTORY", "/opt/fanxin-hapi/clients"))
    release = dict(WINDOWS_CLIENT)
    try:
        custom = json.loads((directory / "client.json").read_text(encoding="utf-8"))
        if (isinstance(custom, dict) and isinstance(custom.get("filename"), str) and custom["filename"] == Path(custom["filename"]).name
                and custom["filename"].lower().endswith(".zip") and isinstance(custom.get("bytes"), int) and custom["bytes"] > 0
                and isinstance(custom.get("sha256"), str) and re.fullmatch(r"[a-f0-9]{64}", custom["sha256"])):
            release.update(filename=custom["filename"], bytes=custom["bytes"], sha256=custom["sha256"],
                           version=str(custom.get("version") or release["version"])[:64])
    except (OSError, ValueError):
        pass
    return directory, release


def client_package():
    directory, release = client_release()
    path = directory / release["filename"]
    try:
        stat = path.stat()
        available = (path.is_file() and not path.is_symlink() and stat.st_size == release["bytes"]
                     and client_hash(str(path), stat.st_size, stat.st_mtime_ns) == release["sha256"])
    except OSError:
        available = False
    return path, {**release, "available": available, "url": "/downloads/fanxin/windows-x64"}


# The Node client (protocol 9-11 could not update itself; 12 and later replace their scripts from the page and restart).
SCRIPTS_PROTOCOL = 12
CLIENT_SCRIPTS = ("fanxin-client.cjs", "redact.cjs", "Agent-History.cjs", "Claude-Usage.cjs", "Import-ClaudeHistory.cjs")
CLIENT_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "deploy" / "hapi"
_scripts_cache = {}


def client_scripts():
    """The client's script files as served for updates: (version, [{name, sha256, data}]). The version is the hash
    of the names and file hashes, computed the same way by the client over its own files."""
    stamp = tuple((name, (CLIENT_SCRIPTS_DIR / name).stat().st_mtime_ns) for name in CLIENT_SCRIPTS)
    if _scripts_cache.get("stamp") != stamp:
        files = []
        for name in CLIENT_SCRIPTS:
            data = (CLIENT_SCRIPTS_DIR / name).read_bytes()
            files.append({"name": name, "sha256": hashlib.sha256(data).hexdigest(), "data": data})
        version = hashlib.sha256("".join(f"{f['name']}\0{f['sha256']}\n" for f in files).encode()).hexdigest()
        _scripts_cache.update(stamp=stamp, value=(version, files))
    return _scripts_cache["value"]


def client_update_state(device, latest):
    """How a host can reach the served client release: current, available (one click), manual or unknown."""
    protocol = device["manager_protocol"] or 0
    if protocol >= SCRIPTS_PROTOCOL:
        reported = device["client_scripts"]
        if not reported:
            return "unknown"
        return "current" if reported == client_scripts()[0] else "available"
    if protocol > 8:  # a Node client from before it could update itself: run the installer, or copy the scripts
        return "manual"
    if not latest:
        return "unavailable"
    release = device["client_release"]
    if release == latest:
        return "current"
    if release and device["manager_protocol"] >= 5 and device["manager_background"]:
        return "available"
    return "manual" if release else "unknown"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def normalized_path(value):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise HTTPException(422, "Invalid project path")
    windows = bool(re.match(r"^[A-Za-z]:[\\/]", value))
    if not windows and not value.startswith("/"):
        raise HTTPException(422, "Absolute project path required")
    if value.startswith(("//", "\\\\")):
        raise HTTPException(422, "Network/device paths are not allowed")
    return (ntpath.normpath(value).replace("\\", "/").casefold() if windows
            else os.path.normpath(value).replace("\\", "/")).rstrip("/") or "/"


ROUTE_WORDS = {"machines", "sessions", "messages", "resume-target", "prepare-local-resume", "handoff-local",
               "resumable", "resume-target-by-agent"}


def safe_route(path):
    return "/".join(part if part in ROUTE_WORDS else "<id>" for part in str(path).split("/"))


def under(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def validate_roots(roots):
    if not isinstance(roots, list) or not 1 <= len(roots) <= 16:
        raise HTTPException(422, "Choose 1 to 16 explicit project roots")
    result = []
    for root in roots:
        path = normalized_path(root)
        if path in {"/", "e:", "c:"} or re.fullmatch(r"[a-z]:", path):
            raise HTTPException(422, "A drive or filesystem root is not a project")
        if any(under(path, normalized_path(p)) or under(normalized_path(p), path) for p in PROTECTED):
            raise HTTPException(422, "Project overlaps the protected learning system")
        result.append(root)
    return result


def register_workspace(c, device_id, name, path, key, existing, kind="project"):
    wid = existing["id"] if existing else str(uuid.uuid4())
    c.execute("""INSERT INTO workspaces(id,device,name,path,path_key,state,created_at,kind) VALUES(?,?,?,?,?,'pending',?,?)
        ON CONFLICT(device,path_key) DO UPDATE SET name=excluded.name,path=excluded.path,state='pending',error='',kind=excluded.kind""",
              (wid, device_id, name, path, key, int(time.time()), kind))
    c.execute("UPDATE devices SET workspace_revision='' WHERE id=?", (device_id,))
    c.execute("DELETE FROM deleted_paths WHERE device=? AND path_key=?", (device_id, key))
    return wid


class Bridge:
    def __init__(self, database, get_user, hub_url=None, secret=None):
        self.database = Path(database)
        self.get_user = get_user
        self.url = (hub_url if hub_url is not None else os.getenv("FANXIN_HAPI_URL", "")).rstrip("/")
        self.secret = secret if secret is not None else os.getenv("FANXIN_HAPI_TOKEN", "")
        # The raw management listener must never become a user-selectable destination.
        if self.url and not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{2,5}", self.url):
            raise ValueError("FANXIN_HAPI_URL must be a fixed loopback HTTP listener")
        self.tokens = {}
        self.hub_build = None  # last build the Hub reported on /health
        self.device_locks = {}
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, owner INTEGER NOT NULL, name TEXT NOT NULL,
                    credential_hash TEXT NOT NULL UNIQUE, namespace TEXT NOT NULL UNIQUE,
                    roots TEXT NOT NULL, machine_id TEXT, revoked INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL, last_seen INTEGER);
                CREATE TABLE IF NOT EXISTS session_index (
                    device TEXT NOT NULL, session TEXT NOT NULL, machine TEXT NOT NULL,
                    native TEXT, engine TEXT, project TEXT NOT NULL,
                    writable INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(device, session));
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, owner INTEGER NOT NULL, device TEXT NOT NULL,
                    path TEXT NOT NULL, payload_hash TEXT NOT NULL, state TEXT NOT NULL,
                    response TEXT, status INTEGER, created_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS workspaces (
                    id TEXT PRIMARY KEY, device TEXT NOT NULL, name TEXT NOT NULL,
                    path TEXT NOT NULL, path_key TEXT NOT NULL, state TEXT NOT NULL,
                    error TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL,
                    UNIQUE(device, path_key));
                CREATE TABLE IF NOT EXISTS deleted_paths (
                    device TEXT NOT NULL, path_key TEXT NOT NULL, PRIMARY KEY(device,path_key));
                CREATE TABLE IF NOT EXISTS deleted_sessions (
                    device TEXT NOT NULL, session TEXT NOT NULL, PRIMARY KEY(device,session));
                CREATE TABLE IF NOT EXISTS history_cutoffs (
                    device TEXT NOT NULL, path_key TEXT NOT NULL, before_at INTEGER NOT NULL,
                    PRIMARY KEY(device,path_key));
                CREATE TABLE IF NOT EXISTS host_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            c.execute("BEGIN IMMEDIATE")
            if "access" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN access TEXT NOT NULL DEFAULT 'execute'")
            if "contexts" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN contexts TEXT NOT NULL DEFAULT '{}'")
            if "workspace_protocol" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN workspace_protocol INTEGER NOT NULL DEFAULT 1")
                for device in c.execute("SELECT id,roots,created_at FROM devices").fetchall():
                    for path in json.loads(device["roots"]):
                        key = normalized_path(path)
                        wid = str(uuid.uuid5(uuid.NAMESPACE_URL, device["id"] + ":" + key))
                        c.execute("INSERT OR IGNORE INTO workspaces(id,device,name,path,path_key,state,created_at) VALUES(?,?,?,?,?,'active',?)",
                                  (wid, device["id"], ntpath.basename(path.rstrip('/\\')) or path, path, key, device["created_at"]))
            if "workspace_revision" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN workspace_revision TEXT NOT NULL DEFAULT ''")
            if "applying_until" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN applying_until INTEGER NOT NULL DEFAULT 0")
            if "manager_seen" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN manager_seen INTEGER")
            if "manager_protocol" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN manager_protocol INTEGER NOT NULL DEFAULT 0")
            if "agent_workspaces" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN agent_workspaces TEXT")
            if "client_release" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN client_release TEXT")
            if "manager_background" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN manager_background INTEGER NOT NULL DEFAULT 0")
            if "client_scripts" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN client_scripts TEXT")
            # The server's own machine (local_machine.py): paired without a code, at most one.
            if "local" not in {r[1] for r in c.execute("PRAGMA table_info(devices)")}:
                c.execute("ALTER TABLE devices ADD COLUMN local INTEGER NOT NULL DEFAULT 0")
            # "fanxin": the machine's own Fanxin folder (each Bot works in a subfolder of it), registered by its client.
            if "kind" not in {r[1] for r in c.execute("PRAGMA table_info(workspaces)")}:
                c.execute("ALTER TABLE workspaces ADD COLUMN kind TEXT NOT NULL DEFAULT 'project'")
            if "workspace" not in {r[1] for r in c.execute("PRAGMA table_info(session_index)")}:
                c.execute("ALTER TABLE session_index ADD COLUMN workspace TEXT")
            for row in c.execute("SELECT device,session,project FROM session_index WHERE workspace IS NULL").fetchall():
                matches = [w for w in c.execute("SELECT id,path_key FROM workspaces WHERE device=?", (row["device"],))
                           if under(normalized_path(row["project"]), w["path_key"])]
                if matches:
                    match = max(matches, key=lambda w: len(w["path_key"]))
                    c.execute("UPDATE session_index SET workspace=? WHERE device=? AND session=?", (match["id"], row["device"], row["session"]))
            # A deletion marker holds no history; it prevents a parent root from restoring removed access.
            for row in c.execute("SELECT device,path_key FROM workspaces WHERE state='archived'").fetchall():
                c.execute("INSERT OR IGNORE INTO deleted_paths VALUES(?,?)", tuple(row))
                c.execute("INSERT OR IGNORE INTO history_cutoffs VALUES(?,?,?)", (*row, int(time.time() * 1000)))
            c.execute("INSERT OR IGNORE INTO deleted_sessions SELECT device,session FROM session_index WHERE workspace IN (SELECT id FROM workspaces WHERE state='archived')")
            c.execute("DELETE FROM session_index WHERE workspace IN (SELECT id FROM workspaces WHERE state='archived')")
            c.execute("DELETE FROM workspaces WHERE state='archived'")
            revoked = [r[0] for r in c.execute('SELECT id FROM devices WHERE revoked=1')]
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for device_id in revoked:
                for table in ['session_index', 'workspaces', 'operations', 'deleted_paths', 'deleted_sessions', 'history_cutoffs', 'agent_actions', 'agent_scans', 'host_pairings', 'subscription_readings']:
                    if table in tables:
                        c.execute(f'DELETE FROM {table} WHERE device=?', (device_id,))
                c.execute("DELETE FROM operations WHERE path='devices' AND json_extract(response,'$.id')=?", (device_id,))
                c.execute('DELETE FROM devices WHERE id=?', (device_id,))
        for device_id in revoked:
            with contextlib.suppress(ValueError):
                (self.database.parent / 'hapi-enrollments' / (str(uuid.UUID(device_id)) + '.json')).unlink(missing_ok=True)

    def workspaces(self, device, *, connection=None):
        with (self.db() if connection is None else contextlib.nullcontext(connection)) as c:
            return [dict(w) for w in c.execute("SELECT id,name,path,path_key,state,error,created_at,kind FROM workspaces WHERE device=? ORDER BY created_at,id", (device["id"],))]

    def workspace(self, device, path, history=False):
        key = normalized_path(path)
        self.device(device["id"])
        with self.db() as c:
            if any(under(key, r[0]) for r in c.execute("SELECT path_key FROM deleted_paths WHERE device=?", (device["id"],))):
                raise HTTPException(403, "Workspace was deleted")
        matches = [w for w in self.workspaces(device) if under(key, w["path_key"])]
        match = max(matches, key=lambda w: len(w["path_key"])) if matches else None
        if not match or match["state"] not in ({"pending", "validated", "active", "error"} if history else {"active"}):
            raise HTTPException(403, "Workspace is not active or path is outside authorized workspaces")
        return match

    def workspace_manifest(self, device):
        items = [w for w in self.workspaces(device) if w["state"] != "archived"]
        return {"revision": fingerprint([{ "id": w["id"], "path": w["path_key"] } for w in items]), "workspaces": items}

    def sync_roots(self, connection, device_id):
        roots = [r[0] for r in connection.execute("SELECT path FROM workspaces WHERE device=? AND state='active' ORDER BY created_at,id", (device_id,))]
        connection.execute("UPDATE devices SET roots=? WHERE id=?", (json.dumps(roots), device_id))

    def activate_workspaces(self, device, metadata, apply=False):
        if device["workspace_protocol"] != 2:
            return
        fields = metadata if isinstance(metadata, dict) else {}
        # A session process started by the Runner registers the machine again without the Runner's
        # whitelist or capabilities. It owns no directory authority: spawn and history paths are
        # still checked against the validated workspaces before every dispatch.
        if "workspaceRoots" not in fields and "capabilities" not in fields:
            return
        roots = fields.get("workspaceRoots")
        if not isinstance(roots, list) or not roots:
            raise HTTPException(409, "Scoped Runner required, including for an empty host")
        reported = sorted(normalized_path(p) for p in validate_roots(roots))
        manifest = self.workspace_manifest(device)
        if device["workspace_revision"] != manifest["revision"]:
            raise HTTPException(409, "Workspace validation is required before starting this Runner")
        valid = [w for w in manifest["workspaces"] if w["state"] in {"active", "validated"}]
        expected = sorted(w["path_key"] for w in valid)
        if expected != reported and not (not expected and len(reported) == 1 and reported[0].endswith('/.fanxin-empty-workspaces')):
            raise HTTPException(409, "Runner roots do not match validated workspace configuration")
        if apply:
            with self.db() as c:
                c.execute("UPDATE workspaces SET state='active',error='' WHERE device=? AND state='validated'", (device["id"],))
                c.execute("UPDATE devices SET applying_until=0 WHERE id=?", (device["id"],))
                self.sync_roots(c, device["id"])

    def bind_contexts(self, device, request):
        reported = {}
        for engine in AGENTS:
            value = request.headers.get("x-fanxin-" + engine + "-home")
            if value:
                normalized = normalized_path(value)
                if any(under(normalized, normalized_path(p)) or under(normalized_path(p), normalized) for p in PROTECTED):
                    raise HTTPException(403, "Protected engine context")
                reported[engine] = value
        if reported:
            with self.db() as c:
                current = json.loads(c.execute("SELECT contexts FROM devices WHERE id=?", (device["id"],)).fetchone()[0])
                for engine, value in reported.items():
                    if engine in current and normalized_path(current[engine]) != normalized_path(value):
                        raise HTTPException(409, "Engine context changed; enroll a separate device identity")
                c.execute("UPDATE devices SET contexts=? WHERE id=?", (json.dumps({**current, **reported}), device["id"]))
        return self.device(device["id"])

    @contextlib.contextmanager
    def db(self):
        c = sqlite3.connect(self.database, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    DEFAULT_SERVER_NAME = "主服务器"

    def server_name(self):
        """Display name of the machine Fanxin itself runs on (editable on the machines page)."""
        with self.db() as c:
            row = c.execute("SELECT value FROM host_settings WHERE key='server_name'").fetchone()
        return row["value"] if row else self.DEFAULT_SERVER_NAME

    def set_server_name(self, name):
        with self.db() as c:
            c.execute("INSERT INTO host_settings(key,value) VALUES('server_name',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (name,))
            c.execute("UPDATE devices SET name=? WHERE local=1 AND revoked=0", (name,))
        return name

    def admin(self, request, write=False):
        user = self.get_user(request)
        if not user:
            raise HTTPException(401, "Unauthorized")
        if user["role"] != "admin":
            raise HTTPException(403, "Administrator required")
        if write:
            origin = request.headers.get("origin")
            if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
                raise HTTPException(403, "Cross-origin write denied")
        return user

    def device(self, device_id, owner=None):
        with self.db() as c:
            row = c.execute("SELECT * FROM devices WHERE id=? AND revoked=0", (device_id,)).fetchone()
        if not row or (owner is not None and row["owner"] != owner):
            raise HTTPException(404, "Device not found")
        return row

    def credential(self, token):
        if not token or len(token) > 256:
            raise HTTPException(401, "Device credential required")
        with self.db() as c:
            row = c.execute("SELECT * FROM devices WHERE credential_hash=? AND revoked=0", (digest(token),)).fetchone()
        if not row:
            raise HTTPException(401, "Device credential rejected")
        # Revoking/disabling/demoting the owning Fanxin account also closes ingress.
        if not self.owner_enabled(row["owner"]):
            raise HTTPException(401, "Device owner unavailable")
        return row

    def owner_enabled(self, owner):
        return self.owner_check(owner)

    def project(self, device, value, history=False):
        path = normalized_path(value)
        if any(under(path, normalized_path(p)) for p in PROTECTED):
            raise HTTPException(403, "Protected project")
        self.workspace(device, value, history)
        return value

    def ready(self):
        if not self.url or not self.secret:
            raise HTTPException(503, "HAPI is not configured; ordinary chat remains available")

    async def jwt(self, device, client):
        self.ready()
        cached = self.tokens.get(device["namespace"])
        if cached and cached[1] > time.monotonic():
            return cached[0]
        health = await client.get(self.url + "/health")
        try:
            build = health.json().get("fanxinBuild")
        except (ValueError, AttributeError):
            build = None
        if health.status_code != 200 or build not in HUB_BUILDS:
            raise HTTPException(503, "The pinned Fanxin HAPI Hub build is required")
        self.hub_build = build
        r = await client.post(self.url + "/api/auth", json={"accessToken": self.secret + ":" + device["namespace"]})
        if r.status_code != 200:
            raise HTTPException(502, "HAPI authentication unavailable")
        token = r.json()["token"]
        self.tokens[device["namespace"]] = (token, time.monotonic() + 3 * 3600)
        return token

    def clean(self, value):
        if isinstance(value, dict):
            return {k: self.clean(v) for k, v in value.items() if k.casefold() not in {
                "token", "accesstoken", "authorization", "cli_api_token", "apikey", "api_key", "secret"}}
        if isinstance(value, list):
            return [self.clean(v) for v in value]
        if isinstance(value, str) and self.secret:
            return value.replace(self.secret, "[REDACTED]")
        return value

    @staticmethod
    def handler_missing(data):
        message = data.get("message") if isinstance(data, dict) and data.get("type") == "error" else None
        return isinstance(message, str) and message.startswith("RPC handler not registered")

    @staticmethod
    def host_unreachable(status, data):
        # The hub answers 500 when the machine's client has no handler for an RPC (old client or dropped socket).
        message = data.get("error") if isinstance(data, dict) else None
        if status == 500 and isinstance(message, str) and message.startswith(("RPC handler not registered", "RPC socket disconnected")):
            return 503, {"error": "这台主机上的繁星客户端暂时没有连上（刚更新或重启后通常一两分钟内会恢复）。如果一直这样，请确认那台电脑上的客户端窗口或后台任务还在运行。",
                         "code": "host_rpc_unavailable", "hub_error": message[:200]}
        return status, data

    async def hub(self, device, method, path, body=None, params=None):
        self.ready()
        try:
            async with httpx.AsyncClient(timeout=45, trust_env=False) as client:
                token = await self.jwt(device, client)
                r = await client.request(method, self.url + path, json=body, params=params,
                                         headers={"Authorization": "Bearer " + token})
                # Retry only reads after credential expiry; writes remain unknown on failure.
                if r.status_code == 401 and method == "GET":
                    self.tokens.pop(device["namespace"], None)
                    token = await self.jwt(device, client)
                    r = await client.get(self.url + path, params=params, headers={"Authorization": "Bearer " + token})
                if len(r.content) > MAX_BODY:
                    raise HTTPException(502, "HAPI response exceeds limit")
                try:
                    data = self.clean(r.json())
                except ValueError:
                    raise HTTPException(502, "Invalid HAPI response") from None
                return self.host_unreachable(r.status_code, data)
        except httpx.HTTPError:
            raise HTTPException(503, "HAPI connection unavailable; reconcile before any new write") from None

    async def session(self, device, sid, writing=False):
        with self.db() as c:
            if c.execute("SELECT 1 FROM deleted_sessions WHERE device=? AND session=?", (device["id"], sid)).fetchone():
                raise HTTPException(404, "Session was deleted from 繁星")
        status, data = await self.hub(device, "GET", "/api/sessions/" + sid)
        if status != 200:
            raise HTTPException(status, "Session unavailable")
        session = data["session"]
        if not self.visible_session(device, session):
            raise HTTPException(403, "Session is outside current workspace authorization")
        meta = session.get("metadata") or {}
        if meta.get("machineId") != device["machine_id"]:
            raise HTTPException(403, "Session is not on the selected machine")
        self.project(device, meta.get("path"), history=not writing)
        workspace = self.workspace(device, meta["path"], history=not writing)
        engine = meta.get("flavor", "claude")
        native_key = (AGENTS.get(engine) or HISTORY_AGENTS.get(engine) or {}).get("native")
        if not native_key:
            raise HTTPException(409, "Engine is not supported by this integration")
        with self.db() as c:
            c.execute("""INSERT INTO session_index(device,session,machine,native,engine,project,workspace)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(device,session) DO UPDATE SET
                machine=excluded.machine,native=excluded.native,engine=excluded.engine,project=excluded.project,workspace=excluded.workspace""",
                      (device["id"], sid, device["machine_id"],
                       meta.get(native_key), engine, meta["path"], workspace["id"]))
            index = c.execute("SELECT * FROM session_index WHERE device=? AND session=?", (device["id"], sid)).fetchone()
        shared = engine == "codex" and (meta.get("capabilities") or {}).get("concurrentClients") is True
        writable = workspace["state"] == "active" and (bool(index["writable"]) or shared)
        if writing and (not writable or (session.get("active") and (session.get("agentState") or {}).get("controlledByUser") is True and not shared)):
            raise HTTPException(409, "External session is read-only; safely resume an inactive session first")
        data["fanxin"] = {"device_id": device["id"], "project": meta["path"], "engine": engine,
                          "workspace_id": workspace["id"], "workspace_state": workspace["state"],
                          "abortable": bool(index["writable"]) or shared,
                          "native_id": index["native"], "writable": writable,
                          "engine_contexts": json.loads(device["contexts"]),
                          "resumable": workspace["state"] == "active" and (writable or meta.get("startedBy") == "runner"),
                          "requests": {rid: fingerprint(req) for rid, req in ((session.get("agentState") or {}).get("requests") or {}).items()}}
        return data

    async def body(self, request):
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > MAX_BODY:
                raise HTTPException(413, "Request too large")
        try:
            result = json.loads(content or b"{}")
        except ValueError:
            raise HTTPException(422, "Invalid JSON") from None
        if not isinstance(result, dict):
            raise HTTPException(422, "JSON object required")
        return result

    def reserve(self, rid, user, device, path, body):
        try:
            uuid.UUID(rid)
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(422, "A stable UUID X-Request-ID is required") from None
        signature = fingerprint(body)
        with self.db() as c:
            c.execute("INSERT OR IGNORE INTO operations VALUES(?,?,?,?,?,'unknown',NULL,NULL,?)",
                      (rid, user["id"], device["id"], path, signature, int(time.time())))
            inserted = c.execute("SELECT changes()").fetchone()[0] == 1
            row = c.execute("SELECT * FROM operations WHERE id=?", (rid,)).fetchone()
        if (row["owner"], row["device"], row["path"], row["payload_hash"]) != (user["id"], device["id"], path, signature):
            raise HTTPException(409, "Request ID is already bound to another operation")
        if not inserted:
            if row["response"] is not None:
                return JSONResponse(json.loads(row["response"]), status_code=row["status"])
            return JSONResponse({"state": "unknown", "request_id": rid, "detail": "Already dispatched; reconcile, do not resend"}, status_code=409)
        return None

    def finish(self, request_id, data, status=200, state="hub_acknowledged", *, connection=None):
        with (self.db() if connection is None else contextlib.nullcontext(connection)) as c:
            c.execute("UPDATE operations SET state=?,response=?,status=? WHERE id=?",
                      (state, json.dumps(data), status, request_id))
        return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})

    async def rest(self, device_id, path, request):
        user = self.admin(request, request.method != "GET")
        body = None if request.method == "GET" else await self.body(request)
        return await self.call(user, self.device(device_id, user["id"]), request.method, path,
                               dict(request.query_params), body, request.headers.get("x-request-id", ""))

    def check_spawn_env(self, device, agent, env):
        names = set(SPAWN_ENV.get(agent, {}).values())
        if (not isinstance(env, dict) or not env or not set(env) <= names
                or not all(isinstance(v, str) and 1 <= len(v) <= 4096 and "\x00" not in v for v in env.values())):
            raise HTTPException(422, "Unsupported spawn environment")
        if (device["manager_protocol"] or 0) < SPAWN_ENV_PROTOCOL:
            raise HTTPException(409, "这台机器的客户端还不支持用 API Key 启动，请更新客户端")
        if self.hub_build is not None and self.hub_build not in SPAWN_ENV_HUB_BUILDS:
            raise HTTPException(409, "服务器上的 HAPI Hub 还不支持用 API Key 启动，请先更新 Hub")

    async def call(self, user, device, method, path, params, body, request_id=""):
        """Validated HAPI operation, shared by the REST proxy and the Bot thread adapter.

        The caller has already checked that `user` may act on `device`.
        """
        params = dict(params or {})
        if any(k not in {"limit", "beforeSeq", "beforeAt", "afterSeq", "afterAt", "untilSeq", "untilAt", "epoch", "cwd", "machineId", "refresh", "staged", "path", "maxBytes"} for k in params):
            raise HTTPException(422, "Unsupported query field")
        sid_match = re.fullmatch(rf"sessions/({ID})(?:/(.*))?", path)
        machine_match = re.fullmatch(rf"machines/({ID})(?:/(.*))?", path)
        if {"staged", "path", "maxBytes"} & set(params) and not (method == "GET" and sid_match and (sid_match[2] in GIT_READS or sid_match[2] == "file")):
            raise HTTPException(422, "Unsupported query field")
        body = None if method == "GET" else dict(body or {})
        approval_fingerprint = None
        if device["access"] == "status" and path not in {"machines", "sessions"}:
            raise HTTPException(403, "This device is authorized for status only")
        if method != "GET" and device["access"] != "execute" and path != "codex/sync-session":
            raise HTTPException(403, "This device does not authorize native execution")
        if method != "GET" and device["applying_until"] > int(time.time()) and not path.endswith('/abort'):
            raise HTTPException(409, "主机正在应用配置，请稍后重试")
        if method == "GET":
            if path in {"machines", "sessions"}:
                status, data = await self.hub(device, "GET", "/api/" + path, params=params)
                if status == 200 and path == "machines":
                    data["machines"] = [m for m in data.get("machines", []) if m["id"] == device["machine_id"]]
                if status == 200 and path == "sessions":
                    data["sessions"] = [{**s, "fanxin_workspace_id": self.workspace(device, s["metadata"]["path"], history=True)["id"]}
                                        for s in data.get("sessions", []) if self.visible_session(device, s)]
                return JSONResponse(data, status_code=status)
            if path == "codex/sessions":
                self.project(device, params.get("cwd"))
                params["machineId"] = device["machine_id"] or "unbound"
            elif sid_match and sid_match[2] in GIT_READS:
                # Git status and diffs show file content from the host, so they need execution access, not history access.
                if device["access"] != "execute":
                    raise HTTPException(403, "This device is not authorized to read workspace files")
                if set(params) - GIT_READS[sid_match[2]] or params.get("staged") not in {None, "true", "false"}:
                    raise HTTPException(422, "Unsupported query field")
                if sid_match[2] == "git-diff-file":
                    file = params.get("path", "")
                    if (not 1 <= len(file) <= 4096 or "\x00" in file or file.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", file)
                            or ".." in re.split(r"[\\/]", file)):
                        raise HTTPException(422, "A relative path inside the session folder is required")
                await self.session(device, sid_match[1])
            elif sid_match and sid_match[2] == "file":
                # A file in the session's folder (the client refuses anything outside it, links included), for the
                # page to preview or download: workspace content, so it needs execution access like the Git reads.
                if device["access"] != "execute":
                    raise HTTPException(403, "This device is not authorized to read workspace files")
                file = params.get("path", "")
                size = params.get("maxBytes", str(FILE_READ_MAX))
                if (set(params) - {"path", "maxBytes"} or not 1 <= len(file) <= 4096 or "\x00" in file
                        or not str(size).isdigit() or not 1 <= int(size) <= FILE_READ_MAX):
                    raise HTTPException(422, "A file path is required")
                params["maxBytes"] = str(size)
                await self.session(device, sid_match[1])
            elif sid_match and sid_match[2] in {None, "messages"}:
                detail = await self.session(device, sid_match[1])
                if sid_match[2] is None:
                    return detail
            elif machine_match and machine_match[1] == device["machine_id"] and machine_match[2] in {"agent-availability", "agent-quotas", *(e + "-models" for e in AGENTS)}:
                pass
            else:
                raise HTTPException(404, "Unsupported HAPI read")
            status, data = await self.hub(device, "GET", "/api/" + path, params=params)
            if status == 200 and path == "codex/sessions":
                data["sessions"] = self.project_histories(device, data.get("sessions", []), params["cwd"])
            return JSONResponse(data, status_code=status)

        if method == "DELETE":
            # Taking back a message that is still waiting in the Hub's queue (the agent has not read it yet).
            if not (sid_match and re.fullmatch(ID, (sid_match[2] or "").removeprefix("messages/")) and (sid_match[2] or "").startswith("messages/")):
                raise HTTPException(404, "Unsupported HAPI write")
            await self.session(device, sid_match[1], writing=True)
            status, data = await self.hub(device, "DELETE", "/api/" + path)
            return JSONResponse(data, status_code=status)
        allowed = set()
        if machine_match and machine_match[1] == device["machine_id"] and machine_match[2] in {"spawn", "list-directory"}:
            if machine_match[2] == "list-directory":
                self.project(device, body.get("path"))
                allowed = {"path", "includeHidden"}
            else:
                self.project(device, body.get("directory"))
                if not isinstance(body.get("agent"), str) or body["agent"] not in AGENTS:
                    raise HTTPException(422, "Select a supported Agent")
                if device["agent_workspaces"] is not None or body["agent"] == "dsh":
                    allowed_workspaces = json.loads(device["agent_workspaces"] or "{}").get(body["agent"], [])
                    workspace = self.workspace(device, body["directory"])
                    if workspace["id"] not in allowed_workspaces:
                        raise HTTPException(403, "请先为此 Agent 添加并授权该工作目录")
                allowed = {"directory", "agent", "model", "modelReasoningEffort"}
                if "env" in body:
                    self.check_spawn_env(device, body["agent"], body["env"])
                    allowed.add("env")
        elif path == "codex/sync-session":
            self.project(device, body.get("cwd"))
            if body.get("machineId") != device["machine_id"]:
                raise HTTPException(403, "Machine mismatch")
            requested = body.get("sessionIds")
            if not isinstance(requested, list) or not 1 <= len(requested) <= 100 or not all(isinstance(s, str) for s in requested):
                raise HTTPException(422, "Select 1 to 100 native session IDs")
            source_status, source = await self.hub(device, "GET", "/api/codex/sessions",
                params={"cwd": body["cwd"], "machineId": device["machine_id"]})
            if source_status != 200 or source.get("success") is not True:
                raise HTTPException(503, "Native history discovery is unavailable")
            candidates = {item["id"] for item in self.project_histories(device, source.get("sessions", []), body["cwd"])}
            if not set(requested) <= candidates:
                raise HTTPException(403, "Native session is outside the selected host/project")
            allowed = {"cwd", "machineId", "sessionIds"}
        elif sid_match:
            sid, action = sid_match.groups()
            detail = await self.session(device, sid, writing=action not in {"resume", "messages/queued-state", "abort"})
            if action == "resume":
                if detail["session"].get("active"):
                    raise HTTPException(409, "Session is already active; no ownership takeover")
                if not detail["fanxin"]["resumable"]:
                    raise HTTPException(409, "External history is read-only; native ownership takeover has not been verified")
                allowed = set()
                if "env" in body:
                    # A session started with an API resumes with the same API, not the host login.
                    self.check_spawn_env(device, detail["fanxin"]["engine"], body["env"])
                    allowed = {"env"}
            elif re.fullmatch(rf"messages/{ID}/steer", action or ""):
                # Deliver a queued message into the turn that is running now (native steer).
                allowed = set()
            elif action in {"abort", "messages/queued-state"}:
                if action == "abort" and not detail["fanxin"]["abortable"]:
                    raise HTTPException(403, "External session ownership has not been verified")
                allowed = {"localIds"} if action.endswith("queued-state") else set()
            elif action == "messages":
                attachments = body.get("attachments", [])
                if not isinstance(attachments, list) or len(attachments) > 10 or not all(
                        isinstance(a, dict) and set(a) == set(ATTACHMENT_FIELDS)
                        and all(isinstance(a[k], t) and not isinstance(a[k], bool) for k, t in ATTACHMENT_FIELDS.items())
                        and all(1 <= len(a[k]) <= 4096 for k in ("id", "filename", "mimeType", "path"))
                        for a in attachments):
                    raise HTTPException(422, "Up to 10 uploaded attachments")
                if not isinstance(body.get("text"), str) or len(body["text"]) > 100000 or not (body["text"] or attachments):
                    raise HTTPException(422, "Message text required (max 100000 characters)")
                allowed = {"text", "attachments"}
            elif action == "upload":
                name, content, mime = body.get("filename"), body.get("content"), body.get("mimeType")
                if not isinstance(name, str) or not 1 <= len(name) <= 255 or re.search(r"[\\/\x00]", name) or name in {".", ".."}:
                    raise HTTPException(422, "A file name without folders is required")
                if not isinstance(content, str) or not content or not re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", content):
                    raise HTTPException(422, "File content must be base64")
                if not isinstance(mime, str) or not 1 <= len(mime) <= 255:
                    raise HTTPException(422, "File type required")
                allowed = {"filename", "content", "mimeType"}
            elif action == "effort":
                if detail["fanxin"]["engine"] != "claude":
                    raise HTTPException(400, "Effort is changed this way only for Claude Code sessions")
                if body.get("effort") not in (*CLAUDE_EFFORTS, None):
                    raise HTTPException(422, "Unsupported effort")
                allowed = {"effort"}
            elif action == "model-reasoning-effort":
                if detail["fanxin"]["engine"] != "codex":
                    raise HTTPException(400, "Reasoning effort is changed this way only for Codex sessions")
                level = body.get("modelReasoningEffort")
                if level is not None and (not isinstance(level, str) or not re.fullmatch(r"[a-z]{1,20}", level)):
                    raise HTTPException(422, "Unsupported reasoning effort")
                allowed = {"modelReasoningEffort"}
            elif action == "permission-mode":
                if body.get("mode") not in PERMISSION_MODES.get(detail["fanxin"]["engine"], ()):
                    raise HTTPException(422, "Unsupported permission mode for this Agent")
                allowed = {"mode"}
            elif action == "model":
                if not isinstance(body.get("model"), str) or not 1 <= len(body["model"]) <= 200:
                    raise HTTPException(422, "Native model ID required")
                allowed = {"model"}
            elif re.fullmatch(rf"permissions/{PERMISSION_ID}/(approve|deny)", action or ""):
                rid = action.split("/")[1]
                approval_fingerprint = body.pop("expected_fingerprint", None)
                if approval_fingerprint is None or approval_fingerprint != detail["fanxin"]["requests"].get(rid):
                    raise HTTPException(409, "Approval expired or request changed")
                allowed = {"answers", "decision"} if action.endswith("approve") else {"decision"}
            else:
                raise HTTPException(404, "Unsupported HAPI write")
        else:
            raise HTTPException(404, "Unsupported HAPI write")
        if set(body) - allowed or params:
            raise HTTPException(422, "Unsupported operation field")
        if machine_match and machine_match[2] == "spawn":
            permission = AGENTS[body["agent"]]["permission"]
            if permission is not None:
                body["permissionMode"] = permission
        elif sid_match and sid_match[2] == "resume":
            permission = AGENTS[detail["fanxin"]["engine"]]["permission"]
            if permission is not None:
                body["permissionMode"] = permission
        # Dedupe before dispatch; no write is retried by the transport or on restart.
        replay = self.reserve(request_id, user, device, path,
                              {**body, "_native_request_fingerprint": approval_fingerprint} if approval_fingerprint else body)
        if replay is not None:
            return replay
        if sid_match and sid_match[2] == "messages":
            body = {**body, "localId": request_id}
        status, data = await self.hub(device, "POST", "/api/" + path, body)
        if path.endswith("/spawn"):
            # "handler not registered" means the host's socket was down and the command never reached the
            # client, so waiting for the reconnect and sending it again cannot run it twice.
            deadline = time.monotonic() + SPAWN_RECONNECT_WAIT
            while self.handler_missing(data) and time.monotonic() < deadline:
                await asyncio.sleep(2)
                status, data = await self.hub(device, "POST", "/api/" + path, body)
            if self.handler_missing(data):
                logging.getLogger("uvicorn.error").info("hapi spawn not delivered: host socket still down after wait")
                data = {"type": "error", "message": "这台主机暂时没有连上繁星，新会话没有创建。请稍等片刻再试。"}
        if status < 300:
            created = data.get("sessionId") if path.endswith("/spawn") else (sid_match[1] if sid_match and sid_match[2] == "resume" else None)
            if created:
                spawned = (body["agent"], body["directory"]) if path.endswith("/spawn") else None
                await self.register_created(device, created, spawned)
        result = {"request_id": request_id, "transport": "acknowledged", "execution": "not_confirmed", "result": data}
        state = "hub_acknowledged" if status < 300 and data.get("type") != "error" and data.get("success") is not False else "rejected"
        return self.finish(request_id, result, status, state)

    async def register_created(self, device, sid, spawned):
        """Make a session the Hub just started abortable, even if the follow-up read fails.

        The Hub has already launched the native process; a failed verification must
        not leave it running with no Fanxin record or an operation stuck in "unknown".
        """
        if not isinstance(sid, str) or not re.fullmatch(ID, sid):
            log.warning("hapi hub returned an invalid session id device=%s", device["id"][:8])
            return
        with self.db() as c:
            if spawned:
                engine, project = spawned
                c.execute("""INSERT INTO session_index(device,session,machine,engine,project,writable) VALUES(?,?,?,?,?,1)
                    ON CONFLICT(device,session) DO UPDATE SET writable=1""",
                          (device["id"], sid, device["machine_id"], engine, project))
            else:
                c.execute("UPDATE session_index SET writable=1 WHERE device=? AND session=?", (device["id"], sid))
        try:
            await self.session(device, sid)
        except (HTTPException, KeyError, TypeError, ValueError) as error:
            log.warning("hapi created session could not be verified device=%s reason=%s",
                        device["id"][:8], getattr(error, "detail", type(error).__name__))
            return
        with self.db() as c:
            c.execute("UPDATE session_index SET writable=1 WHERE device=? AND session=?", (device["id"], sid))

    def visible_session(self, device, session):
        meta = session.get("metadata") or {}
        if meta.get("machineId") != device["machine_id"]:
            return False
        try:
            path_key = normalized_path(meta.get("path"))
        except HTTPException:
            return False
        with self.db() as c:
            if c.execute("SELECT 1 FROM deleted_sessions WHERE device=? AND session=?", (device["id"], session["id"])).fetchone():
                return False
            created = session.get("createdAt", 0)
            created = created if isinstance(created, (int, float)) else 0
            if created < 100000000000:
                created *= 1000
            for row in c.execute("SELECT path_key,before_at FROM history_cutoffs WHERE device=?", (device["id"],)):
                if under(path_key, row["path_key"]) and created <= row["before_at"]:
                    return False
        try:
            self.project(device, meta.get("path"), history=True)
        except HTTPException:
            return False
        return True

    def lock(self, device_id):
        return self.device_locks.setdefault(device_id, asyncio.Lock())

    @staticmethod
    def is_control_path(path):
        return bool(re.fullmatch(rf"sessions/{ID}/(?:abort|permissions/{PERMISSION_ID}/(?:approve|deny))", path))

    async def remove_device(self, device):
        """Delete a machine and everything Fanxin keeps about it; its credential stops working."""
        device_id = device["id"]
        async with self.lock(device_id):
            await self.deletion_sessions(device)
            with self.db() as c:
                for table in ["session_index", "workspaces", "operations", "deleted_paths", "deleted_sessions", "history_cutoffs", "agent_actions", "agent_scans", "host_pairings", "subscription_readings"]:
                    c.execute(f"DELETE FROM {table} WHERE device=?", (device_id,))
                c.execute("DELETE FROM operations WHERE path='devices' AND json_extract(response,'$.id')=?", (device_id,))
                c.execute("DELETE FROM devices WHERE id=?", (device_id,))
            self.tokens.pop(device["namespace"], None)
            target = self.database.parent / "hapi-enrollments" / (str(uuid.UUID(device_id)) + ".json")
            target.unlink(missing_ok=True)

    async def deletion_sessions(self, device, workspace=None):
        if not device["machine_id"]:
            return []
        status, data = await self.hub(device, "GET", "/api/sessions")
        if status != 200 or not isinstance(data.get("sessions"), list):
            raise HTTPException(503, "无法核对运行任务，请恢复 Hub 连接后重试删除")
        rows = [s for s in data["sessions"] if (s.get("metadata") or {}).get("machineId") == device["machine_id"]]
        if workspace:
            rows = [s for s in rows if under(normalized_path(s["metadata"].get("path")), workspace["path_key"])]
        running = [{"id": s["id"], "name": (s.get("metadata") or {}).get("name") or s["id"]}
                   for s in rows if s.get("thinking") or (s.get("agentState") or {}).get("requests")]
        if running:
            raise HTTPException(409, {"message": "请先结束这些任务，再删除", "sessions": running})
        return rows

    def project_histories(self, device, items, project):
        selected = normalized_path(project)
        result = []
        for item in items:
            try:
                self.project(device, item.get("cwd"))
                if under(normalized_path(item["cwd"]), selected):
                    result.append(item)
            except HTTPException:
                continue
        return result

    async def cli(self, path, request):
        raw = request.headers.get("authorization", "")
        device = self.credential(raw[7:] if raw.startswith("Bearer ") else "")
        self.ready()
        if not re.fullmatch(rf"(?:machines(?:/{ID})?|sessions(?:/(?:{ID}(?:/(?:messages|resume-target|prepare-local-resume|handoff-local))?|resumable|resume-target-by-agent))?)", path):
            raise HTTPException(404, "CLI route is not allowed")
        body = await self.body(request) if request.method == "POST" else None
        if request.method == "POST" and path == "machines":
            machine = body.get("id")
            if not isinstance(machine, str) or not re.fullmatch(ID, machine):
                raise HTTPException(422, "Invalid machine ID")
            if device["machine_id"] and device["machine_id"] != machine:
                raise HTTPException(403, "Device is bound to a different machine")
            self.activate_workspaces(device, body.get("metadata"))
            with self.db() as c:
                c.execute("UPDATE devices SET machine_id=? WHERE id=? AND machine_id IS NULL", (machine, device["id"]))
            device = self.device(device["id"])
            if device["machine_id"] != machine:
                raise HTTPException(403, "Device is bound to a different machine")
            device = self.bind_contexts(device, request)
        if request.method == "POST" and path == "sessions":
            if device["access"] == "status":
                raise HTTPException(403, "Status-only device cannot publish session history")
            meta = body.get("metadata") or {}
            if not isinstance(meta, dict) or (body.get("machine") is not None and not isinstance(body["machine"], dict)):
                raise HTTPException(422, "Invalid native session metadata")
            if meta.get("machineId") != device["machine_id"]:
                raise HTTPException(403, "Machine mismatch")
            if body.get("machine") and body["machine"].get("id") != device["machine_id"]:
                raise HTTPException(403, "Embedded machine mismatch")
            self.project(device, meta.get("path"))
            device = self.bind_contexts(device, request)
        try:
            async with httpx.AsyncClient(timeout=45, trust_env=False) as client:
                r = await client.request(request.method, self.url + "/cli/" + path,
                    json=body, params=dict(request.query_params),
                    headers={"Authorization": "Bearer " + self.secret + ":" + device["namespace"]})
                data = self.clean(r.json())
            if request.method == "POST" and path == "machines" and r.status_code == 200:
                self.activate_workspaces(device, body.get("metadata"), apply=True)
            with self.db() as c:
                c.execute("UPDATE devices SET last_seen=? WHERE id=?", (int(time.time()), device["id"]))
            return JSONResponse(data, status_code=r.status_code, headers={"X-Hapi-Protocol-Version": "1"})
        except (httpx.HTTPError, ValueError) as error:
            log.warning("hapi cli proxy failed device=%s method=%s route=%s error=%s",
                        device["id"][:8], request.method, safe_route(path), type(error).__name__)
            raise HTTPException(503, "HAPI device connection unavailable") from None

    def cli_packet(self, value, device, token, connected):
        if not isinstance(value, str):
            raise ValueError("Binary Socket.IO packets are not supported")
        if value in {"2", "3", "1"}:
            return value, connected
        if value.startswith("40/cli,") and not connected:
            auth = json.loads(value[7:])
            if not hmac.compare_digest(str(auth.get("token", "")), token):
                raise ValueError("Socket credential mismatch")
            kind = auth.get("clientType")
            if kind == "machine-scoped":
                if auth.get("machineId") != device["machine_id"]:
                    raise ValueError("Machine mismatch")
            elif kind == "session-scoped":
                # Hub validates session identity and namespace before registering handlers.
                if not re.fullmatch(ID, str(auth.get("sessionId", ""))):
                    raise ValueError("Invalid session")
                if device["access"] == "status":
                    raise ValueError("Status-only device cannot publish session history")
            else:
                raise ValueError("Unsupported CLI client")
            auth["token"] = self.secret + ":" + device["namespace"]
            return "40/cli," + json.dumps(auth, separators=(",", ":")), True
        if connected and re.match(r"^4[234]/cli,", value):
            return value, connected
        raise ValueError("Only authenticated /cli Socket.IO packets are allowed")

    async def socket(self, websocket):
        try:
            token = websocket.headers.get("x-fanxin-device", "")
            device = self.credential(token)
            self.ready()
            if websocket.headers.get("origin") or dict(websocket.query_params).get("transport") != "websocket" or websocket.query_params.get("EIO") != "4":
                raise HTTPException(403, "Native CLI WebSocket required")
        except HTTPException as error:
            log.warning("hapi socket rejected before accept: %s", error.detail)
            await websocket.close(code=4401)
            return
        await websocket.accept()
        started = time.monotonic()
        device_tag = device["id"][:8]
        ended = "closed without a recorded reason"
        log.info("hapi socket accepted device=%s", device_tag)
        async def incoming(upstream):
            connected = False
            while True:
                value = await websocket.receive_text()
                current = self.credential(token)
                packet, connected = self.cli_packet(value, current, token, connected)
                await upstream.send(packet)
        async def outgoing(upstream):
            async for message in upstream:
                await websocket.send_text(message if isinstance(message, str) else message.decode())
        async def revoked():
            # Also the device's heartbeat: an idle runner keeps only this socket open (no /cli/* HTTP calls), and
            # "online" (last_seen within two minutes) must not lapse while it is connected.
            beat = 0
            while True:
                await asyncio.sleep(1)
                current = self.credential(token)
                beat += 1
                if beat >= 30:
                    beat = 0
                    with self.db() as c:
                        c.execute("UPDATE devices SET last_seen=? WHERE id=?", (int(time.time()), current["id"]))
        tasks = []
        try:
            async with connect(self.url.replace("http://", "ws://") + "/socket.io/?EIO=4&transport=websocket",
                               max_size=MAX_BODY, proxy=None) as upstream:
                log.info("hapi socket upstream connected device=%s", device_tag)
                tasks = [asyncio.create_task(incoming(upstream)), asyncio.create_task(outgoing(upstream)), asyncio.create_task(revoked())]
                names = dict(zip(tasks, ("client to hub", "hub to client", "credential check")))
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    ended = names[task] + " relay ended"
                    task.result()
        except WebSocketDisconnect as error:
            ended = f"client disconnected code={error.code}"
        except HTTPException as error:
            ended = f"credential rejected: {error.detail}"
        except ConnectionClosed as error:
            ended = f"hub connection closed code={error.rcvd.code if error.rcvd else None}"
        except ValueError as error:
            ended = f"packet rejected: {error}"
        except Exception as error:
            # Only the class name is logged: no packets or credentials.
            ended = f"{type(error).__name__} while connecting to or relaying with the hub"
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            log.info("hapi socket closed device=%s after=%.1fs reason=%s", device_tag, time.monotonic() - started, ended)
            with contextlib.suppress(Exception):
                await websocket.close(code=4401)


def install(app, database, get_user, owner_check, pwa):
    bridge = Bridge(database, get_user)
    bridge.owner_check = owner_check
    router = APIRouter()
    from hapi_setup import install as install_setup
    install_setup(router, bridge)

    @router.get("/agents")
    async def page(request: Request):
        # The old Agent page is gone: machines (and the pairing link older clients print) live on /machines,
        # sessions are Bot threads.
        q = request.query_params
        device, session = q.get("device", ""), q.get("session", "")
        if q.get("view") == "workspace":
            if re.fullmatch(r"[0-9a-f-]{36}", device) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session):
                return RedirectResponse(f"/bots?thread=h_{device}_{session}", status_code=303)
            return RedirectResponse("/bots", status_code=303)
        target = {k: q[k] for k in ("pair", "device") if q.get(k)}
        return RedirectResponse("/machines" + ("?" + urlencode(target) if target else ""), status_code=303)

    @router.get("/api/hapi/status")
    async def status(request: Request):
        bridge.admin(request)
        connected = False
        actual_build = None
        if bridge.url:
            try:
                async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                    r = await client.get(bridge.url + "/health")
                    actual_build = r.json().get("fanxinBuild") if r.status_code == 200 else None
                    connected = r.status_code == 200 and r.json().get("protocolVersion") == 1 and actual_build in HUB_BUILDS
            except (httpx.HTTPError, ValueError):
                pass
        return {"configured": bool(bridge.url and bridge.secret), "connected": connected, "release": RELEASE, "commit": COMMIT, "hub_build": actual_build,
                "history": "HAPI Hub persists native history; online reading passes through 繁星", "terminal": False}

    @router.get("/api/hapi/source")
    async def source_offer(request: Request):
        bridge.admin(request)
        source = Path(os.getenv("FANXIN_HAPI_SOURCE_ARCHIVE", "/opt/fanxin-hapi/0.35.0/source-offer.tar.gz"))
        if not source.is_file():
            raise HTTPException(404, "The HAPI source package has not been installed")
        return FileResponse(source, media_type="application/gzip", filename="fanxin-hapi-source-0.35.0-fanxin.2.tar.gz", headers={"Cache-Control": "private, no-store"})

    @router.get("/api/hapi/devices")
    async def devices(request: Request):
        user = bridge.admin(request)
        with bridge.db() as c:
            rows = c.execute("""SELECT id,name,roots,machine_id,access,contexts,revoked,created_at,last_seen,manager_seen,manager_protocol,agent_workspaces,client_release,client_scripts,manager_background,local FROM devices
                WHERE owner=? AND revoked=0 AND (last_seen IS NOT NULL OR id NOT IN (SELECT device FROM host_pairings WHERE device IS NOT NULL))
                ORDER BY created_at""", (user["id"],)).fetchall()
        latest = client_package()[1]
        latest_release = latest["sha256"] if latest["available"] else None
        return {"devices": [{**dict(r), "client_update": client_update_state(r, latest_release), "client_latest": latest_release,
                              "roots": [w["path"] for w in bridge.workspaces(r) if w["state"] == "active"],
                              "workspaces": bridge.workspaces(r), "contexts": json.loads(r["contexts"]),
                              "agent_workspaces": json.loads(r["agent_workspaces"]) if r["agent_workspaces"] is not None else None} for r in rows]}

    @router.get("/api/hapi/devices/{device_id}/workspaces")
    async def workspaces(device_id: str, request: Request):
        user = bridge.admin(request)
        device = bridge.device(device_id, user["id"])
        return {"workspaces": bridge.workspaces(device)}

    @router.post("/api/hapi/devices/{device_id}/workspaces")
    async def add_workspace(device_id: str, request: Request):
        user = bridge.admin(request, True)
        device = bridge.device(device_id, user["id"])
        if device["access"] == "status":
            raise HTTPException(403, "仅主机状态权限不能添加 workspace")
        if not device["machine_id"] or not device["last_seen"]:
            raise HTTPException(409, "请先完成主机接入，再添加 workspace")
        body = await bridge.body(request)
        if not {"name", "path"} <= set(body) <= {"name", "path", "agent"} or not isinstance(body["name"], str) or not 1 <= len(body["name"].strip()) <= 64:
            raise HTTPException(422, "Workspace 需要名称和此主机上的目录")
        agent = body.get("agent")
        if "agent" in body and (not isinstance(agent, str) or agent not in AGENTS):
            raise HTTPException(422, "请选择已添加的 Agent")
        path = validate_roots([body["path"]])[0]
        key = normalized_path(path)
        request_id = request.headers.get("x-request-id", "")
        replay = bridge.reserve(request_id, user, device, "workspaces", body)
        if replay is not None:
            return replay
        with bridge.db() as c:
            c.execute("BEGIN IMMEDIATE")
            current = c.execute("SELECT agent_workspaces FROM devices WHERE id=? AND owner=? AND revoked=0", (device_id, user["id"])).fetchone()
            if not current:
                return bridge.finish(request_id, {"detail": "主机已移除"}, 404, "rejected", connection=c)
            links = json.loads(current["agent_workspaces"] or "{}")
            if agent and agent not in links:
                return bridge.finish(request_id, {"detail": "请先添加此 Agent"}, 409, "rejected", connection=c)
            existing = c.execute("SELECT * FROM workspaces WHERE device=? AND path_key=?", (device_id, key)).fetchone()
            count = c.execute("SELECT count(*) FROM workspaces WHERE device=? AND state!='archived'", (device_id,)).fetchone()[0]
            if existing and existing["state"] != "archived":
                if agent:
                    links[agent] = sorted(set(links[agent]) | {existing["id"]})
                    c.execute("UPDATE devices SET agent_workspaces=? WHERE id=?", (json.dumps(links), device_id))
                    return bridge.finish(request_id, {"id": existing["id"], "state": existing["state"]}, connection=c)
                return bridge.finish(request_id, {"detail": "此目录已登记为 workspace"}, 409, "rejected", connection=c)
            if count >= 16:
                return bridge.finish(request_id, {"detail": "每台主机最多添加 16 个 workspace"}, 422, "rejected", connection=c)
            wid = register_workspace(c, device_id, body["name"].strip(), path, key, existing)
            # A folder added for one Agent stays that Agent's (the old Agent page); one added to the machine (the
            # machines page) is open to every Harness on it, as the Bot wizard offers it for any of them.
            for name in ([agent] if agent else AGENTS):
                links[name] = sorted(set(links.get(name, [])) | {wid})
            c.execute("UPDATE devices SET agent_workspaces=? WHERE id=?", (json.dumps(links), device_id))
            return bridge.finish(request_id, {"id": wid, "state": "pending"}, state="workspace_pending", connection=c)

    @router.delete("/api/hapi/devices/{device_id}/workspaces/{workspace_id}")
    async def remove_workspace(device_id: str, workspace_id: str, request: Request):
        user = bridge.admin(request, True)
        async with bridge.lock(device_id):
            device = bridge.device(device_id, user["id"])
            with bridge.db() as c:
                row = c.execute("SELECT * FROM workspaces WHERE id=? AND device=?", (workspace_id, device_id)).fetchone()
            if not row:
                raise HTTPException(404, "Workspace not found")
            if row["kind"] == "fanxin":
                raise HTTPException(403, "繁星工作区是固定的，不能删除")
            sessions = await bridge.deletion_sessions(device, row)
            with bridge.db() as c:
                c.execute("BEGIN IMMEDIATE")
                c.execute("INSERT OR IGNORE INTO deleted_paths VALUES(?,?)", (device_id, row["path_key"]))
                c.execute("INSERT INTO history_cutoffs VALUES(?,?,?) ON CONFLICT(device,path_key) DO UPDATE SET before_at=excluded.before_at", (device_id, row["path_key"], int(time.time() * 1000)))
                c.executemany("INSERT OR IGNORE INTO deleted_sessions VALUES(?,?)", [(device_id, s["id"]) for s in sessions])
                # Nested workspaces cannot survive as dangling children of a deleted directory.
                ids = [w["id"] for w in bridge.workspaces(device) if under(w["path_key"], row["path_key"])]
                for wid in ids:
                    c.execute("INSERT OR IGNORE INTO deleted_sessions SELECT device,session FROM session_index WHERE device=? AND workspace=?", (device_id, wid))
                    c.execute("DELETE FROM session_index WHERE device=? AND workspace=?", (device_id, wid))
                    c.execute("DELETE FROM workspaces WHERE device=? AND id=?", (device_id, wid))
                current_agents = c.execute("SELECT agent_workspaces FROM devices WHERE id=?", (device_id,)).fetchone()[0]
                if current_agents is not None:
                    assigned = {agent: [wid for wid in links if wid not in ids]
                                for agent, links in json.loads(current_agents).items()}
                    c.execute("UPDATE devices SET agent_workspaces=? WHERE id=?", (json.dumps(assigned), device_id))
                # Keep the request ledger as a denial tombstone so an old write cannot be replayed.
                for sid in [r[0] for r in c.execute("SELECT session FROM deleted_sessions WHERE device=?", (device_id,))]:
                    c.execute("UPDATE operations SET state='deleted',response='{}',status=410 WHERE device=? AND (path=? OR instr(path,?)=1)", (device_id, 'sessions/' + sid, 'sessions/' + sid + '/'))
                c.execute("UPDATE operations SET state='deleted',response='{}',status=410 WHERE device=? AND path='workspaces' AND json_extract(response,'$.id')=?", (device_id, workspace_id))
                c.execute("UPDATE devices SET workspace_revision='' WHERE id=?", (device_id,))
                bridge.sync_roots(c, device_id)
        return {"deleted": True, "detail": "已删除繁星工作区和关联记录。主机文件不变。"}

    @router.post("/api/hapi/devices")
    async def enroll(request: Request):
        user = bridge.admin(request, True)
        body = await bridge.body(request)
        if set(body) - {"name", "access"} or not isinstance(body.get("name"), str) or not 1 <= len(body["name"].strip()) <= 64:
            raise HTTPException(422, "只需主机名称与接入权限，workspace 在接入后单独添加")
        access = body.get("access", "execute")
        if access not in {"status", "history", "execute"}:
            raise HTTPException(422, "Select status, history or execute access")
        roots = []
        request_id = request.headers.get("x-request-id", "")
        replay = bridge.reserve(request_id, user, {"id": "enrollment"}, "devices", body)
        if replay is not None:
            return replay
        token = secrets.token_urlsafe(32)
        device_id = str(uuid.uuid4())
        with bridge.db() as c:
            c.execute("INSERT INTO devices(id,owner,name,credential_hash,namespace,roots,created_at,access,workspace_protocol) VALUES(?,?,?,?,?,?,?,?,2)",
                      (device_id, user["id"], body["name"].strip(), digest(token), "fanxin-" + device_id, json.dumps(roots), int(time.time()), access))
        enrollment = bridge.database.parent / "hapi-enrollments"
        enrollment.mkdir(mode=0o700, exist_ok=True)
        target = enrollment / (device_id + ".json")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"device_id": device_id, "credential": token, "roots": roots, "access": access, "config_mode": "existing"}, f)
        return bridge.finish(request_id, {"id": device_id, "detail": "主机已登记，请先接入 Runner，之后单独添加 workspace"}, state="enrolled")

    @router.patch("/api/hapi/devices/{device_id}")
    async def rename(device_id: str, request: Request):
        user = bridge.admin(request, True)
        body = await bridge.body(request)
        name = body.get("name")
        if set(body) - {"name"} or not isinstance(name, str) or not 1 <= len(name.strip()) <= 64:
            raise HTTPException(422, "名称需要 1 到 64 个字符")
        device = bridge.device(device_id, user["id"])
        if device["local"]:
            return {"id": device_id, "name": bridge.set_server_name(name.strip())}
        with bridge.db() as c:
            c.execute("UPDATE devices SET name=? WHERE id=?", (name.strip(), device_id))
        return {"id": device_id, "name": name.strip()}

    @router.put("/api/admin/server-name")
    async def put_server_name(request: Request):
        bridge.admin(request, True)
        body = await bridge.body(request)
        name = body.get("name")
        if set(body) - {"name"} or not isinstance(name, str) or not 1 <= len(name.strip()) <= 64:
            raise HTTPException(422, "名称需要 1 到 64 个字符")
        return {"name": bridge.set_server_name(name.strip())}

    @router.delete("/api/hapi/devices/{device_id}")
    async def revoke(device_id: str, request: Request):
        user = bridge.admin(request, True)
        device = bridge.device(device_id, user["id"])
        if device["local"]:
            raise HTTPException(409, "这是本服务器自己，请在“本服务器”卡片上停用")
        await bridge.remove_device(device)
        return {"deleted": True, "revoked": True, "detail": "主机及繁星关联记录已删除，旧凭据失效。未删除主机文件；原生任务结束状态需单独核对。"}

    @router.api_route("/api/hapi/devices/{device_id}/rest/{path:path}", methods=["GET", "POST"])
    async def rest(device_id: str, path: str, request: Request):
        # Reads, aborts and approval decisions must not queue behind a slow Hub write.
        if request.method == "GET" or bridge.is_control_path(path):
            return await bridge.rest(device_id, path, request)
        async with bridge.lock(device_id):
            return await bridge.rest(device_id, path, request)

    @router.get("/api/hapi/devices/{device_id}/events")
    async def events(device_id: str, request: Request):
        user = bridge.admin(request)
        device = bridge.device(device_id, user["id"])
        sid = request.query_params.get("sessionId")
        if sid and device["access"] == "status":
            raise HTTPException(403, "Status-only device cannot subscribe to history")
        if set(request.query_params) - {"sessionId", "lastEventId"}:
            raise HTTPException(422, "Unsupported event filter")
        if sid:
            if not re.fullmatch(ID, sid):
                raise HTTPException(422, "Invalid session ID")
            await bridge.session(device, sid)
        params = {"sessionId": sid} if sid else {"machineId": device["machine_id"] or "unbound"}
        cursor = request.headers.get("last-event-id") or request.query_params.get("lastEventId")
        if cursor:
            params["lastEventId"] = cursor
        bridge.ready()
        client = httpx.AsyncClient(timeout=httpx.Timeout(95, connect=10), trust_env=False)
        try:
            jwt = await bridge.jwt(device, client)
            upstream = await client.send(client.build_request("GET", bridge.url + "/api/events", params=params,
                headers={"Authorization": "Bearer " + jwt}), stream=True)
            if upstream.status_code != 200:
                raise HTTPException(upstream.status_code, "HAPI event subscription unavailable")
        except Exception:
            await client.aclose()
            raise

        async def stream():
            iterator = upstream.aiter_lines()
            pending = None
            try:
                while True:
                    if pending is None:
                        pending = asyncio.create_task(anext(iterator))
                    done, _ = await asyncio.wait({pending}, timeout=1)
                    current = bridge.get_user(request)
                    bridge.device(device_id, user["id"])
                    if not current or current["role"] != "admin" or current["id"] != user["id"] or await request.is_disconnected():
                        break
                    if not done:
                        continue
                    line = pending.result()
                    pending = None
                    # Preserve opaque Hub ids; never mix these with Fanxin job_events.
                    if line.startswith("data:"):
                        line = "data: " + json.dumps(bridge.clean(json.loads(line[5:])), ensure_ascii=False)
                    yield line + "\n"
            except (StopAsyncIteration, httpx.HTTPError, HTTPException, ValueError):
                return
            finally:
                if pending:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                await upstream.aclose()
                await client.aclose()
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @router.get("/cli/fanxin/workspaces")
    async def workspace_configuration(request: Request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        device = bridge.credential(token)
        return JSONResponse(bridge.workspace_manifest(device), headers={"Cache-Control": "private, no-store"})

    @router.post("/cli/fanxin/workspaces")
    async def validate_workspaces(request: Request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        device = bridge.credential(token)
        body = await bridge.body(request)
        manifest = bridge.workspace_manifest(device)
        if set(body) != {"revision", "results"} or body["revision"] != manifest["revision"]:
            raise HTTPException(409, "Workspace configuration changed; reload before validating")
        results = body["results"]
        if not isinstance(results, list) or len(results) != len(manifest["workspaces"]):
            raise HTTPException(422, "Every configured workspace needs a validation result")
        by_id = {w["id"]: w for w in manifest["workspaces"]}
        seen = set()
        for result in results:
            if (not isinstance(result, dict) or set(result) != {"id", "valid"} or not isinstance(result["id"], str)
                    or result["id"] not in by_id or result["id"] in seen or type(result["valid"]) is not bool):
                raise HTTPException(422, "Invalid workspace validation result")
            seen.add(result["id"])
        with bridge.db() as c:
            for result in results:
                c.execute("UPDATE workspaces SET state=?,error=? WHERE device=? AND id=? AND state!='archived'",
                          ("validated" if result["valid"] else "error", "" if result["valid"] else "目标目录不存在、不可访问或不符合路径约束",
                           device["id"], result["id"]))
            c.execute("UPDATE devices SET workspace_protocol=2,workspace_revision=? WHERE id=?", (manifest["revision"], device["id"]))
            bridge.sync_roots(c, device["id"])
        return {"validated": True, "detail": "等待带有匹配目录白名单的 Runner 注册后生效"}

    @router.api_route("/cli/{path:path}", methods=["GET", "POST"])
    async def cli(path: str, request: Request):
        try:
            return await bridge.cli(path, request)
        except HTTPException as error:
            if error.status_code != 401:
                log.warning("hapi cli request rejected method=%s route=%s status=%s reason=%s",
                            request.method, safe_route(path), error.status_code, str(error.detail)[:160])
            raise

    @router.websocket("/socket.io/")
    async def socket(websocket: WebSocket):
        await bridge.socket(websocket)

    @router.websocket("/api/hapi/{path:path}")
    async def unsupported_socket(websocket: WebSocket, path: str):
        user = get_user(websocket)
        await websocket.close(code=4403 if user else 4401)

    app.include_router(router)
    return bridge
