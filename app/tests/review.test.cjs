/* Run with node --test app/tests/review.test.cjs. No browser dependencies. */
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');

const source = ['app.js', 'review.js'].map(file =>
  readFileSync(join(__dirname, '../web', file), 'utf8')).join('\n');

for (const change of ['revision', 'analysisId']) {
  test('discard late result after change to ' + change, async () => {
    const context = vm.createContext({
      document: {addEventListener() {}, querySelector() { return {}; }},
    });
    vm.runInContext(source, context);
    const {state, process} = vm.runInContext(`
      busy = toast = drawOverlay = reviewNote = setView = () => {};
      Object.assign(state, {detected: true, sourceId: 'sample:x', analysisId: 'a'});
      ({state, process})
    `, context);
    let finish;
    context.api = () => new Promise(resolve => { finish = resolve; });
    const pending = process();
    if (change === 'revision') state.revision++;
    else state.analysisId = 'b';
    finish({analysis_id: 'a', plan_revision: 1});
    await pending;
    assert.equal(state.result, null);
    assert.equal(state.revision, change === 'revision' ? 2 : 1);
  });
}

test('batch edits revoke only the changed export and keep UI details out of the request', () => {
  const context = vm.createContext({
    document: {addEventListener() {}, querySelector() { return {removeAttribute() {}}; }},
    fetch: async () => ({ok: true, text: async () => '{}'}),
  });
  vm.runInContext(source, context);
  vm.runInContext(readFileSync(join(__dirname, '../web/batch.js'), 'utf8'), context);
  const request = vm.runInContext(`
    renderBatch = drawOverlay = updateHint = reviewNote = setView = toast = () => {};
    batch = ['a', 'b'].map(analysisId => ({
      ...newReview(), analysisId, detected: true, approved: true, title: 'private.jpg',
      result: {export: {sha256: 'digest'}, export_id: 'current', delivery: {mode:'ready'}},
    }));
    state = batch[0];
    state.manual.push({bbox: [1, 2, 3, 4]});
    bumpRevision('edit');
    JSON.stringify(approvedExports());
  `, context);
  assert.deepEqual(JSON.parse(request), [{analysis_id: 'b', revision: 1, sha256: 'digest',
    export_id: 'current', confirmed: true}]);
  assert.equal(vm.runInContext('batch[1].manual.length', context), 0);
});

test('manual gestures stay in the image and resize around the opposite corner', () => {
  const context = vm.createContext({});
  vm.runInContext(readFileSync(join(__dirname, '../web/manual.js'), 'utf8'), context);
  const drag = {start: [20, 30], original: [20, 30, 40, 10]};
  const box = (gesture, end) => Array.from(context.dragBox(gesture, end, 100, 80));
  assert.deepEqual(box(drag, [100, 80]), [60, 70, 40, 10]);
  assert.deepEqual(box({...drag, corner: 'nw'}, [70, 45]), [57, 37, 3, 3]);
  assert.deepEqual(box({...drag, corner: 'se'}, [90, 75]), [20, 30, 80, 50]);
  assert.deepEqual(box({start: [80, 60]}, [15, 25]), [15, 25, 65, 35]);
});

test('undo/redo restores boxes, advances revisions and drops redo after new edits', () => {
  const context = vm.createContext({document: {addEventListener() {}}});
  vm.runInContext(source, context);
  vm.runInContext(readFileSync(join(__dirname, '../web/manual.js'), 'utf8'), context);
  const state = vm.runInContext(`
    state.detected = true;
    drawOverlay = reviewNote = updateHint = () => {};
    editManual([{bbox: [1, 2, 3, 4], method: 'solid'}]);
    editManual([]);
    stepManual(true);
    state
  `, context);
  assert.equal(state.manual.length, 1);
  assert.equal(state.revision, 4);
  context.stepManual(false);
  assert.equal(state.manual.length, 0);
  context.stepManual(true);
  context.editManual([]);
  assert.equal(state.redo.length, 0);
  assert.equal(state.revision, 7);
});

