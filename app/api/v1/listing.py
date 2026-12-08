from typing import List
from datetime import datetime
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Response, status, Query
from sqlalchemy.orm import Session
import math

from app.config.database import get_db
from app.core.cache import invalidate_listings_cache, public_listings_cache
from app.repositories.listing_repo import ListingRepository
from app.schemas.listing_schema import (
    ListingCreate,
    ListingUpdate,
    ListingResponse,
    ListingListResponse,
    ListingSearchParams,
)
from app.models.enum import CurrencyCode, ListingType, ListingStatus
from app.api.deps import require_role
from app.models.enum import UserRole

router = APIRouter()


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
def get_listings(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    is_active: bool | None = Query(None),
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get public listings with pagination."""

    page = skip // limit + 1
    search_params = ListingSearchParams(
        status=ListingStatus.PUBLISHED,
        is_active=True,
        page=page,
        per_page=limit,
    )
    listings, total = listing_repo.search(search_params)
    
    return ListingListResponse(
        listings=listings,
        total=total,
        page=skip // limit + 1,
        per_page=limit,
        total_pages=math.ceil(total / limit) if total > 0 else 0
    )


@router.get("/id/{listing_id}", response_model=ListingResponse)
def get_listing(
    listing_id: UUID,
    listing_repo: ListingRepository = Depends(get_listing_repository),
):
    """Get published public listing by ID"""

    listing = listing_repo.get_by_id(listing_id)
    if not listing or listing.status != ListingStatus.PUBLISHED or listing.is_active is not True:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listing not found"
        )
    return listing


@router.get("/search", response_model=ListingListResponse)
def search_listings_get(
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
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Search listings with filters (GET)"""
    cacheable = start_date is None and end_date is None
    cache_key = (
        f"search:{listing_type}:{destination_id}:{location}:{title}:"
        f"{base_currency}:{adults}:{children}:{rooms}:{page}:{per_page}"
    )
    if cacheable:
        cached = public_listings_cache.get(cache_key)
        if cached is not None:
            response.headers["Cache-Control"] = "public, max-age=15, stale-while-revalidate=30"
            response.headers["X-Cache"] = "HIT"
            return cached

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
        per_page=per_page
    )

    listings, total_count = listing_repo.search(search_params)

    result = ListingListResponse(
        listings=[ListingResponse.model_validate(item) for item in listings],
        total=total_count,
        page=page,
        per_page=per_page,
        total_pages=math.ceil(total_count / per_page) if total_count > 0 else 0
    )
    if cacheable:
        public_listings_cache.set(cache_key, result, ttl_seconds=30.0)
        response.headers["Cache-Control"] = "public, max-age=15, stale-while-revalidate=30"
        response.headers["X-Cache"] = "MISS"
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
    
    listing = listing_repo.deactivate(listing_id)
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
    
    listing = listing_repo.activate(listing_id)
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
    
    listing = listing_repo.deactivate(listing_id)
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


@router.get("/slug/{slug}", response_model=ListingResponse)
def get_listing_by_slug(
    slug: str,
    response: Response,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get listing by slug"""
    cache_key = f"listing:slug:{slug}"
    cached = public_listings_cache.get(cache_key)
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=15, stale-while-revalidate=30"
        response.headers["X-Cache"] = "HIT"
        return cached

    listing = listing_repo.get_by_slug(slug)
    if not listing or listing.status != ListingStatus.PUBLISHED or listing.is_active is not True:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listing not found"
        )

    result = ListingResponse.model_validate(listing)
    public_listings_cache.set(cache_key, result, ttl_seconds=30.0)
    response.headers["Cache-Control"] = "public, max-age=15, stale-while-revalidate=30"
    response.headers["X-Cache"] = "MISS"
    return result


@router.get("/{listing_id}", response_model=ListingResponse)
def get_listing(
    listing_id: UUID,
    response: Response,
    db: Session = Depends(get_db),
    listing_repo: ListingRepository = Depends(get_listing_repository)
):
    """Get published public listing by ID"""
    cache_key = f"listing:id:{listing_id}"
    cached = public_listings_cache.get(cache_key)
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=15, stale-while-revalidate=30"
        response.headers["X-Cache"] = "HIT"
        return cached

    listing = listing_repo.get_by_id(listing_id)
    if not listing or listing.status != ListingStatus.PUBLISHED or listing.is_active is not True:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listing not found"
        )

    result = ListingResponse.model_validate(listing)
    public_listings_cache.set(cache_key, result, ttl_seconds=30.0)
    response.headers["Cache-Control"] = "public, max-age=15, stale-while-revalidate=30"
    response.headers["X-Cache"] = "MISS"
    return result
