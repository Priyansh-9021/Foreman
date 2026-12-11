import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

from psycopg.types.json import Jsonb

from foreman.memory import MemoryCursor, MemoryMatch, SaveMemory, SearchMemories, memory_store


class MemoryStoreTests(unittest.TestCase):
    database_url = "postgresql://foreman@127.0.0.1:5432/foreman"

    def setUp(self):
        connect_patch = patch("foreman.memory.psycopg.connect", autospec=True)
        self.connect = connect_patch.start()
        self.addCleanup(connect_patch.stop)
        self.connection = self.connect.return_value.__enter__.return_value
        self.cursor = self.connection.cursor.return_value.__enter__.return_value

    def test_saves_text_and_metadata_with_a_stable_id(self):
        request = SaveMemory("Remember this.", metadata={"source": "worker"})

        self.assertEqual(memory_store(self.database_url, request), request.memory_id)

        self.connect.assert_called_once_with(self.database_url)
        statement, params = self.connection.execute.call_args.args
        self.assertIn("ON CONFLICT (id) DO NOTHING", statement)
        saved_id, task_id, content, metadata, embedding, model = params
        self.assertEqual((saved_id, task_id, content), (request.memory_id, None, request.content))
        self.assertIsInstance(metadata, Jsonb)
        self.assertEqual(metadata.obj, request.metadata)
        self.assertEqual((embedding, model), (None, None))
        self.connect.return_value.__exit__.assert_called_once_with(None, None, None)

    def test_saves_task_embedding_and_its_model(self):
        request = SaveMemory("Remember this.", task_id=uuid4(), embedding=(1, 0.5), embedding_model="test")

        memory_store(self.database_url, request)

        _, params = self.connection.execute.call_args.args
        self.assertEqual(params[1], request.task_id)
        self.assertEqual(params[-2:], ([1.0, 0.5], "test"))
        self.assertTrue(all(isinstance(value, float) for value in params[-2]))

    def test_lists_recent_shared_memories(self):
        row = MemoryMatch(uuid4(), None, "Shared", {}, None, datetime.now(timezone.utc), None)
        self.cursor.execute.return_value.fetchall.return_value = [row]

        result = memory_store(self.database_url, SearchMemories(limit=3))

        self.assertEqual(result, [row])
        self.connection.execute.assert_not_called()
        statement, params = self.cursor.execute.call_args.args
        self.assertIn("task_id IS NULL AND %s::uuid IS NULL", statement)
        self.assertIn("ORDER BY created_at DESC, id", statement)
        self.assertEqual(params, (None, None, None, None, None, None, 3))

    def test_recent_cursor_preserves_the_database_order_when_timestamps_tie(self):
        task_id = uuid4()
        cursor = MemoryCursor(datetime.now(timezone.utc), uuid4())
        self.cursor.execute.return_value.fetchall.return_value = []

        memory_store(self.database_url, SearchMemories(task_id=task_id, limit=3, before=cursor))

        statement, params = self.cursor.execute.call_args.args
        self.assertIn("created_at < %s OR (created_at = %s AND id > %s)", statement)
        self.assertEqual(params, (task_id, task_id, cursor.created_at, cursor.created_at, cursor.created_at, cursor.id, 3))

    def test_searches_task_vectors_by_model_and_dimension_in_the_extension_schema(self):
        request = SearchMemories(task_id=uuid4(), embedding=[1, 0], embedding_model="test", limit=2)
        self.connection.execute.return_value.fetchone.return_value = ("vector extensions",)
        self.cursor.execute.return_value.fetchall.return_value = []

        self.assertEqual(memory_store(self.database_url, request), [])

        statement, params = self.cursor.execute.call_args.args
        query = statement.as_string()
        self.assertIn('CASE WHEN "vector extensions"."vector_dims"(embedding) = %s', query)
        self.assertIn('OPERATOR("vector extensions".<->)', query)
        self.assertIn('::"vector extensions"."vector"', query)
        self.assertIn("embedding_model = %s", query)
        self.assertIn("ORDER BY distance, created_at DESC, id", query)
        self.assertEqual(params, (2, [1.0, 0.0], request.task_id, request.task_id, "test", 2))

    def test_rejects_invalid_requests_before_connecting(self):
        invalid_requests = (
            SaveMemory("missing model", embedding=[1]),
            SaveMemory("blank model", embedding=[1], embedding_model=" "),
            SearchMemories(embedding_model="test"),
            SearchMemories(embedding=[], embedding_model="test"),
            SearchMemories(embedding=[float("nan")], embedding_model="test"),
            SearchMemories(
                embedding=[1], embedding_model="test", before=MemoryCursor(datetime.now(timezone.utc), uuid4())
            ),
            SearchMemories(limit=0),
            SearchMemories(limit=True),
        )

        for request in invalid_requests:
            with self.subTest(request=request), self.assertRaises(ValueError):
                memory_store(self.database_url, request)
        self.connect.assert_not_called()
