const DECK_COLS = 3;
const DECK_ROWS = 4;
const DRAFT_KEY = 'ot2-draft-placements';

const state = {
  itemTypes: [],
  placements: [], // { id, itemTypeId, col, row }  col/row = anchor (min corner), 1-indexed
  armedTypeId: null,
};

const el = {
  catalogList: document.getElementById('catalogList'),
  deckGrid: document.getElementById('deckGrid'),
  placedList: document.getElementById('placedList'),
  armedHint: document.getElementById('armedHint'),
  addItemForm: document.getElementById('addItemForm'),
  loadLayoutSelect: document.getElementById('loadLayoutSelect'),
  saveLayoutBtn: document.getElementById('saveLayoutBtn'),
  clearDeckBtn: document.getElementById('clearDeckBtn'),
  exportBtn: document.getElementById('exportBtn'),
  toast: document.getElementById('toast'),

  simFileSelect: document.getElementById('simFileSelect'),
  simPasteToggle: document.getElementById('simPasteToggle'),
  simPasteArea: document.getElementById('simPasteArea'),
  simParsePasteBtn: document.getElementById('simParsePasteBtn'),
  simApplyLayoutBtn: document.getElementById('simApplyLayoutBtn'),
  simEmptyNote: document.getElementById('simEmptyNote'),
  simPlayerCompact: document.getElementById('simPlayerCompact'),
  simLogDetails: document.getElementById('simLogDetails'),
  simPrevBtn: document.getElementById('simPrevBtn'),
  simNextBtn: document.getElementById('simNextBtn'),
  simPlayBtn: document.getElementById('simPlayBtn'),
  simStepCounter: document.getElementById('simStepCounter'),
  simPhaseLabel: document.getElementById('simPhaseLabel'),
  simCurrentAction: document.getElementById('simCurrentAction'),
  simSlider: document.getElementById('simSlider'),
  simStepList: document.getElementById('simStepList'),

  swapPipettesBtn: document.getElementById('swapPipettesBtn'),
  pipetteLeft: document.getElementById('pipetteLeft'),
  pipetteRight: document.getElementById('pipetteRight'),
};

const PIPETTES = {
  p300: { id: 'p300', name: 'P300 8-Channel', channels: 8, color: '#81b29a' },
  p20: { id: 'p20', name: 'P20 8-Channel', channels: 8, color: '#4fa39a' },
};

const pipetteState = {
  tips: { p300: 0, p20: 0 },
  side: { left: 'p300', right: 'p20' },
};

const simState = {
  steps: [],
  index: -1,
  detectedDeck: new Map(), // slot -> labware name
  tipTimeline: [], // parallel to steps: {p300, p20} tip counts after this step
  playing: false,
  timer: null,
};

const slotEls = new Map(); // "col,row" -> DOM element

function slotKey(col, row) { return `${col},${row}`; }
function slotNumber(col, row) { return (row - 1) * DECK_COLS + col; }

function getItemType(id) {
  return state.itemTypes.find(t => t.id === id);
}

function footprintCells(itemType, col, row) {
  const cells = [];
  for (let dx = 0; dx < itemType.width; dx++) {
    for (let dy = 0; dy < itemType.height; dy++) {
      cells.push({ col: col + dx, row: row + dy });
    }
  }
  return cells;
}

function inBounds(cell) {
  return cell.col >= 1 && cell.col <= DECK_COLS && cell.row >= 1 && cell.row <= DECK_ROWS;
}

function occupiedMap(excludeId = null) {
  const map = new Map();
  for (const p of state.placements) {
    if (p.id === excludeId) continue;
    const type = getItemType(p.itemTypeId);
    if (!type) continue;
    for (const cell of footprintCells(type, p.col, p.row)) {
      map.set(slotKey(cell.col, cell.row), p.id);
    }
  }
  return map;
}

function footprintValid(itemType, col, row, excludeId = null) {
  const cells = footprintCells(itemType, col, row);
  if (!cells.every(inBounds)) return false;
  const occ = occupiedMap(excludeId);
  return cells.every(c => !occ.has(slotKey(c.col, c.row)));
}

