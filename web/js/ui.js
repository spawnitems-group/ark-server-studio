// UI component kit (vanilla DOM, no innerHTML). Visual classes come from css/app.css (mockup design system).
import {icon as iconFn, pixel} from './icons.js';
import {t, tk, lang} from './i18n.js';
import {fmt} from './format.js';
import {store} from './store.js';

/* ------------------------------------------------------------------ h() */
const BOOL_ATTRS = new Set(['disabled', 'checked', 'hidden', 'readonly', 'required', 'selected', 'multiple', 'autofocus', 'open', 'inert', 'draggable']);
const PROP_ATTRS = new Set(['value', 'checked', 'selected', 'indeterminate', 'tabIndex']);

export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  if (attrs && (attrs instanceof Node || typeof attrs !== 'object' || Array.isArray(attrs))) { children.unshift(attrs); attrs = null; }
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false && !k.startsWith('aria-')) continue;
      if (k === 'html' || k === 'innerHTML') throw new Error('ui.h: html is not allowed');
      if (k === 'class' || k === 'className') { el.className = Array.isArray(v) ? v.filter(Boolean).join(' ') : v; }
      else if (k === 'text') el.textContent = v;
      else if (k === 'on') { for (const [ev, fn] of Object.entries(v)) if (fn) el.addEventListener(ev, fn); }
      else if (k === 'style') { if (typeof v === 'string') el.setAttribute('style', v); else Object.assign(el.style, v); }
      else if (k === 'dataset') Object.assign(el.dataset, v);
      else if (k === 'ref') v(el);
      else if (PROP_ATTRS.has(k)) el[k] = v;
      else if (BOOL_ATTRS.has(k)) { if (v) el.setAttribute(k, ''); }
      else el.setAttribute(k, v === true ? '' : String(v));
    }
  }
  append(el, children);
  return el;
}

function append(el, children) {
  for (const c of children) {
    if (c == null || c === false || c === true) continue;
    if (Array.isArray(c)) append(el, c);
    else if (c instanceof Node) el.appendChild(c);
    else el.appendChild(document.createTextNode(String(c)));
  }
}

export function clear(el) { while (el && el.firstChild) el.removeChild(el.firstChild); return el; }
export function replace(el, ...children) { clear(el); append(el, children); return el; }

let uidN = 0;
export const uid = (p = 'u') => `${p}-${++uidN}`;

export function icon(name, opts) { return iconFn(name, opts); }
export {pixel};

/* ------------------------------------------------------------------ buttons */
const VARIANTS = {primary: 'btn-primary', secondary: 'btn-secondary', danger: 'btn-danger', ghost: 'btn-ghost',
  'danger-outline': 'btn-danger-outline', outline: 'btn-danger-outline'};

export function button(o = {}) {
  const {label, icon: ic, iconRight, variant = 'secondary', size = 'md', onClick, busy, disabled, title, type = 'button',
    ariaLabel, cls, id, kbd} = o;
  const iconOnly = !label && ic;
  const b = h('button', {
    type, id, title: title || (iconOnly ? ariaLabel : null),
    class: ['btn', VARIANTS[variant] || 'btn-secondary', size === 'sm' && 'btn-sm', size === 'lg' && 'btn-lg', iconOnly && 'btn-icon', cls],
    'aria-label': iconOnly ? (ariaLabel || title) : ariaLabel,
  });
  const icEl = ic ? iconFn(ic, {size: size === 'sm' ? 'sm' : 'md'}) : null;
  const lbl = label != null ? h('span', {class: 'btn-l'}, label) : null;
  append(b, [icEl, lbl, iconRight ? iconFn(iconRight, {size: 'sm'}) : null, kbd ? h('span', {class: 'kbd'}, kbd) : null]);
  let isBusy = false;
  b.setBusy = (v) => {
    if (isBusy === !!v) return;
    isBusy = !!v;
    if (isBusy) b.setAttribute('aria-busy', 'true'); else b.removeAttribute('aria-busy');
    b.disabled = isBusy || !!b._disabled;
    if (isBusy) {
      const sp = iconFn('loader', {size: size === 'sm' ? 'sm' : 'md', cls: 'spin'});
      if (icEl && icEl.parentNode) icEl.replaceWith(sp); else b.prepend(sp);
      b._spinner = sp;
    } else if (b._spinner) {
      if (icEl) b._spinner.replaceWith(icEl); else b._spinner.remove();
      b._spinner = null;
    }
  };
  b.setDisabled = (v) => { b._disabled = !!v; b.disabled = !!v || isBusy; };
  b.setLabel = (s) => { if (lbl) lbl.textContent = s; };
  if (disabled) b.setDisabled(true);
  if (busy) b.setBusy(true);
  if (onClick) {
    b.addEventListener('click', async (e) => {
      if (isBusy) return;
      const r = onClick(e);
      if (r && typeof r.then === 'function') {
        b.setBusy(true);
        try { await r; } catch (err) { if (err && err.name === 'ApiError') errorToast(err); else console.error(err); }
        finally { b.setBusy(false); }
      }
    });
  }
  return b;
}

/* ------------------------------------------------------------------ surfaces */
export function card(o = {}) {
  const {title, subtitle, actions, body, tone, footer, cls, id, titleTag = 'h3', icon: ic} = o;
  const c = h('section', {class: ['card', tone === 'danger' && 'crash', tone && `card-${tone}`, cls], id});
  if (title || actions) {
    const head = h('div', {class: 'card-h'},
      ic ? iconFn(ic, {size: 'sm', cls: 'card-ic'}) : null,
      h('div', {class: 'card-tt'}, title ? h(titleTag, null, title) : null, subtitle ? h('p', {class: 'hint'}, subtitle) : null),
      actions && actions.length ? h('div', {class: 'r'}, actions) : null);
    if (title) { const hid = uid('card'); head.querySelector(titleTag).id = hid; c.setAttribute('aria-labelledby', hid); }
    c.appendChild(head);
  }
  const b = h('div', {class: 'card-b'});
  append(b, [body]);
  c.appendChild(b);
  c.body = b;
  if (footer) c.appendChild(h('div', {class: 'card-f'}, footer));
  return c;
}

const TONES = {ok: 'b-ok', success: 'b-ok', warn: 'b-warn', danger: 'b-danger', error: 'b-danger', info: 'b-info',
  accent: 'b-accent', changed: 'b-changed', outline: 'b-outline', neutral: ''};
export function badge(text, tone = 'neutral', ic) {
  return h('span', {class: ['badge', TONES[tone] ?? '']}, ic ? iconFn(ic, {size: 'xs'}) : null, text);
}

export function banner(o = {}) {
  const {tone = 'info', title, text, actions, icon: ic, cls, role} = o;
  const defIc = {info: 'info', warn: 'alert', danger: 'octagon', ok: 'check'}[tone] || 'info';
  return h('div', {class: ['banner', tone, cls], role: role || (tone === 'danger' ? 'alert' : 'status')},
    iconFn(ic || defIc),
    h('div', {class: 'banner-c'}, title ? h('div', {class: 't'}, title) : null, text ? h('div', {class: 'banner-text'}, text) : null),
    actions && actions.length ? h('div', {class: 'actions'}, actions) : null);
}

