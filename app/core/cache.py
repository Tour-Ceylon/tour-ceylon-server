"""Local-first, production-ready async response cache with O(1) namespace invalidation
and singleflight stampede protection.

Modes (controlled by env vars):
  - CACHE_BACKEND=memory (default): zero-setup bounded in-memory L1 cache storing pre-encoded
    UTF-8 JSON bytes via `orjson`. Cache HITs return straight from the asyncio event loop
    without acquiring a sync worker thread or opening a database session.
  - CACHE_BACKEND=redis + REDIS_URL=redis://...: short L1 in-process shield + shared L2 Redis
    with atomic `INCR tc:v:{ns}` multi-worker invalidation and automatic fail-open fallback
    to L1 memory if Redis is unreachable.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from typing import Any, Callable, Optional, Sequence

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover - stdlib fallback if orjson not installed
    _orjson = None
from fastapi import Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.config.database import SessionLocal, get_db

logger = logging.getLogger("app.cache")

PUBLIC_NAMESPACES = (
    "listings",
    "stays",
    "addons",
    "reviews",
    "transport",
    "transport_geo",
    "availability",
)

_AVAILABILITY_TABLES = frozenset({
    "bookings",
    "booking_items",
    "booking_inquiries",
    "availability_calendar",
    "listing_blocks",
    "stay_bookings",
    "stay_booking_rooms",
    "stay_room_blocks",
    "stay_room_type_calendar",
    "stay_room_units",
    "stay_room_types",
})


def _encode_json_bytes(value: Any) -> bytes:
    """Serialize Pydantic models, lists, or dicts into compact UTF-8 JSON bytes."""
    if hasattr(value, "model_dump"):
        payload = value.model_dump(mode="json", by_alias=True)
    elif isinstance(value, list) and value and hasattr(value[0], "model_dump"):
        payload = [v.model_dump(mode="json", by_alias=True) for v in value]
    else:
        payload = jsonable_encoder(value)
    if _orjson is not None:
        return _orjson.dumps(payload)
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


class TTLCache:
    """Thread-safe, bounded in-memory TTL cache (also kept for backward compatibility)."""

    def __init__(self, *, default_ttl_seconds: float = 30.0, max_entries: int = 500) -> None:
        self._ttl = default_ttl_seconds
        self._max_entries = max_entries
        self._lock = threading.RLock()
        self._store: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Optional[Any]:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return None
            return value

    def set(self, key: str, value: Any, *, ttl_seconds: Optional[float] = None) -> None:
        ttl = self._ttl if ttl_seconds is None else ttl_seconds
        expires_at = time.monotonic() + ttl
        with self._lock:
            if len(self._store) >= self._max_entries and key not in self._store:
                self._evict_expired_locked()
                if len(self._store) >= self._max_entries:
                    oldest_key = next(iter(self._store))
                    self._store.pop(oldest_key, None)
            self._store[key] = (expires_at, value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def size(self) -> int:
        with self._lock:
            self._evict_expired_locked()
            return len(self._store)

    def _evict_expired_locked(self) -> None:
        now = time.monotonic()
        expired = [k for k, (exp, _) in self._store.items() if now >= exp]
        for k in expired:
            self._store.pop(k, None)


class CacheManager:
    """Pluggable L1 memory + optional L2 Redis cache with versioned namespaces & singleflight."""

    def __init__(self) -> None:
        self._enabled = os.getenv("CACHE_ENABLED", "true").strip().lower() != "false"
        self._backend_mode = (os.getenv("CACHE_BACKEND", "memory") or "memory").strip().lower()
        self._redis_url = (os.getenv("REDIS_URL") or "").strip()
        self._prefix = (os.getenv("CACHE_KEY_PREFIX") or "tc").strip()
        self._l1_shield_ttl = float(os.getenv("CACHE_L1_SHIELD_SECONDS", "5.0"))

        max_entries = int(os.getenv("CACHE_MAX_ENTRIES", "1500"))
        self._l1 = TTLCache(default_ttl_seconds=60.0, max_entries=max_entries)
        self._ver_lock = threading.RLock()
        self._versions: dict[str, int] = {ns: 1 for ns in PUBLIC_NAMESPACES}

        self._stats_lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        self._coalesced = 0
        self._invalidations = 0
        self._redis_errors = 0

        # Per-event-loop singleflight locks so concurrent misses coalesce into 1 DB query.
        self._sf_guard = threading.Lock()
        self._sf_locks: dict[tuple[int, str], asyncio.Lock] = {}

        self._redis = None
        if self._backend_mode == "redis" and self._redis_url:
            try:
                import redis as redis_lib

                self._redis = redis_lib.Redis.from_url(
                    self._redis_url,
                    decode_responses=False,
                    socket_connect_timeout=1.0,
                    socket_timeout=1.0,
                    retry_on_timeout=False,
                )
                logger.info("CacheManager initialized with Redis L2 + Memory L1 shield")
            except Exception as exc:
                logger.warning("Redis cache init failed (%s); falling back to memory cache", exc)
                self._redis = None

    @property
    def active_backend(self) -> str:
        if not self._enabled:
            return "disabled"
        return "redis+memory" if self._redis is not None else "memory"

    def _get_version(self, namespace: str) -> int:
        if self._redis is not None:
            try:
                raw = self._redis.get(f"{self._prefix}:v:{namespace}")
                if raw is not None:
                    return int(raw)
            except Exception:
                with self._stats_lock:
                    self._redis_errors += 1
        with self._ver_lock:
            return self._versions.get(namespace, 1)

    def _full_key(self, namespace: str, key: str) -> str:
        ver = self._get_version(namespace)
        return f"{self._prefix}:{namespace}:v{ver}:{key}"

    def get_bytes(self, namespace: str, key: str) -> Optional[bytes]:
        if not self._enabled:
            return None
        fkey = self._full_key(namespace, key)
        hit = self._l1.get(fkey)
        if hit is not None:
            with self._stats_lock:
                self._hits += 1
            return hit
        if self._redis is not None:
            try:
                raw = self._redis.get(fkey)
                if raw is not None:
                    self._l1.set(fkey, raw, ttl_seconds=self._l1_shield_ttl)
                    with self._stats_lock:
                        self._hits += 1
                    return raw
            except Exception:
                with self._stats_lock:
                    self._redis_errors += 1
        return None

    def set_bytes(self, namespace: str, key: str, raw: bytes, ttl_seconds: float) -> None:
        if not self._enabled:
            return
        fkey = self._full_key(namespace, key)
        if self._redis is not None:
            try:
                self._redis.setex(fkey, max(1, int(ttl_seconds)), raw)
            except Exception:
                with self._stats_lock:
                    self._redis_errors += 1
            self._l1.set(fkey, raw, ttl_seconds=min(ttl_seconds, self._l1_shield_ttl))
        else:
            self._l1.set(fkey, raw, ttl_seconds=ttl_seconds)

    def invalidate(self, *namespaces: str) -> None:
        targets = namespaces or PUBLIC_NAMESPACES
        with self._ver_lock:
            for ns in targets:
                self._versions[ns] = self._versions.get(ns, 1) + 1
        if self._redis is not None:
            for ns in targets:
                try:
                    self._redis.incr(f"{self._prefix}:v:{ns}")
                except Exception:
                    with self._stats_lock:
                        self._redis_errors += 1
        # Also clear L1 so memory is freed immediately on explicit invalidation.
        self._l1.clear()
        with self._stats_lock:
            self._invalidations += 1

    def _singleflight_lock(self, fkey: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        map_key = (loop_id, fkey)
        with self._sf_guard:
            if len(self._sf_locks) > 4000:
                self._sf_locks.clear()
            lock = self._sf_locks.get(map_key)
            if lock is None:
                lock = asyncio.Lock()
                self._sf_locks[map_key] = lock
            return lock

    async def get_or_load_json_bytes(
        self,
        namespace: str,
        key: str,
        ttl_seconds: float,
        loader: Callable[[], Any],
        *,
        is_async_loader: bool = False,
    ) -> tuple[bytes, bool]:
        """Return `(json_bytes, was_hit)`. Coalesces concurrent misses via singleflight lock."""
        if not self._enabled:
            data = await loader() if is_async_loader else await run_in_threadpool(loader)
            return _encode_json_bytes(data), False

        cached = self.get_bytes(namespace, key)
        if cached is not None:
            return cached, True

        fkey = self._full_key(namespace, key)
        lock = self._singleflight_lock(fkey)
        async with lock:
            # Double-check after acquiring lock: another coroutine may have just populated it!
            cached = self.get_bytes(namespace, key)
            if cached is not None:
                with self._stats_lock:
                    self._coalesced += 1
                return cached, True

            with self._stats_lock:
                self._misses += 1

            data = await loader() if is_async_loader else await run_in_threadpool(loader)
            raw = _encode_json_bytes(data)
            self.set_bytes(namespace, key, raw, ttl_seconds=ttl_seconds)
            return raw, False

    def stats(self) -> dict[str, Any]:
        with self._stats_lock:
            hits = self._hits
            misses = self._misses
            coalesced = self._coalesced
            invalidations = self._invalidations
            redis_errors = self._redis_errors
        total = hits + misses
        hit_ratio = round((hits / total) * 100.0, 2) if total > 0 else 0.0
        with self._ver_lock:
            versions = dict(self._versions)
        return {
            "enabled": self._enabled,
            "backend": self.active_backend,
            "hits": hits,
            "misses": misses,
            "coalesced_singleflight": coalesced,
            "hit_ratio_pct": hit_ratio,
            "invalidations": invalidations,
            "l1_keys": self._l1.size(),
            "redis_errors": redis_errors,
            "namespace_versions": versions,
        }


cache_manager = CacheManager()


async def cached_json_response(
    namespace: str,
    key: str,
    ttl_seconds: float,
    loader: Callable[[], Any],
    *,
    cache_control: str = "public, max-age=30, stale-while-revalidate=60",
    is_async_loader: bool = False,
) -> Response:
    """FastAPI helper: returns pre-encoded JSON `Response` with `X-Cache` & `Cache-Control` headers."""
    raw, hit = await cache_manager.get_or_load_json_bytes(
        namespace,
        key,
        ttl_seconds,
        loader,
        is_async_loader=is_async_loader,
    )
    return Response(
        content=raw,
        media_type="application/json",
        headers={
            "Cache-Control": cache_control,
            "X-Cache": "HIT" if hit else "MISS",
        },
    )


def invalidate_namespaces(*namespaces: str) -> None:
    """Bump version counter(s) for one or more public cache namespaces (O(1))."""
    cache_manager.invalidate(*namespaces)


@contextmanager
def lazy_db_session(request: Optional[Request] = None):
    """Open a DB session lazily on cache MISS while honoring FastAPI `dependency_overrides[get_db]`."""
    override = None
    if request is not None:
        app = getattr(request, "app", None)
        overrides = getattr(app, "dependency_overrides", None)
        if isinstance(overrides, dict):
            override = overrides.get(get_db)

    if override is not None:
        res = override()
        if inspect.isgenerator(res):
            try:
                yield next(res)
            finally:
                try:
                    next(res)
                except StopIteration:
                    pass
        else:
            yield res
        return

    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Backward-compatible aliases kept for any existing callers/tests.
public_listings_cache = TTLCache(default_ttl_seconds=30.0, max_entries=500)


def invalidate_listings_cache() -> None:
    """Clear all cached public listing, stay & availability responses after any listing mutation."""
    public_listings_cache.clear()
    cache_manager.invalidate("listings", "stays", "availability")


# ---------------------------------------------------------------------------
# Automatic post-commit invalidation for the short-TTL availability cache.
# Any committed INSERT/UPDATE/DELETE touching bookings, inquiries, calendar
# rows, blocks, or stay inventory immediately bumps the `availability`
# namespace version so read-only calendar previews never serve stale slots.
# ---------------------------------------------------------------------------
@event.listens_for(Session, "after_flush")
def _mark_availability_dirty_on_flush(session: Session, _flush_context) -> None:
    if session.info.get("_tc_inv_avail"):
        return
    for obj in (*session.new, *session.dirty, *session.deleted):
        tname = getattr(obj, "__tablename__", None)
        if tname in _AVAILABILITY_TABLES:
            session.info["_tc_inv_avail"] = True
            return


@event.listens_for(Session, "after_commit")
def _invalidate_availability_after_commit(session: Session) -> None:
    if session.info.pop("_tc_inv_avail", False):
        cache_manager.invalidate("availability")


@event.listens_for(Session, "after_rollback")
def _clear_availability_dirty_on_rollback(session: Session) -> None:
    session.info.pop("_tc_inv_avail", None)
