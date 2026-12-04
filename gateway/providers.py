import json
import asyncio
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Literal

import httpx
import antigravity_chat
import chatgpt_plan
from streaming import responses_input
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel


router = APIRouter()
CHATGPT_WEB_MODEL_ID = "chatgpt-web:default"
# Bound by app.py after its shared database and auth helpers are defined.

def normalize_token_usage(value):
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if not isinstance(value, dict):
        return None

    def token_value(*names):
        for name in names:
            raw = value.get(name)
            if isinstance(raw, bool):
                continue
            try:
                number = int(raw)
            except (TypeError, ValueError):
                continue
            if number >= 0:
                return number
        return None

    input_tokens = token_value("input_tokens", "prompt_tokens")
    output_tokens = token_value("output_tokens", "completion_tokens")
    total_tokens = token_value("total_tokens")
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    if input_tokens is None or output_tokens is None or total_tokens is None:
        return None
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }



# Model catalog
# =========================================================

def clean_model_id(value):
    value = (value or "").strip()
    return value[:160] or None


def allowed_model_ids(user):
    if user is None or "allowed_model_ids" not in user.keys() or user["role"] == "admin":
        return None
    value = user["allowed_model_ids"]
    return json.loads(value) if value is not None else None


def model_access_denied(user, *models):
    allowed = allowed_model_ids(user)
    return allowed is not None and any(
        model and chatgpt_plan.normalize_model_id(model) not in allowed for model in models
    )


def custom_provider_rows():
    with db() as conn:
        return conn.execute("""
            SELECT id, name, base_url, api_key, model_ids, enabled,
                   chat_apis, reasoning_configs, created_at, updated_at
            FROM provider_configs
            WHERE enabled = 1
            ORDER BY name COLLATE NOCASE
        """).fetchall()


def custom_provider_catalog():
    providers = []
    models = []
    for row in custom_provider_rows():
        provider_id = f"custom:{row['id']}"
        providers.append({
            "id": provider_id,
            "name": row["name"],
            "transport": "openai-compatible",
        })
        try:
            model_ids = json.loads(row["model_ids"] or "[]")
        except (TypeError, json.JSONDecodeError):
            model_ids = []
        if isinstance(model_ids, str):
            model_ids = [model_ids]
        chat_apis = effective_chat_apis(row)
        for model_id in model_ids:
            model_id = clean_model_id(str(model_id))
            chat_api = chat_apis.get(model_id) if model_id else None
            if not chat_api:
                continue
            reasoning = provider_reasoning_config(row, model_id)
            models.append({
                "id": f"{provider_id}:{model_id}",
                "provider": provider_id,
                "profile": None,
                "model": model_id,
                "name": model_id,
                "description": "OpenAI-Compatible Provider",
                "roles": ["chat"],
                "execution": "gateway-direct",
                "executions": ["gateway-direct"],
                "chat_api": chat_api,
                "reasoning_levels": reasoning["levels"] if reasoning["mode"] == "effort" else [],
                "chat_reasoning_levels": reasoning["levels"],
                "chat_reasoning_mode": reasoning["mode"],
                "reasoning_status": reasoning.get("status", "legacy"),
                "reasoning_source": reasoning.get("source", "legacy-config"),
                "default_reasoning_level": reasoning.get("default_level"),
            })
    return providers, models


def provider_chat_apis(row):
    try:
        value = json.loads(row["chat_apis"] or "{}")
    except (KeyError, TypeError, json.JSONDecodeError):
        return {}
    return {
        clean_model_id(model_id): api
        for model_id, api in value.items()
        if clean_model_id(model_id) and api in {"responses", "chat_completions"}
    } if isinstance(value, dict) else {}


def effective_chat_apis(row):
    # A picked model with no stored protocol is a normal OpenAI-compatible chat model; hiding it made it unselectable in Chat.
    apis = provider_chat_apis(row)
    try:
        configured = json.loads(row["model_ids"] or "[]")
    except (KeyError, TypeError, json.JSONDecodeError):
        configured = []
    for model_id in configured if isinstance(configured, list) else []:
        if (model_id := clean_model_id(str(model_id))) and model_id not in apis:
            apis[model_id] = "chat_completions"
    return apis