export function progress(value, {label, cls} = {}) {
  const indet = value == null || isNaN(value);
  const bar = h('i');
  const el = h('div', {class: ['progress', indet && 'indet', cls], role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100',
    'aria-label': label || t('common.progress', null, 'Progress')}, bar);
  el.set = (v) => {
    const ind = v == null || isNaN(v);
    el.classList.toggle('indet', ind);
    if (ind) { el.removeAttribute('aria-valuenow'); bar.style.width = ''; }
    else { const p = Math.max(0, Math.min(100, v)); bar.style.width = p + '%'; el.setAttribute('aria-valuenow', String(Math.round(p))); }
  };
  el.set(value);
  return el;
}

export function meter(value, max, {label, warnAt = 0.85} = {}) {
  const p = max ? Math.max(0, Math.min(1, value / max)) : 0;
  const i = h('i'); i.style.width = (p * 100).toFixed(1) + '%';
  return h('div', {class: ['meter', p >= warnAt && 'warn'], role: 'meter', 'aria-valuemin': '0', 'aria-valuemax': String(max || 100),
    'aria-valuenow': String(value ?? 0), 'aria-label': label || ''}, i);
}

/* ------------------------------------------------------------------ toasts */
let toastHost = null;
function host() {
  if (!toastHost || !toastHost.isConnected) {
    toastHost = h('div', {class: 'toasts', 'aria-live': 'polite', 'aria-relevant': 'additions'});
    document.body.appendChild(toastHost);
  }
  return toastHost;
}
const LEVEL = {success: 'ok', ok: 'ok', info: '', warn: 'warn', warning: 'warn', error: 'danger', danger: 'danger'};
const LEVEL_IC = {ok: 'check', '': 'info', warn: 'alert', danger: 'octagon'};

/** toast({level, title, text, key, params, action:{label,onClick}, actions, timeout}) → {close} */
export function toast(o = {}) {
  const lvl = LEVEL[o.level || 'info'] ?? '';
  let text = o.text;
  if (o.key) text = t(o.key, o.params || {}, o.text || o.key);
  const title = o.title || (o.detail ? text : null);
  const detail = o.detail || (o.title ? text : null);
  const actions = [...(o.actions || []), ...(o.action ? [o.action] : [])];
  const closeBtn = h('button', {class: 'btn btn-ghost btn-sm btn-icon x', type: 'button', 'aria-label': t('common.close', null, 'Close')}, iconFn('x', {size: 'sm'}));
  const el = h('div', {class: ['toast', lvl], role: lvl === 'danger' ? 'alert' : 'status'},
    iconFn(LEVEL_IC[lvl]),
    h('div', {class: 'toast-c'},
      title ? h('div', {class: 't'}, title) : h('div', {class: 't'}, text),
      detail ? h('div', {class: 'd'}, detail) : null,
      actions.length ? h('div', {class: 'act'}, actions.map(a => button({label: a.label, size: 'sm', variant: a.variant || 'secondary',
        onClick: async () => { const r = a.onClick && a.onClick(); if (r && r.then) await r; if (a.close !== false) close(); }}))) : null),
    closeBtn);
  let timer = null;
  const close = () => { clearTimeout(timer); el.remove(); };
  closeBtn.addEventListener('click', close);
  const hst = host();
  hst.appendChild(el);
  while (hst.children.length > 3) hst.firstChild.remove();
  const timeout = o.timeout ?? (lvl === 'danger' ? 0 : actions.length ? 12000 : 5000);
  if (timeout) {
    timer = setTimeout(close, timeout);
    el.addEventListener('mouseenter', () => clearTimeout(timer));
    el.addEventListener('mouseleave', () => { timer = setTimeout(close, 3000); });
    el.addEventListener('focusin', () => clearTimeout(timer));
  }
  return {close, el};
}

export function errorText(err) {
  if (!err) return t('error.unknown', null, 'Something went wrong.');
  if (typeof err === 'string') return err;
  const p = err.params || {};
  return t(err.key || 'error.unknown', p, err.message || t('error.unknown', null, 'Something went wrong.'));
}

export function errorToast(err, {title} = {}) {
  console.warn('API error', err);
  const details = err && (err.method || err.status != null) ? `${err.method || ''} ${err.path || ''} → ${err.status ?? ''} ${err.code || ''}\n${err.message || ''}` : String(err);
  return toast({level: 'error', title: title || t('error.title', null, 'That didn\'t work'), text: errorText(err),
    actions: [{label: t('common.copy_details', null, 'Copy details'), close: false, onClick: () => copyText(details)}]});
}

/* ------------------------------------------------------------------ modal / confirm */
const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
const openModals = [];

