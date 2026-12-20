// App shell: boot, routing, sidebar (server switcher, groups, live badges), header (status pill, primary action,
// Ctrl+K palette, DE/EN, theme), offline + countdown banners, footer. Pages live in js/pages/*.js.
import {api} from './api.js';
import {store} from './store.js';
import {t, setLang, lang, detectLang, onLangChange} from './i18n.js';
import {ui, h, clear, replace} from './ui.js';
import {fmt} from './format.js';
import * as pages from './pages/index.js';
import * as actions from './actions.js';
import * as brand from './brand.js';

const $ = (sel, root = document) => root.querySelector(sel);
const GROUPS = ['top', 'server', 'tools', 'advanced', 'manager'];

const app = {route: null, current: null, mounted: null, el: {}, navSig: '', catalog: null, rconCmds: null, userNav: false};
window.ASM = {app, store, api, ui, t};   // debugging/tests

/* ================================================================== theme */
const mq = window.matchMedia('(prefers-color-scheme: light)');
function themePref() {
  const a = store.state.app && store.state.app.theme;
  if (a) return a;
  try { return localStorage.getItem('asm.theme') || 'auto'; } catch (e) { return 'auto'; }
}
function applyTheme() {
  const pref = themePref();
  const eff = pref === 'auto' ? (mq.matches ? 'light' : 'dark') : pref;
  document.documentElement.dataset.theme = eff;
  document.documentElement.dataset.themePref = pref;
  try { localStorage.setItem('asm.theme', pref); } catch (e) { /* ignore */ }
  updateThemeButton();
}
if (mq.addEventListener) mq.addEventListener('change', applyTheme);
async function setTheme(pref) {
  store.setApp({theme: pref});
  applyTheme();
  try { await api.put('/api/app', {theme: pref}); } catch (e) { /* keep local */ }
}
function cycleTheme() {
  const order = ['auto', 'dark', 'light'];
  setTheme(order[(order.indexOf(themePref()) + 1) % order.length]);
  ui.toast({level: 'info', text: t('theme.now', {theme: t(`theme.${themePref()}`)}), timeout: 2000});
}
function updateThemeButton() {
  const b = app.el.themeBtn; if (!b) return;
  const pref = themePref();
  replace(b, ui.icon(pref === 'auto' ? 'monitor' : pref === 'dark' ? 'moon' : 'sun'));
  const label = t('theme.button', {theme: t(`theme.${pref}`)});
  b.setAttribute('aria-label', label); b.title = label;
}

/* ================================================================== language */
async function switchLang(l) {
  store.setApp({lang: l});
  try { await api.put('/api/app', {lang: l}); } catch (e) { /* keep local */ }
  await setLang(l);
}