test('blocked QR reviews cannot be approved or sent to the ZIP endpoint', () => {
  const context = vm.createContext({document: {addEventListener() {}}});
  vm.runInContext(source, context);
  vm.runInContext(readFileSync(join(__dirname, '../web/batch.js'), 'utf8'), context);
  const base = {export_id: 'current', delivery: {mode: 'blocked'},
    disposal_state: 'passed', qr_probe_status: 'completed', undecoded_qr: []};
  for (const change of [
    {qr_probe_status: 'failed'}, {qr_probe_status: 'skipped'},
    {undecoded_qr: [[1, 2, 3, 4]]}, {disposal_state: 'failed'},
    {full_recheck: {unplanned: [{kind: 'qr'}]}},
  ]) {
    context.item = {approved: true, result: {...base, ...change}};
    vm.runInContext('batch = [item]', context);
    assert.equal(context.canApprove(context.item.result), false);
    assert.equal(context.approvedExports().length, 0);
  }
  assert.equal(context.canApprove({...base, delivery: null}), false);
  assert.equal(context.canApprove({...base, delivery: {mode:'confirm'}, disposal_state: 'pending'}), true);
  assert.equal(context.canApprove({...base, delivery: {mode:'ready'}, disposal_state: 'not_applicable'}), true);
});

test('cleanup stays on page and retries only outstanding records', async () => {
  const elements = {};
  let redirects = 0;
  const calls = [];
  const context = vm.createContext({
    document: {addEventListener() {}, querySelector(id) { return elements[id] ??= {focus() {}}; }},
    location: {replace() { redirects++; }}, confirm: () => true,
  });
  vm.runInContext(source, context);
  vm.runInContext(readFileSync(join(__dirname, '../web/batch.js'), 'utf8'), context);
  vm.runInContext("busy = on => {state.working = on}; batch = ['a','b','c'].map(analysisId => ({analysisId}));", context);
  context.api = async (_, options) => {
    calls.push(JSON.parse(options.body).analysis_id);
    if (calls.length === 2) return {cleared: false};
    if (calls.length === 3) throw new Error('lost response');
    if (calls.length === 5) return {cleared: false, already_cleared: true};
    return {cleared: true};
  };
  await context.endBatch();
  assert.equal(redirects, 0);
  assert.equal(elements['#cleanupRetry'].hidden, false);
  assert.equal(elements['#retryCleanup'].disabled, false);
  await elements['#retryCleanup'].onclick();
  assert.deepEqual(calls, ['a', 'b', 'c', 'b', 'c']);
  assert.equal(redirects, 1);
});

function reviewContext({realDownload = false} = {}) {
  const elements = {};
  const calls = [];
  const context = vm.createContext({
    document: {addEventListener() {}, querySelector(id) {
      return elements[id] ??= {focus() {}, removeAttribute() {}};
    }},
    confirm: () => false,
  });
  vm.runInContext(source, context);
  vm.runInContext(readFileSync(join(__dirname, '../web/batch.js'), 'utf8'), context);
  const item = vm.runInContext(`
    busy = on => {state.working = on};
    renderBatch = setView = toast = () => {};
    state.analysisId = 'one';
    state.result = {
      analysis_id: 'one', export_id: 'old', export: {sha256: 'hash', name: 'copy.jpg'},
      delivery: {mode: 'confirm', reasons: ['review']},
    };
    state;
  `, context);
  if (!realDownload) context.downloadFile = async (route, name, body) => calls.push([route, body]);
  context.api = async (route, options) => calls.push([route, JSON.parse(options.body)]);
  return {context, item, calls, elements};
}

test('cancelled confirmation blocks saving, opening and batch selection', async () => {
  const {context, item, calls} = reviewContext();
  await context.deliver(item.result, 'image');
  await context.deliver(item.result, 'folder');
  context.toggleApproval();
  assert.equal(item.approved, false);
  assert.equal(calls.length, 0);
  context.confirm = () => true;
  await context.deliver(item.result, 'image');
  await context.deliver(item.result, 'folder');
  context.toggleApproval();
  assert.equal(item.approved, true);
  assert.deepEqual(calls.map(([route]) => route), ['/api/download', '/api/reveal']);
  for (const [, body] of calls) {
    assert.deepEqual(JSON.parse(JSON.stringify(body)), {
      analysis_id: 'one', revision: 1, sha256: 'hash', export_id: 'old', confirmed: true,
    });
  }
});

