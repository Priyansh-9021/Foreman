"""FastAPI routes for Foreman task events, approvals, and memory."""

import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from uuid import UUID

from anyio import CancelScope, create_task_group
from fastapi import APIRouter, Depends, FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from langchain_core.runnables import Runnable
from redis.exceptions import RedisError
from starlette.types import Send

from foreman.approval_api import router as approval_routes
from foreman.embeddings import MemoryEmbeddings, memory_embeddings as configured_memory_embeddings
from foreman.events import TaskEvent, stream_events
from foreman.memory_api import router as memory_routes
from foreman.queue import task_queue
from foreman.submission_api import router as submission_routes
from foreman.supervisor import SupervisorInput, SupervisorResult
from foreman.task_authorization import ProxyAuthorization, proxy_authorization_from_env, require_task_access


event_routes = APIRouter()


@event_routes.get("/tasks/{task_id}/events", dependencies=[Depends(require_task_access)])
async def task_event_source(task_id: UUID) -> StreamingResponse:
    return _EventStreamResponse(task_id)


class _EventStreamResponse(StreamingResponse):
    def __init__(self, task_id: UUID) -> None:
        self.frames = _sse_frames(task_id)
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


async def _sse_frames(task_id: UUID) -> AsyncGenerator[str, None]:
    try:
        async with aclosing(stream_events(task_id)) as events:
            async for event in events:
                yield f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"
    except (RedisError, ValueError):
        error = TaskEvent(type="stream.error", task_id=task_id, data={"message": "Task events are unavailable."})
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
            async with aclosing(stream_events(task_id)) as events:
                async for event in events:
                    await websocket.send_json(event.model_dump(mode="json"))
        except WebSocketDisconnect:
            pass
        except (RedisError, ValueError):
            await websocket.close(code=1013)
        finally:
            group.cancel_scope.cancel()


def create_app(
    *,
    database_url: str | None = None,
    supervisor: Runnable[SupervisorInput, SupervisorResult] | None = None,
    memory_embeddings: MemoryEmbeddings | None = None,
    authorization: ProxyAuthorization | None = None,
) -> FastAPI:
    """Create the API with the database and supervisor used by the worker."""
    application = FastAPI(title="Foreman")
    application.state.database_url = database_url
    application.state.task_auth = authorization if authorization is not None else proxy_authorization_from_env()
    application.state.approval_supervisor = supervisor
    application.state.task_producer = task_queue()
    application.state.memory_embeddings = memory_embeddings
    if database_url and memory_embeddings is None:
        application.state.memory_embeddings = configured_memory_embeddings()
    application.include_router(event_routes)
    application.include_router(approval_routes)
    application.include_router(memory_routes)
    application.include_router(submission_routes)
    return application


app = create_app(database_url=os.getenv("DATABASE_URL"))
