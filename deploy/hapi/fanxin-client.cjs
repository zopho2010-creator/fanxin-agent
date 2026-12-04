// Fanxin host client, for every platform. It runs the HAPI Runner on this machine and carries out what the
// management page asks for (scan the Harnesses, find folders in their history, list / import history, browse and
// make folders, sign in, read the subscriptions) and updates itself from the machines page (manager protocol 12).
//
// Run it through the HAPI binary's own Bun runtime:
//   BUN_BE_BUN=1 <hapi> --no-env-file fanxin-client.cjs --enrollment <file> --url <fanxin origin> [options]
// Options:
//   --private <dir>       private state (HAPI home, lock, status); default private-<device id> beside the enrollment
//   --hapi <file>         the HAPI program; default: the program running this script
//   --hapi-source <dir>   run HAPI from its source tree (a server has the Hub's source, not a compiled client)
//   --config isolated     private Claude Code / Codex homes instead of this machine's own (the default)
//   --release <sha256>    the client release, reported so the page can offer updates (packaged clients only)
'use strict';
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');

const PROTOCOL = '12';
const WINDOWS = process.platform === 'win32';
const HERE = __dirname;
// Folders no Agent may use, from FANXIN_PROTECTED_PATHS (separated like PATH); none by default.
const PROTECTED = (process.env.FANXIN_PROTECTED_PATHS || '').split(path.delimiter).filter(p => p.trim());
const COMMANDS = { codex: 'codex', claude: 'claude', agy: 'agy', dsh: 'dsh', cursor: 'agent', opencode: 'opencode', copilot: 'copilot', kimi: 'kimi', grok: 'grok', pi: 'pi' };
const HISTORY_COMMANDS = { claude: 'claude', agy: 'agy', dsh: 'dsh', cursor: 'agent', opencode: 'opencode', copilot: 'copilot', kimi: 'kimi', grok: 'grok' };
const FILE_HISTORY = new Set(['claude', 'codex', 'pi']); // read from their own files; no program is started
const CHOOSABLE = new Set(['codex', 'claude']); // a person may pick which installed copy runs
const VERSION = /(?<![\d.])\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const STARTUP_WAIT_MS = 120000;
const CLEARED_ENV = ['HAPI_RUNNER_WEBHOOK_TIMEOUT_MS', 'HAPI_HOME', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'HAPI_API_URL', 'CLI_API_TOKEN', 'HAPI_EXTRA_HEADERS_JSON',
  'HAPI_DISABLE_PEER_TOOLS', 'HAPI_DISABLE_VERSION_HANDOFF', 'BUN_OPTIONS', 'BUN_BE_BUN', 'DEBUG',
  'DANGEROUSLY_LOG_TO_SERVER_FOR_AI_AUTO_DEBUGGING', 'FANXIN_HAPI_REDACTION_SELFTEST', 'FANXIN_HAPI_ENROLLMENT',
  'FANXIN_HAPI_WORKSPACE_ROOTS', 'HAPI_CLAUDE_PATH', 'HAPI_CODEX_APP_SERVER_BIN', 'FANXIN_AGENT_COMMAND', 'FANXIN_HISTORY_TITLE'];

class Refused extends Error {}
const fail = message => { throw new Refused(message); };

// ------------------------------------------------------------------ paths

const sameCase = value => WINDOWS ? value.toLowerCase() : value;
function isProtected(full) {
  const key = sameCase(full);
  return PROTECTED.some(p => {
    const root = sameCase(p);
    return key === root || key.startsWith(root + path.sep) || root.startsWith(key + path.sep);
  });
}
function isFilesystemRoot(full) {
  return path.parse(full).root.replace(/[\\/]+$/, '') === full.replace(/[\\/]+$/, '') || full === '/';
}
// A real directory: absolute, local, not a junction or symlink anywhere along the way.
function plainDirectory(value) {
  if (typeof value !== 'string' || !value || value.length > 4096 || /[\x00-\x1f]/.test(value)) fail('Invalid directory');
  if (WINDOWS ? !/^[A-Za-z]:[\\/]/.test(value) : !value.startsWith('/')) fail('Absolute local directory required');
  if (/^[\\/]{2}/.test(value)) fail('Network paths are not allowed');
  const full = path.resolve(value).replace(/[\\/]+$/, '') || '/';
  if (!fs.statSync(full).isDirectory()) fail('Choose a directory');
  for (let p = full; ; p = path.dirname(p)) {
    if (fs.lstatSync(p).isSymbolicLink()) fail('Choose the actual directory, not a link to it');
    if (path.dirname(p) === p) break;
  }
  return full;
}
function existingHome(value) {
  const full = path.resolve(value).replace(/[\\/]+$/, '');
  return fs.existsSync(full) ? plainDirectory(full) : full;
}
function makePrivate(dir) {
  fs.mkdirSync(dir, { recursive: true });
  if (WINDOWS) {
    const who = spawnSync('whoami', [], { encoding: 'utf8', windowsHide: true }).stdout.trim();
    const done = who && spawnSync('icacls', [dir, '/inheritance:r', '/grant:r', `${who}:(OI)(CI)F`], { windowsHide: true, stdio: 'ignore' }).status === 0;
    if (!done) fail('Cannot restrict private directory permissions');
  } else fs.chmodSync(dir, 0o700);
}

// ------------------------------------------------------------------ configuration

function parseArgs(argv) {
  const options = {};
  for (let i = 0; i < argv.length; i++) {
    const name = argv[i];
    if (!name.startsWith('--')) fail('Unexpected argument ' + name);
    const key = name.slice(2);
    if (!['enrollment', 'url', 'private', 'hapi', 'hapi-source', 'config', 'release'].includes(key)) fail('Unknown option ' + name);
    options[key] = argv[++i];
    if (options[key] === undefined) fail('Missing value for ' + name);
  }
  if (!options.enrollment || !options.url) fail('Usage: fanxin-client.cjs --enrollment <file> --url <fanxin origin>');
  return options;
}
// HTTPS only, except this machine's own loopback address (the server running its own Agents).
function fanxinOrigin(value) {
  let url;
  try { url = new URL(value); } catch { fail('Invalid Fanxin address'); }
  const loopback = ['127.0.0.1', '[::1]', 'localhost'].includes(url.hostname);
  if (!(url.protocol === 'https:' || (url.protocol === 'http:' && loopback))) fail('Use the HTTPS Fanxin address (HTTP only for 127.0.0.1)');
  if (url.pathname !== '/' || url.search || url.hash || url.username || url.password) fail('Use the Fanxin origin without a path, query or credentials');
  return url.origin;
}
function readEnrollment(file) {
  const config = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (!UUID.test(String(config.device_id))) fail('Invalid enrollment device ID');
  if (!/^[A-Za-z0-9_-]{43}$/.test(String(config.credential)) || !['status', 'history', 'execute'].includes(config.access)) fail('Invalid enrollment credential or scope');
  return config;
}

