"""Chat model configuration for Foreman."""

import os
from math import isfinite

from langchain_core.language_models import BaseChatModel
from langchain_groq import ChatGroq
from langchain_ollama import ChatOllama


_GROQ_GPT_OSS_MODELS = frozenset(("openai/gpt-oss-20b", "openai/gpt-oss-120b"))


def _chat_provider(provider: str | None = None) -> str:
    selected = provider or os.getenv("FOREMAN_LLM_PROVIDER") or ("groq" if os.getenv("GROQ_API_KEY") else "ollama")
    if selected not in ("groq", "ollama"):
        raise ValueError("FOREMAN_LLM_PROVIDER must be 'groq' or 'ollama'.")
    return selected


def llm_client(
    *,
    provider: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    timeout: float = 120.0,
) -> BaseChatModel:
    """Configure the selected chat provider without contacting it."""
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError("The chat timeout must be a positive finite number of seconds.")

    if _chat_provider(provider) == "groq":
        if not os.getenv("GROQ_API_KEY"):
            raise ValueError("Set GROQ_API_KEY to use the Groq chat provider.")
        groq_model = model or os.getenv("GROQ_MODEL") or "openai/gpt-oss-20b"
        options = {}
        if groq_model in _GROQ_GPT_OSS_MODELS:
            options = {"reasoning_effort": "low", "model_kwargs": {"include_reasoning": False}}
        if base_url is not None:
            options["base_url"] = base_url
        return ChatGroq(model=groq_model, timeout=timeout, **options)
    return ChatOllama(
        base_url=base_url or os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434",
        model=model or os.getenv("OLLAMA_MODEL") or "gpt-oss:20b",
        client_kwargs={"timeout": timeout},
        validate_model_on_init=False,
    )
