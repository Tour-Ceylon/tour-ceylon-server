"""Admin cache observability and manual flush controls."""
from typing import List, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.api.deps import require_role
from app.core.cache import cache_manager, invalidate_namespaces
from app.models.enum import UserRole

router = APIRouter(
    prefix="/cache",
    tags=["admin-cache"],
    dependencies=[Depends(require_role([UserRole.ADMIN]))],
)


class CacheFlushBody(BaseModel):
    namespaces: Optional[List[str]] = None


@router.get("/stats")
def get_cache_stats():
    """Return live hit ratio, hit/miss counters, singleflight count, and namespace versions."""
    return cache_manager.stats()


@router.post("/flush")
def flush_cache(body: Optional[CacheFlushBody] = None):
    """Invalidate specific cache namespaces or all public namespaces."""
    targets = tuple(body.namespaces) if body and body.namespaces else ()
    invalidate_namespaces(*targets)
    return {
        "flushed": list(targets) if targets else "all",
        "stats": cache_manager.stats(),
    }
