import test from 'node:test';
import assert from 'node:assert/strict';
import {mount} from '../../web/js/pages/doctor.js';

test('Doctor shows counts on legacy reports and displays manual steps without claiming success', async () => {
  const node = () => ({append(){}, appendChild(){}, setAttribute(){}, classList:{add(){}}});
  globalThis.document = {querySelector:()=>true, createElementNS:node, createTextNode:node};
  const buttons = [], messages = [], dialogs = [];
  const ui = {
    h(tag, props) { if (props?.text) messages.push(props.text); return node(); },
    button(opts) { buttons.push(opts); return node(); },
    icon:node, loading:node, modal(opts){ dialogs.push(opts); },
    toast(){assert.fail('manual steps are not a successful repair');},
    errorToast(e){throw e;}
  };
  const report = {summary_key:'doctor.summary', checks:[
    {id:'passwords',status:'fail'},
    {id:'certs',status:'warn',fix:{action:'remove_old_cert', label:'Show steps'}},
    {id:'firewall',status:'ok'}
  ]};
  const api = {get:async()=>report, post:async()=>({ok:false,manual:true,steps:['Review store']})};
  const t = (k,p) => k === 'doctor.summary' ? [p.fail,p.warn,p.ok].join('/') : k;
  const page = mount(node(), {ui, t, api, serverId:'test'});
  await new Promise(resolve=>setImmediate(resolve));
  assert.ok(messages.includes('1/1/1'));
  assert.ok(!buttons.some(b=>b.label==='doctor.fixN'));
  await buttons.find(b=>b.label==='Show steps').onClick();
  assert.equal(dialogs[0].body,'Review store');
  page.unmount();
});

import {runFix} from '../../web/js/doctor-actions.js';

test('Doctor shows affected maps before validating or updating, including SteamCMD retries', async () => {
  for (const action of ['repair_install', 'update_server', 'retry_steamcmd']) {
    const posted = [];
    const ui = {
      h:()=>({}), loading:()=>({}), replace(){},
      modal:()=>({buttons:[null,{setDisabled(){}}]}),
      errorToast(e){throw e;},
      toast(){assert.fail('an open preview is not a successful repair');},
    };
    const ctx = {serverId:'map', ui, t:k=>k, store:{server:()=>({install_id:'shared'}),serverList:()=>[]},
      api:{post:(route, body)=>{posted.push([route,body]);return new Promise(()=>{});}}};
    assert.equal(await runFix(ctx, action), false);
    assert.deepEqual(posted,[['/api/maintenance/preview',
      {operation:action==='repair_install'?'validate':'autopilot', installs:['shared']}]]);
  }
});

test('RCON restart requires explicit permission and a new connection check before reporting success', async () => {
  for (const outcome of ['cancel','offline','ready']) {
    const calls = [], info = [], errors = [];
    const ctx = {serverId:'map',t:k=>k,ui:{
      confirm:async({body})=>{assert.equal(body,'doctor.result.rcon_restart');return outcome!=='cancel';},
      jobProgress:()=>({}),modal:()=>({close(){}}),watchJob:async()=>({state:'done'}),
      toast:o=>info.push(o.level),errorToast:e=>errors.push(e.message),
    },api:{post:async(route,body)=>{
      assert.equal(route,'/api/doctor/fix');
      calls.push(body.action);
      if(body.action==='enable_rcon'){
        assert.equal(body.confirm,true);
        return {ok:true,job:{id:'restart'}};
      }
      return {ok:outcome==='ready',key:'doctor.result.rcon_retry'};
    }}};
    assert.equal(await runFix(ctx,'enable_rcon'),outcome==='ready');
    assert.deepEqual(calls, outcome==='cancel'?[]:['enable_rcon','verify_rcon']);
    assert.deepEqual(info, outcome==='ready'?['success']:[]);
    assert.deepEqual(errors, outcome==='offline'?['doctor.result.rcon_retry']:[]);
  }
});
