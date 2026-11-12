# PL gantry

Collect photoluminescence (PL) spectra from thin-film plates using the Tsubame
gantry and the Ocean HDX spectrometer, controlled from a web page.

There are two collection modes:

| Mode | What it measures | Spectra per well |
| --- | --- | --- |
| **Single point** | The calibrated center of each well | 1 |
| **3×3 grid** | A 3×3 grid of points centered on each well, for films that didn't land in the center | 9 |

Grid points are numbered like a phone keypad, with 5 at the center:

```text
1 2 3
4 5 6
7 8 9
```

This branch contains only the gantry. The OT-2, Dobot, hotplate and camera
code is on the `Q2D_runs` branch.

---

## 1. One-time setup

Do this once per computer.

1. **Clone the Tsubame repo next to this one.** The folder layout must be:

   ```text
   GitHub/
     autolab/    <- this repo
     Tsubame/    <- gantry SDK
   ```

2. **Install the Ocean Optics OceanDirect SDK** using Ocean Optics' own
   installer. It is not a pip package.

3. **Install the Python dependencies.** From the `autolab` folder, run:

   ```powershell
   uv sync --extra hardware
   "C:\Program Files\Ocean Optics\OceanDirect SDK\Python" | Out-File -Encoding utf8 .venv\Lib\site-packages\oceandirect_sdk.pth
   ```

   The second line lets the project's Python environment find the OceanDirect
   SDK.

4. **Install the Temporal CLI** (the `temporal` command) if it isn't already
   installed. To check, run `temporal --version`.

