"""LiteLLM is gone (tilt_ui-i5nw): LLMService, review_recipe and mem0 config work without it importable."""

import sys
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.models import Recipe, RecipeFermentable
from backend.services.llm.config import LLMConfig, LLMProvider
from backend.services.llm.service import LLMService
from backend.services.llm.tools.recipe import review_recipe
from backend.services.memory import get_memory_config

OPENROUTER = LLMConfig(
    enabled=True, provider=LLMProvider.OPENROUTER, api_key="sk-or-test", model="anthropic/claude-sonnet-4", max_tokens=400
)


@pytest.fixture(autouse=True)
def no_litellm(monkeypatch):
    monkeypatch.setitem(sys.modules, "litellm", None)  # import litellm -> ImportError


def _fake_model(seen: list):
    def respond(messages, info: AgentInfo):
        seen.append((messages, info.model_settings))
        return ModelResponse(parts=[TextPart("Fine brew.")])

    return FunctionModel(respond)


@pytest.mark.asyncio
async def test_service_chat_status_and_test_connection():
    seen: list = []
    svc = LLMService(OPENROUTER)
    with patch("backend.services.llm.service.build_model", lambda c: _fake_model(seen)):
        text = await svc.chat(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}], temperature=0.5, max_tokens=123
        )
        result = await svc.test_connection()
    assert text == "Fine brew."
    messages, settings = seen[0]
    assert [type(p).__name__ for p in messages[0].parts] == ["SystemPromptPart", "UserPromptPart"]
    assert settings["max_tokens"] == 123 and settings["temperature"] == 0.5
    assert settings["openrouter_reasoning"] == {"max_tokens": 61}
    assert result["success"] is True and result["response"] == "Fine brew."
    assert svc.get_status()["configured"] is True


