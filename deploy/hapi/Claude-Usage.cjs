'use strict';
// Reads Claude Code's plan usage (current 5-hour session, weekly limits) through its stream-json control protocol.
// No prompt is sent and no model is called: it only asks the local Claude Code for what its own usage page shows.
// stdout: one JSON line {five_hour, seven_day, seven_day_opus, seven_day_sonnet, subscription_type}; each window is
// {utilization (0-100), resets_at (epoch seconds)} or null. Nothing else (no account, token or path) is printed.
// On failure: one plain line on stderr (never a stack or source excerpt) and exit code 1.
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const executable = process.env.FANXIN_AGENT_COMMAND || 'claude';
const TIMEOUT_MS = 20000;
let settingsFile = null;

function cleanup() { if (settingsFile) { try { fs.unlinkSync(settingsFile); } catch { /* already gone */ } settingsFile = null; } }
function fail(message) {
  cleanup();
  const line = String(message || 'unknown error').split(/\r?\n/).find(text => text.trim()) || 'unknown error';
  process.stderr.write(line.trim().slice(0, 160) + '\n');
  process.exit(1);
}
process.on('uncaughtException', error => fail('Cannot read Claude usage: ' + (error && error.message)));
process.on('unhandledRejection', error => fail('Cannot read Claude usage: ' + (error && error.message)));

function window(value) {
  if (!value || typeof value !== 'object') return null;
  const utilization = Number(value.utilization);
  const resets = Date.parse(value.resets_at);
  if (!Number.isFinite(utilization) || utilization < 0) return null;
  return { utilization: Math.min(100, Math.round(utilization)), resets_at: Number.isFinite(resets) ? Math.floor(resets / 1000) : null };
}

function start() {
  const args = ['--print', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
    '--setting-sources', 'user', '--strict-mcp-config', '--settings'];
  const options = { cwd: os.homedir(), stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true, shell: false };
  let command = executable;
  if (/\.(cmd|bat)$/i.test(executable)) {
    // An npm-installed Claude Code is a .cmd shim, which Windows cannot start without a shell. Keep the command line
    // free of quotes and braces (the settings go in a file) so cmd.exe cannot misread it; every part is quoted.
    settingsFile = path.join(os.tmpdir(), 'fanxin-claude-usage-' + process.pid + '.json');
    fs.writeFileSync(settingsFile, JSON.stringify({ disableAllHooks: true }));
    args.push('"' + settingsFile + '"');
    command = '"' + executable + '"';
    options.shell = true;
  } else {
    args.push(JSON.stringify({ disableAllHooks: true }));
  }
  return spawn(command, args, options);
}

let child;
try {
  child = start();
} catch (error) {
  fail('Cannot start Claude Code (' + path.basename(executable) + '): ' + error.message);
}

let buffer = '';
let stderr = '';
let done = false;

const timer = setTimeout(() => { if (!done) { done = true; child.kill(); fail('Claude Code did not answer the usage request in time'); } }, TIMEOUT_MS);

child.on('error', error => { if (!done) { done = true; clearTimeout(timer); fail('Cannot start Claude Code: ' + error.message); } });
child.stderr.on('data', chunk => { stderr += chunk.toString(); });
child.on('close', code => { if (!done) { done = true; clearTimeout(timer); fail(stderr.trim() || 'Claude Code exited with code ' + code); } });
child.stdout.on('data', chunk => {
  buffer += chunk.toString();
  let index;
  while ((index = buffer.indexOf('\n')) !== -1 && !done) {
    const line = buffer.slice(0, index).trim();
    buffer = buffer.slice(index + 1);
    if (!line.startsWith('{')) continue;
    let message;
    try { message = JSON.parse(line); } catch { continue; }
    if (message.type !== 'control_response' || message.response?.request_id !== 'fanxin-usage') continue;
    done = true;
    clearTimeout(timer);
    if (message.response.subtype !== 'success') {
      child.kill();
      fail(message.response.error || 'This Claude Code does not support usage requests; update Claude Code');
    }
    const body = message.response.response || {};
    const limits = body.rate_limits || {};
    if (body.rate_limits_available === false || !limits) { child.kill(); fail('This Claude login has no plan usage limits'); }
    process.stdout.write(JSON.stringify({
      five_hour: window(limits.five_hour),
      seven_day: window(limits.seven_day),
      seven_day_opus: window(limits.seven_day_opus),
      seven_day_sonnet: window(limits.seven_day_sonnet),
      subscription_type: typeof body.subscription_type === 'string' ? body.subscription_type.slice(0, 40) : null,
    }) + '\n', () => { child.kill(); cleanup(); process.exit(0); });
  }
});
child.stdin.on('error', () => {});
child.stdin.write(JSON.stringify({ type: 'control_request', request_id: 'fanxin-init', request: { subtype: 'initialize' } }) + '\n');
child.stdin.write(JSON.stringify({ type: 'control_request', request_id: 'fanxin-usage', request: { subtype: 'get_usage' } }) + '\n');
