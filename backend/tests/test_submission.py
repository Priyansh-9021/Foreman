import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from uuid import uuid4

from celery import Celery
from fastapi.testclient import TestClient
from kombu.exceptions import OperationalError

from foreman.api import create_app
from foreman.queue import RUN_TASK
from foreman.submission import TaskSubmissionConflict, reserve_task, submit_task
from foreman.task_authorization import TaskAccessDenied


class SubmitTaskTests(unittest.TestCase):
    database_url = "postgresql://foreman@localhost/foreman"

    def setUp(self):
        self.task_id = uuid4()
        self.producer = Mock(spec=Celery)
        connect = patch("foreman.submission.psycopg.connect", autospec=True)
        self.connect = connect.start()
        self.addCleanup(connect.stop)
        self.connection = self.connect.return_value.__enter__.return_value
        self.connection.execute.return_value.fetchone.return_value = ("Draft a summary.", "queued", None, None)

    def submit(self, prompt="Draft a summary."):
        return submit_task(self.database_url, self.producer, task_id=self.task_id, prompt=prompt)

    def test_reserves_and_locks_the_id_then_queues_the_prompt(self):
        def publish(*args, **kwargs):
            self.connection.commit.assert_called_once()
            self.assertEqual(self.connection.execute.call_count, 2)

        self.producer.send_task.side_effect = publish
        self.assertEqual(self.submit("  Draft a summary.  "), self.task_id)
        reserve, lock, confirm = self.connection.execute.call_args_list
        self.assertEqual(reserve.args[1], (self.task_id, "Draft a summary.", None))
        self.assertIn("FOR UPDATE", lock.args[0])
        self.assertIn("SET enqueued_at", confirm.args[0])
        self.producer.send_task.assert_called_once_with(
            RUN_TASK, args=("Draft a summary.",), kwargs={"submitted": True}, task_id=str(self.task_id), retry=False,
        )

    def test_retry_does_not_publish_an_acknowledged_or_claimed_job(self):
        rows = [
            ("Draft a summary.", "queued", datetime.now(timezone.utc), None),
            ("Draft a summary.", "running", None, None),
        ]
        for row in rows:
            with self.subTest(status=row[1]):
                self.connection.execute.return_value.fetchone.return_value = row
                self.assertEqual(self.submit(), self.task_id)
        self.producer.send_task.assert_not_called()

    def test_rejects_reusing_an_id_with_a_different_prompt(self):
        with self.assertRaises(TaskSubmissionConflict):
            self.submit("Another prompt.")
        self.producer.send_task.assert_not_called()

    def test_reservation_records_the_authenticated_owner(self):
        self.connection.execute.return_value.fetchone.return_value = ("Draft a summary.", "queued", None, "alice")
        self.assertEqual(reserve_task(
            self.database_url, task_id=self.task_id, prompt="Draft a summary.", owner_id="alice",
        ), self.task_id)
        self.assertEqual(self.connection.execute.call_args_list[0].args[1], (
            self.task_id, "Draft a summary.", "alice",
        ))
        self.producer.send_task.assert_not_called()

    def test_known_uuid_cannot_be_claimed_by_another_user_or_a_legacy_task(self):
        for existing_owner in ("alice", None):
            with self.subTest(existing_owner=existing_owner):
                self.connection.execute.return_value.fetchone.return_value = (
                    "Draft a summary.", "queued", None, existing_owner,
                )
                with self.assertRaises(TaskAccessDenied):
                    reserve_task(self.database_url, task_id=self.task_id, prompt="different", owner_id="bob")
                with self.assertRaises(TaskAccessDenied):
                    submit_task(
                        self.database_url, self.producer, task_id=self.task_id, prompt="different", owner_id="bob",
                    )
        self.producer.send_task.assert_not_called()

    def test_unconfirmed_publish_leaves_the_same_id_open_for_retry(self):
        self.producer.send_task.side_effect = [OperationalError("Broker unavailable"), None]
        with self.assertRaises(OperationalError):
            self.submit()
        self.assertEqual(self.connection.execute.call_count, 2)
        self.assertEqual(self.submit(), self.task_id)
        self.assertEqual(self.producer.send_task.call_count, 2)

    def test_invalid_input_never_reserves_an_id(self):
        for prompt in (None, " ", "x" * 10_001, "bad\0prompt"):
            with self.subTest(prompt=prompt), self.assertRaises(ValueError):
                self.submit(prompt)
        self.connect.assert_not_called()


class TaskSubmissionApiTests(unittest.TestCase):
    def setUp(self):
        self.task_id = uuid4()
        self.body = {"task_id": str(self.task_id), "prompt": "  Draft a summary. "}
        self.app = create_app(database_url=SubmitTaskTests.database_url)
        self.client = TestClient(self.app, base_url="http://localhost", client=("127.0.0.1", 50000))
        submit = patch("foreman.submission_api.submit_task", autospec=True, return_value=self.task_id)
        self.submit = submit.start()
        self.addCleanup(submit.stop)

    def test_returns_http_202_and_the_watched_task_id(self):
        response = self.client.post("/tasks", json=self.body)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"task_id": str(self.task_id)})
        self.submit.assert_called_once_with(
            SubmitTaskTests.database_url, self.app.state.task_producer,
            task_id=self.task_id, prompt="Draft a summary.", owner_id=None,
        )

    def test_blocks_invalid_payloads_and_missing_database_config(self):
        for payload in (
            {"task_id": "not a UUID", "prompt": "Valid"},
            {**self.body, "prompt": " "},
            {**self.body, "queue": "other"},
        ):
            self.assertEqual(self.client.post("/tasks", json=payload).status_code, 422)
        missing_database = TestClient(create_app(), base_url="http://localhost", client=("127.0.0.1", 50000))
        self.assertEqual(missing_database.post("/tasks", json=self.body).status_code, 503)
        self.submit.assert_not_called()

    def test_conflicts_and_queue_errors_are_actionable(self):
        self.submit.side_effect = TaskSubmissionConflict("This ID has a different prompt.")
        self.assertEqual(self.client.post("/tasks", json=self.body).status_code, 409)
        self.submit.side_effect = OperationalError("Internal connection details")
        response = self.client.post("/tasks", json=self.body)
        self.assertEqual(response.status_code, 503)
        self.assertIn("Retry to submit the same task", response.json()["detail"])
        self.assertNotIn("Internal connection details", response.text)
