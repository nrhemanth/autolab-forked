# Working on autolab-forked (for any coding agent: Claude Code, Codex, Antigravity, …)

This is the lab runtime: Temporal workflows and the workers that drive the real OT-2, Dobot E6, IKA hotplates and
the Tsuru/Tsubame PL station. The agent on top of it is Sakaki (`nrhemanth/sakaki`).

- **Read first:** `CLAUDE.md` in this repo (architecture and safety notes; part of it describes a simulated mode
  and a `MARA_LIVE_HARDWARE` toggle that **no longer exist**, see nrhemanth/sakaki#22), and its section
  "Safety and start-up changes (2026-12-01)".
- **Progress and task queue** are tracked in the Sakaki repo: `PROGRESS.md` and the issues labelled
  `repo:autolab-forked` in nrhemanth/sakaki. Add your entry there when you finish.
- **How the machines connect:** nrhemanth/sakaki `docs/LAB_CONNECTIONS.md`.

## Rules that must not be broken
- Workflow code stays deterministic (no I/O, `datetime.now()`, randomness in `workflows.py`). Changes to running
  workflow logic go behind `workflow.patched(...)`.
- Human gates (`approve_run`, `capture_background`, `confirm_lights_on`, `mark_characterize_ready`) stay human. Never
  send them from code.
- Hotplates are turned off on every way out of a batch (`_heaters_off` in `finally`). Keep it that way.
- One worker per device queue, `max_concurrent_activities=1`. A missing device means no worker, never a fake result.
- Physical moves are not retried blindly (`RetryPolicy(maximum_attempts=1)` on uploads, plays and Dobot transfers).

## Tests
`PYTHONPATH=. python -m pytest tests/`: no hardware needed; the Temporal SDK downloads its test server once. Add a
test with fake activities for every workflow change (see `tests/test_safety_workflows.py`), including the failure
and cancel paths.
