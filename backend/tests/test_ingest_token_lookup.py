"""Ingest token lookup: pagination, cache, 503 on Supabase errors (tilt_ui-7kt6)."""

import asyncio
import sys
import threading
import time
from types import ModuleType, SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.routers import users


class FakeAdmin:
    def __init__(self, pages=None, error=None, gate=None):
        self.pages = pages or []
        self.error = error
        self.gate = gate  # threading.Event: list_users waits on it
        self.calls = 0
        self.started = threading.Event()  # set when a list_users call has begun
        self.meta = {}
        self.update_error = None
        self.update_started = threading.Event()
        self.page_errors = {}  # page number -> exception
        self.update_gate = None  # threading.Event: update_user_by_id waits on it
        self.get_error = None

    def list_users(self, page=1, per_page=50):
        assert per_page == users._PAGE_SIZE
        self.calls += 1
        pages, error = self.pages, self.error  # what Supabase held when the call started
        gate = self.gate
        self.started.set()
        if gate:
            gate.wait(5)
        if error:
            raise error
        if page in self.page_errors:
            raise self.page_errors[page]
        return pages[page - 1] if page <= len(pages) else []

    def get_user_by_id(self, uid):
        if self.get_error:
            raise self.get_error
        return SimpleNamespace(user=SimpleNamespace(user_metadata=self.meta.get(uid, {})))

    def update_user_by_id(self, uid, attrs):
        self.update_started.set()
        if self.update_gate:
            self.update_gate.wait(5)
        if self.update_error:
            raise self.update_error
        self.meta[uid] = attrs["user_metadata"]


def user(uid, token, created_at=""):
    return SimpleNamespace(id=uid, user_metadata={"ingest_token": token}, created_at=created_at)


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setattr(users.settings, "deployment_mode", "cloud")
    monkeypatch.setattr(users, "_PAGE_SIZE", 2)
    monkeypatch.setattr(users, "_token_cache", {})
    monkeypatch.setattr(users, "_cache_gen", -1)
    monkeypatch.setattr(users, "_gen", 0)
    monkeypatch.setattr(users, "_cache_built_at", float("-inf"))
    monkeypatch.setattr(users, "_last_fail_at", float("-inf"))
    monkeypatch.setattr(users, "_inflight", None)
    monkeypatch.setattr(users, "_write_ok_gen", 0)
    monkeypatch.setattr(users, "_inflight_wgen", 0)
    monkeypatch.setattr(users, "_inflight_gen", -1)

    def install(admin):
        # Stub the module: the real one needs the supabase package at import time
        fake = ModuleType("backend.supabase_client")
        fake.get_supabase_admin = lambda: admin and SimpleNamespace(auth=SimpleNamespace(admin=admin))
        monkeypatch.setitem(sys.modules, "backend.supabase_client", fake)
        return admin

    return install


async def test_finds_user_on_page_two(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a"), user("u2", "b")], [user("u3", "c")]]))
    assert await users.get_user_id_from_token("c") == "u3"
    assert admin.calls == 2
    assert await users.get_user_id_from_token("a") == "u1"
    assert admin.calls == 2  # cache hit


async def test_exact_page_multiple_reads_empty_last_page(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a"), user("u2", "b")]]))
    assert await users.get_user_id_from_token("b") == "u2"
    assert admin.calls == 2


async def test_unknown_token_none_and_rate_limited(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]]))
    assert await users.get_user_id_from_token("nope") is None
    assert await users.get_user_id_from_token("nope2") is None
    assert admin.calls == 1


async def test_bad_metadata_values_skipped(cloud):
    odd = [SimpleNamespace(id=f"x{i}", user_metadata={"ingest_token": v})
           for i, v in enumerate([1, True, [], {}, None, ""])]
    cloud(FakeAdmin(pages=[odd[:2], odd[2:4], odd[4:], [user("u1", "t"), user("u2", "t")]]))
    assert await users.get_user_id_from_token("t") == "u1"


async def test_supabase_error_is_503_then_recovers(cloud, monkeypatch):
    admin = cloud(FakeAdmin(error=RuntimeError("down"), pages=[[user("u1", "a")]]))
    for _ in range(2):
        with pytest.raises(HTTPException) as e:
            await users.get_user_id_from_token("a")
        assert e.value.status_code == 503
    assert admin.calls == 1  # second failure answered from the cooldown
    admin.error = None
    monkeypatch.setattr(users, "_last_fail_at", time.monotonic() - users._REFRESH_MIN_INTERVAL - 1)
    assert await users.get_user_id_from_token("a") == "u1"


async def test_supabase_not_configured_is_503(cloud):
    cloud(None)
    with pytest.raises(HTTPException) as e:
        await users.get_user_id_from_token("a")
    assert e.value.status_code == 503


