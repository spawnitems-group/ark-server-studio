import test from 'node:test';
import assert from 'node:assert/strict';
import {mount} from '../../web/js/pages/backups.js';

const tick = () => new Promise(resolve => setImmediate(resolve));

function harness(context, api) {
  const prior = globalThis.document;
  globalThis.document = {querySelector: () => ({}), createTextNode: text => ({text})};
  context.after(() => {globalThis.document = prior;});
  const h = (tag, attrs, ...items) => ({
    tag, attrs, items, dataset: {}, classList: {add() {}},
    append(...children) {this.items.push(...children);},
    appendChild(child) {this.items.push(child);},
    removeChild(child) {this.items.splice(this.items.indexOf(child), 1);},
    addEventListener(event, fn) {this[event] = fn;},
    get firstChild() {return this.items[0];},
  });
  const button = props => ({...h('button'), ...props, setDisabled(v) {this.disabled = v;}, setLabel(v) {this.label=v;}});
  const root = h('main'), buttons = [], switches = [], checks = [], inputs = [];
  const ui = {
    h, icon: h, badge: h, loading: h, segmented: h, toast() {}, empty: h, errorToast: e => {throw e;},
    replace: (target,...items) => {target.items=items;},
    button(props) {const b = button(props); buttons.push(b); return b;},
    checkbox(props) {checks.push(props); return h('check', props);},
    switchRow(props) {switches.push(props); return h('toggle', props);},
    input(o) {inputs.push(o); return h('input', o);},
    select:o => h('select',o), field:o => h('label',o), dl:items => h('dl',{},items),
    errorState(e) {throw e;},
    modal(o) {ui.dialog = {...o, buttons: o.actions.map(button), close() {o.onClose?.();}}; return ui.dialog;},
    menu(_, entries) {ui.entries = entries;},
  };
  const store = {state:{jobs:{}}, subscribe: () => () => {}, server: () => ({}), runtime: () => ({state:'running'})};
  const page = mount(root, {api, ui, store, serverId: 'target', t:k=>k});
  context.after(() => page.unmount());
  return {ui, buttons, switches, checks, root, inputs};
}

test('world restore uses server preview, blocks foreign transfers and rechecks scope', async context => {
  const writes = [], reads = [];
  const {ui, buttons, switches, checks} = harness(context, {
    async get(path) {
      reads.push(path);
      if (path.endsWith('/restore-preview')) return {
        running: false, token: 'preview-id', cluster: {blocked: 'backup.error.cluster_id'},
        config: {others:['Neighbour'], overrides: 1, total: 1, changes:[{key:'XPMultiplier', before:5, after:2}]},
      };
      if (path.endsWith('/mods')) return {status:'match', rows:[], counts:{}};
      return {backups:[{id:'one', map:'TheIsland_WP', size:256, ts:1000, label:'manual'}]};
    },
    async post(path, body) {writes.push({path,body}); return {};},
  });
  await tick();
  await buttons.find(b => b.label === 'backups.restore').onClick();
  await tick();
  assert.ok(JSON.stringify(ui.dialog.body).includes('XPMultiplier'));
  assert.equal(switches.find(s=>s.label==='backups.rs.cluster').disabled, true);
  assert.equal(switches.some(s=>s.label==='backups.mods.stayStopped'), false);
  const submit = ui.dialog.buttons[1];
  assert.ok(submit.disabled);
  checks.at(-1).onChange(true);
  assert.equal(submit.disabled, false);
  switches.find(s=>s.label==='backups.rs.config').onChange(true);
  assert.ok(submit.disabled);
  assert.equal(await submit.onClick(), false);
  assert.equal(writes.length, 0);
  checks.at(-1).onChange(true);
  await submit.onClick();
  assert.equal(reads.filter(r=>r.endsWith('/mods')).length,2);
  assert.equal(writes.length, 1);
  assert.deepEqual(writes[0].body.parts,['saves','config']);
  assert.equal(writes[0].body.stop, false);
  assert.equal(writes[0].body.preview_token, 'preview-id');
});

