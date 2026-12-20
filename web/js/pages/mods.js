// Mods: paste a CurseForge link/ID → resolved preview → add. Reorder by drag or Alt+↑/↓, toggle, remove with undo.
import {runFix} from '../doctor-actions.js';
import {openExternal} from '../brand.js';

export const meta = {id: 'mods', scope: 'server', group: 'server', icon: 'puzzle', titleKey: 'nav.mods', order: 20};

export function mount(el, ctx) {
  const {ui, t, store, api, fmt, actions, serverId: sid, navigate} = ctx;
  const {h} = ui;
  const enc = encodeURIComponent;
  let rows = [], issues = [], updates = [], infos = {}, disposed = false, dirtySinceStart = false;
  const head = h('div'), addSlot = h('div'), noteSlot = h('div', {class: 'stack gap12'}), listSlot = h('div');
  el.append(head, addSlot, noteSlot, listSlot);

  const R = () => store.runtime(sid) || {};
  const running = () => ['running', 'starting'].includes(R().state);
  const info = (id) => infos[id] || (rows.find(r => r.id === id) || {}).info || null;
  const modName = (id) => (info(id) && info(id).name) || t('mods.unknown_name', {id});

  async function load() {
    try {
      const r = await api.get(`/api/servers/${enc(sid)}/mods?lookup=1`);
      rows = (r.mods || []).map(m => ({id: String(m.id), enabled: m.enabled !== false, passive: !!m.passive, info: m.info}));
      for (const m of rows) if (m.info) infos[m.id] = m.info;
      issues = r.issues || []; updates = (r.updates_available || []).map(String);
    } catch (e) {
      // fallback: server config + /api/mods/info
      const s = store.server(sid) || {};
      rows = (s.mods || []).map(m => ({id: String(m.id ?? m), enabled: m.enabled !== false, passive: false}));
      if (rows.length) {
        try { const list = await api.get(`/api/mods/info?ids=${rows.map(r => r.id).join(',')}`); for (const i of list || []) infos[String(i.id)] = i; } catch (e2) { /* offline */ }
      }
    }
    render();
  }

  async function persist(next, {undo, msg} = {}) {
    const prev = rows.map(r => ({...r}));
    rows = next; render();
    const body = {mods: rows.filter(r => !r.passive).map(r => ({id: r.id, enabled: r.enabled})), passive_mods: rows.filter(r => r.passive).map(r => r.id)};
    try {
      await api.patch(`/api/servers/${enc(sid)}`, body);
      store.patchServer(sid, {mods: body.mods});
      if (running()) dirtySinceStart = true;
      if (msg) ui.toast({level: 'success', text: msg, action: undo ? {label: t('common.undo'), onClick: () => persist(prev, {msg: t('common.undone')})} : null});
      renderNotes();
      refreshIssues();
    } catch (e) { rows = prev; render(); ui.errorToast(e); }
  }
  async function refreshIssues() {
    try { const r = await api.post(`/api/servers/${enc(sid)}/mods/check`, {lookup: false}); issues = r.issues || []; renderNotes(); } catch (e) { /* optional */ }
  }

  /* ---------- head + add ---------- */
  function renderHead() {
    ui.replace(head, ui.pageHead({title: t('mods.title'), text: t('mods.lead'), actions: [
      ui.button({label: t('doctor.fix.find_broken_mod'), icon: 'heart', disabled: !rows.some(m => m.enabled),
        onClick: () => runFix(ctx, 'find_broken_mod')}),
      ui.button({label: t('mods.check_updates'), icon: 'refresh', onClick: async () => {
        try {
          const r = await api.post(`/api/servers/${enc(sid)}/mods/check-updates`, {});
          updates = (r.updates || []).map(u => String(u.id ?? u));
          ui.toast({level: updates.length ? 'info' : 'success', text: updates.length ? t('mods.updates_found', {count: updates.length}) : t('mods.all_current')});
          renderList();
        } catch (e) { ui.errorToast(e); }
      }})]}));
  }

  let previewData = null;
  function renderAdd() {
    const inp = ui.input({icon: 'link', placeholder: t('mods.add_ph'), ariaLabel: t('mods.add_label'), onEnter: () => doResolve(true)});
    const preview = h('div', {'aria-live': 'polite'});
    let timer = null;
    inp.input.addEventListener('input', () => { clearTimeout(timer); previewData = null; ui.clear(preview); if (inp.value.trim()) timer = setTimeout(() => doResolve(false), 450); });
    const addBtn = ui.button({label: t('common.add'), icon: 'plus', variant: 'primary', onClick: () => doResolve(true)});
    async function doResolve(add) {
      const q = inp.value.trim(); if (!q) { inp.input.focus(); return; }
      let r;
      try { r = await api.get(`/api/mods/resolve?q=${enc(q)}`); } catch (e) { ui.errorToast(e); return; }
      const results = (r.results && r.results.length ? r.results : [r]);
      const ok = results.filter(x => x.ok !== false && x.id);
      const bad = results.filter(x => x.ok === false || !x.id);
      ui.clear(preview);
      for (const b of bad) preview.appendChild(ui.banner({tone: b.error_key === 'mods.error.ase' ? 'warn' : 'danger', cls: 'mt12',
        title: b.error_key === 'mods.error.ase' ? t('mods.ase_title') : t('mods.not_found_title'),
        text: t(b.error_key || 'mods.error.unknown', b.params || {}, b.error || t('mods.not_found_text'))}));
      for (const x of ok) {
        const i = x.info || {};
        infos[String(x.id)] = i;
        const exists = rows.some(rw => rw.id === String(x.id));
        preview.appendChild(h('div', {class: 'mod-preview'}, thumb(String(x.id), i),
          h('div', {class: 'grow'}, h('div', null, h('b', null, i.name || t('mods.unknown_name', {id: x.id})), i.authors && i.authors.length ? h('span', {class: 'hint'}, ' ' + t('mods.by', {author: authors(i)})) : null, h('span', {class: 'hint'}, ` · ID ${x.id}`)),
            h('div', {class: 'hint'}, [i.summary, i.downloads ? t('mods.downloads', {n: fmt.number(i.downloads, 0)}) : null, i.updated ? t('mods.updated', {when: fmt.relTime(i.updated)}) : null].filter(Boolean).join(' · ')),
            crossplayBadge(i), ...(x.warnings || []).map(w => h('div', {class: 'hint'}, ui.icon('alert', {size: 'xs'}), ' ', typeof w === 'string' ? w : (w.text || t(w.key, w.params || {}))))),
          exists ? ui.badge(t('mods.already'), 'neutral') : ui.button({label: t('mods.add_to_server'), icon: 'plus', variant: 'primary', size: 'sm', onClick: () => addMod(String(x.id), inp, preview)})));
      }
      previewData = ok;
      if (add && ok.length === 1 && !rows.some(rw => rw.id === String(ok[0].id))) addMod(String(ok[0].id), inp, preview);
    }
    ui.replace(addSlot, ui.card({title: t('mods.add_title'), icon: 'plus', body: [h('div', {class: 'mod-add'}, inp, addBtn), h('p', {class: 'hint mt8'}, t('mods.add_help')), preview]}));
  }
  function addMod(id, inp, preview) {
    if (rows.some(r => r.id === id)) return;
    persist([...rows, {id, enabled: true, passive: false}], {undo: true, msg: t('mods.added', {name: modName(id)})});
    inp.value = ''; ui.clear(preview);
  }

  /* ---------- notes ---------- */
  function renderNotes() {
    const out = [];
    const rt = R();
    if (running() && dirtySinceStart) {
      out.push(ui.banner({tone: 'warn', icon: 'restart', title: t('mods.restart_needed'), text: t('mods.restart_needed_text'),
        actions: [ui.button({label: t('action.restart'), icon: 'restart', size: 'sm', onClick: () => actions.restart(sid)})]}));
    } else if (rows.length) {
      out.push(ui.banner({tone: 'info', text: t('mods.apply_note', {count: updates.length})}));
    }
    for (const is of issues) {
      const tone = is.level === 'error' ? 'danger' : is.level === 'warn' || is.level === 'warning' ? 'warn' : 'info';
      out.push(ui.banner({tone, text: t(is.key, is.params || {}, is.text || is.message || is.key)}));
    }
    ui.replace(noteSlot, out);
    noteSlot.classList.toggle('mt16', out.length > 0);
  }

  /* ---------- list ---------- */
  const GRADS = [['#0E7490', '#22D3EE'], ['#6D28D9', '#C4B5FD'], ['#B45309', '#FCD34D'], ['#15803D', '#86EFAC'], ['#9F1239', '#FDA4AF'], ['#1D4ED8', '#93C5FD']];
  function thumb(id, i) {
    const n = i && i.name || id;
    const el2 = h('div', {class: 'thumb', 'aria-hidden': 'true'});
    let x = 0; for (const c of id) x = (x * 31 + c.charCodeAt(0)) >>> 0;
    const g = GRADS[x % GRADS.length];
    el2.style.background = `linear-gradient(140deg, ${g[0]}, ${g[1]})`;
    el2.textContent = ui.initials(n);
    const src = i && (i.thumb || i.logo);
    if (src && /^(https?:|assets\/|\/)/.test(src)) {
      const img = h('img', {alt: '', loading: 'lazy', referrerpolicy: 'no-referrer', src});
      img.addEventListener('load', () => { el2.textContent = ''; el2.appendChild(img); });
      img.addEventListener('error', () => img.remove());
    }
    return el2;
  }
  const authors = (i) => (Array.isArray(i.authors) ? i.authors.map(a => (typeof a === 'string' ? a : a.name)).join(', ') : i.author || '');
  function crossplayBadge(i) {
    if (!i) return null;
    const s = store.server(sid) || {};
    if (i.crossplay === false && (s.platforms || 'ALL') !== 'PC') return h('span', {title: t('mods.pc_only_tip')}, ui.badge(t('mods.pc_only'), 'warn', 'alert'));
    return null;
  }

  function move(idx, d) {
    const j = idx + d; if (j < 0 || j >= rows.length) return;
    const next = rows.slice(); const [x] = next.splice(idx, 1); next.splice(j, 0, x);
    persist(next, {msg: t('mods.moved', {name: modName(x.id), pos: j + 1})}).then(() => {
      const g = listSlot.querySelector(`[data-id="${CSS.escape(x.id)}"] .grip`); if (g) g.focus();
    });
  }

  let dragId = null;
  function renderList() {
    if (!rows.length) {
      ui.replace(listSlot, ui.card({cls: 'mt16', body: ui.empty({pixel: 'pick', title: t('mods.empty_title'), text: t('mods.empty_text')})}));
      return;
    }
    const list = h('div', {role: 'list', 'aria-label': t('mods.installed')});
    rows.forEach((m, idx) => {
      const i = info(m.id) || {};
      const grip = h('button', {type: 'button', class: 'grip', 'aria-label': t('mods.reorder', {name: modName(m.id), pos: idx + 1, count: rows.length}), title: t('mods.reorder_hint')}, ui.icon('grip', {size: 'sm'}));
      grip.addEventListener('keydown', (e) => {
        if ((e.altKey || e.ctrlKey) && e.key === 'ArrowUp') { e.preventDefault(); move(idx, -1); }
        if ((e.altKey || e.ctrlKey) && e.key === 'ArrowDown') { e.preventDefault(); move(idx, 1); }
      });
      const upd = updates.includes(m.id);
      const row = h('div', {class: ['mod', !m.enabled && 'off'], role: 'listitem', draggable: 'true', 'data-id': m.id},
        grip, h('span', {class: 'ord'}, String(idx + 1)), thumb(m.id, i),
        h('div', {class: 'grow'},
          h('div', {class: 'mn'}, modName(m.id), upd ? ui.badge(t('mods.update_ready'), 'info', 'download') : null, crossplayBadge(i),
            !m.enabled ? ui.badge(t('mods.disabled'), 'neutral') : null, m.passive ? ui.badge(t('mods.passive'), 'outline') : null,
            i.error || i.found === false ? ui.badge(t('mods.not_found_badge'), 'danger') : null),
          h('div', {class: 'mm'}, authors(i) ? h('span', null, t('mods.by', {author: authors(i)})) : null, h('span', {class: 'mono'}, `ID ${m.id}`),
            i.version ? h('span', null, 'v' + i.version) : null, i.updated ? h('span', null, t('mods.updated', {when: fmt.date(i.updated)})) : null),
          i.summary ? h('div', {class: 'mod-sum'}, i.summary) : null),
        h('div', {class: 'mod-acts'},
          ui.button({icon: 'ext', variant: 'ghost', size: 'sm', cls: 'btn-ext', ariaLabel: t('mods.open_cf', {name: modName(m.id)}),
            onClick: () => openExternal(i.url || `https://www.curseforge.com/ark-survival-ascended/mods/search?search=${m.id}`, api)}),
          ui.switch({checked: m.enabled, label: t('mods.enable', {name: modName(m.id)}), onChange: (v) => {
            const next = rows.map(r => (r.id === m.id ? {...r, enabled: v} : r));
            persist(next, {undo: true, msg: v ? t('mods.enabled_msg', {name: modName(m.id)}) : t('mods.disabled_msg', {name: modName(m.id)})});
          }}),
          ui.button({icon: 'more', variant: 'ghost', size: 'sm', ariaLabel: t('mods.more', {name: modName(m.id)}), onClick: (e) => ui.menu(e.currentTarget, [
            {label: t('mods.move_up'), icon: 'arrowup', disabled: idx === 0, kbd: 'Alt+↑', onClick: () => move(idx, -1)},
            {label: t('mods.move_down'), icon: 'arrowdown', disabled: idx === rows.length - 1, kbd: 'Alt+↓', onClick: () => move(idx, 1)},
            {label: t('mods.copy_id'), icon: 'copy', onClick: () => ui.copyText(m.id)},
            {sep: true},
            {label: t('common.remove'), icon: 'trash', danger: true, onClick: () => persist(rows.filter(r => r.id !== m.id), {undo: true, msg: t('mods.removed', {name: modName(m.id)})})}])})));
      row.addEventListener('dragstart', (e) => { dragId = m.id; row.classList.add('dragging'); e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', m.id); });
      row.addEventListener('dragend', () => { row.classList.remove('dragging'); list.querySelectorAll('.drop-before,.drop-after').forEach(x => x.classList.remove('drop-before', 'drop-after')); });
      row.addEventListener('dragover', (e) => {
        if (!dragId || dragId === m.id) return; e.preventDefault();
        const r = row.getBoundingClientRect(); const after = e.clientY > r.top + r.height / 2;
        row.classList.toggle('drop-after', after); row.classList.toggle('drop-before', !after);
      });
      row.addEventListener('dragleave', () => row.classList.remove('drop-before', 'drop-after'));
      row.addEventListener('drop', (e) => {
        e.preventDefault(); if (!dragId || dragId === m.id) return;
        const r = row.getBoundingClientRect(); const after = e.clientY > r.top + r.height / 2;
        const next = rows.filter(x => x.id !== dragId); const moving = rows.find(x => x.id === dragId);
        let pos = next.findIndex(x => x.id === m.id) + (after ? 1 : 0);
        next.splice(pos, 0, moving); dragId = null;
        persist(next, {msg: t('mods.moved', {name: modName(moving.id), pos: pos + 1})});
      });
      list.appendChild(row);
    });
    ui.replace(listSlot, ui.card({cls: 'mt16', title: t('mods.installed_n', {count: rows.length}), icon: 'puzzle',
      actions: [h('span', {class: 'hint'}, ui.icon('info', {size: 'xs'}), ' ', t('mods.order_hint'))], body: list}));
    listSlot.querySelector('.card-b').classList.add('flush');
  }

  function render() { if (disposed) return; renderHead(); if (!addSlot.firstChild) renderAdd(); renderNotes(); renderList(); }
  ui.replace(listSlot, ui.loading({lines: 4}));
  renderHead(); renderAdd();
  load();
  let lastState = R().state;
  const unsub = store.subscribe(() => { const s = R().state; if (s !== lastState) { if (s === 'starting') dirtySinceStart = false; lastState = s; renderNotes(); } });
  return {unmount() { disposed = true; unsub(); }, onEvent(ev) { if (ev.type === 'mods' && (!ev.server_id || ev.server_id === sid)) load(); }};
}
