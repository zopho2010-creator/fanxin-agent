"""Host pairing: the browser approves access; only the requesting host receives credentials."""
import base64
import hashlib
import hmac
import json
import logging
import ntpath
import re
import secrets
import time
import uuid
import zipfile
from functools import lru_cache
from pathlib import Path

def public_origin(request):
    """The address clients use to reach this Gateway: FANXIN_PUBLIC_URL when set, else the request's own origin
    (run uvicorn with --proxy-headers behind a TLS proxy such as Caddy or a tunnel)."""
    import os
    configured = os.getenv('FANXIN_PUBLIC_URL', '').strip().rstrip('/')
    return configured or str(request.base_url).rstrip('/')


from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse


@lru_cache(maxsize=2)
def client_files(path, release):
    with zipfile.ZipFile(path) as archive:
        raw = archive.read('manifest.json')
        manifest = {entry['File']: entry['Hash'].lower() for entry in json.loads(raw)}
        manifest['manifest.json'] = hashlib.sha256(raw).hexdigest()
        if len(manifest) > 64 or sorted(archive.namelist()) != sorted(manifest):
            raise ValueError('Client archive and manifest differ')
        if (len({name.lower() for name in manifest}) != len(manifest)
                or any(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,100}', name)
                       or not re.fullmatch(r'[0-9a-f]{64}', digest) for name, digest in manifest.items())):
            raise ValueError('Invalid client manifest')
        return tuple((name, digest, archive.getinfo(name).file_size) for name, digest in manifest.items())


CHOOSABLE_AGENTS = ('codex', 'claude')
VERSION_PATTERN = r'\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?'


def valid_executable_path(path):
    # A program on a local drive: Windows (C:\...\codex.exe) or POSIX (/usr/local/bin/codex), never a network path.
    if not isinstance(path, str) or not 2 <= len(path) <= 1024 or any(ord(ch) < 32 for ch in path):
        return False
    if re.fullmatch(r'[A-Za-z]:[\\/][^<>|"?*]+\.(?:exe|cmd|bat)', path, re.IGNORECASE):
        return True
    return path.startswith('/') and not path.startswith('//') and '\\' not in path and not path.endswith('/')


def local_absolute_path(path):
    """A local absolute directory path on Windows (C:\\...) or POSIX (/...), never a network share."""
    return isinstance(path, str) and (re.match(r'^[A-Za-z]:[\\/]', path) is not None or path.startswith('/') and not path.startswith('//'))


def validate_candidates(candidates):
    """The copies of one Agent the host found; a person picks one of exactly these."""
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= 6:
        raise HTTPException(422, 'Invalid Agent candidates')
    result, seen = [], set()
    for item in candidates:
        if (not isinstance(item, dict) or set(item) != {'path', 'version', 'version_status'} or not valid_executable_path(item['path'])
                or not isinstance(item['version'], str) or len(item['version']) > 64 or item['version'] and not re.fullmatch(VERSION_PATTERN, item['version'])
                or item['version_status'] not in {'ok', 'unknown', 'timeout', 'missing', 'failed'} or item['path'].casefold() in seen):
            raise HTTPException(422, 'Invalid Agent candidate')
        seen.add(item['path'].casefold())
        result.append({'path': item['path'], 'version': item['version'], 'version_status': item['version_status']})
    return result


# Subscription readings a computer's client takes itself (client protocol 11): Claude Code's own usage report, read
# every few minutes by Claude-Usage.cjs. Only percentages, reset times and the plan name are accepted.
SUBSCRIPTION_PROTOCOL = 11
SUBSCRIPTION_HARNESSES = ('claude',)
CLAUDE_USAGE_WINDOWS = ('five_hour', 'seven_day', 'seven_day_opus', 'seven_day_sonnet')


def validate_claude_usage(entries):
    """Only utilisation percentages and reset times from Claude Code's own usage report are accepted."""
    if not isinstance(entries, dict) or not set(entries) <= {*CLAUDE_USAGE_WINDOWS, 'subscription_type'}:
        raise HTTPException(422, 'Invalid Claude usage result')
    result = {}
    for name in CLAUDE_USAGE_WINDOWS:
        window = entries.get(name)
        if window is None:
            result[name] = None
            continue
        if (not isinstance(window, dict) or set(window) != {'utilization', 'resets_at'}
                or type(window['utilization']) is not int or not 0 <= window['utilization'] <= 100
                or window['resets_at'] is not None and (type(window['resets_at']) is not int or not 0 < window['resets_at'] < 4_102_444_800)):
            raise HTTPException(422, 'Invalid Claude usage window')
        result[name] = {'utilization': window['utilization'], 'resets_at': window['resets_at']}
    plan = entries.get('subscription_type')
    if plan is not None and (not isinstance(plan, str) or len(plan) > 40 or any(ord(ch) < 32 for ch in plan)):
        raise HTTPException(422, 'Invalid Claude plan')
    result['subscription_type'] = plan
    return result


# Signing an Agent's CLI in from Fanxin (client protocol 9): the machine runs the unmodified CLI's own sign-in and
# reports its link; the code the person pastes is handed to that machine once and never stored.
LOGIN_AGENTS = {'claude': 'Claude Code', 'codex': 'Codex', 'agy': 'Antigravity'}
LOGIN_PASTE = {'claude', 'agy'}          # the CLI waits for a code (Antigravity: or the address it ended on)
LOGIN_PROTOCOL = 9
LOGIN_WINDOW = 11 * 60                   # the client gives up after 10 minutes
LOGIN_ERRORS = {
    'not-installed': '这台电脑上没有找到这个程序',
    'start-failed': '登录命令没能在这台电脑上启动',
    'expired': '登录超时或代码已过期，请重新开始',
    'device-auth-disabled': '这个 ChatGPT 账号没有开启设备码登录：在 ChatGPT 的设置 → 安全里打开“设备码登录”后重试',
    'update-cli': '这台电脑上的 Codex 版本太旧，不支持设备码登录，请先更新 Codex',
    'invalid-code': '代码不对或已失效，请重新开始',
    'not-finished': '登录没有完成，请重新开始',
    'cancelled': '已取消',
}
# action id -> {'link', 'user_code', 'code' (pasted, not yet handed over), 'code_sent', 'at'}; memory only.
LOGINS = {}


def login_link_ok(agent, link):
    """The provider's own sign-in page: https on its host, no login or port in the address."""
    if not isinstance(link, str) or not 12 <= len(link) <= 8192 or not re.fullmatch(r'https://[^\s#]+', link):
        return False
    match = re.fullmatch(r'https://([^/?:@]+)(/[^?]*)?(\?.*)?', link)
    if not match:
        return False
    host, path, query = match[1].lower(), match[2] or '/', match[3]
    if agent == 'claude':
        return re.search(r'(^|\.)(claude\.ai|claude\.com|anthropic\.com)$', host) is not None
    if agent == 'codex':
        return host == 'auth.openai.com' and re.fullmatch(r'/codex/device/?', path) is not None and not query
    return agent == 'agy' and host == 'accounts.google.com'


def prune_logins():
    for key in [k for k, v in LOGINS.items() if v['at'] < time.time() - LOGIN_WINDOW]:
        LOGINS.pop(key, None)


