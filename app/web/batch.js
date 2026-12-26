'use strict';

// Keep File objects in this tab only. Open one image at a time so the local
// detector never races the export or sends unvisited files to the server.
async function openReview(item) {
  if (state.working || !batch.includes(item)) return;
  if (item.recovery === 'redetect') {
    if (!confirm('检测记录已过期。重新检测这张图片会重置它的勾选和补框，是否继续？')) return;
    busy(true, '正在清理旧记录…');
    try {
      if (!await clearOne(item.analysisId)) throw new Error('旧记录未清除，请关闭占用文件的程序再重试');
    } catch (err) {
      toast(err.message, true);
      return;
    } finally {
      busy(false);
    }
    const fresh = {...newReview(), file: item.file, title: item.file.name};
    batch[batch.indexOf(item)] = fresh;
    item = fresh;
  }
  state = item;
  resetView();
  renderBatch();
  if (state.detected) {
    presentReview();
    $('#stageTitle').focus();
  } else {
    await detect(item.file);
    renderBatch();
    if (item.error) focusBatchRow(item);
  }
}

function canApprove(rep) {
  return !!rep?.export_id && ['ready', 'confirm'].includes(rep.delivery?.mode);
}

function batchStatus(item) {
  if (item.recovery === 'redetect') return '点击重新检测';
  if (item.recovery === 'regenerate') return '需重新生成';
  if (item.error) return '失败，点击重试';
  if (item.approved) return '已选入 ZIP';
  if (item.result?.disposal_state === 'failed') return '未通过';
  if (item.result) return canApprove(item.result) ? '待确认' : '需重新检查';
  if (item.detected) return '待生成';
  return '未检测';
}

function focusBatchRow(item) {
  const row = $('#batchList').children?.[batch.indexOf(item)];
  row?.focus();
}

function renderBatch() {
  $('#batch').hidden = false;
  $('#samplesPanel').hidden = true;
  $('#uploadPanel').hidden = true;
  const list = $('#batchList');
  // The file list is fixed for a batch. Reuse its buttons across status changes.
  batch.forEach((item, index) => {
    let row = list.children[index];
    if (!row) {
      row = document.createElement('button');
      row.className = 'batch-item';
      row.append(document.createElement('span'), document.createElement('small'));
      row.onclick = () => openReview(batch[index]);
      list.appendChild(row);
    }
    row.setAttribute('aria-current', String(item === state));
    const [name, status] = row.children;
    name.textContent = item.title;
    name.title = item.title;
    status.textContent = batchStatus(item);
    row.classList.toggle('needs-review', !!item.recovery || !!item.error);
  });
  const count = batch.filter(item => item.approved).length;
  $('#batchCount').textContent = count + ' / ' + batch.length;
  $('#saveBatch').disabled = !count;
  $('#saveBatch').textContent = '下载已确认副本 (' + count + ') · ZIP';
  const approve = $('#approve');
  approve.hidden = !canApprove(state.result);
  approve.textContent = state.approved ? '从 ZIP 移除' : '确认加入 ZIP';
}

function toggleApproval() {
  const rep = state.result;
  if (state.working || !canApprove(rep)) return;
  if (!state.approved && !confirmExport(rep, '加入 ZIP')) return;
  state.approved = !state.approved;
  renderBatch();
}

function approvedExports() {
  return batch.filter(item => item.approved && canApprove(item.result)).map(exportRequest);
}

function markForRecovery(item, action) {
  item.recovery = action;
  invalidateResult(null, item);
  if (action === 'redetect') {
    item.detected = false;
    if (item === state) {
      resetView();
      $('#stageSub').textContent = '请在批次列表中点击这张图片，重新检测。';
    }
  } else if (item === state) {
    drawOverlay();
    reviewNote();
    updateHint();
  }
  renderBatch();
}

async function downloadBatch() {
  const items = approvedExports();
  if (!items.length || state.working) return;
  let failed;
  busy(true, '正在核对并打包…');
  try {
    await downloadFile('/api/batch', 'PhotoCheck.zip', {items});
  } catch (err) {
    // Match the submitted selection, not the position in the full batch.
    const sent = Number.isInteger(err.itemIndex) && items[err.itemIndex];
    if (sent && ['regenerate', 'redetect'].includes(err.recovery)) {
      const item = batch.find(row => row.analysisId === sent.analysis_id &&
        row.result?.export_id === sent.export_id);
      if (item) {
        markForRecovery(item, err.recovery);
        failed = item;
      }
    }
    toast(err.message, true);
  } finally {
    busy(false);
    if (failed) focusBatchRow(failed);
  }
}

function endBatch() {
  if (state.working || !confirm('结束本批次并删除本机临时副本和报告？请先下载需要的文件。')) return;
  return clearReviews(batch.map(item => item.analysisId).filter(Boolean));
}

function setupBatch() {
  $('#approve').onclick = toggleApproval;
  $('#saveBatch').onclick = downloadBatch;
  $('#endBatch').onclick = endBatch;
}