@pytest.mark.asyncio
async def test_test_connection_env_only_key(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")
    svc = LLMService(LLMConfig(enabled=True, provider=LLMProvider.OPENROUTER, model="m"))
    with patch("backend.services.llm.service.build_model", lambda c: _fake_model([])):
        assert (await svc.test_connection())["success"] is True


@pytest.mark.asyncio
async def test_test_connection_whitespace_ui_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    svc = LLMService(LLMConfig(enabled=True, provider=LLMProvider.OPENROUTER, model="m", api_key="  \n"))
    r = await svc.test_connection()
    assert r["success"] is False and "API key" in r["error"]


@pytest.mark.asyncio
async def test_review_recipe_without_litellm(test_db):
    recipe = Recipe(name="Plain", type="all-grain", batch_size_liters=20, user_id="u")
    recipe.fermentables.append(RecipeFermentable(name="Pale Malt", amount_kg=4.0))
    test_db.add(recipe)
    await test_db.commit()
    await test_db.refresh(recipe)
    seen: list = []

    async def cfg(db):
        return OPENROUTER

    with patch("backend.routers.assistant.get_llm_config", cfg), patch(
        "backend.services.llm.service.build_model", lambda c: _fake_model(seen)
    ):
        result = await review_recipe(db=test_db, recipe_id=recipe.id, user_id="u")
    assert result["review"] == "Fine brew."
    assert seen[0][1]["temperature"] == 0  # 0 must not fall back to the config default


def test_memory_config_without_litellm(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = get_memory_config(OPENROUTER)
    assert cfg["llm"]["provider"] == "openai"
    assert cfg["llm"]["config"]["openai_base_url"] == "https://openrouter.ai/api/v1"
    assert cfg["llm"]["config"]["api_key"] == "sk-or-test"
    assert cfg["llm"]["config"]["model"] == "anthropic/claude-haiku-4.5"  # fast model, bare id, no litellm prefix
    assert cfg["embedder"]["config"]["openai_base_url"] == "https://openrouter.ai/api/v1"


def test_memory_config_ollama_llm_uses_v1_endpoint(monkeypatch):
    from backend.services.memory import _get_llm_provider_config

    cfg = LLMConfig(enabled=True, provider=LLMProvider.LOCAL, base_url="http://box:11434", model="qwen2:1.5b")
    out = _get_llm_provider_config(cfg)["config"]
    assert out["openai_base_url"] == "http://box:11434/v1" and out["model"] == "qwen2:1.5b"


def test_memory_config_anthropic_disabled():
    cfg = LLMConfig(enabled=True, provider=LLMProvider.ANTHROPIC, api_key="k")
    assert get_memory_config(cfg) is None


def test_reasoning_budget_is_bounded_so_the_reply_keeps_room():
    """tilt_ui-s1k4: a recipe save was cut off because thinking took half the budget."""
    from backend.services.llm.model import model_settings

    cfg = LLMConfig(enabled=True, provider=LLMProvider.OPENROUTER, api_key="k", model="m", max_tokens=16000)
    assert model_settings(cfg)["openrouter_reasoning"] == {"max_tokens": 4000}
    assert LLMConfig(max_tokens=50000).max_tokens == 32000


def test_config_api_accepts_the_larger_budget():
    from backend.models import ConfigUpdate

    assert ConfigUpdate(ai_max_tokens=16000).ai_max_tokens == 16000
    with pytest.raises(ValueError):
        ConfigUpdate(ai_max_tokens=40000)


def test_openrouter_prompt_caching_is_on():
    """tilt_ui-mpad: no cache_read_tokens on a 127k-token thread, ~US$0.27 per step."""
    from backend.services.llm.model import model_settings

    cfg = LLMConfig(enabled=True, provider=LLMProvider.OPENROUTER, api_key="k", model="anthropic/claude-sonnet-5.5")
    s = model_settings(cfg)
    assert s["openrouter_cache_instructions"] and s["openrouter_cache_tool_definitions"] and s["openrouter_cache_messages"]


@pytest.mark.asyncio
async def test_anthropic_not_offered_and_clear_error():
    from backend.routers.assistant import get_providers

    assert "anthropic" not in [p["id"] for p in await get_providers()]
    result = await LLMService(LLMConfig(enabled=True, provider=LLMProvider.ANTHROPIC, api_key="k")).test_connection()
    assert "choose OpenRouter" in result["error"]


def test_migration_resets_anthropic_provider_and_is_idempotent():
    import json

    from sqlalchemy import create_engine, text

    from backend.database import _migrate_reset_anthropic_provider

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT)"))
        for k, v in {"ai_provider": "anthropic", "ai_model": "claude-sonnet-4-5", "ai_api_key": "sk-ant-x"}.items():
            conn.execute(text("INSERT INTO config VALUES (:k, :v)"), {"k": k, "v": json.dumps(v)})
        for _ in range(2):
            _migrate_reset_anthropic_provider(conn)
            got = {k: json.loads(v) for k, v in conn.execute(text("SELECT key, value FROM config"))}
            assert got == {"ai_provider": "openrouter", "ai_model": "", "ai_api_key": ""}


@pytest.mark.asyncio
async def test_patch_config_rejects_anthropic(client):
    r = await client.patch("/api/config", json={"ai_provider": "anthropic"})
    assert r.status_code == 422
    assert "OpenRouter" in r.text


@pytest.mark.asyncio
async def test_anthropic_env_key_still_gets_openrouter_message(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    result = await LLMService(LLMConfig(enabled=True, provider=LLMProvider.ANTHROPIC)).test_connection()
    assert "choose OpenRouter" in result["error"]


@pytest.mark.asyncio
async def test_models_endpoint_rejects_anthropic():
    from fastapi import HTTPException

    from backend.routers.assistant import get_models

    with pytest.raises(HTTPException) as exc:
        await get_models("anthropic")
    assert exc.value.status_code == 400


def test_unsupported_provider_message():
    from backend.services.llm.model import UnsupportedProvider

    assert str(UnsupportedProvider("other")) == "Provider 'other' is not supported"


@pytest.mark.asyncio
async def test_connection_supported_provider_with_env_key_only(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
    svc = LLMService(LLMConfig(enabled=True, provider=LLMProvider.OPENAI))

    async def fake_chat(*a, **k):
        return "hi"

    monkeypatch.setattr(svc, "chat", fake_chat)
    assert (await svc.test_connection())["success"] is True


def _migrate(rows: dict, raw: bool = False):
    import json

    from sqlalchemy import create_engine, text

    from backend.database import _migrate_reset_anthropic_provider

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT)"))
        for k, v in rows.items():
            conn.execute(text("INSERT INTO config VALUES (:k, :v)"), {"k": k, "v": v if raw else json.dumps(v)})
        _migrate_reset_anthropic_provider(conn)
        return {k: v for k, v in conn.execute(text("SELECT key, value FROM config"))}


def test_migration_inserts_missing_model_and_key_rows():
    assert _migrate({"ai_provider": "anthropic"}) == {
        "ai_provider": '"openrouter"', "ai_model": '""', "ai_api_key": '""'
    }


def test_migration_keeps_other_providers():
    rows = {"ai_provider": "openai", "ai_model": "gpt-4o", "ai_api_key": "sk-x"}
    got = _migrate(rows)
    assert got == {k: f'"{v}"' for k, v in rows.items()}


def test_migration_without_config_table():
    from sqlalchemy import create_engine

    from backend.database import _migrate_reset_anthropic_provider

    with create_engine("sqlite://").begin() as conn:
        _migrate_reset_anthropic_provider(conn)  # no raise


def test_migration_unquoted_and_invalid_json_values():
    assert _migrate({"ai_provider": "anthropic"}, raw=True)["ai_provider"] == '"openrouter"'
    assert _migrate({"ai_provider": "{not json"}, raw=True) == {"ai_provider": "{not json"}


async def _set_provider(db, provider, enabled=True, key="sk-ant-x"):
    import json

    from backend.models import Config

    for k, v in {"ai_enabled": enabled, "ai_provider": provider, "ai_api_key": key}.items():
        db.add(Config(key=k, value=json.dumps(v)))
    await db.commit()


@pytest.mark.asyncio
async def test_post_chat_anthropic_is_400_openrouter_hint(client, test_db):
    await _set_provider(test_db, "anthropic")
    r = await client.post("/api/chat", json={"id": "t1", "message": {"id": "m", "role": "user", "parts": []}})
    assert r.status_code == 400
    assert "choose OpenRouter" in r.text


@pytest.mark.asyncio
async def test_assistant_chat_and_review_are_400_for_anthropic(client, test_db):
    await _set_provider(test_db, "anthropic")
    r = await client.post("/api/assistant/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 400 and "choose OpenRouter" in r.text
    review = {
        "name": "x", "style": "American IPA", "og": 1.06, "fg": 1.01, "abv": 6.5, "ibu": 60, "color_srm": 6,
        "fermentables": [], "hops": [],
    }
    r = await client.post("/api/assistant/review-recipe", json=review)
    assert r.status_code == 400 and "choose OpenRouter" in r.text


@pytest.mark.asyncio
async def test_assistant_status_not_configured_for_anthropic(client, test_db):
    await _set_provider(test_db, "anthropic")
    r = await client.get("/api/assistant/status")
    assert r.status_code == 200 and r.json()["configured"] is False


def test_migration_sql_null_provider_value():
    from sqlalchemy import create_engine, text

    from backend.database import _migrate_reset_anthropic_provider

    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT)"))
        conn.execute(text("INSERT INTO config VALUES ('ai_provider', NULL)"))
        _migrate_reset_anthropic_provider(conn)
        assert conn.execute(text("SELECT value FROM config")).scalar() is None


@pytest.mark.asyncio
async def test_anthropic_without_key_is_unsupported_not_unconfigured(client, test_db, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    await _set_provider(test_db, "anthropic", key="")
    r = await client.post("/api/chat", json={"id": "t1", "message": {"id": "m", "role": "user", "parts": []}})
    assert r.status_code == 400 and "choose OpenRouter" in r.text


@pytest.mark.asyncio
async def test_disabled_anthropic_is_not_configured(client, test_db):
    await _set_provider(test_db, "anthropic", enabled=False)
    r = await client.post("/api/chat", json={"id": "t1", "message": {"id": "m", "role": "user", "parts": []}})
    assert r.status_code == 400 and "not configured" in r.text


@pytest.mark.asyncio
async def test_keyless_openrouter_skips_model_lookup(test_db, monkeypatch):
    from backend.routers import assistant

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    async def boom(*a, **k):
        raise AssertionError("lookup should not run without a key")

    monkeypatch.setattr(assistant, "resolve_openrouter_model", boom)
    await _set_provider(test_db, "openrouter", key="")
    assert (await assistant.get_llm_config(test_db)).model is None


@pytest.mark.asyncio
async def test_get_llm_config_resolve_model_flag(test_db, monkeypatch):
    from backend.routers import assistant

    calls = []

    async def fake(default):
        calls.append(default)
        return "resolved/model"

    monkeypatch.setattr(assistant, "resolve_openrouter_model", fake)
    await _set_provider(test_db, "openrouter", key="sk-or-x")
    from backend.models import Config
    import json
    test_db.add(Config(key="ai_model", value=json.dumps("")))
    await test_db.commit()
    assert (await assistant.get_llm_config(test_db, resolve_model=False)).model is None
    assert calls == []
    assert (await assistant.get_llm_config(test_db, resolve_model=True)).model == "resolved/model"
    assert len(calls) == 1
