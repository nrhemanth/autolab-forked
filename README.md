# Mara manual

Run each Mara robot on its own from one web page. There is one tab per robot:

| Tab | Robot | What it does |
| --- | --- | --- |
| **PL gantry** | Tsubame gantry + Ocean HDX | Collect photoluminescence (PL) spectra, single point or 3×3 grid per well |
| **Formulation & drop-cast** | OT-2 liquid handler | Fill and mix the precursor plate from a batch CSV, then drop-cast films one at a time |
| **Transfer** | Dobot E6 arm | Move films between the OT-2 deck, the external hot plate and the characterization plate |

Each robot has its own worker, so you only start the ones you need. Nothing
links the robots together: this branch has no automatic pipeline and doesn't
control the hotplates. The automated end-to-end runs are on the `Q2D_runs`
branch.

---

## 1. One-time setup

Do this once per computer.

1. **For the PL gantry only:** clone the Tsubame repo next to this one:

   ```text
   GitHub/
     autolab/    <- this repo
     Tsubame/    <- gantry SDK
   ```

   Then install the Ocean Optics **OceanDirect SDK** with Ocean Optics' own
   installer. It is not a pip package.

2. **Install the Python dependencies.** From the `autolab` folder:

   ```powershell
   uv sync --extra hardware
   "C:\Program Files\Ocean Optics\OceanDirect SDK\Python" | Out-File -Encoding utf8 .venv\Lib\site-packages\oceandirect_sdk.pth
   ```

   The second line lets Python find the OceanDirect SDK. If you never use
   the gantry on this computer, `uv sync` is enough.

3. **Install the Temporal CLI** (the `temporal` command). To check, run
   `temporal --version`.

