import logging
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.config.database import get_db
from app.core.cache import cached_json_response, lazy_db_session
from app.models.enum import ListingStatus
from app.models.listing import Listing
from app.models.user import User
from app.schemas.stay_schema import (
    StayAvailabilitySearchRequest,
    StayAvailabilitySearchResponse,
    StayBookingCreate,
    StayBookingResponse,
    StayPropertyResponse,
)
from app.services.stay_inventory_service import StayInventoryService, _today_colombo
from app.repositories.stay_repo import StayRepository

router = APIRouter()
logger = logging.getLogger("app.stays")


def get_stay_inventory_service(db: Session = Depends(get_db)) -> StayInventoryService:
    return StayInventoryService(db)


@router.get("/public/listing/{listing_id}", response_model=StayPropertyResponse, response_model_by_alias=True)
async def get_stay_by_listing(listing_id: str, request: Request):
    """Public stay property detail, room types, discounts & rate plans (zero-DB on cache HIT)."""
    clean_id = (listing_id or "").strip()

    def _load() -> StayPropertyResponse:
        with lazy_db_session(request) as db:
            repo = StayRepository(db)
            property_record = repo.get_by_id(clean_id)
            if not property_record:
                listing = db.query(Listing).filter(Listing.id == clean_id).first()
                if listing:
                    if listing.status != ListingStatus.PUBLISHED or listing.is_active is not True:
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail="Stay property not found for this listing",
                        )
                    try:
                        property_record = repo.create_from_listing(listing.vendor_id, clean_id)
                    except Exception as exc:
                        logger.warning("Failed to backfill StayProperty for listing_id=%s: %s", clean_id, exc)

            if not property_record:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Stay property not found for this listing",
                )

            linked_listing = db.get(Listing, property_record.listing_id) if property_record.listing_id else None
            if linked_listing is not None:
                if linked_listing.status != ListingStatus.PUBLISHED or linked_listing.is_active is not True:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Stay property not found for this listing",
                    )
            elif str(property_record.status or "").lower() not in {"approved", "published"}:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Stay property not found for this listing",
                )
            return StayPropertyResponse.model_validate(property_record)

    return await cached_json_response(
        "stays",
        f"public:{clean_id}",
        ttl_seconds=180.0,
        loader=_load,
        cache_control="public, max-age=30, stale-while-revalidate=60",
    )


@router.post("/availability", response_model=StayAvailabilitySearchResponse, response_model_by_alias=True)
def search_stay_availability(
    payload: StayAvailabilitySearchRequest,
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    try:
        return service.search_availability(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/bookings", response_model=StayBookingResponse, response_model_by_alias=True, status_code=status.HTTP_201_CREATED)
def create_stay_booking(
    payload: StayBookingCreate,
    current_user: User = Depends(get_current_user),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    if payload.check_in_date < _today_colombo():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Check-in date ({payload.check_in_date.isoformat()}) cannot be in the past",
        )
    try:
        booking = service.create_booking(payload, user_id=current_user.id)
        return StayBookingResponse.model_validate(booking)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
