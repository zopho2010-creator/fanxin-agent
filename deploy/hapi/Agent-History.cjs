// Read-only discovery and one-shot import of an Agent's native session history.
// Run through the pinned HAPI binary as `hapi.exe --preload redact.cjs ./Agent-History.cjs <list|import> <agent> <project> [session]`.
// It never starts an Agent turn: ACP agents are only asked to list and replay stored sessions; Claude Code,
// Pi and Codex rollouts the Hub importer skips (compressed or early flat format) are read from files.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const os = require('node:os');
const { spawn, spawnSync } = require('node:child_process');

const ACP_AGENTS = {
  agy: { args: () => ['acp'] },
  dsh: { args: () => ['--profile', 'acp'] },
  cursor: { args: () => ['acp'] },
  opencode: { args: () => ['acp'] },
  copilot: { args: () => ['--acp', '--stdio'] },
  kimi: { args: () => ['acp'] },
  grok: { args: project => ['--cwd', project, 'agent', 'stdio'] },
};
const LIMITS = { sessions: 64, titleChars: 120, prefixBytes: 262144, transcriptBytes: 32 * 1024 * 1024, rows: 50000, listMs: 25000, loadMs: 90000 };
const hash = value => crypto.createHash('sha256').update(value).digest('hex');
const normalized = value => path.resolve(value).toLowerCase();
const fail = message => { throw new Error(message); };

function secureEnvironment() {
  const env = { ...process.env };
  for (const key of Object.keys(env)) {
    if (/^(CLI_API_TOKEN|HAPI_EXTRA_HEADERS_JSON|FANXIN_HAPI_|HAPI_API_URL|BUN_)/i.test(key)) delete env[key];
  }
  return env;
}

function oneLine(value, max) {
  const text = String(value ?? '').replace(/\s+/g, ' ').trim();
  return text.length > max ? text.slice(0, max - 1) + '…' : text;
}

// ---------------------------------------------------------------- Claude (local jsonl)
function claudeFolder(project) {
  const home = fs.realpathSync(process.env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), '.claude'));
  return { home, folder: path.join(home, 'projects', path.resolve(project).replace(/[^a-zA-Z0-9]/g, '-')) };
}

function claudeTitle(text) {
  for (const line of text.split(/\r?\n/).slice(0, 200)) {
    let record;
    try { record = JSON.parse(line); } catch { continue; }
    if (record.type !== 'user' || record.isMeta || record.isSidechain || record.message?.role !== 'user') continue;
    const raw = record.message.content;
    const value = typeof raw === 'string' ? raw : Array.isArray(raw) ? raw.filter(c => c.type === 'text').map(c => c.text).join(' ') : '';
    const clean = value.replace(/<[a-z-]+>[\s\S]*?<\/[a-z-]+>/gi, ' ').trim();
    if (clean) return oneLine(clean, LIMITS.titleChars);
  }
  return '';
}

function claudeList(project) {
  const { folder } = claudeFolder(project);
  if (!fs.existsSync(folder)) return [];
  const files = fs.readdirSync(folder).filter(name => /^[a-f0-9-]{36}\.jsonl$/i.test(name))
    .map(name => ({ name, stat: fs.statSync(path.join(folder, name)) }))
    .sort((a, b) => b.stat.mtimeMs - a.stat.mtimeMs).slice(0, LIMITS.sessions);
  return files.map(({ name, stat }) => {
    const handle = fs.openSync(path.join(folder, name), 'r');
    try {
      const buffer = Buffer.alloc(Math.min(LIMITS.prefixBytes, stat.size));
      fs.readSync(handle, buffer, 0, buffer.length, 0);
      return { id: name.slice(0, -6), title: claudeTitle(buffer.toString('utf8')) || '（无标题）', updated_at: Math.floor(stat.mtimeMs) };
    } finally { fs.closeSync(handle); }
  });
}