test('editing revokes the exact result and ignores late clicks from its buttons', async () => {
  const {context, item, calls, elements} = reviewContext();
  const old = item.result;
  context.confirm = () => true;
  context.invalidateResult('change');
  item.result = {...old, export_id: 'new'};
  await context.deliver(old, 'image');
  await context.deliver(old, 'json');
  assert.deepEqual(calls, [['/api/revoke', {analysis_id: 'one', export_id: 'old'}]]);
  assert.equal(elements['#report'].hidden, true);
  assert.equal(elements['#tabs'].hidden, true);
});

test('restoring a blocked result only exposes diagnostic reports', async () => {
  const {context, item, elements, calls} = reviewContext();
  Object.assign(item.result, {
    checks: [], decisions: {}, reports: {json: '/versioned'}, disposal_state: 'failed',
    delivery: {mode: 'blocked', reasons: ['check']}, output_url: '/invalid',
  });
  context.renderReport(item.result);
  context.presentOutput(item.result);
  for (const id of ['#tabs', '#dlImage', '#btnReveal']) assert.equal(elements[id].hidden, true);
  assert.equal(elements['#reportActions'].hidden, false);
  await elements['#dlImage'].onclick();
  await elements['#dlJson'].onclick();
  assert.deepEqual(calls.map(c => c[0]), ['/versioned']);
});

test('replacing an image stops on cancellation or failed cleanup', async () => {
  const {context, calls, elements} = reviewContext();
  assert.equal(await context.releaseCurrent(), false);
  assert.deepEqual(calls, []);
  context.confirm = () => true;
  context.api = async () => ({cleared: false});
  assert.equal(await context.releaseCurrent(), false);
  assert.equal(elements['#cleanupRetry'].hidden, false);
  assert.equal(elements.main.hidden, true);
  context.api = async () => ({cleared: false, already_cleared: false, unknown: true});
  assert.equal(await context.releaseCurrent(), false);
  context.api = async () => ({already_cleared: true});
  assert.equal(await context.releaseCurrent(), true);
});

test('metadata comparison distinguishes absence, unknown and verified output', () => {
  const {context} = reviewContext();
  const rows = [{id: 'gps', label: '位置坐标', risk: 3}, {id: 'author', label: '作者或版权'}];
  assert.match(context.metadataNote(rows), /位置坐标、作者或版权/);
  assert.match(context.metadataNote([]), /未检出所列/);
  assert.match(context.metadataNote(null), /缺失/);
  for (const output of [null, undefined, ['unexpected']]) {
    const html = context.metadataComparison({status: 'verified', source: rows, output});
    assert.match(html, /未核验/);
    assert.doesNotMatch(html, /副本经 ExifTool/);
  }
  const html = context.metadataComparison({source: rows, output: [], status: 'verified'});
  assert.equal((html.match(/<td>未检出/g) || []).length, 2);
  assert.match(html, /位置坐标 · 风险 3/);
  assert.doesNotMatch(html, /作者或版权 · 风险/);
  assert.match(html, /副本经 ExifTool/);
});

test('checklist marks stay local to each photo and independent of export approval', () => {
  const {context, item, elements} = reviewContext();
  const list = [];
  elements['#manualChecklist'] = {
    replaceChildren() { list.length = 0; }, appendChild(row) { list.push(row); },
  };
  context.document.createElement = () => ({append(input, text) { Object.assign(this, {input, text}); }});
  const other = context.newReview();
  context.renderChecklist();
  assert.equal(list.length, 6);
  const request = JSON.stringify(context.exportRequest(item));
  list[0].input.checked = true;
  list[0].input.onchange();
  assert.equal(item.inspected.size, 1);
  assert.equal(item.approved, false);
  assert.equal(JSON.stringify(context.exportRequest(item)), request);
  assert.equal(item.revision, 1);
  context.other = other;
  context.first = item;
  vm.runInContext('state = other; renderChecklist()', context);
  assert.equal(list.some(row => row.input.checked), false);
  vm.runInContext('state = first; renderChecklist()', context);
  assert.equal(list[0].input.checked, true);
  assert.match(elements['#manualProgress'].textContent, /1 \/ 6/);
});

