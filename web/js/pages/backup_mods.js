// Read-only view shared by the backup menu and restore confirmation.
import { banner, fill } from './b_common.js';

function modRows({ ui, t }, report) {
  const { h } = ui;
  const cell = (label, state) => h('div', { class: 'bkm-state' },
    h('div', { class: 'bkm-label', text: label }),
    state ? [h('div', { text: t('backups.mods.' + state.mode) + ' · #' + state.position }),
      h('div', { class: 'hint', text: state.file_id ? t('backups.mods.file', { id: state.file_id }) : t('backups.mods.noFile') })]
      : h('span', { class: 'hint', text: t('backups.mods.absent') }));
  const priority = (row) => row.flags.includes('missing') ? 0
    : row.flags.some((f) => f !== 'unknown') ? 1 : row.flags.length ? 2 : 3;
  const rows = [...report.rows].sort((a, b) => priority(a) - priority(b));
  return h('ul', { class: 'bkm-list', tabindex: '0', 'aria-label': t('backups.mods.details') },
    rows.map((row) => h('li', { class: 'bkm-row' },
      h('div', { class: 'bkm-id' },
        h('strong', { text: row.name || t('backups.mods.id', { id: row.id }) }),
        row.name ? h('div', { class: 'hint mono', text: t('backups.mods.id', { id: row.id }) }) : null,
        h('div', { class: 'bkm-flags' }, row.flags.map((f) => ui.badge(t('backups.mods.flag.' + f),
          f === 'missing' ? 'danger' : f === 'unknown' ? 'neutral' : 'warn')))),
      cell(t('backups.mods.before'), row.before),
      cell(t('backups.mods.now'), row.current))));
}

function render(ctx, report, standalone) {
  const { ui, t } = ctx;
  const { status, counts, source, rows } = report;
  if (status === 'unavailable') {
    return banner(ui, { tone: 'warn', title: t('backups.mods.unavailable'), text: t('backups.mods.noData') });
  }
  const tone = counts.missing ? 'danger' : status === 'match' ? 'ok' : 'warn';
  const summary = rows.length === 0 ? t('backups.mods.empty')
    : t('backups.mods.' + status, { n: counts.changed, total: rows.length });
  const chips = ['missing', 'extra', 'mode', 'order', 'version', 'unknown']
    .filter((flag) => counts[flag])
    .map((flag) => ui.badge(t('backups.mods.flag.' + flag) + ' · ' + counts[flag],
      flag === 'missing' ? 'danger' : flag === 'unknown' ? 'neutral' : 'warn'));
  const detail = rows.length ? ui.h('details', { class: 'bkm-details', open: standalone || status === 'changed' },
    ui.h('summary', { text: t('backups.mods.totals', { old: report.saved_count, now: report.current_count }) }),
    modRows(ctx, report)) : null;
  return ui.h('div', { class: 'stack gap8' },
    banner(ui, { tone, title: summary, text: counts.missing ? t('backups.mods.risk') : null,
      children: chips.length ? ui.h('div', { class: 'bkm-flags' }, chips) : null }),
    detail,
    ui.h('p', { class: 'hint', text: (source === 'legacy' ? t('backups.mods.legacy') + ' ' : '') +
      t('backups.mods.scope') }));
}

export function modComparison(ctx, backup, { standalone = false, onReady } = {}) {
  const { ui, t, api } = ctx;
  const host = ui.h('section', { class: 'bkm stack gap8', 'aria-label': t('backups.mods.title'), 'aria-live': 'polite' });
  const path = '/api/backups/' + encodeURIComponent(backup.id) + '/mods';
  let last = null;
  let pending = false;
  let closed = false;
  async function check(confirming = false) {
    if (pending || closed) return false;
    pending = true;
    onReady?.(false);
    if (!confirming) fill(host, ui.h('div', { class: 'hint', text: t('backups.mods.loading') }));
    try {
      const report = await api.get(path);
      if (closed) return false;
      const signature = JSON.stringify(report);
      const changed = confirming && signature !== last;
      last = signature;
      if (!confirming || changed) {
        fill(host, changed ? banner(ui, { tone: 'warn', text: t('backups.mods.refresh') }) : null,
          render(ctx, report, standalone));
        if (changed) host.scrollIntoView({ block: 'nearest' });
      }
      onReady?.(true);
      return !changed;
    } catch (e) {
      if (!closed) fill(host, banner(ui, { tone: 'warn', title: t('backups.mods.failed'), text: ui.errorText(e),
        actions: [ui.button({ label: t('backups.mods.retry'), size: 'sm', onClick: () => check() })] }));
      return false;
    } finally { pending = false; }
  }
  check();
  return { host, confirm: () => check(true), dispose: () => { closed = true; } };
}

export function openModComparison(ctx, backup) {
  const { ui, t } = ctx;
  const view = modComparison(ctx, backup, { standalone: true });
  ui.modal({
    title: t('backups.mods.title'), subtitle: backup.file || backup.id, size: 'wide', icon: 'puzzle',
    body: view.host, onClose: view.dispose,
    actions: [
      { label: t('b.close'), variant: 'ghost' },
      { label: t('backups.mods.manage'), icon: 'puzzle', variant: 'secondary',
        onClick: () => { ctx.navigate('#/s/' + encodeURIComponent(ctx.serverId) + '/mods'); return true; } },
    ],
  });
}
