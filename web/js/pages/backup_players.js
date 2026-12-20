// Empty previews never authorise a write. Account IDs remain visible next to name hints.
import {banner, fill, fmt, jobOf, rt} from './b_common.js';

export function playerRecovery(ctx, {backups, onJob}) {
  const {ui, t, api} = ctx;
  const {h} = ui;
  let active;
  const playable = b => !b.invalid && !b.recovery_only && b.profiles > 0;
  const label = b => [fmt.dateTime(b.ts), b.map, b.note].filter(Boolean).join(' · ');
  const path = b => '/api/backups/' + encodeURIComponent(b.id) + '/players';
  const playerPath = (b, id) => path(b) + '/' + encodeURIComponent(id);

  function open(archive, directId) {
    if (active) return;
    const choices = backups().filter(playable);
    let b = archive || choices[0];
    if (!b) { ui.toast({level:'info', text:t('backups.player.none')}); return; }
    let generation = 0, closed = false, timer, query = '', offset = 0, plan, acknowledged = false, typed = '';
    const body = h('div', {class:'bkm stack gap12', 'aria-live':'polite'});
    const dialog = ui.modal({
      title:t('backups.player.entry'), subtitle:t('backups.player.scope'), icon:'users', size:'wide', body,
      onClose: () => { closed = true; active = null; clearTimeout(timer); },
      actions:[
        {label:t('b.cancel'), variant:'ghost', onClick:() => true},
        {label:t('backups.player.confirm'), icon:'undo', variant:'danger', disabled:true, onClick:submit},
      ],
    });
    active = dialog;
    const confirm = dialog.buttons[1];
    const canSubmit = () => !closed && plan?.token && !plan.blocked && acknowledged && typed === plan.id.slice(-6);
    const sync = () => confirm.setDisabled(!canSubmit());
    const reset = () => {
      clearTimeout(timer);
      generation++;
      plan = null; acknowledged = false; typed = '';
      confirm.setLabel(t('backups.player.confirm'));
      sync();
    };

    async function submit() {
      if (!canSubmit()) return false;
      const selected = plan;
      const result = await api.post(playerPath(b, selected.id) + '/restore',
        {token:selected.token, confirm_id:selected.id, acknowledge:true});
      const job = jobOf(result);
      if (job) onJob(job);
      return true;
    }

    function choose() {
      reset();
      const host = h('div', {class:'stack gap8'});
      const pick = ui.select({value:b.id, ariaLabel:t('backups.player.backup'),
        options:choices.map(row => ({value:row.id, label:label(row)})),
        onChange: id => {
          b = choices.find(row => row.id === id);
          offset = 0;
          clearTimeout(timer);
          search(host);
        }});
      const find = ui.input({type:'search', value:query, maxlength:100, icon:'search',
        placeholder:t('backups.player.search'), ariaLabel:t('backups.player.search'),
        onInput:v => {
          query = v.trim(); offset = 0; generation++;
          clearTimeout(timer);
          fill(host, ui.loading({lines:2}));
          timer = setTimeout(() => search(host), 220);
        }});
      fill(body, ui.field({label:t('backups.player.backup'), input:pick}), find,
        h('p', {class:'hint', text:t('backups.player.nameHint')}), host);
      search(host);
    }

    async function search(host) {
      const current = ++generation;
      fill(host, ui.loading({lines:2}));
      try {
        const response = await api.get(path(b) + '?offset=' + offset + '&q=' + encodeURIComponent(query));
        if (closed || current !== generation) return;
        const {items, total, ignored} = response;
        const navigate = index => {offset = index; search(host);};
        const paging = h('div', {class:'row gap8 wrap'},
          h('strong', {text:t('backups.player.count', {n:total})}),
          offset > 0 ? ui.button({label:t('backups.player.previous'), icon:'chevl', size:'sm',
            onClick:() => navigate(Math.max(0,offset - 50))}) : null,
          offset + items.length < total ? ui.button({label:t('backups.player.next'), iconRight:'chevr', size:'sm',
            onClick:() => navigate(offset + items.length)}) : null);
        const list = h('ul', {class:'bkm-list', tabindex:'0', 'aria-label':t('backups.player.entry')},
          items.map(item => h('li', {class:'bkm-row'},
            h('div', {class:'bkm-id'}, h('strong', {text:item.name || t('backups.player.noName')}),
              h('div', {class:'hint mono', text:item.id})),
            h('div', {class:'bkm-state', text:fmt.bytes(item.size)}),
            ui.button({label:t('backups.player.inspect'), size:'sm', variant:'secondary',
              ariaLabel:t('backups.player.inspectId', {id:item.id}), onClick:() => inspect(item.id)}))));
        fill(host, paging, items.length ? list : h('p', {class:'hint', text:t(query ? 'backups.player.noMatch' : 'backups.player.none')}),
          ignored ? h('p', {class:'hint', text:t('backups.player.ignored', {n:ignored})}) : null);
      } catch (e) {
        if (!closed && current === generation) fill(host, ui.errorState(e, () => search(host)));
      }
    }

    async function inspect(id) {
      reset();
      const current = generation;
      const back = directId ? null : ui.button({label:t('backups.player.back'), icon:'chevl',
        size:'sm', variant:'ghost', onClick:choose});
      const title = h('div', {class:'row gap8 wrap'}, back, h('strong', {text:label(b)}));
      fill(body, title, ui.loading({lines:3}));
      try {
        const report = await api.get(playerPath(b, id) + '/restore-preview');
        if (closed || current !== generation || report.id !== id) return;
        plan = report;
        const removing = report.action === 'remove';
        confirm.setLabel(t(removing ? 'backups.player.remove' : 'backups.player.confirm'));
        const refresh = ui.button({label:t('backups.player.refresh'), size:'sm', icon:'refresh', onClick:() => inspect(id)});
        const stop = report.blocked === 'backup.player.offline' && ctx.actions?.stop
          && ['running','starting'].includes(rt(ctx)?.state) && ui.button({label:t('action.stop'), size:'sm',
            icon:'stop', onClick:() => ctx.actions.stop(ctx.serverId)});
        const identity = ui.dl([
          [t('backups.player.account'), h('strong', {class:'mono', text:report.id})],
          [t('backups.player.lastName'), report.name || t('backups.player.noName')],
          [t('backups.player.change'), t('backups.player.action.' + report.action)],
          [t('backups.player.bytes'), fmt.bytes(report.current_size) + ' → ' + fmt.bytes(report.profile_size)],
          [t('backups.player.tribes'), t('backups.player.tribeCounts',
            {old:report.saved_tribes, now:report.tribes, changed:report.different_tribes})],
          (report.saved_tribe || report.live_tribe) && [t('backups.player.tribeId'),
            (report.live_tribe || '—') + ' → ' + (report.saved_tribe || '—')],
        ]);
        if (report.blocked) {
          fill(body, title, identity, banner(ui, {tone:report.blocked === 'backup.player.same' ? 'info' : 'warn',
            text:t(report.blocked), actions:[stop, refresh]}));
          return;
        }
        const code = ui.input({maxlength:6, autocomplete:'off', spellcheck:false, onInput: v => {
          typed = v.trim().toLowerCase(); sync();
        }});
        fill(body, title, identity,
          banner(ui, {tone:'warn', title:t('backups.player.ownership'),
            text:t('backups.player.limit') + (report.cluster ? ' ' + t('backups.player.cluster') : '')}),
          h('p', {class:'hint', text:t('backups.player.safety')}),
          ui.field({label:t('backups.player.code'), input:code}),
          ui.checkbox({label:t('backups.player.ack'), onChange:v => {acknowledged = v; sync();}}));
      } catch (e) {
        if (!closed && current === generation) fill(body, title, ui.errorState(e, () => inspect(id)));
      }
    }
    if (directId) inspect(directId); else choose();
  }

  return {open, playable, dispose:() => active?.close(false)};
}

