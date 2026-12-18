// Shared helpers for the FRONTEND-B pages (players, console, backups, schedules, logs, doctor,
// notifications, cluster, appsettings). Uses only the documented ctx/ui contract plus plain DOM.
// Never uses innerHTML with data.
import { fmt } from '../format.js';

let cssInjected = false;
/** Load the page-specific stylesheet once (css/pages_b.css, next to the core app.css). */
export function ensureCss() {
  if (cssInjected) return;
  cssInjected = true;
  if (document.querySelector('link[data-pages-b]')) return;
  const l = document.createElement('link');
  l.rel = 'stylesheet';
  l.href = new URL('../../css/pages_b.css', import.meta.url).href;
  l.setAttribute('data-pages-b', '1');
  document.head.appendChild(l);
}

/** Translate `key`; if the key is missing fall back to `fallback` (e.g. English text sent by the API). */
export function tx(t, key, params, fallback) {
  if (!key) return fallback == null ? '' : String(fallback);
  const s = t(key, params || {});
  if (s && s !== key) return s;
  if (fallback != null && fallback !== '') return String(fallback);
  return s || key;
}

export const forMe = (ev, ctx) => !ev.server_id || !ctx.serverId || ev.server_id === ctx.serverId;

export function rt(ctx) {
  try { return (ctx.serverId && ctx.store.runtime(ctx.serverId)) || null; } catch { return null; }
}
export function srv(ctx) {
  try { return (ctx.serverId && ctx.store.server(ctx.serverId)) || null; } catch { return null; }
}
export const isRunning = (r) => !!r && r.state === 'running';
export const rconReady = (r) => !!r && r.state === 'running' && r.rcon_ok !== false && r.phase !== 'loading_map' && r.phase !== 'waiting_rcon';

/** Page heading block like the mockup: h2 + lead text + right-aligned actions. */
export function pageHead(ui, title, text, actions) {
  const acts = (actions || []).filter(Boolean);
  return ui.h('div', { class: 'page-head' },
    ui.h('div', { class: 'ph-text' }, ui.h('h2', { text: title }), text ? ui.h('p', { text }) : null),
    acts.length ? ui.h('div', { class: 'actions' }, acts) : null);
}

/** Inline banner (info|ok|warn|danger) – icon + title + text + actions. */
export function banner(ui, { tone = 'info', icon, title, text, actions, children, role } = {}) {
  const ico = icon || { info: 'info', ok: 'check', warn: 'alert', danger: 'octagon' }[tone] || 'info';
  const acts = (actions || []).filter(Boolean);
  return ui.h('div', { class: 'banner ' + tone, role: role || (tone === 'danger' ? 'alert' : null) },
    ui.icon(ico),
    ui.h('div', { class: 'b-body' },
      title ? ui.h('div', { class: 't', text: title }) : null,
      text ? ui.h('div', { class: 'b-text', text }) : null,
      children || null),
    acts.length ? ui.h('div', { class: 'actions' }, acts) : null);
}

/** Stat tile: label with icon, value + unit, one-line detail. */
export function stat(ui, { icon, label, value, unit, detail, tone }) {
  return ui.h('div', { class: 'card stat' + (tone ? ' stat-' + tone : '') },
    ui.h('div', { class: 'l' }, icon ? ui.icon(icon, { size: 'sm' }) : null, ui.h('span', { text: label })),
    ui.h('div', { class: 'v' }, ui.h('span', { text: value == null ? '—' : String(value) }), unit ? ui.h('small', { text: unit }) : null),
    detail ? ui.h('div', { class: 'd', text: detail }) : null);
}

/** Simple card built with mockup classes (when we need more control than ui.card). */
export function card(ui, { title, right, body, cls, footer, id, headCls }) {
  return ui.h('section', { class: 'card ' + (cls || ''), id: id || null, 'aria-label': title || null },
    title || right ? ui.h('div', { class: 'card-h ' + (headCls || '') }, title ? ui.h('h3', { text: title }) : null,
      right ? ui.h('div', { class: 'r' }, right) : null) : null,
    body ? ui.h('div', { class: 'card-b' }, body) : null,
    footer ? ui.h('div', { class: 'card-f' }, footer) : null);
}

/** A labelled switch row (title + hint on the left, switch on the right). */
export function switchRow(ui, { title, hint, checked, onChange, disabled, extra }) {
  const sw = ui.switch({ checked: !!checked, onChange, label: title });
  if (disabled) { const b = sw.matches && sw.matches('button') ? sw : sw.querySelector && sw.querySelector('button,[role=switch]'); if (b) b.disabled = true; }
  return ui.h('div', { class: 'sw-row' },
    ui.h('div', { class: 'sw-text' }, ui.h('div', { class: 'sw-t', text: title }), hint ? ui.h('div', { class: 'hint', text: hint }) : null),
    extra || null, sw);
}

