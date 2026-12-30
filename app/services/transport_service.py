import asyncio
import os
import secrets
import string
from datetime import datetime, time, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional
from uuid import UUID
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.models.transportRoute import TransportRoute
from app.models.vehicleCategory import VehicleCategory
from app.models.transportBooking import TransportBooking
from app.models.enum import AssignmentStatus
from app.core.logging import logger
from app.services.transport_dispatch import queue_unassignment_email, unassignment_notice
from app.integrations.geoapify import geoapify_routing_service
from app.integrations.google_maps import google_maps_service
from app.integrations.here_routing import here_routing_service
from app.integrations.local_distance import estimate_distance_matrix
from app.schemas.transport_schema import (
    TransportEstimateRequest,
    TransportEstimateResponse,
    VehicleEstimate,
    TransportBookingCreate,
    TransportBookingResponse
)

ALLOWED_TRANSPORT_TRANSITIONS = {
    "pending": {"confirmed", "cancelled"},
    "confirmed": {"in_progress", "completed", "cancelled"},
    "in_progress": {"completed", "cancelled"},
    "completed": set(),
    "cancelled": set(),
}

# Shown to customers and admins, so it carries no error text.
REFUND_WARNING = (
    "The booking is cancelled, but the refund could not be processed automatically. "
    "Our team needs to follow up on it."
)


