// Overview: "Is it running? Who's on? Is anything coming?" (10-ux §4.2, mockup dashboard)
import {asFix, runFix} from '../doctor-actions.js';
import {mountLiveLog} from '../live-log.js';
import {guidePanel, joinEvidence} from '../join.js';
import {DAMAGE_SETTING_ID} from '../brand.js';

export const meta = {id: 'dashboard', scope: 'server', group: 'top', icon: 'dashboard', titleKey: 'nav.dashboard', order: 0};

export function firewallCheck(net) {
  const fw = net?.firewall || {};
  if (fw.rule_present === true) return 'port';
  if (fw.program_rule_present === true) return 'program';
  return fw.rule_present === false && fw.program_rule_present === false ? 'missing' : 'unknown';
}

export function connectionChecks(net, state) {
  const confirmed = !!net?.public_ip && net.cgnat === false;
  return {
    confirmed,
    ready: confirmed && state === 'running' && ['port', 'program'].includes(firewallCheck(net))
  };
}

export function mount(el, ctx) {
  const {ui, t, store, api, fmt, actions, serverId: sid, navigate} = ctx;
  const {h} = ui;
  const enc = encodeURIComponent;
  const slots = {
    banner: h('div', {class: 'dash-banners'}), crash: h('div'), install: h('div'), hero: h('div'), stats: h('div'),
    liveLog: h('div'), invite: h('div'), upcoming: h('div'), quick: h('div'),
  };
  el.append(slots.banner, slots.crash, slots.install, slots.hero, slots.stats, slots.liveLog,
    h('div', {class: 'grid dash-cols mt16'}, h('div', {class: 'stack gap16'}, slots.invite), h('div', {class: 'stack gap16'}, slots.quick, slots.upcoming)));
  const liveLog = mountLiveLog(slots.liveLog, ctx);
  const keys = {};
  let net = null, netErr = null, settings = null, diag = null, diagFor = null;
  let disposed = false, lookup = null, lookupKey, listing, lookupBusy = false;

  const S = () => store.server(sid) || {};
  const R = () => store.runtime(sid) || {state: 'stopped'};
  const once = (name, key, fn) => { if (keys[name] === key) return; keys[name] = key; fn(); };

  /* ---------- banners ---------- */
  function renderBanners() {
    const rt = R();
    const k = [rt.update_available, rt.latest_buildid, (rt.mods_update_available || []).length, rt.needs_restart, (rt.warnings || []).length, ctx.lang].join('|');
    once('banner', k, () => {
      const out = [];
      if (rt.update_available) {
        out.push(ui.banner({tone: 'info', icon: 'pkg', title: t('dash.update.title', {build: rt.latest_buildid}),
          text: s().auto_update && s().auto_update.enabled ? t('dash.update.auto') : t('dash.update.manual'),
          actions: [ui.button({label: t('common.details'), size: 'sm', onClick: () => navigate(`#/s/${enc(sid)}/updates`)})]}));
      } else if ((rt.mods_update_available || []).length) {
        out.push(ui.banner({tone: 'info', icon: 'puzzle', title: t('dash.mods_update.title', {count: rt.mods_update_available.length}), text: t('dash.mods_update.text'),
          actions: [ui.button({label: t('nav.mods'), size: 'sm', onClick: () => navigate(`#/s/${enc(sid)}/mods`)})]}));
      }
      if (rt.needs_restart && rt.state === 'running') {
        out.push(ui.banner({tone: 'warn', icon: 'restart', title: t('dash.needs_restart.title'), text: t('dash.needs_restart.text'),
          actions: [ui.button({label: t('action.restart'), size: 'sm', icon: 'restart', onClick: () => actions.restart(sid)})]}));
      }
      for (const w of rt.warnings || []) out.push(ui.banner({tone: 'warn', text: t(w.key, w.params || {}, w.text || w.key)}));
      ui.replace(slots.banner, out);
    });
  }
  const s = S;

  /* ---------- crash card ---------- */
  async function loadDiag() {
    const rt = R();
    if (!rt.last_crash || diagFor === rt.last_crash.at) return;
    diagFor = rt.last_crash.at;
    try { diag = await api.get(`/api/servers/${enc(sid)}/diagnose`); } catch (e) { diag = {findings: []}; }
    keys.crash = null; renderCrash();
  }
  function renderCrash() {
    const rt = R();
    const show = rt.state === 'crashed' || (rt.last_crash && rt.state === 'stopped');
    const k = show ? [rt.last_crash && rt.last_crash.at, rt.state, !!diag, ctx.lang, rt.watchdog && rt.watchdog.suspended].join('|') : 'none';
    once('crash', k, () => {
      if (!show) { ui.clear(slots.crash); return; }
      loadDiag();
      const lc = rt.last_crash || {};
      const f = diag && diag.findings && diag.findings[0];
      const title = f ? (f.title_key ? t(f.title_key, f.params || {}, f.title) : f.title) : t(lc.title_key || 'dash.crash.title', {time: fmt.time(lc.at)}, t('dash.crash.title', {time: fmt.time(lc.at)}));
      const ev = [];
      if (f && f.explain) ev.push(h('p', null, f.explain_key ? t(f.explain_key, f.params || {}, f.explain) : f.explain));
      ev.push(h('p', {class: 'crash-safe'}, ui.icon('shield', {size: 'sm'}), t('dash.crash.safe')));
      const evid = [];
      if (lc.exit_code != null) evid.push(t('dash.crash.exit', {code: String(lc.exit_code)}));
      if (rt.watchdog && rt.watchdog.suspended) evid.push(t('dash.crash.watchdog_stopped', {n: rt.watchdog.restarts_in_window}));
      for (const line of (f && f.evidence || []).slice(0, 3)) evid.push(line);
      const fixes = [];
      const fix = asFix(f?.auto_fix);
      if (fix) fixes.push(ui.button({label: t(fix.label_key, fix.params, t('dash.crash.fix')), icon: 'wrench', variant: 'primary',
        onClick: () => runFix(ctx, fix, {details: f.fix_key ? t(f.fix_key, f.params, f.fix) : f.fix})}));
      fixes.push(ui.button({label: t('dash.crash.restart_plain'), icon: 'restart', variant: fixes.length ? 'secondary' : 'primary', onClick: () => actions.start(sid)}));
      fixes.push(ui.button({label: t('dash.crash.details'), icon: 'file', variant: 'ghost', onClick: () => navigate(`#/s/${enc(sid)}/logs`)}));
      ui.replace(slots.crash, h('section', {class: 'card crash mb16', role: 'alert'},
        h('div', {class: 'card-h'}, h('div', {class: 'modal-icon danger'}, ui.icon('octagon', {size: 'lg'})),
          h('div', {class: 'card-tt'}, h('h3', {class: 'crash-t'}, title), h('p', {class: 'hint'}, t('dash.crash.when', {time: fmt.relTime(lc.at)})))),
        h('div', {class: 'card-b'}, ev,
          evid.length ? h('div', {class: 'crash-ev'}, evid.map(x => h('div', {class: 'ev'}, ui.icon('chevr', {size: 'xs'}), h('span', {class: 'mono-s'}, x)))) : null,
          h('div', {class: 'row gap8 wrap mt12'}, fixes))));
    });
  }

  /* ---------- install / update progress ---------- */
  function renderInstall() {
    const rt = R();
    const job = rt.job && ['install', 'update', 'validate', 'autopilot'].includes(rt.job.kind) ? rt.job : null;
    const show = rt.state === 'installing' || rt.state === 'updating' || (job && ['queued', 'running'].includes(job.state));
    once('install', show ? (job && job.id) + rt.state + ctx.lang : 'none', () => {
      if (!show) { ui.clear(slots.install); return; }
      ui.replace(slots.install, ui.card({cls: 'mb16 install-card', icon: 'download',
        title: rt.state === 'updating' ? t('dash.updating.title') : t('dash.installing.title'),
        subtitle: t('dash.installing.sub'),
        body: [job ? ui.jobProgress(job.id) : ui.progress(null)]}));
    });
  }

  /* ---------- hero ---------- */
  function renderHero() {
    const sv = S(), rt = R();
    const map = store.map(sv.map);
    const pl = rt.player_list || [];
    const k = [sv.name, sv.map, rt.state, rt.phase, rt.players, rt.max_players, rt.buildid, rt.update_available, sv.platforms, (sv.mods || []).length,
      settings && settings.pve, ctx.lang, Math.floor(Date.now() / 60000), pl.map(p => p.name).join(), store.activeJobs(sid).length, actions.transitionHint(rt, store.activeJobs(sid))].join('|');
    once('hero', k, () => {
      if (rt.state === 'not_installed') {
        ui.replace(slots.hero, ui.card({body: ui.empty({pixel: 'dino', title: t('dash.empty.title'), text: t('dash.empty.text'),
          actions: [ui.button({label: t('action.install'), icon: 'download', variant: 'primary', size: 'lg', onClick: async () => {
            if (sv.install_id) await actions.installServer(sv.install_id); else navigate('#/setup');
          }}), ui.button({label: t('nav.setup'), icon: 'wand', variant: 'ghost', onClick: () => navigate('#/setup')})]})}));
        return;
      }
      const tone = ui.STATE_TONE[rt.state] || 'neutral';
      const eyebrow = h('div', {class: 'eyebrow'}, ui.badge(ui.stateLabel(rt), tone, rt.state === 'running' ? 'check' : rt.state === 'crashed' ? 'octagon' : null),
        h('span', null, ui.mapName(sv.map)), settings && settings.pve != null ? h('span', null, '· ' + (settings.pve ? 'PvE' : 'PvP')) : null);
      const metaItems = [];
      if (rt.state === 'running') metaItems.push(h('span', null, ui.icon('clock', {size: 'sm'}), t('dash.uptime', {time: actions.uptime(rt) || '–'})));
      else if (rt.state === 'starting') metaItems.push(h('span', null, ui.icon('loader', {size: 'sm', cls: 'spin'}), t('dash.starting_hint')));
      const transition = actions.transitionHint(rt, store.activeJobs(sid));
      if (transition) metaItems.push(h('span', null, transition));
      if (rt.buildid) metaItems.push(h('span', null, ui.icon('pkg', {size: 'sm'}), `Build ${rt.buildid}`, rt.update_available ? ui.badge(t('dash.update_badge'), 'warn') : null));
      metaItems.push(h('span', null, ui.icon('globe', {size: 'sm'}), sv.platforms === 'ALL' || !sv.platforms ? t('dash.crossplay') : t('dash.pc_only')));
      const nm = (sv.mods || []).filter(m => m.enabled !== false).length;
      if (nm) metaItems.push(h('span', null, ui.icon('puzzle', {size: 'sm'}), t('dash.mods', {count: nm})));
      const players = rt.state === 'running' ? h('div', {class: 'hero-players'},
        pl.length ? h('div', {class: 'stack-av'}, pl.slice(0, 5).map(p => ui.avatar(p.name))) : null,
        h('span', null, h('b', null, t('dash.players_of', {n: rt.players ?? 0, max: rt.max_players ?? sv.player_slots})), ' ',
          pl.length ? t('dash.players_names', {names: pl.slice(0, 3).map(p => p.name).join(', '), more: Math.max(0, pl.length - 3)}) : t('dash.players_online'))) : null;
      const acts = [];
      if (rt.state === 'running') acts.push(ui.button({label: t('dash.copy_invite'), icon: 'copy', variant: 'primary', onClick: () => actions.copyInvite(sid)}));
      const prim = ctxPrimary(rt);
      acts.push(...prim);
      acts.push(ui.button({label: t('dash.change_map'), icon: 'map', variant: 'ghost', cls: 'hero-ghost', onClick: () => navigate(`#/servers?edit=${enc(sid)}`)}));
      if (rt.state === 'running') acts.push(ui.button({icon: 'more', variant: 'ghost', cls: 'hero-ghost', ariaLabel: t('common.more'), onClick: (e) => ui.menu(e.currentTarget, [
        {label: t('action.save_world'), icon: 'save', onClick: () => actions.saveWorld(sid)},
        {label: t('action.backup_now'), icon: 'archive', onClick: () => actions.backupNow(sid)},
        {sep: true},
        {label: t('action.kill_title'), icon: 'power', danger: true, onClick: () => actions.kill(sid)}])}));
      const img = ui.mapImage(sv.map, {full: true, cls: 'hero-img'});
      ui.replace(slots.hero, h('section', {class: 'hero', 'aria-label': sv.name}, img,
        h('div', {class: 'hero-c'}, eyebrow, h('h2', null, sv.name), h('div', {class: 'meta'}, metaItems), players, h('div', {class: 'row gap8 wrap hero-acts'}, acts))));
    });
  }
  function ctxPrimary(rt) {
    switch (rt.state) {
      case 'stopped': return [ui.button({label: t('action.start'), icon: 'play', variant: 'primary', onClick: () => actions.start(sid)})];
      case 'crashed': return [ui.button({label: t('action.restart_server'), icon: 'restart', variant: 'primary', onClick: () => actions.start(sid)})];
      case 'running': return [ui.button({label: t('action.restart'), icon: 'restart', variant: 'secondary', onClick: () => actions.restart(sid)}),
        ui.button({label: t('action.stop'), icon: 'stop', variant: 'danger-outline', onClick: () => actions.stop(sid)})];
      case 'starting': case 'stopping': case 'restarting': return actions.transitionButtons(sid, rt);
      default: return [];
    }
  }

  /* ---------- stat tiles ---------- */
  function renderStats() {
    const sv = S(), rt = R();
    const m = store.metrics(sid);
    const last = m[m.length - 1] || {};
    const k = [rt.state, rt.players, Math.round(rt.cpu || 0), Math.round((rt.ram_mb || 0) / 100), m.length, rt.next_schedule && rt.next_schedule.at, ctx.lang, Math.floor(Date.now() / 30000)].join('|');
    once('stats', k, () => {
      if (rt.state === 'not_installed') { ui.clear(slots.stats); return; }
      const on = rt.state === 'running';
      const tile = (icon, label, value, unit, extra, detail) => h('section', {class: 'card stat'},
        h('div', {class: 'l'}, ui.icon(icon, {size: 'sm'}), label), h('div', {class: 'v'}, value, unit ? h('small', null, unit) : null), extra, detail ? h('div', {class: 'd'}, detail) : null);
      const peak = m.reduce((a, x) => Math.max(a, x.players || 0), rt.players || 0);
      const totalRam = last.sys_ram_total_mb || (store.state.system && store.state.system.ram_total_mb) || null;
      const ns = rt.next_schedule;
      const nsIn = ns && ns.at ? ns.at - Date.now() / 1000 : null;
      ui.replace(slots.stats, h('div', {class: 'grid g4 mt16 stats'},
        tile('users', t('dash.stat.players'), on ? String(rt.players ?? 0) : '–', ` / ${rt.max_players ?? sv.player_slots ?? 20}`,
          ui.sparkline(m.map(x => x.players), {label: t('dash.stat.players_chart'), max: Math.max(4, Math.ceil(peak * 1.4))}), on ? t('dash.stat.peak', {n: peak}) : t(['starting','restarting'].includes(rt.state) ? 'dash.starting_hint' : 'dash.stat.offline')),
        tile('cpu', 'CPU', on && rt.cpu != null ? fmt.number(rt.cpu, 0) : '–', on ? ' %' : '',
          on ? ui.meter(rt.cpu || 0, 100, {label: 'CPU'}) : null, on ? h('span', null, ui.sparkline(m.map(x => x.cpu), {height: 20, max: 100, label: t('dash.stat.cpu_chart')})) : t(['starting','restarting'].includes(rt.state) ? 'dash.starting_hint' : 'dash.stat.offline')),
        tile('mem', t('dash.stat.ram'), on && rt.ram_mb != null ? fmt.number(rt.ram_mb / 1024, 1) : '–', on ? (totalRam ? ` / ${fmt.number(totalRam / 1024, 0)} GB` : ' GB') : '',
          on ? ui.meter(rt.ram_mb || 0, totalRam || 16384, {label: t('dash.stat.ram'), warnAt: 0.8}) : null, t('dash.stat.ram_hint')),
        tile('clock', ns ? t(`dash.next.${ns.kind}`, null, t('dash.next.generic')) : t('dash.next.generic'), nsIn != null ? fmt.duration(nsIn, {short: false}) : '–', '',
          nsIn != null ? ui.meter(Math.max(0, 86400 - nsIn), 86400, {label: '', warnAt: 2}) : null, ns ? fmt.when(ns.at) : t('dash.next.none'))));
    });
  }

  /* ---------- invite friends ---------- */
  async function loadNet() {
    try { net = await api.get(`/api/network?server_id=${enc(sid)}`); netErr = null; } catch (e) { net = null; netErr = e; }
    keys.invite = null; if (!disposed) renderInvite();
  }
  function joinRow(label, value, {copy = true} = {}) {
    return h('div', {class: 'join-box'}, h('span', {class: 'k'}, label),
      h('span', {class: 'v', title: value}, value),
      copy ? ui.copyButton(value, {ariaLabel: t('dash.invite.copy_x', {x: label})}) : null);
  }
  async function checkListing() {
    if (lookupBusy || store.state.sim) return;
    const controller = new AbortController();
    lookup = controller;
    lookupBusy = true; renderInvite();
    try {
      const result = await api.get('/api/servers/' + enc(sid) + '/listing?force=1',
        {timeout:180000, signal:controller.signal});
      if (lookup === controller) listing = result;
    } catch (e) {
      if (!controller.signal.aborted) {
        listing = {checked_at:Date.now() / 1000};
        ui.errorToast(e);
      }
    } finally {
      if (lookup === controller && !disposed) {
        lookupBusy = false; lookup = null; renderInvite();
      }
    }
  }

  function renderInvite() {
    const sv = S(), rt = R();
    const current = [sv.session_name || sv.name, sv.ports?.game, rt.pid, rt.started_at, rt.online_at].join('|');
    if (lookupKey !== current) {
      lookupKey = current;
      lookup?.abort(); lookup = null; lookupBusy = false; listing = null;
    }
    const proof = joinEvidence(rt, listing);
    const k = [current, proof.listed, lookupBusy, listing?.checked_at, Math.floor((proof.player || 0) / 60), !!net, !!netErr, net?.public_ip,
      net?.cgnat, firewallCheck(net), net?.firewall?.program_rule_profiles, net?.lan_ips?.[0], sv.name, sv.server_password_set, rt.state, ctx.lang, sv.platforms].join('|');
    once('invite', k, () => {
      const port = rt.ports?.game || sv.ports?.game || 7777;
      const {confirmed, ready: reach} = connectionChecks(net, rt.state);
      const point = (label, state, value) => h('div', {class:'proof-item ' + state},
        h('span', {class:'hint'}, t('join.proof.' + label)), h('strong', null, value));
      const status = store.state.sim ? 'sim' : lookupBusy ? 'checking' : proof.listed;
      const body = [h('div', {class:'join-proof', 'aria-live':'polite'},
        point('process', proof.process ? 'yes' : '', t('join.proof.' + (proof.process ? 'running' : 'off'))),
        point('world', proof.online ? 'yes' : '', proof.online ? t('join.proof.ready') :
          t('join.proof.' + (rt.state === 'starting' ? 'loading' : 'pending'))),
        point('list', status === 'listed' ? 'yes' : ['absent','mismatch','unknown'].includes(status) ? 'warn' : '',
          t('join.proof.' + status)),
        point('player', proof.player ? 'yes' : '', proof.player ? fmt.dateTime(proof.player) : t('join.proof.unseen'))),
        h('div', {class:'join-verify'},
          h('p', {class:'hint'}, t('join.proof.limit'), listing?.checked_at ? ' ' + t('join.proof.when', {at:fmt.time(listing.checked_at)}) : ''),
          proof.online && !store.state.sim ? ui.button({label:t('join.proof.lookup'), icon:'refresh', size:'sm',
            busy:lookupBusy, onClick:checkListing}) : null)];
      body.push(joinRow(t('dash.invite.name'), sv.session_name || sv.name));
      body.push(guidePanel(sv, t, h));
      if (sv.server_password_set) body.push(ui.button({label: t('join.copyPassword'), icon: 'copy',
        variant: 'secondary', size: 'sm', onClick: () => actions.copyGamePassword(sid)}));
      body.push(h('details', null, h('summary', null, t('join.addresses')),
        joinRow(t('dash.invite.address'), net?.public_ip ? `${net.public_ip}:${port}` :
          (netErr || net ? t('dash.invite.no_ip') : '…'), {copy: !!net?.public_ip}),
        net?.lan_ips?.[0] ? joinRow(t('dash.invite.lan'), `${net.lan_ips[0]}:${port}`) : null,
        h('p', {class: 'hint'}, t('join.external'))));
      const checks = [];
      const ck = (tone, text, sub) => h('div', {class: 'ck'}, h('span', {class: `ic ${tone}`}, ui.icon(tone === 'ok' ? 'check' : tone === 'bad' ? 'x' : 'alert', {size: 'xs'})), h('div', null, text, sub ? h('div', {class: 's'}, sub) : null));
      if (net) {
        const rule = firewallCheck(net);
        const profiles = net.firewall?.program_rule_profiles;
        if (rule === 'program') checks.push(ck('ok', t('dash.invite.program_rule'),
          Array.isArray(profiles) ? profiles.join(', ') : profiles));
        else if (rule === 'port') checks.push(ck('ok', t('dash.invite.ck_firewall')));
        else checks.push(ck('warn', rule === 'missing' ? t('dash.invite.ck_firewall_missing')
          : t('dash.invite.ck_firewall_unknown'), t('dash.invite.ck_doctor')));
        checks.push(net.cgnat === true ? ck('warn', t('dash.invite.ck_cgnat'), t('dash.invite.ck_cgnat_sub'))
          : confirmed ? ck('ok', t('dash.invite.ck_public')) : ck('warn', net.public_ip ? t('dash.invite.unknown') : t('dash.invite.ip_unavailable')));
      }
      if (sv.platforms === 'ALL' || !sv.platforms) checks.push(ck('ok', t('dash.invite.ck_crossplay')));
      ui.replace(slots.invite, ui.card({title: t('dash.invite.title'), icon: 'users',
        actions: [reach ? ui.badge(t('dash.invite.reachable'), 'ok', 'check') : net ? ui.badge(t('dash.invite.check'), 'warn', 'alert') : null,
          ui.button({label: t('dash.copy_invite'), icon: 'copy', size: 'sm', variant: 'secondary', onClick: () => actions.copyInvite(sid)})].filter(Boolean),
        body: [h('div', {class: 'stack gap8'}, body), h('div', {class: 'divider'}), h('div', {class: 'checklist'}, checks),
          h('div', {class: 'mt12'}, ui.button({label: t('dash.invite.doctor'), icon: 'heart', variant: 'ghost', size: 'sm', onClick: () => navigate(`#/s/${enc(sid)}/doctor`)}))]}));
    });
  }

  /* ---------- quick settings (incl. owner's damage-numbers wish) ---------- */
  async function loadSettings() {
    try {
      const r = await api.get(`/api/servers/${enc(sid)}/settings`);
      const v = r && r.values || {};
      const pveKey = Object.keys(v).find(k => /\|serverpve$/i.test(k));
      settings = {damage: !!v[DAMAGE_SETTING_ID], pve: pveKey ? !!v[pveKey] : null};
    } catch (e) { settings = settings || {damage: null, pve: null}; }
    keys.quick = null; keys.hero = null;
    if (!disposed) { renderQuick(); renderHero(); }
  }
  function renderQuick() {
    const sv = S();
    const k = [settings && settings.damage, sv.auto_update && sv.auto_update.enabled, sv.watchdog && sv.watchdog.enabled, sv.backup && sv.backup.every_min, ctx.lang].join('|');
    once('quick', k, () => {
      const dmg = ui.switch({checked: !!(settings && settings.damage), label: t('fun.damage.title'), disabled: !settings || settings.damage == null,
        onChange: async (v) => { const ok = await actions.damageNumbers(sid, v); if (ok && settings) settings.damage = v; return ok; }});
      const patch = (path, value) => async (v) => {
        const cur = S()[path] || {};
        try { await api.patch(`/api/servers/${enc(sid)}`, {[path]: {...cur, enabled: v}}); store.patchServer(sid, {[path]: {...cur, enabled: v}}); ui.toast({level: 'success', text: t('dash.quick.saved')}); return true; }
        catch (e) { ui.errorToast(e); return false; }
      };
      const row = (iconEl, title, desc, ctl, cls) => h('div', {class: ['quick-row', cls]}, h('div', {class: 'quick-ic'}, iconEl), h('div', {class: 'grow'}, h('div', {class: 'lbl'}, title), h('div', {class: 'hint'}, desc)), ctl);
      ui.replace(slots.quick, ui.card({title: t('dash.quick.title'), icon: 'zap',
        actions: [ui.button({label: t('nav.settings'), size: 'sm', variant: 'ghost', iconRight: 'chevr', onClick: () => navigate(`#/s/${enc(sid)}/settings`)})],
        body: [
          row(dmgPreview(h), t('fun.damage.title'), t('fun.damage.desc'), dmg, 'quick-fun'),
          row(ui.icon('pkg'), t('dash.quick.autoupdate'), t('dash.quick.autoupdate_desc'), ui.switch({checked: !!(sv.auto_update && sv.auto_update.enabled), label: t('dash.quick.autoupdate'), onChange: patch('auto_update')})),
          row(ui.icon('shield'), t('dash.quick.watchdog'), t('dash.quick.watchdog_desc'), ui.switch({checked: !!(sv.watchdog && sv.watchdog.enabled), label: t('dash.quick.watchdog'), onChange: patch('watchdog')})),
        ]}));
    });
  }

  /* ---------- coming up ---------- */
  function renderUpcoming() {
    const sv = S(), rt = R();
    const k = [JSON.stringify(sv.schedules || []), sv.backup && sv.backup.every_min, sv.auto_update && sv.auto_update.check_every_min, rt.next_schedule && rt.next_schedule.at, ctx.lang, Math.floor(Date.now() / 30000)].join('|');
    once('upcoming', k, () => {
      const items = [];
      const ns = rt.next_schedule;
      for (const sc of (sv.schedules || []).filter(x => x.enabled !== false).slice(0, 4)) {
        const at = ns && ns.kind === sc.kind ? ns.at : null;
        items.push({icon: {restart: 'restart', backup: 'archive', update: 'pkg', stop: 'stop', start: 'play', rcon: 'terminal', broadcast: 'msg'}[sc.kind] || 'clock',
          title: sc.label || t(`dash.up.kind.${sc.kind}`, null, sc.kind),
          sub: sc.at ? t('dash.up.daily_at', {time: sc.at}) + (sc.countdown_min ? ' · ' + t('dash.up.warns', {n: sc.countdown_min}) : '') : sc.every_min ? t('dash.up.every', {time: fmt.duration(sc.every_min * 60)}) : '',
          at});
      }
      if (sv.backup && sv.backup.every_min) items.push({icon: 'archive', title: t('dash.up.backup'), sub: t('dash.up.every_keeps', {time: fmt.duration(sv.backup.every_min * 60), n: sv.backup.keep_last || 24})});
      if (sv.auto_update && sv.auto_update.enabled) items.push({icon: 'pkg', title: t('dash.up.update_check'), sub: t('dash.up.every', {time: fmt.duration((sv.auto_update.check_every_min || 30) * 60)})});
      const list = items.length ? h('div', {class: 'upcoming'}, items.map(it => h('div', {class: 'up-i'},
        h('span', {class: 'up-ic'}, ui.icon(it.icon, {size: 'sm'})), h('div', {class: 'grow'}, h('div', {class: 'lbl'}, it.title), h('div', {class: 'hint'}, it.sub)),
        it.at ? h('div', {class: 'when'}, h('div', {class: 'cd'}, fmt.clock(it.at - Date.now() / 1000)), h('div', {class: 'hint'}, fmt.when(it.at))) : null)))
        : ui.empty({icon: 'clock', title: t('dash.up.none'), text: t('dash.up.none_text')});
      ui.replace(slots.upcoming, ui.card({title: t('dash.up.title'), icon: 'cal',
        actions: [ui.button({label: t('common.manage'), size: 'sm', variant: 'ghost', iconRight: 'chevr', onClick: () => navigate(`#/s/${enc(sid)}/schedules`)})], body: list}));
    });
  }

  function renderAll() {
    if (disposed) return;
    if (!store.server(sid)) { ui.replace(el, ui.empty({icon: 'server', title: t('dash.gone'), action: {label: t('nav.servers'), onClick: () => navigate('#/servers')}})); return; }
    renderBanners(); renderCrash(); renderInstall(); renderHero(); renderStats(); liveLog.update(R()); renderInvite(); renderQuick(); renderUpcoming();
  }
  renderAll();
  loadNet(); loadSettings();
  const unsub = store.subscribe(renderAll);
  const tick = setInterval(renderAll, 1000);
  const onSet = (e) => { if (e.detail && e.detail.sid === sid) loadSettings(); };
  window.addEventListener('asm:settings-changed', onSet);
  return {
    unmount() { disposed = true; lookup?.abort(); liveLog.dispose(); unsub(); clearInterval(tick); window.removeEventListener('asm:settings-changed', onSet); },
    onEvent(ev) { liveLog.event(ev); if (ev.type === 'config' && ev.data && (ev.data.changed || []).includes('installs')) loadSettings(); },
  };
}

/** tiny preview of floating damage numbers (pure CSS animation, static when reduced motion) */
export function dmgPreview(h) {
  return h('span', {class: 'dmg-preview', 'aria-hidden': 'true'}, h('i', {class: 'd1'}, '128'), h('i', {class: 'd2'}, '47'), h('i', {class: 'd3'}, '312!'));
}
