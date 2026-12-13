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
    document: {addEventListener() {}, querySelector() { return {}; }},
  });
  vm.runInContext(source, context);
  vm.runInContext(readFileSync(join(__dirname, '../web/batch.js'), 'utf8'), context);
  const request = vm.runInContext(`
    renderBatch = drawOverlay = updateHint = reviewNote = setView = toast = () => {};
    batch = ['a', 'b'].map(analysisId => ({
      ...newReview(), analysisId, detected: true, approved: true, title: 'private.jpg',
      result: {export: {sha256: 'digest'}},
    }));
    state = batch[0];
    state.manual.push({bbox: [1, 2, 3, 4]});
    bumpRevision('edit');
    JSON.stringify(approvedExports());
  `, context);
  assert.deepEqual(JSON.parse(request), [{analysis_id: 'b', revision: 1, sha256: 'digest'}]);
  assert.equal(vm.runInContext('batch[1].manual.length', context), 0);
});
