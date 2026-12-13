import json
import unittest
from unittest.mock import Mock, call

from httpx import ReadTimeout
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import Runnable
from langchain_core.tools import tool

from foreman.supervisor import SupervisorOutcome, WorkerSpec, _restore_result, _serialize_result, supervisor_route
from foreman.tools import ToolSpec, tool_registry
from foreman.worker import WorkerOutcome, WorkerResult, worker_agent


class SupervisorRouteTests(unittest.TestCase):
    def setUp(self):
        self.model = Mock(spec=BaseChatModel)
        self.planner = self.model.with_structured_output.return_value
        self.researcher = Mock(spec=Runnable)
        self.editor = Mock(spec=Runnable)
        self.agents = Mock()
        self.agents.attach_mock(self.researcher, "researcher")
        self.agents.attach_mock(self.editor, "editor")
        self.workers = {
            "researcher": WorkerSpec(self.researcher, "Review supplied evidence."),
            "editor": WorkerSpec(self.editor, "Improve the supplied draft."),
        }
        self.research = {"worker": "researcher", "task": "Review the evidence in the supplied notes."}
        self.edit = {"worker": "editor", "task": "Revise the introduction in the supplied draft."}

    def set_plan(self, assignments, confidence=0.9, reason=""):
        schema = self.model.with_structured_output.call_args.args[0]
        plan = schema.model_validate({"assignments": assignments, "confidence": confidence, "reason": reason})
        self.planner.invoke.return_value = {"parsed": plan, "parsing_error": None}

    def test_delegates_in_plan_order_and_keeps_worker_results(self):
        supervisor = supervisor_route(self.model, self.workers)
        self.set_plan([self.research, self.edit], confidence=0.7)
        first = WorkerResult(messages=[], outcome=WorkerOutcome("completed", output="Evidence reviewed."))
        second = WorkerResult(messages=[], outcome=WorkerOutcome("completed", output="Introduction revised."))
        self.researcher.invoke.return_value = first
        self.editor.invoke.return_value = second
        self.model.invoke.return_value = AIMessage(content="The revised introduction reflects the reviewed evidence.")
        request = "Review the notes and revise the draft."

        result = supervisor.invoke({"task": request})

        self.assertEqual(result["outcome"], SupervisorOutcome("completed", 0.7))
        self.assertEqual(result["output"], "The revised introduction reflects the reviewed evidence.")
        self.assertEqual(_restore_result(_serialize_result(result))["output"], result["output"])
        final_material = json.loads(self.model.invoke.call_args.args[0][1].content)
        self.assertEqual(final_material["request"], request)
        self.assertEqual([item["output"] for item in final_material["reports"]], ["Evidence reviewed.", "Introduction revised."])
        self.assertEqual(result["assignments"], [self.research, self.edit])
        self.assertEqual(result["subtasks"], [{**self.research, "result": first}, {**self.edit, "result": second}])
        self.assertEqual(self.agents.mock_calls, [
            call.researcher.invoke({"task": self.research["task"], "original_task": request}),
            call.editor.invoke({
                "task": self.edit["task"],
                "original_task": request,
                "memory_references": ["Earlier work from researcher:\nEvidence reviewed."],
            }),
        ])
        system, task = self.planner.invoke.call_args.args[0]
        self.assertIsInstance(system, SystemMessage)
        self.assertIn('"researcher": "Review supplied evidence."', system.text)
        self.assertEqual(task, HumanMessage("Review the notes and revise the draft."))
        self.assertEqual(self.model.with_structured_output.call_args.kwargs, {"include_raw": True})

    def test_preserves_completed_work_when_synthesis_times_out(self):
        supervisor = supervisor_route(self.model, self.workers)
        self.set_plan([self.research, self.edit])
        self.researcher.invoke.return_value = WorkerResult(
            messages=[], outcome=WorkerOutcome("completed", output="Evidence reviewed.")
        )
        self.editor.invoke.return_value = WorkerResult(
            messages=[], outcome=WorkerOutcome("completed", output="Introduction revised.")
        )
        self.model.invoke.side_effect = ReadTimeout("Temporary provider timeout")

        with self.assertLogs("foreman.supervisor", level="WARNING"):
            result = supervisor.invoke({"task": "Review and edit the draft."})

        self.assertEqual(result["outcome"].status, "completed")
        self.assertEqual(result["output"], "## Researcher\n\nEvidence reviewed.\n\n## Editor\n\nIntroduction revised.")

    def test_escalates_low_confidence_before_dispatching(self):
        supervisor = supervisor_route(self.model, self.workers, min_confidence=0.8)
        self.set_plan([self.research], confidence=0.79, reason="The source notes are missing.")

        result = supervisor.invoke({"task": "Review the notes."})

        self.assertEqual(result["outcome"], SupervisorOutcome("escalation_required", 0.79, "The source notes are missing."))
        self.assertEqual(result["subtasks"], [])
        self.assertEqual(self.agents.mock_calls, [])

    def test_rejects_invalid_plans_without_partial_dispatch(self):
        supervisor = supervisor_route(self.model, self.workers, max_subtasks=2)
        cases = (
            ([self.research, {**self.edit, "worker": "unknown"}], "unregistered worker"),
            ([self.research, self.edit, self.research], "subtask limit"),
            ([], "no worker assignments"),
        )
        for assignments, reason in cases:
            with self.subTest(assignments=assignments):
                self.set_plan(assignments)
                result = supervisor.invoke({"task": "Review the notes and draft."})
                self.assertEqual(result["outcome"].status, "escalation_required")
                self.assertIn(reason, result["outcome"].reason)
                self.assertEqual(result["assignments"], [])
                self.assertEqual(result["subtasks"], [])
        self.assertEqual(self.agents.mock_calls, [])

    def test_invalid_structured_output_escalates(self):
        supervisor = supervisor_route(self.model, self.workers)
        self.planner.invoke.return_value = {"parsed": None, "parsing_error": ValueError("bad JSON")}

        outcome = supervisor.invoke({"task": "Review the notes."})["outcome"]

        self.assertEqual(outcome, SupervisorOutcome("escalation_required", reason="The model returned an invalid routing plan."))
        self.assertEqual(self.agents.mock_calls, [])

    def test_returns_a_pending_approval_and_stops_the_remaining_plan(self):
        supervisor = supervisor_route(self.model, self.workers)
        self.set_plan([self.research, self.edit, self.research])
        self.researcher.invoke.return_value = WorkerResult(
            messages=[], outcome=WorkerOutcome("completed", output="Evidence reviewed.")
        )
        pending = {"name": "publish_draft", "id": "pending-1", "args": {"draft": "Example"}}
        transcript = [AIMessage(content="", tool_calls=[pending])]
        self.editor.invoke.return_value = WorkerResult(
            messages=transcript, outcome=WorkerOutcome("approval_required", pending_tool_calls=(pending,))
        )

        result = supervisor.invoke({"task": "Review and publish the draft."})

        self.assertEqual(result["outcome"].status, "approval_required")
        self.assertEqual(result["assignments"], [self.research, self.edit, self.research])
        self.assertEqual(len(result["subtasks"]), 2)
        self.assertEqual(result["subtasks"][-1]["result"]["messages"], transcript)
        self.assertEqual(result["subtasks"][-1]["result"]["outcome"].pending_tool_calls, (pending,))
        self.researcher.invoke.assert_called_once()
        self.editor.invoke.assert_called_once()

    def test_blocked_worker_escalates_with_its_reason(self):
        supervisor = supervisor_route(self.model, self.workers)
        self.set_plan([self.research, self.edit])
        self.researcher.invoke.return_value = WorkerResult(
            messages=[], outcome=WorkerOutcome("blocked", reason="Source unavailable.")
        )

        result = supervisor.invoke({"task": "Review and revise the draft."})

        self.assertEqual(result["outcome"], SupervisorOutcome("escalation_required", 0.9, "Source unavailable."))
        self.assertEqual(len(result["subtasks"]), 1)
        self.editor.invoke.assert_not_called()

    def test_no_workers_escalates_without_contacting_the_model(self):
        result = supervisor_route(self.model, {}).invoke({"task": "Review the notes."})

        self.assertEqual(result["outcome"], SupervisorOutcome("escalation_required", reason="No workers are registered."))
        self.assertEqual(self.model.mock_calls, [])

    def test_worker_can_use_its_own_graph_budget(self):
        @tool
        def count_words(text: str) -> int:
            """Count whitespace-delimited words in text."""
            return len(text.split())

        worker_model = Mock(spec=BaseChatModel)
        worker_chat = worker_model.bind_tools.return_value
        worker_chat.invoke.side_effect = [
            AIMessage(content="", tool_calls=[{"name": "count_words", "id": f"call-{index}", "args": {"text": "one two"}}])
            for index in range(3)
        ] + [AIMessage(content="Two words.")]
        worker = worker_agent(worker_model, tool_registry([ToolSpec(count_words, requires_approval=False)]))
        supervisor = supervisor_route(self.model, {"counter": WorkerSpec(worker, "Count words.")}, max_subtasks=1)
        self.set_plan([{"worker": "counter", "task": "Count the words in 'one two'."}])

        result = supervisor.invoke({"task": "Count the words in 'one two'."})

        self.assertEqual(result["outcome"].status, "completed")
        self.assertEqual(result["subtasks"][0]["result"]["outcome"].output, "Two words.")
        self.assertEqual(result["output"], "Two words.")
        self.model.invoke.assert_not_called()
        self.assertEqual(worker_chat.invoke.call_count, 4)

    def test_invalid_limits_and_blank_task_fail_before_routing(self):
        for settings in ({"min_confidence": float("nan")}, {"max_subtasks": 0}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                supervisor_route(self.model, self.workers, **settings)

        with self.assertRaisesRegex(ValueError, "nonempty text"):
            supervisor_route(self.model, self.workers).invoke({"task": " "})
        self.planner.invoke.assert_not_called()
