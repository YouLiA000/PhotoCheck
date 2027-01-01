'use strict';

// An index always refers to the original detection order. A filter never changes
// the decisions sent to /api/process. Recheck regions belong to one export only.
function recheckRegions(rep) {
  if (!rep) return [];
  const regions = [];
  const seen = new Set();
  function add(bbox, label, color) {
    if (!Array.isArray(bbox) || bbox.length !== 4 || !bbox.every(Number.isFinite) ||
        bbox[2] <= 0 || bbox[3] <= 0 || seen.has(bbox.join(','))) return;
    seen.add(bbox.join(','));
    regions.push({bbox, label, color});
  }
  for (const box of rep.undecoded_qr || []) add(box, '疑似二维码', '#ea580c');
  for (const hit of rep.full_recheck?.unplanned || []) {
    const label = isExtendedField(hit) ? '敏感字段' :
      ({qr: '码区', face: '人脸', text: '文字'})[hit.kind] || '计划外区域';
    add(hit.bbox, '重扫发现 · ' + label, '#b91c1c');
  }
  const plan = new Map((rep.plan_regions || []).map(r => [r.id, r.bbox]));
  for (const check of rep.checks || []) {
    if (check.status === 'failed') add(plan.get(check.region_id), '区域复检未通过', '#b91c1c');
  }
  for (const box of rep.qr_text_candidates || []) add(box, '请核对码区', '#7e22ce');
  return regions;
}

function reviewGroups(item) {
  const all = item.detections.map((_, i) => i);
  return {
    all,
    pending: all.filter(i => item.detections[i].needs_review),
    keep: all.filter(i => !item.selected.has(item.detections[i].id)),
    issues: recheckRegions(item.result).map((_, i) => i),
  };
}

function stepIndex(indices, current, delta) {
  if (!indices.length) return -1;
  const offset = indices.indexOf(current);
  if (offset < 0) return delta > 0 ? indices[0] : indices[indices.length - 1];
  return indices[(offset + delta + indices.length) % indices.length];
}

function clearIssueFocus(item) {
  if (item.scope === 'issues') {
    item.scope = 'all';
    item.focusIndex = -1;
  }
}

function renderNavigator() {
  const groups = reviewGroups(state);
  const count = groups.issues.length;
  $('#locateIssues').hidden = !count;
  $('#locateIssues').textContent = '定位复检区域（' + count + '）';
  $('#reviewBar').hidden = !state.detected || !(count || groups.all.length);
  if (!groups[state.scope].length) {
    state.scope = !groups.all.length && count ? 'issues' : 'all';
    state.focusIndex = -1;
  }
  const scope = state.scope;
  const indices = groups[scope];
  const isIssue = scope === 'issues';
  const offset = indices.indexOf(state.focusIndex);
  if (offset < 0) state.focusIndex = -1;
  const labels = {all:'全部', pending:'待判断', keep:'保留', issues:'复检'};
  const select = $('#reviewScope');
  for (const option of select.options) {
    const n = groups[option.value].length;
    option.disabled = !n;
    option.textContent = labels[option.value] + ' ' + n;
  }
  select.value = scope;
  const filtered = scope !== 'all' && !isIssue;
  $('#clearFilter').hidden = !filtered;
  $('#clearFilter').textContent = labels[scope] + ' ' + indices.length + ' 项 · 显示全部';
  const visible = new Set(indices);
  const list = $('#list');
  if (state.detections.length) {
    for (let i = 0; i < list.children.length; i++) {
      const row = list.children[i];
      row.hidden = filtered && !visible.has(i);
      row.setAttribute('aria-current', String(!isIssue && i === state.focusIndex));
    }
  }

  $('#reviewIndex').textContent = (offset < 0 ? '–' : offset + 1) + ' / ' + indices.length;
  const summary = $('#reviewCurrent');
  const action = $('#reviewAction');
  action.hidden = offset < 0;
  if (offset < 0) {
    summary.textContent = '待判断 ' + groups.pending.length + ' 项 · 保留 ' + groups.keep.length + ' 项';
  } else if (isIssue) {
    summary.textContent = recheckRegions(state.result)[state.focusIndex].label;
    action.textContent = '实心补框';
  } else {
    const item = state.detections[state.focusIndex];
    const on = state.selected.has(item.id);
    summary.textContent = '第 ' + (state.focusIndex + 1) + ' 项 · ' + subtypeLabel(item) +
      (item.needs_review ? ' · 待判断' : '') + (on ? ' · 遮盖' : ' · 保留');
    action.textContent = on ? '改为保留' : '改为遮盖';
  }
}

