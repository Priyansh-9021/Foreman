import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import Mock, call, patch
from uuid import uuid4, uuid5

import psycopg
from celery.exceptions import Reject
from langchain_core.messages import AIMessage, HumanMessage, messages_from_dict
from langchain_core.runnables import Runnable

from foreman.queue import RUN_TASK, _RECORD_CLAIM_FAILURE, task_queue
from foreman.supervisor import SupervisorOutcome, SupervisorResult
from foreman.worker import WorkerOutcome


class TaskQueueTests(unittest.TestCase):
    def test_configures_local_valkey_and_json(self):
        with patch.dict(os.environ, {"CELERY_BROKER_URL": "", "CELERY_RESULT_BACKEND": ""}):
            app = task_queue()
            self.assertEqual(app.conf.broker_url, "redis://127.0.0.1:6379/0")
            self.assertEqual(app.conf.result_backend, "redis://127.0.0.1:6379/1")

        self.assertEqual(app.conf.task_default_queue, "foreman")
        self.assertEqual(app.conf.accept_content, ["json"])
        self.assertEqual(app.conf.task_serializer, "json")
        self.assertEqual(app.conf.result_serializer, "json")
        self.assertTrue(app.conf.task_track_started)
        self.assertFalse(app.conf.task_acks_late)

    def test_uses_celery_environment_urls_for_tls(self):
        broker = "rediss://default:example@valkey.example.test:12000/0?ssl_cert_reqs=required"
        backend = "rediss://default:example@valkey.example.test:12000/1?ssl_cert_reqs=required"
        with patch.dict(os.environ, {"CELERY_BROKER_URL": broker, "CELERY_RESULT_BACKEND": backend}):
            app = task_queue()
            self.assertEqual(app.conf.broker_url, broker)
            self.assertEqual(app.conf.result_backend, backend)

    def test_vercel_discovers_the_worker_before_loading_runtime_configuration(self):
        env = os.environ.copy()
        for key in ("DATABASE_URL", "GROQ_API_KEY", "VALKEY_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND"):
            env.pop(key, None)
        env.update(FOREMAN_LLM_PROVIDER="groq", LANGSMITH_TRACING="false")
        code = dedent("""
            import sys
            from types import ModuleType
            from unittest.mock import Mock

            from worker import app
            from foreman.queue import RUN_TASK
            from foreman.supervisor import SupervisorOutcome

            assert RUN_TASK in app.tasks
            assert app.conf.broker_url == "vercel://"
            assert app.conf.task_default_queue in app.amqp.queues
            assert "foreman.deployment" not in sys.modules

            runtime = ModuleType("foreman.deployment")
            runtime.supervisor = Mock()
            runtime.supervisor.invoke.return_value = {
                "assignments": [], "subtasks": [], "outcome": SupervisorOutcome("completed"),
            }
            sys.modules[runtime.__name__] = runtime

            payload = app.tasks[RUN_TASK].apply(args=("Review the notes.",), throw=True).result
            assert payload["outcome"]["status"] == "completed"
            assert runtime.supervisor.invoke.call_args.args == ({"task": "Review the notes."},)
        """)
        subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            check=True,
            timeout=30,
        )

    def test_serializes_the_plan_and_pending_approval_transcript(self):
        pending = {
            "name": "publish_draft",
            "args": {"draft": "Example"},
            "id": "draft-1",
            "type": "tool_call",
        }
        transcript = [HumanMessage("Publish the draft."), AIMessage(content="", tool_calls=[pending])]
        assignment = {"worker": "editor", "task": "Publish the draft."}
        supervisor = Mock(spec=Runnable)
        supervisor.invoke.return_value = SupervisorResult(
            assignments=[assignment, {"worker": "reviewer", "task": "Review the notes."}],
            outcome=SupervisorOutcome("approval_required", 0.9, "Editor requested approval."),
            subtasks=[{
                **assignment,
                "result": {
                    "outcome": WorkerOutcome("approval_required", pending_tool_calls=(pending,)),
                    "messages": transcript,
                },
            }],
        )
        app = task_queue(supervisor)

        payload = app.tasks[RUN_TASK].apply(args=("Publish and review.",), throw=True).result
        restored = json.loads(json.dumps(payload))

        supervisor.invoke.assert_called_once_with({"task": "Publish and review."})
        self.assertEqual(restored["outcome"]["status"], "approval_required")
        self.assertEqual(restored["assignments"], supervisor.invoke.return_value["assignments"])
        worker = restored["subtasks"][0]["result"]
        self.assertEqual(worker["outcome"]["pending_tool_calls"], [pending])
        self.assertEqual(messages_from_dict(worker["messages"]), transcript)

    def test_registers_the_task_only_on_its_worker_app(self):
        first, second = Mock(spec=Runnable), Mock(spec=Runnable)
        first.invoke.return_value = SupervisorResult(
            assignments=[], subtasks=[], outcome=SupervisorOutcome("escalation_required", reason="First worker")
        )
        second.invoke.return_value = SupervisorResult(
            assignments=[], subtasks=[], outcome=SupervisorOutcome("escalation_required", reason="Second worker")
        )
        first_app, second_app, producer = task_queue(first), task_queue(second), task_queue()

        self.assertNotIn(RUN_TASK, producer.tasks)
        self.assertEqual(first_app.tasks[RUN_TASK].apply(args=("First task",)).result["outcome"]["reason"], "First worker")
        self.assertEqual(second_app.tasks[RUN_TASK].apply(args=("Second task",)).result["outcome"]["reason"], "Second worker")
        first.invoke.assert_called_once_with({"task": "First task"})
        second.invoke.assert_called_once_with({"task": "Second task"})

    def test_persists_both_kinds_of_handoff_when_database_is_configured(self):
        database_url = "postgresql://foreman@127.0.0.1:5432/foreman"
        task_id = uuid4()
        approval_id = uuid5(task_id, "foreman.initial_approval")
        prompt = "Review the notes."
        supervisor = Mock(spec=Runnable)
        task = task_queue(supervisor, database_url=database_url).tasks[RUN_TASK]

        for status in ("approval_required", "escalation_required"):
            with self.subTest(status=status), patch("foreman.queue.escalate_to_human", return_value=approval_id) as save:
                supervisor.invoke.return_value = SupervisorResult(
                    assignments=[], subtasks=[], outcome=SupervisorOutcome(status, reason="Human review needed.")
                )
                payload = task.apply(args=(prompt,), task_id=str(task_id), throw=True).result

                save.assert_called_once_with(
                    database_url,
                    task_id=task_id,
                    approval_id=approval_id,
                    prompt=prompt,
                    result={"assignments": [], "subtasks": [], "outcome": payload["outcome"]},
                )
                self.assertEqual(payload["approval_id"], str(approval_id))

    def test_completed_task_skips_approval_storage(self):
        supervisor = Mock(spec=Runnable)
        supervisor.invoke.return_value = SupervisorResult(
            assignments=[], subtasks=[], outcome=SupervisorOutcome("completed")
        )
        task = task_queue(supervisor, database_url="postgresql://localhost/foreman").tasks[RUN_TASK]

        with patch("foreman.queue.escalate_to_human") as save:
            result = task.apply(args=("Review the notes.",), throw=True).result

        self.assertEqual(result["outcome"]["status"], "completed")
        self.assertNotIn("approval_id", result)
        save.assert_not_called()

    def test_browser_task_claims_the_row_and_persists_completion(self):
        database_url = "postgresql://localhost/foreman"
        supervisor = Mock(spec=Runnable)
        supervisor.invoke.return_value = SupervisorResult(
            assignments=[], subtasks=[], outcome=SupervisorOutcome("completed")
        )
        task = task_queue(supervisor, database_url=database_url).tasks[RUN_TASK]
        task_id = uuid4()
        with (
            patch("foreman.queue._claim_submitted_task", side_effect=[True, False]) as claim,
            patch("foreman.queue._finish_running_task") as finish,
        ):
            first = task.apply(args=("Review.",), kwargs={"submitted": True}, task_id=str(task_id))
            duplicate = task.apply(args=("Review.",), kwargs={"submitted": True}, task_id=str(task_id))
        self.assertTrue(first.successful())
        self.assertEqual(duplicate.state, "IGNORED")
        self.assertEqual(claim.call_count, 2)
        claim.assert_called_with(database_url, task_id, "Review.")
        finish.assert_called_once_with(database_url, task_id, "completed", first.result)
        supervisor.invoke.assert_called_once_with({"task": "Review.", "task_id": task_id})

    def test_database_claim_retries_then_runs_the_supervisor_once(self):
        database_url = "postgresql://localhost/foreman"
        supervisor = Mock(spec=Runnable)
        supervisor.invoke.return_value = SupervisorResult(
            assignments=[], subtasks=[], outcome=SupervisorOutcome("completed"),
        )
        task_id = uuid4()
        task = task_queue(supervisor, database_url=database_url).tasks[RUN_TASK]
        with (
            patch("foreman.queue._claim_submitted_task", side_effect=[
                psycopg.OperationalError("DNS unavailable"),
                psycopg.errors.CannotConnectNow("Restarting"),
                True,
            ]) as claim,
            patch.object(task, "retry", wraps=task.retry) as retry,
            patch("foreman.queue._finish_running_task") as finish,
            patch("foreman.queue._emit_event") as emit,
        ):
            result = task.apply(args=("Review.",), kwargs={"submitted": True}, task_id=str(task_id))

        self.assertTrue(result.successful())
        self.assertEqual(claim.call_args_list, [call(database_url, task_id, "Review.")] * 3)
        self.assertEqual([attempt.kwargs["countdown"] for attempt in retry.call_args_list], [2, 4])
        supervisor.invoke.assert_called_once_with({"task": "Review.", "task_id": task_id})
        finish.assert_called_once_with(database_url, task_id, "completed", result.result)
        self.assertEqual(emit.call_args_list, [call("task.status", status="running"), call("task.status", status="completed")])

    def test_claim_retry_exhaustion_marks_only_a_queued_task_failed(self):
        database_url = "postgresql://localhost/foreman"
        supervisor = Mock(spec=Runnable)
        task_id = uuid4()
        task = task_queue(supervisor, database_url=database_url).tasks[RUN_TASK]
        with (
            patch("foreman.queue._claim_submitted_task", side_effect=psycopg.OperationalError("DNS unavailable")) as claim,
            patch.object(task, "retry", wraps=task.retry) as retry,
            patch("foreman.queue._fail_queued_task", return_value=True) as mark_failed,
            patch("foreman.queue._emit_event") as emit,
        ):
            result = task.apply(args=("Review.",), kwargs={"submitted": True}, task_id=str(task_id))

        self.assertTrue(result.failed())
        self.assertEqual(claim.call_count, 4)
        self.assertEqual([attempt.kwargs["countdown"] for attempt in retry.call_args_list], [2, 4, 8])
        mark_failed.assert_called_once_with(database_url, task_id, "Review.")
        emit.assert_called_once_with("task.status", status="failed")
        supervisor.invoke.assert_not_called()

    def test_failure_write_waits_for_database_recovery_without_rerunning_the_task(self):
        database_url = "postgresql://localhost/foreman"
        supervisor = Mock(spec=Runnable)
        task_id = uuid4()
        worker = task_queue(supervisor, database_url=database_url)
        task = worker.tasks[RUN_TASK]
        recorder = worker.tasks[_RECORD_CLAIM_FAILURE]
        with (
            patch("foreman.queue._claim_submitted_task", side_effect=psycopg.OperationalError("Database unreachable")),
            patch("foreman.queue._fail_queued_task", side_effect=[
                psycopg.OperationalError("Database unreachable"),
                psycopg.OperationalError("Still unreachable"),
                True,
            ]) as mark_failed,
            patch.object(recorder, "apply_async") as schedule,
            patch.object(recorder, "retry", wraps=recorder.retry) as retry_write,
            patch("foreman.queue._emit_event") as emit,
        ):
            failed = task.apply(args=("Review.",), kwargs={"submitted": True}, task_id=str(task_id))
            emit.assert_called_once_with("task.status", status="failed")
            saved = recorder.apply(args=(str(task_id), "Review."))

        self.assertTrue(failed.failed())
        self.assertTrue(saved.successful())
        schedule.assert_called_once_with(args=(str(task_id), "Review."), countdown=5, retry=False)
        self.assertEqual(mark_failed.call_args_list, [call(database_url, task_id, "Review.")] * 3)
        self.assertEqual(retry_write.call_args.kwargs["countdown"], 15)
        self.assertIsNone(recorder.max_retries)
        supervisor.invoke.assert_not_called()

    def test_claim_failure_does_not_replace_a_task_already_claimed_by_another_worker(self):
        database_url = "postgresql://localhost/foreman"
        supervisor = Mock(spec=Runnable)
        task = task_queue(supervisor, database_url=database_url).tasks[RUN_TASK]
        with (
            patch("foreman.queue._claim_submitted_task", side_effect=psycopg.errors.InvalidPassword("Denied")) as claim,
            patch.object(task, "retry") as retry,
            patch("foreman.queue.psycopg.connect") as connect,
            patch("foreman.queue._emit_event") as emit,
        ):
            db = connect.return_value.__enter__.return_value
            db.execute.return_value.rowcount = 0
            task_id = uuid4()
            result = task.apply(args=("Review.",), kwargs={"submitted": True}, task_id=str(task_id))

        self.assertEqual(result.state, "IGNORED")
        claim.assert_called_once()
        retry.assert_not_called()
        self.assertIn("AND prompt = %s AND status = 'queued'", db.execute.call_args.args[0])
        self.assertEqual(db.execute.call_args.args[1], (task_id, "Review."))
        emit.assert_not_called()
        supervisor.invoke.assert_not_called()

    def test_claim_retry_publish_failure_is_a_terminal_failure(self):
        database_url = "postgresql://localhost/foreman"
        supervisor = Mock(spec=Runnable)
        task = task_queue(supervisor, database_url=database_url).tasks[RUN_TASK]
        task_id = uuid4()
        with (
            patch("foreman.queue._claim_submitted_task", side_effect=psycopg.OperationalError("DNS unavailable")),
            patch.object(task, "retry", side_effect=Reject("Broker unavailable")),
            patch("foreman.queue._fail_queued_task", return_value=True) as mark_failed,
            patch("foreman.queue._emit_event") as emit,
        ):
            result = task.apply(args=("Review.",), kwargs={"submitted": True}, task_id=str(task_id))

        self.assertTrue(result.failed())
        mark_failed.assert_called_once_with(database_url, task_id, "Review.")
        emit.assert_called_once_with("task.status", status="failed")
        supervisor.invoke.assert_not_called()

    def test_browser_task_updates_status_if_the_supervisor_fails(self):
        database_url = "postgresql://localhost/foreman"
        supervisor = Mock(spec=Runnable)
        supervisor.invoke.side_effect = RuntimeError("Supervisor failed")
        task = task_queue(supervisor, database_url=database_url).tasks[RUN_TASK]
        task_id = uuid4()
        with (
            patch("foreman.queue._claim_submitted_task", return_value=True),
            patch("foreman.queue._finish_running_task") as finish,
        ):
            result = task.apply(args=("Review.",), kwargs={"submitted": True}, task_id=str(task_id))
        self.assertTrue(result.failed())
        finish.assert_called_once_with(database_url, task_id, "failed", None)

    def test_database_failure_fails_the_queue_job(self):
        supervisor = Mock(spec=Runnable)
        supervisor.invoke.return_value = SupervisorResult(
            assignments=[], subtasks=[], outcome=SupervisorOutcome("escalation_required", reason="Needs review.")
        )
        task = task_queue(supervisor, database_url="postgresql://localhost/foreman").tasks[RUN_TASK]

        with patch("foreman.queue.escalate_to_human", side_effect=RuntimeError("Database unavailable")):
            result = task.apply(args=("Review the notes.",))

        self.assertTrue(result.failed())
        self.assertEqual(str(result.result), "Database unavailable")
        supervisor.invoke.assert_called_once()

    def test_rejects_invalid_task_payloads_before_calling_the_supervisor(self):
        supervisor = Mock(spec=Runnable)
        task = task_queue(supervisor).tasks[RUN_TASK]

        for payload in ("", "  ", {"task": "unexpected"}):
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "nonempty text"):
                task.apply(args=(payload,), throw=True)
        supervisor.invoke.assert_not_called()

    def test_supervisor_errors_propagate_without_retrying_the_job(self):
        supervisor = Mock(spec=Runnable)
        supervisor.invoke.side_effect = RuntimeError("Supervisor failed")
        task = task_queue(supervisor).tasks[RUN_TASK]

        with self.assertRaisesRegex(RuntimeError, "Supervisor failed"):
            task.apply(args=("Review the notes.",), throw=True)

        supervisor.invoke.assert_called_once_with({"task": "Review the notes."})
