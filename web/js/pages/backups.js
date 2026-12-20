// Backups: stats, list (type / size / note / protected), back up now, restore wizard (risk confirmation + job progress),
// delete, download, retention settings and backup folder.
import {trialActionsFor} from './backup_trial.js';
import {modComparison, openModComparison} from './backup_mods.js';
import {playerRecovery, restoreLog} from './backup_players.js';
import {
  pageRoot, pageHead, banner, stat, busy, rt, isRunning, fill, listOf, forMe, fmt, tx, table, jobOf, activeJobs, debounce, srv, mapName,
} from './b_common.js';

export const meta = { id: 'backups', scope: 'server', group: 'server', icon: 'archive', titleKey: 'nav.backups', order: 50 };

const LABEL_ICON = { auto: 'clock', scheduled: 'cal', manual: 'save', 'pre-update': 'pkg', 'pre-restore': 'undo', 'on-stop': 'stop' };
const LABEL_TONE = { auto: 'neutral', scheduled: 'neutral', manual: 'accent', 'pre-update': 'info', 'pre-restore': 'warn', 'on-stop': 'neutral' };
const FILTERS = { all: () => true, manual: (b) => b.label === 'manual', auto: (b) => ['auto', 'scheduled', 'on-stop'].includes(b.label), safety: (b) => ['pre-update', 'pre-restore'].includes(b.label) };
const EVERY = [0, 30, 60, 120, 180, 240, 360, 720, 1440];
const JOB_KINDS = ['backup', 'restore', 'restore_player', 'backup_verify'];