/** Run an async action while a button shows busy state. Errors → localized toast. */
export async function busy(ctx, btn, fn) {
  const set = (v) => {
    if (!btn) return;
    if (btn.setBusy) btn.setBusy(v);
    else { btn.disabled = v; if (v) btn.setAttribute('aria-busy', 'true'); else btn.removeAttribute('aria-busy'); }
  };
  set(true);
  try { return await fn(); }
  catch (e) { ctx.ui.errorToast(e); return undefined; }
  finally { set(false); }
}

/** Formatting: delegate to the core format.js (locale-aware, epoch s or ms). */
export { fmt };
export const nf = (lang, v, digits = 0) => fmt.number(v, digits);
export const bytes = (lang, n) => fmt.bytes(n);
export const toDate = (ts) => { const ms = fmt.toMs(ts); return ms == null ? null : new Date(ms); };
export const dateTime = (lang, ts) => fmt.dateTime(ts);
export const timeOf = (lang, ts) => fmt.time(ts);
export const when = (ts) => fmt.when(ts);
export const duration = (t, secs) => fmt.duration(secs);
export const rel = (ctx, ts) => fmt.relTime(ts);
/** hh:mm:ss countdown text (always with hours, for stable width). */
export function clock(secs) {
  secs = Math.max(0, Math.floor(secs));
  const h = Math.floor(secs / 3600), m = Math.floor((secs % 3600) / 60), s = secs % 60;
  return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0');
}

const AVC = ['#67E8F9', '#FCD34D', '#86EFAC', '#FCA5A5', '#C4B5FD', '#FDBA74', '#93C5FD', '#F9A8D4'];
export function avatar(ui, name) {
  const n = String(name || '?');
  let hsh = 0; for (const ch of n) hsh = (hsh * 31 + ch.charCodeAt(0)) >>> 0;
  const el = ui.h('span', { class: 'avatar', 'aria-hidden': 'true', text: (n.trim()[0] || '?').toUpperCase() });
  el.style.background = AVC[hsh % AVC.length];
  return el;
}
export function shortId(id) {
  const s = String(id || '');
  return s.length > 14 ? s.slice(0, 6) + '…' + s.slice(-4) : s;
}

/** Download a token-protected GET endpoint as a file. */
export function download(ctx, path, name) {
  return ctx.api.download(path, name);
}

export async function copyText(ctx, text, okKey = 'b.copied') {
  try {
    if (navigator.clipboard && window.isSecureContext !== false) await navigator.clipboard.writeText(text);
    else throw new Error('no clipboard');
  } catch {
    const ta = document.createElement('textarea');
    ta.value = text; ta.setAttribute('readonly', ''); ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); } catch { /* ignore */ }
    ta.remove();
  }
  ctx.ui.toast({ level: 'success', text: ctx.t(okKey) });
}

/** Extract a job id from an action response ({job:{id}} | {job_id} | {id, kind}). */
export function jobOf(res) {
  if (!res) return null;
  if (res.job && typeof res.job === 'object') return res.job;
  if (res.job_id) return { id: res.job_id };
  if (res.id && res.kind && res.state) return res;
  return null;
}
/** Active jobs of a kind for this server (from the store). */
export function activeJobs(ctx, kinds) {
  const jobs = (ctx.store.state && ctx.store.state.jobs) || {};
  const list = Array.isArray(jobs) ? jobs : Object.values(jobs);
  return list.filter((j) => j && (!kinds || kinds.includes(j.kind)) && (!ctx.serverId || !j.server_id || j.server_id === ctx.serverId)
    && (j.state === 'queued' || j.state === 'running'));
}

/** Debounce. */
export function debounce(fn, ms) {
  let tm = null;
  const d = (...a) => { clearTimeout(tm); tm = setTimeout(() => fn(...a), ms); };
  d.cancel = () => clearTimeout(tm);
  return d;
}

/** Replace children of el. */
export function fill(el, ...nodes) {
  while (el.firstChild) el.removeChild(el.firstChild);
  for (const n of nodes.flat()) if (n != null) el.appendChild(typeof n === 'string' ? document.createTextNode(n) : n);
  return el;
}

/** Text with case-insensitive highlight of q using <mark>. */
export function highlight(ui, text, q) {
  const s = String(text);
  if (!q) return [s];
  const out = []; const lo = s.toLowerCase(); const ql = q.toLowerCase();
  let i = 0;
  while (i <= s.length) {
    const j = lo.indexOf(ql, i);
    if (j < 0) { out.push(s.slice(i)); break; }
    if (j > i) out.push(s.slice(i, j));
    out.push(ui.h('mark', { text: s.slice(j, j + q.length) }));
    i = j + q.length;
  }
  return out;
}