export function modal(o = {}) {
  const {title, subtitle, body, actions, size, icon: ic, tone = 'accent', onClose, role = 'dialog', footLeft, dismissable = true} = o;
  const prevFocus = document.activeElement;
  const tid = uid('mt'), did = uid('md');
  const scrim = h('div', {class: 'scrim'});
  const dlg = h('div', {class: ['modal', size === 'wide' && 'wide', size === 'xwide' && 'xwide'], role, 'aria-modal': 'true', 'aria-labelledby': tid,
    'aria-describedby': subtitle ? did : null, tabindex: '-1'});
  const head = h('div', {class: 'modal-h'},
    ic ? h('div', {class: ['modal-icon', tone]}, iconFn(ic, {size: 'lg'})) : null,
    h('div', {class: 'modal-ht'}, h('h2', {id: tid}, title || ''), subtitle ? h('p', {id: did}, subtitle) : null),
    dismissable ? h('button', {class: 'btn btn-ghost btn-sm btn-icon modal-x', type: 'button', 'aria-label': t('common.close', null, 'Close'), on: {click: () => close(false)}}, iconFn('x', {size: 'sm'})) : null);
  const b = h('div', {class: 'modal-b'}); append(b, [body]);
  const foot = h('div', {class: 'modal-f'}, footLeft ? h('div', {class: 'l hint'}, footLeft) : null);
  const btns = [];
  for (const a of actions || [{label: t('common.close', null, 'Close'), variant: 'secondary'}]) {
    const btn = button({label: a.label, icon: a.icon, variant: a.variant || 'secondary', disabled: a.disabled, id: a.id, onClick: async () => {
      if (!a.onClick) { close(a.value ?? false); return; }
      try {
        const r = await a.onClick(api);
        if (r === true || r === undefined && a.closes !== false) close(a.value ?? true);
      } catch (e) { if (e && e.name === 'ApiError') errorToast(e); else console.error(e); }
    }});
    btns.push(btn); foot.appendChild(btn);
  }
  append(dlg, [head, b, foot]);
  scrim.appendChild(dlg);
  let closed = false;
  const onKey = (e) => {
    if (openModals[openModals.length - 1] !== api) return;
    if (e.key === 'Escape' && dismissable) { e.preventDefault(); e.stopPropagation(); close(false); }
    if (e.key === 'Tab') {
      const f = [...dlg.querySelectorAll(FOCUSABLE)].filter(x => x.offsetParent !== null || x === document.activeElement);
      if (!f.length) { e.preventDefault(); return; }
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && (document.activeElement === first || document.activeElement === dlg)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  };
  scrim.addEventListener('mousedown', (e) => { if (e.target === scrim && dismissable) close(false); });
  document.addEventListener('keydown', onKey, true);
  function close(result) {
    if (closed) return; closed = true;
    document.removeEventListener('keydown', onKey, true);
    scrim.remove();
    const i = openModals.indexOf(api); if (i >= 0) openModals.splice(i, 1);
    if (!openModals.length) document.body.classList.remove('modal-open');
    if (prevFocus && prevFocus.focus && prevFocus.isConnected) prevFocus.focus();
    if (onClose) onClose(result);
  }
  const api = {close, el: dlg, body: b, buttons: btns, setBody(...c) { replace(b, ...c); }};
  openModals.push(api);
  document.body.appendChild(scrim);
  document.body.classList.add('modal-open');
  requestAnimationFrame(() => {
    const auto = dlg.querySelector('[autofocus]') || b.querySelector('input,select,textarea') ;
    (auto || btns.find(x => !x.classList.contains('btn-danger')) || dlg).focus();
  });
  return api;
}

/** confirm({title, body, risk, confirmLabel, cancelLabel, requireText, checkbox, icon}) → Promise<boolean> */
export function confirm(o = {}) {
  const risk = o.risk || 'low';
  return new Promise(resolve => {
    let done = false;
    const finish = (v) => { if (!done) { done = true; resolve(!!v); } };
    const parts = [];
    if (o.body) parts.push(typeof o.body === 'string' ? h('p', {class: 'confirm-text'}, o.body) : o.body);
    let okBtn;
    const gate = {text: !o.requireText, box: !o.checkbox};
    const update = () => okBtn && okBtn.setDisabled(!(gate.text && gate.box));
    if (o.requireText) {
      const inp = h('input', {class: 'input', type: 'text', autocomplete: 'off', spellcheck: 'false', 'aria-label': t('common.type_to_confirm', {text: o.requireText}, `Type ${o.requireText} to confirm`)});
      inp.addEventListener('input', () => { gate.text = inp.value.trim() === String(o.requireText); update(); });
      parts.push(h('div', {class: 'field confirm-gate'}, h('label', null, t('common.type_to_confirm', {text: o.requireText}, `Type ${o.requireText} to confirm`)), inp));
    }
    if (o.checkbox) {
      const cb = checkbox({label: o.checkbox, checked: false, onChange: v => { gate.box = v; update(); }});
      parts.push(h('div', {class: 'confirm-gate'}, cb));
    }
    const variant = risk === 'high' ? 'danger' : risk === 'medium' ? 'primary' : 'primary';
    const m = modal({
      title: o.title, subtitle: o.subtitle, body: parts, role: risk === 'high' ? 'alertdialog' : 'dialog',
      icon: o.icon || (risk === 'high' ? 'alert' : risk === 'medium' ? 'alert' : 'help'),
      tone: risk === 'high' ? 'danger' : risk === 'medium' ? 'warn' : 'accent', footLeft: o.footLeft,
      actions: [
        {label: o.cancelLabel || t('common.cancel', null, 'Cancel'), variant: 'ghost', onClick: () => { finish(false); return true; }},
        {label: o.confirmLabel || t('common.confirm', null, 'Confirm'), variant, icon: o.confirmIcon, onClick: () => { finish(true); return true; }},
      ],
      onClose: (r) => finish(r),
    });
    okBtn = m.buttons[1];
    update();
  });
}

/* ------------------------------------------------------------------ forms */
export function field(o = {}) {
  const {label, help, error, input, id, hint, cls, required} = o;
  const ctlId = id || (input && (input.id || (input.querySelector && input.querySelector('input,select,textarea')?.id))) || uid('f');
  const target = input && (input.matches && input.matches('input,select,textarea,button') ? input : input.querySelector && input.querySelector('input,select,textarea,button[role="switch"]'));
  if (target && !target.id) target.id = ctlId;
  const helpId = uid('fh'), errId = uid('fe');
  const err = h('div', {class: 'field-err', id: errId, role: 'alert', hidden: !error}, iconFn('alert', {size: 'xs'}), h('span', null, error || ''));
  const wrap = h('div', {class: ['field', cls]},
    label ? h('label', {for: target ? target.id : ctlId}, label, required ? h('span', {class: 'req', 'aria-hidden': 'true'}, ' *') : null) : null,
    input,
    help || hint ? h('div', {class: 'hint', id: helpId}, help || hint) : null,
    err);
  if (target) {
    const desc = [help || hint ? helpId : null, errId].filter(Boolean).join(' ');
    target.setAttribute('aria-describedby', desc);
  }
  wrap.setError = (msg) => {
    err.hidden = !msg; err.lastChild.textContent = msg || '';
    if (target) { target.classList.toggle('err', !!msg); target.setAttribute('aria-invalid', msg ? 'true' : 'false'); }
    const inner = wrap.querySelector('.input'); if (inner) inner.classList.toggle('err', !!msg);
  };
  if (error) wrap.setError(error);
  return wrap;
}

export function input(o = {}) {
  const {type = 'text', value, placeholder, onInput, onChange, min, max, step, id, name, autocomplete, icon: ic, suffix, revealable,
    ariaLabel, cls, readonly, disabled, maxlength, spellcheck, inputmode, copy, onEnter} = o;
  const inp = h('input', {class: ['input', cls], type: type === 'password' ? 'password' : type, id, name, placeholder,
    min, max, step, autocomplete: autocomplete || (type === 'password' ? 'new-password' : 'off'), 'aria-label': ariaLabel,
    readonly, disabled, maxlength, spellcheck: spellcheck == null ? (type === 'text' ? null : 'false') : String(spellcheck), inputmode});
  if (value != null) inp.value = value;
  if (onInput) inp.addEventListener('input', () => onInput(inp.value, inp));
  if (onChange) inp.addEventListener('change', () => onChange(inp.value, inp));
  if (onEnter) inp.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); onEnter(inp.value, inp); } });
  if (!ic && !suffix && !revealable && !copy) return inp;
  const trail = h('div', {class: 'trail'});
  const wrap = h('div', {class: 'input-wrap'}, ic ? iconFn(ic, {size: 'sm'}) : null, inp, trail);
  if (!ic) inp.style.paddingLeft = '12px';
  if (suffix) { trail.appendChild(h('span', {class: 'sfx-in'}, suffix)); }
  if (revealable) {
    const eye = h('button', {type: 'button', class: 'btn btn-ghost btn-sm btn-icon', 'aria-label': t('common.show_password', null, 'Show password'), 'aria-pressed': 'false'}, iconFn('eye', {size: 'sm'}));
    eye.addEventListener('click', () => {
      const show = inp.type === 'password';
      inp.type = show ? 'text' : 'password';
      eye.setAttribute('aria-pressed', String(show));
      eye.setAttribute('aria-label', show ? t('common.hide_password', null, 'Hide password') : t('common.show_password', null, 'Show password'));
      replace(eye, iconFn(show ? 'eyeoff' : 'eye', {size: 'sm'}));
    });
    trail.appendChild(eye);
  }
  if (copy) trail.appendChild(copyButton(() => inp.value, {size: 'sm', ghost: true}));
  const pad = 12 + trail.childElementCount * 30;
  inp.style.paddingRight = pad + 'px';
  Object.defineProperty(wrap, 'value', {get: () => inp.value, set: v => { inp.value = v; }});
  wrap.input = inp;
  return wrap;
}

export function textarea(o = {}) {
  const ta = h('textarea', {class: ['input', 'ta', o.cls], rows: o.rows || 4, placeholder: o.placeholder, 'aria-label': o.ariaLabel, id: o.id,
    spellcheck: 'false', readonly: o.readonly});
  if (o.value != null) ta.value = o.value;
  if (o.onInput) ta.addEventListener('input', () => o.onInput(ta.value, ta));
  return ta;
}

