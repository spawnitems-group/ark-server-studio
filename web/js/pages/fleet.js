// Remote management. Credentials only cross the local API in a POST body.
// Each machine owns its refresh cycle. Reads may repeat, commands never retry.
export const meta = {id: 'fleet', scope: 'global', group: 'advanced', icon: 'server', titleKey: 'nav.fleet', order: 15};

const BASE = '/api/fleet';
const commands = {start: 'play', stop: 'stop', backup: 'archive'};
const active = job => job?.state === 'queued' || job?.state === 'running';
const endpoint = peer => BASE + '/peers/' + encodeURIComponent(peer.id);

export function availableActions(role, server, jobs = []) {
  if (role !== 'control' || server.busy || jobs.some(j => j.server_id === server.id && active(j))) return [];
  const actions = server.state === 'running' ? ['backup', 'stop']
    : ['stopped', 'crashed'].includes(server.state) ? ['backup', 'start'] : [];
  if (!Object.hasOwn(server, 'allowed_actions')) return actions;
  return actions.filter(a => Array.isArray(server.allowed_actions) && server.allowed_actions.includes(a));
}

// Display the destination and permission before connecting. The host validates the invitation.
export function previewInvite(code) {
  if (typeof code !== 'string' || code.length >= 160) return null;
  const match = /^ASS1\|(\d{1,3}(?:\.\d{1,3}){3})\|([1-9]\d{3,4})\|(read|control)\|[a-f0-9]{16}\|[A-Za-z0-9_-]{43}$/.exec(code.trim());
  if (!match || +match[2] <= 1024 || +match[2] > 65535) return null;
  const parts = match[1].split('.').map(Number);
  const [a, b] = parts;
  if (parts.some(n => n > 255) || parts.join('.') !== match[1]) return null;
  if (!(a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) ||
      (a === 100 && b >= 64 && b <= 127) || match[1] === '127.0.0.1')) return null;
  return {address: match[1], port: +match[2], role: match[3]};
}

export function remainingTime(expires, now = Date.now()) {
  return Math.max(0, Math.ceil(Number(expires) - now / 1000));
}

