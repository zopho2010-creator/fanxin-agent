/* Persistent navigation; existing applications stay in same-origin, retained documents. */
(() => {
  'use strict';
  const template = document.getElementById('fx-document');
  if (!template) return;
  const page = template.dataset.page;
  if (window.parent !== window) {
    let allowed=false;
    try{allowed=parent.location.origin===location.origin&&Boolean(parent.FanxinHost);}catch{}
    if(!allowed){document.body.textContent='请直接打开繁星';return;}
    const head=template.content.querySelector('[data-fx-head]').content.cloneNode(true);
    const body=template.content.querySelector('[data-fx-body]').content.cloneNode(true);
    const scripts=[...head.querySelectorAll('script'),...body.querySelectorAll('script')];scripts.forEach(script=>script.remove());
    const materialize=async()=>{
      document.body.hidden=true;document.body.dataset.fxPage=page;document.body.setAttribute('data-fx-embedded','');
      document.head.replaceChildren(head);document.body.replaceChildren(body);
      try{
        await Promise.all([...document.head.querySelectorAll('link[rel=stylesheet]')].map(link=>link.sheet?Promise.resolve():new Promise((resolve,reject)=>{link.onload=resolve;link.onerror=()=>reject(Error('样式加载失败'));})));
        // Activate the original scripts in document order, preserving the existing app boundaries.
        for(const original of scripts){
          const script=document.createElement('script');for(const attr of original.attributes)if(!['async','defer'].includes(attr.name))script.setAttribute(attr.name,attr.value);
          script.textContent=original.textContent;
          if(script.src||script.type==='module')await new Promise((resolve,reject)=>{script.onload=resolve;script.onerror=()=>reject(Error('页面脚本加载失败'));document.body.append(script);});
          else document.body.append(script);
        }
        document.body.hidden=false;
        parent.postMessage({fanxinFrame:'ready'},location.origin);
      }catch(reason){parent.postMessage({fanxinFrame:'failed',message:reason.message||'页面资源加载失败'},location.origin);}
    };
    // Wait for the wrapper parser before replacing its inert source document.
    if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',materialize,{once:true});else materialize();
    return;
  }
  document.body.classList.add('fx-host');
  // The sidebar holds the Bot list. Desktop: the logo opens it (280px) or folds it to a 64px rail of Bot avatars.
  // Mobile (<900px): the same element is a drawer opened by the list button (#fx-expand). The logo is only a logo.
  const shapes = {
    manage:'<path d="M4 6h16M4 12h16M4 18h16"/><circle class="fx-knob" cx="9" cy="6" r="2"/><circle class="fx-knob" cx="15" cy="12" r="2"/><circle class="fx-knob" cx="7" cy="18" r="2"/>',
    key:'<circle cx="8" cy="15" r="4"/><path d="M11 12l9-9M17 6l3 3M15 8l2 2"/>',
    logout:'<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 7l5 5-5 5M21 12H9"/>',
    menu:'<path d="M4 7h16M4 12h10M4 17h16"/>',
    list:'<path d="M4 6h16M4 12h16M4 18h16"/>',
    bot:'<circle cx="12" cy="12" r="8.5"/><path d="M9.5 10.5v2M14.5 10.5v2"/>',
    alert:'<circle cx="12" cy="12" r="9"/><path d="M12 8v5M12 16h.01"/>',
    gauge:'<path d="M4 18a8 8 0 1 1 16 0"/><path d="M12 18l4-5"/>',
    refresh:'<path d="M20 7v5h-5M4 17v-5h5M6.1 6.1A8 8 0 0 1 20 12M4 12a8 8 0 0 0 13.9 5.9"/>',
    close:'<path d="M6 6l12 12M18 6 6 18"/>',
    plus:'<path d="M12 5v14M5 12h14"/>',
    bell:'<path d="M6 16V11a6 6 0 1 1 12 0v5l1.5 2h-15z"/><path d="M10 20a2 2 0 0 0 4 0"/>',
    sidebarOpen:'<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16M13.5 9.5 16 12l-2.5 2.5"/>',
    sidebarClose:'<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16M16 9.5 13.5 12l2.5 2.5"/>'
  };
  const icon = name => `<svg class="fx-icon" viewBox="0 0 24 24" aria-hidden="true">${shapes[name]||shapes.bot}</svg>`;
  // label, href, icon, section (for the active state), admin-only. Shown in the account menu; the Bot page is home.
  const destinations = [['管理','/machines','manage','manage',true]];
  const segItem = ([label,href,symbol,section,admin]) => `<a href="${href}" data-fx-resume data-section="${section}"${admin?' data-admin hidden':''}>${label}</a>`;
  const modeOrder = [];
  const menuLink = ([label,href,symbol,section,admin]) => `<a class="fx-menu-link" href="${href}" data-fx-resume data-section="${section}"${admin?' data-admin hidden':''}>${icon(symbol)}<span>${label}</span></a>`;
  const side = document.createElement('aside'); side.id='fx-navigation'; side.setAttribute('aria-label','繁星导航');
  side.innerHTML=`<div class="fx-side-head"><img class="fx-side-logo" src="/logo.png" alt="繁星"><button class="fx-brand" id="fx-brand" type="button" aria-label="收起侧边栏" aria-controls="fx-navigation" aria-expanded="true">${icon('sidebarClose')}</button><a class="fx-new-group" href="/bots?newgroup=1" aria-label="新建群聊" data-tip="新建群聊">${icon('plus')}</a></div>
    <nav class="fx-bot-list" id="fx-bot-list" aria-label="Bot"></nav>
    <nav class="fx-rail-nav" aria-label="主导航" hidden></nav>
    <div class="fx-seg-wrap"${modeOrder.length?'':' hidden'}><nav class="fx-seg" aria-label="模式">${modeOrder.map(section=>segItem(destinations.find(d=>d[3]===section))).join('')}</nav></div>
    <div class="fx-bottom"><button id="fx-launcher" type="button" aria-haspopup="true" aria-expanded="false" aria-controls="fx-functions" aria-label="账号与设置" data-tip="账号与设置"><span class="user-avatar">?</span><span class="user-copy"><span class="user-name">账户</span><span class="user-role">设置</span></span></button></div>
    <nav id="fx-functions" aria-label="账号菜单" hidden><div class="fx-menu-label"><strong class="fx-menu-name">账户</strong><span class="fx-menu-role"></span></div>${destinations.map(menuLink).join('')}<div class="fx-menu-divider"></div><button id="fx-password-open" type="button">${icon('key')}<span>修改密码</span></button><div class="fx-menu-divider"></div><button id="fx-logout" type="button">${icon('logout')}<span>退出登录</span></button></nav>`;
  const expand=document.createElement('button'); expand.id='fx-expand';expand.type='button';expand.setAttribute('aria-label','打开侧边栏');expand.setAttribute('aria-controls','fx-navigation');expand.setAttribute('aria-expanded','false');expand.innerHTML=icon('list');
  const backdrop=document.createElement('button');backdrop.id='fx-backdrop';backdrop.type='button';backdrop.setAttribute('aria-label','关闭导航');backdrop.tabIndex=-1;
  const surface=document.createElement('main');surface.id='fx-pages';
  const loading=document.createElement('section');loading.id='fx-host-loading';loading.setAttribute('role','status');loading.setAttribute('aria-live','polite');loading.innerHTML='<strong>正在进入繁星…</strong><span></span><button type="button" id="fx-host-retry" class="fx-btn fx-btn-ghost" hidden>重试</button><div class="fx-skeleton-group" aria-hidden="true"><i class="fx-skeleton"></i><i class="fx-skeleton"></i><i class="fx-skeleton"></i></div>';
  const network=document.createElement('div');network.id='fx-network-status';network.setAttribute('role','status');network.setAttribute('aria-live','polite');network.hidden=true;network.textContent='当前离线；仅已缓存的应用外壳可用，账号和数据仍需联网。';
  const error=document.createElement('div');error.id='fx-host-error';error.setAttribute('role','alert');error.hidden=true;
  // Navigation comes first in the DOM so keyboard order is rail, then the page.
  document.body.append(side,surface,backdrop,expand,loading,network,error);
  const launcher=document.getElementById('fx-launcher'), menu=document.getElementById('fx-functions');
  const frames=new Map(), mobile=matchMedia('(max-width:899px)');let current=null,context=null,account=null,collapsed=true,navTop=120,navBottom=64,returnFocus=null,historyLayer=null,historyUnderlay=null,expectedTabModule=null;
  const sectionOf=id=>({bots:'bots'}[id]||'manage');
  const friendly=(reason,fallback)=>/[一-鿿]/.test(reason?.message||'')?reason.message:fallback;
  function showError(title,message,retry){
    error.replaceChildren();
    const mark=document.createElement('span');mark.className='fx-alert-icon';mark.innerHTML=icon('alert');
    const copy=document.createElement('div');copy.className='fx-alert-copy';
    const heading=document.createElement('strong');heading.textContent=title;const text=document.createElement('span');text.textContent=message;copy.append(heading,text);
    error.append(mark,copy);
    if(retry){const action=document.createElement('button');action.type='button';action.className='fx-alert-action';action.textContent='重新连接';action.onclick=()=>{error.hidden=true;retry();};error.append(action);}
    error.hidden=false;
  }
  // The mobile drawer reserves a hole for the page's own list; report its edges to every document.
  function measure(){
    if(!mobile.matches)return;
    const wrap=side.querySelector('.fx-seg-wrap'),bottom=side.querySelector('.fx-bottom');
    navTop=Math.round(wrap.offsetTop+wrap.offsetHeight);navBottom=Math.round(side.offsetHeight-bottom.offsetTop);
    document.documentElement.style.setProperty('--fx-nav-top',navTop+'px');document.documentElement.style.setProperty('--fx-nav-bottom',navBottom+'px');
  }
  const layoutOf=(extra={})=>({collapsed,mobile:mobile.matches,navTop,navBottom,...extra});
  function beginLayer(type){if(historyLayer===type)return;if(historyLayer)historyUnderlay=historyLayer;historyLayer=type;history.pushState({fanxinLayer:type},'',location.href);}
  function endLayer(type){if(historyLayer!==type)return;historyLayer=historyUnderlay;historyUnderlay=null;history.replaceState({...history.state,fanxinClosedLayer:true},'',location.href);}
  function discardFrames(){for(const record of frames.values())record.frame.remove();frames.clear();current=null;context=null;}
  function goLogin(restore=true){
    const target=location.pathname+location.search;
    discardFrames();location.replace(restore&&target!=='/'?'/login?next='+encodeURIComponent(target):'/login');
  }
  // "/" and the retired Chat and Agent addresses are redirected to these by the server.
  const PAGES={'/bots':'bots','/monitor':'monitor','/apis':'apis','/machines':'machines'};
  function key(url){return PAGES[url.pathname]||null;}
  function clean(value){try{let url=new URL(value,location.href);if(url.origin!==location.origin)return null;if(url.pathname==='/')url=new URL('/bots',location.origin);return key(url)?url:null;}catch{return null;}}
  function send(record,type,data={}){record?.frame.contentWindow?.postMessage({fanxinHost:type,...data},location.origin);}
  let menuClosedAt=0;
  function closeMenu(focus=false,fromHistory=false){const wasOpen=!menu.hidden;if(wasOpen)menuClosedAt=Date.now();menu.hidden=true;launcher.setAttribute('aria-expanded','false');if(wasOpen&&historyLayer==='menu'&&!fromHistory)endLayer('menu');if(focus)launcher.focus();}
  // "collapsed" means the mobile drawer is closed; on desktop the rail is permanent, so it is always true there.
  function setCollapsed(value){
    value=value||!mobile.matches;
    const wasCollapsed=collapsed;
    collapsed=value;document.body.classList.toggle('fx-host-collapsed',value);
    expand.hidden=!mobile.matches||!value;expand.setAttribute('aria-expanded',String(!value));
    side.inert=mobile.matches&&value;backdrop.hidden=!mobile.matches;backdrop.classList.toggle('on',!value);closeMenu();
    if(!value)measure();
    for(const record of frames.values())send(record,'layout',layoutOf());
    if(current)activate(current);
    if(wasCollapsed&&!value)beginLayer('navigation');else if(!wasCollapsed&&value)endLayer('navigation');
  }
  function focusDrawer(){(side.querySelector('.fx-seg a[aria-current],.fx-bottom a[aria-current]')||side.querySelector('.fx-brand')).focus();}
  function activate(record){
    for(const entry of frames.values()){
      const active=entry===record;
      entry.frame.hidden=!active;entry.frame.inert=!active;
      entry.frame.classList.toggle('fx-content-frame',active);entry.frame.classList.toggle('fx-context-frame',entry===context);
      send(entry,'layout',layoutOf({contextOnly:!active&&entry===context}));
      send(entry,'visibility',{active});
    }
    current=record;try{if(record.ready&&record.frame.contentDocument?.title)document.title=record.frame.contentDocument.title;}catch{}error.hidden=true;network.hidden=navigator.onLine;side.inert=(mobile.matches&&collapsed)||record.frame.classList.contains('fx-modal-frame');
    if(record.ready){loading.hidden=true;document.body.classList.remove('fx-host-loading');}else showLoading(record);
    if(typeof renderBots==='function')renderBots();
    const section=sectionOf(key(new URL(record.url)));
    side.querySelectorAll('a[data-section]').forEach(a=>{
      const selected=a.dataset.section===section;a.classList.toggle('active',selected);
      if(selected)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');
    });
    closeMenu();
  }
  let entered=false;
  function showLoading(record){loading.hidden=false;document.body.classList.add('fx-host-loading');loading.classList.remove('fx-failed');loading.querySelector('strong').textContent=entered?`正在打开${record.frame.title}…`:'正在进入繁星…';loading.querySelector('span').textContent='';loading.querySelector('button').hidden=true;}
  function armLoadTimeout(record){clearTimeout(record.loadTimeout);record.loadTimeout=setTimeout(()=>{if(!record.ready&&current===record){loading.classList.add('fx-failed');loading.querySelector('strong').textContent='页面加载超时';loading.querySelector('span').textContent='检查连接后重试；其他页面的草稿仍保留';loading.querySelector('button').hidden=false;}},15000);}
  window.addEventListener('offline',()=>{network.hidden=false;if(current&&!current.ready){loading.classList.add('fx-failed');loading.querySelector('strong').textContent='当前网络离线';loading.querySelector('span').textContent='仅已缓存的应用外壳可用；页面数据仍需要网络。恢复连接后可以重试。';loading.querySelector('button').hidden=false;}});
  window.addEventListener('online',()=>{network.hidden=true;if(current&&!current.ready){loading.querySelector('strong').textContent='网络已恢复';loading.querySelector('span').textContent='重试以重新加载当前页面';loading.querySelector('button').hidden=false;}});
  function createFrame(url){
      const id=key(url);
      const frame=document.createElement('iframe');frame.title=({'monitor':'监控','bots':'Bot','apis':'API','machines':'机器'})[id];
      frame.className='fx-page-frame';frame.setAttribute('allow','clipboard-read; clipboard-write');
      const record={frame,url:url.href,ready:false};frames.set(id,record);surface.append(frame);frame.src=url.href;
      armLoadTimeout(record);
      frame.addEventListener('error',()=>{if(current===record){loading.classList.add('fx-failed');loading.querySelector('strong').textContent='页面加载失败';loading.querySelector('span').textContent='检查连接后重试';loading.querySelector('button').hidden=false;}});
      frame.addEventListener('load',()=>{try{if(frame.contentWindow.location.pathname==='/login'){goLogin();return;}const loaded=clean(frame.contentWindow.location.href);if(loaded&&key(loaded)===id){record.url=loaded.href;if(current===record&&location.href!==loaded.href)history.replaceState(null,'',loaded);}}catch{}send(record,'layout',layoutOf({contextOnly:current!==record&&context===record}));send(record,'visibility',{active:current===record});});
      return record;
  }
  function navigate(value,{replace=false,resume=false,fromHistory=false}={}){
    let url=clean(value);if(!url)return false;
    const id=key(url);let record=frames.get(id);
    if(record&&resume)url=new URL(record.url);
    if(!record)record=createFrame(url);
    else if(record.url!==url.href){
      const destination=url.href;
      record.url=url.href;
      if(record.ready)send(record,'navigate',{url:destination});else record.pending=destination;
    }
    activate(record);
    if(!fromHistory&&location.href!==url.href)history[replace?'replaceState':'pushState'](null,'',url);
    return true;
  }
  const shownName=username=>username;
  function updateAccount(user){
    if(!user||typeof user.id!=='number'||typeof user.username!=='string')return;
    if(account&&account.id!==user.id){discardFrames();location.assign('/');return;}
    account=user;
    side.querySelectorAll('[data-admin]').forEach(e=>e.hidden=!user.is_admin);
    const label=shownName(user.username);
    const name=launcher.querySelector('.user-name');name.textContent=label;name.title=label;name.dir='auto';
    launcher.querySelector('.user-avatar').textContent=Array.from(label.trim())[0]?.toLocaleUpperCase()||'?';
    menu.querySelector('.fx-menu-name').textContent=label;menu.querySelector('.fx-menu-role').textContent=user.is_admin?'管理员':'普通用户';launcher.querySelector('.user-role').textContent=user.is_admin?'管理员':'';
    launcher.setAttribute('aria-label',`账号与设置（${label}）`);
    measure();
    for(const record of frames.values())send(record,'layout',layoutOf({contextOnly:current!==record&&context===record}));
  }
  window.addEventListener('message',event=>{
    if(event.origin!==location.origin)return;
    const record=[...frames.values()].find(r=>r.frame.contentWindow===event.source);if(!record)return;
    const data=event.data;if(!data||typeof data.fanxinFrame!=='string')return;
    if(data.fanxinFrame==='ready'){record.ready=true;entered=true;clearTimeout(record.loadTimeout);if(current===record){loading.hidden=true;document.body.classList.remove('fx-host-loading');try{document.title=record.frame.contentDocument.title||document.title;}catch{}}send(record,'layout',layoutOf({contextOnly:current!==record&&context===record}));send(record,'visibility',{active:current===record});if(record.pending){send(record,'navigate',{url:record.pending});delete record.pending;}}
    if(data.fanxinFrame==='failed'){record.ready=false;clearTimeout(record.loadTimeout);if(current===record){loading.classList.add('fx-failed');loading.querySelector('strong').textContent='页面资源加载失败';loading.querySelector('span').textContent=`${friendly({message:data.message},'检查连接后重试')}；其他页面草稿仍保留`;loading.querySelector('button').hidden=false;}}
    if(data.fanxinFrame==='account')updateAccount(data.user);
    if(data.fanxinFrame==='modal'){record.frame.classList.toggle('fx-modal-frame',Boolean(data.open));if(current===record){side.inert=Boolean(data.open)||(mobile.matches&&collapsed);expand.inert=Boolean(data.open);surface.style.zIndex=data.open?'80':'';}if(data.open)beginLayer('modal');else endLayer('modal');}
    if(data.fanxinFrame==='navigate'&&(current===record||context===record)){
      try{const url=new URL(data.url,location.href);if(!navigate(url)&&url.protocol==='https:'&&url.origin==='https://github.com')location.assign(url);}catch{}
    }
    if(data.fanxinFrame==='route'){
      const url=clean(data.url);if(!url)return;const changed=record.url!==url.href;record.url=url.href;
      if(key(url)==='bots')renderBots();
      if(record===current){if(location.href!==url.href)history[data.replace?'replaceState':'pushState'](null,'',url);document.title=data.title||document.title;if(changed&&mobile.matches&&!collapsed)setCollapsed(true);}
    }
    if(data.fanxinFrame==='expand'&&current===record&&mobile.matches){returnFocus=expand;setCollapsed(false);focusDrawer();}
    if(data.fanxinFrame==='escape'&&current===record){if(!menu.hidden)closeMenu(true);else if(!collapsed){setCollapsed(true);expand.focus();}}
    if(data.fanxinFrame==='edge-swipe'&&current===record&&mobile.matches){
      if(!menu.hidden)closeMenu();
      else if(!collapsed)setCollapsed(true);
      else{
        const u=new URL(record.url);
        if(key(u)==='bots'&&u.searchParams.get('thread')){u.searchParams.delete('thread');send(record,'navigate',{url:u.href});}
        else{returnFocus=expand;setCollapsed(false);}
      }
    }
    if(data.fanxinFrame==='login')goLogin();
    if(data.fanxinFrame==='quota'&&current===record)setQuota(typeof data.open==='boolean'?data.open:!quotaOpen());
    if(data.fanxinFrame==='interaction')closeMenu();
    if(data.fanxinFrame==='bots-changed')loadBots();
    if(data.fanxinFrame==='activate-context'&&context===record){if(current!==record)navigate(record.url,{resume:true});if(mobile.matches&&data.close!==false)setCollapsed(true);}
    if(data.fanxinFrame==='selection'&&current===record&&mobile.matches)setCollapsed(true);
    if(data.fanxinFrame==='navigation-focus'&&current===record)(data.target==='launcher'?bottomControls()[0]||launcher:side.querySelector('.fx-seg a:not([hidden]):last-child')||side.querySelector('.fx-brand')).focus();
  });
  document.addEventListener('pointerdown',()=>{for(const record of frames.values())send(record,'dismiss-popovers');},true);
  // Focus rings only while navigating with Tab (system.css); the pages do the same in shell.js.
  document.addEventListener('keydown',event=>{if(event.key==='Tab')document.documentElement.dataset.input='keyboard';},true);
  document.addEventListener('pointerdown',()=>{document.documentElement.dataset.input='pointer';},{capture:true,passive:true});
  // Phone gestures on the host's own surfaces: swipe the open drawer (or its backdrop) to the left to close it, and keep the
  // browser's edge swipe from running (the pages do the same inside their frames, see shell.js).
  {
    let g=null;
    const begin=event=>{const t=event.touches[0];g=event.touches.length===1?{x:t.clientX,y:t.clientY}:null;};
    const end=event=>{
      if(!g)return;const t=event.changedTouches[0],dx=t.clientX-g.x,dy=t.clientY-g.y;g=null;
      if(mobile.matches&&!collapsed&&dx<-56&&Math.abs(dy)<-dx*.6)setCollapsed(true);
    };
    for(const target of [side,backdrop]){target.addEventListener('touchstart',begin,{passive:true});target.addEventListener('touchend',end,{passive:true});}
    if(matchMedia('(pointer:coarse)').matches)document.addEventListener('touchstart',event=>{
      const t=event.touches[0];
      if(event.touches.length===1&&(t.clientX<=14||t.clientX>=innerWidth-14)&&event.cancelable)event.preventDefault();
    },{passive:false});
  }
  const visible=e=>!e.disabled&&e.getClientRects().length&&!e.closest('[hidden]');
  const bottomControls=()=>[...side.querySelectorAll('.fx-bottom :is(a,button)')].filter(visible);
  document.addEventListener('click',event=>{
    const a=event.target.closest('a[href]');
    if(a&&side.contains(a)&&event.button===0&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey){
      const tab=a.matches('.fx-rail-item,.fx-seg a,.fx-admin-link'),replace=tab||historyLayer==='navigation',resume=a.hasAttribute('data-fx-resume'),target=clean(a.href);
      expectedTabModule=tab&&target?key(target):null;
      if(historyLayer==='menu'){closeMenu(false,true);endLayer('menu');}else if(historyLayer==='navigation')endLayer('navigation');
      const card=a.dataset.bot&&event.target.closest('.fx-avatar')&&(mobile.matches||sideOpen());
      if(navigate(card?a.href+'&card=1':a.href,{resume,replace})){event.preventDefault();if(mobile.matches&&!collapsed)setCollapsed(true);}
    }
    if(!side.contains(event.target))closeMenu();
  });
  loading.querySelector('button').onclick=()=>{if(!current)return;current.ready=false;showLoading(current);armLoadTimeout(current);current.frame.src=current.url;};
  expand.onclick=()=>{returnFocus=expand;setCollapsed(false);focusDrawer();};
  backdrop.onclick=()=>{setCollapsed(true);returnFocus?.focus();};
  function toggleMenu(){menu.hidden=!menu.hidden;launcher.setAttribute('aria-expanded',String(!menu.hidden));if(!menu.hidden){side.inert=false;beginLayer('menu');menu.querySelector('a,button')?.focus();}else if(historyLayer==='menu')endLayer('menu');}
  launcher.onclick=toggleMenu;
  // Change password: the only account setting. A dialog in the host, so it works on every page.
  const passwordDialog=document.createElement('dialog');passwordDialog.id='fx-password';passwordDialog.setAttribute('aria-labelledby','fx-password-title');
  passwordDialog.innerHTML=`<form method="dialog" class="fx-password-form"><h2 id="fx-password-title">修改密码</h2><input type="text" name="username" autocomplete="username" hidden><label>当前密码<input class="fx-input" name="current" type="password" autocomplete="current-password" required></label><label>新密码<input class="fx-input" name="next" type="password" autocomplete="new-password" minlength="6" required></label><label>确认新密码<input class="fx-input" name="confirm" type="password" autocomplete="new-password" minlength="6" required></label><p class="fx-password-error" role="alert"></p><div class="fx-password-actions"><button type="button" class="fx-btn fx-btn-ghost" value="cancel">取消</button><button type="submit" class="fx-btn fx-btn-primary">保存</button></div></form>`;
  document.body.append(passwordDialog);
  const passwordForm=passwordDialog.querySelector('form'),passwordError=passwordDialog.querySelector('.fx-password-error');
  passwordDialog.querySelector('button[value=cancel]').onclick=()=>passwordDialog.close();
  passwordDialog.addEventListener('close',()=>{passwordForm.reset();passwordError.textContent='';});
  passwordForm.onsubmit=async event=>{
    event.preventDefault();passwordError.textContent='';
    const f=passwordForm.elements;
    if(f.next.value!==f.confirm.value){passwordError.textContent='两次输入的新密码不一致';return;}
    const submit=passwordForm.querySelector('[type=submit]');submit.disabled=true;
    try{
      const response=await fetch('/api/me/password',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({current_password:f.current.value,new_password:f.next.value})});
      if(response.status===401){goLogin();return;}
      const data=await response.json().catch(()=>({}));
      if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:'修改失败，请重试');
      passwordDialog.close();showToast('密码已修改');
    }catch(reason){passwordError.textContent=friendly(reason,'网络不稳定，请稍后重试。');}
    finally{submit.disabled=false;}
  };
  function showToast(text){const t=document.createElement('div');t.className='fx-host-toast';t.setAttribute('role','status');t.textContent=text;document.body.append(t);setTimeout(()=>t.remove(),3000);}
  document.getElementById('fx-password-open').onclick=()=>{closeMenu();if(account)passwordForm.elements.username.value=account.username;passwordDialog.showModal();passwordForm.elements.current.focus();};
  document.getElementById('fx-logout').onclick=async event=>{
    const button=event.currentTarget;button.disabled=true;
    try{const response=await fetch('/auth/logout',{method:'POST',credentials:'same-origin'});if(!response.ok)throw Error('退出登录失败，请重试');goLogin(false);}
    catch(reason){console.error(reason);showError('退出登录失败',friendly(reason,'网络不稳定，请稍后重试。'));button.disabled=false;}
  };
  document.addEventListener('keydown',event=>{
    const drawerOpen=mobile.matches&&!collapsed;
    if(event.key==='Escape'){
      if(!menu.hidden){closeMenu(true);event.preventDefault();}
      else if(quotaOpen()&&mobile.matches){setQuota(false);event.preventDefault();}
      else if(drawerOpen){setCollapsed(true);expand.focus();event.preventDefault();}
    }
    if(event.key==='Tab'&&menu.hidden&&drawerOpen){
      const segLinks=[...side.querySelectorAll('.fx-seg a')].filter(visible),bottom=bottomControls(),active=document.activeElement,canHop=context?.ready&&current===context;
      if(canHop&&!event.shiftKey&&active===segLinks.at(-1)){event.preventDefault();send(context,'focus-context',{last:false});return;}
      if(canHop&&event.shiftKey&&active===bottom[0]){event.preventDefault();send(context,'focus-context',{last:true});return;}
    }
    const scope=!menu.hidden?menu:(drawerOpen?side:null);
    if(event.key==='Tab'&&scope){const items=[...scope.querySelectorAll('a,button,summary')].filter(visible);const first=items[0],last=items.at(-1);if(event.shiftKey&&document.activeElement===first){event.preventDefault();last.focus();}else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first.focus();}}
    // Arrow keys move through the rail (vertical) and the mobile mode switch (horizontal).
    const group=document.activeElement?.closest?.('.fx-rail-nav,.fx-seg');
    if(group&&side.contains(group)&&['ArrowUp','ArrowDown','ArrowLeft','ArrowRight','Home','End'].includes(event.key)){
      const vertical=group.classList.contains('fx-rail-nav'),items=[...group.querySelectorAll('a')].filter(visible),i=items.indexOf(document.activeElement);
      const back=vertical?'ArrowUp':'ArrowLeft',forward=vertical?'ArrowDown':'ArrowRight';
      if(i>=0&&[back,forward,'Home','End'].includes(event.key)){event.preventDefault();const next=event.key==='Home'?0:event.key==='End'?items.length-1:(i+(event.key===forward?1:-1)+items.length)%items.length;items[next].focus();if(!vertical)items[next].click();}
    }
  });
  mobile.addEventListener('change',()=>{measure();setCollapsed(true);});
  window.addEventListener('resize',()=>{if(mobile.matches){measure();for(const record of frames.values())send(record,'layout',layoutOf({contextOnly:current!==record&&context===record}));}});
  window.addEventListener('popstate',event=>{if(historyLayer){const layer=historyLayer;historyLayer=historyUnderlay;historyUnderlay=null;if(layer==='modal')send(current,'dismiss-modal');else if(layer==='menu')closeMenu(true,true);else if(layer==='navigation')setCollapsed(true);return;}if(event.state?.fanxinClosedLayer){history.back();return;}if(expectedTabModule){const destination=clean(location.href);if(destination&&key(destination)!==expectedTabModule){const restore=current?.url||'/';history.replaceState(null,'',restore);navigate(restore,{fromHistory:true});return;}expectedTabModule=null;}navigate(location.href,{fromHistory:true});});
  // Quota panel (docs/bot-design.md section 10): subscriptions and API balances, on the right of every page.
  const quota=document.createElement('aside');quota.id='fx-quota';quota.setAttribute('aria-label','额度');quota.hidden=true;
  quota.innerHTML=`<header class="fx-quota-head"><strong>额度</strong><button type="button" class="fx-quota-btn" id="fx-quota-refresh" aria-label="刷新额度" title="刷新">${icon('refresh')}</button><button type="button" class="fx-quota-btn" id="fx-quota-close" aria-label="关闭额度">${icon('close')}</button></header><div class="fx-quota-body" id="fx-quota-body" aria-live="polite"></div>`;
  document.body.append(quota);
  const quotaBody=document.getElementById('fx-quota-body');
  const QUOTA_KEY='fanxin_quota_open';let quotaTimer=null,quotaLoading=false;
  const el=(tag,cls,text)=>{const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e;};
  function resetText(value){const at=value>1e11?value:value*1000,diff=at-Date.now();if(diff<=0)return '已重置';const hours=diff/3600000;return hours<24?`${Math.ceil(hours)} 小时后重置`:`${Math.ceil(hours/24)} 天后重置`;}
  // data: /api/subscriptions (every subscription in one shape) and /api/balances.
  function renderQuota(data){
    const nodes=[el('h3',null,'订阅')];
    const subs=data.subscriptions.filter(s=>s.installed!==false&&(s.login!=='unknown'||s.machine.id==='server'));
    if(!subs.length)nodes.push(el('p','fx-quota-hint','没有可显示的订阅。'));
    for(const s of subs){
      const card=el('section','fx-quota-card'),head=el('div','fx-quota-line');
      head.append(el('strong',null,[s.name,s.plan].filter(Boolean).join(' · ')),el('span',s.login==='signed_in'?null:'fx-quota-bad',s.login==='signed_in'?'':s.login==='signed_out'?'未登录':'读不到'));card.append(head);
      for(const w of s.windows||[]){
        const used=Math.max(0,Math.min(100,Number(w.used_percent)||0)),meter=el('div','fx-quota-meter'+(used>=80?' high':'')),bar=el('i');bar.style.width=used+'%';meter.append(bar);
        meter.setAttribute('role','meter');meter.setAttribute('aria-valuemin','0');meter.setAttribute('aria-valuemax','100');meter.setAttribute('aria-valuenow',String(Math.round(used)));meter.setAttribute('aria-label',w.label||'额度');
        const line=el('div','fx-quota-line');line.append(el('span',null,w.label||'额度'),el('span',null,`已用 ${Math.round(used)}%${w.resets_at?' · '+resetText(w.resets_at):''}`));card.append(line,meter);
      }
      card.append(el('p','fx-quota-hint',s.machine.name+(s.login==='signed_in'||!s.note?'':' · '+s.note)));
      nodes.push(card);
    }
    nodes.push(el('h3',null,'API 余额'));
    if(!data.apis.length)nodes.push(el('p','fx-quota-hint','没有可显示的 API。'));
    for(const a of data.apis){
      const value=a.status==='ok'?(a.unlimited?'不限额':a.balance==null?'—':`${a.currency==='CNY'?'¥':'$'}${a.balance}`):a.status==='invalid_key'?'Key 无效':a.status==='unsupported'?'不支持查询':'查询失败';
      const card=el('section','fx-quota-card'),line=el('div','fx-quota-line');line.append(el('strong',null,a.name),el('span',a.status==='invalid_key'?'fx-quota-bad':null,value));card.append(line);nodes.push(card);
    }
    nodes.push(el('p','fx-quota-hint','更新于 '+new Date(data.updated_at).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'})));
    // Admins manage these where they live: subscriptions on each machine, APIs on the API page.
    if(account?.is_admin){
      const links=el('div','fx-quota-links');
      for(const [label,href] of [['管理订阅 → 机器','/machines'],['管理 API → API','/apis']]){const a=el('a','fx-quota-link',label);a.href=href;a.onclick=event=>{if(event.button||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;if(navigate(href,{resume:true})){event.preventDefault();if(mobile.matches)setQuota(false);}};links.append(a);}
      nodes.push(links);
    }
    quotaBody.replaceChildren(...nodes);
  }
  async function loadQuota(refresh=false){
    if(quotaLoading)return;quotaLoading=true;
    if(!quotaBody.children.length)quotaBody.replaceChildren(el('p','fx-quota-hint','正在读取…'));
    try{
      const read=async path=>{const response=await fetch(path+(refresh?'?refresh=1':''),{credentials:'same-origin',cache:'no-store'});if(response.status===401){goLogin();throw Error('login');}if(!response.ok)throw Error('额度读取失败');return response.json();};
      const [subs,balances]=await Promise.all([read('/api/subscriptions'),read('/api/balances')]);
      renderQuota({subscriptions:subs.items,apis:balances.apis,updated_at:Math.max(subs.updated_at,balances.updated_at)});
    }
    catch(reason){quotaBody.replaceChildren(el('p','fx-quota-hint fx-quota-bad',friendly(reason,'暂时无法读取额度，稍后再试。')));}
    finally{quotaLoading=false;}
  }
  function setQuota(open,{remember=true}={}){
    quota.hidden=false;
    requestAnimationFrame(()=>quota.classList.toggle('on',open));
    document.body.classList.toggle('fx-quota-open',open);
    if(remember&&!mobile.matches){try{localStorage.setItem(QUOTA_KEY,open?'1':'0');}catch{}}
    clearInterval(quotaTimer);
    if(open){loadQuota();quotaTimer=setInterval(()=>{if(!document.hidden)loadQuota();},300000);if(mobile.matches){setCollapsed(true);document.getElementById('fx-quota-close').focus();}}
    else if(mobile.matches)setTimeout(()=>{if(!quota.classList.contains('on'))quota.hidden=true;},400);
  }
  const quotaOpen=()=>quota.classList.contains('on');
  document.getElementById('fx-quota-close').onclick=()=>{setQuota(false);if(current)send(current,'quota-closed');};
  document.getElementById('fx-quota-refresh').onclick=event=>{const b=event.currentTarget;b.disabled=true;loadQuota(true).finally(()=>{b.disabled=false;});};
  try{if(localStorage.getItem(QUOTA_KEY)==='1'&&!mobile.matches)setQuota(true,{remember:false});}catch{}

  // ---- Bot list in the sidebar ----------------------------------------------------------------
  const botList=document.getElementById('fx-bot-list'),brand=document.getElementById('fx-brand');
  const AVATAR_COLORS={snow:'#ededed',coral:'#ff8a70',amber:'#ffc04d',lime:'#c5e063',mint:'#6fdcb3',sky:'#7cc8ff',blue:'#8fa6ff',lavender:'#bba4ff',pink:'#ff9ccf',sand:'#e6d2ae'};
  const AVATAR_EYES={
    idle:'<rect x="19.5" y="22" width="9.5" height="17" rx="4.75"/><rect x="35" y="22" width="9.5" height="17" rx="4.75"/>',
    working:'<rect x="23" y="24" width="9.5" height="14" rx="4.75"/><rect x="38.5" y="24" width="9.5" height="14" rx="4.75"/>',
    waiting:'<circle cx="24.5" cy="29" r="6.5"/><circle cx="39.5" cy="29" r="6.5"/><circle cx="32" cy="44.5" r="2.6"/>',
    sleep:'<path d="M19 31h11M34 31h11" fill="none" stroke-width="4.5" stroke-linecap="round"/>'
  };
  // Same drawing as FanxinUI.avatar (ui/shell.js); the host has no page script of its own to borrow it from.
  const avatarSVG=(color,mood)=>`<svg class="fx-avatar fx-avatar-${mood}" viewBox="0 0 64 64" width="32" height="32" aria-hidden="true"><circle class="fx-avatar-orb" cx="32" cy="32" r="30" fill="${AVATAR_COLORS[color]||AVATAR_COLORS.snow}"/><ellipse cx="23" cy="16" rx="10" ry="5.5" fill="#fff" opacity=".22" transform="rotate(-25 23 16)"/><g class="fx-avatar-eyes" fill="#0a0a0a" stroke="#0a0a0a">${AVATAR_EYES[mood]||AVATAR_EYES.idle}</g></svg>`;
  const SIDE_KEY='fanxin_side_open';
  let bots=[],groups=[],botEvents=null,botsLoading=false;
  function sideOpen(){return document.body.classList.contains('fx-side-open');}
  function setSideOpen(open,{remember=true}={}){
    document.body.classList.toggle('fx-side-open',open);
    brand.setAttribute('aria-expanded',String(open));brand.setAttribute('aria-label',open?'收起侧边栏':'展开侧边栏');syncBrand();
    if(remember){try{localStorage.setItem(SIDE_KEY,open?'1':'0');}catch{}}
    for(const record of frames.values())send(record,'layout',layoutOf({contextOnly:current!==record&&context===record}));
  }
  // Open (or the phone drawer, which is only visible while open) shows the collapse icon; folded shows the expand icon.
  function syncBrand(){brand.innerHTML=icon(mobile.matches||sideOpen()?'sidebarClose':'sidebarOpen');}
  mobile.addEventListener('change',syncBrand);
  brand.onclick=()=>{if(mobile.matches){setCollapsed(true);expand.focus();}else setSideOpen(!sideOpen());};
  function selectedBot(){
    const record=frames.get('bots');if(!record||current!==record)return null;
    return new URL(record.url).searchParams.get('bot');
  }
  function selectedGroup(){
    const record=frames.get('bots');if(!record||current!==record)return null;
    return new URL(record.url).searchParams.get('group');
  }
  // A group's face: up to four member orbs in a 2x2 grid.
  function groupSVG(group){
    const colors=(group.members||[]).slice(0,4).map(m=>AVATAR_COLORS[m.avatar_color]||AVATAR_COLORS.snow);
    const spots=colors.length<=1?[[32,32,30]]:colors.length===2?[[20,32,15],[44,32,15]]:colors.length===3?[[20,21,13],[44,21,13],[32,44,13]]:[[20,20,13],[44,20,13],[20,44,13],[44,44,13]];
    const orbs=(colors.length?colors:[AVATAR_COLORS.snow]).map((c,i)=>`<circle cx="${spots[i][0]}" cy="${spots[i][1]}" r="${spots[i][2]}" fill="${c}"/>`).join('');
    return `<svg class="fx-avatar fx-group-avatar" viewBox="0 0 64 64" width="32" height="32" aria-hidden="true"><rect x="1" y="1" width="62" height="62" rx="18" fill="var(--fx-selected)"/>${orbs}</svg>`;
  }
  function groupSubtitle(group){
    if(group.round?.state==='paused')return '接力暂停，等你决定';
    if(group.state==='waiting')return '有成员等你确认';
    if(group.state==='running')return '成员在回复…';
    return group.preview||`${(group.members||[]).length} 位成员`;
  }
  // ---- In-page pop-ups (IM style): a card slides down from the top; tap opens, swipe up or wait dismisses. ----
  const toasts=document.createElement('div');toasts.id='fx-popups';toasts.setAttribute('aria-live','polite');document.body.append(toasts);
  function popup({face,title,body,url}){
    const card=document.createElement('button');card.type='button';card.className='fx-popup';
    card.innerHTML=face+'<span class="fx-popup-copy"><strong></strong><span></span></span>';
    card.querySelector('strong').textContent=title;card.querySelector('.fx-popup-copy span').textContent=body||'';
    let timer=0,startY=null;
    const close=()=>{clearTimeout(timer);card.classList.add('leaving');setTimeout(()=>card.remove(),220);};
    card.onclick=()=>{close();navigate(url);if(mobile.matches)setCollapsed(true);};
    card.addEventListener('touchstart',event=>{startY=event.touches[0].clientY;},{passive:true});
    card.addEventListener('touchmove',event=>{if(startY===null)return;const dy=Math.min(0,event.touches[0].clientY-startY);card.style.transform=`translateY(${dy}px)`;},{passive:true});
    card.addEventListener('touchend',event=>{const dy=event.changedTouches[0].clientY-(startY??0);startY=null;if(dy<-30)close();else card.style.transform='';},{passive:true});
    while(toasts.children.length>=3)toasts.firstElementChild.remove();
    toasts.append(card);timer=setTimeout(close,6000);
  }
  // Called with a Bot's (or group's) state before and after an event; shows a pop-up for changes worth interrupting.
  function announce(kind,before,after){
    if(!before||document.hidden)return;
    if(kind==='bot'){
      if(selectedBot()===after.id)return;
      const url='/bots?bot='+encodeURIComponent(after.id)+(after.last_thread?.id?'&thread='+encodeURIComponent(after.last_thread.id):'');
      const face=avatarSVG(after.avatar_color,'waiting');
      if((after.pending_approvals||0)>(before.pending_approvals||0))popup({face,title:`${after.name} 等你确认`,body:after.last_thread?.title||'有操作需要你确认',url});
      else if(before.state==='running'&&after.state==='idle')popup({face:avatarSVG(after.avatar_color,'idle'),title:`${after.name} 完成了`,body:after.last_thread?.title||'这一轮已经结束',url});
    }else if(selectedGroup()!==after.id){
      if(after.round?.state==='paused'&&before.round?.state!=='paused')popup({face:groupSVG(after),title:`${after.name} 接力暂停`,body:'接力到了上限，等你决定继续还是结束',url:'/bots?group='+encodeURIComponent(after.id)});
      else if(after.unread&&!before.unread&&after.preview)popup({face:groupSVG(after),title:after.name,body:after.preview,url:'/bots?group='+encodeURIComponent(after.id)});
    }
  }
  function botSubtitle(bot){
    if(bot.available===false)return bot.unavailable_reason||'不可用';
    if(bot.pending_approvals)return `${bot.pending_approvals} 项等你确认`;
    if(bot.state==='running')return '执行中';
    return bot.last_thread?.title||'';
  }
  function renderBots(){
    const active=selectedBot();
    const create=document.createElement('a');create.className='fx-bot fx-bot-new';create.href='/bots?new=1';create.dataset.tip='新建 Bot';create.setAttribute('aria-label','新建 Bot');
    create.innerHTML='<span class="fx-bot-plus">'+icon('plus')+'</span><span class="fx-bot-copy"><span class="fx-bot-name">新建 Bot</span></span>';
    const activeGroup=selectedGroup();
    const groupRows=groups.map(group=>{
      const a=document.createElement('a');a.className='fx-bot fx-group';a.href='/bots?group='+encodeURIComponent(group.id);a.dataset.group=group.id;a.dataset.tip=group.name;
      if(group.id===activeGroup)a.setAttribute('aria-current','page');
      a.innerHTML=groupSVG(group)+'<span class="fx-bot-copy"><span class="fx-bot-name"></span><span class="fx-bot-sub"></span></span>';
      a.querySelector('.fx-bot-name').textContent=group.name;a.querySelector('.fx-bot-sub').textContent=groupSubtitle(group);
      if(group.unread||group.round?.state==='paused'){const dot=document.createElement('span');dot.className='fx-bot-dot';a.append(dot);}
      return a;
    });
    const groupHead=groupRows.length?Object.assign(document.createElement('p'),{className:'fx-list-label',textContent:'群聊'}):null;
    if(!bots.length){const empty=document.createElement('p');empty.className='fx-bot-empty';empty.textContent='还没有 Bot';botList.replaceChildren(create,empty,...(groupHead?[groupHead,...groupRows]:[]));return;}
    botList.replaceChildren(create,...bots.map(bot=>{
      const a=document.createElement('a');a.className='fx-bot';a.href='/bots?bot='+encodeURIComponent(bot.id);a.dataset.bot=bot.id;a.dataset.tip=bot.name;
      if(bot.id===active)a.setAttribute('aria-current','page');
      const offline=bot.available===false||bot.machine?.online===false;
      const mood=offline?'sleep':bot.state==='running'?'working':bot.state==='waiting'?'waiting':'idle';
      a.innerHTML=avatarSVG(bot.avatar_color,mood)+'<span class="fx-bot-copy"><span class="fx-bot-name"></span><span class="fx-bot-sub"></span></span>';
      a.querySelector('.fx-bot-name').textContent=bot.name;a.querySelector('.fx-bot-sub').textContent=botSubtitle(bot);
      a.setAttribute('aria-label',bot.name+(bot.pending_approvals?`，${bot.pending_approvals} 项等你确认`:bot.unread?'，有新消息':''));
      if(bot.pending_approvals){const badge=document.createElement('span');badge.className='fx-bot-count';badge.textContent=String(bot.pending_approvals);a.append(badge);}
      else if(bot.unread){const dot=document.createElement('span');dot.className='fx-bot-dot';a.append(dot);}
      return a;
    }),...(groupHead?[groupHead,...groupRows]:[]));
  }
  async function loadBots(){
    if(botsLoading)return;botsLoading=true;
    try{
      const [response,groupResponse]=await Promise.all([fetch('/api/bots',{credentials:'same-origin',cache:'no-store'}),fetch('/api/groups',{credentials:'same-origin',cache:'no-store'}).catch(()=>null)]);
      if(response.status===401){goLogin();return;}
      if(response.ok)bots=(await response.json()).items||[];
      if(groupResponse?.ok)groups=(await groupResponse.json()).items||[];
      renderBots();
    }
    catch{}finally{botsLoading=false;}
  }
  function watchBots(){
    botEvents?.close();botEvents=new EventSource('/api/events');
    botEvents.onmessage=event=>{
      let data;try{data=JSON.parse(event.data);}catch{return;}
      if(data.type==='group.state'||data.type==='group.removed'){
        const group=groups.find(g=>g.id===data.group_id);
        if(data.type==='group.removed'||!group){loadBots();return;}
        const before={...group,round:{...group.round}};
        Object.assign(group,{state:data.state,unread:data.unread,preview:data.preview,name:data.name,round:{...(group.round||{}),state:data.round}});
        announce('group',before,group);renderBots();return;
      }
      const bot=bots.find(b=>b.id===data.bot_id);
      if(data.type==='bot.removed'||!bot){loadBots();return;}
      const before={...bot};
      Object.assign(bot,{state:data.state,unread:data.unread,pending_approvals:data.pending_approvals,available:data.available});
      if(data.last_activity&&bot.last_thread)bot.last_thread.updated_at=data.last_activity;
      announce('bot',before,bot);
      renderBots();
    };
  }
  document.addEventListener('visibilitychange',()=>{if(document.hidden){botEvents?.close();botEvents=null;}else if(account){watchBots();loadBots();}});
  try{const saved=localStorage.getItem(SIDE_KEY);setSideOpen(saved===null?true:saved==='1',{remember:false});}catch{setSideOpen(true,{remember:false});}
  window.FanxinHost={navigate,isActiveFrame:source=>current?.frame.contentWindow===source,getLayout:()=>layoutOf()};
  navigate(location.href,{replace:true});setCollapsed(true);
  const readAccount=()=>fetch('/api/me',{cache:'no-store',credentials:'same-origin'}).then(async response=>{if(response.status===401){goLogin();return;}if(!response.ok)throw Error('账号读取失败，请刷新重试');updateAccount(await response.json());loadBots();watchBots();}).catch(reason=>{console.error(reason);showError('无法读取账号',friendly(reason,'网络不稳定，暂时无法连接服务器。'),readAccount);});
  window.addEventListener('pageshow',event=>{if(event.persisted)readAccount();});
  readAccount();
})();