function toast(msg) {
  el.toast.textContent = msg;
  el.toast.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.toast.classList.remove('show'), 2200);
}

function saveDraft() {
  localStorage.setItem(DRAFT_KEY, JSON.stringify(state.placements));
}

function loadDraft() {
  try {
    const raw = localStorage.getItem(DRAFT_KEY);
    if (!raw) return null;
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

// ---------- Catalog ----------

function renderCatalog() {
  el.catalogList.innerHTML = '';
  for (const type of state.itemTypes) {
    const item = document.createElement('div');
    item.className = 'catalog-item' + (state.armedTypeId === type.id ? ' armed' : '');
    item.dataset.id = type.id;

    const swatch = document.createElement('div');
    swatch.className = 'swatch';
    swatch.style.background = type.color;

    const info = document.createElement('div');
    info.className = 'catalog-item-info';
    info.innerHTML = `
      <div class="catalog-item-name">${escapeHtml(type.name)}</div>
      <div class="catalog-item-meta">${escapeHtml(type.category)} &middot; ${type.width * type.height} slot${type.width * type.height > 1 ? 's' : ''} (${type.width}&times;${type.height})</div>
    `;

    const removeBtn = document.createElement('button');
    removeBtn.className = 'catalog-item-remove';
    removeBtn.textContent = '✕';
    removeBtn.title = 'Delete item type';
    removeBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      deleteItemType(type.id);
    });

    item.appendChild(swatch);
    item.appendChild(info);
    item.appendChild(removeBtn);

    item.addEventListener('click', () => toggleArmed(type.id));
    el.catalogList.appendChild(item);
  }
}

function toggleArmed(typeId) {
  state.armedTypeId = state.armedTypeId === typeId ? null : typeId;
  renderCatalog();
  updateArmedHint();
  document.body.classList.toggle('placing', !!state.armedTypeId);
  clearHoverClasses();
}

function updateArmedHint() {
  if (!state.armedTypeId) {
    el.armedHint.textContent = '';
    return;
  }
  const type = getItemType(state.armedTypeId);
  el.armedHint.textContent = `Placing: ${type.name} (${type.width}×${type.height}) — click a highlighted slot. Esc to cancel.`;
}

async function deleteItemType(typeId) {
  if (state.placements.some(p => p.itemTypeId === typeId)) {
    toast('Remove placed instances of this item before deleting its type.');
    return;
  }
  if (!confirm('Delete this item type from the catalog?')) return;
  const type = getItemType(typeId);
  if (!type.local) {
    const res = await fetch(`/api/item-types/${encodeURIComponent(typeId)}`, { method: 'DELETE' });
    if (!res.ok) {
      toast('Could not delete item type.');
      return;
    }
  }
  state.itemTypes = state.itemTypes.filter(t => t.id !== typeId);
  if (state.armedTypeId === typeId) state.armedTypeId = null;
  renderCatalog();
}

el.addItemForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const name = document.getElementById('newItemName').value.trim();
  const category = document.getElementById('newItemCategory').value.trim();
  const width = parseInt(document.getElementById('newItemWidth').value, 10);
  const height = parseInt(document.getElementById('newItemHeight').value, 10);
  const color = document.getElementById('newItemColor').value;

  if (!name) return;
  if (width > DECK_COLS || height > DECK_ROWS) {
    toast(`Footprint can't exceed the deck (${DECK_COLS}×${DECK_ROWS}).`);
    return;
  }

  const res = await fetch('/api/item-types', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, category, width, height, color }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    toast(body.error || 'Could not add item type.');
    return;
  }
  const newType = await res.json();
  state.itemTypes.push(newType);
  renderCatalog();
  el.addItemForm.reset();
  document.getElementById('newItemWidth').value = 1;
  document.getElementById('newItemHeight').value = 1;
  document.getElementById('newItemColor').value = '#c44536';
  toast(`Added "${newType.name}" to catalog.`);
});

// ---------- Pipettes ----------

