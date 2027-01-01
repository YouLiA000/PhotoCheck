'use strict';

const $ = (sel) => document.querySelector(sel);

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

function newReview() {
  return {
    method: 'solid',
    approved: false,
    recovery: null,
    sourceId: null,
    title: '',
    width: 0,
    height: 0,
    detections: [],
    selected: new Set(),
    manual: [],
    inspected: new Set(),
    undo: [],
    redo: [],
    activeBox: -1,
    result: null,
    view: 'detect',
    autoRun: false,
    manualMode: false,
    detected: false,   // 这张图跑过检测没有——决定脚注要不要出现
    analysisId: null,
    revision: 1,
    zoom: 1,
    center: [0.5, 0.5],
    split: 50,
    scope: 'all',
    focusIndex: -1,
    resumeView: 'detect',
    working: false,
    warnings: [],
    methodNote: '',
  };
}

let state = newReview();
let batch = [];
let leavingAfterCleanup = false;

function warnBeforeLeave(event) {
  if (leavingAfterCleanup) return;
  if (!batch.length && !state.working && !state.result && state.revision === 1 &&
      !state.inspected.size) return;
  event.preventDefault();
  event.returnValue = true;
}

/* ---------------- 基础 ---------------- */

async function api(path, options = {}) {
  const res = await fetch(path, options);
  const text = await res.text();
  let data;
  try { data = text ? JSON.parse(text) : {}; } catch { data = { error: text }; }
  if (!res.ok) throw requestError(data, res.status);
  return data;
}

function requestError(data, status) {
  const error = new Error(data.error || `请求失败（${status}）`);
  error.recovery = data.recovery;
  error.itemIndex = data.item_index;
  return error;
}