# Browsing a machine's folders to pick one (client protocol 11): only folder names, never file contents. Like every
# other job for the machine they are rows in agent_actions ('list-folders', 'make-folder'), reported through
# /cli/fanxin/manager, and removed after FOLDER_KEEP seconds.
FOLDER_PROTOCOL = 11
HOME_FOLDER_PROTOCOL = 10   # since when the client reports its Fanxin folder
FOLDER_WINDOW = 120
FOLDER_KEEP = 600
FOLDER_ACTIONS = ('list-folders', 'make-folder')
FOLDER_ERRORS = {
    'not-found': '找不到这个文件夹，可能已被移动或删除',
    'denied': '这台电脑不允许读取这个文件夹',
    'protected': '这是受保护的文件夹，不能在这里使用',
    'exists': '已经有同名的文件夹',
    'invalid': '文件夹名称不能用',
    'failed': '这台电脑没能完成操作',
}
FOLDER_NAME = re.compile(r'[^\\/:*?"<>|\x00-\x1f]{1,80}')


def folder_name_ok(name):
    return (isinstance(name, str) and FOLDER_NAME.fullmatch(name) is not None and name.strip() == name
            and not name.endswith('.') and name not in {'.', '..'})


def folder_result(action, result):
    """A listing or a created folder as the machine reported it, checked before anyone sees it."""
    if action == 'make-folder':
        if not isinstance(result, dict) or set(result) != {'path'} or not local_absolute_path(result['path']) or len(result['path']) > 4096:
            raise HTTPException(422, 'Invalid folder result')
        return {'path': result['path']}
    if (not isinstance(result, dict) or not {'path', 'parent', 'entries'} <= set(result) <= {'path', 'parent', 'entries', 'home'}
            or not isinstance(result['entries'], list) or len(result['entries']) > 500):
        raise HTTPException(422, 'Invalid folder listing')
    for key in ('path', 'parent', 'home'):
        value = result.get(key)
        if value is not None and (not local_absolute_path(value) or len(value) > 4096 or any(ord(ch) < 32 for ch in value)):
            raise HTTPException(422, 'Invalid folder listing')
    entries = []
    for entry in result['entries']:
        if (not isinstance(entry, dict) or not {'name', 'path'} <= set(entry) <= {'name', 'path', 'git', 'branch', 'blocked', 'drive'}
                or not isinstance(entry['name'], str) or not 1 <= len(entry['name']) <= 255 or any(ord(ch) < 32 for ch in entry['name'])
                or not local_absolute_path(entry['path']) or len(entry['path']) > 4096 or any(ord(ch) < 32 for ch in entry['path'])
                or type(entry.get('git', False)) is not bool or type(entry.get('drive', False)) is not bool
                or entry.get('branch') is not None and (not isinstance(entry['branch'], str) or len(entry['branch']) > 200 or any(ord(ch) < 32 for ch in entry['branch']))
                or entry.get('blocked') not in {None, 'protected', 'parent', 'root'}):
            raise HTTPException(422, 'Invalid folder entry')
        entries.append({k: entry[k] for k in ('name', 'path', 'git', 'branch', 'blocked', 'drive') if k in entry})
    return {'path': result['path'], 'parent': result['parent'], 'home': result.get('home'), 'entries': entries}


