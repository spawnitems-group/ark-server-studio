// Schedules & watchdog: crash protection, automation switches, 24 h timeline, schedule list with live countdowns,
// builder with templates (daily restart, backup every 2 h, update check every 30 min, custom).
import { pageRoot, pageHead, banner, rt, srv, fill, listOf, forMe, fmt, tx, clock, debounce } from './b_common.js';

export const meta = {
  id: 'schedules', scope: 'server', group: 'server', icon: 'clock', titleKey: 'nav.schedules', order: 60,
  badge: (state, sid) => {
    const r = state && state.runtimes && state.runtimes[sid];
    return r && r.watchdog && r.watchdog.suspended ? { text: '!', tone: 'warn' } : null;
  },
};

const KINDS = ['restart', 'backup', 'trial', 'update', 'stop', 'start', 'broadcast', 'rcon'];
const KIND_ICON = { restart: 'restart', backup: 'archive', trial: 'shield', update: 'pkg', stop: 'stop', start: 'play', broadcast: 'send', rcon: 'terminal' };
const KIND_TL = { restart: 'r', stop: 'r', backup: 'b', trial: 'b', update: 'u', start: 'u', broadcast: 'm', rcon: 'm' };
const WARNABLE = new Set(['restart', 'stop', 'update']);
const EVERY_OPTS = [15, 30, 60, 120, 180, 240, 360, 480, 720, 1440];
const CD_OPTS = [0, 1, 5, 10, 15, 30];
const DAY_ORDER = [0, 1, 2, 3, 4, 5, 6]; // 0 = Monday (backend convention)

