// Cluster: create-cluster wizard (name → servers/maps with shared vs own install → transfer rules), cluster cards with
// members + status, start/stop/restart/update-all in order, transfer rules with plain labels, RAM hint.
import { pageRoot, pageHead, banner, fill, listOf, fmt, tx, jobOf, serversList, debounce, mapName as mapNameOf } from './b_common.js';

export const meta = { id: 'cluster', scope: 'global', group: 'advanced', icon: 'cluster', titleKey: 'nav.cluster', order: 20 };

const RULES = [
  { id: 'survivors', up: 'PreventUploadSurvivors', down: 'PreventDownloadSurvivors' },
  { id: 'dinos', up: 'PreventUploadDinos', down: 'PreventDownloadDinos' },
  { id: 'items', up: 'PreventUploadItems', down: 'PreventDownloadItems' },
];
const DEFAULT_TRANSFER = { PreventDownloadSurvivors: false, PreventDownloadItems: false, PreventDownloadDinos: false,
  PreventUploadSurvivors: false, PreventUploadItems: false, PreventUploadDinos: false, noTributeDownloads: false,
  TributeCharacterExpirationSeconds: 0, TributeDinoExpirationSeconds: 86400, TributeItemExpirationSeconds: 86400, MaxTributeDinos: 20, MaxTributeItems: 50 };
const RAM_PER_SERVER_GB = 12;

