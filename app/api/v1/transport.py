from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, status, BackgroundTasks
from sqlalchemy.orm import Session
from typing import List

from app.api.deps import get_current_user
from app.config.database import get_db
from app.core.cache import cached_json_response, lazy_db_session
from app.models.user import User
from app.core.logging import logger
from app.services.transport_service import TransportService
from app.integrations.email_provider import email_provider
from app.schemas.transport_schema import (
    TransportEstimateRequest,
    TransportEstimateResponse,
    TransportBookingCreate,
    TransportBookingResponse,
    VehicleCategoryResponse,
    TransportLocationSuggestion,
    TransportBookingDetailResponse,
    TransportBookingCancelRequest,
)

router = APIRouter()
def get_transport_service(db: Session = Depends(get_db)) -> TransportService:
    return TransportService(db)


def send_transport_notification_email(booking: TransportBookingDetailResponse):
    """Background task to send transport booking notification email to business team"""
    try:
        success = email_provider.send_transport_booking_notification(booking)
        if success:
            logger.info(f"Business notification email sent for transport booking {booking.booking_reference}")
        else:
            logger.error(f"Failed to send business notification email for transport booking {booking.booking_reference}")
    except Exception as e:
        logger.error(f"Error sending transport business notification email: {str(e)}")


def send_transport_customer_confirmation_email(booking: TransportBookingDetailResponse):
    """Background task to send transport booking confirmation email to customer"""
    try:
        success = email_provider.send_transport_booking_customer_confirmation(booking)
        if success:
            logger.info(f"Customer confirmation email sent for transport booking {booking.booking_reference} to {booking.customer_email}")
        else:
            logger.error(f"Failed to send customer confirmation email for transport booking {booking.booking_reference}")
    except Exception as e:
        logger.error(f"Error sending transport customer confirmation email: {str(e)}")


@router.get("/categories", response_model=List[VehicleCategoryResponse])
async def list_active_vehicle_categories(request: Request):
    """Get all active vehicle categories for transport (zero-DB on cache HIT)."""
    def _load() -> List[VehicleCategoryResponse]:
        with lazy_db_session(request) as db:
            rows = TransportService(db).list_active_categories()
            return [VehicleCategoryResponse.model_validate(r) for r in rows]

    return await cached_json_response(
        "transport",
        "categories:active",
        ttl_seconds=600.0,
        loader=_load,
        cache_control="public, max-age=120, stale-while-revalidate=300",
    )


@router.get("/locations/search", response_model=List[TransportLocationSuggestion])
async def search_transport_locations(q: str, request: Request):
    """Search Sri Lanka pickup/dropoff locations via Geoapify (cached per normalized query)."""
    clean_q = (q or "").strip()
    if len(clean_q) < 2:
        return []

    async def _load() -> List[TransportLocationSuggestion]:
        with lazy_db_session(request) as db:
            return await TransportService(db).search_locations(clean_q)

    return await cached_json_response(
        "transport_geo",
        f"q:{clean_q.lower()}",
        ttl_seconds=1800.0,
        loader=_load,
        cache_control="public, max-age=300",
        is_async_loader=True,
    )

@router.post("/quote", response_model=TransportEstimateResponse)
async def get_transport_quote(
    request: TransportEstimateRequest,
    transport_service: TransportService = Depends(get_transport_service)
):
    """
    Get transport distance and price estimates (quote) for different vehicle categories.
    """
    try:
        return await transport_service.get_estimates(request)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while calculating quote"
        )