/** Normalize list payloads: array | {items|<key>:[...]} */
export function listOf(res, ...keys) {
  if (Array.isArray(res)) return res;
  if (!res || typeof res !== 'object') return [];
  for (const k of [...keys, 'items', 'list', 'data']) if (Array.isArray(res[k])) return res[k];
  return [];
}

/** Small loading skeleton shaped like rows. */
export function skeleton(ui, rows = 4, h = 44) {
  const wrap = ui.h('div', { class: 'skel-list', 'aria-busy': 'true', 'aria-live': 'polite' });
  for (let i = 0; i < rows; i++) { const s = ui.h('div', { class: 'skel' }); s.style.height = h + 'px'; wrap.appendChild(s); }
  return wrap;
}

/** Wrapper for a page: adds the root class and handles a mount-safe render with error card. */
export function pageRoot(el, id) {
  ensureCss();
  el.classList.add('pg-b', 'pg-' + id);
  return el;
}

/** Ticker that calls fn every ms while mounted. */
export function ticker(fn, ms = 1000) {
  const h = setInterval(fn, ms);
  return () => clearInterval(h);
}

/** Build a labelled form field with our own control (falls back if ui.field missing). */
export function field(ui, { label, help, error, input, id }) {
  return ui.field({ label, help, error, input, id });
}

/** Native checkbox row (accessible). */
export function checkRow(ui, { label, hint, checked, onChange, badge, disabled }) {
  const id = 'cb-' + Math.random().toString(36).slice(2, 9);
  const cb = ui.h('input', { type: 'checkbox', id, class: 'cb' });
  cb.checked = !!checked; if (disabled) cb.disabled = true;
  cb.addEventListener('change', () => onChange && onChange(cb.checked));
  return ui.h('div', { class: 'cb-row' }, cb,
    ui.h('label', { for: id }, ui.h('span', { class: 'cb-l', text: label }), badge || null,
      hint ? ui.h('span', { class: 'hint cb-h', text: hint }) : null));
}

/** Map id → display name using bootstrap maps. */
export function mapName(ctx, id) {
  const maps = (ctx.store.state && (ctx.store.state.maps || (ctx.store.state.bootstrap && ctx.store.state.bootstrap.maps))) || [];
  const list = Array.isArray(maps) ? maps : Object.values(maps);
  const m = list.find((x) => x && (x.id === id || x.map_name === id));
  if (!m) return String(id || '').replace(/_WP$/, '').replace(/([a-z])([A-Z])/g, '$1 $2');
  const n = m.name;
  if (n && typeof n === 'object') return n[ctx.lang] || n.en || id;
  return m['name_' + ctx.lang] || m.name_en || n || id;
}

/** All servers as array. */
export function serversList(ctx) {
  const s = (ctx.store.state && ctx.store.state.servers) || {};
  return (Array.isArray(s) ? s : Object.values(s)).filter(Boolean).sort((a, b) => (a.order || 0) - (b.order || 0));
}

/**
 * Table with mockup classes. columns: [{key, label, render?(row), align:'right'|'center', cls:'hide-m'|..., srLabel?:bool}]
 * empty: {icon, title, text, action} shown via ui.empty when rows is empty.
 */
export function table(ui, { columns, rows, empty, cls, caption, rowCls }) {
  if (!rows || !rows.length) return empty ? ui.h('div', { class: 'tbl-empty' }, ui.empty(empty)) : ui.h('div');
  const thead = ui.h('thead', null, ui.h('tr', null, columns.map((c) => {
    const th = ui.h('th', { scope: 'col', class: [c.cls, c.align === 'right' ? 'num-col' : '', c.act ? 'act' : ''].filter(Boolean).join(' ') || null });
    if (c.srLabel) th.appendChild(ui.h('span', { class: 'sr-only', text: c.label })); else th.textContent = c.label || '';
    if (c.width) th.style.width = c.width;
    return th;
  })));
  const tbody = ui.h('tbody', null, rows.map((r) => ui.h('tr', { class: rowCls ? rowCls(r) || null : null }, columns.map((c) => {
    const v = c.render ? c.render(r) : r[c.key];
    return ui.h('td', { class: [c.cls, c.align === 'right' ? 'num-col' : '', c.act ? 'act' : ''].filter(Boolean).join(' ') || null },
      v == null || v === '' ? '—' : (typeof v === 'object' ? v : String(v)));
  }))));
  return ui.h('div', { class: 'tbl-wrap' }, ui.h('table', { class: 'table ' + (cls || '') }, caption ? ui.h('caption', { class: 'sr-only', text: caption }) : null, thead, tbody));
}
