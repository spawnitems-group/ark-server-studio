// Shared server actions with the safety model from 10-ux.md §7 (Tier 2 = modal with safe preselection).
import {inviteMessage} from './join.js';
import {api} from './api.js';
import {store} from './store.js';
import {t} from './i18n.js';
import {ui, h} from './ui.js';
import {fmt} from './format.js';
import {DAMAGE_SETTING_ID} from './brand.js';

const enc = encodeURIComponent;

async function act(sid, action, body = {}) {
  const r = await api.post(`/api/servers/${enc(sid)}/actions/${action}`, body);
  const job = r && (r.job || (r.id && r.kind ? r : null));
  if (job) store.upsertJob(job);
  return job;
}

export async function start(sid) {
  try {
    await act(sid, 'start', {reason: 'user'});
    ui.toast({level: 'info', title: t('action.starting_title'), text: t('action.starting_text')});
  } catch (e) { ui.errorToast(e); }
}

/** countdown chooser body used by restart/stop modals; returns {el, value()} */
function countdownChooser(players, verb) {
  const opts = [
    {value: 0, title: t('action.cd.now'), desc: players ? t('action.cd.now_desc_players', {count: players}) : t('action.cd.now_desc')},
    {value: 5, title: t('action.cd.min', {n: 5}), desc: t('action.cd.min_desc', {n: 5})},
    {value: 15, title: t('action.cd.min', {n: 15}), desc: t('action.cd.min_desc', {n: 15})},
  ];
  let val = players > 0 ? 5 : 0;
  const el = ui.choices({options: opts, value: val, onChange: v => { val = v; }, ariaLabel: t('action.cd.label', {verb})});
  return {el, value: () => val};
}

export async function restart(sid) {
  const rt = store.runtime(sid) || {};
  if (rt.state !== 'running') {
    try { await act(sid, 'restart', {countdown_min: 0}); } catch (e) { ui.errorToast(e); }
    return;
  }
  const players = rt.players || 0;
  const ch = countdownChooser(players, t('action.restart'));
  let chosen = null;
  ui.modal({
    title: t('action.restart_title'), icon: 'restart', tone: 'warn',
    subtitle: players ? t('action.players_online', {count: players}) : t('action.nobody_online'),
    body: [ch.el, h('p', {class: 'hint mt12'}, t('action.restart_saves'))],
    actions: [
      {label: t('common.cancel'), variant: 'ghost'},
      {label: t('action.restart_go'), variant: 'primary', icon: 'restart', onClick: async () => {
        chosen = ch.value();
        await act(sid, 'restart', {countdown_min: chosen, reason: 'user'});
        ui.toast({level: 'info', text: chosen ? t('action.restart_scheduled', {n: chosen}) : t('action.restarting')});
        return true;
      }},
    ],
  });
}

export function transitionHint(rt, jobs) {
  if (rt.state === 'stopping' && (rt.phase === 'waiting_ready_stop' ||
      jobs.some(j => j.step === 'job.step.waiting_ready_stop'))) return t('job.step.waiting_ready_stop');
  if (!['starting', 'restarting'].includes(rt.state)) return '';
  const job = jobs.find(j => j.reason === 'watchdog' || j.params?.reason === 'watchdog');
  const cause = rt.watchdog?.restart_reason || job?.params?.restart_reason;
  if (!job && !cause && rt.reason !== 'watchdog') return '';
  return t('action.watchdog_restart') + (cause ? ' · ' + t(cause, {}, cause) : '');
}

export function transitionButtons(sid, rt, size) {
  const hint = transitionHint(rt, store.activeJobs(sid));
  const loading = rt.state === 'starting';
  const label = loading ? t('action.loading_world') :
    rt.state === 'restarting' ? t('action.restarting') : hint ? t('action.queued_stop') : t('action.saving_world');
  const buttons = [ui.button({label, icon: 'loader', variant: 'secondary', size, disabled: true,
    ariaLabel: label, title: hint || (loading ? t('action.loading_world_hint') : label)})];
  if (rt.state !== 'stopping') buttons.push(ui.button({label: t('action.stop'), title: t('action.stop'),
    ariaLabel: t('action.stop'), icon: 'stop', variant: 'danger-outline', size, onClick: () => stop(sid)}));
  return buttons;
}

