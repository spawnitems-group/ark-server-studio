// Updates: installed vs latest build, check now, guided patch day (autopilot with restart recovery), auto-update policy, history.
export const meta = {id: 'updates', scope: 'server', group: 'server', icon: 'pkg', titleKey: 'nav.updates', order: 30};

import {activityView} from '../activity.js';
import {reviewMaintenance, workflow} from '../maintenance.js';

export function mount(el, ctx) {
  const {ui, t, store, api, fmt, serverId: sid} = ctx;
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
    try {
      check = await api.get(`/api/installs/${enc(iid())}/update-check${force ? '?force=1' : ''}`);
      if (force) ui.toast({level:check.update_available === false ? 'success' : 'info',
        text:check.update_available == null ? t('plan.unknownBuild') : check.update_available ? t('upd.found', {build:check.latest}) : t('upd.current')});
    }
    catch (e) { if (force) ui.errorToast(e); }
    checking = false; renderTop(); renderPipe();
  }

  const activeJob = () => Object.values(store.state.jobs).filter(j => (j.install_id === iid() || j.install_ids?.includes(iid()) || j.server_id === sid) && ['update', 'autopilot', 'validate', 'install'].includes(j.kind))
    .sort((a, b) => (b.started || 0) - (a.started || 0)).find(j => ['queued', 'running'].includes(j.state)) || null;

  const activity = activityView(ctx, right);

  function updateDialog() { return reviewMaintenance(ctx, iid()); }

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
    const unknown = avail == null || !installed || !latest;
    const job = activeJob();
    const ver = (l, v, extra) => h('div', {class: 'ver'}, h('div', {class: 'l'}, l), h('div', {class: 'v'}, v || '–'), extra ? h('div', {class: 'hint'}, extra) : null);
    const card = h('section', {class: 'card'}, h('div', {class: 'card-h'}, h('div', {class: ['modal-icon', avail || unknown ? 'accent' : 'ok-ic']}, ui.icon(avail || unknown ? 'pkg' : 'check', {size: 'lg'})),
      h('div', {class: 'card-tt'}, h('h3', null, job ? t('upd.running_title') : unknown ? t('plan.unknownBuild') : avail ? t('upd.available_title') : t('upd.uptodate_title')),
        h('p', {class: 'hint'}, job ? t('upd.running_text') : unknown ? t('plan.buildHelp') : avail ? t('upd.available_text') : t('upd.uptodate_text'))),
      !job && avail ? h('div', {class: 'r'}, ui.button({label: t('upd.update_now'), icon: 'download', variant: 'primary', onClick: updateDialog})) : null),
      h('div', {class: 'card-b'}, h('div', {class: 'ver-row'},
        ver(t('upd.installed'), installed ? `Build ${installed}` : null, inst.updated_at ? t('upd.updated_ago', {when: fmt.relTime(inst.updated_at)}) : null),
        ver(t('upd.latest'), latest ? `Build ${latest}` : null, check && check.checked_at ? t('upd.checked_ago', {when: fmt.relTime(check.checked_at)}) : null),
        ver(t('upd.mods'), (rt.mods_update_available || []).length ? t('upd.mods_n', {count: rt.mods_update_available.length}) : t('upd.mods_ok'), null)),
        !job ? h('div', {class: 'row gap8 wrap mt12'},
          ui.button({label: t('upd.validate'), icon: 'shield', size: 'sm', variant: 'ghost', onClick: () => reviewMaintenance(ctx, iid(), 'validate')}),
          !avail ? ui.button({label: t('upd.force_patchday'), icon: 'zap', size: 'sm', variant: 'ghost', onClick: updateDialog}) : null) : null));
    ui.replace(top, card);
  }

  function renderPipe() {
    const job = activeJob();
    if (!job) { ui.replace(left, policyCard()); return; }
    const {list, current:ci} = workflow(job);
    const steps = list.map((k, i) => {
      const state = ci < 0 ? 'todo' : i < ci ? 'done' : i === ci ? 'cur' : 'todo';
      return h('li', {class: state, 'aria-current': state === 'cur' ? 'step' : null},
        h('span', {class: 'ic'}, state === 'done' ? ui.icon('check', {size: 'sm'}) : state === 'cur' ? ui.icon('loader', {size: 'sm', cls: 'spin'}) : String(i + 1)),
        h('div', null, h('div', null, t(`upd.pipe.${k}`)), state === 'cur' ? h('div', {class: 'hint'}, ui.jobText(job)) : null,
          state === 'cur' && job.progress != null ? ui.progress(job.progress) : null),
        h('span', {class: 'r'}, state === 'cur' && job.progress != null ? fmt.percent(job.progress) : ''));
    });
    ui.replace(left, ui.card({title: t('upd.patchday'), icon: 'zap', actions: [ui.badge(t('upd.step_of', {n: Math.max(1, ci + 1), total: list.length}), 'accent', 'loader')],
      body: [job.groups?.length > 1 ? h('div', {class:'stack gap8 mb16'}, job.groups.map((g, index) =>
        h('div', {class:'maint-row'}, h('span', null, (index + 1) + '. ' + g.servers.map(id => store.server(id)?.name || '–').join(' · ')),
          ui.badge(t('plan.status.' + g.state), g.state === 'failed' ? 'bad' : g.state === 'running' ? 'accent' : 'neutral')))) : null,
        h('ol', {class: 'pipe'}, steps), ui.banner({tone: 'ok', icon: 'shield', cls: 'mt16', title: t('upd.safety_title'), text: t('upd.safety_text')}),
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
        {value: 'now', title: t('upd.policy.now'), desc: t('upd.policy.now_desc')},
        {value: 'ask', title: t('upd.policy.ask'), desc: t('upd.policy.ask_desc')}]}),
      h('div', {class: 'grid g2 mt16'},
        ui.field({label: t('upd.check_every'), input: ui.select({value: String(au.check_every_min || 30), onChange: v => save({check_every_min: Number(v)}),
          options: [15, 30, 60, 120, 360].map(n => ({value: String(n), label: fmt.duration(n * 60)}))})}),
        h('div', {class: 'field'}, h('div', {class: 'lbl', id: cdLbl}, t('upd.countdown')), ui.slider({value: au.countdown_min ?? 15, min: 0, max: 60, step: 1, hardMin: 0, hardMax: 120, suffix: 'min', labelledby: cdLbl,
          onInput: (() => { let tm; return (v, {valid}) => { clearTimeout(tm); if (valid && v != null && Number.isInteger(v)) tm = setTimeout(() => save({countdown_min: v}), 600); }; })()}))),
      ui.switchRow({cls: 'mt12', label: t('upd.mods_too'), help: t('upd.mods_too_help'), checked: au.mods_too !== false, onChange: v => save({mods_too: v})})]});
  }

  let lastKey = '';
  function renderAll() {
    if (disposed) return;
    activity.refresh();
    const rt = R(); const job = activeJob();
    const k = [rt.buildid, rt.latest_buildid, rt.update_available, job && job.id, job && job.step, job && Math.round(job.progress || 0), Object.keys(store.state.jobs).length, ctx.lang].join('|');
    if (k === lastKey) return;
    const pipeOnly = lastKey && k.split('|').slice(0, 4).join() === lastKey.split('|').slice(0, 4).join() && job;
    const completed = !!lastKey && !!lastKey.split('|')[3] && !job;
    lastKey = k;
    if (completed) { check = null; doCheck(false); }
    if (pipeOnly) { renderPipe(); return; }
    renderTop(); renderPipe();
  }
  renderAll();
  doCheck(ctx.query.check === '1');
  const unsub = store.subscribe(renderAll);
  return {unmount() { disposed = true; activity.close(); unsub(); }, onQuery(q) { if (q.check === '1') doCheck(true); }};
}