export function switchEl(o = {}) {
  const {checked, onChange, label, disabled, id, labelledby, describedby} = o;
  const b = h('button', {type: 'button', role: 'switch', class: 'switch', id, 'aria-checked': String(!!checked),
    'aria-label': labelledby ? null : label, 'aria-labelledby': labelledby, 'aria-describedby': describedby, disabled});
  b.addEventListener('click', () => {
    const v = b.getAttribute('aria-checked') !== 'true';
    b.setAttribute('aria-checked', String(v));
    if (onChange) {
      const r = onChange(v);
      if (r && typeof r.then === 'function') r.then(ok => { if (ok === false) b.setAttribute('aria-checked', String(!v)); }, () => b.setAttribute('aria-checked', String(!v)));
      else if (r === false) b.setAttribute('aria-checked', String(!v));
    }
  });
  Object.defineProperty(b, 'checked', {get: () => b.getAttribute('aria-checked') === 'true', set: v => b.setAttribute('aria-checked', String(!!v))});
  return b;
}
export {switchEl as switch};

/** labelled switch row: text left, switch right */
export function switchRow(o = {}) {
  const lid = uid('sw'), did = o.help ? uid('swd') : null;
  const sw = switchEl({...o, labelledby: lid, describedby: did});
  return h('div', {class: ['switch-row', o.cls]},
    h('div', {class: 'switch-row-t'}, h('div', {class: 'lbl', id: lid}, o.label), o.help ? h('div', {class: 'hint', id: did}, o.help) : null),
    sw);
}

export function checkbox(o = {}) {
  const lid = uid('cb');
  const box = h('button', {type: 'button', role: 'checkbox', class: 'check', 'aria-checked': String(!!o.checked), 'aria-labelledby': lid}, iconFn('check'));
  const toggle = () => { const v = box.getAttribute('aria-checked') !== 'true'; box.setAttribute('aria-checked', String(v)); o.onChange && o.onChange(v); };
  box.addEventListener('click', toggle);
  const lab = h('span', {id: lid, class: 'check-l'}, o.label);
  lab.addEventListener('click', toggle);
  const wrap = h('div', {class: 'check-row'}, box, lab);
  Object.defineProperty(wrap, 'checked', {get: () => box.getAttribute('aria-checked') === 'true'});
  return wrap;
}

export function select(o = {}) {
  const {options = [], value, onChange, id, ariaLabel, disabled, cls} = o;
  const s = h('select', {class: ['select', cls], id, 'aria-label': ariaLabel, disabled});
  for (const opt of options) {
    if (opt.group) {
      const g = h('optgroup', {label: opt.group});
      for (const x of opt.options) g.appendChild(h('option', {value: String(x.value), disabled: x.disabled}, x.label));
      s.appendChild(g);
    } else s.appendChild(h('option', {value: String(opt.value), disabled: opt.disabled}, opt.label));
  }
  if (value != null) s.value = String(value);
  if (onChange) s.addEventListener('change', () => onChange(s.value, s));
  return s;
}

/**
 * slider({value, min, max, step, onInput, suffix, ariaLabel, hardMin, hardMax, soft, id})
 * Range + number field pair. The typed number is NEVER clamped: if it lies outside the slider range the thumb is pinned
 * to the end and a message explains it (error if outside hardMin/hardMax or when !soft; info when soft).
 * onInput(value|null, {valid, raw}) – value null while the text is not a number.
 */
export function slider(o = {}) {
  const {min = 0, max = 100, step = 1, onInput, suffix, ariaLabel, soft = false, id, labelledby} = o;
  const hardMin = o.hardMin ?? (soft ? -Infinity : min), hardMax = o.hardMax ?? (soft ? Infinity : max);
  const numId = id || uid('num');
  const range = h('input', {type: 'range', min, max, step: step || 'any', 'aria-label': ariaLabel, 'aria-labelledby': labelledby, tabindex: '-1'});
  const num = h('input', {type: 'text', inputmode: 'decimal', class: 'input num', id: numId, 'aria-label': ariaLabel, 'aria-labelledby': labelledby, autocomplete: 'off', spellcheck: 'false'});
  const msg = h('div', {class: 'slider-msg', role: 'status', hidden: true});
  const numWrap = h('div', {class: 'numwrap'}, num, suffix ? h('span', {class: 'sfx', 'aria-hidden': 'true'}, suffix) : null);
  num.style.paddingRight = suffix ? (16 + String(suffix).length * 7) + 'px' : '10px';
  if (suffix && String(suffix).length > 1) num.style.width = (92 + String(suffix).length * 6) + 'px';
  const wrap = h('div', {class: 'slider'}, h('div', {class: 'range-field'}, range, numWrap), msg);
  let current = o.value;
  const paint = (v) => {
    const clamped = Math.min(max, Math.max(min, isNaN(v) ? min : v));
    range.value = String(clamped);
    range.style.setProperty('--p', ((clamped - min) / ((max - min) || 1) * 100).toFixed(2) + '%');
  };
  const check = (v, raw) => {
    let err = null, info = null;
    if (raw.trim() === '' || isNaN(v)) err = t('validation.not_a_number', null, 'Please enter a number.');
    else if (o.integer && !Number.isInteger(v)) err = t('validation.integer');
    else if (v < hardMin) err = t('validation.min', {min: fmt.number(hardMin, 6)}, `Minimum is ${hardMin}.`);
    else if (v > hardMax) err = t('validation.max', {max: fmt.number(hardMax, 6)}, `Maximum is ${hardMax}.`);
    else if (v < min || v > max) info = t('validation.outside_slider', null, 'Outside the usual range – kept exactly as typed.');
    msg.hidden = !(err || info);
    msg.className = 'slider-msg ' + (err ? 'err' : 'info');
    msg.textContent = err || info || '';
    num.classList.toggle('err', !!err);
    num.setAttribute('aria-invalid', err ? 'true' : 'false');
    return !err;
  };
  num.value = fmt.inputNumber(current);
  paint(Number(current));
  range.addEventListener('input', () => {
    const v = Number(range.value);
    current = v; num.value = fmt.inputNumber(v); paint(v); check(v, num.value);
    onInput && onInput(v, {valid: true, raw: num.value});
  });
  num.addEventListener('input', () => {
    const v = fmt.parseNumber(num.value);
    const ok = check(v, num.value);
    if (!isNaN(v)) { current = v; paint(v); }
    onInput && onInput(isNaN(v) ? null : v, {valid: ok, raw: num.value});
  });
  num.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
    e.preventDefault();
    const s = Number(step) || 1;
    const base = isNaN(fmt.parseNumber(num.value)) ? Number(current) || 0 : fmt.parseNumber(num.value);
    const v = Math.round((base + (e.key === 'ArrowUp' ? s : -s) * (e.shiftKey ? 10 : 1)) * 1e6) / 1e6;
    num.value = fmt.inputNumber(v); num.dispatchEvent(new Event('input'));
  });
  wrap.setValue = (v) => { current = v; if (document.activeElement !== num) num.value = fmt.inputNumber(v); paint(Number(v)); check(Number(v), String(v)); };
  wrap.input = num;
  Object.defineProperty(wrap, 'value', {get: () => fmt.parseNumber(num.value)});
  return wrap;
}

