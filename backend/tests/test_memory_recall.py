"""Assistant memory recall: backfill, keyword fallback, extraction gating, embedder (tilt_ui-scbr). mem0 is mocked."""
import pytest

from backend.models import BrewingLearning
from backend.services import memory as mem
from backend.services import chat_support
from backend.services.llm.config import LLMConfig, LLMProvider

UID = "user-1"


def _cfg(provider=LLMProvider.OPENROUTER, **kw):
    return LLMConfig(enabled=True, provider=provider, api_key="sk-test", model="anthropic/claude-sonnet-5.5", **kw)


class FakeMemory:
    def __init__(self):
        self.added = []

    def add(self, messages, user_id=None, metadata=None, infer=True):
        self.added.append((messages, user_id, metadata, infer))
        return {"results": [{"id": f"m{len(self.added)}", "memory": messages[0]["content"]}]}


async def _rows(db):
    for u, cat, text, mid in [
        (UID, "equipment", "Fermzilla conical holds pressure for transfers", None),
        (UID, "technique", "Dry hop IPA on day 4 at 18C", "already"),
        ("other", "equipment", "Fermzilla belongs to someone else", None),
    ]:
        db.add(BrewingLearning(user_id=u, category=cat, learning=text, mem0_memory_id=mid))
    await db.commit()


