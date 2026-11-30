# CLAUDE.md

Manual-operation branch: one Temporal worker per robot and a FastAPI web app
with one tab per robot, so each robot can be run on its own. See README.md
for setup and usage. The automated end-to-end pipelines (hotplates, Datalab,
camera, two-step synthesis) live on `Q2D_runs`, not here.

| Tab | Robot | Worker | Task queue |
| --- | --- | --- | --- |
| PL gantry | Tsubame gantry + Ocean HDX | `mara_system.worker gantry` | `mara-tsubame` |
| Formulation & drop-cast | OT-2 | `mara_system.worker ot2` | `mara-ot2` |
| Transfer | Dobot E6 | `mara_system.worker dobot` | `mara-dobot` |
| Film synthesis | OT-2 + Dobot | both of the above | `FilmSynthesisWorkflow` on the orchestration queue |

## Layout

```text
mara_system/
  models.py              request/result DTOs for all three robots, plate_wells(), film_well(), safe_name()
  workflows.py           all workflows; ALL_WORKFLOWS is registered by every worker
  worker.py              `worker gantry|ot2|dobot` (one or more); each also polls the orchestration queue
  jsonio.py              atomic JSON writes (retries os.replace on Windows)
  Tsubame/               PL gantry (from the pl_gantry branch)
    activities.py        pl_scan, capture_background, park_gantry, zero_gantry
    tsubame_gantry.py    TsubameCharacterize: home/park/zero, sweep_single, sweep_grid
    ocean_hdx.py         OceanHDX (OceanDirect SDK, imported lazily) + OceanView .txt export
  ot2/
    activities.py        OT2Activities: ot2_prepare (upload + deck photo), ot2_start_run,
                         ot2_run_state, ot2_list_markers, ot2_stop_run, ot2_home, ot2_set_lights
    runtime.py           MaraClient, httpx client for the Opentrons HTTP API
    batch_csv.py         pure batch-CSV validation (mirrors the protocols' own checks)
    shared.py, timers.py activity DTOs, TIMER_START regex
  dobot/
    activities.py        DobotActivities: dobot_transfer, dobot_status/home/clear_alarm/gripper
    dobot.py             DobotE6 (raw TCP, port 29999) + DobotTransfer (waypoint moves)
    *.json               waypoints: start/safe points, {cell}_inline, {cell}_external, characterize_{cell}
  robot_protocols/protocols/synthesis/
                         OT-2 protocol files uploaded to the robot (not imported here) + labware/
  web/
    server.py            app, /api/status, /api/workflows/{id}; includes the three routers
    pl.py, ot2.py, transfer.py, synthesis.py   one router per tab (/api/pl, /api/ot2, /api/transfer, /api/synthesis)
    index.html, static/  vanilla JS, no build step: common.js + one script per tab
```

## Rules

- **Every worker drives real hardware.** Never start `mara_system.worker` to
  test something. To test, run a separate Temporal dev server on another port
  (`temporal server start-dev --port 7299 --headless`) and inject fakes: a
  fake gantry/spectrometer into `TsubameActivities`, a fake arm into
  `DobotActivities._arm`, and point `OT2Activities` at a mock HTTP server
  (or mara-mock-robot).
- **Determinism boundary:** `workflows.py` does no I/O; activities are
  invoked by name. Keep it that way.
- **No automatic retries of anything that moves hardware**
  (`RetryPolicy(maximum_attempts=1)`): gantry moves, background capture,
  protocol upload, run start, Dobot moves. Only read-only OT-2 polls retry.
- **Human gates stay human.** The OT-2 deck photo must be approved
  (`approve` signal) before each protocol plays. Capture background only
  after the probe is capped. Don't automate these away.
- **Stop semantics:** gantry and Dobot runs execute in a thread and heartbeat.
  On cancel they finish the current point/film (the hardware can't be
  interrupted safely mid-move), then report cancelled. Their workflows use
  `WAIT_CANCELLATION_COMPLETED`. Cancelling `OT2BatchWorkflow` sends "stop"
  to the OT-2 run in progress (the OT-2 halts mid-step).
- **Status files are best-effort** (`jsonio.write_status`). A failed status
  write must never fail a hardware action. Windows refuses `os.replace` onto a
  file the web app has open, which once failed an activity after the OT-2
  had already started playing.
- **home vs park (gantry):** `TsubameCharacterize.home()` is the verified safe
  waypoint; `park()` goes home and then to (0, 0). Never call
  `tsubame_sdk.Tsubame.home()` (raw firmware home), which caused a
  near-collision. Every sweep enters and exits through `home()`.
- The grid step is capped at `MAX_GRID_STEP_MM` (15 mm). Don't raise it
  without verifying on the bench.
- **The web app never imports hardware code.** It learns robot state from
  `results/_gantry_status.json`, `_ot2_status.json`, `_dobot_status.json`
  and checks worker liveness through the pollers on each robot's queue.
- **The robots don't coordinate with each other**, except in the Film
  synthesis tab. There is no lock between workers. The Q2D runs confirmed
  (2026-08-17) that no Dobot leg comes near the gantry probe; re-check that
  if the layout changes.
- **The OT-2 and the Dobot collide if both move.** `FilmSynthesisWorkflow`
  only ever moves one: it homes the OT-2 before every Dobot move (`ot2_home`
  refuses during an active run) and only casts when the Dobot is at
  `start_pos` (every transfer ends there). Everything is awaited in
  sequence; never add background/concurrent robot steps to it. While a
  synthesis run is active, `web/ot2.py` and `web/transfer.py` refuse
  anything that moves either robot (`refuse_during_synthesis`); keep that
  for any new robot-moving endpoint. Synthesis runs live in
  `results/ot2/<folder>/` with `request.json` `"kind": "synthesis"`.
- OT-2 protocol files are chosen by name from `models.FORMULATE_PROTOCOLS` /
  `DROP_CAST_PROTOCOL`; the browser never sends a file path. If a protocol's
  CSV schema or limits change, update `ot2/batch_csv.py` to match.
- Drop-cast tip mapping is the Q2D one: film n uses tip n of the 20 µL rack
  (column-major), plus the user's tip offset.
