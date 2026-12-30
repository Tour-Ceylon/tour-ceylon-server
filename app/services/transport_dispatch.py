"""Rules and notices for putting a driver on, or taking a driver off, a transport booking."""
from datetime import datetime, timedelta
from typing import Optional

from fastapi import BackgroundTasks, HTTPException, status
from sqlalchemy.orm import Session

from app.core.logging import logger
from app.integrations.email_provider import email_provider
from app.models.driver import Driver
from app.models.enum import AssignmentStatus
from app.models.transportBooking import TransportBooking

CLOSED_BOOKING_STATUSES = {"cancelled", "completed"}

# Once the driver is on the way, the trip cannot be handed to anyone else.
LOCKED_ASSIGNMENT_STATUSES = {
    AssignmentStatus.EN_ROUTE.value,
    AssignmentStatus.ARRIVED.value,
    AssignmentStatus.IN_PROGRESS.value,
    AssignmentStatus.COMPLETED.value,
}

ACTIVE_ASSIGNMENT_STATUSES = [
    AssignmentStatus.ASSIGNED.value,
    AssignmentStatus.ACKNOWLEDGED.value,
    AssignmentStatus.EN_ROUTE.value,
    AssignmentStatus.ARRIVED.value,
    AssignmentStatus.IN_PROGRESS.value,
]

# Time kept free after the drive itself.
TRIP_BUFFER_MINUTES = 60


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _trip_window(booking: TransportBooking) -> tuple[datetime, datetime]:
    start = datetime.combine(booking.travel_date, booking.pickup_time)
    minutes = (booking.estimated_duration_minutes or 0) + TRIP_BUFFER_MINUTES
    return start, start + timedelta(minutes=minutes)


def ensure_booking_can_take_driver(booking: TransportBooking) -> None:
    booking_state = (booking.booking_status or "").lower()
    if booking_state in CLOSED_BOOKING_STATUSES:
        raise _conflict(f"This booking is {booking_state}, so a driver cannot be assigned.")

    trip_state = (booking.assignment_status or "").lower()
    if trip_state in LOCKED_ASSIGNMENT_STATUSES:
        raise _conflict(
            f"This trip is already {trip_state.replace('_', ' ')}, so its driver cannot be changed."
        )


def ensure_driver_fits_booking(db: Session, booking: TransportBooking, driver: Driver) -> None:
    if driver.seats < booking.passengers_count:
        raise _conflict(
            f"This driver's vehicle has {driver.seats} seats, "
            f"but the booking has {booking.passengers_count} passengers."
        )

    # A driver with no recorded luggage sizes is not checked.
    capacities = driver.luggage_capacities
    if capacities:
        capacity = sum(item.quantity or 0 for item in capacities)
        if capacity < booking.luggage_count:
            raise _conflict(
                f"This driver's vehicle can carry {capacity} bags, "
                f"but the booking has {booking.luggage_count}."
            )

    start, end = _trip_window(booking)
    others = (
        db.query(TransportBooking)
        .filter(
            TransportBooking.driver_id == driver.id,
            TransportBooking.id != booking.id,
            TransportBooking.assignment_status.in_(ACTIVE_ASSIGNMENT_STATUSES),
            TransportBooking.booking_status.notin_(CLOSED_BOOKING_STATUSES),
        )
        .order_by(TransportBooking.travel_date, TransportBooking.pickup_time)
        .all()
    )
    for other in others:
        other_start, other_end = _trip_window(other)
        if start < other_end and other_start < end:
            raise _conflict(
                f"This driver already has trip {other.booking_reference} at an overlapping time "
                f"({other_start:%Y-%m-%d %H:%M})."
            )


def unassignment_notice(booking: TransportBooking, driver: Optional[Driver]) -> Optional[dict]:
    """What the "you have been unassigned" email needs, read before the booking is changed."""
    if driver is None or driver.user is None or not driver.user.email:
        return None
    return {
        "to_email": driver.user.email,
        "driver_name": driver.user.full_name or "Driver",
        "booking_reference": booking.booking_reference,
        "travel_date": booking.travel_date,
        "pickup_time": booking.pickup_time,
        "pickup_location": booking.pickup_location,
        "destination_location": booking.destination_location,
    }


def _send_unassignment_email(notice: dict) -> None:
    try:
        if not email_provider.send_transport_driver_unassigned_email(**notice):
            logger.warning("Driver unassigned email was not sent for %s", notice["booking_reference"])
    except Exception as exc:
        logger.error("Error sending driver unassigned email for %s: %s", notice["booking_reference"], exc)


def queue_unassignment_email(background_tasks: Optional[BackgroundTasks], notice: Optional[dict]) -> None:
    if notice is None:
        return
    if background_tasks is None:
        _send_unassignment_email(notice)
    else:
        background_tasks.add_task(_send_unassignment_email, notice)
