from typing import List
from datetime import datetime
from urllib.parse import urlparse, unquote
from uuid import UUID
import re
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy.orm import Session
import math

from app.config.database import get_db
from app.core.cache import cached_json_response, invalidate_listings_cache, lazy_db_session, public_listings_cache
from app.repositories.listing_repo import ListingRepository
from app.schemas.listing_schema import (
    ListingCreate,
    ListingUpdate,
    ListingResponse,
    ListingListResponse,
    ListingSearchParams,
)
from app.models.enum import CurrencyCode, ListingType, ListingStatus
from app.api.deps import get_current_user, require_role
from app.models.enum import UserRole

router = APIRouter()

_ALLOWED_MAPS_HOSTS = {
    "maps.app.goo.gl",
    "goo.gl",
    "www.google.com",
    "google.com",
    "maps.google.com",
    "www.google.lk",
    "google.lk",
}


class ResolveMapsLinkRequest(BaseModel):
    url: str


def _is_allowed_maps_url(raw_url: str) -> bool:
    try:
        parsed = urlparse(raw_url.strip())
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    return host in _ALLOWED_MAPS_HOSTS


def _extract_coords_from_text(text: str) -> tuple[float, float] | None:
    decoded = unquote(text or "")
    patterns = [
        r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)",
        r"@(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)",
        r"[?&](?:q|query|ll|destination)=(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)",
        r"/search/(-?\d+(?:\.\d+)?),\s*\+?(-?\d+(?:\.\d+)?)",
    ]
    for pattern in patterns:
        match = re.search(pattern, decoded, re.IGNORECASE)
        if match:
            lat, lng = float(match.group(1)), float(match.group(2))
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                return (round(lat, 6), round(lng, 6))
    return None


@router.post("/resolve-maps-link")
def resolve_google_maps_link(
    payload: ResolveMapsLinkRequest,
    _user=Depends(get_current_user),
):
    """Safely resolve a Google Maps short or full URL to latitude & longitude."""
    url = (payload.url or "").strip()
    if not _is_allowed_maps_url(url):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please provide a valid https:// Google Maps link.",
        )

    direct = _extract_coords_from_text(url)
    if direct:
        return {"lat": f"{direct[0]:.6f}", "lng": f"{direct[1]:.6f}", "resolvedUrl": url}

    current_url = url
    try:
        with httpx.Client(follow_redirects=False, timeout=6.0) as client:
            for _ in range(5):
                resp = client.get(
                    current_url,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; TravelReadyTours/1.0)"},
                )
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        break
                    if not _is_allowed_maps_url(location):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Redirect target is not a valid Google Maps URL.",
                        )
                    current_url = location
                    coords = _extract_coords_from_text(current_url)
                    if coords:
                        return {"lat": f"{coords[0]:.6f}", "lng": f"{coords[1]:.6f}", "resolvedUrl": current_url}
                else:
                    coords = _extract_coords_from_text(current_url) or _extract_coords_from_text(resp.text[:8000])
                    if coords:
                        return {"lat": f"{coords[0]:.6f}", "lng": f"{coords[1]:.6f}", "resolvedUrl": current_url}
                    break
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not reach Google Maps to resolve this link.",
        )

    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="No coordinates found in this Google Maps link. Try copying the full URL or right-click → copy coordinates.",
    )


def get_listing_repository(db: Session = Depends(get_db)) -> ListingRepository:
    """Dependency to get listing repository"""
    return ListingRepository(db)