function renderPipetteMount(el2, side) {
  const pipetteId = pipetteState.side[side];
  const pipette = PIPETTES[pipetteId];
  const tips = pipetteState.tips[pipetteId];

  const tipEls = Array.from({ length: pipette.channels }, (_, i) =>
    `<span class="pipette-tip${i < tips ? ' filled' : ''}"></span>`
  ).join('');

  el2.innerHTML = `
    <div class="pipette-name">${escapeHtml(pipette.name)}</div>
    <div class="pipette-body" style="background:${pipette.color}22; border-color:${pipette.color}">
      <div class="pipette-tips">${tipEls}</div>
    </div>
    <div class="pipette-count${tips > 0 ? ' active' : ''}">${tips} / ${pipette.channels} tips</div>
  `;
}

function renderPipettes() {
  renderPipetteMount(el.pipetteLeft, 'left');
  renderPipetteMount(el.pipetteRight, 'right');
}

el.swapPipettesBtn.addEventListener('click', () => {
  const { left, right } = pipetteState.side;
  pipetteState.side.left = right;
  pipetteState.side.right = left;
  renderPipettes();
});

// ---------- Deck grid ----------

function renderDeckSkeleton() {
  el.deckGrid.innerHTML = '';
  slotEls.clear();
  for (let row = 1; row <= DECK_ROWS; row++) {
    for (let col = 1; col <= DECK_COLS; col++) {
      const displayRow = DECK_ROWS + 1 - row;
      const cell = document.createElement('div');
      cell.className = 'slot';
      cell.style.gridColumn = String(col);
      cell.style.gridRow = String(displayRow);
      cell.dataset.col = col;
      cell.dataset.row = row;

      const num = document.createElement('span');
      num.className = 'slot-number';
      num.textContent = slotNumber(col, row);
      cell.appendChild(num);

      cell.addEventListener('mouseenter', () => onSlotHover(col, row));
      cell.addEventListener('mouseleave', clearHoverClasses);
      cell.addEventListener('click', () => onSlotClick(col, row));

      el.deckGrid.appendChild(cell);
      slotEls.set(slotKey(col, row), cell);
    }
  }
}

function clearHoverClasses() {
  for (const cell of slotEls.values()) {
    cell.classList.remove('hover-ok', 'hover-bad');
  }
}

function onSlotHover(col, row) {
  if (!state.armedTypeId) return;
  clearHoverClasses();
  const type = getItemType(state.armedTypeId);
  if (!type) return;
  const cells = footprintCells(type, col, row);
  const ok = footprintValid(type, col, row);
  for (const c of cells) {
    if (!inBounds(c)) continue;
    const cellEl = slotEls.get(slotKey(c.col, c.row));
    if (cellEl) cellEl.classList.add(ok ? 'hover-ok' : 'hover-bad');
  }
}

function onSlotClick(col, row) {
  if (!state.armedTypeId) {
    toast('Select an item from the catalog first.');
    return;
  }
  const type = getItemType(state.armedTypeId);
  if (!footprintValid(type, col, row)) {
    toast("That doesn't fit — out of bounds or overlapping another item.");
    return;
  }
  state.placements.push({
    id: 'p_' + Math.random().toString(36).slice(2, 10),
    itemTypeId: type.id,
    col, row,
  });
  saveDraft();
  renderPlacedOverlay();
  renderPlacedList();
  clearHoverClasses();
}

function renderPlacedOverlay() {
  el.deckGrid.querySelectorAll('.placed-block').forEach(n => n.remove());
  for (const p of state.placements) {
    const type = getItemType(p.itemTypeId);
    if (!type) continue;
    const block = document.createElement('div');
    block.className = 'placed-block';
    block.style.background = type.color;

    const colStart = p.col;
    const rowStart = DECK_ROWS + 2 - p.row - type.height; // 6 - row - height for DECK_ROWS=4
    block.style.gridColumn = `${colStart} / span ${type.width}`;
    block.style.gridRow = `${rowStart} / span ${type.height}`;

    const label = document.createElement('div');
    label.textContent = type.name;
    block.appendChild(label);

    const x = document.createElement('span');
    x.className = 'remove-x';
    x.textContent = '✕';
    block.appendChild(x);

    block.title = 'Click to remove';
    block.addEventListener('click', (e) => {
      e.stopPropagation();
      removePlacement(p.id);
    });

    el.deckGrid.appendChild(block);
  }
}

