"""Subscriptions and API balances (docs/bot-design.md section 10).

GET /api/subscriptions returns every subscription the user may see in one shape, whatever is behind it:
    {"items": [{"machine": {"id", "name", "online"}, "harness", "name", "installed", "login", "plan",
                "account", "note", "windows": [{"label", "used_percent", "resets_at"}], "bots": [...],
                "checked_at"}], "machines": {id: {"online", "error", "checked_at"}}, "updated_at": ms}
`login` is "signed_in", "signed_out" or "unknown" (with `note` saying why).

Each subscription is read where it lives: ChatGPT and Antigravity on this server by their own readers, and
each paired computer's Agents (Claude Code, Codex, Antigravity...) by that computer's client (HAPI
agent-quotas). Computer readings are kept for MACHINE_TTL and re-read in the background, so a page opens on
the last reading; ?refresh=1 (administrators) waits for a fresh one.

GET /api/balances returns the API balances, probed here at most once per TTL per Provider; the Key never
leaves the Gateway.

Visibility: administrators see everything; other users see only the subscriptions on machines and Agents
they may use, the server subscriptions whose models they may use, only their own Bots, never account e-mails.
"""
import asyncio
import hashlib
import json
import time
import urllib.parse

import httpx

BALANCE_TTL = 300          # seconds between probes of one Provider
REFRESH_MIN_AGE = 60       # a manual refresh re-probes only readings older than this
PROBE_TIMEOUT = 8
MACHINE_TTL = 300         # seconds a computer's reading is shown before it is re-read in the background
MACHINE_WAIT = 25         # how long a request waits for a computer that has no reading yet
SERVER = "server"
SYSTEM = {"id": 0, "role": "admin"}   # background reads act for the Gateway itself
LOGIN = {"ok": "signed_in", "unauthenticated": "signed_out"}
LOGIN_NOTE = {"custom_provider": "这台电脑给它配置了自己的 API，没有登录订阅", "unavailable": "读不到登录状态", "error": "读取失败"}
SERVER_NAMES = {"chatgpt": "ChatGPT", "antigravity": "Antigravity"}
# Readings the computer's client takes itself (hapi_setup /cli/fanxin/subscriptions): Claude Code's own usage report,
# which knows the plan and the 5-hour / weekly limits. It replaces the HAPI reading of that Agent while it is recent.
CLIENT_TTL = 900          # a client reading older than this is not shown
CLIENT_WAIT = 20          # how long a refresh waits for the client to read again
CLAUDE_WINDOWS = {"five_hour": "5 小时", "seven_day": "每周", "seven_day_opus": "每周 · Opus", "seven_day_sonnet": "每周 · Sonnet"}


def origin_of(base_url):
    parts = urllib.parse.urlsplit((base_url or "").strip())
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme in {"http", "https"} and parts.netloc else None


def money(value):
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


async def probe_deepseek(client, origin, key):
    """DeepSeek official: GET /user/balance."""
    r = await client.get(origin + "/user/balance", headers={"Authorization": "Bearer " + key})
    if r.status_code in (401, 403):
        return {"status": "invalid_key"}
    r.raise_for_status()
    data = r.json()
    infos = data.get("balance_infos") or []
    if not infos:
        return None
    info = next((i for i in infos if i.get("currency") == "CNY"), infos[0])
    return {"status": "ok", "method": "deepseek", "balance": money(info.get("total_balance")),
            "currency": info.get("currency") or "CNY", "available": bool(data.get("is_available", True))}


async def probe_openai_billing(client, origin, key):
    """new-api / one-api: the OpenAI-style billing endpoints they serve for a token key.

    balance = hard_limit_usd - total_usage / 100 (total_usage is in cents).
    """
    headers = {"Authorization": "Bearer " + key}
    r = await client.get(origin + "/v1/dashboard/billing/subscription", headers=headers)
    if r.status_code == 404:
        r = await client.get(origin + "/dashboard/billing/subscription", headers=headers)
    if r.status_code in (401, 403):
        return {"status": "invalid_key"}
    if r.status_code != 200:
        return None
    subscription = r.json()
    limit = money(subscription.get("hard_limit_usd"))
    if limit is None:
        return None
    if limit >= 100_000_000:  # one-api reports unlimited tokens as a huge limit
        return {"status": "ok", "method": "openai-billing", "balance": None, "unlimited": True, "currency": "USD"}
    end = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 86400))
    usage = await client.get(origin + "/v1/dashboard/billing/usage", headers=headers,
                             params={"start_date": "2023-01-01", "end_date": end})
    used = money(usage.json().get("total_usage")) if usage.status_code == 200 else None
    balance = round(limit - used / 100, 4) if used is not None else limit
    return {"status": "ok", "method": "openai-billing", "balance": balance, "limit": limit, "currency": "USD"}


