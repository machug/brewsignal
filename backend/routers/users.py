"""User API endpoints for multi-tenant support."""

import asyncio
import hashlib
import logging
import secrets
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from ..auth import AuthUser, require_auth, get_optional_user
from ..database import claim_unclaimed_data_for_user, get_unclaimed_data_stats
from ..config import settings

router = APIRouter(prefix="/api/users", tags=["users"])


# In-memory token store for local mode (persisted per-session)
# For cloud mode, tokens are stored in Supabase user metadata
_local_ingest_tokens: dict[str, str] = {}  # user_id -> token

logger = logging.getLogger(__name__)

# Cloud mode lookup cache: sha256(token) hex -> user_id, rebuilt from Supabase.
# A token create/regenerate bumps _gen, so a snapshot taken before it is never
# treated as fresh. At most one refresh runs at a time (_inflight); misses on a
# fresh cache refresh at most once per _REFRESH_MIN_INTERVAL, and a failed
# refresh gives 503 for that long.
# ponytail: per-process cache; a token changed on another instance shows up after the TTL.
_CACHE_TTL = 300.0
_REFRESH_MIN_INTERVAL = 30.0
_PAGE_SIZE = 1000
_token_cache: dict[str, str] = {}
_cache_gen = -1
_gen = 0
_cache_built_at = float("-inf")
_last_fail_at = float("-inf")
_write_ok_gen = 0  # bumped by each successful token write
_inflight: Optional[asyncio.Task] = None
_inflight_wgen = 0  # _write_ok_gen when _inflight started
_inflight_gen = -1  # _gen when the last refresh started reading


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _valid_token(tok) -> bool:
    # user_metadata is user-editable JSON: skip anything that is not a non-empty string
    return isinstance(tok, str) and bool(tok)


def _created_key(user) -> tuple:
    """Sort key for the oldest account: a known UTC time first, missing or bad last."""
    ts = getattr(user, "created_at", None)
    try:
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts)
        if isinstance(ts, datetime):
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            return (0, ts.astimezone(timezone.utc).isoformat(timespec="microseconds"))
    except (ValueError, OverflowError):
        pass
    return (1, "")


def _fetch_token_map(supabase) -> dict[str, str]:
    """Blocking: page through all Supabase users. Run in a thread."""
    best: dict[str, tuple] = {}  # token hash -> (created key, user_id)
    page = 1
    while True:
        users = supabase.auth.admin.list_users(page=page, per_page=_PAGE_SIZE)
        for user in users:
            tok = (user.user_metadata or {}).get("ingest_token")
            if not _valid_token(tok):
                continue
            # A shared token goes to the oldest account (Supabase lists newest first)
            key = (_created_key(user), user.id)
            h = _token_hash(tok)
            if h not in best or key < best[h]:
                best[h] = key
        if len(users) < _PAGE_SIZE:
            return {h: uid for h, (_, uid) in best.items()}
        page += 1


def _invalidate_token_cache(write_ok: bool = True) -> None:
    """A token changed (or may have): older snapshots are no longer trusted.
    After a successful Supabase write, Supabase is reachable again, so drop the
    failure cooldown and let the next lookup refresh."""
    global _gen
    _gen += 1
    if write_ok:
        _mark_supabase_up()


def _mark_supabase_up() -> None:
    """A Supabase call worked: end the cooldown, let waiters of a failing refresh retry."""
    global _last_fail_at, _write_ok_gen
    _write_ok_gen += 1
    _last_fail_at = float("-inf")


async def _refresh() -> dict[str, str]:
    global _token_cache, _cache_gen, _cache_built_at, _last_fail_at, _inflight, _inflight_gen
    gen, wgen = _gen, _write_ok_gen
    _inflight_gen = gen
    try:
        from ..supabase_client import get_supabase_admin

        supabase = get_supabase_admin()
        if not supabase:
            raise RuntimeError("Supabase admin not configured")
        mapping = await asyncio.to_thread(_fetch_token_map, supabase)
    except Exception:
        logger.warning("Failed to refresh cloud ingest token cache", exc_info=True)
        if _write_ok_gen == wgen:  # a write that succeeded meanwhile shows Supabase is back
            _last_fail_at = time.monotonic()
        raise
    finally:
        _inflight = None
    _token_cache, _cache_gen, _cache_built_at = mapping, gen, time.monotonic()
    return mapping


