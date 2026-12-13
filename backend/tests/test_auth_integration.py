"""Integration tests for a dedicated PostgreSQL and Valkey deployment."""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from foreman.api import create_app
from foreman.approvals import escalate_to_human
from foreman.auth import hash_password
from foreman.auth_config import AuthConfig, GmailConfig
from foreman.auth_store import apply_email_proof, google_account, issue_email_proof
from foreman.db import init_db_schema
from foreman.events import TaskEvent, stream_events
from foreman.memory import SaveMemory, memory_store


DATABASE = os.getenv("FOREMAN_TEST_DATABASE_URL")
VALKEY = os.getenv("FOREMAN_TEST_VALKEY_URL")
ORIGIN = "https://foreman.example.test"
SOCKET_ORIGIN = "wss://foreman.example.test"
FIRST_PASSWORD = "foreman initial test password"
NEXT_PASSWORD = "foreman replacement test password"


@unittest.skipUnless(DATABASE and VALKEY, "Set the dedicated PostgreSQL and Valkey test URLs.")
class AuthenticationIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db_schema(DATABASE)

    def setUp(self):
        tag = uuid4().hex
        self.peer = '2001:db8::' + ':'.join(tag[offset:offset + 4] for offset in range(0, 16, 4))
        self.alice = f"alice-{tag}@example.com"
        self.bob = f"bob-{tag}@example.com"
        self.unknown = f"unknown-{tag}@example.com"
        self.tasks = []
        self.addCleanup(self._clean_database)
        self.config = AuthConfig(
            "auth-integration-signing-secret-with-more-than-32-bytes", ORIGIN, VALKEY,
            gmail=GmailConfig("fixture-sender", "fixture-secret", "fixture-refresh", "sender@example.com"),
        )
        embeddings = Mock()
        embeddings.model = "auth-fixture"
        embeddings.embed_query.return_value = [1.0, 0.0]
        self.app = create_app(database_url=DATABASE, memory_embeddings=embeddings, authentication=self.config)
        self.app.state.task_producer = Mock()
        self.mail = self.enterContext(patch("foreman.auth_api.send_account_email"))

    def _clean_database(self):
        with psycopg.connect(DATABASE) as db:
            db.execute("DELETE FROM foreman.tasks WHERE id = ANY(%s::uuid[])", (self.tasks,))
            db.execute("DELETE FROM foreman.auth_users WHERE email = ANY(%s)", ([self.alice, self.bob, self.unknown],))

    def browser(self):
        client = TestClient(self.app, base_url=ORIGIN, headers={"Origin": ORIGIN}, client=(self.peer, 50000))
        self.addCleanup(client.close)
        return client

    def _mail_token(self, page):
        mail = self.mail.call_args.kwargs["text"]
        link = next(line for line in mail.splitlines() if line.startswith(ORIGIN))
        fragment = urlsplit(link).fragment
        route, params = fragment.split("?", 1)
        self.assertEqual(route, page)
        return parse_qs(params)["token"][0]

    def _activate(self, client, email):
        result = client.post("/auth/register", json={"email": email})
        self.assertEqual(result.status_code, 202, result.text)
        token = self._mail_token("verify-email")
        body = {"token": token, "password": FIRST_PASSWORD}
        self.assertEqual(client.post("/auth/reset-password", json=body).status_code, 400)
        response = client.post("/auth/verify-email", json=body)
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(client.post("/auth/verify-email", json=body).status_code, 400)
        return self._login(client, email)

    def _login(self, client, email, password=FIRST_PASSWORD):
        result = client.post("/auth/login", json={"email": email, "password": password})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def test_password_recovery_stores_only_a_digest_and_revokes_all_sessions_and_links(self):
        first, second, stranger = self.browser(), self.browser(), self.browser()
        owner = self._activate(first, self.alice)
        self._login(second, self.alice)
        original_cookie = first.cookies[self.config.session_cookie]

        unknown = stranger.post("/auth/forgot-password", json={"email": self.unknown})
        self.assertEqual(self.mail.call_count, 1)
        requested = first.post("/auth/forgot-password", json={"email": self.alice})
        self.assertEqual(requested.status_code, unknown.status_code)
        self.assertEqual(requested.json(), unknown.json())
        token = self._mail_token("reset-password")
        later = first.post("/auth/forgot-password", json={"email": self.alice})
        self.assertEqual(later.status_code, 202)
        other_token = self._mail_token("reset-password")
        with psycopg.connect(DATABASE) as db:
            digests = db.execute("SELECT token_hash FROM foreman.auth_email_proofs WHERE user_id = %s", (owner["id"],))
            self.assertEqual({row[0] for row in digests}, {sha256(t.encode()).hexdigest() for t in (token, other_token)})

        reset = stranger.post("/auth/reset-password", json={"token": token, "password": NEXT_PASSWORD})
        self.assertEqual(reset.status_code, 204, reset.text)
        for old_token in (token, other_token):
            self.assertEqual(stranger.post("/auth/reset-password", json={"token": old_token, "password": FIRST_PASSWORD}).status_code, 400)
        self.assertIsNone(first.get("/auth/session").json()["user"])
        self.assertIsNone(second.get("/auth/session").json()["user"])
        self.assertEqual(second.get("/memories").status_code, 401)
        self.assertEqual(first.post("/auth/login", json={"email": self.alice, "password": FIRST_PASSWORD}).status_code, 401)
        self.assertEqual(self._login(first, self.alice, NEXT_PASSWORD), owner)
        with psycopg.connect(DATABASE) as db:
            version, password_hash = db.execute(
                "SELECT password_version, password_hash FROM foreman.auth_users WHERE id = %s", (owner["id"],),
            ).fetchone()
        self.assertEqual(version, 2)
        self.assertTrue(password_hash.startswith("$argon2id$"))

        copied_cookie = first.cookies[self.config.session_cookie]
        self.assertNotEqual(copied_cookie, original_cookie)
        self.assertEqual(first.post("/auth/logout").status_code, 204)
        self.assertNotIn(self.config.session_cookie, first.cookies)
        stranger.cookies.set(self.config.session_cookie, copied_cookie)
        self.assertEqual(stranger.get("/memories").status_code, 401)

    def test_two_users_task_submission_events_approvals_and_memory(self):
        alice, bob = self.browser(), self.browser()
        user = self._activate(alice, self.alice)
        self._activate(bob, self.bob)
        task, approval = uuid4(), uuid4()
        self.tasks.append(task)
        body = {"task_id": str(task), "prompt": "Confirm task ownership."}
        self.assertEqual(alice.post("/tasks/reservations", json=body).status_code, 200)
        self.assertEqual(bob.post("/tasks", json=body).status_code, 404)
        self.assertEqual(alice.post("/tasks", json=body).status_code, 202)
        self.assertEqual(self.app.state.task_producer.send_task.call_args.kwargs["task_id"], str(task))
        with psycopg.connect(DATABASE) as db:
            self.assertEqual(db.execute("SELECT owner_id FROM foreman.tasks WHERE id = %s", (task,)).fetchone(), (user["id"],))

        escalate_to_human(DATABASE, task_id=task, approval_id=approval, prompt=body["prompt"],
                          result={"outcome": {"status": "escalation_required", "reason": "Human review is needed."}})
        memory_store(DATABASE, SaveMemory("Alice’s task memory", task_id=task, embedding_model="auth-fixture", embedding=[1, 0]))
        pending = f"/tasks/{task}/approvals/pending"
        decision = f"/tasks/{task}/approvals/{approval}/decision"
        events = f"/tasks/{task}/events"
        self.assertEqual(alice.get(pending).json()["id"], str(approval))
        self.assertEqual(bob.get(pending).status_code, 404)
        self.assertEqual(bob.post(decision, json={"decision": "rejected"}).status_code, 404)
        self.assertEqual(alice.post(decision, json={"decision": "rejected"}).status_code, 200)
        self.assertEqual(alice.get(f"/memories?task_id={task}").json()["items"][0]["content"], "Alice’s task memory")
        self.assertEqual(bob.get(f"/memories?task_id={task}").status_code, 404)
        self.assertEqual(bob.post("/memories/search", json={"query": "memory", "task_id": str(task)}).status_code, 404)
        self.assertEqual(alice.post("/memories/search", json={"query": "memory", "task_id": str(task)}).json()["items"][0]["content"], "Alice’s task memory")
        self.assertEqual(bob.get(events).status_code, 404)
        socket_url = SOCKET_ORIGIN + events + "/ws"
        with self.assertRaises(WebSocketDenialResponse) as denied, bob.websocket_connect(socket_url):
            self.fail("Another user's WebSocket was accepted.")
        self.assertEqual(denied.exception.status_code, 404)

        async def finite_stream(task_id):
            yield TaskEvent(type="stream.ready", task_id=task_id)
            yield TaskEvent(type="worker.finished", task_id=task_id, data={"output": "private output"})

        with (
            patch("foreman.api.stream_events", finite_stream),
            patch("foreman.api.session_account", side_effect=[Mock(), None]),
        ):
            frames = alice.get(events).text
        self.assertIn("event: stream.ready", frames)
        self.assertIn("event: stream.error", frames)
        self.assertNotIn("private output", frames)

        with patch("foreman.api.stream_events", side_effect=lambda tid: stream_events(tid, valkey_url=VALKEY, heartbeat_interval=0.25)):
            with alice.websocket_connect(socket_url) as live:
                self.assertEqual(live.receive_json()["type"], "stream.ready")
                self.assertEqual(alice.post("/auth/logout").status_code, 204)
                with self.assertRaises(WebSocketDisconnect) as ended:
                    while True:
                        live.receive_json()
                self.assertEqual(ended.exception.code, 1008)

    def test_google_subject_and_password_accounts_stay_separate_during_concurrent_recovery(self):
        client = self.browser()
        self._activate(client, self.alice)
        self.assertIsNone(google_account(DATABASE, "fake-provider-" + self.alice, self.alice))
        subject = "fake-provider-" + self.bob
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda email: google_account(DATABASE, subject, email), [self.bob, self.unknown])
        self.assertIsNotNone(first)
        self.assertEqual(first, second)
        self.assertIsNone(issue_email_proof(DATABASE, first.email, "reset_password"))

        tokens = [issue_email_proof(DATABASE, self.alice, "reset_password") for _ in range(2)]
        password_hash = hash_password(NEXT_PASSWORD)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda token: apply_email_proof(DATABASE, token, "reset_password", password_hash), tokens))
        self.assertCountEqual(results, [True, False])
        self.assertIsNone(client.get("/auth/session").json()["user"])


if __name__ == "__main__":
    unittest.main()
