// Locale-aware formatting helpers (Intl). Timestamps may be epoch seconds (backend) or milliseconds.
import {lang, locale, t} from './i18n.js';

const toMs = ts => {
  if (ts == null || ts === '') return null;
  if (typeof ts === 'string') { const d = Date.parse(ts); return isNaN(d) ? null : d; }
  return ts > 1e12 ? ts : ts * 1000;
};

export function number(n, digits = 2) {
  if (n == null || n === '' || isNaN(n)) return '–';
  return new Intl.NumberFormat(locale(), {maximumFractionDigits: digits}).format(n);
}

export function bytes(n) {
  if (n == null || isNaN(n)) return '–';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0; let v = Number(n);
  while (Math.abs(v) >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return number(v, v >= 100 || i === 0 ? 0 : 1) + ' ' + u[i];
}

export function mb(n) { return n == null ? '–' : (n >= 1024 ? number(n / 1024, 1) + ' GB' : number(n, 0) + ' MB'); }

export function percent(n, digits = 0) {
  if (n == null || isNaN(n)) return '–';
  return new Intl.NumberFormat(locale(), {maximumFractionDigits: digits}).format(n) + ' %';
}

/** duration(seconds) → "2 h 13 min" / "2 Std. 13 Min." (two largest units). */
export function duration(sec, {short = false} = {}) {
  if (sec == null || isNaN(sec)) return '–';
  sec = Math.max(0, Math.round(sec));
  const de = lang() === 'de';
  const U = de ? {d: 'Tg.', h: 'Std.', m: 'Min.', s: 'Sek.'} : {d: 'd', h: 'h', m: 'min', s: 's'};
  const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  const parts = [];
  if (d) parts.push(`${d} ${U.d}`);
  if (h) parts.push(`${h} ${U.h}`);
  if (m && parts.length < 2) parts.push(`${m} ${U.m}`);
  if (!d && !h && (s || !m) && parts.length < 2) parts.push(`${s} ${U.s}`);
  return (short ? parts.slice(0, 1) : parts.slice(0, 2)).join(' ');
}

/** clock(seconds) → "04:59" or "1:02:03" for countdowns. */
export function clock(sec) {
  if (sec == null || isNaN(sec)) return '–';
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  const p = v => String(v).padStart(2, '0');
  return h ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
}

export function relTime(ts) {
  const ms = toMs(ts);
  if (ms == null) return '–';
  const diff = (ms - Date.now()) / 1000;
  const abs = Math.abs(diff);
  const rtf = new Intl.RelativeTimeFormat(locale(), {numeric: 'auto'});
  if (abs < 45) return diff <= 0 ? t('time.just_now', null, lang() === 'de' ? 'gerade eben' : 'just now') : rtf.format(Math.round(diff), 'second');
  if (abs < 3600) return rtf.format(Math.round(diff / 60), 'minute');
  if (abs < 86400) return rtf.format(Math.round(diff / 3600), 'hour');
  if (abs < 86400 * 30) return rtf.format(Math.round(diff / 86400), 'day');
  return date(ts);
}

export function dateTime(ts) {
  const ms = toMs(ts); if (ms == null) return '–';
  return new Intl.DateTimeFormat(locale(), {dateStyle: 'medium', timeStyle: 'short'}).format(new Date(ms));
}
export function date(ts) {
  const ms = toMs(ts); if (ms == null) return '–';
  return new Intl.DateTimeFormat(locale(), {dateStyle: 'medium'}).format(new Date(ms));
}
export function time(ts) {
  const ms = toMs(ts); if (ms == null) return '–';
  return new Intl.DateTimeFormat(locale(), {hour: '2-digit', minute: '2-digit', hour12: false}).format(new Date(ms));
}
/** "today 04:00" / "tomorrow 04:00" / "Mon 04:00" */
export function when(ts) {
  const ms = toMs(ts); if (ms == null) return '–';
  const d = new Date(ms); const now = new Date();
  const day = x => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const delta = Math.round((day(d) - day(now)) / 86400000);
  const tm = time(ms);
  if (delta === 0) return t('time.today_at', {time: tm}, (lang() === 'de' ? 'heute ' : 'today ') + tm);
  if (delta === 1) return t('time.tomorrow_at', {time: tm}, (lang() === 'de' ? 'morgen ' : 'tomorrow ') + tm);
  if (delta > 1 && delta < 7) return new Intl.DateTimeFormat(locale(), {weekday: 'short'}).format(d) + ' ' + tm;
  return dateTime(ms);
}

/** Parse a user-typed number accepting both "," and "." as decimal separator. Returns NaN if invalid. */
export function parseNumber(str) {
  if (typeof str === 'number') return str;
  let s = String(str ?? '').trim().replace(/\s| /g, '');
  if (!s) return NaN;
  if (s.includes(',') && s.includes('.')) {
    // "1.234,5" (de) or "1,234.5" (en): the last separator is the decimal one
    if (s.lastIndexOf(',') > s.lastIndexOf('.')) s = s.replace(/\./g, '').replace(',', '.');
    else s = s.replace(/,/g, '');
  } else s = s.replace(',', '.');
  if (!/^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(s)) return NaN;
  return Number(s);
}

/** Format a number for an input field in the current locale without grouping. */
export function inputNumber(n) {
  if (n == null || n === '' || isNaN(n)) return '';
  const s = String(Math.round(Number(n) * 1e6) / 1e6);
  return lang() === 'de' ? s.replace('.', ',') : s;
}

export const fmt = {number, bytes, mb, percent, duration, clock, relTime, dateTime, date, time, when, parseNumber, inputNumber, toMs};
export default fmt;
