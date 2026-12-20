// Settings: Basics (curated essentials, presets, fun toggle) · All settings (searchable catalog) · INI files (raw editor).
// Edits are only staged; a sticky save bar leads to a diff review (/settings/preview) before PUT. Typed values are never clamped.
import {normalIni, reviewIni} from '../ini-review.js';
import {DAMAGE_SETTING_ID} from '../brand.js';
import {dmgPreview} from './dashboard.js';

export const meta = {id: 'settings', scope: 'server', group: 'server', icon: 'sliders', titleKey: 'nav.settings', order: 10,
  badge: (state, sid) => (staged.get(sid) && (staged.get(sid).count() || staged.get(sid).drafts.size) ? {text: '•', tone: 'changed'} : null)};

// staged edits survive page switches (per server); cleared on save/discard
const staged = new Map();
function stageFor(sid) {
  if (!staged.has(sid)) {
    const s = {values: {}, drafts: new Map(), reset: new Set(), srv: {}, errors: {},
      count() { return Object.keys(this.values).length + this.reset.size + Object.keys(this.srv).length; }};
    staged.set(sid, s);
  }
  return staged.get(sid);
}
window.addEventListener('beforeunload', (e) => { for (const s of staged.values()) if (s.count() || s.drafts.size) { e.preventDefault(); e.returnValue = ''; return ''; } });

const PIX = {XPMultiplier: ['star', '#FCD34D'], TamingSpeedMultiplier: ['heart', '#FCA5A5'], HarvestAmountMultiplier: ['pick', '#A5B4FC'],
  BabyMatureSpeedMultiplier: ['dino', '#86EFAC'], EggHatchSpeedMultiplier: ['egg', '#FDE68A'], MatingIntervalMultiplier: ['heart', '#F9A8D4'],
  BabyCuddleIntervalMultiplier: ['people', '#93C5FD'], BabyImprintAmountMultiplier: ['people', '#C4B5FD'], OverrideOfficialDifficulty: ['dino', '#FCA5A5'],
  ItemStackSizeMultiplier: ['pick', '#FDBA74'], ResourcesRespawnPeriodMultiplier: ['pick', '#86EFAC'], CropGrowthSpeedMultiplier: ['egg', '#BEF264'],
  DayCycleSpeedScale: ['star', '#93C5FD']};
const SAFE_PLATFORMS = [['ALL', 'settings.platform.all'], ['PC', 'settings.platform.pc'], ['PC+XSX+WINGDK', 'settings.platform.pc_xbox'], ['PC+PS5', 'settings.platform.pc_ps']];

