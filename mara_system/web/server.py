"""Web UI for the demo: the same job as cli/demo_starter.py, in a browser.
Start a run, check the deck photo and approve it, then watch each film go
through the three robots. Needs Temporal and mara_system.worker already running.

    uv run python -m mara_system.web.server
    uv run python -m mara_system.web.server my_films.csv --port 8000

Listens on localhost only: whoever can open this page can approve a run, so
it must not be reachable from the rest of the lab network.

This page cannot stop the robots. Closing it, or stopping this server, leaves a
run going in Temporal. Use the robots' own stops for that.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import threading
import uuid
from datetime import timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError

from mara_system.cli.demo_starter import DEFAULT_CSV, build_demo_input
from mara_system.models import all_wells
from mara_system.ot2.shared import DemoInput
from mara_system.workflows import ORCHESTRATION_QUEUE, DemoWorkflow

INDEX_HTML = Path(__file__).with_name("index.html")
QUERY_TIMEOUT = timedelta(seconds=3)
RUNNING_DEMOS_QUERY = "WorkflowType = 'DemoWorkflow' AND ExecutionStatus = 'Running'"


class UserError(Exception):
    """Shown to the person using the page as-is."""


class DemoController:
    """Owns the Temporal client, which lives on its own event loop thread so
    the HTTP handler threads can call into it."""

    def __init__(self, csv_path: Path, temporal_address: str):
        self.csv_path = csv_path
        self._temporal_address = temporal_address
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        self._client: Client = self._call(Client.connect(temporal_address))
        self._start_lock = threading.Lock()
        self._run_id: str | None = None
        self._run_inputs: dict[str, DemoInput] = {}
        # Pick up where the page left off: the newest demo run, finished or not.
        self._run_id = self._call(self._latest_demo_id())

    def _call(self, coro, timeout: float = 30):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    async def _latest_demo_id(self) -> str | None:
        async for wf in self._client.list_workflows("WorkflowType = 'DemoWorkflow'", limit=1):
            return wf.id
        return None

    async def _running_demo_ids(self) -> list[str]:
        return [wf.id async for wf in self._client.list_workflows(RUNNING_DEMOS_QUERY)]

    def films(self) -> list[dict]:
        """The CSV as the page shows it, or a CSV error, before anything starts."""
        demo_input = build_demo_input(self.csv_path, first_tip=1)
        return [
            {"sample_id": s.sample_id, "film_num": s.film_id, "well": all_wells()[s.film_id - 1]}
            for s in demo_input.samples
        ]

    def start(self, first_tip: int) -> str:
        with self._start_lock:
            running = self._call(self._running_demo_ids())
            if running:
                raise UserError(f"A demo is already running ({running[0]}). Wait for it to finish.")
            try:
                demo_input = build_demo_input(self.csv_path, first_tip)
            except ValueError as exc:
                raise UserError(str(exc)) from exc
            run_id = f"mara-demo-{uuid.uuid4().hex[:8]}"
            self._call(
                self._client.start_workflow(
                    DemoWorkflow.run, demo_input, id=run_id, task_queue=ORCHESTRATION_QUEUE
                )
            )
            self._run_id = run_id
            return run_id

    def approve(self, run_id: str, approved: bool) -> None:
        if run_id != self._run_id:
            raise UserError("That run is no longer the current one. Reload the page.")
        status = self._call(self._query_status(run_id))
        if status is None or status["stage"] != "awaiting_approval":
            raise UserError("This run isn't waiting for approval any more.")
        handle = self._client.get_workflow_handle(run_id)
        self._call(handle.signal(DemoWorkflow.approve_run, approved))

    async def _query_status(self, run_id: str) -> dict | None:
        handle = self._client.get_workflow_handle(run_id)
        try:
            return await handle.query(DemoWorkflow.status, rpc_timeout=QUERY_TIMEOUT)
        except Exception:
            # Usually the worker isn't running, so nothing can answer the query.
            return None

    async def _run_input(self, run_id: str) -> DemoInput:
        """The input the run started with, so the page shows the films that
        are actually running even if the CSV has been edited since."""
        if run_id not in self._run_inputs:
            handle = self._client.get_workflow_handle(run_id)
            async for event in handle.fetch_history_events():
                payloads = event.workflow_execution_started_event_attributes.input.payloads
                [self._run_inputs[run_id]] = await self._client.data_converter.decode(payloads, [DemoInput])
                break
        return self._run_inputs[run_id]

    async def _run_state(self, run_id: str) -> dict:
        # Typed handle, so result() decodes into StageResult rather than dicts.
        handle = self._client.get_workflow_handle_for(DemoWorkflow.run, run_id)
        description = await handle.describe()
        demo_input = await self._run_input(run_id)
        state = {
            "id": run_id,
            "first_tip": demo_input.first_tip,
            "films": [
                {"sample_id": s.sample_id, "film_num": s.film_id, "well": all_wells()[s.film_id - 1]}
                for s in demo_input.samples
            ],
            "workflow_status": description.status.name if description.status else "UNKNOWN",
            "status": await self._query_status(run_id),
            "results": None,
            "error": None,
        }
        if description.status == WorkflowExecutionStatus.COMPLETED:
            results = await handle.result()
            state["results"] = [
                {"well": r.well, "detail": r.detail, "duration_seconds": r.duration_seconds}
                for r in results
            ]
        elif description.status == WorkflowExecutionStatus.FAILED:
            try:
                await handle.result()
            except WorkflowFailureError as exc:
                cause = exc.cause
                while getattr(cause, "cause", None) is not None:
                    cause = cause.cause
                state["error"] = str(cause or exc)
        elif description.status != WorkflowExecutionStatus.RUNNING:
            state["error"] = f"Run ended as {state['workflow_status'].lower()}."
        return state

    def state(self) -> dict:
        try:
            films, csv_error = self.films(), None
        except (OSError, ValueError, KeyError) as exc:
            films, csv_error = [], str(exc)
        run = self._call(self._run_state(self._run_id)) if self._run_id else None
        return {
            "csv_path": str(self.csv_path),
            "csv_error": csv_error,
            "films": films,
            "run": run,
        }

    def photo(self, run_id: str) -> bytes:
        status = self._call(self._query_status(run_id))
        if status is None or not status["image_path"]:
            raise UserError("No deck photo for this run yet.")
        return Path(status["image_path"]).read_bytes()


def make_handler(controller: DemoController):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # only log requests that fail
            if not str(args[1]).startswith(("2", "3")):
                super().log_message(format, *args)

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload) -> None:
            self._send(status, json.dumps(payload).encode(), "application/json")

        def _handle(self, action) -> None:
            try:
                action()
            except UserError as exc:
                self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
            except Exception as exc:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path == "/":
                self._send(HTTPStatus.OK, INDEX_HTML.read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/api/state":
                self._handle(lambda: self._json(HTTPStatus.OK, controller.state()))
            elif url.path == "/api/photo":
                run_id = parse_qs(url.query).get("run_id", [""])[0]
                self._handle(lambda: self._send(HTTPStatus.OK, controller.photo(run_id), "image/jpeg"))
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "body must be JSON"})
                return

            if self.path == "/api/start":
                def start():
                    first_tip = body.get("first_tip")
                    if not isinstance(first_tip, int):
                        raise UserError("First tip must be a whole number.")
                    self._json(HTTPStatus.OK, {"run_id": controller.start(first_tip)})
                self._handle(start)
            elif self.path == "/api/approve":
                def approve():
                    approved = body.get("approved")
                    if not isinstance(approved, bool):
                        raise UserError("approved must be true or false.")
                    controller.approve(str(body.get("run_id")), approved)
                    self._json(HTTPStatus.OK, {"ok": True})
                self._handle(approve)
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Web UI for the three-robot demo.")
    parser.add_argument("csv", nargs="?", type=Path, default=DEFAULT_CSV, help="films CSV (default: demo_films.csv)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--temporal", default="localhost:7233", help="Temporal server address")
    args = parser.parse_args()

    controller = DemoController(args.csv, args.temporal)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(controller))
    print(f"Demo UI at http://localhost:{args.port}  (Ctrl+C stops the page, not the robots)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
