// Notifications: Discord webhooks (add / edit / test / delete, event checkboxes, per-server scope), live Discord preview,
// Windows notifications toggle. Secrets (webhook URLs) are shown masked.
import { pageRoot, pageHead, banner, fill, listOf, fmt, serversList, mapName } from './b_common.js';
import { BRAND } from '../brand.js';

export const meta = { id: 'notifications', scope: 'global', group: 'tools', icon: 'bell', titleKey: 'nav.notifications', order: 40 };

const EVENTS = [
  { id: 'crash', critical: true }, { id: 'backup_failed', critical: true }, { id: 'start' }, { id: 'stop' }, { id: 'update' }, { id: 'backup' },
  { id: 'countdown' }, { id: 'player_join' }, { id: 'player_leave' },
];
const DEFAULT_EVENTS = ['crash', 'backup_failed', 'start', 'stop', 'update'];
const URL_RE = /^https:\/\/(?:(?:canary|ptb)\.)?discord(?:app)?\.com\/api(?:\/v\d+)?\/webhooks\/\d{15,25}\/[\w-]{20,}$/;

export function mount(el, ctx) {
  const { ui, t, api } = ctx;
  pageRoot(el, 'notifications');
  let cfg = null; let err = null; let disposed = false;

  const addBtn = ui.button({ label: t('notifications.add'), icon: 'plus', variant: 'primary', onClick: () => editor(null) });
  el.appendChild(pageHead(ui, t('notifications.title'), t('notifications.lead'), [addBtn]));
  const left = ui.h('div', { class: 'stack gap16' });
  const right = ui.h('div', { class: 'stack gap16' });
  const grid = ui.h('div', { class: 'nt-grid' }, left, right);
  el.appendChild(grid);

  async function load() {
    try {
      const res = await api.get('/api/notifications');
      cfg = { discord: listOf(res && res.discord), windows_toasts: res && res.windows_toasts !== false, ...(res || {}) };
      cfg.discord = listOf(res && res.discord);
      err = null;
    } catch (e) { err = e; }
    if (!disposed) render();
  }
  async function save(next, okText) {
    const res = await api.put('/api/notifications', next);
    cfg = res && res.discord ? { ...next, ...res, discord: listOf(res.discord) } : next;
    if (!disposed) render();
    if (okText) ui.toast({ level: 'success', text: okText });
    return true;
  }
  const masked = (u) => {
    if (!u) return '';
    const m = /webhooks\/(\d+)\//.exec(u);
    return m ? `discord.com/api/webhooks/${m[1].slice(0, 4)}…/••••••••` : '••••••••••••';
  };
  const serverNames = (ids) => {
    if (!ids || !ids.length) return t('notifications.allServers');
    const all = serversList(ctx);
    return ids.map((id) => (all.find((s) => s.id === id) || {}).name || id).join(', ');
  };

  function render() {
    if (err && !cfg) { fill(left, ui.h('section', { class: 'card' }, ui.errorState(err, () => load()))); fill(right); return; }
    if (!cfg) { fill(left, ui.h('section', { class: 'card' }, ui.h('div', { class: 'card-b' }, ui.loading({ lines: 4 })))); fill(right); return; }
    // ---- discord list
    const hooks = cfg.discord || [];
    const listBody = hooks.length ? hooks.map((w, i) => hookRow(w, i)) : ui.empty({
      icon: 'webhook', title: t('notifications.empty.title'), text: t('notifications.empty.text'),
      action: { label: t('notifications.add'), icon: 'plus', onClick: () => editor(null) },
    });
    fill(left,
      ui.h('section', { class: 'card', 'aria-labelledby': 'nt-dc-h' },
        ui.h('div', { class: 'card-h' }, ui.h('h3', { id: 'nt-dc-h', text: t('notifications.discord') }),
          ui.h('div', { class: 'r' }, hooks.some((w) => w.enabled && w.url) ? ui.badge(t('notifications.connected'), 'ok', 'check') : ui.badge(t('notifications.notSet'), 'neutral'))),
        ui.h('div', { class: 'nt-hooks' }, listBody),
        ui.h('div', { class: 'card-f' }, ui.h('div', { class: 'hint' }, ui.icon('help', { size: 'xs' }), ' ', t('notifications.howto')))),
      windowsCard());
    // ---- preview
    fill(right, previewCard());
  }

  function hookRow(w, i) {
    const evs = (w.events || []).filter((e) => EVENTS.some((x) => x.id === e));
    const sw = ui.switch({ checked: !!w.enabled, label: t('notifications.enableName', { name: w.name || 'Discord' }), onChange: async (v) => {
      try { await save({ ...cfg, discord: cfg.discord.map((x, j) => (j === i ? { ...x, enabled: v } : x)) }, v ? t('notifications.toast.on') : t('notifications.toast.off')); return true; }
      catch (e) { ui.errorToast(e); return false; }
    } });
    const testBtn = ui.button({ label: t('notifications.test'), icon: 'send', size: 'sm', variant: 'secondary', disabled: !w.url, onClick: () => test(w) });
    const editBtn = ui.button({ icon: 'wrench', size: 'sm', variant: 'ghost', ariaLabel: t('notifications.editName', { name: w.name || 'Discord' }), onClick: () => editor(i) });
    return ui.h('div', { class: 'nt-hook' + (w.enabled ? '' : ' off') },
      ui.h('div', { class: 'nt-hook-ic', 'aria-hidden': 'true' }, ui.icon('webhook')),
      ui.h('div', { class: 'nt-hook-main' },
        ui.h('div', { class: 'nt-hook-t' }, ui.h('strong', { text: w.name || 'Discord' }), w.url ? null : ui.badge(t('notifications.noUrl'), 'warn')),
        ui.h('div', { class: 'mono hint nt-url', text: w.url ? masked(w.url) : t('notifications.noUrlHint') }),
        ui.h('div', { class: 'hint', text: t('notifications.summary', { count: evs.length, n: evs.length, servers: serverNames(w.servers) }) })),
      ui.h('div', { class: 'row gap8 nt-hook-act' }, testBtn, editBtn, sw));
  }

  async function test(w) {
    try {
      const res = await api.post('/api/notifications/test', { webhook_id: w.id });
      if (res && res.ok === false) throw Object.assign(new Error(res.error || 'failed'), { name: 'ApiError', key: res.key || 'notifications.testFailed', params: res.params || {}, message: res.error || '' });
      ui.toast({ level: 'success', title: t('notifications.toast.testSent'), text: t('notifications.toast.testCheck') });
    } catch (e) { ui.errorToast(e, { title: t('notifications.toast.testFailed') }); }
  }

  function windowsCard() {
    return ui.h('section', { class: 'card', 'aria-labelledby': 'nt-win-h' },
      ui.h('div', { class: 'card-h' }, ui.h('h3', { id: 'nt-win-h', text: t('notifications.windows') })),
      ui.h('div', { class: 'card-b stack gap12' },
        ui.switchRow({ label: t('notifications.winToggle'), help: t('notifications.winHelp'), checked: cfg.windows_toasts !== false, onChange: async (v) => {
          try { await save({ ...cfg, windows_toasts: v }, t('b.saved')); return true; } catch (e) { ui.errorToast(e); return false; }
        } })));
  }

  function previewCard() {
    const s = serversList(ctx)[0] || {};
    const name = s.name || 'SpawnItems Island';
    const map = s.map ? mapName(ctx, s.map) : 'The Island';
    const now = fmt.time(Date.now());
    const embed = (cls, ttl, desc, fields) => ui.h('div', { class: 'embed ' + cls },
      ui.h('div', { class: 'et', text: ttl }), ui.h('div', { class: 'ed', text: desc }),
      fields ? ui.h('div', { class: 'ef' }, fields.map(([k, v]) => ui.h('div', null, ui.h('b', { text: k }), v))) : null);
    return ui.h('section', { class: 'card', 'aria-labelledby': 'nt-pv-h' },
      ui.h('div', { class: 'card-h' }, ui.h('h3', { id: 'nt-pv-h', text: t('notifications.preview') }), ui.h('div', { class: 'r hint', text: t('notifications.previewHint') })),
      ui.h('div', { class: 'card-b stack gap12' },
        ui.h('div', { class: 'discord', 'aria-label': t('notifications.previewAria'), role: 'img' },
          ui.h('div', { class: 'hd' }, ui.h('div', { class: 'av', 'aria-hidden': 'true' }, ui.h('img', { src: 'assets/brand/spawnitems_32.png', alt: '', width: '30', height: '30' })),
            ui.h('span', { class: 'nm', text: BRAND }), ui.h('span', { class: 'bot', text: 'APP' }), ui.h('span', { class: 'tm', text: t('notifications.pv.today', { time: now }) })),
          embed('', t('notifications.pv.crashTitle', { name }), t('notifications.pv.crashText'),
            [[t('notifications.pv.map'), map], [t('notifications.pv.players'), '7 → 0'], [t('notifications.pv.uptime'), fmt.duration(3 * 3600 + 14 * 60)]]),
          embed('ok', t('notifications.pv.onlineTitle'), t('notifications.pv.onlineText', { name }))),
        ui.h('p', { class: 'hint' }, ui.icon('lock', { size: 'xs' }), ' ', t('notifications.privacy'))));
  }

  function editor(index) {
    const isNew = index == null;
    const w = isNew ? { id: 'w_' + Math.random().toString(16).slice(2, 10), name: 'Discord', url: '', enabled: true, events: DEFAULT_EVENTS.slice(), servers: [] }
      : { ...cfg.discord[index], events: [...(cfg.discord[index].events || [])], servers: [...(cfg.discord[index].servers || [])] };
    const origUrl = w.url;
    const nameIn = ui.input({ value: w.name, maxlength: 40, onInput: (v) => { w.name = v; } });
    const urlIn = ui.input({ type: 'password', value: w.url, placeholder: 'https://discord.com/api/webhooks/…', revealable: true, cls: 'mono', autocomplete: 'off',
      onInput: (v) => { w.url = v.trim(); urlF.setError(''); } });
    const urlF = ui.field({ label: t('notifications.ed.url'), input: urlIn, help: t('notifications.ed.urlHelp') });
    const evBox = ui.h('div', { class: 'nt-evs', role: 'group', 'aria-label': t('notifications.ed.events') },
      EVENTS.map((e) => ui.h('div', { class: 'nt-ev' },
        ui.checkbox({ label: t('notifications.ev.' + e.id), checked: w.events.includes(e.id), onChange: (v) => { w.events = v ? [...new Set([...w.events, e.id])] : w.events.filter((x) => x !== e.id); } }),
        e.critical ? ui.badge(t('notifications.critical'), 'danger') : null,
        ui.h('div', { class: 'hint nt-ev-h', text: t('notifications.evHelp.' + e.id) }))));
    const servers = serversList(ctx);
    let scopeAll = !w.servers.length;
    const srvBox = ui.h('div', { class: 'nt-srv', hidden: scopeAll },
      servers.map((s) => ui.checkbox({ label: s.name || s.id, checked: w.servers.includes(s.id), onChange: (v) => { w.servers = v ? [...new Set([...w.servers, s.id])] : w.servers.filter((x) => x !== s.id); } })));
    const scope = servers.length > 1 ? ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', id: 'nt-scope-l', text: t('notifications.ed.scope') }),
      ui.segmented({ labelledby: 'nt-scope-l', value: scopeAll ? 'all' : 'some', options: [{ value: 'all', label: t('notifications.allServers') }, { value: 'some', label: t('notifications.someServers') }],
        onChange: (v) => { scopeAll = v === 'all'; srvBox.hidden = scopeAll; } }), srvBox) : null;
    const body = ui.h('div', { class: 'stack gap16' },
      ui.h('div', { class: 'grid g2 nt-g' }, ui.field({ label: t('notifications.ed.name'), input: nameIn, help: t('notifications.ed.nameHelp') }), urlF),
      banner(ui, { tone: 'info', icon: 'help', title: t('notifications.ed.howTitle'), text: t('notifications.howto') }),
      ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: t('notifications.ed.events') }), evBox),
      scope);
    const actions = [];
    if (!isNew) actions.push({ label: t('notifications.ed.delete'), variant: 'danger-outline', icon: 'trash', onClick: async () => {
      const ok = await ui.confirm({ title: t('notifications.del.title', { name: w.name || 'Discord' }), body: t('notifications.del.body'), risk: 'medium', confirmLabel: t('notifications.del.confirm') });
      if (!ok) return false;
      await save({ ...cfg, discord: cfg.discord.filter((_, j) => j !== index) }, t('notifications.toast.deleted'));
      return true;
    } });
    actions.push({ label: t('b.cancel'), variant: 'ghost', onClick: () => true });
    actions.push({ label: t('notifications.ed.saveTest'), variant: 'secondary', icon: 'send', onClick: async () => { if (!(await doSave())) return false; await test(w); return true; } });
    actions.push({ label: t('b.save'), variant: 'primary', icon: 'check', onClick: () => doSave() });
    async function doSave() {
      const urlChanged = w.url !== origUrl;
      if (!w.url) { urlF.setError(t('notifications.ed.urlRequired')); return false; }
      if (urlChanged && !URL_RE.test(w.url)) { urlF.setError(t('notifications.ed.urlInvalid')); return false; }
      if (!w.events.length) { ui.toast({ level: 'warn', text: t('notifications.ed.noEvents') }); return false; }
      const item = { ...w, name: (w.name || '').trim() || 'Discord', servers: scopeAll ? [] : w.servers };
      const discord = isNew ? [...cfg.discord, item] : cfg.discord.map((x, j) => (j === index ? item : x));
      try { await save({ ...cfg, discord }, t('b.saved')); }
      catch (e) {
        if (e && (e.code === 'invalid_webhook' || (e.params && Array.isArray(e.params.errors)))) { urlF.setError(t('notifications.ed.urlInvalid')); return false; }
        throw e;
      }
      return true;
    }
    ui.modal({ title: isNew ? t('notifications.ed.newTitle') : t('notifications.ed.editTitle'), icon: 'webhook', size: 'wide', body, actions });
  }

  load();
  render();
  return { unmount() { disposed = true; }, onEvent(ev) { if (ev.type === 'config' && ev.data && (ev.data.changed || []).includes('notifications')) load(); } };
}
