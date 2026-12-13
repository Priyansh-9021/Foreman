"""Celery subscriber entry point for Vercel Queues."""

import os
import sys
from pathlib import Path

from kombu import Queue
from langchain_core.runnables import RunnableConfig, RunnableLambda

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from foreman.queue import task_queue
from foreman.supervisor import SupervisorInput, SupervisorResult


def _run_supervisor(request: SupervisorInput, config: RunnableConfig) -> SupervisorResult:
    # Vercel imports this entry point during the build to discover queue subscriptions.
    from foreman.deployment import supervisor

    return supervisor.invoke(request, config=config)


app = task_queue(RunnableLambda(_run_supervisor), database_url=os.getenv("DATABASE_URL"))
app.conf.update(broker_url="vercel://", task_queues=(Queue(app.conf.task_default_queue),))
app.set_current()