@router.post("/bookings", response_model=TransportBookingResponse, status_code=status.HTTP_201_CREATED)
def create_transport_booking(
    booking_data: TransportBookingCreate,
    background_tasks: BackgroundTasks,
    transport_service: TransportService = Depends(get_transport_service)
):
    """
    Create a new transport booking.

    This endpoint:
    1. Creates the transport booking record in the database
    2. Sends a notification email to the admin/business team (background task)
    3. Sends a confirmation email to the customer (background task)
    4. Returns the booking reference and status
    """
    # The client sends the quoted prices, so check what we can verify here and
    # return a specific 4xx instead of letting it fall into the generic 500 below.
    category = transport_service.get_category(booking_data.vehicle_category_id)
    if not category or not category.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This vehicle is no longer available. Please choose another vehicle."
        )
    if booking_data.passengers_count < 1 or booking_data.passengers_count > category.passenger_capacity:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{category.name} seats up to {category.passenger_capacity} passengers."
        )
    if booking_data.luggage_count < 0 or booking_data.luggage_count > category.luggage_capacity:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{category.name} carries up to {category.luggage_capacity} bags."
        )
    if booking_data.travel_date < date.today():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The pickup date has already passed. Please choose a future date."
        )
    # Re-derive fare from vehicle category rate card (SRV-PRC-03)
    dist = Decimal(str(booking_data.distance_km))
    expected_route_price = category.base_fare + (dist * category.price_per_km)
    if expected_route_price < category.minimum_fare:
        expected_route_price = category.minimum_fare

    if abs(booking_data.route_price - expected_route_price) > Decimal("1.00"):
        # Enforce server-side rate card
        booking_data.base_fare = category.base_fare
        booking_data.price_per_km = category.price_per_km
        booking_data.route_price = expected_route_price
        booking_data.total_price = expected_route_price + booking_data.extra_charges


    try:
        booking = transport_service.create_booking(booking_data)

        # Fetch detailed booking (with vehicle category relation) for email templates
        detailed_booking = transport_service.get_booking_by_id(booking.id)
        if detailed_booking:
            detailed_response = TransportBookingDetailResponse.model_validate(detailed_booking, from_attributes=True)
            # Dispatch dual email notifications as background tasks
            background_tasks.add_task(send_transport_notification_email, detailed_response)        # Admin/Business team
            background_tasks.add_task(send_transport_customer_confirmation_email, detailed_response)  # Customer
            logger.info(f"Transport booking created: {booking.booking_reference} — email tasks queued")
        else:
            logger.warning(f"Transport booking created ({booking.booking_reference}) but could not fetch details for email dispatch")

        return TransportBookingResponse(
            id=booking.id,
            booking_reference=booking.booking_reference,
            booking_status=booking.booking_status,
            payment_status=booking.payment_status
        )
    except Exception as e:
        logger.error(f"Error creating transport booking: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create transport booking"
        )

@router.get("/bookings/me", response_model=List[TransportBookingDetailResponse], response_model_exclude={"__all__": {"internal_notes"}})
def list_my_transport_bookings(
    current_user: User = Depends(get_current_user),
    service: TransportService = Depends(get_transport_service),
):
    """FLOW-6: the signed-in customer's own transfers (matched on account or booking email)."""
    return service.list_bookings_for_customer(current_user.id, current_user.email)


@router.post("/bookings/{booking_reference}/cancel", response_model=TransportBookingDetailResponse, response_model_exclude={"internal_notes"})
def cancel_my_transport_booking(
    booking_reference: str,
    body: TransportBookingCancelRequest,
    service: TransportService = Depends(get_transport_service),
):
    """FLOW-6: the guest cancels their own transfer. The email used to book must match."""
    booking = service.cancel_for_customer(booking_reference, body.email)
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No transfer found for that reference and email")
    return booking


@router.get(
    "/bookings/{booking_reference}",
    response_model=TransportBookingDetailResponse,
    response_model_exclude={"internal_notes", "customer_email", "customer_phone"},
)
def get_booking_by_reference(
    booking_reference: str,
    service: TransportService = Depends(get_transport_service)
):
    """
    Retrieve booking details using the booking reference.
    """
    booking = service.get_booking_by_reference(booking_reference)
    if not booking:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking not found"
        )
    return booking
