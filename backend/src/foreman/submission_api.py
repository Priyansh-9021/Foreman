"""Serve task submission and saved results for the task monitor."""

from uuid import UUID

import psycopg
from fastapi import APIRouter, HTTPException, Request, Response
from kombu.exceptions import OperationalError
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError

from foreman.submission import MAX_PROMPT_LENGTH, TaskSubmissionConflict, read_task_result, reserve_task, submit_task
from foreman.task_authorization import CurrentUser, TaskAccessDenied


router = APIRouter()


class TaskSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_id: UUID
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_LENGTH)


class TaskReceipt(BaseModel):
    task_id: UUID


class TaskResult(TaskReceipt):
    status: str
    output: str | None


def _database_url(request: Request) -> str:
    database_url = request.app.state.database_url
    if not database_url:
        raise HTTPException(503, "The task database is unavailable.")
    return database_url


def _submission_database_url(request: Request) -> str:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(415, "Task submission requires application/json.")
    return _database_url(request)


@router.get("/tasks/{task_id}/result")
def get_task_result(task_id: UUID, request: Request, response: Response, owner_id: CurrentUser) -> TaskResult:
    try:
        status, output = read_task_result(_database_url(request), task_id=task_id, owner_id=owner_id)
    except TaskAccessDenied as exc:
        raise HTTPException(404, "Task not found.") from exc
    except psycopg.Error as exc:
        raise HTTPException(503, "Could not read the saved task result.") from exc
    response.headers["Cache-Control"] = "no-store"
    return TaskResult(task_id=task_id, status=status, output=output)


@router.post("/tasks/reservations")
def prepare_task(body: TaskSubmission, request: Request, owner_id: CurrentUser) -> TaskReceipt:
    database_url = _submission_database_url(request)
    try:
        task_id = reserve_task(database_url, task_id=body.task_id, prompt=body.prompt, owner_id=owner_id)
    except TaskAccessDenied as exc:
        raise HTTPException(404, "Task not found.") from exc
    except TaskSubmissionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except psycopg.OperationalError as exc:
        raise HTTPException(503, "Could not prepare the task. Retry the request.") from exc
    return TaskReceipt(task_id=task_id)


@router.post("/tasks", status_code=202)
def queue_task(body: TaskSubmission, request: Request, owner_id: CurrentUser) -> TaskReceipt:
    database_url = _submission_database_url(request)
    try:
        task_id = submit_task(
            database_url, request.app.state.task_producer, task_id=body.task_id, prompt=body.prompt, owner_id=owner_id,
        )
    except TaskAccessDenied as exc:
        raise HTTPException(404, "Task not found.") from exc
    except TaskSubmissionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OperationalError, psycopg.OperationalError, RedisError) as exc:
        raise HTTPException(503, "Could not confirm the queue request. Retry to submit the same task.") from exc
    return TaskReceipt(task_id=task_id)