@router.post("/", dependencies=[Depends(require_role([UserRole.ADMIN]))], response_model=ListingResponse, status_code=status.HTTP_201_CREATED)
def create_listing(
    listing_data: ListingCreate,
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Create a new listing"""
    
    # Check if listing with slug already exists
    if listing_data.slug and listing_repo.exists_by_slug(listing_data.slug):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Listing with this slug already exists"
        )
    
    try:
        listing = listing_repo.create(listing_data)
        invalidate_listings_cache()
        return listing
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create listing"
        )


@router.get("/", response_model=ListingListResponse)
async def get_listings(
    request: Request,
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    is_active: bool | None = Query(None),
):
    """Get public listings with pagination (zero-DB on cache HIT)."""
    page = skip // limit + 1
    cache_key = f"list:{skip}:{limit}"

    def _load() -> ListingListResponse:
        with lazy_db_session(request) as db:
            repo = ListingRepository(db)
            search_params = ListingSearchParams(
                status=ListingStatus.PUBLISHED,
                is_active=True,
                page=page,
                per_page=limit,
            )
            listings, total = repo.search(search_params)
            return ListingListResponse(
                listings=[ListingResponse.model_validate(item) for item in listings],
                total=total,
                page=page,
                per_page=limit,
                total_pages=math.ceil(total / limit) if total > 0 else 0,
            )

    return await cached_json_response(
        "listings",
        cache_key,
        ttl_seconds=120.0,
        loader=_load,
        cache_control="public, max-age=30, stale-while-revalidate=60",
    )


@router.get("/id/{listing_id}", response_model=ListingResponse)
async def get_listing_by_id_path(listing_id: UUID, request: Request):
    """Get published public listing by ID (zero-DB on cache HIT)."""
    return await _get_cached_listing_by_id(listing_id, request)


@router.get("/search", response_model=ListingListResponse)
async def search_listings_get(
    request: Request,
    response: Response,
    listing_type: ListingType | None = Query(None),
    destination_id: UUID | None = Query(None),
    location: str | None = Query(None),
    title: str | None = Query(None),
    base_currency: CurrencyCode | None = Query(None),
    status: ListingStatus | None = Query(None),
    is_active: bool | None = Query(None),
    start_date: datetime | None = Query(None),
    end_date: datetime | None = Query(None),
    adults: int | None = Query(None),
    children: int | None = Query(None),
    rooms: int | None = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
):
    """Search listings with filters (GET; zero-DB on cache HIT when date-agnostic)."""
    cacheable = start_date is None and end_date is None
    lt_val = listing_type.value if hasattr(listing_type, "value") else listing_type
    cur_val = base_currency.value if hasattr(base_currency, "value") else base_currency
    cache_key = (
        f"search:{lt_val}:{destination_id}:{(location or '').strip().lower()}:"
        f"{(title or '').strip().lower()}:{cur_val}:{adults}:{children}:{rooms}:{page}:{per_page}"
    )

    def _load() -> ListingListResponse:
        with lazy_db_session(request) as db:
            repo = ListingRepository(db)
            search_params = ListingSearchParams(
                listing_type=listing_type,
                destination_id=destination_id,
                location=location,
                title=title,
                base_currency=base_currency,
                status=ListingStatus.PUBLISHED,
                is_active=True,
                start_date=start_date,
                end_date=end_date,
                adults=adults,
                children=children,
                rooms=rooms,
                page=page,
                per_page=per_page,
            )
            listings, total_count = repo.search(search_params)
            return ListingListResponse(
                listings=[ListingResponse.model_validate(item) for item in listings],
                total=total_count,
                page=page,
                per_page=per_page,
                total_pages=math.ceil(total_count / per_page) if total_count > 0 else 0,
            )

    if cacheable:
        return await cached_json_response(
            "listings",
            cache_key,
            ttl_seconds=300.0,
            loader=_load,
            cache_control="public, max-age=30, stale-while-revalidate=60",
        )

    result = await run_in_threadpool(_load)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Cache"] = "BYPASS"
    return result


@router.post("/search", response_model=ListingListResponse)
def search_listings(
    search_params: ListingSearchParams,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Search public listings with filters (POST)"""

    search_params.status = ListingStatus.PUBLISHED
    search_params.is_active = True
    listings, total_count = listing_repo.search(search_params)
    
    return ListingListResponse(
        listings=listings,
        total=total_count,
        page=search_params.page,
        per_page=search_params.per_page,
        total_pages=math.ceil(total_count / search_params.per_page) if total_count > 0 else 0
    )


@router.put("/{listing_id}", dependencies=[Depends(require_role([UserRole.ADMIN]))], response_model=ListingResponse)
def update_listing(
    listing_id: UUID,
    listing_data: ListingUpdate,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Update listing by ID"""
    
    # Check if listing exists
    existing_listing = listing_repo.get_by_id(listing_id)
    if not existing_listing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listing not found"
        )
    
    # Check if slug is being updated and already exists
    if listing_data.slug and listing_repo.exists_by_slug(listing_data.slug, exclude_listing_id=listing_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Listing with this slug already exists"
        )
    
    try:
        updated_listing = listing_repo.update(listing_id, listing_data)
        invalidate_listings_cache()
        return updated_listing
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update listing"
        )


@router.delete("/{listing_id}", dependencies=[Depends(require_role([UserRole.ADMIN]))], status_code=status.HTTP_204_NO_CONTENT)
def delete_listing(
    listing_id: UUID,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Delete listing by ID (hard delete)"""
    
    success = listing_repo.delete(listing_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listing not found"
        )
    invalidate_listings_cache()


@router.patch("/{listing_id}/archive", dependencies=[Depends(require_role([UserRole.ADMIN]))], response_model=ListingResponse)
def archive_listing(
    listing_id: UUID,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Archive listing (soft delete)"""
    
    listing = listing_repo.deactivate(listing_id, status=ListingStatus.ARCHIVED)
    if not listing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listing not found"
        )
    invalidate_listings_cache()
    return listing


@router.patch("/{listing_id}/publish", dependencies=[Depends(require_role([UserRole.ADMIN]))], response_model=ListingResponse)
def publish_listing(
    listing_id: UUID,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Publish (activate) listing"""
    
    listing = listing_repo.activate(listing_id, status=ListingStatus.PUBLISHED)
    if not listing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listing not found"
        )
    invalidate_listings_cache()
    return listing


@router.patch("/{listing_id}/draft", dependencies=[Depends(require_role([UserRole.ADMIN]))], response_model=ListingResponse)
def draft_listing(
    listing_id: UUID,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Set listing to draft (deactivate)"""
    
    listing = listing_repo.deactivate(listing_id, status=ListingStatus.DRAFT)
    if not listing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listing not found"
        )
    invalidate_listings_cache()
    return listing


@router.get("/type/{listing_type}", response_model=List[ListingResponse])
def get_listings_by_type(
    listing_type: ListingType,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get all listings by type"""
    
    listings = listing_repo.get_by_type(listing_type)
    return listings


@router.get("/active", response_model=List[ListingResponse])
def get_active_listings(
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get all active listings"""
    
    listings = listing_repo.get_active()
    return listings


@router.get("/inactive", dependencies=[Depends(require_role([UserRole.ADMIN]))], response_model=List[ListingResponse])
def get_inactive_listings(
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get all inactive listings"""
    
    listings = listing_repo.get_inactive()
    return listings


@router.get("/city/{city}", response_model=List[ListingResponse])
def get_listings_by_city(
    city: str,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get all listings by city"""
    
    listings = listing_repo.get_by_location_city(city)
    return listings


@router.get("/district/{district}", response_model=List[ListingResponse])
def get_listings_by_district(
    district: str,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get all listings by district"""
    
    listings = listing_repo.get_by_location_district(district)
    return listings


@router.get("/currency/{currency}", response_model=List[ListingResponse])
def get_listings_by_currency(
    currency: CurrencyCode,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get all listings by currency"""
    
    listings = listing_repo.get_by_currency(currency)
    return listings


@router.get("/location/search", response_model=List[ListingResponse])
def search_listings_by_location(
    latitude: float = Query(..., description="Latitude coordinate"),
    longitude: float = Query(..., description="Longitude coordinate"),
    radius_km: float = Query(10.0, ge=0.1, le=100.0, description="Search radius in kilometers"),
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Search listings by geographic proximity"""
    
    listings = listing_repo.search_by_location(latitude, longitude, radius_km)
    return listings


@router.get("/stats/overview", dependencies=[Depends(require_role([UserRole.ADMIN]))])
def get_listing_stats(
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get listing count statistics"""
    
    type_counts = listing_repo.count_by_type()
    currency_counts = listing_repo.count_by_currency()
    
    active_count = listing_repo.count_active()
    inactive_count = listing_repo.count_inactive()
    
    return {
        "type_distribution": type_counts,
        "currency_distribution": currency_counts,
        "active_listings": active_count,
        "inactive_listings": inactive_count,
        "total_listings": active_count + inactive_count
    }


async def _get_cached_listing_by_id(listing_id: UUID, request: Request | None = None) -> Response:
    def _load() -> ListingResponse:
        with lazy_db_session(request) as db:
            listing = ListingRepository(db).get_by_id(listing_id)
            if not listing or listing.status != ListingStatus.PUBLISHED or listing.is_active is not True:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Listing not found",
                )
            return ListingResponse.model_validate(listing)

    return await cached_json_response(
        "listings",
        f"id:{listing_id}",
        ttl_seconds=180.0,
        loader=_load,
        cache_control="public, max-age=30, stale-while-revalidate=60",
    )


@router.get("/slug/{slug}", response_model=ListingResponse)
async def get_listing_by_slug(slug: str, request: Request):
    """Get listing by slug (zero-DB on cache HIT)."""
    clean_slug = (slug or "").strip()

    def _load() -> ListingResponse:
        with lazy_db_session(request) as db:
            listing = ListingRepository(db).get_by_slug(clean_slug)
            if not listing or listing.status != ListingStatus.PUBLISHED or listing.is_active is not True:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Listing not found",
                )
            return ListingResponse.model_validate(listing)

    return await cached_json_response(
        "listings",
        f"slug:{clean_slug}",
        ttl_seconds=180.0,
        loader=_load,
        cache_control="public, max-age=30, stale-while-revalidate=60",
    )


@router.get("/{listing_id}", response_model=ListingResponse)
async def get_listing(listing_id: UUID, request: Request):
    """Get published public listing by ID (zero-DB on cache HIT)."""
    return await _get_cached_listing_by_id(listing_id, request)
