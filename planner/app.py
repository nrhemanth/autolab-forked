import sys, os
sys.path.insert(0, os.path.dirname(__file__))

import matplotlib; matplotlib.use('Agg')

from flask import Flask, render_template, request, jsonify
import threading
import uuid
import json
import re
import numpy as np

app = Flask(__name__)

_jobs = {}
_lock = threading.Lock()

DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')
ITEM_TYPES_PATH = os.path.join(DATA_DIR, 'item_types.json')
LAYOUTS_DIR = os.path.join(DATA_DIR, 'layouts')

os.makedirs(LAYOUTS_DIR, exist_ok=True)

DEFAULT_ITEM_TYPES = [
    {"id": "heater_module", "name": "Heater Module", "category": "Module",
     "width": 2, "height": 2, "color": "#e07a5f"},
    {"id": "temperature_module", "name": "Temperature Module", "category": "Module",
     "width": 1, "height": 1, "color": "#f2a65a"},
    {"id": "magnetic_module", "name": "Magnetic Module", "category": "Module",
     "width": 1, "height": 1, "color": "#8e7dbe"},
    {"id": "tips_300", "name": "Tip Rack 300µL", "category": "Tip Rack",
     "width": 1, "height": 1, "color": "#81b29a"},
    {"id": "tips_20", "name": "Tip Rack 20µL", "category": "Tip Rack",
     "width": 1, "height": 1, "color": "#4fa39a"},
    {"id": "reservoir", "name": "Reservoir", "category": "Labware",
     "width": 1, "height": 1, "color": "#5f9dc7"},
    {"id": "well_plate_96", "name": "96-Well Plate", "category": "Labware",
     "width": 1, "height": 1, "color": "#3d6ba3"},
    {"id": "tube_rack", "name": "Tube Rack", "category": "Labware",
     "width": 1, "height": 1, "color": "#7d8597"},
    {"id": "trash", "name": "Trash Bin", "category": "Fixture",
     "width": 1, "height": 1, "color": "#4a4a4a"},
]


def _load_item_types():
    if not os.path.exists(ITEM_TYPES_PATH):
        _save_item_types(DEFAULT_ITEM_TYPES)
        return list(DEFAULT_ITEM_TYPES)
    with _lock:
        with open(ITEM_TYPES_PATH) as f:
            return json.load(f)


def _save_item_types(items):
    with _lock:
        with open(ITEM_TYPES_PATH, 'w') as f:
            json.dump(items, f, indent=2)


def _slugify(name):
    slug = re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')
    return slug or uuid.uuid4().hex[:8]


def _safe_layout_name(name):
    slug = re.sub(r'[^a-zA-Z0-9 _-]+', '', name).strip()
    if not slug:
        raise ValueError('Invalid layout name')
    return slug


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/item-types', methods=['GET'])
def get_item_types():
    return jsonify(_load_item_types())


@app.route('/api/item-types', methods=['POST'])
def add_item_type():
    body = request.get_json(force=True) or {}
    name = (body.get('name') or '').strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    try:
        width = max(1, int(body.get('width', 1)))
        height = max(1, int(body.get('height', 1)))
    except (TypeError, ValueError):
        return jsonify({"error": "width/height must be integers"}), 400

    items = _load_item_types()
    base_id = _slugify(name)
    item_id = base_id
    existing_ids = {i['id'] for i in items}
    suffix = 1
    while item_id in existing_ids:
        suffix += 1
        item_id = f"{base_id}_{suffix}"

    new_item = {
        "id": item_id,
        "name": name,
        "category": (body.get('category') or 'Custom').strip() or 'Custom',
        "width": width,
        "height": height,
        "color": body.get('color') or '#c44536',
    }
    items.append(new_item)
    _save_item_types(items)
    return jsonify(new_item), 201


@app.route('/api/item-types/<item_id>', methods=['DELETE'])
def delete_item_type(item_id):
    items = _load_item_types()
    remaining = [i for i in items if i['id'] != item_id]
    if len(remaining) == len(items):
        return jsonify({"error": "not found"}), 404
    _save_item_types(remaining)
    return jsonify({"ok": True})


@app.route('/api/layouts', methods=['GET'])
def list_layouts():
    names = []
    for fname in sorted(os.listdir(LAYOUTS_DIR)):
        if fname.endswith('.json'):
            names.append(fname[:-5])
    return jsonify(names)


@app.route('/api/layouts/<name>', methods=['GET'])
def get_layout(name):
    try:
        safe = _safe_layout_name(name)
    except ValueError:
        return jsonify({"error": "invalid name"}), 400
    path = os.path.join(LAYOUTS_DIR, f"{safe}.json")
    if not os.path.exists(path):
        return jsonify({"error": "not found"}), 404
    with open(path) as f:
        return jsonify(json.load(f))


@app.route('/api/layouts', methods=['POST'])
def save_layout():
    body = request.get_json(force=True) or {}
    name = (body.get('name') or '').strip()
    try:
        safe = _safe_layout_name(name)
    except ValueError:
        return jsonify({"error": "invalid name"}), 400
    placements = body.get('placements', [])
    path = os.path.join(LAYOUTS_DIR, f"{safe}.json")
    with _lock:
        with open(path, 'w') as f:
            json.dump({"name": safe, "placements": placements}, f, indent=2)
    return jsonify({"ok": True, "name": safe})


@app.route('/api/layouts/<name>', methods=['DELETE'])
def delete_layout(name):
    try:
        safe = _safe_layout_name(name)
    except ValueError:
        return jsonify({"error": "invalid name"}), 400
    path = os.path.join(LAYOUTS_DIR, f"{safe}.json")
    if not os.path.exists(path):
        return jsonify({"error": "not found"}), 404
    os.remove(path)
    return jsonify({"ok": True})


@app.route('/api/simulations', methods=['GET'])
def list_simulations():
    names = []
    for fname in sorted(os.listdir(DATA_DIR)):
        if fname.endswith('.txt') and os.path.isfile(os.path.join(DATA_DIR, fname)):
            names.append(fname)
    return jsonify(names)


@app.route('/api/simulations/<name>', methods=['GET'])
def get_simulation(name):
    fname = os.path.basename(name)
    if not fname.endswith('.txt'):
        return jsonify({"error": "invalid name"}), 400
    path = os.path.join(DATA_DIR, fname)
    if not os.path.isfile(path):
        return jsonify({"error": "not found"}), 404
    with open(path, encoding='utf-8', errors='replace') as f:
        text = f.read()
    return jsonify({"name": fname, "text": text})


if __name__ == '__main__':
    app.run(debug=True, port=5051)
