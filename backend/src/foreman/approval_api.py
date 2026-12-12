"""HTTP endpoints for reviewing and deciding task approvals."""

from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from langchain_core.messages import AIMessage, messages_from_dict
from pydantic import BaseModel, ConfigDict, JsonValue

from foreman.approvals import (
    ApprovalConflict,
    ApprovalNotFound,
    ApprovalResolutionRequired,
    ApprovalSupervisorRequired,
    resume_after_approval,
)
from foreman.task_authorization import require_task_access


router = APIRouter(prefix="/tasks/{task_id}/approvals", dependencies=[Depends(require_task_access)])
Decision = Literal["approved", "rejected"]


class ReviewCall(BaseModel):
    id: str
    name: str
    args: dict[str, JsonValue]
    requires_approval: bool


class PendingApproval(BaseModel):
    id: UUID
    reason: str
    prompt: str
    worker: str | None = None
    calls: list[ReviewCall]


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Decision
    human_resolution: str | None = None


class ApprovalReceipt(BaseModel):
    status: str
    pending_approval_id: UUID | None


def _database_url(request: Request) -> str:
    database_url = request.app.state.database_url
    if not database_url:
        raise HTTPException(503, "Set DATABASE_URL on the API to review approvals.")
    return database_url


@router.get("/pending")
def pending_approval(task_id: UUID, request: Request, response: Response) -> PendingApproval | None:
    database_url = _database_url(request)
    with psycopg.connect(database_url) as connection:
        row = connection.execute("""
            SELECT a.id, a.reason, a.action, t.result, t.prompt
            FROM foreman.approvals AS a
            JOIN foreman.tasks AS t ON t.id = a.task_id
            WHERE a.task_id = %s AND a.status = 'pending' AND t.status = 'awaiting_approval'
        """, (task_id,)).fetchone()

    response.headers["Cache-Control"] = "no-store"
    if row is None:
        return None
    approval_id, reason, action, snapshot, prompt = row
    if action is None:
        return PendingApproval(id=approval_id, reason=reason, prompt=prompt, calls=[])

    # The approval row lists gated calls. The saved AI message contains the full batch.
    try:
        subtask = snapshot["subtasks"][-1]
        reply, = messages_from_dict([subtask["result"]["messages"][-1]])
        gated_ids = {call["id"] for call in action["pending_tool_calls"]}
        if (
            not isinstance(reply, AIMessage)
            or not gated_ids
            or not gated_ids.issubset(call["id"] for call in reply.tool_calls)
            or subtask["worker"] != action["worker"]
        ):
            raise ValueError("The saved batch is inconsistent.")
        calls = [
            ReviewCall(
                id=call["id"], name=call["name"], args=call["args"], requires_approval=call["id"] in gated_ids
            )
            for call in reply.tool_calls
        ]
        return PendingApproval(id=approval_id, reason=reason, prompt=prompt, worker=action["worker"], calls=calls)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise HTTPException(409, "The saved tool batch could not be loaded.") from exc


@router.post("/{approval_id}/decision")
def decide_approval(
    task_id: UUID, approval_id: UUID, body: ApprovalDecision, request: Request
) -> ApprovalReceipt:
    # Standard cross-origin form submissions cannot send this content type.
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "Approval decisions require application/json.")
    try:
        receipt = resume_after_approval(
            _database_url(request),
            approval_id=approval_id,
            expected_task_id=task_id,
            decision=body.decision,
            human_resolution=body.human_resolution,
            supervisor=request.app.state.approval_supervisor,
        )
    except ApprovalNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ApprovalConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ApprovalResolutionRequired as exc:
        raise HTTPException(422, str(exc)) from exc
    except ApprovalSupervisorRequired as exc:
        raise HTTPException(503, str(exc)) from exc
    return ApprovalReceipt(status=receipt.status, pending_approval_id=receipt.pending_approval_id)
