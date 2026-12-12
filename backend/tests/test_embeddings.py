import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from foreman.embeddings import EmbeddingUnavailable, memory_embeddings


@patch.dict(os.environ, {
    "FOREMAN_EMBEDDING_PROVIDER": "", "FOREMAN_LLM_PROVIDER": "", "GROQ_API_KEY": "",
    "FASTEMBED_MODEL": "", "FASTEMBED_CACHE_PATH": "", "OLLAMA_EMBEDDING_MODEL": "",
})
class MemoryEmbeddingsTests(unittest.TestCase):
    def test_local_default_keeps_existing_ollama_model_identity(self):
        embeddings = memory_embeddings(timeout=15.0)

        self.assertEqual(embeddings.model, "all-minilm")
        self.assertEqual(embeddings.client_kwargs["timeout"], 15.0)

    @patch.dict(os.environ, {"FOREMAN_LLM_PROVIDER": "groq", "FASTEMBED_CACHE_PATH": "embedding-cache"})
    def test_groq_config_uses_separate_cpu_embeddings(self):
        document_vector = Mock()
        document_vector.tolist.return_value = [0.2, 0.8]
        query_vector = Mock()
        query_vector.tolist.return_value = [0.1, 0.9]
        constructor = Mock()
        encoder = constructor.return_value
        encoder.passage_embed.return_value = [document_vector]
        encoder.query_embed.return_value = [query_vector]
        with patch.dict(sys.modules, {"fastembed": SimpleNamespace(TextEmbedding=constructor)}):
            embeddings = memory_embeddings()

        constructor.assert_not_called()
        self.assertEqual(embeddings.model, "fastembed:BAAI/bge-small-en-v1.5")
        self.assertEqual(embeddings.embed_documents(["A memory"]), [[0.2, 0.8]])
        self.assertEqual(embeddings.embed_query("Search text"), [0.1, 0.9])
        constructor.assert_called_once_with(
            model_name="BAAI/bge-small-en-v1.5", cache_dir="embedding-cache", threads=1,
        )
        encoder.passage_embed.assert_called_once_with(["A memory"])
        encoder.query_embed.assert_called_once_with("Search text")

    @patch.dict(os.environ, {"FOREMAN_EMBEDDING_PROVIDER": "fastembed"})
    def test_cpu_embedding_failure_matches_memory_api_contract(self):
        constructor = Mock(side_effect=OSError("Model cache unavailable"))
        with patch.dict(sys.modules, {"fastembed": SimpleNamespace(TextEmbedding=constructor)}):
            embeddings = memory_embeddings()

        with self.assertRaises(EmbeddingUnavailable):
            embeddings.embed_query("Search text")
