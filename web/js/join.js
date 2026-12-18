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
