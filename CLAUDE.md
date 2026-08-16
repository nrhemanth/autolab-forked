# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Temporal-orchestrated pipeline for Mara's self-driving thin-film lab: an
Opentrons OT-2 (synthesis), a Dobot Magician E6 (transfer), and a Tsuru
gantry + Ocean HDX spectrometer (PL characterization). All code lives under
`mara_system/`.

There are **three independent pipelines**:

- **`MaraBatchWorkflow`** (-> `PickupWorkflow` children) — the real thing.
  Drives the actual OT-2 over HTTP for the whole plate in one continuous
  run, polls for each film's `TIMER_START` anneal marker, and transfers +
  characterizes it as it comes ready. Temporal replacement for the 3-step
  manual sequence (`preflight_manual.py` -> `safe_pickup.py` ->
  `pl_characterize.py`) from the real Mara repo.
- **`MaraRunWorkflow`** (-> `FilmWorkflow` children) — a fully-simulated
  demo/dry-run path (all three stages, including a stubbed "synthesis"
  step) for exercising the Temporal wiring without any robot involved.
- **`ManualRunWorkflow`** (-> `ManualFilmWorkflow` children) — no robot
  activities at all. A human does synthesis, transfer, PL characterization,
  and camera characterization entirely by hand, and advances each well via
  signals (`mark_synthesized`/`mark_pl_characterized`/
  `mark_camera_characterized`) so status queries still show per-well
  progress. There's no automated camera-characterization activity anywhere
  in this codebase — it's tracked manually only.

## Commands

Setup:
```powershell
uv sync --extra hardware
```
`--extra hardware` is only needed by `mara_system.worker` (via
`dobot/activities.py`/`tsuru/activities.py`) -- pulls in one non-PyPI dependency, `tsuru`
(editable, from `../Tsuru` — must exist as a sibling checkout, exposing the
`tsuru_sdk` package) and requires the vendor OceanDirect SDK to be
installed system-wide for live Ocean HDX use (see README.md for the
one-time `.pth` file setup). None of that's needed for `workflows.py`/
`dashboard.py`, which stay hardware-free by design (see the determinism
boundary note below) -- a plain `uv sync` covers those, and is what
`docker/dashboard.Dockerfile` uses.

