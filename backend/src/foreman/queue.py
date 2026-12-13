"""Celery producer and worker configuration for Foreman tasks."""

from typing import Any
from uuid import UUID, uuid5

import psycopg
from celery import Celery, Task
from celery.exceptions import Ignore, Reject
from langchain_core.runnables import Runnable

from foreman.approvals import _finish_running_task, escalate_to_human
from foreman.events import _emit_event, _task_events
from foreman.supervisor import SupervisorInput, SupervisorResult, _serialize_result


RUN_TASK = "foreman.run_task"
_RECORD_CLAIM_FAILURE = "foreman.record_claim_failure"
_CLAIM_RETRY_DELAYS = (2, 4, 8)
_CONNECT_TIMEOUT = 5
_FAILURE_WRITE_RETRY_DELAY = 15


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
        @app.task(
            name=_RECORD_CLAIM_FAILURE, shared=False, bind=True, max_retries=None,
            ignore_result=True, track_started=False, acks_late=True,
        )
        def record_claim_failure(job: Task, task_id: str, prompt: str) -> None:
            if database_url is None:
                raise RuntimeError("Recording a task failure requires a worker database URL.")
            identifier = UUID(task_id)
            try:
                recorded = _fail_queued_task(database_url, identifier, prompt)
            except psycopg.Error as error:
                if _database_unavailable(error):
                    raise job.retry(exc=error, countdown=_FAILURE_WRITE_RETRY_DELAY)
                raise
            if recorded:
                with _task_events(identifier):
                    _emit_event("task.status", status="failed")

        @app.task(name=RUN_TASK, shared=False, bind=True, max_retries=len(_CLAIM_RETRY_DELAYS))
        def run_task(job: Task, task: str, *, submitted: bool = False) -> dict[str, Any]:
            with _task_events(job.request.id):
                if not isinstance(task, str) or not task.strip():
                    _emit_event("task.status", status="failed")
                    raise ValueError("A queued task must be nonempty text.")
                if submitted and database_url is None:
                    _emit_event("task.status", status="failed")
                    raise RuntimeError("Browser-submitted tasks require a worker database URL.")

                task_id = UUID(job.request.id) if database_url is not None else None
                claim_id = task_id if submitted else None
                if database_url is not None and claim_id is not None:
                    _claim_with_retry(job, record_claim_failure, database_url, claim_id, task)

                try:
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
                    if database_url is not None and claim_id is not None:
                        _finish_running_task(database_url, claim_id, "completed", result)
                except Exception as error:
                    if database_url is not None and claim_id is not None:
                        try:
                            _finish_running_task(database_url, claim_id, "failed", None)
                        except Exception as write_error:
                            error.add_note(f"Could not record the failed task: {write_error}")
                    _emit_event("task.status", status="failed")
                    raise
                _emit_event("task.status", status=status)
                return result

    return app


def _claim_with_retry(
    job: Task, record_failure: Task, database_url: str, task_id: UUID, prompt: str,
) -> None:
    try:
        claimed = _claim_submitted_task(database_url, task_id, prompt)
    except psycopg.Error as error:
        attempt = job.request.retries
        if _database_unavailable(error) and attempt < len(_CLAIM_RETRY_DELAYS):
            try:
                raise job.retry(exc=error, countdown=_CLAIM_RETRY_DELAYS[attempt])
            except Reject:
                error.add_note("Foreman could not queue another database claim attempt.")

        try:
            recorded = _fail_queued_task(database_url, task_id, prompt)
        except psycopg.Error as write_error:
            if _database_unavailable(write_error):
                try:
                    record_failure.apply_async(args=(str(task_id), prompt), countdown=5, retry=False)
                except Exception:
                    error.add_note("Foreman could not queue the failure status for recording.")
            else:
                error.add_note("Foreman could not write the failure status to PostgreSQL.")
        else:
            if not recorded:
                raise Ignore() from None

        _emit_event("task.status", status="failed")
        raise

    if not claimed:
        # A duplicate delivery must not run a task another worker has already claimed.
        raise Ignore()


def _database_unavailable(error: psycopg.Error) -> bool:
    state = error.sqlstate
    # Network and DNS failures may arrive without a SQLSTATE from libpq.
    return isinstance(error, psycopg.OperationalError) and (
        state is None or state.startswith("08") or state in {"57P01", "57P02", "57P03"}
    )


def _claim_submitted_task(database_url: str, task_id: UUID, prompt: str) -> bool:
    with psycopg.connect(database_url, connect_timeout=_CONNECT_TIMEOUT) as connection:
        return connection.execute("""
            UPDATE foreman.tasks SET status = 'running', updated_at = now()
            WHERE id = %s AND prompt = %s AND status = 'queued'
        """, (task_id, prompt)).rowcount == 1


def _fail_queued_task(database_url: str, task_id: UUID, prompt: str) -> bool:
    with psycopg.connect(database_url, connect_timeout=_CONNECT_TIMEOUT) as connection:
        return connection.execute("""
            UPDATE foreman.tasks SET status = 'failed', updated_at = now()
            WHERE id = %s AND prompt = %s AND status = 'queued'
        """, (task_id, prompt)).rowcount == 1
