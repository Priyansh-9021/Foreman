import json
import os
import unittest
from contextlib import aclosing
from datetime import UTC, datetime
from threading import Event
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import psycopg
from anyio import sleep_forever
from fastapi import Request
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable
from langchain_core.tools import tool
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeout

from foreman.api import app, create_app, task_event_source
from foreman.events import TaskEvent, stream_events
from foreman.queue import RUN_TASK, task_queue
from foreman.supervisor import SupervisorOutcome, SupervisorResult, WorkerSpec, supervisor_route
from foreman.tools import ToolSpec, tool_registry
from foreman.worker import worker_agent


class StreamEventsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.task_id = uuid4()
        self.channel = f"foreman:task:{self.task_id}:events"
        connect = patch("foreman.events.AsyncRedis.from_url")
        self.connect = connect.start()
        self.addCleanup(connect.stop)
        self.client = self.connect.return_value
        self.client.aclose = AsyncMock()
        self.subscription = self.client.pubsub.return_value
        self.subscription.subscribe = AsyncMock()
        self.subscription.aclose = AsyncMock()
        self.subscription.get_message = AsyncMock()

    async def test_waits_for_subscription_and_yields_only_valid_events_for_the_task(self):
        event = TaskEvent(type="task.status", task_id=self.task_id, data={"status": "running"})
        other = event.model_copy(update={"task_id": uuid4()})
        spoofed = TaskEvent(type="stream.ready", task_id=self.task_id)
        self.subscription.get_message.side_effect = [
            {"type": "subscribe"},
            {"type": "message", "data": b"invalid JSON"},
            {"type": "message", "data": other.model_dump_json()},
            {"type": "message", "data": spoofed.model_dump_json()},
            {"type": "message", "data": event.model_dump_json()},
            None,
        ]

        async with aclosing(stream_events(self.task_id, valkey_url="redis://test:6379/0", heartbeat_interval=0.1)) as events:
            self.assertEqual((await anext(events)).type, "stream.ready")
            self.subscription.subscribe.assert_awaited_once_with(self.channel)
            self.assertEqual(self.subscription.get_message.await_count, 1)
            self.assertEqual(await anext(events), event)
            self.assertEqual((await anext(events)).type, "stream.heartbeat")

        self.assertEqual(self.connect.call_args.args, ("redis://test:6379/0",))
        self.assertEqual(self.subscription.get_message.await_args.kwargs, {"timeout": 0.1})
        self.subscription.aclose.assert_awaited_once()
        self.client.aclose.assert_awaited_once()

    async def test_closes_client_if_the_subscription_is_never_confirmed(self):
        self.subscription.get_message.return_value = None

        with self.assertRaises(RedisTimeout):
            await anext(stream_events(self.task_id))

        self.subscription.aclose.assert_awaited_once()
        self.client.aclose.assert_awaited_once()

    async def test_rejects_invalid_heartbeat_before_connecting(self):
        for interval in (0, -1, float("inf"), float("nan")):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                await anext(stream_events(self.task_id, heartbeat_interval=interval))
        self.connect.assert_not_called()

    async def test_closes_sse_generator_if_client_disconnects_during_a_send(self):
        closed = Event()

        async def source(task_id):
            try:
                yield TaskEvent(type="stream.ready", task_id=task_id)
            finally:
                closed.set()

        async def send(message):
            if message["type"] == "http.response.body":
                raise OSError("Disconnected")

        with patch("foreman.api.stream_events", source):
            response = await task_event_source(self.task_id, Request({"type": "http", "app": app}))
            with self.assertRaisesRegex(OSError, "Disconnected"):
                await response.stream_response(send)

        self.assertTrue(closed.is_set())


