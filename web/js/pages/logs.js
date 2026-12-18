// Logs: game / manager / server-output sources, live tail, level chips, search with highlight,
// recognised-problem banner and "Explain this" → /diagnose findings with plain-language cause + fix buttons.
import { pageRoot, pageHead, banner, rt, fill, listOf, forMe, fmt, tx, highlight, debounce, copyText } from './b_common.js';

export const meta = { id: 'logs', scope: 'server', group: 'tools', icon: 'file', titleKey: 'nav.logs', order: 30 };

const SOURCES = ['game', 'manager', 'stdout'];
const MAX = 3000;
const ASA_TS = /^\[(\d{4})\.(\d{2})\.(\d{2})-(\d{2})\.(\d{2})\.(\d{2})(?::\d+)?\]\s*(?:\[\s*\d+\])?\s*/;
const GAME_TS = /^(\d{4})\.(\d{2})\.(\d{2})_(\d{2})\.(\d{2})\.(\d{2}):\s*/;
const ISO_TS = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:[.,]\d+)?\s*/;
const LEVEL_WORD = /^(?:\[)?(DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL)(?:\])?[:\s]+/i;

function guessLevel(text) {
  if (/\b(error|fatal|exception|crash(ed)?|failed|access_violation|assert)\b/i.test(text)) return 'error';
  if (/\b(warn(ing)?|timeout|retry|could not|couldn't|unable|long frame)\b/i.test(text)) return 'warn';
  return 'info';
}
function parse(raw, src) {
  let text = typeof raw === 'string' ? raw : (raw.line ?? raw.text ?? raw.message ?? '');
  let ts = typeof raw === 'object' && raw ? (raw.ts ?? raw.time ?? null) : null;
  let level = typeof raw === 'object' && raw ? raw.level : null;
  let m = ASA_TS.exec(text);
  if (m) { if (ts == null) ts = new Date(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6]).getTime(); text = text.slice(m[0].length); }
  else if ((m = ISO_TS.exec(text))) { if (ts == null) ts = new Date(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6]).getTime(); text = text.slice(m[0].length); }
  if ((m = GAME_TS.exec(text))) { if (ts == null) ts = new Date(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6]).getTime(); text = text.slice(m[0].length); }
  const lw = LEVEL_WORD.exec(text);
  if (lw) { if (!level) level = lw[1].toLowerCase(); text = text.slice(lw[0].length); }
  level = String(level || guessLevel(text)).toLowerCase();
  if (level.startsWith('warn')) level = 'warn';
  else if (['critical', 'fatal', 'err', 'error'].includes(level)) level = 'error';
  else level = 'info';
  return { ts, level, text: String(text).replace(/\s+$/, ''), src };
}

