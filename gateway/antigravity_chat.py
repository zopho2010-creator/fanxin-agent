"""Chat through the server's Antigravity CLI subscription, driven over ACP (agy acp, JSON-RPC on stdio).

The shared ACP client (acp.py) keeps one long-lived agy process and opens a fresh session per turn. The
agent runs as an unprivileged account with file and terminal access withheld.
"""
import asyncio
import json
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import aclosing, suppress
from datetime import datetime
from pathlib import Path

import httpx

import acp

MODEL_PREFIX = "antigravity:"
PROVIDER_ID = "antigravity"
LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
IDLE_SECONDS = int(os.getenv("FANXIN_AGY_IDLE_SECONDS", "600"))
_catalog_lock = threading.RLock()


def _base_dir():
    return Path(os.getenv("FANXIN_BASE", str(Path(__file__).resolve().parent.parent)))


def catalog_path():
    return Path(os.getenv("FANXIN_AGY_CATALOG", str(_base_dir() / "data/antigravity-models.json")))


def agy_home():
    return os.getenv("FANXIN_AGY_HOME", "/var/lib/agy")


def agy_workdir():
    return os.getenv("FANXIN_AGY_WORKDIR", agy_home() + "/chat")


def agent_command():
    """The argv that starts the ACP server. Overridable for tests and non-root development hosts."""
    override = os.getenv("FANXIN_AGY_COMMAND")
    if override:
        value = json.loads(override)
        if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
            raise RuntimeError("FANXIN_AGY_COMMAND 必须是 JSON 字符串数组")
        return value
    binary = os.getenv("FANXIN_AGY_BIN", agy_home() + "/.local/bin/agy")
    agent = [binary, "acp", "--disable-telemetry", "--sandbox"]
    user = os.getenv("FANXIN_AGY_USER", "agy")
    if hasattr(os, "geteuid") and os.geteuid() == 0 and shutil.which("systemd-run"):
        # A transient scope caps the agent's memory so it can never starve the Gateway on a small VPS.
        return ["systemd-run", "--quiet", "--scope", f"--uid={user}", f"--gid={user}",
                "-p", "MemoryMax=" + os.getenv("FANXIN_AGY_MEMORY_MAX", "400M"),
                "-p", "MemorySwapMax=" + os.getenv("FANXIN_AGY_SWAP_MAX", "256M"),
                f"--setenv=HOME={agy_home()}", f"--working-directory={agy_workdir()}", *agent]
    return agent


# Model catalog
# =========================================================