class EventTransportTests(unittest.TestCase):
    def test_sse_formats_named_json_events(self):
        task_id = uuid4()
        event = TaskEvent(type="worker.finished", task_id=task_id, worker="editor", data={"output": "One\nTwo"})

        async def source(requested_id):
            self.assertEqual(requested_id, task_id)
            yield event

        with patch("foreman.api.stream_events", source), TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            response = client.get(f"/tasks/{task_id}/events")

        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.text, f"event: worker.finished\ndata: {event.model_dump_json()}\n\n")

    def test_sse_reports_an_unavailable_stream_without_exposing_connection_details(self):
        with patch("foreman.events.AsyncRedis.from_url", side_effect=RedisConnectionError("private endpoint")):
            with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
                response = client.get(f"/tasks/{uuid4()}/events")

        self.assertTrue(response.text.startswith("event: stream.error\n"))
        self.assertNotIn("private endpoint", response.text)

    def test_both_transports_show_a_saved_failure_when_a_task_is_watched_again(self):
        task_id = uuid4()
        failed_at = datetime.now(UTC)
        api = create_app(database_url="postgresql://localhost/foreman")
        failure = TaskEvent(type="task.status", task_id=task_id, timestamp=failed_at, data={"status": "failed"})

        async def source(requested_id):
            yield TaskEvent(type="stream.ready", task_id=requested_id)
            yield failure

        with (
            patch("foreman.api.stream_events", source),
            patch("foreman.api.psycopg.connect") as connect,
            TestClient(api, base_url="http://localhost", client=("127.0.0.1", 50000)) as client,
        ):
            db = connect.return_value.__enter__.return_value
            db.execute.return_value.fetchone.return_value = (failed_at,)
            response = client.get(f"/tasks/{task_id}/events")
            self.assertEqual(response.text.count("event: task.status\n"), 1)
            self.assertIn(failure.model_dump_json(), response.text)
            with client.websocket_connect(f"ws://localhost/tasks/{task_id}/events/ws") as socket:
                self.assertEqual(socket.receive_json()["type"], "stream.ready")
                self.assertEqual(socket.receive_json(), failure.model_dump(mode="json"))

        self.assertIn("status = 'failed'", db.execute.call_args.args[0])
        self.assertEqual(db.execute.call_args.args[1], (task_id,))

    def test_snapshot_database_outage_does_not_prevent_a_live_failure(self):
        task_id = uuid4()
        api = create_app(database_url="postgresql://localhost/foreman")

        async def source(requested_id):
            yield TaskEvent(type="stream.ready", task_id=requested_id)
            yield TaskEvent(type="task.status", task_id=requested_id, data={"status": "failed"})

        with (
            patch("foreman.api.stream_events", source),
            patch("foreman.api.psycopg.connect", side_effect=psycopg.OperationalError("private endpoint")),
            TestClient(api, base_url="http://localhost", client=("127.0.0.1", 50000)) as client,
        ):
            response = client.get(f"/tasks/{task_id}/events")

        self.assertIn("event: stream.ready", response.text)
        self.assertIn('"status":"failed"', response.text)
        self.assertNotIn("private endpoint", response.text)

    def test_websocket_sends_json_and_closes_the_subscription_when_idle_client_leaves(self):
        task_id = uuid4()
        closed = Event()

        async def source(requested_id):
            try:
                yield TaskEvent(type="stream.ready", task_id=requested_id)
                await sleep_forever()
            finally:
                closed.set()

        with patch("foreman.api.stream_events", source), TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            with client.websocket_connect(f"ws://localhost/tasks/{task_id}/events/ws") as socket:
                event = socket.receive_json()
                self.assertEqual((event["type"], event["task_id"]), ("stream.ready", str(task_id)))
            self.assertTrue(closed.wait(1))


class EventPublisherTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"VALKEY_URL": "redis://test:6379/0"})
        env.start()
        self.addCleanup(env.stop)
        connect = patch("foreman.events.Redis.from_url")
        self.client = connect.start().return_value
        self.addCleanup(connect.stop)

    def test_queued_work_publishes_scoped_worker_and_tool_progress(self):
        @tool
        def count_words(text: str) -> int:
            """Count words in a note."""
            return len(text.split())

        chat = Mock(spec=BaseChatModel)
        chat.bind_tools.return_value.invoke.side_effect = [
            AIMessage(content="", tool_calls=[{
                "id": "count-1", "name": "count_words", "args": {"text": "private input"}, "type": "tool_call",
            }]),
            AIMessage(content="Counted the note."),
        ]
        worker = worker_agent(chat, tool_registry([ToolSpec(count_words, requires_approval=False)]))
        planner = Mock(spec=BaseChatModel)
        supervisor = supervisor_route(planner, {"analyst": WorkerSpec(worker, "Count words.")})
        schema = planner.with_structured_output.call_args.args[0]
        planner.with_structured_output.return_value.invoke.return_value = {
            "parsed": schema(assignments=[{"worker": "analyst", "task": "Count words."}], confidence=0.9),
            "parsing_error": None,
        }
        task_id = str(uuid4())
        task_queue(supervisor).tasks[RUN_TASK].apply(args=("Review the note.",), task_id=task_id, throw=True)

        events = []
        for call in self.client.publish.call_args_list:
            channel, payload = call.args
            self.assertEqual(channel, f"foreman:task:{task_id}:events")
            self.assertNotIn("private input", payload)
            events.append(json.loads(payload))
        self.assertEqual([event["type"] for event in events], [
            "task.status", "supervisor.routing", "supervisor.planned", "worker.started",
            "tool.started", "tool.finished", "worker.finished", "task.status",
        ])
        self.assertEqual(events[4]["worker"], "analyst")
        self.assertEqual(events[5]["data"], {"tool": "count_words", "call_id": "count-1", "status": "success"})
        self.assertEqual(events[6]["data"]["output"], "Counted the note.")
        self.assertEqual(events[-1]["data"]["status"], "completed")
        self.client.close.assert_called_once()

    def test_publication_failure_does_not_fail_or_retry_the_task(self):
        self.client.publish.side_effect = RedisConnectionError("events unreachable")
        supervisor = Mock(spec=Runnable)
        supervisor.invoke.return_value = SupervisorResult(
            assignments=[], subtasks=[], outcome=SupervisorOutcome("completed")
        )

        with self.assertLogs("foreman.events", level="WARNING"):
            result = task_queue(supervisor).tasks[RUN_TASK].apply(args=("Review the note.",), throw=True)

        self.assertEqual(result.result["outcome"]["status"], "completed")
        self.client.publish.assert_called_once()
        supervisor.invoke.assert_called_once()
