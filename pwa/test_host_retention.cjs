const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(__dirname + '/ui/host.js', 'utf8');
const created = [], messages = [], frames = new Map();
const c = {URL, frames, context:null, location:new URL('https://fanxin.example/monitor'),
  history:{pushState(){},replaceState(){}}, activate(){},
  createFrame(url){const record={url:url.href,ready:true};frames.set(c.key(url),record);created.push(url.pathname);return record;},
  send(record,type,data){messages.push({record,type,data});}};
vm.createContext(c);
vm.runInContext(source.slice(source.indexOf('  const PAGES='),source.indexOf('  function send(')) + source.slice(source.indexOf('  function navigate('),source.indexOf('  const shownName')), c);
c.navigate('/monitor');
assert.deepEqual(created,['/monitor'],'opening a page creates only that document');
c.navigate('/bots?bot=b1');const bots=frames.get('bots');
c.navigate('/machines');const machines=frames.get('machines');
for(let i=0;i<3;i++){
  c.navigate('/monitor',{resume:true});c.navigate('/apis',{resume:true});
  c.navigate('/bots',{resume:true});c.navigate('/machines',{resume:true});
}
assert.equal(frames.get('bots'),bots);assert.equal(frames.get('machines'),machines);
assert.deepEqual(created,['/monitor','/bots','/machines','/apis'],'each page keeps one retained document');
assert.equal(messages.length,0,'resuming tabs must not reload or navigate their documents');
assert.equal(bots.url,'https://fanxin.example/bots?bot=b1','resuming the Bot page keeps the open Bot');
c.navigate('/');
assert.equal(frames.get('bots'),bots,'the home address is the Bot page');
const visibility=source.match(/send\(entry,'visibility',\{active([^\n]*?)\}\);/)[1];
assert.equal(visibility,'','only the page in front counts as visible');
console.log('Host retention: lazy page creation and cached tab resume pass');
