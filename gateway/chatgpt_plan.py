"""ChatGPT plan OAuth credentials and direct Responses streaming (no browser)."""
import asyncio
import json
import os
import re
import tempfile
import threading
import time
from contextlib import aclosing
from pathlib import Path

import httpx
from streaming import responses_input

API_BASE = "https://api.openai.com/v1"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
LEGACY_MODEL_ID = "chatgpt-web:default"
MODEL_PREFIX = "chatgpt-plan:"
_credential_lock = threading.RLock()
_request_slots = asyncio.Semaphore(1)
_status_lock = threading.Lock()
_status_cache = {"expires_at": 0, "payload": None}
# Whether the subscription last proved usable: None until checked, False hides its models from the catalog.
AVAILABILITY_TTL = 600
_availability_lock = threading.Lock()
_availability_check = threading.Lock()
_availability = {"checked_at": 0.0, "ok": None}


class TransientPlanError(RuntimeError):
    """A network failure that says nothing about whether the subscription still works."""


def set_available(ok):
    with _availability_lock:
        _availability.update(checked_at=time.monotonic(), ok=ok)


def check_availability(force=False):
    """Confirm the subscription still works when the catalog is loaded, at most once per AVAILABILITY_TTL."""
    with _availability_lock:
        known = _availability["ok"]
        if not force and known is not None and time.monotonic() - _availability["checked_at"] < AVAILABILITY_TTL:
            return known
    if not credential_path().exists():
        return known
    # One check at a time; concurrent catalog loads use the last known answer instead of waiting on the network.
    # The network work runs outside _availability_lock, which refresh_catalog takes while holding _credential_lock.
    if not _availability_check.acquire(blocking=False):
        return known
    try:
        fetch_models(access_credentials()["access_token"])
        ok = True
    except TransientPlanError:
        return known
    except RuntimeError:
        ok = False
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return known
    finally:
        _availability_check.release()
    set_available(ok)
    return ok


def credential_path():
    return Path(os.getenv("FANXIN_CHATGPT_PLAN_CREDENTIALS", str(
        Path(os.getenv("FANXIN_BASE", str(Path(__file__).resolve().parent.parent))) / "data/chatgpt-plan.credentials"
    )))


