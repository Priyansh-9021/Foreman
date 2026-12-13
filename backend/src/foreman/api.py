"""FastAPI routes for Foreman task events, approvals, and memory."""

import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from uuid import UUID

import psycopg
from anyio import CancelScope, create_task_group, to_thread
from fastapi import APIRouter, Depends, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from langchain_core.runnables import Runnable
from redis.exceptions import RedisError
from starlette.types import Send

from foreman.approval_api import router as approval_routes
from foreman.auth import Session
from foreman.auth_api import router as auth_routes
from foreman.auth_config import AuthConfig, auth_config_from_env
from foreman.auth_store import session_account
from foreman.embeddings import MemoryEmbeddings, memory_embeddings as configured_memory_embeddings
from foreman.events import TaskEvent, stream_events
from foreman.memory_api import router as memory_routes
from foreman.queue import task_queue
from foreman.submission_api import router as submission_routes
from foreman.supervisor import SupervisorInput, SupervisorResult
from foreman.task_authorization import ProxyAuthorization, proxy_authorization_from_env, require_task_access


event_routes = APIRouter()


@event_routes.get("/tasks/{task_id}/events", dependencies=[Depends(require_task_access)])
async def task_event_source(task_id: UUID, request: Request) -> StreamingResponse:
    return _EventStreamResponse(
        task_id, request.app.state.database_url, getattr(request.state, "foreman_session", None)
    )


class _EventStreamResponse(StreamingResponse):
    def __init__(self, task_id: UUID, database_url: str | None, session: Session | None = None) -> None:
        self.frames = _sse_frames(task_id, database_url, session)
        super().__init__(
            self.frames,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            # A client can disconnect while Starlette is sending a yielded frame.
            with CancelScope(shield=True):
                await self.frames.aclose()


class _ExpiredStreamSession(Exception):
    """The browser session has ended since the stream opened."""


async def _sse_frames(
    task_id: UUID, database_url: str | None, session: Session | None = None,
) -> AsyncGenerator[str, None]:
    try:
        async with aclosing(_task_updates(task_id, database_url, session)) as events:
            async for event in events:
                yield f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"
    except (RedisError, ValueError, psycopg.Error, _ExpiredStreamSession) as exc:
        message = "Sign in again to watch this task." if isinstance(exc, _ExpiredStreamSession) else "Task events are unavailable."
        error = TaskEvent(type="stream.error", task_id=task_id, data={"message": message})
        yield f"event: {error.type}\ndata: {error.model_dump_json()}\n\n"


@event_routes.websocket("/tasks/{task_id}/events/ws", dependencies=[Depends(require_task_access)])
async def task_event_socket(websocket: WebSocket, task_id: UUID) -> None:
    await websocket.accept()
    async with create_task_group() as group:
        async def watch_disconnect() -> None:
            while (await websocket.receive())["type"] != "websocket.disconnect":
                pass
            group.cancel_scope.cancel()

        group.start_soon(watch_disconnect)
        try:
            session = getattr(websocket.state, "foreman_session", None)
            async with aclosing(_task_updates(task_id, websocket.app.state.database_url, session)) as events:
                async for event in events:
                    await websocket.send_json(event.model_dump(mode="json"))
        except WebSocketDisconnect:
            pass
        except _ExpiredStreamSession:
            await websocket.close(code=1008)
        except (RedisError, ValueError, psycopg.Error):
            await websocket.close(code=1013)
        finally:
            group.cancel_scope.cancel()


async def _task_updates(
    task_id: UUID, database_url: str | None, session: Session | None = None,
) -> AsyncGenerator[TaskEvent, None]:
    failure_sent = False
    async with aclosing(stream_events(task_id)) as events:
        async for event in events:
            if session is not None and database_url is not None:
                active = await to_thread.run_sync(
                    session_account, database_url, session.account.id, session.id, session.account.password_version,
                    abandon_on_cancel=True,
                )
                if active is None:
                    raise _ExpiredStreamSession
            if event.type == "task.status" and event.data.get("status") == "failed":
                if failure_sent:
                    continue
                failure_sent = True
            yield event

            if event.type == "stream.ready" and database_url:
                failure = await to_thread.run_sync(_stored_failure, database_url, task_id, abandon_on_cancel=True)
                if failure is not None:
                    failure_sent = True
                    yield failure


def _stored_failure(database_url: str, task_id: UUID) -> TaskEvent | None:
    # A missing snapshot must not interrupt live delivery during a database outage.
    try:
        with psycopg.connect(database_url, connect_timeout=3, options="-c statement_timeout=3000") as connection:
            saved = connection.execute("""
                SELECT updated_at FROM foreman.tasks WHERE id = %s AND status = 'failed'
            """, (task_id,)).fetchone()
    except psycopg.Error:
        return None
    if saved is not None:
        return TaskEvent(type="task.status", task_id=task_id, timestamp=saved[0], data={"status": "failed"})
    return None


def create_app(
    *,
    database_url: str | None = None,
    supervisor: Runnable[SupervisorInput, SupervisorResult] | None = None,
    memory_embeddings: MemoryEmbeddings | None = None,
    authorization: ProxyAuthorization | None = None,
    authentication: AuthConfig | None = None,
) -> FastAPI:
    """Create the API with the database and supervisor used by the worker."""
    application = FastAPI(title="Foreman")
    application.state.database_url = database_url
    authentication = authentication if authentication is not None else auth_config_from_env()
    if authentication is not None and not database_url:
        raise ValueError("Set DATABASE_URL to enable built-in authentication.")
    application.state.jwt_auth = authentication
    if authentication is not None:
        authorization = None
    elif authorization is None:
        authorization = proxy_authorization_from_env()
    application.state.task_auth = authorization
    application.state.approval_supervisor = supervisor
    application.state.task_producer = task_queue()
    application.state.memory_embeddings = memory_embeddings
    if database_url and memory_embeddings is None:
        application.state.memory_embeddings = configured_memory_embeddings()
    application.include_router(auth_routes)
    application.include_router(event_routes)
    application.include_router(approval_routes)
    application.include_router(memory_routes)
    application.include_router(submission_routes)
    return application


app = create_app(database_url=os.getenv("DATABASE_URL"))