function configure(argv) {
  const options = parseArgs(argv);
  const enrollment = path.resolve(options.enrollment);
  const config = readEnrollment(enrollment);
  const origin = fanxinOrigin(options.url);
  const privateDir = path.resolve(options.private || path.join(path.dirname(enrollment), 'private-' + config.device_id));
  if (isFilesystemRoot(privateDir) || isProtected(privateDir)) fail('Choose an isolated private directory');
  makePrivate(privateDir);
  plainDirectory(privateDir);
  const isolated = options.config === 'isolated' || config.config_mode !== 'existing' || config.access !== 'execute';
  const homes = {
    hapi: path.join(privateDir, 'hapi'),
    claude: isolated ? path.join(privateDir, 'claude') : existingHome(process.env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), '.claude')),
    codex: isolated ? path.join(privateDir, 'codex') : existingHome(process.env.CODEX_HOME || path.join(os.homedir(), '.codex')),
  };
  if (isProtected(homes.claude) || isProtected(homes.codex)) fail('The learning system is protected');
  for (const dir of Object.values(homes)) fs.mkdirSync(dir, { recursive: true });
  const hapi = path.resolve(options.hapi || process.execPath);
  if (!fs.existsSync(hapi)) fail('The HAPI program was not found: ' + hapi);
  let source = null;
  if (options['hapi-source']) {
    const cli = path.join(path.resolve(options['hapi-source']), 'cli');
    if (!fs.existsSync(path.join(cli, 'src', 'index.ts'))) fail('Not a HAPI source tree: ' + options['hapi-source']);
    source = cli;
  }
  if (options.release !== undefined && !/^[a-f0-9]{64}$/.test(options.release)) fail('Invalid client release');
  return { enrollment, config, origin, privateDir, homes, hapi, source, release: options.release || null };
}

// The environment every HAPI process of this machine starts with: only what it needs, nothing inherited
// that could redirect it or leak into debug logs.
function hapiEnvironment(ctx, extra = {}) {
  const env = { ...process.env };
  for (const name of CLEARED_ENV) delete env[name];
  const headers = { 'X-Fanxin-Device': ctx.config.credential };
  if (ctx.config.access === 'execute') Object.assign(headers, { 'X-Fanxin-Codex-Home': ctx.homes.codex, 'X-Fanxin-Claude-Home': ctx.homes.claude });
  Object.assign(env, {
    HAPI_HOME: ctx.homes.hapi, CODEX_HOME: ctx.homes.codex, CLAUDE_CONFIG_DIR: ctx.homes.claude,
    HAPI_API_URL: ctx.origin, CLI_API_TOKEN: ctx.config.credential, HAPI_EXTRA_HEADERS_JSON: JSON.stringify(headers),
    HAPI_DISABLE_PEER_TOOLS: '1', HAPI_DISABLE_VERSION_HANDOFF: '1',
    // A session started from source on Windows takes 25-45 s to report in; HAPI's default (15 s for Claude Code)
    // kills it first. Past the Hub's own wait the Gateway looks for the late session instead of failing.
    HAPI_RUNNER_WEBHOOK_TIMEOUT_MS: String(STARTUP_WAIT_MS),
  });
  if (ctx.source) {
    // Run from source: the HAPI program acts as Bun for this process and every session it starts, and each of
    // them loads the log redaction first (HAPI re-invokes itself without the bootstrap that would load it).
    env.BUN_BE_BUN = '1';
    const redact = path.join(HERE, 'redact.cjs');
    env.BUN_OPTIONS = '--preload=' + (/\s/.test(redact) ? `"${redact}"` : redact);
  }
  return Object.assign(env, extra);
}
// The command line for one HAPI CLI invocation, compiled or from source.
function hapiCommand(ctx, args) {
  return ctx.source ? [ctx.hapi, ['--cwd', ctx.source, path.join(ctx.source, 'src', 'index.ts'), ...args]] : [ctx.hapi, args];
}
function redactionSelfTest(ctx) {
  const [command, args] = hapiCommand(ctx, ['--version']);
  const result = spawnSync(command, args, { env: hapiEnvironment(ctx, { FANXIN_HAPI_REDACTION_SELFTEST: '1' }), encoding: 'utf8', windowsHide: true, timeout: 60000 });
  if (result.status !== 0 || !String(result.stdout).split(/\r?\n/).includes('FANXIN_HAPI_REDACTION_OK')) {
    fail('HAPI failed the mandatory log-redaction self-test');
  }
}

// ------------------------------------------------------------------ Fanxin API

function api(ctx) {
  const headers = { Authorization: 'Bearer ' + ctx.config.credential, 'X-Fanxin-Manager-Protocol': PROTOCOL };
  if (ctx.release) headers['X-Fanxin-Client-Release'] = ctx.release;
  if (ctx.scripts) headers['X-Fanxin-Client-Scripts'] = ctx.scripts;
  if (ctx.fanxinHome) headers['X-Fanxin-Home-Folder'] = ctx.fanxinHome;
  return async (route, body) => {
    const response = await fetch(ctx.origin + route, {
      method: body === undefined ? 'GET' : 'POST',
      headers: body === undefined ? headers : { ...headers, 'Content-Type': 'application/json; charset=utf-8' },
      body: body === undefined ? undefined : typeof body === 'string' ? body : JSON.stringify(body),
      signal: AbortSignal.timeout(20000),
    });
    if (!response.ok) { const error = new Error('Fanxin answered ' + response.status); error.status = response.status; throw error; }
    return response.json();
  };
}

