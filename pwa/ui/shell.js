/* Shared Fanxin navigation and UI helpers. Generated inline by build-ui.cjs; edit this source.
 *
 * Layout contract (embedded pages live in a retained iframe that starts right of the host's 64px rail):
 *   - mobile (<900px)          the host owns the hamburger (#fx-expand) and the 316px drawer; pages simply leave
 *                              56px (+safe area) at the top with 56px left padding (.fx-page-header does this).
 *
 * window.FanxinUI API (available to every page script):
 *   adminTabs(container, activeKey?, options?) -> HTMLElement
 *       Renders <div class="fx-admin-head"><h1>管理</h1><nav class="fx-tabs fx-admin-tabs">...</nav></div> into
 *       `container` (an element or selector; its children are replaced). Keys and routes:
 *         apis      API             /apis
 *         hosts     机器            /machines
 *         usage     用量            /monitor?tab=usage   (subscriptions are on /machines, API balances on /apis)
 *         server    服务器          /monitor?tab=vps
 *       activeKey defaults to adminTabKey(). options: {title:'管理', onSelect(key,tab)} - onSelect may return false to
 *       handle the switch in place (no host navigation). Otherwise a click navigates through the host (visit()).
 *       The returned element has setActive(key) to update the highlighted tab without re-rendering.
 *   scrollableTabs(nav) -> nav   (adminTabs applies it) toggles .fx-tabs-more while tabs overflow the right edge; reveals the selected tab
 *   adminTabKey(url?) -> key of the admin tab a URL belongs to (default: current location) or null
 *   adminTabList      the tab definitions above ({key,label,href})
 *   toast(message, {tone:'good'|'danger'|'', action:{label,onClick}, duration:4000}) -> HTMLElement (bottom-centre, aria-live)
 *   alertBanner({title, text, tone:'danger'|'warn'|'good', actionLabel, onAction, details}) -> HTMLElement.fx-alert
 *       Icon + title + description + optional action button; `details` (raw error text) goes in a collapsed <details>.
 *   avatar({color|seed, mood, size, label}) -> <svg class="fx-avatar"> Bot orb. color: one of avatarColors
 *       (snow coral amber lime mint sky blue lavender pink sand); seed picks one deterministically (e.g. the Bot id).
 *       mood: idle | working (eyes glance and blink) | happy | waiting (needs a decision) | wink | sleep (offline, dimmed).
 *   toggleQuota(open?) asks the host to open, close or toggle the quota side panel (subscriptions and API balances).
 *   botsChanged() tells the host to re-read the Bot list in its sidebar (after creating, renaming or deleting a Bot).
 *   icon(name) -> <svg class="fx-icon"> (stroke 1.8, 24x24), initial(name), displayName(username), visit(url), setAccount(user),
 *   openNavigation / closeNavigation / activeNavigation, shouldSubmit(event)
 */