Needs a separate Temporal server running: the ephemeral in-memory
`temporal server start-dev`, or `docker compose -f docker/docker-compose.yml
up -d` for a persistent Postgres-backed one (see README.md) -- run one or
the other, never both, they'd fight over host port 7233. Web UI at
http://localhost:8233 either way. `docker compose -f docker/docker-compose.yml
up -d` (all services, no name given) also brings up a containerized
`dashboard` alongside the server; that service builds from
`docker/dashboard.Dockerfile` and needs `docker/.env`'s
`MARA_HOST_UPLOAD_DIR` set correctly (see README.md) so the
still-natively-run `mara_system.worker` can find CSVs it saves.

Simulated demo pipeline (no hardware, good first sanity check):
```powershell
# terminal 1
uv run python -m mara_system.worker
# terminal 2
uv run python -m mara_system.starter
uv run python -m mara_system.status <run_id>
```

Manual pipeline (no robot activities; the worker still needs to be running
since `ManualFilmWorkflow`/`ManualRunWorkflow` are registered on the
orchestration task queue, even though they never call an activity):
```powershell
# terminal 1
uv run python -m mara_system.worker
# terminal 2
uv run python -m mara_system.manual_starter
# then, as each stage is physically done, from wherever:
temporal workflow signal --workflow-id manual-<well>-<run_id> --name mark_synthesized
temporal workflow signal --workflow-id manual-<well>-<run_id> --name mark_pl_characterized --input '{"peak_wavelength_nm": 512.3}'
temporal workflow signal --workflow-id manual-<well>-<run_id> --name mark_camera_characterized --input '{"image_path": "C:/photos/A1.jpg"}'
uv run python -m mara_system.manual_status <run_id>
```

Real batch pipeline — worker (defaults to simulated `transfer_film`/
`characterize_film`; set `MARA_LIVE_HARDWARE=1` plus `DOBOT_IP`,
`TSURU_PORT`, `TSURU_PLATE_TYPE`, `TSURU_INTEGRATION_US`,
`MARA_RESULTS_DIR` to drive real robots. `camera_capture` stays simulated
even under `MARA_LIVE_HARDWARE=1` unless you also set `MARA_CAMERA_LIVE=1`,
plus optionally `CAMERA_INDEX`/`CAMERA_ZOOM` — there's no existing pipeline
step that already needs the webcam live, so it's opt-in separately):
```powershell
uv run python -m mara_system.worker
```
then, pointed at a real OT-2 or `mara-mock-robot` (from the real Mara repo)
via `ROBOT_URL`:
```powershell
uv run python -m mara_system.batch_starter mara_system/_robots/protocols/mara_ot2.py input\<batch>.csv
uv run python -m mara_system.batch_status <run_id>
```
`mara_system.dashboard` (FastAPI, `uv run python -m mara_system.dashboard`
or `docker compose -f docker/docker-compose.yml up -d dashboard`,
http://localhost:8001) is a browser-based alternative to
`batch_starter.py`/`temporal workflow signal` -- upload a CSV, start a run,
approve/reject the deck-confirm gate -- not a replacement for either.

There is no automated test suite or lint config in this project yet.

## Architecture

**Determinism boundary (`workflows.py` vs. activities):** workflow code
must stay deterministic/replayable — no `CapyClient`/pyserial/socket/
stdin/print/`datetime.now()` in `workflows.py`. All real I/O lives in
`activities.py`, `dobot/activities.py`, `tsuru/activities.py`, and
`mara_system/ot2/activities.py`; workflows invoke activities by name
string, keeping workflow imports limited to shared DTOs and the SDK. When
touching workflow code, preserve this split.

**Per-robot task queues, one concurrency slot each:** `OT2_QUEUE`,
`DOBOT_QUEUE`, `TSURU_QUEUE` (defined in `workflows.py`) each get their own
`Worker` with `max_concurrent_activities=1` in `worker.py`, matching the
physical constraint of one arm / one gantry / one robot. Different films
still progress through different robots concurrently. Don't raise the
concurrency limit without also making the underlying driver thread-safe.

**Live/simulated toggle is per-activity, not per-workflow:** the same
workflow code drives either a safe simulation or real hardware depending on
the `live` flag passed into `DobotActivities`/`TsuruActivities` at worker
startup (`MARA_LIVE_HARDWARE`). `synthesize_film` (used only by the
`MaraRunWorkflow` demo path) is always simulated — there's no live version.
Real hardware connections (Dobot, Tsuru gantry, Ocean HDX, and — if
`MARA_CAMERA_LIVE=1` — a USB webcam) are opened once per worker process and
reused across every film in a run; reconnecting per activity call would be
slow (Dobot) or actively wrong (Tsuru loses the Arduino's calibrated state;
Ocean HDX would lose its captured background).

**`TsuruActivities` has two other activities besides `characterize_film`,
both ported from standalone `_robots/protocols/characterize/` scripts and
sharing `arm_lock`/`characterize_film`'s DANGER_WELLS-adjacent collision
coordination the same way:** `characterize_film_grid` (from
`tsuru_pl_grid_scan.py`) does a 9-point 3x3 PL grid scan of one well instead
of a single center point, returning a `list[StageResult]`, one per grid
point (`TsuruCharacterize.characterize_grid`/`_register_grid_plate_type` in
`tsuru_gantry.py` do the scratch-`PlateType` math); `camera_capture` (from
`tsuru_camera_scan.py`) photographs one well with a USB webcam
(`tsuru/camera.py`'s `LiveFrameGrabber`), gated independently by
`camera_live`/`MARA_CAMERA_LIVE` since no existing pipeline step already
needs it live. `characterize_film` itself also now writes a companion
OceanView-format `.txt` file next to its CSV (`ocean_hdx.py`'s
`format_oceanview_txt`/`OceanHDXMetadata`, ported from
`tsuru_pl_scan.py` — that script's single-point capture was otherwise
identical to what `characterize_film` already did).

**Real pipeline has no per-well synthesize activity.** Unlike
`FilmWorkflow`, `MaraBatchWorkflow` uploads and plays the whole OT-2
protocol (`mara_system/_robots/protocols/mara_ot2.py`) as one continuous run via
`upload_and_snap_preflight`/`start_confirmed_run`, then polls `list_new_markers` for each sample's
`TIMER_START` command marker. As each marker fires and its `anneal_min`
elapses, it spawns a `PickupWorkflow` child (transfer + characterize only —
synthesis already happened). Each sample's well comes from its `film_id`
(`SampleRow.film_id`, the Nth well in row-major plate order -- sample
film_id 1 -> A1, 6 -> B2, ... 16 -> D4, matching `mara_ot2.py`'s
`set_film_plate_16()`), sourced from the CSV's `film_num` column via
`ot2/timers.py::build_sample_rows` -- **not** `sample_id` itself, which in
the real batch CSV is an opaque id like `"FUXIIW"`, not a position (older,
minimal `sample_id,temperature,anneal_min`-only CSVs have no `film_num`
column, so `build_sample_rows` falls back to parsing `sample_id` as the
position for those).

**Dobot/Tsuru arm collision avoidance (`dobot/activities.py`, `tsuru/activities.py`, `worker.py`):**
carried over from the Kamome rig this replaced — the probe rests near the
A1 side of the plate, so a Dobot transfer into `DANGER_WELLS` (`A1`, `A2`,
`B1`, `B2`) can physically hit it unless the gantry parks clear first
(`TsuruCharacterize.park()`, which calls `tsuru_sdk.Tsuru.home()` — the SDK
has no dedicated `park()`, and `home()` is what its own `HOME_POSITIONS`
comment documents as clearing the probe for a robot arm). Unlike Kamome's
`park(side)`, Tsuru's home position isn't directional, so there's no
side argument anymore. `DobotActivities` and `TsuruActivities` share one
`asyncio.Lock` (`arm_lock`, constructed once in `worker.py`) so that a
danger-well `transfer_film` call holds the lock across park + the whole
transfer, and `characterize_film` can't move the gantry again until that
lock is released — this only works because both robots' activities run in
this one process/event loop; splitting a robot into its own process (as
the `worker.py` module docstring anticipates) would need a cross-process or
Temporal-level lock instead. `DANGER_WELLS` itself hasn't been re-verified
on the physical Tsuru bench — confirm before trusting it live.

**Marker-polling cursor only advances past resolved commands**
(`ot2/activities.py::list_new_markers`): a command still `queued`/`running`
halts the scan for that page, since OT-2 commands execute in order and
advancing past an unresolved one would permanently skip it once it does
succeed. Handles both `params.message` (real Opentrons API) and
`params.text` (mock) command shapes.

**The deck-confirm gate is a real blocking human gate, not a bug to route
around — but it's a workflow-level pause, not a terminal prompt.**
`upload_and_snap_preflight` snaps a deck photo, then `MaraBatchWorkflow`
calls `workflow.wait_condition` on its `approve_run` signal before running
`start_confirmed_run` to play the protocol. Approve from Temporal's Web
UI/CLI (`temporal workflow signal --workflow-id <run_id> --name approve_run
--input true`) or a dashboard built on the same signal — there's no longer a
terminal prompt to watch in the worker's own console for this gate. Both
activities are called with `RetryPolicy(maximum_attempts=1)` deliberately —
an auto-retry of the first would re-upload and re-snap from scratch, and of
the second would risk double-playing a run. The Ocean HDX
background-calibration prompt in `TsuruActivities.connect()` is unrelated
and still a real blocking terminal prompt (it runs once at worker startup,
outside any workflow).

**`PickupWorkflow` waits `POST_TRANSFER_CHARACTERIZE_DELAY` (10 min, `workflows.py`)
after `transfer_film` completes before starting `characterize_film`** — the
real film needs to settle on the characterization plate first. This only
applies to the real pipeline: `_transfer_and_characterize`'s
`post_transfer_delay` parameter defaults to zero, and `FilmWorkflow` (the
simulated demo path) doesn't pass it, so the demo stays fast (seconds) as a
quick sanity check rather than a physical-timing simulation.

**`ManualFilmWorkflow` has no activities at all** — it's advanced purely by
signals (`mark_synthesized`, `mark_pl_characterized`,
`mark_camera_characterized`), each idempotent (a repeat is ignored) since a
human resending one shouldn't reset an already-recorded timestamp. Signal
order isn't enforced; the workflow only completes once both
`mark_pl_characterized` and `mark_camera_characterized` have fired. Camera
characterization has no automated equivalent anywhere in this codebase (no
device is wired up for it) — `camera_image_path` on `FilmState` and
`camera_characterize_at`/`pl_characterize_at` on `FilmTimings` exist only
for this manual path; the automated pipelines keep using the single
`characterize_start`/`characterize_end` pair for their one `characterize_film`
(PL-only) activity call.

**`FilmState.status` is stored as a plain `str`, not `FilmStatus`**
(`models.py`): Temporal's default data converter can't reconstruct a
str-subclassed `Enum` from JSON on a dataclass field — it silently
degrades to `list("done")` instead of `FilmStatus.DONE`. Assigning
`FilmStatus.DONE` still works since `FilmStatus` members are themselves
str values; just don't change the field's declared type to `FilmStatus`.

**Layout:**
```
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
                    (dobot_test.py's separate fixture, see _robots/tests/)
  tsuru/
    activities.py TsuruActivities (characterize_film, characterize_film_grid,
                    camera_capture, tsuru_test_park)
    tsuru_gantry.py real Tsuru positioning (tsuru_sdk) + characterize_grid's scratch-PlateType math
    ocean_hdx.py    real PL spectrum capture (OceanDirect SDK) + OceanView .txt export
    camera.py       USB webcam capture for camera_capture (LiveFrameGrabber)
    connection.py, tsuru.py -- pre-tsuru_sdk local copies, not imported by tsuru_gantry.py/
      ocean_hdx.py (those go through the external editable `tsuru_sdk` package instead)
  _robots/  reference-only / not wired into the pipeline (underscore = internal, don't import from
            workflow/activity code)
    protocols/mara_ot2.py       the actual OT-2 protocol file (uploaded to the robot, not imported here)
    protocols/kamome_gantry.py, tsuru_camera_scan.py, tsuru_pl_grid_scan.py -- standalone
      protocol/scan scripts, not used by the Temporal pipelines
    kamome/  leftover from the Kamome rig this replaced
    home/    standalone homing scripts + smoke-test fixture (ot2_home.py works as-is;
             dobot_home.py/kamome_home.py are reference-only and don't currently resolve)
    tests/   dobot_test.py/tsuru_test.py/mara_ot2_test.py -- SmokeTestWorkflow fixtures,
             imported by dobot/activities.py and tsuru/activities.py despite living here
  ot2/
    runtime.py    CapyClient -- HTTP client for the OT-2's Opentrons API
    preflight.py  camera-snapshot save (snap_deck_photo) -- no prompt here, see approve_run below
    timers.py     TIMER_START marker regex, sample CSV reading
    activities.py upload_and_snap_preflight, start_confirmed_run, get_run_status, list_new_markers
    shared.py     dataclasses passed between MaraBatchWorkflow and its activities
```

## Safety notes

- `MARA_LIVE_HARDWARE` defaults to off. Nothing physical moves unless
  explicitly set.
- The deck-confirm gate (`approve_run` signal, blocking `wait_condition` in
  `MaraBatchWorkflow`) and the Ocean HDX background-calibration prompt
  (blocking terminal `input()` in `TsuruActivities.connect()`) are both
  real, deliberate human gates — not something to automate away. Sending
  `approve_run(True)` without a human having actually checked the deck photo
  defeats the whole point of the gate.