function claudeSnapshot(project, nativeId) {
  const { home, folder } = claudeFolder(project);
  const names = fs.existsSync(folder) ? fs.readdirSync(folder).filter(name => /^[a-f0-9-]{36}\.jsonl$/i.test(name)) : [];
  if (!names.includes(nativeId + '.jsonl')) fail('Native session not found in this project');
  const transcript = path.join(folder, nativeId + '.jsonl');
  const before = fs.statSync(transcript), bytes = fs.readFileSync(transcript), after = fs.statSync(transcript);
  if (before.mtimeMs !== after.mtimeMs || before.size !== after.size || bytes.length > LIMITS.transcriptBytes) fail('Transcript changed during read or exceeds 32 MiB');
  const records = bytes.toString('utf8').split(/\r?\n/).filter(Boolean).map(line => {
    try { return JSON.parse(line); } catch { return fail('Native transcript contains an incomplete or invalid JSON record'); }
  });
  // A session may cd into subdirectories; anything outside the approved project is refused.
  const within = value => normalized(value) === normalized(project) || normalized(value).startsWith(normalized(project) + path.sep);
  if (records.some(r => r.cwd && !within(r.cwd))) fail('Native history has a different project');
  if (records.some(r => r.sessionId && r.sessionId !== nativeId)) fail('Native history identity mismatch');
  const main = records.filter(r => ['user', 'assistant', 'system', 'summary'].includes(r.type) && !r.isSidechain).map((r, index) => {
    const raw = r.message?.content;
    const user = r.type === 'user' && !r.isMeta && r.message?.role === 'user' && (typeof raw === 'string' || Array.isArray(raw) && raw.every(c => c.type === 'text'));
    const message = user
      ? { role: 'user', content: { type: 'text', text: typeof raw === 'string' ? raw : raw.map(c => c.text).join('\n') }, meta: { sentFrom: 'cli' } }
      : { role: 'agent', content: { type: 'output', data: r }, meta: { sentFrom: 'cli' } };
    return { message, idSource: JSON.stringify(r), createdAt: Number.isFinite(Date.parse(r.timestamp)) ? Date.parse(r.timestamp) : Math.floor(before.mtimeMs) + index };
  });
  // Sub-agent work: inline sidechain records and the session's subagents/*.jsonl files.
  const side = claudeSidechainRows(records.filter(r => r.isSidechain && ['user', 'assistant'].includes(r.type)), 'claude-side:' + nativeId);
  for (const file of claudeSubagentFiles(folder, nativeId)) {
    let sub;
    try { sub = jsonLines(readBounded(file).bytes.toString('utf8')); } catch { continue; }
    if (sub.some(r => r.cwd && !within(r.cwd)) || sub.some(r => r.sessionId && r.sessionId !== nativeId)) continue;
    side.push(...claudeSidechainRows(sub.filter(r => ['user', 'assistant'].includes(r.type)), 'claude-sub:' + path.basename(file)));
  }
  // Merged by time; rows without a time keep their place. The snapshot digest stays the main transcript's.
  const rows = [...main, ...side].map((row, index) => ({ row, index, at: Number.isFinite(row.createdAt) ? row.createdAt : null }))
    .sort((a, b) => (a.at ?? Infinity) - (b.at ?? Infinity) || a.index - b.index).map(item => item.row);
  return { rows: ordered(rows, Math.floor(before.mtimeMs)), bytes, identity: path.resolve(home) };
}

// ---------------------------------------------------------------- ACP (JSON-RPC over stdio)
function quoteWindows(value) { return '"' + String(value).replace(/"/g, '') + '"'; }

function startAcp(command, args, project) {
  if (!command || !path.isAbsolute(command)) fail('The Agent program path was not provided');
  const shell = process.platform === 'win32' && /\.(cmd|bat)$/i.test(command);
  if (shell && args.some(arg => /[&|<>^%"\r\n]/.test(arg))) fail('Unsafe launch argument');
  const child = shell
    ? spawn(process.env.ComSpec || 'cmd.exe', ['/d', '/s', '/c', '"' + [quoteWindows(command), ...args.map(a => /[\s]/.test(a) ? quoteWindows(a) : a)].join(' ') + '"'],
        { cwd: project, env: secureEnvironment(), windowsHide: true, windowsVerbatimArguments: true, stdio: ['pipe', 'pipe', 'pipe'] })
    : spawn(command, args, { cwd: project, env: secureEnvironment(), windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] });
  const pending = new Map();
  const updates = [];
  let next = 1, buffered = '', stderrTail = '', closed = false;
  child.stderr.on('data', chunk => { stderrTail = (stderrTail + chunk.toString('utf8')).slice(-400); });
  child.stdout.on('data', chunk => {
    buffered += chunk.toString('utf8');
    let index;
    while ((index = buffered.indexOf('\n')) >= 0) {
      const line = buffered.slice(0, index).trim();
      buffered = buffered.slice(index + 1);
      if (!line) continue;
      let message;
      try { message = JSON.parse(line); } catch { continue; }
      if (message.method === 'session/update' && message.params?.update) {
        if (updates.length < LIMITS.rows) updates.push(message.params.update);
      } else if (message.method && message.id !== undefined) {
        // Agent-initiated requests (permissions, file access) are never granted during history replay.
        child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: message.id, error: { code: -32601, message: 'Not available while reading history' } }) + '\n');
      } else if (message.id !== undefined && pending.has(message.id)) {
        const entry = pending.get(message.id);
        pending.delete(message.id);
        clearTimeout(entry.timer);
        if (message.error) entry.reject(new Error(String(message.error.message || 'ACP request failed').slice(0, 200)));
        else entry.resolve(message.result ?? {});
      }
    }
  });
  const finish = error => {
    closed = true;
    for (const entry of pending.values()) { clearTimeout(entry.timer); entry.reject(error); }
    pending.clear();
  };
  child.on('error', error => finish(new Error('Cannot start the Agent: ' + error.code)));
  child.on('exit', code => finish(new Error('The Agent exited (' + code + ')' + (stderrTail ? ': ' + oneLine(stderrTail, 160) : ''))));
  return {
    updates,
    request(method, params, timeoutMs) {
      if (closed) return Promise.reject(new Error('The Agent is not running'));
      const id = next++;
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => { pending.delete(id); reject(new Error('The Agent did not answer ' + method + ' in time')); }, timeoutMs);
        pending.set(id, { resolve, reject, timer });
        child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
      });
    },
    stop() {
      if (child.exitCode !== null) return;
      if (process.platform === 'win32') spawnSync('taskkill', ['/T', '/F', '/PID', String(child.pid)], { windowsHide: true, stdio: 'ignore' });
      else child.kill('SIGKILL');
    },
  };
}