export function mount(el, ctx) {
  const { ui, t, api } = ctx;
  const sid = ctx.serverId;
  pageRoot(el, 'logs');
  const base = `/api/servers/${encodeURIComponent(sid)}`;
  let source = SOURCES.includes(ctx.query && ctx.query.source) ? ctx.query.source : 'game';
  let entries = []; let meta = {}; let err = null; let loading = true; let disposed = false;
  let q = (ctx.query && ctx.query.q) || '';
  const levels = { error: true, warn: true, info: true };
  let live = true; let pending = 0;
  let findings = null; let dismissed = new Set();

  const copyBtn = ui.button({ label: t('logs.copy'), icon: 'copy', variant: 'secondary', onClick: () => copySupport() });
  const explainBtn = ui.button({ label: t('logs.explain'), icon: 'sparkle', variant: 'secondary', onClick: () => explain(null, true) });
  el.appendChild(pageHead(ui, t('logs.title'), t('logs.lead'), [explainBtn, copyBtn]));

  const findHost = ui.h('div', { class: 'lg-find', 'aria-live': 'polite' });
  const srcSeg = ui.segmented({ ariaLabel: t('logs.source'), value: source,
    options: SOURCES.map((s) => ({ value: s, label: t('logs.src.' + s), title: t('logs.srcHelp.' + s) })),
    onChange: (v) => { source = v; entries = []; pending = 0; load(); } });
  const chipHost = ui.h('div', { class: 'chips lg-levels', role: 'group', 'aria-label': t('logs.levels') });
  const search = ui.h('input', { class: 'input', type: 'search', value: q, placeholder: t('logs.search'), 'aria-label': t('logs.search') });
  search.addEventListener('input', debounce(() => { q = search.value.trim(); render(); }, 150));
  const liveSw = ui.switch({ checked: live, label: t('logs.live'), onChange: (v) => { live = v; if (v) { pending = 0; render(); } renderPending(); } });
  const toolbar = ui.h('div', { class: 'lg-toolbar' }, srcSeg, chipHost,
    ui.h('div', { class: 'input-wrap lg-search' }, ui.icon('search', { size: 'sm' }), search),
    ui.h('label', { class: 'lg-live' }, liveSw, ui.h('span', { 'aria-hidden': 'true', text: t('logs.live') })));
  const pendingHost = ui.h('div', { class: 'lg-pending' });
  const box = ui.h('div', { class: 'log', role: 'log', 'aria-live': 'off', 'aria-label': t('logs.boxLabel'), tabindex: '0' });
  const foot = ui.h('div', { class: 'lg-foot hint' });
  el.append(findHost, toolbar, pendingHost, box, foot);

  async function load() {
    loading = true; render();
    try {
      const res = await api.get(`${base}/logs?source=${encodeURIComponent(source)}&tail=1000`);
      const ls = listOf(res, 'lines', 'entries', 'logs');
      meta = Array.isArray(res) ? {} : (res || {});
      entries = ls.map((l) => parse(l, source));
      err = null;
    } catch (e) { err = e; entries = []; }
    loading = false;
    if (!disposed) render();
  }

  function renderChips() {
    const counts = { error: 0, warn: 0, info: 0 };
    for (const e of entries) counts[e.level]++;
    fill(chipHost, ['error', 'warn', 'info'].map((lv) => ui.chip({ label: t('logs.level.' + lv), count: counts[lv], pressed: levels[lv], onChange: (v) => { levels[lv] = v; render(); } })));
  }
  function renderPending() {
    fill(pendingHost);
    if (!live && pending) {
      pendingHost.appendChild(ui.button({ label: t('logs.newLines', { count: pending, n: pending }), icon: 'arrowup', size: 'sm', variant: 'secondary',
        onClick: () => { pending = 0; render(); box.scrollTop = 0; renderPending(); } }));
    }
  }

  let frame = 0;
  function render() {
    if (frame) return;
    frame = requestAnimationFrame(() => { frame = 0; doRender(); });
  }
  function doRender() {
    if (disposed) return;
    renderChips(); renderPending();
    if (loading && !entries.length) { fill(box, ui.h('div', { class: 'lg-pad' }, ui.loading({ lines: 8 }))); fill(foot); return; }
    if (err && !entries.length) {
      fill(box, ui.errorState(err, () => load()));
      fill(foot); return;
    }
    const ql = q.toLowerCase();
    const vis = [];
    for (let i = entries.length - 1; i >= 0 && vis.length < 800; i--) {
      const e = entries[i];
      if (!levels[e.level]) continue;
      if (ql && !e.text.toLowerCase().includes(ql)) continue;
      vis.push(e);
    }
    if (!entries.length) {
      const r = rt(ctx);
      fill(box, ui.empty({ icon: 'file', title: t('logs.empty.title'),
        text: source === 'game' && (!r || r.state !== 'running') ? t('logs.empty.gameStopped') : t('logs.empty.text') }));
    } else if (!vis.length) {
      fill(box, ui.empty({ icon: 'search', title: t('logs.empty.filterTitle'), text: t('logs.empty.filterText'),
        action: { label: t('logs.empty.clear'), variant: 'secondary', onClick: () => { q = ''; search.value = ''; levels.error = levels.warn = levels.info = true; render(); } } }));
    } else {
      const keep = box.scrollTop;
      fill(box, vis.map((e) => {
        const row = ui.h('div', { class: 'log-l' + (e.level === 'error' ? ' err' : e.level === 'warn' ? ' wrn' : '') },
          ui.h('span', { class: 'ts', text: e.ts ? fmt.time(e.ts) + ':' + String(new Date(fmt.toMs(e.ts)).getSeconds()).padStart(2, '0') : '' }),
          ui.h('span', { class: 'lv ' + (e.level === 'error' ? 'err' : e.level === 'warn' ? 'wrn' : 'inf'), text: t('logs.lv.' + e.level) }),
          ui.h('span', { class: 'lg-tx' }, highlight(ui, e.text, q)));
        if (e.level === 'error' || e.level === 'warn') {
          const b = ui.h('button', { class: 'lg-explain', type: 'button', 'aria-label': t('logs.explainLine') }, ui.icon('sparkle', { size: 'xs' }), ui.h('span', { text: t('logs.explainShort') }));
          b.addEventListener('click', () => explain(e, true));
          row.appendChild(b);
        }
        return row;
      }));
      box.scrollTop = live ? 0 : keep;
    }
    const total = meta.total_lines ?? meta.total ?? entries.length;
    fill(foot, [meta.path || meta.file || t('logs.file.' + source), t('logs.newestFirst'), t('logs.showing', { shown: vis.length, total: fmt.number(total, 0) })].filter(Boolean).join(' · '));
  }

  // ---------- diagnose
  const text = (v, keyField, obj) => {
    if (v == null) return '';
    if (typeof v === 'object') return tx(t, v.key || v.title_key || v.label_key, v.params, v.text || v.en || '');
    return tx(t, obj && obj[keyField], obj && obj.params, v);
  };
  async function explain(line, interactive) {
    if (interactive) explainBtn.setBusy && explainBtn.setBusy(true);
    try {
      if (line) {
        const res = await api.post(`/api/diagnose/explain?lang=${ctx.lang}`, { text: line.text, scope: 'log' });
        explainModal(listOf(res, 'findings'), line);
        return;
      }
      const res = await api.get(`${base}/diagnose?lang=${ctx.lang}`);
      findings = listOf(res, 'findings');
      if (interactive) {
        if (!findings.some((x) => x.problem !== false)) explainModal([], null);
        else { dismissed = new Set(); renderFindings(); findHost.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); }
      } else renderFindings();
    } catch (e) {
      if (interactive) ui.errorToast(e);
    } finally { if (interactive) explainBtn.setBusy && explainBtn.setBusy(false); }
  }
  function fixButtons(f, onDone) {
    const out = [];
    const fixes = [];
    if (f.auto_fix && typeof f.auto_fix === 'object') fixes.push(f.auto_fix);
    if (f.fix && typeof f.fix === 'object' && f.fix.action) fixes.push(f.fix);
    if (Array.isArray(f.fixes)) fixes.push(...f.fixes);
    fixes.forEach((fx, i) => {
      out.push(ui.button({ label: tx(t, fx.label_key, fx.params, fx.label || t('logs.fixIt')), icon: 'wrench', size: 'sm', variant: i === 0 ? 'primary' : 'secondary', onClick: async () => {
        const res = await api.post('/api/doctor/fix', { server_id: sid, action: fx.action, params: fx.params || {} });
        const j = res && (res.job || (res.job_id && { id: res.job_id }));
        if (j && j.id) {
          ui.toast({ level: 'info', text: t('logs.fixRunning') });
          const done = await ui.watchJob(j.id);
          ui.toast({ level: done.state === 'done' ? 'success' : 'error', text: done.state === 'done' ? t('logs.fixDone') : tx(t, done.error_key, done.params, done.error || t('logs.fixFailed')) });
        } else ui.toast({ level: 'success', text: tx(t, res && res.key, res && res.params, (res && res.message) || t('logs.fixDone')) });
        onDone && onDone();
      } }));
    });
    if (f.link || f.page) {
      const page = f.page || f.link;
      out.push(ui.button({ label: t('logs.open.' + page) !== 'logs.open.' + page ? t('logs.open.' + page) : t('logs.openPage'), size: 'sm', variant: 'ghost', icon: 'arrowr',
        onClick: () => ctx.navigate(String(page).startsWith('#') ? page : `#/s/${sid}/${page}`) }));
    }
    return out;
  }
  function renderFindings() {
    fill(findHost);
    if (!findings || !findings.length) return;
    for (const f of findings.filter((x) => x.problem !== false).slice(0, 3)) {
      if (dismissed.has(f.id)) continue;
      const fixTxt = typeof f.fix === 'string' ? f.fix : (f.fix && (f.fix.text || '')) || '';
      const dismiss = ui.button({ label: t('logs.dismiss'), size: 'sm', variant: 'ghost', onClick: () => { dismissed.add(f.id); renderFindings(); } });
      const evidence = (f.evidence || []).slice(0, 4);
      const ev = evidence.length ? ui.h('details', { class: 'lg-ev' }, ui.h('summary', { text: t('logs.evidence', { count: evidence.length, n: evidence.length }) }),
        ui.code(evidence.join('\n'))) : null;
      const b = banner(ui, {
        tone: f.severity === 'info' ? 'info' : f.severity === 'error' || f.severity === 'critical' ? 'danger' : 'warn', icon: 'sparkle',
        title: t('logs.recognised', { title: text(f.title, 'title_key', f) }),
        children: [ui.h('div', { class: 'b-text', text: text(f.explain, 'explain_key', f) }),
          fixTxt ? ui.h('div', { class: 'b-text lg-fix' }, ui.h('strong', { text: t('logs.whatToDo') + ' ' }), text(fixTxt, 'fix_key', f)) : null, ev],
        actions: [...fixButtons(f, () => explain(null, false)), dismiss],
      });
      findHost.appendChild(b);
    }
  }
  function explainModal(list, line) {
    const body = ui.h('div', { class: 'stack gap12' });
    if (line) body.appendChild(ui.code(line.text));
    if (!list.length) {
      body.appendChild(ui.h('p', { class: 'muted', text: line ? t('logs.unknownLine') : t('logs.noFindings') }));
      body.appendChild(ui.h('div', { class: 'row gap8 wrap' },
        ui.button({ label: t('logs.runDoctor'), icon: 'heart', variant: 'secondary', onClick: () => { m.close(); ctx.navigate(`#/s/${sid}/doctor`); } }),
        ui.button({ label: t('logs.copy'), icon: 'copy', variant: 'ghost', onClick: () => copySupport(line) })));
    }
    for (const f of list) {
      const fixTxt = typeof f.fix === 'string' ? f.fix : (f.fix && f.fix.text) || '';
      body.appendChild(ui.h('div', { class: 'card lg-fcard' }, ui.h('div', { class: 'card-b stack gap8' },
        ui.h('div', { class: 'row gap8' }, ui.icon('sparkle', { size: 'sm' }), ui.h('strong', { text: text(f.title, 'title_key', f) })),
        ui.h('p', { text: text(f.explain, 'explain_key', f) }),
        fixTxt ? ui.h('p', { class: 'muted' }, ui.h('strong', { text: t('logs.whatToDo') + ' ' }), text(fixTxt, 'fix_key', f)) : null,
        ui.h('div', { class: 'row gap8 wrap' }, fixButtons(f, () => { m.close(); explain(null, false); })))));
    }
    const m = ui.modal({ title: list.length ? t('logs.explainTitle') : t('logs.explainNone'), icon: 'sparkle', size: 'wide', body,
      actions: [{ label: t('b.close'), variant: 'secondary', onClick: () => true }] });
  }

  function copySupport(line) {
    const r = rt(ctx) || {};
    const vis = [...box.querySelectorAll('.log-l')].slice(0, 300).map((row) => [...row.children].slice(0, 3).map((c) => c.textContent).join(' ')).reverse();
    const head = [`${t('logs.reportHead')} – ${new Date().toISOString()}`, `server=${sid} state=${r.state || '?'} build=${r.buildid || '?'} source=${source}`];
    if (line) head.push('> ' + line.text);
    const txt = head.concat(['', ...vis]).join('\n').replace(/(password|pw|token|webhooks\/)\S*/gi, '$1***');
    copyText(ctx, txt, 'logs.copied');
  }

  return (() => {
    load();
    explain(null, false);
    const tick = setInterval(() => { if (!document.hidden && source === 'game') explain(null, false); }, 120000);
    return {
      unmount() { disposed = true; clearInterval(tick); if (frame) cancelAnimationFrame(frame); },
      onEvent(ev) {
        if (!forMe(ev, ctx)) return;
        if (ev.type === 'log') {
          const d = ev.data || {};
          const src = d.source === 'server_stdout' ? 'stdout' : (d.source || 'manager');
          if (src !== source) return;
          entries.push(parse({ line: d.line, level: d.level, ts: ev.ts ? ev.ts * 1000 : Date.now() }, src));
          if (entries.length > MAX) entries.splice(0, entries.length - MAX + 500);
          if (live) render(); else { pending++; renderChips(); renderPending(); }
        } else if (ev.type === 'crash') explain(null, false);
      },
    };
  })();
}
