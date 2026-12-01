"""Lightweight, thread-safe, bounded in-memory TTL cache for public read-only API responses.

Stores already-serialized Pydantic/dict payloads so SQLAlchemy ORM instances are never
shared across sessions or threads. Automatically evicts expired entries and bounds total
entries to prevent unbounded memory growth.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Optional


class TTLCache:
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
                    # Drop the oldest inserted key (dict preserves insertion order).
                    oldest_key = next(iter(self._store))
                    self._store.pop(oldest_key, None)
            self._store[key] = (expires_at, value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def _evict_expired_locked(self) -> None:
        now = time.monotonic()
        expired = [k for k, (exp, _) in self._store.items() if now >= exp]
        for k in expired:
            self._store.pop(k, None)


# Shared cache for public published listings (search & detail).
public_listings_cache = TTLCache(default_ttl_seconds=30.0, max_entries=500)


def invalidate_listings_cache() -> None:
    """Clear all cached public listing responses after any listing mutation."""
    public_listings_cache.clear()