5. **Optional: settings.** Create a file called `.env` in the `autolab`
   folder if any defaults need changing. Most setups only need the serial
   port:

   ```ini
   TSUBAME_PORT=COM6
   ```

   The full list is in [Settings](#settings) below.

---

## 2. Starting a session

You need three PowerShell windows, all opened in the `autolab` folder.

**Before you start:** move the gantry to its hard-stop corner (probe fully
left, plate fully away from the motor). When the worker starts, it resets the
gantry controller, and every later position is measured from wherever the
gantry sits at that moment. If it isn't in the corner, every move afterwards
will be off.

### Window 1: Temporal (the job scheduler)

```powershell
temporal server start-dev
```

Leave it running.

### Window 2: the gantry worker

This connects to the real hardware.

```powershell
uv run python -m mara_system.worker
```

Wait for `Gantry worker started`. Check the printed `TSUBAME_PLATE_TYPE` and
`PL offset` lines against the plate you are using.

### Window 3: the web app

```powershell
uv run python -m mara_system.web
```

Open <http://localhost:8001> in a browser.

At the top of the page, **Temporal** and **Worker** should both show a green
dot. If either is red, see [Troubleshooting](#troubleshooting).

---

## 3. Collecting PL

### Step 1: capture a background

The background is a dark spectrum, which is subtracted from every measurement.
Scans won't start until one has been captured.

1. Enter the **Integration time (ms)**.
2. Cap the probe or block the excitation.
3. Tick **"The probe is capped / excitation is blocked"**.
4. Click **Capture background**. The step 1 badge turns into a green tick.
5. **Uncap the probe** and turn the excitation back on.

Capture a new background whenever any of these happen:

- you change the integration time,
- you restart the worker,
- conditions change (lamp, room light, or a long gap between runs).

### Step 2: choose the mode and wells

1. Pick **Single point** or **3×3 grid**. In grid mode you can also set the
   **Grid spacing (mm)**. The default and maximum is 15 mm.
2. Click wells on the plate map to select them. **Select all** and **Clear**
   are above the plate.
3. Optional: type a **sample ID** next to each selected well. It goes into the
   file names. To fill several wells at once, copy a column of IDs from a
   spreadsheet and paste it into the first box; the IDs fill downwards.
4. Optional: enter a **Run name**, such as `n3_round13`. It is added to the
   results folder name.
5. Check the summary line (for example, "4 wells × 9 points = 36 spectra"),
   then click **Start collection**.

Wells are always measured in plate order (A1, A2, … D4), whatever order you
clicked them in.

### Step 3: watch the run

The run opens on the right-hand side as it goes:

- **Spectrum chart:** shows the newest spectrum while the run is live. Click
  points in the plate map or the table to overlay up to 8 spectra for
  comparison.
- **Plate heatmap:** each well (or each grid point) is colored by its peak
  intensity. The label is the peak wavelength of the brightest point in that
  well.
- **Table:** peak wavelength and intensity for every spectrum. ★ marks the
  brightest point.

### Stopping a run early

Click **Stop**. The gantry finishes the point it is on, then returns home
(single point) or parks (grid). This takes a few seconds. Spectra collected
before the stop are kept, and the run is marked **Stopped**.

### Other buttons

- **Park gantry:** moves the gantry to the home position, then to the park
  corner. If a scan is running, the park waits until the scan finishes.
- **Download .zip:** downloads every file from the selected run.
- **Runs table:** lists past runs. Click one to view it again. The page
  address (`#run=...`) can be bookmarked to return to that run.

---

## 4. Where the data goes

Each run gets its own folder under `results/`:

```text
results/20261112-141207_grid_n3_round13/
  PL_A1_FUXIIW_1.csv     spectrum: wavelength_nm, intensity
  PL_A1_FUXIIW_1.txt     same spectrum in OceanView .txt format (readable by DataLab)
  ...
  points.jsonl           one line per spectrum: well, point, sample ID, peak wavelength, peak intensity, time
  run.json               run settings, integration time, status, any error
```

File names follow `PL_<well>_<sampleID>_<point>`:

- `<point>` is `0` for single-point runs and `1`–`9` for grid runs.
- If a well has no sample ID, the name is `PL_<well>_<point>`.

---

## 5. Ending a session

1. Make sure no run is still going.
2. Press **Ctrl+C** in the worker window. The worker parks the gantry before
   it disconnects.
3. Press **Ctrl+C** in the web app and Temporal windows.

The background is lost when the worker stops. Capture a new one next time.

---

## Settings

Put these in `.env` or set them in the environment before starting the
worker. Change a setting, then restart the worker.

| Setting | Default | What it does |
| --- | --- | --- |
| `TSUBAME_PORT` | `COM6` | Serial port of the gantry |
| `TSUBAME_PLATE_TYPE` | `Thinfilm_16` | Plate layout and calibration, from `Tsubame/src/tsubame_sdk/config.py` |
| `TSUBAME_INTEGRATION_US` | `500000` | Starting integration time in microseconds (it can also be set in the app) |
| `MARA_RESULTS_DIR` | `results` | Where data is saved. The web app reads from here too. |
| `MARA_SKIP_OCEAN_HDX` | `0` | `1` = move the gantry without using the spectrometer. Useful for checking positions; no spectra are recorded. |
| `TEMPORAL_ADDRESS` | `localhost:7233` | Temporal server address, used by both the worker and the web app |

Start the worker and the web app from the same folder, so that they use the
same `results/` folder.

To open the web app from another computer on the lab network, start it with
`uv run python -m mara_system.web --host 0.0.0.0` and browse to
`http://<this-computer's-IP>:8001`. Anyone who can reach that address can
move the gantry.

---

## Troubleshooting

| What you see | What to do |
| --- | --- |
| **Temporal: offline** | Window 1 isn't running. Start `temporal server start-dev`. |
| **Worker: offline** | Window 2 isn't running or has crashed. Check its window for an error, then restart it. Restarting resets the gantry position (see [Starting a session](#2-starting-a-session)) and clears the background. |
| **Start collection** is greyed out | Read the note under the button. Usually no wells are selected or no background has been captured. |
| Run shows **Queued** | Another gantry action is running. It starts when that one finishes. |
| Run shows **Failed** | The error is shown in the run panel and in `run.json`. Spectra collected before the failure are kept. |
| "Spectrometer: skipped" chip | The worker was started with `MARA_SKIP_OCEAN_HDX=1`. Restart it without that setting. |
| Positions look shifted | The gantry wasn't in its hard-stop corner when the worker started. Stop the worker, move the gantry to the corner, then start the worker again. |
| `No Ocean HDX device found over USB` | Check the spectrometer's USB connection and that OceanView isn't holding the device, then restart the worker. |

---

## Safety notes

- **Starting the worker moves real hardware.** There is no simulation mode.
- **Grid direction hasn't been verified.** The 3×3 grid assumes "+Y" points
  toward row A. Before trusting a grid run, check on the bench that point 2
  sits *above* point 5 (toward row A). If it's flipped, tell whoever
  maintains the code (see `GRID_ROW_DIST` in `Tsubame/tsubame_gantry.py`).
- **Every move goes through the safe home position**, and gantry actions are
  never retried automatically after an error.
- **Calibration offsets live in the Tsubame repo.** Several plate types still
  have rough placeholder offsets there; the comments in
  `Tsubame/src/tsubame_sdk/config.py` say which.

---

## For developers

The code is under `mara_system/`. Working rules are in [CLAUDE.md](CLAUDE.md).

```text
worker.py              starts the Temporal workers (one gantry action at a time)
workflows.py           PLScanWorkflow, CaptureBackgroundWorkflow, ParkGantryWorkflow
Tsubame/activities.py  the scan, background and park tasks; writes results/
Tsubame/tsubame_gantry.py   gantry moves (home, park, single and grid sweeps)
Tsubame/ocean_hdx.py   spectrometer control and OceanView .txt export
web/server.py          web API
web/index.html         the web page
```
