# mara_system.cli.dashboard only reaches workflows.py/ot2/shared.py/ot2/timers.py
# -- never mara_system.activities or the robots/ drivers (see the
# determinism-boundary note in CLAUDE.md), so it needs none of the
# [project.optional-dependencies].hardware extra (dobottcp, tsubame). A plain
# `uv sync` here installs cleanly without the sibling ../Tsubame checkout the
# full dev environment needs -- the worker still runs natively for that.
FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY mara_system ./mara_system

# Run the already-built venv's python directly instead of `uv run` -- uv run
# does an implicit environment-sync check at startup that tries to validate
# every declared source in pyproject.toml, including tsubame's editable
# ../Tsubame path (even though it's an inactive optional extra never installed
# above), and that path doesn't exist in this image at all.
ENV PATH="/app/.venv/bin:$PATH"
# Unbuffered stdout -- otherwise Python block-buffers when it's not attached
# to a TTY (always true in a container), and log/print output (including
# tracebacks) can sit unflushed indefinitely instead of reaching `docker
# compose logs`.
ENV PYTHONUNBUFFERED=1

EXPOSE 8001

CMD ["python", "-m", "uvicorn", "mara_system.cli.dashboard:app", "--host", "0.0.0.0", "--port", "8001"]
