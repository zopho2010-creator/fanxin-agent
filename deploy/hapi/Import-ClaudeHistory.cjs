// One-shot read-only import via HAPI's existing CLI message protocol; never starts an engine.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const os = require('node:os');
const hash = value => crypto.createHash('sha256').update(value).digest('hex');
const home = process.env.HAPI_HOME;
const project = fs.realpathSync(process.argv[2]);
const nativeId = process.argv[3];
const config = JSON.parse(fs.readFileSync(process.env.FANXIN_HAPI_ENROLLMENT, 'utf8'));
if (config.access !== 'history') throw Error('A server-enforced history-only device is required');
const normalized = value => path.resolve(value).toLowerCase();
const roots = JSON.parse(process.env.FANXIN_HAPI_WORKSPACE_ROOTS || '[]');
if (!roots.some(root => normalized(project) === normalized(root) || normalized(project).startsWith(normalized(root) + path.sep))) throw Error('Project outside active workspaces');
const nativeHome = fs.realpathSync(process.env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), '.claude'));
const folder = path.join(nativeHome, 'projects', path.resolve(project).replace(/[^a-zA-Z0-9]/g, '-'));
const names = fs.readdirSync(folder).filter(name => /^[a-f0-9-]{36}\.jsonl$/i.test(name));
if (!nativeId) { console.log(JSON.stringify({sessions:names.map(name=>name.slice(0,-6)),mode:'read-only local discovery'})); process.exit(0); }
if (!names.includes(nativeId + '.jsonl')) throw Error('Native session not found in this project');
const transcript = path.join(folder, nativeId + '.jsonl');
const before = fs.statSync(transcript), bytes = fs.readFileSync(transcript), after = fs.statSync(transcript);
if (before.mtimeMs !== after.mtimeMs || before.size !== after.size || bytes.length > 32 * 1024 * 1024) throw Error('Transcript changed during read or exceeds 32 MiB');
const records = bytes.toString('utf8').split(/\r?\n/).filter(Boolean).map(line=>{try{return JSON.parse(line)}catch{throw Error('Native transcript contains an incomplete or invalid JSON record')}});
const within = value => normalized(value) === normalized(project) || normalized(value).startsWith(normalized(project) + path.sep);
if (records.some(r => r.cwd && !within(r.cwd))) throw Error('Native history has a different project');
if (records.some(r => r.sessionId && r.sessionId !== nativeId)) throw Error('Native history identity mismatch');
const state = JSON.parse(fs.readFileSync(path.join(home,'settings.json'),'utf8'));
if (!state.machineId) throw Error('Start this device Runner once before importing history');
const origin = process.env.HAPI_API_URL;
const parsedOrigin = new URL(origin);
if(parsedOrigin.username||parsedOrigin.password||parsedOrigin.pathname!=='/'||parsedOrigin.search||parsedOrigin.hash||parsedOrigin.protocol!=='https:'&&!['127.0.0.1','localhost'].includes(parsedOrigin.hostname))throw Error('Use an HTTPS Fanxin origin or isolated loopback test origin');
const token = process.env.CLI_API_TOKEN;
async function cli(route, body) {
 const response = await fetch(origin+'/cli/'+route,{method:body?'POST':'GET',headers:{'Authorization':'Bearer '+token,'Content-Type':'application/json','X-Fanxin-Claude-Home':nativeHome},body:body?JSON.stringify(body):undefined,signal:AbortSignal.timeout(20000)});
 if(!response.ok)throw Error('HAPI CLI request rejected: '+response.status);
 return response.json();
}
async function main(){
 const snapshot=hash(bytes),ledgerPath=path.join(home,'claude-history-imports.json');
 const ledger=fs.existsSync(ledgerPath)?JSON.parse(fs.readFileSync(ledgerPath,'utf8')):{};
 const key=hash(path.resolve(nativeHome)+'\0'+project+'\0'+nativeId);
 // shortcut: immutable transcript snapshots only; wrap the native session with HAPI for live synchronization.
 if(ledger[key]&&ledger[key].snapshot!==snapshot)throw Error('Native snapshot changed; automatic history replacement is unavailable');
 if(ledger[key]){console.log(JSON.stringify({sessionId:ledger[key].session,nativeId,mode:'previously acknowledged immutable snapshot'}));return}
 const result=await cli('sessions',{tag:'fanxin-claude-history-'+key,metadata:{path:project,host:os.hostname(),machineId:state.machineId,flavor:'claude',claudeSessionId:nativeId,startedBy:'terminal',lifecycleState:'idle'},agentState:{controlledByUser:true}});
 const sid=result.session.id;
 const rows=records.filter(r=>['user','assistant','system','summary'].includes(r.type)&&!r.isSidechain).map((r,index)=>{
  const raw=r.message?.content;
  const user=r.type==='user'&&!r.isMeta&&r.message?.role==='user'&&(typeof raw==='string'||Array.isArray(raw)&&raw.every(c=>c.type==='text'));
  const content=user?{role:'user',content:{type:'text',text:typeof raw==='string'?raw:raw.map(c=>c.text).join('\n')},meta:{sentFrom:'cli'}}:{role:'agent',content:{type:'output',data:r},meta:{sentFrom:'cli'}};
  return {sid,message:content,historySnapshot:true,localId:'claude-history:'+key+':'+hash(JSON.stringify(r)),createdAt:Number.isFinite(Date.parse(r.timestamp))?Date.parse(r.timestamp):Math.floor(before.mtimeMs)+index};
 });
 if(!rows.length)throw Error('No supported native history records');
 const pending=new Set(rows.map(r=>r.localId));
 const ws=new WebSocket(origin.replace(/^http/,'ws')+'/socket.io/?EIO=4&transport=websocket',{headers:{'X-Fanxin-Device':token}});
 await new Promise((resolve,reject)=>{
  const timeout=setTimeout(()=>{ws.close();reject(Error('Import acknowledgement unknown; retry the same immutable snapshot'))},30000);
  ws.onerror=()=>{clearTimeout(timeout);reject(Error('Native import transport failed'))};
  ws.onmessage=event=>{const packet=String(event.data);
   if(packet==='2'){ws.send('3');return}
   if(packet.startsWith('0')){ws.send('40/cli,'+JSON.stringify({token,clientType:'session-scoped',sessionId:sid}));return}
   if(packet.startsWith('40/cli,')){rows.forEach((row,index)=>ws.send('42/cli,'+index+JSON.stringify(['message',row])));return}
   if(packet.startsWith('43/cli,')){const match=/^43\/cli,(\d+)(.*)$/.exec(packet);if(!match)return;const index=Number(match[1]);
    const ack=JSON.parse(match[2])[0];if(!ack?.ok||ack.localId!==rows[index]?.localId){clearTimeout(timeout);ws.close();reject(Error('Hub rejected a native history record'));return}
    pending.delete(ack.localId);if(!pending.size){clearTimeout(timeout);ws.close();resolve()}}
  };
 });
 ledger[key]={snapshot,session:sid};const temporary=ledgerPath+'.tmp';fs.writeFileSync(temporary,JSON.stringify(ledger),{mode:0o600});fs.renameSync(temporary,ledgerPath);
 console.log(JSON.stringify({sessionId:sid,nativeId,records:rows.length,mode:'read-only persisted snapshot',acknowledged:true}));
}
main().catch(error=>{console.error(error.message);process.exitCode=1});
