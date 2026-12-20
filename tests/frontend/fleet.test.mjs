import test from 'node:test';
import assert from 'node:assert/strict';
import {availableActions, previewInvite, remainingTime, mount} from '../../web/js/pages/fleet.js';

const invite = (address, port = '8515', role = 'read') =>
  ['ASS1', address, port, role, '0'.repeat(16), 'x'.repeat(43)].join('|');

test('invitation preview exposes destination and role only', () => {
  for (const address of ['127.0.0.1', '10.0.0.1', '172.16.0.1', '172.31.0.1', '192.168.10.1', '100.64.0.1', '100.127.1.1']) {
    assert.deepEqual(previewInvite(' ' + invite(address, '1025', 'control') + '\n'), {address, port: 1025, role: 'control'});
  }
  for (const ip of ['127.0.0.2', 'localhost', '8.8.8.8', '0.0.0.0', '192.168.01.4', '10.255.256.4',
    '172.32.0.1', '172.15.0.1', '100.63.1.2', '100.128.1.2', '::1']) {
    assert.equal(previewInvite(invite(ip)), null);
  }
  const ip = '10.1.0.1';
  for (const bad of [null, '', invite(ip, '1024'), invite(ip, '65536'), invite(ip, '8515', 'admin'),
    invite(ip) + '|extra', invite(ip).slice(0, -1), invite(ip).replace('ASS1', 'ASS2')]) {
    assert.equal(previewInvite(bad), null);
  }
});

test('invitation lifetime follows absolute expiry after sleep', () => {
  assert.equal(remainingTime(600, 300000), 300);
  assert.equal(remainingTime(600, 599999), 1);
  assert.equal(remainingTime(600, 600000), 0);
  assert.equal(remainingTime(600, 999000), 0);
});

test('only explicit control grants enable remote actions on idle servers', () => {
  const running = {id: 'alpha', state: 'running', busy: false};
  for (const role of ['read', 'CONTROL', null, 'admin']) assert.deepEqual(availableActions(role, running), []);
  for (const state of ['starting', 'restarting', 'stopping', 'updating', 'unknown', 'not_installed']) {
    assert.deepEqual(availableActions('control', {...running, state}), []);
  }
  assert.deepEqual(availableActions('control', {...running, busy: true}), []);
  assert.deepEqual(availableActions('control', {...running, state: 'stopped'}), ['backup', 'start']);
  assert.deepEqual(availableActions('control', running), ['backup', 'stop']);
  for (const state of ['queued', 'running']) {
    const job = {state, server_id: 'alpha'};
    assert.deepEqual(availableActions('control', running, [job]), []);
    assert.deepEqual(availableActions('control', running, [{...job, server_id: 'other'}]), ['backup', 'stop']);
  }
  assert.deepEqual(availableActions('control', running, [{server_id: 'alpha', state: 'failed'}]), ['backup', 'stop']);
});

// Small DOM substitute exercises the real mount and update paths without a browser dependency.
test('an offline PC cannot hold up other PCs, expose secrets or replay a command', async () => {
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const buttons = [];
  const writes = [];
  let modal;
  const h = (tag, attrs, ...items) => ({
    tag, attrs, items, dataset: {}, contains: () => false, appendChild(child) {this.items.push(child);},
    insertBefore(child) {this.items.push(child);}, setBusy() {},
  });
  const ui = {h, icon: h, loading: h, pageHead: h, statusPill: h, banner: h, badge: h, mapName: s => s,
    card: h, select: props => props, field: h, toast: () => {},
    modal: props => { modal = {...props, close: props.onClose}; return modal; },
    button: props => { buttons.push(props); return h('button', props); },
    replace: (target, ...items) => {target.items = items;}};
  const screens = [{id:'slow', role:'read'}, {id:'visible', role:'control'}, {id:'observer', role:'read'}];
  const peers = screens.map(p => ({...p, name: p.id, address:'10.0.0.12', port:8515}));
  const reads = [];
  let slow;
  const api = {async post(path, body) {
    writes.push({path, body});
    throw {key:'fleet.error.timeout'};
  }, async get(path, opts) {
    reads.push(path);
    if (path === '/api/fleet') return {supported:true, sim:false, peers, host:{enabled:false, clients:[]}};
    if (path.endsWith('slow')) return new Promise((resolve, reject) => {
      slow = {signal: opts.signal, reject};
    });
    return {jobs:[], version:'2.1.0', servers:[{name:'ARK', id:'world', state:'running', map:'TheIsland_WP'}]};
  }};
  const original = globalThis.document;
  globalThis.document = {hidden:false};
  const root = h('main');
  const page = mount(root, {api, ui, t:key => key, fmt:{time:()=>''}});
  try {
    await tick();
    assert.deepEqual(reads, ['/api/fleet', ...peers.map(p => '/api/fleet/peers/' + p.id)]);
    assert.equal(buttons.filter(b => b.label === 'fleet.action.stop').length, 1);
    assert.ok(JSON.stringify(root).includes('fleet.peer.online'));
    slow.reject({key:'fleet.error.offline', message:'do not print remote details'});
    await tick();
    assert.ok(JSON.stringify(root).includes('fleet.error.offline'));
    assert.ok(!JSON.stringify(root).includes('do not print remote details'));
    assert.equal(reads.length, 4);
    buttons.find(b => b.label === 'fleet.action.stop').onClick();
    assert.equal(writes.length, 0);
    assert.equal(modal.role, 'alertdialog');
    await modal.actions[1].onClick(modal);
    await tick();
    assert.deepEqual(writes, [{path:'/api/fleet/peers/visible/action',
      body:{server_id:'world', action:'stop', confirm:true, countdown_min:1}}]);
    buttons.find(b => b.label === 'fleet.refresh').onClick();
    await tick();
    assert.equal(slow.signal.aborted, false);
    assert.equal(writes.length, 1);
  } finally {
    page.unmount();
    globalThis.document = original;
  }
  assert.equal(slow.signal.aborted, true);
});


test('host-restricted actions are enforced in the UI and malformed lists fail closed', () => {
  const running = {id:'a', state:'running'};
  assert.deepEqual(availableActions('control',{...running, allowed_actions:['backup']}), ['backup']);
  assert.deepEqual(availableActions('control',{...running, allowed_actions:['start']}), []);
  assert.deepEqual(availableActions('control',{...running, allowed_actions:null}), []);
  assert.deepEqual(availableActions('read',{...running, allowed_actions:['stop']}), []);
});
