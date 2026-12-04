const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {execFileSync}=require('node:child_process');
const os=require('node:os');
const root=__dirname;
execFileSync(process.execPath,[path.join(root,'build-ui.cjs'),'--check']);
const css=fs.readFileSync(path.join(root,'ui/system.css'),'utf8').trim();
const js=fs.readFileSync(path.join(root,'ui/shell.js'),'utf8').trim();
const host=fs.readFileSync(path.join(root,'ui/host.js'),'utf8').trim();
const hostCSS=fs.readFileSync(path.join(root,'ui/host.css'),'utf8').trim();
new vm.Script(host,{filename:'host.js'});
const files=['monitor.html','bots.html','resources.html','login.html'];
for(const file of files){
  const html=fs.readFileSync(path.join(root,file),'utf8');
  {
    // Shared files are linked once per document with a hash of their content, never copied inline.
    const version=text=>require('node:crypto').createHash('sha256').update(text.replace(/\r\n/g,'\n')).digest('hex').slice(0,12);
    assert.match(html,new RegExp(`<link rel="stylesheet" href="/ui/system\\.css\\?v=${version(css)}" data-fanxin-ui="[^"]+">`),file+' must use the shared design system');
    assert.match(html,new RegExp(`<script src="/ui/shell\\.js\\?v=${version(js)}" data-fanxin-shell></script>`),file+' must use the shared navigation component');
    if(file!=='login.html'){
      assert.match(html,new RegExp(`<link rel="stylesheet" href="/ui/host\\.css\\?v=${version(hostCSS)}" data-fx-host-style>`));
      assert.match(html,new RegExp(`<script src="/ui/host\\.js\\?v=${version(host)}" data-fx-host></script>`));
    }
    assert.doesNotMatch(html,/<style data-fanxin-ui|<style data-fx-host-style|<script data-fanxin-shell>|<script data-fx-host>/,file+' must not inline shared files');
    // A page's newest style block follows the design system, so it never needs `html body[...]` to win.
    const head=(html.match(/<template data-fx-head>([\s\S]*?)<\/template>/)||html.match(/<head>([\s\S]*?)<\/head>/))[1];
    const system=head.indexOf('data-fanxin-ui="'),pageStyle=head.search(/<style[^>]*\sdata-fx-page-style[\s>]/);
    if(pageStyle>=0){
      assert.ok(system<pageStyle,file+': the design system loads before the data-fx-page-style block');
      assert.ok(head.slice(0,pageStyle).lastIndexOf('<style')<system,file+': older page styles keep loading before the design system');
      assert.doesNotMatch(head,/html body\[data-fx-page=/,file+': page selectors use body[data-fx-page=…] like the design system');
    }else assert.ok(head.lastIndexOf('<style')<system,file+': older page styles keep loading before the design system');
  }
  assert.equal((html.match(/FANXIN_UI_SHELL_START/g)||[]).length,1,'generation must be idempotent');
  if(file!=='login.html')assert.match(html,/<template id="fx-document" data-page="[^"]+">/,'every authenticated document enters the persistent host');
  if(['monitor.html','bots.html','resources.html'].includes(file)){
    const outerHead=html.slice(0,html.indexOf('</head>'));
    assert.match(outerHead,/<link rel="manifest" href="\/manifest\.webmanifest">/,'the browser reads the manifest from the outer document');
  }
  assert.doesNotMatch(html,/user-scalable=no|maximum-scale=1/,'zoom remains accessible');
  for(const script of html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g))new vm.Script(script[1],{filename:file});
}
const manifest=JSON.parse(fs.readFileSync(path.join(root,'manifest.webmanifest'),'utf8'));
assert.equal(manifest.id,'/','the explicit ID keeps installed apps the same app');
assert.equal(manifest.start_url,'/bots','the installed app opens the Bot page');
const routing=host.slice(host.indexOf('  const PAGES='),host.indexOf('  function send('));
const routes=vm.createContext({URL,location:{href:'https://fanxin.example/',origin:'https://fanxin.example'}});vm.runInContext(routing,routes);
for(const [url,result]of [['/','null'],['/agents','null'],['/chat','null'],['/bots','bots'],['/apis','apis'],['/machines','machines'],['/admin','null'],['/monitor','monitor'],['/learn/','null']])assert.equal(String(routes.key(new URL(url,'https://fanxin.example'))),result);
for(const url of ['https://other.example/bots','javascript:alert(1)','/api/me','/agents','/agents?view=workspace','/learn/api/export','/learn/static/app.js','http://[bad'])assert.equal(routes.clean(url),null,'only known same-origin pages enter retained frames');
// The home address is the Bot page (the server also redirects it, keeping an old conversation link).
for(const [url,result]of [['/','/bots'],['/bots?bot=b1','/bots?bot=b1'],['/machines?pair=ABCD-2345','/machines?pair=ABCD-2345']]){const cleaned=routes.clean(url);assert.equal(cleaned.pathname+cleaned.search,result,url);}
// Windows editors must not turn an existing envelope into a nested document.
const temp=fs.mkdtempSync(path.join(os.tmpdir(),'fanxin-ui-crlf-'));
try{
  fs.cpSync(path.join(root,'ui'),path.join(temp,'ui'),{recursive:true});fs.copyFileSync(path.join(root,'build-ui.cjs'),path.join(temp,'build-ui.cjs'));
  for(const file of ['monitor.html','bots.html','resources.html','login.html'])fs.writeFileSync(path.join(temp,file),fs.readFileSync(path.join(root,file),'utf8').replace(/\r?\n/g,'\r\n'));
  execFileSync(process.execPath,[path.join(temp,'build-ui.cjs')]);execFileSync(process.execPath,[path.join(temp,'build-ui.cjs'),'--check']);
  for(const file of ['monitor.html','bots.html','resources.html'])assert.equal((fs.readFileSync(path.join(temp,file),'utf8').match(/<template id="fx-document"/g)||[]).length,1);
}finally{assert.equal(path.dirname(path.resolve(temp)),path.resolve(os.tmpdir()));fs.rmSync(temp,{recursive:true,force:true});}
const initial=js.slice(js.indexOf('  function initial('),js.indexOf('  let returnFocus'));
const ctx=vm.createContext({segmenter:new Intl.Segmenter(undefined,{granularity:'grapheme'})});
vm.runInContext(initial,ctx);
for(const [name,result]of [['👩🏽‍💻 Priya','👩🏽‍💻'],['王秀英','王'],['  dana ','D'],['','?']])assert.equal(ctx.initial(name),result);
const submit=js.slice(js.indexOf('  function shouldSubmit('),js.indexOf('  const paths'));
for(const desktop of [true,false]){
  const keyboard=vm.createContext({matchMedia:()=>({matches:desktop})});vm.runInContext(submit,keyboard);
  assert.equal(keyboard.shouldSubmit({key:'Enter'}),desktop);
  for(const event of [{key:'Enter',shiftKey:true},{key:'Enter',isComposing:true},{key:'Enter',keyCode:229},{key:'a'}])assert.equal(keyboard.shouldSubmit(event),false,'composition, newline and normal typing never submit');
}
console.log('Shared UI: canonical source parity across 5 pages, idempotent generation, script syntax, zoom and Unicode initials pass');