async def test_concurrent_misses_share_one_refresh(cloud):
    gate = threading.Event()
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]], gate=gate))
    tasks = [asyncio.create_task(users.get_user_id_from_token("a")) for _ in range(5)]
    await asyncio.sleep(0.05)
    gate.set()
    assert await asyncio.gather(*tasks) == ["u1"] * 5
    assert admin.calls == 1


async def test_cancelled_waiter_does_not_break_refresh(cloud):
    gate = threading.Event()
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]], gate=gate))
    first = asyncio.create_task(users.get_user_id_from_token("a"))
    second = asyncio.create_task(users.get_user_id_from_token("a"))
    await asyncio.sleep(0.05)  # both wait on the same refresh
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    gate.set()
    assert await second == "u1"
    assert admin.calls == 1


async def test_cancelled_sole_waiter_on_failing_refresh(cloud):
    gate = threading.Event()
    admin = cloud(FakeAdmin(error=RuntimeError("down"), gate=gate))
    only = asyncio.create_task(users.get_user_id_from_token("a"))
    await asyncio.sleep(0.05)
    only.cancel()
    with pytest.raises(asyncio.CancelledError):
        await only
    gate.set()
    for _ in range(100):  # refresh finishes in its thread
        if users._inflight is None:
            break
        await asyncio.sleep(0.01)
    assert users._inflight is None
    with pytest.raises(HTTPException) as e:  # failure recorded: cooldown 503
        await users.get_user_id_from_token("a")
    assert e.value.status_code == 503
    assert admin.calls == 1


async def test_ttl_expiry_refreshes(cloud, monkeypatch):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]]))
    assert await users.get_user_id_from_token("a") == "u1"
    monkeypatch.setattr(users, "_cache_built_at", time.monotonic() - users._CACHE_TTL - 1)
    admin.pages = [[user("u2", "a")]]
    assert await users.get_user_id_from_token("a") == "u2"
    assert admin.calls == 2


async def test_warm_hits_served_during_failure_cooldown(cloud, monkeypatch):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]]))
    assert await users.get_user_id_from_token("a") == "u1"
    monkeypatch.setattr(users, "_last_fail_at", time.monotonic())
    assert await users.get_user_id_from_token("a") == "u1"
    assert admin.calls == 1


async def test_token_write_clears_failure_cooldown(cloud, monkeypatch):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]]))
    monkeypatch.setattr(users, "_last_fail_at", time.monotonic())
    tok = await users.get_or_create_ingest_token("u1")
    admin.pages = [[user("u1", tok)]]
    assert await users.get_user_id_from_token(tok) == "u1"


async def test_failed_write_invalidates_cache(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "old")]]))
    assert await users.get_user_id_from_token("old") == "u1"
    admin.meta["u1"] = {"ingest_token": "old"}
    admin.update_error = TimeoutError("timed out")  # the write may still have committed
    with pytest.raises(HTTPException):
        await users.regenerate_ingest_token("u1")
    admin.pages = [[user("u1", "new")]]
    assert await users.get_user_id_from_token("old") is None
    assert admin.calls == 2


async def test_get_or_create_existing_token_missing_from_cache_invalidates(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]]))
    assert await users.get_user_id_from_token("zz") is None  # warm cache without "s"
    admin.meta["u1"] = {"ingest_token": "s"}  # saved by an earlier write that timed out
    assert await users.get_or_create_ingest_token("u1") == "s"
    admin.pages = [[user("u1", "s")]]
    assert await users.get_user_id_from_token("s") == "u1"


async def test_shared_token_goes_to_oldest_account(cloud):
    cloud(FakeAdmin(pages=[[user("new", "t", "2026-02-01"), user("old", "t", "2025-01-01")]]))
    assert await users.get_user_id_from_token("t") == "old"


async def test_regenerate_revokes_old_token(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "old")]]))
    assert await users.get_user_id_from_token("old") == "u1"
    admin.meta["u1"] = {"ingest_token": "old"}
    new = await users.regenerate_ingest_token("u1")
    admin.pages = [[user("u1", new)]]
    assert await users.get_user_id_from_token("old") is None
    assert await users.get_user_id_from_token(new) == "u1"


async def test_token_change_during_refresh_is_not_trusted(cloud):
    gate = threading.Event()
    admin = cloud(FakeAdmin(pages=[[user("u1", "old")]], gate=gate))
    lookup = asyncio.create_task(users.get_user_id_from_token("old"))
    assert await asyncio.to_thread(admin.started.wait, 5)
    admin.meta["u1"] = {"ingest_token": "old"}
    new = await users.regenerate_ingest_token("u1")  # bumps the generation mid-refresh
    admin.pages = [[user("u1", new)]]
    gate.set()
    assert await lookup is None  # stale snapshot ignored, second refresh has no "old"
    assert admin.calls == 2


