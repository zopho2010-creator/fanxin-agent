// HAPI 0.35.0 can serialize Axios credentials into debug logs on transport errors.
const fs = require('node:fs');
const path = require('node:path');
const values = [process.env.CLI_API_TOKEN, process.env.FANXIN_HAPI_TOKEN];
for (const [key,value] of Object.entries(process.env)) if (/(?:TOKEN|API_KEY|SECRET|PASSWORD|AUTHORIZATION)$/i.test(key)) values.push(value);
try { values.push(...Object.values(JSON.parse(process.env.HAPI_EXTRA_HEADERS_JSON || '{}'))); } catch {}
const secrets = values.filter(v => typeof v === 'string' && v.length >= 8);
function redact(value) {
  let text = Buffer.isBuffer(value) ? value.toString('utf8') : String(value);
  for (const secret of secrets) text = text.split(secret).join('[REDACTED]');
  return text.replace(/(Bearer\s+)[A-Za-z0-9._~+\/-]+/gi, '$1[REDACTED]')
    .replace(/((?:x-api-key|api_key|apikey|accessToken|authorization|password|secret)["']?\s*:\s*["']?)[^"'\\\s,}]+/gi, '$1[REDACTED]')
    .replace(/([?&](?:key|token|api_key|access_token)=)[^&#\s"']+/gi, '$1[REDACTED]');
}
const append = fs.appendFileSync;
const logs = path.resolve(process.env.HAPI_HOME || '', 'logs') + path.sep;
fs.appendFileSync = function(file, data, ...args) {
  return append.call(this, file, typeof file === 'string' && path.resolve(file).startsWith(logs) ? redact(data) : data, ...args);
};
require('node:module').syncBuiltinESMExports();
for (const output of [process.stdout, process.stderr]) {
  const write = output.write;
  output.write = function(chunk, ...args) { return write.call(this, redact(chunk), ...args); };
}
// Launcher tests this flag before accepting a binary that ignores Bun preloads.
process.env.FANXIN_HAPI_REDACTION_READY = '1';
if (process.env.FANXIN_HAPI_REDACTION_SELFTEST === '1') {
  const probe = path.join(logs, 'redaction-selftest.log');
  fs.mkdirSync(logs, {recursive:true});
  fs.appendFileSync(probe, secrets.join(' ') + ' {"x-api-key":"test-header-value"} https://test.invalid/?key=test-query-value');
  const result = fs.readFileSync(probe, 'utf8');
  if (!secrets.length || secrets.some(secret => result.includes(secret)) || result.includes('test-header-value') || result.includes('test-query-value')) throw Error('HAPI log redaction self-test failed');
  console.log('FANXIN_HAPI_REDACTION_OK');
}