// Changing the password happens in a host dialog on every page (the old profile page is gone).
assert.match(host,/id="fx-password-open"/,'the account menu offers 修改密码');
assert.ok(host.includes("fetch('/api/me/password'"),'the dialog posts to the password endpoint');
assert.ok(host.includes("if(f.next.value!==f.confirm.value)"),'mismatched new passwords never reach the server');
assert.doesNotMatch(host+js,/\/\?view=(profile|settings)/,'nothing links to the retired Chat settings and profile');
for(const file of files){
  const html=fs.readFileSync(path.join(root,file),'utf8');
  assert.doesNotMatch(html,/else window\.FanxinUI\.visit\("\/chat"\)/,'whole-page swipe never navigates to private chat');
  assert.doesNotMatch(html,/touch\.clientX <= 32 && event\.cancelable/,'native edge gesture is not cancelled');
}
console.log('UX regression: password dialog in the host and legacy gesture removal pass');
// The host drawer only lists Bots; the management sub-pages live in each page's own header (adminTabs()), phones included.
{
  const shell=fs.readFileSync(path.join(root,'ui/shell.js'),'utf8'),hostSource=fs.readFileSync(path.join(root,'ui/host.js'),'utf8');
  const fromShell=[...shell.slice(shell.indexOf('const adminTabList')).split('];')[0].matchAll(/key:'(\w+)', label:'([^']+)', href:'([^']+)'/g)].map(m=>m.slice(1,4).join('|'));
  assert.equal(fromShell.length,4);assert.deepEqual(fromShell.map(item=>item.split('|').slice(0,2).join('|')),['hosts|机器','apis|API','usage|用量','server|服务器'],'management tabs: names and order');
  assert.doesNotMatch(hostSource,/fx-subnav|SUBNAV/,'the drawer carries no sub-navigation');
  assert.doesNotMatch(fs.readFileSync(path.join(root,'ui/system.css'),'utf8'),/\[data-fx-embedded\] \.fx-admin-head \.fx-admin-tabs \{ display:none; \}/,'phone pages keep their own tab strip; the drawer only lists Bots');
}
console.log('sub-navigation lives in the page header; the drawer only lists Bots');
