// First-run wizard: 3 decisions (folder → map → name/password/slots), then Install & Start with live progress.
// The user may browse elsewhere while downloading; the auto-start watcher lives at module level.
import {guidePanel} from '../join.js';
import {LOGO, APP_NAME, BRAND} from '../brand.js';

export const meta = {id: 'setup', scope: 'global', group: 'manager', icon: 'wand', titleKey: 'nav.setup', order: 10};

const KEY = 'asm.setup';
const load = () => { try { return JSON.parse(sessionStorage.getItem(KEY) || 'null'); } catch (e) { return null; } };
const save = ({password, ...s}) => { try { sessionStorage.setItem(KEY, JSON.stringify(s)); } catch (e) { /* ignore */ } };
const watchers = new Set();   // install job ids with auto-start pending (survive page changes)

const BAD = /[?"\n\r]/;

export function mount(el, ctx) {
  const {ui, t, store, api, fmt, navigate, actions} = ctx;
  const {h} = ui;
  const enc = encodeURIComponent;
  let st = load() || {step: 1, path: '', map: 'TheIsland_WP', name: '', password: '', slots: 20, mode: 'pve', autostart: true, showMods: false};
  st.password = '';
  if (st.sid && !store.server(st.sid)) {
    st.sid = st.job = null;
    st.step = 1;
  }
  save(st);
  let sys = null, disposed = false;
  const root = h('div', {class: 'setup-wrap'});
  el.appendChild(root);

  const servers = () => store.serverList();
  const createdSid = () => st.sid && store.server(st.sid) ? st.sid : null;

  function header() {
    return h('div', {class: 'setup-hero'}, h('img', {src: LOGO.s256, alt: '', width: '56', height: '56'}),
      h('div', null, h('h2', null, t('setup.welcome', {app: `${BRAND} ${APP_NAME}`})), h('p', null, t('setup.welcome_sub'))));
  }
  function stepper(cur) {
    const steps = [t('setup.step.folder'), t('setup.step.map'), t('setup.step.server'), t('setup.step.install')];
    return h('ol', {class: 'setup-steps', 'aria-label': t('setup.steps_label')}, steps.map((s, i) => h('li', {class: i + 1 < cur ? 'done' : null, 'aria-current': i + 1 === cur ? 'step' : null},
      h('span', {class: 'n'}, i + 1 < cur ? ui.icon('check', {size: 'xs'}) : String(i + 1)), h('span', {class: 'st'}, s))));
  }
  function nav(back, nextLabel, onNext, {nextIcon = 'arrowr', disabled = false, extra} = {}) {
    const nb = ui.button({label: nextLabel, iconRight: nextIcon, variant: 'primary', size: 'lg', onClick: onNext, disabled});
    return h('div', {class: 'setup-nav'}, back ? ui.button({label: t('common.back'), icon: 'chevl', variant: 'ghost', onClick: back}) : null, h('div', {class: 'grow'}), extra || null, nb);
  }
  const go = (n) => { st.step = n; save(st); render(); root.querySelector('h3')?.focus(); };

  /* ---------- landing when servers already exist ---------- */
  function renderExisting() {
    ui.replace(root, header(), ui.card({cls: 'setup-card', body: [
      h('h3', {tabindex: '-1'}, t('setup.existing.title')),
      h('p', {class: 'hint'}, t('setup.existing.text', {count: servers().length})),
      h('div', {class: 'row gap8 wrap mt16'},
        ui.button({label: t('setup.existing.dashboard'), icon: 'dashboard', variant: 'primary', onClick: () => navigate('#/')}),
        ui.button({label: t('shell.add_server'), icon: 'plus', onClick: () => navigate('#/servers?add=1')}),
        ui.button({label: t('setup.new_install'), icon: 'wand', variant: 'ghost', onClick: () => { st = {...st, step: 1, sid: null, forceNew: true}; save(st); render(); }})),
      h('div', {class: 'divider'}), importBlock()]}));
  }

  function importBlock() {
    const file = h('input', {type: 'file', accept: '.json,application/json', class: 'sr-only', id: 'imp-file'});
    file.addEventListener('change', async () => {
      const f = file.files && file.files[0]; if (!f) return;
      try {
        const txt = await f.text();
        const cfg = JSON.parse(txt);
        const r = await api.post('/api/import', {config: cfg, source: 'file'});
        await store.reloadBootstrap();
        ui.toast({level: 'success', title: t('setup.import.done'), text: t('setup.import.done_text', {count: (r && (r.servers_imported || r.servers)) || servers().length})});
        navigate('#/');
      } catch (e) { if (e.name === 'ApiError') ui.errorToast(e); else ui.toast({level: 'error', text: t('setup.import.bad_file')}); }
    });
    return h('div', {class: 'import-block'}, h('div', {class: 'lbl'}, ui.icon('upload', {size: 'sm'}), ' ', t('setup.import.title')), h('p', {class: 'hint'}, t('setup.import.text')),
      h('div', {class: 'row gap8 wrap mt8'},
        (() => {
          const pin = ui.input({placeholder: 'C:\\ArkManager\\data\\config.json', ariaLabel: t('setup.import.path'), icon: 'folder'});
          const go = ui.button({label: t('setup.import.from_path'), icon: 'upload', size: 'sm', onClick: async () => {
            const path = pin.value.trim(); if (!path) { pin.input.focus(); return; }
            try { const r = await api.post('/api/import', {path}); await store.reloadBootstrap(); ui.toast({level: 'success', title: t('setup.import.done'), text: t('setup.import.done_text', {count: (r && (r.servers_imported || r.servers)) || servers().length})}); navigate('#/'); }
            catch (e) { ui.errorToast(e); }
          }});
          return h('div', {class: 'row gap8 wrap w100'}, h('div', {class: 'grow'}, pin), go);
        })(),
        h('label', {for: 'imp-file', class: 'btn btn-ghost btn-sm', tabindex: '0', role: 'button', on: {keydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); file.click(); } }}}, ui.icon('file', {size: 'sm'}), t('setup.import.file')),
        file));
  }

  /* ---------- step 1: folder ---------- */
  function suggestPath() {
    if (st.path) return st.path;
    const dataDir = store.state.bootstrap?.data_dir;
    if (store.state.sim && dataDir) {
      const sep = dataDir.includes('\\') ? '\\' : '/';
      return [dataDir, 'sim_servers', 'ArkServer'].join(sep);
    }
    const def = store.state.app && store.state.app.default_install_root;
    if (def) return def;
    const disks = (sys && sys.disks || []).slice().sort((a, b) => b.free_gb - a.free_gb);
    const best = disks.find(d => !/^C/i.test(d.path) && d.free_gb >= 30) || disks[0];
    return best ? best.path.replace(/[\\/]+$/, '') + '\\ArkServer' : 'C:\\ArkServer';
  }
  function diskFor(path) {
    const disks = sys && sys.disks || [];
    const p = String(path || '').toLowerCase();
    return disks.filter(d => p.startsWith(String(d.path).toLowerCase().replace(/[\\/]+$/, ''))).sort((a, b) => b.path.length - a.path.length)[0] || null;
  }
  function pathError(p) {
    if (!p.trim()) return t('validation.required');
    if (/"/.test(p) || /[\\/]$/.test(p)) return t('setup.folder.bad_path');
    if (/[^\x20-\x7E]/.test(p)) return t('setup.folder.non_ascii');
    return null;
  }
  function renderFolder() {
    if (!st.path) st.path = suggestPath();
    const status = h('div', {class: 'hint mt8', 'aria-live': 'polite'});
    const inp = ui.input({value: st.path, icon: 'folder', ariaLabel: t('setup.folder.label'), spellcheck: false,
      onInput: (v) => { st.path = v; save(st); check(); }});
    const fld = ui.field({label: t('setup.folder.label'), help: t('setup.folder.help'), input: inp});
    const nextBtnHolder = h('div');
    const check = () => {
      const err = pathError(st.path);
      fld.setError(err);
      const d = diskFor(st.path);
      ui.clear(status);
      if (!err && d) {
        const ok = d.free_gb >= 18;
        status.append(h('span', {class: ok ? 'disk-ok' : 'disk-bad'}, ui.icon(ok ? 'check' : 'alert', {size: 'xs'}), ' ',
          t(ok ? 'setup.folder.disk_ok' : 'setup.folder.disk_low', {free: fmt.number(d.free_gb, 0), drive: d.path})));
      } else if (!err && sys) status.append(t('setup.folder.disk_unknown'));
      if (/\s/.test(st.path) && !err) status.append(h('div', null, t('setup.folder.spaces')));
      return !err;
    };
    const ram = sys && sys.ram_total_mb ? Math.round(sys.ram_total_mb / 1024) : null;
    const remote = !servers().length && ui.button({label: t('fleet.firstRun'), icon: 'monitor',
      variant: 'secondary', size: 'sm', onClick: () => navigate('#/fleet')});
    ui.replace(root, header(), remote ? h('div', {class: 'mb16'}, remote) : null, stepper(1), ui.card({cls: 'setup-card', body: [
      h('h3', {tabindex: '-1'}, t('setup.folder.title')),
      h('p', {class: 'hint'}, t('setup.folder.text')),
      fld, status,
      sys && sys.disks && sys.disks.length ? h('div', {class: 'disk-list'}, sys.disks.map(d => ui.button({label: `${d.path} · ${t('setup.folder.free', {gb: fmt.number(d.free_gb, 0)})}`, size: 'sm', variant: 'secondary', icon: 'disk',
        onClick: () => { st.path = d.path.replace(/[\\/]+$/, '') + '\\ArkServer'; inp.value = st.path; save(st); check(); }}))) : null,
      ram ? ui.banner({tone: ram >= 16 ? 'ok' : 'warn', icon: 'mem', cls: 'mt16', title: t('setup.hw.title', {ram, cpu: sys.cpu_name || ''}),
        text: ram >= 32 ? t('setup.hw.great', {n: 40}) : ram >= 16 ? t('setup.hw.ok', {n: 20}) : t('setup.hw.low')}) : null,
      h('details', {class: 'mt16'}, h('summary', {class: 'hint'}, t('setup.import.summary')), h('div', {class: 'mt8'}, importBlock())),
      nav(null, t('common.next'), () => { if (check()) go(2); else inp.querySelector?.('input')?.focus(); }),
    ]}), nextBtnHolder);
    check();
  }

  /* ---------- step 2: map ---------- */
  const DESC = {TheIsland_WP: 'island', ScorchedEarth_WP: 'scorched', TheCenter_WP: 'center', Aberration_WP: 'aberration', Extinction_WP: 'extinction',
    Ragnarok_WP: 'ragnarok', Valguero_WP: 'valguero', Genesis_WP: 'genesis', LostColony_WP: 'lost', Dragontopia_WP: 'dragontopia', Astraeos_WP: 'astraeos'};
  function mapTile(m) {
    const desc = (ctx.lang === 'de' ? m.description_de : m.description_en) || t(`setup.map.desc.${DESC[m.id] || 'mod'}`, null, '');
    const tags = [];
    if (m.type === 'dlc') tags.push(ui.badge(t('setup.map.dlc'), 'warn'));
    if (m.type === 'mod') tags.push(ui.badge(t('setup.map.mod'), 'info'));
    if (m.ram_gb_hint && m.ram_gb_hint >= 14) tags.push(ui.badge(t('setup.map.ram', {gb: m.ram_gb_hint}), 'neutral'));
    const b = h('button', {type: 'button', class: 'map', role: 'radio', 'aria-checked': String(st.map === m.id), tabindex: st.map === m.id ? '0' : '-1', 'data-id': m.id},
      ui.mapImage(m.id, {alt: ''}), tags.length ? h('span', {class: 'mtag'}, tags) : null,
      h('span', {class: 'sel', 'aria-hidden': 'true'}, ui.icon('check')),
      h('span', {class: 'mi'}, h('span', {class: 'mn'}, ui.mapName(m)), h('span', {class: 'md'}, desc)));
    b.addEventListener('click', () => { st.map = m.id; save(st); grid.querySelectorAll('.map').forEach(x => { const on = x.dataset.id === m.id; x.setAttribute('aria-checked', String(on)); x.setAttribute('tabindex', on ? '0' : '-1'); }); });
    return b;
  }
  let grid;
  function renderMap() {
    const maps = store.state.maps.filter(m => m.status === 'released' && m.available !== false);
    const main = maps.filter(m => m.type !== 'mod');
    const mods = maps.filter(m => m.type === 'mod');
    const list = st.showMods ? [...main, ...mods] : main;
    if (!list.some(m => m.id === st.map)) {
      st.map = list[0]?.id || '';
      save(st);
    }
    grid = h('div', {class: 'maps', role: 'radiogroup', 'aria-label': t('setup.map.title')}, list.map(mapTile));
    grid.addEventListener('keydown', (e) => {
      const items = [...grid.querySelectorAll('.map')]; const i = items.indexOf(document.activeElement); if (i < 0) return;
      const cols = Math.max(1, Math.round(grid.clientWidth / items[0].offsetWidth));
      const d = {ArrowRight: 1, ArrowLeft: -1, ArrowDown: cols, ArrowUp: -cols}[e.key];
      if (d) { e.preventDefault(); const n = items[Math.max(0, Math.min(items.length - 1, i + d))]; n.focus(); n.click(); }
    });
    ui.replace(root, header(), stepper(2), ui.card({cls: 'setup-card', body: [
      h('h3', {tabindex: '-1'}, t('setup.map.title')), h('p', {class: 'hint'}, t('setup.map.text')),
      grid,
      !list.length ? ui.banner({tone: 'warn', text: t('setup.map.empty')}) : null,
      mods.length ? h('div', {class: 'map-more'}, ui.switchRow({label: t('setup.map.show_mods', {count: mods.length}), help: t('setup.map.show_mods_help'), checked: !!st.showMods,
        onChange: (v) => { st.showMods = v; save(st); renderMap(); }})) : null,
      nav(() => go(1), t('common.next'), () => go(3), {disabled: !list.length}),
    ]}));
  }

  /* ---------- step 3: server basics ---------- */
  function renderServer() {
    if (!st.name) st.name = t('setup.server.default_name');
    const nameIn = ui.input({value: st.name, maxlength: 64, ariaLabel: t('setup.server.name'), onInput: (v) => { st.name = v; save(st); validate(); }});
    const nameF = ui.field({label: t('setup.server.name'), help: t('setup.server.name_help'), input: nameIn});
    const pwIn = ui.input({type: 'password', value: st.password, revealable: true, autocomplete: 'new-password', ariaLabel: t('setup.server.password'), onInput: (v) => { st.password = v; save(st); validate(); }});
    const pwF = ui.field({label: t('setup.server.password'), help: t('setup.server.password_help'), input: pwIn});
    const slotLbl = ui.uid('slots');
    const slots = ui.slider({value: st.slots, integer: true, min: 1, max: 70, step: 1, hardMin: 1, hardMax: 200, labelledby: slotLbl,
      onInput: (v, {valid}) => { if (valid && v != null) { st.slots = Math.round(v); save(st); } validate(); }});
    const mode = ui.choices({cls: 'row-2', ariaLabel: t('setup.server.mode'), value: st.mode, onChange: v => { st.mode = v; save(st); }, options: [
      {value: 'pve', icon: 'leaf', title: t('setup.server.pve'), desc: t('setup.server.pve_desc')},
      {value: 'pvp', icon: 'swords', title: t('setup.server.pvp'), desc: t('setup.server.pvp_desc')}]});
    const installLabel = () => t(st.autostart === false ? 'action.install' : 'setup.install_start');
    const start = ui.checkbox({label: t('setup.server.autostart'), checked: st.autostart !== false, onChange: v => { st.autostart = v; save(st); nextBtn.setLabel(installLabel()); }});
    let nextBtn;
    function validate() {
      const e1 = !st.name.trim() ? t('validation.required') : BAD.test(st.name) ? t('validation.bad_chars') : null;
      const e2 = BAD.test(st.password) || /\s/.test(st.password) ? t('setup.server.password_bad') : null;
      nameF.setError(e1); pwF.setError(e2);
      const ok = !e1 && !e2 && Number.isInteger(slots.value) && slots.value >= 1 && slots.value <= 200;
      if (nextBtn) nextBtn.setDisabled(!ok);
      return ok;
    }
    const navEl = nav(() => go(2), installLabel(), async () => { if (validate()) await createAndInstall(); }, {nextIcon: 'download'});
    nextBtn = navEl.querySelector('.btn-primary');
    const map = store.map(st.map);
    ui.replace(root, header(), stepper(3), ui.card({cls: 'setup-card', body: [
      h('h3', {tabindex: '-1'}, t('setup.server.title')), h('p', {class: 'hint'}, t('setup.server.text')),
      h('div', {class: 'setup-split'},
        h('div', {class: 'stack gap16'}, nameF, pwF,
          h('div', {class: 'field'}, h('div', {class: 'lbl', id: slotLbl}, t('setup.server.slots')), slots, h('div', {class: 'hint'}, t('setup.server.slots_help')))),
        h('div', {class: 'stack gap16'}, h('div', {class: 'field'}, h('div', {class: 'lbl'}, t('setup.server.mode')), mode),
          ui.card({cls: 'sum-card', body: [h('div', {class: 'lbl mb8'}, t('setup.summary')), h('div', {class: 'sum-list'},
            h('div', null, ui.icon('folder', {size: 'sm'}), h('span', {class: 'mono-s'}, st.path)),
            h('div', null, ui.icon('map', {size: 'sm'}), ui.mapName(map || st.map)),
            h('div', null, ui.icon('shield', {size: 'sm'}), t('setup.sum.safe')),
            h('div', null, ui.icon('key', {size: 'sm'}), t('setup.sum.admin_pw')))]}),
          start)),
      navEl,
    ]}));
    validate();
  }

  async function createAndInstall() {
    let sid = createdSid();
    try {
      if (!sid) {
        const r = await api.post('/api/servers', {name: st.name.trim(), map: st.map, install: 'new', install_path: st.path.trim(), session_name: st.name.trim(),
          player_slots: st.slots, server_password: st.password || undefined, start_install: true});
        st.password = '';
        if (r && r.job) { store.upsertJob(r.job); st.job = r.job.id; save(st); if (st.autostart !== false) armAutostart(r.job.id, (r.server || {}).id); }
        const srv = r && (r.server || r);
        sid = srv.id;
        st.sid = sid; save(st);
        await store.refresh().catch(() => {});
        // make sure the details the create endpoint may not know about are stored
        try {
          const cat = await api.get(`/api/servers/${enc(sid)}/settings`);
          const pveKey = Object.keys(cat.values || {}).find(k => /\|serverpve$/i.test(k));
          if (pveKey) await api.put(`/api/servers/${enc(sid)}/settings`, {values: {[pveKey]: st.mode === 'pve'}, reset: []});
        } catch (e) { console.warn(e); }
        try { await api.put('/api/app', {first_run_done: true, default_install_root: st.path.trim()}); } catch (e) { /* optional */ }
      }
      const srv = store.server(sid);
      const rt = store.runtime(sid);
      if (!st.job && rt && rt.state === 'not_installed' && srv && srv.install_id) {
        const job = await actions.installServer(srv.install_id);
        if (job) { st.job = job.id; save(st); if (st.autostart !== false) armAutostart(job.id, sid); }
      }
      go(4);
    } catch (e) { ui.errorToast(e); }
  }

  function armAutostart(jobId, sid) {
    if (watchers.has(jobId)) return;
    watchers.add(jobId);
    ui.watchJob(jobId).then(j => {
      watchers.delete(jobId);
      // A completed installation must never trigger another start on a later visit.
      const saved = load();
      if (saved?.job === jobId) save({...saved, handledJob: jobId});
      if (st.job === jobId) st.handledJob = jobId;
      if (j.state === 'done') {
        const rt = store.runtime(sid);
        if (rt && rt.state === 'stopped') actions.start(sid);
      } else if (j.state === 'failed') {
        ui.toast({level: 'error', title: t('setup.install_failed'), text: j.error || '', action: {label: t('nav.doctor'), onClick: () => navigate(`#/s/${enc(sid)}/doctor`)}});
      }
    });
  }

  /* ---------- step 4: progress + invite ---------- */
  function renderInstall() {
    const sid = createdSid();
    if (!sid) { go(3); return; }
    const sv = store.server(sid);
    const rt = store.runtime(sid) || {};
    const job = st.job ? store.job(st.job) : (rt.job || null);
    const installing = rt.state === 'installing' || rt.state === 'updating' || (job && ['queued', 'running'].includes(job.state));
    const ready = rt.state === 'running';
    const body = [];
    if (installing) {
      body.push(h('h3', {tabindex: '-1'}, t('setup.progress.title')), h('p', {class: 'hint'}, t('setup.progress.text')));
      body.push(ui.jobProgress(st.job || (rt.job && rt.job.id) || job));
      body.push(ui.banner({tone: 'info', icon: 'info', cls: 'mt16', text: t('setup.progress.browse')}));
    } else if (rt.state === 'not_installed') {
      if (job?.state === 'failed') body.push(ui.jobProgress(job));
      body.push(h('h3', {tabindex: '-1'}, t('setup.progress.not_started')), h('p', {class: 'hint'}, t('setup.progress.not_started_text')));
      body.push(h('div', {class: 'row gap8 mt12'}, ui.button({label: t('action.install'), icon: 'download', variant: 'primary', size: 'lg', onClick: async () => {
        const j = await actions.installServer(sv.install_id); if (j) { st.job = j.id; save(st); if (st.autostart !== false) armAutostart(j.id, sid); render(); }
      }})));
    } else {
      body.push(h('div', {class: 'done-head'}, h('div', {class: 'big-ic'}, ui.icon(ready ? 'check' : 'pkg', {size: 'xl'})),
        h('div', null, h('h3', {tabindex: '-1'}, ready ? t('setup.done.online') : rt.state === 'starting' ? t('setup.done.starting') : t('setup.done.installed')),
          h('p', {class: 'hint'}, ready ? t('setup.done.online_text') : rt.state === 'starting' ? t('setup.done.starting_text') : t('setup.done.installed_text')))));
      if (rt.state === 'stopped' || rt.state === 'crashed') body.push(ui.button({label: t('action.start'), icon: 'play', variant: 'primary', size: 'lg', onClick: () => actions.start(sid)}));
    }
    const invite = h('div', {class: 'stack gap8'});
    fillInvite(invite, sid);
    ui.replace(root, header(), stepper(4), h('div', {class: 'grid g2'},
      ui.card({cls: 'setup-card', body}),
      ui.card({cls: 'setup-card', title: t('setup.invite.title'), icon: 'users', subtitle: t('setup.invite.text'), body: [invite,
        h('div', {class: 'row gap8 wrap mt16'},
          ui.button({label: t('action.copy_invite'), icon: 'copy', variant: 'secondary', onClick: () => actions.copyInvite(sid)}),
          ui.button({label: t('setup.done.dashboard'), iconRight: 'arrowr', variant: 'primary', onClick: () => { try { sessionStorage.removeItem(KEY); } catch { /* private mode */ } navigate(`#/s/${enc(sid)}/dashboard`); }}))]})));
    keyState = [rt.state, installing, job && job.state, sv.session_name, sv.name, sv.server_password_set].join('|');
  }
  function fillInvite(box, sid) {
    const sv = store.server(sid) || {};
    ui.replace(box, guidePanel(sv, t, h),
      sv.server_password_set ? ui.button({label: t('join.copyPassword'), icon: 'copy', variant: 'secondary',
        onClick: () => actions.copyGamePassword(sid)}) : null);
  }

  let keyState = '';
  function render() {
    if (disposed) return;
    if (servers().length && !st.sid && !st.forceNew && st.step === 1 && !(store.state.bootstrap || {}).first_run) { renderExisting(); return; }
    if (st.step === 4 || (st.sid && createdSid() && st.step >= 3)) { st.step = 4; renderInstall(); return; }
    if (st.step === 2) renderMap();
    else if (st.step === 3) renderServer();
    else renderFolder();
  }
  render();
  api.get('/api/system').then(s => { sys = s; if (!disposed && st.step === 1) render(); }).catch(() => { sys = null; });
  if (st.job && st.job !== st.handledJob && st.sid && st.autostart !== false) armAutostart(st.job, st.sid);
  const unsub = store.subscribe(() => {
    if (st.step !== 4 || !createdSid()) return;
    const rt = store.runtime(st.sid) || {};
    const job = st.job ? store.job(st.job) : rt.job;
    const installing = rt.state === 'installing' || rt.state === 'updating' || (job && ['queued', 'running'].includes(job.state));
    const sv = store.server(st.sid) || {};
    const k = [rt.state, installing, job && job.state, sv.session_name, sv.name, sv.server_password_set].join('|');
    if (k !== keyState) render();
  });
  return {unmount() { disposed = true; unsub(); }};
}