async function withAcp(agent, project, work) {
  const client = startAcp(process.env.FANXIN_AGENT_COMMAND, ACP_AGENTS[agent].args(project), project);
  try {
    await client.request('initialize', { protocolVersion: 1, clientCapabilities: {}, clientInfo: { name: 'fanxin-history', version: '1' } }, 15000);
    return await work(client);
  } finally { client.stop(); }
}

const toMillis = value => {
  if (typeof value === 'number' && Number.isFinite(value)) return value < 1e12 ? Math.floor(value * 1000) : Math.floor(value);
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
};

async function acpList(agent, project) {
  return withAcp(agent, project, async client => {
    const found = [];
    let cursor;
    for (let page = 0; page < 5 && found.length < LIMITS.sessions; page += 1) {
      const result = await client.request('session/list', cursor ? { cwd: project, cursor } : { cwd: project }, LIMITS.listMs);
      for (const item of Array.isArray(result.sessions) ? result.sessions : []) {
        if (item.cwd && normalized(item.cwd) !== normalized(project)) continue;
        if (typeof item.sessionId !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(item.sessionId)) continue;
        found.push({ id: item.sessionId, title: oneLine(item.title, LIMITS.titleChars) || '（无标题）', updated_at: toMillis(item.updatedAt) });
        if (found.length >= LIMITS.sessions) break;
      }
      cursor = result.nextCursor;
      if (!cursor) break;
    }
    return found.sort((a, b) => (b.updated_at ?? 0) - (a.updated_at ?? 0));
  });
}

function textOf(content) {
  if (!content) return '';
  if (Array.isArray(content)) return content.map(textOf).join('');
  if (content.type === 'text') return String(content.text ?? '');
  if (content.type === 'resource_link') return '[' + (content.name || content.uri || 'resource') + ']';
  if (content.type === 'image') return '[image]';
  return '';
}

// Replayed ACP updates become HAPI's fixed wire forms so the Agent page renders them without changes.
function acpRows(updates) {
  const rows = [];
  const now = Date.now();
  let open = null;
  const flush = () => {
    if (!open || !open.text) { open = null; return; }
    const message = open.kind === 'user'
      ? { role: 'user', content: { type: 'text', text: open.text }, meta: { sentFrom: 'cli' } }
      : { role: 'agent', content: { type: 'codex', data: { type: open.kind === 'thought' ? 'reasoning' : 'message', message: open.text } }, meta: { sentFrom: 'cli' } };
    rows.push({ message, idSource: JSON.stringify(message) + rows.length });
    open = null;
  };
  const push = (kind, text) => {
    if (!open || open.kind !== kind) { flush(); open = { kind, text: '' }; }
    open.text += text;
  };
  const addAgent = data => { flush(); const message = { role: 'agent', content: { type: 'codex', data }, meta: { sentFrom: 'cli' } }; rows.push({ message, idSource: JSON.stringify(message) + rows.length }); };
  for (const update of updates) {
    switch (update.sessionUpdate) {
      case 'user_message_chunk': push('user', textOf(update.content)); break;
      case 'agent_message_chunk': push('agent', textOf(update.content)); break;
      case 'agent_thought_chunk': push('thought', textOf(update.content)); break;
      case 'tool_call':
        addAgent({ type: 'tool-call', callId: String(update.toolCallId || ''), name: oneLine(update.title || update.kind || 'tool', 120), input: update.rawInput ?? (update.locations ? { locations: update.locations } : {}) });
        break;
      case 'tool_call_update':
        if (['completed', 'failed'].includes(update.status)) {
          const output = update.rawOutput ?? (Array.isArray(update.content) ? update.content.map(item => textOf(item.content ?? item)).filter(Boolean).join('\n') : '');
          addAgent({ type: 'tool-call-result', callId: String(update.toolCallId || ''), output: typeof output === 'string' ? output.slice(0, 20000) : output, is_error: update.status === 'failed' });
        }
        break;
      case 'plan': addAgent({ type: 'plan', entries: Array.isArray(update.entries) ? update.entries.slice(0, 50) : [] }); break;
      default: break;
    }
  }
  flush();
  return rows.map((row, index) => ({ ...row, createdAt: now - rows.length + index }));
}

