"""One-off diagnostic: upload mara_formulate.py + the custom labware JSON,
create a run, and attach the labware definition to that run -- bypassing
Temporal entirely. Prints whatever error the robot gives at each stage.

Does NOT call run_action(..., "play") -- nothing physically moves. The run
gets created (which does occupy the robot's "current run" slot) and is
explicitly stopped again at the end so it doesn't block future runs.

Usage:
    $env:ROBOT_URL = "http://192.168.1.101:31950"
    uv run python check_labware_upload.py
"""
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(r"c:\Users\cnt25\Documents\GitHub\autolab")
sys.path.insert(0, str(REPO_ROOT))

from mara_system.ot2.runtime import MaraClient, MaraError  # noqa: E402

ROBOT_URL = os.environ.get("ROBOT_URL")
if not ROBOT_URL:
    raise SystemExit("Set $env:ROBOT_URL first")
PROTOCOL_PATH = REPO_ROOT / "mara_system/robot_protocols/protocols/synthesis/mara_formulate.py"
LABWARE_PATH = REPO_ROOT / "mara_system/robot_protocols/protocols/synthesis/labware/corning_48_reservoir_5000ul.json"

with MaraClient(ROBOT_URL, timeout=180.0) as mara:
    print("health:", mara.health())

    protocol = mara.upload_protocol(PROTOCOL_PATH, labware_paths=[LABWARE_PATH])
    print("uploaded protocol id:", protocol.id)

    summaries = []
    for _ in range(60):
        protocol = mara.get_protocol(protocol.id)
        summaries = protocol.analysisSummaries
        if summaries and summaries[0].get("status") in ("completed", "error"):
            break
        time.sleep(1)
    print("analysis status:", summaries[0].get("status") if summaries else "no summaries yet")
    if summaries and summaries[0].get("status") == "error":
        print("analysis errors:", summaries[0].get("errors") or summaries[0])

    run = mara.create_run(protocol.id)
    print("created run:", run.id)

    try:
        definition_uri = mara.attach_labware_definition(run.id, LABWARE_PATH)
        print("attach_labware_definition OK, definitionUri:", definition_uri)
    except MaraError as exc:
        print("attach_labware_definition FAILED:", exc)
    except Exception as exc:
        print("attach_labware_definition raised unexpectedly:", repr(exc))
    finally:
        try:
            mara.run_action(run.id, "stop")
            print("stopped run", run.id, "(cleanup)")
        except Exception as exc:
            print("WARNING: could not stop run", run.id, "-- may need manual cleanup:", exc)
