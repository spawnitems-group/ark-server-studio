// i18n: flat key dictionaries per language, loaded from web/i18n/<lang>/<namespace>.json.
// Nested JSON objects are flattened ("nav": {"dashboard": ".."} → "nav.dashboard").
// Fallback chain: current language → English → caller-supplied fallback text → key.

export const NAMESPACES = ['core', 'dashboard', 'setup', 'settings', 'mods', 'updates', 'servers',
  'players', 'console', 'backups', 'schedules', 'logs', 'doctor', 'notifications', 'cluster', 'appsettings', 'backend_b', 'trial', 'fleet'];

const dicts = {de: {}, en: {}};
let current = 'en';
const listeners = new Set();
const missing = new Set();

export function detectLang(pref) {
  if (pref === 'de' || pref === 'en') return pref;
  const langs = navigator.languages && navigator.languages.length ? navigator.languages : [navigator.language || 'en'];
  return String(langs[0] || 'en').toLowerCase().startsWith('de') ? 'de' : 'en';
}

function flatten(obj, prefix, out) {
  for (const k of Object.keys(obj || {})) {
    const v = obj[k];
    const key = prefix ? prefix + '.' + k : k;
    if (v && typeof v === 'object' && !Array.isArray(v)) flatten(v, key, out);
    else out[key] = String(v);
  }
  return out;
}

async function loadLang(lang) {
  if (dicts[lang] && dicts[lang].__loaded) return;
  let complete = true;
  const parts = await Promise.all(NAMESPACES.map(async ns => {
    try {
      const r = await fetch(`i18n/${lang}/${ns}.json`, {cache: 'no-cache'});
      if (!r.ok) { complete = false; return {}; }
      return await r.json();
    } catch (e) { complete = false; return {}; }
  }));
  const d = {...dicts[lang]};
  for (const p of parts) flatten(p, '', d);
  if (complete) d.__loaded = '1';
  dicts[lang] = d;
}

export async function setLang(lang) {
  lang = lang === 'de' ? 'de' : 'en';
  await Promise.all([...new Set(['en', lang])].map(loadLang));
  current = lang;
  document.documentElement.lang = lang;
  try { localStorage.setItem('asm.lang', lang); } catch (e) { /* private mode */ }
  listeners.forEach(fn => { try { fn(lang); } catch (e) { console.error(e); } });
}

export function lang() { return current; }
export function locale() { return current === 'de' ? 'de-DE' : 'en-US'; }
export function onLangChange(fn) { listeners.add(fn); return () => listeners.delete(fn); }
export function has(key) { return !!(dicts[current][key] || dicts.en[key]); }

function lookup(key) {
  if (key == null) return undefined;
  const d = dicts[current];
  if (d[key] != null) return d[key];
  if (dicts.en[key] != null) return dicts.en[key];
  return undefined;
}

function fmtParam(v) {
  if (typeof v === 'number' && isFinite(v)) {
    return new Intl.NumberFormat(locale(), {maximumFractionDigits: Math.abs(v) < 1 ? 4 : 2, useGrouping: !Number.isInteger(v) || Math.abs(v) >= 100000}).format(v);
  }
  return v == null ? '' : String(v);
}

/**
 * t(key, params?, fallback?) → localized string.
 * Plurals: when params.count is set, tries key.zero (count 0), key.one/key.other (Intl.PluralRules).
 * Interpolation: {name} → params.name (numbers localized).
 */
export function t(key, params, fallback) {
  let s;
  if (params && typeof params.count === 'number') {
    if (params.count === 0) s = lookup(key + '.zero');
    if (s == null) {
      const cat = new Intl.PluralRules(locale()).select(params.count);
      s = lookup(key + '.' + cat);
      if (s == null) s = lookup(key + '.other');
    }
  }
  if (s == null) s = lookup(key);
  if (s == null) {
    if (fallback != null) s = String(fallback);
    else if (params && params._text) s = String(params._text);
    else {
      if (key && !missing.has(key)) { missing.add(key); if (window.ASM_DEBUG_I18N) console.warn('i18n missing', key); }
      s = key == null ? '' : String(key);
    }
  }
  if (params) s = s.replace(/\{(\w+)\}/g, (m, p) => (p in params ? fmtParam(params[p]) : m));
  return s;
}

/** Localize a {key, text, params} triple as sent by the backend (toast, warnings, job messages). */
export function tk(obj) {
  if (!obj) return '';
  if (typeof obj === 'string') return t(obj);
  return t(obj.key || obj.title_key || obj.message_key, obj.params || {}, obj.text || obj.message || obj.key || '');
}

export function missingKeys() { return [...missing]; }
