"""Local Ollama model configuration for Foreman."""

import os
from math import isfinite

from langchain_ollama import ChatOllama, OllamaEmbeddings


def _ollama_embeddings(*, timeout: float = 30.0) -> OllamaEmbeddings:
    return OllamaEmbeddings(
        base_url=os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434",
        model=os.getenv("OLLAMA_EMBEDDING_MODEL") or "all-minilm",
        client_kwargs={"timeout": timeout},
    )


def llm_client(
    *,
    base_url: str | None = None,
    model: str | None = None,
    timeout: float = 120.0,
) -> ChatOllama:
    """Configure an Ollama chat model without contacting the server."""
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError("The Ollama timeout must be a positive finite number of seconds.")

    return ChatOllama(
        base_url=base_url or os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434",
        model=model or os.getenv("OLLAMA_MODEL") or "gpt-oss:20b",
        client_kwargs={"timeout": timeout},
        validate_model_on_init=False,
    )
