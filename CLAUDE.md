# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Temporal-orchestrated pipeline for Mara's self-driving thin-film lab: an
Opentrons OT-2 (synthesis), a Dobot Magician E6 (transfer), and a Tsuru
gantry + Ocean HDX spectrometer (PL characterization). All code lives under
`mara_system/`.

There are **three independent pipelines**:

- **`MaraBatchWorkflow`** (-> `PickupWorkflow` children) — the real thing.
  Activates the IKA hotplate and waits for it to reach temperature, drives
  the actual OT-2 over HTTP for the whole plate in one continuous run,
  polls for each film's `TIMER_START` anneal marker, and transfers +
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
boundary note below) -- a plain `uv sync` covers those.

Needs a separate Temporal server running on port 7233 (Web UI at
http://localhost:8233). `Start-Lab.cmd` / `Stop-Lab.cmd` (scripts in
`scripts\`, settings in `scripts\LabCommon.ps1`) start and stop Temporal
(`bin\temporal.exe`, history in `temporal.db`), the worker and the dashboard
natively, with no Docker. Start-Lab refuses to reuse a Temporal on 7233 that
isn't this repo's, because CuspAI's dev server can run on the same PC and
port. Worker settings go in `.env`, not `$env:`.

Simulated demo pipeline (no hardware, good first sanity check):
```powershell
# terminal 1
uv run python -m mara_system.worker
# terminal 2
uv run python -m mara_system.cli.starter
uv run python -m mara_system.cli.status <run_id>
```

Manual pipeline (no robot activities; the worker still needs to be running
since `ManualFilmWorkflow`/`ManualRunWorkflow` are registered on the
orchestration task queue, even though they never call an activity):
```powershell
# terminal 1
uv run python -m mara_system.worker
# terminal 2
uv run python -m mara_system.cli.manual_starter
# then, as each stage is physically done, from wherever:
temporal workflow signal --workflow-id manual-<well>-<run_id> --name mark_synthesized
temporal workflow signal --workflow-id manual-<well>-<run_id> --name mark_pl_characterized --input '{"peak_wavelength_nm": 512.3}'
temporal workflow signal --workflow-id manual-<well>-<run_id> --name mark_camera_characterized --input '{"image_path": "C:/photos/A1.jpg"}'
uv run python -m mara_system.cli.manual_status <run_id>
```

Real batch pipeline — worker (defaults to simulated `transfer_film`/
`characterize_film`/`activate_heater`; set `MARA_LIVE_HARDWARE=1` plus
`DOBOT_IP`, `TSURU_PORT`, `TSURU_PLATE_TYPE`, `TSURU_INTEGRATION_US`,
`MARA_RESULTS_DIR`, `IKA_PORT` (internal/deck hotplate) and, for
`TwoStepSynthesisWorkflow` only, `IKA_EXTERNAL_PORT` (the separate external
annealing hotplate — a second, physically distinct IKA RCT 5) to drive real
robots. `camera_capture` stays
simulated even under `MARA_LIVE_HARDWARE=1` unless you also set
`MARA_CAMERA_LIVE=1`, plus optionally `CAMERA_INDEX`/`CAMERA_ZOOM` — there's
no existing pipeline step that already needs the webcam live, so it's
opt-in separately):
```powershell
uv run python -m mara_system.worker
```
then, pointed at a real OT-2 or `mara-mock-robot` (from the real Mara repo)
via `ROBOT_URL`:
```powershell
uv run python -m mara_system.cli.batch_starter mara_system/robot_protocols/protocols/mara_ot2.py input\<batch>.csv
uv run python -m mara_system.cli.batch_status <run_id>
```
`mara_system.cli.dashboard` (FastAPI, `uv run python -m mara_system.cli.dashboard`,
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
both ported from standalone `robot_protocols/protocols/characterize/` scripts and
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
protocol (`mara_system/robot_protocols/protocols/mara_ot2.py`) as one continuous run via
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

**Hotplate activation (`hotplate/`, `ot2/timers.py::heater_setpoint`, `MaraBatchWorkflow`):**
ported from the real Mara repo's `start_heater_activity`, with one real
difference -- that reference implementation just sets the setpoint and
starts heating, fire-and-forget, before moving on to the OT-2 upload;
`activate_heater` (`hotplate/activities.py`) additionally blocks for a fixed
`HEATER_WARMUP_SECONDS` (5 min) after `start_heating()` before letting the
drop-cast proceed. This used to poll the IKA RCT 5's own measured
temperature (`IN_PV_1`) until it read within a tolerance of the setpoint,
raising `TimeoutError` if it never got there -- dropped 2026-08-19 after a
real run showed `IN_PV_1` stuck reporting 0.0 C on both hotplates the whole
time even though their own front panels correctly read at setpoint, so that
readback isn't trustworthy on this hardware. `reached`/`reached_celsius` on
the returned `HeaterResult` are therefore always `True`/`target_celsius` now
-- there's no live reading behind them to disagree.
`BatchRunInput.heater_celsius` (`ot2/shared.py`) is computed once via
`heater_setpoint()`, which fails fast (before touching Temporal at all,
same as the reference implementation) if a batch CSV's `temperature` column
disagrees across rows, since every sample shares one physical hotplate.
`heater_celsius` is `None` for `OT2ActivateWorkflow` (reuses `BatchRunInput`
but skips heater activation entirely -- it's `MaraBatchWorkflow`-only). Also
reachable standalone via
`HeaterActivateWorkflow` (its own task queue, `HEATER_QUEUE`) -- e.g. the
dashboard's "Activate heater" button, for preheating or testing
independent of any batch run.

**Two physical hotplates, two independent `HeaterActivities`/task queues
(`hotplate/activities.py`, `worker.py`, `workflows.py`):** the internal/deck
hotplate (`HEATER_QUEUE`, `IKA_PORT`) and, for `TwoStepSynthesisWorkflow`
only, a second, physically separate external annealing hotplate
(`EXTERNAL_HEATER_QUEUE`, `IKA_EXTERNAL_PORT`) — same `HeaterActivities`
class and `activate_heater`/`deactivate_heater` activity names on both, just
two `Worker`s each holding their own serial connection, matching the
one-queue-per-physical-device pattern every other robot already uses.
`TwoStepSynthesisWorkflow.run()` activates both concurrently
(`asyncio.gather`) before the first OT-2 upload, each to its own
independent setpoint from the batch CSV — `input.heater_celsius`
(`hotcast_temperature` column, internal/deck hotplate) and
`input.external_heater_celsius` (`anneal_temperature` column, external
hotplate), read via `ot2/timers.py::hotcast_heater_setpoint`/
`anneal_heater_setpoint` — since drop-casting and annealing don't
necessarily happen at the same temperature. Each hotplate
gets turned off automatically at a different point, as soon as it's true
that nothing further needs it hot for the batch: `HEATER_QUEUE` right after
every sample has been drop-cast *and* transferred out to the external heater
(the internal deck plate is empty at that point), `EXTERNAL_HEATER_QUEUE`
the instant the *last* sample's own `transfer_to_characterization` leg
completes — not after that well's remaining cooldown/characterization, which
could still take a while. Also
reachable standalone via `ExternalHeaterActivateWorkflow` -- e.g. the
dashboard's "Activate external heater" button — same rationale as
`HeaterActivateWorkflow`. `MaraBatchWorkflow`/`PickupWorkflow` (annealing
happens in place on the deck, no external heater involved) only ever touch
`HEATER_QUEUE`.

**`TwoStepSynthesisWorkflow` plays two separate OT-2 protocols in
sequence, each behind its own deck-confirm gate:**
`mara_formulate.py` (`robot_protocols/protocols/synthesis/`) fills and mixes
the precursor `plate_96` — no film plate, no drop-casting — then
`mara_drop_cast.py` reads that same physical `plate_96` (left in place
between runs) and hot drop-casts the film plate, longest `anneal_min` first.
Splitting them exists so the Dobot can start transferring films while
drop-casting is still mid-plate — the CSV row schema (and therefore the CSV
itself) is shared and parsed identically, independently, by both files, same
self-contained-protocol-file philosophy as every other file under
`robot_protocols/protocols/`. `BatchRunInput.protocol_path`/
`preflight_image_path` are `mara_formulate.py`'s upload; the new
`drop_cast_protocol_path`/`drop_cast_preflight_image_path` fields are
`mara_drop_cast.py`'s — both fields are `None`/unused by every other
workflow that reuses `BatchRunInput`. Each of the two protocols gets its own
`approve_run` signal (the second reuses the same signal name — `self._approval`
is reset to `None`, along with `self._preflight`, right after the first run
goes terminal, so the dashboard's generic `awaiting_approval` stage/photo/
approve-reject buttons correctly re-fire for the second protocol's own photo
without any dashboard-side changes) — one gate total for `mara_drop_cast.py`
covering the whole plate, not one per film (see below).

**`mara_drop_cast.py` drop-casts exactly one film per OT-2 run, not the
whole plate in one continuous run:** its `target_film_id` runtime parameter
(1-16, row-major `A1`..`D4`, same numbering `set_film_plate_16` uses) picks
which; the full batch CSV is still loaded/validated every run (a film's
source precursor well, and that well's position in `plate_96`, both depend
on every other sample's own well assignment), but only the targeted film
actually gets drop-cast. `TwoStepSynthesisWorkflow.run()` uploads
`mara_drop_cast.py` once (one `protocol_id`/`batch_csv_file_id`, one
deck-confirm gate for the whole plate), then loops `start_confirmed_run`
once per film, longest `anneal_min` first (enforced by the loop's own sort
now, not baked into a single run's internal drop order the way it used to
be) — passing a different `target_film_id` via
`StartRunInput.run_time_parameters` each time. This loop is strictly
sequential, not concurrent: the OT-2 only allows one active run at a time
(`RunAlreadyActive`, `ot2/runtime.py::get_current_run`), so each film's
`start_confirmed_run` call waits for the *previous* film's run to go fully
terminal — including its own `HOT_CAST_SECONDS` hold and `drop_tip` — before
it can even be created.

**Hot-cast timing (`mara_drop_cast.py`, `workflows.py`'s
`TwoStepSynthesisWorkflow`):** unlike the real-time-critical `PickupWorkflow`
pickup, the Dobot transfer here only starts once a film's own drop-cast run
is *completely* done — not mid-run. Within each film's per-film loop
iteration, `TwoStepSynthesisWorkflow.run()` polls that run's own
`TIMER_START` marker (a fresh command list/cursor, since it's a new `run_id`
each time — `mara_drop_cast.py`'s `drop_cast_single` fires it immediately
after dispensing, before its own `HOT_CAST_SECONDS`, 100s, hold; kept only
for `self._marker_fired_at`/dashboard visibility, not used to trigger
anything) alongside `get_run_status`, until both the marker's been seen and
the run itself has gone fully terminal (its `HOT_CAST_SECONDS` hold and
`drop_tip` both done). Only then does it wait `TRANSFER_START_DELAY` (20s,
a flat grace period, not computed from the marker) and call
`transfer_to_external_heater` — fully `await`ed, not fired as a background
task, so the *next* film's `start_confirmed_run` can't run until this
transfer has completely finished (on top of the OT-2's own hard one-run-at-
a-time constraint). Since the Dobot never moves for a *drop-cast* transfer
until the OT-2 has completely stopped moving on this film, there's no
overlap window to protect there the way `PickupWorkflow`'s pickup timing
has to.

Annealing is the time-critical side, though, and is **not** serialized
behind the drop-cast loop: the instant a film's own `transfer_to_external_heater`
completes, an `anneal_and_finish` background task is spawned right there
(`asyncio.create_task`, appended to `finish_pending`) to wait out that
film's own `anneal_min` and then call `transfer_to_characterization` —
running concurrently while the loop moves on to casting/transferring
whatever films are left, not queued up to start only once every film has
been drop-cast (an earlier version of this loop had that bug: it built the
`anneal_and_finish` task list only after the `for` loop over every sample
had already finished, so a short-`anneal_min` film cast late in the batch
could sit over-annealed for however long the rest of the batch still took
to cast). Because both the loop's own `transfer_to_external_heater` calls
and every spawned `anneal_and_finish`'s `transfer_to_characterization`
calls share `DOBOT_QUEUE`'s single concurrency slot (one physical arm),
whichever becomes ready first is the one actually sent to the queue first
— an already-elapsed anneal deadline fires immediately once its task is
created, ahead of the loop's own next `transfer_to_external_heater` call if
that one's still mid-wait, so the arm effectively prioritizes pulling an
annealed film off the external heater over starting the next film's own
anneal clock. Handled inside the `TwoStepSynthesisWorkflow` parent, not the
child, so the parent alone can tell once every film is off the external
heater and turn that heater off automatically (see above). `transfer_to_characterization`
(`dobot/activities.py`) takes no lock and does no gantry coordination at
all — same as every other Dobot leg in this pipeline (see `DANGER_WELLS`'s
comment) — since the characterization plate it drops the film onto isn't
mounted on the gantry. The `TwoStepFilmWorkflow` child that takes over from
there enforces whatever's left of `POST_ANNEAL_COOLDOWN` (5 min) counted
from when the film landed on that plate (`char_transfer.end_time`), then
waits for a human to click "Characterize" (`mark_characterize_ready`)
confirming they've physically placed the plate onto the Tsuru gantry —
grid PL characterization starts immediately on that click, unlike
`PickupWorkflow`'s own `mark_characterize_ready`, which waits a further
`CHARACTERIZE_START_DELAY` after the click.

**Dobot/Tsuru arm collision avoidance (`dobot/activities.py`, `tsuru/activities.py`, `worker.py`):**
carried over from the Kamome rig this replaced — the probe rests near the
A1 side of the plate, so a Dobot transfer into `DANGER_WELLS` (`A1`, `A2`,
`B1`, `B2`) can physically hit it unless the gantry parks clear first.
**`TsuruCharacterize.home()` and `tsuru_sdk.Tsuru.home()` are two different
positions, not aliases of each other — mixing them up caused a real
near-collision on the bench.** `tsuru_sdk.Tsuru.home()` (the raw firmware
`home` command) moves straight to the firmware's own hardcoded `(0, 0)`
(`Tsuru_Firmware.ino`'s `homex = 0, homey = 0`) — a position that was never
verified clear from an arbitrary well. `TsuruCharacterize.home()` instead
sends the raw `park,home,{X},{Y}` command to
`tsuru_sdk.config.HOME_POSITIONS["home"]` — a *different* point, actually
measured safe on the physical rig — and is what `characterize()`,
`characterize_grid()`, and `position_camera()` all route every well move
through (home → well → home, not a direct path from wherever the gantry
previously sat). `TsuruCharacterize.park()` is the separate, further step
for full Dobot clearance: the same safe `home()` waypoint first, then the
raw `park,park,0,0` command on to the true `(0, 0)` park position — via
`robot_protocols/tests/tsuru_test.py`'s `park_sequence()`, since
`tsuru_sdk.Tsuru` doesn't expose either step as a method of its own. No
Dobot transfer leg calls `park()` (or any gantry method) anymore — every
`DANGER_WELLS`-adjacent guard that used to call it before a transfer
(`park_for_transfer`, held under `arm_lock`) was removed once the rig's
geometry stopped putting the Dobot near the Tsuru probe on any leg,
`transfer_to_characterization` included once its characterization plate
became a separate, human-placed item instead of something gantry-mounted
(see the "Hot-cast timing" note above). `park()` today is reachable only as
an explicit manual action — the `park_gantry` activity/`ParkGantryWorkflow`
(e.g. the dashboard's "Park gantry" button) — plus internally at the end of
`characterize_grid()`/`characterize_grid_multi()`/`camera_captures()` to
leave the gantry clear when those sweeps finish.
`characterize_film`/`characterize_film_grid`/`camera_capture` call
`TsuruCharacterize.home()` (via
`characterize()`/`characterize_grid()`/`position_camera()`), never `park()`
directly, since they only need the safe waypoint. Unlike Kamome's
`park(side)`, Tsuru's home/park positions aren't directional, so there's no
side argument anymore. `TsuruActivities` still holds its own
`asyncio.Lock` (`arm_lock`, constructed once in `worker.py`) to serialize
its own gantry-moving activities against each other, but `DobotActivities`
no longer takes this lock (or a `TsuruActivities` reference) at all — the
two robots' activities no longer coordinate with each other in any way.
`DANGER_WELLS` itself hasn't been re-verified on the physical Tsuru bench —
confirm before trusting it live.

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
the second would risk double-playing a run. The Ocean HDX background
capture used to be a blocking terminal `input()` prompt inside
`TsuruActivities.connect()`; it's now its own `capture_background` activity
(`CaptureBackgroundWorkflow`, `TSURU_QUEUE`), triggered on demand from the
dashboard's "Capture background" button instead of blocking worker startup.
`connect()` still opens the Ocean HDX session but no longer captures a
background itself. The human action stays exactly as deliberate — cap the
probe / block excitation, *then* trigger the capture — just confirmed by a
button click instead of an Enter keypress. `characterize_film`/
`characterize_film_grid` both refuse to run live (raise `RuntimeError`)
until a background has been captured at least once (`self._wavelengths is
None` is the guard).

**`PickupWorkflow` doesn't characterize immediately after `transfer_film`
completes** — after the Dobot moves the film onto the characterization
plate, it waits for a human to click "Characterize"
(`mark_characterize_ready`, e.g. the dashboard's button) confirming the film
is actually prepared there, then waits `CHARACTERIZE_START_DELAY` (5 min,
`workflows.py`) after that click before running a real grid PL scan
(`characterize_film_grid`, 9-point 3x3 — collapsed to one representative
result via `_summarize_characterize_grid`, which picks the point with the
strongest signal rather than assuming the center point). This only applies
to the real pipeline: `FilmWorkflow` (the simulated demo path) still uses
`_transfer_and_characterize`'s original immediate single-point
`characterize_film` call with no human-in-the-loop confirm step, so the demo
stays fast (seconds) as a quick sanity check rather than a physical-timing
simulation. `TwoStepFilmWorkflow` has the equivalent gate for the two-step
pipeline (see the "Hot-cast timing" note above) — same
`mark_characterize_ready` signal name, but grid characterization starts
right on the click, with no `CHARACTERIZE_START_DELAY` wait after it, since
that click already confirms a human just finished physically placing the
film's plate on the gantry. `PickupWorkflow` itself stops at `FilmStatus.AWAITING_CAMERA`
once its PL read is done, not `DONE` — once every well's PL read is done,
`MaraBatchWorkflow` calls `park_gantry` (a real hardware move) to clear the
gantry, then waits for a human to signal `confirm_lights_on` before running
the real `camera_captures` sweep activity once for the whole batch (same
gate/shape and `park_gantry` step as `TwoStepSynthesisWorkflow`'s own camera
sweep, see below), before marking each film `DONE`. It does not also call
`zero_gantry` — that's a one-time-per-session manual calibration step, and
as of the removal of `ZeroGantryWorkflow` there's no workflow left in this
codebase wired to that activity at all (see the Safety notes below).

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
  cli/
    starter.py / status.py                          -- demo pipeline entry points
    batch_starter.py / batch_status.py                -- real pipeline entry points
    manual_starter.py / manual_status.py              -- manual pipeline entry points
    two_step_starter.py / two_step_status.py          -- two-step synthesis pipeline entry points
    dashboard.py    FastAPI browser alternative to batch_starter.py + approve_run signal
  dobot/
    activities.py DobotActivities (transfer_film)
    dobot.py      real Dobot E6 transfer (DobotTCP + waypoints.json)
    *.json        waypoints.json + inline/external/characterize_A1toD4.json,
                    dobot.py's own WAYPOINTS_FILES -- every well's real
                    "{cell}_inline"/"{cell}_external"/"characterize_{cell}" points
  tsuru/
    activities.py TsuruActivities (characterize_film, characterize_films,
                    characterize_film_grid, camera_capture, capture_background,
                    zero_gantry)
    tsuru_gantry.py real Tsuru positioning (tsuru_sdk) + characterize_grid's scratch-PlateType math
    ocean_hdx.py    real PL spectrum capture (OceanDirect SDK) + OceanView .txt export
    camera.py       USB webcam capture for camera_capture (LiveFrameGrabber)
    connection.py, tsuru.py -- pre-tsuru_sdk local copies, not imported by tsuru_gantry.py/
      ocean_hdx.py (those go through the external editable `tsuru_sdk` package instead)
  hotplate/
    activities.py HeaterActivities (activate_heater, deactivate_heater)
    hp_rct5.py    real IKA RCT 5 hotplate control (raw pyserial, IKA NAMUR protocol)
  robot_protocols/  reference-only / not wired into the pipeline (mostly standalone
            scripts and fixtures -- don't import from workflow/activity code except
            where noted below)
    protocols/mara_ot2.py       the actual OT-2 protocol file (uploaded to the robot, not imported here)
    protocols/kamome_gantry.py, tsuru_camera_scan.py, tsuru_pl_grid_scan.py -- standalone
      protocol/scan scripts, not used by the Temporal pipelines
    kamome/  leftover from the Kamome rig this replaced
    home/    standalone homing scripts (ot2_home.py works as-is; dobot_home.py/
             kamome_home.py are reference-only and don't currently resolve)
    tests/   tsuru_test.py -- standalone park-sequence script, imported by
             tsuru/tsuru_gantry.py (TsuruCharacterize.park's park_sequence)
             despite living here
  ot2/
    runtime.py    CapyClient -- HTTP client for the OT-2's Opentrons API
    preflight.py  camera-snapshot save (snap_deck_photo) -- no prompt here, see approve_run below
    timers.py     TIMER_START marker regex, sample CSV reading
    activities.py upload_and_snap_preflight, start_confirmed_run, get_run_status, list_new_markers
    shared.py     dataclasses passed between MaraBatchWorkflow and its activities
```

## Safety and start-up changes (2026-12-01)

- **Hotplates off on every way out.** `MaraBatchWorkflow` and `TwoStepSynthesisWorkflow` wrap `run()` in
  `try/finally` and call `deactivate_heater` (`_heaters_off`, bounded timeout, behind
  `workflow.patched("heater-off-on-exit")`). This covers success, failure, a rejected deck photo and a cancel
  (STOP). Tested on the Temporal test server: `tests/test_safety_workflows.py`.
- **The worker starts with whatever is connected** (`mara_system/devices.py::try_connect`). A device that does not
  connect gets no worker on its queue, so steps that need it wait in Temporal, never with a fake result.
  `MARA_REQUIRE=dobot,heater` makes chosen devices mandatory. `MARA_SKIP_TSURU=1` leaves the Tsuru/Tsubame station
  out. The worker prints a device table at start-up.
- **`BatchRunInput.characterize=False`** (two-step only): each film stops once it is on its characterization plate
  and has cooled. There is no PL grid and no camera sweep, so a batch can run without Tsubame.
- **Hotplate watchdog** (`IKA_WATCHDOG_S=60`, opt-in): the worker re-arms the IKA's own `OUT_WD1@s` watchdog while
  heating. If the worker or the PC dies, the plate switches itself off. Verify on the bench before relying on it.
- **Tsuru is optional to install.** It is no longer in `pyproject.toml` (uv needed the `../Tsuru` folder just to lock).
  `Start-Lab` runs `uv pip install -e ..\Tsuru` when that folder exists. The worker imports the Tsuru/OceanDirect
  code only when it connects to Tsubame, so `uv sync --extra hardware` and the worker work without it.
- Tests: `PYTHONPATH=. python -m pytest tests/` (no hardware; the SDK downloads its test server once).

## Safety notes

- `MARA_LIVE_HARDWARE` defaults to off. Nothing physical moves unless
  explicitly set.
- The deck-confirm gate (`approve_run` signal, blocking `wait_condition` in
  `MaraBatchWorkflow`) and the Ocean HDX background capture (the
  `capture_background` activity, triggered on demand via
  `CaptureBackgroundWorkflow` — e.g. the dashboard's "Capture background"
  button) are real, deliberate human gates — not something to automate
  away. Sending `approve_run(True)` without a human having actually checked
  the deck photo, or triggering `capture_background` without having
  actually capped the probe first, defeats the whole point of the gate.
- **The Tsuru gantry's coordinate system doesn't survive a worker
  restart.** `tsuru_sdk.connection.TsuruConnection.open()` resets the
  Arduino on every new serial connection (see its own `reset_delay`
  docstring), which resets the firmware's stepper position counters to
  wherever the gantry physically happens to be at that moment — not the
  true, physically-measured origin. `zero_gantry`
  (`TsuruCharacterize.zero()`, `tsuru/activities.py`) re-anchors it, but
  only means anything if the gantry was manually pushed to its real
  hard-stop corner (probe fully left, plate fully away from the motor)
  immediately beforehand. **`ZeroGantryWorkflow` — the only workflow that
  ever called the `zero_gantry` activity — was removed**, so as of now
  nothing in this codebase can actually trigger that calibration step; a
  new one-off workflow/script would need to call `"zero_gantry"` by name
  against `TSURU_QUEUE` to run it again. This was already a soft
  requirement rather than a hard-enforced one:
  `TsuruActivities._require_zeroed()`, which used to block
  `characterize_film`/`characterize_films`/`characterize_film_grid`/
  `camera_capture`/`park_for_transfer` from running live until `zero_gantry`
  had succeeded that session, was itself removed earlier as "redundant
  friction" once calibration became a one-time manual step before a run
  (see `TsuruActivities`' own class docstring) — so none of those
  activities refuse to run live for lack of a zero anymore, they'll just
  silently trust whatever origin the Arduino picked up on its last serial
  reset. This was the real root cause behind a recurring "home moves to the
  wrong place" bug that looked at first like a Python/coordinate bug but
  wasn't — worth remembering if it resurfaces now that nothing re-zeroes
  automatically. On top of that, `TsuruCharacterize` (`tsuru_gantry.py`)
  tracks its own last commanded waypoint (`_last_position`) and `zero()`
  refuses to run at all if that was `home()` — `HOME_POSITIONS["home"]` is
  only a verified-safe waypoint, not the true hard-stop corner, so zeroing
  there would silently corrupt every later absolute move exactly like the
  home/park mixups above. Only `park()` (the real corner) or an
  untracked/fresh position — a new `connect()`, or a human physically
  pushing the gantry by hand, neither of which software can observe — are
  trusted.
