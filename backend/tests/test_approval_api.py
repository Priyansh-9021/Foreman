import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, message_to_dict
from langchain_core.runnables import Runnable

from foreman.api import create_app
from foreman.approvals import (
    ApprovalConflict,
    ApprovalResolutionRequired,
    ApprovalSupervisorRequired,
    ResumeResult,
)


class ApprovalApiTests(unittest.TestCase):
    database_url = "postgresql://foreman@localhost/foreman"

    def setUp(self):
        self.task_id, self.approval_id = uuid4(), uuid4()
        self.supervisor = Mock(spec=Runnable)
        app = create_app(database_url=self.database_url, supervisor=self.supervisor)
        self.client = TestClient(
            app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False,
        )
        self.pending_url = f"/tasks/{self.task_id}/approvals/pending"
        self.decision_url = f"/tasks/{self.task_id}/approvals/{self.approval_id}/decision"
        connect_patch = patch("foreman.approval_api.psycopg.connect", autospec=True)
        self.connect = connect_patch.start()
        self.addCleanup(connect_patch.stop)
        self.connection = self.connect.return_value.__enter__.return_value
        self.cursor = self.connection.execute.return_value

    def test_no_pending_request_returns_null_without_caching(self):
        self.cursor.fetchone.return_value = None

        response = self.client.get(self.pending_url)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json())
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        sql, params = self.connection.execute.call_args.args
        self.assertEqual(params, (self.task_id,))
        self.assertIn("a.status = 'pending'", sql)

    def test_returns_the_saved_reason_and_every_call_in_the_paused_batch(self):
        gated = {"id": "write-1", "name": "publish_draft", "args": {"draft": "Example"}}
        safe = {"id": "read-1", "name": "read_draft", "args": {"format": "text"}}
        message = message_to_dict(AIMessage(content="Private transcript", tool_calls=[safe, gated]))
        action = {"worker": "editor", "pending_tool_calls": [gated]}
        snapshot = {"subtasks": [{"worker": "editor", "result": {"messages": [message]}}]}
        self.cursor.fetchone.return_value = (self.approval_id, "Review draft publication.", action, snapshot, "Publish the draft.")

        response = self.client.get(self.pending_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "id": str(self.approval_id), "reason": "Review draft publication.", "prompt": "Publish the draft.",
            "worker": "editor", "calls": [
                {**safe, "requires_approval": False},
                {**gated, "requires_approval": True},
            ],
        })

    def test_returns_a_human_only_handoff(self):
        self.cursor.fetchone.return_value = (self.approval_id, "Needs context.", None, {}, "Review this request.")

        response = self.client.get(self.pending_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reason"], "Needs context.")
        self.assertIsNone(response.json()["worker"])
        self.assertEqual(response.json()["calls"], [])

    def test_stored_batch_without_matching_calls_cannot_be_reviewed(self):
        self.cursor.fetchone.return_value = (
            self.approval_id, "Review.", {"worker": "editor", "pending_tool_calls": [{"id": "write-1"}]},
            {"subtasks": []}, "Publish.",
        )

        response = self.client.get(self.pending_url)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "The saved tool batch could not be loaded.")

    def test_decision_passes_the_task_scope_and_trusted_supervisor(self):
        next_id = uuid4()
        receipt = ResumeResult(self.task_id, "awaiting_approval", {"internal": "snapshot"}, next_id)
        with patch("foreman.approval_api.resume_after_approval", return_value=receipt) as resume:
            response = self.client.post(self.decision_url, json={"decision": "approved", "human_resolution": "Checked."})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "awaiting_approval", "pending_approval_id": str(next_id)})
        resume.assert_called_once_with(
            self.database_url, approval_id=self.approval_id, expected_task_id=self.task_id,
            decision="approved", human_resolution="Checked.", supervisor=self.supervisor,
        )

    def test_wrong_task_returns_not_found_before_any_decision_writes(self):
        self.cursor.fetchone.return_value = None

        response = self.client.post(self.decision_url, json={"decision": "rejected"})

        self.assertEqual(response.status_code, 404)
        sql, params = self.connection.execute.call_args.args
        self.assertIn("AND id = COALESCE(%s, id)", sql)
        self.assertEqual(params, (self.approval_id, self.task_id))
        self.connection.execute.assert_called_once()
        self.supervisor.invoke.assert_not_called()

    def test_validates_decision_body_and_disallows_form_submissions(self):
        with patch("foreman.approval_api.resume_after_approval") as resume:
            invalid = self.client.post(self.decision_url, json={"decision": "accept", "action": {}})
            form = self.client.post(self.decision_url, data={"decision": "approved"})
            headerless = self.client.post(self.decision_url, content=b'{"decision":"approved"}')

        self.assertEqual(invalid.status_code, 422)
        self.assertIn(form.status_code, (415, 422))
        self.assertIn(headerless.status_code, (415, 422))
        resume.assert_not_called()

    def test_maps_pre_execution_errors_without_exposing_runtime_failures(self):
        for error, status in (
            (ApprovalConflict("Already decided."), 409),
            (ApprovalResolutionRequired("Enter a resolution."), 422),
            (ApprovalSupervisorRequired("No supervisor configured."), 503),
            (ValueError("Internal tool error"), 500),
        ):
            with self.subTest(error=error), patch("foreman.approval_api.resume_after_approval", side_effect=error):
                response = self.client.post(self.decision_url, json={"decision": "approved"})
                self.assertEqual(response.status_code, status)
                if status == 500:
                    self.assertNotIn(str(error), response.text)

    def test_unconfigured_database_does_not_open_a_connection(self):
        response = TestClient(create_app(), base_url="http://localhost", client=("127.0.0.1", 50000)).get(self.pending_url)

        self.assertEqual(response.status_code, 503)
        self.connect.assert_not_called()
