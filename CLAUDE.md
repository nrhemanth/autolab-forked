# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

The `demo` branch: a show-only cut of Mara's thin-film lab pipeline, where all
three robots move for real but no science data is produced. `DemoWorkflow`
(`mara_system/workflows.py`) loops over the films in a CSV: the Opentrons OT-2
drop-casts, the Dobot Magician E6 transfers, and the Tsubame gantry runs its 3x3
scan motion. Hotplates, spectrometer, camera, Datalab and the dashboard are
deliberately gone. The full pipeline is on the `Q2D_runs` branch; don't port
features back here unless the demo needs them.

## Commands

See README.md for the bench checklist and run sheet.

```powershell
uv sync --extra hardware                         # needs ../Tsubame checked out
temporal server start-dev                        # Temporal must be running
uv run python -m mara_system.worker              # CONNECTS TO REAL HARDWARE
uv run python -m mara_system.cli.demo_starter    # upload, approve, run, print progress
```

There is no test suite or lint config.

**Never start `mara_system.worker` to check a change unless the user asks for that
run.** There is no simulated mode. Starting it powers on and enables the Dobot and
resets the gantry's origin, and shutting it down moves the gantry. Verify with
imports (importing it is safe), the workflow against stub activities on an isolated
Temporal server, and fake sockets or serial connections.

## Architecture

**Determinism boundary:** `workflows.py` must stay deterministic and replayable,
with no I/O or `datetime.now()`. Real I/O lives in `ot2/activities.py`,
`dobot/activities.py`, and `Tsubame/activities.py`. Workflows call activities by
name, which keeps hardware libraries out of workflow imports.

**One task queue per robot, one concurrency slot each** (`worker.py`), matching the
physical limit of one arm per robot. Don't raise it without making the driver
thread-safe. The queues are named `demo-*` rather than the production `mara-*` so
tasks left on a server by an earlier run can't move hardware when this worker
starts.

**Connections live for the whole worker process.** Reconnecting the Dobot is slow,
and reopening the gantry's serial port resets its origin.

**One OT-2 run per film.** `mara_drop_cast.py` is uploaded once and played once per
film with different `target_film_id` and `tip_index` runtime parameters. The OT-2
allows one active run at a time. The protocol file is uploaded to the robot, not
imported, so it can't share code with the rest of this package.

**One robot moves at a time.** The Dobot only starts once the film's OT-2 run has
reached `succeeded`, and any other terminal status stops the workflow before the
arm moves.

## Safety

- **The deck-photo gate is a real human gate.** `approve_run` must come from a person
  who has actually checked the photo. Never send it automatically.
- **Physical moves are never retried automatically** (`NO_RETRY` in `workflows.py`).
  After a failure the arm or gantry may be in an unknown state. Upload and play are
  also single-attempt, since a retried play could double-play a run.
- **The gantry's origin is wherever it sat when the serial port opened.** Opening the
  port resets the Arduino and its position counters. It must be at its hard-stop
  corner when the worker starts. This was the real cause of a recurring "home moves to
  the wrong place" bug that looked like a coordinate bug.
- **`TsubameGantry.home()` and `tsubame_sdk.Tsubame.home()` are different positions.**
  The SDK's raw `home` goes straight to the firmware's (0, 0), which nearly caused a
  collision from a well. The class's `home()` goes to the measured-safe
  `HOME_POSITIONS["home"]`. Route every well move through it.
- **Dobot `MAX_Z_MM` only covers MovL approach moves.** `_move_to_home` uses MovJ,
  whose path isn't Z-bounded, because MovL to `start_pos` from an arbitrary pose is
  rejected by the controller.
- **Keep the Dobot's move sequence and waypoints as they are** unless they've been
  re-verified on the bench. They were tuned against real collisions.
- **Pipette heights assume the heaters are physically in place,** even though they
  stay off.