def merged_model_catalog():
    custom_providers, custom_models = custom_provider_catalog()
    web_providers, web_models = chatgpt_plan.catalog()
    agy_providers, agy_models = antigravity_chat.catalog()
    return {
        "version": 1,
        "generated_at": int(time.time()),
        "providers": [*agy_providers, *web_providers, *custom_providers],
        "models": [*agy_models, *web_models, *custom_models],
    }


def custom_provider_for_model(model_id):
    value = str(model_id or "")
    if not value.startswith("custom:"):
        return None, None
    _, provider_id, model_name = value.split(":", 2) if value.count(":") >= 2 else ("", "", "")
    if not provider_id or not model_name:
        return None, None
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM provider_configs WHERE id = ? AND enabled = 1",
            (provider_id,),
        ).fetchone()
    return row, model_name


def provider_endpoint(base_url):
    base = (base_url or "").strip().rstrip("/")
    if not re.match(r"^https?://", base, re.I):
        raise RuntimeError("Provider Base URL 必须使用 http 或 https")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


async def stream_responses_provider(row, model_id, model_name, prompt, image_urls=None, reasoning_effort=None, history=None):
    base = (row["base_url"] or "").strip().rstrip("/")
    endpoint = base if base.endswith("/responses") else base + ("/responses" if base.endswith("/v1") else "/v1/responses")
    headers = {"Accept": "text/event-stream", "Content-Type": "application/json"}
    if row["api_key"]:
        headers["Authorization"] = f"Bearer {row['api_key']}"
    payload = {"model": model_name, "input": responses_input(history, prompt, image_urls), "stream": True}
    apply_provider_reasoning(payload, row, model_name, reasoning_effort, "responses")
    timeout = httpx.Timeout(connect=10.0, read=MODEL_RUN_TIMEOUT, write=30.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", endpoint, headers=headers, json=payload) as response:
            if response.status_code >= 400:
                raw = await response.aread()
                try:
                    detail = json.loads(raw).get("error", {}).get("message")
                except (json.JSONDecodeError, AttributeError, TypeError):
                    detail = None
                raise RuntimeError(detail or f"Provider error {response.status_code}")
            completed = False
            async for line in response.aiter_lines():
                line = line.strip()
                if not line or line.startswith(":") or line.startswith("event:"):
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if line == "[DONE]":
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                event_type = event.get("type")
                if event_type in {"response.failed", "response.incomplete", "error"}:
                    response_payload = event.get("response") or {}
                    detail = response_payload.get("error") or response_payload.get("incomplete_details") or event.get("error") or {}
                    message = (detail.get("message") or detail.get("reason")) if isinstance(detail, dict) else str(detail)
                    raise RuntimeError(message or f"Provider {event_type}")
                if event_type == "response.completed":
                    completed = True
                if event_type == "response.output_text.delta" and event.get("delta"):
                    yield {"type": "delta", "content": event["delta"]}
                response_payload = event.get("response") or {}
                usage = normalize_token_usage(response_payload.get("usage"))
                if usage:
                    yield {"type": "usage", "usage": usage}
            if not completed:
                raise RuntimeError("Provider Responses 流意外结束")
    yield {"type": "done", "model_id": model_id}


async def stream_custom_provider(model_id, prompt, image_urls=None, reasoning_effort=None, history=None):
    row, model_name = custom_provider_for_model(model_id)
    if not row:
        raise RuntimeError("自定义 Provider 不存在或已停用")
    chat_api = effective_chat_apis(row).get(model_name)
    if chat_api == "responses":
        async for event in stream_responses_provider(row, model_id, model_name, prompt, image_urls, reasoning_effort, history):
            yield event
        return
    if chat_api != "chat_completions":
        raise RuntimeError("该模型未配置 Chat API")
    endpoint = provider_endpoint(row["base_url"])
    timeout = httpx.Timeout(connect=10.0, read=MODEL_RUN_TIMEOUT, write=30.0, pool=10.0)
    headers = {"Accept": "text/event-stream", "Content-Type": "application/json"}
    if row["api_key"]:
        headers["Authorization"] = f"Bearer {row['api_key']}"
    messages = []
    for message in [*(history or []), {"role": "user", "content": prompt, "images": image_urls}]:
        content = message["content"]
        if message.get("images"):
            content = [{"type": "text", "text": content}]
            content.extend({"type": "image_url", "image_url": {"url": url}} for url in message["images"])
        messages.append({"role": message["role"], "content": content})
    payload = {"model": model_name, "messages": messages, "stream": True}
    apply_provider_reasoning(payload, row, model_name, reasoning_effort, "chat_completions")
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", endpoint, headers=headers, json=payload) as response:
            if response.status_code >= 400:
                raw = await response.aread()
                try:
                    detail = json.loads(raw).get("error", {}).get("message")
                except (json.JSONDecodeError, AttributeError, TypeError):
                    detail = None
                raise RuntimeError(detail or f"Provider error {response.status_code}")
            if "json" in response.headers.get("content-type", "").lower():
                await response.aread()
                payload = response.json()
                if payload.get("error") or not payload.get("choices"):
                    raise RuntimeError("Provider 未返回有效回复")
                usage = normalize_token_usage(payload.get("usage"))
                if usage:
                    yield {"type": "usage", "usage": usage}
                choices = payload.get("choices") or []
                finish_reason = choices[0].get("finish_reason")
                if finish_reason in {"error", "content_filter"}:
                    raise RuntimeError(f"Provider 回复结束：{finish_reason}")
                content = ((choices[0].get("message") or {}).get("content") if choices else "")
                if content:
                    yield {"type": "delta", "content": content}
                yield {"type": "done", "model_id": model_id}
                return
            finished = False
            async for line in response.aiter_lines():
                line = line.strip()
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if line == "[DONE]":
                    finished = True
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                error = event.get("error")
                if error or event.get("type") == "error":
                    detail = error.get("message") if isinstance(error, dict) else error
                    raise RuntimeError(detail or "Provider 流返回错误")
                usage = normalize_token_usage(event.get("usage"))
                if usage:
                    yield {"type": "usage", "usage": usage}
                choices = event.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                finish_reason = choice.get("finish_reason")
                if finish_reason in {"error", "content_filter"}:
                    raise RuntimeError(f"Provider 流结束：{finish_reason}")
                finished = finished or bool(finish_reason)
                delta = (choice.get("delta") or {}).get("content")
                if delta:
                    yield {"type": "delta", "content": delta}
            if not finished:
                raise RuntimeError("Provider Chat Completions 流意外结束")
    yield {"type": "done", "model_id": model_id}


def stream_model(model_id, payload):
    if chatgpt_plan.is_plan_model(model_id):
        if payload.get("role") != "chat":
            raise RuntimeError("ChatGPT 订阅仅用于 Chat 模式")
        return chatgpt_plan.stream_chatgpt_plan(model_id, payload)
    if antigravity_chat.is_agy_model(model_id):
        if payload.get("role") != "chat":
            raise RuntimeError("Antigravity 仅用于 Chat 模式")
        return antigravity_chat.stream_antigravity(model_id, payload)
    if str(model_id or "").startswith("custom:"):
        if str(payload.get("role") or "chat").strip().lower() != "chat":
            raise RuntimeError("自定义 Provider 仅用于 Chat 模式")
        return stream_custom_provider(
            model_id, payload.get("prompt", ""), payload.get("image_urls") or [],
            payload.get("reasoning_effort"), payload.get("messages"),
        )
    raise RuntimeError("该模型不可用于 Chat")


@router.get("/api/models")
async def api_models(request: Request, refresh: bool = False):
    if not refresh:
        await asyncio.to_thread(chatgpt_plan.check_availability)
        data = await asyncio.to_thread(merged_model_catalog)
        allowed = allowed_model_ids(request.state.user)
        if allowed is not None:
            models = [model for model in data["models"] if model["id"] in allowed]
            provider_ids = {model["provider"] for model in models}
            data = {**data, "models": models, "allowed_model_ids": allowed,
                    "providers": [provider for provider in data["providers"] if provider["id"] in provider_ids]}
        return JSONResponse(data, headers={"Cache-Control": "private, no-store"})
    if not admin_or_403(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    rows = custom_provider_rows()
    results = await asyncio.gather(
        asyncio.to_thread(chatgpt_plan.refresh_catalog),
        antigravity_chat.refresh_catalog(),
        *(refresh_provider_models(row) for row in rows), return_exceptions=True)
    data = merged_model_catalog()
    reports = [{"provider": "ChatGPT", "status": "failed" if isinstance(results[0], Exception) else "ok"},
               {"provider": "Antigravity", "status": "failed" if isinstance(results[1], Exception) else "ok"}]
    for row, result in zip(rows, results[2:]):
        reports.append(result if isinstance(result, dict) else {"provider": row["name"], "status": "failed"})
    data["capability_refresh"] = reports
    return data



class ProviderReasoningConfig(BaseModel):
    levels: list[Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]]
    mode: Literal["effort", "thinking"] = "effort"


def provider_reasoning_configs(row):
    try:
        value = json.loads(row["reasoning_configs"] or "{}")
        return value if isinstance(value, dict) else {}
    except (KeyError, IndexError, TypeError, ValueError):
        return {}


def provider_reasoning_config(row, model):
    configured = provider_reasoning_configs(row)
    if model in configured:
        return {"status": "legacy", "source": "legacy-config", **configured[model]}
    return {"levels": [], "mode": "effort", "status": "unknown", "source": None}


def reasoning_from_model_metadata(model, source):
    if not isinstance(model, dict):
        return None
    candidates = [model, model.get("capabilities", {})]
    candidates += [item.get("reasoning", {}) for item in list(candidates) if isinstance(item, dict)]
    candidates += [item.get("effort", {}) for item in list(candidates) if isinstance(item, dict)]
    for item in candidates:
        if not isinstance(item, dict):
            continue
        raw = next((item[key] for key in ("reasoning_levels", "supported_reasoning_levels", "supported_reasoning_efforts", "supportedReasoningEfforts", "supported_levels") if key in item), None)
        if raw is None and item.get("supports_reasoning") is False:
            raw = []
        if not isinstance(raw, list):
            continue
        levels = []
        for entry in raw:
            effort = entry.get("effort") if isinstance(entry, dict) else entry
            if not isinstance(effort, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", effort):
                return None
            if effort not in levels:
                levels.append(effort)
        mode = item.get("reasoning_mode", "effort")
        if mode not in {"effort", "thinking"} or (mode == "thinking" and not set(levels) <= {"none", "high"}):
            return None
        default = item.get("default_level", item.get("default_reasoning_level", item.get("default_reasoning_effort")))
        return {"levels": levels, "mode": mode, "default_level": default if default in levels else None,
                "status": "discovered", "source": source, "checked_at": int(time.time())}
    return None


def upstream_models_request(base_url, api_key):
    base = base_url.rstrip("/")
    endpoint = base if base.endswith("/models") else base + ("/models" if base.endswith("/v1") else "/v1/models")
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return endpoint, headers


def parse_upstream_models(payload):
    entries = payload.get("data", payload.get("models")) if isinstance(payload, dict) else None
    if not isinstance(entries, list) or not entries:
        raise RuntimeError("模型接口未返回有效模型列表")
    entries = {model: item for item in entries if isinstance(item, dict)
               if (model := clean_model_id(str(item.get("id") or item.get("slug") or "")))}
    entries = dict(list(entries.items())[:200])
    if not entries:
        raise RuntimeError("模型接口未返回有效模型 ID")
    return entries


async def refresh_provider_models(row):
    endpoint, headers = upstream_models_request(row["base_url"], row["api_key"])
    async with asyncio.timeout(30), httpx.AsyncClient(timeout=10) as client:
        response = await client.get(endpoint, headers=headers)
        response.raise_for_status()
        entries = parse_upstream_models(response.json())
        configs = {model: reasoning_from_model_metadata(item, "models") for model, item in entries.items()}
        missing = [model for model, config in configs.items() if config is None]
        slots = asyncio.Semaphore(4)
        async def detail(model):
            async with slots:
                try:
                    result = await client.get(endpoint + "/" + urllib.parse.quote(model, safe=""), headers=headers)
                    if result.status_code == 200:
                        data = result.json()
                        if not isinstance(data, dict):
                            return None
                        if isinstance(data.get("data"), dict):
                            data = data["data"]
                        configs[model] = reasoning_from_model_metadata(data, "model-details")
                    return result.status_code
                except (httpx.HTTPError, ValueError):
                    return None
        if missing:
            status = await detail(missing[0])
            # An unimplemented detail endpoint cannot supply any model capabilities.
            if status not in {404, 405, 501, None}:
                await asyncio.gather(*(detail(model) for model in missing[1:]))
    unknown = sum(config is None for config in configs.values())
    with db() as conn:
        current = conn.execute("SELECT * FROM provider_configs WHERE id=?", (row["id"],)).fetchone()
        if not current:
            raise RuntimeError("Provider 已移除")
        if current["base_url"] != row["base_url"] or current["api_key"] != row["api_key"]:
            raise RuntimeError("Provider 配置在刷新期间发生变化，请重试")
        previous = provider_reasoning_configs(current)
        for model, config in configs.items():
            if config is None:
                old = previous.get(model, {})
                configs[model] = {**old, "levels": old.get("levels", []), "mode": old.get("mode", "effort"),
                    "status": "stale" if old.get("source") in {"models", "model-details"} else "legacy" if old.get("levels") else "unknown",
                    "source": old.get("source", "legacy-config" if old else None), "checked_at": int(time.time())}
        chat_apis = provider_chat_apis(current)
        # Only an empty provider adopts the upstream list; otherwise the user's selection is theirs to change.
        models = json.loads(current["model_ids"]) or list(entries)
        conn.execute("UPDATE provider_configs SET model_ids=?, chat_apis=?, reasoning_configs=?, updated_at=? WHERE id=?",
            (json.dumps(models), json.dumps(chat_apis), json.dumps({**previous, **configs}), int(time.time()), row["id"]))
    return {"provider": row["name"], "status": "ok", "models": list(entries), "unknown_reasoning": unknown}


def normalized_reasoning_configs(configs, models):
    result = {}
    for model, config in configs.items():
        if model not in models:
            raise ValueError("推理配置中的模型不在当前模型列表：" + model)
        levels = list(dict.fromkeys(config.levels))
        if config.mode == "thinking" and (not set(levels) <= {"none", "high"}):
            raise ValueError("思考开关仅支持 none 和 high")
        result[model] = {"levels": levels, "mode": config.mode}
    return result


def apply_provider_reasoning(payload, row, model, effort, api):
    config = provider_reasoning_config(row, model)
    if not effort:
        default = config.get("default_level")
        effort = default if default in config["levels"] else None
    if not effort:
        return
    if effort not in config["levels"]:
        raise RuntimeError("该直连模型不支持所选推理强度")
    if config["mode"] == "thinking":
        payload["thinking"] = {"type": "disabled" if effort == "none" else "enabled"}
    elif api == "responses":
        payload["reasoning"] = {"effort": effort}
    else:
        payload["reasoning_effort"] = effort


class BalanceConfig(BaseModel):
    # Custom balance endpoint: GET url (absolute, or a path on the Provider's origin) with the
    # Key as a Bearer token; `path` is a dot path to the number in the JSON reply.
    url: str = ""
    path: str = ""
    currency: str = ""


BALANCE_METHODS = ("auto", "deepseek", "openai-billing", "sub2api", "crs", "custom", "none")


def normalized_balance(method, config):
    if method not in BALANCE_METHODS:
        raise ValueError("不支持的余额查询方式")
    if method != "custom":
        return method, {}
    url, path = config.url.strip(), config.path.strip()
    if not (url.startswith("/") or re.match(r"^https?://", url, re.I)) or len(url) > 500:
        raise ValueError("自定义余额接口要填 http(s) 地址，或以 / 开头的路径")
    if not re.fullmatch(r"[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*", path) or len(path) > 200:
        raise ValueError("余额字段路径写成 data.balance 这样的形式")
    return method, {"url": url, "path": path, "currency": config.currency.strip()[:10]}


class ProviderCreate(BaseModel):
    name: str
    base_url: str
    api_key: str = ""
    model_ids: list[str] = []
    chat_apis: dict[str, str] = {}
    reasoning_configs: dict[str, ProviderReasoningConfig] = {}
    balance_method: str = "auto"
    balance_config: BalanceConfig = BalanceConfig()
    anthropic_base_url: str = ""


class ProviderModelsQuery(BaseModel):
    base_url: str
    api_key: str = ""
    provider_id: str | None = None


class ProviderUpdate(BaseModel):
    name: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    model_ids: list[str] | None = None
    chat_apis: dict[str, str] | None = None
    reasoning_configs: dict[str, ProviderReasoningConfig] | None = None
    enabled: bool | None = None
    balance_method: str | None = None
    balance_config: BalanceConfig | None = None
    anthropic_base_url: str | None = None


def clean_anthropic_url(value):
    """The optional address for Claude Code: empty, or an http(s) address; None when it is not one."""
    value = (value or "").strip().rstrip("/")
    return value if not value or re.match(r"^https?://", value, re.I) else None


class ChatGPTDefaultModel(BaseModel):
    model_id: str


@router.patch("/api/providers/chatgpt-plan/default-chat-model")
def update_chatgpt_default_model(req: ChatGPTDefaultModel, request: Request):
    if not admin_or_403(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    try:
        chatgpt_plan.set_new_chat_model(req.model_id)
    except ValueError as error:
        return JSONResponse({"detail": str(error)}, status_code=400)
    except RuntimeError as error:
        return JSONResponse({"detail": str(error)}, status_code=409)
    except OSError:
        return JSONResponse({"detail": "无法保存 ChatGPT 模型设置，请稍后重试"}, status_code=503)
    return {"model_id": req.model_id}


@router.patch("/api/providers/antigravity/default-chat-model")
def update_antigravity_default_model(req: ChatGPTDefaultModel, request: Request):
    if not admin_or_403(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    try:
        antigravity_chat.set_new_chat_model(req.model_id)
    except ValueError as error:
        return JSONResponse({"detail": str(error)}, status_code=400)
    except OSError:
        return JSONResponse({"detail": "无法保存 Antigravity 模型设置，请稍后重试"}, status_code=503)
    return {"model_id": req.model_id}


def provider_public(row):
    try:
        model_ids = json.loads(row["model_ids"] or "[]")
    except (TypeError, json.JSONDecodeError):
        model_ids = []
    return {
        "id": row["id"],
        "name": row["name"],
        "base_url": row["base_url"],
        "anthropic_base_url": row["anthropic_base_url"] if "anthropic_base_url" in row.keys() else "",
        "model_ids": model_ids if isinstance(model_ids, list) else [],
        "chat_apis": provider_chat_apis(row),
        "reasoning_configs": provider_reasoning_configs(row),
        "has_api_key": bool(row["api_key"]),
        "enabled": bool(row["enabled"]),
        "balance_method": row["balance_method"] if "balance_method" in row.keys() else "auto",
        "balance_config": json.loads(row["balance_config"] or "{}") if "balance_config" in row.keys() else {},
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@router.get("/api/providers")
def list_providers(request: Request):
    if not admin_or_403(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM provider_configs ORDER BY name COLLATE NOCASE"
        ).fetchall()
    return [provider_public(row) for row in rows]


@router.post("/api/providers")
def create_provider(req: ProviderCreate, request: Request):
    user = request.state.user
    if not admin_or_403(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    name = req.name.strip()[:100]
    base_url = req.base_url.strip().rstrip("/")
    if not name or not re.match(r"^https?://", base_url, re.I):
        return JSONResponse({"detail": "请填写名称和 http(s) Base URL"}, status_code=400)
    model_ids = []
    for item in req.model_ids:
        value = clean_model_id(item)
        if value and value not in model_ids:
            model_ids.append(value)
    chat_apis = {
        model_id: api
        for raw_model_id, api in req.chat_apis.items()
        if (model_id := clean_model_id(raw_model_id)) in model_ids
        and api in {"responses", "chat_completions"}
    }
    anthropic_url = clean_anthropic_url(req.anthropic_base_url)
    if anthropic_url is None:
        return JSONResponse({"detail": "Anthropic 兼容地址要以 http:// 或 https:// 开头"}, status_code=400)
    provider_id = secrets.token_urlsafe(9).replace("-", "").replace("_", "")
    try:
        reasoning_configs = normalized_reasoning_configs(req.reasoning_configs, model_ids)
        balance_method, balance_config = normalized_balance(req.balance_method, req.balance_config)
    except ValueError as error:
        return JSONResponse({"detail": str(error)}, status_code=400)
    now = int(time.time())
    with db() as conn:
        conn.execute("""
            INSERT INTO provider_configs
                (id, name, base_url, api_key, model_ids, enabled, chat_apis, reasoning_configs, balance_method, balance_config, created_at, updated_at, anthropic_base_url)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
        """, (provider_id, name, base_url, req.api_key.strip(), json.dumps(model_ids), json.dumps(chat_apis), json.dumps(reasoning_configs),
              balance_method, json.dumps(balance_config), now, now, anthropic_url))
        row = conn.execute("SELECT * FROM provider_configs WHERE id = ?", (provider_id,)).fetchone()
    audit(user["id"], "create_provider", detail=name)
    return provider_public(row)


@router.patch("/api/providers/{provider_id}")
def update_provider(provider_id: str, req: ProviderUpdate, request: Request):
    if not admin_or_403(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    with db() as conn:
        row = conn.execute("SELECT * FROM provider_configs WHERE id = ?", (provider_id,)).fetchone()
        if not row:
            return JSONResponse({"detail": "Provider not found"}, status_code=404)
        name = req.name.strip()[:100] if req.name is not None else row["name"]
        base_url = req.base_url.strip().rstrip("/") if req.base_url is not None else row["base_url"]
        if not name or not re.match(r"^https?://", base_url, re.I):
            return JSONResponse({"detail": "请填写名称和 http(s) Base URL"}, status_code=400)
        api_key = row["api_key"] if req.api_key is None else req.api_key.strip()
        anthropic_url = row["anthropic_base_url"] if req.anthropic_base_url is None else clean_anthropic_url(req.anthropic_base_url)
        if anthropic_url is None:
            return JSONResponse({"detail": "Anthropic 兼容地址要以 http:// 或 https:// 开头"}, status_code=400)
        model_ids = row["model_ids"]
        if req.model_ids is not None:
            values = []
            for item in req.model_ids:
                value = clean_model_id(item)
                if value and value not in values:
                    values.append(value)
            model_ids = json.dumps(values)
        configured_ids = json.loads(model_ids or "[]")
        chat_apis = provider_chat_apis(row)
        if req.chat_apis is not None:
            chat_apis = {
                model_id: api
                for raw_model_id, api in req.chat_apis.items()
                if (model_id := clean_model_id(raw_model_id)) in configured_ids
                and api in {"responses", "chat_completions"}
            }
        else:
            chat_apis = {model_id: api for model_id, api in chat_apis.items() if model_id in configured_ids}
        enabled = int(req.enabled) if req.enabled is not None else row["enabled"]
        try:
            reasoning_configs = normalized_reasoning_configs(req.reasoning_configs, configured_ids) if req.reasoning_configs is not None else {
                model: config for model, config in provider_reasoning_configs(row).items() if model in configured_ids}
        except ValueError as error:
            return JSONResponse({"detail": str(error)}, status_code=400)
        balance_method, balance_config = row["balance_method"], row["balance_config"]
        if req.balance_method is not None or req.balance_config is not None:
            try:
                balance_method, config = normalized_balance(req.balance_method or row["balance_method"], req.balance_config or BalanceConfig(**json.loads(row["balance_config"] or "{}")))
            except ValueError as error:
                return JSONResponse({"detail": str(error)}, status_code=400)
            balance_config = json.dumps(config)
        now = int(time.time())
        conn.execute("""
            UPDATE provider_configs
            SET name = ?, base_url = ?, api_key = ?, model_ids = ?, chat_apis = ?, reasoning_configs = ?, enabled = ?,
                balance_method = ?, balance_config = ?, updated_at = ?, anthropic_base_url = ?
            WHERE id = ?
        """, (name, base_url, api_key, model_ids, json.dumps(chat_apis), json.dumps(reasoning_configs), enabled,
              balance_method, balance_config, now, anthropic_url, provider_id))
        row = conn.execute("SELECT * FROM provider_configs WHERE id = ?", (provider_id,)).fetchone()
    return provider_public(row)


@router.delete("/api/providers/{provider_id}")
def delete_provider(provider_id: str, request: Request):
    user = request.state.user
    if not admin_or_403(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    with db() as conn:
        row = conn.execute("SELECT name FROM provider_configs WHERE id = ?", (provider_id,)).fetchone()
        if not row:
            return JSONResponse({"detail": "Provider not found"}, status_code=404)
        conn.execute("DELETE FROM provider_configs WHERE id = ?", (provider_id,))
    audit(user["id"], "delete_provider", detail=row["name"])
    return {"ok": True}


@router.post("/api/providers/models")
async def list_upstream_models(req: ProviderModelsQuery, request: Request):
    if not admin_or_403(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    base_url = req.base_url.strip().rstrip("/")
    if not re.match(r"^https?://", base_url, re.I):
        return JSONResponse({"detail": "请先填写 http(s) Base URL"}, status_code=400)
    api_key = req.api_key.strip()
    if not api_key and req.provider_id:
        with db() as conn:
            row = conn.execute("SELECT base_url, api_key FROM provider_configs WHERE id = ?", (req.provider_id,)).fetchone()
        # The stored key is only ever sent to the address it was saved for.
        if row and row["base_url"].rstrip("/") == base_url:
            api_key = row["api_key"]
    endpoint, headers = upstream_models_request(base_url, api_key)
    try:
        async with asyncio.timeout(30), httpx.AsyncClient(timeout=10) as client:
            response = await client.get(endpoint, headers=headers)
            response.raise_for_status()
            entries = parse_upstream_models(response.json())
    except Exception:
        return JSONResponse({"detail": "读取模型列表失败，请检查 Base URL 和 API Key"}, status_code=400)
    return {"models": [{"id": model} for model in entries]}


@router.post("/api/providers/{provider_id}/test")
async def test_provider(provider_id: str, request: Request):
    if not admin_or_403(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    with db() as conn:
        row = conn.execute("SELECT * FROM provider_configs WHERE id = ?", (provider_id,)).fetchone()
    if not row:
        return JSONResponse({"detail": "Provider not found"}, status_code=404)
    try:
        result = await refresh_provider_models(row)
        return {"ok": True, **result}
    except Exception:
        return JSONResponse({"detail": "模型或能力读取失败，请检查 Provider 连接"}, status_code=400)
