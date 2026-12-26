'use strict';

// Snapshots share unchanged boxes. Edits always replace a box instead of mutating it.
function boxSnapshot() {
  return {manual: state.manual, activeBox: state.activeBox};
}

function editManual(boxes, selected = -1, continuing = false) {
  if (!continuing) {
    state.undo.push(boxSnapshot());
    if (state.undo.length > 40) state.undo.shift();
  }
  state.redo = [];
  state.manual = boxes;
  state.activeBox = selected;
  bumpRevision('补框已变化，请重新生成副本');
}

function stepManual(back) {
  const from = back ? state.undo : state.redo;
  if (!from.length) return;
  (back ? state.redo : state.undo).push(boxSnapshot());
  Object.assign(state, from.pop());
  bumpRevision('补框已变化，请重新生成副本');
}

function updateViewportFocus() {
  const editing = state.detected && state.manualMode && state.view === 'detect';
  const view = $('#viewport');
  view.tabIndex = state.zoom > 1 || (editing && state.manual.length) ? 0 : -1;
  if (editing) view.setAttribute('aria-describedby', 'manualKeys boxStatus');
  else view.removeAttribute('aria-describedby');
}

function updateManualTools() {
  const n = state.manual.length;
  $('#btnUndo').hidden = !state.undo.length;
  $('#btnRedo').hidden = !state.redo.length;
  $('#btnClearManual').hidden = !n;
  $('#deleteBox').hidden = state.activeBox < 0;
  const editing = state.detected && state.manualMode && state.view === 'detect';
  $('#manualTools').hidden = !editing;
  updateViewportFocus();
  const selected = state.manual[state.activeBox];
  $('#boxStatus').textContent = editing && selected
    ? `第 ${state.activeBox + 1} / ${n} 个框 · 左上角 ${selected.bbox.slice(0, 2).join(', ')} · ${selected.bbox.slice(2).join(' × ')} 像素`
    : '';
  const btn = $('#btnManual');
  btn.disabled = !state.detected;
  btn.textContent = n ? '手动补框 · ' + n : '手动补框';
  btn.classList.toggle('has', !!n);
  btn.classList.toggle('active', editing);
  btn.setAttribute('aria-pressed', String(editing));
}

function drawManualBoxes(svg, addBox) {
  state.manual.forEach((box, i) => {
    const rect = addBox(box.bbox, '#7c3aed', i !== state.activeBox, '手动 ' + (i + 1));
    rect.dataset.box = i;
    if (state.manualMode) {
      rect.setAttribute('fill', 'rgba(124,58,237,0.09)');
      rect.style.cursor = 'move';
    }
  });
  const selected = state.manual[state.activeBox];
  if (!selected || !state.manualMode) return;
  const [x, y, w, h] = selected.bbox;
  for (const corner of ['nw', 'ne', 'sw', 'se']) {
    const dot = document.createElementNS(svg.namespaceURI, 'circle');
    dot.dataset.box = state.activeBox;
    dot.dataset.corner = corner;
    dot.setAttribute('cx', corner.endsWith('w') ? x : x + w);
    dot.setAttribute('cy', corner.startsWith('n') ? y : y + h);
    dot.setAttribute('r', 1);
    dot.setAttribute('stroke', '#7c3aed');
    dot.setAttribute('stroke-width', 10);
    dot.setAttribute('vector-effect', 'non-scaling-stroke');
    dot.style.cursor = corner + '-resize';
    svg.appendChild(dot);
  }
}

const clamp = (v, low, high) => Math.max(low, Math.min(high, v));

// Work in source pixels even when the canvas is zoomed and scrolled.
function centerBox(width, height, canvas, view) {
  if (width < 3 || height < 3 || !canvas.width || !canvas.height) return null;
  const axis = (total, start, size, low, high) => {
    const left = Math.max(0, (low - start) / size);
    const right = Math.min(1, (high - start) / size);
    const length = Math.max(3, Math.round((right - left) * total / 5));
    return [clamp(Math.round(((left + right) * total - length) / 2), 0, total - length), length];
  };
  const [x, w] = axis(width, canvas.left, canvas.width, view.left, view.right);
  const [y, h] = axis(height, canvas.top, canvas.height, view.top, view.bottom);
  return [x, y, w, h];
}