export function mount(el, ctx) {
  const {ui, t, fmt, api} = ctx;
  const {h, button, replace, badge} = ui;
  const peerViews = new Map();
  const reads = new Set();
  const opts = {timeout: 24000};
  let data, disposed = false, configSeq = 0, dialog, pendingInvite, hostKey, peersKey;
  let nextSync = Date.now() + 15000;
  async function get(url) {
    const controller = new AbortController();
    reads.add(controller);
    try { return await api.get(url, {...opts, signal: controller.signal}); }
    finally { reads.delete(controller); }
  }
  const tr = (key, p) => t('fleet.' + key, p);
  const title = h('div');
  const alert = h('div', {class: 'fleet-alert'});
  const devices = h('div', {class: 'fleet-devices'});
  const local = h('div', {class: 'fleet-host'});
  const grid = h('div', {class: 'fleet-grid'}, devices, local);
  const root = h('div', {class: 'fleet-page'}, title, alert, grid);
  el.appendChild(root);
  const refresh = button({label: tr('refresh'), icon: 'refresh', onClick: () => load(true)});
  const connect = button({label: tr('add'), icon: 'plus', variant: 'primary', onClick: addPeer});
  const safeError = e => {
    const key = e?.key;
    if (typeof key === 'string' && key.startsWith('fleet.error.')) return t(key, {}, tr('error.failed'));
    return e?.code === 'timeout' ? tr('error.timeout') : tr('error.failed');
  };
  const failed = e => { if (!disposed) ui.toast({level: 'error', text: safeError(e)}); };
  const done = text => { if (!disposed) ui.toast({level: 'success', text}); };
  const hint = text => h('p', {class: 'hint', text});
  const row = (...items) => h('div', {class: 'fleet-row'}, items);
  const stack = (...items) => h('div', {class: 'fleet-stack'}, items);
  const address = p => h('bdi', {class: 'fleet-ip', dir: 'ltr'}, p.address + ':' + p.port);
  const roleBadge = role => role === 'control' ? badge(tr('role.control'), 'accent', 'sliders') : badge(tr('role.read'), 'neutral', 'eye');
  const cancel = {label: t('common.cancel'), variant: 'ghost'};
  const loadError = h('div', {class: 'fleet-alert'});
  root.insertBefore(loadError, grid);
  replace(title, ui.pageHead({title: tr('title'), text: tr('lead')}));
  replace(devices, ui.loading({lines: 4}));

  function open(options) {
    dialog?.close(false);
    const m = ui.modal({...options, onClose(result) {
      if (dialog === m) dialog = null;
      options.onClose?.(result);
    }});
    dialog = m;
    return m;
  }

  // Local configuration updates should not be blocked by a PC that has gone offline.
  async function load(force = false) {
    if (disposed) return;
    const seq = ++configSeq;
    let state;
    try {
      state = await get(BASE);
      if (!state?.host || !Array.isArray(state.peers)) throw new Error();
    } catch (e) {
      if (disposed || seq !== configSeq) return;
      replace(loadError, ui.banner({tone: 'danger', text: tr('loadFailed'),
        actions: [button({label: tr('retry'), icon: 'refresh', size: 'sm', onClick: () => load(true)})]}));
      if (!data) replace(devices);
      return;
    }
    if (disposed || seq !== configSeq) return;
    replace(loadError, state.host.unsaved ? ui.banner({tone:'danger', text:tr('error.unsaved'),
      actions:[button({label:tr('retry'), icon:'refresh', size:'sm', onClick:async () => {
        try { await api.post(BASE + '/retry', {}, opts); await load(); } catch (e) { failed(e); }
      }})]}) : null);
    const key = JSON.stringify([state.supported, state.sim, state.peers]);
    data = state;
    if (peersKey !== key) {
      peersKey = key;
      replace(title, ui.pageHead({title: tr('title'), text: tr('lead'),
        actions: !state.supported ? [] : state.peers.length ? [refresh, connect] : [refresh]}));
      replace(alert, !state.supported ? ui.banner({tone: 'warn', text: tr('error.unsupported')}) :
        state.sim ? ui.banner({text: tr('sim'), icon: 'monitor'}) : null);
      grid.hidden = !state.supported;
      for (const [id, view] of peerViews) {
        const peer = state.peers.find(p => p.id === id);
        if (!peer || !state.supported || JSON.stringify(peer) !== JSON.stringify(view.peer)) peerViews.delete(id);
      }
      if (!state.supported) { replace(devices); replace(local); hostKey = null; return; }
      for (const peer of state.peers) {
        if (!peerViews.has(peer.id)) peerViews.set(peer.id, makePeer(peer));
      }
      replace(devices, state.peers.length ? state.peers.map(p => peerViews.get(p.id).card) : welcome());
    }
    if (!state.supported) return;
    const upcoming = JSON.stringify([state.host, state.addresses, state.sim, !!remainingTime(state.host.invite_until)]);
    if (upcoming !== hostKey) {
      hostKey = upcoming;
      replace(local, hostView(state.host));
    }
    if (state.host.pairing && pendingInvite) pendingInvite.preparing();
    else if (pendingInvite && (!state.host.online || state.host.invite_until !== pendingInvite.until || !remainingTime(state.host.invite_until))) {
      pendingInvite.finish(state.host.clients.length > pendingInvite.clientCount ? 'claimed' : 'ended');
    }
    if (force) await Promise.all([...peerViews.values()].map(view => view.update()));
    else for (const view of peerViews.values()) if (!view.loaded) view.update();
  }

  function welcome() {
    return h('section', {class: 'card fleet-welcome'},
      h('div', {class: 'fleet-pair', 'aria-hidden': 'true'},
        ui.icon('monitor', {size: 'lg'}), h('i'), ui.icon('lock'), h('i'), ui.icon('server', {size: 'lg'})),
      h('h3', null, tr('welcome.title')), h('p', null, tr('welcome.body')), connect,
      hint(tr('welcome.note')));
  }

  function hostView(host) {
    const status = host.online ? badge(tr('enabled'), 'ok', 'check') :
      host.enabled ? badge(tr('unavailable'), 'warn', 'alert') : badge(tr('disabled'), 'neutral', 'lock');
    const on = host.online || host.enabled;
    const clients = host.clients || [];
    const detail = stack(
      host.online ? row(address(host), badge('TLS 1.3', 'neutral', 'lock')) :
        host.enabled ? ui.banner({tone: 'warn', text: tr('error.bind')}) : null,
      hint(tr(host.online ? 'host.explain' : 'host.intro')),
      row(host.online ? button({label: tr('invite.make'), disabled: !host.servers?.length, icon: 'key', variant: 'primary', onClick: () => inviteDialog()}) : null,
        button({label: tr(on ? 'host.settings' : 'host.enable'), icon: on ? 'cog' : 'shield', onClick: configure})),
      host.online && remainingTime(host.invite_until) ? row(
        h('span', {class: 'hint'}, tr('invite.until', {time: fmt.time(host.invite_until)})),
        button({label: tr('invite.revoke'), size: 'sm', variant: 'ghost', icon: 'x', onClick: revokeInvite})) : null,
      on ? button({label: tr('host.disable'), size: 'sm', variant: 'danger-outline', icon: 'power', onClick: disableHost}) : null,
      h('div', {class: 'fleet-clients'}, h('h4', null, tr('clients.title')),
        clients.length ? clients.map(c => h('div', {class: 'fleet-client'},
          stack(h('bdi', {class: 'fleet-name'}, c.name),
            c.expired ? badge(tr('access.expired'), 'warn', 'clock') : roleBadge(c.role),
            hint(scopeSummary(c.scope, host.servers || [])),
            c.last_seen ? hint(tr('access.seen', {time:fmt.dateTime(c.last_seen)})) : null),
          stack(!c.expired ? button({label:tr('access.limit'), size:'sm', variant:'secondary', icon:'sliders',
            onClick:() => inviteDialog(c)}) : null,
            button({label: tr('clients.revoke'), ariaLabel: tr('clients.aria', {name: c.name}),
              size: 'sm', variant: 'ghost', icon: 'userx', onClick: () => revokeClient(c)})))) : hint(tr('clients.none'))));
    return stack(ui.card({title: tr('host.title'), icon: 'monitor', body: detail, actions: [status]}),
      h('div', {class: 'fleet-privacy'}, ui.icon('shield', {size: 'sm'}), hint(tr(data.sim ? 'host.simSafe' : 'host.safe'))));
  }

  function configure() {
    const {host, sim, addresses} = data;
    const options = sim ? ['127.0.0.1'] : addresses;
    const ip = ui.select({value: options.includes(host.address) ? host.address : options[0],
      options: options.map(value => ({value, label: value})), disabled: !options.length});
    const port = ui.input({type: 'number', min: 1025, max: 65535, step: 1, inputmode: 'numeric', value: host.port || 8515});
    const portField = ui.field({label: tr('host.port'), help: tr('host.portHint'), input: port});
    const error = h('div');
    open({title: tr('host.configure'), icon: 'shield', body: stack(
      ui.field({label: tr('host.ip'), input: ip, help: tr(sim ? 'host.simSafe' : 'host.ipHint')}), portField,
      !options.length ? ui.banner({tone: 'warn', text: tr('host.noIP')}) : null,
      !sim ? ui.banner({text: tr('host.firewall')}) : null, error),
      actions: [cancel, {label: tr(host.enabled ? 'host.save' : 'host.enable'), icon: 'check', variant: 'primary',
        disabled: !options.length, onClick: async () => {
          if (!port.value || !port.checkValidity()) { portField.setError(tr('host.portHint')); port.focus(); return false; }
          portField.setError('');
          try {
            await api.post(BASE + '/host', {enabled: true, address: ip.value, port: Number(port.value)}, opts);
            await load(); done(tr('host.enabled')); return true;
          } catch (e) { replace(error, ui.banner({tone: 'danger', text: safeError(e)})); return false; }
        }}]});
  }

  async function confirmChange(title, body, label, request) {
    if (!await ui.confirm({title, body, confirmLabel: label, risk: 'high'}) || disposed) return;
    try { await request(); await load(); done(tr('saved')); } catch (e) { failed(e); }
  }

  function disableHost() {
    const {address, port} = data.host;
    return confirmChange(tr('host.disable'), tr('host.disableHint'), tr('host.disable'),
      () => api.post(BASE + '/host', {enabled: false, address, port}, opts));
  }

  function revokeClient(client) {
    return confirmChange(tr('clients.aria', {name: client.name}), tr('clients.warning'), tr('clients.revoke'),
      () => api.del(BASE + '/clients/' + encodeURIComponent(client.id), {}, opts));
  }

  function revokeInvite() {
    return confirmChange(tr('invite.revoke'), tr('invite.revokeHint'), tr('invite.revoke'),
      () => api.del(BASE + '/invite', {}, opts));
  }

  function scopeSummary(scope, servers) {
    if (!scope) return tr('access.legacy');
    const names = servers.filter(s => scope.servers.includes(s.id)).map(s => s.name);
    const actions = scope.actions.map(a => tr('action.' + a));
    return [names.join(', ') || tr('access.none'), actions.join(', '),
      scope.expires ? tr('access.until', {time:fmt.dateTime(scope.expires)}) : tr('access.unlimited')].filter(Boolean).join(' · ');
  }

  function inviteDialog(client = null) {
    const restricted = client?.scope;
    const servers = (data.host.servers || []).filter(s => !restricted || restricted.servers.includes(s.id));
    const selected = servers.map(server => ({id:server.id, box:ui.checkbox({label:server.name,
      checked:!!client || servers.length === 1})}));
    const permissions = Object.keys(commands).filter(a => !restricted || restricted.actions.includes(a))
      .map(action => ({action, box:ui.checkbox({label:tr('action.' + action), checked:!!client || action === 'backup'})}));
    const actions = row(...permissions.map(p => p.box));
    actions.hidden = client?.role !== 'control';
    const roleHelp = hint(tr('role.' + (client?.role || 'read') + 'Hint'));
    const role = client?.role === 'read' ? null : ui.segmented({value: client?.role || 'read', ariaLabel: tr('role.title'),
      options: [{value: 'read', label: tr('role.read'), icon: 'eye'}, {value: 'control', label: tr('role.control'), icon: 'sliders'}],
      onChange: v => { roleHelp.textContent = tr('role.' + v + 'Hint'); actions.hidden = v !== 'control'; }});
    const duration = ui.select({value:client ? '0' : '24', options:[1, 24, 168, 0].map(value =>
      ({value, label: value ? tr('access.hours', {n:value}) : tr(client ? 'access.keep' : 'access.unlimited')}))});
    const error = h('div');
    open({title: client ? tr('access.manage', {name:client.name}) : tr('invite.make'), icon:'key', body:stack(
      h('h3', null, tr('access.pick')), selected.length ? h('div', {class:'fleet-scope'}, selected.map(s => s.box)) : hint(tr('access.none')),
      hint(tr('access.future')), role, roleHelp, actions,
      ui.field({label:tr('access.duration'), input:duration}),
      client ? hint(tr('access.limitHint')) : ui.banner({tone:'warn', text:tr('invite.warning')}),
      !client && remainingTime(data.host.invite_until) ? hint(tr('invite.replace')) : null, error),
      actions:[cancel, {label:tr(client ? 'access.save' : 'invite.create'), icon:'key', variant:'primary', onClick:async m => {
        const permission = role?.value || 'read';
        const scope = {servers:selected.filter(s => s.box.checked).map(s => s.id), hours:Number(duration.value),
          actions:permission === 'control' ? permissions.filter(p => p.box.checked).map(p => p.action) : []};
        if (!scope.servers.length || (permission === 'control' && !scope.actions.length)) {
          replace(error, ui.banner({tone:'warn', text:tr('access.required')}));
          return false;
        }
        try {
          if (client) {
            await api.patch(BASE + '/clients/' + encodeURIComponent(client.id), {scope}, opts);
            done(tr('access.saved'));
          } else {
            const result = await api.post(BASE + '/invite', {role:permission, scope}, opts);
            if (!disposed && dialog === m) {
              m.close(true);
              showCode(result, permission);
            }
          }
          load();
          return true;
        } catch (e) { replace(error, ui.banner({tone:'danger', text:safeError(e)})); return false; }
      }}]});
  }

  function showCode(result, permission) {
    const code = ui.input({type: 'password', value: result.code, readonly: true, autocomplete: 'off', cls: 'mono', revealable: true});
    const timer = h('span', {class: 'fleet-timer', role: 'timer'});
    const copy = button({label: tr('invite.copy'), variant: 'primary', icon: 'copy', onClick: () => {
      if (code.value && remainingTime(result.expires)) return ui.copyText(code.value);
    }});
    let interval;
    const clear = () => { clearInterval(interval); code.value = ''; pendingInvite = null; };
    const m = open({title: tr('invite.title'), icon: 'lock',
      body: stack(row(roleBadge(permission), timer), hint(scopeSummary(result.scope, data.host.servers || [])),
        ui.field({label: tr('invite.code'), input: code, help: tr('invite.copyHint')}),
        copy, hint(tr('invite.secret'))),
      actions: [{label: t('common.close'), variant: 'secondary'}], onClose: clear});
    const until = result.expires;
    nextSync = Date.now() + 3000;
    pendingInvite = {clientCount: data.host.clients.length, until, preparing() {
      code.value = '';
      clearInterval(interval);
      m.setBody(ui.banner({tone:'info', text:tr('access.pending')}));
    }, finish(reason) {
      clear();
      const ok = reason === 'claimed';
      m.setBody(ui.banner({tone: ok ? 'ok' : 'info', text: tr('invite.' + reason)}));
      m.buttons[0].focus();
    }};
    const tick = () => {
      const remaining = remainingTime(result.expires);
      timer.textContent = tr('invite.left', {time: fmt.clock(remaining)});
      if (!remaining) { pendingInvite?.finish('expired'); load(); }
    };
    interval = setInterval(tick, 1000);
    tick();
  }

  function addPeer() {
    const name = ui.input({maxlength: 48, placeholder: tr('addPeer.example')});
    const own = ui.input({maxlength: 48, placeholder: tr('addPeer.ownExample')});
    const preview = h('div', {'aria-live': 'polite'});
    const error = h('div');
    const code = ui.input({type: 'password', autocomplete: 'off', maxlength: 180, revealable: true, cls: 'mono',
      onInput: () => {
        const parsed = previewInvite(code.value);
        replace(preview, parsed ? row(address(parsed), roleBadge(parsed.role)) : null);
        codeField.setError('');
        replace(error);
      }});
    const nameField = ui.field({label: tr('addPeer.name'), input: name, help: tr('addPeer.nameHelp')});
    const ownField = ui.field({label: tr('addPeer.own'), input: own, help: tr('addPeer.ownHelp')});
    const codeField = ui.field({label: tr('invite.code'), input: code, help: tr('addPeer.help')});
    open({title: tr('add'), icon: 'link', body: stack(codeField, preview, nameField, ownField, error),
      onClose: () => { code.value = ''; },
      actions: [cancel, {label: tr('addPeer.submit'), variant: 'primary', icon: 'link', onClick: async () => {
        const target = previewInvite(code.value);
        nameField.setError(!name.value.trim() ? tr('nameRequired') : '');
        ownField.setError(!own.value.trim() ? tr('nameRequired') : '');
        const bad = !target || data.sim !== (target.address === '127.0.0.1');
        codeField.setError(bad ? tr('error.invite') : '');
        if (bad || !name.value.trim() || !own.value.trim()) {
          (bad ? code.input : !name.value.trim() ? name : own).focus();
          return false;
        }
        try {
          await api.post(BASE + '/peers', {name: name.value.trim(), client_name: own.value.trim(), code: code.value.trim()}, opts);
          code.value = '';
          await load(); done(tr('addPeer.success')); return true;
        } catch (e) { replace(error, ui.banner({tone: 'danger', text: safeError(e)})); return false; }
      }}]});
  }

  function makePeer(peer) {
    const body = h('div', {class: 'fleet-servers'});
    const status = h('div', {class: 'fleet-link', role: 'status'});
    const permission = h('span', null, roleBadge(peer.role));
    const checked = h('span', {class: 'hint'});
    const refreshOne = button({icon: 'refresh', variant: 'ghost', size: 'sm',
      ariaLabel: tr('peer.refresh', {name: peer.name}), onClick: () => update()});
    const forget = button({icon: 'trash', variant: 'ghost', size: 'sm', ariaLabel: tr('peer.remove', {name: peer.name}),
      onClick: () => confirmChange(tr('peer.remove', {name: peer.name}), tr('peer.forgetHint'), tr('peer.forget'),
        () => api.del(endpoint(peer), {}, opts))});
    const card = ui.card({title: h('bdi', {class: 'fleet-name'}, peer.name), icon: 'server', cls: 'fleet-peer',
      actions: [refreshOne, forget], body: [row(address(peer), permission, status), body],
      footer: [checked, h('span', {class: 'hint'}, tr('peer.auto'))]});
    const view = {peer, card, update, loaded: false, next: 0};
    const alive = () => !disposed && peerViews.get(peer.id) === view;
    let request, signature, result, submitting = false;
    replace(status, badge(tr('peer.checking'), 'neutral', 'clock'));

    function update() {
      if (!alive() || submitting) return;
      if (request) return request;
      refreshOne.setBusy(true);
      request = get(endpoint(peer)).then(res => {
        if (!alive()) return;
        if (!Array.isArray(res?.servers) || !Array.isArray(res?.jobs)) throw new Error();
        result = res;
        render();
        view.next = Date.now() + (res.jobs.some(active) || res.servers.some(s => s.busy) ? 2500 : 15000);
      }).catch(e => {
        if (!alive()) return;
        result = null;
        signature = null;
        replace(status, badge(tr('peer.offline'), 'warn', 'alert'));
        replace(body, ui.banner({tone: 'warn', text: safeError(e)}));
        view.next = Date.now() + 30000;
      }).finally(() => {
        request = null;
        view.loaded = true;
        refreshOne.setBusy(false);
        checked.textContent = tr('peer.checked', {time: fmt.time(Date.now())});
      });
      return request;
    }

    function render() {
      const next = JSON.stringify([submitting, result]);
      if (signature === next) return;
      signature = next;
      const restricted = result.servers.length && result.servers.every(s => Array.isArray(s.allowed_actions) && !s.allowed_actions.length);
      replace(permission, roleBadge(restricted ? 'read' : peer.role));
      replace(status, badge(tr('peer.online'), 'ok', 'check'), h('span', {class: 'hint'}, 'v' + result.version));
      const focused = body.contains(document.activeElement) && document.activeElement.dataset.fleetAction;
      replace(body, result.servers.length ? result.servers.map(serverRow) : hint(tr('peer.empty')));
      if (focused) [...body.querySelectorAll('button')].find(btn => btn.dataset.fleetAction === focused)?.focus({preventScroll: true});
    }

    function serverRow(server) {
      const jobs = result.jobs.filter(job => job.server_id === server.id);
      const job = jobs.find(active) || jobs.at(-1);
      const actionButtons = availableActions(peer.role, server, jobs).map(action => {
        const btn = button({label: tr('action.' + action), variant: action === 'stop' ? 'danger-outline' :
          action === 'start' ? 'primary' : 'secondary', size: 'sm', icon: commands[action], disabled: submitting,
          ariaLabel: tr('action.aria', {action: tr('action.' + action), server: server.name, name: peer.name}),
          onClick: () => ask(server, action)});
        btn.dataset.fleetAction = server.id + '/' + action;
        return btn;
      });
      return h('section', {class: 'fleet-server', 'aria-label': server.name},
        h('div', {class: 'fleet-server-top'},
          h('div', {class: 'fleet-server-title'}, h('h4', null, h('bdi', null, server.name)), hint(ui.mapName(server.map))),
          ui.statusPill(server)),
        row(job ? activity(job) : server.busy ? badge(tr('job.busy'), 'neutral', 'clock') : null,
          actionButtons.length ? h('div', {class: 'fleet-actions'}, actionButtons) : null));
    }

    function activity(job) {
      const kind = Object.hasOwn(commands, job.kind) ? tr('action.' + job.kind) : tr('job.task');
      const detail = active(job) && Number.isFinite(job.progress) ? ' · ' + fmt.percent(job.progress, 0) : '';
      const state = t('fleet.job.' + job.state, {}, tr('job.busy'));
      return badge(kind + ' · ' + state + detail, job.state === 'failed' ? 'danger' : job.state === 'done' ? 'ok' : 'info',
        job.state === 'failed' ? 'alert' : job.state === 'done' ? 'check' : 'clock');
    }

    function ask(server, action) {
      const stop = action === 'stop';
      const countdown = stop ? ui.select({value: 1, options: [0, 1, 5, 15].map(value =>
        ({value, label: value ? tr('action.minutes', {n: value}) : tr('action.now')}))}) : null;
      const error = h('div');
      open({title: tr('action.' + action + 'Title'), icon: commands[action], role: stop ? 'alertdialog' : 'dialog',
        tone: stop ? 'warn' : 'accent',
        body: stack(h('div', {class: 'fleet-target'}, h('bdi', null, peer.name), ui.icon('arrowr'), h('bdi', null, server.name)),
          hint(tr('action.' + action + 'Help')),
          stop ? ui.field({label: tr('action.countdown'), input: countdown}) : null, error),
        actions: [cancel, {label: tr('action.' + action), icon: commands[action], variant: stop ? 'danger' : 'primary',
          onClick: async m => {
            if (request) await request;
            if (dialog !== m) return false;
            const current = result?.servers.find(s => s.id === server.id);
            if (!alive() || submitting || !current || current.name !== server.name || current.map !== server.map ||
                !availableActions(peer.role, current, result.jobs).includes(action)) {
              replace(error, ui.banner({tone: 'warn', text: tr('action.changed')}));
              return false;
            }
            submitting = true;
            render();
            try {
              const {job} = await api.post(endpoint(peer) + '/action', {server_id: server.id, action, confirm: true,
                countdown_min: stop ? Number(countdown.value) : 0}, opts);
              if (alive()) {
                result.jobs = [...result.jobs.filter(j => j.id !== job.id), job];
                done(tr('action.accepted', {name: peer.name}));
              }
            } catch (e) {
              failed(e);
            } finally {
              submitting = false;
              if (alive()) { render(); update(); }
            }
            return true;
          }}]});
    }
    return view;
  }

  load();
  const pulse = setInterval(() => {
    if (disposed || document.hidden || !data?.supported) return;
    if (Date.now() >= nextSync) {
      nextSync = Date.now() + (pendingInvite ? 3000 : 15000);
      load();
    }
    for (const view of peerViews.values()) if (view.next <= Date.now()) view.update();
  }, 1000);
  return {unmount() {
    disposed = true;
    clearInterval(pulse);
    for (const controller of reads) controller.abort();
    dialog?.close(false);
    peerViews.clear();
  }};
}