test('evidence labels describe only the detector actually used', () => {
  const {context} = reviewContext();
  assert.match(context.evidenceLabel({evidence:'face_box'}), /仅定位/);
  assert.match(context.evidenceLabel({evidence:'ocr_rule', subtype:'phone'}), /手机号格式/);
  assert.match(context.evidenceLabel({evidence:'qr_payload', decodable:false}), /码区定位/);
  assert.equal(context.evidenceLabel({evidence:'unknown'}), '');
});

test('weak fields start retained and carry an explanation without their contents', () => {
  const {context} = reviewContext();
  const fields = [{id: 'a', needs_review: true, basis: 'checksum', field_label: '银行卡号'},
    {id: 'b', basis: 'label'}, {id: 'c', subtype: 'phone'}];
  const selected = context.initialSelection(fields);
  assert.deepEqual([...selected], ['b', 'c']);
  assert.match(context.fieldNotes(fields, selected).join(''), /1 项待判断/);
  assert.match(context.evidenceLabel(fields[0]), /校验位/);
  assert.equal(context.subtypeLabel(fields[0]), '银行卡号');
  selected.add('a');
  assert.equal(context.fieldNotes(fields, selected).length, 0);
});

test('barcode reminder tracks which printed copy was left visible', () => {
  const {context} = reviewContext();
  const pair = [{id:'a', subtype:'qr_code', bbox:[10, 10, 200, 50]},
    {id:'b', subtype:'barcode_text', bbox:[50, 70, 120, 20]},
    {id:'c', subtype:'qr_code', bbox:[310, 10, 200, 50]}];
  for (const side of ['a','b']) {
    assert.match(context.fieldNotes(pair, new Set([side])).join(''), /只遮盖了一处/);
  }
  assert.doesNotMatch(context.fieldNotes(pair, new Set(['a','b'])).join(''), /只遮盖了一处/);
  assert.match(context.evidenceLabel({subtype:'qr_code', decodable:false}), /未能解码/);
});

test('ambiguous passwords prompt a boundary check even after selection', () => {
  const {context} = reviewContext();
  const item = {id:'p', subtype:'password', needs_review:true, basis:'label'};
  const initial = context.initialSelection([item]);
  assert.equal(initial.size, 0);
  for (const chosen of [initial, new Set(['p'])]) {
    assert.match(context.fieldNotes([item], chosen).join(''), /首尾字符/);
  }
  assert.match(context.evidenceLabel(item), /密码边界/);
});

test('travel references and codes are independent and mixed choices are visible', () => {
  const {context} = reviewContext();
  const rows = [{id:'one', subtype:'ticket_number'}, {id:'two', subtype:'ticket_number'},
    {id:'three', subtype:'booking_ref'}, {id:'four', kind:'qr', subtype:'qr_link'}];
  const selection = context.initialSelection(rows);
  assert.doesNotMatch(context.fieldNotes(rows, selection).join(''), /仍保留/);
  for (const id of ['one', 'three', 'four']) {
    selection.delete(id);
    assert.match(context.fieldNotes(rows, selection).join(''), /仍保留/);
    selection.add(id);
  }
  assert.equal(context.isExtendedField({contract_version:'photocheck/v4.2'}), true);
  assert.equal(context.isExtendedField({contract_version:'photocheck/v4.1'}), true);
  assert.equal(context.isExtendedField({contract_version:'photocheck/v4'}), false);
  assert.match(context.evidenceLabel({subtype:'license_plate',basis:'format'}), /车牌/);
});

test('contact context stays optional with specific evidence', () => {
  const {context} = reviewContext();
  const items = ['contact_name', 'postal_address', 'tracking'].map((subtype, id) =>
    ({id, subtype, basis:'format', needs_review:true, evidence:'ocr_rule'}));
  assert.equal(context.initialSelection(items).size, 0);
  assert.match(context.evidenceLabel(items[0]), /靠近手机号/);
  assert.match(context.evidenceLabel(items[1]), /地址/);
  assert.match(context.evidenceLabel(items[2]), /同页编号/);
});

