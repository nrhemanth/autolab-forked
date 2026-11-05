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
boundary" note), so a plain `uv sync` (no extra) is enough for those and
doesn't need the sibling `../Tsuru` checkout at all. `--extra hardware` pulls in two things that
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

You'll also need a Temporal server running (separate from `uv sync`).
Everything in this repo (`worker.py`, `batch_starter.py`, ...) connects to
it on `localhost:7233`. Web UI at http://localhost:8233 — useful for
watching a run live.

## Starting and stopping the lab (no Docker)

Double-click **`Start-Lab.cmd`**. It checks the PC, then opens one Windows
Terminal window ("Mara") with a tab each for:

- **Mara Temporal**: the Temporal dev server, storing workflow history in
  `temporal.db` in the repo root, so it survives restarts.
- **Mara Worker**: `uv run --extra hardware python -m mara_system.worker`.
  Its output also goes to `logs\worker.log`. Start-Lab waits for
  `Mara workers started` and stops with a message if the worker exits
  instead (usually a device that's off or on the wrong port).
- **Mara Dashboard**: http://localhost:8001. Use `Start-Lab.cmd -NoDashboard`
  to skip it.

Anything already running is reused. When you're done, double-click
**`Stop-Lab.cmd`**. It asks before stopping, and wants you to type `STOP`
if a workflow is still running. It only ever stops this repo's Temporal.
Closing a tab does not stop a robot that's already moving.

One-time setup on a new PC:

- Copy `temporal.exe` into `bin\` (not in git), or put the `temporal` CLI on
  PATH, or set `MARA_TEMPORAL_EXE` to its full path.
- `uv` on PATH, and the `../Tsuru` checkout (see Setup above).
- Put worker settings (`DOBOT_IP`, `TSURU_PORT`, `MARA_SKIP_*`,
  `DATALAB_API_KEY`, ...) in `.env` in the repo root. The worker loads it
  itself, so settings apply however the worker is started. Windows Terminal
  tabs don't reliably inherit `$env:` values set in another window.
- Keep `temporal.db` once it exists. It holds the run history. Deleting it
  starts Temporal empty.

**Port 7233 is shared with other labs' Temporal servers.** If another
Temporal, such as CuspAI's, is already on 7233, Start-Lab stops and says
which one. It won't put Mara workflows in another lab's database. Stop the
other lab first.

To run things by hand instead, use one terminal per line:

```powershell
bin\temporal.exe server start-dev --ip 127.0.0.1 --port 7233 --ui-port 8233 --db-filename temporal.db
uv run --extra hardware python -m mara_system.worker
uv run --extra hardware python -m mara_system.cli.dashboard
```

## Layout

```
Start-Lab.cmd     double-click launchers (see "Starting and stopping the lab")
Stop-Lab.cmd
mara_system/      the Temporal pipeline package (detailed below)
scripts/          Start-Lab/Stop-Lab PowerShell (LabCommon.ps1 holds the settings),
                    one-off OT-2 diagnostics (check_labware_upload.py, check_protocols_schema.py)
                    + openapi.json, the Opentrons HTTP API spec they read
docs/             ManualMara.md -- notes on running Mara by hand
examples/         test_run_sample.csv -- sample batch CSV
```

```
mara_system/
  models.py       well IDs (A1..D4), FilmState/FilmTimings/StageResult
  activities.py   synthesize_film (stub) only -- Dobot/Tsuru activities live in their
                    own per-robot packages below
  workflows.py    FilmWorkflow/MaraRunWorkflow (demo), PickupWorkflow/MaraBatchWorkflow (real),
                    ManualFilmWorkflow/ManualRunWorkflow (manual, no activities)
  worker.py       starts all workers (one task queue per robot)
  cli/
    starter.py / status.py                          -- demo pipeline entry points
    batch_starter.py / batch_status.py                -- real pipeline entry points
    manual_starter.py / manual_status.py              -- manual pipeline entry points
    two_step_starter.py / two_step_status.py          -- two-step synthesis pipeline entry points
    dashboard.py    FastAPI browser alternative to batch_starter.py + approve_run signal
  dobot/
    activities.py DobotActivities (transfer_film)
    dobot.py      real Dobot E6 transfer (DobotTCP + waypoints.json)
    *.json        waypoints.json + inline/external/characterize_A1toD4.json, dobot.py's
                    own WAYPOINTS_FILES -- every well's real "{cell}_inline"/
                    "{cell}_external"/"characterize_{cell}" points
  tsuru/
    activities.py TsuruActivities (characterize_film)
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
    tests/  tsuru_test.py -- standalone park-sequence script, imported by
      tsuru/tsuru_gantry.py (TsuruCharacterize.park's park_sequence) despite living here
    home/  standalone homing scripts (ot2_home.py works as-is; dobot_home.py/
           kamome_home.py are reference-only, same caveat as above)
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
uv run python -m mara_system.cli.starter
```

`starter.py` runs all 16 wells (A1..D4) through simulated
synthesize -> transfer -> characterize and prints each film's timing. Grab
the run ID it prints and check on it any time with:

```powershell
uv run python -m mara_system.cli.status <run_id>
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
$env:TSURU_PLATE_TYPE = "Thinfilm_16"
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
uv run python -m mara_system.cli.batch_starter mara_system/robot_protocols/protocols/mara_ot2.py input\0724_batch_1.csv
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
uv run python -m mara_system.cli.batch_status <run_id>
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
uv run python -m mara_system.cli.manual_starter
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
uv run python -m mara_system.cli.manual_status <run_id>
```

## Web dashboard

`batch_starter.py`/`temporal workflow signal` from the CLI both still work
unchanged; `mara_system/dashboard.py` is a browser-based alternative to
them, not a replacement -- upload a CSV, start a run, and approve/reject
the deck-confirm gate from a page instead of the terminal:

```powershell
uv run python -m mara_system.cli.dashboard
```

Then open http://localhost:8001 . Requires the worker and a Temporal
server already running, same as `batch_starter.py`. The protocol path and
uploaded CSV are resolved on whatever machine the *worker* runs on (same
constraint `batch_starter.py` already has) -- the dashboard saves uploads
to `uploads/` (gitignored) wherever it itself runs, so it only works out of
the box when the dashboard and worker share a filesystem;
`MARA_UPLOAD_DIR_FOR_WORKER` bridges that gap otherwise (see
`dashboard.py`'s docstring).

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

**Gantry park** (`robot_protocols/tests/tsuru_test.py`) -- homes then parks
the Tsuru gantry (x=0, y=0) directly over its own serial connection, out of
the way of everything, e.g. so a robot arm can drop off a film:

```powershell
uv run python -m mara_system.robot_protocols.tests.tsuru_test
```

Activate worker:

```bash
$env:MARA_LIVE_HARDWARE = "1"
$env:DOBOT_IP = "192.168.1.106"
$env:TSURU_PORT = "COM6"
$env:TSURU_PLATE_TYPE = "Thinfilm_16"
$env:TSURU_INTEGRATION_US = "500000"
$env:MARA_RESULTS_DIR = "results"
$env:MARA_CAMERA_LIVE = "1"
uv run python -m mara_system.worker
```


How to run TwoStepSynthesisWorkflow
```
uv run python -m mara_system.cli.two_step_starter mara_system/robot_protocols/protocols/mara_ot2.py input\<batch>.csv
uv run python -m mara_system.cli.two_step_status <run_id>

```

## datalab beholder

Watches this repo's `results\` directory and uploads new files to datalab.
It lives **outside the repo**, in `C:\datalab-beholder\`, so its config,
logs and `state.db` (its record of what's already been uploaded) never
touch git:

```
C:\datalab-beholder\
  datalab-beholder-windows-amd64.exe
  config.yaml      datalab URL, API key, watched_paths -> <repo>\results
  state.db         created by the daemon -- don't delete, or it re-uploads
  beholder.log*    created by the daemon
```

Start or restart it with:

```powershell
cd C:\datalab-beholder
.\datalab-beholder-windows-amd64.exe start
```

Setting up a new machine: put the exe in `C:\datalab-beholder\`, run
`.\datalab-beholder-windows-amd64.exe init` there to get a `config.yaml`
template, then fill in the datalab URL, API key, and a `watched_paths` entry
pointing at this repo's `results\` folder.