async function acpSnapshot(agent, project, nativeId) {
  const updates = await withAcp(agent, project, async client => {
    await client.request('session/load', { sessionId: nativeId, cwd: project, mcpServers: [] }, LIMITS.loadMs);
    return client.updates.slice();
  });
  const rows = acpRows(updates);
  if (Buffer.byteLength(JSON.stringify(rows)) > LIMITS.transcriptBytes) fail('Replayed history exceeds 32 MiB');
  return { rows, bytes: Buffer.from(JSON.stringify(rows)), identity: agent };
}

// ---------------------------------------------------------------- shared row builders (HAPI wire forms)
const userRow = (text, createdAt, key) => ({ message: { role: 'user', content: { type: 'text', text }, meta: { sentFrom: 'cli' } }, idSource: key, createdAt });
const agentRow = (data, createdAt, key) => ({ message: { role: 'agent', content: { type: 'codex', data }, meta: { sentFrom: 'cli' } }, idSource: key, createdAt });
const clip = value => typeof value === 'string' ? value.slice(0, 20000) : value;

// Hub ordering follows createdAt; keep the file's order even when timestamps tie or go backwards.
function ordered(rows, fallback) {
  let last = 0;
  return rows.map((row, index) => {
    const at = Math.max(Number.isFinite(row.createdAt) ? row.createdAt : fallback + index, last + 1);
    last = at;
    return { ...row, createdAt: at };
  });
}

function readBounded(file) {
  const before = fs.statSync(file);
  if (before.size > LIMITS.transcriptBytes) fail('Transcript exceeds 32 MiB');
  const bytes = fs.readFileSync(file);
  const after = fs.statSync(file);
  if (before.mtimeMs !== after.mtimeMs || before.size !== after.size) fail('Transcript changed during read');
  return { bytes, stat: after };
}

function jsonLines(text) {
  const records = [];
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim()) continue;
    try { const value = JSON.parse(line); if (value && typeof value === 'object') records.push(value); } catch { /* a torn last line is skipped */ }
  }
  return records;
}

const within = (value, project) => normalized(value) === normalized(project) || normalized(value).startsWith(normalized(project) + path.sep);
const newestFirst = files => files.map(file => ({ file, stat: fs.statSync(file) })).sort((a, b) => b.stat.mtimeMs - a.stat.mtimeMs);

// ---------------------------------------------------------------- Claude sub-agents (sidechains)
// Inline sidechain records (older Claude Code) and `<session>/subagents/agent-*.jsonl` (newer) become
// labelled rows merged by time, so a Task's own work stays readable without mixing into the main turn.
function claudeSidechainRows(records, keyPrefix) {
  const rows = [];
  let prompted = new Set();
  records.forEach((r, index) => {
    const at = Number.isFinite(Date.parse(r.timestamp)) ? Date.parse(r.timestamp) : NaN;
    const key = keyPrefix + ':' + (r.uuid || index);
    const agent = r.agentId || 'sidechain';
    const content = r.message?.content;
    if (r.type === 'user') {
      if (typeof content === 'string' || Array.isArray(content) && content.every(c => c.type === 'text')) {
        const text = typeof content === 'string' ? content : content.map(c => c.text).join('\n');
        if (text.trim() && !prompted.has(agent)) { prompted.add(agent); rows.push(agentRow({ type: 'message', message: '〔子 Agent 任务〕' + text }, at, key)); }
      } else if (Array.isArray(content)) {
        content.filter(c => c.type === 'tool_result').forEach((c, n) => {
          const output = typeof c.content === 'string' ? c.content : Array.isArray(c.content) ? c.content.map(p => p.text || '').join('\n') : '';
          rows.push(agentRow({ type: 'tool-call-result', callId: String(c.tool_use_id || ''), output: clip(output), is_error: Boolean(c.is_error) }, at, key + ':r' + n));
        });
      }
    } else if (r.type === 'assistant' && Array.isArray(content)) {
      content.forEach((c, n) => {
        if (c.type === 'text' && c.text?.trim()) rows.push(agentRow({ type: 'message', message: '〔子 Agent〕' + c.text }, at, key + ':t' + n));
        else if (c.type === 'thinking' && c.thinking?.trim()) rows.push(agentRow({ type: 'reasoning', message: c.thinking }, at, key + ':k' + n));
        else if (c.type === 'tool_use') rows.push(agentRow({ type: 'tool-call', callId: String(c.id || ''), name: oneLine('子 Agent · ' + (c.name || 'tool'), 120), input: c.input ?? {} }, at, key + ':u' + n));
      });
    }
  });
  return rows;
}

function claudeSubagentFiles(folder, nativeId) {
  const dir = path.join(folder, nativeId, 'subagents');
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir).filter(name => /^agent-[A-Za-z0-9_-]{1,64}\.jsonl$/.test(name)).slice(0, 200).map(name => path.join(dir, name));
}

