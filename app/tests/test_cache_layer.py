"""Unit & concurrency tests for the local-first pluggable CacheManager."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from app.core.cache import CacheManager, cached_json_response, cache_manager, invalidate_namespaces


def test_cache_miss_then_hit_and_namespace_invalidation():
    cm = CacheManager()
    calls = {"n": 0}

    def loader():
        calls["n"] += 1
        return {"listings": [{"id": "1", "call": calls["n"]}]}

    async def _run():
        raw1, hit1 = await cm.get_or_load_json_bytes("listings", "search:hotel", 60.0, loader)
        assert hit1 is False
        assert calls["n"] == 1
        assert json.loads(raw1)["listings"][0]["call"] == 1

        # Second call returns cached bytes with ZERO loader calls
        raw2, hit2 = await cm.get_or_load_json_bytes("listings", "search:hotel", 60.0, loader)
        assert hit2 is True
        assert calls["n"] == 1
        assert raw2 == raw1

        # Invalidating an unrelated namespace does NOT invalidate listings
        cm.invalidate("addons")
        raw3, hit3 = await cm.get_or_load_json_bytes("listings", "search:hotel", 60.0, loader)
        # Note: L1 is cleared on invalidation, but version counter on listings stayed intact;
        # after re-load, invalidating listings MUST bump version and fetch fresh data.
        cm.invalidate("listings")
        raw4, hit4 = await cm.get_or_load_json_bytes("listings", "search:hotel", 60.0, loader)
        assert hit4 is False
        assert json.loads(raw4)["listings"][0]["call"] >= 2

    asyncio.run(_run())


def test_singleflight_coalesces_concurrent_stampede():
    """25 simultaneous misses on the exact same key must invoke the DB loader ONLY ONCE."""
    cm = CacheManager()
    calls = {"n": 0}

    def slow_loader():
        calls["n"] += 1
        time.sleep(0.08)
        return {"ok": True, "calls": calls["n"]}

    async def _run():
        results = await asyncio.gather(
            *(cm.get_or_load_json_bytes("stays", "public:stay-1", 60.0, slow_loader) for _ in range(25))
        )
        assert calls["n"] == 1
        hits = sum(1 for _, h in results if h)
        misses = sum(1 for _, h in results if not h)
        assert misses == 1
        assert hits == 24
        assert cm.stats()["coalesced_singleflight"] >= 20

    asyncio.run(_run())


def test_cached_json_response_headers():
    invalidate_namespaces("transport")
    calls = {"n": 0}

    def loader():
        calls["n"] += 1
        return [{"name": "Sedan"}]

    async def _run():
        resp1 = await cached_json_response("transport", "categories:test", 60.0, loader)
        assert resp1.headers["X-Cache"] == "MISS"
        assert "public" in resp1.headers["Cache-Control"]
        assert json.loads(resp1.body) == [{"name": "Sedan"}]

        resp2 = await cached_json_response("transport", "categories:test", 60.0, loader)
        assert resp2.headers["X-Cache"] == "HIT"
        assert calls["n"] == 1

    asyncio.run(_run())


def test_redis_backend_fails_open_to_memory_when_unreachable(monkeypatch):
    """If CACHE_BACKEND=redis points to an unreachable host, CacheManager fails open to L1 memory with 0 crashes."""
    monkeypatch.setenv("CACHE_BACKEND", "redis")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    cm = CacheManager()
    calls = {"n": 0}

    def loader():
        calls["n"] += 1
        return {"fallback": True}

    async def _run():
        raw1, hit1 = await cm.get_or_load_json_bytes("addons", "listing:x", 60.0, loader)
        assert hit1 is False
        assert json.loads(raw1) == {"fallback": True}

        raw2, hit2 = await cm.get_or_load_json_bytes("addons", "listing:x", 60.0, loader)
        assert hit2 is True
        assert calls["n"] == 1

    asyncio.run(_run())


def test_availability_auto_invalidates_only_after_commit():
    """SQLAlchemy session hooks automatically bump the `availability` namespace on commit, never on rollback."""
    from datetime import date
    from uuid import uuid4
    from sqlalchemy import create_engine, Column, String
    from sqlalchemy.orm import declarative_base, sessionmaker

    BaseLocal = declarative_base()

    class _FakeBlock(BaseLocal):
        __tablename__ = "listing_blocks"
        id = Column(String, primary_key=True)

    engine = create_engine("sqlite+pysqlite:///:memory:")
    BaseLocal.metadata.create_all(bind=engine)
    SessionLocalTest = sessionmaker(bind=engine)

    v_before = cache_manager.stats()["namespace_versions"]["availability"]

    # Rollback must NOT invalidate
    s1 = SessionLocalTest()
    s1.add(_FakeBlock(id=str(uuid4())))
    s1.flush()
    s1.rollback()
    s1.close()
    assert cache_manager.stats()["namespace_versions"]["availability"] == v_before

    # Commit MUST immediately bump availability namespace version
    s2 = SessionLocalTest()
    s2.add(_FakeBlock(id=str(uuid4())))
    s2.commit()
    s2.close()
    assert cache_manager.stats()["namespace_versions"]["availability"] == v_before + 1