export function restoreLog(ctx, entries, backups, onPreview) {
  const {ui, t} = ctx;
  if (!entries?.length) return null;
  const {h} = ui;
  return h('details', {class:'bkm bkm-details'},
    h('summary', {text:t('backups.log.heading', {n:entries.length})}),
    h('ul', {class:'bkm-list', tabindex:'0', 'aria-label':t('backups.log.title')},
      entries.map(row => {
        const previous = backups.find(b => b.id === row.pre_restore_backup && !b.invalid && !b.recovery_only);
        const source = backups.find(b => b.id === row.backup);
        const failed = row.status === 'failed' || row.status === 'interrupted';
        const scope = row.parts.map(part => t('backups.log.' + part)).join(' · ');
        return h('li', {class:'bkm-row'},
          h('div', {class:'bkm-id'}, h('strong', {text:fmt.dateTime(row.time)}),
            h('div', {class:'hint', text:scope + (row.player_id ? ' · …' + row.player_id.slice(-6) : '')}),
            source ? h('div', {class:'hint', text:t('backups.log.source', {date:fmt.dateTime(source.ts)})}) : null),
          h('div', {class:'bkm-state'}, ui.badge(t('backups.log.' + row.status),
            failed ? 'danger' : row.status === 'unconfirmed' ? 'warn' : 'ok')),
          previous && !row.pre_recovery_only ? ui.button({label:t('backups.log.safety'), icon:'undo',
            variant:'secondary', size:'sm', onClick:() => onPreview(previous, row.player_id)})
            : h('div', {class:'hint', text:row.pre_restore_backup ? t('backups.log.missing') : '—'}));
      })));
}

