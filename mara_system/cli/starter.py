from __future__ import annotations

import asyncio
import uuid

from temporalio.client import Client

from mara_system.workflows import MaraRunWorkflow

ORCHESTRATION_QUEUE = "mara-orchestration"


async def main() -> None:
    client = await Client.connect("localhost:7233")
    run_id = f"mara-run-{uuid.uuid4().hex[:8]}"
    print(f"Starting run {run_id}")

    result = await client.execute_workflow(
        MaraRunWorkflow.run,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )

    for film in result:
        print(film)


if __name__ == "__main__":
    asyncio.run(main())
