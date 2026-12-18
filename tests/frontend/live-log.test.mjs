import test from 'node:test';
import assert from 'node:assert/strict';
import {gameRows} from '../../web/js/live-log.js';

test('live game log keeps current session, labels severity and skips sensitive lines', () => {
  const stamp = '[2026.12.18-01.02.03:100][ 22]';
  const lines = ['[2026.12.17-00.01.01:000][0]old', 'old continuation',
    stamp + 'Command Line: hidden', stamp+'ServerPassword=example', stamp+'Server has completed startup and is now advertising for join.',
    stamp+'WARNING: retry', stamp+'Fatal error', stamp+'<b>player</b>'];
  const rows = gameRows(lines, Date.UTC(2026,11,18,1,2,3)/1000);
  assert.deepEqual(rows.map(x=>x.level),['ok','warn','error','info']);
  assert.equal(rows.at(-1).text,'<b>player</b>');
  assert.equal(rows[0].time,Date.UTC(2026,11,18,1,2,3));
});
test('bounded history preserves repeated messages', () => {
  const rows = gameRows(Array(150).fill('Loading'));
  assert.equal(rows.length,100);
  assert.equal(rows[0].text,'Loading');
});

test('dashboard switches sessions, pauses updates and discards stale requests', async t => {
  const {mountLiveLog} = await import('../../web/js/live-log.js');
  const listeners = {};
  const elements = [];
  function h(tag, props, ...children) {
    const node = {tag, props, children, dataset:{}, addEventListener(name,fn){this[name]=fn;},
      replaceChildren(...items){this.children=items;},scrollHeight:500, clientHeight:120,scrollTop:0};
    elements.push(node);
    return node;
  }
  const doc = globalThis.document;
  globalThis.document = {hidden:false, addEventListener(k,f){listeners[k]=f;},removeEventListener(k){delete listeners[k];}};
  const calls = [];
  const timers = [];
  t.mock.method(globalThis,'setTimeout',cb=>timers.push(cb));
  t.mock.method(globalThis,'clearTimeout',()=>{});
  const tick = async()=>{timers.shift()?.();await Promise.resolve();};
  const log = mountLiveLog({appendChild(){}},{ui:{h,button:h,card:h},serverId:'test',t:k=>k,
    api:{get:()=>new Promise(resolve=>calls.push(resolve))}});
  try {
    const box=elements.find(n=>n.props?.role==='log');
    const toggle=elements.find(n=>n.tag==='button');
    log.update({state:'stopped'});
    await tick();
    log.update({state:'starting',pid:123,started_at:Date.UTC(2026,11,18)/1000});
    await tick();
    calls.shift()({lines:['old']}); await Promise.resolve();
    await tick();
    assert.equal(box.children.length,0);
    calls.shift()({lines:['[2026.12.18-01.02.03:100][0]Loading']});
    await Promise.resolve();
    assert.equal(box.children.length,1);
    assert.equal(box.scrollTop,500);
    box.scrollTop=0; box.scroll();
    assert.equal(toggle.textContent,'tail.resume');
    log.event({server_id:'test',type:'log',data:{source:'game'}});
    assert.equal(timers.length,0);
    toggle.click(); await tick();
    calls.shift()({lines:['[2026.12.18-01.02.04:100][1]Ready']});
    await Promise.resolve();
    assert.equal(box.scrollTop,500);
    log.event({server_id:'other',type:'log',data:{source:'game'}});
    assert.equal(timers.length,0);
  } finally {
    log.dispose();
    globalThis.document=doc;
  }
  assert.equal(listeners.visibilitychange,undefined);
});
