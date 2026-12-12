"""Embedding providers shared by agent memory and the Memory Explorer."""

import os
from functools import cached_property
from typing import Protocol

from langchain_ollama import OllamaEmbeddings

from foreman.llm import _chat_provider


class MemoryEmbeddings(Protocol):
    model: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class EmbeddingUnavailable(RuntimeError):
    """The embedding provider could not generate vectors."""


class _FastEmbedMemory:
    def __init__(self, model_name: str, cache_dir: str | None) -> None:
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise RuntimeError("Install Foreman's aws extra to use FastEmbed.") from exc
        self._model_name = model_name
        self._cache_dir = cache_dir
        self._encoder_type = TextEmbedding
        self.model = f"fastembed:{model_name}"

    @cached_property
    def _encoder(self):
        return self._encoder_type(model_name=self._model_name, cache_dir=self._cache_dir, threads=1)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        try:
            return [vector.tolist() for vector in self._encoder.passage_embed(texts)]
        except (OSError, RuntimeError, ValueError) as exc:
            raise EmbeddingUnavailable("FastEmbed could not embed the documents.") from exc

    def embed_query(self, text: str) -> list[float]:
        try:
            return next(iter(self._encoder.query_embed(text))).tolist()
        except (OSError, RuntimeError, ValueError, StopIteration) as exc:
            raise EmbeddingUnavailable("FastEmbed could not embed the query.") from exc


def memory_embeddings(*, timeout: float = 30.0) -> MemoryEmbeddings:
    """Configure the embedding provider without downloading model weights."""
    provider = os.getenv("FOREMAN_EMBEDDING_PROVIDER") or ("fastembed" if _chat_provider() == "groq" else "ollama")
    if provider == "fastembed":
        return _FastEmbedMemory(
            os.getenv("FASTEMBED_MODEL") or "BAAI/bge-small-en-v1.5",
            os.getenv("FASTEMBED_CACHE_PATH") or None,
        )
    if provider != "ollama":
        raise ValueError("FOREMAN_EMBEDDING_PROVIDER must be 'fastembed' or 'ollama'.")
    return OllamaEmbeddings(
        base_url=os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434",
        model=os.getenv("OLLAMA_EMBEDDING_MODEL") or "all-minilm",
        client_kwargs={"timeout": timeout},
    )