def load_credentials(path=None):
    try:
        value = json.loads((path or credential_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RuntimeError("ChatGPT 订阅尚未授权，请联系管理员完成登录") from None
    if not isinstance(value, dict):
        raise RuntimeError("ChatGPT 订阅凭据无效，请重新授权")
    return value


def save_credentials(value, path=None):
    path = path or credential_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".chatgpt-plan-", dir=path.parent)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(value, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def granted_scopes(value):
    scopes = value.get("scopes", value.get("scope", []))
    return scopes.split() if isinstance(scopes, str) else scopes


def access_credentials():
    # Serialize rotating refresh tokens and atomic writes within this Gateway.
    with _credential_lock:
        value = load_credentials()
        if PLAN_SCOPE not in granted_scopes(value) or not value.get("access_token"):
            raise RuntimeError("ChatGPT 未授予订阅调用权限，请重新授权")
        if float(value.get("expires_at", 0)) > time.time() + 90:
            return value
        if not value.get("refresh_token") or not value.get("client_id"):
            raise RuntimeError("ChatGPT 登录已过期，请重新授权")
        try:
            response = httpx.post(TOKEN_URL, data={
                "grant_type": "refresh_token", "client_id": value["client_id"],
                "refresh_token": value["refresh_token"], "resource": API_BASE,
            }, timeout=20)
        except httpx.HTTPError:
            raise TransientPlanError("ChatGPT 授权续期暂时失败，请稍后重试") from None
        if response.status_code >= 400:
            raise RuntimeError("ChatGPT 授权续期失败，请重新登录")
        token = response.json()
        if not token.get("access_token"):
            raise RuntimeError("ChatGPT 授权续期响应无效")
        value.update({k: token[k] for k in ("access_token", "refresh_token", "id_token") if token.get(k)})
        if "scope" in token:
            value["scopes"] = token["scope"].split()
        if PLAN_SCOPE not in granted_scopes(value):
            raise RuntimeError("ChatGPT 订阅调用授权已撤销，请重新授权")
        value["expires_at"] = time.time() + int(token.get("expires_in", 3600))
        save_credentials(value)
        return value


def fetch_models(access_token):
    response = httpx.get(API_BASE + "/models", headers={
        "Authorization": "Bearer " + access_token,
    }, timeout=20)
    if response.status_code >= 400:
        raise RuntimeError("无法获取该订阅可用模型")
    return [{"slug": m["slug"], "display_name": m.get("display_name") or m["slug"],
             "reasoning_levels": m.get("reasoning_levels", m.get("supported_reasoning_levels")),
             "default_reasoning_level": m.get("default_reasoning_level")}
            for m in response.json().get("models", [])
            if m.get("visibility") == "list" and re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", m.get("slug", ""))]


def subscription_status(refresh=False):
    with _status_lock:
        if not refresh and time.monotonic() < _status_cache["expires_at"]:
            return dict(_status_cache["payload"])
        payload = {"quota_available": False, "used_percent": None,
                   "remaining_percent": None, "reset_at": None,
                   "usage_url": "https://chatgpt.com/settings/usage",
                   "connection_status": "unavailable", "model_count": None,
                   "checked_at": int(time.time())}
        try:
            value = access_credentials()
            models = fetch_models(value["access_token"])
            payload.update(connection_status="connected", model_count=len(models))
            set_available(True)
        except TransientPlanError:
            payload["connection_status"] = "unavailable"
        except RuntimeError:
            payload["connection_status"] = "unavailable"
            set_available(False)
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            payload["connection_status"] = "unavailable"
        _status_cache.update(expires_at=time.monotonic() + 45, payload=payload)
        return dict(payload)


def is_plan_model(model_id):
    return model_id == LEGACY_MODEL_ID or str(model_id or "").startswith(MODEL_PREFIX)


def selected_model(model_id, value=None):
    value = value or load_credentials()
    models = [m["slug"] for m in value.get("models", [])]
    slug = value.get("model") if model_id == LEGACY_MODEL_ID else str(model_id)[len(MODEL_PREFIX):]
    if not slug or slug not in models:
        raise RuntimeError("ChatGPT 模型未配置或已不可用，请刷新订阅模型")
    return slug


def normalize_model_id(model_id):
    if model_id != LEGACY_MODEL_ID:
        return model_id
    try:
        return MODEL_PREFIX + selected_model(model_id)
    except RuntimeError:
        return model_id


def catalog():
    try:
        value = load_credentials()
        ready = PLAN_SCOPE in granted_scopes(value) and bool(value.get("access_token"))
    except RuntimeError:
        value, ready = {}, False
    ready = ready and _availability["ok"] is not False
    models = [{"id": MODEL_PREFIX + m["slug"], "model": m["slug"],
               "name": m["display_name"]} for m in value.get("models", [])] if ready else []
    for item in models:
        item.update({"provider": "chatgpt-plan", "profile": None,
                     "description": "使用 ChatGPT 订阅额度，由服务器直接连接",
                     "roles": ["chat"], "execution": "gateway-direct",
                     "executions": ["gateway-direct"], "chat_api": "responses",
                     "reasoning_levels": model_reasoning_levels(item["model"], value),
                     "reasoning_status": "discovered" if next(m for m in value["models"] if m["slug"] == item["model"]).get("reasoning_levels") is not None else "unknown",
                     "reasoning_source": "subscription-models", "default_reasoning_level": next(m for m in value["models"] if m["slug"] == item["model"]).get("default_reasoning_level"), "text_only": False})
    return [{"id": "chatgpt-plan", "name": "ChatGPT", "transport": "responses-oauth",
             "default_model_id": MODEL_PREFIX + value["model"] if ready and value.get("model") else None,
             "new_chat_model_id": value.get("new_chat_model_id") if ready else None}], models


def set_new_chat_model(model_id):
    with _credential_lock:
        value = load_credentials()
        if PLAN_SCOPE not in granted_scopes(value) or not value.get("access_token"):
            raise RuntimeError("ChatGPT 订阅尚未授权")
        if model_id and model_id not in {MODEL_PREFIX + model["slug"] for model in value.get("models", [])}:
            raise ValueError("请选择 ChatGPT 订阅当前可用的模型")
        if model_id:
            value["new_chat_model_id"] = model_id
        else:
            value.pop("new_chat_model_id", None)
        save_credentials(value)


def model_reasoning_levels(slug, value=None):
    model = next((m for m in (value or load_credentials()).get("models", []) if m["slug"] == slug), {})
    levels = model.get("reasoning_levels", model.get("supported_reasoning_levels", []))
    if levels:
        levels = [item.get("effort") if isinstance(item, dict) else item for item in levels]
        if all(isinstance(item, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", item) for item in levels):
            return list(dict.fromkeys(levels))
    return []


def refresh_catalog():
    with _credential_lock:
        value = access_credentials()
        models = fetch_models(value["access_token"])
        if not models:
            raise RuntimeError("ChatGPT 未返回可用模型")
        value["models"] = models
        save_credentials(value)
        set_available(True)


def response_error(event):
    response = event.get("response") or {}
    detail = response.get("error") or event.get("error") or {}
    code = detail.get("code", "") if isinstance(detail, dict) else ""
    if code in {"subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable"}:
        return "ChatGPT 订阅额度不足或暂不可用，请检查订阅用量"
    # Do not relay arbitrary upstream bodies that may echo credentials or input.
    return "ChatGPT 请求未完成（" + str(event.get("type") or "error") + "）"


async def stream_chatgpt_plan(model_id, payload):
    try:
        async with asyncio.timeout(payload.get("timeout_seconds", 900)):
            async with aclosing(_stream_chatgpt_plan(model_id, payload)) as stream:
                async for event in stream:
                    yield event
    except TimeoutError:
        raise RuntimeError("ChatGPT 响应超时，请重试") from None


async def _stream_chatgpt_plan(model_id, payload):
    message = "正在排队等待 ChatGPT 订阅" if _request_slots.locked() else "正在连接 ChatGPT 订阅"
    yield {"type": "status", "provider": "chatgpt-plan", "message": message}
    async with _request_slots:
        value = await asyncio.to_thread(access_credentials)
        slug = selected_model(model_id, value)
        body = {"model": slug, "input": responses_input(payload.get("messages"), payload["prompt"], payload.get("image_urls")),
                "stream": True, "store": False}
        effort = payload.get("reasoning_effort") or ""
        if not effort:
            metadata = next((m for m in value.get("models", []) if m["slug"] == slug), {})
            default = metadata.get("default_reasoning_level")
            effort = default if default in model_reasoning_levels(slug, value) else ""
        if effort:
            if effort not in model_reasoning_levels(slug, value):
                raise RuntimeError("该模型不支持所选推理强度")
            body["reasoning"] = {"effort": effort}
        timeout = httpx.Timeout(connect=10, read=payload.get("timeout_seconds", 900), write=30, pool=10)
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("POST", API_BASE + "/responses", json=body, headers={
                "Authorization": "Bearer " + value["access_token"], "Accept": "text/event-stream",
            }) as response:
                if response.status_code >= 400:
                    if response.status_code == 401:
                        set_available(False)
                        raise RuntimeError("ChatGPT 授权失效，请重新登录")
                    if response.status_code == 429:
                        raise RuntimeError("ChatGPT 订阅额度不足或请求过于频繁")
                    raise RuntimeError(f"ChatGPT 订阅接口请求失败（HTTP {response.status_code}）")
                completed = False
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        raise RuntimeError("ChatGPT 返回了无效的流数据") from None
                    kind = event.get("type")
                    if kind in {"response.failed", "response.incomplete", "error"}:
                        raise RuntimeError(response_error(event))
                    if kind == "response.output_text.delta":
                        yield {"type": "delta", "content": event.get("delta", ""),
                               "provider": "chatgpt-plan", "model_id": model_id, "model": slug}
                    if kind == "response.completed":
                        completed = True
                        usage = (event.get("response") or {}).get("usage")
                        if usage:
                            yield {"type": "usage", "usage": usage, "provider": "chatgpt-plan",
                                   "model_id": model_id, "model": slug}
                        break
                if not completed:
                    raise RuntimeError("ChatGPT 响应中断，请重试")
    yield {"type": "done", "provider": "chatgpt-plan", "model_id": model_id, "model": slug}