export function mount(el, ctx) {
  const { ui, t, api } = ctx;
  const sid = ctx.serverId;
  const trialActions = trialActionsFor(ctx, sid, load);
  pageRoot(el, 'backups');
  const base = `/api/servers/${encodeURIComponent(sid)}`;
  let data = null; let err = null; let filter = 'all'; let disposed = false;
  let jobId = null;
  const watched = new Set();
  const reportHost = ui.h('div', { class: 'bk-report', 'aria-live': 'polite' });
  const historyHost = ui.h('div');
  const profiles = playerRecovery(ctx, { backups: () => data?.backups || [], onJob: trackJob });
  const playerBtn = ui.button({ label: t('backups.player.entry'), icon: 'users', variant: 'secondary',
    disabled: true, onClick: () => profiles.open() });

  const settingsBtn = ui.button({ label: t('backups.settings'), icon: 'cog', variant: 'secondary', onClick: () => settingsModal() });
  const nowBtn = ui.button({ label: t('backups.now'), icon: 'plus', variant: 'primary', onClick: () => backupNow() });
  el.appendChild(pageHead(ui, t('backups.title'), t('backups.lead'), [settingsBtn, playerBtn, nowBtn]));

  const jobHost = ui.h('div', { class: 'bk-job' });
  const statsHost = ui.h('div', { class: 'grid g4 bk-stats' });
  const segHost = ui.h('div', { class: 'r' });
  const listHost = ui.h('div', { class: 'bk-list' });
  const listCard = ui.h('section', { class: 'card bk-card', 'aria-labelledby': 'bk-all-h' },
    ui.h('div', { class: 'card-h' }, ui.h('h3', { id: 'bk-all-h', text: t('backups.all') }), segHost), listHost);
  el.append(jobHost, trialActions.panel, reportHost, statsHost, historyHost, listCard);

  fill(segHost, ui.segmented({
    ariaLabel: t('backups.filter.label'), size: 'sm', value: filter,
    options: [
      { value: 'all', label: t('backups.filter.all') }, { value: 'manual', label: t('backups.filter.manual') },
      { value: 'auto', label: t('backups.filter.auto') }, { value: 'safety', label: t('backups.filter.safety') },
    ],
    onChange: (v) => { filter = v; renderList(); },
  }));

  async function load(quiet) {
    if (!quiet && !data) render();
    try {
      const res = await api.get(`${base}/backups`);
      const items = listOf(res, 'backups').map(norm);
      data = Array.isArray(res) ? { backups: items } : { ...res, backups: items };
      err = null;
      if (data.active_job && data.active_job.id && !jobId) trackJob(data.active_job);
    } catch (e) { err = e; }
    if (!disposed) render();
  }
  function norm(b) {
    const label = String(b.label || 'auto');
    return { ...b, id: b.id || b.bid || b.file || b.name, label, ts: b.created_ts ?? b.created ?? b.ts ?? b.when, size: b.size ?? b.bytes,
      protected: b.protected ?? ['manual', 'pre-restore', 'pre-update'].includes(label) };
  }

  function render() {
    const available = !!data?.backups?.some(profiles.playable);
    playerBtn.setDisabled(!available);
    playerBtn.title = t(available ? 'backups.player.scope' : 'backups.player.none');
    const log = restoreLog(ctx, data?.history, data?.backups,
      (row, pid) => pid ? profiles.open(row, pid) : restoreWizard(row));
    if (log && historyHost.firstChild?.open) log.open = true;
    historyHost.hidden = !log;
    fill(historyHost, log);
    renderStats();
    renderList();
    renderJob();
  }

  function settings() { return (data && data.settings) || (srv(ctx) && srv(ctx).backup) || {}; }

  function renderStats() {
    if (!data) {
      fill(statsHost, [0, 1, 2, 3].map(() => ui.h('div', { class: 'card stat' }, ui.h('div', { class: 'skel skel-line' }), ui.h('div', { class: 'skel bk-skel-v' }))));
      return;
    }
    const bs = data.backups || [];
    const last = bs.find((b) => !b.invalid && !b.recovery_only);
    const s = settings();
    const every = Number(s.every_min || 0);
    const running = isRunning(rt(ctx));
    const lastVal = last ? relParts(last.ts) : { v: '—', u: '' };
    const nextTs = data.next_auto;
    let next = { v: '—', u: '' }; let nextD;
    if (!every) { next = { v: t('backups.stat.off'), u: '' }; nextD = t('backups.stat.autoOff'); }
    else if (nextTs && running) { next = untilParts(nextTs); nextD = t('backups.stat.every', { time: fmt.duration(every * 60) }); }
    else { next = { v: t('backups.stat.paused'), u: '' }; nextD = t('backups.stat.everyWhenRunning', { time: fmt.duration(every * 60) }); }
    const keep = t('backups.stat.keeps', { last: s.keep_last ?? 24, daily: s.keep_daily ?? 7, weekly: s.keep_weekly ?? 4 });
    const total = data.total_size != null ? data.total_size : bs.reduce((a, b) => a + (b.size || 0), 0);
    fill(statsHost,
      stat(ui, { icon: last?.verified ? 'check' : 'clock', label: t('backups.stat.last'), value: lastVal.v, unit: lastVal.u,
        detail: last ? [tx(t, 'backup.label.' + last.label, null, last.label), fmt.bytes(last.size)].join(' · ') : t('backups.stat.none') }),
      stat(ui, { icon: 'clock', label: t('backups.stat.next'), value: next.v, unit: next.u, detail: nextD }),
      stat(ui, { icon: 'archive', label: t('backups.stat.stored'), value: String(bs.length), unit: t('backups.stat.unit', { count: bs.length }), detail: fmt.bytes(total) + ' · ' + keep }),
      locationTile());
  }
  function locationTile() {
    const dir = data.dir || settings().dir || '';
    const free = data.free_bytes;
    const low = free != null && free < 20 * 1024 ** 3;
    const tile = ui.h('div', { class: 'card stat bk-loc' + (low ? ' stat-warn' : '') },
      ui.h('div', { class: 'l' }, ui.icon('disk', { size: 'sm' }), ui.h('span', { text: t('backups.stat.location') })),
      ui.h('div', { class: 'v bk-dir mono', title: dir, text: dir || t('backups.stat.defaultDir') }),
      ui.h('div', { class: 'd' + (low ? ' bk-low' : ''), text: free != null ? t('backups.stat.free', { size: fmt.bytes(free) }) : '' }));
    if (dir) tile.querySelector('.l').appendChild(ui.copyButton(dir, { ariaLabel: t('backups.copyPath') }));
    return tile;
  }
  function relParts(ts) {
    const ms = fmt.toMs(ts); if (ms == null) return { v: '—', u: '' };
    const s = Math.max(0, (Date.now() - ms) / 1000);
    if (s < 60) return { v: t('backups.stat.justNow'), u: '' };
    if (s < 3600) return { v: String(Math.round(s / 60)), u: t('backups.stat.minAgo') };
    if (s < 86400) return { v: String(Math.round(s / 3600)), u: t('backups.stat.hAgo') };
    return { v: String(Math.round(s / 86400)), u: t('backups.stat.dAgo') };
  }
  function untilParts(ts) {
    const ms = fmt.toMs(ts); if (ms == null) return { v: '—', u: '' };
    const s = Math.max(0, (ms - Date.now()) / 1000);
    if (s < 60) return { v: t('backups.stat.soon'), u: '' };
    const h = Math.floor(s / 3600); const m = Math.floor((s % 3600) / 60);
    return h ? { v: `${h}:${String(m).padStart(2, '0')}`, u: t('backups.stat.h') } : { v: String(m), u: t('backups.stat.min') };
  }

  function typeBadge(b) {
    const name = tx(t, 'backup.label.' + b.label, null, t('backups.type.' + b.label) !== 'backups.type.' + b.label ? t('backups.type.' + b.label) : b.label);
    return ui.badge(name, LABEL_TONE[b.label] || 'neutral', LABEL_ICON[b.label] || 'archive');
  }

  function renderList() {
    if (!data && err) { fill(listHost, ui.errorState(err, () => load())); return; }
    if (!data) { fill(listHost, ui.loading({ lines: 5 })); return; }
    const all = data.backups || [];
    const rows = all.filter(FILTERS[filter]);
    const s = settings();
    const running = isRunning(rt(ctx));
    let emptyText = t('backups.empty.text');
    if (s.every_min && running && data.next_auto) emptyText = t('backups.empty.textNext', { time: fmt.time(data.next_auto) });
    fill(listHost, table(ui, {
      caption: t('backups.all'),
      columns: [
        { key: 'ts', label: t('backups.col.created'), render: (b) => ui.h('div', { class: 'bk-when' },
          ui.h('div', { class: 'bk-date', text: fmt.dateTime(b.ts) }), ui.h('div', { class: 'hint', text: fmt.relTime(b.ts) }),
          b.recovery_only ? ui.badge(t('backups.check.recovery'), 'warn', 'alert')
            : b.invalid ? ui.h('span', { class: 'bk-bad' }, ui.icon('alert', { size: 'xs' }), t('backups.invalid'))
            : b.verified ? ui.badge(t('backups.check.valid'), 'ok', 'check') : null,
          ui.h('div', { class: 'bk-type-m' }, typeBadge(b))) },
        { key: 'label', label: t('backups.col.type'), cls: 'hide-m', render: (b) => ui.h('div', { class: 'row gap4 wrap' }, typeBadge(b),
          b.protected ? ui.h('span', { class: 'bk-lock', title: t('backups.protectedHint') }, ui.icon('lock', { size: 'xs' }), ui.h('span', { class: 'sr-only', text: t('backups.protected') })) : null) },
        { key: 'map', label: t('backups.col.map'), cls: 'hide-m', render: (b) => b.map ? mapLabel(b.map) : '—' },
        { key: 'size', label: t('backups.col.size'), align: 'right', render: (b) => fmt.bytes(b.size) },
        { key: 'note', label: t('backups.col.note'), cls: 'hide-m bk-note', render: (b) => noteOf(b) },
        { key: 'act', label: t('backups.col.actions'), act: true, srLabel: true, render: (b) => actions(b) },
      ],
      rows,
      empty: all.length
        ? { icon: 'filter', title: t('backups.empty.filterTitle'), text: t('backups.empty.filterText'), action: { label: t('backups.empty.showAll'), variant: 'secondary', onClick: () => { filter = 'all'; segHost.firstChild.set && segHost.firstChild.set('all'); renderList(); } } }
        : { icon: 'archive', title: t('backups.empty.title'), text: emptyText, action: { label: t('backups.now'), icon: 'plus', onClick: () => backupNow() } },
    }));
  }
  const mapLabel = (m) => mapName(ctx, (ctx.store.map && !ctx.store.map(m) && ctx.store.map(m + '_WP')) ? m + '_WP' : m);
  function noteOf(b) {
    if (b.save_confirmed === false && b.hot) return ui.h('div', null,
      ui.h('span', { class: 'bk-low', text: t('backups.unconfirmed') }),
      b.note ? ui.h('div', { text: b.note }) : null);
    return b.note || '—';
  }
  function actions(b) {
    const check = ui.button({ label: t('backups.check.action'), icon: 'check', size: 'sm', variant: 'ghost',
      ariaLabel: t('backups.check.from', { date: fmt.dateTime(b.ts) }), onClick: () => verify(b) });
    check.title = t('backups.check.hint');
    const restore = ui.button({ label: t('backups.restore'), icon: 'undo', size: 'sm', variant: 'secondary', ariaLabel: t('backups.restoreFrom', { date: fmt.dateTime(b.ts) }), onClick: () => restoreWizard(b) });
    if (b.invalid || b.recovery_only) restore.setDisabled(true);
    if (b.recovery_only) {
      check.setDisabled(true);
      check.title = t('backup.error.recovery_only');
    }
    restore.title = b.recovery_only ? t('backup.error.recovery_only') : b.invalid ? t('backups.invalid') : t('backups.restore');
    const more = ui.button({ icon: 'more', size: 'sm', variant: 'ghost', ariaLabel: t('backups.more', { date: fmt.dateTime(b.ts) }) });
    more.addEventListener('click', () => ui.menu(more, [
      { label: t('backups.player.entry'), icon: 'users', disabled: !profiles.playable(b), onClick: () => profiles.open(b) },
      ...trialActions(b),
      { label: t('backups.mods.title'), icon: 'puzzle', onClick: () => openModComparison(ctx, b) },
      { label: t('backups.download'), icon: 'download', onClick: () => doDownload(b) },
      { label: t('backups.copyName'), icon: 'copy', onClick: () => ui.copyText(b.file || b.id) },
      { sep: true },
      { label: t('backups.delete'), icon: 'trash', danger: true, onClick: () => doDelete(b) },
    ]));
    return ui.h('div', { class: 'row gap4 bk-acts' }, check, restore, more);
  }

  async function verify(b) {
    try {
      const job = jobOf(await api.post('/api/backups/' + encodeURIComponent(b.id) + '/verify', {}));
      if (job) trackJob(job);
    } catch (e) { ui.errorToast(e); }
  }

  function showReport(j) {
    const r = j.result || {};
    const ok = j.state === 'done';
    const detail = ok ? t('backups.check.total', { files: r.files, size: fmt.bytes(r.bytes),
      profiles: r.profiles, tribes: r.tribes }) : tx(t, j.error_key, r.params, j.error || t('backups.invalid'));
    const close = ui.button({ label: t('b.close'), size: 'sm', variant: 'ghost', onClick: () => fill(reportHost) });
    fill(reportHost, banner(ui, { tone: ok ? 'ok' : 'danger',
      title: t(ok ? 'backups.check.success' : 'backups.check.failed'), text: detail, actions: [close],
      children: ui.h('div', { class: 'hint' }, r.file ? ui.h('div', { class: 'mono', text: r.file }) : null,
        t(ok ? 'backups.check.limit' : 'backups.check.retry')) }));
  }

  function showRestoreReport(result = {}) {
    const { pre_restore_backup: pre, pre_recovery_only: recovery, start_status: status, preserved_entries: count } = result;
    const warn = status === 'failed' || status === 'timeout';
    const player = result.player_id;
    const title = player ? t(result.action === 'remove' ? 'backup.player.undone' : 'backup.player.done')
      : warn ? t('backup.error.start_failed') : t(status === 'online' ? 'backups.rs.online' : 'backups.rs.stopped');
    const message = [count ? t('backups.rs.preserved', { n: count }) : '',
      recovery ? t(player ? 'backups.player.emptySaved' : 'backups.check.preserved')
        : pre ? t(player ? 'backups.player.undoHint' : 'backups.toast.undoHint') : ''].filter(Boolean).join(' ');
    const undo = pre && !recovery && ui.button({ label: t('backups.undoRestore'), variant: 'secondary',
      size: 'sm', icon: 'undo', onClick: () => undoRestore(pre, player) });
    const close = ui.button({ label: t('b.close'), size: 'sm', variant: 'ghost', onClick: () => fill(reportHost) });
    fill(reportHost, banner(ui, { tone: warn || recovery ? 'warn' : 'ok', title, text: message, actions: [undo, close] }));
  }

  // ---------- jobs
  function trackJob(job) {
    if (disposed || watched.has(job.id)) return;
    watched.add(job.id);
    jobId = job.id;
    fill(reportHost);
    const known = ctx.store.job(job.id);
    if (!known || ['done', 'failed', 'cancelled'].includes(job.state)) ctx.store.upsertJob?.(job);
    renderJob();
    ui.watchJob(job.id).then((j) => {
      if (disposed || jobId !== job.id) return;
      jobId = null;
      renderJob();
      load(true);
      if (j.kind === 'backup_verify') {
        if (j.state !== 'cancelled') showReport(j);
      } else if (j.state === 'done') {
        if (j.kind === 'restore' || j.kind === 'restore_player') showRestoreReport(j.result);
      } else if (j.state === 'failed') {
        ui.toast({ level: 'error', title: j.kind === 'restore' || j.kind === 'restore_player' ? t('backups.toast.restoreFailed') : t('backups.toast.failed'), text: tx(t, j.error_key, j.result?.params || j.params, j.error || '') });
      }
    });
  }
  function renderJob() {
    if (!jobId) {
      const act = activeJobs(ctx, JOB_KINDS).find((x) => !watched.has(x.id));
      if (act) { trackJob(act); return; }
      fill(jobHost); nowBtn.setDisabled(false); return;
    }
    const j = ctx.store.job(jobId) || { id: jobId, state: 'running', kind: 'backup' };
    nowBtn.setDisabled(true);
    if (jobHost.firstChild && jobHost.firstChild.dataset.jid === jobId) return;
    const c = ui.h('section', { class: 'card bk-jobcard', 'aria-label': t('backups.job.' + j.kind) },
      ui.h('div', { class: 'card-b' },
        ui.h('div', { class: 'row gap8 bk-job-t' }, ui.icon(j.kind === 'restore' ? 'undo' : 'archive', { size: 'sm' }),
          ui.h('strong', { text: t('backups.job.' + j.kind) })),
        ui.jobProgress(jobId)));
    c.dataset.jid = jobId;
    fill(jobHost, c);
  }

  // ---------- actions
  async function backupNow() {
    const running = isRunning(rt(ctx));
    const id = 'bk-note';
    const note = ui.h('input', { class: 'input', id, type: 'text', maxlength: '120', placeholder: t('backups.noteHint') });
    ui.modal({
      title: t('backups.nowTitle'), icon: 'archive', size: 'sm',
      body: ui.h('div', { class: 'stack gap12' },
        ui.h('p', { class: 'muted', text: running ? t('backups.nowRunning') : t('backups.nowStopped') }),
        ui.h('div', { class: 'field' }, ui.h('label', { for: id, text: t('backups.note') }), note, ui.h('div', { class: 'hint', text: t('backups.noteKeep') }))),
      actions: [
        { label: t('b.cancel'), variant: 'ghost', onClick: () => true },
        { label: t('backups.nowConfirm'), variant: 'primary', icon: 'archive', onClick: async () => {
          const res = await api.post(`${base}/backups`, { label: 'manual', note: note.value.trim() });
          const j = jobOf(res);
          if (j) trackJob(j); else { ui.toast({ level: 'success', text: t('backups.toast.created') }); load(true); }
          return true;
        } },
      ],
    });
    note.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); document.querySelector('.modal .btn-primary')?.click(); } });
  }

  function restoreOptions(preview, opts, resetAck) {
    const { h } = ui;
    const group = h('div', { class: 'bkm stack gap8' });
    const cell = (label, value) => h('div', { class: 'bkm-state' },
      h('div', { class: 'bkm-label', text: label }),
      value == null ? t('backups.rs.hidden') : String(value));
    for (const part of ['config', 'cluster']) {
      const state = preview[part];
      if (!state) continue;
      const help = [state.blocked ? t(state.blocked) : t('backups.rs.' + part + 'Hint'),
        state.others?.length ? t('backups.rs.shared', { names: state.others.join(', ') }) : '',
        state.overrides ? t('backups.rs.overrides', { n: state.overrides }) : ''].filter(Boolean).join(' ');
      group.appendChild(ui.switchRow({ label: t('backups.rs.' + part), help, checked: false, disabled: !!state.blocked,
        onChange: (v) => { opts[part] = v; resetAck(); } }));
      if (!state.total) continue;
      const summary = t('backups.rs.changes', { n: state.total });
      group.appendChild(h('details', { class: 'bkm-details' }, h('summary', { text: summary }),
        h('ul', { class: 'bkm-list', tabindex: '0', 'aria-label': summary },
          state.changes.map(row => h('li', { class: 'bkm-row' },
            h('strong', { class: 'bkm-id', text: row.key }),
            cell(t('backups.rs.current'), row.before), cell(t('backups.rs.restored'), row.after))),
          state.total > state.changes.length ? h('li', { class: 'hint', text: t('backups.rs.more', {
            n: state.total - state.changes.length }) }) : null)));
    }
    return group;
  }

  async function restoreWizard(b) {
    let preview;
    try { preview = await api.get(`/api/backups/${encodeURIComponent(b.id)}/restore-preview`); }
    catch (e) { if (!disposed) ui.errorToast(e); return; }
    if (disposed) return;
    const r = rt(ctx);
    const running = preview.running;
    const players = (r && r.players) || 0;
    const lostS = Math.max(0, Date.now() / 1000 - (fmt.toMs(b.ts) || Date.now()) / 1000);
    const opts = { config: false, cluster: false, leaveStopped: false, countdown: running && players ? 5 : running ? 1 : 0, ack: false };
    const finalStep = ui.h('span', { text: t(running ? 'backups.rs.step3Running' : 'backups.rs.step3Stopped', { date: fmt.dateTime(b.ts) }) });
    const steps = ui.h('ol', { class: 'bk-steps' },
      ui.h('li', null, ui.h('span', { class: 'n', text: '1' }), ui.h('span', { text: t('backups.rs.verify') })),
      ui.h('li', null, ui.h('span', { class: 'n', text: '2' }), ui.h('span', { text: running ? t('backups.rs.step1Running', { count: players, n: players }) : t('backups.rs.step1Stopped') })),
      ui.h('li', null, ui.h('span', { class: 'n', text: '3' }), ui.h('span', null, ui.h('strong', { text: t('backups.rs.safety') }), ' ', t('backups.rs.step2'))),
      ui.h('li', null, ui.h('span', { class: 'n', text: '4' }), finalStep));
    const info = banner(ui, { tone: 'info', text: [b.note ? '„' + b.note + '“' : null, mapLabel(b.map || ''), fmt.bytes(b.size)].filter(Boolean).join(' · ') + ' — ' + t('backups.rs.keep') });
    const extra = ui.h('div', { class: 'stack gap8 bk-rs-opts' });
    if (running) extra.appendChild(ui.switchRow({
      label: t('backups.mods.stayStopped'), help: t('backups.mods.stayStoppedHint'), checked: false,
      onChange: (v) => {
        opts.leaveStopped = v;
        finalStep.textContent = t(v ? 'backups.rs.step3Stopped' : 'backups.rs.step3Running', { date: fmt.dateTime(b.ts) });
      },
    }));
    extra.appendChild(restoreOptions(preview, opts, resetAck));
    if (running) {
      extra.appendChild(ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', id: 'bk-cd-l', text: t('backups.rs.warn') }),
        ui.segmented({ labelledby: 'bk-cd-l', size: 'sm', value: opts.countdown, options: [0, 1, 5, 15].map((m) => ({ value: m, label: m ? t('backups.rs.min', { n: m }) : t('backups.rs.noWarn') })), onChange: (v) => { opts.countdown = v; } })));
    }
    let okBtn, modsReady = false;
    const syncConfirm = () => okBtn?.setDisabled(!opts.ack || !modsReady);
    const mods = modComparison(ctx, b, { onReady: (ready) => { modsReady = ready; syncConfirm(); } });
    const ack = ui.h('div');
    function resetAck() {
      opts.ack = false;
      fill(ack, ui.checkbox({ label: t('backups.rs.ack', { time: fmt.duration(lostS) }),
        onChange: (v) => { opts.ack = v; syncConfirm(); } }));
      syncConfirm();
    }
    resetAck();
    const body = ui.h('div', { class: 'stack gap12 bk-restore' }, steps, info, mods.host, extra, ack);
    const m = ui.modal({
      title: t('backups.rs.title', { date: fmt.dateTime(b.ts) }),
      subtitle: lostS > 60 ? t('backups.rs.lost', { time: fmt.duration(lostS) }) : t('backups.rs.lostNone'),
      icon: 'undo', tone: 'warn', role: 'alertdialog', size: 'wide', body,
      footLeft: t('backups.rs.duration'), onClose: mods.dispose,
      actions: [
        { label: t('b.cancel'), variant: 'ghost', onClick: () => true },
        { label: t('backups.rs.confirm'), variant: 'danger', icon: 'undo', disabled: true, onClick: async () => {
          if (!opts.ack || !modsReady) return false;
          if (!await mods.confirm() || !opts.ack || disposed) return false;
          const parts = ['saves', ...(opts.config ? ['config'] : []), ...(opts.cluster ? ['cluster'] : [])];
          const res = await api.post(`/api/backups/${encodeURIComponent(b.id)}/restore`,
            { server_id: sid, stop: running, countdown_min: running ? opts.countdown : 0, parts, confirm: true, preview_token: preview.token,
              ...(opts.leaveStopped ? { start_after: false } : {}) });
          const j = jobOf(res);
          if (j) trackJob(j); else load(true);
          ui.toast({ level: 'info', text: t('backups.toast.restoreStarted') });
          return true;
        } },
      ],
    });
    okBtn = m.buttons[1];
    syncConfirm();
  }

  async function undoRestore(prePath, playerId) {
    await load(true);
    if (disposed) return;
    const name = String(prePath).split(/[\\/]/).pop().replace(/\.zip$/, '');
    const b = (data && data.backups || []).find((x) => String(x.id).endsWith(name) || x.file === name + '.zip');
    if (b && playerId) profiles.open(b, playerId);
    else if (b) restoreWizard(b);
    else ui.toast({ level: 'warn', text: t('backups.toast.undoMissing') });
  }

  async function doDownload(b) {
    if (!await ui.confirm({
      title: t('backups.check.private'), body: t('backups.check.privateHint'), risk: 'medium',
      confirmLabel: t('backups.download'), cancelLabel: t('b.cancel'), icon: 'lock',
    })) return;
    ui.toast({ level: 'info', text: t('backups.toast.downloading'), timeout: 3000 });
    try { await api.download(`/api/backups/${encodeURIComponent(b.id)}/download`, b.file || undefined); }
    catch (e) { ui.errorToast(e); }
  }
  async function doDelete(b) {
    const ok = await ui.confirm({
      title: t('backups.del.title', { date: fmt.dateTime(b.ts) }),
      body: b.protected ? t('backups.del.bodyProtected') : t('backups.del.body'),
      risk: b.protected ? 'high' : 'medium', checkbox: b.protected ? t('backups.del.check') : null,
      confirmLabel: t('backups.del.confirm'), cancelLabel: t('b.cancel'), icon: 'trash',
    });
    if (!ok) return;
    try {
      await api.del(`/api/backups/${encodeURIComponent(b.id)}`);
      ui.toast({ level: 'success', text: t('backups.toast.deleted') });
      load(true);
    } catch (e) { ui.errorToast(e); }
  }

  function settingsModal() {
    const s = { every_min: 60, keep_last: 24, keep_daily: 7, keep_weekly: 4, on_stop: true, before_update: true, include_cluster: true, dir: '', ...settings() };
    const avg = (() => { const bs = (data && data.backups) || []; return bs.length ? bs.reduce((a, b) => a + (b.size || 0), 0) / bs.length : 0; })();
    const est = ui.h('div', { class: 'hint bk-est' });
    const errs = {};
    const updEst = () => {
      const n = (Number(s.keep_last) || 0) + (Number(s.keep_daily) || 0) + (Number(s.keep_weekly) || 0);
      est.textContent = avg ? t('backups.set.estimate', { n, size: fmt.bytes(avg * n) }) : t('backups.set.estimateNone', { n });
    };
    const num = (key, label, help, min, max) => {
      const inp = ui.input({ type: 'number', value: s[key], min, max, step: 1, inputmode: 'numeric', onInput: (v) => {
        const n = Number(v);
        const bad = v === '' || !Number.isInteger(n) || n < min || n > max;
        f.setError(bad ? t('backups.set.range', { min, max }) : '');
        errs[key] = bad; if (!bad) s[key] = n; updEst();
      } });
      const f = ui.field({ label, help, input: inp });
      return f;
    };
    const every = ui.select({ options: EVERY.map((m) => ({ value: m, label: m ? t('backups.set.everyOpt', { time: fmt.duration(m * 60) }) : t('backups.set.everyOff') })),
      value: EVERY.includes(Number(s.every_min)) ? Number(s.every_min) : 60, onChange: (v) => { s.every_min = Number(v); } });
    if (!EVERY.includes(Number(s.every_min)) && s.every_min) {
      every.appendChild(ui.h('option', { value: String(s.every_min) }, t('backups.set.everyOpt', { time: fmt.duration(s.every_min * 60) })));
      every.value = String(s.every_min);
    }
    const dirInp = ui.input({ value: s.dir || '', placeholder: (data && data.dir) || t('backups.set.dirDefault'), onInput: (v) => { s.dir = v.trim(); dirF.setError(/["]/.test(v) || /[\\/]$/.test(v.trim()) && v.trim().length > 3 ? t('backups.set.dirInvalid') : ''); }, cls: 'mono' });
    const dirF = ui.field({ label: t('backups.set.dir'), help: t('backups.set.dirHelp'), input: dirInp });
    updEst();
    const body = ui.h('div', { class: 'stack gap16 bk-set' },
      ui.field({ label: t('backups.set.every'), help: t('backups.set.everyHelp'), input: every }),
      ui.h('div', { class: 'grid g3 bk-keep' },
        num('keep_last', t('backups.set.keepLast'), t('backups.set.keepLastHelp'), 1, 500),
        num('keep_daily', t('backups.set.keepDaily'), t('backups.set.keepDailyHelp'), 0, 365),
        num('keep_weekly', t('backups.set.keepWeekly'), t('backups.set.keepWeeklyHelp'), 0, 104)),
      est,
      banner(ui, { tone: 'info', icon: 'lock', text: t('backups.set.protectedNote') }),
      ui.h('div', { class: 'stack' },
        ui.switchRow({ label: t('backups.set.onStop'), help: t('backups.set.onStopHelp'), checked: !!s.on_stop, onChange: (v) => { s.on_stop = v; } }),
        ui.switchRow({ label: t('backups.set.beforeUpdate'), help: t('backups.set.beforeUpdateHelp'), checked: !!s.before_update, onChange: (v) => { s.before_update = v; } }),
        ui.switchRow({ label: t('backups.set.cluster'), help: t('backups.set.clusterHelp'), checked: !!s.include_cluster, onChange: (v) => { s.include_cluster = v; } })),
      dirF);
    ui.modal({
      title: t('backups.set.title'), icon: 'cog', size: 'wide', body,
      actions: [
        { label: t('b.cancel'), variant: 'ghost', onClick: () => true },
        { label: t('b.save'), variant: 'primary', icon: 'check', onClick: async () => {
          if (Object.values(errs).some(Boolean)) return false;
          const res = await api.patch(base, { backup: s });
          if (ctx.store.patchServer) ctx.store.patchServer(sid, { backup: (res && res.backup) || s });
          ui.toast({ level: 'success', text: t('backups.toast.settingsSaved') });
          load(true);
          return true;
        } },
      ],
    });
  }

  // ---------- live
  const reload = debounce(() => load(true), 500);
  const unsub = ctx.store.subscribe((state, reason) => { if (reason === 'job' && !jobId) renderJob(); });
  const tick = setInterval(() => { if (data && !document.hidden) renderStats(); }, 30000);
  render();
  let previewId;
  try {
    const key = 'studio.restorePreview.' + sid;
    const requested = sessionStorage.getItem(key);
    if (requested) sessionStorage.removeItem(key);
    previewId = requested;
  } catch { /* No storage access: open the ordinary backup list. */ }
  load().then(() => {
    if (!previewId || disposed || !data) return;
    const b = data.backups.find(row => row.id === previewId && !row.invalid && !row.recovery_only);
    if (b) restoreWizard(b);
  });

  return {
    unmount() { disposed = true; profiles.dispose(); trialActions.dispose(); unsub && unsub(); clearInterval(tick); reload.cancel(); },
    onEvent(ev) {
      if (!forMe(ev, ctx)) return;
      if (ev.type === 'backup') reload();
      else if (ev.type === 'job' && ev.data && JOB_KINDS.includes(ev.data.kind) && ['done', 'failed'].includes(ev.data.state)) reload();
      else if (ev.type === 'config') reload();
    },
  };
}