async def test_get_or_create_replaces_non_string_token(cloud):
    admin = cloud(FakeAdmin())
    admin.meta["u1"] = {"ingest_token": 5}
    tok = await users.get_or_create_ingest_token("u1")
    assert isinstance(tok, str) and tok and admin.meta["u1"]["ingest_token"] == tok


async def test_local_mode_lookup(monkeypatch):
    monkeypatch.setattr(users.settings, "deployment_mode", "local")
    monkeypatch.setattr(users, "_local_ingest_tokens", {"u1": "tok1", "u2": "tok2"})
    assert await users.get_user_id_from_token("tok2") == "u2"
    assert await users.get_user_id_from_token("bad") is None


def test_gateway_closes_1013_on_lookup_outage(monkeypatch):
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from backend.main import app
    from backend.routers import gateway

    async def down(token):
        raise HTTPException(503, "down")

    monkeypatch.setattr(gateway, "get_user_id_from_token", down)
    with TestClient(app).websocket_connect("/ws/gateway/BSG-1?token=legacy") as ws:
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 1013


async def test_get_or_create_failed_write_invalidates_and_keeps_cooldown(cloud, monkeypatch):
    admin = cloud(FakeAdmin(pages=[[user("u2", "x")]]))
    assert await users.get_user_id_from_token("x") == "u2"
    failed_at = time.monotonic()
    monkeypatch.setattr(users, "_last_fail_at", failed_at)
    admin.update_error = TimeoutError("timed out")
    with pytest.raises(HTTPException):
        await users.get_or_create_ingest_token("u1")
    assert users._cache_gen != users._gen
    assert users._last_fail_at == failed_at


async def test_regenerate_failed_read_does_not_invalidate(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]]))
    assert await users.get_user_id_from_token("a") == "u1"
    admin.get_error = RuntimeError("down")
    with pytest.raises(HTTPException):
        await users.regenerate_ingest_token("u1")
    assert users._cache_gen == users._gen


async def test_shared_token_reader_does_not_bust_cache(cloud):
    admin = cloud(FakeAdmin(pages=[[user("old", "t", "2025-01-01")]]))
    assert await users.get_user_id_from_token("t") == "old"
    admin.meta["young"] = {"ingest_token": "t"}
    assert await users.get_or_create_ingest_token("young") == "t"
    assert users._cache_gen == users._gen


async def test_miss_after_min_interval_refreshes(cloud, monkeypatch):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]]))
    assert await users.get_user_id_from_token("b") is None
    monkeypatch.setattr(users, "_cache_built_at", time.monotonic() - users._REFRESH_MIN_INTERVAL - 1)
    admin.pages = [[user("u2", "b")]]
    assert await users.get_user_id_from_token("b") == "u2"
    assert admin.calls == 2


async def test_write_during_failing_refresh_does_not_arm_cooldown(cloud):
    gate = threading.Event()
    admin = cloud(FakeAdmin(error=RuntimeError("slow then down"), gate=gate))
    lookup = asyncio.create_task(users.get_user_id_from_token("a"))
    assert await asyncio.to_thread(admin.started.wait, 5)
    admin.error, admin.gate = None, None  # Supabase is back
    tok = await users.get_or_create_ingest_token("u1")  # succeeds mid-refresh
    admin.pages = [[user("u1", tok)]]
    late = asyncio.create_task(users.get_user_id_from_token(tok))  # joins the old refresh
    await asyncio.sleep(0)
    gate.set()  # the old list_users call now fails
    assert await lookup is None  # retried with a new refresh, no 503
    assert await late == "u1"
    assert users._last_fail_at == float("-inf")
    assert admin.calls == 2


async def test_created_at_order_missing_last_and_utc():
    from datetime import datetime, timezone
    u = lambda ts: SimpleNamespace(created_at=ts)
    assert users._created_key(u(None)) > users._created_key(u("2026-01-01T00:00:00Z"))
    assert users._created_key(u("2025-01-01T00:00:00Z")) < users._created_key(u("2025-01-01T00:00:00.500Z"))
    assert users._created_key(u(datetime(2025, 1, 1, tzinfo=timezone.utc))) == users._created_key(u("2025-01-01T00:00:00+00:00"))
    assert users._created_key(u("junk")) == (1, "")
    assert users._created_key(u("0001-01-01T00:00:00+02:00")) == (1, "")
    assert users._created_key(u("2025-01-01T01:00:00+02:00")) < users._created_key(u("2025-01-01T00:00:00Z"))


