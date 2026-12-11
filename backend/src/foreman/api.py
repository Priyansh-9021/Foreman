"""FastAPI transports for live Foreman task events."""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from uuid import UUID

from anyio import CancelScope, create_task_group
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError
from starlette.types import Send

from foreman.events import TaskEvent, stream_events


app = FastAPI(title="Foreman")


@app.get("/tasks/{task_id}/events")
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


@app.websocket("/tasks/{task_id}/events/ws")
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