function removePlacement(id) {
  state.placements = state.placements.filter(p => p.id !== id);
  saveDraft();
  renderPlacedOverlay();
  renderPlacedList();
}

function renderPlacedList() {
  el.placedList.innerHTML = '';
  if (state.placements.length === 0) {
    el.placedList.innerHTML = '<div class="empty-note">No items placed yet.</div>';
    return;
  }
  for (const p of state.placements) {
    const type = getItemType(p.itemTypeId);
    if (!type) continue;
    const cells = footprintCells(type, p.col, p.row);
    const slotNums = cells.map(c => slotNumber(c.col, c.row)).sort((a, b) => a - b);

    const row = document.createElement('div');
    row.className = 'placed-list-item';
    row.innerHTML = `
      <span class="swatch" style="background:${type.color}"></span>
      <span class="name">${escapeHtml(type.name)}</span>
      <span class="slot-tag">Slot${slotNums.length > 1 ? 's' : ''} ${slotNums.join(', ')}</span>
    `;
    const removeBtn = document.createElement('button');
    removeBtn.textContent = '✕';
    removeBtn.addEventListener('click', () => removePlacement(p.id));
    row.appendChild(removeBtn);
    el.placedList.appendChild(row);
  }
}

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && state.armedTypeId) {
    state.armedTypeId = null;
    document.body.classList.remove('placing');
    renderCatalog();
    updateArmedHint();
    clearHoverClasses();
  }
});

// ---------- Save / Load / Export / Clear ----------

el.clearDeckBtn.addEventListener('click', () => {
  if (state.placements.length === 0) return;
  if (!confirm('Clear all placed items from the deck?')) return;
  state.placements = [];
  saveDraft();
  renderPlacedOverlay();
  renderPlacedList();
});

el.saveLayoutBtn.addEventListener('click', async () => {
  const name = prompt('Save this layout as:');
  if (!name) return;
  const res = await fetch('/api/layouts', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, placements: state.placements }),
  });
  if (!res.ok) {
    toast('Could not save layout.');
    return;
  }
  const body = await res.json();
  toast(`Saved layout "${body.name}".`);
  await refreshLayoutList(body.name);
});

el.loadLayoutSelect.addEventListener('change', async () => {
  const name = el.loadLayoutSelect.value;
  if (!name) return;
  const res = await fetch(`/api/layouts/${encodeURIComponent(name)}`);
  if (!res.ok) {
    toast('Could not load layout.');
    return;
  }
  const body = await res.json();
  const knownIds = new Set(state.itemTypes.map(t => t.id));
  const loaded = (body.placements || []).filter(p => knownIds.has(p.itemTypeId));
  const skipped = (body.placements || []).length - loaded.length;
  state.placements = loaded;
  saveDraft();
  renderPlacedOverlay();
  renderPlacedList();
  toast(skipped ? `Loaded "${name}" (${skipped} item(s) skipped: unknown type).` : `Loaded "${name}".`);
});

async function refreshLayoutList(selectName = '') {
  const res = await fetch('/api/layouts');
  const names = res.ok ? await res.json() : [];
  el.loadLayoutSelect.innerHTML = '<option value="">Load layout&hellip;</option>';
  for (const n of names) {
    const opt = document.createElement('option');
    opt.value = n;
    opt.textContent = n;
    if (n === selectName) opt.selected = true;
    el.loadLayoutSelect.appendChild(opt);
  }
}

