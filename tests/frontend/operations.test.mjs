import test from 'node:test';
import assert from 'node:assert/strict';
import {relevant, outcome} from '../../web/js/activity.js';
import {joinEvidence} from '../../web/js/join.js';
import {workflow} from '../../web/js/maintenance.js';
import {reviewIni} from '../../web/js/ini-review.js';

test('a process, readiness, a fresh listing and a real player are separate observations', () => {
  const running = {pid:23, started_at:80, online_at:100, state:'running'};
  const proof = {listed:true, match:'ip_port', public_ip:'192.0.2.1', checked_at:130};
  const get = (rt, listing = proof) => joinEvidence(rt, listing, 140);
  assert.deepEqual(get({}), {process:false, online:false, player:null, listed:'unchecked'});
  assert.equal(get({...running,state:'starting'}).listed, 'unchecked');
  assert.equal(get(running).listed, 'listed');
  assert.equal(get(running).player, null);
  assert.equal(get({...running,last_player_seen_at:68}).player, null);
  assert.equal(get({...running,last_player_seen_at:105}).player, 105);
  assert.equal(get(running,{...proof,checked_at:95}).listed, 'unchecked');
  assert.equal(get(running,{...proof,name_mismatch:true}).listed, 'mismatch');
  assert.equal(get(running,{...proof,listed:false}).listed, 'absent');
  assert.equal(get(running,{...proof,public_ip:null}).listed, 'unknown');
  assert.equal(joinEvidence(running,proof,431).listed, 'expired');
});

test('server history includes shared maintenance but never another server’s profile activity', () => {
  assert.ok(relevant({kind:'autopilot',install_ids:['one','two']},'x','two'));
  assert.ok(!relevant({kind:'restore_player',server_id:'y',install_id:'one'},'x','one'));
  assert.ok(relevant({kind:'backup_trial',server_id:'x'},'x','one'));
  assert.ok(!relevant({kind:'rcon',server_id:'x'},'x','one'));
  assert.equal(outcome({state:'done',result:{start_status:'timeout'}}),'restart');
  assert.equal(outcome({state:'done',result:{reason:'latest_unknown'}}),'unknown');
  assert.equal(outcome({state:'interrupted',result:{ready:true}}),'interrupted');
});

test('maintenance displays the steps that the backend actually selected', () => {
  const phases = ['checking','backup','updating','complete'];
  assert.deepEqual(workflow({step:'job.step.backup', phases}), {list:phases,current:1});
  assert.equal(workflow({step:'job.step.countdown'}).current, 1);
  assert.equal(workflow({kind:'install',step:'job.step.updating'}).list.length, 1);
});

test('INI approval is bound to the exact preview and never writes when declined', async () => {
  const sent = [];
  let yes = false;
  const ctx = {t:k => k,ui:{confirm:async()=>yes, h:()=>({})},
    api:{put:async (_,data) => {sent.push(data);return data.dry_run ? {ok:true,revision:'view-1'} : {saved:true};}}};
  const run = () => reviewIni(ctx,'path','base','draft',()=>{},'path-stamp');
  assert.equal(await run(),false);
  assert.equal(sent.length,1);
  assert.equal(sent[0].dry_run,true);
  yes = true;
  assert.equal(await run(),true);
  assert.deepEqual(sent.at(-1),{base:'base',text:'draft',target:'path-stamp',revision:'view-1'});
});

test('INI conflict cannot be decided against a file newer than the comparison', async () => {
  const ctx = {t:k => k,api:{put:async()=>({revision:'a',conflicts:[{line:1}]}),
    get:async()=>({revision:'b',text:'late'})}};
  await assert.rejects(reviewIni(ctx,'path','base','draft',()=>{}), /ini_changed/);
});