function locateFinding(index, fromList = false) {
  if (!state.detected || state.working || index < 0) return;
  if (fromList && (state.scope === 'issues' || !reviewGroups(state)[state.scope].includes(index))) {
    state.scope = 'all';
  }
  const issue = state.scope === 'issues';
  const target = issue ? recheckRegions(state.result)[index] : state.detections[index];
  if (!target) return;
  state.focusIndex = index;
  state.manualMode = false;
  $('#wrap').classList.remove('adding');
  if (issue || fromList) setView('detect');
  renderNavigator();
  const [x, y, w, h] = target.bbox;
  zoomTo(Math.floor(0.7 * Math.min(state.width / w, state.height / h)),
    [(x + w / 2) / state.width, (y + h / 2) / state.height]);
  drawOverlay();
  if (fromList) {
    $('#reviewAction').focus({preventScroll:true});
    $('#reviewBar').scrollIntoView({block:'start'});
  } else if (!issue) {
    // Only scroll the list's own pane. At narrow widths the page stays on the canvas.
    const pane = $('.panel');
    const row = $('#list').children[index];
    if (row && pane.scrollHeight > pane.clientHeight) {
      pane.scrollTop += row.getBoundingClientRect().top - pane.getBoundingClientRect().top -
        (pane.clientHeight - row.offsetHeight) / 2;
    }
  }
}

function stepFinding(delta) {
  locateFinding(stepIndex(reviewGroups(state)[state.scope], state.focusIndex, delta));
}

function chooseScope(scope) {
  state.scope = scope;
  state.focusIndex = -1;
  stepFinding(1);
}

function applyFinding() {
  if (state.working || state.focusIndex < 0) return;
  if (state.scope !== 'issues') {
    $('#choice-' + state.focusIndex).click();
    if ($('#reviewAction').hidden) $('#nextFinding').focus();
    return;
  }
  const issue = recheckRegions(state.result)[state.focusIndex];
  if (!issue) return;
  const index = state.manual.length;
  state.manualMode = true;
  $('#wrap').classList.add('adding');
  editManual([...state.manual, {bbox: [...issue.bbox], method: 'solid'}], index);
  $('#viewport').focus({preventScroll:true});
}

// The three views occupy one scrollable surface at the same scale. Store
// normalized coordinates, never preview pixels or another image's viewport.
function viewCenter() {
  const stage = $('#photoStage');
  const view = $('#viewport');
  const axis = (offset, visible, total) => total > visible ? (offset + visible / 2) / total : 0.5;
  return [axis(view.scrollLeft, view.clientWidth, stage.clientWidth),
          axis(view.scrollTop, view.clientHeight, stage.clientHeight)];
}

function centerAt(center) {
  const stage = $('#photoStage');
  const view = $('#viewport');
  view.scrollTo(stage.clientWidth * center[0] - view.clientWidth / 2,
                stage.clientHeight * center[1] - view.clientHeight / 2);
  state.center = viewCenter();
  refreshClip();
}

function visibleSplit(percent, scroll, visible, total) {
  if (!total || total <= visible) return percent;
  return Math.max(0, Math.min(100, (100 * scroll + visible * percent) / total));
}

function refreshClip() {
  if (state.view === 'compare') applyClip(state.split);
}

function setupReview() {
  $('#jumpPanel').onclick = () => {
    const target = $(state.result ? '.report-head' : '#btnProcess');
    target.focus();
    target.scrollIntoView({block:'center'});
  };
  $('#reviewScope').onchange = e => chooseScope(e.target.value);
  $('#prevFinding').onclick = () => stepFinding(-1);
  $('#nextFinding').onclick = () => stepFinding(1);
  $('#reviewAction').onclick = applyFinding;
  $('#clearFilter').onclick = () => {
    state.scope = 'all';
    renderNavigator();
    $('#choice-' + Math.max(0, state.focusIndex)).focus();
  };
  $('#locateIssues').onclick = () => {
    chooseScope('issues');
    $('#nextFinding').focus();
    $('#reviewBar').scrollIntoView({block:'start'});
  };
  const view = $('#viewport');
  view.addEventListener('scroll', () => {
    if (state.detected) state.center = viewCenter();
    refreshClip();
  }, {passive:true});
  const resize = new ResizeObserver(() => {
    if (!state.detected) return;
    centerAt(state.center);
    drawOverlay();
  });
  resize.observe(view);
  resize.observe($('#photoStage'));
}