async def test_cancelled_write_that_commits_later_invalidates(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "old")]]))
    admin.meta["u1"] = {"ingest_token": "old"}
    admin.update_gate = threading.Event()
    regen = asyncio.create_task(users.regenerate_ingest_token("u1"))
    assert await asyncio.to_thread(admin.update_started.wait, 5)
    regen.cancel()
    with pytest.raises(asyncio.CancelledError):
        await regen
    assert await users.get_user_id_from_token("old") == "u1"  # not committed yet
    gen = users._gen
    admin.update_gate.set()  # the write now commits in its thread
    for _ in range(100):
        if users._gen != gen:  # the late commit invalidated the cache
            break
        await asyncio.sleep(0.01)
    assert users._gen != gen
    new = admin.meta["u1"]["ingest_token"]
    assert new != "old"
    admin.pages = [[user("u1", new)]]
    assert await users.get_user_id_from_token("old") is None
    assert await users.get_user_id_from_token(new) == "u1"


async def test_existing_token_check_clears_cooldown(cloud, monkeypatch):
    admin = cloud(FakeAdmin(pages=[[user("u2", "x")]]))
    assert await users.get_user_id_from_token("x") == "u2"
    monkeypatch.setattr(users, "_last_fail_at", time.monotonic())
    admin.meta["u1"] = {"ingest_token": "s"}
    admin.pages = [[user("u2", "x"), user("u1", "s")], []]
    assert await users.get_or_create_ingest_token("u1") == "s"
    assert await users.get_user_id_from_token("x") == "u2"  # no 503
    assert await users.get_user_id_from_token("s") == "u1"


async def test_two_writes_during_refreshes_give_503(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a")]], gate=threading.Event()))
    lookup = asyncio.create_task(users.get_user_id_from_token("a"))
    for _ in range(2):
        assert await asyncio.to_thread(admin.started.wait, 5)
        admin.started.clear()
        users._invalidate_token_cache(write_ok=False)  # a token write lands mid-refresh
        gate, admin.gate = admin.gate, threading.Event()
        gate.set()
    with pytest.raises(HTTPException) as e:
        await lookup
    assert e.value.status_code == 503
    assert admin.calls == 2


async def test_existing_token_read_ends_cooldown_on_cold_cache(cloud, monkeypatch):
    admin = cloud(FakeAdmin(pages=[[user("u1", "s")]]))
    admin.meta["u1"] = {"ingest_token": "s"}
    monkeypatch.setattr(users, "_last_fail_at", time.monotonic())
    assert await users.get_or_create_ingest_token("u1") == "s"
    assert await users.get_user_id_from_token("s") == "u1"


async def test_existing_token_read_keeps_first_refresh(cloud):
    gate = threading.Event()
    admin = cloud(FakeAdmin(pages=[[user("u1", "s")]], gate=gate))
    admin.meta["u1"] = {"ingest_token": "s"}
    lookup = asyncio.create_task(users.get_user_id_from_token("s"))
    assert await asyncio.to_thread(admin.started.wait, 5)
    assert await users.get_or_create_ingest_token("u1") == "s"
    gate.set()
    assert await lookup == "u1"
    assert admin.calls == 1  # cold start: no second full scan


async def test_existing_token_read_distrusts_running_refresh_after_write(cloud):
    gate = threading.Event()
    admin = cloud(FakeAdmin(pages=[[user("u1", "old")]], gate=gate))
    users._invalidate_token_cache(write_ok=False)  # a regenerate timed out
    lookup = asyncio.create_task(users.get_user_id_from_token("old"))
    assert await asyncio.to_thread(admin.started.wait, 5)  # has read "old"
    admin.meta["u1"] = {"ingest_token": "new"}  # the write commits late
    admin.pages = [[user("u1", "new")]]
    assert await users.get_or_create_ingest_token("u1") == "new"
    gate.set()
    assert await lookup is None
    assert await users.get_user_id_from_token("new") == "u1"


async def test_error_on_page_two_caches_nothing(cloud):
    admin = cloud(FakeAdmin(pages=[[user("u1", "a"), user("u2", "b")], [user("u3", "c")]]))
    admin.page_errors[2] = RuntimeError("down")
    for _ in range(2):
        with pytest.raises(HTTPException) as e:
            await users.get_user_id_from_token("a")
        assert e.value.status_code == 503
    assert users._token_cache == {}


async def test_cancelled_write_that_fails_later_keeps_cooldown(cloud, monkeypatch):
    admin = cloud(FakeAdmin())
    failed_at = time.monotonic()
    monkeypatch.setattr(users, "_last_fail_at", failed_at)
    admin.update_gate = threading.Event()
    admin.update_error = RuntimeError("down")
    regen = asyncio.create_task(users.regenerate_ingest_token("u1"))
    assert await asyncio.to_thread(admin.update_started.wait, 5)
    regen.cancel()
    with pytest.raises(asyncio.CancelledError):
        await regen
    gen = users._gen
    admin.update_gate.set()
    for _ in range(100):
        if users._gen != gen:
            break
        await asyncio.sleep(0.01)
    assert users._gen == gen + 1
    assert users._last_fail_at == failed_at