async def probe_sub2api(client, origin, key):
    """sub2api: GET /v1/usage with the key; `remaining` in `unit` (wallet, quota or subscription)."""
    r = await client.get(origin + "/v1/usage", headers={"Authorization": "Bearer " + key})
    if r.status_code in (401, 403):
        return {"status": "invalid_key"}
    if r.status_code != 200:
        return None
    data = r.json()
    if not isinstance(data, dict) or "mode" not in data or "isValid" not in data:
        return None
    if data.get("isValid") is False:
        return {"status": "invalid_key"}
    remaining = money(data.get("remaining"))
    result = {"status": "ok", "method": "sub2api", "currency": data.get("unit") or "USD", "plan": data.get("planName")}
    if remaining is None:
        return {**result, "balance": None, "unlimited": True}
    return {**result, "balance": remaining}


async def probe_crs(client, origin, key):
    """Claude Relay Service: POST /apiStats/api/user-stats {apiKey}; balance = cost limit - cost used."""
    r = await client.post(origin + "/apiStats/api/user-stats", json={"apiKey": key})
    if r.status_code in (401, 403):
        return {"status": "invalid_key"}
    if r.status_code != 200:
        return None
    data = r.json()
    limits = (data.get("data") or {}).get("limits") if isinstance(data, dict) and data.get("success") else None
    if not isinstance(limits, dict):
        return None
    total, used = money(limits.get("totalCostLimit")) or 0, money(limits.get("currentTotalCost")) or 0
    daily, daily_used = money(limits.get("dailyCostLimit")) or 0, money(limits.get("currentDailyCost")) or 0
    result = {"status": "ok", "method": "crs", "currency": "USD"}
    if total > 0:
        return {**result, "balance": round(total - used, 4), "limit": total}
    if daily > 0:
        return {**result, "balance": round(daily - daily_used, 4), "limit": daily, "period": "今日"}
    return {**result, "balance": None, "unlimited": True}


def dig(data, path):
    for part in path.split("."):
        if isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        elif isinstance(data, dict) and part in data:
            data = data[part]
        else:
            return None
    return data


def custom_probe(config):
    async def probe(client, origin, key):
        url = config.get("url") or ""
        target = url if url.lower().startswith(("http://", "https://")) else origin + url
        # The Key goes only to the Provider's own host.
        if origin_of(target) != origin:
            return {"status": "error", "detail": "自定义接口必须在 API 的同一地址下"}
        r = await client.get(target, headers={"Authorization": "Bearer " + key})
        if r.status_code in (401, 403):
            return {"status": "invalid_key"}
        if r.status_code != 200:
            return {"status": "error", "detail": f"接口返回 {r.status_code}"}
        balance = money(dig(r.json(), config.get("path") or ""))
        if balance is None:
            return {"status": "error", "detail": "在返回内容里找不到余额字段"}
        return {"status": "ok", "method": "custom", "balance": balance, "currency": config.get("currency") or ""}
    return probe


PROBES = {"deepseek": probe_deepseek, "openai-billing": probe_openai_billing, "sub2api": probe_sub2api, "crs": probe_crs}


def balance_settings(row):
    keys = row.keys() if hasattr(row, "keys") else row
    method = row["balance_method"] if "balance_method" in keys else "auto"
    try:
        config = json.loads(row["balance_config"] or "{}") if "balance_config" in keys else {}
    except ValueError:
        config = {}
    return method or "auto", config if isinstance(config, dict) else {}