test('care form repeats need review and never toggle the labelled copies or code', () => {
  const {context} = reviewContext();
  const items = [
    {id:'a', subtype:'policy_number'}, {id:'b', subtype:'policy_number'},
    {id:'c', subtype:'policy_number', basis:'repeat', needs_review:true},
    {id:'d', kind:'qr', subtype:'qr_code'}, {id:'e', subtype:'insured_name'}
  ];
  const selection = context.initialSelection(items);
  assert.deepEqual([...selection], ['a', 'b', 'd', 'e']);
  assert.match(context.fieldNotes(items, selection).join(''), /重复信息/);
  assert.match(context.evidenceLabel(items[2]), /同页编号/);
  selection.add('c');
  const notes = context.fieldNotes(items, selection).join('');
  assert.doesNotMatch(notes, /仍保留/);
  assert.match(notes, /签名和印章/);
  selection.delete('d');
  assert.match(context.fieldNotes(items, selection).join(''), /码区/);
  assert.equal(context.isExtendedField({contract_version:'photocheck/v4.3'}), true);
  assert.doesNotMatch(context.fieldNotes([{subtype:'phone'}], new Set()).join(''), /签名和印章/);
});

function batchContext() {
  const env = reviewContext({realDownload: true});
  env.rows = vm.runInContext(`
    resetView = drawOverlay = reviewNote = updateHint = () => {};
    batch = ['a','b','c'].map(id => ({
      ...newReview(), file: {name:id}, analysisId:id, detected:true, approved:id !== 'a',
      manual:[{bbox:[2,3,4,5]}],
      result:{...state.result, analysis_id:id, export_id:'export-' + id},
    }));
    state = batch[1];
    batch
  `, env.context);
  return env;
}

test('ZIP failure uses selected order, keeps manual work and leaves other approvals intact', async () => {
  const {context, rows, calls} = batchContext();
  context.fetch = async () => ({ok:false, json:async () => ({item_index:1, recovery:'regenerate'})});
  await context.downloadBatch();
  assert.equal(context.batchStatus(rows[2]), '需重新生成');
  assert.equal(rows[2].result, null);
  assert.equal(rows[2].manual.length, 1);
  assert.equal(rows[0].result.export_id, 'export-a');
  assert.deepEqual(calls, [['/api/revoke', {analysis_id:'c', export_id:'export-c'}]]);
  assert.equal(context.approvedExports().length, 1);
  assert.equal(context.approvedExports()[0].analysis_id, 'b');
  assert.equal(rows[1].working, false);
});

test('current copy becomes unavailable after a failed verification', async () => {
  const {context, rows, elements} = batchContext();
  context.fetch = async () => ({ok:false, json:async () => ({item_index:0, recovery:'regenerate'})});
  await context.downloadBatch();
  assert.equal(rows[1].approved, false);
  assert.equal(rows[1].detected, true);
  assert.equal(elements['#report'].hidden, true);
  assert.equal(elements['#tabs'].hidden, true);
  assert.equal(context.approvedExports()[0].analysis_id, 'c');
});

test('retryable errors and late responses do not revoke newer approvals', async () => {
  const {context, rows, calls} = batchContext();
  context.fetch = async () => ({ok:false, json:async () => ({error:'busy'})});
  await context.downloadBatch();
  context.fetch = async () => {
    rows[1].result = {...rows[1].result, export_id:'new'};
    return {ok:false, json:async () => ({item_index:0, recovery:'redetect'})};
  };
  await context.downloadBatch();
  assert.equal(context.approvedExports().length, 2);
  assert.equal(rows[1].result.export_id, 'new');
  assert.equal(calls.length, 0);
});

test('redetect only after explicit consent and confirmed cleanup, never reuse decisions', async () => {
  const {context, rows} = batchContext();
  const file = rows[1].file;
  let uploads = 0;
  context.detect = async f => { assert.equal(f, file); uploads++; };
  context.fetch = async () => ({ok:false, json:async () => ({item_index:0, recovery:'redetect'})});
  await context.downloadBatch();
  assert.equal(context.batchStatus(rows[1]), '点击重新检测');
  await context.openReview(rows[1]);
  assert.equal(uploads, 0);
  context.confirm = () => true;
  context.api = async () => ({cleared:false});
  await context.openReview(rows[1]);
  assert.equal(uploads, 0);
  assert.equal(rows[1].analysisId, 'b');
  assert.equal(rows[1].manual.length, 1);
  context.api = async () => ({already_cleared:true});
  await context.openReview(rows[1]);
  assert.equal(uploads, 1);
  assert.equal(rows[1].manual.length, 0);
  assert.equal(rows[1].analysisId, null);
  assert.equal(rows[1].approved, false);
  assert.equal(rows[2].approved, true);
});

