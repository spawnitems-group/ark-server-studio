import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {guidePanel, inviteMessage, joinGuide} from '../../web/js/join.js';

for (const lang of ['en', 'de']) {
  const strings = JSON.parse(readFileSync(new URL('../../web/i18n/' + lang + '/core.json', import.meta.url)));
  const t = (key, params = {}) => strings[key].replaceAll('{name}', () => params.name);
  const sv = {session_name:'Spielwelt 🦖', name:'internal', server_password_set:true, server_password:'',
    admin_password:'private-admin', public_ip:'203.0.113.8', ports:{rcon:33102}};
  test(lang + ' protected invitation uses the public flag, no secrets or direct connect', () => {
    const text = inviteMessage(sv,t);
    assert.match(text,/Show Player Servers/);
    assert.match(text,/Show Password Protected Servers/);
    assert.match(text,/Spielwelt 🦖/);
    assert.equal(text.split('\n').length,5);
    assert.doesNotMatch(text,/internal|private-admin|203\.0|33102|open /);
    assert.equal(inviteMessage({...sv,server_password:'private-game'},t),text);
    const panel = JSON.stringify(guidePanel(sv,t,(...args)=>args));
    for (const step of joinGuide(sv,t).steps) assert.ok(panel.includes(step));
    assert.match(panel,/open/);
    assert.doesNotMatch(panel,/private-admin/);
  });
  test(lang + ' open invitation updates with name and password state', () => {
    const open = {...sv,session_name:'',server_password_set:false};
    const text = inviteMessage(open,t);
    assert.match(text,/internal/);
    assert.match(text,/Show Player Servers/);
    assert.doesNotMatch(text,/Show Password Protected Servers|Spielwelt/);
    assert.equal(joinGuide(open,t).steps.length,3);
    assert.match(inviteMessage({name:'Test'},t),/Show Password Protected Servers/);
  });
}
