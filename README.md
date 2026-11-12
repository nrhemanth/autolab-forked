# Mara three-robot demo

A show-only version of Mara's thin-film lab pipeline. For each film, the three
robots run one after another:

1. **Opentrons OT-2** drop-casts the film.
2. **Dobot Magician E6** moves it off the deck.
3. **Tsubame gantry** runs the 3x3 scan motion around that well.

The hotplates, the spectrometer, the camera, Datalab and the dashboard are all
removed, and no data is recorded. The full pipeline lives on the `Q2D_runs`
branch.

There is **no simulated mode**. Starting the worker connects to the real robots.

## Setup

```powershell
uv sync --extra hardware
```

This needs the Tsubame SDK checked out next to this repo at `../Tsubame`.

## Before the show

Temporal must be running:

```powershell
temporal server start-dev
```

Stop any other Mara worker, since only one process can hold the gantry's COM
port. Then set up the bench:

**Gantry**

- [ ] With the worker stopped, push the gantry by hand to its hard-stop corner
      (probe fully left, plate fully away from the motor). Do this *before*
      starting the worker: connecting resets the gantry's origin to wherever it
      physically sits.

**OT-2 deck**

- [ ] Slot 2: a 20 µL tiprack with the tips this run will use.
- [ ] Slot 8: 96-well plate with liquid in the source well (well A1 for the
      default CSV). Each film draws 5 µL.
- [ ] Slot 6: film plate on the heater, with substrates at each film position.
      Leave the heaters in place but off, because the protocol's pipette heights
      are calibrated to the heater top.

**Dobot**

- [ ] The off-deck drop-off positions are clear.
- [ ] Nobody is inside the reach of any robot.

## Simulating it first

```powershell
uv run python -m mara_system.simulate                       # demo_films.csv, tips from 1
uv run python -m mara_system.simulate my_films.csv --first-tip 5
```

This writes `mara_simulate.html` and opens it: a playable timeline of every
command all three robots will receive, in order, with the OT-2 deck, the Dobot's
waypoints and the gantry's travel drawn live. It needs no Temporal and no robots,
and it opens no ports. It runs the real `DobotTransfer.transfer`,
`TsubameGantry.scan_grid` and `mara_drop_cast.py` code against recorders, so
the commands, waypoints, gantry targets and sleeps are exact. Move durations are
estimates. If that code would raise for your CSV (a missing waypoint, a bad tip
index), the simulation stops at that point and exits non-zero. Add `#t=130` to
the page's URL to open it at that second.

## Running it

Terminal 1:

```powershell
uv run python -m mara_system.worker
```

Terminal 2:

```powershell
$env:ROBOT_URL = "http://192.168.1.102:31950"
uv run python -m mara_system.cli.demo_starter
```

The starter uploads the protocol, saves a deck photo to `preflight.jpg`, and asks
you to approve it. **Nothing moves until you type `y`.** After that it prints each
step live. The Temporal web UI at http://localhost:8233 also makes a good screen
to show during the run.

### Or from the browser

Instead of the starter in Terminal 2, run the web UI:

```powershell
$env:ROBOT_URL = "http://192.168.1.102:31950"
uv run python -m mara_system.web.server
```

Then open http://localhost:8000. It does the same job as the starter. It shows
the films, lets you set the first tip, displays the deck photo with Approve and
Reject buttons, and shows each film's progress through the OT-2, the Dobot and
the Tsubame. Approve only unlocks once the photo has loaded and you've ticked
that you checked the deck. The server only listens on localhost, so nobody else
on the network can approve a run. It also refuses to start a second demo while
one is running.

The page can't stop the robots. Closing it, or stopping the server, leaves the
run going.

`demo_films.csv` chooses the films and their order. `film_num` is the film
position (1-16, row by row, so 1 = A1 and 16 = D4), and `well` is the source well
on the 96-well plate.

## Running it again

Between rehearsals:

1. Move the films back from their off-deck positions to the deck by hand.
2. Replace the used tips, or skip past them. For example, after a 4-film run:

   ```powershell
   uv run python -m mara_system.cli.demo_starter --first-tip 5
   ```

The gantry parks itself after every film, so you can leave the worker running. If
you do restart it, the gantry parks on shutdown, which is the same corner its
origin is measured from.

## If something goes wrong

The demo stops at the first failure and never retries a physical move
automatically. **Use the physical e-stops for anything urgent**, since stopping the
software doesn't stop a move already in progress.

| Problem | What to do |
| --- | --- |
| Dobot alarm or collision stop | Check the arm is clear, run `uv run python mara_system/robot_protocols/protocols/transfer/clear_alarm.py`, then start a new run |
| Starter prints `OT-2: paused` or similar | Resolve it on the OT-2 touchscreen or in the Opentrons App |
| Gantry moves to the wrong place | Its origin is wrong. Stop the worker, push the gantry to its hard-stop corner by hand, and restart |
| A stuck run needs abandoning | `temporal workflow terminate --workflow-id <run id>`. This won't stop a move already in progress |

After a failure, check where each film and tip ended up before starting a new run.

## Configuration

| Variable | Default | Used by |
| --- | --- | --- |
| `ROBOT_URL` | `http://192.168.1.102:31950` | starter |
| `DOBOT_IP` | `192.168.1.106` | worker |
| `TSUBAME_PORT` | `COM6` | worker |
| `TSUBAME_PLATE_TYPE` | `Thinfilm_16` | worker |
