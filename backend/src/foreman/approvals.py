"""Persist supervisor handoffs for human review."""

from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb


def escalate_to_human(
    database_url: str,
    *,
    task_id: UUID,
    approval_id: UUID,
    prompt: str,
    result: dict[str, Any],
) -> UUID:
    """Save a pending approval from a serialized supervisor result and return its ID."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("An escalated task must have a nonempty prompt.")
    outcome = result["outcome"]
    status = outcome["status"]
    if status not in ("approval_required", "escalation_required"):
        raise ValueError("The supervisor result must require human review.")
    reason = outcome.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("An escalation must include a reason.")
    action = _pending_action(result) if status == "approval_required" else None

    with psycopg.connect(database_url) as connection:
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        # The queue may reach a handoff before a task row exists.
        connection.execute("""
            INSERT INTO foreman.tasks (id, prompt)
            VALUES (%s, %s)
            ON CONFLICT (id) DO NOTHING
        """, (task_id, prompt))
        task = connection.execute("""
            SELECT prompt, status FROM foreman.tasks WHERE id = %s FOR UPDATE
        """, (task_id,)).fetchone()
        if task is None or task[0] != prompt:
            raise ValueError("The task ID must refer to a task with the same prompt.")

        existing = connection.execute("""
            SELECT task_id FROM foreman.approvals WHERE id = %s
        """, (approval_id,)).fetchone()
        if existing is not None:
            if existing[0] != task_id:
                raise ValueError("The approval ID is already associated with another task.")
            return approval_id
        if task[1] not in ("queued", "running"):
            raise ValueError(f"A task in status {task[1]!r} cannot open an approval.")

        connection.execute("""
            INSERT INTO foreman.approvals (id, task_id, reason, action)
            VALUES (%s, %s, %s, %s)
        """, (approval_id, task_id, reason, Jsonb(action) if action is not None else None))
        connection.execute("""
            UPDATE foreman.tasks
            SET status = 'awaiting_approval', result = %s, updated_at = now()
            WHERE id = %s
        """, (Jsonb(result), task_id))
    return approval_id


def _pending_action(result: dict[str, Any]) -> dict[str, Any]:
    subtasks = result["subtasks"]
    if subtasks:
        subtask = subtasks[-1]
        outcome = subtask["result"]["outcome"]
        calls = outcome.get("pending_tool_calls")
        if outcome["status"] == "approval_required" and isinstance(calls, list) and calls:
            return {"worker": subtask["worker"], "pending_tool_calls": calls}
    raise ValueError("A tool approval must include pending calls from the paused worker.")
