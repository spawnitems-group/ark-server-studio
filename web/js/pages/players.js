// Players & chat: online list (message / kick / ban), recent players, ban list, whitelist and live in-game chat.
import {
  pageRoot, pageHead, banner, card, busy, avatar, shortId, rt, rconReady, isRunning, fill, listOf,
  skeleton, forMe, debounce, copyText, fmt, table, tx,
} from './b_common.js';

export const meta = {
  id: 'players', scope: 'server', group: 'server', icon: 'users', titleKey: 'nav.players', order: 40,
  badge: (state, sid) => {
    const r = state && state.runtimes && state.runtimes[sid];
    return r && r.state === 'running' && r.players ? { text: String(r.players), tone: 'neutral' } : null;
  },
};

const EOS_RE = /^[0-9a-f]{32}$/i;

export function mount(el, ctx) {
  const { ui, t, api } = ctx;
  const sid = ctx.serverId;
  pageRoot(el, 'players');
  const base = `/api/servers/${encodeURIComponent(sid)}`;

  let data = null; let loadErr = null; let loading = true;
  let tab = ['online', 'recent', 'banned', 'whitelist'].includes(ctx.query && ctx.query.tab) ? ctx.query.tab : 'online';
  let filter = '';
  const chat = []; let chatErr = null;
  let disposed = false;

  // ---------- header
  const msgAllBtn = ui.button({ label: t('players.messageAll'), icon: 'send', variant: 'secondary', onClick: () => broadcastModal() });
  el.appendChild(pageHead(ui, t('players.title'), t('players.lead'), [msgAllBtn]));

  const stateBanner = ui.h('div', { class: 'pl-state' });
  const tabsHost = ui.h('div', { class: 'pl-tabs' });
  const listHost = ui.h('div', { class: 'pl-list' });
  const filterInput = ui.h('input', { class: 'input', type: 'search', placeholder: t('players.filter'), 'aria-label': t('players.filter') });
  filterInput.addEventListener('input', debounce(() => { filter = filterInput.value.trim().toLowerCase(); renderList(); }, 120));
  const filterWrap = ui.h('div', { class: 'input-wrap' }, ui.icon('search', { size: 'sm' }), filterInput);

  // chat
  const chatList = ui.h('div', { class: 'chat-list', role: 'log', 'aria-live': 'polite', 'aria-label': t('players.chat.title'), tabindex: '0' });
  const chatInput = ui.h('input', { class: 'input', type: 'text', maxlength: '240', placeholder: t('players.chat.placeholder'), 'aria-label': t('players.chat.placeholder') });
  const chatSend = ui.button({ icon: 'send', variant: 'primary', title: t('players.chat.send'), label: '' });
  chatSend.classList.add('btn-icon'); chatSend.setAttribute('aria-label', t('players.chat.send'));
  const chatForm = ui.h('form', { class: 'chat-form' }, chatInput, chatSend);
  chatForm.addEventListener('submit', (e) => { e.preventDefault(); sendChat(); });
  chatSend.addEventListener('click', (e) => { if (chatSend.type !== 'submit') { e.preventDefault(); sendChat(); } });
  const liveBadge = ui.h('span', { class: 'pl-live' });
  const chatHint = ui.h('div', { class: 'hint chat-hint' });
  const chatCard = ui.h('section', { class: 'card chat-card', 'aria-label': t('players.chat.title') },
    ui.h('div', { class: 'card-h' }, ui.h('h3', { text: t('players.chat.title') }), ui.h('div', { class: 'r' }, liveBadge)),
    chatList,
    ui.h('div', { class: 'chat-foot' }, chatForm, chatHint));

  const listCard = ui.h('section', { class: 'card pl-card' }, ui.h('div', { class: 'pl-toolbar' }, filterWrap), listHost);
  el.appendChild(stateBanner);
  el.appendChild(tabsHost);
  el.appendChild(ui.h('div', { class: 'pl-grid' }, listCard, chatCard));

  // ---------- data
  async function load(quiet) {
    if (!quiet) { loading = true; renderList(); }
    try {
      const res = await api.get(`${base}/players`);
      data = {
        online: listOf(res, 'online'), recent: listOf(res && res.recent), banned: listOf(res && res.banned),
        whitelist: listOf(res && res.whitelist), whitelist_enabled: res && res.whitelist_enabled,
      };
      if (res && !Array.isArray(res)) {
        data.online = Array.isArray(res.online) ? res.online : []; data.recent = res.recent || []; data.banned = res.banned || []; data.whitelist = res.whitelist || [];
      }
      loadErr = null;
    } catch (e) { loadErr = e; }
    loading = false;
    if (!disposed) { renderTabs(); renderList(); }
  }
  async function loadChat() {
    try {
      const res = await api.get(`${base}/chat`);
      const lines = listOf(res, 'lines', 'chat', 'messages');
      chat.length = 0;
      for (const l of lines) chat.push(normChat(l));
      chatErr = null;
    } catch (e) { chatErr = e; }
    if (!disposed) renderChat(true);
  }
  function normChat(l) {
    if (typeof l === 'string') {
      const m = /^(.*?):\s(.*)$/.exec(l);
      return m ? { name: m[1], text: m[2], ts: null } : { name: '', text: l, ts: null };
    }
    const kind = l.kind || '';
    return { name: l.name || l.player || '', text: l.text || l.message || '', ts: l.ts || l.time || null, to: l.to || null,
      sys: !!l.sys || kind === 'system', server: !!l.server || kind.startsWith('server') || /^\[?server\]?$/i.test(l.name || '') };
  }

  // ---------- render
  function renderState() {
    const r = rt(ctx);
    fill(stateBanner);
    if (!rconReady(r)) {
      const starting = r && (r.state === 'starting' || (r.state === 'running' && !rconReady(r)));
      stateBanner.appendChild(banner(ui, {
        tone: starting ? 'info' : 'neutral',
        icon: starting ? 'clock' : 'info',
        title: starting ? t('players.state.startingTitle') : t('players.state.offlineTitle'),
        text: starting ? t('players.state.startingText') : t('players.state.offlineText'),
      }));
    }
    const ready = rconReady(r);
    msgAllBtn.disabled = !ready;
    chatInput.disabled = !ready; chatSend.disabled = !ready;
    chatInput.placeholder = ready ? t('players.chat.placeholder') : t('players.chat.offline');
    fill(liveBadge, ready ? ui.badge(t('players.chat.live'), 'ok') : ui.badge(t('players.chat.paused'), 'neutral'));
    fill(chatHint, ready ? t('players.chat.hint') : '');
  }

  function renderTabs() {
    const n = (k) => (data && data[k] ? data[k].length : null);
    const tabs = [
      { id: 'online', label: t('players.tab.online'), badge: n('online') != null ? String(n('online')) : null },
      { id: 'recent', label: t('players.tab.recent'), badge: n('recent') != null ? String(n('recent')) : null },
      { id: 'banned', label: t('players.tab.banned'), badge: n('banned') != null ? String(n('banned')) : null },
      { id: 'whitelist', label: t('players.tab.whitelist'), badge: n('whitelist') != null ? String(n('whitelist')) : null },
    ];
    fill(tabsHost, ui.tabs({ tabs, value: tab, onChange: (v) => { tab = v; renderTabs(); renderList(); } }));
  }

  const match = (p) => !filter || [p.name, p.eos_id, p.tribe, p.platform].some((x) => x && String(x).toLowerCase().includes(filter));

  function nameCell(p) {
    const idText = p.eos_id ? shortId(p.eos_id) : '';
    return ui.h('div', { class: 'row gap12 pl-name' }, avatar(ui, p.name || p.eos_id),
      ui.h('div', { class: 'pl-nm' },
        ui.h('div', { class: 'pl-n' }, p.name || t('players.unknownName'), p.pending ? ui.badge(t('players.pending'), 'warn', 'clock') : null),
        p.eos_id ? ui.h('button', { class: 'pl-id mono', type: 'button', title: t('players.copyId'), 'aria-label': t('players.copyIdOf', { name: p.name || '' }),
          on: { click: () => copyText(ctx, p.eos_id, 'players.idCopied') } }, idText) : null));
  }
  function iconBtn(icon, label, onClick, cls) {
    const b = ui.h('button', { class: 'btn btn-ghost btn-sm pl-act ' + (cls || ''), type: 'button', title: label, 'aria-label': label, on: { click: (e) => onClick(e.currentTarget) } }, ui.icon(icon, { size: 'sm' }));
    return b;
  }
  function textBtn(icon, label, aria, onClick, cls) {
    return ui.h('button', { class: 'btn btn-ghost btn-sm pl-act ' + (cls || ''), type: 'button', 'aria-label': aria, title: aria, on: { click: (e) => onClick(e.currentTarget) } },
      ui.icon(icon, { size: 'sm' }), ui.h('span', { class: 'pl-act-l', text: label }));
  }

  function renderList() {
    if (disposed) return;
    if (loading && !data) { fill(listHost, skeleton(ui, 5, 46)); return; }
    if (loadErr && !data) { fill(listHost, ui.errorState(loadErr, () => load())); return; }
    const ready = rconReady(rt(ctx));
    if (tab === 'online') {
      const rows = (data.online || []).filter(match);
      fill(listHost, table(ui, {
        columns: [
          { key: 'name', label: t('players.col.player'), render: nameCell },
          { key: 'platform', label: t('players.col.platform'), cls: 'hide-m', render: (p) => p.platform ? ui.badge(p.platform, 'neutral') : ui.h('span', { class: 'subtle', text: '—' }) },
          { key: 'tribe', label: t('players.col.tribe'), cls: 'hide-m', render: (p) => p.tribe || '—' },
          { key: 'level', label: t('players.col.level'), align: 'right', cls: 'hide-m', render: (p) => (p.level != null ? String(p.level) : '—') },
          { key: 'since', label: t('players.col.onlineFor'), align: 'right', cls: 'hide-m', render: (p) => (p.since ? fmt.duration(Date.now() / 1000 - (fmt.toMs(p.since) / 1000), { short: false }) : '—') },
          { key: 'act', label: t('players.col.actions'), act: true, srLabel: true, render: (p) => ui.h('div', { class: 'pl-acts' },
            iconBtn('msg', t('players.act.messageTo', { name: p.name }), () => messageModal(p)),
            textBtn('logout', t('players.act.kick'), t('players.act.kickName', { name: p.name }), (b) => kick(p, b)),
            iconBtn('ban', t('players.act.banName', { name: p.name }), () => banModal(p), 'pl-danger')) },
        ],
        rows,
        empty: filter
          ? { icon: 'search', title: t('players.empty.filterTitle'), text: t('players.empty.filterText'), action: { label: t('players.empty.clear'), onClick: () => { filterInput.value = ''; filter = ''; renderList(); } } }
          : { icon: 'users', title: ready ? t('players.empty.onlineTitle') : t('players.empty.offlineTitle'), text: ready ? t('players.empty.onlineText') : t('players.empty.offlineText') },
      }));
    } else if (tab === 'recent') {
      const rows = (data.recent || []).filter(match);
      fill(listHost, table(ui, {
        columns: [
          { key: 'name', label: t('players.col.player'), render: nameCell },
          { key: 'last', label: t('players.col.lastSeen'), cls: 'hide-m', render: (p) => p.online ? ui.badge(t('players.onlineNow'), 'ok') : (p.last_seen || p.left || p.ts) ? fmt.relTime(p.last_seen || p.left || p.ts) : '—' },
          { key: 'play', label: t('players.col.playtime'), cls: 'hide-m', align: 'right', render: (p) => p.playtime_s ? fmt.duration(p.playtime_s) : '—' },
          { key: 'act', label: t('players.col.actions'), act: true, srLabel: true, render: (p) => ui.h('div', { class: 'pl-acts' },
            textBtn('shield', t('players.act.whitelist'), t('players.act.whitelistName', { name: p.name }), (b) => listAction(p, 'whitelist', b, 'players.toast.whitelisted')),
            iconBtn('ban', t('players.act.banName', { name: p.name }), () => banModal(p), 'pl-danger')) },
        ],
        rows,
        empty: { icon: 'history', title: t('players.empty.recentTitle'), text: t('players.empty.recentText') },
      }));
    } else if (tab === 'banned') {
      const rows = (data.banned || []).filter(match);
      fill(listHost, addById('ban'), table(ui, {
        columns: [
          { key: 'name', label: t('players.col.player'), render: nameCell },
          { key: 'at', label: t('players.col.since'), cls: 'hide-m', render: (p) => p.at ? fmt.relTime(p.at) : (p.source === 'file' || p.from_file ? t('players.fromFile') : '—') },
          { key: 'act', label: t('players.col.actions'), act: true, srLabel: true, render: (p) => ui.h('div', { class: 'pl-acts' },
            textBtn('undo', t('players.act.unban'), t('players.act.unbanName', { name: p.name || p.eos_id }), (b) => listAction(p, 'unban', b, 'players.toast.unbanned'))) },
        ],
        rows,
        empty: { icon: 'shield', title: t('players.empty.bannedTitle'), text: t('players.empty.bannedText') },
      }));
    } else {
      const rows = (data.whitelist || []).filter(match);
      fill(listHost,
        ui.h('div', { class: 'pl-wl-hint' }, banner(ui, { tone: 'info', text: t('players.whitelist.hint'),
          actions: [ui.button({ label: t('players.whitelist.openSettings'), size: 'sm', variant: 'ghost', onClick: () => ctx.navigate(`#/s/${sid}/settings?q=exclusive`) })] })),
        addById('whitelist'),
        table(ui, {
          columns: [
            { key: 'name', label: t('players.col.player'), render: nameCell },
            { key: 'act', label: t('players.col.actions'), act: true, srLabel: true, render: (p) => ui.h('div', { class: 'pl-acts' },
              textBtn('x', t('players.act.remove'), t('players.act.removeName', { name: p.name || p.eos_id }), (b) => listAction(p, 'unwhitelist', b, 'players.toast.unwhitelisted'))) },
          ],
          rows,
          empty: { icon: 'shield', title: t('players.empty.whitelistTitle'), text: t('players.empty.whitelistText') },
        }));
    }
  }
  function addById(kind) {
    const id = 'pl-add-' + kind;
    const inp = ui.h('input', { class: 'input mono', id, type: 'text', placeholder: t('players.addId.placeholder'), autocomplete: 'off', spellcheck: 'false' });
    const err = ui.h('div', { class: 'field-err', role: 'alert' });
    const btn = ui.button({ label: kind === 'ban' ? t('players.addId.ban') : t('players.addId.whitelist'), icon: kind === 'ban' ? 'ban' : 'plus', variant: 'secondary', size: 'sm' });
    const form = ui.h('form', { class: 'pl-add' },
      ui.h('label', { for: id, class: 'lbl', text: kind === 'ban' ? t('players.addId.labelBan') : t('players.addId.labelWl') }),
      ui.h('div', { class: 'pl-add-row' }, inp, btn), err);
    const submit = async (e) => {
      if (e) e.preventDefault();
      const v = inp.value.trim().replace(/\s+/g, '');
      if (!EOS_RE.test(v)) { err.textContent = t('players.addId.invalid'); inp.classList.add('err'); inp.setAttribute('aria-invalid', 'true'); inp.focus(); return; }
      err.textContent = ''; inp.classList.remove('err'); inp.removeAttribute('aria-invalid');
      await busy(ctx, btn, async () => {
        const res = await api.post(`${base}/players/${encodeURIComponent(v)}/${kind}`, {});
        queuedToast(res, kind === 'ban' ? t('players.toast.banned', { name: shortId(v) }) : t('players.toast.whitelisted', { name: shortId(v) }));
        inp.value = '';
        await load(true);
      });
    };
    form.addEventListener('submit', submit);
    btn.addEventListener('click', (e) => { if (btn.type !== 'submit') submit(e); });
    return form;
  }

  function renderChat(scroll) {
    const atBottom = chatList.scrollHeight - chatList.scrollTop - chatList.clientHeight < 40;
    if (chatErr && !chat.length) {
      fill(chatList, ui.h('div', { class: 'msg sys', text: t('players.chat.loadError') }));
      return;
    }
    if (!chat.length) {
      fill(chatList, ui.h('div', { class: 'chat-empty' }, ui.icon('msg', { size: 'lg' }), ui.h('p', { text: t('players.chat.empty') })));
      return;
    }
    const nodes = chat.slice(-300).map((m) => {
      if (m.sys) return ui.h('div', { class: 'msg sys' }, m.ts ? ui.h('time', { text: fmt.time(m.ts) + ' · ' }) : null, m.text);
      return ui.h('div', { class: 'msg' + (m.server ? ' srv' : '') },
        ui.h('span', { class: 'who', text: m.server ? (m.to ? t('players.chat.serverTo', { name: m.to }) : '[Server]') : (m.name || '?') }),
        ui.h('span', { class: 'txt', text: m.text }),
        m.ts ? ui.h('time', { text: ' ' + fmt.time(m.ts) }) : null);
    });
    fill(chatList, nodes);
    if (scroll || atBottom) chatList.scrollTop = chatList.scrollHeight;
  }

  // ---------- actions
  async function sendChat() {
    const text = chatInput.value.trim();
    if (!text) { chatInput.focus(); return; }
    await busy(ctx, chatSend, async () => {
      await api.post(`${base}/chat`, { text });
      chat.push({ name: 'Server', text, ts: Date.now() / 1000, server: true, local: true });
      chatInput.value = '';
      renderChat(true);
    });
    chatInput.focus();
  }

  function textModal({ title, label, placeholder, confirmLabel, icon, multiline, onSend, help }) {
    const id = 'pl-m-' + Math.random().toString(36).slice(2, 8);
    const input = multiline
      ? ui.h('textarea', { class: 'input pl-ta', id, rows: '3', maxlength: '240', placeholder })
      : ui.h('input', { class: 'input', id, type: 'text', maxlength: '240', placeholder });
    const err = ui.h('div', { class: 'field-err', role: 'alert' });
    const body = ui.h('div', { class: 'field' }, ui.h('label', { for: id, text: label }), input, help ? ui.h('div', { class: 'hint', text: help }) : null, err);
    const m = ui.modal({
      title, body, size: 'sm',
      actions: [
        { label: t('b.cancel'), variant: 'ghost', onClick: () => true },
        { label: confirmLabel, variant: 'primary', icon, onClick: async () => {
          const v = input.value.trim();
          if (!v) { err.textContent = t('players.msg.empty'); input.focus(); return false; }
          try { await onSend(v); return true; } catch (e) { ui.errorToast(e); return false; }
        } },
      ],
    });
    setTimeout(() => input.focus(), 30);
    return m;
  }

  function broadcastModal() {
    textModal({
      title: t('players.broadcast.title'), label: t('players.broadcast.label'), placeholder: t('players.broadcast.placeholder'),
      help: t('players.broadcast.help'), confirmLabel: t('players.broadcast.send'), icon: 'send', multiline: true,
      onSend: async (v) => { await api.post(`${base}/rcon`, { command: 'Broadcast ' + v.replace(/\s*\n\s*/g, ' ') }); ui.toast({ level: 'success', text: t('players.toast.broadcastSent') }); },
    });
  }
  function messageModal(p) {
    textModal({
      title: t('players.msg.title', { name: p.name }), label: t('players.msg.label'), placeholder: t('players.msg.placeholder'),
      confirmLabel: t('players.msg.send'), icon: 'send',
      onSend: async (v) => { await api.post(`${base}/players/${encodeURIComponent(p.eos_id)}/message`, { text: v, message: v }); ui.toast({ level: 'success', text: t('players.toast.messageSent', { name: p.name }) }); },
    });
  }
  async function kick(p, btn) {
    const ok = await ui.confirm({
      title: t('players.kick.title', { name: p.name }), body: t('players.kick.body'), risk: 'medium',
      confirmLabel: t('players.kick.confirm'), cancelLabel: t('b.cancel'),
    });
    if (!ok) return;
    await busy(ctx, btn, async () => {
      await api.post(`${base}/players/${encodeURIComponent(p.eos_id)}/kick`, {});
      ui.toast({ level: 'success', text: t('players.toast.kicked', { name: p.name }) });
      await load(true);
    });
  }
  function banModal(p) {
    const id = 'pl-ban-reason';
    const input = ui.h('input', { class: 'input', id, type: 'text', maxlength: '200', placeholder: t('players.ban.reasonPh') });
    const body = ui.h('div', { class: 'stack gap12' },
      ui.h('p', { class: 'muted', text: t('players.ban.body', { name: p.name || p.eos_id }) }),
      ui.h('div', { class: 'field' }, ui.h('label', { for: id, text: t('players.ban.reason') }), input, ui.h('div', { class: 'hint', text: t('players.ban.reasonHint') })));
    ui.modal({
      title: t('players.ban.title', { name: p.name || shortId(p.eos_id) }), body, size: 'sm', tone: 'danger', icon: 'ban',
      actions: [
        { label: t('b.cancel'), variant: 'ghost', onClick: () => true },
        { label: t('players.ban.confirm'), variant: 'danger', icon: 'ban', onClick: async () => {
          try {
            const res = await api.post(`${base}/players/${encodeURIComponent(p.eos_id)}/ban`, { reason: input.value.trim(), name: p.name || '' });
            if (res && res.queued) { queuedToast(res, ''); load(true); return true; }
            ui.toast({ level: 'success', text: t('players.toast.banned', { name: p.name || shortId(p.eos_id) }),
              action: { label: t('b.undo'), onClick: () => api.post(`${base}/players/${encodeURIComponent(p.eos_id)}/unban`, {}).then(() => load(true), (e) => ui.errorToast(e)) } });
            load(true);
            return true;
          } catch (e) { ui.errorToast(e); return false; }
        } },
      ],
    });
    setTimeout(() => input.focus(), 30);
  }
  function queuedToast(res, okText) {
    if (res && res.queued) ui.toast({ level: 'info', text: tx(t, res.message_key || 'players.queued', res.params, res.message || t('players.queuedText')) });
    else ui.toast({ level: 'success', text: okText });
  }
  async function listAction(p, action, btn, toastKey) {
    await busy(ctx, btn, async () => {
      const res = await api.post(`${base}/players/${encodeURIComponent(p.eos_id)}/${action}`, { name: p.name || '' });
      queuedToast(res, t(toastKey, { name: p.name || shortId(p.eos_id) }));
      await load(true);
    });
  }

  // ---------- live
  const reload = debounce(() => load(true), 400);
  let lastReady = rconReady(rt(ctx));
  const unsub = ctx.store.subscribe(() => {
    const ready = rconReady(rt(ctx));
    renderState();
    if (ready !== lastReady) { lastReady = ready; reload(); renderList(); }
  });
  const poll = setInterval(() => { if (rconReady(rt(ctx)) && document.visibilityState !== 'hidden') load(true); }, 20000);
  const clockTick = setInterval(() => { if (tab === 'online' && data && data.online && data.online.length && !document.hidden) renderList(); }, 60000);

  renderState(); renderTabs(); renderList(); renderChat();
  load(); loadChat();

  return {
    unmount() { disposed = true; unsub && unsub(); clearInterval(poll); clearInterval(clockTick); reload.cancel(); },
    onEvent(ev) {
      if (!forMe(ev, ctx)) return;
      if (ev.type === 'chat') {
        const m = normChat(ev.data || {});
        // drop the echo of our own ServerChat if we already appended it locally
        const dup = chat.slice(-5).find((c) => c.local && c.text === m.text);
        if (dup) { dup.local = false; dup.ts = m.ts || dup.ts; } else chat.push(m);
        if (chat.length > 600) chat.splice(0, chat.length - 500);
        renderChat();
      } else if (ev.type === 'players') {
        const d = ev.data || {};
        const now = ev.ts || Date.now() / 1000;
        for (const p of d.joined || []) chat.push({ sys: true, text: t('players.chat.joined', { name: p.name || p }), ts: now });
        for (const p of d.left || []) chat.push({ sys: true, text: t('players.chat.left', { name: p.name || p }), ts: now });
        if ((d.joined || []).length || (d.left || []).length) renderChat();
        if (Array.isArray(d.players) && data && d.players.every((p) => p && typeof p === 'object')) {
          const prev = new Map((data.online || []).map((p) => [p.eos_id, p]));
          data.online = d.players.map((p) => ({ ...(prev.get(p.eos_id) || {}), ...p }));
          renderTabs(); renderList();
          if ((d.left || []).length) reload();
        } else reload();
      }
    },
  };
}
