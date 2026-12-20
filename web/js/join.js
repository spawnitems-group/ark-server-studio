// Every observation has its own source. A listing is never proof of a WAN join.
export function joinEvidence(rt, listing, now = Date.now() / 1000) {
  const process = !!rt.pid;
  const online = process && !!rt.online_at && rt.state === 'running';
  const player = online && rt.last_player_seen_at >= (rt.started_at || 0) ? rt.last_player_seen_at : null;
  let listed = 'unchecked';
  if (online && listing && listing.checked_at >= rt.online_at) {
    if (now - listing.checked_at > 300) listed = 'expired';
    else if (listing.name_mismatch) listed = 'mismatch';
    else if (listing.listed === true && listing.public_ip && listing.match) listed = 'listed';
    else if (listing.listed === false && listing.public_ip) listed = 'absent';
    else listed = 'unknown';
  }
  return {process, online, player, listed};
}

// Keep the copyable instructions independent of network probes and credentials.
export function joinGuide(server, t) {
  const name = String(server.session_name || server.name || '').replace(/[\r\n]+/g, ' ').trim();
  const locked = server.server_password_set ?? (server.server_password ? true : undefined);
  const steps = [
    t('join.browse'),
    t(locked === true ? 'join.locked' : locked === false ? 'join.open' : 'join.unknown'),
    t('join.search', {name}),
  ];
  if (locked === true) steps.push(t('join.enter'));
  return {name, locked, steps};
}

export function inviteMessage(server, t) {
  const {name, steps} = joinGuide(server, t);
  return [t('invite.text.title', {name}), ...steps.map((step, i) => (i + 1) + '. ' + step)].join('\n');
}

export function guidePanel(server, t, h) {
  const {locked, steps} = joinGuide(server, t);
  return h('section', {class: 'join-guide', 'aria-label': t('join.title')},
    h('strong', null, t('join.title')),
    h('ol', null, steps.map(step => h('li', null, step))),
    locked === true ? h('p', {class: 'hint'}, t('join.direct')) : null,
    h('p', {class: 'hint'}, t('join.privacy')));
}
