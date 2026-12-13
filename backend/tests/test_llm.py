import json
import os
import unittest
from functools import partial
from unittest.mock import patch

import httpx
from langchain_core.tools import tool
from langchain_groq import ChatGroq
from langchain_ollama import ChatOllama

from foreman.llm import llm_client
from foreman.supervisor import WorkerSpec, supervisor_route
from foreman.tools import ToolSpec, tool_registry
from foreman.worker import worker_agent


@patch.dict(os.environ, {
    "OLLAMA_BASE_URL": "", "OLLAMA_MODEL": "", "LANGSMITH_TRACING": "false",
    "FOREMAN_LLM_PROVIDER": "", "GROQ_API_KEY": "", "GROQ_MODEL": "", "GROQ_API_BASE": "",
})
class LlmClientTests(unittest.IsolatedAsyncioTestCase):
    def test_defaults_to_local_gpt_oss(self):
        client = llm_client()

        self.assertIsInstance(client, ChatOllama)
        self.assertEqual(client.base_url, "http://127.0.0.1:11434")
        self.assertEqual(client.model, "gpt-oss:20b")
        self.assertEqual(client.client_kwargs["timeout"], 120.0)

    @patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://127.0.0.1:12345", "OLLAMA_MODEL": "qwen3:4b"})
    def test_reads_environment_and_prefers_explicit_settings(self):
        configured = llm_client()
        overridden = llm_client(base_url="http://ollama:11434", model="gpt-oss:20b", timeout=45)

        self.assertEqual(configured.base_url, "http://127.0.0.1:12345")
        self.assertEqual(configured.model, "qwen3:4b")
        self.assertEqual(overridden.base_url, "http://ollama:11434")
        self.assertEqual(overridden.model, "gpt-oss:20b")
        self.assertEqual(overridden.client_kwargs["timeout"], 45)

    def test_rejects_invalid_timeouts(self):
        for timeout in (0, -1, float("inf"), float("nan")):
            with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "positive finite"):
                llm_client(timeout=timeout)

    def test_groq_requires_a_key(self):
        with self.assertRaisesRegex(ValueError, "GROQ_API_KEY"):
            llm_client(provider="groq")

    @patch.dict(os.environ, {"GROQ_API_KEY": "test-only"})
    def test_groq_defaults_when_key_is_configured(self):
        self.assertIsInstance(llm_client(), ChatGroq)
        self.assertEqual(llm_client().model_name, "openai/gpt-oss-20b")
        self.assertIsInstance(llm_client(provider="ollama"), ChatOllama)

    @patch.dict(os.environ, {"GROQ_API_KEY": "test-only", "FOREMAN_LLM_PROVIDER": "groq"})
    def test_groq_routes_to_worker_and_preserves_approval_gate(self):
        @tool
        def read_status(task_id: str) -> str:
            """Read the status of a task."""
            self.fail(f"A tool executed before approval for task {task_id}.")

        calls = []

        def respond(request):
            self.assertEqual(str(request.url), "https://api.groq.com/openai/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer test-only")
            self.assertEqual(request.extensions["timeout"]["read"], 45)
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "openai/gpt-oss-20b")
            self.assertEqual(payload["reasoning_effort"], "low")
            self.assertIs(payload["include_reasoning"], False)
            message = {"role": "assistant"}
            if not calls:
                self.assertNotIn("tools", payload)
                self.assertNotIn("tool_choice", payload)
                response_format = payload["response_format"]
                self.assertEqual(response_format["type"], "json_schema")
                self.assertIs(response_format["json_schema"]["strict"], True)
                calls.append("routing")
                finish_reason = "stop"
                message["content"] = json.dumps({
                    "assignments": [{"worker": "status_reader", "task": "Read task 42."}],
                    "confidence": 0.99,
                    "reason": "",
                })
            else:
                self.assertNotIn("response_format", payload)
                [registered_tool] = payload["tools"]
                name = registered_tool["function"]["name"]
                calls.append(name)
                finish_reason = "tool_calls"
                message["tool_calls"] = [{"id": "call_1", "type": "function", "function": {
                    "name": name, "arguments": json.dumps({"task_id": "42"}),
                }}]
            return httpx.Response(200, json={
                "id": "mock-completion",
                "object": "chat.completion",
                "model": payload["model"],
                "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
            })

        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            with patch("foreman.llm.ChatGroq", new=partial(ChatGroq, http_client=transport)):
                model = llm_client(timeout=45)
            worker = worker_agent(model, tool_registry([ToolSpec(read_status)]))
            supervisor = supervisor_route(model, {"status_reader": WorkerSpec(worker, "Reads task statuses.")})
            result = supervisor.invoke({"task": "Check task 42."})

        self.assertEqual(calls, ["routing", "read_status"])
        self.assertEqual(result["outcome"].status, "approval_required")

    def test_streams_text_from_ollamas_chat_endpoint(self):
        def respond(request):
            self.assertEqual(str(request.url), "http://127.0.0.1:11434/api/chat")
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.extensions["timeout"]["read"], 45)
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "gpt-oss:20b")
            self.assertEqual(payload["messages"][0]["content"], "Say hello.")
            self.assertTrue(payload["stream"])
            chunks = [
                {"message": {"role": "assistant", "content": "Hel"}, "done": False},
                {"message": {"role": "assistant", "content": "lo"}, "done": True},
            ]
            return httpx.Response(200, text="\n".join(json.dumps(chunk) for chunk in chunks))

        construct = partial(ChatOllama, sync_client_kwargs={"transport": httpx.MockTransport(respond)})
        with patch("foreman.llm.ChatOllama", new=construct):
            client = llm_client(timeout=45)

        self.assertEqual([chunk.text for chunk in client.stream("Say hello.") if chunk.text], ["Hel", "lo"])

    async def test_async_invocation_preserves_tool_calls(self):
        def read_status(task_id: str) -> str:
            """Read the status of a task."""
            self.fail(f"The chat client executed a tool for {task_id}.")

        def respond(request):
            payload = json.loads(request.content)
            self.assertEqual(request.url.path, "/api/chat")
            self.assertEqual(payload["tools"][0]["function"]["name"], "read_status")
            response = {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "read_status", "arguments": {"task_id": "42"}}}],
                },
                "done": True,
            }
            return httpx.Response(200, text=json.dumps(response) + "\n")

        construct = partial(ChatOllama, async_client_kwargs={"transport": httpx.MockTransport(respond)})
        with patch("foreman.llm.ChatOllama", new=construct):
            client = llm_client()

        message = await client.bind_tools([read_status]).ainvoke("Check task 42.")
        [tool_call] = message.tool_calls
        self.assertEqual(tool_call["name"], "read_status")
        self.assertEqual(tool_call["args"], {"task_id": "42"})