/* ================================================================== routing */
function parseHash() {
  const raw = location.hash.replace(/^#\/?/, '');
  const qi = raw.indexOf('?');
  const path = qi >= 0 ? raw.slice(0, qi) : raw;
  const qs = qi >= 0 ? raw.slice(qi + 1) : '';
  const parts = path.split('/').filter(Boolean).map(p => { try { return decodeURIComponent(p); } catch (e) { return p; } });
  const query = Object.fromEntries(new URLSearchParams(qs));
  if (parts[0] === 's' && parts[1]) return {sid: parts[1], page: parts[2] || 'dashboard', query, qs};
  return {sid: null, page: parts[0] || '', query, qs};
}

export function navigate(hash, {replace: rep = false} = {}) {
  if (!hash.startsWith('#')) hash = '#' + hash;
  app.userNav = true;
  if (rep) { history.replaceState(null, '', hash); onRoute(); }
  else if (location.hash === hash) onRoute(true);
  else location.hash = hash;
}

function firstServerId() { const l = store.serverList(); return l.length ? l[0].id : null; }
function currentSid() {
  if (app.route && app.route.sid && store.server(app.route.sid)) return app.route.sid;
  let last = null;
  try { last = localStorage.getItem('asm.sid'); } catch (e) { /* ignore */ }
  if (last && store.server(last)) return last;
  return firstServerId();
}
function hrefFor(meta, sid) {
  if (meta.scope === 'server') return sid ? `#/s/${encodeURIComponent(sid)}/${meta.id}` : '#/setup';
  return `#/${meta.id}`;
}

async function onRoute(force) {
  const r = parseHash();
  const b = store.state.bootstrap || {};
  const hasServers = store.serverList().length > 0;
  if (!r.page) {
    navigate((b.first_run && !hasServers) || !hasServers ? '#/setup' : `#/s/${encodeURIComponent(currentSid())}/dashboard`, {replace: true});
    return;
  }
  if (!pages.isKnown(r.page)) { navigate('#/', {replace: true}); return; }
  const mod = await pages.load(r.page);
  const meta = mod.meta;
  if (meta.scope === 'server' && (!r.sid || !store.server(r.sid))) {
    const sid = currentSid();
    if (!sid) { navigate('#/setup', {replace: true}); return; }
    navigate(`#/s/${encodeURIComponent(sid)}/${r.page}${r.qs ? '?' + r.qs : ''}`, {replace: true});
    return;
  }
  if (r.sid) { try { localStorage.setItem('asm.sid', r.sid); } catch (e) { /* ignore */ } }
  const prev = app.route;
  app.route = r;
  const samePage = prev && prev.page === r.page && prev.sid === r.sid && app.mounted && !force;
  if (samePage) {
    if (prev.qs === r.qs) return;
    if (app.mounted.onQuery) { try { app.mounted.onQuery(r.query); } catch (e) { console.error(e); } renderChrome(); return; }
  }
  mountPage(mod, r);
}

function mountPage(mod, r) {
  if (app.mounted && app.mounted.unmount) { try { app.mounted.unmount(); } catch (e) { console.error(e); } }
  app.mounted = null;
  app.customTitle = null;
  ui.closePopover();
  const host = app.el.content;
  clear(host);
  const el = h('div', {class: `page page-${r.page}`, 'data-page': r.page});
  host.appendChild(el);
  app.current = mod.meta;
  closeDrawer();
  renderChrome();
  if (!mod.mount) {
    el.appendChild(ui.card({body: ui.empty({icon: 'alert', title: t('shell.page_broken_title'), text: t('shell.page_broken_text', {page: t(mod.meta.titleKey)}),
      action: {label: t('common.reload'), icon: 'refresh', onClick: () => location.reload()}})}));
    return;
  }
  try {
    app.mounted = mod.mount(el, makeCtx(r)) || {};
  } catch (e) {
    console.error('[page mount]', r.page, e);
    clear(el);
    el.appendChild(ui.card({body: ui.empty({icon: 'alert', title: t('shell.page_broken_title'), text: String(e && e.message || e),
      action: {label: t('common.reload'), icon: 'refresh', onClick: () => location.reload()}})}));
  }
  if (app.userNav) {
    const h1 = $('#page-title');
    if (h1) { h1.setAttribute('tabindex', '-1'); h1.focus({preventScroll: true}); }
    window.scrollTo({top: 0});
  }
}

function makeCtx(r) {
  return {
    serverId: r.sid, api, store, t, lang: lang(), ui, navigate, query: r.query || {}, fmt, brand, actions,
    setTitle: (s) => { app.customTitle = s; renderHeader(); },
    openPalette,
  };
}

/* ================================================================== shell DOM */
function buildShell() {
  const root = $('#app');
  clear(root);
  const skip = h('a', {class: 'skip', href: '#main'}, t('shell.skip'));
  skip.addEventListener('click', (e) => { e.preventDefault(); app.el.main.focus(); });

  const logo = h('img', {src: brand.LOGO.s48, alt: '', width: '34', height: '34', class: 'brand-logo'});
  const brandEl = h('a', {class: 'brand', href: '#/', 'aria-label': brand.FULL_NAME},
    logo, h('span', {class: 'brand-t'}, h('span', {class: 'brand-name'}, brand.APP_NAME), h('span', {class: 'brand-sub'}, brand.BRAND, h('span', {class:'build-tag'}, 'v' + (store.state.version || '2.0.0')))));
  const switcher = h('button', {type: 'button', class: 'instance', 'aria-haspopup': 'menu', 'aria-expanded': 'false'});
  switcher.addEventListener('click', () => openSwitcher(switcher));
  const nav = h('nav', {class: 'nav', 'aria-label': t('shell.nav_label')});
  const sideFoot = h('div', {class: 'sidebar-foot'});
  const sidebar = h('aside', {class: 'sidebar', id: 'sidebar', 'aria-label': t('shell.sidebar_label')}, brandEl, switcher, nav, sideFoot);

  const menuBtn = h('button', {type: 'button', class: 'btn btn-ghost btn-icon menu-btn', 'aria-label': t('shell.menu'), 'aria-controls': 'sidebar', 'aria-expanded': 'false'}, ui.icon('menu'));
  menuBtn.addEventListener('click', (e) => { e.stopPropagation(); toggleDrawer(); });
  const titleBox = h('div', {class: 'page-title'}, h('span', {class: 'crumb', id: 'crumb'}), h('h1', {id: 'page-title'}));
  const search = h('button', {type: 'button', class: 'search-trigger', 'aria-label': t('palette.open'), 'aria-keyshortcuts': 'Control+K'},
    ui.icon('search', {size: 'sm'}), h('span', {class: 'lbl-t'}, t('palette.trigger')), ui.kbd('Ctrl K'));
  search.addEventListener('click', () => openPalette());
  const pillSlot = h('div', {class: 'pill-slot'});
  const actSlot = h('div', {class: 'top-actions hide-m'});
  const langSeg = ui.segmented({options: [{value: 'de', label: 'DE'}, {value: 'en', label: 'EN'}], value: lang(), size: 'sm',
    ariaLabel: t('shell.language'), onChange: (v) => switchLang(v)});
  langSeg.classList.add('lang-seg');
  const themeBtn = h('button', {type: 'button', class: 'btn btn-ghost btn-icon theme-btn'});
  themeBtn.addEventListener('click', cycleTheme);
  const topbar = h('header', {class: 'topbar'}, menuBtn, titleBox, h('div', {class: 'spacer'}), search, pillSlot, actSlot, langSeg, themeBtn);

  const offline = h('div', {class: 'offline-slot'});
  const strip = h('div', {class: 'strip-slot'});
  const content = h('div', {class: 'content-inner'});
  const footer = buildFooter();
  const main = h('main', {class: 'content', id: 'main', tabindex: '-1'}, offline, strip, content, footer);
  const mainCol = h('div', {class: 'main'}, topbar, main);
  const shell = h('div', {class: 'app'}, sidebar, mainCol);
  shell.addEventListener('click', (e) => { if (shell.classList.contains('drawer') && !sidebar.contains(e.target)) closeDrawer(); });
  root.append(skip, shell);
  Object.assign(app.el, {root, shell, sidebar, nav, switcher, sideFoot, topbar, menuBtn, pillSlot, actSlot, langSeg, themeBtn, offline, strip, content, main, footer, search});
  updateThemeButton();
}

function extLink(label, url, {title, cls} = {}) {
  const a = h('a', {href: url, target: '_blank', rel: 'noopener noreferrer', title, class: cls}, label);
  a.addEventListener('click', (e) => { e.preventDefault(); brand.openExternal(url, api); });
  return a;
}

function buildFooter() {
  const f = h('footer', {class: 'app-footer'});
  f.render = () => {
    const v = store.state.version ? ` v${store.state.version}` : '';
    replace(f,
      h('div', {class: 'foot-l'}, h('img', {src: brand.LOGO.s32, alt: '', width: '16', height: '16'}),
        h('span', null, `${brand.BRAND} · ${brand.APP_NAME}${v} · ${brand.COPYRIGHT} · ${brand.LICENSE}`)),
      h('div', {class: 'foot-r'},
        extLink(t('footer.help') + ' ↗', brand.HELP_URL),
        h('span', {'aria-hidden': 'true', class: 'sep'}, '·'),
        extLink(t('footer.coffee'), brand.KOFI_URL, {title: t('footer.coffee_tip'), cls: 'kofi'}),
        h('span', {'aria-hidden': 'true', class: 'sep'}, '·'),
        extLink(t('footer.updates') + ' ↗', brand.RELEASES_URL)));
  };
  f.render();
  return f;
}

/* ================================================================== drawer (mobile) */
function toggleDrawer() {
  const open = !app.el.shell.classList.contains('drawer');
  app.el.shell.classList.toggle('drawer', open);
  app.el.menuBtn.setAttribute('aria-expanded', String(open));
  if (open) app.el.nav.querySelector('a')?.focus();
}
function closeDrawer() {
  if (!app.el.shell || !app.el.shell.classList.contains('drawer')) return;
  if (app.el.sidebar.contains(document.activeElement)) app.el.menuBtn.focus();
  app.el.shell.classList.remove('drawer'); app.el.menuBtn.setAttribute('aria-expanded', 'false');
}

/* ================================================================== sidebar */
function navVisible(meta) {
  if (meta.id === 'setup') return true;
  if (typeof meta.visible === 'function') { try { return meta.visible(store.state); } catch (e) { return true; } }
  if (meta.id === 'cluster') return store.serverList().length > 1 || store.state.clusters.length > 0 || !!store.state.app.advanced_mode;
  return true;
}

function renderSidebar() {
  const sid = currentSid();
  const hasServers = !!sid;
  const all = pages.metas();
  const sig = [lang(), sid || '', all.map(m => m.id + (navVisible(m) ? 1 : 0)).join(','), hasServers].join('|');
  if (sig !== app.navSig) {
    app.navSig = sig;
    const nav = app.el.nav; clear(nav);
    for (const g of GROUPS) {
      const items = all.filter(m => (m.group || 'manager') === g && navVisible(m) && (m.scope !== 'server' || hasServers))
        .sort((a, b) => (a.order ?? 50) - (b.order ?? 50));
      if (!items.length) continue;
      if (g !== 'top') nav.appendChild(h('div', {class: 'nav-group', id: `ng-${g}`}, t(`nav.group.${g}`)));
      const ul = h('ul', {class: 'nav-list', 'aria-labelledby': g !== 'top' ? `ng-${g}` : null});
      for (const m of items) {
        const a = h('a', {href: hrefFor(m, sid), 'data-page': m.id}, ui.icon(m.icon || 'file'), h('span', {class: 'nav-t'}, t(m.titleKey)), h('span', {class: 'nav-badge'}));
        a.addEventListener('click', () => { app.userNav = true; closeDrawer(); });
        ul.appendChild(h('li', null, a));
      }
      nav.appendChild(ul);
    }
  }
  for (const a of app.el.nav.querySelectorAll('a[data-page]')) {
    const id = a.dataset.page;
    if (app.route && app.route.page === id) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    const meta = pages.get(id)?.meta;
    const slot = a.querySelector('.nav-badge');
    let bd = null;
    try { bd = meta && meta.badge ? meta.badge(store.state, sid) : null; } catch (e) { bd = null; }
    const rt = sid ? store.runtime(sid) : null;
    if (!bd && id === 'updates' && rt && (rt.update_available || (rt.mods_update_available || []).length)) bd = {text: t('nav.badge.new'), tone: 'accent'};
    if (!bd && id === 'players' && rt && rt.state === 'running' && rt.players) bd = {text: String(rt.players)};
    if (!bd && id === 'mods' && sid) { const s = store.server(sid); const n = s && Array.isArray(s.mods) ? s.mods.length : 0; if (n) bd = {text: String(n)}; }
    if (!bd && id === 'servers') { const n = store.serverList().length; if (n > 1) bd = {text: String(n)}; }
    const key = bd ? bd.text + (bd.tone || '') : '';
    if (slot.dataset.k !== key) {
      slot.dataset.k = key; clear(slot);
      if (bd) slot.appendChild(!bd.tone || bd.tone === 'count' ? h('span', {class: 'count'}, bd.text) : ui.badge(bd.text, bd.tone));
    }
  }
  renderSwitcher();
  const fk = (store.state.version || '') + store.state.sim + lang();
  if (app.el.sideFoot.dataset.k !== fk) {
    app.el.sideFoot.dataset.k = fk;
    replace(app.el.sideFoot, ui.icon('sparkle', {size: 'sm'}), h('span', null, `v${store.state.version || '2.0.0'}`),
      store.state.sim ? ui.badge(t('shell.sim'), 'warn') : null,
      extLink('☕', brand.KOFI_URL, {title: t('footer.coffee_tip'), cls: 'side-kofi'}));
  }
}

function renderSwitcher() {
  const sw = app.el.switcher;
  const sid = currentSid();
  const s = sid && store.server(sid);
  if (!s) { sw.hidden = true; return; }
  sw.hidden = false;
  const rt = store.runtime(sid) || {};
  const map = store.map(s.map);
  const key = [sid, s.name, rt.state, s.map, lang(), rt.job && Math.round(rt.job.progress || 0)].join('|');
  if (sw.dataset.k === key) return;
  sw.dataset.k = key;
  replace(sw, ui.mapImage(s.map, {small: true, cls: 'inst-img'}),
    h('span', {class: 'inst-t'}, h('span', {class: 'n'}, s.name),
      h('span', {class: 'm'}, h('span', {class: `sdot st-${rt.state || 'stopped'}`, 'aria-hidden': 'true'}), `${ui.stateLabel(rt)} · ${ui.mapName(s.map)}`)),
    ui.icon('chevud', {size: 'sm'}));
  sw.setAttribute('aria-label', t('shell.switch_server', {name: s.name}));
}

function openSwitcher(anchor) {
  const sid = currentSid();
  const items = [{header: t('shell.your_servers')}];
  for (const s of store.serverList()) {
    const rt = store.runtime(s.id) || {};
    items.push({label: s.name, sub: `${ui.stateLabel(rt)} · ${ui.mapName(s.map)}`, active: s.id === sid,
      iconEl: ui.mapImage(s.map, {small: true, cls: 'menu-map'}),
      onClick: () => { const page = app.current && app.current.scope === 'server' ? app.current.id : 'dashboard'; navigate(`#/s/${encodeURIComponent(s.id)}/${page}`); }});
  }
  items.push({sep: true});
  items.push({label: t('shell.add_server'), icon: 'plus', onClick: () => navigate('#/servers?add=1')});
  items.push({label: t('shell.manage_servers'), icon: 'server', onClick: () => navigate('#/servers')});
  ui.menu(anchor, items, {align: 'start', width: anchor.offsetWidth});
}

/* ================================================================== header */
function renderHeader() {
  const meta = app.current;
  const sid = app.route && app.route.sid;
  const s = sid && store.server(sid);
  const title = app.customTitle || (meta ? t(meta.titleKey) : '');
  $('#page-title').textContent = title;
  $('#crumb').textContent = s ? s.name : brand.FULL_NAME;
  // A local start/stop button above remote machines is dangerously ambiguous.
  const pillSid = meta?.id === 'fleet' ? null : sid || (meta?.scope === 'global' ? currentSid() : null);
  const rt = pillSid ? store.runtime(pillSid) : null;
  const cdLeft = rt && rt.countdown ? Math.round((rt.countdown.ends_at - Date.now() / 1000) / 15) : '';
  const pk = rt ? [rt.state, rt.phase, rt.players, rt.max_players, rt.job && Math.round(rt.job.progress || 0), cdLeft, lang(), pillSid].join('|') : 'none' + lang();
  if (app.el.pillSlot.dataset.k !== pk) {
    app.el.pillSlot.dataset.k = pk;
    clear(app.el.pillSlot);
    if (rt) {
      const pill = ui.statusPill(rt, {button: true, live: true});
      pill.setAttribute('aria-label', `${t('shell.status')}: ${ui.stateLabel(rt)} ${ui.stateSub(rt)}`.trim());
      pill.addEventListener('click', () => openStatusPopover(pill, pillSid));
      app.el.pillSlot.appendChild(pill);
    }
  }
  const ak = rt ? [rt.state, pillSid, lang(), store.activeJobs(pillSid).length, actions.transitionHint(rt, store.activeJobs(pillSid))].join('|') : 'none';
  if (app.el.actSlot.dataset.k !== ak) {
    app.el.actSlot.dataset.k = ak;
    replace(app.el.actSlot, primaryActions(pillSid, rt, {header: true}));
  }
  const dot = rt ? ({running: '● ', crashed: '✖ ', starting: '◐ ', stopping: '◐ ', updating: '⟳ ', installing: '⟳ '}[rt.state] || '') : '';
  document.title = `${brand.APP_NAME} v${store.state.version || '2.0.0'}  ·  ${dot}${title}`;
}

/** primary actions for a server state (one obvious next action, 10-ux §1.5) */
export function primaryActions(sid, rt, {header = false, size = 'md'} = {}) {
  if (!sid || !rt) return [];
  const sz = header ? 'md' : size;
  const busy = store.activeJobs(sid).some(j => ['start', 'stop', 'restart'].includes(j.kind));
  switch (rt.state) {
    case 'not_installed': {
      const srv = store.server(sid);
      return [ui.button({label: t('action.install'), icon: 'download', variant: 'primary', size: sz, onClick: async () => {
        const job = srv && srv.install_id ? await actions.installServer(srv.install_id) : null;
        if (!job) navigate('#/setup');
      }})];
    }
    case 'installing': case 'updating':
      return [ui.button({label: t('action.show_progress'), icon: 'activity', variant: 'secondary', size: sz,
        onClick: () => navigate(`#/s/${encodeURIComponent(sid)}/${rt.state === 'updating' ? 'updates' : 'dashboard'}`)})];
    case 'stopped':
      return [ui.button({label: t('action.start'), icon: 'play', variant: 'primary', size: sz, busy, onClick: () => actions.start(sid)})];
    case 'crashed':
      return [ui.button({label: t('action.restart_server'), icon: 'restart', variant: 'primary', size: sz, onClick: () => actions.start(sid)})];
    case 'starting': case 'stopping': case 'restarting': return actions.transitionButtons(sid, rt, sz);
    case 'running':
      return [ui.button({label: t('action.restart'), icon: 'restart', variant: 'secondary', size: sz, onClick: () => actions.restart(sid)}),
        ui.button({label: t('action.stop'), icon: 'stop', variant: 'danger-outline', size: sz, onClick: () => actions.stop(sid)})];
    default: return [];
  }
}

function openStatusPopover(anchor, sid) {
  const rt = store.runtime(sid) || {};
  const s = store.server(sid) || {};
  const map = store.map(s.map);
  const rows = [
    [t('status.map'), ui.mapName(s.map)],
    [t('status.state'), ui.stateLabel(rt)],
    rt.state === 'running' ? [t('status.uptime'), actions.uptime(rt) || '–'] : null,
    [t('status.players'), `${rt.players ?? 0} / ${rt.max_players ?? s.player_slots ?? '?'}`],
    [t('status.version'), rt.buildid ? `Build ${rt.buildid}` + (rt.update_available ? ` → ${rt.latest_buildid}` : '') : '–'],
    [t('status.ports'), rt.ports ? `${t('status.game')} ${rt.ports.game} · RCON ${rt.ports.rcon}` : '–'],
    rt.pid ? ['PID', String(rt.pid)] : null,
    rt.ram_mb != null ? [t('status.ram'), fmt.mb(rt.ram_mb)] : null,
    rt.cpu != null ? ['CPU', fmt.percent(rt.cpu)] : null,
  ];
  const body = h('div', {class: 'status-pop'},
    h('div', {class: 'sp-head'}, ui.mapImage(s.map, {small: true, cls: 'sp-img'}), h('div', null, h('div', {class: 'sp-n'}, s.name), h('div', {class: 'hint'}, ui.stateSub(rt) || ui.stateLabel(rt)))),
    ui.dl(rows.filter(Boolean)),
    h('div', {class: 'sp-act'}, primaryActions(sid, rt, {size: 'sm'}),
      ui.button({label: t('nav.dashboard'), size: 'sm', variant: 'ghost', iconRight: 'chevr', onClick: () => { ui.closePopover(); navigate(`#/s/${encodeURIComponent(sid)}/dashboard`); }})));
  ui.popover(anchor, body, {align: 'end', width: 300, ariaLabel: t('shell.status')});
}

/* ================================================================== banners */
function renderOffline() {
  const off = !store.state.online;
  document.body.classList.toggle('is-offline', off);
  const slot = app.el.offline;
  if (!off) { if (slot.firstChild) { clear(slot); slot.dataset.k = ''; } return; }
  const k = 'off' + store.state.reconnectIn + lang();
  if (slot.dataset.k === k) return;
  slot.dataset.k = k;
  replace(slot, ui.banner({tone: 'danger', title: t('offline.title'), text: t('offline.text', {s: store.state.reconnectIn}),
    actions: [ui.button({label: t('offline.retry'), icon: 'refresh', size: 'sm', onClick: async () => {
      try { await store.refresh(); store.state.online = true; store.notify('online'); } catch (e) { /* still offline */ }
    }})]}));
}

let stripTimer = null;
function renderStrip() {
  const sid = (app.route && app.route.sid) || currentSid();
  const rt = sid && store.runtime(sid);
  const slot = app.el.strip;
  const cd = rt && rt.countdown;
  const k = cd ? [sid, cd.action, cd.ends_at, lang()].join('|') : '';
  if (slot.dataset.k === k) return;
  slot.dataset.k = k;
  clearInterval(stripTimer);
  if (!cd || !cd.ends_at) { clear(slot); return; }
  const time = h('span', {class: 'mono cd-time'});
  const tick = () => { time.textContent = fmt.clock(cd.ends_at - Date.now() / 1000); };
  tick(); stripTimer = setInterval(tick, 1000);
  replace(slot, h('div', {class: 'banner warn countdown-strip', role: 'status'}, ui.icon('clock'),
    h('div', {class: 'banner-c'}, h('div', {class: 't'}, t(`countdown.${cd.action}`, null, cd.action), ' ', time), h('div', {class: 'banner-text'}, t('countdown.players_warned'))),
    h('div', {class: 'actions'}, ui.button({label: t('countdown.cancel'), size: 'sm', icon: 'x', onClick: () => actions.cancelCountdown(sid)}))));
}

function renderChrome() {
  if (!app.el.shell) return;
  const noServers = store.serverList().length === 0;
  app.el.shell.classList.toggle('focus-mode', noServers && !!app.route && app.route.page === 'setup');
  renderSidebar();
  renderHeader();
  renderOffline();
  renderStrip();
  if (app.el.footer && app.el.footer.dataset.v !== store.state.version + lang()) { app.el.footer.dataset.v = store.state.version + lang(); app.el.footer.render(); }
}

/* ================================================================== command palette */
const norm = s => String(s || '').toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, '').replace(/ß/g, 'ss');

