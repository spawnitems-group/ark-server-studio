// Ordered patch review. The host resolves shared installations and is authoritative.
const phases = ['checking', 'countdown', 'saving', 'stopping', 'backup', 'updating', 'starting', 'complete'];
const phaseFor = {
  queued:'checking', checking_update:'checking', countdown:'countdown', saving_world:'saving',
  stopping_servers:'stopping', backup:'backup', starting_servers:'starting', start_gap:'starting',
  update_done:'complete', up_to_date:'complete', latest_unknown:'complete',
};

export function workflow(job) {
  const phase = phaseFor[(job.step || '').replace(/^job\.step\./, '')] || 'updating';
  const list = job.kind === 'install' ? ['updating'] : job.phases?.length ? job.phases : phases;
  return {list, current:Math.max(0, list.indexOf(job.kind === 'install' ? 'updating' : phase))};
}

export function reviewMaintenance(ctx, first, operation = 'autopilot') {
  const {ui, t, api, fmt, store} = ctx;
  const {h} = ui;
  const other = new Map();
  const chosen = new Set([first]);
  for (const server of store.serverList()) {
    if (server.install_id === first) continue;
    if (!other.has(server.install_id)) other.set(server.install_id, []);
    other.get(server.install_id).push(server.name);
  }
  let serial = 0, proposal, occupied, unprotected, lead, submitting = false;
  const plan = h('div', {class:'stack gap12', 'aria-live':'polite'});
  const info = h('div');
  const extra = other.size ? h('details', {class:'maint-extra'},
    h('summary', null, t('plan.more')),
    h('p', {class:'hint'}, t('plan.order')),
    [...other].map(([id, names]) => ui.checkbox({label:names.join(' · '), onChange:checked => {
      if (checked) chosen.add(id); else chosen.delete(id);
      refresh();
    }}))) : null;
  const validate = operation === 'validate';
  const modal = ui.modal({title:t(validate ? 'upd.validate_title' : 'plan.title'), size:'wide',
    subtitle:t(validate ? 'plan.validate' : 'plan.subtitle'), icon:validate ? 'shield' : 'pkg',
    body:h('div', {class:'stack gap16'}, extra, plan, info),
    actions:[{label:t('common.cancel'), variant:'ghost'},
      {label:t(validate ? 'upd.validate' : 'upd.start_patchday'), icon:'zap', variant:'primary', disabled:true, onClick:submit}],
    onClose:() => { ++serial; }});
  const go = modal.buttons[1];

  function serverRow(r) {
    const status = !r.running ? t('state.stopped') : r.players === null ? t('plan.unsure') : t('plan.people', {n:r.players});
    const note = r.backup_required ? t('plan.backup', {size:fmt.bytes(r.backup_size)}) :
      t(r.before_update ? 'plan.noWorld' : 'plan.noBackup');
    return h('div', {class:'maint-row'}, h('div', {class:'maint-profile'},
      h('bdi', null, r.name), h('span', {class:'hint'}, [r.cluster, ui.mapName(r.map), t('plan.mods', {n:r.mods})].filter(Boolean).join(' · '))),
      h('div', {class:'maint-state'}, ui.badge(status, !r.running ? 'neutral' : r.players === 0 ? 'ok' : 'warn'),
        h('span', {class:'hint'}, note)));
  }

  function groupCard(g, i, total) {
    const build = [...new Set(g.builds.filter(Boolean))].join(' / ');
    return h('section', {class:'maint-group'},
      h('div', {class:'maint-row maint-h'}, h('strong', null, t('plan.group', {n:i+1, total})),
        h('span', {class:'mono-s'}, build ? 'Build ' + build : t('plan.unknownBuild'))),
      g.rows.map(serverRow),
      g.rows.some(r => r.running) ? h('div', {class:'maint-row hint'},
        h('span', null, t('plan.rule.' + g.automatic)), h('span', null, t('plan.ram', {n:g.ram_gb}))) : null);
  }

  function render(p) {
    const needsAck = !!(p.players || p.unknown);
    const updateButton = () => go.setDisabled(!!p.issues.length || !!(occupied && !occupied.checked) ||
      !!(unprotected && !unprotected.checked));
    occupied = needsAck ? ui.checkbox({label:t('plan.ack'), onChange:updateButton}) : null;
    unprotected = p.warnings.includes('unprotected') ? ui.checkbox({label:t('plan.ackNoBackup'), onChange:updateButton}) : null;
    const def = p.running ? Math.max(needsAck ? 5 : 0, p.countdown_min) : 0;
    lead = ui.select({value:String(def), options:[...new Set([0,1,5,10,15,30,60,def])].sort((a,b) => a-b).map(n =>
      ({value:n, label:n ? t('action.cd.min', {n}) : t('action.cd.now')}))});
    const metric = (label, value) => h('div', null, h('strong', null, value), h('span', {class:'hint'}, label));
    ui.replace(plan,
      h('div', {class:'maint-metrics'},
        metric(t('plan.running'), p.running + ' / ' + p.total),
        metric(t('plan.players'), p.unknown ? t('plan.unknownN', {n:p.unknown, known:p.players}) : String(p.players)),
        metric(t('plan.space'), fmt.bytes(p.backup_bytes))),
      p.issues.length ? ui.banner({tone:'danger', icon:'alert', title:t('plan.blocked'),
        text:p.issues.map(k => t('plan.issue.' + k)).join(' ')}) : null,
      p.warnings.length ? ui.banner({tone:'warn', icon:'alert', text:p.warnings.map(k => t('plan.issue.' + k)).join(' ')}) : null,
      p.groups.map((g,i) => groupCard(g,i,p.groups.length)),
      p.running ? ui.field({label:t('upd.countdown'), input:lead}) : null,
      h('p', {class:'hint'}, t('plan.recovery')), occupied, unprotected);
    updateButton();
  }

  async function refresh() {
    const tag = ++serial;
    proposal = null;
    go.setDisabled(true);
    ui.replace(plan, ui.loading({lines:3}));
    try {
      const result = await api.post('/api/maintenance/preview', {operation, installs:[...chosen]});
      if (tag !== serial) return;
      proposal = result;
      render(result);
    } catch (e) {
      if (tag === serial) ui.replace(plan, ui.errorState(e, refresh));
    }
  }

  async function submit() {
    if (submitting || !proposal || proposal.issues.length || (occupied && !occupied.checked) ||
        (unprotected && !unprotected.checked)) return false;
    submitting = true;
    const tag = serial;
    const countdown_min = proposal.running ? Number(lead.value) : 0;
    try {
      const r = await api.post('/api/maintenance/start', {installs:[...chosen], operation, confirm:true,
        countdown_min, allow_occupied:!!occupied?.checked, allow_unprotected:!!unprotected?.checked, token:proposal.token});
      if (!r?.job?.id) throw new Error(t('plan.blocked'));
      if (!store.job(r.job.id)) store.upsertJob(r.job);
      ui.toast({level:'info', title:t('upd.started'),
        text:countdown_min ? t('upd.started_cd', {n:countdown_min}) : t('upd.started_now')});
      return true;
    } catch (e) {
      if (tag === serial) {
        ui.replace(info, ui.banner({tone:'warn', text:ui.errorText(e)}));
        if (e.status === 409) await refresh();
      }
      return false;
    } finally { submitting = false; }
  }
  refresh();
  return modal;
}
