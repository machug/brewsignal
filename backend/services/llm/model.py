"""Pydantic AI models for the configured LLM provider (shared by chat, LLMService and memory)."""

import os
from typing import Optional

from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.openrouter import OpenRouterModel, OpenRouterModelSettings
from pydantic_ai.providers.ollama import OllamaProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openrouter import OpenRouterProvider
from pydantic_ai.settings import ModelSettings

from backend.services.llm.config import DEFAULT_BASE_URLS, DEFAULT_MODELS, ENV_VAR_NAMES, LLMConfig, LLMProvider

# Providers reachable with the openai SDK (already installed with the openrouter extra)
OPENAI_COMPATIBLE_URLS: dict[str, Optional[str]] = {
    "openai": None,
    "deepseek": "https://api.deepseek.com",
    "groq": "https://api.groq.com/openai/v1",
    "google": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "huggingface": "https://router.huggingface.co/v1",
}
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Cheap per-provider models for background work (chat titles, memory fact extraction)
FAST_MODELS = {
    "openrouter": "anthropic/claude-haiku-4.5",
    "openai": "gpt-4o-mini",
    "google": "gemini-1.5-flash",
    "groq": "llama-3.1-8b-instant",
    "deepseek": "deepseek-chat",
    "local": DEFAULT_MODELS[LLMProvider.LOCAL],  # must support tools and be pulled
    "hailo": "qwen2:1.5b",
}


class UnsupportedProvider(Exception):
    def __init__(self, provider: str = ""):
        super().__init__(
            "Anthropic is not supported directly; choose OpenRouter for Claude models"
            if provider == "anthropic"
            else f"Provider '{provider}' is not supported"
        )


def _ollama_v1(base_url: str) -> str:
    base = base_url.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def _ollama_model(name: str, base_url: str) -> Model:
    return OpenAIChatModel(name, provider=OllamaProvider(base_url=_ollama_v1(base_url)))


def model_name(config: LLMConfig) -> str:
    """Bare model id (no routing prefix) for the configured provider."""
    return config.model or DEFAULT_MODELS[LLMProvider(config._provider_str())]


def api_key_for(config: LLMConfig) -> Optional[str]:
    # Strip: a pasted key often carries a trailing newline/space that breaks the auth header
    ui_key = config.api_key.get_secret_value().strip() if config.api_key else ""
    return ui_key or os.environ.get(ENV_VAR_NAMES.get(config._provider_str(), ""), "").strip() or None


def openai_base_url(config: LLMConfig) -> Optional[str]:
    """OpenAI-compatible base URL for the provider, or None when it is plain OpenAI.

    Raises UnsupportedProvider for providers with no OpenAI-compatible endpoint.
    """
    provider = config._provider_str()
    if provider == "openrouter":
        return OPENROUTER_BASE_URL
    if provider in ("local", "hailo"):
        return _ollama_v1(config.base_url or DEFAULT_BASE_URLS[LLMProvider(provider)])
    if provider in OPENAI_COMPATIBLE_URLS:
        return OPENAI_COMPATIBLE_URLS[provider]
    raise UnsupportedProvider(provider)


def build_model(config: LLMConfig, model_name: Optional[str] = None) -> Model:
    """Pydantic AI model for the configured provider."""
    provider = config._provider_str()
    name = model_name or config.model or DEFAULT_MODELS[LLMProvider(provider)]
    key = api_key_for(config)
    if config.requires_api_key and not key:
        # never hand a provider None: it would fall back to env OPENAI_API_KEY and leak it to another host
        raise ValueError(f"No API key configured for provider '{provider}'")
    if provider == "openrouter":
        return OpenRouterModel(name, provider=OpenRouterProvider(api_key=key))
    if provider in ("local", "hailo"):
        return _ollama_model(name, config.base_url or DEFAULT_BASE_URLS[LLMProvider(provider)])
    if provider in OPENAI_COMPATIBLE_URLS:
        return OpenAIChatModel(name, provider=OpenAIProvider(base_url=OPENAI_COMPATIBLE_URLS[provider], api_key=key))
    raise UnsupportedProvider(provider)


def model_settings(config: LLMConfig) -> ModelSettings:
    if config._provider_str() == "openrouter":
        # Reasoning models can spend the whole max_tokens budget thinking after
        # tool results and emit no text: cap reasoning at half (tilt_ui-atvb)
        return OpenRouterModelSettings(
            max_tokens=config.max_tokens,
            temperature=config.temperature,
            # Bounded so a big budget goes to the reply (a recipe save), not thinking (tilt_ui-s1k4)
            openrouter_reasoning={"max_tokens": min(config.max_tokens // 2, 4000)},
            # Every step re-sends the whole chat (~120k tokens on a long clone thread):
            # cache the prefix so steps 2..n and quick follow-ups read it at ~10% price
            # on Anthropic routes; ignored by providers without explicit caching (tilt_ui-mpad).
            # ponytail: per-message memory recall lives in the instructions, so a new user message
            # misses the instruction/message cache (tools still hit); move memories into the
            # user turn if cross-message savings matter.
            openrouter_cache_instructions=True,
            openrouter_cache_tool_definitions=True,
            openrouter_cache_messages=True,
        )
    return ModelSettings(max_tokens=config.max_tokens, temperature=config.temperature)