class TestEmbedderConfig:
    def test_dims_match_collection(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cfg = mem.get_memory_config(_cfg())
        assert cfg["vector_store"]["config"]["embedding_model_dims"] == mem.EMBEDDING_DIMS == 1536

    def test_extraction_uses_fast_model_not_chat_model(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cfg = mem.get_memory_config(_cfg())
        assert cfg["llm"]["config"]["model"] == "anthropic/claude-haiku-4.5"

    def test_openai_env_key_is_pinned_to_openai_host(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
        monkeypatch.setenv("OPENAI_BASE_URL", "https://elsewhere.example/v1")
        for provider in (LLMProvider.GROQ, LLMProvider.OPENROUTER):
            c = mem._get_embedder_config(_cfg(provider))["config"]
            assert c["api_key"] == "sk-openai" and c["openai_base_url"] == "https://api.openai.com/v1"

    def test_openrouter_key_only_goes_to_openrouter(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        c = mem._get_embedder_config(_cfg(LLMProvider.OPENROUTER))["config"]
        assert c["api_key"] == "sk-test" and c["openai_base_url"] == "https://openrouter.ai/api/v1"
        assert mem._get_embedder_config(_cfg(LLMProvider.GROQ)) is None

    def test_memory_dir_override(self, monkeypatch, tmp_path):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("BREWSIGNAL_MEMORY_DIR", str(tmp_path))
        assert mem.get_memory_config(_cfg())["vector_store"]["config"]["path"] == str(tmp_path / "qdrant")


class TestBackfill:
    @pytest.fixture(autouse=True)
    def _llm_cfg(self, monkeypatch):
        from backend.routers import assistant

        async def cfg(db, resolve_model=True):
            return _cfg()

        monkeypatch.setattr(assistant, "get_llm_config", cfg)

    async def test_adds_rows_without_id_and_is_idempotent(self, test_db, monkeypatch):
        fake = FakeMemory()
        monkeypatch.setattr(mem, "get_memory", lambda cfg=None: fake)
        await _rows(test_db)

        assert await mem.backfill_learnings(test_db) == 2
        assert all(infer is False for *_, infer in fake.added)  # verbatim, no LLM
        assert {u for _, u, _, _ in fake.added} == {UID, "other"}  # owner scoped per row
        rows = (await test_db.execute(BrewingLearning.__table__.select())).all()
        assert all(r.mem0_memory_id for r in rows)
        assert next(r for r in rows if r.learning.startswith("Dry hop")).mem0_memory_id == "already"

        fake.added.clear()
        assert await mem.backfill_learnings(test_db) == 0
        assert fake.added == []

    async def test_failed_add_is_retried_next_time(self, test_db, monkeypatch):
        fake = FakeMemory()
        fake.add = lambda *a, **k: {"results": []}
        monkeypatch.setattr(mem, "get_memory", lambda cfg=None: fake)
        await _rows(test_db)
        assert await mem.backfill_learnings(test_db) == 0
        monkeypatch.setattr(mem, "get_memory", lambda cfg=None: FakeMemory())
        assert await mem.backfill_learnings(test_db) == 2

    async def test_config_reloaded_per_row_and_stops_when_unconfigured(self, test_db, monkeypatch):
        from backend.routers import assistant

        fake = FakeMemory()
        monkeypatch.setattr(mem, "get_memory", lambda cfg=None: fake)
        seen = []

        async def cfg(db, resolve_model=True):
            seen.append(1)
            return _cfg() if len(seen) <= 2 else LLMConfig(enabled=False)

        monkeypatch.setattr(assistant, "get_llm_config", cfg)
        await _rows(test_db)
        assert await mem.backfill_learnings(test_db) == 1  # 2 rows pending; config gone before the 2nd
        assert len(seen) >= 3

    async def test_backfill_never_resolves_model(self, test_db, monkeypatch):
        from backend.routers import assistant

        flags = []

        async def cfg(db, resolve_model=True):
            flags.append(resolve_model)
            return _cfg()

        monkeypatch.setattr(assistant, "get_llm_config", cfg)
        monkeypatch.setattr(mem, "get_memory", lambda c=None: FakeMemory())
        await _rows(test_db)
        await mem.backfill_learnings(test_db)
        assert flags and not any(flags)

    async def test_unconfigured_closes_cached_instance(self, test_db, monkeypatch):
        from backend.routers import assistant

        async def off(db, resolve_model=True):
            return LLMConfig(enabled=False)

        monkeypatch.setattr(assistant, "get_llm_config", off)
        monkeypatch.setattr(mem, "_memory_instance", object())  # a cached instance to close
        got = []
        monkeypatch.setattr(mem, "get_memory", lambda c=None: got.append(c) or None)
        assert await mem.backfill_learnings(test_db) == 0
        assert len(got) == 1 and not got[0].is_configured()  # get_memory ran, so it can close the instance

    async def test_unconfigured_mid_run_closes_cached_instance(self, test_db, monkeypatch):
        from backend.routers import assistant

        n = []

        async def cfg(db, resolve_model=True):
            n.append(1)
            return _cfg() if len(n) <= 2 else LLMConfig(enabled=False)

        monkeypatch.setattr(assistant, "get_llm_config", cfg)
        got = []
        fake = FakeMemory()
        monkeypatch.setattr(mem, "get_memory", lambda c=None: got.append(c) or (fake if c.is_configured() else None))
        await _rows(test_db)
        await mem.backfill_learnings(test_db)
        assert not got[-1].is_configured()

    async def test_skips_cleanly_without_memory(self, test_db, monkeypatch):
        monkeypatch.setattr(mem, "get_memory", lambda cfg=None: None)
        await _rows(test_db)
        assert await mem.backfill_learnings(test_db) == 0


class TestKeywordFallback:
    async def test_owner_scoped_keyword_hits(self, test_db):
        await _rows(test_db)
        hits = await mem.keyword_search_learnings(test_db, "what about my fermzilla pressure", UID)
        assert [h["memory"] for h in hits] == ["Fermzilla conical holds pressure for transfers"]

    async def test_no_words_no_hits(self, test_db):
        await _rows(test_db)
        assert await mem.keyword_search_learnings(test_db, "??", UID) == []

    async def test_tool_falls_back_when_mem0_errors(self, test_db, monkeypatch):
        from backend.routers import assistant
        from backend.services.llm import tools

        async def cfg(db, resolve_model=True):
            return _cfg()

        async def broken(*a, **k):
            return None  # mem0 unavailable / errored

        monkeypatch.setattr(assistant, "get_llm_config", cfg)
        monkeypatch.setattr(mem, "search_memories_strict", broken)
        await _rows(test_db)
        out = await tools.search_brewing_memories(test_db, "fermzilla", user_id=UID)
        assert out["count"] == 1 and "Fermzilla conical" in out["memories"][0]["content"]


class TestExtractionGating:
    @pytest.fixture
    def calls(self, monkeypatch):
        calls = []

        async def fake_add(messages, **kw):
            calls.append(messages)
            seen_cfgs.append(kw["llm_config"])
            return {"results": []}

        cfg_box = [_cfg()]

        async def cfg(db, resolve_model=True):
            return cfg_box[0]

        from backend.routers import assistant

        seen_cfgs = []
        self.seen_cfgs, self.cfg_box = seen_cfgs, cfg_box
        monkeypatch.setattr(assistant, "get_llm_config", cfg)
        monkeypatch.setattr(chat_support, "add_memory", fake_add)
        chat_support._extracted.clear()
        return calls

    TURN = [
        {"role": "user", "content": "earlier question about my brew kettle size"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": "I ferment pale ales at 18C in a Fermzilla"},
        {"role": "assistant", "content": "Good temperature for clean ale yeast."},
    ]

    async def test_only_latest_turn_sent_and_never_twice(self, calls):
        await chat_support._extract_memories_background(self.TURN, UID)
        await chat_support._extract_memories_background(self.TURN, UID)
        assert len(calls) == 1
        assert [m["content"] for m in calls[0]] == [self.TURN[2]["content"], self.TURN[3]["content"]]

    async def test_uses_fresh_config_each_turn_and_honours_switch(self, calls):
        await chat_support._extract_memories_background(self.TURN, UID)
        new = LLMConfig(enabled=True, provider=LLMProvider.OPENROUTER, api_key="sk-new", model="m")
        self.cfg_box[0] = new
        turn2 = self.TURN[:2] + [
            {"role": "user", "content": "I also keg condition lagers for six weeks"},
            {"role": "assistant", "content": "Cold conditioning helps clarity."},
        ]
        await chat_support._extract_memories_background(turn2, UID)
        assert self.seen_cfgs[-1] is new and len(calls) == 2
        self.cfg_box[0] = _cfg(memory_auto_extract=False)
        turn3 = turn2[:2] + [
            {"role": "user", "content": "A third long enough message to extract"},
            {"role": "assistant", "content": "Reply to the third message."},
        ]
        await chat_support._extract_memories_background(turn3, UID)
        assert len(calls) == 2

    async def test_extract_uses_no_model_lookup(self, calls, monkeypatch):
        from backend.routers import assistant

        flags = []

        async def cfg(db, resolve_model=True):
            flags.append(resolve_model)
            return _cfg()

        monkeypatch.setattr(assistant, "get_llm_config", cfg)
        await chat_support._extract_memories_background(self.TURN, UID)
        assert flags == [False]

    async def test_trivial_turn_skipped(self, calls):
        short = [{"role": "user", "content": "thanks!"}, {"role": "assistant", "content": "You are welcome, happy brewing."}]
        await chat_support._extract_memories_background(short, UID)
        assert calls == []

    def test_switch_defaults_on(self):
        assert LLMConfig().memory_auto_extract is True
        assert LLMConfig(memory_auto_extract=False).memory_auto_extract is False


async def test_auto_extract_setting_persists_via_config_api(client):
    assert (await client.get("/api/config")).json()["ai_memory_auto_extract"] is True
    r = await client.patch("/api/config", json={"ai_memory_auto_extract": False})
    assert r.status_code == 200 and r.json()["ai_memory_auto_extract"] is False
    assert (await client.get("/api/config")).json()["ai_memory_auto_extract"] is False


async def test_ai_lite_setting_persists_via_config_api(client):
    assert (await client.get("/api/config")).json()["ai_lite_enabled"] is False
    r = await client.patch("/api/config", json={"ai_lite_enabled": True})
    assert r.status_code == 200 and r.json()["ai_lite_enabled"] is True
    assert (await client.get("/api/config")).json()["ai_lite_enabled"] is True



@pytest.mark.asyncio
async def test_backfill_with_ai_off_does_not_touch_mem0(monkeypatch):
    """AI off, nothing built or queued: no mem0 thread work and no mem0 import (Pi RAM)."""
    import sys
    from backend.routers import assistant

    off = LLMConfig(enabled=False)

    async def fake_get(db, resolve_model=True):
        return off

    calls = []

    async def fake_run(*a, **k):
        calls.append(a)
        return (False, None)

    monkeypatch.setattr(assistant, "get_llm_config", fake_get)
    monkeypatch.setattr(mem, "_memory_instance", None)
    monkeypatch.setattr(mem, "_mem_used", False)
    monkeypatch.setattr(mem, "_run_locked", fake_run)
    monkeypatch.setitem(sys.modules, "mem0", None)  # importing mem0 would raise ImportError
    assert await mem.backfill_learnings(None) == 0
    assert calls == []
    assert mem.get_memory(off) is None


@pytest.mark.asyncio
async def test_backfill_with_ai_off_closes_when_mem_was_used(monkeypatch):
    from backend.routers import assistant

    async def fake_get(db, resolve_model=True):
        return LLMConfig(enabled=False)

    calls = []

    async def fake_run(*a, **k):
        calls.append(a)
        return (False, None)

    monkeypatch.setattr(assistant, "get_llm_config", fake_get)
    monkeypatch.setattr(mem, "_memory_instance", None)
    monkeypatch.setattr(mem, "_mem_used", True)
    monkeypatch.setattr(mem, "_run_locked", fake_run)
    assert await mem.backfill_learnings(None) == 0
    assert len(calls) == 1


def test_mem0_import_failure_closes_pool(monkeypatch):
    import sys

    class Pool:
        closed = False

        def close(self):
            Pool.closed = True

    cfg = {
        "llm": {"config": {"model": "m"}},
        "embedder": {"config": {"model": "e"}},
        "vector_store": {"config": {"connection_pool": Pool()}},
    }
    monkeypatch.setattr(mem, "_memory_instance", None)
    monkeypatch.setattr(mem, "_memory_config_hash", None)
    monkeypatch.setattr(mem, "get_memory_config", lambda c: cfg)
    monkeypatch.setitem(sys.modules, "mem0", None)
    assert mem.get_memory(_cfg()) is None
    assert Pool.closed


@pytest.mark.asyncio
async def test_delete_memory_unavailable_propagates_unwrapped(monkeypatch, caplog):
    original = mem.MemoryUnavailable("store down")

    async def boom(*a, **k):
        raise original

    monkeypatch.setattr(mem, "_run_locked", boom)
    for call in (lambda: mem.delete_memory("id", UID, _cfg()), lambda: mem.delete_all_memories(UID, _cfg())):
        with pytest.raises(mem.MemoryUnavailable) as ei:
            await call()
        assert ei.value is original
    assert "failed" not in caplog.text
