import unittest
from unittest.mock import Mock

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from foreman.tools import ToolSpec, tool_registry
from foreman.worker import WorkerOutcome, worker_agent


class WorkerAgentTests(unittest.TestCase):
    def setUp(self):
        self.model = Mock(spec=BaseChatModel)
        self.bound = self.model.bind_tools.return_value
        self.read = Mock(return_value={"status": "ready"})
        self.change = Mock(return_value="updated")

        @tool
        def read_status(task_id: str) -> dict:
            """Read the status of a task."""
            return self.read(task_id)

        @tool
        def change_status(task_id: str) -> str:
            """Change the status of a task."""
            return self.change(task_id)

        self.read_status = read_status
        self.change_status = change_status
        self.registry = tool_registry([ToolSpec(read_status, requires_approval=False), ToolSpec(change_status)])
        self.read_call = {"name": "read_status", "args": {"task_id": "42"}, "id": "read-1", "type": "tool_call"}
        self.change_call = {"name": "change_status", "args": {"task_id": "42"}, "id": "change-1", "type": "tool_call"}

    def test_answers_independent_tasks_with_the_configured_role(self):
        self.model.invoke.side_effect = [AIMessage(content="First answer"), AIMessage(content="Second answer")]
        worker = worker_agent(self.model, tool_registry(), instructions="Summarize the task.")

        first = worker.invoke({"task": "Summarize draft A."})
        second = worker.invoke({"task": "Summarize draft B."})

        self.assertEqual(first["outcome"], WorkerOutcome("completed", output="First answer"))
        self.assertEqual(second["outcome"], WorkerOutcome("completed", output="Second answer"))
        self.assertEqual(len(second["messages"]), 3)
        self.model.bind_tools.assert_not_called()
        messages = self.model.invoke.call_args.args[0]
        self.assertEqual(messages, [SystemMessage("Summarize the task."), HumanMessage("Summarize draft B.")])

    def test_runs_registered_tools_and_feeds_results_back_to_the_model(self):
        self.bound.invoke.side_effect = [
            AIMessage(content="", tool_calls=[self.read_call]),
            AIMessage(content="Task 42 is ready."),
        ]
        worker = worker_agent(self.model, self.registry)

        result = worker.invoke({"task": "Check task 42."})

        self.model.bind_tools.assert_called_once_with([self.read_status, self.change_status])
        self.read.assert_called_once_with("42")
        self.change.assert_not_called()
        tool_result = self.bound.invoke.call_args.args[0][-1]
        self.assertIsInstance(tool_result, ToolMessage)
        self.assertEqual(tool_result.tool_call_id, "read-1")
        self.assertIn("ready", tool_result.content)
        self.assertEqual(result["outcome"], WorkerOutcome("completed", output="Task 42 is ready."))

    def test_approval_stops_the_entire_batch_before_execution(self):
        reply = AIMessage(content="", tool_calls=[self.read_call, self.change_call])
        self.bound.invoke.return_value = reply

        result = worker_agent(self.model, self.registry).invoke({"task": "Change task 42."})

        self.assertEqual(result["outcome"], WorkerOutcome("approval_required", pending_tool_calls=(self.change_call,)))
        self.assertEqual(result["messages"][-1].tool_calls, [self.read_call, self.change_call])
        self.bound.invoke.assert_called_once()
        self.read.assert_not_called()
        self.change.assert_not_called()

    def test_blocks_unregistered_calls_before_running_any_tool(self):
        rogue_call = {**self.change_call, "name": "unknown"}
        self.bound.invoke.return_value = AIMessage(content="", tool_calls=[self.read_call, rogue_call])

        result = worker_agent(self.model, self.registry).invoke({"task": "Check task 42."})

        self.assertEqual(result["outcome"].status, "blocked")
        self.assertIn("unregistered", result["outcome"].reason)
        self.read.assert_not_called()
        self.change.assert_not_called()

    def test_blocks_malformed_calls_and_invalid_ids(self):
        replies = (
            AIMessage(content="", invalid_tool_calls=[{"name": "read_status", "args": "{", "id": "bad", "error": "invalid JSON"}]),
            AIMessage(content="", tool_calls=[{**self.read_call, "id": None}]),
            AIMessage(content="", tool_calls=[{**self.read_call, "id": " "}]),
            AIMessage(content="", tool_calls=[self.read_call, self.read_call]),
        )
        worker = worker_agent(self.model, self.registry)

        for reply in replies:
            with self.subTest(reply=reply):
                self.bound.invoke.return_value = reply
                self.assertEqual(worker.invoke({"task": "Check task 42."})["outcome"].status, "blocked")
        self.read.assert_not_called()

    def test_blocks_reusing_a_call_id_across_turns(self):
        self.bound.invoke.side_effect = [AIMessage(content="", tool_calls=[self.read_call]) for _ in range(2)]

        result = worker_agent(self.model, self.registry).invoke({"task": "Check task 42."})

        self.assertEqual(result["outcome"].status, "blocked")
        self.assertIn("unique", result["outcome"].reason)
        self.read.assert_called_once_with("42")

    def test_stops_before_executing_calls_that_exceed_the_budget(self):
        self.bound.invoke.side_effect = [
            AIMessage(content="", tool_calls=[self.read_call]),
            AIMessage(content="", tool_calls=[{**self.read_call, "id": "read-2"}]),
        ]

        result = worker_agent(self.model, self.registry, max_tool_calls=1).invoke({"task": "Check task 42."})

        self.assertEqual(result["outcome"].status, "blocked")
        self.assertIn("limit", result["outcome"].reason)
        self.read.assert_called_once_with("42")

    def test_handles_empty_answers_and_rejects_invalid_worker_inputs(self):
        self.model.invoke.return_value = AIMessage(content=" ")
        worker = worker_agent(self.model, tool_registry())

        self.assertEqual(worker.invoke({"task": "Try this."})["outcome"].status, "blocked")
        with self.assertRaisesRegex(ValueError, "nonempty text"):
            worker.invoke({"task": " "})
        with self.assertRaisesRegex(ValueError, "nonnegative integer"):
            worker_agent(self.model, self.registry, max_tool_calls=-1)
        self.model.invoke.assert_called_once()

    def test_propagates_tool_failures_without_retrying(self):
        self.bound.invoke.return_value = AIMessage(content="", tool_calls=[self.read_call])
        self.read.side_effect = RuntimeError("Tool failed")

        with self.assertRaisesRegex(RuntimeError, "Tool failed"):
            worker_agent(self.model, self.registry).invoke({"task": "Check task 42."})

        self.read.assert_called_once_with("42")
        self.bound.invoke.assert_called_once()
