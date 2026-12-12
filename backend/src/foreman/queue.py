"""Celery producer and worker configuration for Foreman tasks."""

from typing import Any
from uuid import UUID, uuid5

import psycopg
from celery import Celery, Task
from celery.exceptions import Ignore
from langchain_core.runnables import Runnable

from foreman.approvals import _finish_running_task, escalate_to_human
from foreman.events import _emit_event, _task_events
from foreman.supervisor import SupervisorInput, SupervisorResult, _serialize_result


RUN_TASK = "foreman.run_task"


def task_queue(
    supervisor: Runnable[SupervisorInput, SupervisorResult] | None = None,
    *,
    database_url: str | None = None,
) -> Celery:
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
        @app.task(name=RUN_TASK, shared=False, bind=True)
        def run_task(job: Task, task: str, *, submitted: bool = False) -> dict[str, Any]:
            with _task_events(job.request.id):
                claim_database = database_url if submitted else None
                if submitted and claim_database is None:
                    _emit_event("task.status", status="failed")
                    raise RuntimeError("Browser-submitted tasks require a worker database URL.")
                claim_id = UUID(job.request.id) if claim_database is not None else None
                if claim_database is not None and claim_id is not None:
                    if not _claim_submitted_task(claim_database, claim_id, task):
                        # A retry can redeliver a message whose broker acknowledgement was lost.
                        raise Ignore()
                try:
                    if not isinstance(task, str) or not task.strip():
                        raise ValueError("A queued task must be nonempty text.")
                    task_id = UUID(job.request.id) if database_url is not None else None
                    _emit_event("task.status", status="running")
                    request = SupervisorInput(task=task)
                    if claim_id is not None:
                        request["task_id"] = claim_id
                    result = _serialize_result(supervisor.invoke(request))
                    status = result["outcome"]["status"]
                    if task_id is not None and database_url is not None and status in (
                        "approval_required", "escalation_required"
                    ):
                        approval_id = escalate_to_human(
                            database_url,
                            task_id=task_id,
                            approval_id=uuid5(task_id, "foreman.initial_approval"),
                            prompt=task,
                            result=result,
                        )
                        return {**result, "approval_id": str(approval_id)}
                    if claim_database is not None and claim_id is not None:
                        _finish_running_task(claim_database, claim_id, "completed", result)
                except Exception as error:
                    if claim_database is not None and claim_id is not None:
                        try:
                            _finish_running_task(claim_database, claim_id, "failed", None)
                        except Exception as write_error:
                            error.add_note(f"Could not record the failed task: {write_error}")
                    _emit_event("task.status", status="failed")
                    raise
                _emit_event("task.status", status=status)
                return result

    return app


def _claim_submitted_task(database_url: str, task_id: UUID, prompt: str) -> bool:
    with psycopg.connect(database_url) as connection:
        return connection.execute("""
            UPDATE foreman.tasks SET status = 'running', updated_at = now()
            WHERE id = %s AND prompt = %s AND status = 'queued'
        """, (task_id, prompt)).rowcount == 1
