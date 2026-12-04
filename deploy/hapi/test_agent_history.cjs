// Run: node deploy/hapi/test_agent_history.cjs   (Windows: the ACP part launches a .cmd shim)
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const script = path.join(__dirname, 'Agent-History.cjs');
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'fanxin-history-'));
const project = path.join(temp, 'work', 'project');
const outside = path.join(temp, 'work', 'elsewhere');
fs.mkdirSync(path.join(project, 'sub'), { recursive: true });
fs.mkdirSync(outside, { recursive: true });
const realProject = fs.realpathSync.native(project);

function run(args, env = {}) {
  const result = spawnSync(process.execPath, [script, ...args], {
    encoding: 'utf8', timeout: 60000,
    env: { PATH: process.env.PATH, SystemRoot: process.env.SystemRoot, ComSpec: process.env.ComSpec, TEMP: temp,
      FANXIN_HAPI_WORKSPACE_ROOTS: JSON.stringify([realProject]), ...env },
  });
  return { code: result.status, out: result.stdout.trim(), err: result.stderr.trim() };
}

// ---- Claude: local transcripts
const claudeHome = path.join(temp, 'claude-home');
const folder = path.join(claudeHome, 'projects', realProject.replace(/[^a-zA-Z0-9]/g, '-'));
fs.mkdirSync(folder, { recursive: true });
const idOld = '11111111-1111-4111-8111-111111111111', idNew = '22222222-2222-4222-8222-222222222222', idSub = '33333333-3333-4333-8333-333333333333', idOut = '44444444-4444-4444-8444-444444444444';
const record = (type, text, extra = {}) => JSON.stringify({ type, cwd: realProject, sessionId: extra.sessionId, timestamp: '2026-01-01T00:00:00Z', message: { role: type === 'user' ? 'user' : 'assistant', content: text }, ...extra.fields });
fs.writeFileSync(path.join(folder, idOld + '.jsonl'), [
  JSON.stringify({ type: 'user', isMeta: true, message: { role: 'user', content: 'meta must be skipped' } }),
  JSON.stringify({ type: 'user', message: { role: 'user', content: '<command-name>/clear</command-name>' } }),
  record('user', '  第一条\n真实的   问题  ', { sessionId: idOld }),
].join('\n'));
fs.writeFileSync(path.join(folder, idNew + '.jsonl'), record('user', 'x'.repeat(400), { sessionId: idNew }));
fs.writeFileSync(path.join(folder, idSub + '.jsonl'), '{}');
fs.writeFileSync(path.join(folder, 'not-a-session.jsonl'), '{}');
const now = Date.now() / 1000;
fs.utimesSync(path.join(folder, idOld + '.jsonl'), now - 7200, now - 7200);
fs.utimesSync(path.join(folder, idNew + '.jsonl'), now - 60, now - 60);
fs.utimesSync(path.join(folder, idSub + '.jsonl'), now - 120, now - 120);
const claudeEnv = { CLAUDE_CONFIG_DIR: claudeHome };

{
  const r = run(['list', 'claude', project], claudeEnv);
  assert.equal(r.code, 0, r.err);
  const sessions = JSON.parse(r.out);
  assert.deepEqual(sessions.map(s => s.id), [idNew, idSub, idOld], 'newest first; non-session files ignored');
  assert.equal(sessions[2].title, '第一条 真实的 问题', 'meta and command records are skipped and whitespace collapses');
  assert.equal(sessions[0].title.length, 120, 'long titles are bounded');
  assert.equal(sessions[1].title, '（无标题）');
  assert.ok(sessions.every(s => Number.isInteger(s.updated_at) && Object.keys(s).sort().join() === 'id,title,updated_at'), 'only id, title and time are returned');
  assert.equal(JSON.parse(run(['list', 'claude', outside], claudeEnv).out || 'null'), null, 'a directory outside the active roots is refused');
}