async def probe_balance(row):
    """Read the balance the way the Provider is set to (TODO 10a).

    "auto" tries DeepSeek (on its own domain), new-api / one-api billing, sub2api and CRS in
    turn; "unsupported" when none answers. "none" never sends a request.
    """
    origin = origin_of(row["base_url"])
    key = row["api_key"] or ""
    method, config = balance_settings(row)
    if method == "none":
        return {"status": "off"}
    if not origin or not key:
        return {"status": "unsupported"}
    if method == "custom":
        probes = [custom_probe(config)]
    elif method in PROBES:
        probes = [PROBES[method]]
    else:
        probes = ([probe_deepseek] if "deepseek.com" in origin else []) + [probe_openai_billing, probe_sub2api, probe_crs]
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT, trust_env=False, follow_redirects=False) as client:
        for probe in probes:
            try:
                result = await probe(client, origin, key)
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
                continue
            if result:
                return result
    if method != "auto":
        # A method chosen by hand that does not answer is a failure, not "unsupported".
        return {"status": "error", "detail": "余额接口没有正常返回"}
    return {"status": "unsupported"}


class Quota:
    def __init__(self, g, bridge, bots):
        self.g = g
        self.bridge = bridge
        self.bots = bots
        self.balances = {}        # provider id -> {"at", "key", "result"}
        self.locks = {}
        self.machines = {}        # device id -> {"at", "accounts", "error"}
        self.reads = {}           # device id -> the running read

    @staticmethod
    def key_fingerprint(row):
        method, config = balance_settings(row)
        return hashlib.sha256(f"{row['base_url']}|{row['api_key']}|{method}|{json.dumps(config, sort_keys=True)}".encode()).hexdigest()

    async def balance(self, row, refresh=False):
        pid = row["id"]
        fingerprint = self.key_fingerprint(row)
        cached = self.balances.get(pid)
        age = time.time() - cached["at"] if cached else None
        fresh = cached and cached["key"] == fingerprint and (age < (REFRESH_MIN_AGE if refresh else BALANCE_TTL))
        if fresh:
            return cached["result"], cached["at"]
        lock = self.locks.setdefault(pid, asyncio.Lock())
        if lock.locked() and cached and cached["key"] == fingerprint:
            return cached["result"], cached["at"]  # A probe is already running; show the last reading.
        async with lock:
            result = await probe_balance(row)
            self.balances[pid] = {"at": time.time(), "key": fingerprint, "result": result}
            return result, self.balances[pid]["at"]

    async def balances_payload(self, user, refresh=False):
        with self.g.db() as conn:
            rows = conn.execute("SELECT * FROM provider_configs WHERE enabled=1 ORDER BY name COLLATE NOCASE").fetchall()
        rows = [r for r in rows if self.bots.provider_allowed(user, "custom:" + r["id"])]
        results = await asyncio.gather(*(self.balance(r, refresh) for r in rows), return_exceptions=True)
        apis = []
        for row, result in zip(rows, results):
            reading, at = result if isinstance(result, tuple) else ({"status": "error"}, time.time())
            apis.append({"id": "custom:" + row["id"], "name": row["name"], **reading, "checked_at": int(at * 1000)})
        return {"apis": apis, "updated_at": int(time.time() * 1000)}

    # ------------------------------------------------------------ subscriptions

    def visible_server(self, user, harness):
        # Shown when this server offers the subscription's models and the user may use one.
        return user["role"] == "admin" or any(self.bots.model_allowed(user, m) for m in self.bots.server_models(harness))

    async def server_reading(self, harness, refresh):
        """ChatGPT and Antigravity on this server, read by their own readers (which cache)."""
        if harness == "chatgpt":
            status = await self.g.fetch_subscription_status(refresh)
            windows = [{"label": "用量", "used_percent": status.get("used_percent"), "resets_at": status.get("reset_at")}] \
                if status.get("quota_available") else []
            plan = None
        else:
            status = await self.g.antigravity_chat.quota_status(refresh)
            windows = [{"label": b.get("label"), "used_percent": b.get("usedPercent"), "resets_at": b.get("resetsAt")}
                       for b in status.get("buckets") or []]
            plan = status.get("plan")
        ok = status.get("connection_status") == "connected"
        return {"harness": harness, "installed": True, "login": "signed_in" if ok else "unknown", "plan": plan, "account": None,
                "note": None if ok else status.get("detail") or "没有登录或已过期", "windows": windows,
                "checked_at": int((status.get("checked_at") or time.time()) * 1000)}

    @staticmethod
    def accounts(data):
        """The computer client's answer, in the shared shape."""
        result = []
        for account in data.get("accounts") or []:
            if not isinstance(account, dict) or not isinstance(account.get("agent"), str):
                continue
            status = account.get("status")
            result.append({"harness": account["agent"], "installed": bool(account.get("available")),
                           "login": LOGIN.get(status, "unknown"), "plan": account.get("planLabel"),
                           "account": account.get("accountLabel"),
                           "note": account.get("note") or LOGIN_NOTE.get(status) if status not in LOGIN else account.get("note"),
                           "windows": [{"label": b.get("label"), "used_percent": b.get("usedPercent"), "resets_at": b.get("resetsAt")}
                                       for b in account.get("buckets") or [] if isinstance(b, dict)]})
        return result

    async def read_machine(self, device):
        previous = self.machines.get(device["id"])
        try:
            data = await self.bots.hapi(SYSTEM, device, "GET", f"machines/{device['machine_id']}/agent-quotas", {"refresh": "true"})
            entry = {"at": time.time(), "accounts": self.accounts(data), "error": None}
        except Exception as error:  # An unreachable computer keeps its last reading, marked with why.
            detail = getattr(error, "detail", None) or str(error) or "读取失败"
            entry = {"at": time.time(), "accounts": previous["accounts"] if previous else [], "error": str(detail)}
        self.machines[device["id"]] = entry
        return entry

    async def machine_reading(self, device, refresh=False):
        """The last reading of a computer; re-read in the background when it is old, waited for when asked."""
        cached = self.machines.get(device["id"])
        if not self.bots.device_online(device):
            return cached
        if cached and not refresh and time.time() - cached["at"] < MACHINE_TTL:
            return cached
        task = self.reads.get(device["id"])
        if task is None or task.done():
            task = self.reads[device["id"]] = asyncio.ensure_future(self.read_machine(device))
        if cached and not refresh:
            return cached
        try:
            return await asyncio.wait_for(asyncio.shield(task), MACHINE_WAIT)
        except asyncio.TimeoutError:
            return cached or {"at": time.time(), "accounts": [], "error": "这台电脑没有及时回应"}

    def bots_by_harness(self, user):
        with self.g.db() as conn:
            rows = conn.execute("""SELECT id, name, avatar_color, owner_id, device_id, harness, auth_type FROM bots
                WHERE archived=0 AND runtime='harness' ORDER BY pinned DESC, name COLLATE NOCASE""").fetchall()
        grouped = {}
        for r in rows:
            if user["role"] != "admin" and r["owner_id"] != user["id"]:
                continue
            grouped.setdefault((r["device_id"], r["harness"]), []).append(
                {"id": r["id"], "name": r["name"], "avatar_color": r["avatar_color"], "auth_type": r["auth_type"]})
        return grouped

    def client_readings(self, device_ids):
        """{device: {harness: (payload, read_at)}} of the recent readings the computers' clients took themselves."""
        if not device_ids:
            return {}
        with self.bridge.db() as c:
            rows = c.execute(f"SELECT device, harness, payload, read_at FROM subscription_readings WHERE read_at>? AND device IN ({','.join('?' * len(device_ids))})",
                             (int(time.time()) - CLIENT_TTL, *device_ids)).fetchall()
        found = {}
        for r in rows:
            try:
                found.setdefault(r["device"], {})[r["harness"]] = (json.loads(r["payload"]), r["read_at"])
            except ValueError:
                continue
        return found

    @staticmethod
    def with_client_reading(accounts, readings):
        """The computer's accounts, with Claude Code taken from its own usage report when there is a recent one."""
        reading = readings.get("claude")
        if not reading:
            return accounts
        payload, read_at = reading
        usage = payload.get("reading")
        hapi = next((a for a in accounts if a["harness"] == "claude"), None)
        if usage is None:  # The client could not read it (signed out, not installed...): keep HAPI's, say why.
            if hapi and "no plan usage limits" in (payload.get("error") or ""):
                # Claude Code itself says this login has no subscription (not signed in, or only an API key).
                return [{**a, "login": "signed_out", "plan": None, "note": "这台电脑上的 Claude Code 没有登录订阅", "read_at": read_at}
                        if a is hapi else a for a in accounts]
            if hapi and hapi["login"] != "signed_in" and payload.get("error"):
                return [{**a, "note": payload["error"]} if a is hapi else a for a in accounts]
            return accounts
        plan = usage.get("subscription_type")
        claude = {"harness": "claude", "installed": True, "login": "signed_in", "plan": plan.capitalize() if isinstance(plan, str) else None,
                  "account": hapi["account"] if hapi else None, "note": None, "read_at": read_at,
                  "windows": [{"label": label, "used_percent": usage[key]["utilization"], "resets_at": usage[key]["resets_at"]}
                              for key, label in CLAUDE_WINDOWS.items() if isinstance(usage.get(key), dict)]}
        return [claude if a is hapi else a for a in accounts] + ([] if hapi else [claude])

    async def fresh_client_readings(self, devices):
        """Ask the online computers to read their subscriptions now and wait (a while) for them to answer."""
        if not hasattr(self.bridge, "subscriptions_wanted"):
            self.bridge.subscriptions_wanted = {}
        asked = time.time()
        online = [d["id"] for d in devices if self.bots.device_online(d)]
        for device_id in online:
            self.bridge.subscriptions_wanted[device_id] = asked
        deadline = asked + CLIENT_WAIT
        while online and time.time() < deadline:
            await asyncio.sleep(1)
            online = [d for d in online if d in self.bridge.subscriptions_wanted]

    async def subscriptions(self, user, refresh=False, machine=None):
        admin = user["role"] == "admin"
        refresh = refresh and admin
        with self.bridge.db() as c:
            devices = [dict(d) for d in c.execute("SELECT * FROM devices WHERE revoked=0 AND access='execute' ORDER BY name COLLATE NOCASE")]
        devices = [d for d in devices if (machine is None or d["id"] == machine) and self.bots.can_use_machine(user, d["id"])]
        server_harnesses = [h for h in SERVER_NAMES if machine in (None, SERVER) and self.visible_server(user, h)]
        results = await asyncio.gather(*(self.server_reading(h, refresh) for h in server_harnesses),
                                       *(self.machine_reading(d, refresh) for d in devices),
                                       *([self.fresh_client_readings(devices)] if refresh and devices else []), return_exceptions=True)
        readings = self.client_readings([d["id"] for d in devices])
        bots = self.bots_by_harness(user)
        items, machines = [], {}

        def add(where, reading):
            bot_list = bots.get((where["id"], reading["harness"]), [])
            items.append({"machine": where, "name": HARNESS_NAMES.get(reading["harness"], reading["harness"]),
                          **reading, "account": reading["account"] if admin else None, "bots": bot_list})

        server = {"id": SERVER, "name": self.bridge.server_name(), "online": True}
        for harness, result in zip(server_harnesses, results):
            add(server, result if isinstance(result, dict) else
                {"harness": harness, "installed": True, "login": "unknown", "plan": None, "account": None,
                 "note": "读取失败", "windows": [], "checked_at": int(time.time() * 1000)})
        for device, entry in zip(devices, results[len(server_harnesses):]):
            online = self.bots.device_online(device)
            where = {"id": device["id"], "name": device["name"], "online": online}
            entry = entry if isinstance(entry, dict) else None
            machines[device["id"]] = {"online": online, "error": entry and entry["error"],
                                      "checked_at": int(entry["at"] * 1000) if entry else None}
            for account in self.with_client_reading((entry or {}).get("accounts") or [], readings.get(device["id"], {})):
                if admin or self.bots.can_use_machine(user, device["id"], account["harness"]):
                    at = account.pop("read_at", None) or (entry["at"] if entry else time.time())
                    add(where, {**account, "checked_at": int(at * 1000)})
        return {"items": items, "machines": machines, "updated_at": int(time.time() * 1000)}


HARNESS_NAMES = {"claude": "Claude Code", "codex": "Codex", "agy": "Antigravity", **SERVER_NAMES}
