# Mara Temporal orchestration

Temporal-orchestrated pipeline for Mara's self-driving thin-film lab: an
Opentrons OT-2 (synthesis), a Dobot Magician E6 (transfer), and a Tsuru
gantry + Ocean HDX spectrometer (PL characterization). Lives under
`mara_system/`.

There are **three independent pipelines** here:

- **`MaraBatchWorkflow`** — the real thing. Drives the actual OT-2 over
  HTTP, waits for each film's `TIMER_START` anneal marker, and transfers +
  characterizes it as it comes ready. This is the Temporal replacement for
  the 3-step manual sequence (`preflight_manual.py` → `safe_pickup.py` →
  `pl_characterize.py`) from the real Mara repo.
- **`MaraRunWorkflow`** — a fully-simulated demo/dry-run path (all three
  stages, including a stubbed "synthesis" step) for exercising the
  Temporal wiring without any robot or OT-2 involved at all.
- **`ManualRunWorkflow`** — no robot activities at all. A human does
  synthesis, transfer, PL characterization, and camera characterization
  entirely by hand, and marks each stage done via signals so status
  queries still show per-well progress alongside the automated runs.

## Setup

```powershell
uv sync --extra hardware
```

`--extra hardware` pulls in `dobottcp` and `tsuru`, only needed by
`mara_system.worker` (via `dobot/activities.py`/`tsuru/activities.py`) -- `workflows.py`/
`dashboard.py` stay hardware-free by design (see CLAUDE.md's "determinism
boundary" note), so a plain `uv sync` (no extra) is enough for those, and is
what `docker/dashboard.Dockerfile` uses so it doesn't need the sibling
`../Tsuru` checkout at all. `--extra hardware` pulls in two things that
aren't plain PyPI packages:

- `tsuru` — installed editable from `../Tsuru` (must exist as a sibling
  checkout, exposing the `tsuru_sdk` package; see `pyproject.toml`'s
  `[tool.uv.sources]`).
- The Ocean HDX driver (`mara_system/tsuru/ocean_hdx.py`) needs the vendor
  **OceanDirect SDK** installed system-wide (Ocean Optics' own installer,
  lands in `C:\Program Files\Ocean Optics\OceanDirect SDK\Python`) — `uv
  sync` won't install this for you. Point this venv at it once with a
  `.pth` file:

  ```powershell
  "C:\Program Files\Ocean Optics\OceanDirect SDK\Python" | Out-File -Encoding utf8 .venv\Lib\site-packages\oceandirect_sdk.pth
  ```

  Only needed if you'll actually run `characterize_film` live
  (`MARA_LIVE_HARDWARE=1`) — the dry-run path never imports it at runtime
  in a way that requires the device to be present.

You'll also need a Temporal server running (separate from `uv sync`), either
the ephemeral in-memory dev server:

```powershell
temporal server start-dev
```

or a persistent, Postgres-backed one via Docker (`docker/docker-compose.yml`,
based verbatim on Temporal's own `docker-compose-postgres.yml` -- just with
the UI's host port remapped to 8233 so it lands on the same URL either way),
which also brings up a **containerized dashboard** alongside it:

```powershell
docker compose -f docker/docker-compose.yml up -d
```

Run `temporal server start-dev` or this compose stack, never both -- they'd
both try to bind host port 7233. Nothing else in this repo (`worker.py`,
`batch_starter.py`, ...) needs to know or care which one is running; they
just connect to whatever's listening on `localhost:7233`. Unlike the dev
server, run history persists in the `temporal-postgresql-data` Docker
volume across restarts -- `docker compose -f docker/docker-compose.yml
down` stops the stack without losing it; add `-v` to also drop the volume.

Web UI at http://localhost:8233 either way — useful for watching a run live.

The compose stack's `dashboard` service builds from `docker/
dashboard.Dockerfile` and needs one thing set correctly in `docker/.env`
first: `MARA_HOST_UPLOAD_DIR`, the absolute host path of this repo's
`uploads/` dir (pre-filled for this checkout's own path -- adjust if yours
differs). `mara_system.worker` deliberately isn't containerized here (see
that service's comment in `docker-compose.yml`) -- it needs USB/serial
access to the Tsuru gantry that Docker Desktop on Windows doesn't pass
through to Linux containers, so it keeps running natively
(`uv run python -m mara_system.worker`) on whatever machine is wired to the
lab hardware. `MARA_HOST_UPLOAD_DIR` is what lets that native worker find a
CSV the containerized dashboard saved -- same file, bind-mounted into the
container and referenced by its host path in the workflow input.

## Deck/labware planner

`planner/` is a separate Flask app (originally the standalone
`robot-planning-app` repo, folded in here via `git subtree` so its history is
preserved) for laying out labware on an OT-2 deck and browsing
`opentrons_simulate` logs -- no Temporal/hardware involved. `dashboard.py`
mounts it as a WSGI sub-app (`a2wsgi`) at `/planner`, alongside a shared nav
bar, so both tools live in one process/port with a "Dashboard"/"Planner" tab
switch instead of two separate apps. It works even when Temporal isn't
reachable (see `dashboard.py`'s `lifespan`).

## Layout

```
planner/          standalone Flask deck-layout planner + simulation-log viewer,
                    mounted at /planner by dashboard.py -- no Temporal/hardware dependency
mara_system/
  models.py       well IDs (A1..D4), FilmState/FilmTimings/StageResult
  activities.py   synthesize_film (stub) only -- Dobot/Tsuru activities live in their
                    own per-robot packages below
  workflows.py    FilmWorkflow/MaraRunWorkflow (demo), PickupWorkflow/MaraBatchWorkflow (real),
                    ManualFilmWorkflow/ManualRunWorkflow (manual, no activities)
  worker.py       starts all workers (one task queue per robot)
  starter.py / status.py                -- demo pipeline entry points
  batch_starter.py / batch_status.py    -- real pipeline entry points
  manual_starter.py / manual_status.py  -- manual pipeline entry points
  dashboard.py    FastAPI browser alternative to batch_starter.py + approve_run signal
  dobot/
    activities.py DobotActivities (transfer_film, dobot_test_transfer)
    dobot.py      real Dobot E6 transfer (DobotTCP + waypoints.json)
    *.json        waypoints.json (production) + inline/external/characterize_A1toD4.json
                    (dobot_test.py's separate fixture, see robot_protocols/tests/ below)
  tsuru/
    activities.py TsuruActivities (characterize_film, tsuru_test_park)
    tsuru_gantry.py real Tsuru positioning (tsuru_sdk)
    ocean_hdx.py    real PL spectrum capture (OceanDirect SDK)
    connection.py, tsuru.py -- pre-tsuru_sdk local copies, not imported by tsuru_gantry.py/
      ocean_hdx.py (those go through the external editable `tsuru_sdk` package instead)
  robot_protocols/  reference-only / not wired into the Temporal pipeline (underscore = internal)
    protocols/mara_ot2.py  the actual OT-2 protocol file (uploaded to the robot, not imported here)
    protocols/tsuru_camera_scan.py   standalone camera-scan script (Tsuru gantry + USB webcam via
      OpenCV) -- not part of the Temporal pipeline, see "Standalone robot scripts" below
    protocols/tsuru_pl_grid_scan.py  9-point-per-well PL grid scan -- reference copy carried over
      from the real Mara repo; its `characterize.*`/`hardware.*` imports don't resolve in this repo yet
    kamome/  leftover from the Kamome rig this replaced
    tests/  standalone hardware smoke tests, not part of the Temporal pipeline (dobot_test.py,
      tsuru_test.py, mara_ot2_test.py -- the latter is the old mara_ot2_wiggle.py, renamed here) --
      dobot_test.py/tsuru_test.py are nonetheless imported by dobot/activities.py and
      tsuru/activities.py for the SmokeTestWorkflow activities
    home/  standalone homing scripts + smoke-test fixture (ot2_home.py works as-is;
           dobot_home.py/kamome_home.py are reference-only, same caveat as above)
  ot2/
    runtime.py    CapyClient -- HTTP client for the OT-2's Opentrons API
    preflight.py  camera-snapshot save (snap_deck_photo) -- no prompt here, see approve_run below
    timers.py     TIMER_START marker regex, sample CSV reading
    activities.py upload_and_snap_preflight, start_confirmed_run, get_run_status, list_new_markers
    shared.py     dataclasses passed between MaraBatchWorkflow and its activities
```

## Running the demo (simulated) pipeline

No hardware, no OT-2, nothing physical involved -- good for a first sanity
check that the Temporal wiring works.

```powershell
# terminal 1
uv run python -m mara_system.worker

# terminal 2
uv run python -m mara_system.starter
```

`starter.py` runs all 16 wells (A1..D4) through simulated
synthesize -> transfer -> characterize and prints each film's timing. Grab
the run ID it prints and check on it any time with:

```powershell
uv run python -m mara_system.status <run_id>
```

## Running the real batch pipeline

This drives an actual OT-2 (or the mock robot -- see below), and can drive
the real Dobot + Tsuru + Ocean HDX too.

**1. Start the worker.** By default `transfer_film`/`characterize_film` are
simulated -- nothing physical moves. To drive real hardware:

```powershell
$env:MARA_LIVE_HARDWARE = "1"
$env:DOBOT_IP = "192.168.5.1"              # the arm's real IP
$env:TSURU_PORT = "COM6"                   # the gantry's serial port
$env:TSURU_PLATE_TYPE = "Thinfilm_20"
$env:TSURU_INTEGRATION_US = "500000"       # Ocean HDX integration time
$env:MARA_RESULTS_DIR = "results"          # where PL spectra + summaries land

uv run python -m mara_system.worker
```

In live mode, startup blocks once on a real prompt: *"Cap the probe / block
excitation, then press Enter to capture background..."* for the Ocean HDX
one-time dark-background calibration. Do that before any well gets
characterized.

Leave `MARA_LIVE_HARDWARE` unset (or `"0"`) to keep Dobot/Tsuru/Ocean HDX
simulated while still driving a *real* OT-2 -- useful for testing the
marker-polling logic without touching the arm/gantry.

**2. Start the batch run**, pointed at the real robot (or the real Mara
repo's mock server, `uv run mara-mock-robot`, for a dry run against the
same HTTP API without real hardware):

```powershell
$env:ROBOT_URL = "http://192.168.1.102:31950"
uv run python -m mara_system.batch_starter mara_system/robot_protocols/protocols/mara_ot2.py input\0724_batch_1.csv
```

`samples_csv` needs `sample_id`, `temperature`, `anneal_min` columns
(`temperature` isn't used here -- this pipeline doesn't drive a heater --
but the column is required for compatibility with the CSVs
`preflight_manual.py` already reads). `sample_id` N is assumed to sit at
film-plate spot N in row-major order (sample 1 -> well A1, sample 6 -> well
B2, ... sample 16 -> well D4) -- matches `mara_ot2.py`'s
`set_film_plate_16()` / `BATCH_CSV` layout.

Once the protocol's uploaded, it snaps the same kind of deck photo
`preflight_manual.py` does (saved to `preflight.jpg`) and then **pauses**,
waiting for an `approve_run` signal -- check the photo, then approve from
Temporal's Web UI (Workflow -> Signal) or the CLI:

```powershell
temporal workflow signal --workflow-id <run_id> --name approve_run --input true
```

(`--input false` aborts the run instead.) This replaced an earlier
terminal-prompt design -- there's no longer a `[y/N]` prompt to watch for in
the worker's console for this gate.

As each sample's `TIMER_START` marker fires and its `anneal_min` elapses,
a child workflow transfers and characterizes that well automatically --
no need to run `safe_pickup.py` or `pl_characterize.py` by hand. It waits
10 minutes after the transfer completes before starting characterization,
so the film has time to settle on the characterization plate first. Check
progress any time with:

```powershell
uv run python -m mara_system.batch_status <run_id>
```

## Running the manual pipeline

For when you'd rather do synthesis, transfer, PL characterization, and
camera characterization entirely by hand, but still want per-well progress
tracked and queryable like the automated pipelines. No robot activities are
called -- the worker still needs to be running (`ManualFilmWorkflow`/
`ManualRunWorkflow` are registered on the orchestration queue), but nothing
physical moves.

```powershell
# terminal 1
uv run python -m mara_system.worker

# terminal 2
uv run python -m mara_system.manual_starter
```

`manual_starter.py` prints the `temporal workflow signal` command for each
well/stage. Run the matching one as you physically finish that stage:

```powershell
temporal workflow signal --workflow-id manual-A1-<run_id> --name mark_synthesized
temporal workflow signal --workflow-id manual-A1-<run_id> --name mark_pl_characterized --input '{"peak_wavelength_nm": 512.3}'
temporal workflow signal --workflow-id manual-A1-<run_id> --name mark_camera_characterized --input '{"image_path": "C:/photos/A1.jpg"}'
```

A well is `done` once both its PL and camera signals have fired (order
doesn't matter). Check progress any time with:

```powershell
uv run python -m mara_system.manual_status <run_id>
```

## Web dashboard

`batch_starter.py`/`temporal workflow signal` from the CLI both still work
unchanged; `mara_system/dashboard.py` is a browser-based alternative to
them, not a replacement -- upload a CSV, start a run, and approve/reject
the deck-confirm gate from a page instead of the terminal. Run it either
natively:

```powershell
uv run python -m mara_system.dashboard
```

or containerized, as part of `docker/docker-compose.yml` (see the Setup
section above for the one thing to set first, `MARA_HOST_UPLOAD_DIR`):

```powershell
docker compose -f docker/docker-compose.yml up -d dashboard
```

Either way, open http://localhost:8001 . Requires the worker and a Temporal
server already running (dev server or the Docker one), same as
`batch_starter.py`. The protocol path and uploaded CSV are resolved on
whatever machine the *worker* runs on (same constraint `batch_starter.py`
already has) -- running natively, the dashboard just saves uploads to
`uploads/` (gitignored) wherever it itself runs, so it only works out of
the box when the dashboard and worker share a filesystem; containerized,
`MARA_UPLOAD_DIR_FOR_WORKER` bridges that gap (see `dashboard.py`'s
docstring).

## Safety notes

- `MARA_LIVE_HARDWARE` defaults to off. Nothing physical moves unless you
  explicitly set it.
- The deck-confirm gate (`approve_run` signal, blocking `wait_condition` in
  `MaraBatchWorkflow`) and the Ocean HDX background-calibration prompt
  (blocking terminal `input()` in `TsuruActivities.connect()`) are both
  real, deliberate human gates -- by design, not something to automate away.
  Don't send `approve_run(True)` without actually having checked the photo.
- Each robot gets its own Temporal task queue with `max_concurrent_activities=1`,
  matching the physical constraint of one arm / one gantry / one robot --
  don't raise that without also making the underlying driver thread-safe
  for concurrent calls.

## Standalone robot scripts

Outside the three Temporal pipelines, `robot_protocols/protocols/` and `robot_protocols/tests/`
hold a few scripts that drive hardware directly -- no worker, no workflow,
no simulated mode. Useful for one-off characterization runs or bench smoke
tests. All need `uv sync --extra hardware` first.

Per-well camera/PL-grid capture within the real batch pipeline goes through
Temporal activities instead now -- `camera_capture` and
`characterize_film_grid` on `TsuruActivities` (`mara_system/tsuru/activities.py`),
ported from the camera-scan and PL-grid-scan scripts below. `camera_capture`
needs `MARA_CAMERA_LIVE=1` (plus optionally `CAMERA_INDEX`/`CAMERA_ZOOM`) in
addition to `MARA_LIVE_HARDWARE=1` -- see CLAUDE.md's Architecture section.

**Camera scan** (`tsuru_camera_scan.py`) -- sweeps a well-plate range with
the Tsuru gantry, photographing each well with a USB webcam (OpenCV) and
saving `{well}_{sample_id}.jpg` into an output dir:

```powershell
uv run python -m mara_system.robot_protocols.protocols.tsuru_camera_scan Thinfilm_20 A1 D5 results\ samples.csv
```

`TSURU_PORT`/`CAMERA_INDEX`/`CAMERA_ZOOM` env vars override the gantry port,
webcam index, and an optional zoom level; the trailing `samples.csv` is
optional and only used to name files by sample ID instead of well.

**Hardware smoke tests** (`robot_protocols/tests/`) -- `dobot_test.py` (pick/place
between a cell's inline and external waypoints), `tsuru_test.py` (home then
park the gantry), and `mara_ot2_test.py` (minimal OT-2 protocol for
exercising `MaraBatchWorkflow` end-to-end without a full drop-cast run, see
its docstring for upload instructions).

Activate worker:

```bash
$env:MARA_LIVE_HARDWARE = "1"
$env:DOBOT_IP = "192.168.1.106"
$env:TSURU_PORT = "COM6"
$env:TSURU_PLATE_TYPE = "Thinfilm_20"
$env:TSURU_INTEGRATION_US = "500000"
$env:MARA_RESULTS_DIR = "results"
$env:MARA_CAMERA_LIVE = "1"
uv run python -m mara_system.worker
```


How to run TwoStepSynthesisWorkflow
```
uv run python -m mara_system.two_step_starter mara_system/robot_protocols/protocols/mara_ot2.py input\<batch>.csv
uv run python -m mara_system.two_step_status <run_id>

```

## datalab beholder

Will watch the results directory and upload to datalab. Can be restarted with:

```
.\datalab-beholder-windows-amd64.exe start
```

provided the exe is in this directory. It will read `config.yaml`.