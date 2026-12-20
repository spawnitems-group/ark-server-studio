// Independent of restore. Never sends a path, executable, port, password or mod list.
import { banner, fmt, tx } from './b_common.js';

export function trialActionsFor(ctx, sid, load) {
  const { ui, api, t, store } = ctx;
  const panel = ui.h('div', { class: 'bk-report', 'aria-live': 'polite' });
  let shown = '', dismissed = '', dialog = null, disposed = false;

  function latest() {
    return Object.values(store.state.jobs || {})
      .filter(j => j.kind === 'backup_trial' && j.server_id === sid)
      .sort((a, b) => b.started - a.started)[0];
  }

  function render() {
    const j = latest();
    if (!j || j.id === dismissed || shown === j.id + j.state) return;
    shown = j.id + j.state;
    const active = ['running', 'queued'].includes(j.state);
    if (active) {
      ui.replace(panel, ui.h('section', { class: 'card bk-jobcard' },
        ui.h('div', { class: 'card-b' }, ui.h('div', { class: 'row gap8 bk-job-t' },
          ui.icon('play', { size: 'sm' }), ui.h('strong', { text: t('trial.running') })),
        ui.jobProgress(j))));
      return;
    }
    const r = j.result || {};
    const ok = j.state === 'done';
    const failed = j.state === 'failed';
    const title = ok ? t(r.sim ? 'trial.simDone' : 'trial.done') : t(failed ? 'trial.failed' : 'trial.cancelled');
    const text = ok ? t('trial.result', { map: r.map, mods: r.mods, profiles: r.profiles, tribes: r.tribes,
      seconds: r.seconds, port: r.game_port }) : failed ? tx(t, j.error_key, r.params, j.error) : t('trial.cancelHint');
    const close = ui.button({ label: t('b.close'), size: 'sm', variant: 'ghost',
      onClick: () => { dismissed = j.id; ui.replace(panel); } });
    ui.replace(panel, banner(ui, { tone: ok ? 'ok' : failed ? 'danger' : 'info', title, text, actions: [close],
      children: ok ? ui.h('div', { class: 'hint' }, ui.h('div', { class: 'mono', text: r.file }),
        t(r.sim ? 'trial.simLimit' : 'trial.limit')) : null }));
  }

  async function show(b) {
    if (dialog || disposed) return;
    const path = '/api/backups/' + encodeURIComponent(b.id) + '/trial';
    let revision;
    const modal = ui.modal({
      title: t('trial.title'), icon: 'play', size: 'wide', subtitle: b.file,
      body: ui.h('div', { class: 'stack gap12' }, t('trial.step.plan'), ui.loading({ lines: 3 })),
      onClose: () => { dialog = null; },
      actions: [
        { label: t('b.cancel'), variant: 'ghost' },
        { label: t('trial.launch'), icon: 'play', variant: 'primary', disabled: true, onClick: async () => {
          const { job } = await api.post(path, { confirm: true, revision });
          if (!store.job(job.id)) store.upsertJob(job);
          if (!disposed) {
            render();
            panel.scrollIntoView({ block: 'nearest' });
            load(true);
          }
          return true;
        } },
      ],
    });
    dialog = modal;
    try {
      const plan = await api.get(path, { timeout: 90000 });
      if (disposed || dialog !== modal) return;
      revision = plan.revision;
      const disk = plan.required_bytes > plan.free_bytes;
      const ram = plan.available_mb != null && plan.ram_mb > plan.available_mb;
      const memory = n => fmt.bytes(n * 1024 * 1024);
      const message = disk ? 'trial.diskLow' : ram && plan.live ? 'trial.error.memory' : ram ? 'trial.ramLow' : null;
      modal.setBody(ui.h('div', { class: 'stack gap12' },
        banner(ui, { tone: 'info', title: t(plan.sim ? 'trial.simTitle' : 'trial.copyTitle'),
          text: t(plan.sim ? 'trial.simIntro' : 'trial.copyIntro') }),
        ui.dl([
          [t('trial.map'), plan.map],
          [t('trial.mods'), String(plan.mods)],
          [t('trial.disk'), t('trial.capacity', { need: fmt.bytes(plan.required_bytes), free: fmt.bytes(plan.free_bytes) })],
          !plan.sim && [t('trial.memory'), plan.available_mb == null ? memory(plan.ram_mb)
            : t('trial.capacity', { need: memory(plan.ram_mb), free: memory(plan.available_mb) })],
          [t('trial.timeout'), fmt.duration(plan.timeout_s)],
        ]),
        message ? banner(ui, { tone: 'warn', text: t(message) }) : null,
        ui.h('p', { class: 'muted', text: t('trial.isolation') }),
        !plan.sim ? ui.h('p', { class: 'hint', text: t('trial.network') }) : null));
      modal.buttons[1].setDisabled(disk || (ram && plan.live));
    } catch (e) {
      if (!disposed && dialog === modal) modal.setBody(banner(ui, { tone: 'danger', text: ui.errorText(e) }));
    }
  }

  const unsubscribe = store.subscribe((state, reason) => {
    if (reason === 'job' || reason === 'refresh' || reason === 'bootstrap') render();
  });
  render();
  const items = b => [{ label: t('trial.action'), icon: 'play', disabled: !!(b.invalid || b.recovery_only),
    onClick: () => show(b) }];
  items.panel = panel;
  items.dispose = () => { disposed = true; unsubscribe(); dialog?.close(false); };
  return items;
}
