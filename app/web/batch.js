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

function batchStatus(item) {
  if (item.error) return '失败，点击重试';
  if (item.approved) return '已选入 ZIP';
  if (item.result?.disposal_state === 'failed') return '未通过';
  if (item.result) return '待确认';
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
  approve.hidden = !state.result || state.result.disposal_state === 'failed';
  approve.textContent = state.approved ? '从 ZIP 移除' : '确认加入 ZIP';
}

function toggleApproval() {
  const rep = state.result;
  if (state.working || !rep || rep.disposal_state === 'failed') return;
  if (!state.approved) {
    const warnings = [];
    if (rep.disposal_state === 'pending') warnings.push('部分区域待确认');
    if (rep.decisions.retain) warnings.push('有主动保留项');
    if (rep.warnings.length || rep.qr_probe_status !== 'completed') warnings.push('检测能力受限');
    if (rep.undecoded_qr.length || rep.full_recheck?.unplanned_count) warnings.push('有计划外发现或疑似码区');
    if (warnings.length && !confirm(warnings.join('，') + '。已人工核对这张副本并确认加入 ZIP？')) return;
  }
  state.approved = !state.approved;
  renderBatch();
}

function approvedExports() {
  return batch.filter(item => item.approved && item.result).map(item => ({
    analysis_id: item.analysisId, revision: item.revision, sha256: item.result.export.sha256,
  }));
}

async function downloadBatch() {
  const items = approvedExports();
  if (!items.length || state.working) return;
  busy(true, '正在核对并打包…');
  try {
    const res = await fetch('/api/batch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({items}),
    });
    if (!res.ok) throw new Error((await res.json()).error || '打包失败');
    const url = URL.createObjectURL(await res.blob());
    const link = document.createElement('a');
    link.href = url;
    link.download = 'PhotoCheck.zip';
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (err) {
    toast(err.message, true);
  } finally {
    busy(false);
  }
}

async function endBatch() {
  if (state.working || !confirm('结束本批次并删除本机临时副本和报告？请先下载需要的文件。')) return;
  busy(true, '正在清理本批次…');
  let incomplete = false;
  for (const item of batch) {
    if (!item.analysisId) continue;
    try {
      const result = await api('/api/cleanup', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({analysis_id: item.analysisId}),
      });
      if (!result.cleared) incomplete = true;
    } catch {
      incomplete = true;
    }
  }
  if (incomplete) alert('有记录已过期或清理失败，请检查本机工作目录。');
  location.replace(location.pathname);
}

function setupBatch() {
  $('#approve').onclick = toggleApproval;
  $('#saveBatch').onclick = downloadBatch;
  $('#endBatch').onclick = endBatch;
}