function score(q, hay) {
  if (!q) return 1;
  let total = 0;
  for (const w of q.split(/\s+/).filter(Boolean)) {
    let best = 0;
    for (const [txt, weight] of hay) {
      const n = norm(txt); if (!n) continue;
      const i = n.indexOf(w);
      if (i === 0) best = Math.max(best, 10 * weight);
      else if (i > 0) best = Math.max(best, (/[\s|_.\-/(]/.test(n[i - 1]) ? 7 : 4) * weight);
    }
    if (!best) return 0;
    total += best;
  }
  return total;
}

async function loadCatalog() {
  if (app.catalog) return app.catalog;
  try {
    const c = await api.get('/api/catalog');
    app.catalog = Array.isArray(c) ? c : (c && (c.settings || c.items || c.catalog)) || [];
  } catch (e) { app.catalog = []; }
  return app.catalog;
}
async function loadRconCmds() {
  if (app.rconCmds) return app.rconCmds;
  try { const r = await api.get('/api/rcon/commands'); app.rconCmds = Array.isArray(r) ? r : (r && (r.commands || r.items)) || []; }
  catch (e) { app.rconCmds = []; }
  return app.rconCmds;
}

const DAMAGE_WORDS = 'Schaden Schadenszahlen Schadenzahlen Schadenanzeige damage numbers dmg floating text zahlen ShowFloatingDamageText';

function paletteItems() {
  const sid = currentSid();
  const rt = sid ? store.runtime(sid) : null;
  const items = [];
  const L = lang();
  const A = (id, label, icon, run, kw = '') => items.push({group: 'actions', id, label, icon, run, hay: [[label, 3], [kw, 2]]});
  if (sid && rt) {
    if (rt.state === 'stopped' || rt.state === 'crashed') A('start', t('action.start'), 'play', () => actions.start(sid), 'start run play starten');
    if (rt.state === 'running') {
      A('restart', t('action.restart'), 'restart', () => actions.restart(sid), 'restart reboot neustart');
      A('stop', t('action.stop'), 'stop', () => actions.stop(sid), 'stop shutdown stoppen beenden');
      A('save', t('action.save_world'), 'save', () => actions.saveWorld(sid), 'saveworld speichern save');
    }
    A('backup', t('action.backup_now'), 'archive', () => actions.backupNow(sid), 'backup sicherung');
    A('invite', t('action.copy_invite'), 'copy', () => actions.copyInvite(sid), 'invite einladen friends freunde ip address adresse join');
    A('updates', t('action.check_updates'), 'pkg', () => navigate(`#/s/${encodeURIComponent(sid)}/updates?check=1`), 'update patch aktualisieren');
    items.push({group: 'actions', id: 'damage', label: t('fun.damage.palette'), icon: 'zap', hint: t('fun.damage.palette_hint'),
      run: async () => { const cur = await actions.getDamageNumbers(sid); if (cur === null) return; await actions.damageNumbers(sid, !cur); },
      hay: [[t('fun.damage.palette'), 3], [DAMAGE_WORDS, 3]]});
  }
  A('theme', t('palette.toggle_theme'), 'sun', cycleTheme, 'theme dark light hell dunkel design farbe');
  A('lang', L === 'de' ? 'Switch to English' : 'Auf Deutsch umschalten', 'lang', () => switchLang(L === 'de' ? 'en' : 'de'), 'language sprache english deutsch');
  A('addserver', t('shell.add_server'), 'plus', () => navigate('#/servers?add=1'), 'new server neuer add hinzufugen instance');
  A('coffee', t('footer.coffee'), 'heart', () => brand.openExternal(brand.KOFI_URL, api), 'kofi coffee kaffee support spenden donate');
  for (const m of pages.metas()) {
    if (!navVisible(m) || (m.scope === 'server' && !sid)) continue;
    const label = t(m.titleKey);
    items.push({group: 'pages', id: 'p-' + m.id, label, icon: m.icon, run: () => navigate(hrefFor(m, sid)), hay: [[label, 3], [m.id, 2], [t(`nav.kw.${m.id}`, null, ''), 2]]});
  }
  for (const s of store.serverList()) {
    if (s.id === sid) continue;
    items.push({group: 'servers', id: 's-' + s.id, label: s.name, icon: 'server', hint: ui.mapName(s.map),
      run: () => navigate(`#/s/${encodeURIComponent(s.id)}/dashboard`), hay: [[s.name, 3], [s.map, 1]]});
  }
  if (sid && app.catalog) {
    for (const c of app.catalog) {
      const label = (L === 'de' ? c.label_de : c.label_en) || c.label_en || c.key;
      const extra = c.id === brand.DAMAGE_SETTING_ID ? DAMAGE_WORDS : '';
      items.push({group: 'settings', id: 'set-' + c.id, label, icon: 'sliders', hint: `${c.key} · ${c.file || ''}`, mono: true,
        run: () => navigate(`#/s/${encodeURIComponent(sid)}/settings?tab=all&q=${encodeURIComponent(c.key)}`),
        hay: [[label, 3], [c.key, 3], [extra, 3], [(c.synonyms || []).join(' '), 2], [c.label_en, 2], [c.label_de, 2], [L === 'de' ? c.desc_de : c.desc_en, 1], [c.category, 1]]});
    }
  }
  if (sid && app.rconCmds) {
    for (const c of app.rconCmds) {
      const cmd = typeof c === 'string' ? c : (c.command || c.name || c.cmd || '');
      if (!cmd) continue;
      const desc = typeof c === 'string' ? '' : ((L === 'de' ? (c.desc_de || c.description_de) : (c.desc_en || c.description_en)) || c.desc || c.description || '');
      items.push({group: 'console', id: 'cmd-' + cmd, label: cmd, icon: 'terminal', hint: desc,
        run: () => navigate(`#/s/${encodeURIComponent(sid)}/console?cmd=${encodeURIComponent(cmd)}`), hay: [[cmd, 3], [desc, 1]]});
    }
  }
  return items;
}

function highlight(text, q) {
  const words = norm(q).split(/\s+/).filter(Boolean);
  const n = norm(text);
  if (!words.length || n.length !== text.length) return [text];
  for (const w of words) {
    const i = n.indexOf(w);
    if (i >= 0) return [text.slice(0, i), h('mark', null, text.slice(i, i + w.length)), text.slice(i + w.length)];
  }
  return [text];
}

function openPalette(initial = '') {
  if (document.querySelector('.palette')) return;
  const prevFocus = document.activeElement;
  const listId = ui.uid('pl');
  const inp = h('input', {type: 'text', role: 'combobox', 'aria-expanded': 'true', 'aria-controls': listId, 'aria-autocomplete': 'list',
    'aria-label': t('palette.label'), placeholder: t('palette.placeholder'), autocomplete: 'off', spellcheck: 'false'});
  inp.value = initial;
  const list = h('div', {class: 'palette-list', role: 'listbox', id: listId, 'aria-label': t('palette.results')});
  const foot = h('div', {class: 'palette-foot'}, h('span', null, ui.kbd('↑'), ui.kbd('↓'), ' ', t('palette.nav')), h('span', null, ui.kbd('Enter'), ' ', t('palette.run')), h('span', null, ui.kbd('Esc'), ' ', t('palette.close')));
  const pal = h('div', {class: 'palette', role: 'dialog', 'aria-modal': 'true', 'aria-label': t('palette.label')},
    h('div', {class: 'palette-in'}, ui.icon('search'), inp, ui.kbd('Esc')), list, foot);
  const scrim = h('div', {class: 'scrim palette-scrim'}, pal);
  let sel = 0, shown = [];
  const paint = () => {
    shown.forEach((x, i) => x.el.setAttribute('aria-selected', String(i === sel)));
    if (shown[sel]) { inp.setAttribute('aria-activedescendant', shown[sel].el.id); shown[sel].el.scrollIntoView({block: 'nearest'}); }
    else inp.removeAttribute('aria-activedescendant');
  };
  const render = () => {
    const q = norm(inp.value.trim());
    const scored = paletteItems().map(it => ({it, s: score(q, it.hay)})).filter(x => x.s > 0);
    const order = q ? ['actions', 'pages', 'settings', 'servers', 'console'] : ['actions', 'pages', 'servers'];
    const LIMIT = {actions: 7, pages: q ? 6 : 16, settings: 8, servers: 5, console: 5};
    shown = [];
    clear(list);
    for (const g of order) {
      const gi = scored.filter(x => x.it.group === g).sort((a, b) => b.s - a.s).slice(0, LIMIT[g]);
      if (!gi.length) continue;
      list.appendChild(h('div', {class: 'menu-label', role: 'presentation'}, t(`palette.group.${g}`)));
      for (const {it} of gi) {
        const idx = shown.length;
        const opt = h('div', {class: 'palette-item', role: 'option', id: `${listId}-${idx}`, 'aria-selected': 'false'},
          h('span', {class: 'ico'}, ui.icon(it.icon || 'chevr', {size: 'sm'})),
          h('span', {class: 'pi-t'}, h('span', {class: 'pi-l'}, highlight(it.label, inp.value.trim())), it.hint ? h('span', {class: ['s', it.mono && 'mono-hint']}, it.hint) : null),
          h('span', {class: 'r'}, ui.icon('arrowr', {size: 'xs'})));
        opt.addEventListener('mousemove', () => { if (sel !== idx) { sel = idx; paint(); } });
        opt.addEventListener('click', () => run(idx));
        shown.push({it, el: opt});
        list.appendChild(opt);
      }
    }
    if (!shown.length) list.appendChild(h('div', {class: 'palette-empty'}, ui.icon('search'), h('div', null, t('palette.empty', {q: inp.value.trim()})), h('div', {class: 'hint'}, t('palette.empty_hint'))));
    sel = Math.min(sel, Math.max(0, shown.length - 1));
    paint();
  };
  const close = () => { scrim.remove(); document.removeEventListener('keydown', onKey, true); if (prevFocus && prevFocus.focus) prevFocus.focus(); };
  const run = (i) => {
    const x = shown[i]; if (!x) return; close();
    try { const r = x.it.run(); if (r && r.catch) r.catch(e => ui.errorToast(e)); } catch (e) { console.error(e); }
  };
  const onKey = (e) => {
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); sel = Math.min(shown.length - 1, sel + 1); paint(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); sel = Math.max(0, sel - 1); paint(); }
    else if (e.key === 'Enter') { e.preventDefault(); run(sel); }
    else if (e.key === 'Tab') { e.preventDefault(); inp.focus(); }
  };
  inp.addEventListener('input', () => { sel = 0; render(); });
  scrim.addEventListener('mousedown', (e) => { if (e.target === scrim) close(); });
  document.addEventListener('keydown', onKey, true);
  document.body.appendChild(scrim);
  render();
  inp.focus();
  Promise.all([loadCatalog(), loadRconCmds()]).then(() => { if (scrim.isConnected) render(); });
}
export {openPalette};