/** segmented({options:[{value,label,icon}], value, onChange, ariaLabel, size}) – radiogroup with arrow keys */
export function segmented(o = {}) {
  const {options = [], value, onChange, ariaLabel, size, labelledby} = o;
  const g = h('div', {class: ['seg', size === 'sm' && 'sm'], role: 'radiogroup', 'aria-label': ariaLabel, 'aria-labelledby': labelledby});
  let cur = value;
  const btns = options.map(opt => {
    const b = h('button', {type: 'button', role: 'radio', 'aria-checked': String(opt.value === cur), tabindex: opt.value === cur ? '0' : '-1', title: opt.title},
      opt.icon ? iconFn(opt.icon, {size: 'sm'}) : null, opt.label);
    b.addEventListener('click', () => set(opt.value, true));
    return b;
  });
  if (!btns.some(b => b.getAttribute('tabindex') === '0') && btns[0]) btns[0].setAttribute('tabindex', '0');
  g.addEventListener('keydown', (e) => {
    const i = btns.indexOf(document.activeElement); if (i < 0) return;
    let n = null;
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') n = (i + 1) % btns.length;
    if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') n = (i - 1 + btns.length) % btns.length;
    if (n != null) { e.preventDefault(); btns[n].focus(); set(options[n].value, true); }
  });
  function set(v, fire) {
    cur = v;
    btns.forEach((b, i) => { const on = options[i].value === v; b.setAttribute('aria-checked', String(on)); b.setAttribute('tabindex', on ? '0' : '-1'); });
    if (fire && onChange) onChange(v);
  }
  append(g, btns);
  g.set = (v) => set(v, false);
  Object.defineProperty(g, 'value', {get: () => cur});
  return g;
}

/** tabs({tabs:[{id,label,badge,badgeTone}], value, onChange, ariaLabel}) – role=tablist, arrow keys, Home/End */
export function tabs(o = {}) {
  const {tabs: list = [], value, onChange, ariaLabel} = o;
  const bar = h('div', {class: 'tabs', role: 'tablist', 'aria-label': ariaLabel});
  let cur = value ?? (list[0] && list[0].id);
  const btns = list.map(tb => {
    const b = h('button', {type: 'button', role: 'tab', id: `tab-${tb.id}`, 'aria-selected': String(tb.id === cur), tabindex: tb.id === cur ? '0' : '-1',
      'aria-controls': tb.controls || null},
      tb.icon ? iconFn(tb.icon, {size: 'sm'}) : null, tb.label, tb.badge != null && tb.badge !== '' ? badge(String(tb.badge), tb.badgeTone || 'neutral') : null);
    b.addEventListener('click', () => set(tb.id, true));
    return b;
  });
  bar.addEventListener('keydown', (e) => {
    const i = btns.indexOf(document.activeElement); if (i < 0) return;
    let n = null;
    if (e.key === 'ArrowRight') n = (i + 1) % btns.length;
    if (e.key === 'ArrowLeft') n = (i - 1 + btns.length) % btns.length;
    if (e.key === 'Home') n = 0;
    if (e.key === 'End') n = btns.length - 1;
    if (n != null) { e.preventDefault(); btns[n].focus(); set(list[n].id, true); }
  });
  function set(id, fire) {
    cur = id;
    btns.forEach((b, i) => { const on = list[i].id === id; b.setAttribute('aria-selected', String(on)); b.setAttribute('tabindex', on ? '0' : '-1'); });
    if (fire && onChange) onChange(id);
  }
  append(bar, btns);
  bar.set = (id) => set(id, false);
  return bar;
}

/** choice cards (radio cards) – choices({options:[{value,title,desc,badge}], value, onChange, ariaLabel, cols}) */
export function choices(o = {}) {
  const {options = [], value, onChange, ariaLabel, cls} = o;
  const g = h('div', {class: ['choices', cls], role: 'radiogroup', 'aria-label': ariaLabel});
  let cur = value;
  const items = options.map(opt => {
    const b = h('button', {type: 'button', role: 'radio', class: 'choice', 'aria-checked': String(opt.value === cur), tabindex: opt.value === cur ? '0' : '-1'},
      h('span', {class: 'radio-dot', 'aria-hidden': 'true'}),
      opt.icon ? iconFn(opt.icon, {size: 'md', cls: 'choice-ic'}) : null,
      h('span', {class: 'choice-c'}, h('span', {class: 't'}, opt.title, opt.badge ? badge(opt.badge, opt.badgeTone || 'accent') : null), opt.desc ? h('span', {class: 'd'}, opt.desc) : null));
    b.addEventListener('click', () => set(opt.value, true));
    return b;
  });
  if (!items.some(b => b.getAttribute('tabindex') === '0') && items[0]) items[0].setAttribute('tabindex', '0');
  g.addEventListener('keydown', (e) => {
    const i = items.indexOf(document.activeElement); if (i < 0) return;
    let n = null;
    if (e.key === 'ArrowDown' || e.key === 'ArrowRight') n = (i + 1) % items.length;
    if (e.key === 'ArrowUp' || e.key === 'ArrowLeft') n = (i - 1 + items.length) % items.length;
    if (n != null) { e.preventDefault(); items[n].focus(); set(options[n].value, true); }
  });
  function set(v, fire) {
    cur = v;
    items.forEach((b, i) => { const on = options[i].value === v; b.setAttribute('aria-checked', String(on)); b.setAttribute('tabindex', on ? '0' : '-1'); });
    if (fire && onChange) onChange(v);
  }
  append(g, items);
  g.set = v => set(v, false);
  return g;
}

export function chip({label, pressed, onChange, count, icon: ic}) {
  const c = h('button', {type: 'button', class: 'chip', 'aria-pressed': String(!!pressed)}, ic ? iconFn(ic, {size: 'xs'}) : null, label, count != null ? h('span', {class: 'n'}, String(count)) : null);
  c.addEventListener('click', () => { const v = c.getAttribute('aria-pressed') !== 'true'; c.setAttribute('aria-pressed', String(v)); onChange && onChange(v); });
  return c;
}

/* ------------------------------------------------------------------ data display */
export function table(o = {}) {
  const {columns = [], rows = [], empty: emptyOpt, rowKey, caption, cls, onRowClick} = o;
  if (!rows.length && emptyOpt) return empty(emptyOpt);
  const thead = h('thead', null, h('tr', null, columns.map(c => h('th', {scope: 'col', class: [c.align === 'right' && 'num-col', c.hideMobile && 'hide-m', c.cls], style: c.width ? {width: c.width} : null}, c.label || ''))));
  const tbody = h('tbody');
  for (const row of rows) {
    const tr = h('tr', {dataset: rowKey ? {key: String(row[rowKey])} : null});
    for (const c of columns) {
      const v = c.render ? c.render(row) : row[c.key];
      tr.appendChild(h('td', {class: [c.align === 'right' && 'num-col', c.align === 'actions' && 'act', c.hideMobile && 'hide-m', c.cls]}, v instanceof Node || Array.isArray(v) ? v : (v == null ? '' : String(v))));
    }
    if (onRowClick) { tr.classList.add('clickable'); tr.addEventListener('click', (e) => { if (!e.target.closest('button,a,input,select')) onRowClick(row); }); }
    tbody.appendChild(tr);
  }
  return h('div', {class: 'table-wrap'}, h('table', {class: ['table', cls]}, caption ? h('caption', {class: 'sr-only'}, caption) : null, thead, tbody));
}

export function empty(o = {}) {
  const {icon: ic, title, text, action, pixel: px, actions} = o;
  return h('div', {class: 'empty'},
    px ? h('div', {class: 'empty-art'}, pixel(px, 'var(--accent)', 64)) : ic ? h('div', {class: 'empty-ic'}, iconFn(ic, {size: 'xl'})) : null,
    title ? h('h3', null, title) : null,
    text ? h('p', null, text) : null,
    action ? button({label: action.label, icon: action.icon, variant: action.variant || 'primary', onClick: action.onClick}) : null,
    actions ? h('div', {class: 'row gap8 wrap'}, actions) : null);
}

