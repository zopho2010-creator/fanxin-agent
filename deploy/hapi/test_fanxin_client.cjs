// Cross-platform Fanxin client: address and path rules, program discovery, folders from Agent history.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
// Folders that must never be used come from FANXIN_PROTECTED_PATHS (read when the client loads).
const PROTECTED_DIR = path.join(os.tmpdir(), 'fanxin-protected-area');
process.env.FANXIN_PROTECTED_PATHS = PROTECTED_DIR;
const client = require('./fanxin-client.cjs');

const WINDOWS = process.platform === 'win32';
const refused = fn => assert.throws(fn, client.Refused);

// HTTPS only, except this machine's own loopback address.
assert.equal(client.fanxinOrigin('https://fanxin.example/'), 'https://fanxin.example');
assert.equal(client.fanxinOrigin('http://127.0.0.1:8080'), 'http://127.0.0.1:8080');
assert.equal(client.fanxinOrigin('http://localhost:8080/'), 'http://localhost:8080');
assert.equal(client.fanxinOrigin('http://[::1]:8080'), 'http://[::1]:8080');
for (const bad of ['http://fanxin.example', 'http://192.168.1.2:8080', 'https://fanxin.example/app', 'https://u:p@fanxin.example', 'https://fanxin.example/?x=1', 'ftp://127.0.0.1', 'nonsense']) {
  refused(() => client.fanxinOrigin(bad));
}

