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
  const res = await fetch(`/api/item-types/${encodeURIComponent(typeId)}`, { method: 'DELETE' });
  if (!res.ok) {
    toast('Could not delete item type.');
    return;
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

// ---------- Init ----------

async function init() {
  renderDeckSkeleton();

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
}

init();