export function loading(o = {}) {
  const {lines = 3, cards = 0, label} = o;
  const el = h('div', {class: 'loading', 'aria-busy': 'true', role: 'status'}, h('span', {class: 'sr-only'}, label || t('common.loading', null, 'Loading…')));
  if (cards) {
    const g = h('div', {class: 'grid g3'});
    for (let i = 0; i < cards; i++) g.appendChild(h('div', {class: 'card skel-card'}, h('div', {class: 'skel', style: {height: '14px', width: '40%'}}), h('div', {class: 'skel', style: {height: '28px', width: '60%', marginTop: '12px'}}), h('div', {class: 'skel', style: {height: '10px', width: '80%', marginTop: '12px'}})));
    el.appendChild(g);
  }
  for (let i = 0; i < lines; i++) el.appendChild(h('div', {class: 'skel skel-line', style: {width: `${[92, 76, 84, 60, 70][i % 5]}%`}}));
  return el;
}

export function errorState(err, onRetry) {
  return h('div', {class: 'empty error-state', role: 'alert'},
    h('div', {class: 'empty-ic danger'}, iconFn('octagon', {size: 'xl'})),
    h('h3', null, t('error.load_title', null, 'This couldn\'t be loaded')),
    h('p', null, errorText(err)),
    h('div', {class: 'row gap8 wrap center'},
      onRetry ? button({label: t('common.retry', null, 'Try again'), icon: 'refresh', variant: 'primary', onClick: onRetry}) : null,
      copyButton(() => `${err && err.method || ''} ${err && err.path || ''} ${err && err.status || ''} ${err && err.code || ''} ${err && err.message || err}`, {label: t('common.copy_details', null, 'Copy details')})));
}

/* ------------------------------------------------------------------ jobs */
const ACTIVE = new Set(['queued', 'running']);
export function jobText(job) {
  if (!job) return '';
  if (job.step) return t(job.step, job.params || {}, job.message || job.step);
  return job.message || t(`job.kind.${job.kind}`, null, job.kind);
}

/** jobProgress(job | jobId, {compact, onDone, showDetails}) → element that live-updates from the store */
export function jobProgress(jobOrId, o = {}) {
  const jid = typeof jobOrId === 'string' ? jobOrId : jobOrId && jobOrId.id;
  const title = h('div', {class: 'jp-t'});
  const pct = h('div', {class: 'jp-pct'});
  const bar = progress(null, {label: t('common.progress', null, 'Progress')});
  const meta = h('div', {class: 'jp-meta hint'});
  const cancelBtn = button({label: t('common.cancel', null, 'Cancel'), size: 'sm', variant: 'ghost', onClick: async () => {
    const {api} = await import('./api.js');
    try { await api.post(`/api/jobs/${encodeURIComponent(jid)}/cancel`); } catch (e) { errorToast(e); }
  }});
  const el = h('div', {class: ['job-progress', o.compact && 'compact'], role: 'group', 'aria-live': 'polite'},
    h('div', {class: 'jp-head'}, h('div', {class: 'jp-l'}, title, meta), pct), bar, h('div', {class: 'jp-act'}, cancelBtn));
  let doneFired = false; let seen = false;
  const render = () => {
    const job = (jid && store.job(jid)) || (typeof jobOrId === 'object' ? jobOrId : null);
    if (!job) { title.textContent = t('job.waiting', null, 'Waiting…'); return; }
    title.textContent = jobText(job);
    const p = job.progress;
    pct.textContent = p == null ? '' : fmt.percent(p, p < 10 ? 1 : 0);
    bar.set(ACTIVE.has(job.state) ? p : (job.state === 'done' ? 100 : p));
    const bits = [];
    if (job.eta_s != null && ACTIVE.has(job.state)) bits.push(t('job.eta', {time: fmt.duration(job.eta_s)}, `about ${fmt.duration(job.eta_s)} left`));
    if (job.state === 'queued') bits.push(t('job.queued', null, 'Queued'));
    if (job.state === 'failed') bits.push(job.error ? tk({key: job.error_key, params: job.result?.params, text: job.error}) : t('job.failed', null, 'Failed'));
    if (job.state === 'cancelled') bits.push(t('job.cancelled', null, 'Cancelled'));
    if (job.state === 'done') bits.push(t('job.done', null, 'Done'));
    meta.textContent = bits.join(' · ');
    el.dataset.state = job.state;
    cancelBtn.hidden = !(job.cancellable && ACTIVE.has(job.state));
    if (!ACTIVE.has(job.state) && !doneFired) { doneFired = true; o.onDone && o.onDone(job); }
  };
  render();
  const unsub = store.subscribe(() => {
    if (el.isConnected) seen = true;
    else if (seen) { unsub(); return; }
    render();
  });
  el.refresh = render;
  return el;
}

/** watchJob(jobId) → Promise<job> resolved when the job is done/failed/cancelled */
export function watchJob(jobId, {timeout = 0} = {}) {
  return new Promise((resolve) => {
    const check = () => {
      const j = store.job(jobId);
      if (j && !ACTIVE.has(j.state)) { unsub(); clearTimeout(tm); resolve(j); return true; }
      return false;
    };
    const unsub = store.subscribe(check);
    const tm = timeout ? setTimeout(() => { unsub(); resolve(store.job(jobId) || {id: jobId, state: 'unknown'}); }, timeout) : null;
    check();
  });
}

/* ------------------------------------------------------------------ misc */
export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(text);
    else {
      const ta = h('textarea', {style: {position: 'fixed', left: '-9999px', top: '0'}, readonly: true});
      ta.value = text; document.body.appendChild(ta); try {
        ta.select();
        if (!document.execCommand('copy')) throw new Error('Copy failed');
      } finally { ta.remove(); }
    }
    toast({level: 'success', text: t('common.copied', null, 'Copied to clipboard'), timeout: 2500});
    return true;
  } catch (e) {
    toast({level: 'warn', text: t('common.copy_failed', null, 'Couldn\'t copy – please select the text and press Ctrl+C.')});
    return false;
  }
}

export function copyButton(text, o = {}) {
  const get = typeof text === 'function' ? text : () => text;
  const b = button({label: o.label, icon: 'copy', size: o.size || 'sm', variant: o.variant || (o.label ? 'secondary' : 'ghost'),
    ariaLabel: o.ariaLabel || t('common.copy', null, 'Copy'), title: o.ariaLabel || t('common.copy', null, 'Copy'),
    onClick: async () => {
      const ok = await copyText(String(get() ?? ''));
      if (ok) { b.classList.add('copied'); setTimeout(() => b.classList.remove('copied'), 1200); }
    }});
  return b;
}

const relTimers = new Set();
setInterval(() => relTimers.forEach(el => { if (!el.isConnected) { relTimers.delete(el); return; } el.textContent = fmt.relTime(el._ts); }), 30000);
export function relTime(ts) {
  const ms = fmt.toMs(ts);
  const el = h('time', {datetime: ms ? new Date(ms).toISOString() : null, title: fmt.dateTime(ts)}, fmt.relTime(ts));
  el._ts = ts; relTimers.add(el);
  return el;
}

export function code(text, {cls} = {}) { return h('pre', {class: ['code-block', cls]}, h('code', null, String(text ?? ''))); }