4. **Settings.** Create a file called `.env` in the `autolab` folder with the
   addresses of your robots:

   ```ini
   TSUBAME_PORT=COM6
   ROBOT_URL=http://192.168.1.102:31950
   DOBOT_IP=192.168.1.106
   ```

   The full list is in [Settings](#settings).

---

## 2. Starting a session

Open PowerShell windows in the `autolab` folder: one for Temporal, one for the
web app, and one for each robot you want to use.

### Temporal (the job scheduler)

```powershell
temporal server start-dev
```

### A worker for each robot you need

Each of these connects to real hardware. Start only the ones you need.

```powershell
uv run python -m mara_system.worker gantry   # PL gantry tab
uv run python -m mara_system.worker ot2      # Formulation & drop-cast tab
uv run python -m mara_system.worker dobot    # Transfer tab
```

You can also run several in one window, for example
`uv run python -m mara_system.worker ot2 dobot`. Separate windows are easier
to restart one robot at a time.

What each worker does when it starts:

- **gantry:** resets the gantry controller and opens the spectrometer.
  **Before you start it, push the gantry to its hard-stop corner** (probe
  fully left, plate fully away from the motor). Every later position is
  measured from where the gantry is at that moment. Check the printed
  `TSUBAME_PLATE_TYPE` and `PL offset` lines against your plate.
- **ot2:** doesn't move anything. It checks that the robot answers and keeps
  checking every 10 seconds.
- **dobot:** powers on and enables the arm. This doesn't move it.

### The web app

```powershell
uv run python -m mara_system.web
```

Open <http://localhost:8001>. Each tab has a dot that is green when its
robot's worker is running. The chips at the top show the details for the tab
you're on.

---

## 3. PL gantry tab

### Step 1: capture a background

The background is a dark spectrum that is subtracted from every measurement.
Scans won't start until one has been captured.

1. Enter the **Integration time (ms)**.
2. Cap the probe or block the excitation.
3. Tick **"The probe is capped / excitation is blocked"**.
4. Click **Capture background**. The step 1 badge turns into a green tick.
5. **Uncap the probe** and turn the excitation back on.

Capture a new one whenever you change the integration time, restart the
gantry worker, or conditions change (lamp, room light, a long gap).

### Step 2: choose the mode and wells

1. Pick **Single point** or **3×3 grid**. In grid mode you can set the
   **Grid spacing (mm)**; the default and maximum is 15 mm. Grid points are
   numbered like a phone keypad, 5 is the center:

   ```text
   1 2 3
   4 5 6
   7 8 9
   ```

2. Click wells on the plate map to select them.
3. Optional: type a **sample ID** next to each well (it goes into the file
   names). To fill several, paste a column of IDs from a spreadsheet into the
   first box.
4. Optional: enter a **Run name**, then click **Start collection**.

Wells are measured in plate order (A1, A2, … D4).

### Step 3: watch the run

The spectrum chart shows the newest spectrum. Click points in the plate map
or the table to overlay up to 8 spectra. The plate heatmap colors each point
by peak intensity. ★ marks the brightest point in the table.

**Stop** finishes the current point, then returns the gantry home (single
point) or parks it (grid). Spectra collected before the stop are kept.
**Park gantry** moves the gantry home and then to the park corner.
**Download .zip** downloads every file from the run.

---

## 4. Formulation & drop-cast tab (OT-2)

This tab only drives the OT-2. **It doesn't control the hotplates.** Set the
deck hotplate to the CSV's `hotcast_temperature` by hand before you
drop-cast. The tab shows the temperature to use.

### Step 1: load the batch CSV

Click **Choose a batch CSV** (or drop the file onto it). Both protocols read
the same CSV, with these columns:

```text
sample_id,film_num,film_well,well,anneal_time,anneal_temperature,hotcast_temperature,PbI2_vol,MAI_vol,BAAc_vol,PbI2_ratio,MAI_ratio,BAAc_ratio
```

- `film_num` (1–16) is the film plate position: 1 = A1, 2 = A2, … 16 = D4.
- `well` is the source well on the 96-well precursor plate, e.g. `A2`.
  Samples that share a source well are cast from the same mix.

The page checks the CSV the same way the protocols do (volumes 0–290 µL,
temperatures 0–150 °C, anneal 0–60 min, no duplicate `film_num`, at most 16
source wells) and lists any problems. Fix them before you continue.

### Step 2: choose what to run

- **Formulate** (`mara_formulate.py`, or `mara_pair_formulate.py`): one OT-2
  run that transfers PbI2, MAI and BAAc from the reservoir into each source
  well, then mixes.
- **Drop-cast** (`mara_drop_cast.py`): one OT-2 run **per film**. Pick the
  films on the plate map (only films in the CSV can be picked), then:
  - **Order:** *Longest anneal first* (the default, same as the Q2D runs) or
    *Plate order*.
  - **Tip offset:** film *n* picks up tip *n* of the 20 µL rack (A1, B1 …
    H1, A2 …). If those tips are already used, add an offset, e.g. 16 to
    start on the third column. The page shows the tip each film will use.
  - **Pause after each film:** the run waits for you after every film, so
    you can move it by hand or from the Transfer tab, then click **Drop-cast
    next film**.

You can tick one or both. Click **Start**.

### Step 3: approve the deck photo

Before each protocol plays, the OT-2 uploads it and takes a photo of the
deck. The run waits for you:

1. Look at the photo and check the deck against the checklist under it.
   Formulate: p300 on the left, 300 µL tips in slot 1, reservoir in slot 7,
   empty 96-well plate in slot 8. Drop-cast: p20 on the right, 20 µL tips in
   slot 2, mixed plate in slot 8, film plate on the hotplate in slot 6.
2. Tick **"I checked the deck"** and click **Approve and play**, or click
   **Reject** to end the run without playing anything.

If you run both steps, there is a second photo before drop-casting.

### Watching and stopping

The run panel shows each step and each film: its tip, its status, when it
was dropped, and when its run finished. "Dropped" is the moment the film's
anneal clock starts. If a run fails, the later films are not attempted.

**Stop** stops the OT-2 run in progress immediately (mid-step) and casts no
further films. **Home axes** and **Lights** are in the OT-2 card. If the
robot has an active run that this page isn't tracking (started from the
Opentrons App, for example), a **Stop current run** button appears there.

---

## 5. Transfer tab (Dobot)

1. Pick the move:
   - **OT-2 deck → external hot plate**
   - **External hot plate → OT-2 deck**
   - **External hot plate → characterization plate**
2. Select the wells. The label is the same on every plate: deck A1 goes to
   hot plate A1.
3. Choose **Plate order** or **Order clicked**, add sample IDs if you want
   them in the log, and click **Start transfer**. **Make sure every
   destination is empty and the arm's path is clear.**

Every film goes start position → pick up → safe transit point → drop off →
start position. **Stop** lets the film in the gripper finish its move, then
stops.

The arm card shows the arm's mode, errors and pose, and has these buttons:

- **Read status**
- **Go to start position**
- **Clear alarm**: after a collision trip. Check the arm didn't actually hit
  anything first.
- **Open gripper** and **Close gripper**: opening drops anything the gripper
  is holding.

---

## 6. Where the data goes

Everything is under `results/` (or `MARA_RESULTS_DIR`):

