"""Run locally to authorize Fanxin, then transfer the credential file over SSH."""
import argparse
import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from chatgpt_plan_auth import validate_tokens

from chatgpt_plan import API_BASE, PLAN_SCOPE, TOKEN_URL, fetch_models, load_credentials, save_credentials


def login(output, no_browser=False):
    host_file = output.with_suffix(".host-id")
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not host_file.exists():
        host_file.write_text("urn:uuid:" + str(uuid.uuid4()), encoding="utf-8")
    host_id = host_file.read_text(encoding="utf-8").strip()
    try:
        prior = load_credentials(output)
    except RuntimeError:
        prior = None
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    done = threading.Event()
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Callback URLs contain one-use authorization codes.

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            if parsed.path != "/auth/callback":
                self.send_error(404)
                return
            if not hmac.compare_digest(params.get("state", [""])[0], state):
                self.send_error(400, "Invalid OAuth state")
                return
            try:
                if params.get("error"):
                    raise ValueError("OAuth authorization declined")
                issued = params.get("client_id", [prior["client_id"] if prior else ""])[0]
                if not issued or issued == "dynamic_agent_client" or (prior and issued != prior["client_id"]):
                    raise ValueError("Invalid OAuth client")
                response = httpx.post(TOKEN_URL, data={
                    "grant_type": "authorization_code", "client_id": issued,
                    "code": params.get("code", [""])[0], "code_verifier": verifier,
                    "redirect_uri": redirect_uri, "resource": API_BASE,
                }, timeout=30)
                if response.status_code >= 400:
                    raise ValueError(f"OAuth exchange failed (HTTP {response.status_code})")
                tokens = response.json()
                identity, scopes = validate_tokens(tokens, issued, nonce, prior)
                models = fetch_models(tokens["access_token"])
                if not models:
                    raise ValueError("No ChatGPT plan models available")
                selected = prior.get("model") if prior else None
                if selected not in [m["slug"] for m in models]:
                    selected = models[0]["slug"]
                credential = {"client_id": issued, "ext_agent_host_id": host_id,
                              "subject": identity["sub"], "email": identity.get("email", ""),
                              "issuer": identity["iss"], "scopes": scopes, "models": models,
                              "model": selected, "expires_at": time.time() + int(tokens.get("expires_in", 3600))}
                credential.update({k: tokens[k] for k in ("id_token", "access_token", "refresh_token")})
                save_credentials(credential, output)
                result.update(ok=True, email=credential["email"], models=models, model=selected)
                message = "Fanxin ChatGPT authorization complete. You can close this tab."
                self.send_response(200)
            except Exception as error:
                # Do not print token responses, callback query strings, or JWTs.
                result.update(ok=False, error=type(error).__name__)
                message = "Fanxin authorization failed. Please retry or check ChatGPT plan permissions."
                self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(message.encode())
            done.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Callback)
    redirect_uri = f"http://127.0.0.1:{server.server_port}/auth/callback"
    params = {"client_id": prior["client_id"] if prior else "dynamic_agent_client",
              "ext_agent_host_id": host_id, "response_type": "code", "redirect_uri": redirect_uri,
              "scope": "openid profile email offline_access resource.invoke " + PLAN_SCOPE,
              "resource": API_BASE, "state": state, "nonce": nonce,
              "code_challenge_method": "S256", "code_challenge": challenge}
    if not prior:
        params["agent_name_hint"] = "Fanxin"
    authorize_url = "https://auth.openai.com/api/accounts/authorize?" + urllib.parse.urlencode(params)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(json.dumps({"authorize_url": authorize_url, "output": str(output)}, ensure_ascii=False), flush=True)
    if not no_browser:
        webbrowser.open(authorize_url)
    try:
        if not done.wait(600):
            raise RuntimeError("OAuth login timed out")
    finally:
        server.shutdown()
        server.server_close()
    print(json.dumps(result, ensure_ascii=False), flush=True)
    if not result.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    login(args.output, args.no_browser)