// The folders Fanxin allows: validated here, acknowledged, and passed to the Runner as its workspace roots.
async function runnerConfiguration(ctx, call) {
  const manifest = await call('/cli/fanxin/workspaces');
  if (!/^[a-f0-9]{64}$/.test(String(manifest.revision)) || !Array.isArray(manifest.workspaces) || manifest.workspaces.length > 16) {
    fail('Invalid workspace configuration from Fanxin');
  }
  const projects = [], results = [];
  for (const workspace of manifest.workspaces) {
    if (!UUID.test(String(workspace.id))) fail('Invalid workspace identity');
    let valid = false;
    try {
      const project = plainDirectory(String(workspace.path));
      if (isFilesystemRoot(project) || isProtected(project)) fail('Protected or whole-drive workspace');
      projects.push(project);
      valid = true;
    } catch (error) {
      console.warn(`Workspace ${workspace.id}: directory unavailable or refused; project access stays blocked.`);
    }
    results.push({ id: String(workspace.id), valid });
  }
  const ack = await call('/cli/fanxin/workspaces', { revision: manifest.revision, results });
  if (ack.validated !== true) fail('Workspace validation was not acknowledged');
  const roots = projects.length ? projects : [(() => { const empty = path.join(ctx.privateDir, '.fanxin-empty-workspaces'); fs.mkdirSync(empty, { recursive: true }); return empty; })()];
  return { revision: manifest.revision, projects, args: ['runner', 'start-sync', ...roots.flatMap(root => ['--workspace-root', root])] };
}

// ------------------------------------------------------------------ finding programs

