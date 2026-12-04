"""The server's own Agents (docs/bot-design.md section 15).

The machine running Fanxin can run Claude Code, Codex and the other Harnesses itself, without a pairing code:
enabling it creates a device for this machine (devices.local = 1), writes its enrollment next to Fanxin's data,
and runs the cross-platform client (deploy/hapi/fanxin-client.cjs) through the HAPI runtime.

Two ways to run it (the person chooses; see section 15.2):
- same-user:  Fanxin starts and watches the client itself; the Agents use this computer's own logins. For a
              personal computer used as the server.
- dedicated:  a separate, unprivileged system user runs it as a systemd service (Linux). Fanxin only prepares
              the enrollment and the service file; an administrator installs them. For a shared VPS, where the
              Agents must not read Fanxin's database and keys.

Runtime settings (environment):
  FANXIN_LOCAL_HAPI         the HAPI program (its Bun runtime runs the client and, from source, HAPI itself)
  FANXIN_LOCAL_HAPI_SOURCE  optional HAPI source tree, when there is no compiled client (a server has the Hub's)
  FANXIN_LOCAL_URL          how the client reaches this Gateway: its loopback address (default http://127.0.0.1:8080; run
                            uvicorn with --timeout-keep-alive 75, as HAPI reuses idle connections longer than uvicorn's
                            default 5 seconds) or Fanxin's HTTPS address (the VPS's Caddy front)
"""
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from fastapi import HTTPException, Request
from pydantic import BaseModel

from hapi_bridge import digest

log = logging.getLogger("uvicorn.error")
REPO = Path(__file__).resolve().parent.parent
CLIENT = REPO / "deploy" / "hapi" / "fanxin-client.cjs"
MODES = ("same-user", "dedicated")
SECRET_ENV = re.compile(r"(TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY|CREDENTIAL|SESSION)", re.I)
# The client reaches this Gateway directly on loopback, or through its HTTPS front (Caddy on a VPS).
LOCAL_URL = re.compile(r"https?://(127\.0\.0\.1|localhost|\[::1\]):[0-9]{2,5}|https://[A-Za-z0-9.-]+(:[0-9]{2,5})?")
DEDICATED_USER = "fanxin-agent"
DEDICATED_HOME = "/var/lib/fanxin-agent"


class LocalMachineEnable(BaseModel):
    mode: str