class TransportService:
    def __init__(self, db: Session):
        self.db = db

    async def get_distance_info(
        self,
        pickup_location: str,
        destination_location: str,
        pickup_lat: Optional[Decimal] = None,
        pickup_lng: Optional[Decimal] = None,
        destination_lat: Optional[Decimal] = None,
        destination_lng: Optional[Decimal] = None,
    ) -> Optional[dict]:
        """Distance and duration for a route, shared by quoting and booking so both price alike."""
        origin_coordinates = self._request_coordinates(pickup_lat, pickup_lng)
        destination_coordinates = self._request_coordinates(destination_lat, destination_lng)

        # Get distance and duration: cache -> Google Maps -> HERE Routing -> Geoapify -> local estimate.
        distance_info = None
        if origin_coordinates and destination_coordinates:
            distance_info = self._get_cached_route(
                pickup_location,
                destination_location,
                origin_coordinates,
                destination_coordinates,
            )

            if not distance_info:
                distance_info = await google_maps_service.get_route_by_coordinates(
                    origin_coordinates,
                    destination_coordinates,
                )
            if not distance_info:
                distance_info = await here_routing_service.get_route_by_coordinates(
                    origin_coordinates,
                    destination_coordinates,
                )
            if not distance_info:
                distance_info = await geoapify_routing_service.get_route_by_coordinates(
                    origin_coordinates,
                    destination_coordinates,
                )
            if distance_info:
                self._cache_route(
                    pickup_location,
                    destination_location,
                    origin_coordinates,
                    destination_coordinates,
                    distance_info,
                )

        if not distance_info:
            distance_info = await google_maps_service.get_distance_matrix(
                pickup_location,
                destination_location,
            )

        if not distance_info:
            distance_info = await here_routing_service.get_distance_matrix(
                pickup_location,
                destination_location,
            )

        if not distance_info:
            distance_info = await geoapify_routing_service.get_distance_matrix(
                pickup_location,
                destination_location,
            )

        if not distance_info:
            distance_info = estimate_distance_matrix(
                pickup_location,
                destination_location,
                origin_coordinates,
                destination_coordinates,
            )

        if not distance_info:
            return None

        # Two decimals is what the database and the route cache keep.
        return {**distance_info, "distance_km": round(float(distance_info["distance_km"]), 2)}

    @staticmethod
    def _route_price(category: VehicleCategory, distance_km: float) -> Decimal:
        """base_fare + distance * price_per_km, never below the minimum fare."""
        price = category.base_fare + (Decimal(str(distance_km)) * category.price_per_km)
        price = max(price, category.minimum_fare)
        return Decimal(price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @classmethod
    def _fare(
        cls,
        category: VehicleCategory,
        distance_km: float,
        pickup_location: str,
        destination_location: str,
        pickup_time: time,
    ) -> tuple[Decimal, Decimal]:
        """(route price, surcharges) for a trip. Quoting and booking both use this."""
        surcharges = Decimal("0.00")
        if any("airport" in place.lower() for place in (pickup_location, destination_location)):
            surcharges += category.airport_surcharge or 0
        # Night: pickup from 22:00 up to, but not including, 06:00.
        if pickup_time.hour >= 22 or pickup_time.hour < 6:
            surcharges += category.night_surcharge or 0
        return cls._route_price(category, distance_km), surcharges.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    async def get_estimates(self, request: TransportEstimateRequest) -> TransportEstimateResponse:
        # 1. Get distance and duration.
        distance_info = await self.get_distance_info(
            request.pickup_location,
            request.destination_location,
            request.pickup_lat,
            request.pickup_lng,
            request.destination_lat,
            request.destination_lng,
        )
        if not distance_info:
            raise ValueError("Could not calculate distance between locations")

        distance_km = distance_info["distance_km"]

        # 2. Fetch active vehicle categories
        categories = self.db.execute(
            select(VehicleCategory).filter(VehicleCategory.is_active == True).order_by(VehicleCategory.sort_order)
        ).scalars().all()

        estimates = []
        for cat in categories:
            route_price, surcharges = self._fare(
                cat, distance_km, request.pickup_location, request.destination_location, request.pickup_time
            )
            total_price = route_price + surcharges

            estimates.append(VehicleEstimate(
                category_id=cat.id,
                category_name=cat.name,
                category_slug=cat.slug,
                image_url=cat.image_url,
                passenger_capacity=cat.passenger_capacity,
                luggage_capacity=cat.luggage_capacity,
                features=cat.features or [],
                base_fare=cat.base_fare,
                price_per_km=cat.price_per_km,
                route_price=route_price,
                surcharges=surcharges,
                total_price=total_price,
                currency=cat.currency
            ))

        return TransportEstimateResponse(
            pickup_location=request.pickup_location,
            destination_location=request.destination_location,
            distance_km=distance_km,
            duration_minutes=distance_info["duration_minutes"],
            estimates=estimates
        )

    async def search_locations(self, query: str):
        return await geoapify_routing_service.search_locations(query)

    def create_booking(self, booking_data: TransportBookingCreate, user_id: Optional[UUID] = None) -> TransportBooking:
        # Generate unique booking reference
        reference = self._generate_reference()

        # Server-side authoritative pricing (SRV-PRC-03): distance and prices sent by the caller are ignored.
        cat = self.get_category(booking_data.vehicle_category_id)
        if not cat:
            raise HTTPException(
                status_code=400,
                detail="This vehicle is no longer available. Please choose another vehicle.",
            )
        # Called from a sync route (worker thread), so there is no running event loop here.
        distance_info = asyncio.run(
            self.get_distance_info(
                booking_data.pickup_location,
                booking_data.destination_location,
                booking_data.pickup_lat,
                booking_data.pickup_lng,
                booking_data.destination_lat,
                booking_data.destination_lng,
            )
        )
        if not distance_info:
            raise HTTPException(
                status_code=400,
                detail="We could not work out the distance for this route. "
                "Please choose the pickup and destination from the suggestions.",
            )
        route_price, extra = self._fare(
            cat,
            distance_info["distance_km"],
            booking_data.pickup_location,
            booking_data.destination_location,
            booking_data.pickup_time,
        )

        db_booking = TransportBooking(
            booking_reference=reference,
            user_id=user_id,
            vehicle_category_id=booking_data.vehicle_category_id,
            
            customer_name=booking_data.customer_name,
            customer_email=booking_data.customer_email,
            customer_phone=booking_data.customer_phone,
            customer_country=booking_data.customer_country,
            
            pickup_location=booking_data.pickup_location,
            pickup_lat=booking_data.pickup_lat,
            pickup_lng=booking_data.pickup_lng,
            
            destination_location=booking_data.destination_location,
            destination_lat=booking_data.destination_lat,
            destination_lng=booking_data.destination_lng,
            
            distance_km=Decimal(str(distance_info["distance_km"])),
            estimated_duration_minutes=distance_info["duration_minutes"],
            
            travel_date=booking_data.travel_date,
            pickup_time=booking_data.pickup_time,
            
            passengers_count=booking_data.passengers_count,
            luggage_count=booking_data.luggage_count,
            special_requests=booking_data.special_requests,
            
            base_fare=cat.base_fare,
            price_per_km=cat.price_per_km,
            route_price=route_price,
            extra_charges=extra,
            total_price=route_price + extra,
            currency=cat.currency,
            
            booking_status="pending",
            payment_status="unpaid"
        )
        
        self.db.add(db_booking)
        self.db.commit()
        self.db.refresh(db_booking)
        
        return db_booking

    def _generate_reference(self) -> str:
        timestamp = datetime.now().strftime("%Y%m%d")
        random_str = ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(12))
        return f"TR-{timestamp}-{random_str}"

    def _request_coordinates(
        self,
        lat: Optional[Decimal],
        lng: Optional[Decimal],
    ) -> Optional[tuple[float, float]]:
        if lat is None or lng is None:
            return None
        return float(lat), float(lng)

    def _get_cached_route(
        self,
        pickup_name: str,
        destination_name: str,
        pickup: tuple[float, float],
        destination: tuple[float, float],
    ) -> Optional[dict]:
        try:
            route = self.db.execute(
                select(TransportRoute)
                .filter(
                    TransportRoute.pickup_place_name == pickup_name,
                    TransportRoute.destination_place_name == destination_name,
                    TransportRoute.pickup_lat == Decimal(str(round(pickup[0], 6))),
                    TransportRoute.pickup_lng == Decimal(str(round(pickup[1], 6))),
                    TransportRoute.destination_lat == Decimal(str(round(destination[0], 6))),
                    TransportRoute.destination_lng == Decimal(str(round(destination[1], 6))),
                )
                .order_by(TransportRoute.updated_at.desc())
            ).scalars().first()
        except SQLAlchemyError:
            self.db.rollback()
            return None

        if not route or route.distance_km is None or route.estimated_duration_minutes is None:
            return None

        return {
            "distance_km": float(route.distance_km),
            "distance_text": f"{float(route.distance_km):.1f} km",
            "duration_minutes": route.estimated_duration_minutes,
            "duration_text": f"{route.estimated_duration_minutes} mins",
        }

    def _cache_route(
        self,
        pickup_name: str,
        destination_name: str,
        pickup: tuple[float, float],
        destination: tuple[float, float],
        distance_info: Optional[dict],
    ) -> None:
        if not distance_info:
            return

        try:
            route = TransportRoute(
                pickup_place_name=pickup_name,
                destination_place_name=destination_name,
                pickup_lat=Decimal(str(round(pickup[0], 6))),
                pickup_lng=Decimal(str(round(pickup[1], 6))),
                destination_lat=Decimal(str(round(destination[0], 6))),
                destination_lng=Decimal(str(round(destination[1], 6))),
                distance_km=Decimal(str(round(float(distance_info["distance_km"]), 2))),
                estimated_duration_minutes=int(distance_info["duration_minutes"]),
                is_popular_route=False,
            )
            self.db.add(route)
            self.db.commit()
        except SQLAlchemyError:
            self.db.rollback()

    # --- Category Management (Admin) ---

    def list_all_categories(self) -> List[VehicleCategory]:
        return self.db.execute(
            select(VehicleCategory).order_by(VehicleCategory.sort_order)
        ).scalars().all()

    def create_category(self, data: dict) -> VehicleCategory:
        db_cat = VehicleCategory(**data)
        self.db.add(db_cat)
        self.db.commit()
        self.db.refresh(db_cat)
        return db_cat

    def category_slug_taken(self, slug: Optional[str], exclude_id: Optional[UUID] = None) -> bool:
        query = select(VehicleCategory.id).filter(VehicleCategory.slug == slug)
        if exclude_id is not None:
            query = query.filter(VehicleCategory.id != exclude_id)
        return self.db.execute(query).first() is not None

    def get_category(self, category_id: UUID) -> Optional[VehicleCategory]:
        return self.db.get(VehicleCategory, category_id)

    def update_category(self, category_id: UUID, data: dict) -> Optional[VehicleCategory]:
        db_cat = self.get_category(category_id)
        if not db_cat:
            return None
        
        for key, value in data.items():
            setattr(db_cat, key, value)
        
        self.db.commit()
        self.db.refresh(db_cat)
        return db_cat

    def delete_category(self, category_id: UUID) -> bool:
        db_cat = self.get_category(category_id)
        if not db_cat:
            return False
        
        # Soft delete by deactivating
        db_cat.is_active = False
        self.db.commit()
        return True

    # --- Booking Management (Admin) ---

    def list_all_bookings(self) -> List[TransportBooking]:
        return self.db.execute(
            select(TransportBooking).order_by(TransportBooking.created_at.desc())
        ).scalars().all()

    def get_booking_by_id(self, booking_id: UUID) -> Optional[TransportBooking]:
        return self.db.get(TransportBooking, booking_id)

    def update_booking_status(
        self,
        booking_id: UUID,
        status: str,
        background_tasks: Optional[BackgroundTasks] = None,
    ) -> Optional[TransportBooking]:
        db_booking = self.get_booking_by_id(booking_id)
        if not db_booking:
            return None
        
        curr_status = (db_booking.booking_status or "pending").lower()
        target_status = status.lower()
        if curr_status != target_status:
            allowed = ALLOWED_TRANSPORT_TRANSITIONS.get(curr_status, set())
            if target_status not in allowed:
                raise HTTPException(
                    status_code=409,
                    detail=f"Cannot transition transport booking status from {curr_status} to {target_status}."
                )

            paid_notice = None
            if target_status == "confirmed" and curr_status == "pending":
                from app.payments import service as payment_service
                from app.payments.constants import TargetType
                from app.payments.errors import PaymentError

                try:
                    paid_notice = payment_service.capture_for_target(
                        self.db, TargetType.TRANSPORT_BOOKING.value, db_booking.id
                    )
                except PaymentError as exc:
                    raise HTTPException(status_code=502, detail=exc.detail)

            notice = None
            if target_status == "cancelled":
                if db_booking.driver_id is not None:
                    notice = unassignment_notice(db_booking, db_booking.driver)
                db_booking.driver_id = None
                db_booking.assignment_status = AssignmentStatus.UNASSIGNED.value

            db_booking.booking_status = target_status
            self.db.commit()
            self.db.refresh(db_booking)
            queue_unassignment_email(background_tasks, notice)

            if paid_notice is not None:
                from app.payments import notifications as payment_notifications

                payment_notifications.send_paid_notice(paid_notice)
            elif target_status == "cancelled":
                warning = self._refund_cancelled_booking(db_booking)
                if warning:
                    db_booking.refund_warning = warning
        return db_booking

    def _refund_cancelled_booking(self, booking: TransportBooking) -> Optional[str]:
        """Release or refund the payment. Returns a warning when the money is still with us."""
        from app.payments import notifications as payment_notifications
        from app.payments import service as payment_service
        from app.payments.constants import TargetType, VoidReason
        from app.payments.repository import PaymentRepository

        booking_id, reference = booking.id, booking.booking_reference
        target_type = TargetType.TRANSPORT_BOOKING.value
        try:
            release_notice = payment_service.refund_for_target(
                self.db,
                target_type,
                booking_id,
                reason=VoidReason.REJECTED,
                full_refund=True,
                raise_on_failure=True,
            )
            if release_notice is None:
                # A failed hold release or an unconfigured gateway returns None instead of raising.
                payments = PaymentRepository(self.db)
                if payments.get_held_for_target(target_type, booking_id) or payments.get_succeeded_for_target(
                    target_type, booking_id
                ):
                    raise RuntimeError("The payment is still held or captured")
        except Exception as exc:
            self.db.rollback()
            logger.error("Refund failed for cancelled transport booking %s: %s", reference, exc)
            self._append_internal_note(
                booking,
                f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC] Refund failed when this booking "
                "was cancelled. Refund it manually.",
            )
            return REFUND_WARNING

        if release_notice is not None:
            try:
                payment_notifications.send_release_notice(release_notice)
            except Exception as exc:
                logger.error("Could not send refund notice for %s: %s", reference, exc)
        return None

    def _append_internal_note(self, booking: TransportBooking, line: str) -> None:
        try:
            booking.internal_notes = f"{(booking.internal_notes or '').rstrip()}\n{line}".lstrip()
            self.db.commit()
            self.db.refresh(booking)
        except SQLAlchemyError as exc:
            self.db.rollback()
            logger.error("Could not add a note to transport booking %s: %s", booking.booking_reference, exc)

    def update_booking_notes(self, booking_id: UUID, notes: str) -> Optional[TransportBooking]:
        db_booking = self.get_booking_by_id(booking_id)
        if not db_booking:
            return None
        
        db_booking.internal_notes = notes
        self.db.commit()
        self.db.refresh(db_booking)
        return db_booking

    # --- Customer self-service (FLOW-6) ---

    # A customer can cancel until the driver is on the way.
    CUSTOMER_CANCEL_BLOCKED_ASSIGNMENT = {"en_route", "arrived", "in_progress", "completed"}

    def list_bookings_for_customer(self, user_id: UUID, email: str) -> List[TransportBooking]:
        from sqlalchemy import func, or_

        return self.db.execute(
            select(TransportBooking)
            .filter(
                or_(
                    TransportBooking.user_id == user_id,
                    func.lower(TransportBooking.customer_email) == (email or "").strip().lower(),
                )
            )
            .order_by(TransportBooking.created_at.desc())
        ).scalars().all()

    def cancel_for_customer(
        self,
        reference: str,
        email: str,
        background_tasks: Optional[BackgroundTasks] = None,
    ) -> Optional[TransportBooking]:
        """Cancel the guest's own transfer. None when reference and email don't match."""
        booking = self.get_booking_by_reference(reference)
        if not booking or (booking.customer_email or "").strip().lower() != (email or "").strip().lower():
            return None
        if (booking.booking_status or "").lower() == "cancelled":
            return booking
        if (booking.assignment_status or "").lower() in self.CUSTOMER_CANCEL_BLOCKED_ASSIGNMENT or (
            (booking.booking_status or "").lower() in {"completed", "in_progress"}
        ):
            raise HTTPException(
                status_code=409,
                detail="This transfer is already under way. Please contact support to change or cancel it.",
            )
        return self.update_booking_status(booking.id, "cancelled", background_tasks)

    # --- Public API methods ---

    def list_active_categories(self) -> List[VehicleCategory]:
        return self.db.execute(
            select(VehicleCategory).filter(VehicleCategory.is_active == True).order_by(VehicleCategory.sort_order)
        ).scalars().all()

    def get_booking_by_reference(self, reference: str) -> Optional[TransportBooking]:
        return self.db.execute(
            select(TransportBooking).filter(TransportBooking.booking_reference == reference)
        ).scalar_one_or_none()


