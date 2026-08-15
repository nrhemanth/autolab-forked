# Mara Temporal orchestration

Temporal-orchestrated pipeline for Mara's self-driving thin-film lab: an
Opentrons OT-2 (synthesis), a Dobot Magician E6 (transfer), and a Kamome
gantry + Ocean HDX spectrometer (PL characterization). Lives under
`mara_system/`.

There are **two independent pipelines** here:

- **`MaraBatchWorkflow`** — the real thing. Drives the actual OT-2 over
  HTTP, waits for each film's `TIMER_START` anneal marker, and transfers +
  characterizes it as it comes ready. This is the Temporal replacement for
  the 3-step manual sequence (`preflight_manual.py` → `safe_pickup.py` →
  `pl_characterize.py`) from the real Mara repo.
- **`MaraRunWorkflow`** — a fully-simulated demo/dry-run path (all three
  stages, including a stubbed "synthesis" step) for exercising the
  Temporal wiring without any robot or OT-2 involved at all.

## Setup

```powershell
uv sync
```

This pulls in two things that aren't plain PyPI packages:

- `kamome-sdk` — installed editable from `../../Kamome-sdk` (must exist as a
  sibling checkout; see `pyproject.toml`'s `[tool.uv.sources]`).
- The Ocean HDX driver (`mara_system/robots/ocean_hdx.py`) needs the vendor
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

You'll also need a Temporal dev server running (separate from `uv sync`):

```powershell
temporal server start-dev
```

Web UI at http://localhost:8233 — useful for watching a run live.

## Layout

```
mara_system/
  models.py       well IDs (A1..D4), FilmState/FilmTimings/StageResult
  activities.py   synthesize_film (stub), DobotActivities, KamomeActivities
  workflows.py    FilmWorkflow/MaraRunWorkflow (demo), PickupWorkflow/MaraBatchWorkflow (real)
  worker.py       starts all workers (one task queue per robot)
  starter.py / status.py              -- demo pipeline entry points
  batch_starter.py / batch_status.py  -- real pipeline entry points
  robots/
    dobot.py          real Dobot E6 transfer (DobotTCP + waypoints.json)
    kamome_gantry.py  real Kamome positioning (kamome-sdk)
    ocean_hdx.py       real PL spectrum capture (OceanDirect SDK)
    mara_ot2.py        the actual OT-2 protocol file (uploaded to the robot, not imported here)
    dobot/, kamome/    reference copies of the original manual scripts -- not used by the pipeline
  ot2/
    runtime.py    CapyClient -- HTTP client for the OT-2's Opentrons API
    preflight.py  camera-snapshot + human "proceed? [y/N]" confirm gate
    timers.py     TIMER_START marker regex, sample CSV reading
    activities.py preflight_and_start_run, get_run_status, list_new_markers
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
the real Dobot + Kamome + Ocean HDX too.

**1. Start the worker.** By default `transfer_film`/`characterize_film` are
simulated -- nothing physical moves. To drive real hardware:

```powershell
$env:MARA_LIVE_HARDWARE = "1"
$env:DOBOT_IP = "192.168.5.1"              # the arm's real IP
$env:KAMOME_PORT = "COM3"                  # the gantry's serial port
$env:KAMOME_PLATE_TYPE = "Thinfilm_20"
$env:KAMOME_INTEGRATION_US = "500000"      # Ocean HDX integration time
$env:MARA_RESULTS_DIR = "results"          # where PL spectra + summaries land

uv run python -m mara_system.worker
```

In live mode, startup blocks once on a real prompt: *"Cap the probe / block
excitation, then press Enter to capture background..."* for the Ocean HDX
one-time dark-background calibration. Do that before any well gets
characterized.

Leave `MARA_LIVE_HARDWARE` unset (or `"0"`) to keep Dobot/Kamome/Ocean HDX
simulated while still driving a *real* OT-2 -- useful for testing the
marker-polling logic without touching the arm/gantry.

**2. Start the batch run**, pointed at the real robot (or the real Mara
repo's mock server, `uv run mara-mock-robot`, for a dry run against the
same HTTP API without real hardware):

```powershell
$env:ROBOT_URL = "http://192.168.1.102:31950"
uv run python -m mara_system.batch_starter mara_system/robots/mara_ot2.py input\0724_batch_1.csv
```

`samples_csv` needs `sample_id`, `temperature`, `anneal_min` columns
(`temperature` isn't used here -- this pipeline doesn't drive a heater --
but the column is required for compatibility with the CSVs
`preflight_manual.py` already reads). `sample_id` N is assumed to sit at
film-plate spot N in row-major order (sample 1 -> well A1, sample 6 -> well
B2, ... sample 16 -> well D4) -- matches `mara_ot2.py`'s
`set_film_plate_16()` / `BATCH_CSV` layout.

This blocks on the same deck-confirm prompt `preflight_manual.py` uses
(snaps a photo to `preflight.jpg`, asks "Proceed with run? [y/N]") --
**watch the worker's terminal**, not the terminal you ran `batch_starter`
in, since that's where the prompt actually appears.

As each sample's `TIMER_START` marker fires and its `anneal_min` elapses,
a child workflow transfers and characterizes that well automatically --
no need to run `safe_pickup.py` or `pl_characterize.py` by hand. Check
progress any time with:

```powershell
uv run python -m mara_system.batch_status <run_id>
```

## Safety notes

- `MARA_LIVE_HARDWARE` defaults to off. Nothing physical moves unless you
  explicitly set it.
- The deck-confirm prompt (`preflight_and_start_run`) and the Ocean HDX
  background-calibration prompt (`KamomeActivities.connect()`) are both
  real, blocking human gates -- by design, not something to automate away.
- Each robot gets its own Temporal task queue with `max_concurrent_activities=1`,
  matching the physical constraint of one arm / one gantry / one robot --
  don't raise that without also making the underlying driver thread-safe
  for concurrent calls.
