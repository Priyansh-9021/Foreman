"""Reserve, queue, and read browser tasks."""

from typing import Any
from uuid import UUID

import psycopg
from celery import Celery

from foreman.queue import RUN_TASK
from foreman.task_authorization import TaskAccessDenied


MAX_PROMPT_LENGTH = 10_000


class TaskSubmissionConflict(ValueError):
    """The ID is already bound to a different prompt."""


def read_task_result(
    database_url: str, *, task_id: UUID, owner_id: str | None = None,
) -> tuple[str, str | None]:
    """Return the saved status and output of a task owned by the caller."""
    with psycopg.connect(database_url, connect_timeout=5) as connection:
        saved = connection.execute("""
            SELECT status, result FROM foreman.tasks
            WHERE id = %s AND owner_id IS NOT DISTINCT FROM %s
        """, (task_id, owner_id)).fetchone()
    if saved is None:
        raise TaskAccessDenied("Task not found.")
    status, result = saved
    return status, _saved_output(result) if status == "completed" else None


def _saved_output(result: dict[str, Any] | None) -> str | None:
    if not result:
        return None
    for key in ("human_resolution", "output"):
        if isinstance(text := result.get(key), str) and text.strip():
            return text
    # Completed tasks created before synthesis have output in each worker result.
    outputs = []
    for subtask in result.get("subtasks", []):
        outcome = subtask["result"]["outcome"]
        if outcome["status"] == "completed" and isinstance(text := outcome.get("output"), str) and text.strip():
            outputs.append(text)
    return "\n\n".join(outputs) or None


def _validated_prompt(prompt: str) -> str:
    prompt = prompt.strip() if isinstance(prompt, str) else ""
    if not prompt or len(prompt) > MAX_PROMPT_LENGTH or "\0" in prompt:
        raise ValueError("Enter a nonempty task prompt of up to 10,000 characters.")
    return prompt


def _reserve(connection: psycopg.Connection, task_id: UUID, prompt: str, owner_id: str | None) -> None:
    connection.execute("""
        INSERT INTO foreman.tasks (id, prompt, owner_id) VALUES (%s, %s, %s)
        ON CONFLICT (id) DO NOTHING
    """, (task_id, prompt, owner_id))


def _locked_task(
    connection: psycopg.Connection, task_id: UUID, prompt: str, owner_id: str | None
) -> tuple[str, object]:
    saved = connection.execute("""
        SELECT prompt, status, enqueued_at, owner_id FROM foreman.tasks WHERE id = %s FOR UPDATE
    """, (task_id,)).fetchone()
    if saved is None or saved[3] != owner_id:
        raise TaskAccessDenied("Task not found.")
    if saved[0] != prompt:
        raise TaskSubmissionConflict("This task ID already has a different prompt.")
    return saved[1], saved[2]


def reserve_task(database_url: str, *, task_id: UUID, prompt: str, owner_id: str | None = None) -> UUID:
    """Persist ownership before a task's first live subscription."""
    prompt = _validated_prompt(prompt)
    with psycopg.connect(database_url) as connection:
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        _reserve(connection, task_id, prompt, owner_id)
        _locked_task(connection, task_id, prompt, owner_id)
    return task_id


def submit_task(
    database_url: str, producer: Celery, *, task_id: UUID, prompt: str, owner_id: str | None = None
) -> UUID:
    """Queue a prompt with a caller-chosen ID that can be safely retried."""
    prompt = _validated_prompt(prompt)
    with psycopg.connect(database_url) as connection:
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        _reserve(connection, task_id, prompt, owner_id)
        # A job may reach the worker before send_task returns.
        connection.commit()

        status, enqueued_at = _locked_task(connection, task_id, prompt, owner_id)
        if status == "queued" and enqueued_at is None:
            producer.send_task(
                RUN_TASK, args=(prompt,), kwargs={"submitted": True}, task_id=str(task_id), retry=False,
            )
            connection.execute("UPDATE foreman.tasks SET enqueued_at = now() WHERE id = %s", (task_id,))
    return task_id
