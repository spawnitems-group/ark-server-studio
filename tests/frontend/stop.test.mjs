import test from 'node:test';
import assert from 'node:assert/strict';
import {connectionChecks, firewallCheck} from '../../web/js/pages/dashboard.js';
globalThis.document = {querySelector: () => ({getAttribute: () => 'mock'})};
globalThis.window = {};
const originalInterval = globalThis.setInterval;
globalThis.setInterval = () => 0;
const {transitionButtons, transitionHint} = await import('../../web/js/actions.js');
globalThis.setInterval = originalInterval;
const {store} = await import('../../web/js/store.js');
const {ui} = await import('../../web/js/ui.js');
const {api} = await import('../../web/js/api.js');

test('program rules and incomplete firewall checks', () => {
  const net = {public_ip:'203.0.113.1', cgnat:false, firewall:{rule_present:false}};
  assert.equal(firewallCheck(net), 'unknown');
  net.firewall.program_rule_present = false;
  assert.equal(firewallCheck(net), 'missing');
  net.firewall.program_rule_present = true;
  assert.equal(firewallCheck(net), 'program');
  assert.equal(connectionChecks(net, 'running').ready, true);
  assert.equal(connectionChecks(net, 'starting').ready, false);
});

test('startup stop uses only stop API even on failure', async t => {
  globalThis.window = {};
  const rt = {state:'starting'};
  t.mock.method(store, 'runtime', () => rt);
  t.mock.method(ui, 'button', o => o);
  t.mock.method(ui, 'confirm', async () => true);
  const error = t.mock.method(ui, 'errorToast', () => {});
  const post = t.mock.method(api, 'post', async () => { throw Error('mock'); });
  const [loading, stop] = transitionButtons('demo', rt);
  assert.equal(loading.disabled, true);
  assert.equal(stop.label, 'action.stop');
  await stop.onClick();
  assert.equal(error.mock.callCount(), 1);
  assert.deepEqual(post.mock.calls.map(c => c.arguments), [['/api/servers/demo/actions/stop', {countdown_min:0, reason:'user'}]]);
  rt.state = 'restarting';
  assert.match(transitionHint(rt, [{reason:'watchdog'}]), /watchdog/);
  assert.equal(transitionButtons('demo', rt).length, 2);
  rt.state = 'stopping';
  assert.equal(transitionButtons('demo', rt).length, 1);
  assert.equal(transitionHint(rt, [{step:'job.step.waiting_ready_stop'}]), 'job.step.waiting_ready_stop');
});