// ---------------------------------------------------------------- Pi (`~/.pi/agent/sessions/<--encoded cwd-->/*.jsonl`)
// A `session` header with the cwd, then entries linked by parentId; the latest branch is the conversation.
function piSessionsDir() {
  const expand = value => value.replace(/^~(?=$|[\\/])/, os.homedir());
  if (process.env.PI_CODING_AGENT_SESSION_DIR) return path.resolve(expand(process.env.PI_CODING_AGENT_SESSION_DIR));
  const agentDir = path.resolve(expand(process.env.PI_CODING_AGENT_DIR || path.join(os.homedir(), '.pi', 'agent')));
  try {
    const settings = JSON.parse(fs.readFileSync(path.join(agentDir, 'settings.json'), 'utf8'));
    if (typeof settings.sessionDir === 'string' && settings.sessionDir.trim()) {
      const dir = expand(settings.sessionDir.trim());
      return path.isAbsolute(dir) ? dir : path.join(agentDir, dir);
    }
  } catch { /* defaults */ }
  return path.join(agentDir, 'sessions');
}

function piHeader(file) {
  const handle = fs.openSync(file, 'r');
  try {
    const buffer = Buffer.alloc(8192);
    const read = fs.readSync(handle, buffer, 0, buffer.length, 0);
    const first = buffer.subarray(0, read).toString('utf8').split(/\r?\n/)[0];
    const header = JSON.parse(first);
    return header && ['session', 'tree'].includes(header.type) ? header : null;
  } catch { return null; } finally { fs.closeSync(handle); }
}

function piFiles(project) {
  const root = piSessionsDir();
  if (!fs.existsSync(root)) return [];
  const encoded = '--' + path.resolve(project).replace(/^[\\/]/, '').replace(/[\\/:]/g, '-') + '--';
  const dirs = fs.existsSync(path.join(root, encoded)) ? [path.join(root, encoded)]
    : fs.readdirSync(root, { withFileTypes: true }).filter(e => e.isDirectory()).map(e => path.join(root, e.name));
  const files = [];
  for (const dir of dirs) for (const name of fs.readdirSync(dir)) if (name.endsWith('.jsonl')) files.push(path.join(dir, name));
  return newestFirst(files).map(({ file, stat }) => ({ file, stat, header: piHeader(file) }))
    .filter(item => item.header && typeof item.header.id === 'string' && item.header.cwd && normalized(item.header.cwd) === normalized(project));
}

const piText = content => typeof content === 'string' ? content
  : Array.isArray(content) ? content.filter(b => b?.type === 'text').map(b => b.text || '').join('\n') : '';

function piBranch(entries) {
  const byId = new Map(entries.filter(e => e.id).map(e => [e.id, e]));
  if (!entries.some(e => e.parentId)) return entries;
  const leaf = [...entries].reverse().find(e => e.id && e.type === 'message') || [...entries].reverse().find(e => e.id);
  const active = new Set();
  for (let at = leaf; at && at.id && !active.has(at.id); at = byId.get(at.parentId)) active.add(at.id);
  return entries.filter(e => !e.id || active.has(e.id));
}

function piRows(entries) {
  const rows = [];
  for (const entry of piBranch(entries)) {
    if (entry.type !== 'message' || !entry.message) continue;
    const m = entry.message, key = 'pi:' + (entry.id || rows.length);
    const at = toMillis(entry.timestamp) ?? toMillis(m.timestamp);
    if (m.role === 'user') {
      const text = piText(m.content).trim();
      if (text) rows.push(userRow(text, at, key));
    } else if (m.role === 'assistant' && Array.isArray(m.content)) {
      m.content.forEach((b, n) => {
        if (b?.type === 'thinking' && b.thinking?.trim()) rows.push(agentRow({ type: 'reasoning', message: b.thinking }, at, key + ':k' + n));
        else if (b?.type === 'text' && b.text?.trim()) rows.push(agentRow({ type: 'message', message: b.text }, at, key + ':t' + n));
        else if (b?.type === 'toolCall') rows.push(agentRow({ type: 'tool-call', callId: String(b.id || ''), name: oneLine(b.name || 'tool', 120), input: b.arguments ?? b.input ?? {} }, at, key + ':u' + n));
      });
    } else if (m.role === 'assistant' && typeof m.content === 'string' && m.content.trim()) {
      rows.push(agentRow({ type: 'message', message: m.content }, at, key));
    } else if (m.role === 'toolResult') {
      rows.push(agentRow({ type: 'tool-call-result', callId: String(m.toolCallId || ''), output: clip(piText(m.content)), is_error: Boolean(m.isError) }, at, key));
    } else if (m.role === 'bashExecution') {
      const id = 'bash-' + (entry.id || rows.length);
      rows.push(agentRow({ type: 'tool-call', callId: id, name: 'bash', input: { command: String(m.command || '') } }, at, key + ':c'));
      rows.push(agentRow({ type: 'tool-call-result', callId: id, output: clip(String(m.output ?? piText(m.content))), is_error: Boolean(m.cancelled) || (m.exitCode != null && m.exitCode !== 0) }, at, key + ':o'));
    }
  }
  return rows;
}

