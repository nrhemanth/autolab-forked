# CLAUDE.md

Gantry-only branch: a Temporal worker and FastAPI web app for PL collection
with the Tsubame gantry and Ocean HDX. See README.md for setup and usage. Other
robots (OT-2, Dobot, hotplate, Datalab, camera) live on `Q2D_runs`, not here.

## Layout

```
mara_system/
  models.py              ScanRequest / PLPoint / ScanResult DTOs, plate_wells(), safe_name()
  workflows.py           PLScanWorkflow, CaptureBackgroundWorkflow, ParkGantryWorkflow
  worker.py              orchestration queue + Tsubame queue (max_concurrent_activities=1)
  Tsubame/
    activities.py        pl_scan, capture_background, park_gantry, zero_gantry
    tsubame_gantry.py    TsubameCharacterize: home/park/zero, sweep_single, sweep_grid
    ocean_hdx.py         OceanHDX (OceanDirect SDK, imported lazily) + OceanView .txt export
  web/
    server.py            JSON API; starts workflows, reads results/ from disk
    index.html           single-page UI (vanilla JS, no build step)
```

## Rules

- **The worker always drives real hardware.** Never start `mara_system.worker`
  to test something. To test, run a separate Temporal dev server on another
  port and inject a fake gantry and spectrometer into `TsubameActivities`.
- **Determinism boundary:** `workflows.py` does no I/O; activities are
  invoked by name. Keep it that way.
- **home vs park:** `TsubameCharacterize.home()` is the verified safe waypoint;
  `park()` goes home and then to (0, 0). Never call `tsubame_sdk.Tsubame.home()`
  (raw firmware home), which caused a near-collision. Every sweep enters and
  exits through `home()`.
- Gantry activities use `RetryPolicy(maximum_attempts=1)`: an automatic retry
  would move hardware without a human deciding to.
- `pl_scan` runs the sweep in a thread and heartbeats from the event loop.
  On cancellation it sets a stop event, waits for the sweep to finish
  homing/parking, and only then re-raises. The workflow uses
  `WAIT_CANCELLATION_COMPLETED` so that a cancel doesn't report done while
  the gantry is still moving.
- The web app never imports hardware code. It learns gantry state from
  `results/_gantry_status.json` (written by the worker) and checks worker
  liveness through the pollers on the Tsubame task queue.
- The grid step is capped at `MAX_GRID_STEP_MM` (15 mm, the spacing run on the
  rig). Don't raise the cap without verifying it on the bench.