// ---- guards that fail before any network use
{
  assert.match(run(['list', 'claude', outside], claudeEnv).err, /outside active workspaces/);
  assert.match(run(['list', 'nope', project], claudeEnv).err, /no readable history/);
  assert.match(run(['import', 'claude', project, '../evil'], claudeEnv).err, /Invalid session identifier/);
  assert.match(run(['import', 'claude', project, idOut], claudeEnv).err, /not found in this project/);
  fs.writeFileSync(path.join(folder, idOut + '.jsonl'), record('user', 'hello', { sessionId: idOut }).replace(JSON.stringify(realProject).slice(1, -1), JSON.stringify(outside).slice(1, -1)));
  assert.match(run(['import', 'claude', project, idOut], claudeEnv).err, /different project/, 'a session from outside the project is never imported');
  assert.match(run(['list', 'claude', project], { ...claudeEnv, CLAUDE_CONFIG_DIR: path.join(temp, 'missing-config') }).err, /ENOENT|Protected|no such/i);
}

// ---- ACP: a fake agent behind a .cmd shim
if (process.platform === 'win32') {
  const agent = path.join(temp, 'fake-acp.cjs');
  fs.writeFileSync(agent, `
const readline = require('node:readline');
const send = m => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...m }) + '\\n');
const rl = readline.createInterface({ input: process.stdin });
let listed = 0;
rl.on('line', line => {
  const msg = JSON.parse(line);
  if (msg.method === 'initialize') return send({ id: msg.id, result: { protocolVersion: 1 } });
  if (msg.method === 'session/list') {
    listed += 1;
    if (!msg.params.cursor) return send({ id: msg.id, result: { sessions: [
      { sessionId: 'a1', cwd: msg.params.cwd, title: '  Title\\nwith   spaces ', updatedAt: '2026-01-01T00:00:00Z' },
      { sessionId: 'other', cwd: ${JSON.stringify(outside)}, title: 'other project' },
      { sessionId: '../x', cwd: msg.params.cwd, title: 'bad id' }], nextCursor: 'c2' } });
    return send({ id: msg.id, result: { sessions: [{ sessionId: 'a2', cwd: msg.params.cwd, title: 'Page two', updatedAt: 1767225660 }] } });
  }
  send({ id: msg.id, error: { code: -32601, message: 'nope' } });
});
`);
  const shim = path.join(temp, 'agy.cmd');
  fs.writeFileSync(shim, '@echo off\r\n"' + process.execPath + '" "' + agent + '" %*\r\n');
  const r = run(['list', 'agy', project], { FANXIN_AGENT_COMMAND: shim, HAPI_HOME: temp });
  assert.equal(r.code, 0, r.err);
  const sessions = JSON.parse(r.out);
  assert.deepEqual(sessions.map(s => [s.id, s.title]), [['a2', 'Page two'], ['a1', 'Title with spaces']], 'paged, filtered to this project, invalid ids dropped, newest first');
  assert.equal(sessions[0].updated_at, 1767225660000, 'second-based timestamps are converted to milliseconds');
  assert.match(run(['list', 'agy', project], { FANXIN_AGENT_COMMAND: path.join(temp, 'missing.cmd') }).err, /exited|Cannot start/);
  assert.match(run(['list', 'agy', project], {}).err, /program path was not provided/);
  assert.match(run(['import', 'agy', project, 'a1'], { FANXIN_AGENT_COMMAND: shim }).err, /Not available|Method|nope|ENOENT|enrollment/i);
}