export function mount(el, ctx) {
  const { ui, t, api } = ctx;
  const sid = ctx.serverId;
  pageRoot(el, 'schedules');
  const base = `/api/servers/${encodeURIComponent(sid)}`;
  let list = null; let nextRuns = []; let err = null; let disposed = false;

  const newBtn = ui.button({ label: t('schedules.new'), icon: 'plus', variant: 'primary', onClick: () => editor(null) });
  el.appendChild(pageHead(ui, t('schedules.title'), t('schedules.lead'), [newBtn]));

  const wdHost = ui.h('div', { class: 'sc-wd' });
  const tlHost = ui.h('div');
  const listHost = ui.h('div');
  const autoHost = ui.h('div');
  el.append(wdHost, tlHost, listHost, autoHost);

  // ---------- helpers
  const dayName = (d, style = 'short') => {
    const dt = new Date(2024, 0, 1 + d); // 2024-01-01 was a Monday
    return new Intl.DateTimeFormat(ctx.lang === 'de' ? 'de-DE' : 'en-GB', { weekday: style }).format(dt).replace(/\.$/, '');
  };
  const kindName = (k) => t('schedules.kind.' + k);
  const nameOf = (s) => s.label || kindName(s.kind);
  function describe(s) {
    const parts = [];
    const days = Array.isArray(s.days) && s.days.length ? [...s.days].sort() : DAY_ORDER;
    if (s.every_min) {
      parts.push(t('schedules.desc.every', { time: fmt.duration(s.every_min * 60) }));
    } else if (s.at) {
      let dayTxt;
      if (days.length === 7) dayTxt = t('schedules.desc.daily');
      else if (days.join() === '0,1,2,3,4') dayTxt = t('schedules.desc.weekdays');
      else if (days.join() === '5,6') dayTxt = t('schedules.desc.weekends');
      else dayTxt = days.map((d) => dayName(d)).join(', ');
      parts.push(t('schedules.desc.at', { days: dayTxt, time: s.at }));
    }
    if (WARNABLE.has(s.kind)) parts.push(s.countdown_min ? t('schedules.desc.warns', { n: s.countdown_min }) : t('schedules.desc.noWarn'));
    if (s.kind === 'restart' || s.kind === 'stop') parts.push(t('schedules.desc.saves'));
    if (s.only_if_empty) parts.push(t('schedules.desc.ifEmpty'));
    if (s.kind === 'rcon' && s.command) parts.push(t('schedules.desc.runs', { cmd: s.command }));
    if (s.kind === 'broadcast' && s.command) parts.push('„' + s.command + '“');
    if (s.kind === 'backup') { const b = srv(ctx) && srv(ctx).backup; if (b && b.keep_last) parts.push(t('schedules.desc.keeps', { n: b.keep_last })); }
    return parts.join(' · ');
  }
  function nextOf(s) {
    if (!s.enabled) return null;
    const nr = nextRuns.find((n) => n.id === s.id || n.schedule_id === s.id);
    if (nr) return fmt.toMs(nr.at ?? nr.next ?? nr.ts);
    if (s.next_run) return fmt.toMs(s.next_run);
    const occ = occurrences(s, Date.now(), Date.now() + 8 * 86400000);
    return occ.length ? occ[0] : null;
  }
  function occurrences(s, from, to) {
    const out = [];
    if (!s.enabled) return out;
    if (s.every_min) {
      const nr = nextRuns.find((n) => n.id === s.id || n.schedule_id === s.id);
      let tms = nr ? fmt.toMs(nr.at) : from + s.every_min * 60000;
      while (tms < to && out.length < 200) { if (tms >= from) out.push(tms); tms += s.every_min * 60000; }
      return out;
    }
    if (!s.at || !/^\d{1,2}:\d{2}$/.test(s.at)) return out;
    const [hh, mm] = s.at.split(':').map(Number);
    const days = Array.isArray(s.days) && s.days.length ? s.days : DAY_ORDER;
    const d0 = new Date(from); d0.setHours(0, 0, 0, 0);
    for (let i = 0; i < 9; i++) {
      const d = new Date(d0.getTime()); d.setDate(d0.getDate() + i); d.setHours(hh, mm, 0, 0);
      const wd = (d.getDay() + 6) % 7;
      if (days.includes(wd) && d.getTime() >= from && d.getTime() < to) out.push(d.getTime());
    }
    return out;
  }

  // ---------- data
  async function load() {
    try {
      const res = await api.get(`${base}/schedules`);
      list = listOf(res, 'schedules').map((s) => ({ ...s }));
      nextRuns = listOf(res && res.next_runs);
      err = null;
    } catch (e) { err = e; }
    if (!disposed) render();
  }
  async function saveList(next, okText) {
    const clean = next.map(({ next_run, last_run, last_result, ...s }) => s);
    const res = await api.put(`${base}/schedules`, { schedules: clean });
    list = res && Array.isArray(res.schedules) ? res.schedules : Array.isArray(res) ? res : next;
    if (res && res.next_runs) nextRuns = listOf(res.next_runs);
    if (!disposed) render();
    if (okText) ui.toast({ level: 'success', text: okText });
    return true;
  }
  async function patchServer(patch, okText) {
    const res = await api.patch(base, patch);
    if (ctx.store.patchServer) ctx.store.patchServer(sid, res && typeof res === 'object' && res.id ? res : patch);
    if (okText) ui.toast({ level: 'success', text: okText, timeout: 2500 });
    return true;
  }

  // ---------- render
  function render() { renderWatchdog(); renderTimeline(); renderList(); renderAuto(); }

  function renderWatchdog() {
    const s = srv(ctx) || {};
    const wd = { enabled: true, hang_detection: true, max_restarts: 3, window_min: 30, ...(s.watchdog || {}) };
    const r = rt(ctx) || {};
    const rw = r.watchdog || {};
    const on = !!wd.enabled;
    const status = rw.suspended ? ui.badge(t('schedules.wd.suspended'), 'warn', 'pause') : on ? ui.badge(t('schedules.wd.active'), 'ok', 'check') : ui.badge(t('schedules.wd.off'), 'neutral');
    const sw = ui.switch({ checked: on, label: t('schedules.wd.title'), onChange: async (v) => {
      try { await patchServer({ watchdog: { ...wd, enabled: v } }, v ? t('schedules.wd.onToast') : t('schedules.wd.offToast')); renderWatchdog(); return true; }
      catch (e) { ui.errorToast(e); return false; }
    } });
    const details = ui.h('div', { class: 'sc-wd-meta subtle' },
      ui.h('span', null, t('schedules.wd.restarts'), ' ', ui.h('strong', { text: String(rw.restarts_in_window ?? 0) })),
      r.last_crash ? ui.h('span', { text: t('schedules.wd.lastCrash', { when: fmt.when(r.last_crash.at) }) }) : null);
    const advId = 'sc-wd-adv';
    const advBtn = ui.h('button', { class: 'btn btn-ghost btn-sm sc-adv-t', type: 'button', 'aria-expanded': 'false', 'aria-controls': advId }, ui.icon('chevr', { size: 'sm' }), t('schedules.wd.adjust'));
    const maxIn = ui.input({ type: 'number', value: wd.max_restarts, min: 1, max: 20, step: 1, cls: 'num', ariaLabel: t('schedules.wd.maxRestarts') });
    const winIn = ui.input({ type: 'number', value: wd.window_min, min: 5, max: 1440, step: 5, cls: 'num', ariaLabel: t('schedules.wd.window') });
    const advErr = ui.h('div', { class: 'field-err', role: 'alert' });
    const saveAdv = ui.button({ label: t('b.save'), size: 'sm', variant: 'secondary', onClick: async () => {
      const m = Number(maxIn.value); const w = Number(winIn.value);
      if (!Number.isInteger(m) || m < 1 || m > 20 || !Number.isInteger(w) || w < 5 || w > 1440) { advErr.textContent = t('schedules.wd.invalid'); return; }
      advErr.textContent = '';
      await patchServer({ watchdog: { ...wd, max_restarts: m, window_min: w } }, t('b.saved'));
      renderWatchdog();
    } });
    const adv = ui.h('div', { class: 'sc-wd-adv', id: advId, hidden: true },
      ui.switchRow({ label: t('schedules.wd.hang'), help: t('schedules.wd.hangHelp'), checked: !!wd.hang_detection, onChange: async (v) => {
        try { await patchServer({ watchdog: { ...wd, hang_detection: v } }, t('b.saved')); return true; } catch (e) { ui.errorToast(e); return false; }
      } }),
      ui.h('div', { class: 'sc-wd-nums' },
        ui.h('div', { class: 'sc-inline' }, ui.h('span', { text: t('schedules.wd.maxRestartsPre') }), maxIn, ui.h('span', { text: t('schedules.wd.maxRestartsMid') }), winIn, ui.h('span', { text: t('schedules.wd.maxRestartsPost') })),
        saveAdv),
      advErr);
    advBtn.addEventListener('click', () => { const open = adv.hidden; adv.hidden = !open; advBtn.setAttribute('aria-expanded', String(open)); advBtn.classList.toggle('open', open); });
    const resume = rw.suspended ? banner(ui, { tone: 'warn', title: t('schedules.wd.suspendedTitle'), text: t('schedules.wd.suspendedText', { n: wd.max_restarts, min: wd.window_min }),
      actions: [ui.button({ label: t('schedules.wd.openLogs'), size: 'sm', variant: 'secondary', icon: 'file', onClick: () => ctx.navigate(`#/s/${sid}/logs`) })] }) : null;
    fill(wdHost, ui.h('section', { class: 'card sc-wd-card', 'aria-labelledby': 'sc-wd-h' },
      ui.h('div', { class: 'sc-wd-row' },
        ui.h('div', { class: 'sc-wd-ic' + (on ? ' on' : '') }, ui.icon('shield', { size: 'lg' })),
        ui.h('div', { class: 'sc-wd-body' },
          ui.h('div', { class: 'row gap8 wrap' }, ui.h('h3', { id: 'sc-wd-h', text: t('schedules.wd.title') }), status),
          ui.h('p', { class: 'muted', text: on ? (wd.hang_detection ? t('schedules.wd.text', { n: wd.max_restarts, min: wd.window_min }) : t('schedules.wd.textNoHang', { n: wd.max_restarts, min: wd.window_min })) : t('schedules.wd.textOff') }),
          details, resume, advBtn, adv),
        sw)));
  }

  function renderTimeline() {
    if (!list) { fill(tlHost); return; }
    const now = Date.now(); const end = now + 86400000;
    const evs = [];
    for (const s of list) for (const tms of occurrences(s, now, end)) evs.push({ s, tms });
    const tl = ui.h('div', { class: 'timeline', role: 'list', 'aria-label': t('schedules.tl.aria', { count: evs.length, n: evs.length }) }, ui.h('div', { class: 'axis', 'aria-hidden': 'true' }));
    const nowEl = ui.h('div', { class: 'now', 'data-l': t('schedules.tl.now'), 'aria-hidden': 'true' }); nowEl.style.left = '0%';
    tl.appendChild(nowEl);
    const first = new Date(now); first.setMinutes(0, 0, 0); first.setHours(first.getHours() + (3 - (first.getHours() % 3)));
    for (let tms = first.getTime(); tms < end - 3600000; tms += 3 * 3600000) {
      const tk = ui.h('div', { class: 'tick', 'aria-hidden': 'true', text: fmt.time(tms) }); tk.style.left = ((tms - now) / 864000).toFixed(2) + '%';
      tl.appendChild(tk);
    }
    const seen = new Set();
    for (const e of evs.sort((a, b) => a.tms - b.tms).slice(0, 60)) {
      const cls = KIND_TL[e.s.kind] || 'm';
      const pos = (e.tms - now) / 864000;
      const key = cls + Math.round(pos);
      if (seen.has(key)) continue; seen.add(key);
      const label = `${nameOf(e.s)} · ${fmt.when(e.tms)}`;
      const ev = ui.h('span', { class: 'ev ' + cls, tabindex: '0', role: 'listitem', title: label, 'aria-label': label }, ui.icon(KIND_ICON[e.s.kind] || 'clock'));
      ev.style.left = pos.toFixed(2) + '%';
      tl.appendChild(ev);
    }
    const kinds = [...new Set(evs.map((e) => e.s.kind))];
    const legend = ui.h('div', { class: 'sc-legend' }, kinds.map((k) => ui.h('span', { class: 'sc-lg' }, ui.h('i', { class: 'dot ' + (KIND_TL[k] || 'm') }), kindName(k))));
    fill(tlHost, ui.h('section', { class: 'card sc-tl', 'aria-labelledby': 'sc-tl-h' },
      ui.h('div', { class: 'card-h' }, ui.h('h3', { id: 'sc-tl-h', text: t('schedules.tl.title') }), evs.length ? ui.h('div', { class: 'r hint hide-m', text: t('schedules.tl.hint') }) : null),
      ui.h('div', { class: 'card-b' }, evs.length ? ui.h('div', { class: 'sc-tl-scroll' }, tl, legend) : ui.h('p', { class: 'muted sc-tl-empty', text: t('schedules.tl.empty') }))));
  }

  function renderList() {
    if (err && !list) { fill(listHost, ui.h('section', { class: 'card' }, ui.errorState(err, () => load()))); return; }
    if (!list) { fill(listHost, ui.h('section', { class: 'card' }, ui.h('div', { class: 'card-b' }, ui.loading({ lines: 4 })))); return; }
    const head = ui.h('div', { class: 'card-h' }, ui.h('h3', { id: 'sc-list-h', text: t('schedules.list') }));
    if (!list.length) {
      fill(listHost, ui.h('section', { class: 'card', 'aria-labelledby': 'sc-list-h' }, head,
        ui.empty({ icon: 'clock', title: t('schedules.empty.title'), text: t('schedules.empty.text'),
          actions: templates().slice(0, 3).map((tp) => ui.button({ label: tp.title, icon: KIND_ICON[tp.s.kind], variant: 'secondary', onClick: () => addTemplate(tp) })) })));
      return;
    }
    const rows = list.map((s, i) => {
      const cd = ui.h('div', { class: 'sc-cd' });
      updCd(cd, s);
      const edit = ui.button({ icon: 'wrench', size: 'sm', variant: 'ghost', ariaLabel: t('schedules.editName', { name: nameOf(s) }), onClick: () => editor(i) });
      const sw = ui.switch({ checked: !!s.enabled, label: t('schedules.toggleName', { name: nameOf(s) }), onChange: async (v) => {
        const next = list.map((x, j) => (j === i ? { ...x, enabled: v } : x));
        try {
          await saveList(next);
          ui.toast({ level: 'success', text: v ? t('schedules.toast.on', { name: nameOf(s) }) : t('schedules.toast.paused', { name: nameOf(s) }),
            action: { label: t('b.undo'), onClick: () => saveList(list.map((x, j) => (j === i ? { ...x, enabled: !v } : x))).catch((e) => ui.errorToast(e)) } });
          return true;
        } catch (e) { ui.errorToast(e); return false; }
      } });
      const last = s.last_run ? ui.h('div', { class: 'sc-last subtle' }, t('schedules.last', { when: fmt.when(s.last_run) }), s.last_result ? ' · ' + tx(t, 'schedules.result.' + s.last_result, null, s.last_result) : '') :
        !s.enabled ? ui.h('div', { class: 'sc-last subtle', text: t('schedules.paused') }) : null;
      return ui.h('div', { class: 'sched' + (s.enabled ? '' : ' off') },
        ui.h('div', { class: 'ic', 'aria-hidden': 'true' }, ui.icon(KIND_ICON[s.kind] || 'clock')),
        ui.h('div', { class: 'sc-main' }, ui.h('div', { class: 't', text: nameOf(s) }), ui.h('div', { class: 'w', text: describe(s) }), last),
        ui.h('div', { class: 'when' }, cd),
        ui.h('div', { class: 'row gap8 sc-ctl' }, edit, sw));
    });
    fill(listHost, ui.h('section', { class: 'card sc-list', 'aria-labelledby': 'sc-list-h' }, head, ui.h('div', { class: 'sc-rows' }, rows),
      ui.h('div', { class: 'card-f' }, ui.button({ label: t('schedules.new'), icon: 'plus', size: 'sm', variant: 'ghost', onClick: () => editor(null) }))));
  }
  function updCd(cd, s) {
    const nx = s ? nextOf(s) : null;
    if (!nx) { fill(cd, ui.h('span', { class: 'subtle', text: '—' })); return; }
    const secs = (nx - Date.now()) / 1000;
    fill(cd, ui.h('span', { class: 'subtle sc-cd-l', text: t('schedules.nextIn') }), ui.h('span', { class: 'cd', text: secs > 0 ? clock(secs) : t('schedules.now') }));
    cd.title = fmt.dateTime(nx);
  }

  function renderAuto() {
    const s = srv(ctx) || {};
    const ml = s.messages_lang || 'de';
    const sample = { de: 'Server-Neustart in 15 Minuten!', en: 'Server restart in 15 minutes!' };
    const prev = ui.h('span', { class: 'mono' });
    const setPrev = (v) => { prev.textContent = v === 'en' ? sample.en : v === 'both' ? sample.de + ' / ' + sample.en : sample.de; };
    setPrev(ml);
    fill(autoHost, ui.h('section', { class: 'card sc-auto', 'aria-labelledby': 'sc-auto-h' },
      ui.h('div', { class: 'card-h' }, ui.h('h3', { id: 'sc-auto-h', text: t('schedules.auto.title') })),
      ui.h('div', { class: 'card-b stack gap16' },
        ui.switchRow({ label: t('schedules.auto.empty'), help: t('schedules.auto.emptyHelp'), checked: !!s.restart_when_empty, onChange: async (v) => {
          try { await patchServer({ restart_when_empty: v }, t('b.saved')); return true; } catch (e) { ui.errorToast(e); return false; }
        } }),
        ui.h('div', { class: 'sc-lang' },
          ui.h('div', { class: 'switch-row-t' }, ui.h('div', { class: 'lbl', id: 'sc-ml-l', text: t('schedules.auto.lang') }), ui.h('div', { class: 'hint', text: t('schedules.auto.langHelp') })),
          ui.segmented({ labelledby: 'sc-ml-l', size: 'sm', value: ml, options: [
            { value: 'de', label: 'Deutsch' }, { value: 'en', label: 'English' }, { value: 'both', label: t('schedules.auto.both') }],
          onChange: (v) => { setPrev(v); patchServer({ messages_lang: v }, t('b.saved')).catch((e) => ui.errorToast(e)); } })),
        ui.h('div', { class: 'hint sc-preview' }, ui.icon('msg', { size: 'xs' }), ui.h('span', { text: t('schedules.auto.preview') }), prev),
        ui.h('div', { class: 'hint' }, t('schedules.auto.updatesHint'), ' ',
          ui.h('a', { href: `#/s/${encodeURIComponent(sid)}/updates`, text: t('schedules.auto.updatesLink') })))));
  }

  // ---------- templates & editor
  function templates() {
    return [
      { id: 'restart', title: t('schedules.tpl.restart'), desc: t('schedules.tpl.restartDesc'), s: { kind: 'restart', at: '05:00', every_min: null, days: DAY_ORDER.slice(), countdown_min: 15, only_if_empty: false, label: t('schedules.tpl.restartLabel') } },
      { id: 'backup', title: t('schedules.tpl.backup'), desc: t('schedules.tpl.backupDesc'), s: { kind: 'backup', at: null, every_min: 120, days: DAY_ORDER.slice(), countdown_min: 0, only_if_empty: false, label: t('schedules.tpl.backupLabel') } },
      { id: 'trial', title: t('schedules.tpl.trial'), desc: t('schedules.tpl.trialDesc'), s: { kind: 'trial', at: '04:00', every_min: null, days: [2], countdown_min: 0, only_if_empty: true, label: t('schedules.tpl.trial') } },
      { id: 'update', title: t('schedules.tpl.update'), desc: t('schedules.tpl.updateDesc'), s: { kind: 'update', at: null, every_min: 30, days: DAY_ORDER.slice(), countdown_min: 15, only_if_empty: false, label: t('schedules.tpl.updateLabel') } },
      { id: 'custom', title: t('schedules.tpl.custom'), desc: t('schedules.tpl.customDesc'), s: { kind: 'restart', at: '04:00', every_min: null, days: DAY_ORDER.slice(), countdown_min: 5, only_if_empty: false, label: '' } },
    ];
  }
  async function addTemplate(tp) {
    if (tp.id === 'trial') return editor(null, tp);
    try { await saveList([...(list || []), { ...tp.s, id: genId(), enabled: true, command: '' }], t('schedules.toast.added', { name: tp.s.label || tp.title })); }
    catch (e) { ui.errorToast(e); }
  }
  const genId = () => 'j_' + Math.random().toString(16).slice(2, 10);

  function editor(index, template = null) {
    const isNew = index == null;
    const orig = isNew ? null : list[index];
    const seed = template || templates()[0];
    const st = isNew ? { ...seed.s, days: seed.s.days.slice(), id: genId(), enabled: true, command: '' }
      : { days: DAY_ORDER.slice(), countdown_min: 0, command: '', label: '', ...orig, days: Array.isArray(orig.days) && orig.days.length ? orig.days.slice() : DAY_ORDER.slice() };
    let mode = st.every_min ? 'every' : 'at';
    const times = [st.at || '05:00'];
    let tplId = isNew ? seed.id : null;
    const body = ui.h('div', { class: 'stack gap16 sc-editor' });
    const summary = ui.h('div', { class: 'sc-summary', 'aria-live': 'polite' });
    let cmdF = null;

    const build = () => {
      fill(body);
      if (isNew) {
        body.appendChild(ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: t('schedules.ed.template') }),
          ui.choices({ cls: 'sc-tpls', ariaLabel: t('schedules.ed.template'), value: tplId,
            options: templates().map((tp) => ({ value: tp.id, title: tp.title, desc: tp.desc })),
            onChange: (v) => { tplId = v; const tp = templates().find((x) => x.id === v); Object.assign(st, tp.s, { days: tp.s.days.slice() }); mode = st.every_min ? 'every' : 'at'; times.length = 0; times.push(st.at || '05:00'); build(); } })));
      }
      const kindSel = ui.select({ options: KINDS.map((k) => ({ value: k, label: kindName(k) })), value: st.kind, onChange: (v) => { st.kind = v; if (v === 'trial') st.only_if_empty = true; tplId = 'custom'; build(); } });
      const labelIn = ui.input({ value: st.label || '', placeholder: kindName(st.kind), maxlength: 60, onInput: (v) => { st.label = v; upd(); } });
      body.appendChild(ui.h('div', { class: 'grid g2 sc-g' },
        ui.field({ label: t('schedules.ed.what'), input: kindSel, help: t('schedules.kindHelp.' + st.kind) }),
        ui.field({ label: t('schedules.ed.label'), input: labelIn, help: t('schedules.ed.labelHelp') })));
      cmdF = null;
      if (st.kind === 'rcon' || st.kind === 'broadcast') {
        const cmdIn = ui.input({ value: st.command || '', cls: st.kind === 'rcon' ? 'mono' : '', maxlength: 240,
          placeholder: st.kind === 'rcon' ? 'SaveWorld' : t('schedules.ed.messagePh'), onInput: (v) => { st.command = v; cmdF.setError(''); upd(); } });
        cmdF = ui.field({ label: st.kind === 'rcon' ? t('schedules.ed.command') : t('schedules.ed.message'), input: cmdIn, help: st.kind === 'rcon' ? t('schedules.ed.commandHelp') : null });
        body.appendChild(cmdF);
      }
      const whenSeg = ui.segmented({ labelledby: 'sc-when-l', value: mode, options: [{ value: 'at', label: t('schedules.ed.atTime'), icon: 'clock' }, { value: 'every', label: t('schedules.ed.every'), icon: 'refresh' }],
        onChange: (v) => { mode = v; if (v === 'every' && !st.every_min) st.every_min = st.kind === 'update' ? 30 : 120; build(); } });
      body.appendChild(ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', id: 'sc-when-l', text: t('schedules.ed.when') }), whenSeg));
      if (mode === 'at') {
        const tl = ui.h('div', { class: 'sc-times' });
        times.forEach((tm, i) => {
          const inp = ui.h('input', { class: 'input sc-time', type: 'time', value: tm, required: true, 'aria-label': t('schedules.ed.timeN', { n: i + 1 }) });
          inp.addEventListener('input', () => { times[i] = inp.value; upd(); });
          const rm = times.length > 1 ? ui.button({ icon: 'x', size: 'sm', variant: 'ghost', ariaLabel: t('schedules.ed.removeTime', { time: tm }), onClick: () => { times.splice(i, 1); build(); } }) : null;
          tl.appendChild(ui.h('div', { class: 'sc-time-w' }, inp, rm));
        });
        if (isNew && times.length < 6) tl.appendChild(ui.button({ label: t('schedules.ed.addTime'), icon: 'plus', size: 'sm', variant: 'ghost', onClick: () => { times.push('12:00'); build(); } }));
        body.appendChild(ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: t('schedules.ed.times') }), tl,
          ui.h('div', { class: 'hint', text: isNew ? t('schedules.ed.timesHelp') : t('schedules.ed.timesHelpEdit') })));
        const dayBtns = DAY_ORDER.map((d) => {
          const b = ui.h('button', { type: 'button', class: 'chip sc-day', 'aria-pressed': String(st.days.includes(d)), title: dayName(d, 'long'), 'aria-label': dayName(d, 'long') }, dayName(d));
          b.addEventListener('click', () => {
            const on = !st.days.includes(d);
            st.days = on ? [...st.days, d].sort() : st.days.filter((x) => x !== d);
            b.setAttribute('aria-pressed', String(on)); upd();
          });
          return b;
        });
        const quick = (lbl, ds) => ui.button({ label: lbl, size: 'sm', variant: 'ghost', onClick: () => { st.days = ds.slice(); build(); } });
        body.appendChild(ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', id: 'sc-days-l', text: t('schedules.ed.days') }),
          ui.h('div', { class: 'chips', role: 'group', 'aria-labelledby': 'sc-days-l' }, dayBtns),
          ui.h('div', { class: 'row gap4 wrap sc-dayq' }, quick(t('schedules.ed.everyDay'), DAY_ORDER), quick(t('schedules.ed.weekdays'), [0, 1, 2, 3, 4]), quick(t('schedules.ed.weekends'), [5, 6]))));
      } else {
        const intervals = st.kind === 'trial' ? EVERY_OPTS.filter(m => m >= 360) : EVERY_OPTS;
        if (!intervals.includes(st.every_min)) st.every_min = st.kind === 'trial' ? 1440 : st.kind === 'update' ? 30 : 120;
        const evSel = ui.select({ options: intervals.map((m) => ({ value: m, label: t('schedules.ed.everyOpt', { time: fmt.duration(m * 60) }) })), value: st.every_min, onChange: (v) => { st.every_min = Number(v); upd(); } });
        body.appendChild(ui.field({ label: t('schedules.ed.interval'), input: evSel, help: st.kind === 'backup' ? t('schedules.ed.intervalBackup') : null }));
      }
      if (WARNABLE.has(st.kind)) {
        if (!CD_OPTS.includes(st.countdown_min)) st.countdown_min = 15;
        const cdSel = ui.select({ options: CD_OPTS.map((m) => ({ value: m, label: m ? t('schedules.ed.cdOpt', { n: m }) : t('schedules.ed.cdNone') })), value: st.countdown_min, onChange: (v) => { st.countdown_min = Number(v); upd(); } });
        body.appendChild(ui.h('div', { class: 'grid g2 sc-g' },
          ui.field({ label: t('schedules.ed.warn'), input: cdSel, help: t('schedules.ed.warnHelp') }),
          ui.h('div', { class: 'sc-empty-sw' }, ui.switchRow({ label: t('schedules.ed.ifEmpty'), help: t('schedules.ed.ifEmptyHelp'), checked: !!st.only_if_empty, onChange: (v) => { st.only_if_empty = v; upd(); } }))));
      }
      if (st.kind === 'trial') body.appendChild(banner(ui, {tone:'info', text:t('schedules.ed.trialNote')}));
      if (st.kind === 'trial') body.appendChild(ui.switchRow({label:t('schedules.ed.ifEmpty'), help:t('schedules.ed.trialEmpty'), checked:!!st.only_if_empty, onChange:v => { st.only_if_empty = v; upd(); }}));
      body.appendChild(summary);
      if (st.kind === 'update') body.appendChild(banner(ui, { tone: 'info', text: t('schedules.ed.updateNote') }));
      upd();
    };
    const upd = () => {
      const preview = { ...st, at: mode === 'at' ? times.filter(Boolean).join(', ') : null, every_min: mode === 'every' ? st.every_min : null };
      fill(summary, ui.icon('sparkle', { size: 'sm' }), ui.h('span', null, ui.h('strong', { text: nameOf(st) + ': ' }), describe(preview)));
    };
    build();

    const actions = [];
    if (!isNew) {
      actions.push({ label: t('schedules.ed.delete'), variant: 'danger-outline', icon: 'trash', onClick: async () => {
        const ok = await ui.confirm({ title: t('schedules.del.title', { name: nameOf(st) }), body: t('schedules.del.body'), risk: 'medium', confirmLabel: t('schedules.del.confirm') });
        if (!ok) return false;
        const removed = list[index];
        await saveList(list.filter((_, j) => j !== index));
        ui.toast({ level: 'success', text: t('schedules.toast.deleted'), action: { label: t('b.undo'), onClick: () => saveList([...list, removed]).catch((e) => ui.errorToast(e)) } });
        return true;
      } });
    }
    actions.push({ label: t('b.cancel'), variant: 'ghost', onClick: () => true });
    actions.push({ label: isNew ? t('schedules.ed.create') : t('b.save'), variant: 'primary', icon: 'check', onClick: async () => {
      if ((st.kind === 'rcon' || st.kind === 'broadcast') && !String(st.command || '').trim()) { if (cmdF) cmdF.setError(t('schedules.ed.required')); return false; }
      if (mode === 'at') {
        if (!times.length || times.some((x) => !/^\d{2}:\d{2}$/.test(x))) { ui.toast({ level: 'warn', text: t('schedules.ed.badTime') }); return false; }
        if (!st.days.length) { ui.toast({ level: 'warn', text: t('schedules.ed.noDays') }); return false; }
      }
      const baseS = { ...st, command: st.kind === 'rcon' || st.kind === 'broadcast' ? String(st.command || '').trim() : '', label: String(st.label || '').trim() };
      if (!WARNABLE.has(st.kind)) { baseS.countdown_min = 0; if (st.kind !== 'trial') baseS.only_if_empty = false; }
      const entries = mode === 'every' ? [{ ...baseS, at: null, every_min: st.every_min }]
        : [...new Set(times)].map((tm, i) => ({ ...baseS, id: i === 0 ? baseS.id : genId(), at: tm, every_min: null }));
      const next = isNew ? [...list, ...entries] : list.flatMap((x, j) => (j === index ? entries : [x]));
      await saveList(next, isNew ? t('schedules.toast.added', { name: nameOf(baseS) }) : t('b.saved'));
      return true;
    } });
    ui.modal({ title: isNew ? t('schedules.ed.newTitle') : t('schedules.ed.editTitle'), icon: isNew ? 'plus' : 'wrench', size: 'wide', body, actions });
  }

  // ---------- live
  const tick = setInterval(() => {
    if (document.hidden || !list) return;
    listHost.querySelectorAll('.sc-cd').forEach((cd, i) => updCd(cd, list[i]));
  }, 1000);
  const reload = debounce(load, 400);
  const sig = () => JSON.stringify([(srv(ctx) || {}).watchdog, (rt(ctx) || {}).watchdog, (rt(ctx) || {}).last_crash && rt(ctx).last_crash.at]);
  let lastSig = sig();
  const unsub = ctx.store.subscribe(() => {
    const now = sig();
    if (now !== lastSig) { lastSig = now; if (!wdHost.contains(document.activeElement)) renderWatchdog(); }
  });
  render();
  load();

  return {
    unmount() { disposed = true; clearInterval(tick); unsub && unsub(); reload.cancel(); },
    onEvent(ev) {
      if (!forMe(ev, ctx)) return;
      if (ev.type === 'schedule') reload();
    },
  };
}
