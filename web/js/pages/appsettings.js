// App settings: language, theme, startup behaviour, CurseForge key (optional), default folders, export/import,
// about (name, version, author, licence, links, data folder) and keyboard shortcuts.
import { pageRoot, pageHead, banner, fill, fmt, tx, copyText } from './b_common.js';
import * as brand from '../brand.js';
import { setLang, detectLang } from '../i18n.js';

export const meta = { id: 'appsettings', scope: 'global', group: 'manager', icon: 'cog', titleKey: 'nav.appsettings', order: 20 };

const PATH_BAD = /["<>|?*]/;

export function mount(el, ctx) {
  const { ui, t, api } = ctx;
  pageRoot(el, 'appsettings');
  let app = null; let err = null; let sys = null; let disposed = false;

  el.appendChild(pageHead(ui, t('appsettings.title'), t('appsettings.lead')));
  const left = ui.h('div', { class: 'stack gap16' });
  const right = ui.h('div', { class: 'stack gap16' });
  el.appendChild(ui.h('div', { class: 'as-grid' }, left, right));

  async function load() {
    try { app = await api.get('/api/app'); err = null; } catch (e) { err = e; app = app || (ctx.store.state.app ? { ...ctx.store.state.app } : null); }
    try { sys = await api.get('/api/system'); } catch { sys = null; }
    if (!disposed) render();
  }
  async function put(patch, okText) {
    const res = await api.put('/api/app', patch);
    app = { ...app, ...(res || patch) };
    if (ctx.store.setApp) ctx.store.setApp(patch);
    for (const w of (res && res.warnings) || []) ui.toast({ level: 'warn', text: tx(t, w.key, w.params, w.text || w.key) });
    if (okText) ui.toast({ level: 'success', text: okText, timeout: 2500 });
    return true;
  }
  const sec = (id, title, body, right2) => ui.h('section', { class: 'card', 'aria-labelledby': 'as-' + id },
    ui.h('div', { class: 'card-h' }, ui.h('h3', { id: 'as-' + id, text: title }), right2 ? ui.h('div', { class: 'r' }, right2) : null),
    ui.h('div', { class: 'card-b stack gap12' }, body));

  function render() {
    if (!app && err) { fill(left, ui.h('section', { class: 'card' }, ui.errorState(err, () => load()))); fill(right); return; }
    if (!app) { fill(left, ui.loading({ cards: 0, lines: 6 })); fill(right); return; }
    fill(left, appearance(), startup(), mods(), transfer());
    fill(right, about(), folders(), web(), shortcuts());
  }

  function appearance() {
    const langSeg = ui.segmented({ labelledby: 'as-lang-l', value: app.lang || 'auto',
      options: [{ value: 'auto', label: t('appsettings.auto') }, { value: 'de', label: 'Deutsch' }, { value: 'en', label: 'English' }],
      onChange: async (v) => {
        try { await put({ lang: v }); await setLang(v === 'auto' ? detectLang() : v); }
        catch (e) { ui.errorToast(e); }
      } });
    const themeSeg = ui.segmented({ labelledby: 'as-theme-l', value: app.theme || 'auto',
      options: [{ value: 'auto', label: t('appsettings.system'), icon: 'monitor' }, { value: 'dark', label: t('appsettings.dark'), icon: 'moon' }, { value: 'light', label: t('appsettings.light'), icon: 'sun' }],
      onChange: async (v) => {
        const eff = v === 'auto' ? (window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark') : v;
        document.documentElement.dataset.theme = eff;
        document.documentElement.dataset.themePref = v;
        try { localStorage.setItem('asm.theme', v); } catch { /* ignore */ }
        try { await put({ theme: v }); } catch (e) { ui.errorToast(e); }
      } });
    return sec('look', t('appsettings.appearance'), [
      ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', id: 'as-lang-l', text: t('appsettings.language') }), langSeg, ui.h('div', { class: 'hint', text: t('appsettings.languageHelp') })),
      ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', id: 'as-theme-l', text: t('appsettings.theme') }), themeSeg),
    ]);
  }

  function sw(key, label, help, opts = {}) {
    const row = ui.switchRow({ label, help, checked: !!app[key], disabled: opts.disabled, onChange: async (v) => {
      try { await put({ [key]: v }, opts.okText ? opts.okText(v) : t('b.saved')); return true; } catch (e) { ui.errorToast(e); return false; }
    } });
    return row;
  }
  function startup() {
    const winOnly = app.autostart_supported === false;
    return sec('start', t('appsettings.startup'), [
      sw('autostart_windows', t('appsettings.autostart'), winOnly ? t('appsettings.autostartWinOnly') : t('appsettings.autostartHelp'), { disabled: winOnly }),
      sw('start_minimized', t('appsettings.minimized'), t('appsettings.minimizedHelp')),
      ui.h('p', {class: 'hint', text: t('appsettings.trayHelp')}),
      ui.h('p', { class: 'hint', text: t('appsettings.serverAutostartHint') }),
    ]);
  }

  function mods() {
    let val = app.curseforge_api_key || '';
    const inp = ui.input({ type: 'password', value: val, revealable: true, autocomplete: 'off', cls: 'mono', placeholder: t('appsettings.cfPlaceholder'), onInput: (v) => { val = v.trim(); f.setError(''); } });
    const f = ui.field({ label: t('appsettings.cfKey'), input: inp, help: t('appsettings.cfHelp') });
    const saveBtn = ui.button({ label: t('b.save'), size: 'sm', variant: 'secondary', icon: 'check', onClick: async () => {
      if (val && (val.length < 20 || /\s/.test(val))) { f.setError(t('appsettings.cfInvalid')); return; }
      await put({ curseforge_api_key: val }, val ? t('appsettings.cfSaved') : t('appsettings.cfRemoved'));
    } });
    return sec('mods', t('appsettings.mods'), [
      ui.h('p', { class: 'muted', text: t('appsettings.cfWhy') }),
      f, ui.h('div', { class: 'row gap8 wrap' }, saveBtn,
        ui.button({ label: t('appsettings.cfGet'), size: 'sm', variant: 'ghost', iconRight: 'ext', onClick: () => brand.openExternal('https://www.curseforge.com/', api) })),
    ], app.curseforge_api_key ? ui.badge(t('appsettings.cfActive'), 'ok', 'check') : ui.badge(t('appsettings.optional'), 'neutral'));
  }

  function folders() {
    const vals = { default_install_root: app.default_install_root || '', steamcmd_dir: app.steamcmd_dir || '', backup_root: app.backup_root || '' };
    const fields = {};
    const mk = (key, label, help) => {
      const inp = ui.input({ value: vals[key], cls: 'mono', placeholder: t('appsettings.folderAuto'), onInput: (v) => { vals[key] = v.trim(); fields[key].setError(''); } });
      fields[key] = ui.field({ label, input: inp, help });
      return fields[key];
    };
    const saveBtn = ui.button({ label: t('appsettings.saveFolders'), size: 'sm', variant: 'secondary', icon: 'check', onClick: async () => {
      let bad = false;
      for (const [k, v] of Object.entries(vals)) {
        if (v && (PATH_BAD.test(v.slice(2)) || /[\\/]$/.test(v) && v.length > 3 || !/^([A-Za-z]:[\\/]|\\\\|\/)/.test(v))) { fields[k].setError(t('appsettings.folderInvalid')); bad = true; }
      }
      if (bad) return;
      await put({ ...vals }, t('appsettings.foldersSaved'));
    } });
    return sec('folders', t('appsettings.folders'), [
      mk('default_install_root', t('appsettings.fInstall'), t('appsettings.fInstallHelp')),
      mk('steamcmd_dir', t('appsettings.fSteamcmd'), t('appsettings.fSteamcmdHelp')),
      mk('backup_root', t('appsettings.fBackups'), t('appsettings.fBackupsHelp')),
      ui.h('div', null, saveBtn),
    ]);
  }

  function web() {
    const addr = location.origin;
    return sec('web', t('appsettings.web'), [
      ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: t('appsettings.address') }),
        ui.h('div', { class: 'input-group' }, ui.h('div', { class: 'input mono as-ro', text: addr }), ui.copyButton(addr, { variant: 'secondary', ariaLabel: t('appsettings.copyAddress') })),
        ui.h('div', { class: 'hint', text: t('appsettings.addressHelp') })),
      banner(ui, { tone: 'info', icon: 'lock', text: t('appsettings.localOnly') }),
    ]);
  }

  function transfer() {
    let secrets = false;
    const exportBtn = ui.button({ label: t('appsettings.export'), icon: 'download', variant: 'secondary', onClick: async () => {
      await api.download('/api/export' + (secrets ? '?secrets=1' : ''));
      ui.toast({ level: 'success', text: t('appsettings.exported') });
    } });
    const file = ui.h('input', { type: 'file', accept: '.json,application/json', class: 'sr-only', id: 'as-import-file', tabindex: '-1' });
    const importBtn = ui.button({ label: t('appsettings.import'), icon: 'upload', variant: 'secondary', onClick: () => file.click() });
    file.addEventListener('change', async () => {
      const f = file.files && file.files[0];
      file.value = '';
      if (!f) return;
      let cfg;
      try { cfg = JSON.parse(await f.text()); } catch { ui.toast({ level: 'error', title: t('appsettings.importBad'), text: t('appsettings.importBadText') }); return; }
      let report = null;
      try { report = await api.post('/api/import', { config: cfg, dry_run: true }); } catch (e) { ui.errorToast(e, { title: t('appsettings.importBad') }); return; }
      const lines = [];
      const r = report && (report.report || report);
      if (r) {
        if (r.servers != null) lines.push(t('appsettings.importServers', { n: Array.isArray(r.servers) ? r.servers.length : r.servers }));
        for (const w of r.warnings || []) lines.push(typeof w === 'string' ? w : tx(t, w.key, w.params, w.text || ''));
      }
      const ok = await ui.confirm({ title: t('appsettings.importTitle', { file: f.name }),
        body: ui.h('div', { class: 'stack gap8' }, ui.h('p', { text: t('appsettings.importBody') }), lines.length ? ui.h('ul', { class: 'as-list' }, lines.map((l) => ui.h('li', { text: l }))) : null),
        risk: 'medium', confirmLabel: t('appsettings.importConfirm'), icon: 'upload' });
      if (!ok) return;
      try {
        await api.post('/api/import', { config: cfg });
        ui.toast({ level: 'success', text: t('appsettings.imported') });
        await ctx.store.refresh();
        load();
      } catch (e) { ui.errorToast(e); }
    });
    return sec('transfer', t('appsettings.transfer'), [
      ui.h('p', { class: 'muted', text: t('appsettings.transferHelp') }),
      ui.checkbox({ label: t('appsettings.withSecrets'), checked: false, onChange: (v) => { secrets = v; } }),
      ui.h('p', { class: 'hint', text: t('appsettings.withSecretsHelp') }),
      ui.h('div', { class: 'row gap8 wrap' }, exportBtn, importBtn, file),
    ]);
  }

  function about() {
    const version = (sys && sys.version) || ctx.store.state.version || '';
    const link = (label, url, icon, cls) => ui.button({ label, icon, size: 'sm', variant: 'ghost', cls, title: url, onClick: () => brand.openExternal(url, api) });
    const dataDir = (sys && sys.data_dir) || app.data_dir || '';
    return sec('about', t('appsettings.about'), [
      ui.h('div', { class: 'as-brand' },
        ui.h('img', { src: brand.LOGO.s256, alt: '', width: '44', height: '44', class: 'as-logo' }),
        ui.h('div', null,
          ui.h('div', { class: 'as-name' }, brand.FULL_NAME, ' ', ui.h('span', { class: 'as-ver mono', text: version ? 'v' + version : '' }), ctx.store.state.sim ? ui.badge(t('appsettings.sim'), 'warn') : null),
          ui.h('div', { class: 'hint', text: `${brand.COPYRIGHT} (${brand.BRAND}) · ${brand.LICENSE}` }),
          ui.h('div', { class: 'hint', text: t('appsettings.free') }))),
      ui.h('div', { class: 'row gap4 wrap as-links' },
        link(t('appsettings.website'), brand.SITE_URL, 'globe'),
        link('GitLab', brand.REPO_URL, 'code'),
        link(t('appsettings.releases'), brand.RELEASES_URL, 'download'),
        link(t('appsettings.help'), brand.HELP_URL, 'book'),
        ui.button({ label: t('appsettings.kofi'), size: 'sm', variant: 'secondary', cls: 'as-kofi', title: t('appsettings.kofiTip'), onClick: () => brand.openExternal(brand.KOFI_URL, api) })),
      dataDir ? ui.h('div', { class: 'field' }, ui.h('div', { class: 'lbl', text: t('appsettings.dataDir') }),
        ui.h('div', { class: 'input-group' }, ui.h('div', { class: 'input mono as-ro', title: dataDir, text: dataDir }), ui.copyButton(dataDir, { variant: 'secondary', ariaLabel: t('appsettings.copyDataDir') })),
        ui.h('div', { class: 'hint', text: t('appsettings.dataDirHelp') })) : null,
      sys ? ui.h('div', { class: 'hint as-sys' }, [sys.os, sys.cpu_name, sys.ram_total_mb ? fmt.mb(sys.ram_total_mb) + ' RAM' : null, sys.frozen === false ? 'Python ' + sys.python : null].filter(Boolean).join(' · ')) : null,
    ]);
  }

  function shortcuts() {
    const rows = [['Ctrl K', t('appsettings.sc.palette')], ['Esc', t('appsettings.sc.close')], ['Tab / Shift Tab', t('appsettings.sc.tab')],
      ['↑ ↓', t('appsettings.sc.history')], ['Tab', t('appsettings.sc.complete')], ['Alt ↑ ↓', t('appsettings.sc.mods')]];
    return sec('keys', t('appsettings.shortcuts'), ui.h('dl', { class: 'as-keys' }, rows.map(([k, v]) => [ui.h('dt', null, k.split(' / ').map((x, i) => [i ? ' / ' : null, ui.kbd(x)])), ui.h('dd', { text: v })])));
  }

  load();
  render();
  return { unmount() { disposed = true; }, onEvent(ev) { if (ev.type === 'config' && ev.data && (ev.data.changed || []).includes('app') && !el.contains(document.activeElement)) load(); } };
}
