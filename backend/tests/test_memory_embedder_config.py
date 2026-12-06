"""Tests for memory service embedder + provider-env wiring (tilt_ui-ejz).

OpenRouter exposes /api/v1/embeddings — the previous code's failure was a
missing provider prefix on the embedding model id ("text-embedding-3-small"
vs the required "openai/text-embedding-3-small"). mem0's chat side
now uses its OpenAI-compatible provider (no LiteLLM). This module pins both.
"""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from backend.services import memory as mem
from backend.services.llm.config import LLMConfig, LLMProvider
from backend.services.memory import _get_embedder_config, get_memory_config


def _cfg(provider: LLMProvider, api_key: str = "sk-test") -> LLMConfig:
    return LLMConfig(
        enabled=True,
        provider=provider,
        api_key=api_key,
        model="anthropic/claude-sonnet-4",
    )


class TestEmbedderConfig:
    def test_openai_key_in_env_uses_openai_embeddings(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
        cfg = _cfg(LLMProvider.OPENROUTER)
        result = _get_embedder_config(cfg)
        assert result is not None
        assert result["provider"] == "openai"
        assert result["config"]["openai_base_url"] == "https://api.openai.com/v1"
        assert result["config"]["api_key"] == "sk-openai-test"

    def test_openrouter_uses_prefixed_embedding_model(self, monkeypatch):
        """OpenRouter requires the provider prefix on the model id; the
        bare 'text-embedding-3-small' is what caused the 401."""
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cfg = _cfg(LLMProvider.OPENROUTER, api_key="sk-or-test")
        result = _get_embedder_config(cfg)
        assert result is not None
        assert result["config"]["model"] == "openai/text-embedding-3-small"
        assert result["config"]["openai_base_url"] == "https://openrouter.ai/api/v1"
        assert result["config"]["api_key"] == "sk-or-test"

    def test_anthropic_without_openai_key_returns_none(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cfg = _cfg(LLMProvider.ANTHROPIC)
        assert _get_embedder_config(cfg) is None

    def test_get_memory_config_returns_full_config_for_openrouter(
        self, monkeypatch
    ):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cfg = _cfg(LLMProvider.OPENROUTER, api_key="sk-or-test")
        result = get_memory_config(cfg)
        assert result is not None
        assert "embedder" in result
        assert result["embedder"]["config"]["model"] == "openai/text-embedding-3-small"

    def test_get_memory_config_none_when_no_embedder(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cfg = _cfg(LLMProvider.ANTHROPIC)
        assert get_memory_config(cfg) is None


class TestEmbedderKeyResolution:
    """Embedder keys follow api_key_for(): UI key first, then provider env var (tilt_ui-3kn6)."""

    def _no_ui_key(self, provider):
        return LLMConfig(enabled=True, provider=provider, model="m")

    def test_openai_ui_key_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-stale-env")
        result = _get_embedder_config(_cfg(LLMProvider.OPENAI, api_key="sk-ui"))
        assert result["config"]["api_key"] == "sk-ui"

    def test_openai_ui_key_enables_memory_without_env(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        result = _get_embedder_config(_cfg(LLMProvider.OPENAI, api_key="sk-ui"))
        assert result["config"]["api_key"] == "sk-ui"

    def test_openai_env_key_used_when_no_ui_key(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
        result = _get_embedder_config(self._no_ui_key(LLMProvider.OPENAI))
        assert result["config"]["api_key"] == "sk-env"
        assert result["config"]["openai_base_url"] == "https://api.openai.com/v1"

    def test_openrouter_env_key_alone_enables_memory(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")
        result = _get_embedder_config(self._no_ui_key(LLMProvider.OPENROUTER))
        assert result["config"]["api_key"] == "sk-or-env"
        assert result["config"]["model"] == "openai/text-embedding-3-small"
        assert result["config"]["openai_base_url"] == "https://openrouter.ai/api/v1"

    def test_openrouter_ui_key_wins_over_env(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")
        result = _get_embedder_config(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-ui"))
        assert result["config"]["api_key"] == "sk-or-ui"


class TestKeylessAndWhitespace:
    def _clear(self, monkeypatch):
        for v in ("OPENAI_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(v, raising=False)

    def test_keyless_openai_and_openrouter_return_none(self, monkeypatch):
        self._clear(monkeypatch)
        for p in (LLMProvider.OPENAI, LLMProvider.OPENROUTER):
            assert _get_embedder_config(LLMConfig(enabled=True, provider=p, model="m")) is None

    def test_other_provider_with_only_openrouter_env_returns_none(self, monkeypatch):
        self._clear(monkeypatch)
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")
        assert _get_embedder_config(LLMConfig(enabled=True, provider=LLMProvider.GROQ, model="m")) is None

    def test_whitespace_keys(self, monkeypatch):
        self._clear(monkeypatch)
        monkeypatch.setenv("OPENAI_API_KEY", "  sk-env \n")
        # UI key that strips to "" falls back to env
        r = _get_embedder_config(_cfg(LLMProvider.OPENAI, api_key="  \n"))
        assert r["config"]["api_key"] == "sk-env"
        # UI key is stripped
        r = _get_embedder_config(_cfg(LLMProvider.OPENAI, api_key=" sk-ui\n"))
        assert r["config"]["api_key"] == "sk-ui"
        # blank env -> None
        monkeypatch.setenv("OPENAI_API_KEY", "  ")
        assert _get_embedder_config(LLMConfig(enabled=True, provider=LLMProvider.OPENAI, model="m")) is None


class TestGetMemoryCache:
    @pytest.fixture(autouse=True)
    def _reset(self, monkeypatch, tmp_path):
        monkeypatch.setenv("BREWSIGNAL_MEMORY_DIR", str(tmp_path))
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        mem._memory_instance = None
        mem._memory_config_hash = None
        yield
        mem._memory_instance = None
        mem._memory_config_hash = None

    def test_ui_key_change_rebuilds_and_closes_old(self):
        made = []

        def fake(config):
            m = MagicMock()
            made.append(m)
            return m

        with patch("mem0.Memory.from_config", side_effect=fake):
            a = mem.get_memory(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-1"))
            assert mem.get_memory(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-1")) is a  # cached
            b = mem.get_memory(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-2"))
        assert b is not a and len(made) == 2
        a.close.assert_called_once()
        a.vector_store.client.close.assert_called_once()
        a.vector_store.connection_pool.close.assert_called_once()
        assert "sk-or-1" not in mem._memory_config_hash and "sk-or-2" not in mem._memory_config_hash

    def test_unconfigured_clears_cache(self):
        with patch("mem0.Memory.from_config", side_effect=lambda c: MagicMock()):
            assert mem.get_memory(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-1"))
            assert mem.get_memory(LLMConfig(enabled=True, provider=LLMProvider.OPENROUTER, model="m")) is None
        assert mem._memory_instance is None and mem._memory_config_hash is None

    def test_llm_client_pinned_to_config_key_and_base_url(self, monkeypatch):
        # mem0's OpenAILLM would otherwise prefer env OPENROUTER_API_KEY
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")
        with patch("mem0.Memory.from_config", side_effect=lambda c: MagicMock()):
            inst = mem.get_memory(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-ui"))
        assert inst.llm.client.api_key == "sk-or-ui"
        assert str(inst.llm.client.base_url).startswith("https://openrouter.ai/api/v1")

    def test_model_change_updates_cached_instance_without_rebuild(self, monkeypatch):
        # local Ollama: picking another pulled model must reach memory extraction too
        monkeypatch.setenv("OPENAI_API_KEY", "sk-emb")
        made = []

        def fake(config):
            m = MagicMock()
            m.llm.config.model = config["llm"]["config"]["model"]
            made.append(m)
            return m

        def local(model):
            return LLMConfig(enabled=True, provider=LLMProvider.LOCAL, model=model)

        with patch("mem0.Memory.from_config", side_effect=fake):
            a = mem.get_memory(local("qwen2.5:3b"))
            assert a.llm.config.model == "qwen2.5:3b"
            assert mem.get_memory(local("llama3.1:8b")) is a
        assert len(made) == 1
        assert a.llm.config.model == "llama3.1:8b"

    def test_embedder_openai_key_change_rebuilds(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-emb-1")
        with patch("mem0.Memory.from_config", side_effect=lambda c: MagicMock()):
            cfg = _cfg(LLMProvider.OPENROUTER, api_key="sk-or-1")
            a = mem.get_memory(cfg)
            monkeypatch.setenv("OPENAI_API_KEY", "sk-emb-2")
            b = mem.get_memory(cfg)
        assert b is not a
        a.close.assert_called_once()

    def test_openai_default_base_url_is_pinned(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")
        with patch("mem0.Memory.from_config", side_effect=lambda c: MagicMock()):
            inst = mem.get_memory(_cfg(LLMProvider.OPENAI, api_key="sk-oai"))
        assert inst.llm.client.api_key == "sk-oai"
        assert str(inst.llm.client.base_url).startswith("https://api.openai.com/v1")

    def test_whitespace_keys_are_no_keys(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "  \n")
        cfg = LLMConfig(enabled=True, provider=LLMProvider.OPENAI, api_key="   ", model="m")
        assert not cfg.has_any_api_key and not cfg.is_configured()
        from backend.services.llm.model import build_model

        monkeypatch.setenv("OPENAI_API_KEY", "sk-leak")
        groq = LLMConfig(enabled=True, provider=LLMProvider.GROQ, api_key="  ", model="m")
        with pytest.raises(ValueError):
            build_model(groq)  # must not fall back to env OPENAI_API_KEY
        with patch("mem0.Memory.from_config", side_effect=lambda c: MagicMock()):
            assert mem.get_memory(groq) is None

    def test_config_error_leaves_no_stale_instance(self):
        with patch("mem0.Memory.from_config", side_effect=lambda c: MagicMock()):
            a = mem.get_memory(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-1"))
            with patch.object(mem, "get_memory_config", side_effect=RuntimeError("boom")):
                assert mem.get_memory(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-2")) is None
        assert mem._memory_instance is None
        a.close.assert_called_once()

    def _inflight_setup(self):
        events = []
        started, release = threading.Event(), threading.Event()
        a = mem.get_memory(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-1"))

        def slow_add(*args, **kw):
            events.append("add-start")
            started.set()
            release.wait(5)
            events.append("add-end")
            return {"results": []}

        a.add.side_effect = slow_add
        a.close.side_effect = lambda: events.append("close")
        return events, started, release

    async def test_rebuild_waits_for_inflight_operation(self):
        import asyncio

        with patch("mem0.Memory.from_config", side_effect=lambda c: MagicMock()):
            events, started, release = self._inflight_setup()
            t1 = asyncio.create_task(mem.add_memory([{"role": "user", "content": "x"}], "u", _cfg(LLMProvider.OPENROUTER, api_key="sk-or-1")))
            await asyncio.to_thread(started.wait, 5)
            t2 = asyncio.create_task(mem.add_memory([{"role": "user", "content": "y"}], "u", _cfg(LLMProvider.OPENROUTER, api_key="sk-or-2")))
            await asyncio.sleep(0.1)
            assert "close" not in events  # rebuild blocked while the add runs
            release.set()
            await asyncio.gather(t1, t2)
        assert events.index("add-end") < events.index("close")

    async def test_cancelled_request_does_not_free_lock_for_rebuild(self):
        import asyncio

        with patch("mem0.Memory.from_config", side_effect=lambda c: MagicMock()):
            events, started, release = self._inflight_setup()
            t1 = asyncio.create_task(mem.add_memory([{"role": "user", "content": "x"}], "u", _cfg(LLMProvider.OPENROUTER, api_key="sk-or-1")))
            await asyncio.to_thread(started.wait, 5)
            t1.cancel()
            t2 = asyncio.create_task(mem.add_memory([{"role": "user", "content": "y"}], "u", _cfg(LLMProvider.OPENROUTER, api_key="sk-or-2")))
            await asyncio.sleep(0.1)
            assert "close" not in events  # thread still inside add: rebuild must wait
            release.set()
            await t2
        assert events.index("add-end") < events.index("close")

    def test_local_does_not_get_hosted_key(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-emb")
        cfg = LLMConfig(enabled=True, provider=LLMProvider.LOCAL, api_key="sk-hosted", model="q")
        assert mem._get_llm_provider_config(cfg)["config"]["api_key"] == "ollama"

    def test_whitespace_model_falls_back(self):
        cfg = LLMConfig(enabled=True, provider=LLMProvider.HUGGINGFACE, api_key="hf", model="  \n")
        assert mem._get_llm_provider_config(cfg)["config"]["model"] == "meta-llama/Llama-3.1-8B-Instruct"
        local = LLMConfig(enabled=True, provider=LLMProvider.LOCAL, model=" qwen2.5:3b ")
        assert mem._get_llm_provider_config(local)["config"]["model"] == "qwen2.5:3b"

    async def test_run_locked_runs_serially_on_mem0_thread(self):
        import asyncio

        active, peak, names = [0], [0], set()

        def fn(m):
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            names.add(threading.current_thread().name)
            time.sleep(0.05)
            active[0] -= 1

        mem_obj = MagicMock()
        with patch.object(mem, "get_memory", lambda c=None: mem_obj):
            await asyncio.gather(*(mem._run_locked(None, fn) for _ in range(3)))
        assert peak[0] == 1 and len(names) == 1 and next(iter(names)).startswith("mem0")

    def test_model_falls_back_to_provider_default(self):
        cfg = LLMConfig(enabled=True, provider=LLMProvider.HUGGINGFACE, api_key="hf")
        assert mem._get_llm_provider_config(cfg)["config"]["model"] == "meta-llama/Llama-3.1-8B-Instruct"

    def test_pin_failure_closes_new_instance(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-emb")
        inst = MagicMock()
        with patch("mem0.Memory.from_config", return_value=inst), patch.object(mem, "_pin_llm_client", side_effect=RuntimeError("x")):
            assert mem.get_memory(_cfg(LLMProvider.OPENROUTER, api_key="sk-or-1")) is None
        inst.close.assert_called_once()
        assert mem._memory_instance is None

    def test_local_base_url_change_rebuilds(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-emb")

        def local(url):
            return LLMConfig(enabled=True, provider=LLMProvider.LOCAL, model="q", base_url=url)

        with patch("mem0.Memory.from_config", side_effect=lambda c: MagicMock()):
            a = mem.get_memory(local("http://a:11434"))
            b = mem.get_memory(local("http://b:11434"))
        assert b is not a
        a.close.assert_called_once()