/* status: label/tone for a runtime */
export const STATE_TONE = {running: 'ok', starting: 'warn', stopping: 'warn', restarting: 'warn', crashed: 'danger',
  installing: 'accent', updating: 'accent', stopped: 'neutral', not_installed: 'neutral'};

export function stateLabel(rt) {
  const s = rt && rt.state || 'stopped';
  if ((s === 'installing' || s === 'updating') && rt.job && rt.job.progress != null) {
    return t(`state.${s}_pct`, {pct: Math.round(rt.job.progress)}, `${s} ${Math.round(rt.job.progress)} %`);
  }
  if (rt && rt.countdown && s === 'running') return t('state.countdown', null, 'Countdown');
  return t(`state.${s}`, null, s);
}
export function stateSub(rt) {
  if (!rt) return '';
  const s = rt.state;
  if (s === 'running') {
    if (rt.countdown) return t(`countdown.${rt.countdown.action}_in`, {time: fmt.clock(rt.countdown.ends_at - Date.now() / 1000)}, `${rt.countdown.action} in ${fmt.clock(rt.countdown.ends_at - Date.now() / 1000)}`);
    if (rt.phase && rt.phase !== 'online') return t(`phase.${rt.phase}`, null, rt.phase);
    return t('state.players_sub', {n: rt.players ?? 0, max: rt.max_players ?? '?'}, `${rt.players ?? 0}/${rt.max_players ?? '?'} players`);
  }
  if (s === 'starting' || s === 'stopping' || s === 'restarting') return rt.phase ? t(`phase.${rt.phase}`, null, '') : '';
  return '';
}

export function ring(pct) {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(NS, 'svg'); svg.setAttribute('class', 'ring'); svg.setAttribute('viewBox', '0 0 16 16'); svg.setAttribute('aria-hidden', 'true');
  const c1 = document.createElementNS(NS, 'circle'); c1.setAttribute('class', 'bg'); c1.setAttribute('cx', '8'); c1.setAttribute('cy', '8'); c1.setAttribute('r', '6.5');
  const c2 = document.createElementNS(NS, 'circle'); c2.setAttribute('class', 'fg'); c2.setAttribute('cx', '8'); c2.setAttribute('cy', '8'); c2.setAttribute('r', '6.5');
  const circ = 2 * Math.PI * 6.5;
  c2.setAttribute('stroke-dasharray', String(circ));
  if (pct == null) { c2.setAttribute('stroke-dashoffset', String(circ * 0.7)); svg.classList.add('spin'); }
  else c2.setAttribute('stroke-dashoffset', String(circ * (1 - Math.max(0, Math.min(100, pct)) / 100)));
  svg.append(c1, c2);
  return svg;
}

/** statusPill(runtime, {button:true, onClick}) → span/button.pill (colour + icon + word, aria-live) */
export function statusPill(rt, o = {}) {
  const s = rt && rt.state || 'stopped';
  const el = h(o.button ? 'button' : 'span', {class: 'pill', 'data-s': s, type: o.button ? 'button' : null, 'aria-live': o.live ? 'polite' : null,
    'aria-haspopup': o.button ? 'dialog' : null});
  if (s === 'installing' || s === 'updating') el.appendChild(ring(rt.job ? rt.job.progress : null));
  else if (s === 'crashed') el.appendChild(iconFn('octagon', {size: 'sm'}));
  else if (s === 'not_installed') el.appendChild(iconFn('download', {size: 'sm'}));
  else el.appendChild(h('span', {class: 'dot', 'aria-hidden': 'true'}));
  el.appendChild(h('span', {class: 'pill-l'}, stateLabel(rt)));
  const sub = stateSub(rt);
  if (sub) el.appendChild(h('span', {class: 'sub'}, '· ' + sub));
  if (o.button) el.appendChild(iconFn('chevd', {size: 'xs'}));
  if (o.onClick) el.addEventListener('click', o.onClick);
  return el;
}

/* ------------------------------------------------------------------ popover / menu */
let openPop = null;
export function closePopover() { if (openPop) { const p = openPop; openPop = null; p.close(); } }
/** popover(anchor, content, {align:'start'|'end', width, onClose, role}) → {close, el} */
export function popover(anchor, content, o = {}) {
  closePopover();
  const el = h('div', {class: ['popover', o.cls], role: o.role || 'dialog', 'aria-label': o.ariaLabel});
  append(el, [content]);
  document.body.appendChild(el);
  const r = anchor.getBoundingClientRect();
  const w = o.width || Math.max(r.width, 240);
  el.style.minWidth = w + 'px';
  el.style.maxWidth = 'calc(100vw - 16px)';
  const place = () => {
    const rr = anchor.getBoundingClientRect();
    const pw = el.offsetWidth;
    let left = o.align === 'end' ? rr.right - pw : rr.left;
    left = Math.max(8, Math.min(left, window.innerWidth - pw - 8));
    let top = rr.bottom + 6 + window.scrollY;
    if (rr.bottom + el.offsetHeight + 12 > window.innerHeight && rr.top > el.offsetHeight + 12) top = rr.top - el.offsetHeight - 6 + window.scrollY;
    el.style.left = left + window.scrollX + 'px'; el.style.top = top + 'px';
  };
  place();
  anchor.setAttribute('aria-expanded', 'true');
  const onDown = (e) => { if (!el.contains(e.target) && !anchor.contains(e.target)) api.close(); };
  const onKey = (e) => { if (e.key === 'Escape') { e.stopPropagation(); api.close(); anchor.focus(); } };
  const onResize = () => api.close();
  setTimeout(() => { document.addEventListener('mousedown', onDown); }, 0);
  document.addEventListener('keydown', onKey, true);
  window.addEventListener('resize', onResize);
  const api = {el, close() {
    document.removeEventListener('mousedown', onDown); document.removeEventListener('keydown', onKey, true); window.removeEventListener('resize', onResize);
    anchor.setAttribute('aria-expanded', 'false'); el.remove(); if (openPop === api) openPop = null; o.onClose && o.onClose();
  }, place};
  openPop = api;
  return api;
}

/** menu(anchor, items:[{label, icon, onClick, danger, kbd, sep, header, disabled}]) – keyboard navigable */
export function menu(anchor, items, o = {}) {
  const list = h('div', {role: 'menu', class: 'menu'});
  const btns = [];
  for (const it of items) {
    if (it.sep) { list.appendChild(h('div', {class: 'menu-sep', role: 'separator'})); continue; }
    if (it.header) { list.appendChild(h('div', {class: 'menu-label'}, it.header)); continue; }
    const b = h('button', {type: 'button', role: 'menuitem', class: ['menu-item', it.danger && 'danger', it.active && 'active'], disabled: it.disabled, tabindex: '-1'},
      it.iconEl || (it.icon ? iconFn(it.icon, {size: 'sm'}) : null), h('span', {class: 'menu-t'}, it.label, it.sub ? h('span', {class: 'menu-sub'}, it.sub) : null), it.kbd ? h('span', {class: 'k'}, it.kbd) : null);
    b.addEventListener('click', () => { pop.close(); it.onClick && it.onClick(); });
    if (!it.disabled) btns.push(b);
    list.appendChild(b);
  }
  list.addEventListener('keydown', (e) => {
    if (!btns.length) return;
    const i = btns.indexOf(document.activeElement);
    if (e.key === 'ArrowDown') { e.preventDefault(); btns[(i + 1) % btns.length].focus(); }
    if (e.key === 'ArrowUp') { e.preventDefault(); btns[(i - 1 + btns.length) % btns.length].focus(); }
    if (e.key === 'Home') { e.preventDefault(); btns[0].focus(); }
    if (e.key === 'End') { e.preventDefault(); btns[btns.length - 1].focus(); }
    if (e.key === 'Tab') pop.close();
  });
  const pop = popover(anchor, list, {align: o.align || 'end', role: 'presentation', width: o.width || 220, onClose: o.onClose});
  anchor.setAttribute('aria-haspopup', 'menu');
  requestAnimationFrame(() => (btns.find(b => b.classList.contains('active')) || btns[0])?.focus());
  return pop;
}

