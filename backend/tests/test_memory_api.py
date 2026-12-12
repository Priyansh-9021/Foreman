import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_ollama import OllamaEmbeddings
from ollama import ResponseError

from foreman.api import create_app
from foreman.memory import MemoryCursor, MemoryMatch, SearchMemories


class MemoryApiTests(unittest.TestCase):
    database_url = "postgresql://foreman@localhost/foreman"

    def setUp(self):
        self.embeddings = Mock(spec=OllamaEmbeddings)
        self.embeddings.model = "test-embedding"
        self.embeddings.embed_query.return_value = [0.4, 0.8]
        self.client = TestClient(
            create_app(database_url=self.database_url, memory_embeddings=self.embeddings),
            base_url="http://localhost", client=("127.0.0.1", 50000),
        )
        store_patch = patch("foreman.memory_api.memory_store", autospec=True)
        self.store = store_patch.start()
        self.addCleanup(store_patch.stop)
        self.store.return_value = []
        self.timestamp = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)

    def test_browses_shared_memories_without_ollama_and_returns_a_continuation(self):
        first, second = uuid4(), uuid4()
        self.store.return_value = [
            MemoryMatch(first, None, "Newest", {"tags": ["note", 1]}, None, self.timestamp, None),
            MemoryMatch(second, None, "Older", ["tag"], "test-embedding", self.timestamp, None),
        ]

        response = self.client.get("/memories", params={"limit": 1})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json(), {
            "items": [{
                "id": str(first), "content": "Newest", "metadata": {"tags": ["note", 1]},
                "embedding_model": None, "created_at": "2026-12-11T12:00:00Z", "distance": None,
            }],
            "next_cursor": {"created_at": "2026-12-11T12:00:00Z", "id": str(first)},
            "embedding_model": None,
        })
        self.store.assert_called_once_with(self.database_url, SearchMemories(limit=2))
        self.embeddings.embed_query.assert_not_called()

    def test_passes_the_task_scope_and_cursor_to_the_store(self):
        task, previous = uuid4(), uuid4()
        response = self.client.get("/memories", params={
            "task_id": str(task), "before_created_at": self.timestamp.isoformat(), "before_id": str(previous),
        })

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["next_cursor"])
        self.store.assert_called_once_with(
            self.database_url, SearchMemories(task_id=task, limit=21, before=MemoryCursor(self.timestamp, previous))
        )

    def test_rejects_invalid_cursor_and_page_size_before_using_the_store(self):
        for params in (
            {"limit": 0}, {"limit": 51}, {"before_id": str(uuid4())},
            {"before_id": str(uuid4()), "before_created_at": "2026-12-11T12:00:00"},
        ):
            with self.subTest(params=params):
                self.assertEqual(self.client.get("/memories", params=params).status_code, 422)
        self.store.assert_not_called()

    def test_embeds_a_query_and_returns_the_existing_store_ranking(self):
        task_id = uuid4()
        self.store.return_value = [
            MemoryMatch(uuid4(), task_id, "Most relevant", None, "test-embedding", self.timestamp, 0.12),
            MemoryMatch(uuid4(), task_id, "Less relevant", ["tag"], "test-embedding", self.timestamp, 0.37),
        ]
        response = self.client.post("/memories/search", json={
            "query": "  shipping a draft ", "task_id": str(task_id), "limit": 2,
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        page = response.json()
        self.assertEqual(page["embedding_model"], "test-embedding")
        self.assertIsNone(page["next_cursor"])
        self.assertEqual([item["distance"] for item in page["items"]], [0.12, 0.37])
        self.assertEqual([item["content"] for item in page["items"]], ["Most relevant", "Less relevant"])
        self.embeddings.embed_query.assert_called_once_with("shipping a draft")
        self.store.assert_called_once_with(self.database_url, SearchMemories(
            task_id=task_id, embedding=[0.4, 0.8], embedding_model="test-embedding", limit=2,
        ))

    def test_rejects_invalid_search_input_before_embedding(self):
        for body in ({"query": "  "}, {"query": "a" * 1001}, {"query": "draft", "limit": 51}):
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/memories/search", json=body).status_code, 422)
        self.embeddings.embed_query.assert_not_called()
        self.store.assert_not_called()

    def test_embedding_failure_does_not_fall_back_to_recent_memories(self):
        self.embeddings.embed_query.side_effect = ResponseError("missing model", 404)
        response = self.client.post("/memories/search", json={"query": "draft"})

        self.assertEqual(response.status_code, 503)
        self.assertIn("test-embedding", response.json()["detail"])
        self.store.assert_not_called()

    def test_invalid_provider_vector_is_rejected(self):
        self.embeddings.embed_query.return_value = [float("nan")]
        self.assertEqual(self.client.post("/memories/search", json={"query": "draft"}).status_code, 503)
        self.store.assert_not_called()

    def test_missing_database_configuration_skips_memory_and_embeddings(self):
        client = TestClient(create_app(), base_url="http://localhost", client=("127.0.0.1", 50000))
        self.assertEqual(client.get("/memories").status_code, 503)
        self.assertEqual(client.post("/memories/search", json={"query": "draft"}).status_code, 503)
        self.store.assert_not_called()
