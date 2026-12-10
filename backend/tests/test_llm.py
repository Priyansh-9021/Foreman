import json
import os
import unittest
from functools import partial
from unittest.mock import patch

import httpx
from langchain_ollama import ChatOllama

from foreman.llm import llm_client


@patch.dict(os.environ, {"OLLAMA_BASE_URL": "", "OLLAMA_MODEL": "", "LANGSMITH_TRACING": "false"})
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