// ---- File readers (no Hub): Pi, Codex rollouts the Hub skips, Claude sub-agents
{
  const reader = require(script);
  const zlib = require('node:zlib');
  const saved = { ...process.env };
  const home = path.join(temp, 'home');
  fs.mkdirSync(home, { recursive: true });
  const g = o => JSON.stringify(o);
  const rowsOf = snapshot => snapshot.rows.map(r => r.message.role === 'user' ? ['user', r.message.content.text]
    : [r.message.content.data.type, r.message.content.data.message ?? r.message.content.data.name ?? r.message.content.data.output]);

  // Pi: header with cwd, entries on two branches; the latest branch wins.
  process.env.PI_CODING_AGENT_DIR = path.join(home, '.pi', 'agent');
  const piDir = path.join(home, '.pi', 'agent', 'sessions', '--' + realProject.replace(/^[\\/]/, '').replace(/[\\/:]/g, '-') + '--');
  fs.mkdirSync(piDir, { recursive: true });
  fs.writeFileSync(path.join(piDir, '2026-10-12T09-00-00_pi1.jsonl'), [
    g({ type: 'session', id: 'pi-1', cwd: realProject, timestamp: '2026-10-12T09:00:00.000Z' }),
    g({ type: 'message', id: 'e1', parentId: null, timestamp: '2026-10-12T09:00:01.000Z', message: { role: 'user', content: [{ type: 'text', text: 'hello pi' }] } }),
    g({ type: 'message', id: 'e2', parentId: 'e1', timestamp: '2026-10-12T09:00:02.000Z', message: { role: 'assistant', content: [{ type: 'text', text: 'abandoned branch' }] } }),
    g({ type: 'message', id: 'e3', parentId: 'e1', timestamp: '2026-10-12T09:00:03.000Z', message: { role: 'assistant', content: [
      { type: 'thinking', thinking: 'hmm' }, { type: 'text', text: 'reading' }, { type: 'toolCall', id: 't1', name: 'read', arguments: { path: 'a.txt' } }] } }),
    g({ type: 'message', id: 'e4', parentId: 'e3', timestamp: '2026-10-12T09:00:04.000Z', message: { role: 'toolResult', toolCallId: 't1', toolName: 'read', content: [{ type: 'text', text: 'file body' }], isError: false } }),
  ].join('\n'));
  fs.writeFileSync(path.join(piDir, '2026-10-12T08-00-00_pi2.jsonl'), g({ type: 'session', id: 'pi-2', cwd: outside }));
  assert.deepEqual(reader.piList(realProject).map(s => [s.id, s.title]), [['pi-1', 'hello pi']], 'Pi: sessions of this project');
  assert.deepEqual(rowsOf(reader.piSnapshot(realProject, 'pi-1')),
    [['user', 'hello pi'], ['reasoning', 'hmm'], ['message', 'reading'], ['tool-call', 'read'], ['tool-call-result', 'file body']], 'Pi: only the latest branch');

  // Codex: a flat-era rollout, a compressed modern rollout, and a plain modern one left to the Hub.
  process.env.CODEX_HOME = path.join(home, '.codex');
  const day = path.join(home, '.codex', 'sessions', '2025', '08', '20');
  fs.mkdirSync(day, { recursive: true });
  fs.writeFileSync(path.join(day, 'rollout-2025-08-20T10-00-00-flat.jsonl'), [
    g({ id: 'cx-flat', timestamp: '2025-08-20T10:00:00.000Z', instructions: 'x' }), g({ record_type: 'state' }),
    g({ type: 'message', role: 'user', content: [{ type: 'input_text', text: '<environment_context>\n  <cwd>' + realProject + '</cwd>\n</environment_context>' }] }),
    g({ type: 'message', role: 'user', content: [{ type: 'input_text', text: 'list the files' }] }),
    g({ type: 'reasoning', summary: [{ type: 'summary_text', text: 'Plan the listing.' }] }),
    g({ type: 'function_call', name: 'shell', arguments: g({ command: ['ls'], workdir: realProject }), call_id: 'k1' }),
    g({ type: 'function_call_output', call_id: 'k1', output: g({ output: 'README.md\n', metadata: { exit_code: 0 } }) }),
    g({ type: 'message', role: 'assistant', content: [{ type: 'output_text', text: 'There is a README.' }] }),
  ].join('\n'));
  const modern = (sid, at) => [
    g({ timestamp: at, type: 'session_meta', payload: { id: sid, cwd: realProject, cli_version: '0.162.1' } }),
    g({ timestamp: at, type: 'response_item', payload: { type: 'message', role: 'user', content: [{ type: 'input_text', text: 'compressed question' }] } }),
    g({ timestamp: at, type: 'event_msg', payload: { type: 'user_message', message: 'compressed question' } }),
    g({ timestamp: at, type: 'response_item', payload: { type: 'message', role: 'assistant', content: [{ type: 'output_text', text: 'compressed answer' }] } }),
  ].join('\n');
  fs.writeFileSync(path.join(day, 'rollout-2025-08-20T11-00-00-zst.jsonl.zst'), zlib.zstdCompressSync(Buffer.from(modern('cx-zst', '2025-08-20T11:00:00.000Z'))));
  fs.writeFileSync(path.join(day, 'rollout-2025-08-20T12-00-00-plain.jsonl'), modern('cx-plain', '2025-08-20T12:00:00.000Z'));
  assert.deepEqual(reader.codexList(realProject).map(s => s.id).sort(), ['cx-flat', 'cx-zst'], 'Codex: compressed and flat rollouts; plain modern ones stay with the Hub importer');
  assert.deepEqual(rowsOf(reader.codexSnapshot(realProject, 'cx-flat')),
    [['user', 'list the files'], ['reasoning', 'Plan the listing.'], ['tool-call', 'shell'], ['tool-call-result', 'README.md\n'], ['message', 'There is a README.']],
    'Codex flat era: injected context skipped, shell output unwrapped');
  assert.deepEqual(rowsOf(reader.codexSnapshot(realProject, 'cx-zst')), [['user', 'compressed question'], ['message', 'compressed answer']], 'Codex compressed: event duplicates skipped');

  // Claude: inline sidechain records and a subagents/*.jsonl file become labelled rows in time order.
  process.env.CLAUDE_CONFIG_DIR = claudeHome;
  const sid = '55555555-5555-4555-8555-555555555555';
  const c = o => JSON.stringify({ cwd: realProject, sessionId: sid, ...o });
  fs.writeFileSync(path.join(folder, sid + '.jsonl'), [
    c({ type: 'user', uuid: 'm1', timestamp: '2026-10-12T09:00:00.000Z', message: { role: 'user', content: 'count the tests' } }),
    c({ type: 'assistant', uuid: 'm2', timestamp: '2026-10-12T09:00:01.000Z', message: { role: 'assistant', content: [{ type: 'tool_use', id: 'task1', name: 'Task', input: { prompt: 'count' } }] } }),
    c({ type: 'user', uuid: 's0', isSidechain: true, timestamp: '2026-10-12T09:00:01.500Z', message: { role: 'user', content: 'inline sub task' } }),
    c({ type: 'assistant', uuid: 'm3', timestamp: '2026-10-12T09:00:09.000Z', message: { role: 'assistant', content: [{ type: 'text', text: 'There are 3.' }] } }),
  ].join('\n'));
  fs.mkdirSync(path.join(folder, sid, 'subagents'), { recursive: true });
  fs.writeFileSync(path.join(folder, sid, 'subagents', 'agent-a1.jsonl'), [
    c({ type: 'user', uuid: 'a1', isSidechain: true, agentId: 'a1', timestamp: '2026-10-12T09:00:02.000Z', message: { role: 'user', content: 'List the test files' } }),
    c({ type: 'assistant', uuid: 'a2', isSidechain: true, agentId: 'a1', timestamp: '2026-10-12T09:00:03.000Z', message: { role: 'assistant', content: [{ type: 'text', text: 'Found 3 files.' }] } }),
  ].join('\n'));
  const snapshot = reader.claudeSnapshot(realProject, sid);
  const shown = snapshot.rows.map(r => r.message.content.type === 'codex' ? r.message.content.data.message : r.message.content.type === 'text' ? r.message.content.text : 'output');
  assert.deepEqual(shown, ['count the tests', 'output', '〔子 Agent 任务〕inline sub task', '〔子 Agent 任务〕List the test files', '〔子 Agent〕Found 3 files.', 'output'],
    'Claude: sub-agent work merged by time');
  const times = snapshot.rows.map(r => r.createdAt);
  assert.ok(times.every((t, i) => i === 0 || t > times[i - 1]), 'row times strictly increase');

  for (const key of Object.keys(process.env)) if (!(key in saved)) delete process.env[key];
  Object.assign(process.env, saved);
}

fs.rmSync(temp, { recursive: true, force: true });
console.log('Agent history reader: Claude, ACP, Pi and Codex rollout readers, filtering and guards passed');