function canEditBoxes() {
  return state.detected && !state.working && state.manualMode && state.view === 'detect';
}

function addCenterBox() {
  if (!canEditBoxes()) return;
  const view = $('#viewport');
  const bbox = centerBox(state.width, state.height, $('#wrap').getBoundingClientRect(),
                         view.getBoundingClientRect());
  if (!bbox) return toast('图片太小，无法添加至少 3 × 3 像素的补框', true);
  editManual([...state.manual, {bbox, method:'solid'}], state.manual.length);
  view.focus();
}

let lastKeyEdit;
function boxKey(ev) {
  const n = state.manual.length;
  if (!canEditBoxes() || !n || ev.altKey || ev.metaKey) return;
  const index = state.activeBox;
  if (ev.key === 'PageUp' || ev.key === 'PageDown') {
    ev.preventDefault();
    state.activeBox = ev.key === 'PageUp' ? (Math.max(index, 0) + n - 1) % n : (index + 1) % n;
    drawOverlay();
  } else {
    const offset = {ArrowLeft:[-1, 0], ArrowRight:[1, 0], ArrowUp:[0, -1], ArrowDown:[0, 1]}[ev.key];
    if (!offset || index < 0) return;
    ev.preventDefault();
    const original = state.manual[index].bbox;
    const delta = offset.map(v => v * (ev.ctrlKey ? 10 : 1));
    const bbox = dragBox({start:[0, 0], original, corner:ev.shiftKey ? 'se' : null},
                         delta, state.width, state.height);
    if (original.every((v, i) => v === bbox[i])) return;
    const boxes = state.manual.slice();
    boxes[index] = {...boxes[index], bbox};
    // A held arrow is one undo step. Each real change still invalidates the old export.
    editManual(boxes, index, ev.repeat && lastKeyEdit === state.manual);
    lastKeyEdit = boxes;
  }
  $('#overlay rect[data-box="' + state.activeBox + '"]')?.scrollIntoView({block:'nearest', inline:'nearest'});
}

function dragBox(drag, point, width, height) {
  const [sx, sy] = drag.start;
  const [px, py] = point;
  if (!drag.original) {
    return [Math.min(sx, px), Math.min(sy, py), Math.abs(px - sx), Math.abs(py - sy)];
  }
  const [x, y, w, h] = drag.original;
  const dx = px - sx, dy = py - sy;
  if (!drag.corner) {
    return [clamp(x + dx, 0, width - w), clamp(y + dy, 0, height - h), w, h];
  }
  const west = drag.corner.endsWith('w'), north = drag.corner.startsWith('n');
  const left = west ? clamp(x + dx, 0, x + w - 3) : x;
  const top = north ? clamp(y + dy, 0, y + h - 3) : y;
  const right = west ? x + w : clamp(x + w + dx, x + 3, width);
  const bottom = north ? y + h : clamp(y + h + dy, y + 3, height);
  return [left, top, right - left, bottom - top];
}