test('single redetect distinguishes an unknown record from failed cleanup', async () => {
  const {context, item} = reviewContext();
  const file = {};
  item.file = file;
  item.manual.push({bbox:[10, 10, 20, 20]});
  item.selected.add('old');
  context.resetView = () => {};
  context.markForRecovery(item, 'redetect');
  let uploads = 0;
  context.detect = async f => { assert.equal(f, file); uploads++; };
  const prompts = [];
  context.confirm = message => { prompts.push(message); return true; };
  for (const response of [{cleared:false}, {cleared:false, already_cleared:false}, {}]) {
    context.api = async () => response;
    await context.openReview(item);
    assert.equal(uploads, 0);
  }
  assert.equal(prompts.length, 3);
  context.api = async () => ({cleared:false, already_cleared:false, unknown:true});
  prompts.length = 0;
  context.confirm = message => { prompts.push(message); return prompts.length === 1; };
  await context.openReview(item);
  assert.equal(prompts.length, 2);
  assert.match(prompts[1], /无法确认/);
  assert.equal(uploads, 0);
  assert.equal(item.working, false);
  assert.equal(item.manual.length, 1);
  assert.equal(item.selected.size, 1);
  assert.equal(item.analysisId, 'one');
  context.confirm = () => true;
  await context.openReview(item);
  const fresh = vm.runInContext('state', context);
  assert.equal(uploads, 1);
  assert.equal(fresh.selected.size, 0);
  assert.equal(fresh.manual.length, 0);
  assert.equal(fresh.analysisId, null);
  assert.equal(fresh.approved, false);
});

test('comparison loads on demand and preserves the slider when opened again', () => {
  let loads = 0;
  const image = {getAttribute() { return this.src; }};
  const context = vm.createContext({document: {
    addEventListener() {}, querySelectorAll() {return [];},
    querySelector(id) {return id === '#cmpAfter' ? image : {};},
  }});
  vm.runInContext(source, context);
  vm.runInContext(readFileSync(join(__dirname, '../web/batch.js'), 'utf8'), context);
  context.showCompare = url => { image.src = url; loads++; };
  vm.runInContext(`
    updateManualTools = showAfter = () => {};
    state.result = {export_id:'x',delivery:{mode:'ready'},output_url:'/first'};
    presentOutput(state.result)
  `, context);
  assert.equal(loads, 0);
  context.setView('compare');
  context.setView('after');
  context.setView('compare');
  assert.equal(loads, 1);
  vm.runInContext("state.result.output_url = '/second'", context);
  context.setView('compare');
  assert.equal(loads, 2);
  assert.equal(image.src, '/second');
});

function manualContext() {
  const {context, item, calls, elements} = reviewContext();
  vm.runInContext(readFileSync(join(__dirname, '../web/manual.js'), 'utf8'), context);
  vm.runInContext(`
    drawOverlay = reviewNote = updateHint = () => {};
    Object.assign(state, {detected:true, manualMode:true, approved:true, width:100, height:80});
    batch = [state];
  `, context);
  elements['#viewport'] = {focus() {}, getBoundingClientRect: () => ({left:0, top:0, right:100, bottom:80})};
  elements['#wrap'] = {getBoundingClientRect: () => ({left:0, top:0, width:100, height:80})};
  for (const index of [0, 1]) elements['#overlay rect[data-box="' + index + '"]'] = {scrollIntoView() {}};
  return {context, item, calls, elements};
}

test('keyboard box starts within the visible image and keeps the original 3px minimum', () => {
  const {context} = manualContext();
  const canvas = {left:-300, top:-240, width:400, height:320};
  const view = {left:0, top:0, right:100, bottom:80};
  const [x, y, w, h] = context.centerBox(100, 80, canvas, view);
  assert.ok(x >= 75 && y >= 60 && x + w <= 100 && y + h <= 80);
  assert.ok(w >= 3 && h >= 3);
  assert.equal(context.centerBox(2, 80, canvas, view), null);
});

