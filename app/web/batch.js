'use strict';

// Keep File objects in this tab only. Open one image at a time so the local
// detector never races the export or sends unvisited files to the server.
async function openReview(item) {
  if (state.working || !batch.includes(item)) return;
  state = item;
  resetView();
  renderBatch();
  if (state.detected) {
    presentReview();
  } else {
    await detect(item.file);
    renderBatch();
  }
}

function canApprove(rep) {
  return !!rep?.export_id && ['ready', 'confirm'].includes(rep.delivery?.mode);
}

function batchStatus(item) {
  if (item.error) return '失败，点击重试';
  if (item.approved) return '已选入 ZIP';
  if (item.result?.disposal_state === 'failed') return '未通过';
  if (item.result) return canApprove(item.result) ? '待确认' : '需重新检查';
  if (item.detected) return '待生成';
  return '未检测';
}

function renderBatch() {
  $('#batch').hidden = false;
  $('#samplesPanel').hidden = true;
  $('#uploadPanel').hidden = true;
  const list = $('#batchList');
  list.replaceChildren();
  for (const item of batch) {
    const row = document.createElement('button');
    row.className = 'batch-item';
    row.setAttribute('aria-current', String(item === state));
    const name = document.createElement('span');
    name.textContent = item.title;
    name.title = item.title;
    const status = document.createElement('small');
    status.textContent = batchStatus(item);
    row.append(name, status);
    row.onclick = () => openReview(item);
    list.appendChild(row);
  }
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

async function downloadBatch() {
  const items = approvedExports();
  if (!items.length || state.working) return;
  busy(true, '正在核对并打包…');
  try {
    await downloadFile('/api/batch', 'PhotoCheck.zip', {items});
  } catch (err) {
    toast(err.message, true);
  } finally {
    busy(false);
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
