"""Local Ollama models must support tool calling (tilt_ui-4qa0)."""

import json

import pytest
from sqlalchemy import create_engine, text

from backend.database import _REMOVED_LOCAL_MODELS, _migrate_reset_removed_local_ai_model
from backend.routers import assistant, chat
from backend.services.llm.config import DEFAULT_MODELS, LLMConfig, LLMProvider
from backend.services.llm.model import FAST_MODELS


@pytest.mark.asyncio
async def test_local_model_list_has_only_tool_models():
    ids = {m["id"] for m in (await assistant.get_models("local")).models}
    assert DEFAULT_MODELS[LLMProvider.LOCAL] in ids
    assert not ids & set(_REMOVED_LOCAL_MODELS)


def test_fast_local_model_is_default():
    assert FAST_MODELS["local"] == DEFAULT_MODELS[LLMProvider.LOCAL] == "qwen2.5:3b"
    assert FAST_MODELS["local"] not in _REMOVED_LOCAL_MODELS


def test_memory_extraction_uses_default_local_model_when_none_chosen():
    from backend.services.memory import _get_llm_provider_config

    cfg = _get_llm_provider_config(LLMConfig(enabled=True, provider=LLMProvider.LOCAL, model=None))
    assert cfg["config"]["model"] == "qwen2.5:3b"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,model,expected", [
    (LLMProvider.LOCAL, "llama3.1:8b", "llama3.1:8b"),
    (LLMProvider.LOCAL, None, "qwen2.5:3b"),
    (LLMProvider.LOCAL, "   ", "qwen2.5:3b"),
    (LLMProvider.LOCAL, " llama3.1:8b ", "llama3.1:8b"),
    (LLMProvider.HAILO, "llama3.2:3b", "llama3.2:3b"),
    (LLMProvider.OPENAI, "gpt-4o", chat.FAST_TITLE_MODELS.get("openai") or "gpt-4o"),
])
async def test_title_model(monkeypatch, provider, model, expected):
    seen = []

    async def lite(db):
        return False, None

    async def cfg(db):
        return LLMConfig(enabled=True, provider=provider, model=model, api_key="sk-test")

    def build(config, name):
        seen.append(name)
        raise RuntimeError("stop")  # summarize_title swallows and returns None

    monkeypatch.setattr(chat, "_get_lite_llm_config", lite)
    monkeypatch.setattr(chat, "get_llm_config", cfg)
    monkeypatch.setattr(chat, "build_model", build)
    assert await chat.summarize_title("t") is None
    assert seen == [expected]


def _migrate(rows, runs=2, raw=False):
    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT)"))
        for k, v in rows.items():
            conn.execute(text("INSERT INTO config VALUES (:k, :v)"), {"k": k, "v": v if raw else json.dumps(v)})
        for _ in range(runs):
            _migrate_reset_removed_local_ai_model(conn)
        return {k: v for k, v in conn.execute(text("SELECT key, value FROM config"))}


@pytest.mark.parametrize("old", _REMOVED_LOCAL_MODELS)
def test_migration_resets_removed_model(old):
    assert _migrate({"ai_provider": "local", "ai_model": old})["ai_model"] == '""'


def test_migration_keeps_valid_and_other_provider_models():
    assert _migrate({"ai_provider": "local", "ai_model": "qwen2.5:7b"})["ai_model"] == '"qwen2.5:7b"'
    assert _migrate({"ai_provider": "openai", "ai_model": "phi3:mini"})["ai_model"] == '"phi3:mini"'
    assert _migrate({"ai_provider": "hailo", "ai_model": "gemma2:2b"})["ai_model"] == '"gemma2:2b"'


def test_migration_resets_padded_model_and_survives_bad_provider_json():
    assert _migrate({"ai_provider": "local", "ai_model": " phi3:mini "})["ai_model"] == '""'
    for bad in ("{}", "[]"):
        assert _migrate({"ai_provider": bad, "ai_model": '"phi3:mini"'}, raw=True)["ai_model"] == '""'


def test_init_db_runs_local_model_migration():
    import inspect as pyinspect
    from backend import database
    src = pyinspect.getsource(database.init_db)
    assert src.count("run_sync(_migrate_reset_removed_local_ai_model)") == 2  # local and cloud paths


@pytest.mark.parametrize("provider_row", [{}, {"ai_provider": None}, {"ai_provider": "null"}, {"ai_provider": '""'}, {"ai_provider": "bogus"}])
def test_migration_treats_missing_or_unknown_provider_as_local(provider_row):
    assert _migrate({**provider_row, "ai_model": '"phi3:mini"'}, raw=True)["ai_model"] == '""'


def test_migration_handles_unquoted_values():
    assert _migrate({"ai_provider": "local", "ai_model": "phi3:mini"}, raw=True)["ai_model"] == '""'


def test_migration_without_config_table_is_a_noop():
    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        _migrate_reset_removed_local_ai_model(conn)
