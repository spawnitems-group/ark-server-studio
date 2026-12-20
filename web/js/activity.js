// The server supplies durable, redacted receipts. Keep live job controls in memory.
const group = {
  autopilot:'updates', validate:'updates', install:'updates', update:'updates', update_mods:'updates',
  scheduled_trial:'recovery', backup_trial:'recovery', mod_bisect:'recovery', restore:'recovery',
  restore_player:'recovery', backup:'recovery', backup_verify:'recovery',
  start:'server', stop:'server', save:'server', restart:'server',
};

export function relevant(job, sid, iid) {
  if (!Object.hasOwn(group, job.kind)) return false;
  if (job.server_id) return job.server_id === sid;
  return !!iid && (job.install_id === iid || job.install_ids?.includes(iid));
}

export function outcome(job) {
  if (job.state !== 'done') return job.state;
  const r = job.result || {};
  if (['timeout','failed'].includes(r.start_status)) return 'restart';
  if (r.reason === 'latest_unknown') return 'unknown';
  if (r.reason === 'up_to_date') return 'current';
  if (r.ready) return 'tested';
  if (r.culprit) return 'suspect';
  if (r.key === 'bisect.combination') return 'mixed';
  if (r.key === 'bisect.not_reproduced') return 'noRepro';
  return 'done';
}

export function activityView(ctx, target) {
  const {ui, t, store, api, fmt, serverId:sid} = ctx;
  const {h} = ui;
  const iid = () => store.server(sid)?.install_id;
  const list = h('div');
  let serial = 0, signature, filter = 'all', limit = 8, snapshot, closed = false;
  const filters = ui.select({ariaLabel:t('activity.filter'), value:filter,
    options:['all','updates','recovery','server','attention'].map(value => ({value, label:t('activity.' + value)})),
    onChange:value => { filter = value; limit = 8; render(); }});
  const attention = j => ['failed','interrupted','restart','unknown','suspect','mixed'].includes(outcome(j));
  const card = ui.card({title:t('activity.title'), icon:'history', subtitle:t('activity.hint'),
    body:[filters, list], cls:'activity'});
  const others = store.serverList().filter(s => s.install_id === iid() && s.id !== sid);
  ui.replace(target, card, others.length ? ui.banner({tone:'info', icon:'cluster',
    text:t('upd.shared', {names:others.map(s => s.name).join(', ')})}) : null);

  function row(j) {
    const r = j.result || {}, result = outcome(j);
    const status = t('plan.status.' + j.state);
    const live = j.state === 'running' && store.job(j.id)?.state === 'running';
    const tone = j.state === 'failed' ? 'bad' : attention(j) || j.state === 'cancelled' ? 'warn' : live ? 'accent' : 'ok';
    const info = [j.finished && j.started ? fmt.duration(Math.max(0, j.finished - j.started)) : '',
      r.new_buildid ? 'Build ' + [r.old_buildid, r.new_buildid].filter(Boolean).join(' → ') : '',
      r.backup_ts ? t('activity.source', {when:fmt.dateTime(r.backup_ts)}) : '',
      r.tests ? t('activity.tests', {n:r.tests}) : ''].filter(Boolean);
    return h('div', {class:'activity-item'},
      h('div', {class:'maint-row'}, h('strong', null, t('activity.kind.' + j.kind)),
        ui.badge(status, tone)),
      h('div', {class:'hint'}, [fmt.dateTime(j.finished || j.started), ...info].join(' · ')),
      result !== j.state ? h('div', {class:'activity-note'}, t('activity.result.' + result, {id:r.culprit})) : null,
      j.error_key ? h('div', {class:'activity-note'}, t(j.error_key)) : null,
      j.groups?.length ? h('details', null,
        h('summary', null, t('activity.groups', {n:j.groups.length})),
        j.groups.map(g => h('div', {class:'maint-row'}, h('span', null,
          g.servers.map(id => store.server(id)?.name || '–').join(' · ')),
          h('span', {class:'hint'}, [t('plan.status.' + g.state), g.build && 'Build ' + g.build].filter(Boolean).join(' · '))))) : null,
      live && group[j.kind] !== 'updates' ? ui.jobProgress(j.id, {compact:true}) : null);
  }

  function render() {
    if (!snapshot) return;
    const items = snapshot.items.filter(j => relevant(j, sid, iid()) &&
      (filter === 'all' || (filter === 'attention' ? attention(j) : group[j.kind] === filter)));
    ui.replace(list,
      snapshot.unsaved ? ui.banner({tone:'warn', text:t('activity.unsaved')}) : null,
      items.length ? items.slice(0, limit).map(row) : h('p', {class:'hint mt16'}, t('activity.empty')),
      items.length > limit ? ui.button({label:t('activity.more'), size:'sm',
        onClick:() => { limit += 12; render(); }}) : null);
  }

  async function load() {
    const request = ++serial;
    try {
      const result = await api.get('/api/activity');
      if (request === serial && !closed) { snapshot = result; render(); }
    } catch (e) {
      if (request === serial && !closed) ui.replace(list, ui.errorState(e, load));
    }
  }
  function refresh() {
    const key = [iid(), ...Object.values(store.state.jobs).filter(j => relevant(j, sid, iid()))
      .map(j => j.id + ':' + j.state)].join('|');
    if (signature !== key) { signature = key; load(); }
  }
  refresh();
  return {refresh, close:() => { closed = true; }};
}
