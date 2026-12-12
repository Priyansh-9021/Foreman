"""Reserve a task ID and publish it to the existing Celery queue."""

from uuid import UUID

import psycopg
from celery import Celery

from foreman.queue import RUN_TASK


MAX_PROMPT_LENGTH = 10_000


class TaskSubmissionConflict(ValueError):
    """The ID is already bound to a different prompt."""


def submit_task(database_url: str, producer: Celery, *, task_id: UUID, prompt: str) -> UUID:
    """Queue a prompt with a caller-chosen ID that can be safely retried."""
    prompt = prompt.strip() if isinstance(prompt, str) else ""
    if not prompt or len(prompt) > MAX_PROMPT_LENGTH or "\0" in prompt:
        raise ValueError("Enter a nonempty task prompt of up to 10,000 characters.")

    with psycopg.connect(database_url) as connection:
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        connection.execute("""
            INSERT INTO foreman.tasks (id, prompt) VALUES (%s, %s)
            ON CONFLICT (id) DO NOTHING
        """, (task_id, prompt))
        # A job may reach the worker before send_task returns.
        connection.commit()

        saved = connection.execute("""
            SELECT prompt, status, enqueued_at FROM foreman.tasks WHERE id = %s FOR UPDATE
        """, (task_id,)).fetchone()
        if saved is None:
            raise RuntimeError("The submitted task no longer exists.")
        if saved[0] != prompt:
            raise TaskSubmissionConflict("This task ID already has a different prompt.")
        if saved[1] == "queued" and saved[2] is None:
            producer.send_task(
                RUN_TASK, args=(prompt,), kwargs={"submitted": True}, task_id=str(task_id), retry=False,
            )
            connection.execute("UPDATE foreman.tasks SET enqueued_at = now() WHERE id = %s", (task_id,))
    return task_id
