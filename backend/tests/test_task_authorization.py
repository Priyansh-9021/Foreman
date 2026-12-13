import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from langchain_ollama import OllamaEmbeddings
from starlette.testclient import WebSocketDenialResponse

from foreman.api import create_app
from foreman.approvals import ResumeResult
from foreman.events import TaskEvent
from foreman.task_authorization import ProxyAuthorization, proxy_authorization_from_env, task_authorization


class TaskAuthorizationTests(unittest.TestCase):
    database_url = "postgresql://foreman@localhost/foreman"
    origin = "https://foreman.example.test"
    key = "fixture-secret-with-more-than-32-characters"

    def setUp(self):
        self.task_id = uuid4()
        self.approval_id = uuid4()
        self.headers = {"X-Foreman-User": "alice", "X-Foreman-Proxy-Key": self.key, "Origin": self.origin}
        self.body = {"task_id": str(self.task_id), "prompt": "Review the note."}
        self.events = f"/tasks/{self.task_id}/events"
        self.pending = f"/tasks/{self.task_id}/approvals/pending"
        self.decision = f"/tasks/{self.task_id}/approvals/{self.approval_id}/decision"
        self.embeddings = Mock(spec=OllamaEmbeddings)
        self.embeddings.model = "fixture"
        self.embeddings.embed_query.return_value = [1, 0]
        self.app = create_app(
            database_url=self.database_url, memory_embeddings=self.embeddings,
            authorization=ProxyAuthorization(key=self.key, origin=self.origin),
        )
        self.client = TestClient(self.app, base_url=self.origin)
        self.addCleanup(self.client.close)

    def test_checks_task_and_owner_together(self):
        with patch("foreman.task_authorization.psycopg.connect") as connect:
            cursor = connect.return_value.__enter__.return_value.execute
            cursor.return_value.fetchone.side_effect = [(1,), None]
            self.assertTrue(task_authorization(self.database_url, task_id=self.task_id, owner_id="alice"))
            self.assertFalse(task_authorization(self.database_url, task_id=self.task_id, owner_id="bob"))
            _, params = cursor.call_args.args
            self.assertEqual(params, (self.task_id, "bob"))
            self.assertIn("owner_id = %s", cursor.call_args.args[0])

    def test_unverified_request_cannot_access_any_protected_surface(self):
        for method, url, body in (
            ("POST", "/tasks", self.body),
            ("POST", "/tasks/reservations", self.body),
            ("GET", self.events, None),
            ("GET", self.pending, None),
            ("POST", self.decision, {"decision": "approved"}),
            ("GET", "/memories", None),
            ("GET", f"/memories?task_id={self.task_id}", None),
            ("POST", "/memories/search", {"query": "review", "task_id": str(self.task_id)}),
        ):
            with self.subTest(url=url):
                response = self.client.request(method, url, json=body, headers={"X-Foreman-User": "alice"})
                self.assertEqual(response.status_code, 401)
        with self.assertRaises(WebSocketDenialResponse) as denied, self.client.websocket_connect(self.events + "/ws"):
            self.fail("Unauthenticated socket was accepted.")
        self.assertEqual(denied.exception.status_code, 401)

    def test_rejects_duplicate_identity_headers_and_cross_origin_requests(self):
        duplicated = [*self.headers.items(), ("X-Foreman-User", "bob")]
        self.assertEqual(self.client.get("/memories", headers=duplicated).status_code, 401)
        cross_origin = {**self.headers, "Origin": "https://different.example.test"}
        self.assertEqual(self.client.post("/tasks", json=self.body, headers=cross_origin).status_code, 403)
        with self.assertRaises(WebSocketDenialResponse) as denied, self.client.websocket_connect(
            self.events + "/ws", headers=cross_origin
        ):
            self.fail("Cross-origin socket was accepted.")
        self.assertEqual(denied.exception.status_code, 403)

    def test_does_not_subscribe_or_embed_or_decide_for_another_owners_task(self):
        with (
            patch("foreman.task_authorization.task_authorization", return_value=False) as authorize,
            patch("foreman.api.stream_events") as events,
            patch("foreman.api._stored_failure") as stored_failure,
            patch("foreman.approval_api.resume_after_approval") as decide,
            patch("foreman.memory_api.memory_store") as memories,
        ):
            for method, url, body in (
                ("GET", self.events, None),
                ("GET", self.pending, None),
                ("POST", self.decision, {"decision": "approved"}),
                ("GET", f"/memories?task_id={self.task_id}", None),
                ("POST", "/memories/search", {"query": "review", "task_id": str(self.task_id)}),
            ):
                response = self.client.request(method, url, json=body, headers=self.headers)
                self.assertEqual(response.status_code, 404)
            with self.assertRaises(WebSocketDenialResponse) as denied, self.client.websocket_connect(
                self.events + "/ws", headers=self.headers
            ):
                self.fail("Another owner's socket was accepted.")
            self.assertEqual(denied.exception.status_code, 404)
            authorize.assert_called_with(self.database_url, task_id=self.task_id, owner_id="alice")
            events.assert_not_called()
            stored_failure.assert_not_called()
            decide.assert_not_called()
            memories.assert_not_called()
            self.embeddings.embed_query.assert_not_called()

    def test_owner_can_open_both_event_transports(self):
        async def stream(task_id):
            yield TaskEvent(type="stream.ready", task_id=task_id)

        with (
            patch("foreman.task_authorization.task_authorization", return_value=True),
            patch("foreman.api.stream_events", stream),
            patch("foreman.api._stored_failure", return_value=None),
        ):
            self.assertIn("event: stream.ready", self.client.get(self.events, headers=self.headers).text)
            with self.client.websocket_connect(self.events + "/ws", headers=self.headers) as socket:
                self.assertEqual(socket.receive_json()["task_id"], str(self.task_id))

    def test_owner_can_read_task_memory_decide_and_reserve(self):
        with (
            patch("foreman.task_authorization.task_authorization", return_value=True),
            patch("foreman.memory_api.memory_store", return_value=[]),
            patch("foreman.approval_api.resume_after_approval", return_value=ResumeResult(self.task_id, "failed", None)) as decide,
            patch("foreman.submission_api.reserve_task", return_value=self.task_id) as reserve,
            patch("foreman.submission_api.submit_task", return_value=self.task_id) as submit,
        ):
            self.assertEqual(self.client.get(f"/memories?task_id={self.task_id}", headers=self.headers).status_code, 200)
            search = self.client.post("/memories/search", json={"query": "review"}, headers=self.headers)
            self.assertEqual(search.status_code, 200)
            result = self.client.post(self.decision, json={"decision": "rejected"}, headers=self.headers)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(decide.call_args.kwargs["expected_task_id"], self.task_id)
            self.assertEqual(self.client.post("/tasks/reservations", json=self.body, headers=self.headers).status_code, 200)
            self.assertEqual(self.client.post("/tasks", json=self.body, headers=self.headers).status_code, 202)
            self.assertEqual(reserve.call_args.kwargs["owner_id"], "alice")
            self.assertEqual(submit.call_args.kwargs["owner_id"], "alice")

    def test_reports_database_errors_without_opening_a_stream(self):
        with patch("foreman.task_authorization.task_authorization", side_effect=psycopg.OperationalError):
            response = self.client.get(self.events, headers=self.headers)
        self.assertEqual(response.status_code, 503)

    def test_partial_proxy_configuration_cannot_default_to_local(self):
        with patch.dict(os.environ, {"FOREMAN_AUTH_PROXY_KEY": self.key}, clear=True):
            with self.assertRaisesRegex(ValueError, "Set both"):
                proxy_authorization_from_env()
        with self.assertRaisesRegex(ValueError, "HTTPS origin"):
            ProxyAuthorization(key=self.key, origin="http://foreman.example.test")

    def test_unconfigured_api_denies_remote_and_cross_origin_requests(self):
        local = create_app()
        with TestClient(local, base_url=self.origin, client=("127.0.0.1", 50000)) as client:
            self.assertEqual(client.get("/memories").status_code, 403)
        with TestClient(local, base_url="http://localhost", client=("192.0.2.5", 50000)) as client:
            self.assertEqual(client.get("/memories").status_code, 403)
        with TestClient(local, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            with self.assertRaises(WebSocketDenialResponse) as denied, client.websocket_connect(
                self.events + "/ws", headers={"Origin": self.origin}
            ):
                self.fail("Cross-origin access to the local socket was accepted.")
            self.assertEqual(denied.exception.status_code, 403)