test('doctor request is consumed once and can only open a valid local preview', async context => {
  const prior = Object.getOwnPropertyDescriptor(globalThis,'sessionStorage');
  context.after(() => {
    if (prior) Object.defineProperty(globalThis,'sessionStorage',prior);
    else delete globalThis.sessionStorage;
  });
  const key = 'studio.restorePreview.target';
  for (const id of ['one', 'missing', 'damaged', 'blocked']) {
    const sequence = [];
    Object.defineProperty(globalThis,'sessionStorage',{configurable:true, value:{
      getItem(k) {sequence.push(['get',k]); if (id === 'blocked') throw Error('denied'); return id;},
      removeItem(k) {sequence.push(['remove',k]);},
    }});
    const {ui} = harness(context, {
      async get(path) {
        sequence.push(['read',path]);
        if (path.endsWith('/restore-preview')) return {running:false,token:'s'};
        if (path.endsWith('/mods')) return {status:'match',rows:[],counts:{}};
        return {backups:[{id:'one',ts:1000},{id:'damaged',invalid:true,ts:999}]};
      },
      async post() {assert.fail('automatic submission');},
    });
    await tick();
    assert.deepEqual(sequence[0],['get',key]);
    if (id !== 'blocked') assert.deepEqual(sequence[1],['remove',key]);
    assert.equal(!!ui.dialog,id === 'one');
    assert.equal(sequence.filter(([,path])=>path.endsWith('/restore-preview')).length,id === 'one' ? 1 : 0);
  }
});

const pid = '0002abcdef0123456789abcdef012345';
const backup = {id:'one', profiles:2, ts:1000, map:'TheIsland_WP'};
const plan = {id:pid, name:'Survivor', action:'replace', token:'bound-token', profile_size:200,
  current_size:120, cluster:true, tribes:3, saved_tribes:3, different_tribes:2};

test('single-player confirmation stays bound to an explicit profile ID even with identical names', async context => {
  const writes = [];
  const {ui,buttons,checks,inputs} = harness(context, {
    async get(path) {
      if (path.endsWith('/restore-preview')) return plan;
      if (path.includes('/players?')) return {total:2, items:[
        {id:'76561198000000000',name:'Survivor',size:220},{id:pid,name:'Survivor',size:200}]};
      return {backups:[backup]};
    },
    async post(path,body) {writes.push({path,body}); return {};},
  });
  await tick();
  buttons.find(b => b.label === 'backups.player.entry').onClick();
  await tick();
  const inspect = buttons.filter(b=>b.label==='backups.player.inspect');
  assert.equal(inspect.length,2);
  await inspect[1].onClick();
  await tick();
  const submit = ui.dialog.buttons[1];
  assert.ok(submit.disabled);
  assert.ok(JSON.stringify(ui.dialog.body).includes(pid));
  assert.ok(JSON.stringify(ui.dialog.body).includes('backups.player.limit'));
  checks.at(-1).onChange(true);
  inputs.at(-1).onInput('123456');
  assert.equal(await submit.onClick(),false);
  inputs.at(-1).onInput(pid.slice(-6));
  assert.equal(submit.disabled,false);
  await submit.onClick();
  assert.deepEqual(writes,[{path:'/api/backups/one/players/'+pid+'/restore',
    body:{confirm_id:pid,acknowledge:true,token:'bound-token'}}]);
});

test('history opens a profile preview, never a world restore, even when the profile was originally missing', async context => {
  const reads = [];
  const {ui,buttons} = harness(context,{
    async get(path) {
      reads.push(path);
      if (path.endsWith('/restore-preview')) return {...plan, token:null, action:'remove', blocked:'backup.player.undo_changed'};
      return {backups:[backup,{id:'safety', profiles:0, ts:2000}], history:[
        {time:2001, backup:'one', pre_restore_backup:'safety', player_id:pid, status:'stopped', parts:['player']}]};
    },
    async post() {assert.fail('automatic submission');},
  });
  await tick();
  buttons.find(b=>b.label==='backups.log.safety').onClick();
  await tick();
  assert.equal(reads.at(-1),'/api/backups/safety/players/'+pid+'/restore-preview');
  assert.ok(JSON.stringify(ui.dialog.body).includes('backup.player.undo_changed'));
  assert.ok(ui.dialog.buttons[1].disabled);
  assert.equal(await ui.dialog.buttons[1].onClick(),false);
});