export function mount(el, ctx) {
  const {ui, t, store, api, fmt, navigate, actions, serverId: sid} = ctx;
  const {h} = ui;
  const enc = encodeURIComponent;
  const L = ctx.lang;
  const st = stageFor(sid);
  let catalog = null, meta2 = null, data = null, full = null, hints = {}, fxWarnings = [], disposed = false;
  let tab = ctx.query.tab || 'basic';
  let q = ctx.query.q || '', cat = ctx.query.cat || 'all', onlyChanged = false, showKeys = true, limit = 60;
  const byId = {}; const byKey = {};

  const head = h('div');
  const tabsSlot = h('div');
  const body = h('div', {class: 'settings-body'});
  const bar = h('div', {class: 'savebar-slot'});
  el.append(head, tabsSlot, body, bar);

  const label = (e) => (L === 'de' ? e.label_de : e.label_en) || e.label_en || e.key;
  const desc = (e) => (L === 'de' ? e.desc_de : e.desc_en) || '';
  const catName = (c) => (L === 'de' ? c.name_de : c.name_en) || c.name_en || c.id;
  const cur = (id) => (id in st.values ? st.values[id] : st.reset.has(id) ? (byId[id] || {}).default : data && data.values ? data.values[id] : undefined);
  const saved = (id) => (data && data.values ? data.values[id] : undefined);
  const isChanged = (id) => !!(data && (data.defaults_changed || []).includes(id));
  const isUnsaved = (id) => id in st.values || st.reset.has(id);
  const idOf = (key) => byKey[String(key).toLowerCase()];
  const rt = () => store.runtime(sid) || {};
  const running = () => ['running', 'starting', 'stopping', 'restarting'].includes(rt().state);
  const srvVal = (k) => (k in st.srv ? st.srv[k] : full ? full[k] : (store.server(sid) || {})[k]);

  /* ---------- loading ---------- */
  async function loadAll() {
    ui.replace(body, ui.loading({lines: 6}));
    try {
      const [c, d, f] = await Promise.all([
        api.get('/api/catalog'),
        api.get(`/api/servers/${enc(sid)}/settings?lang=${L}`),
        api.get(`/api/servers/${enc(sid)}`).catch(() => null),
      ]);
      catalog = (Array.isArray(c) ? c : (c.settings || c.entries || [])).filter(e => !e.managed);
      for (const e of catalog) { byId[e.id] = e; byKey[e.key.toLowerCase()] = byKey[e.key.toLowerCase()] || e.id; }
      data = d; full = f && f.server ? f.server : f;
      hints = (d.hints || (d.effects && d.effects.hints)) || {};
      fxWarnings = (d.effects && d.effects.warnings) || [];
      meta2 = (store.state.bootstrap && store.state.bootstrap.catalog_meta) || null;
      if (!meta2 || !meta2.categories || !meta2.categories[0] || !meta2.categories[0].id) {
        try { meta2 = await api.get('/api/catalog/meta'); } catch (e) { meta2 = {categories: []}; }
      }
      render();
      if (st.count()) refreshEffects();
    } catch (e) { ui.replace(body, ui.errorState(e, loadAll)); }
  }

  async function reloadData() {
    try {
      data = await api.get(`/api/servers/${enc(sid)}/settings?lang=${L}`);
      hints = data.hints || (data.effects && data.effects.hints) || {};
      fxWarnings = (data.effects && data.effects.warnings) || [];
      const f = await api.get(`/api/servers/${enc(sid)}`).catch(() => null); full = f && f.server ? f.server : f;
      render();
    } catch (e) { ui.errorToast(e); }
  }

  let fxTimer = null;
  function refreshEffects() {
    clearTimeout(fxTimer);
    fxTimer = setTimeout(async () => {
      const vals = {};
      for (const [k, v] of Object.entries(st.values)) if (!st.errors[k]) vals[k] = v;
      for (const k of st.reset) vals[k] = (byId[k] || {}).default;
      try {
        const fx = await api.post(`/api/effects?lang=${L}`, {server_id: sid, values: vals, lang: L});
        hints = fx.hints || hints; fxWarnings = fx.warnings || [];
        for (const [id, m] of Object.entries(hints)) {
          const chip = el.querySelector(`[data-fx="${CSS.escape(id)}"]`);
          if (chip) ui.replace(chip, fxChip(id, true));
        }
      } catch (e) { /* effects are optional */ }
    }, 280);
  }

  /* ---------- page head + tabs ---------- */
  function renderHead() {
    const count = catalog ? catalog.length : (meta2 && meta2.count) || '';
    ui.replace(head, ui.pageHead({title: t('settings.title'), text: t('settings.lead', {count}),
      actions: [ui.button({label: t('settings.history'), icon: 'history', variant: 'secondary', onClick: openHistory})]}));
    ui.replace(tabsSlot, ui.tabs({value: tab, ariaLabel: t('settings.title'), onChange: (v) => { tab = v; limit = 60; syncUrl(); render(); tabsSlot.querySelector(`#tab-${v}`)?.focus(); }, tabs: [
      {id: 'basic', label: t('settings.tab.basic')},
      {id: 'all', label: t('settings.tab.all'), badge: count},
      {id: 'ini', label: t('settings.tab.ini'), badge: st.drafts.size ? t('iniReview.pending') : t('settings.expert'), badgeTone: 'warn'}]}));
  }
  function syncUrl() {
    const p = new URLSearchParams();
    if (tab !== 'basic') p.set('tab', tab);
    if (tab === 'all' && q) p.set('q', q);
    if (tab === 'all' && cat !== 'all') p.set('cat', cat);
    const hash = `#/s/${enc(sid)}/settings${p.toString() ? '?' + p : ''}`;
    if (location.hash !== hash) history.replaceState(null, '', hash);
  }

  /* ---------- controls ---------- */
  function setVal(id, v, {err = null, rerender = false} = {}) {
    const e = byId[id];
    st.reset.delete(id);
    const same = e && JSON.stringify(v) === JSON.stringify(saved(id));
    if (same && !err) delete st.values[id]; else st.values[id] = v;
    if (err) st.errors[id] = err; else delete st.errors[id];
    markRow(id);
    renderBar();
    refreshEffects();
    if (rerender) render();
  }
  function markRow(id) {
    for (const row of el.querySelectorAll(`[data-sid="${CSS.escape(id)}"]`)) {
      row.classList.toggle('unsaved', isUnsaved(id));
      row.classList.toggle('has-err', !!st.errors[id]);
      const b = row.querySelector('.unsaved-badge'); if (b) b.hidden = !isUnsaved(id);
      const r = row.querySelector('.reset'); if (r) r.classList.toggle('ph', !(isChanged(id) || isUnsaved(id)));
    }
  }

  function control(e, {compact} = {}) {
    const id = e.id; const v = cur(id);
    const aria = label(e);
    switch (e.type) {
      case 'bool':
        return ui.switch({checked: !!v, label: aria, onChange: (x) => setVal(id, x)});
      case 'int': case 'float': {
        const step = e.step || (e.type === 'int' ? 1 : 0.1);
        const hasRange = e.min != null && e.max != null && e.max > e.min;
        const hardMin = e.hard_min ?? (e.min != null && e.min >= 0 ? 0 : -Infinity);
        const hardMax = e.hard_max ?? Infinity;
        if (hasRange) {
          return ui.slider({value: v ?? e.default ?? e.min, min: e.min, max: e.max, step, soft: true, hardMin, hardMax, ariaLabel: aria,
            suffix: /Multiplier|Scale/i.test(e.key) ? '×' : null,
            onInput: (x, {valid}) => {
              if (x != null && e.type === 'int' && !Number.isInteger(x)) { setVal(id, x, {err: t('validation.integer')}); return; }
              setVal(id, x, {err: valid ? null : t('validation.not_a_number')});
            }});
        }
        const inp = ui.input({value: fmt.inputNumber(v ?? ''), ariaLabel: aria, inputmode: 'decimal', cls: 'num'});
        inp.addEventListener('input', () => {
          const x = fmt.parseNumber(inp.value);
          if (isNaN(x)) setVal(id, inp.value, {err: t('validation.not_a_number')});
          else if (e.type === 'int' && !Number.isInteger(x)) setVal(id, x, {err: t('validation.integer')});
          else if (x < hardMin) setVal(id, x, {err: t('validation.min', {min: hardMin})});
          else if (x > hardMax) setVal(id, x, {err: t('validation.max', {max: hardMax})});
          else setVal(id, x);
          inp.classList.toggle('err', !!st.errors[id]);
        });
        return inp;
      }
      case 'enum': case 'multi': {
        const opts = (e.options || []).map(o => (typeof o === 'object' ? {value: o.value, label: (L === 'de' ? o.label_de : o.label_en) || o.value} : {value: o, label: String(o)}));
        if (v != null && !opts.some(o => String(o.value) === String(v))) opts.unshift({value: v, label: String(v)});
        if (v == null) opts.unshift({value: '', label: t('settings.not_set')});
        return ui.select({options: opts, value: v ?? '', ariaLabel: aria, onChange: (x) => setVal(id, x === '' ? null : x)});
      }
      case 'structured': case 'array': {
        const val = Array.isArray(v) ? v.join('\n') : (v ?? '');
        return ui.textarea({value: val, rows: compact ? 2 : 3, ariaLabel: aria, placeholder: e.example || e.syntax || '',
          onInput: (x) => setVal(id, e.type === 'array' || e.repeatable ? x.split('\n').filter(Boolean) : x)});
      }
      default: {
        const inp = ui.input({value: v ?? '', ariaLabel: aria, placeholder: e.example || '', onInput: (x) => setVal(id, x, {err: /[\r\n]/.test(x) ? t('validation.bad_chars') : null})});
        return inp;
      }
    }
  }

  function fxChip(id, inner) {
    const m = hints[id];
    if (!m || !m.text) return inner ? [] : h('span', {'data-fx': id});
    const content = [ui.icon('sparkle', {size: 'xs'}), h('span', null, h('b', null, t('settings.in_game')), ' ', m.text)];
    if (inner) return h('span', {class: 'fx'}, content);
    return h('span', {'data-fx': id}, h('span', {class: 'fx'}, content));
  }

  function resetBtn(e) {
    const b = h('button', {type: 'button', class: ['reset', !(isChanged(e.id) || isUnsaved(e.id)) && 'ph'], 'aria-label': t('settings.reset_one', {name: label(e)}), title: t('settings.reset_one', {name: label(e)})}, ui.icon('reset', {size: 'sm'}));
    b.addEventListener('click', () => {
      if (isUnsaved(e.id) && !st.reset.has(e.id)) { delete st.values[e.id]; delete st.errors[e.id]; }
      else if (isChanged(e.id)) { st.reset.add(e.id); delete st.values[e.id]; }
      renderBar(); refreshEffects(); render();
    });
    return b;
  }

  function fmtVal(e, v) {
    if (v == null || v === '') return t('settings.not_set');
    if (typeof v === 'boolean') return v ? t('common.on') : t('common.off');
    if (typeof v === 'number') return fmt.number(v, 6) + (/Multiplier|Scale/i.test(e && e.key || '') ? '×' : '');
    if (Array.isArray(v)) return t('settings.n_entries', {count: v.length});
    return String(v);
  }

  function settingRow(e) {
    const tipText = [desc(e), e.wiki_desc && L === 'en' && e.wiki_desc !== desc(e) ? e.wiki_desc : null].filter(Boolean).join(' ');
    const row = h('div', {class: ['srow', isChanged(e.id) && 'changed', isUnsaved(e.id) && 'unsaved', st.errors[e.id] && 'has-err'], 'data-sid': e.id, id: `set-${e.key}`},
      h('div', {class: 'sinfo'},
        h('div', {class: 'sl'}, h('span', {id: `lbl-${e.key}`}, label(e)), ui.help(tipText || label(e), `${e.key} · ${e.file} · [${e.section}]`),
          h('span', {class: 'badge b-accent unsaved-badge', hidden: !isUnsaved(e.id)}, t('settings.unsaved')),
          e.fun ? ui.badge(t('settings.fun'), 'warn') : null,
          e.asa_status === 'ase_only' || e.asa_status === 'obsolete' ? ui.badge(t('settings.no_effect_asa'), 'danger') : e.asa_status === 'unknown' ? ui.badge(t('settings.unverified'), 'outline') : null,
          e.risk === 'perf' ? ui.badge(t('settings.perf'), 'warn') : null),
        desc(e) ? h('div', {class: 'sd'}, desc(e)) : null,
        fxChip(e.id),
        h('div', {class: 'sm'}, showKeys ? h('span', {class: 'tag-ini'}, e.key) : null, h('span', null, e.file),
          h('span', null, '· ' + t('settings.default_is', {v: fmtVal(e, e.default)})),
          isChanged(e.id) ? h('span', {class: 'chg-mark'}, '● ', t('settings.changed_from', {v: fmtVal(e, e.default)})) : null),
        st.errors[e.id] ? h('div', {class: 'srow-err', role: 'alert'}, ui.icon('alert', {size: 'xs'}), st.errors[e.id]) : null),
      h('div', {class: 'ctl'}, control(e), resetBtn(e)));
    return row;
  }

  /* ---------- Basics ---------- */
  function renderBasic() {
    const out = [];
    if (data.shared_with && data.shared_with.length) {
      const names = data.shared_with.map(x => (store.server(x) || {}).name || x).join(', ');
      out.push(ui.banner({tone: 'info', icon: 'cluster', cls: 'shared-banner', title: t('settings.shared.title', {count: data.shared_with.length + 1}), text: t('settings.shared.text', {names})}));
    }
    if (data.cluster) out.push(ui.banner({tone: 'info', icon: 'cluster', cls: 'shared-banner', text: t('settings.cluster_managed', {name: data.cluster.name || ''})}));
    // owner's special wish: damage numbers, front and centre
    const dmgE = byId[DAMAGE_SETTING_ID] || byId[idOf('ShowFloatingDamageText')];
    if (dmgE) {
      out.push(h('div', {class: 'fun-card mb16', 'data-sid': dmgE.id, id: 'fun-damage'},
        h('div', {class: 'fun-art'}, (() => { const p = dmgPreview(h); p.classList.add('big'); return p; })()),
        h('div', null, h('h3', null, t('fun.damage.title'), h('span', {class: 'badge b-accent unsaved-badge', hidden: !isUnsaved(dmgE.id)}, t('settings.unsaved'))),
          h('p', {class: 'hint'}, t('fun.damage.desc')), h('p', {class: 'hint mono-s'}, `${dmgE.key} · ${dmgE.file}`)),
        ui.switch({checked: !!cur(dmgE.id), label: t('fun.damage.title'), onChange: (x) => setVal(dmgE.id, x)})));
    }
    out.push(presetCards());
    // server + game
    const nameIn = ui.input({value: srvVal('session_name') || '', maxlength: 64, onInput: (v) => stageSrv('session_name', v, nameF)});
    const nameF = ui.field({label: t('settings.server_name'), help: t('settings.server_name_help'), input: nameIn});
    const pwIn = ui.input({type: 'password', value: srvVal('server_password') || '', revealable: true, onInput: (v) => stageSrv('server_password', v, pwF)});
    const pwF = ui.field({label: t('settings.join_password'), help: t('settings.join_password_help'), input: pwIn});
    const adm = full && full.admin_password ? ui.input({type: 'password', value: full.admin_password, revealable: true, readonly: true, copy: true}) : null;
    const admF = adm ? ui.field({label: t('settings.admin_password'), help: t('settings.admin_password_help'), input: adm}) : null;
    const slotsId = ui.uid('slots');
    const slots = ui.slider({value: srvVal('player_slots') ?? 20, min: 1, max: 70, step: 1, hardMin: 1, hardMax: 200, labelledby: slotsId,
      onInput: (v, {valid}) => { if (valid && v != null && Number.isInteger(v)) stageSrv('player_slots', v); else st.errors.__slots = t('validation.integer'); if (valid) delete st.errors.__slots; renderBar(); }});
    const serverCard = ui.card({title: t('settings.card.server'), icon: 'server', body: [nameF, h('div', {class: 'grid g2'}, pwF, admF),
      h('div', {class: 'field'}, h('div', {class: 'lbl', id: slotsId}, t('settings.max_players')), slots, h('div', {class: 'hint'}, t('settings.max_players_help')))]});

    const pveE = byId[idOf('serverPVE')];
    const mode = pveE ? ui.segmented({ariaLabel: t('settings.mode'), value: cur(pveE.id) ? 'pve' : 'pvp', onChange: (v) => { setVal(pveE.id, v === 'pve'); modeHint.textContent = v === 'pve' ? t('settings.pve_hint') : t('settings.pvp_hint'); },
      options: [{value: 'pve', label: 'PvE', icon: 'leaf'}, {value: 'pvp', label: 'PvP', icon: 'swords'}]}) : null;
    const modeHint = h('div', {class: 'hint'}, pveE && cur(pveE.id) ? t('settings.pve_hint') : t('settings.pvp_hint'));
    const plat = srvVal('platforms') || 'ALL';
    const platOpts = SAFE_PLATFORMS.map(([v, k]) => ({value: v, label: t(k)}));
    if (!platOpts.some(o => o.value === plat)) platOpts.push({value: plat, label: plat});
    const platSel = ui.select({options: platOpts, value: plat, onChange: (v) => { stageSrv('platforms', v); platHint.textContent = v === 'ALL' ? t('settings.platform.hint_all') : t('settings.platform.hint_other'); }});
    const platHint = h('div', {class: 'hint'}, plat === 'ALL' ? t('settings.platform.hint_all') : t('settings.platform.hint_other'));
    const be = ui.switchRow({label: t('settings.battleye'), help: t('settings.battleye_help'), checked: !!srvVal('battleye'), onChange: (v) => stageSrv('battleye', v)});
    const sv = store.server(sid) || {};
    const gameCard = ui.card({title: t('settings.card.game'), icon: 'gamepad', body: [
      mode ? h('div', {class: 'field'}, h('div', {class: 'lbl'}, t('settings.mode')), mode, modeHint) : null,
      ui.field({label: t('settings.who_can_join'), input: platSel, help: platHint}), be,
      h('div', {class: 'switch-row'}, h('div', null, h('div', {class: 'lbl'}, t('settings.map')), h('div', {class: 'hint'}, t('settings.map_hint', {map: ui.mapName(sv.map)}))),
        ui.button({label: t('settings.change_map'), icon: 'map', size: 'sm', onClick: () => navigate(`#/servers?edit=${enc(sid)}`)}))]});
    out.push(h('div', {class: 'basic-grid'}, serverCard, gameCard));

    // essentials (rates numeric + comfort bools)
    const ess = ((meta2 && meta2.essentials) || catalog.filter(e => e.basic).map(e => e.id)).map(id => byId[id]).filter(Boolean)
      .filter(e => e.id !== DAMAGE_SETTING_ID && e !== pveE);
    const nums = ess.filter(e => e.type === 'float' || e.type === 'int');
    const bools = ess.filter(e => e.type === 'bool');
    if (nums.length) {
      const rateCat = (meta2.categories || []).find(c => c.id === 'rates');
      out.push(ui.card({cls: 'mt16', title: t('settings.card.rates'), icon: 'zap',
        actions: [h('span', {class: 'rates-more'}, t('settings.more_rates'), ' ', h('a', {href: `#/s/${enc(sid)}/settings?tab=all&cat=rates`, on: {click: (ev) => { ev.preventDefault(); tab = 'all'; cat = 'rates'; syncUrl(); render(); }}}, (rateCat ? catName(rateCat) : t('settings.tab.all')) + ' →'))],
        body: nums.map(e => {
          const [px, col] = PIX[e.key] || ['star', '#67E8F9'];
          return h('div', {class: ['basic-row', isUnsaved(e.id) && 'unsaved'], 'data-sid': e.id},
            h('div', {class: 'pixi'}, ui.pixel(px, col, 22)),
            h('div', null, h('div', {class: 'sl'}, label(e), ui.help(desc(e) || label(e), `${e.key} · ${e.file}`), h('span', {class: 'badge b-accent unsaved-badge', hidden: !isUnsaved(e.id)}, t('settings.unsaved'))),
              fxChip(e.id)),
            h('div', {class: 'ctl'}, control(e), resetBtn(e)));
        })}));
    }
    if (bools.length) {
      out.push(ui.card({cls: 'mt16', title: t('settings.card.comfort'), icon: 'sparkle', body: h('div', {class: 'grid g2'}, bools.map(e =>
        h('div', {class: 'switch-row', 'data-sid': e.id}, h('div', {class: 'switch-row-t'}, h('div', {class: 'lbl'}, label(e), ' ', ui.help(desc(e) || label(e), `${e.key} · ${e.file}`)), fxChip(e.id)),
          ui.switch({checked: !!cur(e.id), label: label(e), onChange: (x) => setVal(e.id, x)}))))}));
    }
    ui.replace(body, out);
  }

  function stageSrv(k, v, fieldEl) {
    const orig = full ? full[k] : (store.server(sid) || {})[k];
    let err = null;
    if ((k === 'session_name' || k === 'server_password') && /[?"\r\n]/.test(v)) err = t('validation.bad_chars');
    if (k === 'session_name' && !String(v).trim()) err = t('validation.required');
    if (fieldEl) fieldEl.setError(err);
    if (err) st.errors['__' + k] = err; else delete st.errors['__' + k];
    if (JSON.stringify(orig) === JSON.stringify(v)) delete st.srv[k]; else st.srv[k] = v;
    renderBar();
  }

  function presetCards() {
    const list = store.state.presets || [];
    if (!list.length) return null;
    const curPreset = data.preset && (data.preset.id || data.preset);
    const cards = list.map(p => {
      const name = (L === 'de' ? (p.label_de || p.name_de) : (p.label_en || p.name_en)) || p.id;
      const d = (L === 'de' ? (p.desc_de || p.description_de) : (p.desc_en || p.description_en)) || '';
      const b = h('button', {type: 'button', class: 'preset', role: 'radio', 'aria-checked': String(curPreset === p.id)},
        h('span', {class: 't'}, name, p.badge ? ui.badge(p.badge, 'accent') : /spawnitems/i.test(p.id) ? ui.badge('SpawnItems', 'accent') : null),
        h('span', {class: 'd'}, d), h('span', {class: 'preset-diff'}, t('settings.preset.preview')));
      b.addEventListener('click', () => previewPreset(p, name));
      return b;
    });
    return h('div', null, h('div', {class: 'row between mb8'}, h('h3', {class: 'sgroup-h'}, t('settings.presets')), h('span', {class: 'hint'}, t('settings.presets_hint'))),
      h('div', {class: 'presets', role: 'radiogroup', 'aria-label': t('settings.presets')}, cards));
  }

  async function previewPreset(p, name) {
    let pv;
    try { pv = await api.post(`/api/servers/${enc(sid)}/preset?lang=${L}`, {preset: p.id, dry_run: true, lang: L}); }
    catch (e) { ui.errorToast(e); return; }
    const changes = pv.changes || [];
    const mode = {v: p.recommended_mode || (p.base === 'defaults' ? 'replace' : 'merge')};
    const body2 = [h('p', {class: 'hint mb12'}, changes.length ? t('settings.preset.n_changes', {count: changes.length}) : t('settings.preset.no_changes')),
      changes.length ? diffTable(changes, {max: 40}) : null, warningsList(pv.warnings)];
    ui.modal({title: t('settings.preset.title', {name}), icon: 'wand', size: 'wide', subtitle: t('settings.preset.sub'), body: body2,
      actions: [{label: t('common.cancel'), variant: 'ghost'},
        {label: t('settings.preset.stage'), variant: 'primary', icon: 'check', disabled: !changes.length, onClick: () => {
          for (const c of changes) { if (c.new == null || c.is_default) { st.reset.add(c.id); delete st.values[c.id]; } else { st.values[c.id] = c.new; st.reset.delete(c.id); } }
          ui.toast({level: 'info', title: t('settings.preset.staged', {name}), text: t('settings.preset.staged_text')});
          render(); renderBar(); refreshEffects();
          return true;
        }}]});
    void mode;
  }

  /* ---------- All settings ---------- */
  const norm = (s) => String(s || '').toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, '');
  function matches(e, words) {
    if (!words.length) return true;
    const hay = norm([e.key, e.label_en, e.label_de, e.desc_en, e.desc_de, e.category, e.section, e.file, (e.aliases || []).join(' '), (e.synonyms || []).join(' ')].join(' '));
    return words.every(w => hay.includes(w));
  }
  let listHost = null, countEl = null, railEl = null;
  function renderAll() {
    const cats = (meta2.categories || []).slice().sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
    const search = ui.input({type: 'search', icon: 'search', value: q, placeholder: t('settings.search_ph', {count: catalog.length}), ariaLabel: t('settings.search')});
    let st2 = null;
    search.input.addEventListener('input', () => { clearTimeout(st2); st2 = setTimeout(() => { q = search.value; limit = 60; syncUrl(); renderList(); }, 120); });
    search.input.addEventListener('keydown', (e) => { if (e.key === 'Escape' && search.value) { e.stopPropagation(); search.value = ''; q = ''; syncUrl(); renderList(); } });
    const changedChip = ui.chip({label: t('settings.only_changed'), icon: 'filter', pressed: onlyChanged, onChange: (v) => { onlyChanged = v; renderList(); }});
    const keysChip = ui.chip({label: t('settings.ini_keys'), icon: 'code', pressed: showKeys, onChange: (v) => { showKeys = v; renderList(); }});
    railEl = h('nav', {class: 'cats', 'aria-label': t('settings.categories')});
    const renderRail = () => {
      const changedCount = catalog.filter(e => isChanged(e.id)).length;
      const btn = (id, name, n, chg) => { const b = h('button', {type: 'button', 'aria-current': String(cat === id)}, h('span', {class: 'ct'}, name), h('span', {class: ['c', chg && 'chg']}, String(n)));
        b.addEventListener('click', () => { cat = id; limit = 60; syncUrl(); renderRail(); renderList(); listHost.scrollIntoView({block: 'start', behavior: 'smooth'}); }); return b; };
      ui.replace(railEl, btn('all', t('settings.cat_all'), catalog.length), btn('changed', t('settings.cat_changed'), changedCount, true), h('hr'),
        cats.map(c => btn(c.id, catName(c), catalog.filter(e => (e.category_id || e.category) === c.id || e.category === c.source).length)));
    };
    renderRail();
    countEl = h('div', {class: 'set-count', role: 'status', 'aria-live': 'polite'});
    listHost = h('div');
    ui.replace(body, h('div', {class: 'set-layout'}, railEl,
      h('div', null, h('div', {class: 'set-toolbar'}, search, changedChip, keysChip), countEl, listHost)));
    renderList();
    if (q) setTimeout(() => { const first = listHost.querySelector('.srow'); if (first && ctx.query.q === q) { first.classList.add('srow-target'); } }, 50);
  }
  function renderList() {
    const words = norm(q).split(/\s+/).filter(Boolean);
    const cats = (meta2.categories || []).slice().sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
    let rows = catalog.filter(e => matches(e, words));
    if (cat === 'changed' || onlyChanged) rows = rows.filter(e => isChanged(e.id) || isUnsaved(e.id));
    if (cat !== 'all' && cat !== 'changed') { const c = cats.find(x => x.id === cat); rows = rows.filter(e => (e.category_id || e.category) === cat || (c && e.category === c.source)); }
    rows.sort((a, b) => (b.importance || 0) - (a.importance || 0));
    countEl.textContent = t('settings.showing', {count: rows.length});
    if (!rows.length) {
      ui.replace(listHost, ui.empty({icon: 'search', title: t('settings.no_hits', {q}), text: t('settings.no_hits_text'),
        action: {label: t('settings.clear_search'), variant: 'secondary', onClick: () => { q = ''; cat = 'all'; onlyChanged = false; syncUrl(); renderAll(); }}}));
      return;
    }
    const groups = [];
    const order = cats.map(c => c.id);
    const shown = rows.slice(0, limit);
    for (const e of shown) {
      const cid = e.category_id || e.category;
      let g = groups.find(x => x.id === cid);
      if (!g) { g = {id: cid, rows: []}; groups.push(g); }
      g.rows.push(e);
    }
    if (!words.length) groups.sort((a, b) => order.indexOf(a.id) - order.indexOf(b.id));
    ui.replace(listHost, groups.map(g => {
      const c = cats.find(x => x.id === g.id);
      return h('section', {class: 'sgroup'}, h('h3', null, c ? catName(c) : g.id, h('span', {class: 'subtle'}, String(g.rows.length))), h('div', {class: 'srows'}, g.rows.map(settingRow)));
    }), rows.length > limit ? h('div', {class: 'set-more'}, ui.button({label: t('settings.show_more', {count: rows.length - limit}), icon: 'chevd', onClick: () => { limit += 80; renderList(); }})) : null);
  }

  /* ---------- INI tab ---------- */
  let iniWhich = st.drafts.keys().next().value || 'gus', iniVersion = 0;
  async function renderIni() {
    const version = ++iniVersion;
    const which = iniWhich;
    const url = `/api/servers/${enc(sid)}/ini/${which}`;
    const current = () => !disposed && tab === 'ini' && iniVersion === version;
    ui.replace(body, ui.loading({lines: 8}));
    let info;
    try { info = await api.get(url); }
    catch (e) { if (current()) ui.replace(body, ui.errorState(e, renderIni)); return; }
    if (!current()) return;
    const pending = st.drafts.get(which);
    const target = pending?.target ?? info.target;
    let base = pending?.base ?? normalIni(info.text ?? info.content);
    const editable = info.editable !== false && !running();
    const ta = h('textarea', {spellcheck: 'false', 'aria-label': t('settings.ini.editor', {file: iniWhich === 'gus' ? 'GameUserSettings.ini' : 'Game.ini'}), readonly: !editable, wrap: 'off'});
    ta.value = pending?.text ?? base;
    const ln = h('div', {class: 'ln', 'aria-hidden': 'true'});
    const paintLn = () => { const n = ta.value.split('\n').length; ln.textContent = Array.from({length: n}, (_, i) => i + 1).join('\n'); };
    paintLn();
    const updateDraft = () => {
      const wasDirty = st.drafts.has(which);
      const dirty = ta.value !== base;
      if (dirty) st.drafts.set(which, {base, text:ta.value, target});
      else st.drafts.delete(which);
      if (dirty !== wasDirty) renderHead();
      saveBtn.setDisabled(!dirty);
      discardBtn.hidden = !dirty;
      paintLn();
    };
    const discardBtn = ui.button({label:t('common.discard'), variant:'ghost', onClick:async () => {
      if (!await ui.confirm({title:t('settings.ini.discard_title'), body:t('settings.ini.discard_body'),
        confirmLabel:t('common.discard')})) return;
      if (current()) { st.drafts.delete(which); renderHead(); renderIni(); }
    }});
    discardBtn.hidden = !pending;
    const saveBtn = ui.button({label:t('settings.ini.save'), icon:'save', variant:'primary', disabled:!pending, onClick:async () => {
      if (!current() || !editable || !st.drafts.has(which)) return;
      ta.readOnly = true;
      discardBtn.setDisabled(true);
      let submitted = ta.value;
      try {
        const saved = await reviewIni(ctx, url, base, submitted, (fresh, merged) => {
          base = fresh;
          ta.value = submitted = merged;
          updateDraft();
        }, target);
        if (saved) {
          if (st.drafts.get(which)?.text === submitted) st.drafts.delete(which);
          ui.toast({level:'success', text:t('settings.ini.saved')});
          if (!disposed) await reloadData();
        }
      } catch (e) { ui.errorToast(e); }
      finally { ta.readOnly = !editable; discardBtn.setDisabled(false); }
    }});
    ta.addEventListener('input', updateDraft);
    ta.addEventListener('scroll', () => { ln.scrollTop = ta.scrollTop; });
    ta.addEventListener('keydown', (e) => { if (e.key === 'Tab' && !e.shiftKey && editable) { e.preventDefault(); document.execCommand('insertText', false, '\t'); } });
    const seg = ui.segmented({ariaLabel: t('settings.ini.file'), value: iniWhich, options: [{value: 'gus', label: 'GameUserSettings.ini'}, {value: 'game', label: 'Game.ini'}],
      onChange: v => { iniWhich = v; renderIni(); }});
    ui.replace(body,
      ui.banner({tone: 'warn', icon: 'code', title: t('settings.ini.expert_title'), text: t('settings.ini.expert_text')}),
      !editable ? ui.banner({tone: 'info', icon: 'lock', cls: 'mt12', title: t('settings.ini.readonly_title'), text: t('settings.ini.readonly_text'),
        actions: running() ? [ui.button({label: t('action.stop'), icon: 'stop', size: 'sm', onClick: () => actions.stop(sid)})] : []}) : null,
      h('div', {class: 'ini-toolbar mt16'}, seg, info.path ? h('span', {class: 'hint mono-s ellipsis grow', title: info.path}, info.path) : h('span', {class: 'grow'}),
        info.path ? ui.copyButton(info.path, {ariaLabel: t('settings.ini.copy_path')}) : null, discardBtn, editable ? saveBtn : null),
      pending ? h('p', {class:'hint'}, t('iniReview.resume')) : null,
      h('div', {class: 'ini-editor'}, ln, ta),
      h('p', {class: 'hint mt8'}, t('settings.ini.lossless')));
  }

  /* ---------- save bar + review ---------- */
  function renderBar() {
    const n = st.count();
    const errs = Object.keys(st.errors).length;
    if (!n && !errs) { ui.clear(bar); return; }
    ui.replace(bar, h('div', {class: ['savebar', errs && 'err'], role: 'region', 'aria-label': t('settings.savebar')},
      h('span', {class: 'dot', 'aria-hidden': 'true'}),
      h('b', null, t('settings.unsaved_n', {count: n})),
      h('span', {class: 's grow'}, errs ? t('settings.fix_errors', {count: errs}) : running() ? t('settings.applies_next_restart') : t('settings.applies_next_start')),
      ui.button({label: t('common.discard'), variant: 'ghost', onClick: () => { discard(); }}),
      ui.button({label: t('settings.review'), icon: 'diff', variant: 'primary', disabled: !!errs || !n, onClick: review})));
  }
  function discard() {
    st.values = {}; st.reset.clear(); st.srv = {}; st.errors = {};
    renderBar(); render(); refreshEffects();
    ui.toast({level: 'info', text: t('settings.discarded')});
  }

  function diffTable(changes, {max = 200} = {}) {
    return h('div', {class: 'diff-wrap'}, h('table', {class: 'diff'},
      h('thead', null, h('tr', null, h('th', null, t('settings.diff.setting')), h('th', null, t('settings.diff.before')), h('th', null, t('settings.diff.after')))),
      h('tbody', null, changes.slice(0, max).map(c => {
        const e = byId[c.id] || {key: c.key};
        const name = (L === 'de' ? c.label_de : c.label_en) || c.label || (byId[c.id] ? label(byId[c.id]) : c.key || c.id);
        return h('tr', null,
          h('td', null, h('div', null, name), h('div', {class: 'k'}, `${c.key || e.key || ''} · ${c.file || e.file || ''}`),
            c.hint_new && c.hint_new.text && !c.hint_new.same_as_official ? h('span', {class: 'fx'}, ui.icon('sparkle', {size: 'xs'}), h('span', null, h('b', null, t('settings.in_game')), ' ', c.hint_new.text)) : null),
          h('td', null, h('span', {class: 'old'}, fmtVal(e, c.old))),
          h('td', null, h('span', {class: 'new'}, fmtVal(e, c.new))));
      })),
      changes.length > max ? h('caption', {class: 'hint'}, t('settings.diff.more', {count: changes.length - max})) : null));
  }
  function warningsList(ws) {
    if (!ws || !ws.length) return null;
    return h('div', {class: 'stack gap8 mt12'}, ws.map(w => ui.banner({tone: 'warn', text: typeof w === 'string' ? w : (w.text || t(w.key, w.params || {}))})));
  }

  async function review() {
    const vals = {...st.values};
    const reset = [...st.reset];
    let pv = {changes: [], warnings: [], errors: {}};
    if (Object.keys(vals).length || reset.length) {
      try { pv = await api.post(`/api/servers/${enc(sid)}/settings/preview?lang=${L}`, {values: vals, reset, lang: L}); }
      catch (e) { ui.errorToast(e); return; }
    }
    const errs = pv.errors || {};
    if (Object.keys(errs).length) {
      for (const [k, v] of Object.entries(errs)) st.errors[k] = typeof v === 'string' ? v : (v.text || v);
      render(); renderBar();
      ui.toast({level: 'error', title: t('settings.invalid_title'), text: t('settings.invalid_text', {count: Object.keys(errs).length})});
      return;
    }
    const srvRows = Object.entries(st.srv).map(([k, v]) => ({id: '__' + k, label: t(`settings.srv.${k}`), key: k, file: t('settings.srv.file'),
      old: k === 'server_password' ? (full && full[k] ? '••••' : '') : (full ? full[k] : ''), new: k === 'server_password' ? (v ? '••••' : '') : v}));
    const all = [...srvRows, ...(pv.changes || [])];
    const isRun = running();
    let when = 'next';
    const whenSel = isRun ? ui.choices({ariaLabel: t('settings.when.label'), value: 'next', onChange: v => { when = v; }, options: [
      {value: 'next', title: t('settings.when.next'), desc: t('settings.when.next_desc'), badge: t('common.recommended'), badgeTone: 'ok'},
      {value: 'now', title: t('settings.when.now'), desc: t('settings.when.now_desc', {count: rt().players || 0})}]}) : null;
    ui.modal({title: t('settings.review_title', {count: all.length}), icon: 'diff', size: 'wide', subtitle: t('settings.review_sub'),
      body: [all.length ? diffTable(all) : h('p', null, t('settings.nothing')), warningsList(pv.warnings),
        isRun ? h('div', {class: 'diff-when'}, h('div', {class: 'lbl mb8'}, t('settings.when.label')), whenSel) : h('p', {class: 'hint mt12'}, t('settings.applies_next_start'))],
      footLeft: t('settings.versioned'),
      actions: [{label: t('common.cancel'), variant: 'ghost'},
        {label: t('settings.apply'), variant: 'primary', icon: 'check', onClick: async () => { await apply(vals, reset, when); return true; }}]});
  }

  async function apply(vals, reset, when) {
    const srvPatch = {...st.srv};
    let res = null;
    if (Object.keys(srvPatch).length) {
      await api.patch(`/api/servers/${enc(sid)}`, srvPatch);
      store.patchServer(sid, Object.fromEntries(Object.entries(srvPatch).filter(([k]) => k !== 'server_password')));
    }
    if (Object.keys(vals).length || reset.length) res = await api.put(`/api/servers/${enc(sid)}/settings?lang=${L}`, {values: vals, reset, lang: L});
    st.values = {}; st.reset.clear(); st.srv = {}; st.errors = {};
    renderBar();
    const n = (res && res.changes ? res.changes.length : Object.keys(vals).length + reset.length) + Object.keys(srvPatch).length;
    ui.toast({level: 'success', title: t('settings.saved_n', {count: n}), text: running() ? (when === 'now' ? t('settings.restarting_5') : t('settings.applies_next_restart')) : t('settings.applies_next_start'),
      action: res && res.saved !== false ? {label: t('common.undo'), onClick: async () => {
        try { await api.post(`/api/servers/${enc(sid)}/settings/undo`, {ts:res.undo_ts}); ui.toast({level: 'info', text: t('common.undone')}); reloadData(); } catch (e) { ui.errorToast(e); }
      }} : null});
    for (const w of (res && res.warnings) || []) ui.toast({level: 'warn', text: typeof w === 'string' ? w : (w.text || t(w.key, w.params || {}))});
    if (when === 'now' && running()) {
      try { await api.post(`/api/servers/${enc(sid)}/actions/restart`, {countdown_min: 5, reason: 'settings'}); } catch (e) { ui.errorToast(e); }
    }
    await reloadData();
  }

  async function openHistory() {
    let list = [];
    try { const r = await api.get(`/api/servers/${enc(sid)}/settings/history?lang=${L}`); list = Array.isArray(r) ? r : (r.entries || []); }
    catch (e) { ui.errorToast(e); return; }
    const items = list.length ? h('div', {class: 'hist-list'}, list.map((x, i) => h('div', {class: 'up-i'},
      h('span', {class: 'up-ic'}, ui.icon('history', {size: 'sm'})),
      h('div', {class: 'grow'}, h('div', {class: 'lbl'}, x.label ? (x.label.text || t(x.label.key, x.label.params || {})) : t('settings.history_entry')),
        h('div', {class: 'hint'}, fmt.dateTime(x.ts), x.count != null ? ' · ' + t('settings.history_count', {count: x.count}) : '')),
      ui.button({label: i === 0 ? t('settings.undo_last') : t('settings.restore_this'), size: 'sm', variant: i === 0 ? 'primary' : 'secondary', onClick: async () => {
        const ok = i === 0 || await ui.confirm({title: t('settings.restore_confirm'), body: t('settings.restore_confirm_body'), risk: 'medium'});
        if (!ok) return;
        try { await api.post(`/api/servers/${enc(sid)}/settings/undo`, x.index != null ? {index: x.index, ts: x.ts} : {}); m.close(); ui.toast({level: 'success', text: t('settings.restored')}); reloadData(); }
        catch (e) { ui.errorToast(e); }
      }}))))
      : ui.empty({icon: 'history', title: t('settings.history_empty'), text: t('settings.history_empty_text')});
    const m = ui.modal({title: t('settings.history'), icon: 'history', subtitle: t('settings.history_sub'), body: items});
  }

  /* ---------- render ---------- */
  function render() {
    if (disposed || !catalog || !data) return;
    renderHead();
    if (tab === 'all') renderAll();
    else if (tab === 'ini') renderIni();
    else renderBasic();
    renderBar();
  }

  loadAll();
  const onCfg = (ev) => {
    if (ev.type === 'config' && ev.data && (ev.data.changed || []).some(x => x === 'installs' || x === 'servers') && !st.count()) {
      clearTimeout(cfgTimer); cfgTimer = setTimeout(reloadData, 400);
    }
  };
  let cfgTimer = null;
  let lastRunning = running();
  const unsub = store.subscribe(() => { const r = running(); if (r !== lastRunning) { lastRunning = r; renderBar(); if (tab === 'ini') renderIni(); } });
  return {
    unmount() { disposed = true; unsub(); clearTimeout(fxTimer); clearTimeout(cfgTimer); },
    onEvent: onCfg,
    onQuery(qq) { tab = qq.tab || 'basic'; q = qq.q || ''; cat = qq.cat || 'all'; ctx.query = qq; render(); },
  };
}
