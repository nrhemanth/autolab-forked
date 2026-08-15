# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Temporal-orchestrated pipeline for Mara's self-driving thin-film lab: an
Opentrons OT-2 (synthesis), a Dobot Magician E6 (transfer), and a Tsuru
gantry + Ocean HDX spectrometer (PL characterization). All code lives under
`mara_system/`.

There are **two independent pipelines**:

- **`MaraBatchWorkflow`** (-> `PickupWorkflow` children) — the real thing.
  Drives the actual OT-2 over HTTP for the whole plate in one continuous
  run, polls for each film's `TIMER_START` anneal marker, and transfers +
  characterizes it as it comes ready. Temporal replacement for the 3-step
  manual sequence (`preflight_manual.py` -> `safe_pickup.py` ->
  `pl_characterize.py`) from the real Mara repo.
- **`MaraRunWorkflow`** (-> `FilmWorkflow` children) — a fully-simulated
  demo/dry-run path (all three stages, including a stubbed "synthesis"
  step) for exercising the Temporal wiring without any robot involved.

## Commands

Setup:
```powershell
uv sync
```
Pulls in one non-PyPI dependency: `tsuru` (editable, from `../../Tsuru` —
must exist as a sibling checkout, exposing the `tsuru_sdk` package) and
requires the vendor OceanDirect SDK to be installed system-wide for live
Ocean HDX use (see README.md for the one-time `.pth` file setup). Neither
is needed for the simulated demo path below.

Needs a separate Temporal dev server running:
```powershell
temporal server start-dev
```
Web UI at http://localhost:8233 for watching a run live.

Simulated demo pipeline (no hardware, good first sanity check):
```powershell
# terminal 1
uv run python -m mara_system.worker
# terminal 2
uv run python -m mara_system.starter
uv run python -m mara_system.status <run_id>
```

Real batch pipeline — worker (defaults to simulated `transfer_film`/
`characterize_film`; set `MARA_LIVE_HARDWARE=1` plus `DOBOT_IP`,
`TSURU_PORT`, `TSURU_PLATE_TYPE`, `TSURU_INTEGRATION_US`,
`MARA_RESULTS_DIR` to drive real robots):
```powershell
uv run python -m mara_system.worker
```
then, pointed at a real OT-2 or `mara-mock-robot` (from the real Mara repo)
via `ROBOT_URL`:
```powershell
uv run python -m mara_system.batch_starter mara_system/robots/protocols/mara_ot2.py input\<batch>.csv
uv run python -m mara_system.batch_status <run_id>
```

There is no automated test suite or lint config in this project yet.

## Architecture

**Determinism boundary (`workflows.py` vs. activities):** workflow code
must stay deterministic/replayable — no `CapyClient`/pyserial/socket/
stdin/print/`datetime.now()` in `workflows.py`. All real I/O lives in
`activities.py` and `mara_system/ot2/activities.py`; workflows invoke
activities by name string, keeping workflow imports limited to shared DTOs
and the SDK. When touching workflow code, preserve this split.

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
Real hardware connections (Dobot, Tsuru gantry, Ocean HDX) are opened once
per worker process and reused across every film in a run; reconnecting per
activity call would be slow (Dobot) or actively wrong (Tsuru loses the
Arduino's calibrated state; Ocean HDX would lose its captured background).

**Real pipeline has no per-well synthesize activity.** Unlike
`FilmWorkflow`, `MaraBatchWorkflow` uploads and plays the whole OT-2
protocol (`mara_system/robots/protocols/mara_ot2.py`) as one continuous run via
`upload_and_snap_preflight`/`start_confirmed_run`, then polls `list_new_markers` for each sample's
`TIMER_START` command marker. As each marker fires and its `anneal_min`
elapses, it spawns a `PickupWorkflow` child (transfer + characterize only —
synthesis already happened). `sample_id` N maps to the Nth well in
row-major plate order (sample 1 -> A1, sample 6 -> B2, ... sample 16 -> D4,
matching `mara_ot2.py`'s `set_film_plate_16()`), not to `sample_id` as a
literal well name.

**Dobot/Tsuru arm collision avoidance (`activities.py`, `worker.py`):**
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
  activities.py   synthesize_film (stub), DobotActivities, TsuruActivities
  workflows.py    FilmWorkflow/MaraRunWorkflow (demo), PickupWorkflow/MaraBatchWorkflow (real)
  worker.py       starts all workers (one task queue per robot)
  starter.py / status.py              -- demo pipeline entry points
  batch_starter.py / batch_status.py  -- real pipeline entry points
  robots/
    dobot/dobot.py            real Dobot E6 transfer (DobotTCP + waypoints.json)
    protocols/tsuru_gantry.py real Tsuru positioning (tsuru_sdk)
    tsuru/ocean_hdx.py        real PL spectrum capture (OceanDirect SDK)
    protocols/mara_ot2.py       the actual OT-2 protocol file (uploaded to the robot, not imported here)
    protocols/mara_ot2_wiggle.py minimal OT-2 protocol for a fast end-to-end smoke test (pairs with home/sample.csv)
    dobot/ (minus dobot.py), kamome/, tsuru/ (minus ocean_hdx.py) -- reference copies of the
      original manual scripts, not used by the pipeline (kamome/ is now doubly so: leftover
      from the Kamome rig this replaced)
    home/  standalone homing scripts + smoke-test fixture (ot2_home.py works as-is;
           dobot_home.py/kamome_home.py are reference-only, same caveat as above)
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
