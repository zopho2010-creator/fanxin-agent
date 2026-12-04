const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync(__dirname+'/monitor.html','utf8');
const code=source.slice(source.indexOf('async function loadUsage('),source.indexOf('function selectTab('));
const button={disabled:false,textContent:'刷新'};
const calls=[];
let release;
const context={usageGeneration:0,quotaGeneration:0,usageAbort:null,usageRange:'30d',AbortController,quotaState:{subscriptionsRead:false,agentRead:false,agentError:false},renderOverview(){},
  $(){return button},document:{querySelectorAll(){return []}},
  loadMyUsage(range){calls.push(['tokens',range]);return Promise.resolve()},
  renderAdminUsage(range){calls.push(['users',range]);return new Promise(resolve=>{release=resolve})},
};
vm.createContext(context);vm.runInContext(code,context);
(async()=>{
  const pending=context.loadUsage('30d',true);
  assert.equal(button.disabled,true);assert.equal(button.textContent,'刷新中…');
  assert.deepEqual(calls,[['tokens','30d'],['users','30d']],'the usage page only reads statistics (subscriptions are on /machines, API balances on /apis)');
  release();await pending;
  assert.equal(button.disabled,false);assert.equal(button.textContent,'刷新');
  assert.ok(source.includes('function refreshUsage(){return loadUsage(usageRange,true)}'));
  assert.ok(!source.includes('/api/usage/codex'));
  assert.ok(!source.includes('subsScope')&&!source.includes('apiScope')&&!source.includes('loadAgentQuotas'),'no subscription or API views left on the usage page');
  assert.ok(!source.includes('remaining_percent)}%'));
  console.log('Usage refresh range and button state passed');
})().catch(error=>{console.error(error);process.exitCode=1});
