// Page registry. Each page module exports `meta` + `mount(el, ctx)` (see web/FRONTEND_CONTRACT.md).
// FALLBACK metas keep the sidebar complete even if a module is missing or fails to load.

export const PAGE_IDS = ['dashboard', 'setup', 'settings', 'mods', 'players', 'console', 'backups', 'schedules', 'updates',
  'doctor', 'logs', 'notifications', 'cluster', 'servers', 'fleet', 'appsettings'];

export const FALLBACK = {
  dashboard: {id: 'dashboard', scope: 'server', group: 'top', icon: 'dashboard', titleKey: 'nav.dashboard', order: 0},
  settings: {id: 'settings', scope: 'server', group: 'server', icon: 'sliders', titleKey: 'nav.settings', order: 10},
  mods: {id: 'mods', scope: 'server', group: 'server', icon: 'puzzle', titleKey: 'nav.mods', order: 20},
  updates: {id: 'updates', scope: 'server', group: 'server', icon: 'pkg', titleKey: 'nav.updates', order: 30},
  players: {id: 'players', scope: 'server', group: 'server', icon: 'users', titleKey: 'nav.players', order: 40},
  backups: {id: 'backups', scope: 'server', group: 'server', icon: 'archive', titleKey: 'nav.backups', order: 50},
  schedules: {id: 'schedules', scope: 'server', group: 'server', icon: 'clock', titleKey: 'nav.schedules', order: 60},
  doctor: {id: 'doctor', scope: 'server', group: 'tools', icon: 'heart', titleKey: 'nav.doctor', order: 10},
  console: {id: 'console', scope: 'server', group: 'tools', icon: 'terminal', titleKey: 'nav.console', order: 20},
  logs: {id: 'logs', scope: 'server', group: 'tools', icon: 'file', titleKey: 'nav.logs', order: 30},
  notifications: {id: 'notifications', scope: 'global', group: 'tools', icon: 'bell', titleKey: 'nav.notifications', order: 40},
  servers: {id: 'servers', scope: 'global', group: 'advanced', icon: 'server', titleKey: 'nav.servers', order: 10},
  fleet: {id: 'fleet', scope: 'global', group: 'advanced', icon: 'server', titleKey: 'nav.fleet', order: 15},
  cluster: {id: 'cluster', scope: 'global', group: 'advanced', icon: 'cluster', titleKey: 'nav.cluster', order: 20},
  setup: {id: 'setup', scope: 'global', group: 'manager', icon: 'wand', titleKey: 'nav.setup', order: 10},
  appsettings: {id: 'appsettings', scope: 'global', group: 'manager', icon: 'cog', titleKey: 'nav.appsettings', order: 20},
};

const modules = {};   // id -> {meta, mount, error}

/** Import every page module in parallel; failures are recorded, never thrown. */
export async function loadAll() {
  await Promise.all(PAGE_IDS.map(id => load(id)));
  return modules;
}

export async function load(id) {
  if (modules[id] && !modules[id].error) return modules[id];
  try {
    const m = await import(`./${id}.js`);
    if (typeof m.mount !== 'function') throw new Error(`page ${id} has no mount()`);
    modules[id] = {meta: {...FALLBACK[id], ...(m.meta || {}), id}, mount: m.mount, error: null};
  } catch (e) {
    console.error(`[pages] ${id} failed to load`, e);
    modules[id] = {meta: FALLBACK[id] || {id, scope: 'global', group: 'manager', icon: 'file', titleKey: `nav.${id}`, order: 99}, mount: null, error: e};
  }
  return modules[id];
}

export function get(id) { return modules[id] || (FALLBACK[id] ? {meta: FALLBACK[id], mount: null, error: null, pending: true} : null); }
export function metas() { return PAGE_IDS.map(id => (modules[id] ? modules[id].meta : FALLBACK[id])).filter(Boolean); }
export function isKnown(id) { return PAGE_IDS.includes(id); }