class LocalMachine:
    def __init__(self, bridge, data_dir):
        self.bridge = bridge
        self.dir = Path(data_dir) / "local-agent"
        self.settings_file = self.dir / "settings.json"
        self.enrollment = self.dir / "enrollment.json"
        self.log_file = self.dir / "client.log"
        self.process = None
        self.started_at = None
        self.last_exit = None
        self.restarts = 0
        self.stop_event = threading.Event()
        self.thread = None
        self.guard = threading.Lock()

    # ------------------------------------------------------------ settings and runtime
    def private_dir(self, device_id=None):
        """HAPI state (machine identity, applied folders, logs) belongs to one device: a fresh one per enabling."""
        if device_id is None:
            settings = self.settings()
            device_id = settings["device_id"] if settings else None
        return self.dir / ("private-" + device_id if device_id else "private")

    def settings(self):
        try:
            data = json.loads(self.settings_file.read_text(encoding="utf-8"))
            return data if data.get("mode") in MODES and data.get("device_id") else None
        except (OSError, ValueError):
            return None

    def runtime(self):
        hapi = os.getenv("FANXIN_LOCAL_HAPI", "").strip()
        source = os.getenv("FANXIN_LOCAL_HAPI_SOURCE", "").strip()
        url = os.getenv("FANXIN_LOCAL_URL", "http://127.0.0.1:8080").strip().rstrip("/")
        problem = None
        if not hapi:
            problem = "没有配置 HAPI 程序（FANXIN_LOCAL_HAPI）"
        elif not Path(hapi).is_file():
            problem = "找不到 HAPI 程序：" + hapi
        elif source and not (Path(source) / "cli" / "src" / "index.ts").is_file():
            problem = "HAPI 源码目录不完整：" + source
        elif not LOCAL_URL.fullmatch(url):
            problem = "FANXIN_LOCAL_URL 必须是本机回环地址（例如 http://127.0.0.1:8080）或繁星的 HTTPS 地址"
        elif not CLIENT.is_file():
            problem = "找不到繁星客户端：" + str(CLIENT)
        return {"hapi": hapi, "source": source or None, "url": url, "ready": problem is None, "problem": problem}

    def device_row(self, device_id):
        with self.bridge.db() as c:
            return c.execute("SELECT * FROM devices WHERE id=? AND revoked=0", (device_id,)).fetchone()

    def command(self, runtime, enrollment, private):
        command = [runtime["hapi"], "--no-env-file", str(CLIENT), "--enrollment", str(enrollment), "--url", runtime["url"],
                   "--private", str(private)]
        if runtime["source"]:
            command += ["--hapi-source", runtime["source"]]
        return command

    @staticmethod
    def child_environment():
        # The client never inherits Fanxin's own secrets (Hub token, provider keys, session secret).
        env = {k: v for k, v in os.environ.items() if not k.startswith("FANXIN_") and not SECRET_ENV.search(k)}
        env["BUN_BE_BUN"] = "1"
        return env

    # ------------------------------------------------------------ the client process (same-user)
    def start(self):
        with self.guard:
            if self.thread and self.thread.is_alive():
                return
            self.stop_event.clear()
            self.thread = threading.Thread(target=self._supervise, name="fanxin-local-client", daemon=True)
            self.thread.start()

    def stop(self, timeout=20, end_sessions=False):
        """Stop the client. end_sessions: also end the Agent sessions its Runner started (turning this off)."""
        self.stop_event.set()
        process = self.process
        if process and process.poll() is None:
            try:
                self.private_dir().mkdir(parents=True, exist_ok=True)
                (self.private_dir() / "stop-request").write_text("disable" if end_sessions else "stop", encoding="utf-8")
            except OSError:
                pass
            # The client stops its Runner when it sees the request (every 5 seconds); then it is ended for sure.
            deadline = time.time() + timeout
            while time.time() < deadline and process.poll() is None:
                time.sleep(0.5)
            if process.poll() is None:
                self._kill(process)
        if self.thread:
            self.thread.join(timeout=5)
        self.thread = None

    @staticmethod
    def _kill(process):
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(5)
            except Exception:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except Exception:
                    pass

    def _retire_previous(self):
        """A client left running by a Gateway that was killed (no shutdown hook) still holds the lock: ask it to
        stop as usual, and end it only if it does not. The status file it refreshes every few seconds tells it
        apart from an unrelated process that happens to reuse the PID."""
        lock, status = self.private_dir() / "manager.lock", self.private_dir() / "manager-status.json"
        try:
            pid = int(lock.read_text(encoding="utf-8").strip())
            fresh = time.time() - status.stat().st_mtime < 60
        except (OSError, ValueError):
            return
        if not fresh or not self._alive(pid):
            return
        log.warning("stopping the local Fanxin client left by the previous Gateway (pid %s)", pid)
        (self.private_dir() / "stop-request").write_text("stop", encoding="utf-8")
        deadline = time.time() + 20
        while time.time() < deadline and self._alive(pid):
            if self.stop_event.wait(0.5):
                return
        if self._alive(pid):
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
            else:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except Exception:
                    pass

    @staticmethod
    def _alive(pid):
        if os.name == "nt":
            # Bytes, not text: tasklist prints in the console's code page (GBK on Chinese Windows), which does not
            # decode under Python's UTF-8 mode; the PID digits are the same in any of them.
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True).stdout or b""
            return str(pid).encode() in out
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def _supervise(self):
        delay = 5
        self._retire_previous()
        while not self.stop_event.is_set():
            runtime = self.runtime()
            settings = self.settings()
            if not settings or settings["mode"] != "same-user" or not runtime["ready"]:
                return
            try:
                (self.private_dir() / "stop-request").unlink(missing_ok=True)
                self.dir.mkdir(parents=True, exist_ok=True)
                with open(self.log_file, "ab") as out:
                    self.process = subprocess.Popen(
                        self.command(runtime, self.enrollment, self.private_dir()), cwd=str(CLIENT.parent),
                        env=self.child_environment(), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                        start_new_session=os.name != "nt")
                self.started_at = time.time()
            except OSError as error:
                log.warning("local Fanxin client did not start: %s", error)
                self.last_exit = {"code": None, "at": int(time.time()), "error": str(error)[:200]}
            else:
                while not self.stop_event.is_set() and self.process.poll() is None:
                    time.sleep(1)
                if self.stop_event.is_set():
                    return
                code = self.process.returncode
                self.last_exit = {"code": code, "at": int(time.time())}
                log.warning("local Fanxin client exited with %s; restarting", code)
                if time.time() - (self.started_at or 0) > 120:
                    delay = 5
            self.restarts += 1
            if self.stop_event.wait(delay):
                return
            delay = min(delay * 2, 300)

    def resume(self):
        """At Gateway start: run the client again if this server's Agents were enabled before."""
        settings = self.settings()
        if settings and settings["mode"] == "same-user" and self.device_row(settings["device_id"]):
            self.start()

    # ------------------------------------------------------------ enable / disable
    def enable(self, user, mode):
        if mode not in MODES:
            raise HTTPException(422, "运行方式只能是 same-user 或 dedicated")
        if mode == "dedicated" and not sys.platform.startswith("linux"):
            raise HTTPException(422, "单独用户方式目前只支持 Linux 服务器")
        settings = self.settings()
        if settings and self.device_row(settings["device_id"]):
            raise HTTPException(409, "本服务器的 Agent 已经启用")
        runtime = self.runtime()
        if mode == "same-user" and not runtime["ready"]:
            raise HTTPException(409, runtime["problem"])
        device_id = str(uuid.uuid4())
        credential = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.bridge.db() as c:
            if c.execute("SELECT 1 FROM devices WHERE local=1 AND revoked=0").fetchone():
                raise HTTPException(409, "本服务器的 Agent 已经启用")
            c.execute("INSERT INTO devices(id,owner,name,credential_hash,namespace,roots,created_at,access,workspace_protocol,"
                      "agent_workspaces,local) VALUES(?,?,?,?,?,'[]',?,'execute',2,'{}',1)",
                      (device_id, user["id"], self.bridge.server_name(), digest(credential), "fanxin-" + device_id, now))
        self.dir.mkdir(parents=True, exist_ok=True)
        self._write_private(self.enrollment, json.dumps({"device_id": device_id, "credential": credential, "access": "execute",
                                                         "roots": [], "config_mode": "existing"}))
        self._write_private(self.settings_file, json.dumps({"mode": mode, "device_id": device_id, "enabled_at": now}))
        if mode == "same-user":
            self.start()
        return self.status()

    @staticmethod
    def _write_private(path, text):
        path.write_text(text, encoding="utf-8")
        if os.name != "nt":
            os.chmod(path, 0o600)

    async def disable(self, user):
        settings = self.settings()
        await __import__("asyncio").to_thread(self.stop, 20, True)
        if settings:
            device = self.device_row(settings["device_id"])
            if device:
                await self.bridge.remove_device(device)
        if settings:
            shutil.rmtree(self.private_dir(settings["device_id"]), ignore_errors=True)
        for path in (self.enrollment, self.settings_file):
            path.unlink(missing_ok=True)
        return self.status()

    async def restart(self):
        settings = self.settings()
        if not settings or settings["mode"] != "same-user":
            raise HTTPException(409, "只有和繁星同一用户运行时，才能从这里重启")
        await __import__("asyncio").to_thread(self.stop)
        self.start()
        return self.status()

    # ------------------------------------------------------------ status
    def dedicated_setup(self, runtime, device_id):
        """Commands an administrator runs once on the server (Linux, systemd)."""
        enrollment = f"{DEDICATED_HOME}/enrollment.json"
        command = " ".join(shlex.quote(part) for part in self.command(runtime, enrollment, f"{DEDICATED_HOME}/private-{device_id}"))
        data_dir = str(self.dir.parent)
        unit = "\n".join([
            "[Unit]", "Description=Fanxin Agents on this server", "After=network.target", "",
            "[Service]", f"User={DEDICATED_USER}", f"Group={DEDICATED_USER}", f"WorkingDirectory={DEDICATED_HOME}",
            "Environment=BUN_BE_BUN=1", f"ExecStart={command}", "Restart=on-failure", "RestartSec=10",
            "NoNewPrivileges=true", "PrivateTmp=true", "ProtectSystem=full",
            f"InaccessiblePaths=-{data_dir} -/var/lib/fanxin-hapi -/etc/fanxin-hapi",
            "", "[Install]", "WantedBy=multi-user.target"])
        return {
            "user": DEDICATED_USER,
            "commands": [
                f"sudo useradd --system --create-home --home-dir {DEDICATED_HOME} --shell /usr/sbin/nologin {DEDICATED_USER}",
                f"sudo install -o {DEDICATED_USER} -g {DEDICATED_USER} -m 600 {shlex.quote(str(self.enrollment))} {enrollment}",
                "sudo tee /etc/systemd/system/fanxin-agent.service > /dev/null <<'EOF'\n" + unit + "\nEOF",
                "sudo systemctl daemon-reload && sudo systemctl enable --now fanxin-agent",
            ],
            "login": [f"sudo -u {DEDICATED_USER} -H claude", f"sudo -u {DEDICATED_USER} -H codex login"],
        }

    def status(self):
        runtime = self.runtime()
        settings = self.settings()
        device = self.device_row(settings["device_id"]) if settings else None
        if settings and not device:
            settings = None
        process = self.process
        running = bool(process and process.poll() is None)
        result = {
            "enabled": bool(settings), "mode": settings["mode"] if settings else None, "server_name": self.bridge.server_name(),
            "device_id": settings["device_id"] if settings else None,
            "platform": sys.platform, "default_mode": "dedicated" if sys.platform.startswith("linux") else "same-user",
            "dedicated_available": sys.platform.startswith("linux"),
            "runtime": {"ready": runtime["ready"], "problem": runtime["problem"], "source": bool(runtime["source"])},
            "connected": bool(device and device["last_seen"] and device["last_seen"] > time.time() - 120),
            "process": None,
        }
        if settings and settings["mode"] == "same-user":
            result["process"] = {"running": running, "started_at": int(self.started_at) if running and self.started_at else None,
                                 "restarts": self.restarts, "last_exit": self.last_exit, "log": self.log_tail()}
        if settings and settings["mode"] == "dedicated":
            result["setup"] = self.dedicated_setup(runtime, settings["device_id"])
        return result

    def log_tail(self, lines=12):
        try:
            with open(self.log_file, "rb") as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - 8192))
                text = handle.read().decode("utf-8", "replace")
        except OSError:
            return []
        return [line[:300] for line in text.splitlines()[-lines:]]


def install(app, bridge, data_dir):
    local = LocalMachine(bridge, data_dir)
    from fastapi import APIRouter
    router = APIRouter()

    @router.get("/api/admin/local-machine")
    async def local_status(request: Request):
        bridge.admin(request)
        return local.status()

    @router.post("/api/admin/local-machine")
    async def local_enable(req: LocalMachineEnable, request: Request):
        user = bridge.admin(request, True)
        return local.enable(user, req.mode)

    @router.post("/api/admin/local-machine/restart")
    async def local_restart(request: Request):
        bridge.admin(request, True)
        return await local.restart()

    @router.delete("/api/admin/local-machine")
    async def local_disable(request: Request):
        user = bridge.admin(request, True)
        return await local.disable(user)

    app.include_router(router)
    app.on_event("startup")(local.resume)
    app.on_event("shutdown")(local.stop)
    return local