(() => {
  'use strict';
  const page = document.body.dataset.fxPage;
  const embedded = document.body.hasAttribute('data-fx-embedded');
  const notifyHost = (type,data={}) => { if(embedded)parent.postMessage({fanxinFrame:type,...data},location.origin); };
  function shouldSubmit(event) {
    return event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229 && matchMedia('(min-width:900px)').matches;
  }
  const paths = {
    chat: 'M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z',
    agent: 'M5 4h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2ZM7 9l3 2.5L7 14M12 14h5',
    manage: 'M4 6h3M11 6h9M4 12h9M17 12h3M4 18h1M9 18h11M9 6m-2 0a2 2 0 1 0 4 0 2 2 0 1 0-4 0M15 12m-2 0a2 2 0 1 0 4 0 2 2 0 1 0-4 0M7 18m-2 0a2 2 0 1 0 4 0 2 2 0 1 0-4 0',
    settings: 'm10 3-.5 3-2 1.2L4.7 6l-2 3.5L5 11v2l-2.3 1.5 2 3.5 2.8-1.2 2 1.2.5 3h4l.5-3 2-1.2 2.8 1.2 2-3.5L19 13v-2l2.3-1.5-2-3.5-2.8 1.2-2-1.2L14 3zM15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
    monitor: 'M4 20V10M10 20V4M16 20v-7M22 20V8',
    users: 'M15 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2M8 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8M17 3a4 4 0 0 1 0 8M23 21v-2a4 4 0 0 0-3-3.9',
    menu: 'M4 7h16M4 12h10M4 17h16',
    more: 'M5 12h.01M12 12h.01M19 12h.01',
    edit: 'M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z',
    close: 'M6 6l12 12M18 6 6 18',
    check: 'M5 12.5l4.5 4.5L19 7.5',
    copy: 'M9 9h10a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H9a1 1 0 0 1-1-1V10a1 1 0 0 1 1-1ZM5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1',
    alert: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 8v5M12 16h.01',
    info: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 11v5M12 8h.01',
    user: 'M5 20a7 7 0 0 1 14 0M15.5 8a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0',
    logout: 'M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 7l5 5-5 5M21 12H9',
    chevron: 'm9 5 7 7-7 7',
    plus: 'M12 5v14M5 12h14',
    branch: 'M6 3v12M18 9a3 3 0 1 0 0-6 3 3 0 0 0 0 6ZM6 21a3 3 0 1 0 0-6 3 3 0 0 0 0 6ZM18 9a9 9 0 0 1-9 9',
    search: 'M21 21l-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0',
    trash: 'M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 10v6m4-6v6',
    stop: 'M6 6h12v12H6z',
    send: 'M12 20V4m-6 6 6-6 6 6',
    refresh: 'M20 7v5h-5M4 17v-5h5M6.1 6.1A8 8 0 0 1 20 12M4 12a8 8 0 0 0 13.9 5.9',
    handoff: 'M15 5l5 5-5 5M20 10h-9a6 6 0 0 0-6 6v3',
    download: 'M12 4v11M7 10l5 5 5-5M5 20h14',
    wrap: 'M4 6h16M4 12h12.5a3.5 3.5 0 0 1 0 7H13M15 17l-2 2 2 2M4 18h5',
    memory: 'M7 3h10a1 1 0 0 1 1 1v17l-6-4-6 4V4a1 1 0 0 1 1-1Z',
    file: 'M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5',
    terminal: 'M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1ZM7 10l3 2-3 2M12 15h5',
    globe: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18',
    tool: 'M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.6 2.6-2.4-.6-.6-2.4z',
    spark: 'M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5 18 18M18 6l-2.5 2.5M8.5 15.5 6 18',
    folder: 'M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
    star: 'm12 3 2.6 5.6 6 .7-4.5 4.1 1.2 6L12 16.4l-5.3 3 1.2-6-4.5-4.1 6-.7z',
    shield: 'M12 3l7 3v6c0 4.5-3 7.5-7 9-4-1.5-7-4.5-7-9V6z',
    drive: 'M3 8a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM7 14h.01M11 14h6',
    home: 'M3 11 12 4l9 7M5 10v10h14V10'
  };
  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('class', 'fx-icon');
    const path = document.createElementNS(svg.namespaceURI, 'path');
    path.setAttribute('d', paths[name] || paths.chat);
    if (name === 'more') svg.style.strokeWidth = '3.2';
    svg.append(path);
    return svg;
  }
  /* Bot avatars: a flat coloured orb with two dark eyes. The orb colour identifies the Bot,
   * the eyes show its state. viewBox 64x64; eyes are drawn in .fx-avatar-eyes so CSS can animate them. */
  const avatarColors = {
    snow:'#ededed', coral:'#ff8a70', amber:'#ffc04d', lime:'#c5e063', mint:'#6fdcb3',
    sky:'#7cc8ff', blue:'#8fa6ff', lavender:'#bba4ff', pink:'#ff9ccf', sand:'#e6d2ae',
  };
  const avatarMoods = {
    idle:    '<rect x="19.5" y="22" width="9.5" height="17" rx="4.75"/><rect x="35" y="22" width="9.5" height="17" rx="4.75"/>',
    working: '<rect x="23" y="24" width="9.5" height="14" rx="4.75"/><rect x="38.5" y="24" width="9.5" height="14" rx="4.75"/>',
    happy:   '<path d="M19 33q5.5-8 11 0M34 33q5.5-8 11 0" fill="none" stroke-width="4.5" stroke-linecap="round"/>',
    waiting: '<circle cx="24.5" cy="29" r="6.5"/><circle cx="39.5" cy="29" r="6.5"/><circle cx="32" cy="44.5" r="2.6"/>',
    wink:    '<rect x="19.5" y="22" width="9.5" height="17" rx="4.75"/><path d="M34 32q5.5-7 11 0" fill="none" stroke-width="4.5" stroke-linecap="round"/>',
    sleep:   '<path d="M19 31h11M34 31h11" fill="none" stroke-width="4.5" stroke-linecap="round"/>',
  };
  function avatarColor(seed) {
    if (avatarColors[seed]) return seed;
    const keys = Object.keys(avatarColors);
    let hash = 0;
    for (const ch of String(seed || '')) hash = (hash * 31 + ch.codePointAt(0)) >>> 0;
    return keys[hash % keys.length];
  }
  function avatar({color, seed, mood = 'idle', size = 32, label} = {}) {
    const key = avatarColor(color || seed);
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 64 64');
    svg.setAttribute('width', size); svg.setAttribute('height', size);
    svg.setAttribute('class', `fx-avatar fx-avatar-${avatarMoods[mood] ? mood : 'idle'}`);
    svg.dataset.color = key;
    if (label) { svg.setAttribute('role', 'img'); svg.setAttribute('aria-label', label); }
    else svg.setAttribute('aria-hidden', 'true');
    svg.innerHTML = `<circle class="fx-avatar-orb" cx="32" cy="32" r="30" fill="${avatarColors[key]}"/>`
      + '<ellipse cx="23" cy="16" rx="10" ry="5.5" fill="#fff" opacity=".22" transform="rotate(-25 23 16)"/>'
      + `<g class="fx-avatar-eyes" fill="#0a0a0a" stroke="#0a0a0a">${avatarMoods[mood] || avatarMoods.idle}</g>`;
    return svg;
  }
  function logo() {
    const mark = document.createElement('img');
    mark.className = 'fx-brand-mark';
    mark.src = '/logo.png';
    mark.alt = '';
    mark.setAttribute('aria-hidden', 'true');
    return mark;
  }
  const drawer = document.getElementById('drawer') || document.querySelector('.chat-sidebar');
  const mobile = matchMedia('(max-width:899px)');
  const segmenter = typeof Intl.Segmenter === 'function' ? new Intl.Segmenter(undefined, {granularity:'grapheme'}) : null;
  function initial(value) {
    const name = String(value || '').trim() || '?';
    return (segmenter ? segmenter.segment(name)[Symbol.iterator]().next().value.segment : Array.from(name)[0]).toLocaleUpperCase();
  }
  function displayName(username) {
    return String(username ?? '');
  }
  let returnFocus = null;
  const mainSurface = document.querySelector('.app,.chat-main,.shell');
  if (embedded) {
    document.querySelectorAll('.app>header,.settings-page .page-header,#content>.page-header,.chat-topbar,.shell>header').forEach(header => header.classList.add('fx-page-header'));
    if (page === 'monitor') document.querySelector('#vpsView>.content').prepend(document.getElementById('refresh'));
  }
  const backgroundSurfaces = !mainSurface ? [] : mainSurface.contains(drawer)
    ? [...mainSurface.children].filter(e => e !== drawer && !e.contains(drawer) && e.id !== 'overlay') : [mainSurface];
  function closeNavigation() {
    if (!drawer) return;
    drawer.classList.remove('on');
    backgroundSurfaces.forEach(e => e.inert = false);
    document.body.classList.remove('menu-open', 'fx-nav-open');
    document.getElementById('overlay')?.classList.remove('on');
    drawer.removeAttribute('role');
    drawer.removeAttribute('aria-modal');
    document.querySelectorAll('.nav-toggle,.menu-button,[data-fx-menu]').forEach(b => b.setAttribute('aria-expanded', 'false'));
    returnFocus?.focus();
    returnFocus = null;
  }
  function openNavigation(trigger = document.activeElement) {
    if(embedded){notifyHost('expand');return;}
    if (!drawer || !mobile.matches) return;
    returnFocus = trigger;
    drawer.classList.add('on');
    backgroundSurfaces.forEach(e => e.inert = true);
    document.body.classList.add('fx-nav-open');
    document.getElementById('overlay').classList.add('on');
    drawer.setAttribute('role', 'dialog');
    drawer.setAttribute('aria-modal', 'true');
    document.querySelectorAll('.nav-toggle,.menu-button,[data-fx-menu]').forEach(b => b.setAttribute('aria-expanded', 'true'));
    drawer.querySelector('a,button')?.focus();
  }
  let nav, utilities, userLine;
  function addLink(parent, id, label, href, symbol, restricted = false) {
    const a = document.createElement('a');
    a.id = id;
    a.className = 'menu-item fx-nav-link';
    a.href = href;
    a.hidden = restricted;
    a.dataset.fxRestricted = restricted ? 'admin' : '';
    a.append(icon(symbol), document.createTextNode(label));
    parent.append(a);
    return a;
  }
  function activeNavigation() {
    if (!drawer) return;
    const view = new URLSearchParams(location.search).get('view');
    document.body.dataset.fxList = 'false';
    document.body.dataset.fxContext = 'false';
    const active = page === 'monitor' ? 'monitorLink' : view === 'settings' ? 'settingsLink' : 'botsLink';
    drawer.querySelectorAll('.fx-nav-link').forEach(a => {
      a.classList.toggle('active', a.id === active);
      if (a.id === active) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    });
    drawer.querySelector('.fx-management')?.classList.toggle('active', ['machinesLink', 'settingsLink', 'monitorLink'].includes(active));
  }
  function setAccount(user) {
    notifyHost('account',{user});
    if (!drawer || !user) return;
    drawer.querySelectorAll('[data-fx-restricted="admin"]').forEach(a => a.hidden = !user.is_admin);
    drawer.querySelector('.fx-management').hidden = !user.is_admin;
    const name = String(user.username || '账户');
    const shown = displayName(name);
    userLine.querySelector('.user-avatar').textContent = initial(shown);
    userLine.querySelector('.user-name').textContent = shown;
    userLine.querySelector('.user-name').title = shown;
    userLine.querySelector('.user-name').dir = 'auto';
    userLine.querySelector('.user-role').textContent = user.is_admin ? '管理员' : '普通用户';
    activeNavigation();
  }
  if (drawer) {
    drawer.id = 'drawer';
    drawer.classList.add('fx-sidebar');
    drawer.setAttribute('aria-label', '繁星导航');
    const preservedUser = document.getElementById('userLine');
    const account = document.getElementById('account');
    const list = document.createElement('section');
    list.className = 'fx-sidebar-context';
    list.setAttribute('aria-label', '导航');
    const contextNodes = [];
    const candidates = [...new Set(contextNodes.filter(Boolean))];
    candidates.filter(e => !candidates.some(parent => parent !== e && parent.contains(e))).forEach(e => list.append(e));
    drawer.replaceChildren();
    const brand = document.createElement('a');
    brand.className = 'fx-brand'; brand.href = '/bots'; brand.append(logo(), document.createTextNode('繁星'));
    const close = document.createElement('button');
    close.className = 'fx-close-nav'; close.type = 'button'; close.textContent = '×'; close.setAttribute('aria-label', '关闭导航'); close.onclick = closeNavigation;
    const brandRow = document.createElement('div'); brandRow.className = 'fx-brand-row'; brandRow.append(brand, close);
    nav = document.createElement('nav'); nav.className = 'fx-primary-nav'; nav.setAttribute('aria-label', '工作区');
    addLink(nav, 'botsLink', 'Bot', '/bots', 'chat');
    const tools = document.createElement('nav'); tools.className = 'fx-tools-nav'; tools.setAttribute('aria-label', '设置');
    const management = document.createElement('details'); management.className = 'fx-management'; management.hidden = true;
    const managementToggle = document.createElement('summary'); managementToggle.append(icon('settings'), document.createTextNode('系统管理'), icon('chevron'));
    utilities = document.createElement('nav'); utilities.className = 'fx-utility-nav'; utilities.setAttribute('aria-label', '系统管理');
    addLink(utilities, 'machinesLink', '机器', '/machines', 'manage', true);
    addLink(utilities, 'settingsLink', 'API', '/apis', 'settings', true);
    addLink(utilities, 'monitorLink', '监控', '/monitor', 'monitor', true);
    management.append(managementToggle, utilities);
    userLine = preservedUser || document.createElement('button');
    userLine.id = 'userLine'; userLine.className = 'userline fx-user'; userLine.type = 'button'; userLine.setAttribute('aria-label', '账号');
    userLine.innerHTML = '<span class="user-avatar">?</span><span class="user-copy"><span class="user-name">正在读取账号…</span><span class="user-role">账户</span></span>';
    userLine.append(icon('chevron'));
    userLine.onclick = () => location.assign('/bots');
    tools.append(management);
    drawer.append(brandRow, nav, list, tools, userLine);
    const contextSidebar = document.createElement('aside'); contextSidebar.className = 'fx-context-sidebar'; contextSidebar.setAttribute('aria-label', list.getAttribute('aria-label'));
    document.body.append(contextSidebar);
    if (account) { account.hidden = true; drawer.append(account); }
    const relocate = () => {
      (mobile.matches&&!embedded ? drawer : contextSidebar).insertBefore(list, mobile.matches&&!embedded ? tools : null);
      closeNavigation();
    };
    mobile.addEventListener('change', relocate); relocate();
    if(embedded){
      contextSidebar.classList.add('fx-page-context');
      contextSidebar.hidden=true;
    }
    let overlay = document.getElementById('overlay');
    if (!overlay) { overlay = document.createElement('div'); overlay.id = 'overlay'; overlay.className = 'overlay'; document.body.append(overlay); }
    document.addEventListener('click', event => {
      const target = event.target.closest('.nav-toggle,.menu-button,[data-fx-menu]');
      if (target && mobile.matches) { event.preventDefault(); event.stopImmediatePropagation(); drawer.classList.contains('on') ? closeNavigation() : openNavigation(target); }
      if (event.target === overlay && drawer.classList.contains('on')) { event.preventDefault(); event.stopImmediatePropagation(); closeNavigation(); }
      if (!management.contains(event.target)) management.open = false;
    }, true);
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && management.open) { event.preventDefault(); event.stopImmediatePropagation(); management.open = false; managementToggle.focus(); return; }
      if (!mobile.matches || !drawer.classList.contains('on')) return;
      if (event.key === 'Escape') { event.preventDefault(); event.stopImmediatePropagation(); closeNavigation(); }
      if (event.key === 'Tab') {
        const controls = [...drawer.querySelectorAll('a,button,input,select,summary')].filter(e => !e.disabled && e.getClientRects().length);
        const first = controls[0], last = controls.at(-1);
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
      }
    }, true);
    document.querySelectorAll('.nav-toggle,.menu-button').forEach(b => { b.replaceChildren(icon('menu')); b.setAttribute('aria-label', '打开导航'); });
    document.querySelectorAll('button#refresh,button#mobileRefresh').forEach(b => b.replaceChildren(icon('refresh')));
    activeNavigation();
    window.addEventListener('popstate', activeNavigation);
    window.addEventListener('pagehide', closeNavigation);
  }
  if (page === 'login') {
    const old = document.querySelector('.logo'); old.replaceChildren(logo());
    document.querySelector('h1').textContent = '登录繁星';
    document.querySelector('.sub').textContent = '继续你的对话与工作';
  }
  // Focus rings are for keyboard navigation only: Tab turns them on, any tap or click turns them off (system.css).
  document.addEventListener('keydown', event => { if (event.key === 'Tab') document.documentElement.dataset.input = 'keyboard'; }, {capture:true});
  document.addEventListener('pointerdown', () => document.documentElement.dataset.input = 'pointer', {capture:true,passive:true});
  // The original handlers perform the action; shared tabs only manage keyboard navigation and state.
  document.querySelectorAll('[role=tablist]').forEach(group => {
    const buttons = () => [...group.querySelectorAll('button')].filter(b => !b.disabled && !b.hidden && b.getClientRects().length);
    const sync = selected => {
      group.querySelectorAll('button').forEach(button => {
        button.setAttribute('role', 'tab');
        button.setAttribute('aria-selected', String(button === selected));
        button.tabIndex = button === selected ? 0 : -1;
      });
    };
    const initial = group.querySelector('button.active,button[aria-selected=true]') || group.querySelector('button');
    sync(initial);
    group.addEventListener('click', event => { const button=event.target.closest('button'); if (button && !button.disabled) sync(button); });
    group.addEventListener('keydown', event => {
      if (event.defaultPrevented || !['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
      const items=buttons(), index=items.indexOf(document.activeElement);
      if (index < 0) return;
      event.preventDefault();
      const next=event.key==='Home'?0:event.key==='End'?items.length-1:(index+(event.key==='ArrowRight'?1:-1)+items.length)%items.length;
      items[next].click(); items[next].focus();
    });
  });
  document.querySelectorAll('.send,.send-button').forEach(button => button.title = matchMedia('(min-width:900px)').matches ? '发送 · Enter 发送，Shift+Enter 换行' : '发送');
  function botsChanged(){if(embedded)notifyHost('bots-changed');}
  function toggleQuota(open){if(embedded)notifyHost('quota',typeof open==='boolean'?{open}:{});else location.assign('/bots');}
  function visit(value){if(embedded)notifyHost('navigate',{url:new URL(value,location.href).href});else location.assign(value);}
  const adminTabList = [
    {key:'hosts', label:'机器', href:'/machines'},
    {key:'apis', label:'API', href:'/apis'},
    {key:'usage', label:'用量', href:'/monitor?tab=usage'},
    {key:'server', label:'服务器', href:'/monitor?tab=vps'}
  ];
  function adminTabKey(value = location.href) {
    let url; try { url = new URL(value, location.href); } catch { return null; }
    if (url.pathname === '/machines') return 'hosts';
    if (url.pathname === '/apis') return 'apis';
    if (url.pathname === '/monitor') return url.searchParams.get('tab') === 'vps' ? 'server' : 'usage';
    return null;
  }
  // Horizontally scrollable tab strip (phones): toggles .fx-tabs-more while tabs are hidden past the right edge
  // (system.css fades that edge) and scrolls the selected tab into view.
  function scrollableTabs(nav) {
    if (!nav || nav._fxTabs) return nav;
    const update = () => nav.classList.toggle('fx-tabs-more', nav.scrollLeft + nav.clientWidth < nav.scrollWidth - 2);
    const reveal = (force = true) => {
      const active = nav.querySelector('[aria-current=page],[aria-selected=true],.active');
      if (!active) return update();
      const box = nav.getBoundingClientRect(), item = active.getBoundingClientRect();
      if (force || item.left < box.left || item.right > box.right) nav.scrollLeft += item.left - box.left - (nav.clientWidth - item.width) / 2;
      update();
    };
    nav._fxTabs = {reveal, update};
    nav.addEventListener('scroll', update, {passive: true});
    if (window.ResizeObserver) { const observer = new ResizeObserver(() => reveal(false)); observer.observe(nav); }
    else addEventListener('resize', () => reveal(false));
    new MutationObserver(update).observe(nav, {childList: true});
    update();
    requestAnimationFrame(() => reveal());
    return nav;
  }
  function adminTabs(container, activeKey, options = {}) {
    const host = typeof container === 'string' ? document.querySelector(container) : container;
    const head = document.createElement('div'); head.className = 'fx-admin-head';
    const title = document.createElement('h1'); title.textContent = options.title || '管理';
    const current = document.createElement('span'); current.className = 'fx-admin-sub'; title.append(current);
    const bar = document.createElement('nav'); bar.className = 'fx-tabs fx-admin-tabs'; bar.setAttribute('aria-label', '管理分类');
    for (const tab of adminTabList) {
      const a = document.createElement('a'); a.className = 'fx-tab'; a.href = tab.href; a.textContent = tab.label; a.dataset.fxAdminTab = tab.key;
      bar.append(a);
    }
    scrollableTabs(bar);
    head.setActive = key => { bar.querySelectorAll('a').forEach(a => { if (a.dataset.fxAdminTab === key) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); }); const label = adminTabList.find(tab => tab.key === key)?.label; current.textContent = label ? ' · ' + label : ''; bar._fxTabs.reveal(); };
    head.setActive(activeKey === undefined ? adminTabKey() : activeKey);
    head.addEventListener('fx-admin-tab', event => { if (options.onSelect && options.onSelect(event.detail.key, event.detail.tab) === false) { event.preventDefault(); head.setActive(event.detail.key); } });
    head.append(title, bar);
    if (host) host.replaceChildren(head);
    return head;
  }
  let toastRegion = null;
  function toast(message, options = {}) {
    if (!toastRegion || !toastRegion.isConnected) {
      toastRegion = document.createElement('div'); toastRegion.className = 'fx-toast-region'; toastRegion.setAttribute('role', 'status'); toastRegion.setAttribute('aria-live', 'polite');
      document.body.append(toastRegion);
    }
    const item = document.createElement('div'); item.className = 'fx-toast' + (options.tone ? ' fx-toast-' + options.tone : '');
    if (options.tone === 'danger') item.append(icon('alert'));
    if (options.tone === 'good') item.append(icon('check'));
    const text = document.createElement('span'); text.textContent = message; item.append(text);
    const dismiss = () => { clearTimeout(timer); item.classList.add('leaving'); setTimeout(() => item.remove(), 140); };
    if (options.action) { const button = document.createElement('button'); button.type = 'button'; button.textContent = options.action.label; button.onclick = () => { options.action.onClick?.(); dismiss(); }; item.append(button); }
    const timer = setTimeout(dismiss, options.duration || 4000);
    toastRegion.append(item);
    return item;
  }
  function alertBanner({title, text, tone = 'danger', actionLabel, onAction, details} = {}) {
    const banner = document.createElement('div'); banner.className = 'fx-alert' + (tone === 'danger' ? '' : ' fx-alert-' + tone); banner.setAttribute('role', 'alert');
    const mark = document.createElement('span'); mark.className = 'fx-alert-icon'; mark.append(icon(tone === 'good' ? 'check' : 'alert'));
    const copy = document.createElement('div'); copy.className = 'fx-alert-copy';
    const heading = document.createElement('strong'); heading.textContent = title || ''; copy.append(heading);
    if (text) { const body = document.createElement('span'); body.textContent = text; copy.append(body); }
    if (details) { const more = document.createElement('details'); const summary = document.createElement('summary'); summary.textContent = '详情'; const pre = document.createElement('pre'); pre.textContent = String(details); more.append(summary, pre); copy.append(more); }
    banner.append(mark, copy);
    if (actionLabel) { const action = document.createElement('button'); action.type = 'button'; action.className = 'fx-alert-action'; action.textContent = actionLabel; action.onclick = () => onAction?.(banner); banner.append(action); }
    return banner;
  }
  // Phone sheets (dialogs rise from the bottom): drag the grabber down to dismiss. The sheet follows the finger 1:1, lets
  // go with the finger's velocity, projects where the flick is heading, and leaves along the way it came in.
  (() => {
    const phone = matchMedia('(max-width:719px)'), calm = matchMedia('(prefers-reduced-motion:reduce)');
    const isSheet = d => phone.matches && !d.classList.contains('bt-wide');
    const EASE = 'cubic-bezier(.32,.72,0,1)';
    const nativeShow = HTMLDialogElement.prototype.showModal, nativeClose = HTMLDialogElement.prototype.close;
    const offset = d => { const m = new DOMMatrixReadOnly(getComputedStyle(d).transform); return m.m42 || 0; };
    const project = v => (v / 1000) * 0.998 / (1 - 0.998);                 // px a flick at v px/s still travels (Apple's decay form)
    const rubber = (over, dim) => (over * dim * 0.55) / (dim + 0.55 * Math.abs(over)); // resistance past the top edge
    let busy = new WeakSet();
    function slideTo(d, to, velocity, done) {
      const from = offset(d), distance = Math.abs(to - from);
      const ms = calm.matches ? 0 : Math.max(160, Math.min(380, (distance / Math.max(Math.abs(velocity), 700)) * 1000));
      const a = d.animate([{transform: `translateY(${from}px)`}, {transform: `translateY(${to}px)`}], {duration: ms, easing: EASE, fill: 'forwards'});
      // A hidden page pauses animations; finish on a timer too, so a sheet can never get stuck half-closed.
      let over = false; const finish = () => { if (!over) { over = true; done(a); } };
      a.finished.then(finish, () => {}); setTimeout(finish, ms + 150);
    }
    HTMLDialogElement.prototype.showModal = function () {
      busy.delete(this);
      nativeShow.call(this);
      if (!this.querySelector(':scope > .fx-sheet-grab')) {
        const grab = document.createElement('div'); grab.className = 'fx-sheet-grab'; grab.setAttribute('aria-hidden', 'true');
        this.prepend(grab);
      }
    };
    HTMLDialogElement.prototype.close = function (value) {
      if (!this.open || busy.has(this) || !isSheet(this) || calm.matches) return nativeClose.call(this, value);
      busy.add(this);
      slideTo(this, this.getBoundingClientRect().height + 40, 0, a => { a.cancel(); busy.delete(this); nativeClose.call(this, value); });
    };
    let drag = null;
    document.addEventListener('pointerdown', event => {
      const grab = event.target.closest && event.target.closest('.fx-sheet-grab');
      const d = grab && grab.closest('dialog[open]');
      if (!d || !isSheet(d) || busy.has(d) || event.button > 0) return;
      try { grab.setPointerCapture(event.pointerId); } catch {}
      d.getAnimations().forEach(a => a.cancel());
      drag = {d, grab, id: event.pointerId, y0: event.clientY, base: offset(d), trail: [[event.timeStamp, event.clientY]], height: d.getBoundingClientRect().height};
    });
    document.addEventListener('pointermove', event => {
      if (!drag || event.pointerId !== drag.id) return;
      const dy = event.clientY - drag.y0 + drag.base;
      drag.trail.push([event.timeStamp, event.clientY]); if (drag.trail.length > 6) drag.trail.shift();
      drag.d.style.transform = `translateY(${dy < 0 ? -rubber(-dy, drag.height) : dy}px)`;
    });
    const release = event => {
      if (!drag || event.pointerId !== drag.id) return;
      const {d, trail, height} = drag; drag = null;
      const [t0, y0] = trail[0], [t1, y1] = trail[trail.length - 1];
      const velocity = t1 > t0 ? ((y1 - y0) / (t1 - t0)) * 1000 : 0;       // px/s, positive = downward
      const now = offset(d);
      d.style.transform = '';
      const projected = now + project(velocity);                           // where the flick is going, not where it let go
      if (event.type !== 'pointercancel' && projected > height * 0.5) {
        busy.add(d);
        slideTo(d, height + 40, velocity, a => { a.cancel(); busy.delete(d); nativeClose.call(d); });
      } else {
        const ms = calm.matches ? 0 : 320;
        const a = d.animate([{transform: `translateY(${now}px)`}, {transform: 'translateY(0)'}], {duration: ms, easing: EASE});
        let over = false; const end = () => { if (!over) { over = true; a.cancel(); } };
        a.finished.then(end, () => {}); setTimeout(end, ms + 150);
      }
    };
    document.addEventListener('pointerup', release);
    document.addEventListener('pointercancel', release);
  })();
  window.FanxinUI = {setAccount, activeNavigation, openNavigation, closeNavigation, icon, avatar, avatarColor, avatarColors, avatarMoods: Object.keys(avatarMoods), initial, displayName, shouldSubmit, visit, toggleQuota, botsChanged, adminTabs, scrollableTabs, adminTabKey, adminTabList, toast, alertBanner};
  if(embedded){
    let active=true;
    const nativeHidden=Object.getOwnPropertyDescriptor(Document.prototype,'hidden').get;
    Object.defineProperty(document,'hidden',{configurable:true,get:()=>!active||nativeHidden.call(document)});
    Object.defineProperty(document,'visibilityState',{configurable:true,get:()=>document.hidden?'hidden':'visible'});
    const dismissPopovers=()=>document.dispatchEvent(new Event('fx-dismiss-popovers'));
    const layout=data=>{
      const body=document.body;
      if(body.classList.contains('fx-frame-collapsed')!==Boolean(data.collapsed)||body.classList.contains('fx-frame-mobile-open')!==Boolean(data.mobile&&!data.collapsed))dismissPopovers();
      if(Number.isFinite(data.navTop))document.documentElement.style.setProperty('--fx-nav-top',data.navTop+'px');
      if(Number.isFinite(data.navBottom))document.documentElement.style.setProperty('--fx-nav-bottom',data.navBottom+'px');
      document.body.classList.toggle('fx-frame-collapsed',data.collapsed);
      document.body.classList.toggle('fx-frame-mobile-open',data.mobile&&!data.collapsed);
      document.body.classList.toggle('fx-host-mobile',Boolean(data.mobile));
      if(mainSurface)mainSurface.inert=Boolean(data.contextOnly||data.mobile&&!data.collapsed);
      const context=document.querySelector('.fx-context-sidebar');if(context)context.inert=!context.classList.contains('fx-page-context')&&Boolean(data.mobile&&data.collapsed);
    };
    const replaceLocal=history.replaceState.bind(history);
    const contextControls=()=>[...document.querySelectorAll('.fx-context-sidebar:not(.fx-page-context) :is(a,button,input,select,summary)')].filter(e=>!e.disabled&&e.tabIndex>=0&&e.getClientRects().length);
    for(const method of ['pushState','replaceState']){
      history[method]=(...args)=>{const result=replaceLocal(...args);activeNavigation();notifyHost('route',{url:location.href,replace:method==='replaceState',title:document.title});return result;};
    }
    window.addEventListener('message',event=>{
      if(event.source!==parent||event.origin!==location.origin||!event.data)return;
      const data=event.data;
      if(data.fanxinHost==='layout')layout(data);
      if(data.fanxinHost==='visibility'&&active!==data.active){active=data.active;document.dispatchEvent(new Event('visibilitychange'));}
      if(data.fanxinHost==='dismiss-modal')window.FanxinUIDismissModal?.();
      if(data.fanxinHost==='dismiss-popovers')dismissPopovers();
      if(data.fanxinHost==='focus-context'){const controls=contextControls(),target=data.last?controls.at(-1):controls[0];if(target)target.focus();else notifyHost('navigation-focus',{target:data.last?'tabs':'launcher'});}
      if(data.fanxinHost==='navigate'){
        const url=new URL(data.url,location.href);if(url.origin!==location.origin)return;
        history.replaceState(null,'',url);window.dispatchEvent(new PopStateEvent('popstate'));
        if(page==='monitor'){window.selectTab?.(url.searchParams.get('tab')==='vps'?'vps':'usage');const range=url.searchParams.get('range');if(['today','7d','30d','all'].includes(range))window.selectRange?.(range);}
      }
    });
    document.addEventListener('click',event=>{
      if(event.target.closest('.nav-toggle,.menu-button')){event.preventDefault();event.stopImmediatePropagation();notifyHost('expand');return;}
      const a=event.target.closest('a[href]');if(!a||a.target||a.hasAttribute('download')||event.button!==0||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
      const url=new URL(a.href,location.href);
      if(url.origin!==location.origin||!['/bots','/admin','/monitor','/apis','/machines'].includes(url.pathname))return;
      if(a.dataset.fxAdminTab&&!a.dispatchEvent(new CustomEvent('fx-admin-tab',{bubbles:true,cancelable:true,detail:{key:a.dataset.fxAdminTab,tab:a}}))){event.preventDefault();event.stopImmediatePropagation();return;}
      if(url.pathname===location.pathname&&url.search===location.search&&url.hash)return;
      event.preventDefault();event.stopImmediatePropagation();visit(url);
    },true);
    document.addEventListener('keydown',event=>{
      if(event.key==='Escape'&&!event.defaultPrevented&&document.body.classList.contains('fx-frame-mobile-open'))notifyHost('escape');
      if(event.key==='Tab'){const controls=contextControls();if((event.shiftKey&&document.activeElement===controls[0])||(!event.shiftKey&&document.activeElement===controls.at(-1))){event.preventDefault();notifyHost('navigation-focus',{target:event.shiftKey?'tabs':'launcher'});}}
    });
    document.addEventListener('pointerdown',()=>notifyHost('interaction'),{passive:true});
    // App-like edge gestures (phones): a finger that starts at the screen edge belongs to the app, not the browser.
    // That keeps the browser's page-peel back/forward swipe from running; a swipe in from the left edge asks the host
    // to go back one level (conversation -> Bot home -> drawer).
    if(matchMedia('(pointer:coarse)').matches){
      const EDGE=14;let edge=null;
      document.addEventListener('touchstart',event=>{
        const t=event.touches[0];
        if(event.touches.length!==1||!(t.clientX<=EDGE||t.clientX>=innerWidth-EDGE)){edge=null;return;}
        edge={x:t.clientX,y:t.clientY,left:t.clientX<=EDGE,dx:0,dy:0};
        if(event.cancelable)event.preventDefault();
      },{passive:false});
      document.addEventListener('touchmove',event=>{if(!edge)return;const t=event.touches[0];edge.dx=t.clientX-edge.x;edge.dy=t.clientY-edge.y;if(event.cancelable)event.preventDefault();},{passive:false});
      document.addEventListener('touchend',()=>{if(edge&&edge.left&&edge.dx>56&&Math.abs(edge.dy)<edge.dx*.6)notifyHost('edge-swipe');edge=null;},{passive:true});
      document.addEventListener('touchcancel',()=>{edge=null;},{passive:true});
    }
    layout(parent.FanxinHost.getLayout());
  }
})();