def install(router, bridge):
    from hapi_bridge import AGENTS, FILE_HISTORY_AGENTS, FILE_HISTORY_PROTOCOL, HISTORY_AGENTS, HISTORY_ID, SCAN_AGENTS, SCRIPTS_PROTOCOL, client_package, client_scripts, digest, fingerprint, normalized_path, register_workspace, validate_roots

    with bridge.db() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS host_pairings (
                secret_hash TEXT PRIMARY KEY, code_hash TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL, expires INTEGER NOT NULL, owner INTEGER,
                access TEXT, device TEXT, state TEXT NOT NULL DEFAULT 'pending', last_poll INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS setup_limits (
                key TEXT PRIMARY KEY, window INTEGER NOT NULL, count INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS agent_actions (
                id TEXT PRIMARY KEY, device TEXT NOT NULL, agent TEXT NOT NULL,
                action TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL,
                detail TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS agent_scans (
                device TEXT PRIMARY KEY, payload TEXT NOT NULL, scanned_at INTEGER NOT NULL);
            DROP TABLE IF EXISTS claude_usage;
            CREATE TABLE IF NOT EXISTS subscription_readings (
                device TEXT NOT NULL, harness TEXT NOT NULL, payload TEXT NOT NULL, read_at INTEGER NOT NULL,
                PRIMARY KEY (device, harness));
            CREATE TABLE IF NOT EXISTS agent_paths (
                device TEXT NOT NULL, agent TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY (device, agent));
        """)
        if 'params' not in {r[1] for r in c.execute('PRAGMA table_info(agent_actions)')}:
            c.execute("ALTER TABLE agent_actions ADD COLUMN params TEXT NOT NULL DEFAULT ''")

    def result(data, status=200):
        return JSONResponse(data, status_code=status, headers={"Cache-Control": "private, no-store"})

    def selected_paths(device_id):
        with bridge.db() as c:
            return {row['agent']: row['path'] for row in c.execute('SELECT agent,path FROM agent_paths WHERE device=? ORDER BY agent', (device_id,))}

    def limit(request, kind, maximum):
        key = digest(kind + ':' + (request.client.host if request.client else 'unknown'))
        now = int(time.time())
        with bridge.db() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("DELETE FROM setup_limits WHERE window<?", (now - 600,))
            c.execute('DELETE FROM devices WHERE last_seen IS NULL AND id IN (SELECT device FROM host_pairings WHERE expires<?)', (now,))
            c.execute("DELETE FROM host_pairings WHERE expires<?", (now,))
            c.execute("INSERT INTO setup_limits VALUES(?,?,1) ON CONFLICT(key) DO UPDATE SET count=count+1", (key, now))
            count = c.execute("SELECT count FROM setup_limits WHERE key=?", (key,)).fetchone()[0]
        if count > maximum:
            raise HTTPException(429, "请求过于频繁，请稍后重试")

    def code_hash(value):
        value = str(value).replace('-', '').upper()
        if len(value) != 8 or any(ch not in 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789' for ch in value):
            raise HTTPException(404, "配对码无效或已过期")
        return digest(value)

    @router.get('/api/hapi/setup')
    async def setup(request: Request):
        path, package = client_package()
        package['url'] = '/downloads/fanxin/windows-x64'
        if package['available']:
            package['files'] = [{'name': name, 'sha256': digest, 'bytes': size}
                                for name, digest, size in client_files(path, package['sha256'])]
        return result({'client': package, 'installer': '/install.ps1', 'agents': AGENTS})

    @router.get('/downloads/fanxin/windows-x64')
    async def package_download(file: str | None = None, release: str | None = None):
        path, package = client_package()
        if not package['available']:
            raise HTTPException(503, '安装包暂不可用，请稍后重试')
        if file is not None:
            if release != package['sha256']:
                raise HTTPException(409, '客户端版本已变化，请重新运行安装命令')
            files = dict((name, size) for name, _, size in client_files(path, release))
            if file not in files:
                raise HTTPException(404, '安装包中没有此文件')

            def content():
                with zipfile.ZipFile(path) as archive, archive.open(file) as stream:
                    yield from iter(lambda: stream.read(128 * 1024), b'')

            return StreamingResponse(content(), media_type='application/octet-stream',
                                     headers={'Cache-Control': 'no-store', 'Content-Length': str(files[file])})
        return FileResponse(path, filename=package['filename'], headers={'Cache-Control': 'no-store'})

    @router.get('/install.ps1')
    async def installer(request: Request):
        path = Path(__file__).resolve().parent.parent / 'deploy/hapi/Install-Fanxin.ps1'
        text = path.read_text(encoding='utf-8').replace('__FANXIN_URL__', public_origin(request))
        return Response(text, media_type='text/plain', headers={'Cache-Control': 'no-store'})

    @router.get('/cli/fanxin/client-scripts')
    async def client_script_files(request: Request):
        """The client's scripts for a page-started update, with their hashes; the client checks every file and the
        version before it replaces anything."""
        bridge.credential(request.headers.get('authorization', '').removeprefix('Bearer '))
        version, files = client_scripts()
        return result({'version': version, 'files': [{'name': f['name'], 'sha256': f['sha256'],
                                                      'data': base64.b64encode(f['data']).decode()} for f in files]})

    @router.post('/cli/fanxin/pair')
    async def pair(request: Request):
        bridge.ready()
        limit(request, 'pair', 20)
        body = await bridge.body(request)
        name = body.get('name')
        if set(body) != {'name'} or not isinstance(name, str) or not 1 <= len(name.strip()) <= 64:
            raise HTTPException(422, '需要此电脑的名称')
        secret = secrets.token_urlsafe(32)
        code = ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(8))
        with bridge.db() as c:
            c.execute('INSERT INTO host_pairings(secret_hash,code_hash,name,expires) VALUES(?,?,?,?)',
                      (digest(secret), digest(code), name.strip(), int(time.time()) + 600))
        formatted = code[:4] + '-' + code[4:]
        return result({'device_code': secret, 'user_code': formatted, 'expires_in': 600, 'interval': 5,
                       'verification_uri': public_origin(request) + '/machines?pair=' + formatted})

    @router.get('/api/hapi/pair/{code}')
    async def pairing_details(code: str, request: Request):
        bridge.admin(request)
        limit(request, 'lookup', 60)
        with bridge.db() as c:
            row = c.execute("SELECT name,expires,state FROM host_pairings WHERE code_hash=? AND expires>? AND state='pending'",
                            (code_hash(code), int(time.time()))).fetchone()
        if not row:
            raise HTTPException(404, '配对码无效、已使用或已过期')
        return result(dict(row))

    @router.post('/api/hapi/pair/{code}')
    async def approve(code: str, request: Request):
        user = bridge.admin(request, True)
        limit(request, 'approve', 30)
        body = await bridge.body(request)
        if set(body) != {'name', 'access'} or not isinstance(body['access'], str) or body['access'] not in {'status', 'history', 'execute'} or not isinstance(body['name'], str) or not 1 <= len(body['name'].strip()) <= 64:
            raise HTTPException(422, '请确认主机名称及权限')
        with bridge.db() as c:
            changed = c.execute("UPDATE host_pairings SET name=?,owner=?,access=?,device=?,state='approved' WHERE code_hash=? AND state='pending' AND expires>?",
                                (body['name'].strip(), user['id'], body['access'], str(uuid.uuid4()), code_hash(code), int(time.time()))).rowcount
        if not changed:
            raise HTTPException(409, '此配对已处理或过期，请重新发起')
        return result({'approved': True, 'detail': '已批准，等待目标电脑领取授权并连接'})

    @router.post('/cli/fanxin/pair/poll')
    async def poll(request: Request):
        limit(request, 'poll', 1200)
        body = await bridge.body(request)
        secret = body.get('device_code')
        if set(body) != {'device_code'} or not isinstance(secret, str) or len(secret) != 43:
            raise HTTPException(401, 'Invalid pairing request')
        now = int(time.time())
        with bridge.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT * FROM host_pairings WHERE secret_hash=? AND expires>?', (digest(secret), now)).fetchone()
            if not row:
                raise HTTPException(410, '配对已过期，请重新发起')
            if row['last_poll'] > now - 4:
                raise HTTPException(429, '请等待五秒后重试')
            c.execute('UPDATE host_pairings SET last_poll=? WHERE secret_hash=?', (now, digest(secret)))
            if row['state'] == 'pending':
                return result({'state': 'pending'})
            if not bridge.owner_enabled(row['owner']):
                raise HTTPException(403, '授权账号已失效')
            # Deterministic delivery permits a safe retry after a lost response, without storing the token.
            token = base64.urlsafe_b64encode(hmac.new(bridge.secret.encode(), (secret + ':' + row['device']).encode(), hashlib.sha256).digest()).decode().rstrip('=')
            existing = c.execute('SELECT revoked,credential_hash FROM devices WHERE id=?', (row['device'],)).fetchone()
            if row['state'] == 'claimed' and (not existing or existing['revoked']):
                raise HTTPException(410, '主机已删除，请重新配对')
            if existing and not hmac.compare_digest(existing['credential_hash'], digest(token)):
                raise HTTPException(410, '配对密钥已更换，请重新配对')
            if not existing:
                c.execute("INSERT INTO devices(id,owner,name,credential_hash,namespace,roots,created_at,access,workspace_protocol,agent_workspaces) VALUES(?,?,?,?,?,'[]',?,?,2,'{}')",
                          (row['device'], row['owner'], row['name'], digest(token), 'fanxin-' + row['device'], now, row['access']))
            c.execute("UPDATE host_pairings SET state='claimed' WHERE secret_hash=?", (digest(secret),))
        return result({'state': 'approved', 'enrollment': {'device_id': row['device'], 'credential': token, 'access': row['access'], 'roots': [], 'config_mode': 'existing'}})

    @router.get('/api/hapi/agents')
    async def agents(request: Request):
        bridge.admin(request)
        return result({'agents': AGENTS, 'scan_agents': SCAN_AGENTS})

    @router.post('/api/hapi/devices/{device_id}/agent-actions')
    async def agent_action(device_id: str, request: Request):
        user = bridge.admin(request, True)
        device = bridge.device(device_id, user['id'])
        return result(start_agent_action(device, await bridge.body(request)))

    def start_agent_action(device, body):
        """Queue a host action (scan, history list/import, update); shared with the Bot history endpoints."""
        device_id = device['id']
        if device['access'] != 'execute':
            raise HTTPException(403, '此主机未授权 Agent 配置')
        action, agent = body.get('action'), body.get('agent', '')
        history = action in {'list-history', 'import-history'}
        update = action == 'update-client'
        params = ''
        if update:
            if body != {'action': 'update-client'}:
                raise HTTPException(422, '更新客户端不接受其他参数')
            if device['manager_protocol'] >= SCRIPTS_PROTOCOL:
                # The Node client replaces its own scripts with the ones this server serves, then restarts itself.
                version = client_scripts()[0]
                if device['client_scripts'] == version:
                    raise HTTPException(409, '此主机的客户端已是最新版本')
                params = json.dumps({'scripts': version})
            elif device['manager_protocol'] > 8:
                raise HTTPException(409, '这台电脑的繁星客户端还不能从页面更新，请在那台电脑上重新运行安装命令（只需这一次）')
            else:  # the PowerShell manager updates from the served package
                latest = client_package()[1]
                if not latest['available']:
                    raise HTTPException(409, '新版客户端安装包暂不可用，请稍后重试')
                if not device['manager_background']:
                    raise HTTPException(409, '此主机没有以后台任务运行，请在那台电脑上重新运行安装命令来更新')
                if device['client_release'] == latest['sha256']:
                    raise HTTPException(409, '此主机的客户端已是最新版本')
                params = json.dumps({'release': latest['sha256']})
        elif history:
            project, session = body.get('project'), body.get('session')
            title = body.get('title')
            expected = {'action', 'agent', 'project'} | ({'session'} if action == 'import-history' else set()) | ({'title'} if action == 'import-history' and 'title' in body else set())
            if (set(body) != expected or not isinstance(agent, str) or agent not in HISTORY_AGENTS or not isinstance(project, str)
                    or (action == 'import-history' and not (isinstance(session, str) and re.fullmatch(HISTORY_ID, session)))
                    or ('title' in body and (not isinstance(title, str) or len(title) > 200 or any(ord(ch) < 32 for ch in title)))):
                raise HTTPException(422, '请选择支持历史会话的 Agent、已授权的目录和会话')
            bridge.project(device, project, history=True)
            params = json.dumps({'project': normalized_path(project), **({'session': session} if session else {}), **({'title': title.strip()} if title and title.strip() else {})})
        elif body != {'action': 'scan'} and not (set(body) == {'action', 'agent'} and action == 'find-workspaces'
                                                 and isinstance(agent, str) and agent in AGENTS):
            raise HTTPException(422, '请选择 Codex 或 Claude Code 扫描其工作目录')
        required = 5 if update else (FILE_HISTORY_PROTOCOL if agent in FILE_HISTORY_AGENTS else 4) if history else 3 if action == 'find-workspaces' else 2
        now = int(time.time())
        if device['manager_protocol'] < required or not device['manager_seen'] or device['manager_seen'] < now - 90:
            raise HTTPException(409, '请先更新并运行支持此操作的主机客户端')
        with bridge.db() as c:
            c.execute("UPDATE agent_actions SET state='failed' WHERE device=? AND state IN ('pending','running') AND created_at<=? AND action NOT IN ('agent-login','list-folders','make-folder')", (device_id, now - 180))
            if c.execute("SELECT 1 FROM agent_actions WHERE device=? AND state IN ('pending','running') AND action NOT IN ('agent-login','list-folders','make-folder')", (device_id,)).fetchone():
                raise HTTPException(409, '扫描正在进行，请等待结果')
            if action == 'find-workspaces' or history:
                scan = c.execute('SELECT payload FROM agent_scans WHERE device=?', (device_id,)).fetchone()
                if not scan or not any(entry['agent'] == agent and entry['found'] for entry in json.loads(scan['payload'])):
                    raise HTTPException(409, '请先扫描并确认主机已安装此 Agent')
                c.execute("DELETE FROM agent_actions WHERE device=? AND agent=? AND action=?", (device_id, agent, action))
            action_id = str(uuid.uuid4())
            c.execute('INSERT INTO agent_actions(id,device,agent,action,created_at,params) VALUES(?,?,?,?,?,?)', (action_id, device_id, agent, action, now, params))
            if action == 'find-workspaces' and agent == 'dsh':
                # The Windows discovery command understands Codex and Claude history layouts.
                # DSH can attach to any active host workspace the owner explicitly selects.
                paths = [w['path'] for w in bridge.workspaces(device, connection=c) if w['state'] == 'active']
                c.execute("UPDATE agent_actions SET state='completed',detail=? WHERE id=?", (json.dumps(paths), action_id))
                return {'id': action_id, 'state': 'completed'}
        return {'id': action_id, 'state': 'pending', 'detail': '等待主机客户端开始更新' if update else '等待主机客户端读取历史会话' if history else '等待主机客户端扫描'}

    @router.post('/api/hapi/devices/{device_id}/agent-paths')
    async def agent_path(device_id: str, request: Request):
        """Pick which installed copy of Codex or Claude Code this host runs; only a copy the host itself reported."""
        user = bridge.admin(request, True)
        device = bridge.device(device_id, user['id'])
        if device['access'] != 'execute':
            raise HTTPException(403, '此主机未授权选择 Agent 程序')
        body = await bridge.body(request)
        agent, path = body.get('agent'), body.get('path')
        if set(body) != {'agent', 'path'} or agent not in CHOOSABLE_AGENTS or path is not None and not valid_executable_path(path):
            raise HTTPException(422, '请选择 Codex 或 Claude Code，以及这台主机扫描到的程序')
        with bridge.db() as c:
            if path is None:
                c.execute('DELETE FROM agent_paths WHERE device=? AND agent=?', (device_id, agent))
            else:
                scan = c.execute('SELECT payload FROM agent_scans WHERE device=?', (device_id,)).fetchone()
                entry = next((e for e in json.loads(scan['payload']) if e['agent'] == agent), None) if scan else None
                offered = (entry or {}).get('candidates') or ([{'path': entry['path'], 'version_status': entry['version_status']}] if entry and entry.get('found') else [])
                chosen = next((item for item in offered if item['path'].casefold() == path.casefold()), None)
                if not chosen:
                    raise HTTPException(409, '这台主机最近一次扫描里没有这个程序，请先重新扫描')
                if chosen['version_status'] in {'failed', 'timeout'}:
                    raise HTTPException(409, '这个程序在主机上无法运行（版本检查没有通过）')
                c.execute('INSERT INTO agent_paths VALUES(?,?,?) ON CONFLICT(device,agent) DO UPDATE SET path=excluded.path', (device_id, agent, chosen['path']))
        return result({'selected_paths': selected_paths(device_id)})

    @router.get('/api/hapi/devices/{device_id}/agent-actions')
    async def action_list(device_id: str, request: Request):
        user = bridge.admin(request)
        bridge.device(device_id, user['id'])
        with bridge.db() as c:
            rows = [dict(r) for r in c.execute("SELECT id,agent,action,state,created_at FROM agent_actions WHERE device=? AND action='scan' ORDER BY created_at DESC,rowid DESC LIMIT 1", (device_id,))]
            scan = c.execute('SELECT payload,scanned_at FROM agent_scans WHERE device=?', (device_id,)).fetchone()
            update_row = c.execute("SELECT id,state,created_at,detail FROM agent_actions WHERE device=? AND action='update-client' ORDER BY created_at DESC,rowid DESC LIMIT 1", (device_id,)).fetchone()
        update_task = None
        if update_row:
            try:
                reason = json.loads(update_row['detail'] or '{}').get('error')
            except (ValueError, AttributeError):
                reason = None
            update_task = {'id': update_row['id'], 'state': update_row['state'], 'created_at': update_row['created_at'], 'error': reason}
        return result({'selected_paths': selected_paths(device_id), 'update': update_task, 'actions': rows, 'scan': {'agents': [{**SCAN_AGENTS[entry['agent']], **entry} for entry in json.loads(scan['payload']) if entry.get('agent') in SCAN_AGENTS], 'scanned_at': scan['scanned_at']} if scan else None})

    @router.api_route('/api/hapi/devices/{device_id}/agent-workspaces/{action_id}', methods=['GET', 'POST'])
    async def agent_workspaces(device_id: str, action_id: str, request: Request):
        saving = request.method == 'POST'
        user = bridge.admin(request, saving)
        device = bridge.device(device_id, user['id'])
        if device['access'] != 'execute':
            raise HTTPException(403, '此主机未授权 Agent 配置')
        body = await bridge.body(request) if saving else {}
        choices = body.get('selected')
        if saving and (set(body) != {'selected'} or not isinstance(choices, list) or len(choices) > 16
                       or any(type(index) is not int or index < 0 for index in choices) or len(choices) != len(set(choices))):
            raise HTTPException(422, '最多选择 16 个工作目录')
        with bridge.db() as c:
            if saving:
                c.execute('BEGIN IMMEDIATE')
            now = int(time.time())
            row = c.execute("SELECT * FROM agent_actions WHERE id=? AND device=? AND action='find-workspaces' AND created_at>?",
                            (action_id, device_id, now - 600)).fetchone()
            if not row:
                raise HTTPException(404, '工作目录扫描已过期，请重新扫描')
            state = row['state']
            if state in {'pending', 'running'} and row['created_at'] <= now - 180:
                state = 'failed'
            candidates = json.loads(row['detail']) if state == 'completed' else []
            if not saving:
                return result({'state': state, 'candidates': candidates})
            if state == 'applied':
                return result({'added': True})
            if state != 'completed' or any(index >= len(candidates) for index in choices):
                raise HTTPException(409, '扫描结果已变化，请重新读取')
            current = c.execute("SELECT * FROM devices WHERE id=? AND owner=? AND revoked=0 AND access='execute'", (device_id, user['id'])).fetchone()
            if not current or not current['machine_id'] or not current['last_seen']:
                raise HTTPException(409, '请先完成主机接入')
            assigned = json.loads(current['agent_workspaces'] or '{}')
            selected = set(assigned.get(row['agent'], []))
            existing = {entry['path_key']: entry for entry in bridge.workspaces(current, connection=c)}
            count = sum(entry['state'] != 'archived' for entry in existing.values())
            for index in choices:
                path = candidates[index]
                key = normalized_path(path)
                workspace = existing.get(key)
                if row['agent'] == 'dsh' and (not workspace or workspace['state'] != 'active'):
                    raise HTTPException(409, '工作目录状态已变化，请重新选择')
                if row['agent'] == 'dsh' and (not workspace or workspace['state'] != 'active'):
                    raise HTTPException(409, '工作目录状态已变化，请重新选择')
                if workspace and workspace['state'] != 'archived':
                    wid = workspace['id']
                else:
                    if count >= 16:
                        raise HTTPException(422, '每台主机最多添加 16 个 workspace')
                    wid = register_workspace(c, device_id, ntpath.basename(path.rstrip('/\\'))[:64], path, key, workspace)
                    count += 1
                selected.add(wid)
            assigned[row['agent']] = sorted(selected)
            # Folders belong to the machine: every Harness on it may work there (a Bot picks machine, Harness, folder).
            for other in AGENTS:
                assigned[other] = sorted(set(assigned.get(other, [])) | selected)
            c.execute('UPDATE devices SET agent_workspaces=? WHERE id=?', (json.dumps(assigned), device_id))
            c.execute("UPDATE agent_actions SET state='applied',detail='' WHERE id=?", (action_id,))
        return result({'added': True})

    @router.get('/api/hapi/devices/{device_id}/agent-history/{action_id}')
    async def agent_history(device_id: str, action_id: str, request: Request):
        user = bridge.admin(request)
        return result(history_result(bridge.device(device_id, user['id']), action_id))

    def history_result(device, action_id):
        device_id = device['id']
        if device['access'] != 'execute':
            raise HTTPException(403, '此主机未授权读取历史会话')
        with bridge.db() as c:
            now = int(time.time())
            row = c.execute("SELECT * FROM agent_actions WHERE id=? AND device=? AND action IN ('list-history','import-history') AND created_at>?",
                            (action_id, device_id, now - 600)).fetchone()
            if not row:
                raise HTTPException(404, '历史会话读取已过期，请重新读取')
            state = row['state']
            if state in {'pending', 'running'} and row['created_at'] <= now - 180:
                state = 'failed'
            data = json.loads(row['detail']) if state == 'completed' and row['detail'] else None
            reason = (json.loads(row['detail']).get('error') if state == 'failed' and row['detail'] else None)
            if row['action'] == 'list-history' and isinstance(data, list):
                known = {r['native']: r['session'] for r in c.execute("SELECT native,session FROM session_index WHERE device=? AND engine=? AND native IS NOT NULL", (device_id, row['agent']))}
                data = [{**entry, 'fanxin_session_id': known.get(entry['id'])} for entry in data]
        return {'state': state, 'error': reason, 'action': row['action'], 'agent': row['agent'], 'params': json.loads(row['params'] or '{}'),
                'sessions' if row['action'] == 'list-history' else 'imported': data}

    bridge.start_agent_action = start_agent_action
    bridge.history_result = history_result

    @router.post('/cli/fanxin/apply')
    async def apply_configuration(request: Request):
        device = bridge.credential(request.headers.get('authorization', '').removeprefix('Bearer '))
        async with bridge.lock(device['id']):
            await bridge.deletion_sessions(device)
            with bridge.db() as c:
                c.execute('UPDATE devices SET applying_until=? WHERE id=?', (int(time.time()) + 90, device['id']))
        return result({'apply': True})

    # ------------------------------------------------------------ signing an Agent's CLI in
    def login_row(device_id, action_id, connection):
        row = connection.execute("SELECT * FROM agent_actions WHERE id=? AND device=? AND action='agent-login'", (action_id, device_id)).fetchone()
        if not row:
            raise HTTPException(404, '这次登录不存在或已结束')
        return row

    def login_view(row):
        state = LOGINS.get(row['id'], {})
        error = None
        if row['state'] == 'failed':
            try:
                reason = json.loads(row['detail'] or '{}').get('error')
            except (ValueError, AttributeError):
                reason = None
            error = LOGIN_ERRORS.get(reason, LOGIN_ERRORS['not-finished'])
        expired = row['state'] in {'pending', 'running'} and row['created_at'] < time.time() - LOGIN_WINDOW
        return result({'id': row['id'], 'agent': row['agent'], 'state': 'failed' if expired else row['state'],
                       'link': state.get('link'), 'user_code': state.get('user_code'), 'needs_code': row['agent'] in LOGIN_PASTE,
                       'code_submitted': 'code' in state or bool(state.get('code_sent')),
                       'error': LOGIN_ERRORS['expired'] if expired else error})

    @router.post('/api/hapi/devices/{device_id}/login')
    async def login_start(device_id: str, request: Request):
        user = bridge.admin(request, True)
        device = bridge.device(device_id, user['id'])
        body = await bridge.body(request)
        agent = body.get('agent')
        if set(body) != {'agent'} or agent not in LOGIN_AGENTS:
            raise HTTPException(422, '请选择 Claude Code、Codex 或 Antigravity')
        if device['access'] != 'execute':
            raise HTTPException(403, '这台机器没有授权运行 Agent，不能在这里登录')
        now = int(time.time())
        if device['manager_protocol'] < LOGIN_PROTOCOL or not device['manager_seen'] or device['manager_seen'] < now - 90:
            raise HTTPException(409, '请先把这台电脑上的繁星客户端更新到最新版本，再在这里登录')
        prune_logins()
        with bridge.db() as c:
            # One sign-in per machine at a time: starting again replaces the one in progress.
            for old in c.execute("SELECT id FROM agent_actions WHERE device=? AND action='agent-login' AND state IN ('pending','running')", (device_id,)):
                LOGINS.pop(old['id'], None)
            c.execute("UPDATE agent_actions SET state='failed',detail=? WHERE device=? AND action='agent-login' AND state IN ('pending','running')",
                      (json.dumps({'error': 'cancelled'}), device_id))
            action_id = str(uuid.uuid4())
            c.execute("INSERT INTO agent_actions(id,device,agent,action,created_at,params) VALUES(?,?,?,'agent-login',?,'')", (action_id, device_id, agent, now))
            row = login_row(device_id, action_id, c)
        LOGINS[action_id] = {'at': time.time()}
        return login_view(row)

    @router.get('/api/hapi/devices/{device_id}/login/{action_id}')
    async def login_status(device_id: str, action_id: str, request: Request):
        user = bridge.admin(request)
        bridge.device(device_id, user['id'])
        with bridge.db() as c:
            return login_view(login_row(device_id, action_id, c))

    @router.post('/api/hapi/devices/{device_id}/login/{action_id}/code')
    async def login_code(device_id: str, action_id: str, request: Request):
        user = bridge.admin(request, True)
        bridge.device(device_id, user['id'])
        body = await bridge.body(request)
        code = body.get('code')
        if set(body) != {'code'} or not isinstance(code, str) or not 1 <= len(code.strip()) <= 16384 or any(ord(ch) < 32 for ch in code.strip()):
            raise HTTPException(422, '请粘贴登录页面给出的代码')
        with bridge.db() as c:
            row = login_row(device_id, action_id, c)
        state = LOGINS.get(action_id)
        if row['agent'] not in LOGIN_PASTE:
            raise HTTPException(409, 'Codex 不需要粘贴代码，在登录页面输入设备码即可')
        if row['state'] != 'running' or not state or not state.get('link'):
            raise HTTPException(409, '这次登录已经结束或还没准备好，请重新开始')
        if state.get('code_sent'):
            raise HTTPException(409, '代码已经交给电脑了，请稍候')
        state['code'] = code.strip()
        return login_view(row)

    @router.delete('/api/hapi/devices/{device_id}/login/{action_id}')
    async def login_cancel(device_id: str, action_id: str, request: Request):
        user = bridge.admin(request, True)
        bridge.device(device_id, user['id'])
        with bridge.db() as c:
            row = login_row(device_id, action_id, c)
            if row['state'] in {'pending', 'running'}:
                c.execute("UPDATE agent_actions SET state='failed',detail=? WHERE id=?", (json.dumps({'error': 'cancelled'}), action_id))
            row = login_row(device_id, action_id, c)
        LOGINS.pop(action_id, None)
        return login_view(row)

    def ensure_fanxin_workspace(c, device, home):
        """The machine's own Fanxin folder, registered once from what its client reports; it then goes through the
        same validation as any folder before the Runner may use it."""
        if c.execute("SELECT 1 FROM workspaces WHERE device=? AND kind='fanxin'", (device['id'],)).fetchone():
            return
        if not local_absolute_path(home) or len(home) > 1024 or any(ord(ch) < 32 for ch in home) or ntpath.basename(home.rstrip('/\\')) != 'Fanxin':
            return
        try:
            path = validate_roots([home])[0]
        except HTTPException:
            return
        key = normalized_path(path)
        existing = c.execute("SELECT * FROM workspaces WHERE device=? AND path_key=?", (device['id'], key)).fetchone()
        if existing and existing['state'] != 'archived':
            c.execute("UPDATE workspaces SET kind='fanxin',name='Fanxin' WHERE id=?", (existing['id'],))
            return
        wid = register_workspace(c, device['id'], 'Fanxin', path, key, existing, kind='fanxin')
        links = c.execute("SELECT agent_workspaces FROM devices WHERE id=?", (device['id'],)).fetchone()[0]
        if links is not None:
            links = json.loads(links)
            for name in AGENTS:
                links[name] = sorted(set(links.get(name, [])) | {wid})
            c.execute("UPDATE devices SET agent_workspaces=? WHERE id=?", (json.dumps(links), device['id']))

    def folder_device(device_id, request, writing):
        user = bridge.admin(request, writing)
        device = bridge.device(device_id, user['id'])
        if device['access'] != 'execute':
            raise HTTPException(403, '这台机器没有授权运行 Agent，不能浏览文件夹')
        if device['manager_protocol'] < FOLDER_PROTOCOL or not device['manager_seen'] or device['manager_seen'] < int(time.time()) - 90:
            raise HTTPException(409, '请先把这台电脑上的繁星客户端更新到最新版本')
        return device

    def queue_folder_task(device, action, path, name=None):
        now = int(time.time())
        with bridge.db() as c:
            waiting = c.execute("SELECT COUNT(*) FROM agent_actions WHERE device=? AND action IN ('list-folders','make-folder') AND state='pending' AND created_at>?",
                                (device['id'], now - FOLDER_WINDOW)).fetchone()[0]
            if waiting >= 8:
                raise HTTPException(429, '这台电脑还在处理前面的请求，请稍候')
            task_id = str(uuid.uuid4())
            c.execute("INSERT INTO agent_actions(id,device,agent,action,created_at,params) VALUES(?,?,'',?,?,?)",
                      (task_id, device['id'], action, now, json.dumps({'path': path, **({'name': name} if name else {})})))
        return {'id': task_id, 'state': 'pending'}

    @router.post('/api/hapi/devices/{device_id}/folders/list')
    async def folders_list(device_id: str, request: Request):
        device = folder_device(device_id, request, False)
        body = await bridge.body(request)
        path = body.get('path')
        if set(body) - {'path'} or path is not None and (not local_absolute_path(path) or len(path) > 4096 or any(ord(ch) < 32 for ch in path)):
            raise HTTPException(422, '请选择这台电脑上的文件夹')
        return result(queue_folder_task(device, 'list-folders', path))

    @router.post('/api/hapi/devices/{device_id}/folders/make')
    async def folders_make(device_id: str, request: Request):
        device = folder_device(device_id, request, True)
        body = await bridge.body(request)
        path, name = body.get('path'), body.get('name')
        if set(body) != {'path', 'name'} or not local_absolute_path(path) or len(path) > 4096 or any(ord(ch) < 32 for ch in path):
            raise HTTPException(422, '请选择要在哪个文件夹里新建')
        if not folder_name_ok(name):
            raise HTTPException(422, FOLDER_ERRORS['invalid'])
        return result(queue_folder_task(device, 'make-folder', path, name))

    @router.get('/api/hapi/devices/{device_id}/folders/{task_id}')
    async def folders_task(device_id: str, task_id: str, request: Request):
        user = bridge.admin(request)
        bridge.device(device_id, user['id'])
        with bridge.db() as c:
            task = c.execute("SELECT state,created_at,detail FROM agent_actions WHERE id=? AND device=? AND action IN ('list-folders','make-folder') AND created_at>?",
                             (task_id, device_id, int(time.time()) - FOLDER_WINDOW)).fetchone()
        if not task:
            raise HTTPException(404, '这次请求已经过期，请重试')
        if task['state'] in ('pending', 'running'):
            if task['created_at'] < time.time() - 30:
                return result({'state': 'failed', 'error': '这台电脑没有回应，请确认它在线后重试'})
            return result({'state': 'pending', 'result': None, 'error': None})
        detail = json.loads(task['detail'] or '{}')
        if task['state'] == 'failed':
            return result({'state': 'failed', 'result': None, 'error': FOLDER_ERRORS.get(detail.get('error'), FOLDER_ERRORS['failed'])})
        return result({'state': 'completed', 'result': detail, 'error': None})

    # When someone asks for fresh subscriptions, the machine's next manager poll tells it to read them now.
    if not hasattr(bridge, 'subscriptions_wanted'):
        bridge.subscriptions_wanted = {}

    @router.post('/cli/fanxin/subscriptions')
    async def subscription_reading(request: Request):
        device = bridge.credential(request.headers.get('authorization', '').removeprefix('Bearer '))
        body = await bridge.body(request)
        if body.get('harness') not in SUBSCRIPTION_HARNESSES:
            raise HTTPException(422, 'Unknown subscription')
        if set(body) == {'harness', 'reading'}:
            payload = {'reading': validate_claude_usage(body['reading'])}
        elif set(body) == {'harness', 'error'} and isinstance(body['error'], str) and len(body['error']) <= 200:
            payload = {'error': re.sub(r'[\x00-\x1f]', ' ', body['error']).strip()}
        else:
            raise HTTPException(422, 'Invalid subscription reading')
        with bridge.db() as c:
            c.execute('INSERT INTO subscription_readings VALUES(?,?,?,?) ON CONFLICT(device,harness) DO UPDATE SET payload=excluded.payload,read_at=excluded.read_at',
                      (device['id'], body['harness'], json.dumps(payload), int(time.time())))
        bridge.subscriptions_wanted.pop(device['id'], None)
        return result({'saved': True})

    @router.post('/cli/fanxin/login')
    async def login_link(request: Request):
        # The machine reports the sign-in link its CLI printed (and Codex's one-time code); only the provider's own page.
        device = bridge.credential(request.headers.get('authorization', '').removeprefix('Bearer '))
        body = await bridge.body(request)
        if not {'id', 'event', 'link'} <= set(body) <= {'id', 'event', 'link', 'user_code'} or body.get('event') != 'link' or not isinstance(body.get('id'), str):
            raise HTTPException(422, 'Invalid sign-in report')
        with bridge.db() as c:
            row = c.execute("SELECT * FROM agent_actions WHERE id=? AND device=? AND action='agent-login'", (body['id'], device['id'])).fetchone()
        if not row or row['state'] != 'running':
            raise HTTPException(404, 'No sign-in in progress')
        if not login_link_ok(row['agent'], body['link']):
            raise HTTPException(422, 'Not the provider sign-in page')
        user_code = body.get('user_code')
        if row['agent'] == 'codex':
            if not isinstance(user_code, str) or not re.fullmatch(r'[A-Z0-9]{4,8}-[A-Z0-9]{4,8}', user_code):
                raise HTTPException(422, 'Codex sign-in needs its one-time code')
        elif user_code is not None:
            raise HTTPException(422, 'Only Codex reports a code')
        state = LOGINS.setdefault(row['id'], {'at': time.time()})
        state.update({'link': body['link'], 'user_code': user_code})
        return result({'ok': True})

    @router.get('/cli/fanxin/manager')
    async def manager(request: Request):
        device = bridge.credential(request.headers.get('authorization', '').removeprefix('Bearer '))
        status, data = await bridge.hub(device, 'GET', '/api/sessions') if device['machine_id'] else (200, {'sessions': []})
        if status != 200 or not isinstance(data.get('sessions'), list):
            raise HTTPException(503, '无法核对任务，暂不应用配置')
        running = any(s.get('thinking') or (s.get('agentState') or {}).get('requests') for s in data['sessions'] if (s.get('metadata') or {}).get('machineId') == device['machine_id'])
        with bridge.db() as c:
            version = request.headers.get('x-fanxin-manager-protocol')
            protocol = int(version) if version in {'2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12'} else 0
            c.execute('UPDATE devices SET manager_seen=?,manager_protocol=? WHERE id=?', (int(time.time()), protocol, device['id']))
            release = request.headers.get('x-fanxin-client-release', '')
            if protocol >= 5 and re.fullmatch(r'[0-9a-f]{64}', release):
                c.execute('UPDATE devices SET client_release=?,manager_background=? WHERE id=?', (release, 1 if request.headers.get('x-fanxin-client-background') == '1' else 0, device['id']))
            scripts = request.headers.get('x-fanxin-client-scripts', '')
            if protocol >= SCRIPTS_PROTOCOL and re.fullmatch(r'[0-9a-f]{64}', scripts):
                c.execute('UPDATE devices SET client_scripts=? WHERE id=?', (scripts, device['id']))
            c.execute("DELETE FROM agent_actions WHERE device=? AND action='find-workspaces' AND created_at<=?", (device['id'], int(time.time()) - 600))
            c.execute("DELETE FROM agent_actions WHERE device=? AND action IN ('list-folders','make-folder') AND created_at<=?", (device['id'], int(time.time()) - FOLDER_KEEP))
            home = request.headers.get('x-fanxin-home-folder', '')
            if protocol >= HOME_FOLDER_PROTOCOL and device['access'] == 'execute' and home:
                ensure_fanxin_workspace(c, device, home)
            now = int(time.time())
            actions = [dict(r) for r in c.execute("""SELECT id,agent,action,state,params FROM agent_actions
                WHERE device=? AND state IN ('pending','running') AND (
                    created_at>? AND (action='scan' OR ?>=3 AND action='find-workspaces'
                        OR ?>=4 AND action IN ('list-history','import-history')
                        OR ?>=5 AND action='update-client')
                    OR ?>=9 AND action='agent-login' AND created_at>?
                    OR ?>=11 AND action IN ('list-folders','make-folder') AND state='pending' AND created_at>?)
                ORDER BY created_at""", (device['id'], now - 180, protocol, protocol, protocol, protocol, now - LOGIN_WINDOW, protocol, now - FOLDER_WINDOW))]
            for entry in actions:
                extra = json.loads(entry.pop('params') or '{}')
                if entry['action'] in {'list-history', 'import-history', 'update-client', *FOLDER_ACTIONS}:
                    entry.update(extra)
                if entry['action'] == 'agent-login':
                    pending = LOGINS.get(entry['id'])
                    if pending and pending.get('code') is not None:
                        entry['code'] = pending.pop('code')
                        pending['code_sent'] = True
        paths = selected_paths(device['id'])
        wanted = protocol >= SUBSCRIPTION_PROTOCOL and bridge.subscriptions_wanted.get(device['id'], 0) > time.time() - 90
        return result({**bridge.workspace_manifest(device), 'busy': running, 'actions': actions, 'agent_paths': paths, 'agent_paths_revision': fingerprint(sorted(paths.items())),
                       **({'read_subscriptions': True} if wanted else {})})

    @router.post('/cli/fanxin/manager')
    async def action_status(request: Request):
        device = bridge.credential(request.headers.get('authorization', '').removeprefix('Bearer '))
        body = await bridge.body(request)
        if set(body) - {'id', 'state', 'result', 'error'} or not isinstance(body.get('state'), str) or body['state'] not in {'running', 'completed', 'failed'} or not isinstance(body.get('id'), str):
            raise HTTPException(422, 'Invalid action status')
        entries = body.get('result')
        with bridge.db() as c:
            action = c.execute("SELECT action FROM agent_actions WHERE id=? AND device=?", (body['id'], device['id'])).fetchone()
        if not action or action['action'] == 'claude-usage':  # Claude usage is read through the subscription reader now
            raise HTTPException(404, '配置任务不存在或已结束')
        discovery = action['action'] == 'find-workspaces'
        history_kind = action['action'] if action['action'] in {'list-history', 'import-history'} else None
        update_kind = action['action'] == 'update-client'
        login_kind = action['action'] == 'agent-login'
        folder_kind = action['action'] if action['action'] in FOLDER_ACTIONS else None
        folder_listing = None
        failure_reason = body.get('error')
        if failure_reason is not None:
            if folder_kind:
                if body['state'] != 'failed' or failure_reason not in FOLDER_ERRORS:
                    raise HTTPException(422, 'Invalid folder error')
            elif body['state'] != 'failed' or not (history_kind or update_kind or login_kind) or not isinstance(failure_reason, str) or len(failure_reason) > 200:
                raise HTTPException(422, 'Invalid failure reason')
            failure_reason = re.sub(r'[\x00-\x1f]', ' ', failure_reason).strip()
        paths = []
        history_result = None
        if body['state'] == 'completed' and history_kind == 'list-history':
            if not isinstance(entries, list) or len(entries) > 64:
                raise HTTPException(422, 'Too many history sessions')
            history_result, seen = [], set()
            for entry in entries:
                if (not isinstance(entry, dict) or not {'id', 'title'} <= set(entry) <= {'id', 'title', 'updated_at', 'records'}
                        or not isinstance(entry['id'], str) or not re.fullmatch(HISTORY_ID, entry['id']) or entry['id'] in seen
                        or not isinstance(entry['title'], str) or len(entry['title']) > 200 or any(ord(ch) < 32 for ch in entry['title'])
                        or entry.get('updated_at') is not None and (type(entry.get('updated_at')) is not int or entry['updated_at'] < 0)
                        or entry.get('records') is not None and (type(entry.get('records')) is not int or not 0 <= entry['records'] <= 10_000_000)):
                    raise HTTPException(422, 'Invalid history session')
                seen.add(entry['id'])
                history_result.append({'id': entry['id'], 'title': entry['title'], 'updated_at': entry.get('updated_at'), 'records': entry.get('records')})
        elif body['state'] == 'completed' and history_kind == 'import-history':
            if (not isinstance(entries, dict) or set(entries) != {'session_id', 'records', 'mode'}
                    or not isinstance(entries['session_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', entries['session_id'])
                    or type(entries['records']) is not int or not 0 <= entries['records'] <= 10_000_000
                    or not isinstance(entries['mode'], str) or len(entries['mode']) > 120):
                raise HTTPException(422, 'Invalid history import result')
            history_result = {'session_id': entries['session_id'], 'records': entries['records'], 'mode': entries['mode']}
        elif body['state'] == 'completed' and discovery:
            if not isinstance(entries, list) or len(entries) > 64:
                raise HTTPException(422, 'Too many workspace candidates')
            seen = set()
            for path in entries:
                if (not isinstance(path, str) or len(path) > 4096 or not local_absolute_path(path)
                        or any(ord(ch) < 32 for ch in path)):
                    raise HTTPException(422, 'Invalid workspace candidate')
                try:
                    path = validate_roots([path])[0]
                except HTTPException as error:
                    # A directory the host may not use (for example one that contains the
                    # protected learning system) must not discard the other candidates.
                    logging.getLogger("uvicorn.error").info("hapi workspace candidate skipped: %s", error.detail)
                    continue
                key = normalized_path(path)
                if key not in seen:
                    paths.append(path)
                    seen.add(key)
        elif folder_kind:
            if body['state'] == 'completed':
                folder_listing = folder_result(folder_kind, entries)
            elif entries is not None:
                raise HTTPException(422, 'Only a completed folder request carries a result')
        elif body['state'] == 'completed' and update_kind:
            if entries is not None:
                raise HTTPException(422, 'Client updates carry no result')
        elif login_kind:
            if entries is not None:
                raise HTTPException(422, 'A sign-in carries no result')
        elif body['state'] == 'completed':
            if not isinstance(entries, list) or len(entries) != len(SCAN_AGENTS):
                raise HTTPException(422, 'Every known Agent needs a scan result')
            seen = set()
            for entry in entries:
                if (isinstance(entry, dict) and 'candidates' in entry):
                    if entry.get('agent') not in CHOOSABLE_AGENTS:
                        raise HTTPException(422, 'Invalid Agent scan result')
                    validate_candidates(entry['candidates'])
                if (not isinstance(entry, dict) or set(entry) != {'agent', 'found', 'path', 'version', 'version_status'} and set(entry) != {'agent', 'found', 'path', 'version', 'version_status', 'candidates'}
                        or not isinstance(entry['agent'], str) or entry['agent'] not in SCAN_AGENTS or entry['agent'] in seen
                        or type(entry['found']) is not bool or not isinstance(entry['path'], str) or len(entry['path']) > 1024
                        or any(ord(ch) < 32 for ch in entry['path']) or not isinstance(entry['version'], str)
                        or len(entry['version']) > 64 or entry['version'] and not re.fullmatch(r'\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?', entry['version'])
                        or not isinstance(entry['version_status'], str) or entry['version_status'] not in {'ok', 'unknown', 'timeout', 'missing', 'failed'}):
                    raise HTTPException(422, 'Invalid Agent scan result')
                seen.add(entry['agent'])
        elif entries is not None:
            raise HTTPException(422, 'Only completed scans may include results')
        stored = json.dumps({'error': failure_reason}) if failure_reason else json.dumps(folder_listing) if folder_listing is not None else json.dumps(history_result) if history_result is not None else json.dumps(paths) if discovery and entries is not None else ''
        with bridge.db() as c:
            count = c.execute("UPDATE agent_actions SET state=?,detail=? WHERE id=? AND device=? AND state IN ('pending','running') AND created_at>?",
                              (body['state'], stored, body['id'], device['id'], int(time.time()) - (LOGIN_WINDOW if login_kind else FOLDER_WINDOW if folder_kind else 180))).rowcount
            if count and entries is not None and not discovery and not history_kind and not update_kind and not folder_kind:
                c.execute('INSERT INTO agent_scans VALUES(?,?,?) ON CONFLICT(device) DO UPDATE SET payload=excluded.payload,scanned_at=excluded.scanned_at', (device['id'], json.dumps(entries), int(time.time())))
        if not count:
            raise HTTPException(404, '配置任务不存在或已结束')
        return result({'saved': True})