def load_catalog(path=None):
    try:
        value = json.loads((path or catalog_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_catalog(value, path=None):
    path = path or catalog_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".antigravity-models-", dir=path.parent)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def group_models(available):
    """Fold agy's per-effort variants (gemini-x-low, gemini-x-high, ...) into one model with reasoning levels."""
    grouped = {}
    for item in available or []:
        variant = str(item.get("modelId") or "") if isinstance(item, dict) else ""
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", variant):
            continue
        name = str(item.get("name") or variant)
        base, level = variant, None
        head, _, tail = variant.rpartition("-")
        if head and tail in LEVELS:
            base, level = head, tail
            name = re.sub(r"\s*\([^)]*\)\s*$", "", name) or base
        model = grouped.setdefault(base, {"slug": base, "name": name, "variants": {}})
        model["variants"][level or ""] = variant
    for model in grouped.values():
        levels = [level for level in LEVELS if level in model["variants"]]
        model["levels"] = levels
        model["default_level"] = ("medium" if "medium" in levels else levels[0]) if levels else None
    return list(grouped.values())


def update_models(available):
    models = group_models(available)
    if not models:
        return False
    with _catalog_lock:
        value = load_catalog()
        if value.get("models") == models:
            return False
        value.update(models=models, refreshed_at=int(time.time()))
        save_catalog(value)
    return True


def is_agy_model(model_id):
    return str(model_id or "").startswith(MODEL_PREFIX)


def model_entry(model_id, value=None):
    slug = str(model_id or "")[len(MODEL_PREFIX):]
    model = next((m for m in (value or load_catalog()).get("models", []) if m.get("slug") == slug), None)
    if not model:
        raise RuntimeError("Antigravity 模型未配置或已不可用，请刷新模型目录")
    return model


def model_reasoning_levels(model_id):
    try:
        return list(model_entry(model_id).get("levels") or [])
    except RuntimeError:
        return []


def selected_variant(model_id, effort=None, value=None):
    model = model_entry(model_id, value)
    variants = model.get("variants") or {}
    if model.get("levels"):
        effort = effort or model.get("default_level")
        if effort not in model["levels"]:
            raise RuntimeError("该模型不支持所选推理强度")
        return variants[effort]
    if effort:
        raise RuntimeError("该模型不支持所选推理强度")
    return variants.get("") or next(iter(variants.values()))


def catalog():
    value = load_catalog()
    models = []
    for model in value.get("models", []):
        models.append({
            "id": MODEL_PREFIX + model["slug"], "model": model["slug"], "name": model.get("name") or model["slug"],
            "provider": PROVIDER_ID, "profile": None,
            "description": "使用 Antigravity 订阅额度，由服务器上的 agy 回答",
            "roles": ["chat"], "execution": "gateway-direct", "executions": ["gateway-direct"],
            "chat_api": "acp", "reasoning_levels": list(model.get("levels") or []),
            "reasoning_status": "discovered", "reasoning_source": "antigravity-acp",
            "default_reasoning_level": model.get("default_level"), "text_only": False,
        })
    ids = {model["id"] for model in models}
    configured = value.get("new_chat_model_id")
    return [{"id": PROVIDER_ID, "name": "Antigravity", "transport": "acp",
             "default_model_id": configured if configured in ids else (models[0]["id"] if models else None),
             "new_chat_model_id": configured if configured in ids else None}], models


def set_new_chat_model(model_id):
    with _catalog_lock:
        value = load_catalog()
        if model_id and model_id not in {MODEL_PREFIX + m["slug"] for m in value.get("models", [])}:
            raise ValueError("请选择 Antigravity 当前可用的模型")
        if model_id:
            value["new_chat_model_id"] = model_id
        else:
            value.pop("new_chat_model_id", None)
        save_catalog(value)


# ACP process
# =========================================================

POOL = acp.AcpPool("Antigravity", lambda: agent_command(), IDLE_SECONDS, int(os.getenv("FANXIN_AGY_CONCURRENCY", "2")))


async def shutdown():
    await POOL.shutdown()


# Chat streaming
# =========================================================

async def stream_antigravity(model_id, payload):
    try:
        async with asyncio.timeout(payload.get("timeout_seconds", 900)):
            async with aclosing(_stream_antigravity(model_id, payload)) as stream:
                async for event in stream:
                    yield event
    except TimeoutError:
        raise RuntimeError("Antigravity 响应超时，请重试") from None


async def _stream_antigravity(model_id, payload):
    variant = selected_variant(model_id, payload.get("reasoning_effort") or None)
    slug = str(model_id)[len(MODEL_PREFIX):]
    message = "正在排队等待 Antigravity" if POOL.slots.locked() else "正在连接 Antigravity"
    yield {"type": "status", "provider": PROVIDER_ID, "message": message}
    async with POOL.slots:
        POOL.active += 1
        session_id = client = None
        finished = False
        try:
            client = await POOL.get()
            session = await client.request("session/new", {"cwd": agy_workdir(), "mcpServers": []}, timeout=60)
            session_id = (session or {}).get("sessionId")
            if not isinstance(session_id, str):
                raise RuntimeError("Antigravity 未能创建会话")
            available = ((session or {}).get("models") or {}).get("availableModels")
            if available:
                with suppress(OSError):
                    await asyncio.to_thread(update_models, available)
            if variant != ((session or {}).get("models") or {}).get("currentModelId"):
                await client.request("session/set_model", {"sessionId": session_id, "modelId": variant}, timeout=30)
            blocks = acp.prompt_blocks(payload.get("messages"), payload.get("prompt", ""), payload.get("image_urls"))
            wrote, result = False, None
            async with aclosing(acp.prompt_turn(client, session_id, blocks, payload.get("timeout_seconds", 900))) as turn:
                async for kind, value in turn:
                    if kind == "text":
                        wrote = True
                        yield {"type": "delta", "content": value, "provider": PROVIDER_ID, "model_id": model_id, "model": slug}
                    else:
                        result = value
            stop = (result or {}).get("stopReason")
            if stop == "refusal":
                raise RuntimeError("Antigravity 拒绝回答这条消息")
            if stop == "cancelled":
                raise RuntimeError("Antigravity 回复被中止")
            if not wrote:
                raise RuntimeError("Antigravity 没有返回文字回复，请换个说法重试")
            usage = acp.acp_usage((result or {}).get("usage"))
            if usage:
                yield {"type": "usage", "usage": usage, "provider": PROVIDER_ID, "model_id": model_id, "model": slug}
            finished = True
        except acp.AcpError as error:
            text = str(error).lower()
            if "auth" in text or "log in" in text or "logged in" in text:
                raise RuntimeError("服务器上的 Antigravity 登录已失效，请联系管理员重新登录") from None
            if "quota" in text or "rate" in text or "exhausted" in text or "429" in text:
                raise RuntimeError("Antigravity 订阅额度不足或请求过于频繁") from None
            # Do not relay arbitrary agent errors that may echo the prompt.
            raise RuntimeError("Antigravity 请求未完成，请重试") from None
        finally:
            if client is not None and session_id:
                with suppress(Exception):
                    await asyncio.wait_for(client.request("session/close", {"sessionId": session_id}, timeout=10), 10)
            POOL.active -= 1
            POOL.last_used = time.monotonic()
    if finished:
        yield {"type": "done", "provider": PROVIDER_ID, "model_id": model_id, "model": slug}


# Subscription quota
# =========================================================
# agy has no quota command; the Antigravity IDE reads the same Cloud Code endpoints with the same login.
QUOTA_TTL = 60
QUOTA_GROUPS = (("gemini", "Gemini 模型", ("gemini",)), ("partner", "Claude 与 GPT-OSS", ("claude", "gpt")))
_quota_lock = asyncio.Lock()
_quota_cache = {"expires_at": 0.0, "payload": None}


def cloud_code_endpoint():
    # The same endpoint agy acp uses by default, so the quota read here is the one chat consumes.
    return os.getenv("FANXIN_AGY_CLOUD_CODE", "https://daily-cloudcode-pa.googleapis.com").rstrip("/")


def token_path():
    return Path(os.getenv("FANXIN_AGY_TOKEN", agy_home() + "/.gemini/antigravity-cli/antigravity-oauth-token"))


def read_login():
    """The access token agy keeps renewing, and when it expires. Never logged or returned to clients."""
    try:
        value = json.loads(token_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RuntimeError("服务器上的 Antigravity 尚未登录") from None
    token = value.get("token") if isinstance(value, dict) else None
    access = token.get("access_token") if isinstance(token, dict) else None
    if not isinstance(access, str) or not access:
        raise RuntimeError("服务器上的 Antigravity 尚未登录")
    expiry = str(token.get("expiry") or "")
    # Go writes nanoseconds; Python parses at most microseconds.
    expiry = re.sub(r"(\.\d{6})\d+", r"\1", expiry).replace("Z", "+00:00")
    try:
        expires_at = datetime.fromisoformat(expiry).timestamp()
    except ValueError:
        expires_at = 0.0
    return access, expires_at


def quota_buckets(entries):
    """Fold per-model quota into the pools Antigravity shares: the Gemini models and the partner models."""
    pools = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        model = str(entry.get("modelId") or "").lower()
        group = next((g for g in QUOTA_GROUPS if model.startswith(g[2])), None)
        try:
            remaining = float(entry.get("remainingFraction"))
        except (TypeError, ValueError):
            continue
        if not group or not 0 <= remaining <= 1:
            continue
        reset = None
        with suppress(ValueError, TypeError):
            reset = int(datetime.fromisoformat(str(entry.get("resetTime")).replace("Z", "+00:00")).timestamp())
        current = pools.get(group[0])
        if current is None or remaining < current["fraction"]:
            pools[group[0]] = {"fraction": remaining, "reset": reset, "label": group[1]}
    buckets = []
    for key, _label, _prefixes in QUOTA_GROUPS:
        pool = pools.get(key)
        if pool:
            left = round(pool["fraction"] * 100, 1)
            buckets.append({"id": "agy-" + key, "label": pool["label"], "window": None,
                            "usedPercent": round(100 - left, 1), "remainingPercent": left, "resetsAt": pool["reset"]})
    return buckets


async def _cloud_code(client, access, method, body):
    response = await client.post(cloud_code_endpoint() + "/v1internal:" + method, json=body,
                                 headers={"Authorization": "Bearer " + access, "User-Agent": "antigravity"})
    if response.status_code in (401, 403):
        raise PermissionError
    response.raise_for_status()
    value = response.json()
    if not isinstance(value, dict):
        raise ValueError
    return value


async def quota_status(refresh=False):
    async with _quota_lock:
        if not refresh and time.monotonic() < _quota_cache["expires_at"]:
            return dict(_quota_cache["payload"])
        payload = {"connection_status": "unavailable", "plan": None, "buckets": [], "detail": None,
                   "checked_at": int(time.time())}
        try:
            access, expires_at = await asyncio.to_thread(read_login)
            if expires_at < time.time() + 60:
                # agy renews and saves its own login whenever it starts a session.
                await refresh_catalog()
                access, expires_at = await asyncio.to_thread(read_login)
            async with httpx.AsyncClient(timeout=20) as client:
                assist = await _cloud_code(client, access, "loadCodeAssist", {"metadata": {
                    "ideType": "ANTIGRAVITY", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI"}})
                project = assist.get("cloudaicompanionProject")
                project = project.get("id") if isinstance(project, dict) else project
                quota = await _cloud_code(client, access, "retrieveUserQuota", {"project": project} if project else {})
            tier = assist.get("paidTier") or assist.get("currentTier") or {}
            buckets = quota_buckets(quota.get("buckets"))
            payload.update(connection_status="connected" if buckets else "unavailable",
                           plan=str(tier.get("name"))[:60] if isinstance(tier, dict) and tier.get("name") else None,
                           buckets=buckets, detail=None if buckets else "没有读到额度数据")
        except PermissionError:
            payload["detail"] = "Antigravity 登录已失效，请重新登录"
        except acp.AcpError:
            payload["detail"] = "Antigravity 暂时无法续期登录"
        except RuntimeError as error:
            payload["detail"] = str(error)
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            payload["detail"] = "暂时无法读取 Antigravity 额度"
        _quota_cache.update(expires_at=time.monotonic() + QUOTA_TTL, payload=payload)
        return dict(payload)


async def refresh_catalog():
    """Ask agy for the account's current models and store them."""
    POOL.active += 1
    try:
        client = await POOL.get()
        session = await client.request("session/new", {"cwd": agy_workdir(), "mcpServers": []}, timeout=60)
        session_id = (session or {}).get("sessionId")
        try:
            available = ((session or {}).get("models") or {}).get("availableModels")
            if not group_models(available):
                raise RuntimeError("Antigravity 未返回可用模型")
            await asyncio.to_thread(update_models, available)
        finally:
            if isinstance(session_id, str):
                with suppress(Exception):
                    await client.request("session/close", {"sessionId": session_id}, timeout=10)
    finally:
        POOL.active -= 1
        POOL.last_used = time.monotonic()
