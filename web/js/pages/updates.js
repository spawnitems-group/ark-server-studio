// Updates: installed vs latest build, check now, guided patch day (autopilot with restart recovery), auto-update policy, history.
export const meta = {id: 'updates', scope: 'server', group: 'server', icon: 'pkg', titleKey: 'nav.updates', order: 30};

const PIPE = ['countdown', 'saving', 'backup', 'stopping', 'updating', 'mods', 'starting', 'verify_online', 'notify'];
const STEP_MAP = {'job.step.countdown': 'countdown', 'job.step.saving': 'saving', 'job.step.backup': 'backup', 'job.step.stopping': 'stopping',
  'job.step.steamcmd': 'updating', 'job.step.downloading': 'updating', 'job.step.updating': 'updating', 'job.step.verifying': 'updating',
  'job.step.mods': 'mods', 'job.step.starting': 'starting', 'job.step.loading_map': 'starting', 'job.step.waiting_rcon': 'starting',
  'job.step.verify_online': 'verify_online', 'job.step.notify': 'notify', 'job.step.done': 'done', 'job.step.rollback': 'rollback'};

export function mount(el, ctx) {
  const {ui, t, store, api, fmt, actions, serverId: sid, navigate} = ctx;
  const {h} = ui;
  const enc = encodeURIComponent;
  const S = () => store.server(sid) || {};
  const R = () => store.runtime(sid) || {};
  const iid = () => S().install_id;
  let check = null, checking = false, disposed = false;
  const head = h('div'), top = h('div'), grid = h('div', {class: 'upd-grid mt16'}), left = h('div', {class: 'stack gap16'}), right = h('div', {class: 'stack gap16'});
  grid.append(left, right);
  el.append(head, top, grid);

  async function doCheck(force) {
    if (!iid()) return;
    checking = true; renderTop();
    try { check = await api.get(`/api/installs/${enc(iid())}/update-check${force ? '?force=1' : ''}`); if (force) ui.toast({level: check.update_available ? 'info' : 'success', text: check.update_available ? t('upd.found', {build: check.latest}) : t('upd.current')}); }
    catch (e) { if (force) ui.errorToast(e); }
    checking = false; renderTop(); renderPipe();
  }

  const activeJob = () => Object.values(store.state.jobs).filter(j => (j.install_id === iid() || j.server_id === sid) && ['update', 'autopilot', 'validate', 'install'].includes(j.kind))
    .sort((a, b) => (b.started || 0) - (a.started || 0)).find(j => ['queued', 'running'].includes(j.state)) || null;

  function sharedNames() { return store.serverList().filter(s => s.install_id === iid() && s.id !== sid).map(s => s.name); }

  function updateDialog() {
    const players = R().players || 0;
    let cd = players ? 15 : 0;
    const ch = ui.choices({ariaLabel: t('upd.when'), value: cd, onChange: v => { cd = v; }, options: [
      {value: 0, title: t('action.cd.now'), desc: players ? t('action.cd.now_desc_players', {count: players}) : t('action.cd.now_desc')},
      {value: 5, title: t('action.cd.min', {n: 5}), desc: t('action.cd.min_desc', {n: 5})},
      {value: 15, title: t('action.cd.min', {n: 15}), desc: t('action.cd.min_desc', {n: 15}), badge: players ? t('common.recommended') : null, badgeTone: 'ok'}]});
    const others = sharedNames();
    ui.modal({title: t('upd.dialog_title'), icon: 'pkg', tone: 'accent', size: 'wide', subtitle: players ? t('action.players_online', {count: players}) : t('action.nobody_online'),
      body: [ch, h('div', {class: 'mt16'}, ui.banner({tone: 'ok', icon: 'shield', title: t('upd.safety_title'), text: t('upd.safety_text')})),
        others.length ? h('p', {class: 'hint mt12'}, t('upd.shared', {names: others.join(', ')})) : null],
      actions: [{label: t('common.cancel'), variant: 'ghost'}, {label: t('upd.start_patchday'), icon: 'zap', variant: 'primary', onClick: async () => {
        const r = await api.post(`/api/installs/${enc(iid())}/actions/autopilot`, {countdown_min: cd, reason: 'user', force: true});
        if (r && r.job) store.upsertJob(r.job);
        ui.toast({level: 'info', title: t('upd.started'), text: cd ? t('upd.started_cd', {n: cd}) : t('upd.started_now')});
        return true;
      }}]});
  }

  function renderHead() {
    ui.replace(head, ui.pageHead({title: t('upd.title'), text: t('upd.lead'), actions: [
      ui.button({label: t('upd.check_now'), icon: 'refresh', busy: checking, onClick: () => doCheck(true)})]}));
  }

  function renderTop() {
    renderHead();
    const rt = R(); const inst = store.install(iid()) || {};
    const installed = (check && check.installed) || rt.buildid || inst.buildid;
    const latest = (check && check.latest) || rt.latest_buildid;
    const avail = check ? check.update_available : rt.update_available;
    const job = activeJob();
    const ver = (l, v, extra) => h('div', {class: 'ver'}, h('div', {class: 'l'}, l), h('div', {class: 'v'}, v || '–'), extra ? h('div', {class: 'hint'}, extra) : null);
    const card = h('section', {class: 'card'}, h('div', {class: 'card-h'}, h('div', {class: ['modal-icon', avail ? 'accent' : 'ok-ic']}, ui.icon(avail ? 'pkg' : 'check', {size: 'lg'})),
      h('div', {class: 'card-tt'}, h('h3', null, job ? t('upd.running_title') : avail ? t('upd.available_title') : t('upd.uptodate_title')),
        h('p', {class: 'hint'}, job ? t('upd.running_text') : avail ? t('upd.available_text') : t('upd.uptodate_text'))),
      !job && avail ? h('div', {class: 'r'}, ui.button({label: t('upd.update_now'), icon: 'download', variant: 'primary', onClick: updateDialog})) : null),
      h('div', {class: 'card-b'}, h('div', {class: 'ver-row'},
        ver(t('upd.installed'), installed ? `Build ${installed}` : null, inst.updated_at ? t('upd.updated_ago', {when: fmt.relTime(inst.updated_at)}) : null),
        ver(t('upd.latest'), latest ? `Build ${latest}` : null, check && check.checked_at ? t('upd.checked_ago', {when: fmt.relTime(check.checked_at)}) : null),
        ver(t('upd.mods'), (rt.mods_update_available || []).length ? t('upd.mods_n', {count: rt.mods_update_available.length}) : t('upd.mods_ok'), null)),
        !job ? h('div', {class: 'row gap8 wrap mt12'},
          ui.button({label: t('upd.validate'), icon: 'shield', size: 'sm', variant: 'ghost', onClick: async () => {
            const ok = await ui.confirm({title: t('upd.validate_title'), body: t('upd.validate_body'), risk: 'medium', confirmLabel: t('upd.validate')});
            if (!ok) return;
            try { const r = await api.post(`/api/installs/${enc(iid())}/actions/validate`, {countdown_min: R().players ? 5 : 0}); if (r && r.job) store.upsertJob(r.job); } catch (e) { ui.errorToast(e); }
          }}),
          !avail ? ui.button({label: t('upd.force_patchday'), icon: 'zap', size: 'sm', variant: 'ghost', onClick: updateDialog}) : null) : null));
    ui.replace(top, card);
  }

  function renderPipe() {
    const job = activeJob();
    if (!job) { ui.replace(left, policyCard()); return; }
    const curKey = STEP_MAP[job.step] || (job.kind === 'autopilot' ? 'countdown' : 'updating');
    const ci = PIPE.indexOf(curKey);
    const steps = (job.kind === 'autopilot' ? PIPE : ['updating']).map((k, i) => {
      const state = ci < 0 ? 'todo' : i < ci ? 'done' : i === ci ? 'cur' : 'todo';
      return h('li', {class: state, 'aria-current': state === 'cur' ? 'step' : null},
        h('span', {class: 'ic'}, state === 'done' ? ui.icon('check', {size: 'sm'}) : state === 'cur' ? ui.icon('loader', {size: 'sm', cls: 'spin'}) : String(i + 1)),
        h('div', null, h('div', null, t(`upd.pipe.${k}`)), state === 'cur' ? h('div', {class: 'hint'}, ui.jobText(job)) : null,
          state === 'cur' && job.progress != null ? ui.progress(job.progress) : null),
        h('span', {class: 'r'}, state === 'cur' && job.progress != null ? fmt.percent(job.progress) : ''));
    });
    ui.replace(left, ui.card({title: t('upd.patchday'), icon: 'zap', actions: [ui.badge(t('upd.step_of', {n: Math.max(1, ci + 1), total: job.kind === 'autopilot' ? PIPE.length : 1}), 'accent', 'loader')],
      body: [h('ol', {class: 'pipe'}, steps), ui.banner({tone: 'ok', icon: 'shield', cls: 'mt16', title: t('upd.safety_title'), text: t('upd.safety_text')}),
        job.cancellable ? h('div', {class: 'row mt12'}, ui.button({label: t('upd.cancel'), icon: 'x', variant: 'danger-outline', size: 'sm', onClick: async () => {
          const ok = await ui.confirm({title: t('upd.cancel_title'), body: t('upd.cancel_body'), risk: 'medium', confirmLabel: t('upd.cancel')});
          if (ok) { try { await api.post(`/api/jobs/${enc(job.id)}/cancel`, {}); } catch (e) { ui.errorToast(e); } }
        }})) : null]}), policyCard());
  }

  function policyCard() {
    const s = S(); const au = s.auto_update || {};
    const save = async (patch) => {
      const next = {...(S().auto_update || {}), ...patch};
      try { await api.patch(`/api/servers/${enc(sid)}`, {auto_update: next}); store.patchServer(sid, {auto_update: next}); ui.toast({level: 'success', text: t('upd.policy_saved'), timeout: 2500}); return true; }
      catch (e) { ui.errorToast(e); return false; }
    };
    const cdLbl = ui.uid('cd');
    return ui.card({title: t('upd.auto_title'), icon: 'clock', body: [
      ui.switchRow({label: t('upd.auto_enabled'), help: t('upd.auto_enabled_help'), checked: au.enabled !== false, onChange: v => save({enabled: v})}),
      h('div', {class: 'divider'}),
      ui.choices({ariaLabel: t('upd.policy'), value: au.policy || 'next_restart', onChange: v => save({policy: v}), options: [
        {value: 'next_restart', title: t('upd.policy.next_restart'), desc: t('upd.policy.next_restart_desc'), badge: t('common.recommended'), badgeTone: 'ok'},
        {value: 'when_empty', title: t('upd.policy.when_empty'), desc: t('upd.policy.when_empty_desc')},
        {value: 'ask', title: t('upd.policy.ask'), desc: t('upd.policy.ask_desc')}]}),
      h('div', {class: 'grid g2 mt16'},
        ui.field({label: t('upd.check_every'), input: ui.select({value: String(au.check_every_min || 30), onChange: v => save({check_every_min: Number(v)}),
          options: [15, 30, 60, 120, 360].map(n => ({value: String(n), label: fmt.duration(n * 60)}))})}),
        h('div', {class: 'field'}, h('div', {class: 'lbl', id: cdLbl}, t('upd.countdown')), ui.slider({value: au.countdown_min ?? 15, min: 0, max: 60, step: 1, hardMin: 0, hardMax: 120, suffix: 'min', labelledby: cdLbl,
          onInput: (() => { let tm; return (v, {valid}) => { clearTimeout(tm); if (valid && v != null && Number.isInteger(v)) tm = setTimeout(() => save({countdown_min: v}), 600); }; })()}))),
      ui.switchRow({cls: 'mt12', label: t('upd.mods_too'), help: t('upd.mods_too_help'), checked: au.mods_too !== false, onChange: v => save({mods_too: v})})]});
  }

  function renderHistory() {
    const jobs = Object.values(store.state.jobs).filter(j => (j.install_id === iid() || j.server_id === sid) && ['update', 'autopilot', 'validate', 'install', 'update_mods'].includes(j.kind) && !['queued', 'running'].includes(j.state))
      .sort((a, b) => (b.finished || b.started || 0) - (a.finished || a.started || 0)).slice(0, 12);
    const items = jobs.map(j => {
      const tone = j.state === 'done' ? (j.result && j.result.rolled_back ? 'warn' : 'ok') : j.state === 'cancelled' ? 'warn' : 'bad';
      const res = j.result || {};
      const text = j.state === 'done' ? (res.rolled_back ? t('upd.hist.rolled_back', {reason: res.reason || ''}) : t('upd.hist.ok', {kind: t(`job.kind.${j.kind}`), time: j.finished && j.started ? fmt.duration(j.finished - j.started) : '–'}))
        : j.state === 'cancelled' ? t('upd.hist.cancelled') : t('upd.hist.failed', {error: j.error || ''});
      return h('div', {class: 'hist-i'}, h('span', {class: `ic ${tone}`}, ui.icon(tone === 'ok' ? 'check' : tone === 'warn' ? 'undo' : 'x', {size: 'sm'})),
        h('div', null, h('div', null, res.buildid ? h('b', null, `Build ${res.buildid} · `) : null, text)), h('time', null, fmt.date(j.finished || j.started)));
    });
    ui.replace(right, ui.card({title: t('upd.history'), icon: 'history', body: items.length ? items : ui.empty({icon: 'history', title: t('upd.history_empty'), text: t('upd.history_empty_text')})}),
      sharedNames().length ? ui.banner({tone: 'info', icon: 'cluster', text: t('upd.shared', {names: sharedNames().join(', ')})}) : null);
  }

  let lastKey = '';
  function renderAll() {
    if (disposed) return;
    const rt = R(); const job = activeJob();
    const k = [rt.buildid, rt.latest_buildid, rt.update_available, job && job.id, job && job.step, job && Math.round(job.progress || 0), Object.keys(store.state.jobs).length, ctx.lang].join('|');
    if (k === lastKey) return;
    const pipeOnly = lastKey && k.split('|').slice(0, 4).join() === lastKey.split('|').slice(0, 4).join() && job;
    lastKey = k;
    if (pipeOnly) { renderPipe(); return; }
    renderTop(); renderPipe(); renderHistory();
  }
  renderAll();
  doCheck(ctx.query.check === '1');
  const unsub = store.subscribe(renderAll);
  return {unmount() { disposed = true; unsub(); }, onQuery(q) { if (q.check === '1') doCheck(true); }};
}