```text
results/
  20261112-141207_grid_n3_round13/      PL run
    PL_A1_FUXIIW_1.csv                  spectrum: wavelength_nm, intensity
    PL_A1_FUXIIW_1.txt                  same spectrum, OceanView .txt format (readable by DataLab)
    points.jsonl                        one line per spectrum: well, point, sample, peak, time
    run.json                            run settings, status, any error
  ot2/20261112-150000_ot2_round13/      OT-2 run
    batch.csv                           the CSV you loaded
    request.json                        what was asked for (steps, films, order, tips)
    preflight_formulate.jpg             deck photos
    preflight_drop_cast.jpg
  transfers/20261112-153000_deck_to_heater/   Dobot transfer
    run.json, moves.jsonl               the request and one line per finished move
```

PL file names are `PL_<well>_<sampleID>_<point>`. The point is `0` for single
point and `1`–`9` for grid.

---

## 7. Ending a session

1. Make sure nothing is running.
2. Press **Ctrl+C** in each worker window. The gantry worker parks the gantry
   before it disconnects. The background is lost; capture a new one next time.
3. Press **Ctrl+C** in the web app and Temporal windows.

---

## Settings

Put these in `.env` or set them in the environment, then restart the worker.

| Setting | Default | Used by | What it does |
| --- | --- | --- | --- |
| `TSUBAME_PORT` | `COM6` | gantry | Serial port of the gantry |
| `TSUBAME_PLATE_TYPE` | `Thinfilm_16` | gantry, web | Plate layout and calibration, from `Tsubame/src/tsubame_sdk/config.py` |
| `TSUBAME_INTEGRATION_US` | `500000` | gantry | Starting integration time in µs |
| `MARA_SKIP_OCEAN_HDX` | `0` | gantry | `1` = move the gantry without the spectrometer (checking positions, no spectra) |
| `ROBOT_URL` | `http://192.168.1.102:31950` | ot2 | OT-2 address. Point it at `mara-mock-robot` to dry-run |
| `DOBOT_IP` | `192.168.1.106` | dobot | Dobot controller address |
| `MARA_RESULTS_DIR` | `results` | all | Where data is saved. The web app reads from here too |
| `TEMPORAL_ADDRESS` | `localhost:7233` | all | Temporal server address |

Start the workers and the web app from the same folder, so they share
`results/`. To open the app from another computer, start it with
`uv run python -m mara_system.web --host 0.0.0.0` and browse to
`http://<this-computer's-IP>:8001`. Anyone who can reach that address can move
the robots.

---

## Troubleshooting

| What you see | What to do |
| --- | --- |
| **Temporal: offline** | Start `temporal server start-dev`. |
| A tab's dot is red / "worker offline" | Start that robot's worker (`uv run python -m mara_system.worker gantry`, `ot2` or `dobot`). Check its window for an error. |
| A start button is greyed out | Read the note under it. It says what's missing. |
| Run shows **Queued** | That robot is busy with another action. It starts when that one finishes. |
| OT-2: "not reachable" | Check `ROBOT_URL`, the network, and that the OT-2 is on. |
| OT-2: "already has an active run" | Finish or stop that run (**Stop current run** in the OT-2 card, or the Opentrons App). |
| OT-2 run **failed** | The error from the robot is shown in the run panel. Films after the failed one were not attempted. |
| Dobot mode **error** | The controller faulted (often a collision trip). Check the arm, then **Clear alarm**. |
| Gantry positions look shifted | The gantry wasn't in its hard-stop corner when its worker started. Stop the worker, move it to the corner, start it again. |
| `No Ocean HDX device found over USB` | Check the USB cable and that OceanView isn't holding the device, then restart the gantry worker. |

---

## Safety notes

- **Starting a worker connects to real hardware.** There is no simulation
  mode.
- **Nothing is retried automatically** after an error, so a robot never moves
  again without someone deciding to.
- **The robots don't know about each other.** Don't run a Dobot transfer into
  a space the OT-2 or the gantry is working in.
- **OT-2:** nothing plays until you approve the deck photo. This tab doesn't
  heat the hotplate; check it yourself.
- **Dobot:** check the destinations are empty before every transfer. The
  joint moves to the start/safe points can swing high; see the comments in
  `dobot/dobot.py`.
- **Gantry:** every move goes through the safe home position. The 3×3 grid
  assumes "+Y" points toward row A; check on the bench that point 2 is above
  point 5 before trusting a grid run (`GRID_ROW_DIST` in
  `Tsubame/tsubame_gantry.py`). Several plate types still have rough
  placeholder offsets in `Tsubame/src/tsubame_sdk/config.py`.

---

## For developers

The code is under `mara_system/`. Working rules and the layout are in
[CLAUDE.md](CLAUDE.md).
