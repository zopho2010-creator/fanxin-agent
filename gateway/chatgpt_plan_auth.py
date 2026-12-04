"""Admin-only OAuth handoff for a phone without a local callback listener."""
import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
import urllib.parse
import uuid

import httpx
import jwt
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import chatgpt_plan as plan

router = APIRouter()
REDIRECT_URI = "http://127.0.0.1:8080/auth/callback"
_attempts = {}
_attempt_lock = threading.Lock()


def validate_tokens(tokens, client_id, nonce, prior=None):
    key = jwt.PyJWKClient("https://auth.openai.com/.well-known/jwks.json").get_signing_key_from_jwt(tokens["id_token"])
    identity = jwt.decode(tokens["id_token"], key.key, algorithms=["RS256"],
                          audience=client_id, issuer="https://auth.openai.com",
                          options={"require": ["exp", "iss", "aud", "sub", "nonce"]})
    if not hmac.compare_digest(str(identity["nonce"]), nonce):
        raise ValueError("OAuth nonce mismatch")
    if prior and identity["sub"] != prior.get("subject"):
        raise ValueError("OAuth account mismatch")
    scopes = tokens.get("scope", "").split()
    if plan.PLAN_SCOPE not in scopes or not tokens.get("access_token") or not tokens.get("refresh_token"):
        raise ValueError("ChatGPT plan permission was not granted")
    return identity, scopes


def check_admin_origin(request):
    user = getattr(request.state, "user", None)
    origin = urllib.parse.urlsplit(request.headers.get("origin", ""))
    return bool(user and user["role"] == "admin" and origin.scheme in {"http", "https"}
                and origin.netloc == request.headers.get("host"))


def start_attempt(user_id):
    host_file = plan.credential_path().parent / "chatgpt-plan.host-id"
    with _attempt_lock:
        host_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not host_file.exists():
            host_file.write_text("urn:uuid:" + str(uuid.uuid4()), encoding="utf-8")
            host_file.chmod(0o600)
        host_id = host_file.read_text(encoding="utf-8").strip()
        try:
            prior = plan.load_credentials()
        except RuntimeError:
            prior = None
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        expires_at = time.time() + 600
        _attempts[user_id] = {"state": state, "nonce": nonce, "verifier": verifier,
                              "expires_at": expires_at, "prior": prior, "host_id": host_id}
    params = {"client_id": prior["client_id"] if prior else "dynamic_agent_client",
              "ext_agent_host_id": host_id, "response_type": "code", "redirect_uri": REDIRECT_URI,
              "scope": "openid profile email offline_access resource.invoke " + plan.PLAN_SCOPE,
              "resource": plan.API_BASE, "state": state, "nonce": nonce,
              "code_challenge_method": "S256", "code_challenge": challenge}
    if not prior:
        params["agent_name_hint"] = "Fanxin"
    return {"authorize_url": "https://auth.openai.com/api/accounts/authorize?" + urllib.parse.urlencode(params),
            "expires_at": expires_at}


def complete_attempt(user_id, callback_url):
    parsed = urllib.parse.urlsplit(callback_url.strip())
    expected = urllib.parse.urlsplit(REDIRECT_URI)
    if (parsed.scheme, parsed.netloc, parsed.path) != (expected.scheme, expected.netloc, expected.path) or parsed.fragment:
        raise ValueError("请粘贴授权后完整的 127.0.0.1 回跳地址")
    params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if any(len(values) != 1 for values in params.values()):
        raise ValueError("回跳地址参数无效，请重新授权")
    with _attempt_lock:
        attempt = _attempts.get(user_id)
        if not attempt or attempt["expires_at"] < time.time():
            _attempts.pop(user_id, None)
            raise ValueError("授权流程已过期，请重新生成链接")
        if not hmac.compare_digest(params.get("state", [""])[0], attempt["state"]):
            raise ValueError("该地址与本次授权不匹配，请使用当前链接重新授权")
        prior = attempt["prior"]
        issued = params.get("client_id", [prior["client_id"] if prior else ""])[0]
        if params.get("error"):
            _attempts.pop(user_id, None)
            raise ValueError("OpenAI 授权未获允许，请重新登录并确认订阅权限")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", issued) or issued == "dynamic_agent_client" or (prior and issued != prior["client_id"]):
            raise ValueError("授权注册信息无效，请重新生成链接")
        code = params.get("code", [""])[0]
        if not code or len(code) > 8192:
            raise ValueError("回跳地址缺少有效授权码，请复制完整地址")
        # Consume before exchange; a one-use code must never race or replay.
        _attempts.pop(user_id)
    try:
        response = httpx.post(plan.TOKEN_URL, data={
            "grant_type": "authorization_code", "client_id": issued, "code": code,
            "code_verifier": attempt["verifier"], "redirect_uri": REDIRECT_URI,
            "resource": plan.API_BASE,
        }, timeout=30)
        if response.status_code >= 400:
            raise ValueError("授权码无法兑换，请重新生成链接并完成授权")
        tokens = response.json()
        identity, scopes = validate_tokens(tokens, issued, attempt["nonce"], prior)
        models = plan.fetch_models(tokens["access_token"])
        if not models:
            raise ValueError("该订阅没有返回可用模型，请检查 OpenAI 授权设置")
        selected = prior.get("model") if prior else None
        if selected not in [m["slug"] for m in models]:
            selected = models[0]["slug"]
        value = {"client_id": issued, "ext_agent_host_id": attempt["host_id"],
                 "subject": identity["sub"], "email": identity.get("email", ""),
                 "issuer": identity["iss"], "scopes": scopes, "models": models,
                 "model": selected, "expires_at": time.time() + int(tokens.get("expires_in", 3600))}
        value.update({k: tokens[k] for k in ("id_token", "access_token", "refresh_token")})
        with plan._credential_lock:
            plan.save_credentials(value)
        return {"ok": True, "account": value["email"], "model": selected}
    except (httpx.HTTPError, jwt.PyJWTError, KeyError, TypeError, RuntimeError):
        raise ValueError("授权校验或网络请求未完成，请重新生成链接后重试") from None


class CallbackBody(BaseModel):
    callback_url: str = Field(min_length=1, max_length=16384)


@router.post("/api/admin/chatgpt-subscription/start")
def start_login(request: Request):
    if not check_admin_origin(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    return JSONResponse(start_attempt(request.state.user["id"]), headers={"Cache-Control": "no-store"})


@router.post("/api/admin/chatgpt-subscription/complete")
def complete_login(body: CallbackBody, request: Request):
    if not check_admin_origin(request):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    try:
        return JSONResponse(complete_attempt(request.state.user["id"], body.callback_url), headers={"Cache-Control": "no-store"})
    except ValueError as error:
        return JSONResponse({"detail": str(error)}, status_code=400, headers={"Cache-Control": "no-store"})