let toastTimer = null;
function toast(message, isError = false) {
  const el = $('#toast');
  el.textContent = message;
  el.className = `toast show${isError ? ' error' : ''}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = 'toast'; }, 3200);
}

let focusBeforeBusy = null;
function busy(on, text = '处理中…') {
  const wrap = $('.stage');
  if (on) focusBeforeBusy = document.activeElement;
  state.working = on;
  $('main').inert = on;
  $('#progress').textContent = on ? text : '';
  const old = wrap.querySelector('.loading');
  if (old) old.remove();
  if (!on) {
    focusBeforeBusy?.focus({preventScroll:true});
    focusBeforeBusy = null;
    return;
  }
  const div = document.createElement('div');
  div.className = 'loading';
  div.innerHTML = `<span class="spinner"></span><span>${text}</span>`;
  wrap.appendChild(div);
}

/* ---------------- 状态灯 ---------------- */

async function refreshStatus() {
  try {
    const st = await api('/api/status');
    const engine = $('#pillEngine');
    const tools = $('#pillTools');
    const detectors = st.detectors || {};
    const label = key => ({ok: '就绪', unavailable: '不可用'})[detectors[key]] || '待检查';
    if (st.warm_warning && !st.warm) {
      engine.textContent = '引擎预热失败，请运行自检';
      engine.className = 'pill warn';
    } else if (st.warm) {
      engine.textContent = `引擎就绪 · OCR ${label('ocr')} / 码 ${label('qr')} / 人脸 ${label('face')}`;
      const limited = ['ocr', 'qr', 'face'].some(k => detectors[k] !== 'ok') ||
        detectors.qr_backend === 'cv2';
      if (limited) {
        engine.textContent = engine.textContent.replace('引擎就绪', '部分能力受限');
        if (detectors.qr_backend === 'cv2') engine.textContent += ' / 一维条码仅提示部分疑似区域，无法解码';
      }
      engine.className = limited ? 'pill warn' : 'pill';
    } else {
      engine.textContent = '引擎预热中…';
      engine.className = 'pill muted';
      setTimeout(refreshStatus, 1500);
    }
    if (st.exiftool) {
      tools.textContent = 'ExifTool 就位';
      tools.className = 'pill';
    } else {
      tools.textContent = 'ExifTool 未就绪（无法处理图片）';
      tools.className = 'pill warn';
    }
  } catch (err) {
    setTimeout(refreshStatus, 2000);
  }
}

/* ---------------- 图库 ---------------- */

async function loadSamples() {
  const { samples } = await api('/api/samples');
  const box = $('#gallery');
  box.innerHTML = '';
  samples.forEach((s) => {
    const el = document.createElement('button');
    el.type = 'button';
    el.className = 'thumb';
    el.setAttribute('aria-pressed', 'false');
    el.dataset.id = s.id;
    el.innerHTML = `<img src="/api/source-image?source=sample:${esc(s.id)}" alt="">
                    <span title="${esc(s.hint)}">${esc(s.title)}</span>`;
    el.addEventListener('click', () => choose(`sample:${s.id}`, s.title));
    box.appendChild(el);
  });
  return samples;
}

function markActive(sourceId) {
  document.querySelectorAll('.thumb').forEach((el) => {
    const active = `sample:${el.dataset.id}` === sourceId;
    el.classList.toggle('active', active);
    el.setAttribute('aria-pressed', String(active));
  });
}

/* ---------------- 选图与检测 ---------------- */

function resetView() {
  setBackdrop(false);
  $('#btnProcess').disabled = true;
  $('#cleanup').hidden = true;
  $('#placeholder').hidden = false;
  $('#stageImg').hidden = true;
  $('#method').value = state.method;
  state.manualMode = false;
  $('#wrap').classList.remove('adding');
  for (const id of ['stageImg', 'cmpBefore', 'cmpAfter', 'afterImg']) {
    $('#' + id).removeAttribute('src');
  }
  $('#overlay').replaceChildren();
  $('#list').replaceChildren();
  $('#stageTitle').textContent = state.title;
  for (const id of ['stageSub', 'timing', 'metaNote', 'countBadge', 'hintLine']) {
    $('#' + id).textContent = '';
  }
  $('#reviewNote').hidden = true;
  $('#reviewBar').hidden = true;
  $('#retryAnalysis').hidden = true;
  $('#clearFilter').hidden = true;
  $('#photoStage').removeAttribute('style');
  $('#wrap').classList.remove('ready');
  $('#listNote').hidden = true;
  $('#manualReview').open = false;
  $('#manualChecklist').replaceChildren();
  $('#metadataComparison').replaceChildren();
  $('#report').hidden = true;
  $('#tabs').hidden = true;
  updateManualTools();
  setView('detect');
  markActive(state.sourceId);
}

async function choose(sourceId, title) {
  if (state.working || batch.length) return;
  if (state.analysisId && !await releaseCurrent()) return;
  state = { ...newReview(), sourceId, title, autoRun: state.autoRun };
  resetView();
  await detect();
}

async function detect(file) {
  if (!state.sourceId && !file) return;
  busy(true, '正在检测图片和元数据，首次运行会加载模型…');
  try {
    const data = file
      ? await api('/api/analyze-upload', {method: 'POST', body: file})
      : await api('/api/detect', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ source_id: state.sourceId }),
        });
    if (file) state.sourceId = data.source_id;
    if (data.source_id !== state.sourceId) return;
    state.info = data;
    state.error = false;
    state.warnings = data.warnings || [];
    state.width = data.width;
    state.height = data.height;
    state.analysisId = data.analysis_id;
    state.detections = data.detections.filter((d) => d.bbox);  // 元数据没有框
    state.selected = initialSelection(state.detections);
    state.detected = true;

    presentReview();
    if (state.autoRun) {
      state.autoRun = false;
      const id = data.analysis_id;
      setTimeout(() => { if (id === state.analysisId) process(); }, 150);
    }
  } catch (err) {
    state.error = true;
    $('#stageSub').textContent = err.message;
    toast(err.message, true);
  } finally {
    busy(false);
    $('#stageTitle').focus();
  }
}

function setBackdrop(visible, dark = false) {
  $('#backdropTool').hidden = !visible;
  $('#darkBackdrop').checked = visible && dark;
  $('.stage').classList.toggle('transparent', visible);
  $('.stage').classList.toggle('dark', visible && dark);
}

function presentReview() {
  const data = state.info;
  setBackdrop(data.has_transparency === true);
  $('#cleanup').hidden = !!batch.length;
  $('#stageTitle').textContent = state.title;
  const actionable = data.actionable_count;
  $('#stageSub').textContent =
    `${data.width}×${data.height}　检出 ${actionable} 项可处置　${(data.total_ms / 1000).toFixed(1)} 秒`;
  $('#metaNote').textContent = metadataNote(data.source_metadata);
  renderChecklist();
  $('#timing').textContent = Object.entries(data.timings_ms || {})
    .map(([k, v]) => `${k} ${Math.round(v)}ms`).join('　');

  renderStage();
  setView('detect');
  renderList();
  reviewNote();
  $('#btnProcess').disabled = false;
  updateHint();
  if (state.result) {
    renderReport(state.result);
    presentOutput(state.result, state.resumeView);
    centerAt(state.center);
  }
}

function initialSelection(items) {
  return new Set(items.filter(d => !d.needs_review).map(d => d.id));
}

function fieldNotes(items, selected) {
  const notes = [];
  const pending = items.filter(d => d.needs_review && !selected.has(d.id)).length;
  if (pending) notes.push('有 ' + pending + ' 项待判断，当前保留。请定位查看，勾选即可遮盖。');
  if (items.some(d => d.subtype === 'password' && d.needs_review)) {
    notes.push('密码边界不确定，请定位核对首尾字符。遮盖范围不足时请补框。');
  } else if (items.some(d => d.subtype === 'password')) {
    notes.push('请核对密码框首尾，留意空格、符号和换行。');
  }
  const care = items.filter(d => ['patient_name', 'policyholder_name', 'insured_name',
    'medical_record', 'visit_number', 'social_security', 'health_insurance', 'policy_number'].includes(d.subtype));
  if (care.length) {
    const related = care.concat(items.filter(d => d.kind === 'qr' || d.subtype === 'barcode_text'));
    if (related.some(d => !selected.has(d.id))) {
      notes.push('仍保留部分姓名、编号或码区，请逐处核对单据上的重复信息。');
    }
    notes.push('请检查诊断正文、签名和印章，必要时手动补框。');
  }
  const ticket = items.filter(d => ['ticket_number', 'travel_order', 'booking_ref'].includes(d.subtype));
  if (ticket.length) {
    const others = items.filter(d => d.kind === 'qr' || d.subtype === 'barcode_text');
    const choices = ticket.concat(others).map(d => selected.has(d.id));
    if (choices.includes(true) && choices.includes(false)) {
      notes.push('部分票据编号或码区仍保留。请核对重复票号、订单号和可扫码查询的信息。');
    } else if (ticket.length > 1 || others.length) {
      notes.push('请逐张核对票据编号、重复印刷处和码区。');
    }
  }
  const codes = items.filter(d => d.subtype === 'qr_code');
  if (items.some(d => d.subtype === 'barcode_text' && codes.some(code => {
    const [x, y, w, h] = code.bbox;
    const [a, b, width, height] = d.bbox;
    return a + width / 2 >= x && a + width / 2 <= x + w &&
      b >= y + h - height && b <= y + h + 2 * height &&
      selected.has(code.id) !== selected.has(d.id);
  }))) notes.push('条码和下方号码只遮盖了一处，另一处仍可能读出相同内容。');
  else if (codes.length) notes.push('请一起核对一维条码与印刷号码，号码漏检时可手动补框。');
  return notes;
}

function reviewNote() {
  const rep = state.result;
  const notes = fieldNotes(state.detections, state.selected);
  if (state.recovery === 'regenerate') {
    notes.unshift('旧副本已失效，勾选和补框仍保留。请重新生成并核对副本。');
  }
  if (state.info?.has_transparency) {
    notes.push('自动检测使用白底。请切换深色底，检查浅色文字和码区。底色不会写进副本。');
  }
  const warnings = rep?.warnings || state.warnings;
  if (warnings.length) {
    const names = new Set(warnings.map(w => {
      if (/^face/i.test(w)) return '人脸';
      if (/^qr/i.test(w)) return '二维码';
      if (/^ocr/i.test(w)) return '文字';
      return '部分项目';
    }));
    notes.push([...names].join('、') + '检测受限，请人工复核。');
  }
  if (rep && rep.qr_probe_status !== 'completed') notes.push('二维码形状检查未完成，请重新生成副本。');
  if (rep?.full_recheck?.unplanned?.some(item => item.kind === 'qr')) {
    notes.push('整图重扫发现计划外二维码，请补框后重新生成。');
  } else if (rep?.full_recheck?.unplanned?.some(isExtendedField)) {
    notes.push('红色虚线标出了重扫发现的敏感字段，请核对后补框。');
  } else if (rep?.full_recheck?.unplanned_count) {
    notes.push('整图重扫发现计划外项目，请复核。');
  }
  const textCount = rep?.qr_text_candidates?.length || 0;
  if (textCount) notes.push(`检测图中有 ${textCount} 处紫色虚线区域像多行文字。请放大核对，有二维码时手动补框。`);
  const n = rep?.undecoded_qr?.length || 0;
  if (n) notes.push(`橙色虚线标出了 ${n} 处可能未遮盖的二维码，请确认。`);
  $('#coverQr').hidden = !n;
  $('#reviewNote').textContent = notes.join(' ');
  $('#reviewNote').hidden = !notes.length;
  renderNavigator();
}

function zoomTo(value, center = viewCenter()) {
  const stage = $('#photoStage');
  state.zoom = Math.max(1, Math.min(4, value));
  updateViewportFocus();
  stage.style.width = (state.zoom * 100) + '%';
  stage.style.maxWidth = 'calc(var(--fit-height, 62vh) * ' + state.zoom + ' * ' + state.width + ' / ' + state.height + ')';
  $('#zoomReset').textContent = (state.zoom * 100) + '%';
  $('#zoomIn').disabled = state.zoom === 4;
  $('#zoomOut').disabled = state.zoom === 1;
  centerAt(center);
}

function renderStage() {
  const img = $('#stageImg');
  $('#photoStage').style.aspectRatio = state.width + ' / ' + state.height;
  $('#wrap').classList.add('ready');
  zoomTo(state.zoom, state.center);
  img.src = state.info.image_url;
  img.hidden = false;
  $('#placeholder').hidden = true;
  drawOverlay();
}

function drawOverlay() {
  const svg = $('#overlay');
  svg.setAttribute('viewBox', `0 0 ${state.width} ${state.height}`);
  svg.innerHTML = '';
  const ns = 'http://www.w3.org/2000/svg';
  const scale = state.width / ($('#photoStage').clientWidth || 700);

  const addBox = (bbox, color, dashed, label) => {
    const [x, y, w, h] = bbox;
    const rect = document.createElementNS(ns, 'rect');
    rect.setAttribute('x', x); rect.setAttribute('y', y);
    rect.setAttribute('width', w); rect.setAttribute('height', h);
    rect.setAttribute('fill', 'none');
    rect.setAttribute('stroke', color);
    rect.setAttribute('stroke-width', 2);
    rect.setAttribute('vector-effect', 'non-scaling-stroke');
    rect.setAttribute('rx', 4 * scale);
    if (dashed) rect.setAttribute('stroke-dasharray', '7 4');
    svg.appendChild(rect);
    // A full caption on a small row can hide the row above it. The list and
    // review bar still identify every box, including at fit-to-window scale.
    if (label && h >= 20 * scale && y >= 22 * scale) {
      const t = document.createElementNS(ns, 'text');
      t.setAttribute('x', x + 2 * scale);
      t.setAttribute('y', Math.max(16 * scale, y - 10 * scale));
      t.setAttribute('fill', color);
      t.setAttribute('font-size', 13 * scale);
      t.setAttribute('font-weight', '600');
      t.setAttribute('paint-order', 'stroke');
      t.setAttribute('stroke', '#fff');
      t.setAttribute('stroke-width', 4 * scale);
      t.style.pointerEvents = 'none';
      t.textContent = label;
      svg.appendChild(t);
    }
    return rect;
  };

  function mark(rect, index, issue) {
    if (state.focusIndex === index && (state.scope === 'issues') === issue) {
      rect.classList.add('located');
      if (issue) rect.classList.add('issue');
    }
    if (state.manualMode) return;
    rect.classList.add('locatable');
    rect.onclick = () => {
      if (issue) state.scope = 'issues';
      locateFinding(index, !issue);
    };
  }
  state.detections.forEach((d, index) => {
    const on = state.selected.has(d.id);
    const color = on ? riskColor(d.risk) : '#8290a3';
    mark(addBox(d.bbox, color, !on, on ? subtypeLabel(d) : ''), index, false);
  });
  recheckRegions(state.result).forEach(({bbox, color, label}, index) => {
    mark(addBox(bbox, color, true, label), index, true);
  });
  drawManualBoxes(svg, addBox);
  updateManualTools();
}

function riskColor(risk) {
  if (risk >= 3) return '#dc2626';
  if (risk === 2) return '#d97706';
  return '#94a3b8';
}

function isExtendedField(d) {
  return ['photocheck/v4.1', 'photocheck/v4.2', 'photocheck/v4.3'].includes(d.contract_version);
}

function subtypeLabel(d) {
  if (d.field_label) return d.field_label;
  const names = {
    phone: '手机号', idcard: '身份证', face_region: '人脸',
    qr_wifi: 'Wi-Fi 码', qr_vcard: '名片码', qr_contact: '联系人码',
    qr_wechat_pay: '收款码', qr_alipay: '支付宝码', qr_link: '链接码',
    qr_unknown: '未识别码', qr_code: '条码', qr_geo: '位置码',
  };
  return names[d.subtype] || d.subtype;
}

/* ---------------- 发现项清单 ---------------- */

function metadataNote(source) {
  if (!Array.isArray(source)) return '原图元数据检查记录缺失，请重新检测。';
  if (!source.length) return '原图未检出所列元数据类别。';
  return '原图检出' + source.map(row => row.label).join('、') + '。生成副本时统一清除。';
}

function metadataComparison(metadata) {
  const source = metadata?.source;
  const verified = metadata?.status === 'verified' && Array.isArray(metadata.output)
    && metadata.output.length === 0;
  const status = verified ? '副本经 ExifTool 回读，未检出技术白名单之外的元数据。'
    : '副本元数据未完成核验，请重新生成。';
  if (!source?.length) return '<p>' + esc(metadataNote(source)) + ' ' + status + '</p>';
  const rows = source.map(row => {
    const risk = row.risk ? ' · 风险 ' + esc(row.risk) : '';
    return '<tr><th scope="row">' + esc(row.label) + risk + '</th><td>检出</td><td>' +
      (verified ? '未检出' : '未核验') + '</td></tr>';
  });
  return '<table><thead><tr><th>元数据类别</th><th>原图</th><th>副本</th></tr></thead><tbody>' +
    rows.join('') + '</tbody></table><p>' + status + '</p>';
}

const manualItems = ['无标签姓名、粘连的长数字', '换行地址和门牌', '手写签名、印章和批注', '屏幕边缘', '模糊小字', '码区与印刷号码'];

function renderChecklist() {
  const list = $('#manualChecklist');
  list.replaceChildren();
  const update = () => {
    $('#manualProgress').textContent = '已查看 ' + state.inspected.size + ' / ' + manualItems.length;
  };
  for (const item of manualItems) {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.checked = state.inspected.has(item);
    input.onchange = () => {
      if (input.checked) state.inspected.add(item);
      else state.inspected.delete(item);
      update();
    };
    label.append(input, item);
    list.appendChild(label);
  }
  update();
}

function evidenceLabel(item) {
  if (item.subtype === 'license_plate') return '文字识别 · 车牌格式';
  if (item.subtype === 'password' && item.needs_review) return '文字识别 · 请核对密码边界';
  if (item.basis === 'repeat') return '文字识别 · 与同页编号相同，请核对';
  if (item.basis === 'format' && item.needs_review && item.subtype !== 'email') {
    if (item.subtype === 'contact_name') return '文字识别 · 靠近手机号或与同页姓名相同';
    if (item.subtype === 'postal_address') return '文字识别 · 疑似收件地址，请核对';
    return '文字识别 · 与同页编号相同，请核对';
  }
  const reasons = {label: '字段标签与内容', format: '邮箱格式', checksum: '号码校验位相符',
    barcode: '与上方条码内容一致', continuation: '上方地址的续行'};
  if (item.basis && reasons[item.basis]) return '文字识别 · ' + reasons[item.basis];
  if (item.subtype === 'qr_code' && item.decodable === false) return '疑似条码 · 未能解码';
  if (item.evidence === 'ocr_rule') {
    return item.subtype === 'idcard' ? '文字识别 · 证件号格式' : '文字识别 · 手机号格式';
  }
  if (item.evidence === 'face_box') return '人脸检测 · 仅定位区域';
  if (item.evidence === 'qr_payload') return item.decodable === false ? '码区定位' : '条码或二维码解码';
  return '';
}

function renderList() {
  const list = $('#list');
  list.innerHTML = '';
  $('#countBadge').textContent = String(state.detections.length);
  // 0 检出时更要露出这句话："没检出"和"没有敏感信息"不是一回事
  $('#listNote').hidden = !state.detected;

  if (!state.detections.length) {
    list.innerHTML = '<div class="empty">这张图没有检出可处置的隐私线索</div>';
    return;
  }

  state.detections.forEach((d, index) => {
    const on = state.selected.has(d.id);
    const el = document.createElement('div');
    el.className = `item risk-${d.risk} ${on ? 'on' : 'off'}`;
    if (d.needs_review) el.classList.add('uncertain');
    const detail = d.needs_review ? '待判断 · 请定位查看' :
      d.basis ? '原文已隐藏' : d.masked_preview || d.idcard_check || d.safe_domain || d.safe_ssid || '';
    const extra = d.idcard_check === 'fail' ? '　校验位未通过' : '';
    el.innerHTML = `
      <input id="choice-${list.childElementCount}" type="checkbox" ${on ? 'checked' : ''}>
      <label for="choice-${list.childElementCount}">
        <div class="k"><i class="dot"></i>${esc(subtypeLabel(d))}<span style="color:var(--ink-3);font-weight:400"> · 风险 ${d.risk}</span></div>
        <div class="v">${esc(detail)}${esc(extra)}</div>
        <div class="v">${esc(evidenceLabel(d))}</div>
      </label>
      <button class="mini" type="button" aria-label="定位第 ${list.childElementCount + 1} 项，${esc(subtypeLabel(d))}">定位</button>`;
    el.querySelector('button').onclick = () => locateFinding(index, true);
    el.querySelector('input').addEventListener('change', (ev) => {
      const leaving = state.scope === 'keep' && ev.target.checked;
      const hadFocus = document.activeElement === ev.target;
      if (ev.target.checked) state.selected.add(d.id); else state.selected.delete(d.id);
      if (leaving && state.focusIndex === index) state.focusIndex = -1;
      bumpRevision('处置决定已变化，旧复检报告已失效');
      // Keep the checkbox itself focused so Space followed by Tab stays in this list.
      el.classList.toggle('on', ev.target.checked);
      el.classList.toggle('off', !ev.target.checked);
      if (leaving && el.hidden && hadFocus) {
        const keep = reviewGroups(state).keep;
        $('#choice-' + (keep.find(i => i > index) ?? keep[0])).focus();
      }
    });
    list.appendChild(el);
  });
}

function updateHint() {
  const total = state.detections.length;
  const chosen = state.selected.size;
  const choice = !total ? '没有自动检出的遮盖项。' : chosen === total
    ? `全部 ${total} 项将被遮盖。`
    : `遮盖 ${chosen} 项、保留 ${total - chosen} 项。`;
  const note = state.methodNote ? `${state.methodNote}　` : '';
  $('#hintLine').textContent = `${note}${choice}　手动补框 ${state.manual.length} 个。计划版本 ${state.revision}。`;
}

function revokeExport(previous) {
  if (previous.export_id) {
    api('/api/revoke', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({analysis_id: previous.analysis_id, export_id: previous.export_id}),
    }).catch(() => toast('旧链接撤销未确认，请重新生成或清除记录', true));
  }
}

function invalidateResult(message, item = state) {
  if (!item.result) return;
  revokeExport(item.result);
  item.result = null;
  clearIssueFocus(item);
  item.resumeView = 'detect';
  item.approved = false;
  if (item !== state) return;
  for (const id of ['afterImg', 'cmpBefore', 'cmpAfter']) $('#' + id).removeAttribute('src');
  if (batch.length) renderBatch();
  $('#report').hidden = true;
  $('#tabs').hidden = true;
  setView('detect');
  if (message) toast(message);
}

function bumpRevision(message) {
  if (!state.detected) return;
  state.revision += 1;
  invalidateResult(message);
  drawOverlay();
  reviewNote();
  updateHint();
}

/* ---------------- 生成与报告 ---------------- */

async function process() {
  if (!state.detected || state.working) return;
  const { analysisId, revision } = state;
  invalidateResult('正在重新生成副本');
  setView('detect');
  drawOverlay();
  reviewNote();
  $('#btnProcess').disabled = true;
  busy(true, '正在遮盖、清除元数据并复检副本…');
  try {
    const report = await api('/api/process', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        source_id: state.sourceId,
        selected_ids: [...state.selected],
        method: $('#method').value,
        manual_boxes: state.manual,
        analysis_id: state.analysisId,
        revision: state.revision,
      }),
    });
    if (analysisId !== state.analysisId || revision !== state.revision ||
        report.analysis_id !== analysisId || report.plan_revision !== revision) {
      revokeExport(report);
      toast('方案已变化，请重新生成副本', true);
      return;
    }
    state.result = report;
    state.recovery = null;
    if (batch.length) renderBatch();
    reviewNote();
    drawOverlay();
    renderReport(report);
    presentOutput(report);
    if (!canApprove(report)) toast('本次副本无法交付，请查看复检报告', true);
    else if (report.delivery.mode === 'confirm') toast('请先核对预览和复检提示');
    else toast('已生成脱敏副本，原图未被修改');
  } catch (err) {
    if (err.recovery === 'redetect' && analysisId === state.analysisId) {
      markForRecovery(state, 'redetect');
    }
    toast(err.message, true);
  } finally {
    busy(false);
    $('#btnProcess').disabled = !state.detected;
    if (state.result) {
      const target = canApprove(state.result) ? '[data-view="after"]' : '.report-head';
      $(target).focus();
      $(target).scrollIntoView({block:'nearest'});
    } else if (state.recovery === 'redetect') {
      if (batch.length) focusBatchRow(state);
      else $('#retryAnalysis').focus();
    } else {
      $('#btnProcess').focus?.({preventScroll:true});
    }
  }
}

function presentOutput(rep, view = 'after') {
  const preview = canApprove(rep) && rep.output_url;
  $('#tabs').hidden = !preview;
  if (preview) showAfter(rep);
  setView(preview ? view : 'detect');
}

function retainedNote(rep) {
  const n = rep.decisions?.retain;
  return n > 0 ? '本次保留 ' + n + ' 项。' : '';
}

function confirmExport(rep, action) {
  if (!canApprove(rep)) return false;
  return rep.delivery.mode === 'ready' ||
    confirm(retainedNote(rep) + rep.delivery.reasons.join('，') + '。已核对这张副本并确认' + action + '？');
}

function exportRequest(item) {
  return {
    analysis_id: item.analysisId, revision: item.revision, export_id: item.result.export_id,
    sha256: item.result.export.sha256, confirmed: true,
  };
}

async function downloadFile(path, filename, payload) {
  const res = await fetch(path, payload ? {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
  } : {});
  if (!res.ok) throw requestError(await res.json(), res.status);
  const url = URL.createObjectURL(await res.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

async function deliver(rep, kind) {
  if (state.working || state.result !== rep) return;
  const report = kind === 'json' || kind === 'txt';
  if (!report && !confirmExport(rep, kind === 'image' ? '保存副本' : '打开副本所在文件夹')) return;
  busy(true, '正在核对文件和版本…');
  try {
    if (report) {
      await downloadFile(rep.reports[kind], 'PhotoCheck-report.' + kind);
    } else if (kind === 'image') {
      await downloadFile('/api/download', rep.export.name, exportRequest(state));
    } else {
      await api('/api/reveal', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(exportRequest(state)),
      });
      toast('已打开本地文件夹');
    }
  } catch (err) {
    if (state.result === rep && ['redetect', 'regenerate'].includes(err.recovery)) {
      markForRecovery(state, err.recovery);
    }
    toast(err.message, true);
  } finally {
    busy(false);
    if (state.recovery === 'regenerate') $('#btnProcess').focus();
    if (state.recovery === 'redetect') {
      if (batch.length) focusBatchRow(state);
      else $('#retryAnalysis').focus();
    }
  }
}

function renderReport(rep) {
  const box = $('#report');
  box.hidden = false;

  const badge = $('#stateBadge');
  const names = {
    passed: '本次计划中待处理区域未发现残留',
    pending: '部分待确认',
    failed: '未通过',
    not_applicable: '无需处置',
  };
  badge.textContent = names[rep.disposal_state] || rep.disposal_state;
  badge.className = `state ${rep.disposal_state}`;

  const fr = rep.full_recheck || {};
  const rows = [
    ['计划区域', `${rep.plan_items} 个（擦 ${rep.decisions.redact} / 留 ${rep.decisions.retain}）`],
    ['计划版本', `revision ${rep.plan_revision}`],
    ['逐区域复检', `${rep.checks.length} 项`],
    ['残留', `${(rep.residuals || []).length} 项`],
    ['全图重扫总检出', `${(fr.detections || []).length} 项`],
    ['匹配主动保留项', `${fr.retained_count ?? '—'} 项`],
    ['手动补框', `${rep.manual_regions} 个`],
    ['二维码形状检查', ({completed: '已完成', failed: '失败', skipped: '未执行'})[rep.qr_probe_status] || '未知'],
    ['计划外残留', `${fr.unplanned_count ?? '—'} 项`],
    ['处理耗时', `${(rep.elapsed_ms / 1000).toFixed(1)} 秒`],
  ];
  $('#reportKv').innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('');

  $('#reportChecks').innerHTML = rep.checks.map((c) => {
    const cls = c.status === 'passed' ? 'ok' : (c.status === 'not_applicable' ? 'pend' : 'bad');
    const label = { passed: '本区域未发现残留', not_applicable: '需人工确认',
      failed: '未通过', not_run: '未执行' }[c.status] || '待确认';
    const method = {
      a_qr_probe: '码区复检',
      a_ocr_probe: '文字复检',
      a_face_probe: '人脸复检',
      solid_black_region: '整块复核',
      solid_black_region_structural_only: '仅检查了遮盖结构',
      semantic_verifier_pending: '语义待确认',
    }[c.method] || c.method;
    const region = esc((c.region_id || '').replace('redact:', ''));
    return `<div class="check"><span>${region}　<span style="color:var(--ink-3)">${method}</span></span><span class="${cls}">${label}</span></div>`;
  }).join('');

  // 没有检出二维码时明确说一句：拍屏幕的码解不出，不会进清单，只能靠手动补框
  const hasQr = state.detections.some((d) => d.kind === 'qr');
  if (!hasQr) {
    $('#reportChecks').innerHTML +=
      '<div class="check" style="border-color:#f3ddb7;background:#fdf9f0">'
      + '<span>未检出二维码</span><span class="pend">需人工确认</span></div>'
      + '<div class="hint-line" style="padding:6px 2px 0">'
      + '拍屏幕的照片里，二维码常因摩尔纹解不出内容，因此不会出现在清单里。'
      + '如果图上确实有码，请用「手动补框」盖住它。</div>';
  }

  const mode = rep.delivery?.mode || 'blocked';
  const message = {ready: '可保存副本。分享前请检查整张图片。',
    confirm: '请核对预览，确认后方可保存。',
    blocked: '暂停交付。可下载诊断报告。'};
  $('#delivery').className = 'delivery ' + mode;
  $('#delivery').textContent = [message[mode], retainedNote(rep), ...(rep.delivery?.reasons || [])].filter(Boolean).join(' ');
  $('#reportActions').hidden = !rep.reports;
  $('#dlImage').hidden = $('#btnReveal').hidden = !canApprove(rep);
  $('#dlImage').textContent = mode === 'confirm' ? '确认并保存副本' : '保存脱敏图';
  $('#dlImage').onclick = () => deliver(rep, 'image');
  $('#btnReveal').onclick = () => deliver(rep, 'folder');
  $('#dlTxt').onclick = () => deliver(rep, 'txt');
  $('#dlJson').onclick = () => deliver(rep, 'json');

  $('#metadataComparison').innerHTML = metadataComparison(rep.metadata);
  $('#reportExport').innerHTML = `
    导出文件 <code>${esc(rep.export.name.slice(0, 18))}…</code><br>
    原图 SHA-256 <code>${esc((rep.export.source_sha256 || '').slice(0, 10))}…</code>`;
}

function showAfter(rep) {
  $('#afterImg').src = rep.output_url;

  const redact = rep.plan_items;
  const hasQr = state.detections.some((d) => d.kind === 'qr');
  const cap = $('#afterCap');
  if (rep.delivery.mode === 'confirm') {
    cap.className = 'after-cap warn';
    cap.textContent = '复核预览（最长边 1600 像素） · ' + rep.delivery.reasons.join('，') + '。请检查整图。';
  } else if (!hasQr) {
    // 没有检出码 ≠ 图上没有码。拍屏幕的码解不出，检测器不会报，
    // 这时写"已遮盖 N 处"会给人"全干净了"的错觉，必须把这句话补上。
    cap.className = 'after-cap warn';
    cap.innerHTML = `<b>已遮盖 ${redact} 处</b>　·　本图未检出二维码——`
      + `若图上其实有码（拍屏幕很常见），它不会被自动处理，请用「手动补框」补上`;
  } else {
    cap.className = 'after-cap';
    cap.innerHTML = `<b>已遮盖 ${redact} 处</b>　·　原图未被修改，这是另存的副本`;
  }
}

function showCompare(outputUrl) {
  $('#cmpBefore').src = state.info.image_url;
  $('#cmpAfter').src = `${outputUrl}`;
  $('#cmpRange').value = state.split;
}

function applyClip(percent) {
  state.split = percent;
  const view = $('#viewport');
  const split = visibleSplit(percent, view.scrollLeft, view.clientWidth, $('#photoStage').clientWidth);
  $('#cmpClip').style.clipPath = 'inset(0 ' + (100 - split) + '% 0 0)';
  $('#cmpHandle').style.left = split + '%';
  $('#cmpRange').setAttribute('aria-valuetext', '原图占当前视野 ' + percent + '%');
}

/* ---------------- 视图切换 ---------------- */

function setView(view) {
  if (view !== 'detect' && !canApprove(state.result)) view = 'detect';
  if (view === 'compare' && $('#cmpAfter').getAttribute('src') !== state.result.output_url) {
    showCompare(state.result.output_url);
  }
  state.view = view;
  updateManualTools();
  document.querySelectorAll('.tab[data-view]').forEach((t) => {
    const active = t.dataset.view === view;
    t.classList.toggle('active', active);
    t.setAttribute('aria-pressed', String(active));
  });
  $('#jumpPanel').textContent = !state.result ? '生成选项' :
    canApprove(state.result) ? '复检与保存' : '查看暂停原因';
  $('#wrap').hidden = view !== 'detect';
  $('#afterWrap').hidden = view !== 'after';
  $('#cmpStage').hidden = view !== 'compare';
  $('#zoomTools').hidden = !state.detected;
  if (state.detected) {
    $('#viewport').setAttribute('aria-label', {detect:'原图和遮盖区域', after:'处理后预览', compare:'对比原图和处理后预览'}[view]);
    refreshClip();
  }
  $('#afterView').hidden = view !== 'after';
  $('#compare').hidden = view !== 'compare';
}

/* ---------------- 上传 ---------------- */

async function uploadFiles(files) {
  if (!files.length || state.working || batch.length) return;
  if (files.length > 8 || files.some(file => file.size > 40 * 1024 * 1024)) {
    toast('每次最多 8 张，每张不超过 40 MB', true);
    return;
  }
  if (state.analysisId && !await releaseCurrent()) return;
  if (files.length > 1) {
    batch = files.map(file => ({ ...newReview(), file, title: file.name }));
    await openReview(batch[0]);
    return;
  }
  state = { ...newReview(), title: files[0].name, file: files[0] };
  resetView();
  await detect(files[0]);
}

/* ---------------- 初始化 ---------------- */

async function releaseCurrent() {
  if (state.result && !confirm('更换图片将清除上一张的本机临时文件。已保存需要的副本和报告？')) return false;
  return clearReviews([state.analysisId], true);
}

async function cleanupStatus(analysis_id) {
  const result = await api('/api/cleanup', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({analysis_id}),
  });
  if (result.cleared === true || result.already_cleared === true) return 'cleared';
  if (result.unknown === true && result.cleared === false && result.already_cleared === false) return 'unknown';
  return 'failed';
}

// Once cleanup starts, some previews may no longer exist. Keep only failed
// IDs in the retry action and never leave the page until every removal succeeds.
async function clearReviews(ids, replacing = false) {
  if (state.working) return;
  const retry = $('#retryCleanup');
  retry.disabled = true;
  busy(true, '正在清理本机文件…');
  const pending = [];
  try {
    for (const analysis_id of ids) {
      try {
        if (await cleanupStatus(analysis_id) !== 'cleared') pending.push(analysis_id);
      } catch {
        pending.push(analysis_id);
      }
    }
  } finally {
    busy(false);
    retry.disabled = false;
  }
  if (!pending.length) {
    if (!replacing) {
      try { sessionStorage.setItem('cleanupComplete', '1'); } catch { /* Optional notice. */ }
      leavingAfterCleanup = true;
      location.replace(location.pathname);
    }
    return true;
  }
  $('main').hidden = true;
  $('#cleanupRetry').hidden = false;
  $('#cleanupMessage').textContent =
    `还有 ${pending.length} 条记录未确认清除。请关闭占用文件的程序，检查本地服务后重试。请勿刷新页面。`;
  retry.onclick = () => clearReviews(pending);
  retry.focus();
  return false;
}

function cleanup() {
  if (!state.analysisId || state.working) return;
  if (!confirm('清除当前上传副本、临时脱敏图和报告？请先保存需要的文件。原图和已下载的文件不受影响。')) return;
  return clearReviews([state.analysisId]);
}

function init() {
  window.addEventListener('beforeunload', warnBeforeLeave);
  try {
    if (sessionStorage.getItem('cleanupComplete')) {
      sessionStorage.removeItem('cleanupComplete');
      toast('本次临时记录已清除，另存的文件不受影响');
    }
  } catch { /* Browsers may disable session storage. */ }
  $('#cleanup').onclick = cleanup;
  $('#darkBackdrop').onchange = ev => setBackdrop(state.info?.has_transparency === true, ev.target.checked);
  setupBatch();
  setupReview();
  $('#zoomIn').onclick = () => zoomTo(state.zoom + 0.5);
  $('#zoomOut').onclick = () => zoomTo(state.zoom - 0.5);
  $('#zoomReset').onclick = () => zoomTo(1, [0.5, 0.5]);
  $('#coverQr').onclick = () => {
    const boxes = state.result?.undecoded_qr || [];
    if (!boxes.length) return;
    editManual([...state.manual, ...boxes.map(bbox => ({bbox, method: 'solid'}))]);
    toast('已补框，请重新生成脱敏副本');
  };
  loadSamples()
    .then((samples) => {
      // 深链：?s=demo-03 直接打开某个案例。**必须在图库加载完之后**，
      // 否则 state.samples 还是空的，找谁都找不到（第一版就踩在这）。
      const params = new URLSearchParams(location.search);
      if (batch.length || state.working || state.sourceId) return;
      const auto = params.get('s');
      if (!auto) return;
      const hit = samples.find((x) => x.id === auto);
      if (hit) {
        state.autoRun = params.get('run') === '1';
        choose(`sample:${hit.id}`, hit.title);
      }
    })
    .catch((e) => toast(e.message, true));
  refreshStatus();

  const fileInput = $('#file');
  fileInput.addEventListener('change', () => {
    const files = Array.from(fileInput.files);
    fileInput.value = '';
    uploadFiles(files);
  });

  const drop = $('#drop');
  ['dragenter', 'dragover'].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault(); drop.classList.add('over');
  }));
  ['dragleave', 'drop'].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault(); drop.classList.remove('over');
  }));
  drop.addEventListener('drop', (e) => {
    uploadFiles(Array.from(e.dataTransfer.files));
  });

  $('#method').addEventListener('change', (e) => {
    const solidNote = '人脸、码区、票据编号、护照号、驾驶证号、学号、病历号、就诊号、社保号、医保号、保单号、银行卡号、密码和验证码选中后始终实心遮盖。';
    const notes = {
      solid: '纯色块：整块覆盖，仍需检查覆盖范围。',
      mosaic: solidNote,
      blur: solidNote,
    };
    state.method = e.target.value;
    state.methodNote = notes[e.target.value] || '';
    bumpRevision('遮盖方式已变化，旧复检报告已失效');
    updateHint();
  });
  $('#btnProcess').addEventListener('click', process);
  $('#cmpRange').addEventListener('input', (e) => applyClip(Number(e.target.value)));

  document.querySelectorAll('.tab[data-view]').forEach((t) => {
    t.addEventListener('click', () => setView(t.dataset.view));
  });

  setupManual();
  updateHint();

}

document.addEventListener('DOMContentLoaded', init);
