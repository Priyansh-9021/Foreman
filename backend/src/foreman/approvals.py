"""Persist supervisor handoffs and apply human decisions."""

import json
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid5

import psycopg
from langchain_core.runnables import Runnable
from psycopg.types.json import Jsonb

from foreman.events import _emit_event, _task_events
from foreman.supervisor import (
    SupervisorInput,
    SupervisorResult,
    _SupervisorResume,
    _restore_result,
    _serialize_result,
)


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
    with _task_events(task_id):
        _emit_event("approval.requested", approval_id=str(approval_id))
        _emit_event("task.status", status="awaiting_approval")
    return approval_id


@dataclass(frozen=True, slots=True)
class ResumeResult:
    task_id: UUID
    status: str
    result: dict[str, Any] | None
    pending_approval_id: UUID | None = None


class ApprovalNotFound(LookupError):
    """The approval does not exist for the requested task."""


class ApprovalConflict(ValueError):
    """The approval or task already moved to a different state."""


class ApprovalResolutionRequired(ValueError):
    """A human-only handoff needs a resolution before approval."""


class ApprovalSupervisorRequired(ValueError):
    """The server cannot resume a tool batch without its supervisor."""


def resume_after_approval(
    database_url: str,
    *,
    approval_id: UUID,
    decision: Literal["approved", "rejected"],
    supervisor: Runnable[SupervisorInput, SupervisorResult] | None = None,
    human_resolution: str | None = None,
    expected_task_id: UUID | None = None,
) -> ResumeResult:
    """Record a human decision once and continue the saved task when it has approved tools."""
    if decision not in ("approved", "rejected"):
        raise ValueError("The decision must be 'approved' or 'rejected'.")

    resume: _SupervisorResume | None = None
    with psycopg.connect(database_url) as connection:
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        # Share the task-first lock order used by escalation.
        task = connection.execute("""
            SELECT id, prompt, status, result FROM foreman.tasks
            WHERE id = (SELECT task_id FROM foreman.approvals WHERE id = %s)
              AND id = COALESCE(%s, id)
            FOR UPDATE
        """, (approval_id, expected_task_id)).fetchone()
        if task is None:
            raise ApprovalNotFound("Approval not found.")
        task_id, prompt, status, snapshot = task
        approval = connection.execute("""
            SELECT status, action FROM foreman.approvals
            WHERE id = %s AND task_id = %s FOR UPDATE
        """, (approval_id, task_id)).fetchone()
        if approval is None:
            raise ApprovalNotFound("Approval not found.")
        current_decision, action = approval
        if current_decision == decision:
            pending = None
            if status == "awaiting_approval":
                pending = connection.execute("""
                    SELECT id FROM foreman.approvals WHERE task_id = %s AND status = 'pending'
                """, (task_id,)).fetchone()
            return ResumeResult(task_id, status, snapshot, pending[0] if pending else None)
        if current_decision != "pending":
            raise ApprovalConflict("The approval already has a different decision.")
        if status != "awaiting_approval":
            raise ApprovalConflict("The task is not awaiting approval.")

        status = "failed"
        if decision == "approved":
            if not isinstance(snapshot, dict):
                raise ValueError("The approval is missing its saved task result.")
            if action is None:
                if snapshot["outcome"]["status"] != "escalation_required":
                    raise ValueError("The approval is missing its saved tool action.")
                if not isinstance(human_resolution, str) or not human_resolution.strip():
                    raise ApprovalResolutionRequired("A handoff without a tool action requires a human resolution.")
                snapshot = {
                    **snapshot,
                    "outcome": {**snapshot["outcome"], "status": "completed", "reason": None},
                    "human_resolution": human_resolution.strip(),
                }
                status = "completed"
            else:
                if supervisor is None:
                    raise ApprovalSupervisorRequired("Approving tools requires the configured supervisor.")
                if (
                    snapshot["outcome"]["status"] != "approval_required"
                    or json.dumps(_pending_action(snapshot), sort_keys=True) != json.dumps(action, sort_keys=True)
                ):
                    raise ValueError("The approval action does not match the saved task.")
                resume = _SupervisorResume(
                    result=_restore_result(snapshot), approved_calls=tuple(action["pending_tool_calls"])
                )
                status = "running"

        connection.execute("""
            UPDATE foreman.approvals SET status = %s, decided_at = now() WHERE id = %s
        """, (decision, approval_id))
        connection.execute("""
            UPDATE foreman.tasks SET status = %s, result = %s, updated_at = now() WHERE id = %s
        """, (status, Jsonb(snapshot) if snapshot is not None else None, task_id))

    with _task_events(task_id):
        _emit_event("approval.decided", approval_id=str(approval_id), decision=decision)
        _emit_event("task.status", status=status)
        if resume is None or supervisor is None:
            return ResumeResult(task_id, status, snapshot)

        # Commit the claim before invoking tools. Only the caller that made the decision reaches this point.
        try:
            result = _serialize_result(supervisor.invoke({"task": prompt, "resume": resume, "task_id": task_id}))
            if result["outcome"]["status"] == "completed":
                _finish_running_task(database_url, task_id, "completed", result)
                _emit_event("task.status", status="completed")
                return ResumeResult(task_id, "completed", result)
            next_id = escalate_to_human(
                database_url,
                task_id=task_id,
                approval_id=uuid5(approval_id, "foreman.next_approval"),
                prompt=prompt,
                result=result,
            )
            return ResumeResult(task_id, "awaiting_approval", result, next_id)
        except Exception as error:
            try:
                _finish_running_task(database_url, task_id, "failed", snapshot)
            except Exception as write_error:
                error.add_note(f"Could not record the failed task: {write_error}")
            else:
                _emit_event("task.status", status="failed")
            raise


def _finish_running_task(
    database_url: str, task_id: UUID, status: Literal["completed", "failed"], result: dict[str, Any] | None
) -> None:
    with psycopg.connect(database_url) as connection:
        updated = connection.execute("""
            UPDATE foreman.tasks SET status = %s, result = %s, updated_at = now()
            WHERE id = %s AND status = 'running'
        """, (status, Jsonb(result) if result is not None else None, task_id))
        if updated.rowcount != 1:
            raise RuntimeError("The running task no longer exists in the expected state.")


def _pending_action(result: dict[str, Any]) -> dict[str, Any]:
    subtasks = result["subtasks"]
    if subtasks:
        subtask = subtasks[-1]
        outcome = subtask["result"]["outcome"]
        calls = outcome.get("pending_tool_calls")
        if outcome["status"] == "approval_required" and isinstance(calls, list) and calls:
            return {"worker": subtask["worker"], "pending_tool_calls": calls}
    raise ValueError("A tool approval must include pending calls from the paused worker.")