// Enrollment shape.
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'fanxin-client-'));
try {
  const enrollment = path.join(temp, 'enrollment.json');
  const good = { device_id: '11111111-2222-4333-8444-555555555555', credential: 'a'.repeat(43), access: 'execute', config_mode: 'existing' };
  fs.writeFileSync(enrollment, JSON.stringify(good));
  assert.equal(client.readEnrollment(enrollment).access, 'execute');
  for (const bad of [{ ...good, device_id: 'x' }, { ...good, credential: 'short' }, { ...good, access: 'root' }]) {
    fs.writeFileSync(enrollment, JSON.stringify(bad));
    refused(() => client.readEnrollment(enrollment));
  }

  // Directories: absolute, real, never a link, a filesystem root or the protected learning system.
  const project = path.join(temp, 'project');
  fs.mkdirSync(project);
  assert.equal(client.plainDirectory(project), path.resolve(project));
  refused(() => client.plainDirectory('relative/path'));
  refused(() => client.plainDirectory(WINDOWS ? '\\\\server\\share' : '//server/share'));
  assert.throws(() => client.plainDirectory(path.join(temp, 'missing')));
  const link = path.join(temp, 'link');
  try { fs.symlinkSync(project, link, 'junction'); refused(() => client.plainDirectory(link)); } catch (error) { if (!(error instanceof assert.AssertionError) && error.code !== 'EPERM') throw error; }
  assert.ok(client.isFilesystemRoot(WINDOWS ? 'C:\\' : '/'));
  assert.ok(!client.isFilesystemRoot(project));
  assert.ok(client.isProtected(path.join(PROTECTED_DIR, 'x')));
  assert.ok(client.isProtected(PROTECTED_DIR));
  assert.ok(!client.isProtected(project));

  // Program choice: only Codex / Claude Code, only a real executable with that name.
  const bin = path.join(temp, 'bin');
  fs.mkdirSync(bin);
  const claude = path.join(bin, WINDOWS ? 'claude.cmd' : 'claude');
  const other = path.join(bin, WINDOWS ? 'other.cmd' : 'other');
  for (const file of [claude, other]) { fs.writeFileSync(file, WINDOWS ? '@echo 2.3.4\r\n' : '#!/bin/sh\necho "claude 2.3.4"\n'); fs.chmodSync(file, 0o755); }
  assert.equal(client.validAgentPath('claude', claude), path.resolve(claude));
  assert.equal(client.validAgentPath('codex', claude), null, 'the name must match the Agent');
  assert.equal(client.validAgentPath('claude', other), null);
  assert.equal(client.validAgentPath('agy', claude), null, 'only Codex and Claude Code are choosable');
  assert.equal(client.validAgentPath('claude', 'claude'), null, 'relative paths are refused');
  assert.deepEqual(client.chosenPaths({ agent_paths: { claude, codex: other, pi: claude } }), { claude: path.resolve(claude) });

  // Discovery finds the program on PATH and reads its version, without inheriting secrets.
  const savedPath = process.env.PATH;
  process.env.PATH = bin + path.delimiter + savedPath;
  try {
    const found = client.candidates('claude');
    assert.equal(found[0], path.resolve(claude));
  } finally { process.env.PATH = savedPath; }

  // Folders from Claude Code's history: the cwd of recent sessions, never the home, private dir or a protected one.
  const home = path.join(temp, 'claude-home');
  const sessions = path.join(home, 'projects', 'encoded');
  fs.mkdirSync(sessions, { recursive: true });
  const write = (name, cwd) => fs.writeFileSync(path.join(sessions, name), JSON.stringify({ type: 'summary' }) + '\n' + JSON.stringify({ cwd }) + '\n');
  write('a.jsonl', project);
  write('b.jsonl', os.homedir());
  write('c.jsonl', path.join(temp, 'missing'));
  write('d.jsonl', 'relative');
  const ctx = { homes: { claude: home, codex: path.join(temp, 'codex-home') }, privateDir: path.join(temp, 'private') };
  fs.mkdirSync(ctx.privateDir);
  assert.deepEqual(client.findWorkspaces(ctx, 'claude'), [path.resolve(project)]);
  refused(() => client.findWorkspaces(ctx, 'agy'));

  // Codex keeps sessions under sessions/YYYY/MM/DD with a session_meta line.
  const codexDay = path.join(ctx.homes.codex, 'sessions', '2026', '12', '01');
  fs.mkdirSync(codexDay, { recursive: true });
  fs.writeFileSync(path.join(codexDay, 'rollout-1.jsonl'), JSON.stringify({ type: 'session_meta', payload: { cwd: project } }) + '\n');
  assert.deepEqual(client.findWorkspaces(ctx, 'codex'), [path.resolve(project)]);

  // Folder picking: only folders, no links, hidden or system folders; Git repositories with their branch.
  const browse = path.join(temp, 'browse');
  fs.mkdirSync(path.join(browse, 'repo', '.git'), { recursive: true });
  fs.writeFileSync(path.join(browse, 'repo', '.git', 'HEAD'), 'ref: refs/heads/main\n');
  fs.mkdirSync(path.join(browse, 'Plain'));
  fs.mkdirSync(path.join(browse, '.hidden'));
  fs.mkdirSync(path.join(browse, 'node_modules'));
  fs.writeFileSync(path.join(browse, 'file.txt'), 'x');
  try { fs.symlinkSync(path.join(browse, 'Plain'), path.join(browse, 'link'), 'junction'); } catch {}
  const listing = client.listFolders(ctx, browse);
  assert.deepEqual(listing.entries.map(e => e.name), ['Plain', 'repo']);
  assert.equal(listing.entries[1].git, true);
  assert.equal(listing.entries[1].branch, 'main');
  assert.equal(listing.parent, path.dirname(path.resolve(browse)));
  const top = client.listFolders(ctx, null);
  assert.equal(top.path, null);
  assert.equal(top.entries[0].path, os.homedir());
  assert.throws(() => client.listFolders(ctx, path.join(browse, 'missing')), error => error.code === 'ENOENT');
  assert.equal(client.makeFolder(ctx, browse, 'New one').path, path.join(path.resolve(browse), 'New one'));
  assert.ok(fs.statSync(path.join(browse, 'New one')).isDirectory());
  for (const [name, why] of [['New one', 'exists'], ['a/b', 'invalid'], ['..', 'invalid'], ['trailing.', 'invalid'], [' x', 'invalid']]) {
    assert.throws(() => client.makeFolder(ctx, browse, name), error => error.folder === why, name);
  }

  // From source the HAPI program runs the CLI entry with its project as cwd; compiled it runs directly.
  const sourceCtx = { hapi: '/opt/hapi', source: '/opt/src/cli' };
  assert.deepEqual(client.hapiCommand(sourceCtx, ['runner', 'start-sync']), ['/opt/hapi', ['--cwd', '/opt/src/cli', path.join('/opt/src/cli', 'src', 'index.ts'), 'runner', 'start-sync']]);
  assert.deepEqual(client.hapiCommand({ hapi: '/opt/hapi', source: null }, ['--version']), ['/opt/hapi', ['--version']]);

  // The HAPI environment carries this device's identity and nothing that could redirect it.
  process.env.HAPI_API_URL = 'https://elsewhere.invalid';
  process.env.BUN_OPTIONS = '--inspect';
  const env = client.hapiEnvironment({ config: good, origin: 'http://127.0.0.1:8080', homes: { hapi: '/h', claude: '/c', codex: '/x' }, source: null });
  assert.equal(env.HAPI_API_URL, 'http://127.0.0.1:8080');
  assert.equal(env.BUN_OPTIONS, undefined);
  assert.equal(JSON.parse(env.HAPI_EXTRA_HEADERS_JSON)['X-Fanxin-Device'], good.credential);
  const sourceEnv = client.hapiEnvironment({ config: good, origin: 'http://127.0.0.1:8080', homes: { hapi: '/h', claude: '/c', codex: '/x' }, source: '/opt/src/cli' });
  assert.equal(sourceEnv.BUN_BE_BUN, '1');
  assert.match(sourceEnv.BUN_OPTIONS, /^--preload=.*redact\.cjs"?$/);
  delete process.env.HAPI_API_URL; delete process.env.BUN_OPTIONS;
} finally {
  fs.rmSync(temp, { recursive: true, force: true });
}

(async () => {
  // Version probe on a real script.
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fanxin-probe-'));
  try {
    const file = path.join(dir, WINDOWS ? 'tool.cmd' : 'tool');
    fs.writeFileSync(file, WINDOWS ? '@echo tool 1.2.3\r\n' : '#!/bin/sh\necho "tool 1.2.3"\n');
    fs.chmodSync(file, 0o755);
    assert.deepEqual(await client.versionOf(file), { version: '1.2.3', status: 'ok' });
    const broken = path.join(dir, WINDOWS ? 'broken.cmd' : 'broken');
    fs.writeFileSync(broken, WINDOWS ? '@exit /b 3\r\n' : '#!/bin/sh\nexit 3\n');
    fs.chmodSync(broken, 0o755);
    assert.equal((await client.versionOf(broken)).status, 'failed');
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
  // Signing an Agent in from Fanxin: only the provider's own link (and Codex's code) is taken from the CLI's output.
  const claudeOut = 'Opening browser to sign in…\n\x1b[2mBrowser didn\'t open? Use the url below to sign in:\x1b[0m\n'
    + 'https://claude.ai/oauth/authorize?code=true&client_id=abc&state=xyz\n\nPaste code here if prompted > ';
  assert.deepEqual(client.loginPrompt('claude', claudeOut), { link: 'https://claude.ai/oauth/authorize?code=true&client_id=abc&state=xyz' });
  assert.equal(client.loginPrompt('claude', 'https://claude.ai/oauth/authorize?code=true'), null, 'an unfinished line is not read yet');
  for (const bad of ['https://claude.ai.evil.com/x\n', 'https://user:pw@claude.ai/x\n', 'https://claude.ai:8443/x\n', 'http://claude.ai/x\n', 'https://evil.com/?r=claude.ai\n']) {
    assert.equal(client.loginPrompt('claude', bad), null, bad);
  }
  const codexOut = 'Follow these steps to sign in with ChatGPT using device code authorization:\n\n1. Open this link in your browser and sign in to your account\n'
    + '   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n\n2. Enter this one-time code (expires in 15 minutes)\n   \x1b[94mABCD-12345\x1b[0m\n\n';
  assert.deepEqual(client.loginPrompt('codex', codexOut), { link: 'https://auth.openai.com/codex/device', user_code: 'ABCD-12345' });
  assert.equal(client.loginPrompt('codex', 'https://auth.openai.com/codex/device\n'), null, 'Codex needs its code too');
  assert.equal(client.loginPrompt('codex', 'https://auth.openai.com/codex/device?next=evil\nABCD-12345\n'), null);
  assert.deepEqual(client.loginPrompt('agy', 'Open: https://accounts.google.com/o/oauth2/v2/auth?client_id=x&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback\nEnter code: '),
    { link: 'https://accounts.google.com/o/oauth2/v2/auth?client_id=x&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback' });
  assert.equal(client.loginPrompt('agy', 'https://accounts.google.com.evil.io/auth\n'), null);
  assert.equal(client.loginFailure('codex', "error: unexpected argument '--device-auth' found"), 'update-cli');
  assert.equal(client.loginFailure('codex', 'Device code login is not enabled for this workspace'), 'device-auth-disabled');
  assert.equal(client.loginFailure('claude', 'OAuth error: Invalid code'), 'invalid-code');
  assert.equal(client.loginFailure('claude', 'something else'), 'not-finished');
  // Updates from the page: the served scripts replace this client's only if every hash, the version and the syntax check out.
  {
    const crypto = require('node:crypto');
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fanxin-update-'));
    try {
      for (const name of client.CLIENT_SCRIPTS) fs.writeFileSync(path.join(dir, name), `// old ${name}\n`);
      const before = client.scriptsVersion(dir);
      const hash = data => crypto.createHash('sha256').update(data).digest('hex');
      const serve = change => {
        const files = client.CLIENT_SCRIPTS.map(name => { const data = Buffer.from(`// new ${name}\nmodule.exports = 1;\n`); return { name, sha256: hash(data), data: data.toString('base64') }; });
        if (change) change(files);
        const version = hash(files.map(f => `${f.name}\0${f.sha256}\n`).join(''));
        return { version, files };
      };
      const good = serve();
      refused(() => client.applyScripts(good, 'f'.repeat(64), dir));  // the page asked for another version
      const tampered = serve(files => { files[1].data = Buffer.from('changed').toString('base64'); });
      refused(() => client.applyScripts(tampered, tampered.version, dir));
      const broken = serve(files => { const data = Buffer.from('this is not ( javascript'); files[0].data = data.toString('base64'); files[0].sha256 = hash(data); });
      refused(() => client.applyScripts(broken, broken.version, dir));
      const short = serve(files => files.pop());
      refused(() => client.applyScripts(short, short.version, dir));
      assert.equal(client.scriptsVersion(dir), before, 'a refused update touches nothing');
      assert.equal(client.applyScripts(good, good.version, dir), good.version);
      assert.equal(client.scriptsVersion(dir), good.version, 'the client then reports the served version');
      assert.equal(fs.readFileSync(path.join(dir, 'redact.cjs.old'), 'utf8'), '// old redact.cjs\n', 'the previous files are kept');
      assert.deepEqual(fs.readdirSync(dir).filter(n => n.endsWith('.new')), []);
    } finally { fs.rmSync(dir, { recursive: true, force: true }); }
  }
  console.log('Fanxin client: addresses, enrollment, paths, program discovery and version probe, Agent folders, HAPI environment, sign-in prompts, updates passed');
})().catch(error => { console.error(error); process.exit(1); });