/** small "?" help button with tooltip (hover + focus) */
export function help(text, extra) {
  const tid = uid('tip');
  const b = h('button', {type: 'button', class: 'help', 'aria-describedby': tid, 'aria-label': t('common.help', null, 'Help')}, iconFn('help', {size: 'sm'}));
  return h('span', {class: 'tip'}, b, h('span', {class: 'tip-c', role: 'tooltip', id: tid}, text, extra ? h('span', {class: 'tip-x mono'}, extra) : null));
}

const AV_COLORS = ['#67E8F9', '#FCD34D', '#86EFAC', '#FCA5A5', '#C4B5FD', '#FDBA74', '#93C5FD'];
export function hashColor(s) { let x = 0; for (const ch of String(s)) x = (x * 31 + ch.charCodeAt(0)) >>> 0; return AV_COLORS[x % AV_COLORS.length]; }
export function initials(name) {
  const w = String(name || '?').replace(/[^\p{L}\p{N} ]/gu, ' ').trim().split(/\s+/).filter(Boolean);
  return ((w[0] || '?')[0] + (w[1] ? w[1][0] : (w[0] || '')[1] || '')).toUpperCase();
}
export function avatar(name, {size} = {}) {
  const el = h('span', {class: 'avatar', 'aria-hidden': 'true', title: name}, initials(name));
  el.style.background = hashColor(name);
  if (size) { el.style.width = el.style.height = size + 'px'; }
  return el;
}

/** sparkline(values, {height, label}) → svg area+line */
export function sparkline(values, o = {}) {
  const NS = 'http://www.w3.org/2000/svg';
  const W = 200, H = o.height || 34;
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('class', ['spark', o.cls].filter(Boolean).join(' ')); svg.setAttribute('viewBox', `0 0 ${W} ${H}`); svg.setAttribute('preserveAspectRatio', 'none');
  svg.setAttribute('role', 'img'); svg.setAttribute('aria-label', o.label || '');
  const vals = (values || []).filter(v => v != null && !isNaN(v));
  if (vals.length < 2) {
    const l = document.createElementNS(NS, 'line'); l.setAttribute('x1', '0'); l.setAttribute('x2', String(W)); l.setAttribute('y1', String(H - 2)); l.setAttribute('y2', String(H - 2));
    l.setAttribute('class', 'spark-empty'); svg.appendChild(l); return svg;
  }
  const max = o.max ?? Math.max(...vals, 1), min = o.min ?? 0;
  const pts = vals.map((v, i) => [i / (vals.length - 1) * W, H - 2 - ((v - min) / ((max - min) || 1)) * (H - 6)]);
  const d = pts.map((p, i) => (i ? 'L' : 'M') + p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join(' ');
  const area = document.createElementNS(NS, 'path'); area.setAttribute('d', d + ` L${W} ${H} L0 ${H} Z`); area.setAttribute('class', 'spark-area');
  const line = document.createElementNS(NS, 'path'); line.setAttribute('d', d); line.setAttribute('class', 'spark-line'); line.setAttribute('vector-effect', 'non-scaling-stroke');
  svg.append(area, line);
  return svg;
}

/** map display name in the current language */
export function mapName(mapOrId) {
  const m = typeof mapOrId === 'string' ? store.map(mapOrId) : mapOrId;
  if (!m) return typeof mapOrId === 'string' ? mapOrId.replace(/_WP$/, '') : '';
  return (lang() === 'de' ? m.name_de : m.name_en) || m.name || m.name_en || m.id;
}

/** map image (maps.json image/thumb; falls back to assets/maps/[thumb/]<id>.webp, then to a gradient + pixel dino).
 *  When maps.json lists the map with image null, no request is made at all (gradient only). */
const MAP_GRADS = [['#0E7490', '#164E63'], ['#B45309', '#78350F'], ['#4D7C0F', '#1A2E05'], ['#6D28D9', '#2E1065'], ['#BE123C', '#4C0519'], ['#0369A1', '#0C4A6E']];
export function mapImage(mapId, o = {}) {
  const wrap = h('div', {class: ['map-img', o.cls]});
  let hsh = 0; for (const ch of String(mapId || '')) hsh = (hsh * 31 + ch.charCodeAt(0)) >>> 0;
  const grad = MAP_GRADS[hsh % MAP_GRADS.length];
  wrap.style.background = `linear-gradient(135deg, ${grad[0]}, ${grad[1]})`;
  const fallback = h('span', {class: 'map-fallback', 'aria-hidden': 'true'}, pixel('dino', 'rgba(255,255,255,.35)', o.small ? 18 : 40));
  wrap.appendChild(fallback);
  const m = mapId ? store.map(mapId) : null;
  const cands = [];
  if (m && (m.image || m.thumb)) {
    if (o.full) cands.push(m.image, `assets/maps/${encodeURIComponent(m.id)}.webp`);
    else cands.push(m.thumb, `assets/maps/thumb/${encodeURIComponent(m.id)}.webp`, m.image);
  } else if (!m && mapId && store.state.maps.length === 0) {
    cands.push(`assets/maps/${o.full ? '' : 'thumb/'}${encodeURIComponent(mapId)}.webp`);
  }
  const list = [...new Set(cands.filter(Boolean))];
  if (list.length && o.noImage !== true) {
    const img = h('img', {alt: o.alt || '', decoding: 'async', loading: o.eager ? 'eager' : 'lazy'});
    let i = 0;
    img.addEventListener('load', () => { fallback.remove(); });
    img.addEventListener('error', () => { i += 1; if (i < list.length) img.src = list[i]; else img.remove(); });
    img.src = list[0];
    wrap.appendChild(img);
  }
  return wrap;
}

export function kbd(text) { return h('span', {class: 'kbd'}, text); }

/** page header (title, description, actions) */
export function pageHead({title, text, actions, badge: b}) {
  return h('div', {class: 'page-head'},
    h('div', {class: 'page-head-t'}, h('h2', null, title, b || null), text ? h('p', null, text) : null),
    actions && actions.length ? h('div', {class: 'actions'}, actions) : null);
}

export function dl(items) {
  return h('dl', {class: 'kv'}, items.filter(Boolean).map(([k, v]) => [h('dt', null, k), h('dd', null, v ?? '–')]));
}

export const ui = {h, clear, replace, uid, icon, pixel, button, card, badge, banner, progress, meter, toast, errorToast, errorText, modal, confirm,
  field, input, textarea, switch: switchEl, switchRow, checkbox, select, slider, segmented, tabs, choices, chip, table, empty, loading, errorState,
  jobProgress, jobText, watchJob, copyButton, copyText, relTime, code, statusPill, stateLabel, stateSub, ring, popover, closePopover, menu, help,
  avatar, initials, hashColor, sparkline, mapImage, mapName, kbd, pageHead, dl, STATE_TONE, lang};
export default ui;