test('keyboard edits revoke approval once, respect bounds and share undo with pointer edits', () => {
  const {context, item, calls} = manualContext();
  context.addCenterBox();
  assert.equal(item.manual[0].method, 'solid');
  assert.equal(item.approved, false);
  assert.equal(item.result, null);
  const first = Array.from(item.manual[0].bbox);
  const key = (key, opts = {}) => context.boxKey({key, preventDefault() {}, ...opts});
  key('ArrowLeft');
  assert.equal(item.manual[0].bbox[0], first[0] - 1);
  key('ArrowDown', {shiftKey:true});
  assert.equal(item.manual[0].bbox[3], first[3] + 1);
  context.stepManual(true);
  assert.equal(item.manual[0].bbox[3], first[3]);
  assert.equal(item.activeBox, 0);
  context.addCenterBox();
  key('PageUp');
  assert.equal(item.activeBox, 0);
  key('PageDown');
  assert.equal(item.activeBox, 1);
  for (let i=0; i<12; i++) key('ArrowLeft', {ctrlKey:true});
  assert.equal(item.manual[1].bbox[0], 0);
  const revision = item.revision;
  key('ArrowLeft');
  assert.equal(item.revision, revision);
  assert.deepEqual(calls, [['/api/revoke', {analysis_id:'one', export_id:'old'}]]);
});

test('a held arrow is one undo step and redo restores the exact selected box', () => {
  const {context, item} = manualContext();
  context.addCenterBox();
  context.addCenterBox();
  const before = item.manual;
  const history = item.undo.length;
  for (let i=0; i<5; i++) {
    context.boxKey({key:'ArrowRight', repeat:i > 0, preventDefault() {}});
  }
  assert.equal(item.undo.length, history + 1);
  assert.equal(item.manual[1].bbox[0], before[1].bbox[0] + 5);
  context.stepManual(true);
  assert.equal(item.manual, before);
  assert.equal(item.activeBox, 1);
  context.stepManual(false);
  assert.equal(item.activeBox, 1);
  assert.equal(item.manual[0], before[0]);
  assert.equal(item.approved, false);
});

test('hidden or busy canvas never intercepts arrows or edits another review', () => {
  const {context, item} = manualContext();
  for (const disabled of [{working:true}, {manualMode:false}, {view:'after'}, {detected:false}]) {
    Object.assign(item, {manualMode:true, working:false, view:'detect', detected:true}, disabled);
    context.addCenterBox();
    context.boxKey({key:'ArrowLeft', preventDefault() { assert.fail(); }});
    assert.equal(item.manual.length, 0);
    assert.equal(item.revision, 1);
  }
});

test('navigation warning covers unfinished work but never follows successful cleanup', async () => {
  const {context, item} = reviewContext();
  let prompts = 0;
  const leave = () => context.warnBeforeLeave({preventDefault() { prompts++; }});
  item.result = null;
  leave();
  assert.equal(prompts, 0);
  vm.runInContext('batch = [state]', context);
  leave();
  assert.equal(prompts, 1);
  context.location = {replace() {}};
  context.api = async () => ({cleared:true});
  await context.clearReviews(['one']);
  leave();
  assert.equal(prompts, 1);
});

test('transparent backdrop is view-only and resets when moving to another photo', () => {
  const {context, item, elements} = reviewContext();
  const classes = new Set();
  elements['.stage'] = {classList: {toggle(name, active) {
    if (active) classes.add(name); else classes.delete(name);
  }}};
  const before = JSON.stringify(context.exportRequest(item));
  context.setBackdrop(true, true);
  assert.equal(elements['#backdropTool'].hidden, false);
  assert.equal(elements['#darkBackdrop'].checked, true);
  assert.deepEqual([...classes], ['transparent', 'dark']);
  context.setBackdrop(true);
  assert.equal(elements['#darkBackdrop'].checked, false);
  assert.deepEqual([...classes], ['transparent']);
  context.setBackdrop(false);
  assert.equal(elements['#backdropTool'].hidden, true);
  assert.equal(classes.size, 0);
  assert.equal(JSON.stringify(context.exportRequest(item)), before);
});

