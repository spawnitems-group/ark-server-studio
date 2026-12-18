// Central client state: /api/bootstrap once, then SSE events (runtime/job/config/metrics/…).
// Reconnects with exponential backoff; on reconnect re-fetches /api/state. Never overwrites
// anything the user is editing – pages decide what to re-render from store changes.
import {api} from './api.js';

const EVENT_TYPES = ['runtime', 'job', 'log', 'toast', 'players', 'chat', 'config', 'metrics', 'notification',
  'backup', 'schedule', 'doctor', 'mods', 'crash', 'countdown', 'settings', 'install', 'update', 'cluster', 'message'];
const METRIC_POINTS = 180;   // 15 min at 5 s

const state = {
  bootstrap: null, servers: {}, runtimes: {}, jobs: {}, installs: [], clusters: [], app: {},
  maps: [], presets: [], online: true, connected: false, reconnectIn: 0, version: '', sim: false,
  metrics: {},          // sid -> [{ts, cpu, ram_mb, players, sys_ram_used_mb, sys_ram_total_mb, sys_cpu}]
  lastEventAt: 0,
};

const subs = new Set();
const eventSubs = new Set();
let notifyQueued = false;
let es = null, backoff = 1000, reconnectTimer = null, watchdogTimer = null, lastEventId = 0, countdownTimer = null;

function notify(reason) {
  if (notifyQueued) return;
  notifyQueued = true;
  queueMicrotask(() => {
    notifyQueued = false;
    subs.forEach(fn => { try { fn(state, reason); } catch (e) { console.error('store subscriber', e); } });
  });
}

const arr = v => Array.isArray(v) ? v : (v && typeof v === 'object' ? Object.values(v) : []);

function applyServers(list) {
  const next = {};
  for (const s of arr(list)) if (s && s.id) next[s.id] = s;
  state.servers = next;
}
function applyRuntimes(list) {
  const next = {};
  for (const r of arr(list)) if (r && r.id) { next[r.id] = r; seedMetric(r); }
  state.runtimes = next;
}
function applyJobs(list) {
  const next = {};
  for (const j of arr(list)) if (j && j.id) next[j.id] = j;
  state.jobs = next;
}

function seedMetric(r) {
  if (!r || !r.id || r.state !== 'running') return;
  const m = state.metrics[r.id] || (state.metrics[r.id] = []);
  const last = m[m.length - 1];
  const now = Date.now();
  if (last && now - last.ts < 4000) { last.players = r.players ?? last.players; return; }
  if (r.cpu == null && r.ram_mb == null) return;
  m.push({ts: now, cpu: r.cpu, ram_mb: r.ram_mb, players: r.players});
  if (m.length > METRIC_POINTS) m.splice(0, m.length - METRIC_POINTS);
}

function applyBootstrap(b) {
  state.bootstrap = b || {};
  state.version = b.version || '';
  state.sim = !!b.sim;
  state.app = b.app || {};
  state.maps = arr(b.maps);
  state.presets = arr(b.presets);
  state.installs = arr(b.installs);
  state.clusters = arr(b.clusters);
  applyServers(b.servers);
  applyRuntimes(b.runtimes);
  applyJobs(b.jobs);
}

function applyState(s) {
  if (!s) return;
  if (s.runtimes) applyRuntimes(s.runtimes);
  if (s.jobs) applyJobs(s.jobs);
  if (s.installs) state.installs = arr(s.installs);
  if (s.clusters) state.clusters = arr(s.clusters);
  if (s.servers) applyServers(s.servers);
}

/** Normalise an SSE message into {id, ts, type, server_id, data}. */
function normalize(type, raw) {
  let obj;
  try { obj = JSON.parse(raw); } catch (e) { return null; }
  if (obj && typeof obj === 'object' && 'type' in obj && 'data' in obj) {
    return {id: obj.id, ts: obj.ts, type: obj.type || type, server_id: obj.server_id ?? null, data: obj.data || {}};
  }
  const data = obj || {};
  return {id: null, ts: Date.now() / 1000, type, server_id: data.server_id ?? (type === 'runtime' ? data.id : null), data};
}

