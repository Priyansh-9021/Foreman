"""Celery producer and worker configuration for Foreman tasks."""

from dataclasses import asdict
from typing import Any

from celery import Celery
from langchain_core.runnables import Runnable

from foreman.supervisor import SupervisorInput, SupervisorResult


RUN_TASK = "foreman.run_task"


def task_queue(supervisor: Runnable[SupervisorInput, SupervisorResult] | None = None) -> Celery:
    """Create a Celery app, with a supervisor task when used by a worker."""
    app = Celery(
        "foreman",
        broker="redis://127.0.0.1:6379/0",
        backend="redis://127.0.0.1:6379/1",
        set_as_current=False,
    )
    app.conf.update(
        task_default_queue="foreman",
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        task_track_started=True,
        task_acks_late=False,
        worker_prefetch_multiplier=1,
    )

    if supervisor is not None:
        @app.task(name=RUN_TASK, shared=False)
        def run_task(task: str) -> dict[str, Any]:
            if not isinstance(task, str) or not task.strip():
                raise ValueError("A queued task must be nonempty text.")
            return _serialize_result(supervisor.invoke({"task": task}))

    return app


def _serialize_result(result: SupervisorResult) -> dict[str, Any]:
    subtasks = []
    for subtask in result["subtasks"]:
        worker_result = subtask["result"]
        outcome = asdict(worker_result["outcome"])
        outcome["pending_tool_calls"] = list(outcome["pending_tool_calls"])
        messages = [
            {"type": message.type, "data": message.model_dump(mode="json")}
            for message in worker_result["messages"]
        ]
        subtasks.append({**subtask, "result": {"outcome": outcome, "messages": messages}})

    return {
        "assignments": result["assignments"],
        "outcome": asdict(result["outcome"]),
        "subtasks": subtasks,
    }
