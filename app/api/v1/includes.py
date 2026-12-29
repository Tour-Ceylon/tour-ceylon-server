from typing import List
from uuid import UUID

from fastapi import APIRouter, Request

from app.core.cache import cached_json_response, lazy_db_session
from app.models.listingAddOn import ListingAddOn
from app.schemas.addon_schema import AddOnOut

router = APIRouter()


@router.get("/listing/{listing_id}", response_model=List[AddOnOut])
async def get_addons_by_listing(listing_id: UUID, request: Request):
    """Active add-ons for a listing (public: zero-DB on cache HIT)."""
    def _load() -> List[AddOnOut]:
        with lazy_db_session(request) as db:
            rows = (
                db.query(ListingAddOn)
                .filter(ListingAddOn.listing_id == listing_id, ListingAddOn.is_active.is_(True))
                .order_by(ListingAddOn.created_at)
                .all()
            )
            return [AddOnOut.model_validate(r) for r in rows]

    return await cached_json_response(
        "addons",
        f"listing:{listing_id}",
        ttl_seconds=300.0,
        loader=_load,
        cache_control="public, max-age=60, stale-while-revalidate=120",
    )