function piTitle(entries) {
  const named = [...entries].reverse().find(e => e.type === 'session_info' && typeof e.name === 'string' && e.name.trim());
  if (named) return named.name;
  const first = piBranch(entries).find(e => e.type === 'message' && e.message?.role === 'user' && piText(e.message.content).trim());
  return first ? piText(first.message.content) : '';
}

function piList(project) {
  const found = [];
  for (const { file, stat, header } of piFiles(project).slice(0, LIMITS.sessions)) {
    if (!/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(header.id) || found.some(s => s.id === header.id)) continue;
    let entries = [];
    try { entries = jsonLines(readBounded(file).bytes.toString('utf8')); } catch { continue; }
    found.push({ id: header.id, title: oneLine(piTitle(entries), LIMITS.titleChars) || '（无标题）', updated_at: Math.floor(stat.mtimeMs) });
  }
  return found;
}

function piSnapshot(project, nativeId) {
  const match = piFiles(project).find(item => item.header.id === nativeId);
  if (!match) fail('Native session not found in this project');
  const { bytes, stat } = readBounded(match.file);
  const entries = jsonLines(bytes.toString('utf8')).filter(e => !['session', 'tree'].includes(e.type));
  return { rows: ordered(piRows(entries), Math.floor(stat.mtimeMs)), bytes, identity: path.resolve(piSessionsDir()) };
}

// ---------------------------------------------------------------- Codex rollouts the Hub importer skips
// HAPI's Codex import reads plain `.jsonl` rollouts that start with `session_meta`. Codex compresses
// rollouts older than 7 days to `.jsonl.zst`, and early versions wrote a flat format; those are read here.
function codexHome() {
  const home = fs.realpathSync(process.env.CODEX_HOME || path.join(os.homedir(), '.codex'));
  return home;
}

function codexRolloutFiles() {
  const root = path.join(codexHome(), 'sessions');
  const files = [];
  const walk = (dir, depth) => {
    if (depth > 4 || !fs.existsSync(dir)) return;
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full, depth + 1);
      else if (/^rollout-.*\.jsonl(\.zst)?$/.test(entry.name)) files.push(full);
    }
  };
  walk(root, 0);
  return files;
}

function codexText(file) {
  const { bytes, stat } = readBounded(file);
  if (!file.endsWith('.zst')) return { text: bytes.toString('utf8'), bytes, stat };
  const zlib = require('node:zlib');
  let plain;
  if (typeof zlib.zstdDecompressSync === 'function') plain = zlib.zstdDecompressSync(bytes, { maxOutputLength: LIMITS.transcriptBytes });
  else if (typeof Bun !== 'undefined' && typeof Bun.zstdDecompressSync === 'function') plain = Buffer.from(Bun.zstdDecompressSync(bytes));
  else fail('This client cannot read compressed Codex history');
  if (plain.length > LIMITS.transcriptBytes) fail('Transcript exceeds 32 MiB');
  return { text: plain.toString('utf8'), bytes, stat };
}

