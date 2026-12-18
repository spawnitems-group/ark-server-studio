// RCON console: history (↑/↓), autocomplete with descriptions, confirmation for risky commands,
// quick actions, and a live game-log fallback while RCON isn't available (never looks dead).
import { pageRoot, pageHead, banner, busy, rt, rconReady, fill, listOf, forMe, fmt, tx, copyText } from './b_common.js';

export const meta = { id: 'console', scope: 'server', group: 'tools', icon: 'terminal', titleKey: 'nav.console', order: 20 };

// Fallback command list (used if /api/rcon/commands is unavailable). risk: 0 harmless, 1 disruptive, 2 asks first
const LOCAL_CMDS = [
  ['SaveWorld', '', 0], ['ServerChat', '<message>', 0], ['Broadcast', '<message>', 0], ['ListPlayers', '', 0],
  ['GetChat', '', 0], ['SetTimeOfDay', '<hh:mm>', 0], ['SetMessageOfTheDay', '<text>', 0], ['ShowMessageOfTheDay', '', 0],
  ['ServerChatTo', '"<EOS ID>" <message>', 0], ['KickPlayer', '<EOS ID>', 1], ['BanPlayer', '<EOS ID>', 1], ['UnbanPlayer', '<EOS ID>', 0],
  ['AllowPlayerToJoinNoCheck', '<EOS ID>', 0], ['DisallowPlayerToJoinNoCheck', '<EOS ID>', 0], ['GetGameLog', '', 0],
  ['Slomo', '<factor>', 1], ['DestroyWildDinos', '', 2], ['DoExit', '', 2], ['KillPlayer', '<player ID>', 2],
  ['DestroyAllEnemies', '', 2], ['DestroyStructures', '', 2], ['DestroyTribeStructures', '', 2], ['DestroyTribeDinos', '', 2],
  ['DestroyTribePlayers', '', 2], ['ClearPlayerInventory', '<player ID> <inv> <slots> <equip>', 2],
];
const HIGH_RISK = new Set(['destroywilddinos', 'killplayer', 'destroyallenemies', 'destroystructures', 'destroytribestructures',
  'destroytribedinos', 'destroytribeplayers', 'clearplayerinventory', 'destroytribeidstructures', 'destroytribeiddinos', 'destroytribeidplayers', 'wipe']);
const MEDIUM_RISK = new Set(['doexit', 'kickplayer', 'banplayer', 'slomo', 'quit', 'exit']);
const NO_RESPONSE = /server received,?\s*but no response/i;