function setupManual() {
  const wrap = $('#wrap');
  let drag = null;
  function point(ev) {
    const rect = wrap.getBoundingClientRect();
    return [
      clamp(Math.round((ev.clientX - rect.left) / rect.width * state.width), 0, state.width),
      clamp(Math.round((ev.clientY - rect.top) / rect.height * state.height), 0, state.height),
    ];
  }

  wrap.addEventListener('pointerdown', ev => {
    if (drag || ev.button !== 0 || !canEditBoxes()) return;
    ev.preventDefault();
    wrap.setPointerCapture(ev.pointerId);
    const index = Number(ev.target.dataset.box ?? -1);
    const preview = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
    preview.setAttribute('fill', 'rgba(124,58,237,.15)');
    preview.setAttribute('stroke', '#7c3aed');
    preview.setAttribute('stroke-width', 2);
    preview.setAttribute('vector-effect', 'non-scaling-stroke');
    $('#overlay').appendChild(preview);
    drag = {id: ev.pointerId, start: point(ev), index, original: state.manual[index]?.bbox,
            corner: ev.target.dataset.corner, preview, owner: state, revision: state.revision};
  });

  wrap.addEventListener('pointermove', ev => {
    if (drag?.id !== ev.pointerId) return;
    const box = dragBox(drag, point(ev), state.width, state.height);
    ['x', 'y', 'width', 'height'].forEach((key, i) => drag.preview.setAttribute(key, box[i]));
  });

  function cancelDrag() {
    drag?.preview.remove();
    drag = null;
  }
  wrap.addEventListener('lostpointercapture', cancelDrag);
  wrap.addEventListener('pointercancel', cancelDrag);
  wrap.addEventListener('pointerup', ev => {
    if (drag?.id !== ev.pointerId) return;
    const current = drag;
    cancelDrag();
    if (state !== current.owner || state.revision !== current.revision || !canEditBoxes()) return;
    const bbox = dragBox(current, point(ev), state.width, state.height);
    const {index, original} = current;
    if (!original) {
      if (bbox[2] < 3 || bbox[3] < 3) {
        state.activeBox = -1;
        drawOverlay();
        return;
      }
      editManual([...state.manual, {bbox, method: 'solid'}], state.manual.length);
    } else if (original.every((v, i) => v === bbox[i])) {
      state.activeBox = index;
      drawOverlay();
    } else {
      const boxes = state.manual.slice();
      boxes[index] = {...boxes[index], bbox};
      editManual(boxes, index);
    }
    $('#viewport').focus({preventScroll:true});
  });

  $('#btnManual').onclick = ev => {
    if (!state.detected) return toast('请先完成检测');
    state.manualMode = state.view !== 'detect' || !state.manualMode;
    wrap.classList.toggle('adding', state.manualMode);
    setView('detect');
    drawOverlay();
    if (!ev.detail && state.manualMode) $(state.manual.length ? '#viewport' : '#addBox').focus();
  };
  $('#addBox').onclick = addCenterBox;
  $('#viewport').addEventListener('focus', () => {
    if (canEditBoxes() && state.manual.length && state.activeBox < 0) {
      state.activeBox = 0;
      drawOverlay();
    }
  });
  $('#viewport').addEventListener('keydown', ev => {
    if (!drag && ev.target === ev.currentTarget) boxKey(ev);
  });
  $('#viewport').addEventListener('keyup', () => { lastKeyEdit = null; });
  $('#viewport').addEventListener('blur', () => { lastKeyEdit = null; });
  $('#btnUndo').onclick = () => stepManual(true);
  $('#btnRedo').onclick = () => stepManual(false);
  $('#btnClearManual').onclick = () => editManual([]);
  $('#deleteBox').onclick = () => {
    if (!canEditBoxes() || state.activeBox < 0) return;
    const boxes = state.manual.filter((_, i) => i !== state.activeBox);
    editManual(boxes, Math.min(state.activeBox, boxes.length - 1));
    $(boxes.length ? '#viewport' : '#addBox').focus();
  };
  document.addEventListener('keydown', ev => {
    if (!state.detected || state.working || state.view !== 'detect' || ev.repeat) return;
    if (ev.key === 'Escape' && state.manualMode) {
      if (drag) return cancelDrag();
      $('#btnManual').click();
      $('#btnManual').focus();
      return;
    }
    if (drag || ev.target.matches('input, select, textarea, [contenteditable]')) return;
    const key = ev.key.toLowerCase();
    if ((ev.ctrlKey || ev.metaKey) && (key === 'z' || key === 'y')) {
      ev.preventDefault();
      stepManual(key === 'z' && !ev.shiftKey);
    } else if (ev.key === 'Delete' && ev.target === $('#viewport') && canEditBoxes() && state.activeBox >= 0) {
      $('#deleteBox').click();
    }
  });
}