let refreshTimer = null;
function scheduleRefresh(what) {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => refresh(what).catch(() => {}), 150);
}

function handleEvent(ev) {
  state.lastEventAt = Date.now();
  if (ev.id) lastEventId = ev.id;
  const d = ev.data || {};
  switch (ev.type) {
    case 'runtime': {
      const sid = d.id || ev.server_id;
      if (sid) { state.runtimes = {...state.runtimes, [sid]: d}; seedMetric(d); }
      notify('runtime');
      break;
    }
    case 'job': {
      if (d.id) state.jobs = {...state.jobs, [d.id]: d};
      // keep the embedded runtime.job in sync so pills/progress update between runtime events
      const sid = d.server_id;
      if (sid && state.runtimes[sid] && state.runtimes[sid].job && state.runtimes[sid].job.id === d.id) {
        state.runtimes = {...state.runtimes, [sid]: {...state.runtimes[sid], job: d}};
      }
      notify('job');
      break;
    }
    case 'metrics': {
      const sid = ev.server_id || d.server_id;
      if (sid) {
        const m = state.metrics[sid] || (state.metrics[sid] = []);
        const r = state.runtimes[sid];
        m.push({ts: Date.now(), cpu: d.cpu, ram_mb: d.ram_mb, players: r ? r.players : null,
          sys_ram_used_mb: d.sys_ram_used_mb, sys_ram_total_mb: d.sys_ram_total_mb, sys_cpu: d.sys_cpu});
        if (m.length > METRIC_POINTS) m.splice(0, m.length - METRIC_POINTS);
        if (r) state.runtimes = {...state.runtimes, [sid]: {...r, cpu: d.cpu ?? r.cpu, ram_mb: d.ram_mb ?? r.ram_mb}};
        state.system = {ram_used_mb: d.sys_ram_used_mb, ram_total_mb: d.sys_ram_total_mb, cpu: d.sys_cpu};
      }
      notify('metrics');
      break;
    }
    case 'config': {
      const ch = Array.isArray(d.changed) ? d.changed : [];
      scheduleRefresh(ch);
      break;
    }
    case 'players': {
      const sid = ev.server_id;
      if (sid && state.runtimes[sid] && Array.isArray(d.players)) {
        state.runtimes = {...state.runtimes, [sid]: {...state.runtimes[sid], players: d.players.length, player_list: d.players}};
        notify('players');
      }
      break;
    }
    default: break;
  }
  eventSubs.forEach(fn => { try { fn(ev); } catch (e) { console.error('event subscriber', e); } });
}

function setOnline(on) {
  if (state.online === on) return;
  state.online = on;
  notify('online');
}

function connect() {
  clearTimeout(reconnectTimer);
  if (es) { try { es.close(); } catch (e) { /* ignore */ } es = null; }
  let opened = false;
  try {
    es = new EventSource(api.eventsUrl(lastEventId));
  } catch (e) { scheduleReconnect(); return; }
  es.onopen = () => {
    opened = true; backoff = 1000; state.connected = true; state.lastEventAt = Date.now();
    const wasOffline = !state.online;
    setOnline(true);
    if (wasOffline) refresh().catch(() => {});
  };
  es.onerror = () => {
    state.connected = false;
    if (es && es.readyState === 2 /* CLOSED */ || !opened) { scheduleReconnect(); return; }
    // EventSource retries itself; verify the manager is still alive
    api.get('/api/ping', {timeout: 4000}).then(() => {}, () => scheduleReconnect());
  };
  for (const type of EVENT_TYPES) {
    es.addEventListener(type, m => {
      if (m.lastEventId) lastEventId = Number(m.lastEventId) || lastEventId;
      const ev = normalize(type, m.data);
      if (ev) handleEvent(ev);
    });
  }
}

