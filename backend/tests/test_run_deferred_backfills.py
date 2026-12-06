"""Tests for run_deferred_backfills (tilt_ui-h0j).

The recipe style_id backfill runs off the startup critical path so a slow sweep
can't blow the platform healthcheck window (Railway's 30s). The wrapper must run
it and never propagate an exception: a failed backfill retries on the next boot.
The migration itself is covered by test_backfill_recipe_style_id.py.
"""

import backend.migrations.backfill_recipe_style_id as style_mod
import pytest

from backend.database import run_deferred_backfills


class TestRunDeferredBackfills:
    @pytest.mark.asyncio
    async def test_runs_style_migration(self, monkeypatch):
        calls = []

        async def fake_style(engine):
            calls.append("style")

        monkeypatch.setattr(style_mod, "migrate_backfill_recipe_style_id", fake_style)
        monkeypatch.setattr("backend.database._repair_http_ingest_invalid_temps", lambda conn: calls.append("repair"))
        await run_deferred_backfills()
        assert calls == ["style", "repair"]

    @pytest.mark.asyncio
    async def test_swallows_migration_error(self, monkeypatch):
        async def boom(engine):
            raise RuntimeError("backfill exploded")

        calls = []
        monkeypatch.setattr(style_mod, "migrate_backfill_recipe_style_id", boom)
        monkeypatch.setattr("backend.database._repair_http_ingest_invalid_temps", lambda conn: calls.append("repair"))
        await run_deferred_backfills()  # must not raise
        assert calls == ["repair"]  # repair still runs after the style backfill fails

    @pytest.mark.asyncio
    async def test_swallows_repair_error_and_writes_no_watermark(self, monkeypatch):
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import create_async_engine
        import backend.database as db_mod

        async def fake_style(engine):
            pass

        def boom(conn):
            conn.execute(text("INSERT INTO config (key, value) VALUES ('partial', 'x')"))
            raise RuntimeError("repair exploded")

        eng = create_async_engine("sqlite+aiosqlite://")
        async with eng.begin() as conn:
            await conn.execute(text("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT)"))
        monkeypatch.setattr(db_mod, "engine", eng)
        monkeypatch.setattr(style_mod, "migrate_backfill_recipe_style_id", fake_style)
        monkeypatch.setattr(db_mod, "_repair_http_ingest_invalid_temps", boom)
        await run_deferred_backfills()  # must not raise
        async with eng.connect() as conn:
            rows = (await conn.execute(text("SELECT key FROM config"))).fetchall()
        await eng.dispose()
        assert rows == []  # transaction rolled back, no watermark stored
