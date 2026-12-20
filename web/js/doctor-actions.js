// The same acknowledgement and completion rules apply in Doctor, crash cards and logs.
import {reviewMaintenance} from './maintenance.js';

const maintenance = new Set(['update_server', 'retry_steamcmd', 'repair_install']);
const trials = new Set(['safe_mode_start', 'find_broken_mod', 'start_without_asaapi']);
const navigation = new Set(['open_backups', 'restore_last_good_backup', 'remove_old_cert', 'check_crls', 'fix_map_name', 'router_help', 'disable_plugin', 'retry_with_render_fallback']);
const pending = new Set();

export function asFix(value) {
  const fix = typeof value === 'string' ? {action: value} : value;
  if (typeof fix?.action !== 'string' || !fix.action.trim()) return null;
  const name = fix.action.split(':')[0];
  return {label_key: 'doctor.fix.' + name, ...fix};
}

export async function runFix(ctx, raw, {batch = false, details = ''} = {}) {
  const {ui, t, api, serverId: sid} = ctx;
  const fix = asFix(raw);
  if (!fix || (batch && (!fix.safe || fix.confirm || fix.manual))) throw new Error(t('doctor.fixFailed'));
  const action = fix.action;
  const id = sid + '/' + action;
  if (pending.has(id)) return false;
  const label = t(fix.label_key, fix.params, fix.label || t('doctor.fix'));
  const tr = obj => obj?.key ? t(obj.key, obj.params, obj.text || t('doctor.fixFailed')) : obj?.text || t('doctor.fixFailed');
  const post = (confirm, extra = {}) => api.post('/api/doctor/fix', {
    server_id: sid, action, confirm, params: {...(fix.params || {}), ...extra},
  });
  let modal;
  pending.add(id);
  try {
    const operation = action.split(':')[0];
    if (maintenance.has(operation)) {
      if (batch) throw new Error(t('doctor.result.maintenance'));
      const iid = ctx.store.server(sid)?.install_id;
      if (!iid) throw new Error(t('doctor.fixFailed'));
      reviewMaintenance(ctx, iid, operation === 'repair_install' ? 'validate' : 'autopilot');
      return false;
    }
    let confirmed = false;
    if (!batch && !trials.has(action) && !navigation.has(action) && !fix.manual && (!fix.safe || fix.confirm)) {
      const body = action === 'enable_rcon' ? t('doctor.result.rcon_restart') : fix.confirm_key ? t(fix.confirm_key, fix.params) : fix.confirm_text || details || t('doctor.confirmFix');
      confirmed = await ui.confirm({title: label, body, risk: 'medium'});
      if (!confirmed) return false;
    }
    let res = await post(confirmed);
    if (res?.needs_confirm && !batch) {
      let body = tr(res);
      if (res.trial?.id) {
        const plan = await api.get('/api/backups/' + encodeURIComponent(res.trial.id) + '/trial');
        const gib = n => (n / 1073741824).toFixed(1);
        body = ui.h('div', {class: 'stack gap12'}, ui.h('p', null, body),
          ui.h('strong', null, t('doctor.trialSpace', {map: plan.map, disk: gib(plan.required_bytes), ram: Math.ceil(plan.ram_mb / 1024)})),
          ui.h('p', {class: 'hint'}, t(res.trial.single ? 'doctor.trialSingle' : 'doctor.trialMany', {n: res.trial.mods})));
      }
      if (!await ui.confirm({title: label, body, risk: 'medium', confirmLabel: res.trial ? t('doctor.trialStart') : label})) return false;
      res = await post(true, {token: res.token});
    }
    if (res?.manual) {
      const steps = (res.steps || []).join(' ');
      ui.modal({title: label, body: res.steps_key ? t(res.steps_key, {}, steps) : steps});
      return false;
    }
    if (res?.ui === 'backups' && !batch) {
      if (res.backup_id) {
        try { sessionStorage.setItem('studio.restorePreview.' + sid, res.backup_id); } catch { /* Optional shortcut. */ }
      } else if (res.ok !== true) ui.toast({level: 'info', text: tr(res)});
      ctx.navigate('#/s/' + encodeURIComponent(sid) + '/backups');
      return false;
    }
    if (res?.ok !== true || res.needs_confirm) throw new Error(tr(res));
    const job = res.job || (res.job_id && {id: res.job_id});
    if (job?.id) {
      if (!batch) modal = ui.modal({title: label, body: ui.jobProgress(job)});
      const done = await ui.watchJob(job.id);
      modal?.close();
      modal = null;
      if (done.state === 'cancelled' && !batch) {
        ui.toast({level: 'info', text: t('job.cancelled')});
        return false;
      }
      if (done.state !== 'done') {
        throw new Error(done.error_key ? t(done.error_key, done.result?.params || done.params, done.error) : done.error || t('doctor.fixFailed'));
      }
      if (action === 'enable_rcon') {
        const check = await api.post('/api/doctor/fix', {server_id: sid, action: 'verify_rcon'});
        if (check?.ok !== true) throw new Error(tr(check));
      }
      if (trials.has(action)) {
        const result = done.result;
        if (!result?.key) throw new Error(t('doctor.fixFailed'));
        const body = ui.h('div', {class: 'stack gap12'}, ui.h('p', null, tr(result)));
        if (result.evidence?.length) body.append(ui.h('ol', {class: 'dc-fixlist'}, result.evidence.map(row =>
          ui.h('li', null, t(row.ready ? 'doctor.trialPassed' : 'doctor.trialFailed', {n: row.count})))));
        ui.modal({title: label, body});
        return true;
      }
    }
    if (!batch) ui.toast({level: 'success', text: (res.restart_required || res.configured) ? tr(res) : t('doctor.fixed', {title: label})});
    return true;
  } catch (e) {
    if (batch) throw e;
    ui.errorToast(e);
    return false;
  } finally {
    pending.delete(id);
    modal?.close();
  }
}