const CODEX_ITEMS = new Set(['message', 'reasoning', 'function_call', 'function_call_output', 'custom_tool_call', 'custom_tool_call_output', 'local_shell_call', 'local_shell_call_output']);
const codexInjected = text => /^\s*(<(environment_context|user_instructions|INSTRUCTIONS|turn_aborted|user_shell_command)\b|# AGENTS\.md instructions)/.test(text);
const codexContentText = content => Array.isArray(content) ? content.map(c => typeof c?.text === 'string' ? c.text : '').join('') : typeof content === 'string' ? content : '';

function codexParse(text) {
  const records = jsonLines(text);
  let id = null, cwd = null, envelope = false;
  const items = [];
  for (const r of records) {
    if (r.type === 'session_meta') {
      envelope = true;
      if (r.payload?.source && typeof r.payload.source === 'object' && r.payload.source.subagent) return null; // a sub-agent thread, shown with its parent
      id = id || r.payload?.id || r.payload?.session_id || null;
      cwd = cwd || r.payload?.cwd || null;
    } else if (r.type === 'turn_context') {
      envelope = true;
      cwd = cwd || r.payload?.cwd || null;
    } else if (r.type === 'response_item' && r.payload) {
      envelope = true;
      items.push({ item: r.payload, at: toMillis(r.timestamp) });
    } else if (!r.type && !envelope && typeof r.id === 'string' && 'instructions' in r) {
      id = id || r.id;
    } else if (!envelope && CODEX_ITEMS.has(r.type)) {
      items.push({ item: r, at: null });
    }
  }
  if (!cwd) {
    for (const { item } of items) {
      const match = item.type === 'message' && /<cwd>([^<]+)<\/cwd>/.exec(codexContentText(item.content));
      if (match) { cwd = match[1].trim(); break; }
      if (item.type === 'function_call') { try { const args = JSON.parse(item.arguments); if (typeof args.workdir === 'string') { cwd = args.workdir; break; } } catch { /* not JSON */ } }
    }
  }
  if (typeof cwd === 'string') cwd = cwd.replace(/^file:\/\/(?=\/|[A-Za-z]:)/, '');
  return { id, cwd, envelope, items };
}

function codexOutput(value) {
  if (typeof value !== 'string') return Array.isArray(value) ? codexContentText(value) : value ?? '';
  try { const parsed = JSON.parse(value); if (parsed && typeof parsed.output === 'string') return parsed.output; } catch { /* plain text */ }
  return value;
}

function codexRows(items) {
  const rows = [];
  items.forEach(({ item, at }, index) => {
    const key = 'codex-legacy:' + (item.id || item.call_id || '') + ':' + index;
    if (item.type === 'message') {
      const text = codexContentText(item.content);
      if (!text.trim()) return;
      if (item.role === 'user' && !codexInjected(text)) rows.push(userRow(text, at, key));
      else if (item.role === 'assistant') rows.push(agentRow({ type: 'message', message: text }, at, key));
    } else if (item.type === 'reasoning') {
      const text = (Array.isArray(item.summary) ? item.summary : []).map(s => s?.text || '').filter(Boolean).join('\n');
      if (text) rows.push(agentRow({ type: 'reasoning', message: text }, at, key));
    } else if (item.type === 'function_call' || item.type === 'custom_tool_call' || item.type === 'local_shell_call') {
      let input = item.input ?? item.action ?? {};
      if (typeof item.arguments === 'string') { try { input = JSON.parse(item.arguments); } catch { input = { arguments: item.arguments }; } }
      rows.push(agentRow({ type: 'tool-call', callId: String(item.call_id || item.id || ''), name: oneLine(item.name || (item.type === 'local_shell_call' ? 'shell' : 'tool'), 120), input }, at, key));
    } else if (item.type.endsWith('_output')) {
      const output = codexOutput(item.output);
      let failed = false;
      try { failed = JSON.parse(item.output)?.metadata?.exit_code > 0; } catch { /* not JSON */ }
      rows.push(agentRow({ type: 'tool-call-result', callId: String(item.call_id || ''), output: clip(output), is_error: failed }, at, key));
    }
  });
  return rows;
}

function codexLegacyFiles(project) {
  const found = [];
  for (const { file, stat } of newestFirst(codexRolloutFiles())) {
    if (found.length >= LIMITS.sessions || found.length + 1 > 400) break;
    if (!file.endsWith('.zst')) {
      // Plain rollouts that start with session_meta are listed by the Hub importer already.
      try { const head = fs.readFileSync(file, { encoding: 'utf8' }).slice(0, 4096).split(/\r?\n/)[0]; if (JSON.parse(head).type === 'session_meta') continue; } catch { continue; }
    }
    let read, parsed;
    try { read = codexText(file); parsed = codexParse(read.text); } catch { continue; }
    if (!parsed || !parsed.id || !parsed.cwd || !/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(parsed.id) || !within(parsed.cwd, project)) continue;
    found.push({ file, stat, read, parsed });
  }
  return found;
}

function codexList(project) {
  return codexLegacyFiles(project).map(({ stat, parsed }) => {
    const first = parsed.items.map(({ item }) => item.type === 'message' && item.role === 'user' ? codexContentText(item.content) : '').find(t => t.trim() && !codexInjected(t));
    return { id: parsed.id, title: oneLine(first, LIMITS.titleChars) || '（无标题）', updated_at: Math.floor(stat.mtimeMs) };
  });
}

function codexSnapshot(project, nativeId) {
  const match = codexLegacyFiles(project).find(entry => entry.parsed.id === nativeId);
  if (!match) fail('Native session not found in this project');
  return { rows: ordered(codexRows(match.parsed.items), Math.floor(match.stat.mtimeMs)), bytes: match.read.bytes, identity: codexHome() };
}

const FILE_READERS = {
  pi: { list: piList, snapshot: piSnapshot },
  codex: { list: codexList, snapshot: codexSnapshot },
};

// ---------------------------------------------------------------- Hub import (existing CLI snapshot protocol)
async function importSnapshot({ agent, project, nativeId, snapshot, title }) {
  const enrollment = JSON.parse(fs.readFileSync(process.env.FANXIN_HAPI_ENROLLMENT, 'utf8'));
  if (!['execute', 'history'].includes(enrollment.access)) fail('This device cannot publish history');
  const home = process.env.HAPI_HOME;
  const origin = process.env.HAPI_API_URL;
  const token = process.env.CLI_API_TOKEN;
  const parsed = new URL(origin);
  if (parsed.username || parsed.password || parsed.pathname !== '/' || parsed.search || parsed.hash || parsed.protocol !== 'https:' && !['127.0.0.1', 'localhost'].includes(parsed.hostname)) fail('Unsafe Fanxin origin');
  const state = JSON.parse(fs.readFileSync(path.join(home, 'settings.json'), 'utf8'));
  if (!state.machineId) fail('Start this device Runner once before importing history');
  const digest = hash(snapshot.bytes);
  const ledgerPath = path.join(home, agent + '-history-imports.json');
  const ledger = fs.existsSync(ledgerPath) ? JSON.parse(fs.readFileSync(ledgerPath, 'utf8')) : {};
  const key = hash(snapshot.identity + '\0' + project + '\0' + nativeId);
  if (ledger[key] && ledger[key].snapshot !== digest) fail('Native snapshot changed; automatic history replacement is unavailable');
  if (ledger[key]) return { session_id: ledger[key].session, records: ledger[key].records ?? 0, mode: 'previously acknowledged immutable snapshot' };
  if (!snapshot.rows.length) fail('No supported native history records');
  const cli = async (route, body) => {
    const response = await fetch(origin + '/cli/' + route, { method: body ? 'POST' : 'GET', headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
    if (!response.ok) fail('HAPI CLI request rejected: ' + response.status);
    return response.json();
  };
  const created = await cli('sessions', {
    tag: 'fanxin-' + agent + '-history-' + key,
    metadata: { path: project, host: os.hostname(), machineId: state.machineId, flavor: agent, [agent + 'SessionId']: nativeId, startedBy: 'terminal', lifecycleState: 'idle', ...(title ? { name: title } : {}) },
    agentState: { controlledByUser: true },
  });
  const sid = created.session.id;
  const rows = snapshot.rows.map(row => ({ sid, message: row.message, historySnapshot: true, localId: agent + '-history:' + key + ':' + hash(row.idSource), createdAt: row.createdAt }));
  const pending = new Set(rows.map(r => r.localId));
  await new Promise((resolve, reject) => {
    const ws = new WebSocket(origin.replace(/^http/, 'ws') + '/socket.io/?EIO=4&transport=websocket', { headers: { 'X-Fanxin-Device': token } });
    const timeout = setTimeout(() => { ws.close(); reject(new Error('Import acknowledgement unknown; retry the same immutable snapshot')); }, 60000);
    ws.onerror = () => { clearTimeout(timeout); reject(new Error('Native import transport failed')); };
    ws.onmessage = event => {
      const packet = String(event.data);
      if (packet === '2') { ws.send('3'); return; }
      if (packet.startsWith('0')) { ws.send('40/cli,' + JSON.stringify({ token, clientType: 'session-scoped', sessionId: sid })); return; }
      if (packet.startsWith('40/cli,')) { rows.forEach((row, index) => ws.send('42/cli,' + index + JSON.stringify(['message', row]))); return; }
      if (packet.startsWith('43/cli,')) {
        const match = /^43\/cli,(\d+)(.*)$/.exec(packet);
        if (!match) return;
        const index = Number(match[1]);
        const ack = JSON.parse(match[2])[0];
        if (!ack?.ok || ack.localId !== rows[index]?.localId) { clearTimeout(timeout); ws.close(); reject(new Error('Hub rejected a native history record')); return; }
        pending.delete(ack.localId);
        if (!pending.size) { clearTimeout(timeout); ws.close(); resolve(); }
      }
    };
  });
  ledger[key] = { snapshot: digest, session: sid, records: rows.length };
  const temporary = ledgerPath + '.tmp';
  fs.writeFileSync(temporary, JSON.stringify(ledger), { mode: 0o600 });
  fs.renameSync(temporary, ledgerPath);
  return { session_id: sid, records: rows.length, mode: 'read-only persisted snapshot' };
}

// ---------------------------------------------------------------- entry point
async function main() {
  const [mode, agent, projectArgument, nativeId] = process.argv.slice(2);
  if (!['list', 'import'].includes(mode)) fail('Unknown mode');
  if (agent !== 'claude' && !ACP_AGENTS[agent] && !FILE_READERS[agent]) fail('This Agent has no readable history');
  if (mode === 'import' && !/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(nativeId || '')) fail('Invalid session identifier');
  const project = fs.realpathSync.native(projectArgument);
  if (!fs.statSync(project).isDirectory()) fail('Project must be a directory');
  const roots = JSON.parse(process.env.FANXIN_HAPI_WORKSPACE_ROOTS || '[]');
  if (!roots.some(root => normalized(project) === normalized(root) || normalized(project).startsWith(normalized(root) + path.sep))) fail('Project outside active workspaces');
  if (mode === 'list') {
    return agent === 'claude' ? claudeList(project) : FILE_READERS[agent] ? FILE_READERS[agent].list(project) : acpList(agent, project);
  }
  const snapshot = agent === 'claude' ? claudeSnapshot(project, nativeId)
    : FILE_READERS[agent] ? FILE_READERS[agent].snapshot(project, nativeId) : await acpSnapshot(agent, project, nativeId);
  return importSnapshot({ agent, project, nativeId, snapshot, title: oneLine(process.env.FANXIN_HISTORY_TITLE, 200) });
}

if (require.main === module) {
  main().then(result => { process.stdout.write(JSON.stringify(result) + '\n'); }, error => { process.stderr.write(String(error.message || error).slice(0, 200) + '\n'); process.exitCode = 1; });
} else {
  // Tests read snapshots without publishing them.
  module.exports = { claudeSnapshot, piList, piSnapshot, codexList, codexSnapshot };
}
