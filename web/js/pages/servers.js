// Servers: all servers as cards, "add server" light wizard (map + name + optional cluster, ports automatic), clone, edit, delete.
// The "Advanced" bits (ports, install folders, launch options) live only here.
export const meta = {id: 'servers', scope: 'global', group: 'advanced', icon: 'server', titleKey: 'nav.servers', order: 10};

export function mount(el, ctx) {
  const {ui, t, store, api, fmt, actions, navigate} = ctx;
  const {h} = ui;
  const enc = encodeURIComponent;
  let disposed = false;
  const head = h('div'), list = h('div'), adv = h('div', {class: 'mt24'});
  el.append(head, list, adv);

  function renderHead() {
    ui.replace(head, ui.pageHead({title: t('srv.title'), text: t('srv.lead'),
      actions: [ui.button({label: t('shell.add_server'), icon: 'plus', variant: 'primary', onClick: addDialog})]}));
  }

  function card(s) {
    const rt = store.runtime(s.id) || {};
    const inst = store.install(s.install_id) || {};
    const cl = s.cluster_id ? store.cluster(s.cluster_id) : null;
    const prim = ['starting', 'restarting', 'stopping'].includes(rt.state)
      ? actions.transitionButtons(s.id, rt, 'sm') : [];
    if (rt.state === 'stopped' || rt.state === 'crashed') prim.push(ui.button({label: t('action.start'), icon: 'play', size: 'sm', variant: 'primary', onClick: () => actions.start(s.id)}));
    if (rt.state === 'running') prim.push(ui.button({label: t('action.stop'), icon: 'stop', size: 'sm', variant: 'danger-outline', onClick: () => actions.stop(s.id)}));
    if (rt.state === 'not_installed') prim.push(ui.button({label: t('action.install'), icon: 'download', size: 'sm', variant: 'primary', onClick: () => actions.installServer(s.install_id)}));
    return h('section', {class: 'card inst', 'aria-label': s.name},
      ui.mapImage(s.map),
      h('div', {class: 'b'},
        h('div', {class: 'inst-head'}, h('div', {class: 'grow'}, h('h3', null, s.name), h('div', {class: 'hint'}, ui.mapName(s.map), cl ? ` · ${t('srv.in_cluster', {name: cl.name})}` : '')),
          ui.statusPill(rt)),
        h('div', {class: 'ports'}, h('span', {class: 'tag-ini'}, `${t('status.game')} ${s.ports && s.ports.game}`), h('span', {class: 'tag-ini'}, `RCON ${s.ports && s.ports.rcon}`),
          rt.state === 'running' ? h('span', {class: 'hint'}, t('state.players_sub', {n: rt.players ?? 0, max: rt.max_players ?? s.player_slots})) : null),
        h('div', {class: 'hint ellipsis', title: inst.path || ''}, ui.icon('folder', {size: 'xs'}), ' ', inst.path || '–'),
        h('div', {class: 'acts'},
          ui.button({label: t('common.open'), icon: 'arrowr', size: 'sm', onClick: () => navigate(`#/s/${enc(s.id)}/dashboard`)}), prim,
          ui.button({icon: 'more', size: 'sm', variant: 'ghost', ariaLabel: t('srv.more', {name: s.name}), onClick: (e) => ui.menu(e.currentTarget, [
            {label: t('common.edit'), icon: 'sliders', onClick: () => editDialog(s.id)},
            {label: t('srv.clone'), icon: 'copy', onClick: () => cloneServer(s)},
            {sep: true},
            {label: t('srv.delete'), icon: 'trash', danger: true, onClick: () => deleteServer(s)}])}))));
  }

  function renderList() {
    const servers = store.serverList();
    if (!servers.length) {
      ui.replace(list, ui.card({body: ui.empty({pixel: 'dino', title: t('srv.empty_title'), text: t('srv.empty_text'), action: {label: t('nav.setup'), icon: 'wand', onClick: () => navigate('#/setup')}})}));
      return;
    }
    const addTile = h('button', {type: 'button', class: 'card inst add', 'aria-label': t('shell.add_server')}, h('div', null, h('div', {class: 'ic'}, ui.icon('plus', {size: 'lg'})), h('div', {class: 'lbl'}, t('shell.add_server')), h('div', {class: 'hint'}, t('srv.add_hint'))));
    addTile.addEventListener('click', addDialog);
    const ram = store.state.system && store.state.system.ram_total_mb;
    ui.replace(list, servers.length > 1 ? ui.banner({tone: 'info', icon: 'mem', cls: 'mb16', text: t('srv.ram_hint', {count: servers.length, gb: servers.length * 12})}) : null,
      h('div', {class: 'srv-grid'}, servers.map(card), addTile));
    void ram;
  }

  function renderAdvanced() {
    const installs = store.state.installs || [];
    ui.replace(adv, h('details', {class: 'card adv-card'}, h('summary', {class: 'card-h adv-sum'}, h('h3', null, t('srv.advanced')), h('span', {class: 'hint'}, t('srv.advanced_hint'))),
      h('div', {class: 'card-b adv-list'},
        ui.table({caption: t('srv.installs'), columns: [
          {key: 'name', label: t('srv.install_name')},
          {key: 'path', label: t('srv.install_path'), render: r => h('span', {class: 'mono-s'}, r.path)},
          {key: 'buildid', label: 'Build', render: r => r.buildid || t('state.not_installed'), hideMobile: true},
          {key: 'servers', label: t('srv.used_by'), render: r => store.serverList().filter(s => s.install_id === r.id).map(s => s.name).join(', ') || '–'}],
        rows: installs, empty: {icon: 'folder', title: t('srv.no_installs')}}),
        h('p', {class: 'hint'}, t('srv.installs_hint')),
        ui.table({caption: t('srv.ports'), columns: [
          {key: 'name', label: t('srv.server')}, {key: 'game', label: t('status.game'), render: r => String(r.ports && r.ports.game)},
          {key: 'rcon', label: 'RCON', render: r => String(r.ports && r.ports.rcon)},
          {key: 'conf', label: '', render: r => (store.serverList().some(o => o.id !== r.id && o.ports && r.ports && (o.ports.game === r.ports.game || o.ports.rcon === r.ports.rcon)) ? ui.badge(t('srv.conflict'), 'danger', 'alert') : ui.badge(t('srv.ok'), 'ok', 'check'))}],
        rows: store.serverList()}))));
  }

  /* ---------- add server (light wizard) ---------- */
  function addDialog() {
    const maps = store.state.maps.filter(m => m.status === 'released' && m.available !== false && m.type !== 'mod');
    let map = maps.find(m => !store.serverList().some(s => s.map === m.id))?.id || 'TheIsland_WP';
    const tiles = h('div', {class: 'maps compact', role: 'radiogroup', 'aria-label': t('setup.map.title')}, maps.map(m => {
      const b = h('button', {type: 'button', class: 'map', role: 'radio', 'aria-checked': String(m.id === map), tabindex: m.id === map ? '0' : '-1', 'data-id': m.id},
        ui.mapImage(m.id), m.type === 'dlc' ? h('span', {class: 'mtag'}, ui.badge(t('setup.map.dlc'), 'warn')) : null, h('span', {class: 'sel', 'aria-hidden': 'true'}, ui.icon('check')),
        h('span', {class: 'mi'}, h('span', {class: 'mn'}, ui.mapName(m)), store.serverList().some(s => s.map === m.id) ? h('span', {class: 'md'}, t('srv.map_used')) : null));
      b.addEventListener('click', () => { map = m.id; tiles.querySelectorAll('.map').forEach(x => { const on = x.dataset.id === map; x.setAttribute('aria-checked', String(on)); x.tabIndex = on ? 0 : -1; }); if (!nameTouched) nameIn.value = defaultName(); });
      return b;
    }));
    tiles.addEventListener('keydown', (e) => {
      const items = [...tiles.querySelectorAll('.map')]; const i = items.indexOf(document.activeElement); if (i < 0) return;
      const d = {ArrowRight: 1, ArrowLeft: -1, ArrowDown: 3, ArrowUp: -3}[e.key]; if (!d) return;
      e.preventDefault(); const n = items[Math.max(0, Math.min(items.length - 1, i + d))]; n.focus(); n.click();
    });
    let nameTouched = false;
    const first = store.serverList()[0];
    const defaultName = () => `${first ? (first.name.split(' – ')[0]) : 'ARK'} – ${ui.mapName(map)}`;
    const nameIn = ui.input({value: defaultName(), maxlength: 64, onInput: () => { nameTouched = true; nameF.setError(/[?"\r\n]/.test(nameIn.value) ? t('validation.bad_chars') : !nameIn.value.trim() ? t('validation.required') : null); }});
    const nameF = ui.field({label: t('setup.server.name'), input: nameIn});
    const installs = store.state.installs || [];
    let install = installs[0] ? installs[0].id : 'new';
    const instSel = ui.choices({ariaLabel: t('srv.install_choice'), value: install, onChange: v => { install = v; }, options: [
      ...installs.slice(0, 3).map(i => ({value: i.id, title: t('srv.share_install', {name: i.name || i.path}), desc: t('srv.share_install_desc'), badge: t('common.recommended'), badgeTone: 'ok'})),
      {value: 'new', title: t('srv.new_install'), desc: t('srv.new_install_desc')}]});
    const clusters = store.state.clusters || [];
    let cluster = clusters[0] ? clusters[0].id : '';
    const clSel = clusters.length ? ui.select({value: cluster, onChange: v => { cluster = v; }, options: [{value: '', label: t('srv.no_cluster')}, ...clusters.map(c => ({value: c.id, label: c.name}))]}) : null;
    let joinNew = false;
    const clNew = !clusters.length && first ? ui.checkbox({label: t('srv.create_cluster', {name: first.name}), checked: false, onChange: v => { joinNew = v; }}) : null;
    ui.modal({title: t('srv.add_title'), icon: 'plus', size: 'xwide', subtitle: t('srv.add_sub'),
      body: [tiles, h('div', {class: 'grid g2 mt16'}, nameF, h('div', {class: 'field'}, h('div', {class: 'lbl'}, t('srv.cluster')), clSel || clNew || h('div', {class: 'hint'}, t('srv.cluster_later')),
        h('div', {class: 'hint'}, t('srv.cluster_help')))),
      h('details', {class: 'mt16'}, h('summary', {class: 'lbl'}, t('srv.install_choice')), h('div', {class: 'mt8'}, instSel)),
      h('p', {class: 'hint mt12'}, t('srv.ports_auto'))],
      actions: [{label: t('common.cancel'), variant: 'ghost'}, {label: t('srv.create'), icon: 'plus', variant: 'primary', onClick: async () => {
        if (!nameIn.value.trim() || /[?"\r\n]/.test(nameIn.value)) { nameIn.focus(); return false; }
        let cid = cluster || null;
        if (joinNew && first) {
          const c = await api.post('/api/clusters', {name: t('srv.default_cluster')});
          cid = (c.cluster || c).id;
          try { await api.post(`/api/clusters/${enc(cid)}/members`, {server_id: first.id}); } catch (e) { ui.errorToast(e); }
        }
        const r = await api.post('/api/servers', {name: nameIn.value.trim(), session_name: nameIn.value.trim(), map, install, cluster_id: cid || undefined, start_install: install === 'new'});
        await store.refresh().catch(() => {});
        const s = r.server || r;
        ui.toast({level: 'success', title: t('srv.created', {name: s.name}), text: t('srv.created_ports', {game: s.ports && s.ports.game, rcon: s.ports && s.ports.rcon}),
          action: {label: t('common.open'), onClick: () => navigate(`#/s/${enc(s.id)}/dashboard`)}});
        for (const w of r.warnings || []) ui.toast({level: 'warn', text: typeof w === 'string' ? w : (w.text || t(w.key, w.params || {}))});
        return true;
      }}]});
  }

  /* ---------- edit ---------- */
  async function editDialog(sid) {
    let s;
    try { s = await api.get(`/api/servers/${enc(sid)}`); s = s.server || s; } catch (e) { ui.errorToast(e); return; }
    const rt = store.runtime(sid) || {};
    const patch = {};
    const maps = store.state.maps.filter(m => m.status === 'released' && m.available !== false);
    const mapSel = ui.select({value: s.map, onChange: v => { patch.map = v; mapWarn.hidden = v === s.map; }, options: [
      {group: t('srv.maps_official'), options: maps.filter(m => m.type !== 'mod').map(m => ({value: m.id, label: ui.mapName(m) + (m.type === 'dlc' ? ` (${t('setup.map.dlc')})` : '')}))},
      {group: t('srv.maps_mod'), options: maps.filter(m => m.type === 'mod').map(m => ({value: m.id, label: ui.mapName(m)}))}]});
    const mapWarn = h('div', {hidden: true}, ui.banner({tone: 'info', cls: 'mt8', text: t('srv.map_change_hint')}));
    const nameIn = ui.input({value: s.name, maxlength: 64, onInput: v => { patch.name = v; }});
    const portG = ui.input({type: 'text', inputmode: 'numeric', value: String(s.ports && s.ports.game || ''), cls: 'num', onInput: v => { patch.ports = {...(patch.ports || s.ports), game: Number(v)}; checkPorts(); }});
    const portR = ui.input({type: 'text', inputmode: 'numeric', value: String(s.ports && s.ports.rcon || ''), cls: 'num', onInput: v => { patch.ports = {...(patch.ports || s.ports), rcon: Number(v)}; checkPorts(); }});
    const portF = ui.field({label: t('srv.ports'), help: t('srv.ports_help'), input: h('div', {class: 'row gap8 wrap'}, h('label', {class: 'hint'}, t('status.game')), portG, h('label', {class: 'hint'}, 'RCON'), portR,
      ui.button({label: t('srv.suggest_ports'), size: 'sm', variant: 'ghost', icon: 'wand', onClick: async () => {
        try { const p = await api.get('/api/ports/suggest'); portG.value = String(p.game); portR.value = String(p.rcon); patch.ports = {game: p.game, rcon: p.rcon}; checkPorts(); } catch (e) { ui.errorToast(e); }
      }}))});
    function checkPorts() {
      const p = patch.ports || s.ports;
      const bad = [p.game, p.rcon].some(x => !Number.isInteger(x) || x < 1024 || x > 65535);
      const clash = store.serverList().some(o => o.id !== sid && o.ports && (o.ports.game === p.game || o.ports.rcon === p.rcon || o.ports.game + 1 === p.game || o.ports.game === p.game + 1));
      portF.setError(bad ? t('srv.port_invalid') : clash ? t('srv.port_clash') : null);
    }
    const extra = ui.input({value: s.extra_args || '', placeholder: '-ForceAllowCaveFlyers', onInput: v => { patch.extra_args = v; }});
    const auto = ui.switchRow({label: t('srv.autostart'), help: t('srv.autostart_help'), checked: !!s.autostart, onChange: v => { patch.autostart = v; }});
    const prio = ui.select({value: s.priority || 'normal', onChange: v => { patch.priority = v; }, options: ['normal', 'above_normal', 'high'].map(p => ({value: p, label: t(`srv.prio.${p}`)}))});
    ui.modal({title: t('srv.edit_title', {name: s.name}), icon: 'sliders', size: 'wide',
      subtitle: rt.state === 'running' ? t('srv.edit_running') : null,
      body: [h('div', {class: 'grid g2'}, ui.field({label: t('setup.server.name'), input: nameIn}), ui.field({label: t('settings.map'), input: mapSel})), mapWarn,
        h('div', {class: 'mt16'}, auto),
        h('details', {class: 'mt16'}, h('summary', {class: 'lbl'}, t('srv.advanced')), h('div', {class: 'stack gap16 mt12'}, portF,
          ui.field({label: t('srv.priority'), input: prio, help: t('srv.priority_help')}),
          ui.field({label: t('srv.extra_args'), input: extra, help: t('srv.extra_args_help')}),
          s.launch ? ui.field({label: t('srv.cmdline'), input: ui.code(typeof s.launch === 'string' ? s.launch : (s.launch.display || s.launch.cmdline || JSON.stringify(s.launch)))}) : null))],
      actions: [{label: t('common.cancel'), variant: 'ghost'}, {label: t('common.save'), icon: 'save', variant: 'primary', onClick: async () => {
        if (!Object.keys(patch).length) return true;
        const r = await api.patch(`/api/servers/${enc(sid)}`, patch);
        await store.refresh().catch(() => {});
        ui.toast({level: 'success', text: r && r.restart_required ? t('srv.saved_restart') : t('srv.saved')});
        for (const w of (r && r.warnings) || []) ui.toast({level: 'warn', text: typeof w === 'string' ? w : (w.text || t(w.key, w.params || {}))});
        return true;
      }}]});
  }

  async function cloneServer(s) {
    try {
      const r = await api.post(`/api/servers/${enc(s.id)}/clone`, {});
      await store.refresh().catch(() => {});
      const c = r.server || r;
      ui.toast({level: 'success', title: t('srv.cloned', {name: c.name}), text: t('srv.created_ports', {game: c.ports && c.ports.game, rcon: c.ports && c.ports.rcon})});
    } catch (e) { ui.errorToast(e); }
  }

  async function deleteServer(s) {
    const rt = store.runtime(s.id) || {};
    if (rt.state === 'running' || rt.state === 'starting') { ui.toast({level: 'warn', text: t('srv.stop_first')}); return; }
    const shared = store.serverList().some(o => o.id !== s.id && o.install_id === s.install_id);
    let delFiles = false;
    const cb = shared ? null : ui.checkbox({label: t('srv.delete_files'), checked: false, onChange: v => { delFiles = v; }});
    const ok = await ui.confirm({title: t('srv.delete_title', {name: s.name}), risk: 'high', requireText: s.name, confirmLabel: t('srv.delete'),
      body: h('div', null, h('p', {class: 'confirm-text'}, t('srv.delete_body')), cb ? h('div', {class: 'mt12'}, cb) : h('p', {class: 'hint mt8'}, t('srv.delete_shared')))});
    if (!ok) return;
    try {
      await api.del(`/api/servers/${enc(s.id)}`, {delete_files: delFiles});
      await store.refresh().catch(() => {});
      ui.toast({level: 'success', text: t('srv.deleted', {name: s.name})});
    } catch (e) { ui.errorToast(e); }
  }

  let lastKey = '';
  function render() {
    if (disposed) return;
    const k = store.serverList().map(s => [s.id, s.name, s.map, s.cluster_id, s.ports && s.ports.game, (store.runtime(s.id) || {}).state, (store.runtime(s.id) || {}).players, actions.transitionHint(store.runtime(s.id) || {}, store.activeJobs(s.id))].join(':')).join('|') + (store.state.installs || []).length + ctx.lang;
    if (k === lastKey) return;
    lastKey = k;
    renderHead(); renderList(); renderAdvanced();
  }
  render();
  const unsub = store.subscribe(render);
  if (ctx.query.add === '1') setTimeout(addDialog, 50);
  if (ctx.query.edit) setTimeout(() => editDialog(ctx.query.edit), 50);
  return {unmount() { disposed = true; unsub(); }, onQuery(q) { if (q.add === '1') addDialog(); if (q.edit) editDialog(q.edit); }};
}
