// Bounded snapshots merge bursts, reconnects and log rotation without duplicate rows.
export function gameRows(lines, started) {
  const cutoff = Number(started || 0) * 1000 - 2000;
  let current = !started;
  const rows = [];
  for (const raw of lines) {
    const line = String(raw);
    const m = /^\[(\d{4})\.(\d\d)\.(\d\d)-(\d\d)\.(\d\d)\.(\d\d)(?::\d+)?\]\s*(?:\[\s*\d+\])?\s*/.exec(line);
    const time = m ? Date.UTC(+m[1], +m[2]-1, +m[3], +m[4], +m[5], +m[6]) : null;
    if (m) current = time >= cutoff;
    if (!current || /command\s*line\s*:|(?:password|token|apikey)\s*=/i.test(line)) continue;
    const text = line.slice(m?.[0].length || 0).trim();
    if (!text) continue;
    const level = /\b(fatal|error|exception|failed|crashed)\b/i.test(text) ? 'error'
      : /\b(warn(ing)?|timeout|retry)\b/i.test(text) ? 'warn'
      : /advertising for join|world save complete|successfully started/i.test(text) ? 'ok' : 'info';
    rows.push({time, text, level});
  }
  return rows.slice(-100);
}

export function mountLiveLog(host, ctx) {
  const {ui, t, api, navigate, serverId: sid} = ctx;
  const {h} = ui;
  const clock = new Intl.DateTimeFormat(undefined, {hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false});
  const box = h('div', {class:'server-tail', role:'log', 'aria-live':'off', 'aria-label':t('tail.title'), tabindex:'0'});
  const badge = h('span', {class:'tail-state', role:'status'});
  const timestamp = h('span', {class:'hint mono'});
  const toggle = h('button', {class:'btn btn-secondary btn-sm', type:'button'});
  const more = ui.button({label:t('tail.more'), size:'sm', variant:'ghost', iconRight:'chevr',
    onClick:()=>navigate('#/s/' + encodeURIComponent(sid) + '/logs')});
  host.appendChild(ui.card({title:t('tail.title'), icon:'file', cls:'mt16 server-tail-card',
    actions:[timestamp,badge,toggle,more], body:[box]}));
  let key, active, started, paused = false, disposed = false, busy = false, dirty = false;
  let timer, last = '', failed = false;
  function label() {
    const mode = failed ? 'error' : !active ? 'history' : paused ? 'paused' : 'live';
    badge.textContent = t('tail.' + mode);
    badge.dataset.mode = mode;
    toggle.hidden = !active && !failed;
    toggle.textContent = t(failed ? 'tail.retry' : paused ? 'tail.resume' : 'tail.pause');
  }
  function queue(delay = 350) {
    if (disposed || paused || timer) return;
    timer = setTimeout(() => { timer = null; refresh(); }, delay);
  }
  async function refresh() {
    if (disposed || paused || document.hidden) return;
    if (busy) { dirty = true; return; }
    busy = true;
    const token = key;
    try {
      const result = await api.get('/api/servers/' + encodeURIComponent(sid) + '/logs?source=game&tail=120');
      if (disposed || paused || key !== token) return;
      const rows = gameRows(result.lines || [], started);
      const signature = JSON.stringify(rows);
      failed = false;
      label();
      if (signature === last) return;
      last = signature;
      const latest = rows.findLast(row => row.time != null);
      timestamp.textContent = latest ? clock.format(latest.time) : '';
      const content = rows.map(r => h('div', {class:'tail-line', 'data-level':r.level},
        h('span', {class:'tail-time'}, r.time == null ? '' : clock.format(r.time)),
        h('span', null, r.text)));
      box.replaceChildren(...(content.length ? content : [h('p', {class:'hint'}, t(active ? 'tail.wait' : 'tail.empty'))]));
      box.scrollTop = box.scrollHeight;
    } catch {
      if (!disposed && key === token && !paused) { failed = true; label(); }
    } finally {
      busy = false;
      if (dirty) { dirty = false; queue(); }
    }
  }
  toggle.addEventListener('click', () => {
    paused = !failed && !paused;
    failed = false;
    label();
    if (!paused) { last = ''; queue(0); }
  });
  box.addEventListener('scroll', () => {
    if (active && !failed && !paused && box.scrollHeight - box.clientHeight - box.scrollTop > 24) {
      paused = true; label();
    }
  });
  const visibility = () => { if (!document.hidden) queue(0); };
  document.addEventListener('visibilitychange', visibility);
  const poll = setInterval(() => { if (active || failed) queue(0); }, 10000);
  return {
    update(rt) {
      const next = [rt.pid, rt.started_at, rt.state].join('|');
      if (key === next) return;
      key = next;
      active = !!rt.pid || ['starting','running','stopping','restarting'].includes(rt.state);
      const since = active ? (rt.started_at || started || Date.now()/1000) : null;
      if (since !== started || !active) {
        paused = false; last = ''; timestamp.textContent = ''; box.replaceChildren();
      }
      started = since;
      failed = false; label(); queue(0);
    },
    event(ev) {
      if (ev.server_id === sid && ev.type === 'log' && ev.data?.source === 'game' && active) queue();
    },
    dispose() {
      disposed = true; clearTimeout(timer); clearInterval(poll);
      document.removeEventListener('visibilitychange', visibility);
    }
  };
}
