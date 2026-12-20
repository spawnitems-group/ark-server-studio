// Compare in memory only. INIs can contain passwords, never use web storage or logs.
export const normalIni = text => String(text ?? '').replace(/\r\n?/g, '\n');

async function resolveConflicts(ctx, plan, draft, current) {
  const {ui, t} = ctx;
  const {h} = ui;
  const choices = {};
  const ours = draft.split('\n'), disk = current.split('\n');
  const controls = plan.conflicts.map(({line, disk_line, key}) => {
    const title = t('iniReview.key', {key, line});
    const select = h('select', {class:'input', 'aria-label':title},
      h('option', {value:''}, t('iniReview.choose')),
      h('option', {value:'disk'}, t('iniReview.disk')),
      h('option', {value:'draft'}, t('iniReview.draft')));
    select.addEventListener('change', () => { choices[line] = select.value; });
    // Show exact lines only on request, and only as text.
    const details = h('details', {class:'ini-review-lines'}, h('summary', null, t('iniReview.show')));
    details.addEventListener('toggle', () => {
      if (details.open && details.children.length === 1) {
        details.append(h('small', null, t('iniReview.disk')), h('pre', null, disk[disk_line - 1]),
          h('small', null, t('iniReview.draft')), h('pre', null, ours[line - 1]));
      }
    });
    return h('div', {class:'stack gap8'}, h('b', null, title), select, details);
  });
  const ok = await ui.confirm({title:t('iniReview.conflicts'), risk:'medium', confirmLabel:t('iniReview.review'),
    body:h('div', {class:'stack gap16'}, h('p', null, t('iniReview.explain')), controls)});
  if (!ok) return null;
  if (plan.conflicts.some(c => !choices[c.line])) {
    ui.toast({level:'warn', text:t('iniReview.incomplete')});
    return null;
  }
  return choices;
}

function manualMerge(ctx, current, draft) {
  const {ui, t} = ctx;
  const {h} = ui;
  return new Promise(resolve => {
    const pane = (value, label, readOnly) => {
      const area = h('textarea', {class:'input', spellcheck:'false', wrap:'off', 'aria-label':label});
      area.value = value;
      area.readOnly = readOnly;
      return area;
    };
    const source = pane(draft, t('iniReview.draft'), true);
    const target = pane(current, t('iniReview.target'), false);
    ui.modal({title:t('iniReview.complex'), size:'xwide', body:h('div', {class:'stack gap12'},
      h('p', null, t('iniReview.manual')), h('div', {class:'ini-review-panes'},
        h('label', null, t('iniReview.draft'), source), h('label', null, t('iniReview.target'), target))),
      actions:[{label:t('common.cancel'), variant:'ghost', value:false},
        {label:t('iniReview.review'), variant:'primary', onClick:() => {
          if (target.value === current) { ui.toast({level:'info', text:t('iniReview.unchanged')}); return false; }
          return true;
        }}], onClose:accepted => resolve(accepted ? target.value : null)});
  });
}

export async function reviewIni(ctx, url, base, draft, keep, target) {
  const {api, t, ui} = ctx;
  const request = {base, text:draft, target};
  const inspect = () => api.put(url, {...request, dry_run:true});
  let plan = await inspect();
  if (plan.manual || plan.conflicts?.length) {
    const fresh = await api.get(url);
    const current = normalIni(fresh.text);
    if (fresh.revision !== plan.revision) throw new Error(t('settings.error.ini_changed'));
    request.revision = plan.revision;
    if (plan.manual) {
      const updated = await manualMerge(ctx, current, draft);
      if (updated === null) return false;
      request.base = current;
      request.text = updated;
      keep(current, updated);
    } else {
      request.choices = await resolveConflicts(ctx, plan, draft, current);
      if (!request.choices) return false;
    }
    plan = await inspect();
  }
  if (!plan?.ok || !plan.revision) throw new Error(t('settings.error.ini_changed'));
  const paragraphs = [t('settings.ini.confirm_body')];
  if (plan.external) paragraphs.push(t('iniReview.merged', {n:plan.merged}));
  if (plan.warnings?.length) paragraphs.push(...plan.warnings.slice(0, 4).map(x => x.text || x.key));
  if (!await ui.confirm({title:t('settings.ini.confirm_title'), risk:'medium', confirmLabel:t('settings.ini.save'),
    body:ui.h('div', {class:'stack gap12'}, paragraphs.map(p => ui.h('p', null, p))) })) return false;
  const saved = await api.put(url, {...request, revision:plan.revision});
  if (!saved?.saved) throw new Error(t('settings.error.ini_changed'));
  return true;
}
