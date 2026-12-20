import test from 'node:test';
import assert from 'node:assert/strict';
import {asFix, runFix} from '../../web/js/doctor-actions.js';

function setup(...answers) {
  const events = [], requests = [];
  const ctx = {serverId:'sid', t: k => k, navigate: url => events.push(url),
    api: {post: async (_, req) => {requests.push(req); return answers.shift();},
      get: async () => ({map:'A', required_bytes:2e9, ram_mb:100})},
    ui: {confirm: async () => true, modal: opts => {events.push(opts.title);return {close(){}};},
      h: () => ({append(){}}), errorToast: e => events.push(e.message), toast: x => events.push(x.level),
      jobProgress: () => ({}), watchJob: async () => answers.shift()}};
  return {ctx, events, requests};
}

test('Doctor accepts both analyzer action forms and rejects empty actions', () => {
  assert.equal(asFix('disable_mod:123').label_key, 'doctor.fix.disable_mod');
  assert.equal(asFix({action:'repair',params:{port:2}}).params.port,2);
  assert.equal(asFix({}), null);
});

test('A 200 response, a failed job or a cancellation cannot show a success toast', async () => {
  for (const answers of [[{ok:false,key:'failure'}], [{}], [{ok:true,job:{id:'j'}},{state:'failed'}],
    [{ok:true,job:{id:'j'}},{state:'cancelled'}]]) {
    const {ctx, events} = setup(...answers);
    assert.equal(await runFix(ctx, 'repair_install'),false);
    assert.ok(!events.includes('success'));
  }
});

test('Only a confirmed trial sends a token and shows the evidence when the job finishes', async () => {
  const {ctx,requests,events} = setup({needs_confirm:true,token:'a',trial:{id:'b'}},
    {ok:true,job:{id:'j'}},{state:'done',result:{key:'bisect.found',evidence:[{count:1,ready:true}]}});
  assert.equal(await runFix(ctx, 'find_broken_mod'),true);
  assert.deepEqual(requests.map(r=>r.confirm),[false,true]);
  assert.equal(requests[1].params.token,'a');
  assert.ok(!events.includes('success'));
});

test('Restore uses the backup wizard even with sessionStorage disabled', async () => {
  const {ctx,events,requests} = setup({ok:false,ui:'backups',backup_id:'b'});
  assert.equal(await runFix(ctx, 'restore_last_good_backup'),false);
  assert.deepEqual(events,['#/s/sid/backups']);
  assert.equal(requests.length,1);
});

test('An unknown fix is excluded from batch repair', async () => {
  const {ctx, requests} = setup();
  await assert.rejects(runFix(ctx, 'future_action', {batch:true}));
  assert.equal(requests.length,0);
});
