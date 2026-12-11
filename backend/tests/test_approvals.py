import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg

from foreman.approvals import escalate_to_human


class EscalateToHumanTests(unittest.TestCase):
    database_url = "postgresql://foreman@127.0.0.1:5432/foreman"
    prompt = "Publish and review the draft."

    def setUp(self):
        connect_patch = patch("foreman.approvals.psycopg.connect", autospec=True)
        self.connect = connect_patch.start()
        self.addCleanup(connect_patch.stop)
        self.context = self.connect.return_value
        self.connection = self.context.__enter__.return_value
        self.task_id = uuid4()
        self.approval_id = uuid4()
        self.task_row, self.approval_row = Mock(), Mock()
        self.task_row.fetchone.return_value = (self.prompt, "queued")
        self.approval_row.fetchone.return_value = None
        self.connection.execute.side_effect = [None, self.task_row, self.approval_row, None, None]
        self.result = {
            "assignments": [],
            "subtasks": [],
            "outcome": {
                "status": "escalation_required",
                "routing_confidence": 0.4,
                "reason": "More context is needed to assign a worker.",
            },
        }

    def escalate(self):
        return escalate_to_human(
            self.database_url,
            task_id=self.task_id,
            approval_id=self.approval_id,
            prompt=self.prompt,
            result=self.result,
        )

    def test_saves_low_confidence_handoff_and_task_snapshot_in_one_transaction(self):
        self.assertEqual(self.escalate(), self.approval_id)

        self.connect.assert_called_once_with(self.database_url)
        self.assertEqual(self.connection.isolation_level, psycopg.IsolationLevel.READ_COMMITTED)
        create_task, lock_task, find_approval, insert_approval, update_task = self.connection.execute.call_args_list
        self.assertIn("ON CONFLICT (id) DO NOTHING", create_task.args[0])
        self.assertEqual(create_task.args[1], (self.task_id, self.prompt))
        self.assertIn("FOR UPDATE", lock_task.args[0])
        self.assertEqual(lock_task.args[1], (self.task_id,))
        self.assertEqual(find_approval.args[1], (self.approval_id,))
        self.assertEqual(insert_approval.args[1], (
            self.approval_id, self.task_id, self.result["outcome"]["reason"], None,
        ))
        self.assertIn("status = 'awaiting_approval'", update_task.args[0])
        snapshot, task_id = update_task.args[1]
        self.assertEqual(snapshot.obj, self.result)
        self.assertEqual(task_id, self.task_id)
        self.context.__exit__.assert_called_once_with(None, None, None)

    def test_saves_only_gated_calls_in_the_action_and_preserves_the_transcript(self):
        call = {"id": "publish-1", "name": "publish_draft", "args": {"draft": "Example"}}
        safe_call = {"id": "words-1", "name": "count_words", "args": {"text": "Example"}}
        assignment = {"worker": "editor", "task": self.prompt}
        self.result = {
            "outcome": {"status": "approval_required", "reason": "The editor needs approval."},
            "assignments": [assignment],
            "subtasks": [{
                **assignment,
                "result": {
                    "outcome": {"status": "approval_required", "pending_tool_calls": [call]},
                    "messages": [{"type": "ai", "data": {"tool_calls": [call, safe_call]}}],
                },
            }],
        }

        self.assertEqual(self.escalate(), self.approval_id)

        insert_approval, update_task = self.connection.execute.call_args_list[-2:]
        self.assertEqual(insert_approval.args[1][-1].obj, {"worker": "editor", "pending_tool_calls": [call]})
        self.assertEqual(update_task.args[1][0].obj, self.result)

    def test_request_with_same_id_returns_existing_approval_without_reopening_task(self):
        self.task_row.fetchone.return_value = (self.prompt, "completed")
        self.approval_row.fetchone.return_value = (self.task_id,)

        self.assertEqual(self.escalate(), self.approval_id)
        self.assertEqual(self.connection.execute.call_count, 3)

    def test_refuses_to_open_another_approval_for_waiting_or_terminal_tasks(self):
        for status in ("awaiting_approval", "completed", "failed"):
            with self.subTest(status=status):
                self.task_row.fetchone.return_value = (self.prompt, status)
                self.connection.execute.reset_mock()
                self.connection.execute.side_effect = [None, self.task_row, self.approval_row]

                with self.assertRaisesRegex(ValueError, "cannot open an approval"):
                    self.escalate()

                self.assertEqual(self.connection.execute.call_count, 3)

    def test_refuses_to_attach_an_approval_id_that_belongs_to_another_task(self):
        self.approval_row.fetchone.return_value = (uuid4(),)

        with self.assertRaisesRegex(ValueError, "another task"):
            self.escalate()
        self.assertEqual(self.connection.execute.call_count, 3)

    def test_refuses_to_reuse_a_task_id_with_a_different_prompt(self):
        self.task_row.fetchone.return_value = ("Another task", "running")

        with self.assertRaisesRegex(ValueError, "same prompt"):
            self.escalate()
        self.assertEqual(self.connection.execute.call_count, 2)

    def test_rejects_invalid_handoffs_before_connecting(self):
        for outcome, message in (
            ({"status": "completed"}, "require human review"),
            ({"status": "escalation_required", "reason": "  "}, "include a reason"),
            ({"status": "approval_required", "reason": "Review this."}, "include pending calls"),
        ):
            with self.subTest(outcome=outcome):
                self.result["outcome"] = outcome
                with self.assertRaisesRegex(ValueError, message):
                    self.escalate()

        self.connect.assert_not_called()

    def test_write_failure_reaches_transaction_context_and_caller(self):
        failure = psycopg.errors.CheckViolation("Task state update failed")
        self.connection.execute.side_effect = [None, self.task_row, self.approval_row, None, failure]

        with self.assertRaises(psycopg.errors.CheckViolation) as raised:
            self.escalate()

        self.assertIs(raised.exception, failure)
        error_type, error, _ = self.context.__exit__.call_args.args
        self.assertIs(error_type, type(failure))
        self.assertIs(error, failure)
