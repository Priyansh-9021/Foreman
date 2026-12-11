"""Task-scoped progress events over Valkey Pub/Sub."""

import logging
import os
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from typing import Literal
from uuid import UUID

from anyio import CancelScope
from pydantic import BaseModel, Field, JsonValue, ValidationError
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from redis.asyncio.retry import Retry as AsyncRetry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError, TimeoutError as RedisTimeout
from redis.retry import Retry


_LOGGER = logging.getLogger(__name__)
_LOCAL_VALKEY_URL = "redis://127.0.0.1:6379/0"

EventType = Literal[
    "stream.ready", "stream.heartbeat", "stream.error", "task.status",
    "supervisor.routing", "supervisor.planned", "worker.started", "worker.finished",
    "tool.started", "tool.finished", "approval.requested", "approval.decided",
]


class TaskEvent(BaseModel):
    type: EventType
    task_id: UUID
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    worker: str | None = None
    data: dict[str, JsonValue] = Field(default_factory=dict)


async def stream_events(
    task_id: UUID,
    *,
    valkey_url: str | None = None,
    heartbeat_interval: float = 15.0,
) -> AsyncGenerator[TaskEvent, None]:
    """Subscribe to live events for one task until the caller closes the stream."""
    if not isfinite(heartbeat_interval) or heartbeat_interval <= 0:
        raise ValueError("The heartbeat interval must be positive and finite.")
    url = valkey_url or os.getenv("VALKEY_URL") or _LOCAL_VALKEY_URL
    client = AsyncRedis.from_url(url, socket_connect_timeout=3, retry=AsyncRetry(NoBackoff(), 0))
    subscription = client.pubsub()
    channel = _task_channel(task_id)
    try:
        await subscription.subscribe(channel)
        confirmation = await subscription.get_message(timeout=3)
        if confirmation is None or confirmation["type"] != "subscribe":
            raise RedisTimeout("Valkey did not confirm the task subscription.")
        yield TaskEvent(type="stream.ready", task_id=task_id)

        while True:
            message = await subscription.get_message(timeout=heartbeat_interval)
            if message is None:
                yield TaskEvent(type="stream.heartbeat", task_id=task_id)
                continue
            if message["type"] != "message":
                continue
            try:
                event = TaskEvent.model_validate_json(message["data"])
            except ValidationError:
                continue
            if event.task_id == task_id and not event.type.startswith("stream."):
                yield event
    finally:
        with CancelScope(shield=True):
            try:
                await subscription.aclose()
            finally:
                await client.aclose()


@dataclass
class _Publisher:
    task_id: UUID
    client: Redis
    available: bool = True


_active_publisher: ContextVar[_Publisher | None] = ContextVar("foreman_event_publisher", default=None)
_active_worker: ContextVar[str | None] = ContextVar("foreman_event_worker", default=None)


def _task_channel(task_id: UUID) -> str:
    return f"foreman:task:{task_id}:events"


@contextmanager
def _task_events(task_id: UUID | str) -> Iterator[None]:
    active = _active_publisher.get()
    url = os.getenv("VALKEY_URL")
    if not url or (active is not None and str(active.task_id) == str(task_id)):
        yield
        return

    try:
        identifier = UUID(str(task_id))
        client = Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1, retry=Retry(NoBackoff(), 0))
    except (RedisError, ValueError):
        _LOGGER.warning("Could not configure Valkey task events.")
        yield
        return

    token = _active_publisher.set(_Publisher(identifier, client))
    try:
        yield
    finally:
        _active_publisher.reset(token)
        try:
            client.close()
        except RedisError:
            _LOGGER.warning("Could not close the Valkey task event publisher.")


@contextmanager
def _worker_events(name: str) -> Iterator[None]:
    token = _active_worker.set(name)
    try:
        _emit_event("worker.started")
        yield
    except Exception:
        _emit_event("worker.finished", status="failed")
        raise
    finally:
        _active_worker.reset(token)


def _emit_event(event_type: EventType, **data: JsonValue) -> None:
    publisher = _active_publisher.get()
    if publisher is None or not publisher.available:
        return
    event = TaskEvent(type=event_type, task_id=publisher.task_id, worker=_active_worker.get(), data=data)
    try:
        publisher.client.publish(_task_channel(publisher.task_id), event.model_dump_json())
    except RedisError:
        publisher.available = False
        _LOGGER.warning("Valkey task events are unavailable for task %s.", publisher.task_id)
