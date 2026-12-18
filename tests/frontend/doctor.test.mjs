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