function searchDirectories(agent) {
  const home = os.homedir();
  const dirs = String(process.env.PATH || '').split(path.delimiter).filter(Boolean);
  if (WINDOWS) {
    dirs.push(path.join(home, '.local', 'bin'), path.join(process.env.APPDATA || '', 'npm'),
      path.join(process.env.LOCALAPPDATA || '', 'Microsoft', 'WindowsApps'), path.join(process.env.LOCALAPPDATA || '', 'Microsoft', 'WinGet', 'Links'));
  } else {
    dirs.push(path.join(home, '.local', 'bin'), path.join(home, '.npm-global', 'bin'), path.join(home, '.bun', 'bin'),
      path.join(home, '.yarn', 'bin'), '/usr/local/bin', '/opt/homebrew/bin', '/usr/bin');
    if (agent === 'claude') dirs.push(path.join(home, '.claude', 'local'));
  }
  return dirs;
}
// Folders with a wildcard part (versioned installs), expanded one level: "<dir>/<prefix>*/<rest>".
function expand(pattern) {
  const parts = pattern.split(/[\\/]/), star = parts.findIndex(part => part.includes('*'));
  if (star < 0) return [pattern];
  const base = parts.slice(0, star).join(path.sep) || path.sep, [prefix, suffix] = parts[star].split('*');
  let names = [];
  try { names = fs.readdirSync(base).filter(name => name.startsWith(prefix) && name.endsWith(suffix)); } catch { return []; }
  return names.flatMap(name => expand(path.join(base, name, ...parts.slice(star + 1))));
}
function executable(file) {
  try {
    if (!fs.statSync(file).isFile()) return false;
    if (WINDOWS) return /\.(exe|cmd|bat)$/i.test(file);
    fs.accessSync(file, fs.constants.X_OK);
    return true;
  } catch { return false; }
}
// Every installed copy, the one a plain command starts first.
function candidates(agent) {
  const name = COMMANDS[agent], found = [], seen = new Set();
  const add = file => {
    if (!executable(file)) return;
    const full = path.resolve(file);
    if (isProtected(full) || seen.has(sameCase(full))) return;
    seen.add(sameCase(full)); found.push(full);
  };
  for (const dir of searchDirectories(agent)) {
    for (const file of WINDOWS ? ['.exe', '.cmd', '.bat'].map(ext => path.join(dir, name + ext)) : [path.join(dir, name)]) add(file);
  }
  if (WINDOWS && agent === 'claude') {
    for (const file of [...expand(path.join(process.env.LOCALAPPDATA || '', 'Microsoft', 'WinGet', 'Packages', 'Anthropic.ClaudeCode*', 'claude.exe')),
      ...expand(path.join(process.env.APPDATA || '', 'Claude', 'claude-code', '*', 'claude.exe'))]) add(file);
  }
  if (WINDOWS && agent === 'codex') {
    for (const file of expand(path.join(os.homedir(), '.vscode', 'extensions', 'openai.chatgpt-*', 'bin', '*', 'codex.exe'))) add(file);
  }
  return found;
}
function killTree(child) {
  if (!child.pid) return;
  if (WINDOWS) spawnSync('taskkill', ['/T', '/F', '/PID', String(child.pid)], { windowsHide: true, stdio: 'ignore' });
  else { try { process.kill(-child.pid, 'SIGKILL'); } catch { try { child.kill('SIGKILL'); } catch {} } }
}
// The probe gets no secrets and nothing it starts outlives it.
function probeEnvironment() {
  const env = { ...process.env };
  for (const key of Object.keys(env)) if (/(TOKEN|API_KEY|SECRET|PASSWORD|AUTHORIZATION|HAPI_EXTRA_HEADERS)/i.test(key)) delete env[key];
  return env;
}
function spawnProgram(file, args, options) {
  if (WINDOWS && /\.(cmd|bat)$/i.test(file)) {
    if ([file, ...args].some(arg => /["%&|<>^\r\n]/.test(arg))) throw new Error('Unsafe program path');
    return spawn(process.env.ComSpec || 'cmd.exe', ['/d', '/s', '/c', `"${[file, ...args].map(a => `"${a}"`).join(' ')}"`],
      { ...options, windowsVerbatimArguments: true });
  }
  return spawn(file, args, options);
}
function versionOf(file) {
  return new Promise(resolve => {
    let child;
    try { child = spawnProgram(file, ['--version'], { env: probeEnvironment(), windowsHide: true, detached: !WINDOWS, stdio: ['ignore', 'pipe', 'ignore'] }); }
    catch { resolve({ version: '', status: 'failed' }); return; }
    let output = '', settled = false;
    const finish = result => { if (!settled) { settled = true; clearTimeout(timer); resolve(result); } };
    // A large native binary can take a few seconds on its first, cold start.
    const timer = setTimeout(() => { killTree(child); finish({ version: '', status: 'timeout' }); }, 6000);
    child.stdout.on('data', chunk => { if (output.length < 4096) output += chunk; });
    child.on('error', () => finish({ version: '', status: 'failed' }));
    child.on('close', code => {
      if (code !== 0) return finish({ version: '', status: 'failed' });
      const match = VERSION.exec(output);
      const version = match && match[0].length <= 64 ? match[0] : '';
      finish({ version, status: version ? 'ok' : 'unknown' });
    });
  });
}
async function scan() {
  const entries = [];
  for (const agent of Object.keys(COMMANDS)) {
    const paths = candidates(agent);
    const entry = { agent, found: paths.length > 0, path: '', version: '', version_status: 'missing' };
    if (paths.length) {
      const probed = [];
      for (const file of paths.slice(0, CHOOSABLE.has(agent) ? 6 : 1)) {
        const result = await versionOf(file);
        probed.push({ path: file, version: result.version, version_status: result.status });
      }
      Object.assign(entry, { path: probed[0].path, version: probed[0].version, version_status: probed[0].version_status });
      if (probed.length > 1) entry.candidates = probed;
    }
    entries.push(entry);
  }
  return entries;
}

// The copy of Codex / Claude Code the person chose on the management page; anything else is ignored.
function validAgentPath(agent, value) {
  if (!CHOOSABLE.has(agent) || typeof value !== 'string' || !value) return null;
  if (WINDOWS ? !/^[A-Za-z]:\\/.test(value) || /^\\\\/.test(value) || !new RegExp(`^${agent}\\.(exe|cmd|bat)$`, 'i').test(path.basename(value))
    : !value.startsWith('/') || path.basename(value) !== agent) return null;
  if (!executable(value)) return null;
  const full = path.resolve(value);
  return isProtected(full) ? null : full;
}
function chosenPaths(state) {
  const chosen = {};
  for (const [agent, value] of Object.entries((state && state.agent_paths) || {})) {
    const valid = validAgentPath(agent, value);
    if (valid) chosen[agent] = valid;
  }
  return chosen;
}
function agentCommand(agent, chosen) {
  if (!HISTORY_COMMANDS[agent]) fail('This Agent has no readable history');
  if (chosen[agent]) return chosen[agent];
  const found = candidates(agent);
  if (!found.length) fail('The Agent program was not found on this host');
  return found[0];
}

// ------------------------------------------------------------------ folders from an Agent's own history

function localDirectory(value, ctx) {
  try {
    const full = plainDirectory(value);
    if (isFilesystemRoot(full) || isProtected(full)) return null;
    const home = path.resolve(os.homedir());
    if (sameCase(full) === sameCase(home) || sameCase(full) === sameCase(ctx.privateDir) || sameCase(full).startsWith(sameCase(ctx.privateDir) + path.sep)) return null;
    return full;
  } catch { return null; }
}
function findWorkspaces(ctx, agent) {
  if (!CHOOSABLE.has(agent)) fail('Only Codex and Claude Code record their folders');
  const homes = [...new Set([ctx.homes[agent], path.join(ctx.privateDir, agent)])];
  const sub = agent === 'codex' ? 'sessions' : 'projects', depth = agent === 'codex' ? 3 : 1;
  const folderOk = name => agent === 'codex' ? /^[0-9]{2,4}$/.test(name) : true;
  const fileOk = name => agent === 'codex' ? /^rollout-.*\.jsonl$/.test(name) : name.endsWith('.jsonl');
  const seen = new Set(), found = [], started = Date.now();
  let read = 0;
  const byTime = dir => names => names.map(name => { try { return { name, time: fs.statSync(path.join(dir, name)).mtimeMs }; } catch { return null; } }).filter(Boolean);
  for (const home of homes) {
    let root;
    try { root = plainDirectory(path.join(home, sub)); } catch { continue; }
    const pending = [{ dir: root, level: 0 }];
    while (pending.length && found.length < 64 && read < 250 && Date.now() - started < 20000) {
      const { dir, level } = pending.pop();
      let names;
      try { names = fs.readdirSync(dir); } catch { continue; }
      if (level < depth) {
        const children = byTime(dir)(names.filter(name => folderOk(name) && (() => { try { const s = fs.lstatSync(path.join(dir, name)); return s.isDirectory() && !s.isSymbolicLink(); } catch { return false; } })()))
          .sort((a, b) => a.time - b.time).slice(-64);
        for (const child of children) pending.push({ dir: path.join(dir, child.name), level: level + 1 });
        continue;
      }
      const files = byTime(dir)(names.filter(fileOk)).sort((a, b) => b.time - a.time).slice(0, 64);
      for (const file of files) {
        if (found.length >= 64 || read >= 250 || Date.now() - started >= 20000) break;
        read++;
        // Only a bounded prefix, to find the working directory; session content never leaves this machine.
        let text = '';
        try {
          const handle = fs.openSync(path.join(dir, file.name), 'r');
          try { const buffer = Buffer.alloc(131072); text = buffer.subarray(0, fs.readSync(handle, buffer, 0, buffer.length, 0)).toString('utf8'); }
          finally { fs.closeSync(handle); }
        } catch { continue; }
        for (const line of text.split(/\r?\n/).slice(0, 32)) {
          let record;
          try { record = JSON.parse(line); } catch { continue; }
          const cwd = agent === 'claude' ? record.cwd : record.type === 'session_meta' ? record.payload && record.payload.cwd : undefined;
          if (typeof cwd !== 'string') continue;
          const project = localDirectory(cwd, ctx);
          if (project && !seen.has(sameCase(project))) { seen.add(sameCase(project)); found.push(project); }
          break;
        }
      }
    }
  }
  return found;
}

// ------------------------------------------------------------------ helper scripts (history, Claude quota)

// Runs one of the reader scripts beside this file with the HAPI runtime and returns its last line of JSON.
function runReader(ctx, script, args, extra, limit) {
  return new Promise((resolve, reject) => {
    const env = hapiEnvironment(ctx, { BUN_BE_BUN: '1', FANXIN_HAPI_ENROLLMENT: ctx.enrollment, ...extra });
    delete env.BUN_OPTIONS;
    const child = spawn(ctx.hapi, ['--no-env-file', '--preload', path.join(HERE, 'redact.cjs'), './' + script, ...args],
      { cwd: HERE, env, windowsHide: true, detached: !WINDOWS, stdio: ['ignore', 'pipe', 'pipe'] });
    let output = '', errors = '';
    const timer = setTimeout(() => { killTree(child); reject(new Error('Timed out')); }, limit);
    child.stdout.on('data', chunk => { output += chunk; });
    child.stderr.on('data', chunk => { if (errors.length < 8192) errors += chunk; });
    child.on('error', error => { clearTimeout(timer); reject(error); });
    child.on('close', code => {
      clearTimeout(timer);
      if (code !== 0) return reject(new Error(errors.trim() || 'Exited with ' + code));
      const last = output.split(/\r?\n/).filter(line => line.trim()).pop();
      if (!last) return reject(new Error('The reader returned nothing'));
      resolve(last);
    });
  });
}
function readHistory(ctx, action, chosen) {
  const mode = action.action === 'import-history' ? 'import' : 'list';
  const args = [mode, String(action.agent), String(action.project), ...(mode === 'import' ? [String(action.session)] : [])];
  const extra = {};
  if (!FILE_HISTORY.has(String(action.agent))) extra.FANXIN_AGENT_COMMAND = agentCommand(String(action.agent), chosen);
  if (action.title) extra.FANXIN_HISTORY_TITLE = String(action.title);
  return runReader(ctx, 'Agent-History.cjs', args, extra, mode === 'import' ? 150000 : 45000);
}
// Claude Code's own usage report (plan, 5-hour and weekly limits): the one place Fanxin reads that subscription from.
function readClaudeUsage(ctx, chosen) {
  return runReader(ctx, 'Claude-Usage.cjs', [], { FANXIN_AGENT_COMMAND: agentCommand('claude', chosen) }, 40000);
}
const USAGE_EVERY = 5 * 60000, USAGE_AFTER_FAILURE = 30 * 60000;

// ------------------------------------------------------------------ signing an Agent's CLI in from Fanxin
// The unmodified CLI runs its own sign-in with pipes. Only its sign-in link (and Codex's one-time code) goes to Fanxin;
// the code a person pastes there comes back and is written to the CLI's stdin. Nothing else it prints leaves this
// machine (it may echo the code), and no credential passes through Fanxin: the CLI stores its own login.
const LOGIN = {
  claude: { args: ['auth', 'login', '--claudeai'], paste: true, status: ['auth', 'status', '--json'] },
  codex: { args: ['login', '--device-auth'], paste: false, status: ['login', 'status'] },
  agy: { args: ['acp', '--login'], paste: true, status: null },
};
const LOGIN_TIMEOUT = 10 * 60 * 1000;
function plainText(text) {
  return String(text).replace(/\x1b\[[0-?]*[ -\/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, '');
}
// Only the provider's own sign-in pages: an https address on its host, with no login or port in it.
function loginUrl(agent, value) {
  if (!/^https:\/\/[^\s#]+$/.test(value)) return null;
  let url;
  try { url = new URL(value); } catch { return null; }
  if (url.username || url.password || url.port) return null;
  const host = url.hostname.toLowerCase();
  const ok = agent === 'claude' ? /(^|\.)(claude\.ai|claude\.com|anthropic\.com)$/.test(host)
    : agent === 'codex' ? host === 'auth.openai.com' && /^\/codex\/device\/?$/.test(url.pathname) && !url.search
    : agent === 'agy' ? host === 'accounts.google.com' : false;
  return ok ? url.href : null;
}
// The sign-in link (and Codex's code) once the lines carrying them have arrived whole.
function loginPrompt(agent, output) {
  const lines = plainText(output).split(/\r?\n/).slice(0, -1).map(line => line.trim());
  for (let i = 0; i < lines.length; i++) {
    for (const match of lines[i].matchAll(/https:\/\/[^\s"'<>]+/g)) {
      const link = loginUrl(agent, match[0].replace(/[),.;]+$/, ''));
      if (!link) continue;
      if (agent !== 'codex') return { link };
      const rest = [lines[i].slice(match.index + match[0].length), ...lines.slice(i + 1)];
      const code = rest.map(line => (line.match(/\b[A-Z0-9]{4,8}-[A-Z0-9]{4,8}\b/) || [])[0]).find(Boolean);
      if (code) return { link, user_code: code };
    }
  }
  return null;
}
// Why a sign-in ended without a login, as a short code Fanxin words for the person (never the CLI's own output).
function loginFailure(agent, output) {
  const text = plainText(output);
  if (/(unexpected argument|unrecognized (argument|option)|unknown option).*device-auth/i.test(text)) return 'update-cli';
  if (/device.{0,40}(disabled|not enabled|not allowed)|enable.{0,40}device/i.test(text)) return 'device-auth-disabled';
  if (/expired|expiration|timed out/i.test(text)) return 'expired';
  if (/invalid.{0,20}(code|grant)|bad.{0,10}code|incorrect.{0,20}code/i.test(text)) return 'invalid-code';
  return 'not-finished';
}
// Whether the CLI now reports a login: true, false, or null when it cannot say (Antigravity has no status command).
function loginStatus(file, agent) {
  const args = LOGIN[agent].status;
  if (!args) return Promise.resolve(null);
  return new Promise(resolve => {
    let child, output = '';
    try { child = spawnProgram(file, args, { env: probeEnvironment(), windowsHide: true, detached: !WINDOWS, stdio: ['ignore', 'pipe', 'pipe'] }); }
    catch { resolve(null); return; }
    const timer = setTimeout(() => { killTree(child); resolve(null); }, 20000);
    child.stdout.on('data', chunk => { if (output.length < 16384) output += chunk; });
    child.stderr.on('data', chunk => { if (output.length < 16384) output += chunk; });
    child.on('error', () => { clearTimeout(timer); resolve(null); });
    child.on('close', () => {
      clearTimeout(timer);
      if (agent === 'claude') { try { resolve(JSON.parse(output).loggedIn === true); } catch { resolve(null); } return; }
      resolve(/^(?:logged in|api key configured)\b/im.test(plainText(output)));
    });
  });
}

// ------------------------------------------------------------------ folders (picking one in Fanxin)
// Only folder names leave this machine, never files or their contents. Links, hidden and system folders are skipped,
// protected ones are shown as such and cannot be picked or created in.
const FOLDER_NAME = /^[^\\/:*?"<>|\x00-\x1f]{1,80}$/;
const SKIPPED_FOLDERS = new Set(['$recycle.bin', 'system volume information', 'node_modules', '__pycache__']);
function folderError(error) {
  return error && error.code === 'ENOENT' ? 'not-found' : error && ['EACCES', 'EPERM'].includes(error.code) ? 'denied' : 'failed';
}
function gitBranch(dir) {
  try {
    const head = fs.readFileSync(path.join(dir, '.git', 'HEAD'), 'utf8').trim();
    const match = head.match(/^ref: refs\/heads\/(.{1,200})$/);
    return match ? match[1] : null;
  } catch { return null; }
}
function listFolders(ctx, target) {
  const home = os.homedir();
  if (target === null || target === undefined) {
    // The top: the home folder, then each drive (Windows) or the filesystem root.
    const entries = [{ name: path.basename(home) || home, path: home, git: false }];
    if (WINDOWS) {
      for (const letter of 'CDEFGHIJKLMNOPQRSTUVWXYZ') {
        const drive = letter + ':\\';
        try { if (fs.statSync(drive).isDirectory()) entries.push({ name: letter + ':', path: drive, git: false, drive: true }); } catch {}
      }
    } else entries.push({ name: '/', path: '/', git: false, drive: true });
    return { path: null, parent: null, home, entries };
  }
  if (!path.isAbsolute(target) || target.startsWith('\\\\')) throw Object.assign(new Error('Not a local folder'), { code: 'ENOENT' });
  const full = path.resolve(target);
  const entries = [];
  for (const entry of fs.readdirSync(full, { withFileTypes: true })) {
    if (!entry.isDirectory() || entry.isSymbolicLink() || entry.name.startsWith('.') || entry.name.startsWith('$')
        || SKIPPED_FOLDERS.has(entry.name.toLowerCase())) continue;
    const child = path.join(full, entry.name);
    const git = fs.existsSync(path.join(child, '.git'));
    // Inside a protected folder: neither picked nor opened. Holding one: opened only.
    const inside = path.resolve(child) === path.resolve(ctx.privateDir)
      || PROTECTED.some(p => sameCase(child) === sameCase(p) || sameCase(child).startsWith(sameCase(p) + path.sep));
    const blocked = inside ? 'protected' : isProtected(child) ? 'parent' : null;
    entries.push({ name: entry.name, path: child, git, ...(git ? { branch: gitBranch(child) } : {}), ...(blocked ? { blocked } : {}) });
    if (entries.length >= 500) break;
  }
  entries.sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base', numeric: true }));
  const parent = path.dirname(full);
  return { path: full, parent: parent === full ? null : parent, home, entries };
}
function makeFolder(ctx, parent, name) {
  if (typeof name !== 'string' || !FOLDER_NAME.test(name) || name.trim() !== name || name.endsWith('.') || name === '..') {
    throw Object.assign(new Error('Invalid name'), { folder: 'invalid' });
  }
  if (!path.isAbsolute(parent) || parent.startsWith('\\\\')) throw Object.assign(new Error('Not a local folder'), { code: 'ENOENT' });
  const target = path.join(path.resolve(parent), name);
  if (isProtected(target) || isProtected(parent)) throw Object.assign(new Error('Protected'), { folder: 'protected' });
  if (fs.existsSync(target)) throw Object.assign(new Error('Exists'), { folder: 'exists' });
  if (!fs.statSync(parent).isDirectory()) throw Object.assign(new Error('Not a folder'), { code: 'ENOENT' });
  fs.mkdirSync(target);
  return { path: target };
}

// ------------------------------------------------------------------ updates from the page

// The scripts this client is made of; the server serves the same list and computes the version the same way.
const CLIENT_SCRIPTS = ['fanxin-client.cjs', 'redact.cjs', 'Agent-History.cjs', 'Claude-Usage.cjs', 'Import-ClaudeHistory.cjs'];
const sha256 = data => require('node:crypto').createHash('sha256').update(data).digest('hex');
function scriptsVersion(dir = HERE) {
  const lines = CLIENT_SCRIPTS.map(name => {
    let hash = '';
    try { hash = sha256(fs.readFileSync(path.join(dir, name))); } catch {}
    return `${name}\0${hash}\n`;
  });
  return sha256(lines.join(''));
}
// Replace this client's scripts with the served ones. Every file must match its hash, the set must match the version
// the page asked for, and every script must compile, before any file is touched; the previous files stay as .old.
function applyScripts(served, expected, dir = HERE) {
  if (!served || !Array.isArray(served.files) || served.version !== expected) fail('Update stopped: the server has a different client version now; try again');
  const files = new Map();
  for (const file of served.files) {
    if (!file || !CLIENT_SCRIPTS.includes(file.name) || files.has(file.name) || typeof file.data !== 'string') fail('Update stopped: unexpected file list');
    const data = Buffer.from(file.data, 'base64');
    if (sha256(data) !== file.sha256) fail('Update stopped: file hash mismatch');
    try { new (require('node:vm').Script)(data.toString('utf8'), { filename: file.name }); }
    catch (error) { fail('Update stopped: ' + file.name + ' does not compile'); }
    files.set(file.name, { data, sha256: file.sha256 });
  }
  if (files.size !== CLIENT_SCRIPTS.length) fail('Update stopped: unexpected file list');
  const version = sha256(CLIENT_SCRIPTS.map(name => `${name}\0${files.get(name).sha256}\n`).join(''));
  if (version !== expected) fail('Update stopped: version mismatch');
  for (const [name, file] of files) fs.writeFileSync(path.join(dir, name + '.new'), file.data);
  for (const name of files.keys()) {
    const target = path.join(dir, name);
    if (fs.existsSync(target)) fs.copyFileSync(target, target + '.old');
    fs.renameSync(target + '.new', target);
  }
  return version;
}
// Run the updated scripts: a new copy of this client starts as a child with the same arguments and output, and this
// process stays only to pass on its exit (a Task Scheduler task ends the processes of a finished run, so the new
// copy cannot outlive this one).
function runUpdated() {
  const child = spawn(process.execPath, [...process.execArgv, ...process.argv.slice(1)], { stdio: 'inherit', env: process.env, windowsHide: true });
  for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => child.kill(signal));
  return new Promise(resolve => child.on('exit', code => resolve(code ?? 1)));
}

// ------------------------------------------------------------------ manager

function lock(ctx) {
  const file = path.join(ctx.privateDir, 'manager.lock');
  try {
    const previous = Number(fs.readFileSync(file, 'utf8'));
    if (previous && previous !== process.pid) { try { process.kill(previous, 0); fail('Fanxin client is already running'); } catch (error) { if (error instanceof Refused) throw error; } }
  } catch (error) { if (error instanceof Refused) throw error; }
  fs.writeFileSync(file, String(process.pid));
  return () => { try { if (Number(fs.readFileSync(file, 'utf8')) === process.pid) fs.unlinkSync(file); } catch {} };
}

async function manage(ctx) {
  // The machine's own Fanxin folder: each Bot that needs no project works in a subfolder of it.
  if (ctx.config.access === 'execute') {
    const home = path.join(os.homedir(), 'Fanxin');
    try { fs.mkdirSync(home, { recursive: true }); if (!isProtected(home)) ctx.fanxinHome = home; } catch {}
  }
  ctx.scripts = scriptsVersion();
  const call = api(ctx);
  const statusFile = path.join(ctx.privateDir, 'manager-status.json');
  const status = state => { try { fs.writeFileSync(statusFile, JSON.stringify({ state, at: new Date().toISOString() })); } catch {} };
  const report = (id, state, extra = {}) => call('/cli/fanxin/manager', { id, state, ...extra });
  const reason = error => String(error && error.message || error).replace(/[\x00-\x1f]/g, ' ').slice(0, 180).trim();
  let runner = null, chosen = {}, pathsRevision = '', revision = '', stopping = false, endSessions = false;
  const logins = new Map();
  // Subscriptions are read here every few minutes (and at once when someone asks), beside everything else.
  let usageNext = 0, usageBusy = false;
  const readSubscriptions = () => {
    usageBusy = true;
    readClaudeUsage(ctx, chosen)
      .then(json => call('/cli/fanxin/subscriptions', `{"harness":"claude","reading":${json}}`).then(() => { usageNext = Date.now() + USAGE_EVERY; }))
      .catch(error => { usageNext = Date.now() + USAGE_AFTER_FAILURE; return call('/cli/fanxin/subscriptions', { harness: 'claude', error: reason(error) }); })
      .catch(() => {})
      .finally(() => { usageBusy = false; });
  };
  const endLogin = (id, entry) => { entry.done = true; clearTimeout(entry.timer); logins.delete(id); killTree(entry.child); };
  const startLogin = async action => {
    const id = String(action.id), agent = String(action.agent), spec = LOGIN[agent];
    try { await report(id, 'running'); } catch { return; }
    let file = null;
    try { file = spec && (chosen[agent] || candidates(agent)[0]); } catch {}
    if (!file) { try { await report(id, 'failed', { error: 'not-installed' }); } catch {} return; }
    let child;
    try { child = spawnProgram(file, spec.args, { env: probeEnvironment(), windowsHide: true, detached: !WINDOWS, stdio: ['pipe', 'pipe', 'pipe'] }); }
    catch { try { await report(id, 'failed', { error: 'start-failed' }); } catch {} return; }
    const entry = { child, agent, output: '', linked: false, done: false, started: Date.now(), timer: null };
    logins.set(id, entry);
    const finish = async (state, error) => {
      if (entry.done) return;
      endLogin(id, entry);
      try { await report(id, state, error ? { error } : {}); } catch {}
    };
    entry.timer = setTimeout(() => finish('failed', 'expired'), LOGIN_TIMEOUT);
    const read = chunk => {
      if (entry.output.length < 65536) entry.output += chunk;
      if (entry.linked) return;
      const prompt = loginPrompt(agent, entry.output);
      if (prompt) { entry.linked = true; call('/cli/fanxin/login', { id, event: 'link', ...prompt }).catch(() => {}); }
    };
    child.stdout.on('data', read);
    child.stderr.on('data', read);
    child.stdin.on('error', () => {});
    child.on('error', () => finish('failed', 'start-failed'));
    child.on('close', async code => {
      if (entry.done) return;
      const signedIn = await loginStatus(file, agent);
      if (signedIn === true || signedIn === null && code === 0) await finish('completed');
      else await finish('failed', loginFailure(agent, entry.output));
    });
  };

  const startRunner = async () => {
    const configuration = await runnerConfiguration(ctx, call);
    revision = configuration.revision;
    const extra = { FANXIN_HAPI_WORKSPACE_ROOTS: JSON.stringify(configuration.projects) };
    if (chosen.claude) extra.HAPI_CLAUDE_PATH = chosen.claude;
    if (chosen.codex) extra.HAPI_CODEX_APP_SERVER_BIN = chosen.codex;
    const [command, args] = hapiCommand(ctx, configuration.args);
    const child = spawn(command, args, { env: hapiEnvironment(ctx, extra), windowsHide: true, stdio: ['ignore', 'inherit', 'inherit'] });
    child.exited = false;
    child.on('exit', () => { child.exited = true; });
    child.on('error', () => { child.exited = true; });
    runner = child;
  };
  const stopRunner = async (withSessions = false) => {
    const owned = runner;
    runner = null;
    if (!owned || owned.exited) return;
    // Restarting the Runner (new folders, another program) keeps the native Agent sessions it started running.
    // Turning this machine off ends them too: their credential stops working anyway.
    if (withSessions) { killTree(owned); return; }
    const gone = new Promise(resolve => owned.once('exit', resolve));
    owned.kill();
    await Promise.race([gone, new Promise(resolve => setTimeout(resolve, 10000))]);
  };
  const stop = () => { stopping = true; };
  process.on('SIGINT', stop);
  process.on('SIGTERM', stop);

  try {
    try { const first = await call('/cli/fanxin/manager'); chosen = chosenPaths(first); pathsRevision = String(first.agent_paths_revision || ''); } catch {}
    await startRunner();
    status('connecting');
    let initial = { actions: [] };
    try { initial = await call('/cli/fanxin/manager'); } catch {}
    for (const orphan of (initial.actions || []).filter(a => a.state === 'running')) { try { await report(orphan.id, 'failed'); } catch {} }

    let fastUntil = 0;
    while (!stopping) {
      // While someone is browsing this machine's folders, answer within a second instead of five.
      await new Promise(resolve => setTimeout(resolve, Date.now() < fastUntil ? 800 : 5000));
      const stopFile = path.join(ctx.privateDir, 'stop-request');
      if (fs.existsSync(stopFile)) {
        endSessions = fs.readFileSync(stopFile, 'utf8').trim() === 'disable';
        fs.unlinkSync(stopFile);
        break;
      }
      let state;
      try { state = await call('/cli/fanxin/manager'); }
      catch (error) { status('disconnected'); if ([401, 403, 404].includes(error.status)) break; continue; }
      const actions = state.actions || [];
      if (!usageBusy && (state.read_subscriptions || Date.now() >= usageNext)) readSubscriptions();

      // Folder requests: answered right away, beside everything else, and reported like any other action.
      for (const action of actions.filter(a => a.action === 'list-folders' || a.action === 'make-folder')) {
        fastUntil = Date.now() + 90000;
        let state = 'completed', extra;
        try {
          extra = { result: action.action === 'list-folders' ? listFolders(ctx, action.path) : makeFolder(ctx, action.path, action.name) };
        } catch (error) { state = 'failed'; extra = { error: error.folder || folderError(error) }; }
        try { await report(String(action.id), state, extra); } catch {}
      }

      // Sign-ins run beside everything else: new ones start, pasted codes go to the CLI, cancelled ones end.
      for (const action of actions.filter(a => a.action === 'agent-login')) {
        const entry = logins.get(String(action.id));
        if (action.state === 'pending' && !entry) await startLogin(action);
        else if (entry && typeof action.code === 'string' && LOGIN[entry.agent].paste && entry.child.stdin.writable) {
          entry.child.stdin.write(action.code.replace(/[\r\n]+/g, '') + '\n');
        }
      }
      for (const [id, entry] of [...logins]) {
        if (!actions.some(a => String(a.id) === id) && Date.now() - entry.started > 15000) endLogin(id, entry);
      }

      const update = actions.find(a => a.state === 'pending' && a.action === 'update-client');
      if (update && !state.busy) {
        let updated = false;
        try {
          await report(update.id, 'running');
          if (typeof update.scripts !== 'string') fail('Update this client by running its installer again');
          applyScripts(await call('/cli/fanxin/client-scripts'), update.scripts);
          updated = true;
          await report(update.id, 'completed');
        } catch (error) { if (!updated) { try { await report(update.id, 'failed', { error: reason(error) }); } catch {} } }
        if (updated) {
          // Come back as the new version once the Runner has stopped (see runUpdated).
          console.warn('Client updated; restarting');
          ctx.updated = true;
          break;
        }
      }
      const next = actions.find(a => a.state === 'pending' && ['scan', 'find-workspaces', 'list-history', 'import-history'].includes(a.action));
      if (next && !state.busy) {
        const json = ['list-history', 'import-history'].includes(next.action);
        try {
          await report(next.id, 'running');
          if (json) {
            const result = await readHistory(ctx, next, chosen);
            // The reader's own JSON is posted as-is.
            await call('/cli/fanxin/manager', `{"id":${JSON.stringify(String(next.id))},"state":"completed","result":${result}}`);
          } else {
            const result = next.action === 'find-workspaces' ? findWorkspaces(ctx, String(next.agent)) : await scan();
            await report(next.id, 'completed', { result });
          }
        } catch (error) {
          try { await report(next.id, 'failed', json ? { error: reason(error) } : {}); } catch { status('disconnected'); }
        }
      }
      const changed = revision !== state.revision || pathsRevision !== String(state.agent_paths_revision || '');
      if ((changed || !runner || runner.exited) && !state.busy) {
        // Fanxin holds new work while this Runner restarts with its new folders / programs.
        try { await call('/cli/fanxin/apply', {}); } catch { status('waiting-for-idle'); continue; }
        await stopRunner();
        chosen = chosenPaths(state);
        pathsRevision = String(state.agent_paths_revision || '');
        try { await startRunner(); status('applying'); }
        catch (error) { console.warn('Runner not started: ' + reason(error)); status('disconnected'); }
      } else status(changed ? 'waiting-for-idle' : 'connected');
    }
  } finally {
    for (const [id, entry] of [...logins]) endLogin(id, entry);
    await stopRunner(endSessions);
    status('stopped');
  }
}

async function main(argv = process.argv.slice(2)) {
  const ctx = configure(argv);
  if (ctx.config.access !== 'execute') fail('Only machines allowed to run Agents use this client');
  redactionSelfTest(ctx);
  const release = lock(ctx);
  try { await manage(ctx); } finally { release(); }
  return ctx.updated ? runUpdated() : 0;
}

if (require.main === module) {
  main().then(code => process.exit(code), error => { console.error(error instanceof Refused ? error.message : error && error.stack || String(error)); process.exit(1); });
}
module.exports = { fanxinOrigin, readEnrollment, plainDirectory, isProtected, isFilesystemRoot, validAgentPath, chosenPaths, loginPrompt, loginFailure, listFolders, makeFolder,
  candidates, scan, findWorkspaces, hapiCommand, hapiEnvironment, configure, versionOf, scriptsVersion, applyScripts, CLIENT_SCRIPTS, Refused };