export async function stop(sid) {
  const state = store.runtime(sid)?.state;
  if (state === 'stopping') return;
  if (state === 'starting' || state === 'restarting') {
    if (!await ui.confirm({title: t('action.stop_title'), body: t('action.defer_stop'),
        confirmLabel: t('action.stop'), risk: 'medium'})) return;
    if (store.runtime(sid)?.state !== state) return stop(sid);
    try {
      await act(sid, 'stop', {countdown_min: 0, reason: 'user'});
      ui.toast({level: 'info', text: t('action.stop_requested')});
    } catch (e) { ui.errorToast(e); }
    return;
  }
  const rt = store.runtime(sid) || {};
  const players = rt.players || 0;
  const ch = countdownChooser(players, t('action.stop'));
  ui.modal({
    title: t('action.stop_title'), icon: 'stop', tone: 'warn',
    subtitle: players ? t('action.players_online', {count: players}) : t('action.nobody_online'),
    body: [ch.el, h('p', {class: 'hint mt12'}, t('action.stop_saves'))],
    actions: [
      {label: t('common.cancel'), variant: 'ghost'},
      {label: t('action.stop_go'), variant: 'danger', icon: 'stop', onClick: async () => {
        const cd = ch.value();
        await act(sid, 'stop', {countdown_min: cd, reason: 'user'});
        ui.toast({level: 'info', text: cd ? t('action.stop_scheduled', {n: cd}) : t('action.stopping')});
        return true;
      }},
    ],
  });
}

export async function kill(sid) {
  const ok = await ui.confirm({title: t('action.kill_title'), body: t('action.kill_body'), risk: 'high',
    checkbox: t('action.kill_ack'), confirmLabel: t('action.kill_go')});
  if (!ok) return;
  try { await act(sid, 'kill'); } catch (e) { ui.errorToast(e); }
}

export async function saveWorld(sid) {
  try { await act(sid, 'save'); ui.toast({level: 'success', text: t('action.saved')}); } catch (e) { ui.errorToast(e); }
}

export async function cancelCountdown(sid) {
  try { await act(sid, 'cancel_countdown'); ui.toast({level: 'success', text: t('action.countdown_cancelled')}); } catch (e) { ui.errorToast(e); }
}

export async function backupNow(sid) {
  try {
    const r = await api.post(`/api/servers/${enc(sid)}/backups`, {kind: 'manual'});
    if (r && r.job) store.upsertJob(r.job);
    ui.toast({level: 'info', text: t('action.backup_started')});
  } catch (e) { ui.errorToast(e); }
}

export async function installServer(iid) {
  try {
    const r = await api.post(`/api/installs/${enc(iid)}/actions/install`, {});
    if (r && r.job) store.upsertJob(r.job);
    return r && r.job;
  } catch (e) { ui.errorToast(e); return null; }
}

/** Build a ready-to-paste invite text (Discord/WhatsApp). */
export async function inviteText(sid) {
  const server = store.server(sid);
  if (!server) throw new Error(t('dash.gone'));
  return inviteMessage(server, t);
}

export async function copyInvite(sid) {
  try { await ui.copyText(await inviteText(sid)); } catch (e) { ui.errorToast(e); }
}

export async function copyGamePassword(sid) {
  try {
    const {server_password: pw} = await api.get(`/api/servers/${enc(sid)}/game-password`);
    if (!pw) return ui.toast({level: 'warning', text: t('join.noPassword')});
    await ui.copyText(pw);
  } catch (e) { ui.errorToast(e); }
}

/** Change single catalog settings immediately (Tier 1: do it, toast with Undo). */
export async function quickSetting(sid, id, value, {label} = {}) {
  let before;
  try {
    const cur = await api.get(`/api/servers/${enc(sid)}/settings`);
    before = cur && cur.values ? cur.values[id] : undefined;
    const r = await api.put(`/api/servers/${enc(sid)}/settings`, {values: {[id]: value}, reset: []});
    const rt = store.runtime(sid);
    const running = rt && ['running', 'starting'].includes(rt.state);
    ui.toast({level: 'success', title: label ? `${label}: ${value === true ? t('common.on') : value === false ? t('common.off') : value}` : t('settings.saved'),
      text: running || (r && r.restart_required) ? t('settings.applies_next_restart') : t('settings.applies_next_start'),
      action: before === undefined ? null : {label: t('common.undo'), onClick: async () => {
        try { await api.put(`/api/servers/${enc(sid)}/settings`, {values: {[id]: before}, reset: []}); ui.toast({level: 'info', text: t('common.undone')}); }
        catch (e) { ui.errorToast(e); }
      }}});
    window.dispatchEvent(new CustomEvent('asm:settings-changed', {detail: {sid, id, value}}));
    return true;
  } catch (e) { ui.errorToast(e); return false; }
}

export async function damageNumbers(sid, on) { return quickSetting(sid, DAMAGE_SETTING_ID, !!on, {label: t('fun.damage.title')}); }

export async function getDamageNumbers(sid) {
  try { const r = await api.get(`/api/servers/${enc(sid)}/settings`); return !!(r && r.values && r.values[DAMAGE_SETTING_ID]); }
  catch (e) { return null; }
}

export function uptime(rt) {
  const since = rt && (rt.online_at || rt.started_at);
  if (!since) return null;
  return fmt.duration(Date.now() / 1000 - (since > 1e12 ? since / 1000 : since));
}