export function mount(el, ctx) {
  const { ui, t, api } = ctx;
  const sid = ctx.serverId;
  pageRoot(el, 'console');
  const base = `/api/servers/${encodeURIComponent(sid)}`;
  const HKEY = 'asm.console.history.' + sid;
  let disposed = false;

  let cmds = LOCAL_CMDS.map(([name, syntax, risk]) => ({ name, syntax, risk, desc: '' }));
  let history = [];
  try { history = JSON.parse(localStorage.getItem(HKEY) || '[]').filter((x) => typeof x === 'string').slice(-100); } catch { history = []; }
  let hIdx = history.length; let draft = '';
  const lines = []; // {kind, text, ts}
  let mode = null; // 'rcon' | 'log'
  let sugs = []; let active = -1; let navigated = false;

  el.appendChild(pageHead(ui, t('console.title'), t('console.lead')));

  // ---------- terminal
  const modeBanner = ui.h('div', { class: 'con-mode' });
  const out = ui.h('div', { class: 'term-out', role: 'log', 'aria-live': 'polite', 'aria-label': t('console.outputLabel'), tabindex: '0' });
  const input = ui.h('input', {
    type: 'text', id: 'con-in', autocomplete: 'off', spellcheck: 'false', role: 'combobox', 'aria-autocomplete': 'list',
    'aria-expanded': 'false', 'aria-controls': 'con-sug', 'aria-label': t('console.inputLabel'),
  });
  const sugBox = ui.h('div', { class: 'suggest', id: 'con-sug-wrap', hidden: 'hidden' });
  const sugList = ui.h('div', { id: 'con-sug', role: 'listbox', 'aria-label': t('console.suggestions') });
  const sugFoot = ui.h('div', { class: 'sug-foot', 'aria-hidden': 'true' },
    ui.h('span', { class: 'kbd', text: 'Tab' }), ui.h('span', { text: t('console.kbd.complete') }),
    ui.h('span', { class: 'kbd', text: '↑' }), ui.h('span', { class: 'kbd', text: '↓' }), ui.h('span', { text: t('console.kbd.choose') }),
    ui.h('span', { class: 'kbd', text: 'Enter' }), ui.h('span', { text: t('console.kbd.send') }));
  sugBox.append(sugList, sugFoot);
  const usage = ui.h('div', { class: 'con-usage', 'aria-live': 'polite' });
  const sendBtn = ui.h('button', { class: 'btn btn-primary btn-sm', type: 'submit' }, ui.icon('send', { size: 'sm' }), ui.h('span', { class: 'con-send-l', text: t('console.send') }));
  const histHint = ui.h('span', { class: 'con-hist subtle', 'aria-hidden': 'true', text: t('console.historyHint') });
  const form = ui.h('form', { class: 'term-in', autocomplete: 'off' }, ui.h('span', { class: 'p', 'aria-hidden': 'true', text: '›' }), input, histHint, sendBtn, sugBox);
  const clearBtn = ui.h('button', { class: 'btn btn-ghost btn-sm', type: 'button', on: { click: () => { lines.length = 0; renderOut(); } } }, ui.icon('trash', { size: 'sm' }), t('console.clear'));
  const copyBtn = ui.h('button', { class: 'btn btn-ghost btn-sm', type: 'button', on: { click: () => copyText(ctx, lines.map((l) => (l.ts ? fmt.time(l.ts) + ' ' : '') + (l.kind === 'cmd' ? '> ' : '') + l.text).join('\n')) } }, ui.icon('copy', { size: 'sm' }), t('console.copy'));
  const termHead = ui.h('div', { class: 'term-h' }, ui.h('span', { class: 'term-title' }), ui.h('span', { class: 'ml-auto row gap4' }, copyBtn, clearBtn));
  const term = ui.h('div', { class: 'term' }, termHead, out, usage, form);

  // ---------- side
  const qa = (icon, label, onClick, cls) => {
    const b = ui.h('button', { class: 'btn ' + (cls || 'btn-secondary') + ' con-qa', type: 'button' }, ui.icon(icon, { size: 'sm' }), ui.h('span', { text: label }));
    b.addEventListener('click', () => onClick(b));
    return b;
  };
  const quick = ui.h('div', { class: 'con-quick' },
    qa('save', t('console.quick.save'), (b) => run('SaveWorld', b)),
    qa('send', t('console.quick.broadcast'), () => broadcastModal()),
    qa('sun', t('console.quick.morning'), (b) => run('SetTimeOfDay 08:00', b)),
    qa('users', t('console.quick.list'), (b) => run('ListPlayers', b)),
    qa('zap', t('console.quick.wildDinos'), (b) => run('DestroyWildDinos', b), 'btn-danger-outline con-qa-wide'));
  const quickCard = ui.h('section', { class: 'card', 'aria-label': t('console.quick.title') },
    ui.h('div', { class: 'card-h' }, ui.h('h3', { text: t('console.quick.title') })), ui.h('div', { class: 'card-b' }, quick));
  const side = ui.h('div', { class: 'stack gap16 con-side' }, quickCard,
    banner(ui, { tone: 'info', text: t('console.safetyNote') }),
    banner(ui, { tone: 'neutral', icon: 'help', title: t('console.tipsTitle'), text: t('console.tips') }));

  el.appendChild(modeBanner);
  el.appendChild(ui.h('div', { class: 'con-grid' }, term, side));

  // ---------- commands
  async function loadCommands() {
    try {
      const res = await api.get('/api/rcon/commands?lang=' + ctx.lang);
      const list = listOf(res, 'commands');
      if (list.length) {
        cmds = list.map((c) => {
          if (typeof c === 'string') return { name: c, syntax: '', risk: riskOf(c), desc: '' };
          const name = c.command || c.name || c.cmd || '';
          let desc = c.description ?? c.desc ?? '';
          if (desc && typeof desc === 'object') desc = desc[ctx.lang] || desc.en || '';
          if (!desc) desc = c['description_' + ctx.lang] || c['desc_' + ctx.lang] || c.description_en || '';
          let risk = c.risk;
          if (typeof risk === 'string') risk = { none: 0, low: 0, safe: 0, disruptive: 1, medium: 1, high: 2, danger: 2, dangerous: 2 }[risk] ?? 0;
          if (risk == null) risk = c.dangerous || c.confirm ? 2 : riskOf(name);
          return { name, syntax: c.syntax || c.args || c.usage || '', template: c.template || '', verified: c.verified !== false, category: c.category || '', risk: Math.max(risk, riskOf(name)), desc };
        }).filter((c) => c.name);
      }
    } catch { /* keep local list */ }
  }
  function riskOf(name) {
    const n = String(name).toLowerCase();
    if (HIGH_RISK.has(n)) return 2;
    if (MEDIUM_RISK.has(n)) return 1;
    return 0;
  }
  const descOf = (c) => c.desc || tx(t, 'console.cmd.' + c.name, null, '');

  // ---------- output
  function push(kind, text, ts) {
    lines.push({ kind, text: String(text), ts: ts || Date.now() / 1000 });
    if (lines.length > 1500) lines.splice(0, lines.length - 1200);
    renderOut();
  }
  let renderQueued = false;
  function renderOut() {
    if (renderQueued) return;
    renderQueued = true;
    requestAnimationFrame(() => {
      renderQueued = false;
      if (disposed) return;
      const stick = out.scrollHeight - out.scrollTop - out.clientHeight < 60;
      if (!lines.length) {
        fill(out, ui.h('div', { class: 'term-line sys' }, mode === 'log' ? t('console.log.empty') : t('console.emptyOut')));
      } else {
        fill(out, lines.slice(-600).map((l) => ui.h('div', { class: 'term-line ' + l.kind },
          ui.h('span', { class: 'ts', text: fmt.time(l.ts) + (l.ms != null ? '' : '') }),
          l.kind === 'cmd' ? ui.h('span', { class: 'p', 'aria-hidden': 'true', text: '›' }) : null,
          ui.h('span', { class: 'tx', text: l.text }))));
      }
      if (stick) out.scrollTop = out.scrollHeight;
    });
  }

  // ---------- mode (RCON vs live log)
  async function setMode() {
    const r = rt(ctx);
    const next = rconReady(r) ? 'rcon' : 'log';
    const termTitle = termHead.querySelector('.term-title');
    fill(termTitle, ui.icon(next === 'rcon' ? 'terminal' : 'file', { size: 'sm' }), ' ', next === 'rcon' ? t('console.mode.rcon') : t('console.mode.log'));
    renderModeBanner(r, next);
    input.disabled = next !== 'rcon';
    sendBtn.disabled = next !== 'rcon';
    input.placeholder = next === 'rcon' ? t('console.placeholder') : t('console.placeholderOff');
    quick.querySelectorAll('button').forEach((b) => { b.disabled = next !== 'rcon'; });
    if (next === mode) return;
    const prev = mode; mode = next;
    if (next === 'rcon') {
      if (prev === 'log') lines.length = 0;
      const port = r && r.ports && r.ports.rcon;
      push('sys', port ? t('console.connected', { addr: '127.0.0.1:' + port }) : t('console.connectedNoPort'));
      setTimeout(() => { if (!input.disabled && document.activeElement === document.body) input.focus(); }, 50);
    } else {
      lines.length = 0;
      push('sys', t('console.log.intro'));
      try {
        const res = await api.get(`${base}/logs?source=game&tail=120`);
        const ls = listOf(res, 'lines', 'entries', 'logs');
        for (const l of ls) {
          const text = typeof l === 'string' ? l : (l.line || l.text || l.message || '');
          const lvl = typeof l === 'object' ? l.level : null;
          lines.push({ kind: lvl === 'error' ? 'err' : 'log', text, ts: (l && l.ts) || null });
        }
        if (!ls.length) push('sys', t('console.log.none'));
        renderOut();
      } catch (e) {
        push('sys', t('console.log.unavailable'));
      }
    }
  }
  function renderModeBanner(r, next) {
    fill(modeBanner);
    if (next === 'rcon') return;
    const st = r ? r.state : 'stopped';
    const starting = st === 'starting' || (st === 'running' && !rconReady(r));
    const actions = [];
    if (st === 'stopped' || st === 'crashed') actions.push(ui.button({ label: t('console.goDashboard'), variant: 'secondary', size: 'sm', onClick: () => ctx.navigate(`#/s/${sid}/dashboard`) }));
    if (st === 'running' && r && r.rcon_ok === false) actions.push(ui.button({ label: t('console.runDoctor'), variant: 'secondary', size: 'sm', icon: 'heart', onClick: () => ctx.navigate(`#/s/${sid}/doctor`) }));
    modeBanner.appendChild(banner(ui, {
      tone: starting ? 'info' : st === 'running' ? 'warn' : 'neutral', icon: starting ? 'clock' : 'info',
      title: starting ? t('console.off.startingTitle') : st === 'running' ? t('console.off.rconTitle') : t('console.off.stoppedTitle'),
      text: starting ? t('console.off.startingText') : st === 'running' ? t('console.off.rconText') : t('console.off.stoppedText'),
      actions,
    }));
  }

  // ---------- autocomplete
  function updateSuggestions() {
    const v = input.value;
    const first = v.trimStart().split(/\s+/)[0] || '';
    const hasSpace = /\S\s/.test(v);
    fill(usage);
    if (!v.trim() || mode !== 'rcon') { closeSug(); return; }
    if (hasSpace) {
      closeSug();
      const c = cmds.find((x) => x.name.toLowerCase() === first.toLowerCase());
      if (c) {
        usage.appendChild(ui.h('code', { class: 'mono' }, c.name + ' ', ui.h('em', { text: c.syntax || '' })));
        const d = descOf(c); if (d) usage.appendChild(ui.h('span', { class: 'd', text: d }));
        if (c.risk >= 2) usage.appendChild(ui.badge(t('console.risk.asks'), 'danger'));
      }
      return;
    }
    const q = first.toLowerCase();
    const pre = cmds.filter((c) => c.name.toLowerCase().startsWith(q));
    const inc = cmds.filter((c) => !c.name.toLowerCase().startsWith(q) && c.name.toLowerCase().includes(q));
    sugs = [...pre, ...inc].slice(0, 7);
    if (!sugs.length || (sugs.length === 1 && sugs[0].name.toLowerCase() === q && !sugs[0].syntax)) { closeSug(); return; }
    if (active >= sugs.length) active = sugs.length - 1;
    if (active < 0) active = 0;
    renderSug();
  }
  function renderSug() {
    fill(sugList, sugs.map((c, i) => {
      const d = descOf(c);
      const o = ui.h('div', { class: 'sug', role: 'option', id: 'con-sug-' + i, 'aria-selected': i === active ? 'true' : 'false' },
        ui.h('code', null, c.name, c.syntax ? ui.h('em', { text: ' ' + c.syntax }) : null),
        ui.h('span', { class: 'd', text: d }),
        c.risk >= 2 ? ui.badge(t('console.risk.asks'), 'danger') : c.risk === 1 ? ui.badge(t('console.risk.disruptive'), 'warn') : !c.verified ? ui.badge(t('console.risk.unverified'), 'neutral') : ui.h('span'));
      o.addEventListener('mousedown', (e) => { e.preventDefault(); active = i; complete(); });
      return o;
    }));
    sugBox.hidden = false;
    input.setAttribute('aria-expanded', 'true');
    input.setAttribute('aria-activedescendant', active >= 0 ? 'con-sug-' + active : '');
  }
  function closeSug() {
    sugBox.hidden = true; sugs = []; active = -1; navigated = false;
    input.setAttribute('aria-expanded', 'false'); input.removeAttribute('aria-activedescendant');
  }
  function complete() {
    const c = sugs[active >= 0 ? active : 0];
    if (!c) return;
    input.value = c.template || (c.name + (c.syntax ? ' ' : ''));
    closeSug();
    updateSuggestions();
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }

  input.addEventListener('input', () => { navigated = false; hIdx = history.length; updateSuggestions(); });
  input.addEventListener('blur', () => setTimeout(closeSug, 120));
  input.addEventListener('keydown', (e) => {
    const open = !sugBox.hidden && sugs.length;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (open) { active = (active + 1) % sugs.length; navigated = true; renderSug(); }
      else if (hIdx < history.length) { hIdx++; input.value = hIdx === history.length ? draft : history[hIdx]; }
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (open) { active = (active - 1 + sugs.length) % sugs.length; navigated = true; renderSug(); }
      else if (history.length && hIdx > 0) { if (hIdx === history.length) draft = input.value; hIdx--; input.value = history[hIdx]; closeSug(); }
    } else if (e.key === 'Tab' && open) {
      e.preventDefault(); complete();
    } else if (e.key === 'Enter' && open && navigated) {
      e.preventDefault(); complete();
    } else if (e.key === 'Escape' && open) {
      e.preventDefault(); closeSug();
    }
  });
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    const v = input.value.trim();
    if (!v) return;
    closeSug();
    run(v, sendBtn, true);
  });

  // ---------- run
  function riskLevel(cmd) {
    const name = cmd.split(/\s+/)[0];
    const c = cmds.find((x) => x.name.toLowerCase() === name.toLowerCase());
    return Math.max(c ? c.risk : 0, riskOf(name));
  }
  async function confirmRisk(cmd) {
    const name = cmd.split(/\s+/)[0];
    const c = cmds.find((x) => x.name.toLowerCase() === name.toLowerCase());
    const risk = Math.max(c ? c.risk : 0, riskOf(name));
    if (risk === 0) return true;
    const n = name.toLowerCase();
    const r = rt(ctx); const players = (r && r.players) || 0;
    if (n === 'destroywilddinos') {
      return ui.confirm({
        title: t('console.confirm.wildTitle'), body: t('console.confirm.wildBody'), risk: 'high',
        requireText: t('console.confirm.wildWord'), confirmLabel: t('console.confirm.wildBtn'), cancelLabel: t('b.cancel'),
      });
    }
    if (n === 'doexit' || n === 'quit' || n === 'exit') {
      return ui.confirm({
        title: t('console.confirm.exitTitle'), body: t('console.confirm.exitBody', { count: players, n: players }), risk: 'high',
        checkbox: t('console.confirm.exitCheck'), confirmLabel: t('console.confirm.exitBtn'), cancelLabel: t('b.cancel'),
      });
    }
    if (risk >= 2) {
      return ui.confirm({
        title: t('console.confirm.dangerTitle', { cmd: name }), body: t('console.confirm.dangerBody'), risk: 'high',
        checkbox: t('console.confirm.dangerCheck'), confirmLabel: t('console.confirm.run'), cancelLabel: t('b.cancel'),
      });
    }
    return ui.confirm({
      title: t('console.confirm.disruptTitle', { cmd: name }), body: (c && descOf(c)) || t('console.confirm.disruptBody'), risk: 'medium',
      confirmLabel: t('console.confirm.run'), cancelLabel: t('b.cancel'),
    });
  }

  async function run(cmd, btn, fromInput) {
    if (mode !== 'rcon') return;
    const needed = riskLevel(cmd);
    if (!(await confirmRisk(cmd))) { if (fromInput) input.focus(); return; }
    if (fromInput) {
      if (history[history.length - 1] !== cmd) history.push(cmd);
      if (history.length > 100) history = history.slice(-100);
      try { localStorage.setItem(HKEY, JSON.stringify(history)); } catch { /* ignore */ }
      hIdx = history.length; draft = '';
      input.value = '';
      fill(usage);
    }
    push('cmd', cmd);
    await busy({ ui: { errorToast: () => {} } }, btn, async () => {
      try {
        const res = await api.post(`${base}/rcon`, needed ? { command: cmd, confirm: true } : { command: cmd }, { timeout: 130000 });
        const outText = res == null ? '' : typeof res === 'string' ? res : (res.output ?? res.response ?? res.text ?? '');
        const txt = String(outText).replace(/\s+$/, '');
        if ((res && res.no_response) || !txt || NO_RESPONSE.test(txt)) push('sys', t('console.noResponse'));
        else push('res', txt);
      } catch (e) {
        push('err', tx(t, e.key, e.params, e.message || t('console.error')));
      }
    });
    if (fromInput) input.focus();
  }

  function broadcastModal() {
    const id = 'con-bc';
    const ta = ui.h('textarea', { class: 'input con-ta', id, rows: '3', maxlength: '240', placeholder: t('console.bc.placeholder') });
    const err = ui.h('div', { class: 'field-err', role: 'alert' });
    ui.modal({
      title: t('console.bc.title'), size: 'sm',
      body: ui.h('div', { class: 'field' }, ui.h('label', { for: id, text: t('console.bc.label') }), ta, ui.h('div', { class: 'hint', text: t('console.bc.help') }), err),
      actions: [
        { label: t('b.cancel'), variant: 'ghost', onClick: () => true },
        { label: t('console.bc.send'), variant: 'primary', icon: 'send', onClick: () => {
          const v = ta.value.trim().replace(/\s*\n\s*/g, ' ');
          if (!v) { err.textContent = t('console.bc.empty'); ta.focus(); return false; }
          run('Broadcast ' + v);
          return true;
        } },
      ],
    });
    setTimeout(() => ta.focus(), 30);
  }

  // ---------- live
  const unsub = ctx.store.subscribe(() => setMode());
  loadCommands();
  setMode();
  renderOut();

  return {
    unmount() { disposed = true; unsub && unsub(); },
    onEvent(ev) {
      if (!forMe(ev, ctx)) return;
      if (ev.type === 'log' && mode === 'log') {
        const d = ev.data || {};
        if (d.source && d.source !== 'game' && d.source !== 'server_stdout') return;
        push(d.level === 'error' ? 'err' : 'log', d.line || d.text || '', ev.ts);
      } else if (ev.type === 'chat' && mode === 'rcon') {
        const d = ev.data || {};
        push('log', (d.name ? d.name + ': ' : '') + (d.text || ''), d.ts || ev.ts);
      }
    },
  };
}
