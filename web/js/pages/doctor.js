// Doctor: "Why can't my friends join?" – runs checks with live job progress, groups results (problems / warnings / ok),
// plain explanations with one-click fixes (/api/doctor/fix), "Fix all" for safe fixes and a copyable support report.
import { pageRoot, pageHead, rt, srv, fill, listOf, forMe, fmt, tx, jobOf, copyText } from './b_common.js';

export const meta = {
  id: 'doctor', scope: 'server', group: 'tools', icon: 'heart', titleKey: 'nav.doctor', order: 10,
  badge: (state, sid) => {
    const d = state && state.doctor && state.doctor[sid];
    const n = d && Array.isArray(d.checks) ? d.checks.filter((c) => c.status === 'fail' || c.status === 'warn').length : 0;
    return n ? { text: String(n), tone: 'warn' } : null;
  },
};

const ORDER = { fail: 0, warn: 1, ok: 2, skip: 3 };
const ICON = { fail: 'x', warn: 'alert', ok: 'check', skip: 'info' };
const CLS = { fail: 'bad', warn: 'warn', ok: 'ok', skip: 'na' };

export function mount(el, ctx) {
  const { ui, t, api } = ctx;
  const sid = ctx.serverId;
  pageRoot(el, 'doctor');
  const base = `/api/servers/${encodeURIComponent(sid)}`;
  let report = null; let err = null; let loading = true; let jobId = null; let disposed = false;
  const live = new Map(); // id -> check (streamed while running)
  const fixing = new Set();

  const copyBtn = ui.button({ label: t('doctor.copy'), icon: 'copy', variant: 'secondary', onClick: () => copyReport() });
  const runBtn = ui.button({ label: t('doctor.run'), icon: 'refresh', variant: 'secondary', onClick: () => run() });
  el.appendChild(pageHead(ui, t('doctor.title'), t('doctor.lead'), [copyBtn, runBtn]));
  const sumHost = ui.h('div', { class: 'dc-sum' });
  const listHost = ui.h('div', { class: 'dc-list' });
  const footHost = ui.h('p', { class: 'hint dc-foot' });
  el.append(sumHost, listHost, footHost);

  const checksOf = () => {
    if (jobId && live.size) return [...live.values()];
    return report ? listOf(report, 'checks', 'results') : [];
  };
  const title = (c) => tx(t, c.title_key, c.params, c.title || c.id);
  const detail = (c) => tx(t, c.detail_key, c.params, c.detail || '');

  async function loadLast() {
    try {
      const res = await api.get(`${base}/doctor/last`);
      const arr = Array.isArray(res) ? res : res && (res.checks || res.results);
      report = arr && (arr.length || (res && res.at)) ? (Array.isArray(res) ? { checks: res } : res) : null;
      err = null;
      if (res && res.job && ['queued', 'running'].includes(res.job.state)) track(res.job);
    } catch (e) { if (e.status === 404) report = null; else err = e; }
    loading = false;
    if (!disposed) {
      render();
      if (!report && !err && !jobId && autoRun) { autoRun = false; run(); }
    }
  }
  let autoRun = true;

  async function run() {
    if (jobId) return;
    runBtn.setBusy && runBtn.setBusy(true);
    try {
      const res = await api.post(`${base}/doctor`, {});
      const j = jobOf(res);
      if (j) track(j);
      else if (res && res.checks) { report = res; render(); }
    } catch (e) { ui.errorToast(e); }
    finally { if (!jobId) runBtn.setBusy && runBtn.setBusy(false); }
  }
  function track(j) {
    jobId = j.id; live.clear();
    if (ctx.store.upsertJob && j.state) ctx.store.upsertJob(j);
    runBtn.setBusy && runBtn.setBusy(true);
    render();
    ui.watchJob(j.id).then(async (done) => {
      if (disposed) return;
      jobId = null;
      runBtn.setBusy && runBtn.setBusy(false);
      if (done.result && (done.result.checks || done.result.results)) report = done.result;
      else await loadLast();
      if (done.state === 'failed') ui.toast({ level: 'error', title: t('doctor.failed'), text: tx(t, done.error_key, done.params, done.error || '') });
      live.clear();
      render();
    });
  }

  function ringSvg(ok, total, tone) {
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', '0 0 64 64'); svg.setAttribute('class', 'health dc-ring ' + tone); svg.setAttribute('aria-hidden', 'true');
    const c = (cls, dash) => { const e = document.createElementNS(NS, 'circle'); e.setAttribute('cx', '32'); e.setAttribute('cy', '32'); e.setAttribute('r', '27'); e.setAttribute('class', cls); if (dash) e.setAttribute('stroke-dasharray', dash); return e; };
    const circ = 2 * Math.PI * 27;
    svg.append(c('bg'), c('fg', `${(circ * (total ? ok / total : 0)).toFixed(1)} ${circ.toFixed(1)}`));
    const tx2 = document.createElementNS(NS, 'text'); tx2.setAttribute('x', '32'); tx2.setAttribute('y', '37'); tx2.setAttribute('text-anchor', 'middle'); tx2.textContent = `${ok}/${total}`;
    svg.appendChild(tx2);
    return svg;
  }

  function render() {
    const checks = checksOf();
    const running = !!jobId;
    // summary
    if (loading && !report) { fill(sumHost, ui.h('div', { class: 'card' }, ui.h('div', { class: 'card-b' }, ui.loading({ lines: 2 })))); fill(listHost); return; }
    if (err && !report && !running) { fill(sumHost, ui.h('div', { class: 'card' }, ui.errorState(err, () => loadLast()))); fill(listHost); return; }
    const counted = checks.filter((c) => c.status !== 'skip');
    const fails = checks.filter((c) => c.status === 'fail');
    const warns = checks.filter((c) => c.status === 'warn');
    const ok = counted.filter((c) => c.status === 'ok').length;
    const fixable = [...fails, ...warns].filter((c) => c.fix && c.fix.action && c.fix.safe !== false && !c.fix.manual && !["remove_old_cert", "check_crls"].includes(c.fix.action));
    let head; let sub; let tone;
    if (running) { head = t('doctor.running'); sub = t('doctor.runningSub'); tone = 'run'; }
    else if (!report) { head = t('doctor.never'); sub = t('doctor.neverSub'); tone = 'none'; }
    else if (fails.length || warns.length) {
      const n = fails.length + warns.length;
      head = t('doctor.attention', { count: n, n });
      sub = report.summary_key ? tx(t, report.summary_key, {fail: fails.length, warn: warns.length, ok}, report.summary || '') : report.summary || (fails.length ? t('doctor.consFail') : t('doctor.consWarn'));
      tone = fails.length ? 'bad' : 'warn';
    } else { head = t('doctor.allGood'); sub = report.summary || t('doctor.consOk'); tone = 'ok'; }
    const at = report && (report.finished || report.at || report.ts || report.checked_at);
    const fixAll = fixable.length && !running ? ui.button({ label: t('doctor.fixN', { count: fixable.length, n: fixable.length }), icon: 'wrench', variant: 'primary', size: 'lg', onClick: () => fixAllSafe(fixable) }) : null;
    const runFirst = !report && !running ? ui.button({ label: t('doctor.runNow'), icon: 'heart', variant: 'primary', size: 'lg', onClick: () => run() }) : null;
    fill(sumHost, ui.h('section', { class: 'card dc-hero dc-' + tone, 'aria-live': 'polite' },
      ui.h('div', { class: 'dc-hero-in' },
        running && !counted.length ? ui.h('div', { class: 'dc-ring-wrap' }, ui.icon('loader', { size: 'xl', cls: 'spin' })) : report || counted.length ? ringSvg(ok, counted.length, tone) : ui.h('div', { class: 'dc-ring-wrap' }, ui.icon('heart', { size: 'xl' })),
        ui.h('div', { class: 'dc-hero-t' },
          ui.h('h3', { text: head }),
          ui.h('p', { class: 'muted', text: sub }),
          at && !running ? ui.h('p', { class: 'hint', text: t('doctor.lastCheck', { when: fmt.when(at) }) }) : null,
          running ? ui.h('div', { class: 'dc-job' }, ui.jobProgress(jobId, { compact: true })) : null),
        fixAll || runFirst)));
    // list
    if (!checks.length) {
      fill(listHost, running ? ui.h('div', { class: 'card' }, ui.h('div', { class: 'card-b' }, ui.loading({ lines: 5, label: t('doctor.running') }))) :
        report ? ui.h('div', { class: 'card' }, ui.empty({ icon: 'heart', title: t('doctor.noChecks'), text: t('doctor.noChecksText') })) : null);
      fill(footHost);
      return;
    }
    const sorted = [...checks].sort((a, b) => (ORDER[a.status] ?? 9) - (ORDER[b.status] ?? 9));
    const groups = [
      ['problems', sorted.filter((c) => c.status === 'fail' || c.status === 'warn')],
      ['ok', sorted.filter((c) => c.status === 'ok')],
      ['skip', sorted.filter((c) => c.status === 'skip' || !(c.status in ORDER))],
    ].filter(([, g]) => g.length);
    fill(listHost, groups.map(([g, items]) => ui.h('section', { class: 'card dc-group', 'aria-labelledby': 'dc-g-' + g },
      ui.h('h3', { class: 'sr-only', id: 'dc-g-' + g, text: t('doctor.group.' + g) }),
      g === 'ok' && groups.length > 1 && items.length > 3 ? collapsible(items) : items.map(row))));
    const tech = checks.map((c) => c.tech || c.expert || c.id).filter(Boolean);
    fill(footHost, tech.length ? t('doctor.tech', { list: tech.join(', ') }) : '');
  }
  function collapsible(items) {
    const det = ui.h('details', { class: 'dc-ok-group' },
      ui.h('summary', null, ui.icon('check', { size: 'sm' }), ' ', t('doctor.okSummary', { count: items.length, n: items.length })),
      items.map(row));
    return det;
  }
  function row(c) {
    const st = c.status in ORDER ? c.status : 'skip';
    const acts = [];
    if (c.fix && c.fix.action && st !== 'ok') {
      acts.push(ui.button({ label: tx(t, c.fix.label_key, c.fix.params, c.fix.label || t('doctor.fix')), icon: c.fix.elevated ? 'shield' : 'wrench', size: 'sm',
        variant: st === 'fail' ? 'primary' : 'secondary', disabled: fixing.has(c.id) || !!jobId, onClick: () => fixOne(c) }));
    }
    for (const alt of c.alt_fixes || c.fixes || []) {
      if (!alt || !alt.action) continue;
      acts.push(ui.button({ label: tx(t, alt.label_key, alt.params, alt.label || alt.action), size: 'sm', variant: 'ghost', onClick: () => fixOne({ ...c, fix: alt }) }));
    }
    if (c.link || c.page) acts.push(ui.button({ label: t('doctor.open'), size: 'sm', variant: 'ghost', iconRight: 'arrowr', onClick: () => ctx.navigate(String(c.link || c.page).startsWith('#') ? c.link || c.page : `#/s/${sid}/${c.link || c.page}`) }));
    return ui.h('div', { class: 'doc ' + (st === 'fail' ? 'bad' : st === 'warn' ? 'warn' : '') },
      ui.h('div', { class: 'ic ' + CLS[st], role: 'img', 'aria-label': t('doctor.status.' + st) }, ui.icon(ICON[st], { size: 'sm' })),
      ui.h('div', { class: 'dc-txt' }, ui.h('div', { class: 't', text: title(c) }), detail(c) ? ui.h('div', { class: 'w', text: detail(c) }) : null),
      acts.length ? ui.h('div', { class: 'row gap8 wrap dc-acts' }, acts) : ui.h('span'));
  }

  async function doFix(c, confirmed = false) {
    const res = await api.post('/api/doctor/fix', { server_id: sid, action: c.fix.action, confirm: confirmed, params: c.fix.params || {} });
    if (res?.manual) return res;
    if (res?.ok === false) throw new Error(tx(t, res.key, res.params, res.text || t('doctor.fixFailed')));
    const j = jobOf(res);
    if (j) {
      const done = await ui.watchJob(j.id);
      if (done.state !== 'done') throw Object.assign(new Error(done.error || 'failed'), { name: 'ApiError', key: done.error_key || 'doctor.fixFailed', params: done.params || {}, message: done.error || '' });
    }
    return res;
  }
  async function fixOne(c) {
    if (c.fix.confirm || c.fix.risk === 'high') {
      const ok = await ui.confirm({ title: tx(t, c.fix.label_key, c.fix.params, c.fix.label || t('doctor.fix')), body: tx(t, c.fix.confirm_key, c.fix.params, c.fix.confirm_text || t('doctor.confirmFix')), risk: 'medium' });
      if (!ok) return;
    }
    fixing.add(c.id); render();
    try {
      const result = await doFix(c, !!c.fix.confirm);
      if (result?.manual) {
        fixing.delete(c.id); render();
        ui.modal({title: title(c), body: tx(t, result.steps_key, {}, (result.steps || []).join(' '))});
        return;
      }
      ui.toast({ level: 'success', text: result?.restart_required ? tx(t, result.key, result.params, result.text) : t('doctor.fixed', { title: title(c) }) });
      fixing.delete(c.id);
      run();
    } catch (e) { fixing.delete(c.id); render(); ui.errorToast(e); }
  }
  async function fixAllSafe(list) {
    const elevated = list.some((c) => c.fix.elevated);
    const ok = await ui.confirm({
      title: t('doctor.fixAllTitle', { count: list.length, n: list.length }),
      body: ui.h('div', { class: 'stack gap8' },
        ui.h('ul', { class: 'dc-fixlist' }, list.map((c) => ui.h('li', null, ui.h('strong', { text: tx(t, c.fix.label_key, c.fix.params, c.fix.label || t('doctor.fix')) }), ' – ', title(c)))),
        elevated ? ui.h('p', { class: 'hint', text: t('doctor.uacNote') }) : null),
      risk: 'low', confirmLabel: t('doctor.fixAllBtn'), icon: 'wrench',
    });
    if (!ok) return;
    let okN = 0; const failed = [];
    for (const c of list) {
      fixing.add(c.id); render();
      try { const result = await doFix(c); if (result?.manual) throw new Error(result.text); okN++; } catch (e) { failed.push([c, e]); }
      fixing.delete(c.id);
    }
    if (failed.length) ui.toast({ level: 'warn', title: t('doctor.fixSome', { ok: okN, total: list.length }), text: failed.map(([c, e]) => title(c) + ': ' + ui.errorText(e)).join('\n') });
    else ui.toast({ level: 'success', text: t('doctor.fixAllDone', { count: okN, n: okN }) });
    run();
  }

  function copyReport() {
    const r = rt(ctx) || {}; const s = srv(ctx) || {};
    const checks = checksOf();
    const sym = { ok: '[OK]  ', warn: '[WARN]', fail: '[FAIL]', skip: '[SKIP]' };
    const lines = [
      `${t('doctor.reportTitle')} – ${new Date().toLocaleString(ctx.lang === 'de' ? 'de-DE' : 'en-GB')}`,
      `Server: ${s.name || sid} · ${s.map || r.map || '?'} · ${t('doctor.reportState')}: ${r.state || '?'} · build ${r.buildid || '?'}`,
      `Ports: game ${(r.ports || s.ports || {}).game || '?'} · RCON ${(r.ports || s.ports || {}).rcon || '?'} · platforms ${s.platforms || '?'}`,
      `Manager v${(ctx.store.state && ctx.store.state.version) || '?'}`,
      '',
      ...checks.map((c) => `${sym[c.status] || '[?]  '} ${title(c)}${detail(c) ? ' – ' + detail(c) : ''}${c.id ? '  (' + c.id + ')' : ''}`),
    ];
    copyText(ctx, lines.join('\n').replace(/(password|token|key)=\S+/gi, '$1=***'), 'doctor.copied');
  }

  loadLast();
  render();
  return {
    unmount() { disposed = true; },
    onEvent(ev) {
      if (!forMe(ev, ctx)) return;
      if (ev.type === 'doctor') {
        const d = ev.data || {};
        if (d.check && d.check.id) { live.set(d.check.id, d.check); render(); }
        else if (Array.isArray(d.checks) && !jobId) { report = d; render(); }
      } else if (ev.type === 'job' && ev.data && ev.data.kind === 'doctor' && !jobId && ['queued', 'running'].includes(ev.data.state) && ev.data.server_id === sid) {
        track(ev.data);
      } else if (ev.type === 'job' && ev.data && ev.data.id === jobId && ev.data.result && Array.isArray(ev.data.result.checks)) {
        for (const c of ev.data.result.checks) live.set(c.id, c);
        render();
      }
    },
  };
}