async def _save_token(supabase, user_id: str, user_meta: dict, token: str) -> None:
    """Write the token in a thread. The cache is invalidated when the write really
    ends, so a write that commits after its request was cancelled still counts."""
    def ended(t: asyncio.Future) -> None:
        _invalidate_token_cache(write_ok=not t.cancelled() and t.exception() is None)

    write = asyncio.ensure_future(asyncio.to_thread(
        supabase.auth.admin.update_user_by_id,
        user_id,
        {"user_metadata": {**user_meta, "ingest_token": token}},
    ))
    write.add_done_callback(ended)
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        _invalidate_token_cache(write_ok=False)  # the write may still commit
        raise


def _unavailable() -> HTTPException:
    return HTTPException(503, "Ingest token lookup unavailable, retry later")


async def get_or_create_ingest_token(user_id: str) -> str:
    """Get existing ingest token or create a new one."""
    if settings.deployment_mode == "cloud":
        # Cloud mode: use Supabase to store token in user metadata
        from ..supabase_client import get_supabase_admin

        supabase = get_supabase_admin()
        if not supabase:
            raise HTTPException(500, "Supabase not configured")

        # Get user metadata
        try:
            response = await asyncio.to_thread(supabase.auth.admin.get_user_by_id, user_id)
            user_meta = response.user.user_metadata or {}

            if _valid_token(user_meta.get("ingest_token")):
                if _token_hash(user_meta["ingest_token"]) not in _token_cache:
                    # e.g. saved by a write that timed out: next lookup refreshes.
                    # A running refresh may have read the old token, so distrust it too,
                    # except on a cold start (_gen 0: no token write in this process yet).
                    reading = _inflight is not None and _inflight_gen == _gen and _gen > 0
                    if _cache_gen == _gen or reading:
                        _invalidate_token_cache()
                    else:
                        _mark_supabase_up()
                return user_meta["ingest_token"]

            # Generate new token
            token = secrets.token_urlsafe(32)
            await _save_token(supabase, user_id, user_meta, token)
            return token
        except Exception as e:
            raise HTTPException(500, f"Failed to manage ingest token: {e}")
    else:
        # Local mode: use in-memory store
        if user_id not in _local_ingest_tokens:
            _local_ingest_tokens[user_id] = secrets.token_urlsafe(32)
        return _local_ingest_tokens[user_id]


async def regenerate_ingest_token(user_id: str) -> str:
    """Generate a new ingest token, invalidating the old one."""
    token = secrets.token_urlsafe(32)

    if settings.deployment_mode == "cloud":
        from ..supabase_client import get_supabase_admin

        supabase = get_supabase_admin()
        if not supabase:
            raise HTTPException(500, "Supabase not configured")

        try:
            response = await asyncio.to_thread(supabase.auth.admin.get_user_by_id, user_id)
            user_meta = response.user.user_metadata or {}
        except Exception as e:
            raise HTTPException(500, f"Failed to regenerate token: {e}")
        try:
            await _save_token(supabase, user_id, user_meta, token)
        except Exception as e:
            raise HTTPException(500, f"Failed to regenerate token: {e}")
    else:
        _local_ingest_tokens[user_id] = token

    return token


