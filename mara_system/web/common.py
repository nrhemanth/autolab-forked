"""Shared helpers for the web app's routers. No hardware imports."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import HTTPException
from temporalio.api.enums.v1 import TaskQueueType
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.service import RPCError

from mara_system.jsonio import write_json  # noqa: F401  (re-exported for the routers)
from mara_system.models import safe_name

load_dotenv()

TEMPORAL_ADDRESS = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
RESULTS_DIR = Path(os.environ.get("MARA_RESULTS_DIR", "results"))
# A worker counts as online if it polled its queue this recently.
POLLER_FRESH = timedelta(minutes=2)
MAX_RUNS_LISTED = 40
QUERY_TIMEOUT = timedelta(seconds=3)

_client: Client | None = None


async def client() -> Client:
    global _client
    if _client is None:
        try:
            _client = await Client.connect(TEMPORAL_ADDRESS)
        except Exception as exc:
            raise HTTPException(503, f"Temporal server not reachable at {TEMPORAL_ADDRESS}: {exc}")
    return _client


def reset_client() -> None:
    global _client
    _client = None


def now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def read_jsonl(path: Path) -> list[dict]:
    out = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass  # partially written last line
    except OSError:
        pass
    return out


def checked_folder(base: Path, folder: str) -> Path:
    if not folder or safe_name(folder) != folder:
        raise HTTPException(400, "bad run folder")
    return base / folder


def unique_folder(base: Path, stem: str, name: str) -> str:
    name = safe_name(name)
    folder = safe_name(f"{now_stamp()}_{stem}" + (f"_{name}" if name else ""))
    if (base / folder).exists():
        import uuid

        folder = safe_name(f"{folder}-{uuid.uuid4().hex[:4]}")
    return folder


async def queue_online(queue: str) -> bool:
    """True if some worker polled this activity queue recently. Raises
    HTTPException/RPCError if Temporal itself isn't reachable."""
    c = await client()
    resp = await c.workflow_service.describe_task_queue(
        DescribeTaskQueueRequest(
            namespace=c.namespace,
            task_queue=TaskQueue(name=queue),
            task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY,
        )
    )
    now = datetime.now(timezone.utc)
    return any(now - p.last_access_time.ToDatetime(tzinfo=timezone.utc) < POLLER_FRESH for p in resp.pollers)


async def workflow_state(workflow_id: str, query: str | None = None) -> dict:
    """Temporal's view of a workflow: status name, failure message, result
    (if completed) and, if `query` is given, that query's answer (needs some
    worker polling the orchestration queue)."""
    try:
        c = await client()
        handle = c.get_workflow_handle(workflow_id)
        desc = await handle.describe()
    except HTTPException:
        return {"status": "UNKNOWN", "error": "Temporal not reachable"}
    except RPCError:
        return {"status": "NOT_FOUND", "error": None}
    status = desc.status.name if desc.status else "UNKNOWN"
    out: dict = {"status": status, "error": None}
    if desc.status == WorkflowExecutionStatus.COMPLETED:
        try:
            out["result"] = await handle.result()
        except Exception:
            pass
    elif desc.status in (WorkflowExecutionStatus.FAILED, WorkflowExecutionStatus.TIMED_OUT, WorkflowExecutionStatus.TERMINATED):
        try:
            await handle.result()
        except WorkflowFailureError as exc:
            cause = exc.cause
            while getattr(cause, "cause", None) is not None:
                cause = cause.cause
            out["error"] = str(cause or exc)
        except Exception as exc:
            out["error"] = str(exc)
    if query:
        try:
            out["query"] = await handle.query(query, rpc_timeout=QUERY_TIMEOUT)
        except Exception:
            out["query"] = None
    return out
