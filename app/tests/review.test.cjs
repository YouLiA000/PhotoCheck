/* Run with node --test app/tests/review.test.cjs. No browser dependencies. */
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');

const source = readFileSync(join(__dirname, '../web/app.js'), 'utf8');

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

function reviewContext() {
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
  context.downloadFile = async (route, name, body) => calls.push([route, body]);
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