export function mount(el, ctx) {
  const { ui, t, api } = ctx;
  pageRoot(el, 'cluster');
  let clusters = null; let err = null; let sys = null; let disposed = false;

  const createBtn = ui.button({ label: t('cluster.create'), icon: 'plus', variant: 'primary', onClick: () => wizard() });
  el.appendChild(pageHead(ui, t('cluster.title'), t('cluster.lead'), [createBtn]));
  const hintHost = ui.h('div', { class: 'cl-hint' });
  const listHost = ui.h('div', { class: 'stack gap16' });
  el.append(hintHost, listHost);

  async function load() {
    try {
      const res = await api.get('/api/clusters');
      clusters = listOf(res, 'clusters');
      err = null;
    } catch (e) {
      err = e;
      if (ctx.store.state.clusters) clusters = ctx.store.state.clusters;
    }
    if (!disposed) render();
  }
  async function loadSys() { try { sys = await api.get('/api/system'); } catch { sys = null; } if (!disposed) renderHint(); }

  const servers = () => serversList(ctx);
  const rtOf = (sid) => ctx.store.runtime(sid) || {};
  const mapName = (id) => mapNameOf(ctx, id);
  const membersOf = (c) => servers().filter((s) => s.cluster_id === c.id).sort((a, b) => (a.order ?? 0) - (b.order ?? 0));

  function renderHint() {
    const total = sys && sys.ram_total_mb ? sys.ram_total_mb / 1024 : null;
    const n = total ? Math.max(1, Math.floor((total - 4) / RAM_PER_SERVER_GB)) : null;
    fill(hintHost, banner(ui, { tone: 'info', icon: 'mem', text: total ? t('cluster.ramHint', { gb: RAM_PER_SERVER_GB, total: Math.round(total), count: n, n }) : t('cluster.ramHintGeneric', { gb: RAM_PER_SERVER_GB }) }));
  }

  function render() {
    renderHint();
    if (err && !clusters) { fill(listHost, ui.h('section', { class: 'card' }, ui.errorState(err, () => load()))); return; }
    if (!clusters) { fill(listHost, ui.loading({ cards: 2, lines: 0 })); return; }
    if (!clusters.length) {
      fill(listHost, ui.h('section', { class: 'card cl-empty' },
        ui.empty({ icon: 'cluster', title: t('cluster.empty.title'), text: t('cluster.empty.text'), action: { label: t('cluster.create'), icon: 'plus', onClick: () => wizard() } }),
        ui.h('div', { class: 'cl-explain grid g3' },
          explainTile('map', t('cluster.ex.maps'), t('cluster.ex.mapsText')),
          explainTile('arrowr', t('cluster.ex.travel'), t('cluster.ex.travelText')),
          explainTile('shield', t('cluster.ex.safe'), t('cluster.ex.safeText')))));
      return;
    }
    fill(listHost, clusters.map(clusterCard));
  }
  const explainTile = (ic, ttl, txt) => ui.h('div', { class: 'cl-ex' }, ui.icon(ic), ui.h('div', null, ui.h('strong', { text: ttl }), ui.h('p', { class: 'hint', text: txt })));

  function clusterCard(c) {
    const mem = membersOf(c);
    const running = mem.filter((s) => rtOf(s.id).state === 'running').length;
    const tr = { ...DEFAULT_TRANSFER, ...(c.transfer || {}) };
    const mods = new Set(mem.map((s) => JSON.stringify((s.mods || []).filter((m) => m.enabled !== false).map((m) => String(m.id)).sort())));
    const installs = new Set(mem.map((s) => s.install_id));
    const menuBtn = ui.button({ icon: 'more', size: 'sm', variant: 'ghost', ariaLabel: t('cluster.menu', { name: c.name }) });
    menuBtn.addEventListener('click', () => ui.menu(menuBtn, [
      { label: t('cluster.rename'), icon: 'wrench', onClick: () => rename(c) },
      { sep: true },
      { label: t('cluster.delete'), icon: 'trash', danger: true, onClick: () => del(c) },
    ]));
    const act = (kind, icon, variant) => ui.button({ label: t('cluster.act.' + kind), icon, size: 'sm', variant, disabled: !mem.length, onClick: () => clusterAction(c, kind, mem) });
    const head = ui.h('div', { class: 'card-h' },
      ui.h('h3', { id: 'cl-h-' + c.id, text: c.name || t('cluster.unnamed') }),
      ui.badge(t('cluster.linked', { count: mem.length, n: mem.length }), mem.length ? 'ok' : 'neutral', 'link'),
      mem.length ? ui.badge(t('cluster.runningN', { n: running, total: mem.length }), running ? 'ok' : 'neutral') : null,
      ui.h('div', { class: 'r' }, menuBtn));
    const actions = ui.h('div', { class: 'cl-actions' },
      act('start_all', 'play', 'primary'), act('restart_all', 'restart', 'secondary'), act('stop_all', 'stop', 'danger-outline'), act('update_all', 'download', 'secondary'));
    const gap = c.start_gap_s ?? 45;
    const order = ui.h('p', { class: 'hint', text: t('cluster.orderHint', { s: gap }) });
    const ids = ui.h('div', { class: 'grid g2 cl-ids' },
      kv(t('cluster.id'), c.cluster_id, t('cluster.idHelp')),
      kv(t('cluster.dir'), c.dir || t('cluster.dirDefault'), t('cluster.dirHelp')));
    const warns = [];
    if (mods.size > 1) warns.push(banner(ui, { tone: 'warn', title: t('cluster.warn.modsTitle'), text: t('cluster.warn.mods') }));
    if (mem.length === 1) warns.push(banner(ui, { tone: 'info', text: t('cluster.warn.single') }));
    const pendingRestart = mem.some((s) => rtOf(s.id).needs_restart);
    if (pendingRestart) warns.push(banner(ui, { tone: 'info', icon: 'restart', text: t('cluster.warn.restart') }));
    return ui.h('section', { class: 'card cl-card', 'aria-labelledby': 'cl-h-' + c.id }, head,
      ui.h('div', { class: 'card-b stack gap16' },
        ids, warns, membersTable(c, mem, installs.size),
        ui.h('div', { class: 'cl-act-wrap' }, actions, order),
        transferBlock(c, tr)));
  }
  function kv(k, v, help) {
    return ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: k }),
      ui.h('div', { class: 'input-group' }, ui.h('div', { class: 'input mono cl-ro', title: v, text: v || '—' }), ui.copyButton(v || '', { variant: 'secondary', ariaLabel: t('cluster.copyX', { what: k }) })),
      help ? ui.h('div', { class: 'hint', text: help }) : null);
  }
  function membersTable(c, mem, nInstalls) {
    const rows = mem.map((s) => {
      const r = rtOf(s.id);
      const st = r.state || 'stopped';
      return ui.h('div', { class: 'cl-mem' },
        ui.mapImage(s.map, { cls: 'cl-thumb', small: true }),
        ui.h('div', { class: 'cl-mem-t' },
          ui.h('a', { href: `#/s/${encodeURIComponent(s.id)}/dashboard`, class: 'cl-mem-n', text: s.name || s.id }),
          ui.h('div', { class: 'hint' }, mapName(s.map), ' · ', ui.h('span', { class: 'mono', text: `${(s.ports || {}).game || '?'} · RCON ${(s.ports || {}).rcon || '?'}` }))),
        ui.h('div', { class: 'cl-mem-s' }, ui.statusPill(r)),
        ui.button({ icon: 'x', size: 'sm', variant: 'ghost', ariaLabel: t('cluster.removeMember', { name: s.name }), onClick: () => removeMember(c, s) }));
    });
    const free = servers().filter((s) => !s.cluster_id);
    const addSel = free.length ? ui.select({ ariaLabel: t('cluster.addExisting'), options: [{ value: '', label: t('cluster.addExistingPh') }, ...free.map((s) => ({ value: s.id, label: `${s.name} (${mapName(s.map)})` }))] }) : null;
    const addBtn = addSel ? ui.button({ label: t('cluster.add'), icon: 'plus', size: 'sm', variant: 'secondary', onClick: async () => {
      if (!addSel.value) { addSel.focus(); return; }
      await api.post(`/api/clusters/${encodeURIComponent(c.id)}/members`, { server_id: addSel.value });
      ui.toast({ level: 'success', text: t('cluster.toast.added'), action: { label: t('cluster.toast.restartHint'), onClick: () => {} } });
      await ctx.store.refresh(); load();
    } }) : null;
    const newMap = ui.button({ label: t('cluster.addMap'), icon: 'map', size: 'sm', variant: 'ghost', onClick: () => addMapModal(c, mem) });
    return ui.h('div', { class: 'cl-members' },
      ui.h('div', { class: 'cl-mem-h' }, ui.h('h4', { text: t('cluster.members') }),
        nInstalls > 0 ? ui.h('span', { class: 'hint', text: nInstalls === 1 && mem.length > 1 ? t('cluster.sharedInstall') : t('cluster.ownInstalls', { count: nInstalls, n: nInstalls }) }) : null),
      rows.length ? ui.h('div', { class: 'cl-mem-list' }, rows) : ui.h('p', { class: 'muted', text: t('cluster.noMembers') }),
      ui.h('div', { class: 'cl-add' }, addSel, addBtn, newMap));
  }
  function transferBlock(c, tr) {
    const save = debounce(async (next) => {
      try {
        await api.patch(`/api/clusters/${encodeURIComponent(c.id)}`, { transfer: next });
        c.transfer = next;
        ui.toast({ level: 'success', text: t('cluster.toast.rulesSaved'), timeout: 4000 });
      } catch (e) { ui.errorToast(e); load(); }
    }, 350);
    const cur = { ...tr };
    const rows = RULES.map((r) => ui.switchRow({ label: t('cluster.rule.' + r.id), help: t('cluster.ruleHelp.' + r.id),
      checked: !cur[r.up] && !cur[r.down], onChange: (v) => { cur[r.up] = !v; cur[r.down] = !v; save({ ...cur }); } }));
    const advId = 'cl-adv-' + c.id;
    const advBtn = ui.h('button', { class: 'btn btn-ghost btn-sm sc-adv-t', type: 'button', 'aria-expanded': 'false', 'aria-controls': advId }, ui.icon('chevr', { size: 'sm' }), t('cluster.advanced'));
    const num = (key, label, unitSec) => {
      const v = unitSec ? Math.round((cur[key] || 0) / 3600) : cur[key];
      const inp = ui.input({ type: 'number', value: v, min: 0, max: unitSec ? 8760 : 1000, step: 1, cls: 'num', onChange: (val) => {
        const n = Number(val); if (!Number.isFinite(n) || n < 0) return;
        cur[key] = unitSec ? Math.round(n * 3600) : Math.round(n); save({ ...cur });
      } });
      return ui.field({ label, input: inp, help: unitSec ? t('cluster.hoursHelp') : null });
    };
    const sep = RULES.flatMap((r) => [
      ui.checkbox({ label: t('cluster.sep.up.' + r.id), checked: !cur[r.up], onChange: (v) => { cur[r.up] = !v; save({ ...cur }); } }),
      ui.checkbox({ label: t('cluster.sep.down.' + r.id), checked: !cur[r.down], onChange: (v) => { cur[r.down] = !v; save({ ...cur }); } }),
    ]);
    const adv = ui.h('div', { class: 'cl-adv stack gap12', id: advId, hidden: true },
      ui.h('p', { class: 'hint', text: t('cluster.advHelp') }),
      ui.h('div', { class: 'grid g2 cl-sep' }, sep),
      ui.h('div', { class: 'grid g3' },
        num('TributeDinoExpirationSeconds', t('cluster.exp.dinos'), true),
        num('TributeItemExpirationSeconds', t('cluster.exp.items'), true),
        num('TributeCharacterExpirationSeconds', t('cluster.exp.chars'), true),
        num('MaxTributeDinos', t('cluster.max.dinos')),
        num('MaxTributeItems', t('cluster.max.items'))),
      ui.h('p', { class: 'hint mono', text: 'PreventDownload*/PreventUpload* · TributeExpiration* · MaxTribute* · -ClusterDirOverride · -clusterid' }));
    advBtn.addEventListener('click', () => { const open = adv.hidden; adv.hidden = !open; advBtn.setAttribute('aria-expanded', String(open)); advBtn.classList.toggle('open', open); });
    return ui.h('div', { class: 'cl-rules' }, ui.h('h4', { text: t('cluster.rules') }), ui.h('p', { class: 'hint', text: t('cluster.rulesHint') }), rows, advBtn, adv);
  }

  // ---------- actions
  async function clusterAction(c, kind, mem) {
    const players = mem.reduce((a, s) => a + (rtOf(s.id).players || 0), 0);
    if (kind !== 'start_all') {
      let cd = players ? 5 : 0;
      const body = ui.h('div', { class: 'stack gap12' },
        ui.h('p', { text: t('cluster.confirm.' + kind, { count: mem.length, n: mem.length, players }) }),
        players ? ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', id: 'cl-cd-l', text: t('cluster.confirm.warn') }),
          ui.segmented({ labelledby: 'cl-cd-l', size: 'sm', value: cd, options: [0, 1, 5, 15].map((m) => ({ value: m, label: m ? t('backups.rs.min', { n: m }) : t('backups.rs.noWarn') })), onChange: (v) => { cd = v; } })) : null,
        ui.h('p', { class: 'hint', text: t('cluster.confirm.order', { order: mem.map((s) => s.name).join(' → ') }) }));
      const ok = await ui.confirm({ title: t('cluster.confirm.' + kind + 'Title', { name: c.name }), body, risk: kind === 'stop_all' ? 'medium' : 'medium', confirmLabel: t('cluster.act.' + kind) });
      if (!ok) return;
      await run(c, kind, { countdown_min: cd });
    } else await run(c, kind, {});
  }
  async function run(c, kind, bodyObj) {
    try {
      const res = await api.post(`/api/clusters/${encodeURIComponent(c.id)}/actions/${kind}`, bodyObj);
      const j = jobOf(res);
      ui.toast({ level: 'info', text: t('cluster.toast.' + kind) });
      if (j) ui.watchJob(j.id).then((d) => ui.toast({ level: d.state === 'done' ? 'success' : 'error', text: d.state === 'done' ? t('cluster.toast.done') : tx(t, d.error_key, d.params, d.error || t('cluster.toast.failed')) }));
    } catch (e) { ui.errorToast(e); }
  }
  async function removeMember(c, s) {
    const ok = await ui.confirm({ title: t('cluster.rm.title', { name: s.name }), body: t('cluster.rm.body'), risk: 'medium', confirmLabel: t('cluster.rm.confirm') });
    if (!ok) return;
    try {
      await api.patch(`/api/servers/${encodeURIComponent(s.id)}`, { cluster_id: null });
      ui.toast({ level: 'success', text: t('cluster.toast.removed') });
      await ctx.store.refresh(); load();
    } catch (e) { ui.errorToast(e); }
  }
  function rename(c) {
    const inp = ui.input({ value: c.name || '', maxlength: 40 });
    ui.modal({ title: t('cluster.rename'), icon: 'wrench', body: ui.field({ label: t('cluster.wz.name'), input: inp }), actions: [
      { label: t('b.cancel'), variant: 'ghost', onClick: () => true },
      { label: t('b.save'), variant: 'primary', onClick: async () => { const v = inp.value.trim(); if (!v) return false; await api.patch(`/api/clusters/${encodeURIComponent(c.id)}`, { name: v }); load(); return true; } }] });
  }
  async function del(c) {
    const mem = membersOf(c);
    const ok = await ui.confirm({ title: t('cluster.del.title', { name: c.name }), body: t('cluster.del.body', { count: mem.length, n: mem.length }), risk: 'high',
      checkbox: t('cluster.del.check'), confirmLabel: t('cluster.del.confirm'), icon: 'trash' });
    if (!ok) return;
    try { await api.del(`/api/clusters/${encodeURIComponent(c.id)}`, {}); ui.toast({ level: 'success', text: t('cluster.toast.deleted') }); await ctx.store.refresh(); load(); }
    catch (e) { ui.errorToast(e); }
  }

  function installChoice(state, mem) {
    const installs = ctx.store.state.installs || [];
    const base = mem[0] ? installs.find((i) => i.id === mem[0].install_id) : installs[0];
    const opts = [];
    if (base) opts.push({ value: base.id, title: t('cluster.inst.shared'), desc: t('cluster.inst.sharedDesc', { name: base.name || base.path || '' }), badge: t('cluster.inst.recommended') });
    opts.push({ value: 'new', title: t('cluster.inst.own'), desc: t('cluster.inst.ownDesc') });
    if (!state.install) state.install = opts[0].value;
    return ui.choices({ ariaLabel: t('cluster.inst.label'), value: state.install, options: opts, onChange: (v) => { state.install = v; } });
  }
  function mapOptions(exclude) {
    const maps = (ctx.store.state.maps || []).filter((m) => m && m.available !== false && m.status !== 'unreleased' && !exclude.includes(m.id));
    return maps.map((m) => ({ value: m.id, label: mapName(m.id) + (m.type && m.type !== 'free' ? ' · ' + t('cluster.paid') : '') }));
  }
  function addMapModal(c, mem) {
    const st = { map: '', name: '', install: null };
    const mapSel = ui.select({ options: [{ value: '', label: t('cluster.wz.pickMap') }, ...mapOptions(mem.map((s) => s.map))], onChange: (v) => { st.map = v; if (!nameTouched) { nameIn.value = (mem[0] ? (mem[0].name || '').split(/\s+/)[0] + ' ' : '') + mapName(v); st.name = nameIn.value; } } });
    let nameTouched = false;
    const nameIn = ui.input({ maxlength: 60, onInput: (v) => { st.name = v; nameTouched = true; } });
    ui.modal({ title: t('cluster.addMapTitle', { name: c.name }), icon: 'map', size: 'wide',
      body: ui.h('div', { class: 'stack gap16' },
        ui.h('div', { class: 'grid g2' }, ui.field({ label: t('cluster.wz.map'), input: mapSel }), ui.field({ label: t('cluster.wz.serverName'), input: nameIn })),
        ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: t('cluster.inst.label') }), installChoice(st, mem), ui.h('p', { class: 'hint', text: t('cluster.inst.explain') }))),
      actions: [{ label: t('b.cancel'), variant: 'ghost', onClick: () => true },
        { label: t('cluster.addMapBtn'), variant: 'primary', icon: 'plus', onClick: async () => {
          if (!st.map) { mapSel.focus(); return false; }
          await api.post('/api/servers', { name: (st.name || mapName(st.map)).trim(), map: st.map, install: st.install, cluster_id: c.id });
          ui.toast({ level: 'success', text: t('cluster.toast.mapAdded') });
          await ctx.store.refresh(); load();
          return true;
        } }] });
  }

  // ---------- wizard
  function wizard() {
    const free = servers().filter((s) => !s.cluster_id);
    const st = { step: 1, name: t('cluster.wz.defaultName'), members: free.slice(0, 1).map((s) => s.id), maps: [], install: null, allow: { survivors: true, dinos: true, items: true } };
    const steps = [t('cluster.wz.s1'), t('cluster.wz.s2'), t('cluster.wz.s3')];
    let m;
    const stepper = () => ui.h('ol', { class: 'cl-steps', 'aria-label': t('cluster.wz.progress') }, steps.map((s, i) =>
      ui.h('li', { class: i + 1 < st.step ? 'done' : i + 1 === st.step ? 'cur' : '', 'aria-current': i + 1 === st.step ? 'step' : null },
        ui.h('span', { class: 'n', text: String(i + 1) }), ui.h('span', { text: s }))));
    const errBox = ui.h('div', { class: 'field-err', role: 'alert' });
    const view = () => {
      errBox.textContent = '';
      let content;
      if (st.step === 1) {
        const inp = ui.input({ value: st.name, maxlength: 40, onInput: (v) => { st.name = v; } });
        content = ui.h('div', { class: 'stack gap16' },
          ui.h('p', { class: 'muted', text: t('cluster.wz.intro') }),
          ui.field({ label: t('cluster.wz.name'), input: inp, help: t('cluster.wz.nameHelp') }));
      } else if (st.step === 2) {
        const existing = free.length ? ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: t('cluster.wz.existing') }),
          ui.h('div', { class: 'stack gap8' }, free.map((s) => ui.checkbox({ label: `${s.name} · ${mapName(s.map)}`, checked: st.members.includes(s.id),
            onChange: (v) => { st.members = v ? [...st.members, s.id] : st.members.filter((x) => x !== s.id); } })))) : ui.h('p', { class: 'hint', text: t('cluster.wz.noFree') });
        const usedMaps = servers().filter((s) => st.members.includes(s.id)).map((s) => s.map);
        const mapBox = ui.h('div', { class: 'cl-mapgrid' }, mapOptions(usedMaps).map((o) => ui.checkbox({ label: o.label, checked: st.maps.includes(o.value),
          onChange: (v) => { st.maps = v ? [...st.maps, o.value] : st.maps.filter((x) => x !== o.value); } })));
        content = ui.h('div', { class: 'stack gap16' }, existing,
          ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: t('cluster.wz.newMaps') }), ui.h('p', { class: 'hint', text: t('cluster.wz.newMapsHelp') }), mapBox),
          ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: t('cluster.inst.label') }), installChoice(st, servers().filter((s) => st.members.includes(s.id))),
            ui.h('p', { class: 'hint', text: t('cluster.inst.explain') })));
      } else {
        content = ui.h('div', { class: 'stack gap12' },
          ui.h('p', { class: 'muted', text: t('cluster.wz.rulesIntro') }),
          RULES.map((r) => ui.switchRow({ label: t('cluster.rule.' + r.id), help: t('cluster.ruleHelp.' + r.id), checked: st.allow[r.id], onChange: (v) => { st.allow[r.id] = v; } })),
          banner(ui, { tone: 'info', text: t('cluster.wz.summary', { name: st.name, count: st.members.length + st.maps.length, n: st.members.length + st.maps.length }) }));
      }
      m.setBody(stepper(), content, errBox);
      m.buttons[1].setLabel(st.step === 1 ? t('b.cancel') : t('b.back'));
      m.buttons[2].setLabel(st.step === 3 ? t('cluster.wz.finish') : t('b.next'));
    };
    m = ui.modal({ title: t('cluster.wz.title'), icon: 'cluster', size: 'wide', body: ui.h('div'), actions: [
      { label: '', variant: 'ghost', onClick: () => false, closes: false },
      { label: t('b.cancel'), variant: 'ghost', onClick: () => { if (st.step === 1) return true; st.step--; view(); return false; } },
      { label: t('b.next'), variant: 'primary', onClick: async () => {
        if (st.step === 1) { if (!st.name.trim()) { errBox.textContent = t('cluster.wz.nameRequired'); return false; } st.step = 2; view(); return false; }
        if (st.step === 2) { if (st.members.length + st.maps.length < 1) { errBox.textContent = t('cluster.wz.pickOne'); return false; } st.step = 3; view(); return false; }
        const transfer = { ...DEFAULT_TRANSFER };
        for (const r of RULES) { transfer[r.up] = !st.allow[r.id]; transfer[r.down] = !st.allow[r.id]; }
        const res = await api.post('/api/clusters', { name: st.name.trim(), transfer });
        const c = (res && (res.cluster || res)) || {};
        if (!c.id) throw Object.assign(new Error('no id'), { name: 'ApiError', key: 'cluster.createFailed', params: {} });
        for (const sid of st.members) await api.post(`/api/clusters/${encodeURIComponent(c.id)}/members`, { server_id: sid });
        for (const mp of st.maps) await api.post('/api/servers', { name: mapName(mp), map: mp, install: st.install || 'new', cluster_id: c.id });
        ui.toast({ level: 'success', title: t('cluster.toast.created', { name: c.name || st.name }), text: t('cluster.toast.createdText') });
        await ctx.store.refresh(); load();
        return true;
      } }] });
    m.buttons[0].hidden = true;
    view();
  }

  const reload = debounce(load, 400);
  let sig = JSON.stringify(serversList(ctx).map((s) => [s.id, s.cluster_id]));
  const unsub = ctx.store.subscribe(() => {
    const now = JSON.stringify(serversList(ctx).map((s) => [s.id, s.cluster_id]));
    if (now !== sig) { sig = now; reload(); return; }
    const rs = JSON.stringify(serversList(ctx).filter((x) => x.cluster_id).map((x) => { const r = rtOf(x.id); return [r.state, r.players, r.needs_restart]; }));
    if (rs !== rsig) { rsig = rs; if (clusters && clusters.length && !listHost.querySelector('.cl-adv:not([hidden])') && !listHost.contains(document.activeElement)) render(); }
  });
  let rsig = '';
  const statusTick = 0;
  load(); loadSys();
  render();
  return {
    unmount() { disposed = true; unsub && unsub(); reload.cancel(); clearInterval(statusTick); },
    onEvent(ev) { if (ev.type === 'config' && ev.data && (ev.data.changed || []).some((x) => x === 'clusters' || x === 'servers')) reload(); },
  };
}