/* ================================================================== boot */
function bootError(err) {
  const root = $('#app');
  replace(root, h('div', {class: 'boot-error'},
    h('img', {src: brand.LOGO.s256, alt: '', width: '96', height: '96'}),
    h('h1', null, t('offline.boot_title')),
    h('p', null, t('offline.boot_text')),
    h('p', {class: 'hint mono'}, ui.errorText(err)),
    ui.button({label: t('offline.retry'), icon: 'refresh', variant: 'primary', onClick: () => location.reload()})));
}

async function boot() {
  applyTheme();
  let stored = 'auto';
  try { stored = localStorage.getItem('asm.lang') || 'auto'; } catch (e) { /* ignore */ }
  await setLang(detectLang(stored));
  try {
    await store.init();
  } catch (e) {
    console.error('bootstrap failed', e);
    bootError(e);
    const retry = setInterval(async () => { try { await api.get('/api/ping', {timeout: 3000}); clearInterval(retry); location.reload(); } catch (x) { /* still down */ } }, 4000);
    return;
  }
  const appLang = store.state.app && store.state.app.lang;
  const want = appLang && appLang !== 'auto' ? appLang : (store.state.bootstrap.lang && store.state.bootstrap.lang !== 'auto' && stored === 'auto' ? store.state.bootstrap.lang : detectLang(stored));
  if (want !== lang()) await setLang(want);
  applyTheme();
  buildShell();
  await pages.loadAll();
  app.navSig = '';
  store.subscribe((s, reason) => {
    renderChrome();
    if (reason === 'app' || reason === 'refresh' || reason === 'bootstrap') applyTheme();
  });
  store.onEvent((ev) => {
    if (ev.type === 'toast') {
      const d = ev.data || {};
      ui.toast({level: d.level, key: d.key, text: d.text, params: d.params});
    }
    if (app.mounted && app.mounted.onEvent) { try { app.mounted.onEvent(ev); } catch (e) { console.error('page onEvent', e); } }
  });
  onLangChange(() => {
    const r = app.route;
    buildShell(); app.navSig = ''; app.route = r; app.userNav = false;
    if (r) pages.load(r.page).then(mod => mountPage(mod, r));
  });
  window.addEventListener('hashchange', () => onRoute());
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && (e.key === 'k' || e.key === 'K')) { e.preventDefault(); openPalette(); }
    else if (e.key === '/' && !e.target.closest('input,textarea,select,[contenteditable]') && !document.querySelector('.scrim')) { e.preventDefault(); openPalette(); }
    else if (e.key === 'Escape' && app.el.shell && app.el.shell.classList.contains('drawer')) closeDrawer();
  });
  setInterval(() => { if (app.current && store.state.online) renderHeader(); }, 15000);
  await onRoute();
  document.documentElement.classList.add('ready');
}

boot();