el.exportBtn.addEventListener('click', () => {
  const exportData = {
    deck: 'OT-2',
    exportedAt: new Date().toISOString(),
    placements: state.placements.map(p => {
      const type = getItemType(p.itemTypeId);
      const cells = type ? footprintCells(type, p.col, p.row) : [];
      return {
        item: type ? type.name : p.itemTypeId,
        anchorSlot: slotNumber(p.col, p.row),
        occupiedSlots: cells.map(c => slotNumber(c.col, c.row)).sort((a, b) => a - b),
      };
    }),
  };
  const blob = new Blob([JSON.stringify(exportData, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = 'ot2-deck-layout.json';
  a.click();
  URL.revokeObjectURL(url);
});

function escapeHtml(str) {
  const d = document.createElement('div');
  d.textContent = str;
  return d.innerHTML;
}

// ---------- Simulation playback ----------

const LABWARE_MATCHERS = [
  [/trash/i, 'trash'],
  [/tip rack.*300|300.*tip/i, 'tips_300'],
  [/tip rack.*20\b|20.*tip/i, 'tips_20'],
  [/96 well plate|well plate/i, 'well_plate_96'],
  [/tube rack/i, 'tube_rack'],
  [/reservoir|bundle/i, 'reservoir'],
  [/temperature/i, 'temperature_module'],
  [/magnetic|mag mod/i, 'magnetic_module'],
  [/heater|thermocycler/i, 'heater_module'],
];

function mapLabwareToTypeId(labwareName) {
  for (const [re, id] of LABWARE_MATCHERS) {
    if (re.test(labwareName)) return id;
  }
  return null;
}

function slotToColRow(slot) {
  const row = Math.ceil(slot / DECK_COLS);
  const col = slot - (row - 1) * DECK_COLS;
  return { col, row };
}

const SIM_LINE_PATTERNS = [
  {
    type: 'pickup',
    re: /^Picking up tip from (\S+) of (.+) on slot (\d+)$/,
    build: (m) => ({ well: m[1], labware: m[2], slot: parseInt(m[3], 10) }),
  },
  {
    type: 'aspirate',
    re: /^Aspirating ([\d.]+) uL from (\S+) of (.+) on slot (\d+) at ([\d.]+) uL\/sec$/,
    build: (m) => ({ volume: m[1], well: m[2], labware: m[3], slot: parseInt(m[4], 10), rate: m[5] }),
  },
  {
    type: 'dispense',
    re: /^Dispensing ([\d.]+) uL into (\S+) of (.+) on slot (\d+) at ([\d.]+) uL\/sec$/,
    build: (m) => ({ volume: m[1], well: m[2], labware: m[3], slot: parseInt(m[4], 10), rate: m[5] }),
  },
  {
    type: 'drop',
    re: /^Dropping tip into (.+) on slot (\d+)$/,
    build: (m) => ({ labware: m[1], slot: parseInt(m[2], 10) }),
  },
  {
    type: 'mix',
    re: /^Mixing (\d+) times with a volume of ([\d.]+) ul$/,
    build: (m) => ({ times: m[1], volume: m[2] }),
  },
  {
    type: 'phase',
    re: /^Pausing robot operation: About to run (Step [\d.]+): (.+?)\./,
    build: (m) => ({ phaseId: m[1], phaseName: m[2] }),
  },
  {
    type: 'complete',
    re: /^(.+) completed!$/,
    build: (m) => ({ phaseName: m[1] }),
  },
  {
    type: 'section',
    re: /^=== (.+) ===$/,
    build: (m) => ({ label: m[1] }),
  },
];

function parseSimulationLog(text) {
  const lines = text.split(/\r?\n/);
  const steps = [];
  const detectedDeck = new Map();
  const tipTimeline = [];
  let currentPhase = '';
  let activePipetteId = null;
  const tips = { p300: 0, p20: 0 };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) continue;

    let matched = null;
    for (const pattern of SIM_LINE_PATTERNS) {
      const m = line.match(pattern.re);
      if (m) {
        matched = { type: pattern.type, raw: line, ...pattern.build(m) };
        break;
      }
    }
    if (!matched) {
      matched = { type: 'other', raw: line };
    }

    if (matched.type === 'phase') {
      currentPhase = matched.phaseName;
    }
    matched.phase = currentPhase;

    if (matched.slot && matched.labware) {
      if (!detectedDeck.has(matched.slot)) {
        detectedDeck.set(matched.slot, matched.labware);
      }
    }

    if (matched.type === 'pickup') {
      const typeId = mapLabwareToTypeId(matched.labware);
      const pipetteId = typeId === 'tips_300' ? 'p300' : typeId === 'tips_20' ? 'p20' : null;
      if (pipetteId) {
        activePipetteId = pipetteId;
        tips[pipetteId] = PIPETTES[pipetteId].channels;
      }
    } else if (matched.type === 'drop' && activePipetteId) {
      tips[activePipetteId] = 0;
    }

    steps.push(matched);
    tipTimeline.push({ ...tips });
  }

  return { steps, detectedDeck, tipTimeline };
}

function stepIcon(type) {
  return {
    pickup: '⤴', aspirate: '↓', dispense: '↑', drop: '✕',
    mix: '↻', phase: '▶', complete: '✓', section: '§', other: '·',
  }[type] || '·';
}

function stepDescription(step) {
  switch (step.type) {
    case 'pickup': return `Pick up tip: ${step.well} of ${step.labware} (slot ${step.slot})`;
    case 'aspirate': return `Aspirate ${step.volume} µL from ${step.well} of ${step.labware} (slot ${step.slot})`;
    case 'dispense': return `Dispense ${step.volume} µL into ${step.well} of ${step.labware} (slot ${step.slot})`;
    case 'drop': return `Drop tip into ${step.labware} (slot ${step.slot})`;
    case 'mix': return `Mix ${step.times}x at ${step.volume} µL`;
    case 'phase': return `${step.phaseId}: ${step.phaseName}`;
    case 'complete': return `${step.phaseName} completed`;
    case 'section': return step.label;
    default: return step.raw;
  }
}

function renderSimStepList() {
  el.simStepList.innerHTML = '';
  simState.steps.forEach((step, i) => {
    const row = document.createElement('div');
    row.className = `sim-step-row type-${step.type}` + (i === simState.index ? ' current' : '');
    row.innerHTML = `<span class="sim-idx">${i + 1}</span><span>${stepIcon(step.type)} ${escapeHtml(stepDescription(step))}</span>`;
    row.addEventListener('click', () => goToSimStep(i));
    el.simStepList.appendChild(row);
  });
}

function highlightSimSlot(slot) {
  document.querySelectorAll('.slot.sim-active').forEach(s => s.classList.remove('sim-active'));
  if (!slot) return;
  const { col, row } = slotToColRow(slot);
  const cellEl = slotEls.get(slotKey(col, row));
  if (cellEl) cellEl.classList.add('sim-active');
}

function goToSimStep(index) {
  if (index < 0 || index >= simState.steps.length) return;
  simState.index = index;
  const step = simState.steps[index];

  el.simStepCounter.textContent = `Step ${index + 1} / ${simState.steps.length}`;
  el.simPhaseLabel.textContent = step.phase || '';
  el.simCurrentAction.textContent = stepDescription(step);
  el.simSlider.value = index;

  highlightSimSlot(step.slot);

  const tips = simState.tipTimeline[index];
  if (tips) {
    pipetteState.tips.p300 = tips.p300;
    pipetteState.tips.p20 = tips.p20;
    renderPipettes();
  }

  const rows = el.simStepList.children;
  for (let i = 0; i < rows.length; i++) rows[i].classList.toggle('current', i === index);
  if (rows[index]) rows[index].scrollIntoView({ block: 'nearest' });
}

function stopSimPlayback() {
  simState.playing = false;
  clearInterval(simState.timer);
  el.simPlayBtn.textContent = 'Play';
}

function loadParsedSimulation(text) {
  stopSimPlayback();
  const { steps, detectedDeck, tipTimeline } = parseSimulationLog(text);
  if (steps.length === 0) {
    toast('No recognizable simulation steps found in that text.');
    return;
  }
  simState.steps = steps;
  simState.detectedDeck = detectedDeck;
  simState.tipTimeline = tipTimeline;
  simState.index = -1;

  el.simEmptyNote.classList.add('hidden');
  el.simPlayerCompact.classList.remove('hidden');
  el.simLogDetails.classList.remove('hidden');
  el.simApplyLayoutBtn.disabled = detectedDeck.size === 0;
  el.simSlider.max = String(steps.length - 1);

  renderSimStepList();
  goToSimStep(0);
  toast(`Parsed ${steps.length} lines (${detectedDeck.size} slot${detectedDeck.size === 1 ? '' : 's'} detected).`);
}

function applyDetectedLayout() {
  if (simState.detectedDeck.size === 0) return;
  if (state.placements.length && !confirm('Replace the current deck layout with the one detected from this simulation?')) {
    return;
  }

  const newPlacements = [];
  for (const [slot, labwareName] of simState.detectedDeck.entries()) {
    const { col, row } = slotToColRow(slot);
    let typeId = mapLabwareToTypeId(labwareName);

    if (!typeId) {
      typeId = 'detected_' + slot;
      if (!getItemType(typeId)) {
        state.itemTypes.push({
          id: typeId, name: labwareName, category: 'Detected',
          width: 1, height: 1, color: '#5b6270', local: true,
        });
      }
    }
    newPlacements.push({ id: 'p_sim_' + slot, itemTypeId: typeId, col, row });
  }

  state.placements = newPlacements;
  saveDraft();
  renderCatalog();
  renderPlacedOverlay();
  renderPlacedList();
  toast('Applied detected layout to deck.');
}

el.simPasteToggle.addEventListener('click', () => {
  el.simPasteArea.classList.toggle('hidden');
  el.simParsePasteBtn.classList.toggle('hidden');
});

el.simParsePasteBtn.addEventListener('click', () => {
  const text = el.simPasteArea.value;
  if (!text.trim()) {
    toast('Paste some simulation output first.');
    return;
  }
  loadParsedSimulation(text);
});

el.simFileSelect.addEventListener('change', async () => {
  const name = el.simFileSelect.value;
  if (!name) return;
  const res = await fetch(`/api/simulations/${encodeURIComponent(name)}`);
  if (!res.ok) {
    toast('Could not load that simulation file.');
    return;
  }
  const body = await res.json();
  loadParsedSimulation(body.text);
});

el.simApplyLayoutBtn.addEventListener('click', applyDetectedLayout);

el.simPrevBtn.addEventListener('click', () => { stopSimPlayback(); goToSimStep(simState.index - 1); });
el.simNextBtn.addEventListener('click', () => { stopSimPlayback(); goToSimStep(simState.index + 1); });

el.simSlider.addEventListener('input', () => {
  stopSimPlayback();
  goToSimStep(parseInt(el.simSlider.value, 10));
});

el.simPlayBtn.addEventListener('click', () => {
  if (simState.playing) {
    stopSimPlayback();
    return;
  }
  simState.playing = true;
  el.simPlayBtn.textContent = 'Pause';
  simState.timer = setInterval(() => {
    if (simState.index >= simState.steps.length - 1) {
      stopSimPlayback();
      return;
    }
    goToSimStep(simState.index + 1);
  }, 700);
});

async function refreshSimFileList() {
  const res = await fetch('/api/simulations');
  const names = res.ok ? await res.json() : [];
  el.simFileSelect.innerHTML = '<option value="">Load log file&hellip;</option>';
  for (const n of names) {
    const opt = document.createElement('option');
    opt.value = n;
    opt.textContent = n;
    el.simFileSelect.appendChild(opt);
  }
}

// ---------- Init ----------

async function init() {
  renderDeckSkeleton();
  renderPipettes();

  const res = await fetch('/api/item-types');
  state.itemTypes = res.ok ? await res.json() : [];
  renderCatalog();

  const draft = loadDraft();
  if (draft && draft.length) {
    const knownIds = new Set(state.itemTypes.map(t => t.id));
    state.placements = draft.filter(p => knownIds.has(p.itemTypeId));
  } else {
    const trash = getItemType('trash');
    if (trash && footprintValid(trash, 3, 4)) {
      state.placements.push({ id: 'p_trash_default', itemTypeId: 'trash', col: 3, row: 4 });
    }
  }
  renderPlacedOverlay();
  renderPlacedList();
  saveDraft();

  await refreshLayoutList();
  await refreshSimFileList();
}

init();
