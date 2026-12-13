import json
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4, uuid5

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage, messages_from_dict
from langchain_core.runnables import Runnable
from langchain_core.tools import tool

from foreman.approvals import resume_after_approval
from foreman.supervisor import WorkerSpec, _serialize_result, supervisor_route
from foreman.tools import ToolSpec, tool_registry
from foreman.worker import WorkerOutcome, worker_agent


class ResumeAfterApprovalTests(unittest.TestCase):
    database_url = "postgresql://foreman@127.0.0.1:5432/foreman"
    prompt = "Review, publish, and verify the draft."

    def setUp(self):
        self.task_id = uuid4()
        self.approval_id = uuid4()
        self.snapshot = {
            "assignments": [],
            "subtasks": [],
            "outcome": {"status": "escalation_required", "routing_confidence": 0.4, "reason": "Missing draft."},
        }
        self.action = None
        self.task_status = "awaiting_approval"
        self.approval_status = "pending"
        self.next_approval_id = uuid4()
        self.supervisor = Mock(spec=Runnable)
        connect_patch = patch("foreman.approvals.psycopg.connect", autospec=True)
        self.connect = connect_patch.start()
        self.addCleanup(connect_patch.stop)
        self.claim, self.finish = MagicMock(), MagicMock()
        self.claim_db, self.finish_db = self.claim.__enter__.return_value, self.finish.__enter__.return_value
        self.finish_db.execute.return_value.rowcount = 1
        self.connect.side_effect = [self.claim, self.finish]

    def resume(self, decision="approved", **options):
        self.claim_db.execute.side_effect = [
            Mock(**{"fetchone.return_value": (self.task_id, self.prompt, self.task_status, self.snapshot)}),
            Mock(**{"fetchone.return_value": (self.approval_status, self.action)}),
            Mock(**{"fetchone.return_value": (self.next_approval_id,)}),
            Mock(),
        ]
        return resume_after_approval(
            self.database_url, approval_id=self.approval_id, decision=decision, supervisor=self.supervisor, **options
        )

    def prepare_paused_plan(self, *, next_reply=None, memory=None):
        self.read = Mock(return_value="ready")
        self.publish = Mock(return_value="published")

        @tool
        def read_draft(draft: str) -> str:
            """Read a draft."""
            return self.read(draft)

        @tool
        def publish_draft(draft: str, version: int | bool = 1) -> str:
            """Publish a draft."""
            self.claim.__exit__.assert_called_once_with(None, None, None)
            return self.publish(draft)

        first_call = {"id": "read-1", "name": "read_draft", "args": {"draft": "before"}, "type": "tool_call"}
        paused_read = {"id": "read-2", "name": "read_draft", "args": {"draft": "during"}, "type": "tool_call"}
        self.paused_write = {
            "id": "publish-1",
            "name": "publish_draft",
            "args": {"draft": "example", "version": 1},
            "type": "tool_call",
        }
        registry = tool_registry([ToolSpec(read_draft, requires_approval=False), ToolSpec(publish_draft)])
        model = Mock(spec=BaseChatModel)
        self.worker_chat = model.bind_tools.return_value
        self.worker_chat.invoke.side_effect = [
            AIMessage(content="", tool_calls=[first_call]),
            AIMessage(content="", tool_calls=[paused_read, self.paused_write]),
            next_reply if next_reply is not None else AIMessage(content="Published the draft."),
        ]
        worker = worker_agent(model, registry)

        self.before, self.after = Mock(spec=Runnable), Mock(spec=Runnable)
        self.before.invoke.return_value = {"messages": [], "outcome": WorkerOutcome("completed", "Reviewed")}
        self.after.invoke.return_value = {"messages": [], "outcome": WorkerOutcome("completed", "Verified")}
        self.planner = Mock(spec=BaseChatModel)
        self.supervisor = supervisor_route(self.planner, {
            "reviewer": WorkerSpec(self.before, "Review drafts."),
            "editor": WorkerSpec(worker, "Publish drafts."),
            "verifier": WorkerSpec(self.after, "Verify published drafts."),
        }, memory=memory)
        schema = self.planner.with_structured_output.call_args.args[0]
        self.planner.with_structured_output.return_value.invoke.return_value = {
            "parsed": schema.model_validate({
                "assignments": [
                    {"worker": "reviewer", "task": "Review the draft."},
                    {"worker": "editor", "task": "Publish the draft."},
                    {"worker": "verifier", "task": "Verify the draft."},
                ],
                "confidence": 0.95,
            }),
            "parsing_error": None,
        }
        paused = self.supervisor.invoke({"task": self.prompt, "task_id": self.task_id})
        self.snapshot = json.loads(json.dumps(_serialize_result(paused)))
        self.action = {"worker": "editor", "pending_tool_calls": [self.paused_write]}
        self.read.assert_called_once_with("before")
        self.publish.assert_not_called()

    def test_rejection_closes_task_and_keeps_saved_result(self):
        receipt = self.resume("rejected")

        self.assertEqual((receipt.task_id, receipt.status, receipt.result), (self.task_id, "failed", self.snapshot))
        approval_write, task_write = self.claim_db.execute.call_args_list[-2:]
        self.assertEqual(approval_write.args[1], ("rejected", self.approval_id))
        self.assertEqual(task_write.args[1][0], "failed")
        self.assertEqual(task_write.args[1][1].obj, self.snapshot)
        self.supervisor.invoke.assert_not_called()
        self.connect.assert_called_once_with(self.database_url)

    def test_approval_without_tool_action_records_the_human_resolution(self):
        receipt = self.resume(human_resolution="  Resolved by the editor.  ")

        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.result["human_resolution"], "Resolved by the editor.")
        self.assertEqual(receipt.result["outcome"]["status"], "completed")
        self.assertEqual(self.claim_db.execute.call_args.args[1][1].obj, receipt.result)
        self.supervisor.invoke.assert_not_called()

    def test_missing_human_resolution_leaves_decision_pending(self):
        with self.assertRaisesRegex(ValueError, "requires a human resolution"):
            self.resume()

        self.assertEqual(self.claim_db.execute.call_count, 2)
        self.supervisor.invoke.assert_not_called()

    def test_repeated_decision_returns_current_task_and_next_pending_approval(self):
        self.approval_status = "approved"

        receipt = self.resume()

        self.assertEqual(receipt.status, "awaiting_approval")
        self.assertEqual(receipt.pending_approval_id, self.next_approval_id)
        self.assertEqual(self.claim_db.execute.call_count, 3)
        self.supervisor.invoke.assert_not_called()

    def test_conflicting_decision_is_rejected_before_updates(self):
        self.approval_status = "approved"

        with self.assertRaisesRegex(ValueError, "different decision"):
            self.resume("rejected")

        self.assertEqual(self.claim_db.execute.call_count, 2)
        self.supervisor.invoke.assert_not_called()

    def test_approved_batch_resumes_transcript_and_finishes_the_saved_plan(self):
        self.prepare_paused_plan()

        receipt = self.resume()

        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.result["subtasks"][0], self.snapshot["subtasks"][0])
        self.assertEqual([item["worker"] for item in receipt.result["subtasks"]], ["reviewer", "editor", "verifier"])
        messages = messages_from_dict(receipt.result["subtasks"][1]["result"]["messages"])
        self.assertEqual(
            [message.tool_call_id for message in messages if isinstance(message, ToolMessage)],
            ["read-1", "read-2", "publish-1"],
        )
        self.assertEqual([call.args for call in self.read.call_args_list], [("before",), ("during",)])
        self.publish.assert_called_once_with("example")
        self.before.invoke.assert_called_once_with({"task": "Review the draft.", "original_task": self.prompt})
        self.after.invoke.assert_called_once_with({
            "task": "Verify the draft.",
            "original_task": self.prompt,
            "memory_references": ["Earlier work from reviewer:\nReviewed", "Earlier work from editor:\nPublished the draft."],
        })
        self.planner.with_structured_output.return_value.invoke.assert_called_once()
        self.assertIn("Published the draft.", receipt.result["output"])
        self.assertEqual(self.finish_db.execute.call_args.args[1][1].obj, receipt.result)

    def test_approval_resume_uses_the_saved_worker_context_and_current_task_id(self):
        memory = Mock()
        memory.recall.return_value = ["Prior draft reference."]
        self.prepare_paused_plan(memory=memory)
        self.assertEqual(memory.recall.call_count, 3)
        self.assertEqual(memory.remember.call_count, 1)
        saved = json.loads(json.dumps(self.snapshot["subtasks"][1]["result"]["messages"]))
        memory.reset_mock()

        receipt = self.resume()

        self.assertEqual(receipt.status, "completed")
        self.publish.assert_called_once_with("example")
        memory.recall.assert_called_once_with("Verify the draft.", task_id=self.task_id)
        self.assertEqual(
            [call.kwargs for call in memory.remember.call_args_list],
            [
                {"task_id": self.task_id, "step": 1, "worker": "editor", "output": "Published the draft."},
                {"task_id": self.task_id, "step": 2, "worker": "verifier", "output": "Verified"},
            ],
        )
        editor = receipt.result["subtasks"][1]["result"]["messages"]
        self.assertEqual(editor[:len(saved)], saved)

    def test_saved_action_must_match_before_consuming_the_approval(self):
        self.prepare_paused_plan()
        self.action["pending_tool_calls"] = [{**self.paused_write, "args": {"draft": "different"}}]

        with self.assertRaisesRegex(ValueError, "does not match"):
            self.resume()

        self.assertEqual(self.claim_db.execute.call_count, 2)
        self.publish.assert_not_called()
        self.after.invoke.assert_not_called()

    def test_worker_checks_the_saved_transcript_before_executing_the_batch(self):
        self.prepare_paused_plan()
        reply = self.snapshot["subtasks"][-1]["result"]["messages"][-1]["data"]
        reply["tool_calls"][-1]["args"]["version"] = True

        with self.assertRaisesRegex(ValueError, "tool batch no longer matches"):
            self.resume()

        self.read.assert_called_once_with("before")
        self.publish.assert_not_called()
        self.after.invoke.assert_not_called()

    def test_later_gated_call_opens_a_new_approval(self):
        next_call = {"id": "publish-2", "name": "publish_draft", "args": {"draft": "second"}, "type": "tool_call"}
        self.prepare_paused_plan(next_reply=AIMessage(content="", tool_calls=[next_call]))
        next_id = uuid5(self.approval_id, "foreman.next_approval")

        with patch("foreman.approvals.escalate_to_human", return_value=next_id) as escalate:
            receipt = self.resume()

        self.assertEqual((receipt.status, receipt.pending_approval_id), ("awaiting_approval", next_id))
        self.assertEqual(receipt.result["subtasks"][-1]["result"]["outcome"]["pending_tool_calls"], [next_call])
        escalate.assert_called_once_with(
            self.database_url, task_id=self.task_id, approval_id=next_id, prompt=self.prompt, result=receipt.result
        )
        self.publish.assert_called_once_with("example")
        self.after.invoke.assert_not_called()
        self.finish_db.execute.assert_not_called()

    def test_tool_error_marks_task_failed_and_leaves_approval_consumed(self):
        self.prepare_paused_plan()
        self.publish.side_effect = RuntimeError("Publish failed")

        with self.assertRaisesRegex(RuntimeError, "Publish failed"):
            self.resume()

        self.publish.assert_called_once_with("example")
        self.after.invoke.assert_not_called()
        approval_write = self.claim_db.execute.call_args_list[-2]
        self.assertEqual(approval_write.args[1], ("approved", self.approval_id))
        self.assertEqual(self.finish_db.execute.call_args.args[1][0], "failed")
        self.assertEqual(self.finish_db.execute.call_args.args[1][1].obj, self.snapshot)