function scheduleReconnect() {
  if (es) { try { es.close(); } catch (e) { /* ignore */ } es = null; }
  state.connected = false;
  clearTimeout(reconnectTimer);
  clearInterval(countdownTimer);
  const wait = backoff;
  backoff = Math.min(backoff * 2, 15000);
  state.reconnectIn = Math.round(wait / 1000);
  // Only flag offline after the manager also fails a ping
  api.get('/api/ping', {timeout: 3000}).then(() => { /* alive: SSE glitch */ }, () => setOnline(false));
  countdownTimer = setInterval(() => { state.reconnectIn = Math.max(0, state.reconnectIn - 1); if (!state.online) notify('reconnect'); }, 1000);
  reconnectTimer = setTimeout(async () => {
    clearInterval(countdownTimer);
    try {
      await api.get('/api/ping', {timeout: 4000});
      await refresh();
      setOnline(true);
      connect();
    } catch (e) { scheduleReconnect(); }
  }, wait);
}

function startWatchdog() {
  clearInterval(watchdogTimer);
  // Server sends a heartbeat comment every 15 s; comments don't fire events, so ping if silent for a while
  watchdogTimer = setInterval(() => {
    if (!state.online) return;
    if (Date.now() - state.lastEventAt > 40000) {
      api.get('/api/ping', {timeout: 4000}).then(() => { state.lastEventAt = Date.now(); }, () => scheduleReconnect());
    }
  }, 20000);
}

/** Load /api/bootstrap and open the event stream. Throws ApiError if the manager is unreachable. */
export async function init() {
  const b = await api.get('/api/bootstrap', {timeout: 20000});
  applyBootstrap(b);
  notify('bootstrap');
  connect();
  startWatchdog();
  return state;
}

/** Re-fetch state pieces; `what` = list of changed sections from a config event (or undefined = all). */
export async function refresh(what) {
  const all = !what || !what.length;
  const tasks = [];
  tasks.push(api.get('/api/state').then(applyState).catch(e => { throw e; }));
  if (all || what.includes('servers')) tasks.push(api.get('/api/servers').then(s => applyServers(s && s.servers ? s.servers : s)).catch(() => {}));
  if (all || what.includes('app')) tasks.push(api.get('/api/app').then(a => { if (a && typeof a === 'object') state.app = a.app || a; }).catch(() => {}));
  await Promise.all(tasks);
  notify('refresh');
  return state;
}

export async function reloadBootstrap() {
  const b = await api.get('/api/bootstrap');
  applyBootstrap(b);
  notify('bootstrap');
  return state;
}

export const store = {
  state,
  init, refresh, reloadBootstrap,
  subscribe(fn) { subs.add(fn); return () => subs.delete(fn); },
  /** subscribe to every SSE event (normalized {type, server_id, data}) */
  onEvent(fn) { eventSubs.add(fn); return () => eventSubs.delete(fn); },
  runtime: sid => state.runtimes[sid] || null,
  server: sid => state.servers[sid] || null,
  job: jid => state.jobs[jid] || null,
  install: iid => state.installs.find(i => i.id === iid) || null,
  cluster: cid => state.clusters.find(c => c.id === cid) || null,
  map: mid => state.maps.find(m => m.id === mid || m.map_name === mid) || null,
  serverList: () => Object.values(state.servers).sort((a, b) => (a.order ?? 0) - (b.order ?? 0) || String(a.name).localeCompare(String(b.name))),
  activeJobs: sid => Object.values(state.jobs).filter(j => (j.state === 'running' || j.state === 'queued') && (!sid || j.server_id === sid)),
  metrics: sid => state.metrics[sid] || [],
  /** locally merge (optimistic) updates, e.g. after PATCH responses */
  patchServer(sid, patch) { if (state.servers[sid]) { state.servers = {...state.servers, [sid]: {...state.servers[sid], ...patch}}; notify('servers'); } },
  setApp(patch) { state.app = {...state.app, ...patch}; notify('app'); },
  upsertJob(job) { if (job && job.id) { state.jobs = {...state.jobs, [job.id]: job}; notify('job'); } },
  /** inject an event locally (used by tests and optimistic flows) */
  _emit: handleEvent,
  notify,
};
export default store;
