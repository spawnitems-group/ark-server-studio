import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync, readdirSync} from 'node:fs';
import {PAGE_IDS, loadAll} from '../../web/js/pages/index.js';
import {NAMESPACES} from '../../web/js/i18n.js';
import {hasIcon} from '../../web/js/icons.js';
import {FULL_NAME, LOGO} from '../../web/js/brand.js';
import {mount} from '../../web/js/pages/setup.js';
import {connectionChecks} from '../../web/js/pages/dashboard.js';

test('network checks distinguish unconfirmed addresses and offline servers', () => {
  const net = {public_ip: '203.0.113.1', cgnat: false, firewall: {rule_present: true}};
  assert.equal(connectionChecks(net, 'running').ready, true);
  assert.equal(connectionChecks(net, 'stopped').ready, false);
  for (const change of [{cgnat:null}, {cgnat:true}, {public_ip:null}]) {
    assert.deepEqual(connectionChecks({...net,...change}, 'running'), {confirmed:false, ready:false});
  }
});

const root = new URL('../../', import.meta.url);
const read = path => readFileSync(new URL(path, root), 'utf8');
function dictionary(lang) {
  const keys = {};
  function add(obj, prefix = '') {
    for (const [k,v] of Object.entries(obj)) {
      if (typeof v === 'object') add(v, prefix+k+'.');
      else keys[prefix+k] = v;
    }
  }
  for (const ns of NAMESPACES) add(JSON.parse(read('web/i18n/'+lang+'/'+ns+'.json')));
  return keys;
}
const de = dictionary('de'), en = dictionary('en');
test('DE/EN keys and parameters', () => {
  const params = s => [...new Set(s.match(/\{\w+\}/g))].sort().join();
  const issues = [...new Set([...Object.keys(de), ...Object.keys(en)])].filter(k =>
    !(k in de) || !(k in en) || (k !== 'nav.group.top' && (!de[k] || !en[k])) || params(de[k]) !== params(en[k]));
  assert.deepEqual(issues, []);
});
test('all pages load with localized navigation and icons', async () => {
  globalThis.window = new EventTarget();
  const pages = await loadAll();
  for (const id of PAGE_IDS) {
    const {meta, error} = pages[id];
    assert.ifError(error);
    assert.ok(de[meta.titleKey] && en[meta.titleKey] && hasIcon(meta.icon), id);
  }
});
test('literal translations and icons across JS modules', () => {
  const issues = new Set();
  for (const file of readdirSync(new URL('web/js/', root), {recursive:true})) {
    if (!file.endsWith('.js')) continue;
    const src = read('web/js/'+file);
    for (const [,k] of src.matchAll(/\bt\(['"]([\w.]+)['"]/g))
      if (!k.endsWith('.') && !de[k] && !de[k+'.other']) issues.add(k);
    for (const [,k] of src.matchAll(/(?:\bicon(?:Right)?:\s*|\bicon\()['"]([\w-]+)['"]/g))
      if (!hasIcon(k)) issues.add('icon '+k);
  }
  assert.deepEqual([...issues], []);
});
test('branding and PNG dimensions', () => {
  assert.ok(read('web/index.html').includes('<title>'+FULL_NAME+'</title>'));
  for (const [key,path] of Object.entries(LOGO)) {
    const png = readFileSync(new URL(path, root));
    for (const offset of [16,20]) assert.equal(png.readUInt32BE(offset), Number(key.slice(1)));
  }
  for (const ext of ['png','ico']) assert.ok(readFileSync(new URL('assets/app.'+ext, root))
    .equals(readFileSync(new URL(ext === 'png' ? LOGO.s256 : 'assets/brand/spawnitems.ico', root))));
});

function wizard(state, overrides = {}) {
  let saved = JSON.stringify(state);
  globalThis.sessionStorage = {getItem: () => saved, setItem: (_,v) => { saved = v; }};
  const buttons = [], inputs = [], progress = [], started = [];
  const h = (tag, attrs, ...children) => ({tag, attrs, children, addEventListener() {},
    querySelector: q => q === '.btn-primary' ? buttons.find(b => b.variant === 'primary') : null});
  const ui = {h, replace() {}, icon() {}, mapName() {}, mapImage() {}, copyButton() {}, badge() {},
    card() {}, banner() {}, switchRow: o => ui.toggle = o, checkbox: o => ui.start = o,
    slider: o => ui.slots = o, choices() {}, uid() {}, field: () => ({setError() {}}),
    input: o => inputs.push(o), button: o => buttons.push({...o, setDisabled(v) {this.disabled=v;}, setLabel(v) {this.label=v;}}),
    jobProgress: (j,opts) => progress.push(opts), watchJob: async () => ({state:'done'})};
  const store = {state:{maps:[]}, map:()=>null, serverList: () => [], server: () => ({install_id:'i'}),
    runtime: () => ({state:'stopped'}), job: () => ({id:'j', state:'done'}), subscribe: () => () => {}, ...overrides};
  const ctx = {ui, t:k=>k, store, api:{get:async()=>({})}, actions:{start:s=>started.push(s)}};
  const open = () => mount({appendChild() {}}, ctx);
  open();
  return {open, buttons, inputs, progress, started, ui, saved: () => JSON.parse(saved)};
}
test('setup clears legacy passwords, rejects fractional slots and updates action', () => {
  const w = wizard({step:3,name:'Test',slots:20,password:'old'});
  assert.equal(w.inputs[1].value,'');
  w.inputs[1].onInput('example');
  assert.ok(!('password' in w.saved()));
  const submit = w.buttons.find(b=>b.variant==='primary');
  w.ui.start.onChange(false);
  assert.equal(submit.label,'action.install');
  for (const n of [0,1,1.5,200,201]) {
    w.ui.slots.value=n;
    w.ui.slots.onInput(n,{valid:Number.isInteger(n) && n>=1 && n<=200});
    assert.equal(submit.disabled, ![1,200].includes(n));
  }
});
test('hidden mod selection returns to visible radio, empty list blocks next', () => {
  const maps = ['official','mod'].map(type=>({type,id:type,status:'released'}));
  const w = wizard({step:2, map:'mod',showMods:true},{state:{maps}});
  w.ui.toggle.onChange(false);
  assert.equal(w.saved().map,'official');
  assert.equal(wizard({step:2}).buttons.find(b=>b.label==='common.next').disabled,true);
});
test('failed installation offers retry without recursive completion callback', () => {
  const w = wizard({step:4,sid:'s',job:'j',autostart:false},{
    runtime:()=>({state:'not_installed'}), job:()=>({id:'j',state:'failed'})});
  assert.equal(w.progress.length,1);
  assert.equal(w.progress[0]?.onDone,undefined);
  assert.ok(w.buttons.some(b=>b.label==='action.install'));
});
test('completed install starts once even when setup is reopened', async () => {
  const w = wizard({step:4,sid:'s',job:'j',autostart:true});
  await Promise.resolve();
  w.open();
  await Promise.resolve();
  assert.deepEqual(w.started,['s']);
});

test('English loads once, incomplete language packs can recover', async () => {
  const {setLang,t} = await import('../../web/js/i18n.js');
  const requests = [];
  globalThis.document = {documentElement:{}};
  globalThis.fetch = async path => {
    requests.push(path);
    if (path.endsWith('de/setup.json') && requests.length <= 2*NAMESPACES.length) return {ok:false};
    return {ok:true, json:async()=>JSON.parse(read('web/'+path))};
  };
  await setLang('en');
  assert.equal(requests.length,NAMESPACES.length);
  await setLang('de');
  assert.equal(t('setup.map.title'),en['setup.map.title']);
  await setLang('de');
  assert.equal(t('setup.map.title'),de['setup.map.title']);
  assert.equal(t('action.cd.label',{verb:'Stoppen'}).includes('Stoppen'),true);
});
test('busy buttons announce state and restore disabled state without duplicate spinners', async context => {
  class Element {
    attrs = {};
    style = {};
    addEventListener() {}
    select() {}
    children = [];
    setAttribute(k,v) {this.attrs[k]=v;}
    removeAttribute(k) {delete this.attrs[k];}
    appendChild(n) {this.children.push(n);}
    prepend(n) {this.children.unshift(n);}
    remove() {this.removed=true;}
  }
  globalThis.window = new EventTarget();
  globalThis.Node = Element;
  globalThis.document = {querySelector:()=>({getAttribute:()=>"test"}),createElement:()=>new Element(),createElementNS:()=>new Element()};
  const interval = globalThis.setInterval;
  globalThis.setInterval = () => 0;
  try {
    const {button} = await import('../../web/js/ui.js');
    const b = button({disabled:true});
    b.setBusy(true);
    b.setBusy(true);
    assert.equal(b.attrs['aria-busy'],'true');
    assert.equal(b.children.length,1);
    b.setBusy(false);
    assert.equal(b.attrs['aria-busy'],undefined);
    assert.equal(b.disabled,true);
    assert.equal(b.children[0].removed,true);
    await context.test('clipboard rejection and exceptions remove temporary text', async t => {
      const {copyText} = await import('../../web/js/ui.js');
      document.createTextNode = () => new Element();
      t.mock.method(globalThis, 'setTimeout', () => 0);
      for (const command of [() => false, () => {throw new Error('denied');}]) {
        document.body = new Element();
        document.execCommand = command;
        assert.equal(await copyText('example'), false);
        assert.equal(document.body.children[0].removed, true);
      }
    });
  } finally { globalThis.setInterval = interval; }
});