test('review filters keep original positions and do not change decisions', () => {
  const {context, item} = reviewContext();
  item.detections = [
    {id:'a'}, {id:'b', needs_review:true}, {id:'c'}, {id:'d', needs_review:true},
  ];
  item.selected = new Set(['a', 'd']);
  const groups = context.reviewGroups(item);
  assert.deepEqual([...groups.all], [0, 1, 2, 3]);
  assert.deepEqual([...groups.pending], [1, 3]);
  assert.deepEqual([...groups.keep], [1, 2]);
  assert.equal(context.stepIndex(groups.pending, -1, -1), 3);
  assert.equal(context.stepIndex(groups.pending, 3, 1), 1);
  assert.equal(context.stepIndex(groups.keep, 1, -1), 2);
  assert.equal(context.stepIndex([], -1, 1), -1);
  assert.equal(item.revision, 1);
  assert.deepEqual([...item.selected], ['a', 'd']);
});

test('locate actionable recheck regions without echoing labels from the report', () => {
  const {context, item} = reviewContext();
  Object.assign(item.result, {
    undecoded_qr:[[10, 20, 30, 40]],
    qr_text_candidates:[[10, 20, 30, 40], [50, 60, 70, 80]],
    full_recheck:{unplanned:[{kind:'text', subtype:'phone', field_label:'unused', bbox:[1, 2, 3, 4]}, {subtype:'phone'}]},
    plan_regions:[{id:'a', bbox:[2, 3, 4, 5]}, {id:'b', bbox:[1, 2, 5, 6]}],
    checks:[{region_id:'b', status:'passed'}, {region_id:'a', status:'failed'},
            {region_id:'missing', status:'failed'}],
  });
  const issues = context.recheckRegions(item.result);
  assert.deepEqual(Array.from(issues, x => x.label),
    ['疑似二维码', '重扫发现 · 文字', '区域复检未通过', '请核对码区']);
  assert.deepEqual(issues[2].bbox, [2, 3, 4, 5]);
  assert.equal(context.recheckRegions(null).length, 0);
  assert.equal(context.recheckRegions({undecoded_qr:[[0, 0, NaN, 9], [0, 2, 0, 8]]}).length, 0);
});

test('recheck navigation cannot carry stale locations to the next export', () => {
  const {context, item} = reviewContext();
  item.scope = 'issues';
  item.focusIndex = 1;
  item.approved = true;
  context.invalidateResult(null);
  assert.equal(item.scope, 'all');
  assert.equal(item.focusIndex, -1);
  assert.equal(item.approved, false);
  item.scope = 'pending';
  item.focusIndex = 2;
  context.clearIssueFocus(item);
  assert.equal(item.focusIndex, 2);
});

test('comparison divider stays inside the visible portion at any zoom', () => {
  const {context} = reviewContext();
  for (const [visible, total] of [[300, 1200], [800, 1600], [700, 700]]) {
    for (const scroll of [0, (total - visible) / 2, total - visible]) {
      for (const percent of [0, 15, 50, 100]) {
        const split = context.visibleSplit(percent, scroll, visible, total);
        assert.ok(Math.abs(total * split / 100 - scroll - visible * percent / 100) < 1e-7);
      }
    }
  }
  assert.equal(context.visibleSplit(40, 0, 700, 350), 40);
});

test('next unapproved skips the current image, wraps, and never changes ZIP order', () => {
  const {context, rows} = batchContext();
  assert.equal(context.nextUnapproved(rows, rows[0]), null);
  assert.equal(context.nextUnapproved(rows, rows[2]), rows[0]);
  rows[1].approved = false;
  assert.equal(context.nextUnapproved(rows, rows[0]), rows[1]);
  assert.equal(context.nextUnapproved(rows, rows[1]), rows[0]);
  assert.equal(context.approvedExports().length, 1);
  assert.equal(context.approvedExports()[0].analysis_id, 'c');
});

test('only recovery for the current failed single download can revoke its approval', async () => {
  const {context, item} = reviewContext();
  context.confirm = () => true;
  let count = 0;
  context.markForRecovery = row => {
    assert.equal(row, item);
    count++;
  };
  context.downloadFile = async () => { throw new Error('try again'); };
  await context.deliver(item.result, 'image');
  assert.equal(count, 0);
  const stale = Object.assign(new Error('expired'), {recovery:'regenerate'});
  context.downloadFile = async () => {
    item.result = {...item.result, export_id:'fresh'};
    throw stale;
  };
  await context.deliver(item.result, 'image');
  assert.equal(count, 0);
  context.downloadFile = async () => { throw stale; };
  await context.deliver(item.result, 'image');
  assert.equal(count, 1);
});