async def get_user_id_from_token(token: str) -> Optional[str]:
    """Look up user_id from ingest token.

    Returns None when the token is unknown. Raises 503 when the cloud lookup
    cannot be done (Supabase error or not configured).
    """
    if settings.deployment_mode != "cloud":
        # Local mode: constant-time compare against every entry
        found = None
        for user_id, stored_token in _local_ingest_tokens.items():
            if secrets.compare_digest(stored_token.encode(), token.encode()):
                found = user_id
        return found

    global _inflight, _inflight_wgen
    h = _token_hash(token)
    for _ in range(2):
        now = time.monotonic()
        fresh = _cache_gen == _gen and now - _cache_built_at < _CACHE_TTL
        if fresh and h in _token_cache:
            return _token_cache[h]
        if _inflight is None:
            if fresh and now - _cache_built_at < _REFRESH_MIN_INTERVAL:
                return None  # unknown token; do not let misses hammer Supabase
            if now - _last_fail_at < _REFRESH_MIN_INTERVAL:
                raise _unavailable()
            _inflight_wgen = _write_ok_gen
            _inflight = asyncio.create_task(_refresh())
            # Read the exception so a refresh with no waiter left logs no "never retrieved" warning
            _inflight.add_done_callback(lambda t: t.cancelled() or t.exception())
        wgen = _inflight_wgen  # a refresh started before a successful write may fail
        try:
            # shield: a cancelled request does not cancel the shared refresh
            mapping = await asyncio.shield(_inflight)
        except asyncio.CancelledError:
            raise
        except Exception:
            if _write_ok_gen != wgen:
                continue  # Supabase took a write meanwhile: try a new refresh
            raise _unavailable()
        if _cache_gen == _gen:
            return mapping.get(h)
        # a token changed during that refresh (it may hold a revoked token): refresh again
    raise _unavailable()


@router.post("/claim-data")
async def claim_data(user: AuthUser = Depends(require_auth)):
    """Claim all unclaimed data for the current user.

    This endpoint is called when a user first logs into a local RPi installation.
    All existing data without a user_id (created before auth was enabled) gets
    assigned to the logged-in user.

    This is idempotent - calling it multiple times is safe.

    Returns:
        Dictionary with counts of claimed records per table
    """
    results = await claim_unclaimed_data_for_user(user.user_id)

    total = sum(results.values())
    return {
        "status": "success",
        "user_id": user.user_id,
        "claimed": results,
        "total_claimed": total,
        "message": f"Claimed {total} records for user {user.user_id}" if total > 0 else "No unclaimed data found"
    }


@router.get("/me")
async def get_current_user(user: AuthUser = Depends(require_auth)):
    """Get the current authenticated user's info.

    Returns:
        User info including user_id, email, and role
    """
    return {
        "user_id": user.user_id,
        "email": user.email,
        "role": user.role,
    }


@router.get("/cloud-status")
async def get_cloud_status(user: AuthUser = Depends(get_optional_user)):
    """Get cloud sync status including unclaimed data counts.

    This endpoint works for both authenticated and unauthenticated users:
    - Authenticated: returns user info + unclaimed data stats
    - Unauthenticated: returns just unclaimed data stats

    Returns:
        Dictionary with connected status, user info, and unclaimed data counts
    """
    unclaimed = await get_unclaimed_data_stats()

    if user:
        return {
            "connected": True,
            "user_id": user.user_id,
            "email": user.email,
            "unclaimed": unclaimed,
            "has_unclaimed_data": any(v > 0 for v in unclaimed.values()),
        }

    return {
        "connected": False,
        "user_id": None,
        "email": None,
        "unclaimed": unclaimed,
        "has_unclaimed_data": any(v > 0 for v in unclaimed.values()),
    }


# Note: These endpoints are under /api/users but frontend calls /api/user
# Adding a separate router for /api/user path
user_router = APIRouter(prefix="/api/user", tags=["user"])


@user_router.get("/ingest-token")
async def get_ingest_token(user: AuthUser = Depends(require_auth)):
    """Get the user's ingest token for HTTP device endpoints.

    This token is used in the URL for GravityMon/iSpindel to send data:
    - Local: http://<ip>:8080/api/ingest/gravitymon (no token needed)
    - Cloud: https://api.brewsignal.io/api/ingest/{token}/gravitymon

    Returns:
        Dictionary with the ingest token
    """
    token = await get_or_create_ingest_token(user.user_id)
    return {"token": token}


@user_router.post("/ingest-token")
async def regenerate_token_endpoint(user: AuthUser = Depends(require_auth)):
    """Regenerate the user's ingest token.

    This invalidates the old token - devices using the old URL will no longer work.

    Returns:
        Dictionary with the new ingest token
    """
    token = await regenerate_ingest_token(user.user_id)
    return {"token": token}
